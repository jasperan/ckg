#!/usr/bin/env python3
"""Write the benchmark numbers into README.md, docs/benchmarks.md and docs/index.html.

    python benchmarks/report.py benchmarks/results/verified.json

Text between ``<!-- bench:name -->`` and ``<!-- /bench -->`` is replaced, so no
published number is typed by hand.
"""

from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAMES = {"ckg": "**ckg**", "bm25": "BM25", "grep": "grep, ranked by hits"}


def _acc(cells: list[dict], k: int) -> float:
    return 100 * sum(all(r is not None and r <= k for r in c["ranks"]) for c in cells) / len(cells)


def ranking(summary: dict) -> str:
    rows = ["| | Acc@1 | Acc@3 | Acc@5 | Acc@10 | Hit@1 | Hit@5 | MRR |", "|---|--:|--:|--:|--:|--:|--:|--:|"]
    for method in ("ckg", "bm25", "grep"):
        s = summary[method]
        cells = [f"{s[f'acc@{k}']:.1f}" for k in (1, 3, 5, 10)] + [f"{s[f'hit@{k}']:.1f}" for k in (1, 5)]
        cells.append(f"{s['mrr']:.2f}")
        if method == "ckg":
            cells = [f"**{c}**" for c in cells]
        rows.append(f"| {NAMES[method]} | {' | '.join(cells)} |")
    return "\n".join(rows)


def by_repository(instances: list[dict]) -> str:
    groups: dict[str, list[dict]] = defaultdict(list)
    for instance in instances:
        groups[instance["repo"]].append(instance["methods"])
    rows = ["| Repository | Issues | ckg | BM25 | grep |", "|---|--:|--:|--:|--:|"]
    for repo, cells in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        scores = (f"{_acc([c[m] for c in cells], 5):.0f}" for m in ("ckg", "bm25", "grep"))
        rows.append(f"| {repo} | {len(cells)} | {' | '.join(scores)} |")
    return "\n".join(rows)


def tests(summary: dict) -> str:
    ours, names = summary["ckg"], summary["names"]

    def row(label: str, source: dict, key: str) -> str:
        return f"| {label} | " + " | ".join(f"{source[f'{key}@{k}']:.1f}" for k in (1, 3, 5)) + " |"

    return "\n".join(
        [
            "| Given | Hit@1 | Hit@3 | Hit@5 |",
            "|---|--:|--:|--:|",
            row("the issue text only (`ckg map`)", ours, "test_ranks"),
            row("the changed files (`ckg impact FILE`)", ours, "test_ranks_fix"),
            row("the changed functions (`ckg impact`)", ours, "test_ranks_diff"),
            row("the changed files, matching file names only", names, "test_ranks_fix"),
        ]
    )


def slots(results: dict) -> dict[str, str]:
    summary = results["summary"]
    ours, bm25, names = summary["ckg"], summary["bm25"], summary["names"]
    split = {"verified": "SWE-bench Verified", "tune": "the tuning split"}[results["split"]]
    n = ours["n"]
    return {
        "ranking": ranking(summary),
        "repositories": by_repository(results["instances"]),
        "tests": tests(summary),
        "map": (
            f"The map names {ours['map_recall']:.0f}% of the files a fix changed. It lists {ours['map_files']:.0f} files on "
            f"average, in {round(ours['map_chars'] / 4, -1):.0f} tokens (median, at four characters each), and shows a "
            f"function the fix changed in {ours['map_symbol_hit']:.0f}% of the cases that changed one."
        ),
        "readme": (
            f"On the {n} issues of {split}, given only the issue text, **every file of the real fix is among ckg's first "
            f"five {ours['acc@5']:.0f}% of the time**. BM25 over the same files reaches {bm25['acc@5']:.0f}%, and grep "
            f"ranked by hits {summary['grep']['acc@5']:.0f}%."
        ),
        "readme-tests": (
            f"Given the files a fix changed, a test the developers changed with it is among the first five in "
            f"{ours['test_ranks_fix@5']:.0f}% of cases; matching file names manages {names['test_ranks_fix@5']:.0f}%."
        ),
        "page": (
            f"{n} issues of {split}. Given the files a fix changed, a test changed with it is among the first five in "
            f"{ours['test_ranks_fix@5']:.0f}% of cases, against {names['test_ranks_fix@5']:.0f}% for matching file names."
        ),
    }


def main(path: str) -> int:
    results = json.loads(Path(path).read_text(encoding="utf-8"))
    content = slots(results)

    def fill(match: re.Match) -> str:
        return f"<!-- bench:{match[1]} -->\n{content[match[1]]}\n<!-- /bench -->"

    for name in ("README.md", "docs/benchmarks.md", "docs/index.html"):
        file = ROOT / name
        text = file.read_text(encoding="utf-8")
        text = re.sub(r"<!-- bench:([\w-]+) -->.*?<!-- /bench -->", fill, text, flags=re.DOTALL)
        file.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
