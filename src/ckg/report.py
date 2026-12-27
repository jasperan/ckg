"""Text reports about known code: a change's impact, a symbol's callers.

Shared by the command line and the MCP server, so people and agents read the
same thing.
"""

from __future__ import annotations

from pathlib import Path

from ckg.change import Change, read_change
from ckg.graph.builder import CodeGraph
from ckg.graph.discovery import is_test_path
from ckg.graph.structure_map import code, path_of, signature_of
from ckg.retrieval.lexical import document_of, symbol_name
from ckg.retrieval.related import Impact, impact, tests_to_run


class UnknownName(ValueError):
    """A file, symbol or revision that does not exist."""


_MAX_USERS = 15
_MAX_INDIRECT = 10


# --------------------------------------------------------------------------- #
# From names and diffs to nodes
# --------------------------------------------------------------------------- #


def _in_tests(node_id: str) -> bool:
    return is_test_path(document_of(node_id).removeprefix("file:"))


def find_symbols(cg: CodeGraph, name: str) -> list[str]:
    """Symbols called ``name``: ``path::Qual.name``, ``Qual.name`` or a bare
    name, falling back to a case-insensitive match and to inherited members."""
    if f"sym:{name}" in cg.nodes:
        return [f"sym:{name}"]
    symbols = [n for n in cg.nodes if n.startswith("sym:")]
    qualified = {s: s.split("::", 1)[-1] for s in symbols}
    path, _, wanted = name.rpartition("::")
    if path:
        qualified = {s: q for s, q in qualified.items() if document_of(s).endswith(path)}
    for fold in (str, str.lower):
        target = fold(wanted)
        found = [
            s
            for s, q in qualified.items()
            if fold(q) == target or fold(q).endswith("." + target) or fold(symbol_name(s)) == target
        ]
        if found:
            # Module-level definitions first, tests last.
            return sorted(
                found,
                key=lambda s: (
                    _in_tests(s),
                    qualified[s].count("."),
                    s,
                ),
            )
    owner, _, member = wanted.rpartition(".")
    return _inherited(cg, find_symbols(cg, f"{path}::{owner}" if path else owner), member) if owner else []


def _inherited(cg: CodeGraph, classes: list[str], member: str) -> list[str]:
    """``member`` of the nearest base class defining it, for each of ``classes``."""
    out: dict[str, None] = {}
    for cls in classes:
        level = [cls]
        for _ in range(8):
            level = [base for c in level for base in cg.bases.get(c, ())]
            found = [f"{base}.{member}" for base in level if f"{base}.{member}" in cg.nodes]
            if found or not level:
                out.update(dict.fromkeys(found[:1]))
                break
    return list(out)


def find_file(cg: CodeGraph, root: Path, name: str) -> str | None:
    """File node for a path given relative to the current directory or root."""
    for base in (Path.cwd(), root):
        try:
            rel = (base / name).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            continue
        if f"file:{rel}" in cg.nodes:
            return f"file:{rel}"
    return None


def resolve_change(
    graph: CodeGraph, root: Path, *, files: list[str], symbols: list[str], since: str | None
) -> Change:
    """The change named by the caller, or taken from the git diff.

    Raises UnknownName for a name the graph does not know.
    """
    if not files and not symbols:
        try:
            return read_change(graph, root, since or "HEAD")
        except ValueError as exc:
            raise UnknownName(f"Cannot read the changes: {exc}") from exc
    change = Change()
    for name in files:
        file_id = find_file(graph, root, name)
        if file_id is None:
            raise UnknownName(f"{name} is not a source file in the graph.")
        change.whole.append(file_id)
    for name in symbols:
        found = find_symbols(graph, name)
        if not found:
            raise UnknownName(
                f"No function, method or class called {name!r} in the graph. "
                "Functions inside other functions count as part of those."
            )
        change.symbols += found
    change.symbols = list(dict.fromkeys(change.symbols))
    change.files = list(dict.fromkeys([*change.whole, *map(document_of, change.symbols)]))
    return change


def impact_report(
    graph: CodeGraph, root: Path, *, files: list[str], symbols: list[str], since: str | None
) -> str:
    change = resolve_change(graph, root, files=files, symbols=symbols, since=since)
    if not change:
        return no_change(since)
    return render_impact(graph, impact(graph, change))


def no_change(since: str | None) -> str:
    return f"No source file differs from {since or 'HEAD'}."


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def location(cg: CodeGraph, node_id: str) -> str:
    path = path_of(document_of(node_id))
    line = cg.nodes.get(node_id, {}).get("line")
    return f"{path}:{line}" if line else path


def _name(node_id: str) -> str:
    return code(node_id.split("::", 1)[-1], 120) if node_id.startswith("sym:") else path_of(node_id)


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _rows(title: str, rows: list[tuple[str, str]], total: int | None = None) -> list[str]:
    if not rows:
        return []
    width = min(max(len(left) for left, _ in rows), 72)
    out = ["", title, *(f"  {left:<{width}}  {right}".rstrip() for left, right in rows)]
    if total is not None and total > len(rows):
        out.append(f"  … {total - len(rows)} more")
    return out


def _site(cg: CodeGraph, user: str, named: str) -> str:
    """Where ``user`` calls ``named``, or where it is defined."""
    line = cg.uses.get((user, named), (True, 0))[1]
    return f"{path_of(document_of(user))}:{line}" if line else location(cg, user)


