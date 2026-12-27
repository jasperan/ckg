"""Call references → the symbols they name.

Resolution is deliberately conservative. A call becomes an edge only when its
target can be named: a symbol bound in the calling file (defined there or
imported), a method reached through ``self``/``super()``, an attribute of an
imported module, or a method on a value whose class is visible from a
constructor call or annotation.

A method call on a receiver of unknown type is a *possible* call when the
classes reachable from the calling file define one such method, or one and its
overrides. Matching bare names across the whole tree is never done: on real
projects it links every ``x.get()`` to every ``get``.
"""

from __future__ import annotations

import builtins

from ckg.graph.facts import FileFacts, SymbolFacts

# Methods of builtin containers, strings and files. A call such as ``x.get()``
# on a receiver of unknown type is far more likely to be one of these than a
# project method of the same name.
_BUILTIN_METHODS = frozenset(
    name
    for typ in (dict, list, str, bytes, bytearray, set, frozenset, tuple, int, float)
    for name in dir(typ)
    if not name.startswith("_")
) | frozenset(
    "read write close flush seek tell readline readlines writelines start acquire release submit group search sub "
    # JavaScript: arrays, strings, maps, promises, functions, events, responses
    "map filter reduce forEach find findIndex findLast some every includes indexOf lastIndexOf push shift unshift "
    "slice splice reverse concat flat flatMap at fill entries has set delete then catch finally toString valueOf "
    "toJSON call apply bind replaceAll trim trimStart trimEnd matchAll test exec padStart padEnd charAt charCodeAt "
    "substring substr toLowerCase toUpperCase append json text blob arrayBuffer formData clone addEventListener "
    "removeEventListener dispatchEvent getReader next match hasOwnProperty log warn error info debug".split()
)


# Classes that exist without an import; nothing here defines their methods.
_BUILTIN_CLASSES = frozenset(dir(builtins)) | frozenset(
    "Array Map Set WeakMap WeakSet Promise Date RegExp Error URL URLSearchParams Request Response Headers FormData "
    "Blob File ReadableStream WritableStream TransformStream AbortController Uint8Array ArrayBuffer TextEncoder "
    "TextDecoder Function Object String Number Boolean Symbol Record Partial".split()
)

# Returned for a method call on a value whose class is not visible.
_UNKNOWN_RECEIVER = "?"


