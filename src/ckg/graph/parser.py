"""Source tree → code graph.

Walks the project's files, scans each one into ``FileFacts`` (``python``,
``typescript``), resolves imports and calls between them (``resolver``), adds
co-change edges from git (``history``), and returns the graph as a dict.

Edge kinds:
  contains — file contains a symbol (file → sym)
  import   — file A imports file B, or a symbol of B by name (file → sym)
  call     — symbol A calls symbol B, first at ``line``; the source is a file
             for calls made at module level
  possible_call — the same, when the type of the receiver is not visible and B
             is the only method of that name within reach
  reference — symbol A names symbol B without calling it: passes a function,
             reads a property, checks against a class
  extends  — class A inherits from class B
  override — method A replaces method B of a base class
  co_edit  — two files changed in the same commit (stored once, a < b;
             ``weight`` is the number of such commits)
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from ckg.graph.discovery import (
    MAX_FILE_BYTES,
    PARSED_LANGUAGES,
    language_label,
    language_of,
    source_files,
)
from ckg.graph.facts import FileFacts, file_from_dict, file_to_dict
from ckg.graph.history import CoEdits, detect_co_edits
from ckg.graph.python import ModuleIndex, scan_python
from ckg.graph.resolver import Resolver
from ckg.graph.typescript import ScriptIndex, scan_typescript
from ckg.text import count_tokens

SCHEMA_VERSION = 8
CACHE_VERSION = 6

# Below this many files to scan, starting worker processes costs more than it saves.
_PARALLEL_MIN_FILES = 200


@dataclass(slots=True)
class ParseResult:
    graph: dict
    cache: dict
    # file id → token frequencies, input of the lexical index
    terms: dict[str, dict[str, int]]


class Scanner:
    """Scans one file of a tree; built once per process."""

    def __init__(self, tree: Path, rels: list[str], pkg_root: str) -> None:
        self.tree = tree
        self.modules = ModuleIndex([r for r in rels if language_of(r) == "python"], pkg_root)
        self.scripts = ScriptIndex(tree, [r for r in rels if language_of(r) in ("typescript", "javascript")])

    def __call__(self, rel: str, tree: Path | None = None) -> FileFacts:
        """Facts of ``rel``, read below ``tree`` when its text lies elsewhere."""
        path = (tree or self.tree) / rel
        language = language_of(rel)
        if language == "python":
            return scan_python(path, rel, self.modules)
        if language in PARSED_LANGUAGES:
            return scan_typescript(path, rel, self.scripts)
        return _scan_text(path, rel)


def _scan_text(path: Path, rel: str) -> FileFacts:
    """A file in a language without a parser: findable by content only."""
    info = FileFacts(rel=rel, text=f"{language_label(language_of(rel))} source {rel}")
    try:
        if path.stat().st_size <= MAX_FILE_BYTES:
            info.terms = dict(count_tokens(path.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        pass
    return info


_worker: Scanner | None = None


def _start_worker(tree: Path, rels: list[str], pkg_root: str) -> None:
    global _worker
    _worker = Scanner(tree, rels, pkg_root)


def _scan_in_worker(rel: str) -> FileFacts:
    assert _worker is not None
    return _worker(rel)


def _scan_all(
    scanner: Scanner, todo: list[str], rels: list[str], pkg_root: str, jobs: int
) -> Iterable[FileFacts]:
    if jobs > 1 and len(todo) >= _PARALLEL_MIN_FILES:
        with ProcessPoolExecutor(
            min(jobs, len(todo) // 50), initializer=_start_worker, initargs=(scanner.tree, rels, pkg_root)
        ) as pool:
            yield from pool.map(_scan_in_worker, todo, chunksize=16)
    else:
        yield from map(scanner, todo)


def _reusable_entries(cache: object, key: list) -> dict:
    """Cached per-file entries, when module resolution would come out the same."""
    if not isinstance(cache, dict) or cache.get("v") != CACHE_VERSION or cache.get("key") != key:
        return {}
    entries = cache.get("files")
    return entries if isinstance(entries, dict) else {}


def _reuse(entry: object, rel: str, stamp: list[int]) -> FileFacts | None:
    if not isinstance(entry, dict) or entry.get("stamp") != stamp:
        return None
    try:
        info = file_from_dict(entry["info"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return info if info.rel == rel else None


def parse_tree_cached(
    tree: Path,
    *,
    pkg_root: str,
    file_cache: dict | None = None,
    co_edits: CoEdits | None = None,
    rels: list[str] | None = None,
    jobs: int = 1,
) -> ParseResult:
    """Parse a source tree, reusing per-file results from ``file_cache``.

    Entries are keyed by relative path plus (size, mtime_ns). When the file
    set, ``pkg_root`` or the import aliases change, the whole cache is ignored,
    because imports of unchanged files may resolve differently. ``jobs`` > 1
    scans large trees in that many processes.
    """
    tree = Path(tree)
    if not tree.is_dir():
        raise FileNotFoundError(f"Source tree not found: {tree}")

    stamps: dict[str, list[int]] = {}
    for rel in rels if rels is not None else source_files(tree):
        try:
            st = os.stat(f"{tree}/{rel}")
        except OSError:
            continue
        stamps[rel] = [st.st_size, st.st_mtime_ns]
    rels = list(stamps)
    scanner = Scanner(tree, rels, pkg_root)
    # Through JSON types only, so that a key read back from disk compares equal.
    key = [pkg_root, rels, _plain(scanner.scripts.signature())]
    entries = _reusable_entries(file_cache, key)

    files: dict[str, FileFacts | None] = {
        rel: _reuse(entries.get(rel), rel, stamp) for rel, stamp in stamps.items()
    }
    new_entries = {rel: entries[rel] for rel, info in files.items() if info is not None}
    todo = [rel for rel, info in files.items() if info is None]
    for info in _scan_all(scanner, todo, rels, pkg_root, jobs):
        files[info.rel] = info
        new_entries[info.rel] = {"stamp": stamps[info.rel], "info": file_to_dict(info)}

    facts = {rel: info for rel, info in files.items() if info is not None}
    if co_edits is None:
        co_edits = detect_co_edits(tree, known_files=set(facts))
    return ParseResult(
        graph=_assemble(facts, co_edits.restricted(set(facts)), pkg_root),
        cache={"v": CACHE_VERSION, "key": key, "files": new_entries},
        terms={f"file:{rel}": info.terms for rel, info in facts.items()},
    )


def _plain(value: object) -> object:
    return [_plain(v) for v in value] if isinstance(value, (list, tuple)) else value


def _assemble(files: dict[str, FileFacts], co_edits: CoEdits, pkg_root: str) -> dict:
    """Nodes and edges from the facts of every file."""
    nodes: dict[str, dict] = {}
    edges: list[dict] = []
    for rel, info in files.items():
        file_id = f"file:{rel}"
        node: dict = {"id": file_id, "kind": "file", "text": info.text, "lang": language_of(rel)}
        if commits := co_edits.commits.get(rel):
            node["commits"] = commits
        nodes[file_id] = node
        for qual, sym in info.syms.items():
            sid = f"sym:{rel}::{qual}"
            node = {"id": sid, "kind": "sym", "text": sym.text}
            if sym.line > 0:
                node["line"], node["end"] = sym.line, max(sym.line, sym.end)
            if sym.signature:
                node["signature"] = sym.signature
            if sym.more:
                node["more"] = sym.more
            if sym.doc:
                node["doc"] = sym.doc
            nodes[sid] = node
            edges.append({"src": file_id, "dst": sid, "kind": "contains"})

    resolver = Resolver(files)
    calls: dict[tuple[str, str], tuple[bool, int]] = {}  # (certain, -line): the best evidence wins
    references: dict[tuple[str, str], int] = {}
    inherits: list[dict] = []
    for rel, info in files.items():
        file_id = f"file:{rel}"
        targets = [f"file:{imported}" for imported in info.imports]
        # ``from m import f`` depends on f itself, not only on m
        targets += filter(None, (resolver.export(rel, name) for name in info.names))
        edges += [{"src": file_id, "dst": dst, "kind": "import"} for dst in sorted(set(targets))]
        for qual, sym in info.syms.items():
            sid = f"sym:{rel}::{qual}"
            for base in resolver.bases(sid):
                inherits.append({"src": sid, "dst": base, "kind": "extends"})
            if sym.owner and not sym.is_class:
                replaced = resolver.inherited(f"sym:{rel}::{sym.owner}", qual.rsplit(".", 1)[1])
                if replaced:
                    inherits.append({"src": sid, "dst": replaced, "kind": "override"})
        for caller, sym in [(file_id, info.body), *((f"sym:{rel}::{q}", s) for q, s in info.syms.items())]:
            for ref, line in sym.calls.items():
                found = resolver.call_target(info, sym, ref)
                if found is not None and found[0] != caller:
                    key = (caller, found[0])
                    calls[key] = max(calls.get(key, (False, -line)), (found[1], -line))
            for ref, line in sym.refs.items():
                target = resolver.use_target(info, sym, ref)
                if target is not None and target != caller:
                    references[caller, target] = min(references.get((caller, target), line), line)
    edges += [
        {"src": src, "dst": dst, "kind": "call" if certain else "possible_call", "line": -line}
        for (src, dst), (certain, line) in sorted(calls.items())
        if certain or (src, dst) not in references
    ]
    edges += [
        {"src": src, "dst": dst, "kind": "reference", "line": line}
        for (src, dst), line in sorted(references.items())
        if not calls.get((src, dst), (False,))[0]
    ]
    edges += inherits
    edges += [
        {"src": f"file:{a}", "dst": f"file:{b}", "kind": "co_edit", "weight": count}
        for (a, b), count in sorted(co_edits.pairs.items())
    ]
    return {
        "nodes": nodes,
        "edges": edges,
        "meta": {
            "schema": SCHEMA_VERSION,
            "n_files": len(files),
            "n_nodes": len(nodes),
            "n_edges": len(edges),
            "pkg_root": pkg_root,
            "languages": sorted({language_of(rel) for rel in files}),
        },
    }


def parse_tree(tree: Path, *, pkg_root: str, co_edits: CoEdits | None = None) -> dict:
    """Parse a source tree into a code graph.

    Args:
        tree: Root of the project or package to parse.
        pkg_root: Import name of ``tree`` when it is itself a Python package
            (``import pkg_root.mod`` then resolves to ``tree/mod.py``).
        co_edits: Precomputed co-change counts; read from git when omitted.

    Returns:
        dict with keys:
          - nodes: {node_id: {id, kind, text[, line, end, signature, doc, lang, commits]}}
          - edges: list of {src, dst, kind[, weight, line]}
          - meta: {schema, n_files, n_nodes, n_edges, pkg_root, languages}

    Raises:
        FileNotFoundError: if tree is not a directory.
    """
    return parse_tree_cached(tree, pkg_root=pkg_root, co_edits=co_edits).graph
