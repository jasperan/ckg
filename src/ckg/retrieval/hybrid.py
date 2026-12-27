"""Hybrid retrieval: what the query says, adjusted by how the code is connected.

1. Every file is scored lexically (``lexical``). The best few are the
   *anchors*. A query that names nothing in the code has none, and gets no
   results: an arbitrary answer would be noise.
2. The dependency neighbourhood of the anchors is matched by Oracle PGQ when a
   database is configured, in memory otherwise.
3. Personalized PageRank restarted at the lexical matches spreads some of
   their score to the files connected to them.

Usage:
    from ckg.retrieval import hybrid_retrieve
    results = hybrid_retrieve(query, graph)
"""

from __future__ import annotations

import re
from collections import deque
from pathlib import Path

import numpy as np

from ckg.graph.builder import CodeGraph
from ckg.retrieval.lexical import Query, document_of, symbol_name
from ckg.retrieval.pagerank import edge_arrays, power_iteration
from ckg.retrieval.semantic import semantic_seeds
from ckg.retrieval.symbols import favor_linked, rank_symbols
from ckg.text import count_tokens

# Share of the final score that comes from the graph, relative to a best
# lexical score of 1. Chosen on the SWE-bench tuning split.
GRAPH_WEIGHT = 0.4
RESTART_FILES = 30
DAMPING = 0.5
# An anchor scores at least this fraction of the best file.
_ANCHOR_FLOOR = 0.35


def hybrid_retrieve(
    query: str,
    graph: dict | CodeGraph,
    *,
    root: Path | None = None,
    mem=None,
    domain: str | None = None,
    k_anchor: int = 5,
    hops: int = 2,
    top_k: int = 10,
    max_symbols: int = 5,
    graph_name: str = "ckg_code_graph",
    semantic: bool | None = None,
) -> dict:
    """Rank the files a task is about.

    Args:
        query: Task description, issue text or prompt. The first line weighs most.
        graph: A graph dict from ``build_graph``, or a ``CodeGraph``.
        root: Project directory. With it, symbols are ranked by what their
            bodies say; without it, by name and signature only.
        mem: Optional live Oracle handle (``connect_pgq``) for PGQ matching.
        domain: Domain for PGQ scoping (required if mem is provided).
        k_anchor: Maximum number of anchor files.
        hops: How far from the anchors the graph is followed.
        top_k: Number of results to return.
        max_symbols: Symbols listed per result.
        graph_name: Oracle PGQ property graph name.
        semantic: Whether to fall back to the graph's embedding index when the
            query names nothing. None uses the index when the graph has one.

    Returns:
        dict with:
          - results: [{node_id, score, text, symbols: [{node_id, name, line, text}]}],
            best first; the best score is about 1
          - anchors: ids of the files the query talks about, best first
          - anchor_labels: their paths
          - file_scores: {file_id: score} for every file with a score
          - symbol_scores: {sym_id: score} for the symbols of the results
          - semantic: True when the anchors came from the embedding index
          - method: "pgq", "memory", or "memory (...)" with the reason
    """
    cg = CodeGraph.of(graph)
    parsed = Query(query)
    index = cg.lexical
    lexical = index.score(parsed, cg.definitions)
    order = np.argsort(-lexical, kind="stable")
    semantic_used = False
    if not index.is_about(parsed, order[:5].tolist(), cg.definitions, lambda i: _defined_words(cg, i)):
        lexical = np.zeros(len(index.documents))
        if semantic is not False and cg.sem:
            seeds = semantic_seeds(query, cg.nodes, cg.sem, k=k_anchor)
            position = {d: i for i, d in enumerate(index.documents)}
            for node_id, score in seeds.items():
                i = position[document_of(node_id)]
                lexical[i] = max(lexical[i], score)
            semantic_used = bool(seeds)
        order = np.argsort(-lexical, kind="stable")

    best = float(lexical[order[0]]) if len(order) else 0.0
    anchors = [
        index.documents[i]
        for i in order[: max(k_anchor, 0)]
        if lexical[i] > 0 and lexical[i] >= _ANCHOR_FLOOR * best
    ]
    if not anchors:
        return {
            "results": [],
            "anchors": [],
            "anchor_labels": [],
            "file_scores": {},
            "symbol_scores": {},
            "semantic": False,
            "method": "memory (no match)",
        }

    reach, method = _reach(cg, anchors, hops=hops, mem=mem, domain=domain, graph_name=graph_name)
    scores = lexical + GRAPH_WEIGHT * _graph_scores(cg, index, lexical, order, reach)
    ranked = [int(i) for i in np.argsort(-scores, kind="stable") if scores[i] > 0]
    if semantic_used:
        method = f"{method}, semantic"

    top = [index.documents[i] for i in ranked[: max(top_k, 0)]]
    symbols = [rank_symbols(cg, parsed, document, root=root) for document in top]
    symbols[:3] = favor_linked(cg, symbols[:3])
    symbol_scores: dict[str, float] = {}
    results = []
    for i, document, listed in zip(ranked, top, symbols, strict=False):
        found = listed[: max(max_symbols, 0)]
        symbol_scores.update(found)
        results.append(
            {
                "node_id": document,
                "score": round(float(scores[i]), 4),
                "text": cg.text(document),
                "symbols": [
                    {
                        "node_id": s,
                        "name": s.split("::", 1)[-1],
                        "line": cg.nodes[s].get("line", 0),
                        "text": cg.text(s),
                    }
                    for s, _ in found
                ],
            }
        )
    return {
        "results": results,
        "anchors": anchors,
        "anchor_labels": [label(a) for a in anchors],
        "file_scores": {index.documents[i]: float(scores[i]) for i in ranked},
        "symbol_scores": symbol_scores,
        "semantic": semantic_used,
        "method": method,
    }


