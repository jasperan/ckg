"""TypeScript / JavaScript source → ``FileFacts``, using tree-sitter."""

from __future__ import annotations

import itertools
import json
import posixpath
import re
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any

from ckg.graph.discovery import JS_EXTS, MAX_FILE_BYTES, TS_EXTS, language_label, language_of
from ckg.graph.facts import SIGNATURE_MAX, TEXT_MAX, FileFacts, SymbolFacts, summary
from ckg.text import count_tokens

SCRIPT_EXTS = (*TS_EXTS, *JS_EXTS)

_CLASS_TYPES = frozenset({"class_declaration", "abstract_class_declaration", "class"})
_TYPE_DECL_TYPES = frozenset({"interface_declaration", "type_alias_declaration", "enum_declaration"})
_METHOD_TYPES = frozenset({"method_definition", "method_signature", "abstract_method_signature"})
_FIELD_TYPES = frozenset({"field_definition", "public_field_definition"})
_FUNCTION_DECL_TYPES = frozenset(
    {"function_declaration", "generator_function_declaration", "function_signature"}
)
_STUB_TYPES = frozenset({"function_signature", "method_signature"})
_FUNCTION_VALUES = frozenset({"arrow_function", "function_expression", "function"})

Node = Any  # tree_sitter.Node; imported lazily, so Python-only projects never load it


# --------------------------------------------------------------------------- #
# Module resolution
# --------------------------------------------------------------------------- #

_JSONC_RE = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.DOTALL)
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


def _read_jsonc(path: Path) -> dict:
    """A tsconfig-style JSON file (comments, trailing commas), or {}."""
    try:
        text = _JSONC_RE.sub(lambda m: m.group(1) or "", path.read_text(encoding="utf-8-sig"))
        data = json.loads(_TRAILING_COMMA_RE.sub(r"\1", text))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _join(base: str, spec: str) -> str | None:
    """``spec`` relative to ``base``, or None when it leaves the tree."""
    path = posixpath.normpath(posixpath.join(base, spec))
    return None if path == ".." or path.startswith("../") else path


