"""Files that change together, read from git history."""

from __future__ import annotations

import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from ckg.graph.discovery import is_source_path

# How far back to look. On the SWE-bench tuning split, going from 500 to 5,000
# commits took "is a test the fix touched among the top 5 co-edited tests" from
# 52% to 80%; reading 5,000 commits of Django takes half a second.
MAX_COMMITS = 5000
# A commit touching more files than this (renames, formatting sweeps) says
# nothing about which files belong together, and would add O(n^2) pairs.
MAX_FILES_PER_COMMIT = 10


@dataclass(slots=True)
class CoEdits:
    """``pairs`` maps (a, b) with a < b to the number of commits touching both;
    ``commits`` maps a file to the number of such small commits touching it."""

    pairs: dict[tuple[str, str], int] = field(default_factory=dict)
    commits: dict[str, int] = field(default_factory=dict)

    def merged(self, newer: CoEdits) -> CoEdits:
        return CoEdits(
            dict(Counter(self.pairs) + Counter(newer.pairs)),
            dict(Counter(self.commits) + Counter(newer.commits)),
        )

    def restricted(self, known: set[str]) -> CoEdits:
        return CoEdits(
            {(a, b): n for (a, b), n in self.pairs.items() if a in known and b in known},
            {f: n for f, n in self.commits.items() if f in known},
        )


def detect_co_edits(
    tree: Path,
    max_commits: int = MAX_COMMITS,
    *,
    known_files: set[str] | None = None,
    max_files_per_commit: int = MAX_FILES_PER_COMMIT,
    since: str | None = None,
) -> CoEdits:
    """Count which source files changed in the same commits.

    Paths are relative to ``tree``, so they line up with the file nodes even
    when ``tree`` is a sub-directory of the repository. Bulk commits and the
    root commit (the initial import) are skipped. When ``known_files`` is
    given, only those paths count. With ``since``, only commits after that
    revision are scanned (incremental refresh of a cached table).
    """
    if since is not None and not re.fullmatch(r"[0-9a-fA-F]{4,64}", since):
        return CoEdits()
    cmd = ["git", "-C", str(tree), "-c", "core.quotePath=false", "log", f"--max-count={max_commits}"]
    cmd += ["--no-merges", "--relative", "--name-only", "--pretty=format:%x00%P"]
    if since:
        cmd.append(f"{since}..HEAD")
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=120)
    except (subprocess.TimeoutExpired, OSError):
        return CoEdits()
    if result.returncode != 0:
        return CoEdits()

    pairs: Counter[tuple[str, str]] = Counter()
    commits: Counter[str] = Counter()
    for block in result.stdout.decode("utf-8", "surrogateescape").split("\0")[1:]:
        parents, _, names = block.partition("\n")
        if not parents.strip():
            continue
        touched = {line for line in names.split("\n") if line and line[0] != '"' and is_source_path(line)}
        if len(touched) > max_files_per_commit:  # counted before dropping files that are gone since
            continue
        ordered = sorted(
            p for p in touched if (p in known_files if known_files is not None else (tree / p).exists())
        )
        commits.update(ordered)
        for i, a in enumerate(ordered):
            for b in ordered[i + 1 :]:
                pairs[(a, b)] += 1
    return CoEdits(dict(pairs), dict(commits))
