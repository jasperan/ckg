"""The ``ckg`` command line."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from ckg import __version__
from ckg.project import REFRESH_MODES, default_jobs, detect_project

_EPILOG = """\
examples:
  ckg map "Session.request drops the timeout on redirect"
  ckg impact                      what your uncommitted changes affect
  ckg impact --since main --tests | xargs -r pytest
  ckg symbol HTTPAdapter.send

The graph is built on first use, cached in ~/.cache/ckg and refreshed when files change.
Docs: https://github.com/jasperan/ckg
"""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _oracle_mem():
    """Connect to Oracle PGQ. Returns (mem, cfg) or (None, None).

    A database that is configured but unreachable is reported once on stderr;
    retrieval then runs in memory.
    """
    from ckg.storage.connection import connect_pgq, last_connect_error, oracle_config

    cfg = oracle_config()
    if cfg is None:
        return None, None
    mem, cfg = connect_pgq(cfg)
    if mem is None:
        reason = last_connect_error() or "connection failed"
        print(
            f"warning: Oracle configured but unreachable ({reason}); using in-memory retrieval",
            file=sys.stderr,
        )
    return mem, cfg


def _retrieval_options(args: argparse.Namespace) -> tuple[dict, object]:
    """Keyword arguments for retrieval, and the Oracle handle to close after."""
    mem, cfg = (None, None) if args.no_pgq else _oracle_mem()
    options: dict = {}
    if mem is not None and cfg is not None:
        options = {"mem": mem, "domain": cfg["domain"], "graph_name": cfg["graph_name"]}
    return options, mem


def _project(root: str | None) -> Path | None:
    """The project to work on; reports the problem when there is none."""
    path = Path(root).resolve() if root else detect_project()
    if path is None:
        _fail("no project here: run inside a repository, or pass --root")
    elif not path.is_dir():
        _fail(f"{path} is not a directory")
        path = None
    return path


def _bounded(minimum: int):
    def parse(text: str) -> int:
        value = int(text)
        if value < minimum:
            raise argparse.ArgumentTypeError(f"must be >= {minimum}")
        return value

    return parse


def _task(args: argparse.Namespace) -> str:
    return sys.stdin.read() if args.task == "-" else args.task


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def cmd_build(args: argparse.Namespace) -> int:
    from ckg.graph.cache import build_and_store, cache_path

    try:
        tree = Path(args.path).resolve()
        if not tree.is_dir():
            return _fail(f"{tree} is not a directory")
        output = Path(args.output) if args.output else cache_path(tree)
        started = time.perf_counter()
        try:
            graph = build_and_store(
                tree,
                pkg_root=args.pkg_root or tree.name,
                output=output,
                semantic=args.semantic,
                jobs=args.jobs,
            )
        except OSError as exc:
            return _fail(f"cannot write graph to {output}: {exc}")
        if args.semantic and "sem" not in graph:
            print(
                "warning: semantic index not built: install fastembed or sentence-transformers",
                file=sys.stderr,
            )
        if not args.quiet:
            _print_build(graph, output, time.perf_counter() - started)
        return 0
    finally:
        if args.lock:
            Path(args.lock).unlink(missing_ok=True)


def _print_build(graph: dict, output: Path, seconds: float) -> None:
    kinds = {"import": 0, "call": 0, "co_edit": 0}
    for edge in graph["edges"]:
        if edge["kind"] in kinds:
            kinds[edge["kind"]] += 1
    n_files = graph["meta"]["n_files"]
    print(f"{n_files:,} files, {len(graph['nodes']) - n_files:,} symbols in {seconds:.1f} s")
    print(f"{kinds['call']:,} calls, {kinds['import']:,} imports, {kinds['co_edit']:,} co-change pairs")
    print(output)


def cmd_map(args: argparse.Namespace) -> int:
    from ckg.context import inject_context
    from ckg.storage.connection import close_pgq

    root = _project(args.root)
    if root is None:
        return 1
    options, mem = _retrieval_options(args)
    try:
        text = inject_context(
            _task(args),
            root,
            max_tokens=args.max_tokens,
            refresh=args.refresh,
            semantic=True if args.semantic else None,
            jobs=default_jobs(),
            **options,
        )
    finally:
        close_pgq(mem)
    if not text:
        from ckg.graph.cache import cache_path

        building = args.refresh == "background" and not cache_path(root).exists()
        reason = "the graph is being built" if building else "the task names nothing in this code"
        print(f"no map: {reason}", file=sys.stderr)
        return 1
    print(text, end="")
    return 0


def cmd_query(args: argparse.Namespace) -> int:
    from ckg.graph.structure_map import code, path_of
    from ckg.project import load_project_graph
    from ckg.retrieval.hybrid import hybrid_retrieve
    from ckg.storage.connection import close_pgq

    root = None
    options, mem = _retrieval_options(args)
    try:
        if args.graph:
            graph = _graph_from_file(Path(args.graph), mem)
        else:
            root = _project(args.root)
            if root is None:
                return 1
            graph = load_project_graph(root, refresh="sync", jobs=default_jobs())
        if graph is None:
            return 1
        found = hybrid_retrieve(
            _task(args),
            graph,
            root=root,
            k_anchor=args.k_anchor,
            hops=args.hops,
            top_k=args.top_k,
            semantic=True if args.semantic else None,
            **options,
        )
    finally:
        close_pgq(mem)
    if args.json:
        print(json.dumps(found, indent=2))
        return 0
    if not found["results"]:
        print("no match: the query names nothing in this code", file=sys.stderr)
    for result in found["results"]:
        print(f"{result['score']:.2f}  {path_of(result['node_id'])}")
        for symbol in result["symbols"][:3]:
            print(f"        L{symbol['line']} {code(symbol['name'], 120)}")
    if found["method"] != "memory":
        print(f"({found['method']})", file=sys.stderr)
    return 0


def _graph_from_file(path: Path, mem):
    """A graph file, or the copy stored in Oracle when the file is absent."""
    from ckg.graph.builder import CodeGraph
    from ckg.graph.cache import read_graph
    from ckg.storage.connection import oracle_config

    try:
        return CodeGraph.trusted(read_graph(path))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        _fail(f"cannot read graph {path}: {exc}. Re-run 'ckg build'.")
        return None
    cfg = oracle_config()
    if mem is not None and cfg is not None:
        from ckg.storage.oracle_pgq import load_graph

        try:
            graph = load_graph(mem, domain=cfg["domain"], table_prefix=cfg["table_prefix"])
        except Exception as exc:  # driver errors carry the ORA code on the first line
            _fail(f"cannot read the graph from Oracle: {str(exc).splitlines()[0] if str(exc) else exc!r}")
            return None
        if graph["nodes"]:
            return CodeGraph.trusted(graph)
    _fail(f"no graph at {path}. Run 'ckg build' first.")
    return None


def cmd_impact(args: argparse.Namespace) -> int:
    from ckg.project import load_project_graph
    from ckg.report import UnknownName, no_change, render_impact, resolve_change
    from ckg.retrieval.related import impact

    root = _project(args.root)
    if root is None:
        return 1
    graph = load_project_graph(root, refresh="sync", jobs=default_jobs())
    if graph is None:
        return _fail(f"cannot build a graph for {root}")
    try:
        change = resolve_change(graph, root, files=args.files, symbols=args.symbol, since=args.since)
    except UnknownName as exc:
        return _fail(str(exc))
    if not change:
        print(no_change(args.since), file=sys.stderr)
        return 0
    found = impact(graph, change, max_tests=args.max_tests)
    if args.tests:
        for cover in found.tests:
            if not cover.is_guess:  # nothing but a similar path
                print(os.path.relpath(root / cover.test.removeprefix("file:")))
    elif args.json:
        print(json.dumps(_impact_json(graph, found), indent=2))
    else:
        print(render_impact(graph, found))
    return 0


def _impact_json(graph, found) -> dict:
    from ckg.retrieval.hybrid import label
    from ckg.retrieval.related import tests_to_run

    change = found.change
    return {
        "files": [label(f) for f in change.files],
        "symbols": [label(s) for s in change.symbols],
        "gone": [label(g) for g in change.gone],
        "broken": {label(user): [label(g) for g in uses] for user, uses in change.broken.items()},
        "users": {label(user): [label(n) for n in names] for user, names in found.users.items()},
        "indirect": {label(f): label(via) for f, via in found.indirect.items()},
        "co_changed": [
            {"file": label(c.file), "with": label(c.source), "shared": c.shared, "commits": c.commits}
            for c in found.co_changed
        ],
        "tests": [{"file": label(test), "reason": why} for test, why in tests_to_run(graph, found)],
    }


def cmd_symbol(args: argparse.Namespace) -> int:
    from ckg.project import load_project_graph
    from ckg.report import find_symbols, render_symbol

    root = _project(args.root)
    if root is None:
        return 1
    graph = load_project_graph(root, refresh="sync", jobs=default_jobs())
    found = find_symbols(graph, args.name) if graph else []
    if not graph or not found:
        return _fail(f"no function, method or class called {args.name!r}")
    print(render_symbol(graph, found))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from ckg.graph.cache import cache_path, is_stale, read_graph
    from ckg.graph.discovery import language_label

    root = _project(args.root)
    if root is None:
        return 1
    print(f"ckg {__version__}")
    print(f"project  {root}")
    try:
        graph = read_graph(cache_path(root))
    except FileNotFoundError:
        print("graph    not built yet (built on first use, or now with: ckg build)")
        _print_build_log(root)
        return 0
    except (OSError, ValueError) as exc:
        print(f"graph    unusable, will be rebuilt: {exc}")
        return 0
    meta = graph["meta"]
    n_files = meta.get("n_files", 0)
    state = "out of date, refreshed on next use" if is_stale(meta, root) else "up to date"
    print(
        f"graph    {n_files:,} files, {len(graph['nodes']) - n_files:,} symbols, {len(graph['edges']):,} edges"
    )
    print(f"         {state}")
    print(f"         {cache_path(root).parent}")
    print(f"         {', '.join(language_label(lang) for lang in meta.get('languages', []))}")
    print(
        f"oracle   {'configured (ckg oracle-status)' if os.environ.get('CKG_ORACLE_DSN') else 'not configured'}"
    )
    return 0


def _print_build_log(root: Path) -> None:
    """The end of a background build that failed."""
    from ckg.graph.cache import BUILD_LOG, cache_dir

    try:
        lines = (cache_dir(root) / BUILD_LOG).read_text(errors="replace").strip().splitlines()
    except OSError:
        return
    if lines:
        print(f"         the last background build failed: {lines[-1][:200]}")


def cmd_load(args: argparse.Namespace) -> int:
    """Parse a source tree and store its graph in Oracle PGQ.

    Builds the code graph exactly like ``ckg build``, then makes the domain's
    rows in the Oracle node/edge tables match it (creating the tables when
    missing) and (re)creates the SQL property graph so GRAPH_TABLE ... MATCH
    queries run in the database.
    """
    from ckg.graph.cache import build_and_store, cache_path
    from ckg.storage.connection import (
        close_pgq,
        connect_pgq,
        last_connect_error,
        oracle_config,
        redact_dsn,
    )
    from ckg.storage.oracle_pgq import (
        create_property_graph,
        ensure_schema,
        replace_domain_graph,
    )

    cfg = oracle_config()
    if cfg is None:
        print(
            "error: Oracle not configured. Set CKG_ORACLE_DSN (see ckg oracle-status).",
            file=sys.stderr,
        )
        return 1
    if args.domain:
        cfg["domain"] = args.domain

    tree = Path(args.path).resolve()
    if not tree.is_dir():
        print(f"error: {tree} is not a directory", file=sys.stderr)
        return 1

    # Connect only after validating inputs so errors are meaningful.
    mem, _ = connect_pgq(cfg)
    if mem is None:
        reason = last_connect_error()
        print(
            f"error: cannot connect to Oracle at {redact_dsn(cfg['dsn'])}"
            + (f" ({reason})" if reason else "")
            + " — check CKG_ORACLE_DSN/USER/PASSWORD and that the database is up",
            file=sys.stderr,
        )
        return 1

    pkg_root = args.pkg_root or tree.name
    graph_path = Path(args.graph) if args.graph else cache_path(tree)
    try:
        try:
            graph = build_and_store(
                tree,
                pkg_root=pkg_root,
                output=graph_path,
                semantic=args.semantic,
                jobs=default_jobs(),
            )
        except OSError as exc:
            print(f"error: cannot write graph to {graph_path}: {exc}", file=sys.stderr)
            return 1

        domain = cfg["domain"]
        try:
            ensure_schema(mem, table_prefix=cfg["table_prefix"])
            n, e = replace_domain_graph(
                mem,
                list(graph["nodes"].values()),
                graph["edges"],
                domain=domain,
                table_prefix=cfg["table_prefix"],
            )
            create_property_graph(
                mem,
                graph_name=cfg["graph_name"],
                table_prefix=cfg["table_prefix"],
            )
        except Exception as exc:  # driver errors carry the ORA code on the first line
            first = (str(exc).splitlines() or [type(exc).__name__])[0]
            print(f"error: storing the graph in Oracle failed: {first}", file=sys.stderr)
            return 1
    finally:
        close_pgq(mem)

    print(f"Stored into Oracle PGQ ({redact_dsn(cfg['dsn'])}, domain={domain}):")
    print(f"  {n} nodes, {e} edges → {cfg['graph_name']}")
    print(f"  graph cache → {graph_path}")
    return 0


def cmd_oracle_status(args: argparse.Namespace) -> int:
    """Report Oracle connectivity, stored graph stats and the retrieval mode."""
    from ckg.storage.connection import oracle_summary

    summary = oracle_summary()
    if not summary["configured"]:
        print(f"Oracle PGQ: not configured — {summary['reason']}")
        print("  retrieval mode: memory")
        print("Set CKG_ORACLE_DSN (e.g. localhost:1521/FREEPDB1) to enable.")
        return 0
    print(f"Oracle PGQ: configured  → {summary['dsn']} (domain={summary['domain']})")
    if not summary["connected"]:
        print(f"  connection: FAILED — {summary.get('error', 'unknown error')}")
        print("  retrieval mode: memory (database unreachable)")
        return 1
    has_graph = bool(summary.get("property_graph"))
    print(f"  version:    {summary.get('version', 'unknown')}")
    print("  connected:  yes")
    print(f"  nodes:      {summary.get('nodes', 'n/a')}")
    print(f"  edges:      {summary.get('edges', 'n/a')}")
    print(f"  property graph: {'present' if has_graph else 'missing'}")
    print(f"  retrieval mode: {'pgq' if has_graph else 'memory (run ckg load)'}")
    if "stats_error" in summary:
        print(f"  (stats: {summary['stats_error']})")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from ckg.mcp import serve
    from ckg.storage.connection import close_pgq

    options, mem = _retrieval_options(args)
    try:
        serve(retrieval=options)
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        close_pgq(mem)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    """JSON-lines worker for the pi extension: keeps graphs in memory between
    prompts. One request object per line on stdin (``map`` or ``ping``), one
    response object per line on stdout."""
    from ckg.context import inject_context
    from ckg.graph.cache import GraphMemo
    from ckg.storage.connection import close_pgq

    memo = GraphMemo()
    options, mem = _retrieval_options(args)

    def answer(request: dict) -> dict:
        command = request.get("cmd")
        if command == "ping":
            return {"ok": True, "pid": os.getpid()}
        if command == "map":
            root = Path(request["root"]).resolve() if request.get("root") else None
            text = inject_context(
                str(request.get("task", "")),
                root,
                refresh=request.get("refresh", "background"),
                semantic=True if request.get("semantic") else None,
                memo=memo,
                **options,
            )
            return {"ok": True, "map": text}
        raise ValueError(f"unknown command: {command}")

    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            request = None
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("request must be a JSON object")
                response = answer(request)
            except Exception as exc:  # one bad request must not kill the worker
                response = {"ok": False, "error": (str(exc).splitlines() or [type(exc).__name__])[0][:200]}
            if isinstance(request, dict) and request.get("id") is not None:
                response["id"] = request["id"]
            print(json.dumps(response), flush=True)
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        close_pgq(mem)
    return 0


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    from ckg.graph.structure_map import DEFAULT_MAX_TOKENS

    ap = argparse.ArgumentParser(
        prog="ckg",
        description="Tell a coding agent, or yourself, which code a task touches and what a change affects.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_EPILOG,
    )
    ap.add_argument("--version", action="version", version=f"ckg {__version__}")
    sub = ap.add_subparsers(dest="command", required=True, metavar="command")

    root = argparse.ArgumentParser(add_help=False)
    root.add_argument("--root", help="project directory (default: the one you are in)")
    retrieval = argparse.ArgumentParser(add_help=False)
    retrieval.add_argument(
        "--semantic", action="store_true", help="use the embedding index when nothing matches"
    )
    retrieval.add_argument("--no-pgq", action="store_true", help="ignore a configured Oracle database")

    sp = sub.add_parser("map", parents=[root, retrieval], help="files, symbols and tests for a task")
    sp.add_argument("task", help="what you want to do, or an issue text; '-' reads it from stdin")
    sp.add_argument(
        "--max-tokens",
        type=_bounded(100),
        default=DEFAULT_MAX_TOKENS,
        help=f"size limit of the map (default {DEFAULT_MAX_TOKENS})",
    )
    sp.add_argument(
        "--refresh",
        choices=REFRESH_MODES,
        default="sync",
        help="sync: bring the graph up to date first (default); auto: use a stale graph and "
        "rebuild behind it; background: never build in this process",
    )
    sp.set_defaults(func=cmd_map)

    sp = sub.add_parser("impact", parents=[root], help="what a change affects, and the tests to run")
    sp.add_argument("files", nargs="*", help="changed files (default: read from git diff)")
    sp.add_argument("-s", "--symbol", action="append", default=[], help="changed symbol; repeatable")
    sp.add_argument("--since", metavar="REV", help="compare the working tree with REV (default HEAD)")
    sp.add_argument("--tests", action="store_true", help="print only the test files, one per line")
    sp.add_argument("--max-tests", type=_bounded(0), default=5, help="tests to list (default 5)")
    sp.add_argument("--json", action="store_true", help="print JSON")
    sp.set_defaults(func=cmd_impact)

    sp = sub.add_parser("symbol", parents=[root], help="where a symbol is defined, its callers and callees")
    sp.add_argument("name", help="Name, Class.method, or path::Name")
    sp.set_defaults(func=cmd_symbol)

    sp = sub.add_parser("query", parents=[root, retrieval], help="ranked files for a task, with scores")
    sp.add_argument("task", help="task description; '-' reads it from stdin")
    sp.add_argument("--graph", help="query this graph file instead of the project's")
    sp.add_argument("--k-anchor", type=_bounded(0), default=5, help="anchor files (default 5)")
    sp.add_argument("--hops", type=_bounded(1), default=2, help="how far to follow the graph (default 2)")
    sp.add_argument("--top-k", type=_bounded(0), default=10, help="results (default 10)")
    sp.add_argument("--json", action="store_true", help="print JSON")
    sp.set_defaults(func=cmd_query)

    sp = sub.add_parser("status", parents=[root], help="project, graph and freshness")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("build", help="build the graph now")
    sp.add_argument("path", nargs="?", default=".", help="project directory (default: here)")
    sp.add_argument("--pkg-root", help="import name, when the directory itself is a Python package")
    sp.add_argument("--output", help="graph file (default: in the cache)")
    sp.add_argument("--semantic", action="store_true", help="also build the embedding index")
    sp.add_argument("--jobs", type=_bounded(1), default=default_jobs(), help="parser processes")
    sp.add_argument("--quiet", action="store_true", help="print errors only")
    sp.add_argument("--lock", help=argparse.SUPPRESS)  # removed when the build ends
    sp.set_defaults(func=cmd_build)

    sp = sub.add_parser("mcp", parents=[retrieval], help="run as an MCP server on stdio")
    sp.set_defaults(func=cmd_mcp)

    sp = sub.add_parser("load", help="store the graph in Oracle AI Database (needs CKG_ORACLE_DSN)")
    sp.add_argument("path", nargs="?", default=".", help="project directory (default: here)")
    sp.add_argument("--pkg-root", help="import name, when the directory itself is a Python package")
    sp.add_argument("--graph", help="graph file (default: in the cache)")
    sp.add_argument("--domain", help="name to store it under (overrides CKG_ORACLE_DOMAIN)")
    sp.add_argument("--semantic", action="store_true", help="also build the embedding index")
    sp.set_defaults(func=cmd_load)

    sp = sub.add_parser("oracle-status", help="Oracle connection and stored graph")
    sp.set_defaults(func=cmd_oracle_status)

    sp = sub.add_parser("serve", parents=[retrieval], help="JSON-lines worker for the pi extension")
    sp.set_defaults(func=cmd_serve)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        status = args.func(args)
        sys.stdout.flush()
        return status
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:  # the reader, `head` say, has seen enough
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


if __name__ == "__main__":
    sys.exit(main())
