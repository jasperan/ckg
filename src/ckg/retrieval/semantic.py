"""Optional semantic anchor selection for hybrid retrieval.

Lexical matching needs a query to name an identifier. Prompts that describe a
task in natural language ("add rate limiting to the API gateway") often name
nothing, so retrieval returns no map. This module adds an optional embedding
index over the same nodes: when no lexical anchor is found, the nearest nodes
to the query embedding become the anchors.

The index is built only on request (``ckg build --semantic`` or
``CKG_SEMANTIC=1``) and stored in the graph file, so the default install has
no embedding dependency and no build-time cost. Embedding backends are
optional (``fastembed`` or ``sentence-transformers``); without one,
``build_semantic_index`` returns None and lexical retrieval is unchanged.
"""

from __future__ import annotations

import base64
import importlib.util
import os

import numpy as np

from ckg.retrieval.lexical import symbol_name

SEMANTIC_VERSION = 1
# A semantic match is kept only if it scores at least this fraction of the
# best one, mirroring the lexical anchor floor.
_TOP_SHARE = 0.75
_TRUE = ("1", "true", "on", "yes")
_DEFAULT_FASTEMBED_MODEL = "BAAI/bge-small-en-v1.5"
_DEFAULT_ST_MODEL = "all-MiniLM-L6-v2"


def semantic_enabled() -> bool:
    """True when ``CKG_SEMANTIC`` asks for the embedding index."""
    return os.environ.get("CKG_SEMANTIC", "").strip().lower() in _TRUE


def _node_text(node_id: str, node: dict) -> str:
    name = symbol_name(node_id).removeprefix("file:")
    text = str(node.get("text", "") or "")
    return f"{name}. {text}" if text else name


def _backend():
    """(model name, embed function) for the first installed backend, else None."""
    if importlib.util.find_spec("fastembed") is not None:
        model = os.environ.get("CKG_EMBED_MODEL") or _DEFAULT_FASTEMBED_MODEL
        from fastembed import TextEmbedding

        embedder = TextEmbedding(model_name=model)

        def embed(texts: list[str]) -> np.ndarray:
            return np.asarray(list(embedder.embed(texts)), dtype=np.float32)

        return model, embed
    if importlib.util.find_spec("sentence_transformers") is not None:
        model = os.environ.get("CKG_EMBED_MODEL") or _DEFAULT_ST_MODEL
        from sentence_transformers import SentenceTransformer

        model_obj = SentenceTransformer(model)

        def embed(texts: list[str]) -> np.ndarray:
            return np.asarray(model_obj.encode(texts, normalize_embeddings=True), dtype=np.float32)

        return model, embed
    return None


def _normalize(matrix: np.ndarray) -> np.ndarray:
    matrix = np.asarray(matrix, dtype=np.float32)
    if matrix.ndim == 1:
        matrix = matrix.reshape(1, -1)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


def build_semantic_index(nodes: dict[str, dict], *, embed_fn=None, model: str | None = None) -> dict | None:
    """Embedding index over ``nodes`` (in iteration order), or None without a backend."""
    if not nodes:
        return None
    if embed_fn is None:
        backend = _backend()
        if backend is None:
            return None
        model, embed_fn = backend
    ids = list(nodes)
    vectors = _normalize(embed_fn([_node_text(nid, nodes[nid]) for nid in ids]))
    if vectors.shape[0] != len(ids) or vectors.shape[1] == 0:
        return None
    stored = vectors.astype(np.float16)
    return {
        "v": SEMANTIC_VERSION,
        "n": len(ids),
        "model": model or "custom",
        "dim": int(stored.shape[1]),
        "dtype": "float16",
        "vectors": base64.b64encode(stored.tobytes()).decode("ascii"),
    }


def _decode(index: object, n_nodes: int) -> np.ndarray | None:
    if not (
        isinstance(index, dict)
        and index.get("v") == SEMANTIC_VERSION
        and index.get("n") == n_nodes
        and index.get("dtype") == "float16"
        and isinstance(index.get("dim"), int)
        and isinstance(index.get("vectors"), str)
    ):
        return None
    try:
        raw = base64.b64decode(index["vectors"])
        arr = np.frombuffer(raw, dtype=np.float16)
        if arr.size != n_nodes * index["dim"]:
            return None
        return arr.reshape(n_nodes, index["dim"]).astype(np.float32)
    except (ValueError, TypeError):
        return None


def semantic_seeds(
    query: str,
    nodes: dict[str, dict],
    index: object,
    *,
    k: int = 5,
    embed_fn=None,
    model: str | None = None,
) -> dict[str, float]:
    """Up to ``k`` nodes nearest the query embedding, weighted by similarity."""
    if k <= 0 or not nodes or not query.strip():
        return {}
    vectors = _decode(index, len(nodes))
    if vectors is None:
        return {}
    assert isinstance(index, dict)
    if embed_fn is None:
        backend = _backend()
        if backend is None:
            return {}
        backend_model, embed_fn = backend
        if model is None:
            model = backend_model
    if model is not None and index.get("model") != model:
        return {}
    try:
        q = _normalize(embed_fn([query]))[0]
    except Exception:  # optional backend failure: fall back to lexical-only
        return {}
    if q.shape[0] != vectors.shape[1]:
        return {}
    sims = vectors @ q
    order = sorted(range(len(nodes)), key=lambda i: (-float(sims[i]), i))
    best = float(sims[order[0]]) if order else 0.0
    if best <= 0:
        return {}
    floor = best * _TOP_SHARE
    ids = list(nodes)
    seeds: dict[str, float] = {}
    for i in order[:k]:
        score = float(sims[i])
        if score < floor or score <= 0:
            break
        seeds[ids[i]] = score
    return seeds
