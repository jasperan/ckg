"""On-disk graph cache: ``<project>/.ckg/code_graph.json``.

The cache records a fingerprint of the sources it was built from, so a reader
can tell when it has gone stale. Rebuilding can take seconds on a large
project, which is too long to block an agent prompt, so a stale cache is
still served while a detached process rebuilds it for the next prompt.

Rebuilds are incremental: per-file parse results live in
``<cache dir>/parse_cache.json`` keyed by path, size and mtime, and co-edit
edges are refreshed from the last built git HEAD instead of re-reading the
whole history.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ckg.graph.builder import attach_indexes, validate_graph
from ckg.graph.parser import (
    CACHE_VERSION,
    SCHEMA_VERSION,
    _detect_co_edits,
    _iter_source_files,
    _rel,
    parse_tree_cached,
)

CACHE_DIR = ".ckg"
CACHE_FILE = "code_graph.json"
PARSE_CACHE_FILE = "parse_cache.json"
_LOCK_FILE = "build.lock"
# A build that has not finished after this long is assumed dead.
_LOCK_MAX_AGE_S = 15 * 60


def cache_path(root: Path) -> Path:
    return Path(root) / CACHE_DIR / CACHE_FILE


def source_fingerprint(tree: Path, *, paths: list[Path] | None = None) -> str:
    """Digest of the source files (path, size, mtime) and the git HEAD.

    HEAD is part of it because co-edit edges come from history: a commit
    changes them without touching any file's mtime.
    """
    digest = hashlib.sha1(usedforsecurity=False)
    for path in paths if paths is not None else _iter_source_files(tree):
        try:
            st = path.stat()
        except OSError:
            continue
        digest.update(f"{path.relative_to(tree).as_posix()}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
    head = _git_head(tree)
    if head:
        digest.update(head.encode())
    return digest.hexdigest()


def _ensure_cache_dir(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ignore = path.parent / ".gitignore"
    if path.parent.name == CACHE_DIR and not ignore.exists():
        ignore.write_text("*\n")


def _write_json_atomic(path: Path, data: dict) -> None:
    _ensure_cache_dir(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"), ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_graph(path: Path, graph: dict) -> None:
    """Write the graph atomically, so a reader never sees a partial file.

    A ``.ckg`` directory created here gets a ``.gitignore`` covering itself:
    the cache belongs to the machine, not to the repository.
    """
    _write_json_atomic(Path(path), graph)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_graph(path: Path) -> dict:
    """Load and validate a graph file.

    Raises FileNotFoundError when absent and ValueError when it is not a
    usable ckg graph (corrupt JSON, wrong shape, or an older schema).
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid ckg graph: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ValueError(f"invalid ckg graph: {exc}") from exc
    return validate_graph(data)


