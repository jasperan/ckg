"""Find the project a command runs in and load its graph, fresh enough."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from ckg.graph.builder import CodeGraph
from ckg.graph.cache import (
    CACHE_FILE,
    CacheNotWritten,
    GraphMemo,
    build_and_store,
    cache_path,
    is_stale,
    read_graph,
    spawn_background_build,
)
from ckg.graph.parser import SCHEMA_VERSION

REFRESH_MODES = ("auto", "sync", "background")
_MANIFESTS = ("pyproject.toml", "package.json")


def home() -> Path | None:
    """The home directory; a container user may have none."""
    try:
        return Path.home()
    except RuntimeError:
        return None


def detect_project(cwd: Path | None = None) -> Path | None:
    """The project root at or above ``cwd``.

    That is the git work tree, so that a package of a monorepo sees the code
    using it, or without git the nearest directory with a pyproject.toml or
    package.json. The home directory, the temporary directory and the
    filesystem root never count: a dotfiles repository or a stray package.json
    there would turn everything below into one "project".
    """
    cwd = Path(cwd) if cwd else Path.cwd()
    shared = (home(), Path(tempfile.gettempdir()))
    nearest = None
    for parent in [cwd, *cwd.parents]:
        if parent in shared or parent == parent.parent:
            break
        if (parent / ".git").exists():  # a file in worktrees and submodules
            return parent
        if nearest is None and any((parent / marker).exists() for marker in _MANIFESTS):
            nearest = parent
    return nearest


def default_jobs() -> int:
    """Processes for parsing a large tree; more than 8 stops paying off."""
    return min(8, os.cpu_count() or 1)


def load_project_graph(
    root: Path,
    *,
    refresh: str = "auto",
    cache_dir: Path | None = None,
    memo: GraphMemo | None = None,
    semantic: bool = False,
    jobs: int = 1,
) -> CodeGraph | None:
    """The project's graph, built or refreshed according to ``refresh``.

    auto        missing → build now; stale → use it, rebuild in the background
    sync        missing or stale → build now
    background  never build in this process: a missing graph yields None and
                a background build, a stale one is used and rebuilt behind it
    """
    if refresh not in REFRESH_MODES:
        raise ValueError(f"refresh must be one of {REFRESH_MODES}, got {refresh!r}")
    root = Path(root)
    path = cache_dir / CACHE_FILE if cache_dir else cache_path(root)
    graph: CodeGraph | None
    if memo is not None:
        graph = memo.get(path)
    else:
        try:
            graph = CodeGraph.trusted(read_graph(path))
        except (OSError, ValueError):  # absent, unreadable or not a ckg graph
            graph = None
    pkg_root = (graph.meta.get("pkg_root") if graph else None) or root.name
    if graph is not None and graph.meta.get("schema") != SCHEMA_VERSION:
        graph = None  # written by another version

    if graph is not None and not is_stale(graph.meta, root):
        return graph
    if refresh == "background" or (graph is not None and refresh == "auto"):
        spawn_background_build(root, pkg_root=pkg_root, output=path, semantic=semantic)
        return graph
    try:
        fresh = CodeGraph.trusted(
            build_and_store(root, pkg_root=pkg_root, output=path, semantic=semantic, jobs=jobs)
        )
    except CacheNotWritten as exc:
        print(f"warning: cannot write the cache, every call builds the graph again: {exc}", file=sys.stderr)
        return CodeGraph.trusted(exc.graph)
    if memo is not None:
        memo.put(path, fresh)
    return fresh