def render_impact(cg: CodeGraph, found: Impact) -> str:
    """An ``Impact`` as plain text."""
    change = found.change
    files = [path_of(f) for f in change.files if f not in change.gone.values()]
    for was, now in change.gone.items():
        if was.startswith("file:"):
            files.append(f"{path_of(was)} → {path_of(now)}" if now else f"{path_of(was)} (deleted)")
    out = ["Change: " + _listed(files, 5)]
    if change.symbols:
        out.append("        " + _listed([_name(s) for s in change.symbols], 8))
    if change.unparsed:
        out.append(
            "        does not parse, so its symbols are unknown: "
            + _listed([path_of(f) for f in change.unparsed], 5)
        )
    moved = {was.removeprefix("file:") for was in change.gone if was.startswith("file:")}
    removed = [
        s
        for s in change.gone
        if s.startswith("sym:")
        and document_of(s).removeprefix("file:") not in moved
        and not ("." in s.partition("::")[2] and s.rpartition(".")[0] in change.gone)
    ]
    if removed:
        out.append("        removed: " + _listed([_name(s) for s in removed], 8))

    rows = []
    for user, uses in sorted(change.broken.items(), key=lambda kv: (_in_tests(kv[0]), kv[0])):
        for target, line in uses.items():
            path = path_of(document_of(user))
            verb = f"{_name(user)} uses" if user.startswith("sym:") else "uses" if line else "imports"
            home = path_of(document_of(target))
            what = (
                f"{_name(target)}, gone from {home}"
                if target.startswith("sym:")
                else f"{home}, which is gone"
            )
            rows.append((f"{path}:{line}" if line else path, f"{verb} {what}"))
    out += _rows("Broken: still using what is gone", rows[:_MAX_USERS], len(rows))

    users = sorted(found.users.items(), key=lambda kv: (_in_tests(kv[0]), -len(kv[1]), kv[0]))
    rows = [(_site(cg, user, named[0]), _uses(cg, user, named)) for user, named in users[:_MAX_USERS]]
    out += _rows(f"Used by ({_plural(len(users), 'place')})", rows, len(users))

    indirect = sorted(found.indirect.items())
    out += _rows(
        f"Reached through those ({_plural(len(indirect), 'file')})",
        [(path_of(f), f"through {_name(via)}") for f, via in indirect[:_MAX_INDIRECT]],
        len(indirect),
    )
    out += _rows(
        "Often changed together",
        [
            (path_of(c.file), f"in {c.shared} of {_plural(c.commits, 'commit')} to {path_of(c.source)}")
            for c in found.co_changed
        ],
    )
    out += _rows("Tests to run", [(path_of(test), why) for test, why in tests_to_run(cg, found)])
    if not (rows or indirect or change.broken):
        out += ["", "No caller or importer found in the code ckg can see."]
    return "\n".join(out)


def _listed(names: list[str], limit: int) -> str:
    return ", ".join(names[:limit]) + (f" and {len(names) - limit} more" if len(names) > limit else "")


def _uses(cg: CodeGraph, user: str, named: list[str]) -> str:
    """``f uses g``, with how sure that is."""
    what = _listed([_name(n) for n in named], 3)
    if user.startswith("sym:") and any(cg.overrides.get(user) == n for n in named):
        return f"{_name(user)} overrides {what}"
    calls = [cg.uses[user, n][0] for n in named if (user, n) in cg.uses]
    verb = "imports" if user.startswith("file:") and not calls else "uses"
    if calls and not any(calls):
        verb = "possibly uses"
    return f"{_name(user)} {verb} {what}" if user.startswith("sym:") else f"{verb} {what}"


def _use(cg: CodeGraph, user: str, symbol: str, named: str) -> str:
    certain, _ = cg.uses.get((user, named), (True, 0))
    if user.startswith("file:"):
        text = "uses it" if (user, named) in cg.uses else "imports it"
    elif cg.overrides.get(user) == named:
        text = f"{_name(user)} overrides it"
    else:
        text = _name(user) if named == symbol else f"{_name(user)}, as {_name(named)}"
    return text if certain else f"{text} (possibly)"


def render_symbol(cg: CodeGraph, symbols: list[str], *, limit: int = 5) -> str:
    """Definition, callers and callees of each symbol, as plain text."""
    out: list[str] = []
    for symbol in symbols[:limit]:
        node = cg.nodes[symbol]
        if out:
            out.append("")
        out.append(f"{location(cg, symbol)}  {signature_of(cg, symbol)}")
        if node.get("doc"):
            out.append(f"  {code(node['doc'], 200)}")
        if again := [f"L{a}" for a, _ in node.get("more", [])]:
            out.append("  also defined at " + _listed(again, 8))
        users = sorted(cg.users(symbol).items(), key=lambda kv: (_in_tests(kv[0]), kv[0]))
        callees = sorted(cg.callees.get(symbol, []))
        out += _rows(
            f"Used by ({len(users)})",
            [(_site(cg, user, named), _use(cg, user, symbol, named)) for user, named in users[:_MAX_USERS]],
            len(users),
        )
        out += _rows(
            f"Calls ({len(callees)})",
            [(location(cg, c), _name(c)) for c in callees[:_MAX_USERS]],
            len(callees),
        )
    if len(symbols) > limit:
        out += ["", f"… and {len(symbols) - limit} more with this name; use path::Name to pick one."]
    return "\n".join(out)
