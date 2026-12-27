"""A git diff as graph nodes: what changed, what is gone, and who still uses it."""

from __future__ import annotations

import re
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ckg.graph.builder import CodeGraph
from ckg.graph.cache import cached_facts
from ckg.graph.discovery import is_source_path
from ckg.graph.facts import FileFacts, SymbolFacts
from ckg.graph.parser import Scanner
from ckg.graph.resolver import Resolver

_HUNK_RE = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# Outside functions these change nothing for whoever uses the file: blank lines,
# comments, imports and the lines an import statement continues on.
_TRIVIAL_RE = re.compile(
    r"\s*($|#|//|/?\*|import\b|from\b|export\b.*\bfrom\b|[\w$]+( as [\w$]+)?,?\s*$|[(){}\[\];,]+\s*$)"
)


@dataclass
class Change:
    """Node ids touched by a change."""

    files: list[str] = field(default_factory=list)
    symbols: list[str] = field(default_factory=list)
    # Files changed outside any symbol (a constant, say): whoever uses the file may notice
    whole: list[str] = field(default_factory=list)
    # Files whose syntax is broken now: nothing can be said about their symbols
    unparsed: list[str] = field(default_factory=list)
    # Files and symbols that existed before and no longer do → where they went, if known
    gone: dict[str, str] = field(default_factory=dict)
    # Nodes still using something gone → what they use, with the line
    broken: dict[str, dict[str, int]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.files or self.gone)


@dataclass
class _FileDiff:
    status: str  # A, M, D, R or T
    old: str
    new: str
    # (line number, text) on each side
    removed: list[tuple[int, str]] = field(default_factory=list)
    added: list[tuple[int, str]] = field(default_factory=list)


def _git(root: Path, *args: str) -> bytes:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot run git: {exc}") from exc
    if proc.returncode != 0:
        message = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ValueError(message[0] if message else f"git {args[0]} failed")
    return proc.stdout