def _git_head(tree: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(tree), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _is_ancestor(tree: Path, old: str, new: str) -> bool:
    try:
        result = subprocess.run(
            ["git", "-C", str(tree), "merge-base", "--is-ancestor", old, new],
            capture_output=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0


def _cached_co_edits(
    tree: Path, prev_cache: dict | None, head: str | None, known: set[str], pkg_root: str
) -> dict[tuple[str, str], int] | None:
    """Co-edit edges for the current HEAD, or None when a full scan is needed.

    An unchanged HEAD reuses the cached table; a descendant HEAD only scans
    the commits since the cached one and merges the new pairs in.
    """
    if not prev_cache or prev_cache.get("v") != CACHE_VERSION:
        return None
    if prev_cache.get("pkg_root") != pkg_root:
        return None
    prev_head = prev_cache.get("head")
    raw = prev_cache.get("co_edits")
    if not isinstance(prev_head, str) or not isinstance(raw, list) or not head:
        return None
    edges: dict[tuple[str, str], int] = {}
    for item in raw:
        if (
            isinstance(item, list)
            and len(item) == 3
            and isinstance(item[0], str)
            and isinstance(item[1], str)
            and isinstance(item[2], int)
            and item[2] > 0
        ):
            a, b, count = item
            if a in known and b in known:
                edges[(a, b)] = count
    if prev_head == head:
        return edges
    if not _is_ancestor(tree, prev_head, head):
        return None
    for pair, count in _detect_co_edits(tree, since=prev_head, known_files=known).items():
        edges[pair] = edges.get(pair, 0) + count
    return edges


def build_and_store(tree: Path, *, pkg_root: str, output: Path | None = None, semantic: bool = False) -> dict:
    """Build the graph for ``tree`` and write it to ``output`` (default: the cache)."""
    tree = Path(tree)
    output = Path(output) if output else cache_path(tree)
    parse_cache_file = output.parent / PARSE_CACHE_FILE
    prev_cache = _read_json(parse_cache_file)
    paths = _iter_source_files(tree)
    rels = [_rel(tree, p) for p in paths]
    known = set(rels)
    head = _git_head(tree)
    co_edits = _cached_co_edits(tree, prev_cache, head, known, pkg_root)
    if co_edits is None:
        co_edits = _detect_co_edits(tree, known_files=known)
    graph, file_cache = parse_tree_cached(
        tree,
        pkg_root=pkg_root,
        file_cache=prev_cache,
        co_edits=co_edits,
        paths=paths,
    )
    attach_indexes(graph, semantic=semantic)
    graph["meta"]["fingerprint"] = source_fingerprint(tree, paths=paths)
    write_graph(output, graph)
    file_cache["head"] = head
    file_cache["co_edits"] = [[a, b, count] for (a, b), count in sorted(co_edits.items())]
    _write_json_atomic(parse_cache_file, file_cache)
    return graph


def is_stale(graph: dict, tree: Path) -> bool:
    meta = graph.get("meta", {})
    return meta.get("schema") != SCHEMA_VERSION or meta.get("fingerprint") != source_fingerprint(Path(tree))


def spawn_background_build(
    tree: Path, *, pkg_root: str, output: Path | None = None, semantic: bool = False
) -> bool:
    """Start a detached ``ckg build`` for ``tree`` unless one is already running.

    Returns True when a build was started. The lock file is removed by the
    build itself; one left behind by a killed build expires after 15 minutes.
    """
    tree = Path(tree)
    output = Path(output) if output else cache_path(tree)
    lock = output.parent / _LOCK_FILE
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        if lock.exists() and time.time() - lock.stat().st_mtime > _LOCK_MAX_AGE_S:
            lock.unlink()
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except OSError:  # includes FileExistsError: a build is in flight
        return False
    cmd = [
        sys.executable,
        "-m",
        "ckg.cli.main",
        "build",
        str(tree),
        "--pkg-root",
        pkg_root,
        "--output",
        str(output),
        "--quiet",
        "--lock",
        str(lock),
    ]
    if semantic:
        cmd.append("--semantic")
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        lock.unlink(missing_ok=True)
        return False
    return True


class GraphMemo:
    """In-process cache of validated graphs, keyed by path and file stamp."""

    def __init__(self) -> None:
        self._entries: dict[Path, tuple[tuple[int, int], dict]] = {}

    def get(self, path: Path) -> dict | None:
        path = Path(path)
        try:
            st = path.stat()
        except OSError:
            self._entries.pop(path, None)
            return None
        stamp = (st.st_mtime_ns, st.st_size)
        entry = self._entries.get(path)
        if entry is not None and entry[0] == stamp:
            return entry[1]
        try:
            graph = read_graph(path)
        except (OSError, ValueError):
            self._entries.pop(path, None)
            return None
        self._entries[path] = (stamp, graph)
        return graph

    def put(self, path: Path, graph: dict) -> None:
        path = Path(path)
        try:
            st = path.stat()
        except OSError:
            self._entries.pop(path, None)
            return
        self._entries[path] = ((st.st_mtime_ns, st.st_size), graph)