class Resolver:
    def __init__(self, files: dict[str, FileFacts]) -> None:
        self.files = files
        self._exports: dict[tuple[str, str], str | None] = {}
        self._methods: dict[str, dict[str, list[str]]] = {}
        self._reach: dict[str, list[str]] = {}
        self._inherited: dict[tuple[str, str], str | None] = {}
        for rel, info in files.items():
            by_name: dict[str, list[str]] = {}
            for qual, sym in info.syms.items():
                if sym.owner is not None and not sym.is_class:
                    by_name.setdefault(qual.rsplit(".", 1)[1], []).append(f"sym:{rel}::{qual}")
            self._methods[rel] = by_name

    def export(self, rel: str, name: str, depth: int = 0) -> str | None:
        """Symbol id that ``name`` refers to at module level of ``rel``."""
        key = (rel, name)
        if key in self._exports:
            return self._exports[key]
        info = self.files.get(rel)
        found: str | None = None
        if info is not None and depth <= 5:
            if name in info.syms:
                found = f"sym:{rel}::{name}"
            elif name == "default" and info.default:
                found = f"sym:{rel}::{info.default}"
            elif name in info.names:
                src, exported = info.names[name]
                found = self.export(src, exported, depth + 1)
            else:
                for star in info.stars:
                    found = self.export(star, name, depth + 1)
                    if found:
                        break
        if depth == 0:
            self._exports[key] = found
        return found

    def _sym(self, sid: str) -> tuple[FileFacts, SymbolFacts]:
        rel, qual = sid[4:].split("::", 1)
        info = self.files[rel]
        return info, info.syms[qual]

    def is_class(self, sid: str) -> bool:
        return self._sym(sid)[1].is_class

    def method(self, class_id: str, name: str, depth: int = 0) -> str | None:
        """``name`` on a class or the nearest base class defining it."""
        info, cls = self._sym(class_id)
        qual = f"{cls.qual}.{name}"
        if qual in info.syms:
            return f"sym:{info.rel}::{qual}"
        return self.inherited(class_id, name, depth) if depth < 5 else None

    def bases(self, class_id: str) -> list[str]:
        """Base classes defined in this tree."""
        info, cls = self._sym(class_id)
        found = (self.dotted(info, base) for base in cls.bases)
        return [b for b in found if b and b != class_id and self.is_class(b)]

    def inherited(self, class_id: str, name: str, depth: int = 0) -> str | None:
        key = (class_id, name)
        if key in self._inherited:
            return self._inherited[key]
        found = None
        for base_id in self.bases(class_id):
            found = self.method(base_id, name, depth + 1)
            if found:
                break
        if depth == 0:  # deeper results may have been cut off by the depth limit
            self._inherited[key] = found
        return found

    def dotted(self, info: FileFacts, ref: str) -> str | None:
        """Symbol named by ``Name``, ``module.name``, ``Class.method`` or
        ``module.Class.method`` as seen from ``info``."""
        parts = ref.split(".")
        for i in range(len(parts) - 1, 0, -1):
            module = info.modules.get(".".join(parts[:i]))
            if module is None:
                continue
            rest = parts[i:]
            head = self.export(module, rest[0])
            if head is None or len(rest) == 1:
                return head
            if len(rest) == 2 and self.is_class(head):
                return self.method(head, rest[1])
            return None
        head = self.export(info.rel, parts[0])
        if head is None or len(parts) == 1:
            return head
        if len(parts) == 2 and self.is_class(head):
            return self.method(head, parts[1])
        return None

    def _class_of(
        self, info: FileFacts, ref: str | None, owner: str | None = None, depth: int = 0
    ) -> str | None:
        """Class of the value ``ref`` describes: a class itself (constructed or
        annotated), or a function with an annotated return type. ``owner`` is
        the class whose methods ``self.name`` refers to."""
        if not ref or depth > 2:
            return None
        head, _, name = ref.partition(".")
        if owner and head in ("self", "cls") and name and "." not in name:
            sid = self.method(owner, name)
        else:
            sid = self.dotted(info, ref)
        if sid is None or self.is_class(sid):
            return sid
        home, sym = self._sym(sid)
        return self._class_of(home, sym.returns, depth=depth + 1)

    def _module_value_class(self, info: FileFacts, name: str) -> str | None:
        """Class of a module-level value such as ``db = Database()``, defined
        here or imported from the module that defines it."""
        if name in info.names:
            source, name = info.names[name]
            info = self.files.get(source, info)
        return self._class_of(info, info.body.local_types.get(name))

    def _unique_reachable_method(self, info: FileFacts, name: str) -> str | None:
        """The one method called ``name`` among classes defined in or imported
        by this file, or the one that the others override; None when there is
        none or the choice is ambiguous."""
        if name in _BUILTIN_METHODS:
            return None
        reach = self._reach.get(info.rel)
        if reach is None:
            seen = {info.rel, *info.imports}
            for local in info.names:
                sid = self.export(info.rel, local)
                if sid:
                    seen.add(sid[4:].split("::", 1)[0])
            reach = self._reach[info.rel] = sorted(seen)
        found = {self._first_definition(m) for rel in reach for m in self._methods.get(rel, {}).get(name, ())}
        return found.pop() if len(found) == 1 else None

    def _first_definition(self, method: str) -> str:
        """The method of the furthest base class that ``method`` overrides."""
        for _ in range(8):
            owner, _, name = method.rpartition(".")
            above = self.inherited(owner, name)
            if above is None or above == method:
                break
            method = above
        return method

    def call_target(self, info: FileFacts, sym: SymbolFacts, ref: tuple) -> tuple[str, bool] | None:
        """The symbol a call reaches, and whether that is certain."""
        target = self._certain_target(info, sym, ref)
        if target is not _UNKNOWN_RECEIVER:
            return (target, True) if target else None
        possible = self._unique_reachable_method(info, ref[2])
        return (possible, False) if possible else None

    def use_target(self, info: FileFacts, sym: SymbolFacts, ref: tuple) -> str | None:
        """The symbol named without a call, when that is certain."""
        target = self._certain_target(info, sym, ref)
        return None if target == _UNKNOWN_RECEIVER else target

    def _method_of(
        self, info: FileFacts, sym: SymbolFacts, ref: str, attr: str, owner: str | None
    ) -> str | None:
        """``attr`` on a value described by ``ref``."""
        cls = self._class_of(info, ref, owner)
        if cls is not None:
            return self.method(cls, attr)
        head = ref.partition(".")[0]
        hidden = head in self._local_names(sym)
        foreign = not hidden and (head in info.external or head in _BUILTIN_CLASSES)
        return None if foreign else _UNKNOWN_RECEIVER

    @staticmethod
    def _local_names(sym: SymbolFacts) -> set[str]:
        """Names that mean something else inside ``sym`` than in its module."""
        return sym.bound if sym.qual and not sym.is_class else set()

    def _certain_target(self, info: FileFacts, sym: SymbolFacts, ref: tuple) -> str | None:
        owner_id = f"sym:{info.rel}::{sym.owner}" if sym.owner else None
        local = self._local_names(sym)
        if ref[0] == "n":
            return None if ref[1] in local else self.export(info.rel, ref[1])
        if ref[0] == "s":
            return self.inherited(owner_id, ref[1]) if owner_id else None

        _, chain, attr = ref
        if chain is None:
            return _UNKNOWN_RECEIVER
        parts = chain.split(".")
        head = parts[0]
        if head in ("self", "cls") and owner_id:
            if len(parts) == 1:
                return self.method(owner_id, attr)
            if len(parts) == 2:
                attr_types = info.syms[sym.owner].attr_types  # type: ignore[index]
                if parts[1] in attr_types:
                    return self._method_of(info, sym, attr_types[parts[1]], attr, owner_id)
            return _UNKNOWN_RECEIVER
        if len(parts) == 1 and head in sym.local_types:
            return self._method_of(info, sym, sym.local_types[head], attr, owner_id)
        if head in local:
            return _UNKNOWN_RECEIVER
        if len(parts) == 1 and (cls := self._module_value_class(info, head)):
            return self.method(cls, attr)
        target = self.dotted(info, f"{chain}.{attr}")
        if target is not None:
            return target
        # Named by an import or a module-level definition: what it is, is known,
        # and it has no such method in this tree.
        known = (
            head in info.external
            or head in info.modules
            or head in info.names
            or head in info.body.local_types
            or self.export(info.rel, head) is not None
        )
        return None if known and len(parts) == 1 else _UNKNOWN_RECEIVER