def _decoded(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


def _diff(root: Path, rev: str) -> list[_FileDiff]:
    """The files that differ between ``rev`` and the working tree."""
    # The user's git configuration must not change the format.
    diff = "-c core.quotePath=false diff --relative --no-ext-diff --no-textconv --no-color --ignore-submodules -M".split()
    diff += ["--src-prefix=a/", "--dst-prefix=b/"]
    target = ("--end-of-options", rev, "--")
    fields = iter(_decoded(_git(root, *diff, "--name-status", "-z", *target)).split("\0"))
    files: list[_FileDiff] = []
    for status in fields:
        if status:
            old = next(fields)
            files.append(_FileDiff(status[0], old, next(fields) if status[0] in "RC" else old))
    # The patch lists the same files in the same order, so names need no parsing.
    # A file that became a symlink, or the reverse, has two entries there.
    order = iter([f for f in files for _ in range(2 if f.status == "T" else 1)])
    current = None
    old_line = new_line = 0
    for line in _decoded(_git(root, *diff, "-U0", *target)).split("\n"):
        if line.startswith("diff --git "):
            current = next(order, None)
        elif current is None:
            continue
        elif match := _HUNK_RE.match(line):
            old_line, new_line = int(match[1]), int(match[3])
        elif line.startswith("-") and old_line:
            current.removed.append((old_line, line[1:]))
            old_line += 1
        elif line.startswith("+") and new_line:
            current.added.append((new_line, line[1:]))
            new_line += 1
        if line.startswith("diff --git "):
            old_line = new_line = 0
    untracked = _decoded(_git(root, "ls-files", "-z", "--others", "--exclude-standard")).split("\0")
    files += [_FileDiff("A", rel, rel) for rel in untracked if rel]
    return [f for f in files if is_source_path(f.new) or is_source_path(f.old)]


def _innermost(info: FileFacts | None, line: int) -> str | None:
    """The symbol whose lines, decorators and overloads include ``line``."""
    around = [
        (b - a, name)
        for name, sym in (info.syms if info else {}).items()
        for a, b in sym.spans
        if a <= line <= b
    ]
    return min(around)[1] if around else None


def read_change(cg: CodeGraph, root: Path, rev: str) -> Change:
    """What differs between ``rev`` and the working tree, which ``cg`` describes.

    Raises ValueError when git cannot produce the diff.
    """
    if ".." in rev:
        raise ValueError(f"{rev} is a range; name the one commit to compare the working tree with")
    change = Change()
    diffs = _diff(root, rev)
    # The old text is read with the imports of both sides in view.
    known = sorted({*(f.removeprefix("file:") for f in cg.files), *(d.old for d in diffs)})
    scanner = Scanner(root, known, str(cg.meta.get("pkg_root") or root.name))
    before = _facts_before(scanner, root, rev, diffs)
    symbols: dict[str, None] = {}
    lost: dict[str, set[str]] = {}
    for diff in diffs:
        old = before.get(diff.old)
        file_id = f"file:{diff.new}"
        present = file_id in cg.nodes and diff.status != "D"
        new = scanner(diff.new) if present else None
        if new is not None:
            change.files.append(file_id)
            whole = diff.status == "A"
            for lines, info in ((diff.added, new), (diff.removed, old)):
                for line, text in lines:
                    name = _innermost(info, line)
                    if name in new.syms:
                        symbols[f"sym:{diff.new}::{name}"] = None
                    elif name is None and not _TRIVIAL_RE.match(text):
                        whole = True
            if whole:
                change.whole.append(file_id)
        if diff.old != diff.new or new is None:
            if f"file:{diff.old}" not in cg.nodes and is_source_path(diff.old) and diff.status != "A":
                change.gone[f"file:{diff.old}"] = file_id if new is not None else ""
                lost[diff.old] = _offered(old)
        elif not new.parsed:
            if old is not None and old.parsed:
                change.unparsed.append(file_id)
        elif missing := _offered(old) - _offered(new):
            lost[diff.old] = missing
    # What does not parse now has no symbols in the graph either.
    change.symbols = [s for s in symbols if s in cg.nodes]
    if lost:
        _find_broken(cg, root, scanner, before, lost, change)
    return change


# --------------------------------------------------------------------------- #
# What is gone
# --------------------------------------------------------------------------- #


def _facts_before(scanner: Scanner, root: Path, rev: str, diffs: list[_FileDiff]) -> dict[str, FileFacts]:
    """Facts of the changed files as they were at ``rev``."""
    out: dict[str, FileFacts] = {}
    with tempfile.TemporaryDirectory(prefix="ckg-") as tmp:
        for diff in diffs:
            if diff.status == "A" or not is_source_path(diff.old) or ".." in PurePosixPath(diff.old).parts:
                continue
            try:
                source = _git(root, "show", "--no-textconv", f"{rev}:./{diff.old}")
            except ValueError:
                continue
            copy = Path(tmp) / diff.old
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(source)
            out[diff.old] = scanner(diff.old, Path(tmp))
    return out


def _offered(info: FileFacts | None) -> set[str]:
    """Names a file defines, or passes on from others."""
    if info is None:
        return set()
    names = {*info.syms, *info.names, *info.modules, *info.external, *info.body.bound}
    return names | {f"* {source}" for source in info.stars}


# Base classes that add no methods worth mentioning.
_PLAIN_BASES = frozenset({"object", "Generic", "Protocol", "ABC", "NamedTuple", "TypedDict"})


def _still_there(resolver: Resolver, rel: str, member: str) -> bool:
    """Whether ``Class.member`` can still be reached: inherited, or assigned
    in the class body. A base class from elsewhere may have it too."""
    owner, _, name = member.rpartition(".")
    info = resolver.files[rel]
    cls = info.syms.get(owner)
    if cls is None or not cls.is_class:
        return False
    if name in cls.bound or resolver.method(f"sym:{rel}::{owner}", name):
        return True
    pending, seen = [f"sym:{rel}::{owner}"], set()
    while pending:
        class_id = pending.pop()
        if class_id in seen:
            continue
        seen.add(class_id)
        home, _, qual = class_id.removeprefix("sym:").partition("::")
        named = [b for b in resolver.files[home].syms[qual].bases if b.rpartition(".")[2] not in _PLAIN_BASES]
        known = resolver.bases(class_id)
        if len(known) < len(named):
            return True
        pending += known
    return False


def _find_broken(
    cg: CodeGraph,
    root: Path,
    scanner: Scanner,
    before: dict[str, FileFacts],
    lost: dict[str, set[str]],
    change: Change,
) -> None:
    """Resolve today's code against the definitions that went away."""
    present = [f.removeprefix("file:") for f in cg.files]
    facts = cached_facts(root)
    facts = {rel: facts.get(rel) or scanner(rel) for rel in present}
    # Imports of a file that is gone lead nowhere now: read them as they were.
    stems = set()
    for file_id in change.gone:
        path = PurePosixPath(file_id.removeprefix("file:"))
        stems.add(path.parent.name if path.stem in ("index", "__init__") else path.stem)
    if stems := {s for s in stems if s}:
        mention = re.compile(r"\b(?:" + "|".join(map(re.escape, sorted(stems))) + r")\b")
        for rel in present:
            try:
                text = (root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if mention.search(text):
                facts[rel] = scanner(rel)

    today = Resolver(facts)
    definitions: set[str] = set()
    stubs: dict[str, list[SymbolFacts]] = {}
    for rel, names in lost.items():
        old = before.get(rel) or FileFacts(rel=rel, text="")
        for name in names:
            if name.startswith("* "):  # everything a re-exported module offers
                source = facts.get(name[2:])
                passed = [q for q in source.syms if "." not in q and q[0] != "_"] if source else []
                stubs.setdefault(rel, []).extend(SymbolFacts(q, False, "") for q in passed)
                continue
            was = old.syms.get(name)
            if was is None:
                stubs.setdefault(rel, []).append(SymbolFacts(name, False, ""))
            elif not ("." in name and rel in facts and _still_there(today, rel, name)):
                kept = SymbolFacts(
                    name, was.is_class, "", owner=was.owner, bases=was.bases, returns=was.returns
                )
                stubs.setdefault(rel, []).append(kept)
                definitions.add(f"sym:{rel}::{name}")
    gone = set(change.gone)
    for rel, symbols in stubs.items():
        info = facts.setdefault(rel, FileFacts(rel=rel, text="", default=(before[rel].default)))
        offered = _offered(info)
        for sym in symbols:
            if sym.qual not in offered:
                info.syms[sym.qual] = sym
                gone.add(f"sym:{rel}::{sym.qual}")

    resolver = Resolver(facts)
    for rel in present:
        for user, target, line in _uses_of(resolver, facts[rel], gone):
            change.broken.setdefault(user, {}).setdefault(target, line)
    # A definition that went away is news by itself, an unused import is not.
    used = {target for uses in change.broken.values() for target in uses}
    change.gone |= dict.fromkeys(sorted(gone & (definitions | used) - change.gone.keys()), "")


def _uses_of(resolver: Resolver, info: FileFacts, gone: set[str]) -> Iterator[tuple[str, str, int]]:
    """(user, what it uses, line) for everything in ``gone`` that ``info`` uses."""
    file_id = f"file:{info.rel}"
    used: set[str] = set()
    for user, sym in [(file_id, info.body), *((f"sym:{info.rel}::{q}", s) for q, s in info.syms.items())]:
        found = [(resolver.call_target(info, sym, ref), line) for ref, line in sym.calls.items()]
        named: list[tuple[str | None, int]] = [
            (target[0], line) for target, line in found if target and target[1]
        ]
        named += [(resolver.use_target(info, sym, ref), line) for ref, line in sym.refs.items()]
        hits = [(t, n) for t, n in named if t is not None and t in gone and t != user]
        for hit, line in sorted(hits, key=lambda x: x[1]):
            used.add(hit)
            yield user, hit, line
    for name in info.names:
        source = resolver.export(info.rel, name)
        if source is not None and source in gone and source not in used:
            used.add(source)
            yield file_id, source, 0
    if not used:
        yield from ((file_id, f"file:{i}", 0) for i in info.imports if f"file:{i}" in gone)