class ScriptIndex:
    """Maps import specifiers to files of the tree.

    Handles relative paths, ``baseUrl``/``paths`` of the nearest tsconfig or
    jsconfig, and packages of the same monorepo imported by name.
    """

    def __init__(self, tree: Path, rels: list[str]) -> None:
        self.rels = set(rels)
        # directory → (base directory, [(prefix, suffix, targets)], has baseUrl)
        self.configs: dict[str, tuple[str, list[tuple[str, str, list[str]]], bool]] = {}
        self.packages: dict[str, tuple[str, list[str]]] = {}
        dirs = {""}
        for rel in rels:
            parent = PurePosixPath(rel).parent
            dirs.update(p.as_posix() if p.as_posix() != "." else "" for p in (parent, *parent.parents))
        for directory in sorted(dirs):
            self._read_directory(tree, directory)

    def _read_directory(self, tree: Path, directory: str) -> None:
        for name in ("tsconfig.json", "jsconfig.json"):
            if (tree / directory / name).is_file():
                options = self._compiler_options(tree, posixpath.join(directory, name))
                if options:
                    self.configs[directory] = options
                    break
        manifest = tree / directory / "package.json"
        if directory and manifest.is_file():
            data = _read_jsonc(manifest)
            package = data.get("name")
            if isinstance(package, str) and package:
                entries = [
                    data[k] for k in ("source", "types", "module", "main") if isinstance(data.get(k), str)
                ]
                self.packages[package] = (directory, entries)

    def _compiler_options(self, tree: Path, rel: str, depth: int = 0):
        data = _read_jsonc(tree / rel)
        directory = posixpath.dirname(rel)
        options = data.get("compilerOptions")
        options = options if isinstance(options, dict) else {}
        base_url, paths = options.get("baseUrl"), options.get("paths")
        if not isinstance(base_url, str) and not isinstance(paths, dict):
            parent = data.get("extends")
            if isinstance(parent, str) and parent.startswith(".") and depth < 4:
                target = _join(directory, parent if parent.endswith(".json") else f"{parent}.json")
                return self._compiler_options(tree, target, depth + 1) if target else None
            return None
        base = _join(directory, base_url) if isinstance(base_url, str) else directory
        if base is None:
            return None
        patterns = []
        for pattern, targets in (paths if isinstance(paths, dict) else {}).items():
            if isinstance(targets, list):
                prefix, star, suffix = pattern.partition("*")
                patterns.append(
                    (prefix, suffix if star else "\0", [t for t in targets if isinstance(t, str)])
                )
        patterns.sort(key=lambda p: -len(p[0]))  # the longest prefix wins, as in tsc
        return base, patterns, isinstance(base_url, str)

    def signature(self) -> list:
        """What resolution depends on besides the file list, for cache keys."""
        return [sorted(self.configs.items()), sorted(self.packages.items())]

    def _file(self, candidate: str | None) -> str | None:
        if candidate is None:
            return None
        suffix = PurePosixPath(candidate).suffix.lower()
        attempts = [candidate]
        if suffix in JS_EXTS:  # "./x.js" in TypeScript source names x.ts
            attempts[:0] = [candidate[: -len(suffix)] + ext for ext in SCRIPT_EXTS]
        attempts += [candidate + ext for ext in SCRIPT_EXTS]
        attempts += [posixpath.join(candidate, "index") + ext for ext in SCRIPT_EXTS]
        return next((a for a in attempts if a in self.rels), None)

    def resolve(self, importer: str, spec: str) -> str | None:
        if not spec:
            return None
        here = PurePosixPath(importer).parent
        if spec.startswith("."):
            return self._file(_join(here.as_posix(), spec))
        for parent in (here, *here.parents):
            directory = "" if parent.as_posix() == "." else parent.as_posix()
            if directory in self.configs:
                found = self._aliased(self.configs[directory], spec)
                if found:
                    return found
                break
        return self._package(spec)

    def _aliased(self, config: tuple, spec: str) -> str | None:
        base, patterns, has_base_url = config
        for prefix, suffix, targets in patterns:
            if suffix == "\0":
                if spec != prefix:
                    continue
                middle = ""
            elif spec.startswith(prefix) and spec.endswith(suffix) and len(spec) >= len(prefix + suffix):
                middle = spec[len(prefix) : len(spec) - len(suffix)]
            else:
                continue
            for target in targets:
                found = self._file(_join(base, target.replace("*", middle, 1)))
                if found:
                    return found
        return self._file(_join(base, spec)) if has_base_url else None

    def _package(self, spec: str) -> str | None:
        parts = spec.split("/")
        name = "/".join(parts[:2]) if spec.startswith("@") else parts[0]
        if name not in self.packages:
            return None
        directory, entries = self.packages[name]
        rest = spec[len(name) + 1 :]
        if rest:
            candidates = [rest, f"src/{rest}"]
        else:
            candidates = [*entries, "src/index", "index", "src/main"]
        return next((f for c in candidates if (f := self._file(_join(directory, c)))), None)


# --------------------------------------------------------------------------- #
# Syntax tree helpers
# --------------------------------------------------------------------------- #


@cache
def _parser(kind: str):
    from tree_sitter import Language, Parser

    if kind == "javascript":
        import tree_sitter_javascript as js_grammar

        return Parser(Language(js_grammar.language()))
    import tree_sitter_typescript as ts_grammar

    return Parser(Language(ts_grammar.language_tsx() if kind == "tsx" else ts_grammar.language_typescript()))


def _grammar(rel: str) -> str:
    suffix = PurePosixPath(rel).suffix.lower()
    if suffix == ".tsx":
        return "tsx"
    return "typescript" if suffix in TS_EXTS else "javascript"


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _collapse(text: str) -> str:
    return " ".join(text.split())[:TEXT_MAX]


def _field(node: Node, name: str) -> Node | None:
    return node.child_by_field_name(name)


def _child(node: Node, *types: str) -> Node | None:
    return next((c for c in node.named_children if c.type in types), None)


def _comment_text(node: Node) -> str:
    """First sentence of a comment, without its markers, tags and directives."""
    text = _text(node).strip()
    text = text.removeprefix("/*").removesuffix("*/") if text.startswith("/*") else text.lstrip("/")
    lines = [line.strip().lstrip("*").strip() for line in text.splitlines()]
    skipped = ("@", "eslint", "prettier", "ts-", "#region", "Copyright")
    described = list(itertools.dropwhile(lambda line: not line or line.startswith(skipped), lines))
    return summary("\n".join(itertools.takewhile(lambda line: not line.startswith("@"), described)))


