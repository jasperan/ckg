"""What one source file contributes to the graph.

A file is scanned once into a ``FileFacts``; graph edges are resolved later
from the facts of all files together. Facts are plain data, so they can be
cached as JSON between builds and sent between worker processes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

TEXT_MAX = 200
# Signatures longer than this drop their parameter types.
SIGNATURE_MAX = 100

_UNDERLINE_RE = re.compile(r"([=~\-*^#\"'`_+])\1{2,}\Z")
_SENTENCE_END_RE = re.compile(r"(?<=[^.\s]{2}[.!?])\s")


def summary(text: str) -> str:
    """First sentence of a docstring or comment. A short title above it, such
    as the module's own name, is skipped when a description follows."""
    paragraphs: list[list[str]] = [[]]
    for line in map(str.strip, text.strip().splitlines()):
        if not line:
            paragraphs.append([])
        elif not _UNDERLINE_RE.match(line):
            paragraphs[-1].append(line)
    found = [" ".join(" ".join(p).split()) for p in paragraphs if p]
    if not found:
        return ""
    title = len(found) > 1 and " " not in found[0]
    return _SENTENCE_END_RE.split(found[1] if title else found[0], maxsplit=1)[0][:TEXT_MAX]


@dataclass(slots=True)
class SymbolFacts:
    qual: str
    is_class: bool
    text: str
    line: int = 0
    end: int = 0
    signature: str = ""
    doc: str = ""
    start: int = 0  # first line, decorators included
    owner: str | None = None  # class qualname, for methods
    returns: str | None = None  # class named by the return annotation
    # Reference → line of its first use. A reference is ("n", name),
    # ("a", receiver chain or None, attribute), or ("s", attribute) for super().
    calls: dict[tuple, int] = field(default_factory=dict)
    # The same for functions, classes and properties used without a call
    refs: dict[tuple, int] = field(default_factory=dict)
    # Names bound in the body. In a function they hide a module-level name;
    # those of a module or class are what it offers besides its definitions.
    bound: set[str] = field(default_factory=set)
    # Line ranges of further definitions of the same name (property setters, overloads)
    more: list[list[int]] = field(default_factory=list)
    local_types: dict[str, str] = field(default_factory=dict)
    bases: list[str] = field(default_factory=list)
    attr_types: dict[str, str] = field(default_factory=dict)
    # A declaration without a body, such as an overload; not stored
    stub: bool = False

    @property
    def spans(self) -> list[list[int]]:
        """First and last line of every place that defines it."""
        return [[self.start or self.line, self.end], *self.more]

    def called(self, ref: tuple | None, line: int) -> None:
        if ref is not None and line < self.calls.get(ref, line + 1):
            self.calls[ref] = line

    def used(self, ref: tuple, line: int) -> None:
        if line < self.refs.get(ref, line + 1):
            self.refs[ref] = line


@dataclass(slots=True)
class FileFacts:
    rel: str
    text: str
    parsed: bool = True  # False when the syntax is broken
    default: str | None = None  # TS/JS default export qualname
    syms: dict[str, SymbolFacts] = field(default_factory=dict)
    modules: dict[str, str] = field(default_factory=dict)  # local (dotted) name → file
    names: dict[str, tuple[str, str]] = field(default_factory=dict)  # name → (file, export)
    stars: list[str] = field(default_factory=list)
    external: set[str] = field(default_factory=set)
    imports: set[str] = field(default_factory=set)
    # Statements outside any function or class: their calls and value types
    body: SymbolFacts = field(default_factory=lambda: SymbolFacts("", False, ""))
    # Token frequencies of the whole file, for the lexical index
    terms: dict[str, int] = field(default_factory=dict)

    def define(self, sym: SymbolFacts) -> SymbolFacts:
        """Add a symbol. A name defined again, as a property setter or an
        overload is, stays one symbol with all of its places."""
        known = self.syms.get(sym.qual)
        if known is None:
            self.syms[sym.qual] = sym
            return sym
        if known.stub and not sym.stub:  # the implementation after its overloads
            sym.more = known.spans
            self.syms[sym.qual] = sym
            return sym
        known.more += sym.spans
        return known


def _sym_to_dict(sym: SymbolFacts) -> dict:
    return {
        "qual": sym.qual,
        "is_class": sym.is_class,
        "text": sym.text,
        "line": sym.line,
        "end": sym.end,
        "start": sym.start,
        "signature": sym.signature,
        "doc": sym.doc,
        "owner": sym.owner,
        "returns": sym.returns,
        "calls": sorted(([*ref, line] for ref, line in sym.calls.items()), key=repr),
        "refs": sorted(([*ref, line] for ref, line in sym.refs.items()), key=repr),
        "bound": sorted(sym.bound),
        "more": sym.more,
        "local_types": dict(sym.local_types),
        "bases": list(sym.bases),
        "attr_types": dict(sym.attr_types),
    }


def _sym_from_dict(data: dict) -> SymbolFacts:
    return SymbolFacts(
        qual=str(data["qual"]),
        is_class=bool(data["is_class"]),
        text=str(data["text"]),
        line=int(data.get("line", 0)),
        end=int(data.get("end", 0)),
        start=int(data.get("start", 0)),
        signature=str(data.get("signature", "")),
        doc=str(data.get("doc", "")),
        owner=data.get("owner"),
        returns=data.get("returns"),
        calls={tuple(ref): line for *ref, line in data.get("calls", [])},
        refs={tuple(ref): line for *ref, line in data.get("refs", [])},
        bound=set(data.get("bound", [])),
        more=[[int(a), int(b)] for a, b in data.get("more", [])],
        local_types=dict(data.get("local_types", {})),
        bases=list(data.get("bases", [])),
        attr_types=dict(data.get("attr_types", {})),
    )


def file_to_dict(info: FileFacts) -> dict:
    return {
        "rel": info.rel,
        "text": info.text,
        "parsed": info.parsed,
        "default": info.default,
        "syms": {qual: _sym_to_dict(sym) for qual, sym in info.syms.items()},
        "modules": dict(info.modules),
        "names": {name: list(value) for name, value in info.names.items()},
        "stars": list(info.stars),
        "external": sorted(info.external),
        "imports": sorted(info.imports),
        "body": _sym_to_dict(info.body),
        "terms": info.terms,
    }


def file_from_dict(data: dict) -> FileFacts:
    return FileFacts(
        rel=str(data["rel"]),
        text=str(data["text"]),
        parsed=bool(data.get("parsed", True)),
        default=data.get("default"),
        syms={str(q): _sym_from_dict(s) for q, s in data.get("syms", {}).items()},
        modules={str(k): str(v) for k, v in data.get("modules", {}).items()},
        names={str(k): (str(v[0]), str(v[1])) for k, v in data.get("names", {}).items()},
        stars=[str(s) for s in data.get("stars", [])],
        external={str(e) for e in data.get("external", [])},
        imports={str(i) for i in data.get("imports", [])},
        body=_sym_from_dict(data["body"]),
        terms=dict(data.get("terms", {})),
    )
