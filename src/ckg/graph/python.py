"""Python source → ``FileFacts``, using the standard ``ast`` module."""

from __future__ import annotations

import ast
import re
import sys
import warnings
from collections.abc import Iterator
from importlib.util import decode_source
from pathlib import Path, PurePosixPath

from ckg.graph.discovery import MAX_FILE_BYTES
from ckg.graph.facts import SIGNATURE_MAX, TEXT_MAX, FileFacts, SymbolFacts, summary
from ckg.text import count_tokens

FUNC_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)
_DOTTED_RE = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*\Z")
# Nodes without anything below them worth visiting.
_LEAVES = (ast.Constant, ast.expr_context, ast.operator, ast.cmpop, ast.unaryop, ast.boolop)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
# Generic types that stand for what is inside their brackets.
_TRANSPARENT = frozenset(
    {"Optional", "Annotated", "Final", "ClassVar", "Type", "type", "Required", "NotRequired"}
)
# Fields whose plain names are recorded elsewhere: calls, decorators, base classes.
_RECORDED = frozenset({"func", "decorator_list", "bases"})
_COMPOUND = (ast.If, ast.Try, ast.TryStar, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)
_BLOCKS = ("body", "orelse", "finalbody", "handlers", "cases")


def _read_source(path: Path) -> str | None:
    """Source text honouring BOMs and PEP 263; None when unusable."""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        return decode_source(path.read_bytes())
    except (OSError, SyntaxError, ValueError, LookupError):
        return None


def _parse(source: str) -> ast.Module | None:
    try:
        with warnings.catch_warnings():
            # An invalid escape in the project being indexed is not ours to report.
            warnings.simplefilter("ignore")
            return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _import_statements(body: list) -> Iterator[ast.Import | ast.ImportFrom]:
    """Every import statement at any depth, without visiting expressions."""
    stack = [body]
    while stack:
        for stmt in stack.pop():
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                yield stmt
            else:
                stack.extend(block for name in _BLOCKS if (block := getattr(stmt, name, None)))


def _doc(node: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    return summary(ast.get_docstring(node, clean=False) or "")


def _parameters(args: ast.arguments) -> str:
    """Parameter names with short defaults, without types."""

    def show(arg: ast.arg, default: ast.expr | None) -> str:
        if default is None:
            return arg.arg
        value = ast.unparse(default)
        return f"{arg.arg}={value if len(value) <= 12 else '…'}"

    positional = [*args.posonlyargs, *args.args]
    defaults = [None] * (len(positional) - len(args.defaults)) + args.defaults
    out = [show(a, d) for a, d in zip(positional, defaults, strict=True)]
    if args.posonlyargs:
        out.insert(len(args.posonlyargs), "/")
    if args.vararg:
        out.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        out.append("*")
    out += [show(a, d) for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True)]
    if args.kwarg:
        out.append(f"**{args.kwarg.arg}")
    return ", ".join(out)


def _signature(node: ast.AST) -> str:
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        return f"class {node.name}({bases})" if bases else f"class {node.name}"
    assert isinstance(node, FUNC_TYPES)
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    returns = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    sig = f"{prefix} {node.name}({ast.unparse(node.args)}){returns}"
    if len(sig) > SIGNATURE_MAX:
        sig = f"{prefix} {node.name}({_parameters(node.args)}){returns}"
    return " ".join(sig.split())[:TEXT_MAX]


def _dotted(expr: ast.AST) -> str | None:
    """``a.b.c`` for a pure name/attribute chain, else None."""
    parts: list[str] = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    if not isinstance(expr, ast.Name):
        return None
    parts.append(expr.id)
    return ".".join(reversed(parts))


def _type_ref(expr: ast.AST | None) -> str | None:
    """Class named by an annotation: ``Foo``, ``m.Foo``, ``"Foo"``, ``Foo | None``,
    ``Optional[Foo]``, ``Foo[int]``."""
    if expr is None:
        return None
    if isinstance(expr, ast.Constant):
        value = expr.value
        return value if isinstance(value, str) and _DOTTED_RE.match(value) else None
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        return _type_ref(expr.left) or _type_ref(expr.right)
    if isinstance(expr, ast.Subscript):
        outer = _dotted(expr.value)
        if outer and outer.rsplit(".", 1)[-1] in _TRANSPARENT:
            inner = expr.slice
            return _type_ref(inner.elts[0] if isinstance(inner, ast.Tuple) and inner.elts else inner)
        return outer
    return _dotted(expr)