def _defined_words(cg: CodeGraph, document: int) -> set[str]:
    symbols = cg.symbols.get(cg.lexical.documents[document], ())
    return {token for s in symbols for token in count_tokens(symbol_name(s))}


def _graph_scores(
    cg: CodeGraph, index, lexical: np.ndarray, order: np.ndarray, reach: set[str]
) -> np.ndarray:
    """PageRank restarted at the best lexical matches, over the files in
    ``reach``; the best file scores 1. Priors apply here too, so a test does
    not come back through the graph."""
    n = len(index.documents)
    restart = np.zeros(n)
    top = order[:RESTART_FILES]
    restart[top] = np.maximum(lexical[top], 0.0) ** 2
    restart /= restart.sum()
    position = {d: i for i, d in enumerate(index.documents) if d in reach}
    edges = []
    for a, targets in cg.links.items():
        if (i := position.get(a)) is None:
            continue
        for b, link in targets.items():
            if (j := position.get(b)) is None:
                continue
            if link.imports:
                edges.append((i, j, "import", link.imports))
            if link.calls:
                edges.append((i, j, "call", link.calls))
            if link.co_edits and i < j:
                edges.append((i, j, "co_edit", link.co_edits))
    rank = power_iteration(*edge_arrays(edges), restart, alpha=DAMPING, iters=20) * index.priors
    best = rank.max()
    return rank / best if best > 0 else rank


def _reach(
    cg: CodeGraph, anchors: list[str], *, hops: int, mem, domain, graph_name: str
) -> tuple[set[str], str]:
    """Files within ``hops`` edges of the anchors, and how they were found."""
    method = "memory"
    if mem is not None and domain is not None:
        try:
            from ckg.storage.oracle_pgq import match_neighborhood_bulk

            matched = match_neighborhood_bulk(
                mem, anchors=anchors, domain=domain, hops=hops, graph_name=graph_name
            )
            return {*anchors, *(document_of(row["neighbor"]) for row in matched)}, "pgq"
        except Exception as exc:  # PGQ unavailable: fall back to memory, and say why
            method = f"memory (pgq unavailable: {_reason(exc)})"
    return neighborhood(cg, anchors, hops=hops), method


def neighborhood(cg: CodeGraph, files: list[str], *, hops: int) -> set[str]:
    """``files`` and everything within ``hops`` file-level links of them."""
    seen = set(files)
    queue = deque((f, 0) for f in files)
    while queue:
        current, depth = queue.popleft()
        if depth < hops:
            for other in cg.links.get(current, ()):
                if other not in seen:
                    seen.add(other)
                    queue.append((other, depth + 1))
    return seen


def _reason(exc: Exception) -> str:
    """One short line saying why PGQ was not used, with a hint when the cause
    is a missing graph rather than a missing database."""
    text = str(exc)
    ora = re.search(r"ORA-(\d+): ([^\n]+)", text)
    if ora:
        hint = ora.group(2).strip()[:60]
        if ora.group(1) in ("00942", "40434", "00904"):  # table / graph / column missing
            return f"{hint}; run 'ckg load' to store the graph"
        return hint
    return ((text.splitlines() or [type(exc).__name__])[0] or type(exc).__name__)[:60]


def label(node_id: str) -> str:
    """How a node is shown: a file's path, or ``path::Symbol``."""
    return node_id.removeprefix("file:").removeprefix("sym:")
