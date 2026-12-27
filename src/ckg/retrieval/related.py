"""What belongs with a set of files: the tests that cover them, the files that
usually change with them, and the code that depends on them.

Text search cannot answer these. On the SWE-bench tuning split, given only
which files a fix changed, ``related_tests`` puts a test the fix touched in
its first five for 87% of the instances; matching file names manages 62%.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

from ckg.change import Change
from ckg.graph.builder import CodeGraph, Link
from ckg.graph.discovery import is_runnable_test, is_test_path
from ckg.graph.structure_map import code, path_of, relation
from ckg.retrieval.lexical import Query, document_of, symbol_name

# Weights of the evidence that a test covers a file, each normalised to its
# best candidate. Without a query, history carries the decision; with one,
# what the test says does.
_HISTORY, _USE, _CONVENTION, _INDIRECT = 1.0, 1.0, 0.3, 0.1
_HISTORY_WITH_TEXT, _USE_WITH_TEXT, _CONVENTION_WITH_TEXT, _INDIRECT_WITH_TEXT = 0.5, 0.25, 0.25, 0.05
_PATH_NOISE = frozenset(
    {"", "test", "tests", "src", "lib", "init", "spec", "index", "py", "ts", "js", "tsx", "jsx"}
)
# Files that changed together once may have done so by accident.
_MIN_CO_EDITS = 2
# Path similarity below this is noise.
_MIN_SIMILARITY = 0.2


def _is_test(document: str) -> bool:
    return is_test_path(document.removeprefix("file:"))


def _path_parts(document: str) -> frozenset[str]:
    return frozenset(re.split(r"[/_.\-]", document.removeprefix("file:").lower())) - _PATH_NOISE


def _normalised(scores: dict[str, float]) -> dict[str, float]:
    best = max(scores.values(), default=0.0)
    return {k: v / best for k, v in scores.items()} if best > 0 else {}


class Cover(NamedTuple):
    """A test file and why it is taken to cover some files."""

    test: str
    link: Link = Link()  # its strongest direct link to one of them; empty when there is none
    through: str | None = None  # a file it uses that uses one of them
    note: str = ""  # another reason, stronger than these

    @property
    def is_guess(self) -> bool:
        """Whether nothing but its name speaks for it."""
        return not (self.note or self.through or relation(self.link, ""))

    def reason(self, target: str) -> str:
        if self.note:
            return self.note
        direct = relation(self.link, target)
        if direct:
            return direct
        return f"through {path_of(self.through)}" if self.through else "similar path"


def _family(cg: CodeGraph, document: str) -> str:
    lang = str(cg.nodes[document].get("lang", ""))
    return "script" if lang in ("typescript", "javascript") else lang


def _similar_paths(cg: CodeGraph, sources: Mapping[str, float], tests: list[str]) -> dict[str, float]:
    """Tests of the same language named like a source, by cosine similarity of
    their paths. A part shared by many paths, such as the package name, says little."""
    paths = {f: _path_parts(f) for f in cg.files}
    spread = Counter(part for parts in paths.values() for part in parts)
    rarity = {part: math.log(1 + len(paths) / n) ** 2 for part, n in spread.items()}
    norm = {f: math.sqrt(sum(rarity[p] for p in paths[f])) for f in (*tests, *sources) if f in paths}
    out: dict[str, float] = {}
    for test in tests:
        score = 0.0
        for source, weight in sources.items():
            shared = paths[test] & paths.get(source, frozenset())
            if shared and _family(cg, test) == _family(cg, source):
                score += weight * sum(rarity[p] for p in shared) / (norm[test] * norm[source])
        if score > _MIN_SIMILARITY * sum(sources.values()):
            out[test] = score
    return out


def related_tests(
    cg: CodeGraph, sources: Mapping[str, float], *, query: Query | None = None, limit: int = 5
) -> list[Cover]:
    """Test files most likely to cover ``sources`` (file id → weight), best first."""
    history: dict[str, float] = {}
    use: dict[str, float] = {}
    strongest: dict[str, Link] = {}
    tests = [f for f in cg.files if is_runnable_test(f.removeprefix("file:")) and f not in sources]
    if not tests:  # a layout the conventions do not know
        tests = [f for f in cg.files if _is_test(f) and f not in sources]
    candidates = set(tests)
    for source, weight in sources.items():
        for other, link in cg.links.get(source, {}).items():
            if other not in candidates:
                continue
            history[other] = history.get(other, 0.0) + weight * cg.co_edit_affinity(source, other)
            used = 0.5 * bool(link.imported_by) + (1 + math.log(link.called_by) if link.called_by else 0.0)
            use[other] = use.get(other, 0.0) + weight * used
            seen_from_test = cg.links[other][source]
            known = strongest.get(other)
            if known is None or (seen_from_test.co_edits, seen_from_test.calls) > (
                known.co_edits,
                known.calls,
            ):
                strongest[other] = seen_from_test

    convention = _similar_paths(cg, sources, tests)

    through: dict[str, str] = {}
    indirect: dict[str, float] = {}
    for source, weight in sources.items():
        for user, link in cg.links.get(source, {}).items():
            if user in sources or _is_test(user) or not (link.imported_by or link.called_by):
                continue
            for other, onward in cg.links[user].items():
                if (onward.imported_by or onward.called_by) and other in candidates:
                    through.setdefault(other, user)
                    indirect[other] = max(indirect.get(other, 0.0), weight)
    signals = [(_HISTORY, history), (_USE, use), (_CONVENTION, convention), (_INDIRECT, indirect)]
    if query is not None:
        text = dict(zip(cg.lexical.documents, cg.lexical.text_scores(query).tolist(), strict=True))
        signals = [
            (1.0, {t: text.get(t, 0.0) for t in tests}),
            (_HISTORY_WITH_TEXT, history),
            (_USE_WITH_TEXT, use),
            (_CONVENTION_WITH_TEXT, convention),
            (_INDIRECT_WITH_TEXT, indirect),
        ]
    total: dict[str, float] = {}
    for weight, scores in signals:
        for test, score in _normalised(scores).items():
            total[test] = total.get(test, 0.0) + weight * score
    ranked = sorted((t for t in total if total[t] > 0), key=lambda t: (-total[t], t))
    return [Cover(t, strongest.get(t, Link()), through.get(t)) for t in ranked[:limit]]


class CoChange(NamedTuple):
    """``file`` changed in ``shared`` of the ``commits`` commits to ``source``."""

    file: str
    source: str
    shared: int
    commits: int

    @property
    def share(self) -> float:
        return self.shared / self.commits


@dataclass
class Impact:
    """What a change may affect."""

    change: Change
    # Direct users of what changed: node id → the nodes they name; for a changed
    # override that is the base class method
    users: dict[str, list[str]] = field(default_factory=dict)
    # Files that depend on the change only through others: file id → the node in between
    indirect: dict[str, str] = field(default_factory=dict)
    co_changed: list[CoChange] = field(default_factory=list)
    tests: list[Cover] = field(default_factory=list)


# Calls followed beyond the direct users of a changed symbol.
_INDIRECT_DEPTH = 3
# A file that joined fewer of the commits to a changed file is not worth a line.
_MIN_CO_CHANGE_SHARE = 0.1


def impact(cg: CodeGraph, change: Change, *, max_tests: int = 5, max_co_changed: int = 6) -> Impact:
    """Who uses the changed symbols, or the files changed as a whole; what
    changes along with them; and the tests to run."""
    out = Impact(change)
    changed = set(change.files)
    _symbol_users(cg, out)
    _file_users(cg, out)

    together: dict[str, CoChange] = {}
    for source in change.files:
        commits = cg.nodes[source].get("commits", 0)
        for other, link in cg.links.get(source, {}).items():
            if other in changed or _is_test(other) or link.co_edits < _MIN_CO_EDITS:
                continue
            found = CoChange(other, source, link.co_edits, max(commits, link.co_edits))
            if found.share >= _MIN_CO_CHANGE_SHARE and (
                other not in together or found.share > together[other].share
            ):
                together[other] = found
    out.co_changed = sorted(together.values(), key=lambda c: (-c.share, -c.shared, c.file))[:max_co_changed]

    tests = [Cover(f, note="changed") for f in change.files if is_runnable_test(f.removeprefix("file:"))]
    for user in change.broken:
        home = document_of(user)
        if is_runnable_test(home.removeprefix("file:")) and all(t.test != home for t in tests):
            tests.append(Cover(home, note="uses something that is gone"))
    # The names involved tell apart the tests of one large file.
    names = [symbol_name(s) for s in (*change.symbols, *out.users) if s.startswith("sym:")]
    query = Query(" ".join(names)) if change.symbols and names else None
    sources = {f: 1.0 for f in change.files if not is_runnable_test(f.removeprefix("file:"))}
    if sources and len(tests) < max_tests:
        known = {t.test for t in tests}
        tests += [
            t
            for t in related_tests(cg, sources, query=query, limit=max_tests + len(known))
            if t.test not in known
        ]
    out.tests = tests[: max(max_tests, len([t for t in tests if t.note]))]
    return out


def _symbol_users(cg: CodeGraph, out: Impact) -> None:
    changed = set(out.change.symbols)
    for symbol in out.change.symbols:
        for user, named in cg.users(symbol).items():
            uses = (
                out.users.setdefault(user, []) if user not in changed and user != document_of(symbol) else []
            )
            if named not in uses:
                uses.append(named)
    direct = {document_of(u) for u in out.users} | set(out.change.files)
    seen = changed | set(out.users)
    frontier = sorted(u for u in out.users if u.startswith("sym:"))
    for _ in range(_INDIRECT_DEPTH):
        reached = []
        for node in frontier:
            for user, used in cg.users(node).items():
                if user not in seen and cg.uses.get((user, used), (True, 0))[0]:
                    seen.add(user)
                    if (home := document_of(user)) not in direct and not _is_test(home):
                        out.indirect.setdefault(home, node)
                    if user.startswith("sym:"):
                        reached.append(user)
        frontier = reached


def _file_users(cg: CodeGraph, out: Impact) -> None:
    changed = set(out.change.files)
    named = {document_of(user) for user in out.users}
    users: dict[str, list[str]] = {}
    for source in out.change.whole:
        for other, link in cg.links.get(source, {}).items():
            if other not in changed and other not in named and (link.imported_by or link.called_by):
                users.setdefault(other, []).append(source)
    for user in sorted(users):
        for other, link in cg.links.get(user, {}).items():
            if (link.imported_by or link.called_by) and not {other} & (users.keys() | changed | named):
                if not _is_test(other):
                    out.indirect.setdefault(other, user)
    out.users.update(users)


def tests_to_run(cg: CodeGraph, found: Impact) -> list[tuple[str, str]]:
    """The tests to run and why, naming what each of them touches: the changed
    symbol when it uses that, else the changed files. A test that only has a
    similar path is left out when others have better reasons."""
    sources = [f for f in found.change.files if not is_runnable_test(f.removeprefix("file:"))]
    target = path_of(sources[0]) if len(sources) == 1 else "the changed files"
    named: dict[str, dict[str, None]] = {}
    for user, symbols in found.users.items():
        named.setdefault(document_of(user), {}).update(dict.fromkeys(map(_plain_name, symbols)))
    rows = []
    for cover in found.tests:
        if cover.is_guess and not all(t.is_guess for t in found.tests):
            continue
        why = cover.reason(target)
        uses = [n for n in named.get(cover.test, ()) if n]
        if uses and not cover.note:
            why = f"uses {uses[0]}" + (
                f", changed {cover.link.co_edits}× with {target}" if cover.link.co_edits > 1 else ""
            )
        rows.append((cover.test, why))
    return rows


def _plain_name(node_id: str) -> str:
    return code(node_id.partition("::")[2], 120)