def _call_ref(func: ast.AST) -> tuple | None:
    if isinstance(func, ast.Name):
        return ("n", func.id)
    if isinstance(func, ast.Attribute):
        recv = func.value
        if isinstance(recv, ast.Call) and isinstance(recv.func, ast.Name) and recv.func.id == "super":
            return ("s", func.attr)
        return ("a", _dotted(recv), func.attr)
    return None


def _target_names(target: ast.AST | None) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for item in target.elts:
            yield from _target_names(item)
    elif isinstance(target, ast.Starred):
        yield from _target_names(target.value)


def _bound_names(node: ast.AST) -> Iterator[str]:
    """Names a statement or clause binds in the scope around it."""
    if isinstance(node, ast.Assign):
        for target in node.targets:
            yield from _target_names(target)
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor, ast.NamedExpr)):
        yield from _target_names(node.target)
    elif isinstance(node, ast.withitem):
        yield from _target_names(node.optional_vars)
    elif isinstance(node, (*FUNC_TYPES, ast.ClassDef)):
        yield node.name


def _parameter_list(args: ast.arguments) -> list[ast.arg]:
    every = (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg)
    return [arg for arg in every if arg is not None]


def _scoped_names(node: ast.AST) -> set[str]:
    """Names that exist only inside ``node``: loop variables of a
    comprehension, parameters of a lambda or a nested function."""
    if isinstance(node, _COMPREHENSIONS):
        return {name for part in node.generators for name in _target_names(part.target)}
    if isinstance(node, (ast.Lambda, *FUNC_TYPES)):
        return {arg.arg for arg in _parameter_list(node.args)}
    return set()


def _collect_body(node: ast.AST, sym: SymbolFacts, self_attrs: dict[str, str] | None) -> None:
    """Record the calls, uses and visible value types inside one symbol.

    A class does not own what happens inside its methods and nested classes:
    those are separate symbols. ``self_attrs`` (methods only) receives
    ``self.x`` types for the owning class.
    """
    if isinstance(node, FUNC_TYPES):
        for arg in _parameter_list(node.args):
            sym.bound.add(arg.arg)
            annotated = _type_ref(arg.annotation)
            if annotated and arg not in (node.args.vararg, node.args.kwarg):
                sym.local_types[arg.arg] = annotated
    for deco in getattr(node, "decorator_list", ()):
        if not isinstance(deco, ast.Call):
            sym.called(_call_ref(deco), deco.lineno)

    def seen(ref: tuple | None, foreign: bool, hidden: frozenset[str]) -> tuple | None:
        """``ref`` as it reads from inside this symbol, None when it is not one."""
        if ref is None:
            return None
        if ref[0] == "s":
            return None if foreign else ref
        head = (ref[1] or "").partition(".")[0]
        if foreign and head in ("self", "cls"):  # a class defined in here has its own
            return None
        if head in hidden:
            return ("a", None, ref[2]) if ref[0] == "a" else None
        return ref

    # Node, whether it is inside another class, whether it is a type, and the
    # names that comprehensions and lambdas around it bind.
    stack: list[tuple[ast.AST, bool, bool, frozenset[str]]] = [(node, False, False, frozenset())]
    while stack:
        cur, foreign, typed, hidden = stack.pop()
        for name in cur._fields:
            value = getattr(cur, name, None)
            for child in value if value.__class__ is list else (value,):
                if not isinstance(child, ast.AST) or isinstance(child, _LEAVES):
                    continue
                if isinstance(child, ast.Name):
                    plain = not typed and name not in ("annotation", "returns", *_RECORDED)
                    if plain and isinstance(child.ctx, ast.Load) and child.id not in ("self", "cls"):
                        if ref := seen(("n", child.id), foreign, hidden):
                            sym.used(ref, child.lineno)
                    continue
                if sym.is_class and isinstance(child, (*FUNC_TYPES, ast.ClassDef)):
                    continue
                sym.bound.update(_bound_names(child))
                inner = hidden
                if scoped := _scoped_names(child):
                    inner = hidden | scoped
                if isinstance(child, ast.Call):
                    sym.called(seen(_call_ref(child.func), foreign, hidden), child.lineno)
                elif isinstance(child, ast.Attribute):
                    if not typed and name not in _RECORDED and isinstance(child.ctx, ast.Load):
                        ref = seen(_call_ref(child), foreign, hidden)
                        if ref and ref[0] == "a" and ref[1]:
                            sym.used(ref, child.lineno)
                elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                    _collect_assignment(child, sym, None if foreign else self_attrs)
                elif isinstance(child, ast.withitem):
                    target = child.optional_vars
                    if isinstance(target, ast.Name) and isinstance(child.context_expr, ast.Call):
                        opened = _dotted(child.context_expr.func)
                        if opened:
                            sym.local_types[target.id] = opened
                stack.append(
                    (
                        child,
                        foreign or isinstance(child, ast.ClassDef),
                        # A call inside an annotation, as in Annotated[T, Depends(f)], is code.
                        name in ("annotation", "returns") or (typed and not isinstance(cur, ast.Call)),
                        inner,
                    )
                )


