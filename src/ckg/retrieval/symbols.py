"""Which definitions inside a file a query is about."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from ckg.graph.builder import CodeGraph
from ckg.graph.discovery import MAX_FILE_BYTES
from ckg.retrieval.lexical import Query, symbol_name
from ckg.text import count_tokens

# Evidence that a query is about a symbol. On the SWE-bench tuning split, given
# a file the fix changed, a changed function is among the first three for 65%.
_NAME = 3.0
_DESCRIPTION = 1.0
_BODY = 4.0
# Multiplier when the query quotes the symbol's name.
_EXACT = 3.0
# Share of the best score a symbol gains by calling, or being called by, the best
# symbols of a better file. Neutral on the tuning split; it lists the caller of a
# likely culprit where a function that shares words with the task would stand.
_LINKED = 0.5


def _source_lines(root: Path | None, document: str) -> list[str]:
    if root is None or not document.startswith("file:"):
        return []
    path = Path(root) / document.removeprefix("file:")
    try:
        # The graph file may come from anywhere; do not follow it out of the project.
        if not path.resolve().is_relative_to(Path(root).resolve()) or path.stat().st_size > MAX_FILE_BYTES:
            return []
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, ValueError):
        return []


def rank_symbols(
    cg: CodeGraph, query: Query, document: str, *, root: Path | None = None
) -> list[tuple[str, float]]:
    """Symbols of ``document`` that match the query, best first.

    A token counts most in a symbol's name, less in its signature and
    description, and by saturated frequency in its body. A method is preferred
    to the class around it unless the query names the class.
    """
    symbols = cg.symbols.get(document, [])
    if not symbols:
        return []
    lines = _source_lines(root, document)
    line_tokens: list[Counter[str]] | None = None
    if lines:
        wanted = query.weights.keys()
        line_tokens = [Counter({t: n for t, n in count_tokens(x).items() if t in wanted}) for x in lines]
    rarity = {t: w * cg.lexical.rarity(t) for t, w in query.weights.items()}
    owners = {s.rsplit(".", 1)[0] for s in symbols if "." in s.split("::", 1)[-1]}

    scored: list[tuple[str, float]] = []
    for symbol in symbols:
        node = cg.nodes[symbol]
        name = symbol_name(symbol)
        name_tokens = count_tokens(name)
        description = count_tokens(node.get("text", ""))
        body: Counter[str] = Counter()
        start, end = node.get("line", 0), node.get("end", 0)
        if line_tokens is not None and start and symbol not in owners:
            for tokens in line_tokens[start - 1 : end]:
                body.update(tokens)
        score = 0.0
        for token, weight in rarity.items():
            if token in name_tokens:
                score += _NAME * weight
            elif token in description:
                score += _DESCRIPTION * weight
            if n := body.get(token):
                score += _BODY * weight * n / (n + 1.0)
        if name in query.identifiers:
            score *= _EXACT
        if score > 0:
            scored.append((symbol, score))
    scored.sort(key=lambda item: (-item[1], cg.nodes[item[0]].get("line", 0), item[0]))
    return scored


def favor_linked(cg: CodeGraph, ranked: list[list[tuple[str, float]]]) -> list[list[tuple[str, float]]]:
    """Move up symbols that call, or are called by, the best symbols of a
    better file: the caller of a likely culprit matters more than a function
    that merely shares words with the task.

    ``ranked`` holds the result of ``rank_symbols`` for each file, best first.
    """
    linked: dict[str, float] = {}
    out = []
    for symbols in ranked:
        bonus = _LINKED * symbols[0][1] if symbols else 0.0
        moved = [(s, score + bonus * linked.get(s, 0.0)) for s, score in symbols]
        moved.sort(key=lambda item: (-item[1], cg.nodes[item[0]].get("line", 0), item[0]))
        out.append(moved)
        for symbol, score in symbols[:5]:
            for other in (*cg.users(symbol), *cg.callees.get(symbol, ())):
                linked[other] = max(linked.get(other, 0.0), score / symbols[0][1])
    return out