def _parameter_names(parameters: Node) -> str:
    names = []
    for child in parameters.named_children:
        if child.type == "comment":
            continue
        pattern = _field(child, "pattern") or _field(child, "left") or child
        name = "{…}" if pattern.type == "object_pattern" else _collapse(_text(pattern))
        names.append(name + ("?" if child.type == "optional_parameter" else ""))
    return ", ".join(names)


def _signature(node: Node, function: Node) -> str:
    """Head of a declaration without its type parameters and, when long,
    without its parameter types."""
    if node.type == "type_alias_declaration":
        return f"type {_text(_field(node, 'name'))}"
    parameters = _field(function, "parameters") or _field(function, "parameter")
    body = _field(function, "body")
    generics = _field(function, "type_parameters")
    if parameters is None:  # a class, interface, enum or untyped member
        end = (body.start_byte if body is not None else node.end_byte) - node.start_byte
        whole = node.text[:end]
        if generics is not None:
            whole = whole.replace(generics.text, b"", 1)
        return _collapse(whole.decode("utf-8", "replace"))
    until = generics if generics is not None else parameters
    head = _collapse(node.text[: until.start_byte - node.start_byte].decode("utf-8", "replace"))
    head = head.removesuffix("async").rstrip().removesuffix("=").rstrip()
    returns = _collapse(_text(_field(function, "return_type")))
    returns = returns if len(returns) <= SIGNATURE_MAX // 2 else ""
    types = _collapse(_text(parameters))
    types = types if types.startswith("(") else f"({types})"
    if len(head) + len(types) + len(returns) > SIGNATURE_MAX:
        types = f"({_parameter_names(parameters)})"
    return f"{head}{types.replace('( ', '(').replace(', )', ')').replace(' )', ')')}{returns}"


def _string(node: Node | None) -> str:
    text = _text(node)
    return text[1:-1] if len(text) >= 2 and text[0] in "'\"`" and text[-1] == text[0] else ""


def _chain(node: Node) -> str | None:
    """``a.b.c`` for a pure name/member chain (``this`` reads as ``self``)."""
    if node.type == "identifier":
        return _text(node)
    if node.type == "this":
        return "self"
    if node.type == "non_null_expression" and node.named_children:
        return _chain(node.named_children[0])
    if node.type == "member_expression":
        base = _chain(node.child_by_field_name("object"))
        return f"{base}.{_text(_field(node, 'property'))}" if base else None
    return None


def _call_ref(node: Node | None) -> tuple | None:
    if node is None:
        return None
    if node.type == "identifier":
        return ("n", _text(node))
    if node.type == "member_expression":
        receiver, name = _field(node, "object"), _text(_field(node, "property"))
        if receiver is None or not name:
            return None
        return ("s", name) if receiver.type == "super" else ("a", _chain(receiver), name)
    return None


# Where a plain name is a value: parent type → the field it must be in, if any.
_VALUE_PLACES = {
    **dict.fromkeys(
        (
            "arguments",
            "return_statement",
            "array",
            "binary_expression",
            "ternary_expression",
            "spread_element",
        )
    ),
    **dict.fromkeys(("jsx_expression", "as_expression", "parenthesized_expression", "template_substitution")),
    **dict.fromkeys(("satisfies_expression", "unary_expression", "expression_statement", "await_expression")),
    **dict.fromkeys(("pair", "variable_declarator", "public_field_definition", "field_definition"), "value"),
    **dict.fromkeys(("assignment_expression", "assignment_pattern"), "right"),
    "arrow_function": "body",
    "member_expression": "object",
}


def _value_ref(node: Node, parent: Node) -> tuple | None:
    """A function, class or property named in ``node`` without calling it."""
    if node.type == "shorthand_property_identifier":
        return ("n", _text(node))
    if node.type == "member_expression":
        called = parent.type == "call_expression" and _field(parent, "function") == node
        assigned = parent.type == "assignment_expression" and _field(parent, "left") == node
        ref = None if called or assigned else _call_ref(node)
        return ref if ref and ref[0] == "a" and ref[1] else None
    if node.type != "identifier" or parent.type not in _VALUE_PLACES:
        return None
    place = _VALUE_PLACES[parent.type]
    return ("n", _text(node)) if place is None or _field(parent, place) == node else None


