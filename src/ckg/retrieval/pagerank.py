"""Personalized PageRank for code graphs, sparse, in NumPy.

Lexical ranking says which files a query talks about; PageRank restarted at
those files says what is structurally close to them.

Relevance has to travel against an edge as well as along it — the callers of
a function matter when it changes, and a matched symbol should lift the file
that contains it — so every edge is walked in both directions, with a weight
per edge kind and direction.
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np

# (weight along the edge, weight against it)
EDGE_WEIGHTS: dict[str, tuple[float, float]] = {
    "contains": (0.5, 1.0),  # file → symbol; a symbol speaks strongly for its file
    "import": (1.0, 0.5),  # importer → imported
    "call": (1.0, 0.7),  # caller → callee
    "co_edit": (1.0, 1.0),  # undirected
}
_DEFAULT_WEIGHT = (1.0, 0.5)
# Files that changed together five times are not five times as related as a
# pair that did once.
_MAX_EDGE_MULTIPLIER = 3.0


def power_iteration(
    src: np.ndarray,
    dst: np.ndarray,
    weight: np.ndarray,
    restart: np.ndarray,
    *,
    alpha: float,
    iters: int = 50,
    tol: float = 1e-9,
) -> np.ndarray:
    """Personalized PageRank over weighted directed edges.

    ``restart`` sums to 1. The walk follows an edge with probability ``alpha``
    and jumps back to ``restart`` otherwise; a node without outgoing edges
    always jumps back. The result is a probability distribution.
    """
    n = len(restart)
    out_weight = np.bincount(src, weights=weight, minlength=n)
    dangling = out_weight == 0.0
    transition = weight / out_weight[src] if len(weight) else weight
    rank = restart.copy()
    for _ in range(iters):
        spread = np.bincount(dst, weights=rank[src] * transition, minlength=n)
        updated = alpha * (spread + rank[dangling].sum() * restart) + (1.0 - alpha) * restart
        moved = np.abs(updated - rank).sum()
        rank = updated
        if moved < tol:
            break
    return rank


def edge_arrays(edges: Iterable[tuple[int, int, str, float]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(source, target, kind, count) edges as arrays, each walked both ways."""
    src: list[int] = []
    dst: list[int] = []
    weights: list[float] = []
    for a, b, kind, count in edges:
        forward, backward = EDGE_WEIGHTS.get(kind, _DEFAULT_WEIGHT)
        scale = min(float(count), _MAX_EDGE_MULTIPLIER)
        src += (a, b)
        dst += (b, a)
        weights += (forward * scale, backward * scale)
    return np.array(src, dtype=np.intp), np.array(dst, dtype=np.intp), np.array(weights, dtype=np.float64)


def personalized_pagerank(
    graph: dict,
    seed_weights: dict,
    *,
    alpha: float = 0.85,
    iters: int = 50,
    tol: float = 1e-9,
) -> dict:
    """Compute Personalized PageRank over a graph.

    Args:
        graph: A dict with "nodes" (dict of id→node) and "edges" (list of
            {src, dst, kind[, weight]}).
        seed_weights: {node_id: weight} — the personalization vector.
        alpha: Damping factor: the walk follows an edge with probability
            ``alpha`` and teleports back to the seeds with ``1 - alpha``.
        iters: Maximum number of power iterations.
        tol: Stop early once an iteration moves less than this much mass.

    Returns:
        {node_id: score}; scores are a probability distribution (sum to 1).
        Seeds absent from the graph are ignored; with no usable seed the
        walk is unpersonalized.

    A node with no edges at all hands its mass back to the seeds.
    """
    nodes = list(graph.get("nodes", {}))
    if not nodes:
        return {}
    index = {node: i for i, node in enumerate(nodes)}
    edges = (
        (index[e["src"]], index[e["dst"]], e.get("kind", ""), e.get("weight", 1.0))
        for e in graph.get("edges", [])
        if e["src"] in index and e["dst"] in index and e["src"] != e["dst"]
    )
    restart = np.zeros(len(nodes), dtype=np.float64)
    for node, weight in seed_weights.items():
        if node in index and weight > 0:
            restart[index[node]] = weight
    total = restart.sum()
    restart = restart / total if total > 0 else np.full(len(nodes), 1.0 / len(nodes))
    rank = power_iteration(*edge_arrays(edges), restart, alpha=alpha, iters=iters, tol=tol)
    return dict(zip(nodes, rank.tolist(), strict=True))
