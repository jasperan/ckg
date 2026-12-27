"""On-disk graph cache, one directory per project below ``~/.cache/ckg``.

It lies outside the project on purpose: a repository cannot bring its own
graph along, a read-only checkout works, and nothing needs ignoring in git.

The cache records a fingerprint of the sources it was built from, so a reader
can tell when it has gone stale. Rebuilding can take seconds on a large
project, which is too long to block an agent prompt, so a stale cache is
still served while a detached process rebuilds it for the next prompt.

Rebuilds are incremental: per-file parse results live next to the graph,
keyed by path, size and mtime, and co-change counts are refreshed from the
last built git HEAD instead of re-reading the whole history.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ckg.graph.builder import CodeGraph, attach_indexes, validate_graph
from ckg.graph.discovery import resolution_files, source_files
from ckg.graph.facts import FileFacts, file_from_dict
from ckg.graph.history import CoEdits, detect_co_edits
from ckg.graph.parser import CACHE_VERSION, SCHEMA_VERSION, parse_tree_cached

CACHE_FILE = "code_graph.json"
PARSE_CACHE_FILE = "parse_cache.json"
BUILD_LOG = "build.log"
_LOCK_FILE = "build.lock"
_ROOT_FILE = "root"
# A build that has not finished after this long is assumed dead.
_LOCK_MAX_AGE_S = 15 * 60


class CacheNotWritten(OSError):
    """The graph was built but could not be stored; it is in ``graph``."""

    def __init__(self, error: OSError, graph: dict) -> None:
        super().__init__(error.errno, error.strerror, error.filename)
        self.graph = graph


def cache_home() -> Path:
    if explicit := os.environ.get("CKG_CACHE_DIR"):
        return Path(explicit)
    # Without a home directory (some containers) this is "~", which is not
    # writable below the root: graphs are then built in memory.
    return (
        Path(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache").replace("~", "/~", 1)) / "ckg"
    )


def cache_dir(root: Path) -> Path:
    """Where the project at ``root`` is cached. pi/extensions/ckg/project.ts
    computes the same path."""
    path = os.path.realpath(root)
    digest = hashlib.sha256(os.fsencode(path)).hexdigest()[:12]
    return cache_home() / f"{re.sub(r'[^A-Za-z0-9._-]', '_', os.path.basename(path))[:40]}-{digest}"


def cache_path(root: Path) -> Path:
    return cache_dir(root) / CACHE_FILE


def source_fingerprint(tree: Path, *, rels: list[str] | None = None) -> str:
    """Digest of the source files and the configuration that import resolution
    depends on (path, size, mtime), and the git HEAD.

    HEAD is part of it because co-change edges come from history: a commit
    changes them without touching any file's mtime.
    """
    digest = hashlib.sha1(usedforsecurity=False)
    for rel in (*(rels if rels is not None else source_files(tree)), *resolution_files(tree)):
        try:
            st = os.stat(f"{tree}/{rel}")
        except OSError:
            continue
        digest.update(f"{rel}\0{st.st_size}\0{st.st_mtime_ns}\n".encode("utf-8", "surrogateescape"))
    if head := _git_head(tree):
        digest.update(head.encode())
    return digest.hexdigest()


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as fh:
            # dumps, not dump: only dumps uses the C encoder for the whole document
            fh.write(json.dumps(data, separators=(",", ":"), ensure_ascii=False))
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_graph(path: Path, graph: dict) -> None:
    """Write the graph atomically, so a reader never sees a partial file."""
    _write_json_atomic(Path(path), graph)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8", errors="surrogateescape"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_graph(path: Path) -> dict:
    """Load and validate a graph file.

    Raises FileNotFoundError when absent and ValueError when it is not a
    usable ckg graph (corrupt JSON, wrong shape, or an older schema).
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8", errors="surrogateescape"))
    except json.JSONDecodeError as exc:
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


def _co_edits_from(table: object) -> CoEdits | None:
    """Co-change counts as stored by ``_co_edits_table``, or None if unusable."""
    try:
        pairs = {(str(a), str(b)): int(n) for a, b, n in table["pairs"]}  # type: ignore[index]
        commits = {str(f): int(n) for f, n in table["commits"].items()}  # type: ignore[index]
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return CoEdits(pairs, commits)


def _co_edits_table(co_edits: CoEdits) -> dict:
    return {"pairs": [[a, b, n] for (a, b), n in sorted(co_edits.pairs.items())], "commits": co_edits.commits}