def _bound_names(node: Node) -> list[str]:
    """Names a parameter, variable or nested function declares."""
    if node.type in ("required_parameter", "optional_parameter"):
        target = _field(node, "pattern")
    elif node.type in ("variable_declarator", *_FUNCTION_DECL_TYPES):
        target = _field(node, "name")
    elif node.type == "formal_parameters":  # JavaScript: bare patterns
        return [_text(c) for c in node.named_children if c.type == "identifier"]
    else:
        return []
    if target is None:
        return []
    if target.type == "identifier":
        return [_text(target)]
    return [_text(c) for c in target.named_children if c.type == "shorthand_property_identifier_pattern"]


def _type_name(annotation: Node | None) -> str | None:
    """Class or interface an annotation names, looking through generics,
    ``Promise<T>`` and ``T | null``."""
    if annotation is None:
        return None
    stack = [annotation]
    while stack:
        node = stack.pop(0)
        if node.type in ("type_identifier", "nested_type_identifier"):
            name = _text(node)
            if name != "Promise":
                return name
            continue
        if node.type in ("type_annotation", "union_type", "generic_type", "type_arguments", "readonly_type"):
            stack[:0] = node.named_children
    return None


def _function_value(node: Node | None) -> Node | None:
    """The function a value holds: itself, or the first argument of a wrapper
    such as ``memo(() => …)``, ``forwardRef(function …)`` or ``useCallback``."""
    if node is None or node.type in _FUNCTION_VALUES:
        return node
    if node.type == "call_expression":
        arguments = _field(node, "arguments")
        first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
        if first is not None and (first.type in _FUNCTION_VALUES or first.type == "call_expression"):
            return _function_value(first)
    return None


# --------------------------------------------------------------------------- #
# Scanner
# --------------------------------------------------------------------------- #


