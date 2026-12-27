"""Build the code graph and hold it in memory.

``build_graph`` turns a source tree into the graph dict stored in
``code_graph.json``: parsed nodes and edges plus the lexical index.
``CodeGraph`` wraps such a dict and derives, once, the lookups that retrieval,
impact analysis and the structure map share.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ckg.retrieval.lexical import LexicalIndex


_NODE_TYPES: dict[str, type] = {
    **dict.fromkeys(("id", "kind", "text", "signature", "doc", "lang"), str),
    **dict.fromkeys(("line", "end", "commits"), int),
    "more": list,
}


CALLS = ("call", "possible_call")
USES = (*CALLS, "reference")


def validate_graph(data: object) -> dict:
    """Return ``data`` if it has the shape of a ckg graph, else raise ValueError.

    Graph files are read back from disk (and may have been written by another
    version, truncated, or committed by someone else), so every consumer
    checks the shape once instead of failing with a KeyError mid-render.
    """
    if not isinstance(data, dict):
        raise ValueError("invalid ckg graph: not a JSON object")
    nodes = data.get("nodes")
    edges = data.get("edges", [])
    if not isinstance(nodes, dict):
        raise ValueError("invalid ckg graph: 'nodes' must be an object")
    if not isinstance(edges, list):
        raise ValueError("invalid ckg graph: 'edges' must be a list")
    # Runs on every load, over every node and edge: exact type checks, which are
    # all JSON can produce, instead of isinstance.
    for nid, node in nodes.items():
        if type(node) is not dict:
            raise ValueError(f"invalid ckg graph: malformed node {nid!r}")
        for key, value in node.items():
            # No count is negative: lines, and commits touching a file.
            wrong_type = type(value) is not _NODE_TYPES.get(key, type(value))
            if wrong_type or (isinstance(value, int) and value < 0):
                raise ValueError(f"invalid ckg graph: malformed node {nid!r}")
    for edge in edges:
        if (
            type(edge) is not dict
            or type(edge.get("src")) is not str
            or type(edge.get("dst")) is not str
            or type(edge.get("kind")) is not str
            or type(edge.get("weight", 1)) not in (int, float)
            or type(edge.get("line", 0)) is not int
        ):
            raise ValueError(f"invalid ckg graph: malformed edge {edge!r}")
    meta = data.get("meta", {})
    if not isinstance(meta, dict) or not isinstance(meta.get("pkg_root", ""), str):
        raise ValueError("invalid ckg graph: malformed 'meta'")
    if "sem" in data and not isinstance(data["sem"], dict):
        raise ValueError("invalid ckg graph: 'sem' must be an object")
    return data


@dataclass(slots=True)
class Link:
    """How one file relates to another, seen from the first."""

    imports: int = 0
    imported_by: int = 0
    calls: int = 0
    called_by: int = 0
    co_edits: int = 0


@dataclass
class CodeGraph:
    """A code graph with its derived indexes, each computed on first use."""

    nodes: dict[str, dict] = field(default_factory=dict)
    edges: list[dict] = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    lex: dict | None = field(default=None, repr=False)
    sem: dict | None = field(default=None, repr=False)

    @classmethod
    def from_dict(cls, data: dict) -> CodeGraph:
        """Wrap a graph dict. Raises ValueError when it is not a ckg graph."""
        return cls.trusted(validate_graph(data))

    @classmethod
    def trusted(cls, data: dict) -> CodeGraph:
        """Wrap a graph dict that was just built, or validated on reading."""
        return cls(
            data["nodes"], data.get("edges", []), data.get("meta", {}), data.get("lex"), data.get("sem")
        )

    @classmethod
    def of(cls, graph: dict | CodeGraph) -> CodeGraph:
        return graph if isinstance(graph, CodeGraph) else cls.from_dict(graph)

    def text(self, node_id: str) -> str:
        return self.nodes.get(node_id, {}).get("text", "")

    @cached_property
    def files(self) -> list[str]:
        """Ids of the file nodes."""
        return [n for n in self.nodes if n.startswith("file:")]

    @cached_property
    def lexical(self) -> LexicalIndex:
        """The stored lexical index, or one made from names and descriptions."""
        from ckg.retrieval.lexical import LexicalIndex

        return LexicalIndex.from_dict(self.lex, self.nodes) or LexicalIndex.build(self.nodes)

    @cached_property
    def symbols(self) -> dict[str, list[str]]:
        """document id → ids of the symbols it defines, in source order."""
        from ckg.retrieval.lexical import document_of

        out: dict[str, list[str]] = defaultdict(list)
        for node_id in self.nodes:
            if node_id.startswith("sym:"):
                out[document_of(node_id)].append(node_id)
        return dict(out)

    @cached_property
    def definitions(self) -> dict[str, list[str]]:
        """bare symbol name → documents defining it, once per definition."""
        from ckg.retrieval.lexical import document_of, symbol_name

        out: dict[str, list[str]] = defaultdict(list)
        for node_id in self.nodes:
            if node_id.startswith("sym:"):
                out[symbol_name(node_id)].append(document_of(node_id))
        return dict(out)

    @cached_property
    def links(self) -> dict[str, dict[str, Link]]:
        """File-level graph: symbol edges lifted to the files that hold them.

        Edge kinds this version does not know are ignored.
        """
        from ckg.retrieval.lexical import document_of

        out: dict[str, dict[str, Link]] = defaultdict(lambda: defaultdict(Link))
        for edge in self.edges:
            kind = edge["kind"]
            if kind not in ("import", *CALLS, "co_edit"):
                continue
            # An import names both the module and what it takes from it: count once.
            if kind == "import" and edge["dst"].startswith("sym:"):
                continue
            a, b = document_of(edge["src"]), document_of(edge["dst"])
            if a == b or a not in self.nodes or b not in self.nodes:
                continue
            there, back = out[a][b], out[b][a]
            if kind == "import":
                there.imports += 1
                back.imported_by += 1
            elif kind in CALLS:
                there.calls += 1
                back.called_by += 1
            else:
                weight = max(int(edge.get("weight", 1)), 1)
                there.co_edits += weight
                back.co_edits += weight
        return {a: dict(targets) for a, targets in out.items()}

    def co_edit_affinity(self, a: str, b: str) -> float:
        """How much two files change together, 0..1: shared commits over the
        geometric mean of each file's commits, less the fewer there are. One
        shared commit may be an accident."""
        link = self.links.get(a, {}).get(b)
        if link is None or not link.co_edits:
            return 0.0
        commits = [max(self.nodes[f].get("commits", 0), link.co_edits) for f in (a, b)]
        confidence = link.co_edits / (link.co_edits + 1)
        return confidence * link.co_edits / (commits[0] * commits[1]) ** 0.5

    @cached_property
    def callers(self) -> dict[str, list[str]]:
        """symbol id → symbols and files that use it, extend it or import it by name."""
        out: dict[str, list[str]] = defaultdict(list)
        for edge in self.edges:
            if edge["kind"] in (*USES, "extends", "import") and edge["dst"].startswith("sym:"):
                if edge["src"] not in out[edge["dst"]]:
                    out[edge["dst"]].append(edge["src"])
        return dict(out)

    @cached_property
    def bases(self) -> dict[str, list[str]]:
        """class id → the classes it extends."""
        out: dict[str, list[str]] = defaultdict(list)
        for edge in self.edges:
            if edge["kind"] == "extends":
                out[edge["src"]].append(edge["dst"])
        return dict(out)

    @cached_property
    def overrides(self) -> dict[str, str]:
        """method id → the base class method it replaces."""
        return {e["src"]: e["dst"] for e in self.edges if e["kind"] == "override"}

    @cached_property
    def overridden_by(self) -> dict[str, list[str]]:
        """method id → the methods of subclasses that replace it."""
        out: dict[str, list[str]] = defaultdict(list)
        for method, base in self.overrides.items():
            out[base].append(method)
        return dict(out)

    @cached_property
    def uses(self) -> dict[tuple[str, str], tuple[bool, int]]:
        """(user, used) → whether that is certain, and its first line."""
        return {
            (e["src"], e["dst"]): (e["kind"] != "possible_call", e.get("line", 0))
            for e in self.edges
            if e["kind"] in USES
        }

    def users(self, symbol: str) -> dict[str, str]:
        """Symbols and files that may run ``symbol`` → the symbol they name.

        A call to a base class method can end up in any method that replaces
        it, and creating an object runs its constructor.
        """
        from ckg.retrieval.lexical import document_of

        named = [symbol]
        while (base := self.overrides.get(named[-1])) and base not in named:
            named.append(base)
        owner, _, name = symbol.rpartition(".")
        if name in ("__init__", "constructor") and owner in self.nodes:
            named.append(owner)
        out: dict[str, str] = {}
        for target in named:
            for user in self.callers.get(target, ()):
                if user != symbol:
                    out.setdefault(user, target)
        for method in self.overridden_by.get(symbol, ()):
            out.setdefault(method, symbol)
        # A file that imports a symbol and uses it is one user, at the use.
        using = {document_of(user) for user in out if user.startswith("sym:")}
        return {u: named for u, named in out.items() if u not in using or (u, named) in self.uses}

    @cached_property
    def callees(self) -> dict[str, list[str]]:
        """symbol or file id → symbols it calls."""
        out: dict[str, list[str]] = defaultdict(list)
        for edge in self.edges:
            if edge["kind"] in CALLS:
                out[edge["src"]].append(edge["dst"])
        return dict(out)


def attach_indexes(graph: dict, terms: dict | None = None, *, semantic: bool = False) -> dict:
    """Attach the lexical index (and, on request, the semantic one) to a graph."""
    from ckg.retrieval.lexical import LexicalIndex
    from ckg.retrieval.semantic import build_semantic_index, semantic_enabled

    graph["lex"] = LexicalIndex.build(graph["nodes"], terms).to_dict()
    if semantic or semantic_enabled():
        index = build_semantic_index(graph["nodes"])
        if index is not None:
            graph["sem"] = index
    return graph


def build_graph(tree: Path, *, pkg_root: str, semantic: bool = False, jobs: int = 1) -> dict:
    """Parse ``tree`` into a graph and attach the lexical index.

    With ``semantic`` (or ``CKG_SEMANTIC=1``) and an installed embedding
    backend, the graph also carries an embedding index, used when lexical
    matching finds nothing. ``jobs`` > 1 parses large trees in parallel.
    """
    from ckg.graph.parser import parse_tree_cached

    parsed = parse_tree_cached(Path(tree), pkg_root=pkg_root, jobs=jobs)
    return attach_indexes(parsed.graph, parsed.terms, semantic=semantic)