def _refreshed_co_edits(tree: Path, prev_cache: dict | None, head: str | None, known: set[str]) -> CoEdits:
    """Co-change counts at ``head``, reading only the commits since the cached
    ones when history moved forward from there."""
    if prev_cache and prev_cache.get("v") == CACHE_VERSION and head:
        prev_head = prev_cache.get("head")
        cached = _co_edits_from(prev_cache.get("co_edits"))
        # A file created since then has history the cached table left out.
        if cached is not None and isinstance(prev_head, str) and known <= set(prev_cache.get("known", ())):
            if prev_head == head:
                return cached
            if _is_ancestor(tree, prev_head, head):
                return cached.merged(detect_co_edits(tree, since=prev_head, known_files=known))
    return detect_co_edits(tree, known_files=known)


def build_and_store(
    tree: Path, *, pkg_root: str, output: Path | None = None, semantic: bool = False, jobs: int = 1
) -> dict:
    """Build the graph for ``tree`` and write it to ``output`` (default: the cache).

    Raises CacheNotWritten, which carries the graph, when it cannot be stored.
    """
    tree = Path(tree)
    output = Path(output) if output else cache_path(tree)
    parse_cache_file = output.parent / PARSE_CACHE_FILE
    prev_cache = _read_json(parse_cache_file)
    rels = source_files(tree)
    head = _git_head(tree)
    # Taken before parsing: an edit made meanwhile leaves the graph stale, not wrong.
    fingerprint = source_fingerprint(tree, rels=rels)
    co_edits = _refreshed_co_edits(tree, prev_cache, head, set(rels))
    parsed = parse_tree_cached(
        tree, pkg_root=pkg_root, file_cache=prev_cache, co_edits=co_edits, rels=rels, jobs=jobs
    )
    graph = attach_indexes(parsed.graph, parsed.terms, semantic=semantic)
    graph["meta"]["fingerprint"] = fingerprint
    cache = {**parsed.cache, "head": head, "known": rels, "co_edits": _co_edits_table(co_edits)}
    try:
        write_graph(output, graph)
        _write_json_atomic(parse_cache_file, cache)
        if output == cache_path(tree):
            (output.parent / _ROOT_FILE).write_text(os.path.realpath(tree), errors="surrogateescape")
    except OSError as exc:
        raise CacheNotWritten(exc, graph) from exc
    _forget_deleted_projects(cache_home(), keep=output.parent)
    return graph


def _forget_deleted_projects(home: Path, *, keep: Path) -> None:
    """Remove the caches of projects that are no longer there."""
    try:
        entries = [e for e in home.iterdir() if e != keep and not e.is_symlink()]
    except OSError:
        return
    for entry in entries:
        try:
            root = (entry / _ROOT_FILE).read_text(errors="surrogateescape")
        except OSError:  # another user's, or not a project
            continue
        # An unmounted disk or an unreachable home is not a deleted project.
        if root and not os.path.exists(root) and os.path.isdir(os.path.dirname(root)):
            shutil.rmtree(entry, ignore_errors=True)


def cached_facts(tree: Path) -> dict[str, FileFacts]:
    """What every file of the project contributes, as of the last build."""
    entries = (_read_json(cache_dir(tree) / PARSE_CACHE_FILE) or {}).get("files")
    out = {}
    for rel, entry in entries.items() if isinstance(entries, dict) else ():
        try:
            out[rel] = file_from_dict(entry["info"])
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return out


def is_stale(meta: dict, tree: Path) -> bool:
    """Whether a graph with this ``meta`` was built from other sources than
    ``tree`` holds now, or by another version."""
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
        lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if lock.exists() and time.time() - lock.stat().st_mtime > _LOCK_MAX_AGE_S:
            lock.unlink()
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except OSError:  # includes FileExistsError: a build is in flight
        return False
    # -P and a neutral directory: nothing in the project may be imported.
    cmd = [sys.executable, "-P", "-m", "ckg", "build", os.path.abspath(tree), "--pkg-root", pkg_root]
    cmd += ["--output", os.path.abspath(output), "--quiet", "--lock", os.path.abspath(lock)]
    if semantic:
        cmd.append("--semantic")
    try:
        with open(output.parent / BUILD_LOG, "wb") as log:
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                cwd=output.parent,
                start_new_session=True,
                close_fds=True,
            )
    except OSError:
        lock.unlink(missing_ok=True)
        return False
    return True


class GraphMemo:
    """In-process cache of loaded graphs, keyed by path and file stamp."""

    def __init__(self) -> None:
        self._entries: dict[Path, tuple[tuple[int, int], CodeGraph]] = {}

    def get(self, path: Path) -> CodeGraph | None:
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
            graph = CodeGraph.trusted(read_graph(path))
        except (OSError, ValueError):
            self._entries.pop(path, None)
            return None
        self._entries[path] = (stamp, graph)
        return graph

    def put(self, path: Path, graph: CodeGraph) -> None:
        path = Path(path)
        try:
            st = path.stat()
        except OSError:
            self._entries.pop(path, None)
            return
        self._entries[path] = ((st.st_mtime_ns, st.st_size), graph)
