"""Render the structure map an agent receives.

Everything shown comes from the repository (paths, docstrings), from a graph
file someone may have committed, or from the prompt itself, so every value is
reduced to one bounded line without markdown structure.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence

from ckg.graph.builder import CodeGraph, Link
from ckg.graph.discovery import is_test_path, language_label

DEFAULT_MAX_TOKENS = 1200
_CHARS_PER_TOKEN = 4  # close enough for paths and signatures, and needs no tokenizer
_TEXT_MAX = 110
_SIGNATURE_MAX = 140
_PATH_MAX = 200
_STRIP = {ord(c): None for c in "`*#[]<>|"}


def _one_line(value: object) -> str:
    """Text without line breaks, control or invisible characters."""
    text = str(value)
    if not text.isprintable():  # rare, and the check is cheap
        text = "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c for c in text)
    return " ".join(text.split())


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def plain(value: object, limit: int) -> str:
    """Untrusted text as one bounded line without markdown structure, so it
    cannot open headings, rules or fences."""
    text = _one_line(value).translate(_STRIP)
    while "---" in text:
        text = text.replace("---", "-")
    return _clip(text, limit)


def code(value: object, limit: int) -> str:
    """Untrusted text for the inside of a code span, where markdown is inert:
    one bounded line, complete except for backticks."""
    return _clip(_one_line(value).replace("`", ""), limit)


def signature_of(cg: CodeGraph, symbol_id: str) -> str:
    """Signature of a symbol under its qualified name."""
    node = cg.nodes.get(symbol_id, {})
    qualified = symbol_id.split("::", 1)[-1]
    name = qualified.rsplit(".", 1)[-1]
    signature = str(node.get("signature") or "")
    if name != qualified:
        # The last word before the parameters: ``async def sync`` holds "sync" once.
        head, bracket, rest = signature.partition("(")
        found = list(re.finditer(rf"(?<![\w$#.]){re.escape(name)}(?![\w$])", head))
        if found:
            signature = head[: found[-1].start()] + qualified + head[found[-1].end() :] + bracket + rest
    return code(signature or qualified, _SIGNATURE_MAX)


def path_of(file_id: str) -> str:
    return code(file_id.removeprefix("file:"), _PATH_MAX)


def _file_line(cg: CodeGraph, file_id: str) -> str:
    node = cg.nodes.get(file_id, {})
    path = path_of(file_id)
    text = plain(node.get("text", ""), _TEXT_MAX)
    label = language_label(str(node.get("lang", "python")))
    # A file without a description carries a generated one that repeats its path.
    if not text or text.startswith((f"{label} module ", f"{label} source ")):
        return f"- `{path}`"
    return f"- `{path}` — {text}"


def _symbol_line(cg: CodeGraph, symbol_id: str) -> str:
    line = cg.nodes.get(symbol_id, {}).get("line")
    where = f"L{line} " if line else ""
    return f"    - {where}`{signature_of(cg, symbol_id)}`"


def relation(link: Link, target: str) -> str:
    """How a file relates to ``target``, most specific reasons first."""
    reasons = []
    if link.calls:
        reasons.append("calls")
    elif link.imports:
        reasons.append("imports")
    if link.called_by:
        reasons.append("called by")
    elif link.imported_by:
        reasons.append("imported by")
    if link.co_edits > 1:
        reasons.append(f"changed {link.co_edits}× with")
    elif link.co_edits and not reasons:
        reasons.append("changed with")
    return f"{', '.join(reasons)} {target}" if reasons else ""


def _short(file_id: str) -> str:
    """Last two components of a path: enough next to the full paths above."""
    return "/".join(path_of(file_id).split("/")[-2:])


def _connected(
    cg: CodeGraph, anchors: Sequence[str], scores: Mapping[str, float], shown: set[str]
) -> list[str]:
    """Files next to the anchors, most relevant first."""
    near = {f for a in anchors for f in cg.links.get(a, {})} - shown
    strength = {
        f: scores.get(f, 0.0) + 0.3 * max(cg.co_edit_affinity(a, f) for a in anchors)
        for f in near
        if not is_test_path(f.removeprefix("file:"))
    }
    return sorted(strength, key=lambda f: (-strength[f], f))


def _reason(cg: CodeGraph, file_id: str, anchors: Sequence[str]) -> str:
    links = [(a, link) for a in anchors if (link := cg.links.get(file_id, {}).get(a)) is not None]
    return "; ".join(filter(None, (relation(link, _short(a)) for a, link in links[:2])))


def render_structure_map(
    anchors: Sequence[str],
    graph: dict | CodeGraph,
    *,
    scores: Mapping[str, float] | None = None,
    symbols: Mapping[str, Sequence[str]] | None = None,
    tests: Sequence[tuple[str, str]] = (),
    max_connected: int = 8,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> str:
    """Render the map as markdown, within about ``max_tokens`` tokens.

    Args:
        anchors: Ids of the files the task is about, best first.
        graph: The code graph.
        scores: Relevance per file id, to order the connected files.
        symbols: Symbols to list under each anchor, best first.
        tests: Tests likely to cover the change, with the reason.
        max_connected: Maximum number of connected files.
        max_tokens: Budget. Paths come first: symbols are dropped before
            files, and connected files before anchors.
    """
    cg = CodeGraph.of(graph)
    scores, symbols = scores or {}, symbols or {}
    shown = {*anchors, *(t for t, _ in tests)}
    connected = _connected(cg, anchors, scores, shown)[:max_connected]

    # (priority, section, order, text): the budget is spent by priority, the
    # map is printed by section.
    rows: list[tuple[int, int, int, str]] = []
    order = 0
    for rank, anchor in enumerate(anchors):
        rows.append((0, 0, order, _file_line(cg, anchor)))
        order += 1
        for i, symbol in enumerate(symbols.get(anchor, ())):
            rows.append((1 + i + rank // 3, 0, order, _symbol_line(cg, symbol)))
            order += 1
    for i, (test, why) in enumerate(tests):
        rows.append((1 + i // 2, 2, i, f"- `{path_of(test)}` ({why})"))
    for i, file_id in enumerate(connected):
        why = _reason(cg, file_id, anchors)
        rows.append((1 + i // 2, 1, i, _file_line(cg, file_id) + (f" ({why})" if why else "")))

    headings = ("### Start here", "### Connected files", "### Tests")
    budget = max_tokens * _CHARS_PER_TOKEN - sum(len(h) + 2 for h in headings)
    kept = []
    for row in sorted(rows):
        if len(row[3]) + 1 > budget:
            break
        budget -= len(row[3]) + 1
        kept.append(row)
    parts: list[str] = []
    for section, heading in enumerate(headings):
        lines = [text for _, s, _, text in sorted(kept, key=lambda r: (r[1], r[2])) if s == section]
        if lines:
            parts += ["", heading, "", *lines]
    return "\n".join(parts[1:])
