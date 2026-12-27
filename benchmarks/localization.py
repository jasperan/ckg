#!/usr/bin/env python3
"""Localization on SWE-bench: from the issue text alone, find the files the fix
touched, the functions inside them, and the tests that cover them.

For every instance the repository is checked out at its base commit (history
included, nothing after it), each method indexes that tree, and the issue text
is the single query. Gold files are the existing files the reference patch
modifies; gold tests are those the instance's test patch modifies.

  Acc@k    all gold files are among the k best-ranked files
  Hit@k    at least one is
  tests    Hit@k for gold tests, from the issue text alone, and again when the
           method is told which files the fix changed ("fix")
  map      ckg only: share of gold files the structure map names, share of
           instances where it lists a function the fix changed, and its size

Splits are disjoint. ``tune`` is 299 instances of the SWE-bench test set that
are not in SWE-bench Verified, evenly spaced by instance id; every constant in
ckg was chosen on it. ``verified`` is all 500 Verified instances and is only
for reporting.

Usage:
    uv run --with pyarrow --with rank-bm25 python benchmarks/localization.py fetch
    uv run --with pyarrow --with rank-bm25 python benchmarks/localization.py run \\
        --split tune --jobs 8 --output results.json

The ``aider`` method needs aider in the environment:
    uv run --isolated --python 3.12 --with 'pyarrow<21' --with aider-chat \\
        python benchmarks/localization.py run --split tune --methods aider \\
        --output results-aider.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

HOME = Path(os.environ.get("CKG_BENCH_HOME", "~/.cache/ckg-bench")).expanduser()
MAX_QUERY_CHARS = 20_000
KS = (1, 3, 5, 10)

# Pinned dataset revisions.
DATASETS = {
    "full": ("princeton-nlp/SWE-bench", "e48e2bd1e9fecd5bbd641e9414ac59da9f2e69f6"),
    "verified": ("princeton-nlp/SWE-bench_Verified", "c104f840cc67f8b6eec6f759ebc8b2693d585d4a"),
}
_FILE_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+?)$", re.MULTILINE)


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #


def _dataset_path(name: str) -> Path:
    return HOME / f"{name}.parquet"


def _repo_path(repo: str) -> Path:
    return HOME / "repos" / repo.replace("/", "__")


def _rows(name: str) -> list[dict]:
    import pyarrow.parquet as pq

    columns = ["instance_id", "repo", "base_commit", "problem_statement", "patch", "test_patch"]
    return pq.read_table(_dataset_path(name), columns=columns).to_pylist()


def gold_files(patch: str) -> list[str]:
    """Paths of existing files a patch modifies, renames or deletes."""
    heads = list(_FILE_HEADER.finditer(patch))
    out: set[str] = set()
    for i, head in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(patch)
        if "\nnew file mode" not in patch[head.start() : end]:
            out.add(head.group(1))
    return sorted(out)


def changed_lines(patch: str) -> dict[str, list[tuple[int, int]]]:
    """file → line ranges the patch replaces, numbered as in the base commit."""
    out: dict[str, list[tuple[int, int]]] = {}
    current, line = "", 0
    for text in patch.splitlines():
        if text.startswith("--- a/"):
            current = text[6:].rstrip("\t")
        elif match := re.match(r"@@ -(\d+)", text):
            line = int(match.group(1))
        elif text.startswith("-") and not text.startswith("---"):
            out.setdefault(current, []).append((line, line))
            line += 1
        elif text.startswith("+") and not text.startswith("+++"):
            out.setdefault(current, []).append((line - 1, line))  # inserted between two lines
        elif text.startswith(" "):
            line += 1
    return out


def load_split(split: str) -> list[dict]:
    verified = _rows("verified")
    if split == "verified":
        rows = verified
    else:
        held_out = {r["instance_id"] for r in verified}
        pool = sorted(
            (r for r in _rows("full") if r["instance_id"] not in held_out),
            key=lambda r: r["instance_id"],
        )
        rows = [pool[i * len(pool) // 300] for i in range(300)]
    cases = [
        {
            "id": r["instance_id"],
            "repo": r["repo"],
            "base": r["base_commit"],
            "query": r["problem_statement"][:MAX_QUERY_CHARS],
            "gold": gold_files(r["patch"]),
            "tests": gold_files(r["test_patch"]),
            "lines": changed_lines(r["patch"]),
        }
        for r in rows
    ]
    return [c for c in cases if c["gold"]]


def fetch() -> None:
    (HOME / "repos").mkdir(parents=True, exist_ok=True)
    for name, (dataset, revision) in DATASETS.items():
        path = _dataset_path(name)
        if not path.exists():
            url = (
                f"https://huggingface.co/datasets/{dataset}/resolve/{revision}/"
                "data/test-00000-of-00001.parquet"
            )
            print(f"downloading {dataset}@{revision[:8]}")
            tmp = path.with_suffix(".tmp")
            urllib.request.urlretrieve(url, tmp)
            tmp.rename(path)
    for repo in sorted({r["repo"] for r in _rows("full")}):
        path = _repo_path(repo)
        if not path.exists():
            print(f"cloning {repo}")
            subprocess.run(
                ["git", "clone", "-q", "--bare", f"https://github.com/{repo}", str(path)], check=True
            )


# --------------------------------------------------------------------------- #
# Methods: each returns (ranked file list, index seconds, query seconds, extra)
# --------------------------------------------------------------------------- #


def _source_files(tree: Path) -> list[str]:
    """The candidate set every method ranks: what ``ckg`` would index."""
    from ckg.graph.discovery import source_files

    return source_files(tree)


def innermost(graph, file_id: str, start: int, end: int) -> list[str]:
    """Innermost symbols overlapping a line range."""
    hit = [
        s
        for s in graph.symbols.get(file_id, ())
        if graph.nodes[s].get("line", 0) <= end and graph.nodes[s].get("end", 0) >= start
    ]
    owners = {s.rpartition(".")[0] for s in hit if "." in s.partition("::")[2]}
    return [s for s in hit if s not in owners]


def run_ckg(tree: Path, case: dict) -> tuple[list[str], float, float, dict]:
    from ckg.change import Change
    from ckg.context import inject_context
    from ckg.graph.builder import CodeGraph
    from ckg.graph.cache import build_and_store
    from ckg.retrieval.hybrid import hybrid_retrieve
    from ckg.retrieval.related import impact, related_tests

    t0 = time.perf_counter()
    graph = CodeGraph.from_dict(build_and_store(tree, pkg_root=tree.name))
    t1 = time.perf_counter()
    result = hybrid_retrieve(case["query"], graph)
    t2 = time.perf_counter()
    scores = result["file_scores"]
    ranked = sorted(scores, key=lambda f: (-scores[f], f))
    rendered = inject_context(case["query"], tree, **case.get("map_options", {}))
    start, _, tests = rendered.partition("### Tests")
    listed = set()
    current = ""
    for row in start.splitlines():
        if match := re.match(r"- `([^`]+)`", row):
            current = match.group(1)
        elif match := re.match(r"\s+- L(\d+) ", row):
            listed.add((current, int(match.group(1))))
    changed = {
        s
        for file, spans in case["lines"].items()
        for a, b in spans
        for s in innermost(graph, f"file:{file}", a, b)
    }
    fix = {f"file:{g}": 1.0 for g in case["gold"] if f"file:{g}" in graph.nodes}
    touched = Change(files=list(fix), symbols=sorted(changed), whole=[] if changed else list(fix))
    extra = {
        "map_files": re.findall(r"^- `([^`]+)`", start, re.MULTILINE),
        "map_chars": len(rendered),
        "tests": re.findall(r"^- `([^`]+)`", tests, re.MULTILINE),
        "tests_fix": [t.test[5:] for t in related_tests(graph, fix, limit=20)],
        "tests_diff": [t.test[5:] for t in impact(graph, touched, max_tests=20).tests],
        "symbols": [
            sum((s[4:].split("::")[0], graph.nodes[s]["line"]) in listed for s in changed),
            len(changed),
        ],
    }
    return [f.removeprefix("file:") for f in ranked], t1 - t0, t2 - t1, extra


_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _split_words(text: str) -> list[str]:
    return [w.lower() for w in re.findall(r"[A-Za-z0-9]+", _CAMEL.sub(" ", text)) if len(w) > 1]


def run_bm25(tree: Path, case: dict) -> tuple[list[str], float, float, dict]:
    """Okapi BM25 over whole files, path included, identifiers split. Test files
    rank last: the dataset keeps the tests of a fix apart from the fix."""
    from rank_bm25 import BM25Okapi

    from ckg.graph.discovery import is_test_path

    t0 = time.perf_counter()
    files = _source_files(tree)
    index = BM25Okapi([_split_words(f"{f} {(tree / f).read_text(errors='replace')}") for f in files])
    t1 = time.perf_counter()
    scores = index.get_scores(_split_words(case["query"]))
    ranked = [
        files[i]
        for i in sorted(range(len(files)), key=lambda i: (is_test_path(files[i]), -scores[i], files[i]))
    ]
    return ranked, t1 - t0, time.perf_counter() - t1, {}


def run_grep(tree: Path, case: dict) -> tuple[list[str], float, float, dict]:
    """What an agent's first greps see: files ranked by how many distinct
    identifiers from the issue they contain (whole words, code-shaped names
    first), then by total matches. Test files rank last."""
    from ckg.graph.discovery import is_test_path

    t0 = time.perf_counter()
    words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", case["query"]))
    code = {w for w in words if "_" in w or re.search(r"[a-z][A-Z]", w)}
    terms = sorted(code or {w for w in words if len(w) > 4})[:60]
    distinct: dict[str, int] = {}
    total: dict[str, int] = {}
    files = _source_files(tree)
    texts = {f: (tree / f).read_text(errors="replace") for f in files}
    for term in terms:
        pattern = re.compile(rf"\b{re.escape(term)}\b")
        for f, text in texts.items():
            if term in text and (n := len(pattern.findall(text))):
                distinct[f] = distinct.get(f, 0) + 1
                total[f] = total.get(f, 0) + n
    ranked = sorted(distinct, key=lambda f: (is_test_path(f), -distinct[f], -total[f], f))
    return ranked, 0.0, time.perf_counter() - t0, {}


def run_aider(tree: Path, case: dict) -> tuple[list[str], float, float, dict]:
    """aider's RepoMap ranking, seeded with the issue text as aider seeds it:
    every word is a mentioned identifier; paths and file stems count as
    mentioned files. Test files rank last, as for the other methods."""
    from aider.repomap import RepoMap

    from ckg.graph.discovery import is_test_path

    class _IO:
        def __getattr__(self, _name):
            return lambda *a, **k: None

        def read_text(self, path, **_):
            return Path(path).read_text(errors="replace")

    class _Model:
        def token_count(self, text):
            return len(text) / 4

    query = case["query"]
    files = _source_files(tree)
    absolute = [str(tree / f) for f in files]
    idents = set(re.split(r"\W+", query))
    stems: dict[str, set[str]] = {}
    for f in files:
        stem = Path(f).stem.lower()
        if len(stem) >= 5:
            stems.setdefault(stem, set()).add(f)
    mentioned = {f for f in files if f in query}
    for ident in idents:
        if len(ident) >= 5:
            mentioned |= stems.get(ident.lower(), set())

    repo_map = RepoMap(root=str(tree), io=_IO(), main_model=_Model())
    t0 = time.perf_counter()
    for path, rel in zip(absolute, files, strict=True):
        repo_map.get_tags(path, rel)
    t1 = time.perf_counter()
    tags = repo_map.get_ranked_tags(set(), absolute, mentioned, idents)
    ranked = sorted(dict.fromkeys(tag[0] for tag in tags), key=is_test_path)
    return ranked, t1 - t0, time.perf_counter() - t1, {}


def run_names(tree: Path, case: dict) -> tuple[list[str], float, float, dict]:
    """Naming convention: the tests whose path shares most words with the files
    the fix changed, among the files ckg chooses from. A baseline for test
    selection only."""

    def parts(path: str) -> set[str]:
        return set(re.split(r"[/_.\-]", path.lower())) - {"", "test", "tests", "src", "lib", "init", "py"}

    from ckg.graph.discovery import is_runnable_test, is_test_path

    gold = [parts(g) for g in case["gold"]]

    def overlap(path: str) -> float:
        own = parts(path)
        return sum(len(own & g) / (len(own) * len(g)) ** 0.5 for g in gold if own and g)

    files = _source_files(tree)
    tests = [f for f in files if is_runnable_test(f)] or [f for f in files if is_test_path(f)]
    return [], 0.0, 0.0, {"tests_fix": sorted(tests, key=lambda t: (-overlap(t), t))}


METHODS = {"ckg": run_ckg, "bm25": run_bm25, "grep": run_grep, "aider": run_aider, "names": run_names}


# --------------------------------------------------------------------------- #
# Runner
# --------------------------------------------------------------------------- #


def run_case(case: dict, methods: list[str]) -> dict:
    work = Path(tempfile.mkdtemp(prefix="ckg-loc-"))
    # The directory name is what a user would have: the repository's own name.
    tree = work / case["repo"].split("/")[1]
    os.environ["CKG_CACHE_DIR"] = str(work / "cache")
    out = {"id": case["id"], "repo": case["repo"], "gold": case["gold"], "methods": {}}
    try:
        git = ["git", "-c", "advice.detachedHead=false"]
        source = str(_repo_path(case["repo"]))
        subprocess.run([*git, "clone", "-q", "--shared", "--no-checkout", source, str(tree)], check=True)
        subprocess.run([*git, "-C", str(tree), "checkout", "-q", case["base"]], check=True)
        for name in methods:
            try:
                ranked, index_s, query_s, extra = METHODS[name](tree, case)
                out["methods"][name] = _measure(case, ranked, index_s, query_s, extra)
            except Exception as exc:  # a failed method scores zero, and is counted
                out["methods"][name] = {"ranks": [None] * len(case["gold"]), "error": repr(exc)[:300]}
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


def _measure(case: dict, ranked: list[str], index_s: float, query_s: float, extra: dict) -> dict:
    from ckg.graph.discovery import is_test_path

    def ranks(found: list[str], gold: list[str]) -> list[int | None]:
        place = {f: i + 1 for i, f in enumerate(found)}
        return [place.get(g) for g in gold]

    cell: dict = {
        "ranks": ranks(ranked, case["gold"]),
        "index_s": round(index_s, 3),
        "query_s": round(query_s, 4),
    }
    tests = [t for t in case["tests"] if is_test_path(t)]
    if tests:
        if ranked:
            found = extra["tests"] if "tests" in extra else [f for f in ranked if is_test_path(f)]
            cell["test_ranks"] = ranks(found, tests)
        for source in ("fix", "diff"):
            if f"tests_{source}" in extra:
                cell[f"test_ranks_{source}"] = ranks(extra[f"tests_{source}"], tests)
    if "map_files" in extra:
        cell["map_hits"] = sum(g in extra["map_files"] for g in case["gold"])
        cell["map_files"] = len(extra["map_files"])
        cell["map_chars"] = extra["map_chars"]
        cell["map_symbols"] = extra["symbols"]
    return cell


def summarize(rows: list[dict], method: str) -> dict:
    cells = [r["methods"][method] for r in rows if method in r["methods"]]
    n = len(cells)

    def share(test) -> float:
        return round(100 * sum(map(test, cells)) / n, 1)

    out: dict = {"n": n, "errors": sum("error" in c for c in cells)}
    for k in KS:
        out[f"acc@{k}"] = share(lambda c, k=k: all(r is not None and r <= k for r in c["ranks"]))
    for k in KS:
        out[f"hit@{k}"] = share(lambda c, k=k: any(r is not None and r <= k for r in c["ranks"]))
    out["mrr"] = round(sum(1 / min((r for r in c["ranks"] if r), default=1e9) for c in cells) / n, 3)
    timed = [c for c in cells if "index_s" in c]
    if timed:
        out["index_s"] = round(statistics.median(c["index_s"] for c in timed), 2)
        out["query_ms"] = round(1000 * statistics.median(c["query_s"] for c in timed), 1)
    mapped = [c for c in cells if "map_hits" in c]
    if mapped:
        out["map_recall"] = round(100 * sum(c["map_hits"] / len(c["ranks"]) for c in mapped) / n, 1)
        out["map_files"] = round(statistics.mean(c["map_files"] for c in mapped), 1)
        out["map_chars"] = round(statistics.median(c["map_chars"] for c in mapped))
        with_symbols = [c for c in mapped if c["map_symbols"][1]]
        out["map_symbol_hit"] = round(
            100 * sum(c["map_symbols"][0] > 0 for c in with_symbols) / len(with_symbols), 1
        )
    for key in ("test_ranks", "test_ranks_fix", "test_ranks_diff"):
        judged = [c[key] for c in cells if key in c]
        if judged:
            for k in (1, 3, 5):
                hits = sum(any(r is not None and r <= k for r in ranks) for ranks in judged)
                out[f"{key}@{k}"] = round(100 * hits / len(judged), 1)
    return out


def print_table(summary: dict[str, dict]) -> None:
    head = ["n", *(f"acc@{k}" for k in KS), *(f"hit@{k}" for k in (1, 5, 10)), "mrr", "index_s", "query_ms"]
    print(f"{'method':<14}" + "".join(f"{h:>9}" for h in head))
    for name, s in summary.items():
        print(f"{name:<14}" + "".join(f"{s.get(h, ''):>9}" for h in head), end="")
        print(f"   ERRORS: {s['errors']}" if s["errors"] else "")
    for name, s in summary.items():
        rest = {k: v for k, v in s.items() if k.startswith(("map", "test"))}
        if rest:
            print(name, " ".join(f"{k}={v}" for k, v in rest.items()))


def run(args: argparse.Namespace) -> int:
    methods = args.methods.split(",")
    cases = load_split(args.split)[:: args.every]
    rows: list[dict] = []
    with ProcessPoolExecutor(args.jobs) as pool:
        futures = [pool.submit(run_case, c, methods) for c in cases]
        for i, future in enumerate(as_completed(futures), 1):
            rows.append(future.result())
            if i % 25 == 0:
                print(f"  {i}/{len(cases)}", file=sys.stderr, flush=True)
    rows.sort(key=lambda r: r["id"])
    summary = {m: summarize(rows, m) for m in methods}
    print_table(summary)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        payload = {"split": args.split, "summary": summary, "instances": rows}
        args.output.write_text(json.dumps(payload, indent=1) + "\n")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("fetch", help="download the datasets and clone the 12 repositories")
    sp = sub.add_parser("run", help="score methods on a split")
    sp.add_argument("--split", choices=("tune", "verified"), default="tune")
    sp.add_argument("--methods", default="ckg,bm25,grep")
    sp.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    sp.add_argument("--every", type=int, default=1, help="score every n-th instance (quick checks)")
    sp.add_argument("--output", type=Path, help="write summary and per-instance ranks as JSON")
    args = ap.parse_args()
    if args.command == "fetch":
        fetch()
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