def _collect_assignment(
    stmt: ast.Assign | ast.AnnAssign, sym: SymbolFacts, self_attrs: dict[str, str] | None
) -> None:
    if isinstance(stmt, ast.AnnAssign):
        targets: list[ast.expr] = [stmt.target]
        ref = _type_ref(stmt.annotation)
    else:
        targets = stmt.targets
        ref = None
    value = stmt.value
    if ref is None and isinstance(value, ast.Call):
        ref = _dotted(value.func)
    if ref is None and isinstance(value, ast.Name):
        ref = sym.local_types.get(value.id)
    if ref is None:
        return
    for target in targets:
        if isinstance(target, ast.Name):
            if sym.is_class:
                sym.attr_types.setdefault(target.id, ref)
            else:
                sym.local_types[target.id] = ref
        elif (
            self_attrs is not None
            and isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
        ):
            self_attrs.setdefault(target.attr, ref)


class ModuleIndex:
    """Maps import statements to files of the tree.

    An absolute import ``a.b.c`` is tried against the plausible source roots
    (the tree, ``src/``, parents of top-level packages), then against the tree
    being the package ``pkg_root`` itself, then, unless it names a module of
    the standard library, next to the importing file and finally as a path suffix when exactly one file matches.
    """

    def __init__(self, rels: list[str], pkg_root: str) -> None:
        self.pkg_root = pkg_root
        self.by_parts: dict[tuple[str, ...], str] = {}
        suffixes: dict[tuple[str, ...], list[str]] = {}
        package_dirs: set[tuple[str, ...]] = set()
        for rel in rels:
            parts = PurePosixPath(rel).with_suffix("").parts
            if parts[-1] == "__init__":
                parts = parts[:-1]
                package_dirs.add(parts)
            self.by_parts.setdefault(parts, rel)
            for i in range(1, len(parts)):
                suffixes.setdefault(parts[i:], []).append(rel)
        self.unique_suffix = {
            parts: found[0] for parts, found in suffixes.items() if len(found) == 1 and len(parts) >= 2
        }
        roots = {(), ("src",)}
        roots.update(p[:-1] for p in package_dirs if p and p[:-1] not in package_dirs)
        self.roots = sorted(roots, key=lambda r: (len(r), r))

    def absolute(self, parts: tuple[str, ...], importer: str) -> str | None:
        for root in self.roots:
            found = self.by_parts.get(root + parts)
            if found is not None:
                return found
        if parts[0] == self.pkg_root:
            found = self.by_parts.get(parts[1:])
            if found is not None:
                return found
        if parts[0] in sys.stdlib_module_names:  # ``import types`` next to a types.py
            return None
        here = PurePosixPath(importer).parent.parts
        found = self.by_parts.get(here + parts)
        if found is not None:
            return found
        return self.unique_suffix.get(parts)

    def relative_base(self, importer: str, level: int) -> tuple[str, ...] | None:
        """Package directory a ``from .`` import is relative to, or None when
        it climbs out of the package."""
        here = PurePosixPath(importer).parent.parts
        up = level - 1
        if up > len(here):
            return None
        base = here[: len(here) - up]
        if up and base not in self.by_parts:
            return None
        return base


