"""Lexical ranking — which files does the query talk about?

BM25F over whole files: a token counts by how often the file uses it, and more
when it appears in the file's path or in the name of something it defines.
On top of that, two kinds of direct evidence: an identifier in the query that
is *defined* in the file, and a path or dotted module in the query (a
traceback, say) that points at it. Tests, docs and vendored code rank lower
unless the query is about them.

Term weights do not depend on the query, so they are computed once at build
time and stored with the graph as compact arrays; a query adds up a few of
them.

Every constant here was chosen on the 300-instance SWE-bench tuning split of
``benchmarks/localization.py``. The optimum is flat: moving one of them by
half changes Acc@5 by about a point.
"""

from __future__ import annotations

import base64
import re
from collections import Counter
from collections.abc import Collection, Mapping
from functools import cached_property

import numpy as np

from ckg.graph.discovery import is_auxiliary_path, is_test_path
from ckg.text import COMPOUND, count_tokens, word_tokens, words

INDEX_VERSION = 2

K1 = 2.0
B = 0.75
PATH_WEIGHT = 6.0
NAME_WEIGHT = 3.0
NAME_B = 0.5
COMPOUND_WEIGHT = 1.5
# The first line of a prompt or issue says what it is about.
TITLE_WEIGHT = 6.0
# An identifier of the query defined in the file, shared among its definitions.
DEFINITION_BONUS = 20.0
# Fraction of the best score added for a path the query spells out.
MENTION_BONUS = 0.5
TEST_PRIOR = 0.2
AUXILIARY_PRIOR = 0.7

# Verbs and nouns that describe the task, not the code.
_TASK_WORDS = frozenset(
    t
    for w in "add bug change create feature fix implement improve issue make need new please refactor support "
    "update use write".split()
    for t in word_tokens(w)
)
# Words of chores and small talk. They rank like any other, but a prompt made of
# them alone is not about this code, whatever file happens to say "hello".
_CHORE_WORDS = _TASK_WORDS | frozenset(
    t
    for w in """
        again agent all also answer anything ask back best better big bit branch break broken bug bugs build
        bump check ci clean cleanup close code codebase commit commits conflict conflicts continue correct crash
        deploy describe description do doc docs document done edit error everyone everything explain fail failed
        failing failure fast faster file files find finish first follow format git github good great greeting
        greetings hello help hey hi idea improvement improvements install installed instruction instructions
        issue issues keep know last latest less lets lint linter list little look looks lot main merge message
        more move next nice node note notes nothing now ok okay old one open other part performance pipeline
        plan please pr previous problem problems program project proper properly pull push question quick
        quickly read readable readme ready rebase refactoring release released remove rename repo repository
        rest result results revert review right run same see set ship should show simple simplify since slow
        small some something soon sorry source squash start stash status step still stop style sum summarize
        summary sure tag tags task tell test tests thank thanks thing things think time today todo tomorrow tool
        try understand undo update upgrade use version want way what work working works write wrong year yes
        yesterday
    """.split()
    for t in word_tokens(w)
)
_TEST_WORDS = frozenset(t for w in ("test", "tests", "testing", "pytest", "spec") for t in word_tokens(w))

_PATH_RE = re.compile(r"[\w\-./\\@]+\.\w{1,6}\b")
# snake_case and camelCase, and anything called or in backquotes
_CODE_SHAPED_RE = re.compile(r"[A-Za-z0-9]_+[A-Za-z0-9]|[a-z0-9][A-Z]")
_CALL_RE = re.compile(r"\b([A-Za-z_][\w.]*)\(|`([A-Za-z_][\w.]*)`")
_DOTTED_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")


def document_of(node_id: str) -> str:
    """The document a node belongs to: a symbol's file, else the node itself."""
    if node_id.startswith("sym:"):
        return "file:" + node_id[4:].split("::", 1)[0]
    return node_id


def symbol_name(node_id: str) -> str:
    """Last component of a symbol's qualified name."""
    return node_id.split("::", 1)[-1].rsplit(".", 1)[-1]


def _path_tokens(document: str) -> Counter[str]:
    rel = document.removeprefix("file:")
    return count_tokens(rel.rsplit(".", 1)[0] if "." in rel.rsplit("/", 1)[-1] else rel)


class Query:
    """A prompt split into weighted tokens and literal mentions."""

    def __init__(self, text: str) -> None:
        title, _, rest = text.strip().partition("\n")
        head, tail = count_tokens(title), count_tokens(rest)
        weights = {t: TITLE_WEIGHT * head[t] + tail[t] for t in {*head, *tail}}
        specific = {t: w for t, w in weights.items() if t not in _TASK_WORDS}
        self.weights: dict[str, float] = specific or weights
        self.identifiers = {w for w in words(text) if len(w) > 3}
        self.about_tests = bool(_TEST_WORDS & set(head))
        self.paths = {p.replace("\\", "/").removeprefix("./") for p in _PATH_RE.findall(text)}
        self.modules = set(_DOTTED_RE.findall(text))
        self.quoted = {w for w in self.identifiers if _CODE_SHAPED_RE.search(w)}
        self.quoted.update((a or b).rpartition(".")[2] for a, b in _CALL_RE.findall(text))