class _Scanner:
    def __init__(self, info: FileFacts, index: ScriptIndex) -> None:
        self.info = info
        self.index = index

    # -- imports ------------------------------------------------------------ #

    def _target(self, node: Node | None) -> str | None:
        target = self.index.resolve(self.info.rel, _string(node))
        if target is not None and target != self.info.rel:
            self.info.imports.add(target)
        return target

    def _bind(self, local: str, target: str | None, exported: str) -> None:
        if not local:
            return
        if target is not None:
            self.info.names[local] = (target, exported)
        else:
            self.info.external.add(local)

    def _bind_module(self, local: str, target: str | None) -> None:
        if not local:
            return
        if target is not None:
            self.info.modules[local] = target
        else:
            self.info.external.add(local)

    def import_statement(self, node: Node) -> None:
        target = self._target(_field(node, "source"))
        clause = _child(node, "import_clause")
        for child in clause.named_children if clause is not None else ():
            if child.type == "identifier":
                self._bind(_text(child), target, "default")
            elif child.type == "namespace_import":
                self._bind_module(_text(_child(child, "identifier")), target)
            elif child.type == "named_imports":
                for spec in child.named_children:
                    if spec.type == "import_specifier":
                        name = _text(_field(spec, "name"))
                        self._bind(_text(_field(spec, "alias")) or name, target, name)

    def export_clause(self, node: Node) -> None:
        """``export { a as b }``, with or without ``from``, and ``export *``."""
        source = _field(node, "source")
        target = self._target(source) if source is not None else self.info.rel
        if target is None:
            return
        clause = _child(node, "export_clause")
        if clause is None:
            namespace = _child(node, "namespace_export")
            if namespace is not None:
                self._bind_module(_text(_child(namespace, "identifier")), target)
            elif source is not None:
                self.info.stars.append(target)
            return
        for spec in clause.named_children:
            if spec.type != "export_specifier":
                continue
            name = _text(_field(spec, "name"))
            exported = _text(_field(spec, "alias")) or name
            if source is None and exported == "default":
                self.info.default = name
            elif source is not None or exported != name:
                self.info.names.setdefault(exported, (target, name))

    def _require(self, declarator: Node, call: Node) -> bool:
        """``const x = require("./y")``, ``const { a: b } = await import("./y")``."""
        function = _field(call, "function")
        if function is None or _text(function) not in ("require", "import"):
            return False
        arguments = _field(call, "arguments")
        target = self._target(_child(arguments, "string") if arguments is not None else None)
        name = _field(declarator, "name")
        if name is None:
            return True
        if name.type == "identifier":
            self._bind_module(_text(name), target)
        elif name.type == "object_pattern":
            for item in name.named_children:
                if item.type == "shorthand_property_identifier_pattern":
                    self._bind(_text(item), target, _text(item))
                elif item.type == "pair_pattern":
                    self._bind(_text(_field(item, "value")), target, _text(_field(item, "key")))
        return True

    # -- symbols ------------------------------------------------------------ #

    def body(
        self, node: Node, sym: SymbolFacts, attrs: dict[str, str] | None, skip: Node | None = None
    ) -> None:
        """Record calls and visible value types below ``node``."""
        # Inside a nested class, ``this`` is not the outer one.
        stack = [(node, False)]
        while stack:
            cur, foreign = stack.pop()
            kind = cur.type
            line = cur.start_point[0] + 1
            if kind == "call_expression":
                function = _field(cur, "function")
                if function is not None and function.type == "import":
                    arguments = _field(cur, "arguments")
                    self._target(_child(arguments, "string") if arguments is not None else None)
                elif call := _call_ref(function):
                    own = call[0] == "s" or (call[0] == "a" and (call[1] or "").partition(".")[0] == "self")
                    if not (foreign and own):
                        sym.called(call, line)
            elif kind == "new_expression":
                constructor = _chain(_field(cur, "constructor") or cur)
                if constructor:
                    self._construct(sym, constructor, line)
            elif kind in ("jsx_opening_element", "jsx_self_closing_element"):
                name = _chain(_field(cur, "name") or cur)
                if name and (name[0].isupper() or "." in name):  # lower case is an HTML tag
                    self._construct(sym, name, line)
            elif kind == "variable_declarator":
                self._value_type(_field(cur, "name"), cur, sym)
            elif kind in ("required_parameter", "optional_parameter"):
                pattern = _field(cur, "pattern")
                ref = _type_name(_field(cur, "type"))
                if ref and pattern is not None and pattern.type == "identifier":
                    sym.local_types[_text(pattern)] = ref
                    if attrs is not None and _child(cur, "accessibility_modifier") is not None:
                        attrs.setdefault(_text(pattern), ref)  # constructor(private db: Database)
            elif kind == "assignment_expression" and attrs is not None:
                left, right = _field(cur, "left"), _field(cur, "right")
                if left is not None and right is not None and right.type == "new_expression":
                    chain = _chain(left)
                    made = _chain(_field(right, "constructor") or right)
                    if chain and made and chain.startswith("self.") and chain.count(".") == 1:
                        attrs.setdefault(chain[5:], made)
            if sym.qual and cur != node:
                sym.bound.update(_bound_names(cur))
            nested = foreign or (kind in _CLASS_TYPES and cur != node)
            for child in cur.named_children:
                if child == skip:
                    continue
                stack.append((child, nested))
                value = _value_ref(child, cur)
                if value and not (nested and value[1].partition(".")[0] == "self"):
                    sym.used(value, child.start_point[0] + 1)

    def _construct(self, sym: SymbolFacts, name: str, line: int) -> None:
        head, _, attr = name.rpartition(".")
        sym.called(("a", head, attr) if head else ("n", name), line)

    def _value_type(self, name: Node | None, declarator: Node, sym: SymbolFacts) -> None:
        if name is None or name.type != "identifier":
            return
        ref = _type_name(_field(declarator, "type"))
        value = _field(declarator, "value")
        if value is not None and value.type == "await_expression" and value.named_children:
            value = value.named_children[0]
        if ref is None and value is not None:
            if value.type == "new_expression":
                ref = _chain(_field(value, "constructor") or value)
            elif value.type == "call_expression":
                ref = _chain(_field(value, "function") or value)
        if ref:
            sym.local_types[_text(name)] = ref

    def _symbol(self, node: Node, qual: str, doc: str, *, is_class: bool = False, owner: str | None = None):
        """Facts of a declaration; ``node`` spans it."""
        function = _function_value(_field(node, "value")) or node
        signature = _signature(node, function)
        sym = SymbolFacts(
            qual=qual,
            is_class=is_class,
            text=f"{signature}. {doc}" if doc else signature,
            line=node.start_point[0] + 1,
            end=node.end_point[0] + 1,
            signature=signature,
            doc=doc,
            owner=owner,
            returns=_type_name(_field(function, "return_type")),
            stub=node.type in _STUB_TYPES,
        )
        return self.info.define(sym)

    def _class(self, node: Node, name: str, doc: str) -> None:
        cls = self._symbol(node, name, doc, is_class=True)
        heritage = _child(node, "class_heritage")
        if heritage is not None:
            match = re.search(r"\bextends\s+([\w$]+(?:\s*\.\s*[\w$]+)*)", _text(heritage))
            if match:
                cls.bases = [re.sub(r"\s", "", match.group(1))]
        body = _field(node, "body")
        self.body(node, cls, None, skip=body)  # decorators and heritage only
        comment = ""
        for member in body.named_children if body is not None else ():
            if member.type == "comment":
                comment = _comment_text(member)
                continue
            doc, comment = comment, ""
            name_node = _field(member, "name") or _field(member, "property")
            if name_node is None:
                continue
            member_name = _text(name_node)
            if member.type in _METHOD_TYPES or _function_value(_field(member, "value")) is not None:
                method = self._symbol(member, f"{name}.{member_name}", doc, owner=name)
                self.body(member, method, cls.attr_types)
            elif member.type in _FIELD_TYPES:
                cls.bound.add(member_name)
                value = _field(member, "value")
                ref = _type_name(_field(member, "type"))
                if ref is None and value is not None and value.type == "new_expression":
                    ref = _chain(_field(value, "constructor") or value)
                if ref:
                    cls.attr_types.setdefault(member_name, ref)
                self.body(member, cls, None)

    def _variables(self, node: Node, doc: str) -> None:
        for declarator in node.named_children:
            if declarator.type != "variable_declarator":
                continue
            name, value = _field(declarator, "name"), _field(declarator, "value")
            call = (
                value.named_children[0] if value is not None and value.type == "await_expression" else value
            )
            if call is not None and call.type == "call_expression" and self._require(declarator, call):
                continue
            if name is not None and name.type == "identifier" and _function_value(value) is not None:
                self.body(declarator, self._symbol(declarator, _text(name), doc), None)
            else:
                self.info.body.bound.update(_bound_names(declarator))
                self.body(declarator, self.info.body, None)

    def declaration(self, node: Node, doc: str, *, default: bool = False) -> bool:
        name = _text(_field(node, "name"))
        if node.type in _FUNCTION_DECL_TYPES or (default and node.type in _FUNCTION_VALUES):
            name = name or "default"
            self.body(node, self._symbol(node, name, doc), None)
        elif node.type in _CLASS_TYPES:
            name = name or "default"
            self._class(node, name, doc)
        elif node.type in _TYPE_DECL_TYPES:
            self._symbol(node, name, doc, is_class=True)
        elif node.type in ("lexical_declaration", "variable_declaration"):
            self._variables(node, doc)
            return True
        else:
            return False
        if default:
            self.info.default = name
        return True

    def module(self, root: Node) -> None:
        comment = ""
        for node in root.named_children:
            if node.type == "comment":
                comment = _comment_text(node)
                continue
            doc, comment = comment, ""
            if node.type == "import_statement":
                self.import_statement(node)
            elif node.type == "export_statement":
                default = any(c.type == "default" for c in node.children)
                inner = _field(node, "declaration") or _field(node, "value")
                if inner is None:
                    self.export_clause(node)
                elif not self.declaration(inner, doc, default=default):
                    if default and inner.type == "identifier":
                        self.info.default = _text(inner)
                    elif default and _function_value(inner) is not None:
                        self.body(inner, self._symbol(inner, "default", doc), None)
                    else:
                        self.body(inner, self.info.body, None)
            elif not self.declaration(node, doc):
                self.body(node, self.info.body, None)


def scan_typescript(path: Path, rel: str, index: ScriptIndex) -> FileFacts:
    """Everything the graph needs to know about one TypeScript/JavaScript file."""
    info = FileFacts(rel=rel, text=f"{language_label(language_of(rel))} module {rel}")
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return info
        source = path.read_bytes()
    except OSError:
        return info
    info.terms = dict(count_tokens(source.decode("utf-8", "replace")))
    root = _parser(_grammar(rel)).parse(source).root_node
    info.parsed = not root.has_error
    first = root.named_children[0] if root.named_children else None
    if first is not None and first.type == "comment":
        info.text = _comment_text(first) or info.text
    _Scanner(info, index).module(root)
    return info
