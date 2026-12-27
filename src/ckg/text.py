"""Tokenizer shared by the parser (indexing) and retrieval (queries).

Words are split on case, underscores and punctuation, lower-cased and lightly
stemmed, so ``DatabaseConnection``, ``database_connections`` and "database
connection" meet on the same tokens. A compound identifier also yields itself
as one token (``=databaseconnection``): rare, and strong evidence when a query
quotes it.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from functools import lru_cache

COMPOUND = "="

STOPWORDS = frozenset(
    # English glue
    "a about after against all also am an and any are as at be because been before being between "
    "both but by can could did do does doing done down during each few for from had has have he "
    "here how i if in into is it its just may me might more most must my no nor not of on once "
    "only or other our out over own same she should so some such than that the their them then "
    "there these they this those to too under up very via was we were what when where which while "
    "who why will with would yes you your "
    # Words every source file carries
    "async class cls def init module none py python return self".split()
)

_WORD_RE = re.compile(r"[^\W\d]\w*")
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_DIGITS_RE = re.compile(r"\d")
_SUFFIXES = (
    ("ies", "y"),
    ("sses", "ss"),
    ("ations", "at"),
    ("ation", "at"),
    ("ions", ""),
    ("ion", ""),
    ("ing", ""),
    ("ers", ""),
    ("er", ""),
    ("ed", ""),
    ("es", ""),
    ("s", ""),
)


@lru_cache(maxsize=1 << 16)
def stem(token: str) -> str:
    """Conflate simple inflections (``connections``/``connecting`` → ``connect``).

    Deliberately crude: it only has to map a query word and a code word to
    the same key, not produce a real word.
    """
    for suffix, replacement in _SUFFIXES:
        if not token.endswith(suffix):
            continue
        if suffix == "s" and token.endswith(("ss", "us", "is")):
            break
        base = token[: len(token) - len(suffix)] + replacement
        if len(base) >= 3:
            token = base
            break
    if len(token) > 3 and token.endswith("e"):
        token = token[:-1]
    return token


@lru_cache(maxsize=1 << 17)
def word_tokens(word: str) -> tuple[str, ...]:
    """Tokens of one identifier or word, compound token last."""
    if len(word) > 80 or len(_DIGITS_RE.findall(word)) > 8:
        return ()  # hashes, keys and encoded data name nothing
    parts = [p.lower() for p in _CAMEL_RE.sub("_", word).split("_") if len(p) > 1]
    tokens = [stem(p) for p in parts if p not in STOPWORDS]
    if len(parts) > 1:
        tokens.append(COMPOUND + word.strip("_").lower())
    return tuple(tokens)


def words(text: str) -> list[str]:
    """Identifier-like words of ``text`` in order, accents folded."""
    if not text.isascii():
        text = "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))
    return _WORD_RE.findall(text)


def count_tokens(text: str) -> Counter[str]:
    """Token frequencies of ``text``."""
    out: Counter[str] = Counter()
    for word, n in Counter(words(text)).items():
        for token in word_tokens(word):
            out[token] += n
    return out


def tokenize(text: str) -> set[str]:
    """Distinct tokens of ``text`` without the compound ones."""
    return {t for w in words(text) for t in word_tokens(w) if t[0] != COMPOUND}