class LexicalIndex:
    """Precomputed BM25F term weights of every file."""

    def __init__(self, documents: list[str], vocabulary: list[str], starts, docs, weights) -> None:
        self.documents = documents
        self.vocabulary = vocabulary
        self._starts, self._docs, self._weights = starts, docs, weights

    @classmethod
    def build(
        cls, nodes: Mapping[str, dict], terms: Mapping[str, Mapping[str, int]] | None = None
    ) -> LexicalIndex:
        """Index the documents of a graph. ``terms`` holds the token counts of
        each file's content; without it (a graph read back from a database)
        names and descriptions are all there is to match."""
        names: dict[str, Counter[str]] = {}
        texts: dict[str, Counter[str]] = {}
        for node_id, node in nodes.items():
            document = document_of(node_id)
            names.setdefault(document, Counter())
            texts.setdefault(document, Counter())
            if node_id.startswith("sym:"):
                names[document].update(count_tokens(symbol_name(node_id)))
            if terms is None or document not in terms:
                texts[document].update(count_tokens(node.get("text", "")))
        documents = [d for d in names if d in nodes]
        content = {d: (terms or {}).get(d) or texts[d] for d in documents}

        n = len(documents)
        ordinals: dict[str, int] = {}

        def table(counters: list[Mapping[str, int]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
            """(token, document, count) of every entry, as arrays."""
            tokens = [ordinals.setdefault(t, len(ordinals)) for c in counters for t in c]
            owners = np.repeat(np.arange(n), [len(c) for c in counters])
            counts = np.fromiter((v for c in counters for v in c.values()), np.float64, len(tokens))
            return np.array(tokens, dtype=np.int64), owners, counts

        def normalised(owners: np.ndarray, counts: np.ndarray, b: float) -> np.ndarray:
            """Counts discounted for documents longer than average."""
            lengths = np.bincount(owners, counts, minlength=n)
            return counts / (1 - b + b * lengths / max(lengths.mean(), 1.0))[owners]

        tokens, owners, counts = table([content[d] for d in documents])
        path_tokens, path_owners, path_counts = table([_path_tokens(d) for d in documents])
        name_tokens, name_owners, name_counts = table([names[d] for d in documents])
        if not n or not ordinals:
            nothing = np.zeros(0)
            return cls(documents, [], np.zeros(1, np.uint32), nothing.astype(np.uint32), nothing)
        # One entry per (token, document), its frequency summed over the fields.
        keys = np.concatenate([tokens, path_tokens, name_tokens]) * n
        keys += np.concatenate([owners, path_owners, name_owners])
        frequency = np.concatenate(
            [
                normalised(owners, counts, B),
                PATH_WEIGHT * path_counts,
                NAME_WEIGHT * normalised(name_owners, name_counts, NAME_B),
            ]
        )
        keys, entry = np.unique(keys, return_inverse=True)
        tf = np.bincount(entry, frequency)
        token_of, docs = np.divmod(keys, n)

        vocabulary = list(ordinals)
        spread = np.bincount(token_of, minlength=len(vocabulary))
        idf = np.log1p((n - spread + 0.5) / (spread + 0.5))
        idf *= np.array([COMPOUND_WEIGHT if t[0] == COMPOUND else 1.0 for t in vocabulary])
        weights = idf[token_of] * tf * (K1 + 1) / (tf + K1)
        starts = np.concatenate([[0], np.cumsum(spread)])
        return cls(documents, vocabulary, starts.astype(np.uint32), docs.astype(np.uint32), weights)

    # -- storage ------------------------------------------------------------ #

    def to_dict(self) -> dict:
        def pack(array, dtype: str) -> str:
            return base64.b64encode(array.astype(dtype).tobytes()).decode("ascii")

        return {
            "v": INDEX_VERSION,
            "n": len(self.documents),
            "vocabulary": " ".join(self.vocabulary),
            "starts": pack(self._starts, "<u4"),
            "docs": pack(self._docs, "<u4"),
            "weights": pack(self._weights, "<f2"),
        }

    @classmethod
    def from_dict(cls, data: object, nodes: Mapping[str, dict]) -> LexicalIndex | None:
        """The stored index, or None when it does not belong to ``nodes``."""
        documents = [n for n in nodes if not n.startswith("sym:")]
        if not isinstance(data, dict) or data.get("v") != INDEX_VERSION or data.get("n") != len(documents):
            return None
        try:
            vocabulary = data["vocabulary"].split(" ") if data["vocabulary"] else []
            starts = np.frombuffer(base64.b64decode(data["starts"]), dtype="<u4")
            docs = np.frombuffer(base64.b64decode(data["docs"]), dtype="<u4")
            weights = np.frombuffer(base64.b64decode(data["weights"]), dtype="<f2").astype(np.float32)
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        if len(starts) != len(vocabulary) + 1 or len(docs) != len(weights):
            return None
        # The file may come from anywhere: every offset must stay in bounds.
        if int(starts[-1]) != len(docs) or (np.diff(starts.astype(np.int64)) < 0).any():
            return None
        if len(docs) and int(docs.max()) >= len(documents):
            return None
        return cls(documents, vocabulary, starts, docs, weights)

    # -- lookup ------------------------------------------------------------- #

    @cached_property
    def _ordinals(self) -> dict[str, int]:
        return {t: i for i, t in enumerate(self.vocabulary)}

    @cached_property
    def _kinds(self) -> tuple[np.ndarray, np.ndarray]:
        test = np.array([is_test_path(d.removeprefix("file:")) for d in self.documents], dtype=bool)
        auxiliary = np.array([is_auxiliary_path(d.removeprefix("file:")) for d in self.documents], dtype=bool)
        return test, auxiliary

    @cached_property
    def priors(self) -> np.ndarray:
        """Multiplier of every document: below 1 for tests and auxiliary code."""
        test, auxiliary = self._kinds
        return np.where(test, TEST_PRIOR, 1.0) * np.where(auxiliary, AUXILIARY_PRIOR, 1.0)

    def rarity(self, token: str) -> float:
        """Inverse document frequency; an unseen token is as rare as possible."""
        i = self._ordinals.get(token)
        n = len(self.documents)
        df = 0 if i is None else int(self._starts[i + 1]) - int(self._starts[i])
        return float(np.log1p((n - df + 0.5) / (df + 0.5)))

    def text_scores(self, query: Query) -> np.ndarray:
        """BM25F score of every document, without priors or direct evidence."""
        out = np.zeros(len(self.documents), dtype=np.float64)
        for token in sorted(query.weights):
            i = self._ordinals.get(token)
            if i is not None:
                a, b = int(self._starts[i]), int(self._starts[i + 1])
                out[self._docs[a:b]] += query.weights[token] * self._weights[a:b]
        return out

    def score(self, query: Query, definitions: Mapping[str, list[str]]) -> np.ndarray:
        """Relevance of every document, the best one near 1. ``definitions``
        maps a symbol name to the documents that define it."""
        scores = self.text_scores(query)
        position = {d: i for i, d in enumerate(self.documents)}
        for name in sorted(query.identifiers):
            homes = definitions.get(name, ())
            for document in set(homes):
                if document in position:
                    scores[position[document]] += DEFINITION_BONUS / len(homes)
        scores *= np.where(self._kinds[1], AUXILIARY_PRIOR, 1.0) if query.about_tests else self.priors
        if len(scores) and scores.max() > 0:
            scores = scores / scores.max()
        for i, strength in self._mentions(query).items():
            scores[i] += MENTION_BONUS * strength
        return scores

    def _mentions(self, query: Query) -> dict[int, float]:
        """Documents whose path (1.0) or module, or path suffix (0.5), the
        query spells out."""
        if not query.paths and not query.modules:
            return {}
        out: dict[int, float] = {}
        for i, document in enumerate(self.documents):
            rel = document.removeprefix("file:")
            strength = 0.0
            for path in query.paths:
                if path == rel or path.endswith("/" + rel):
                    strength = 1.0
                elif rel.endswith("/" + path):
                    strength = max(strength, 0.5)
            if strength < 1.0 and query.modules and rel.endswith(".py"):
                module = rel[:-3].removesuffix("/__init__").replace("/", ".")
                module = module.removeprefix("src.").removeprefix("lib.")
                if "." in module and any(m == module or m.startswith(module + ".") for m in query.modules):
                    strength = max(strength, 0.5)
            if strength:
                out[i] = strength
        return out

    def is_about(
        self, query: Query, best: list[int], definitions: Mapping[str, Collection[str]], names
    ) -> bool:
        """Whether the query is about this code, rather than sharing a stray
        word with it.

        Quoting a path or a defined name settles it. Otherwise one of the
        ``best`` documents must account for a third of what the query says,
        leaving chores and small talk aside: with two words, or with one in
        its path or in what it defines. In a long text four words will do,
        two of them such names. ``names`` gives the tokens a document defines.
        """
        if any(name in definitions for name in query.quoted) or self._mentions(query):
            return True
        n = len(self.documents)
        small = n < 20  # too few files to tell which words are common
        evidence = {
            t: w * (1.0 if small else self.rarity(t))
            for t, w in query.weights.items()
            if t not in _CHORE_WORDS
        }
        if not evidence:
            return False
        total = sum(evidence.values())
        for document in best:
            matched = {}
            for token, value in evidence.items():
                t = self._ordinals.get(token)
                if t is None:
                    continue
                a, b = int(self._starts[t]), int(self._starts[t + 1])
                common = not small and b - a > 0.4 * n
                if not common and document in self._docs[a:b]:
                    matched[token] = value
            telling = _path_tokens(self.documents[document]).keys() | names(document)
            named = len(matched.keys() & telling)
            if len(matched) >= 4 and named >= 2:  # a long text: most of it is not about names
                return True
            if sum(matched.values()) >= total / 3 and (len(matched) > 1 or named or len(query.weights) == 1):
                return True
        return False