def _collect_imports(mod: ast.Module, info: FileFacts, index: ModuleIndex) -> None:
    """Bind imported names to files of the tree, wherever the import sits."""

    def bind_module(name: str, target: str) -> None:
        info.modules[name] = target
        if target != info.rel:
            info.imports.add(target)

    for node in _import_statements(mod.body):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = tuple(alias.name.split("."))
                target = index.absolute(parts, info.rel)
                if target is None:
                    info.external.add(alias.asname or parts[0])
                    continue
                if alias.asname:
                    bind_module(alias.asname, target)
                    continue
                bind_module(alias.name, target)
                for i in range(1, len(parts)):
                    parent = index.absolute(parts[:i], info.rel)
                    if parent is not None:
                        info.modules.setdefault(".".join(parts[:i]), parent)
        elif isinstance(node, ast.ImportFrom):
            mod_parts = tuple(node.module.split(".")) if node.module else ()
            if node.level:
                base = index.relative_base(info.rel, node.level)
                if base is None:
                    continue
                full = base + mod_parts
                source = index.by_parts.get(full)

                def resolve(parts: tuple[str, ...]) -> str | None:
                    return index.by_parts.get(parts)
            else:
                if not mod_parts:
                    continue
                full = mod_parts
                source = index.absolute(full, info.rel)

                def resolve(parts: tuple[str, ...]) -> str | None:
                    return index.absolute(parts, info.rel)

            if source is not None and source != info.rel:
                info.imports.add(source)
            for alias in node.names:
                local = alias.asname or alias.name
                if alias.name == "*":
                    if source is not None:
                        info.stars.append(source)
                    continue
                submodule = resolve(full + (alias.name,))
                if submodule is not None:
                    bind_module(local, submodule)
                elif source is not None:
                    info.names[local] = (source, alias.name)
                else:
                    info.external.add(local)


def _definitions(body: list) -> Iterator[ast.stmt]:
    """Statements of a module or class. Those inside ``if``, ``try``, ``with``
    and loops follow the statement itself: version- and dependency-specific
    definitions live there."""
    for stmt in body:
        yield stmt
        if isinstance(stmt, _COMPOUND):
            for name in _BLOCKS:
                for sub in getattr(stmt, name, ()):
                    yield from _definitions(sub.body if isinstance(sub, ast.ExceptHandler) else [sub])


def _head(stmt: ast.stmt) -> list[ast.AST]:
    """The parts of a compound statement that are not its blocks."""
    parts = [getattr(stmt, name, None) for name in ("test", "iter", "target")]
    parts += getattr(stmt, "items", ())
    parts += [ast.Expr(h.type) for h in getattr(stmt, "handlers", ()) if h.type is not None]
    return [part for part in parts if part is not None]


def _symbol(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, owner: str | None) -> SymbolFacts:
    signature = _signature(node)
    doc = _doc(node)
    is_class = isinstance(node, ast.ClassDef)
    return SymbolFacts(
        qual=f"{owner}.{node.name}" if owner else node.name,
        is_class=is_class,
        text=f"{signature}. {doc}" if doc else signature,
        line=node.lineno,
        end=node.end_lineno or node.lineno,
        start=min([node.lineno, *(d.lineno for d in node.decorator_list)]),
        signature=signature,
        doc=doc,
        owner=owner,
        returns=None if isinstance(node, ast.ClassDef) else _type_ref(node.returns),
    )


def scan_python(path: Path, rel: str, index: ModuleIndex) -> FileFacts:
    """Everything the graph needs to know about one Python file. A file that
    does not parse still contributes its text and tokens."""
    info = FileFacts(rel=rel, text=f"Python module {rel}")
    source = _read_source(path)
    if source is None:
        return info
    info.terms = dict(count_tokens(source))
    mod = _parse(source)
    if mod is None:
        info.parsed = False
        return info
    info.text = _doc(mod) or info.text
    _collect_imports(mod, info, index)

    for node in _definitions(mod.body):
        if isinstance(node, (*FUNC_TYPES, ast.ClassDef)):
            _define(node, None, info, None)
        elif not isinstance(node, (ast.Import, ast.ImportFrom)):
            # _collect_body looks below the node it is given
            parts = _head(node) if isinstance(node, _COMPOUND) else [node]
            _collect_body(ast.Module(body=parts, type_ignores=[]), info.body, None)  # type: ignore[arg-type]
    return info


def _is_overload(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any((_dotted(d) or "").rpartition(".")[2] == "overload" for d in node.decorator_list)


def _define(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    owner: str | None,
    info: FileFacts,
    self_attrs: dict[str, str] | None,
) -> None:
    """Record a function or a class with everything defined in it."""
    if not isinstance(node, ast.ClassDef):
        sym = _symbol(node, owner)
        sym.stub = _is_overload(node)
        sym = info.define(sym)
        if not sym.stub:
            _collect_body(node, sym, self_attrs)
        return
    cls = info.define(_symbol(node, owner))
    cls.bases += [b for b in map(_dotted, node.bases) if b and b not in cls.bases]
    _collect_body(node, cls, None)
    for sub in _definitions(node.body):
        if isinstance(sub, (*FUNC_TYPES, ast.ClassDef)):
            _define(sub, cls.qual, info, cls.attr_types)
