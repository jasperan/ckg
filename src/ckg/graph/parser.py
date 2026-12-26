"""AST-based code graph parser.

Walks a Python source tree with the standard ``ast`` module and extracts:

- File nodes and symbol nodes (top-level functions, classes, methods), each
  with a short descriptive text (signature, first docstring line)
- Import edges (file → file)
- Call edges (symbol → symbol), resolved through each file's imports
- Co-edit edges (file ↔ file) from git history, weighted by how often the
  pair changed together

Edge kinds:
  contains — file contains a symbol (file → sym)
  import   — module A imports module B
  call     — symbol A calls symbol B
  co_edit  — two files changed in the same commit (stored once, a < b;
             ``weight`` is the number of such commits)

Call resolution is deliberately conservative. A call becomes an edge only
when its target can be named: a symbol bound in the calling file (defined
there or imported), a method reached through ``self``/``super()``, an
attribute of an imported module, or a method on a value whose class is
visible from a constructor call or annotation. A method call on a receiver of
unknown type is linked only when exactly one class reachable from the calling
file defines that method. Matching bare names across the whole tree is never
done: on real projects it links every ``x.get()`` to every ``get``.
"""

from __future__ import annotations

import ast
import os
import posixpath
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from functools import cache
from importlib.util import decode_source
from pathlib import Path, PurePosixPath

SCHEMA_VERSION = 3
CACHE_VERSION = 1

_SKIP_DIRS = frozenset(
    {
        "__pycache__",
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        ".tox",
        ".nox",
        "node_modules",
        "site-packages",
        ".ckg",
        ".eggs",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)
# Build output of setuptools/poetry: only at the top of the tree, where a real
# package of that name is not expected.
_SKIP_TOP_DIRS = frozenset({"build", "dist"})
_PY_EXTS = (".py",)
_TS_EXTS = (".ts", ".tsx")
_JS_EXTS = (".js", ".jsx", ".mjs", ".cjs")
_SOURCE_EXTS = _PY_EXTS + _TS_EXTS + _JS_EXTS
_LANGUAGE_BY_EXT = (
    {ext: "python" for ext in _PY_EXTS}
    | {ext: "typescript" for ext in _TS_EXTS}
    | {ext: "javascript" for ext in _JS_EXTS}
)
_LANGUAGE_LABEL = {"python": "Python", "typescript": "TypeScript", "javascript": "JavaScript"}
_MAX_FILE_BYTES = 1_000_000
_TEXT_MAX = 200

# Methods of builtin containers, strings and files. A call such as ``x.get()``
# on a receiver of unknown type is far more likely to be one of these than a
# project method of the same name.
_BUILTIN_METHODS = frozenset(
    name
    for typ in (dict, list, str, bytes, bytearray, set, frozenset, tuple, int, float)
    for name in dir(typ)
    if not name.startswith("_")
) | {"read", "write", "close", "flush", "seek", "tell", "readline", "readlines", "writelines"}

_DOTTED_RE = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*\Z")
_FUNC_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)


# --------------------------------------------------------------------------- #
# File discovery
# --------------------------------------------------------------------------- #


def _skipped(parts: tuple[str, ...]) -> bool:
    dirs = parts[:-1]
    return bool(_SKIP_DIRS.intersection(dirs)) or bool(dirs and dirs[0] in _SKIP_TOP_DIRS)


def _language(rel: str) -> str:
    """Language of a source path (``python``, ``typescript``, ``javascript``)."""
    return _LANGUAGE_BY_EXT.get(PurePosixPath(rel).suffix.lower(), "python")


def _is_source_path(rel: str) -> bool:
    return PurePosixPath(rel).suffix.lower() in _SOURCE_EXTS


def _git_source_files(tree: Path) -> list[str] | None:
    """Tracked and untracked-but-not-ignored source paths, or None outside git."""
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(tree),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
                "--",
                *(f"*{ext}" for ext in _SOURCE_EXTS),
            ],
            capture_output=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    return [os.fsdecode(p) for p in result.stdout.split(b"\0") if p]


def _walk_source_files(tree: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(tree):
        at_top = Path(dirpath) == tree
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _SKIP_DIRS
            and not (at_top and d in _SKIP_TOP_DIRS)
            and not os.path.exists(os.path.join(dirpath, d, "pyvenv.cfg"))
        ]
        for name in filenames:
            if PurePosixPath(name).suffix.lower() in _SOURCE_EXTS:
                out.append(Path(dirpath, name).relative_to(tree).as_posix())
    return out


def _iter_source_files(tree: Path) -> list[Path]:
    """Source files of the project (Python, TypeScript, JavaScript), sorted.

    Inside a git work tree the file list comes from git, so ``.gitignore`` is
    honoured; elsewhere the tree is walked. Either way caches, virtualenvs and
    build output are skipped (only path components *below* ``tree`` count, so
    a tree that lives under e.g. ``~/venv/`` is still parsed), and symlinks
    pointing outside the tree are not followed.
    """
    rels = _git_source_files(tree) or _walk_source_files(tree)
    root = tree.resolve()
    out: list[Path] = []
    for rel in sorted(set(rels)):
        if _skipped(PurePosixPath(rel).parts):
            continue
        path = tree / rel
        try:
            if path.is_symlink() and not path.resolve().is_relative_to(root):
                continue
            if path.is_file():
                out.append(path)
        except OSError:
            continue
    return out


def _rel(tree: Path, path: Path) -> str:
    return path.relative_to(tree).as_posix()


def read_module(path: Path) -> ast.Module | None:
    """Parse a source file honouring BOMs and PEP 263; None when unusable."""
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return None
        return ast.parse(decode_source(path.read_bytes()), filename=str(path))
    except (OSError, SyntaxError, ValueError, LookupError, RecursionError):
        return None


# --------------------------------------------------------------------------- #
# Per-file facts (collected in one pass; the AST is not kept)
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class _Sym:
    qual: str
    is_class: bool
    text: str
    line: int = 0
    signature: str = ""
    doc: str = ""
    owner: str | None = None  # class qualname, for methods
    # ("n", name) | ("a", receiver-chain-or-None, attr) | ("s", attr) for super()
    calls: set[tuple] = field(default_factory=set)
    local_types: dict[str, str] = field(default_factory=dict)
    bases: list[str] = field(default_factory=list)
    attr_types: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class _File:
    rel: str
    text: str
    default: str | None = None  # TS/JS default export qualname
    syms: dict[str, _Sym] = field(default_factory=dict)
    modules: dict[str, str] = field(default_factory=dict)  # local (dotted) name → file
    names: dict[str, tuple[str, str]] = field(default_factory=dict)  # name → (file, export)
    stars: list[str] = field(default_factory=list)
    external: set[str] = field(default_factory=set)
    imports: set[str] = field(default_factory=set)


def _first_doc_line(node: ast.AST) -> str:
    try:
        doc = ast.get_docstring(node, clean=False)  # type: ignore[arg-type]
    except TypeError:
        return ""
    if not doc:
        return ""
    return " ".join(doc.strip().split("\n", 1)[0].split())[:_TEXT_MAX]


def _signature(node: ast.AST) -> str:
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        return f"class {node.name}({bases})" if bases else f"class {node.name}"
    assert isinstance(node, _FUNC_TYPES)
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    sig = f"{prefix} {node.name}({ast.unparse(node.args)})"
    if node.returns is not None:
        sig += f" -> {ast.unparse(node.returns)}"
    return " ".join(sig.split())[:_TEXT_MAX]


def _symbol_text(node: ast.AST) -> str:
    doc = _first_doc_line(node)
    sig = _signature(node)
    return f"{sig}. {doc}" if doc else sig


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
    ``Optional[Foo]``."""
    if expr is None:
        return None
    if isinstance(expr, ast.Constant):
        value = expr.value
        return value if isinstance(value, str) and _DOTTED_RE.match(value) else None
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        return _type_ref(expr.left) or _type_ref(expr.right)
    if isinstance(expr, ast.Subscript):
        outer = _dotted(expr.value)
        if outer and outer.rsplit(".", 1)[-1] == "Optional":
            return _type_ref(expr.slice)
        return None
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


def _collect_body(node: ast.AST, sym: _Sym, self_attrs: dict[str, str] | None) -> None:
    """Record the calls and visible value types inside one symbol.

    A class does not own what happens inside its methods: those are separate
    symbols. ``self_attrs`` (methods only) receives ``self.x`` types for the
    owning class.
    """
    if isinstance(node, _FUNC_TYPES):
        args = node.args
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
            annotated = _type_ref(arg.annotation)
            if annotated:
                sym.local_types[arg.arg] = annotated
    for deco in getattr(node, "decorator_list", ()):
        if not isinstance(deco, ast.Call):
            call = _call_ref(deco)
            if call:
                sym.calls.add(call)

    stack: list[ast.AST] = [node]
    while stack:
        cur = stack.pop()
        for child in ast.iter_child_nodes(cur):
            if sym.is_class and cur is node and isinstance(child, _FUNC_TYPES):
                continue
            if isinstance(child, ast.Call):
                call = _call_ref(child.func)
                if call:
                    sym.calls.add(call)
            elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                _collect_assignment(child, sym, self_attrs)
            elif isinstance(child, ast.withitem):
                target = child.optional_vars
                if isinstance(target, ast.Name) and isinstance(child.context_expr, ast.Call):
                    opened = _dotted(child.context_expr.func)
                    if opened:
                        sym.local_types[target.id] = opened
            stack.append(child)


def _collect_assignment(
    stmt: ast.Assign | ast.AnnAssign, sym: _Sym, self_attrs: dict[str, str] | None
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


# --------------------------------------------------------------------------- #
# Module resolution
# --------------------------------------------------------------------------- #


class _ModuleIndex:
    """Maps import statements to files of the tree.

    An absolute import ``a.b.c`` is tried against the plausible source roots
    (the tree, ``src/``, parents of top-level packages), then against the tree
    being the package ``pkg_root`` itself, then next to the importing file,
    and finally as a path suffix when exactly one file matches.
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


def _collect_imports(mod: ast.Module, info: _File, index: _ModuleIndex) -> None:
    def bind_module(name: str, target: str) -> None:
        info.modules[name] = target
        if target != info.rel:
            info.imports.add(target)

    for node in ast.walk(mod):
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


# --------------------------------------------------------------------------- #
# Call resolution
# --------------------------------------------------------------------------- #


class _Resolver:
    def __init__(self, files: dict[str, _File]) -> None:
        self.files = files
        self._exports: dict[tuple[str, str], str | None] = {}
        self._methods: dict[str, dict[str, list[str]]] = {}
        self._reach: dict[str, list[str]] = {}
        for rel, info in files.items():
            by_name: dict[str, list[str]] = {}
            for qual, sym in info.syms.items():
                if sym.owner is not None:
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

    def _sym(self, sid: str) -> tuple[_File, _Sym]:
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
        if depth >= 5:
            return None
        return self.inherited(class_id, name, depth)

    def inherited(self, class_id: str, name: str, depth: int = 0) -> str | None:
        info, cls = self._sym(class_id)
        for base in cls.bases:
            base_id = self.dotted(info, base)
            if base_id and base_id != class_id and self.is_class(base_id):
                found = self.method(base_id, name, depth + 1)
                if found:
                    return found
        return None

    def dotted(self, info: _File, ref: str) -> str | None:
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

    def _class_of(self, info: _File, ref: str | None) -> str | None:
        if not ref:
            return None
        sid = self.dotted(info, ref)
        return sid if sid and self.is_class(sid) else None

    def _unique_reachable_method(self, info: _File, name: str) -> str | None:
        """The one method called ``name`` among classes defined in or imported
        by this file; None when there is none or the choice is ambiguous."""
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
        found: list[str] = []
        for rel in reach:
            found.extend(self._methods.get(rel, {}).get(name, ()))
            if len(found) > 1:
                return None
        return found[0] if found else None

    def call_target(self, info: _File, sym: _Sym, ref: tuple) -> str | None:
        owner_id = f"sym:{info.rel}::{sym.owner}" if sym.owner else None
        if ref[0] == "n":
            return self.export(info.rel, ref[1])
        if ref[0] == "s":
            return self.inherited(owner_id, ref[1]) if owner_id else None

        _, chain, attr = ref
        if chain is None:
            return self._unique_reachable_method(info, attr)
        parts = chain.split(".")
        head = parts[0]
        if head in ("self", "cls") and owner_id:
            if len(parts) == 1:
                return self.method(owner_id, attr)
            if len(parts) == 2:
                attr_types = info.syms[sym.owner].attr_types  # type: ignore[index]
                if parts[1] in attr_types:
                    cls = self._class_of(info, attr_types[parts[1]])
                    return self.method(cls, attr) if cls else None
            return self._unique_reachable_method(info, attr)
        if len(parts) == 1 and head in sym.local_types:
            cls = self._class_of(info, sym.local_types[head])
            return self.method(cls, attr) if cls else None
        target = self.dotted(info, f"{chain}.{attr}")
        if target is not None:
            return target
        known = (
            head in info.external
            or head in info.modules
            or head in sym.local_types
            or self.export(info.rel, head) is not None
        )
        return None if known else self._unique_reachable_method(info, attr)


# --------------------------------------------------------------------------- #
# Git co-edit history
# --------------------------------------------------------------------------- #


def _detect_co_edits(
    tree: Path,
    max_commits: int = 500,
    *,
    known_files: set[str] | None = None,
    max_files_per_commit: int = 10,
    since: str | None = None,
) -> dict[tuple[str, str], int]:
    """File pairs changed in the same commit → number of such commits.

    Pairs are undirected (stored with ``a < b``) and relative to ``tree``, so
    they line up with the file nodes even when ``tree`` is a sub-directory of
    the repository. A commit touching more than ``max_files_per_commit`` files
    (bulk renames, formatting sweeps) and the root commit (the initial import)
    say nothing about which files belong together and would add O(n^2) pairs,
    so both are skipped. When ``known_files`` is given, only those paths count.
    With ``since``, only commits after that revision are scanned (incremental
    refresh of a cached co-edit table).
    """
    if since is not None and not re.fullmatch(r"[0-9a-fA-F]{4,64}", since):
        return {}
    rev_args = [f"{since}..HEAD"] if since else []
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(tree),
                "-c",
                "core.quotePath=false",
                "log",
                f"--max-count={max_commits}",
                "--no-merges",
                "--relative",
                "--name-only",
                "--pretty=format:%x00%P",
                *rev_args,
            ],
            capture_output=True,
            timeout=120,
        )
    except (subprocess.TimeoutExpired, OSError):
        return {}
    if result.returncode != 0:
        return {}

    co_edits: Counter[tuple[str, str]] = Counter()
    for block in result.stdout.decode("utf-8", "surrogateescape").split("\0")[1:]:
        parents, _, names = block.partition("\n")
        if not parents.strip():
            continue
        paths: set[str] = set()
        for line in names.split("\n"):
            if not line or line.startswith('"'):
                continue
            if known_files is not None:
                if line not in known_files:
                    continue
            elif not _is_source_path(line) or not (tree / line).exists():
                continue
            paths.add(line)
        if not 2 <= len(paths) <= max_files_per_commit:
            continue
        ordered = sorted(paths)
        for i, a in enumerate(ordered):
            for b in ordered[i + 1 :]:
                co_edits[(a, b)] += 1
    return dict(co_edits)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def _scan_file(path: Path, rel: str, index: _ModuleIndex) -> _File:
    mod = read_module(path)
    if mod is None:
        return _File(rel=rel, text=f"Python module {rel}")
    info = _File(rel=rel, text=_first_doc_line(mod) or f"Python module {rel}")
    _collect_imports(mod, info, index)

    for node in mod.body:
        if isinstance(node, _FUNC_TYPES):
            sym = _Sym(
                qual=node.name,
                is_class=False,
                text=_symbol_text(node),
                line=node.lineno,
                signature=_signature(node),
                doc=_first_doc_line(node),
            )
            _collect_body(node, sym, None)
            info.syms[sym.qual] = sym
        elif isinstance(node, ast.ClassDef):
            cls = _Sym(
                qual=node.name,
                is_class=True,
                text=_symbol_text(node),
                line=node.lineno,
                signature=_signature(node),
                doc=_first_doc_line(node),
            )
            cls.bases = [b for b in map(_dotted, node.bases) if b]
            _collect_body(node, cls, None)
            info.syms[cls.qual] = cls
            for sub in node.body:
                if isinstance(sub, _FUNC_TYPES):
                    method = _Sym(
                        qual=f"{node.name}.{sub.name}",
                        is_class=False,
                        text=_symbol_text(sub),
                        line=sub.lineno,
                        signature=_signature(sub),
                        doc=_first_doc_line(sub),
                        owner=node.name,
                    )
                    _collect_body(sub, method, cls.attr_types)
                    info.syms[method.qual] = method
    return info


# --------------------------------------------------------------------------- #
# TypeScript / JavaScript (tree-sitter)
# --------------------------------------------------------------------------- #

_TS_CLASS_TYPES = frozenset({"class_declaration", "abstract_class_declaration", "class"})
_TS_TYPE_DECL_TYPES = frozenset({"interface_declaration", "type_alias_declaration"})
_TS_METHOD_TYPES = frozenset({"method_definition", "method_signature"})
_TS_FUNCTION_VALUES = frozenset({"arrow_function", "function_expression", "function"})


@cache
def _ts_language(kind: str):
    from tree_sitter import Language

    if kind == "typescript":
        import tree_sitter_typescript as ts_grammar

        return Language(ts_grammar.language_typescript())
    if kind == "tsx":
        import tree_sitter_typescript as ts_grammar

        return Language(ts_grammar.language_tsx())
    import tree_sitter_javascript as js_grammar

    return Language(js_grammar.language())


@cache
def _ts_parser(kind: str):
    from tree_sitter import Parser

    return Parser(_ts_language(kind))


def _ts_kind(rel: str) -> str:
    suffix = PurePosixPath(rel).suffix.lower()
    if suffix == ".tsx":
        return "tsx"
    if suffix == ".ts":
        return "typescript"
    return "javascript"


def _slice(src: bytes, start: int, end: int) -> str:
    return src[start:end].decode("utf-8", "replace")


def _ts_text(src: bytes, node) -> str:
    return _slice(src, node.start_byte, node.end_byte)


def _collapse(text: str, limit: int = _TEXT_MAX) -> str:
    return " ".join(text.split())[:limit]


def _ts_comment(src: bytes, node) -> str:
    text = _ts_text(src, node).strip()
    if text.startswith("/**"):
        text = text[3:]
    elif text.startswith("/*"):
        text = text[2:]
    elif text.startswith("//"):
        text = text[2:]
    if text.endswith("*/"):
        text = text[:-2]
    for line in text.splitlines():
        cleaned = line.strip().lstrip("*").strip()
        if cleaned:
            return _collapse(cleaned)
    return ""


def _ts_leading_comment(src: bytes, node) -> str:
    prev = node.prev_named_sibling
    if prev is not None and prev.type == "comment":
        return _ts_comment(src, prev)
    return ""


def _ts_string(src: bytes, node) -> str:
    if node is None:
        return ""
    text = _ts_text(src, node)
    if len(text) >= 2 and text[0] in "'\"`" and text[-1] == text[0]:
        return text[1:-1]
    return ""


def _ts_chain(src: bytes, node) -> str | None:
    if node.type == "identifier":
        return _ts_text(src, node)
    if node.type == "this":
        return "self"
    if node.type == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is None or prop is None:
            return None
        base = _ts_chain(src, obj)
        if base is None:
            return None
        return f"{base}.{_ts_text(src, prop)}"
    return None


def _ts_call_ref(src: bytes, node) -> tuple | None:
    if node is None:
        return None
    if node.type == "identifier":
        return ("n", _ts_text(src, node))
    if node.type == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is None or prop is None:
            return None
        attr = _ts_text(src, prop)
        if obj.type == "this":
            return ("a", "self", attr)
        if obj.type == "super":
            return ("s", attr)
        chain = _ts_chain(src, obj)
        if chain is None:
            return ("a", None, attr)
        return ("a", chain, attr)
    return None


def _collect_ts_calls(src: bytes, node, sym: _Sym, *, is_class_node: bool) -> None:
    stack = [node]
    while stack:
        cur = stack.pop()
        for child in cur.named_children:
            if is_class_node and cur is node and child.type == "class_body":
                continue
            if child.type == "call_expression":
                ref = _ts_call_ref(src, child.child_by_field_name("function"))
                if ref is not None:
                    sym.calls.add(ref)
            elif child.type == "new_expression":
                ctor = child.child_by_field_name("constructor")
                if ctor is not None and ctor.type == "identifier":
                    sym.calls.add(("n", _ts_text(src, ctor)))
            stack.append(child)


def _ts_symbol(src: bytes, node, qual: str, *, is_class: bool, owner: str | None, doc: str) -> _Sym:
    body = node.child_by_field_name("body")
    value = node.child_by_field_name("value")
    if body is None and value is not None and value.type in _TS_FUNCTION_VALUES:
        body = value.child_by_field_name("body")
    end = body.start_byte if body is not None else node.end_byte
    signature = _collapse(_slice(src, node.start_byte, end))
    if node.type in _TS_TYPE_DECL_TYPES:
        cut = signature.find("{")
        if cut > 0:
            signature = signature[:cut].rstrip()
    sym = _Sym(
        qual=qual,
        is_class=is_class,
        text=f"{signature}. {doc}" if doc else signature,
        line=node.start_point[0] + 1,
        signature=signature,
        doc=doc,
        owner=owner,
    )
    _collect_ts_calls(src, node, sym, is_class_node=is_class)
    return sym


def _ts_resolve(rel: str, spec: str, rels: set[str]) -> str | None:
    if not spec.startswith("."):
        return None
    base = PurePosixPath(rel).parent
    candidate = posixpath.normpath(posixpath.join(base.as_posix(), spec))
    if candidate.startswith("../") or candidate == "..":
        return None
    attempts: list[str] = []
    suffix = PurePosixPath(candidate).suffix.lower()
    if suffix in _JS_EXTS:
        stem = candidate[: -len(suffix)]
        attempts.extend(stem + ext for ext in (*_TS_EXTS, *_JS_EXTS))
    attempts.append(candidate)
    attempts.extend(candidate + ext for ext in (*_TS_EXTS, *_JS_EXTS))
    attempts.extend(f"{candidate}/index{ext}" for ext in (*_TS_EXTS, *_JS_EXTS))
    for attempt in attempts:
        if attempt in rels:
            return attempt
    return None


def _walk_tree(node):
    stack = [node]
    while stack:
        cur = stack.pop()
        yield cur
        stack.extend(reversed(cur.named_children))


def _scan_ts_imports(info: _File, root, src: bytes, rel: str, rels: set[str]) -> None:
    def bind_external(local: str) -> None:
        if local:
            info.external.add(local)

    for node in _walk_tree(root):
        if node.type == "import_statement":
            source = node.child_by_field_name("source")
            spec = _ts_string(src, source)
            target = _ts_resolve(rel, spec, rels) if spec else None
            if target is not None and target != rel:
                info.imports.add(target)
            clause = next((c for c in node.named_children if c.type == "import_clause"), None)
            if clause is None:
                continue
            for child in clause.named_children:
                if child.type == "identifier":
                    local = _ts_text(src, child)
                    if target is not None:
                        info.names[local] = (target, "default")
                    else:
                        bind_external(local)
                elif child.type == "namespace_import":
                    local_node = next((c for c in child.named_children if c.type == "identifier"), None)
                    local = _ts_text(src, local_node) if local_node is not None else ""
                    if target is not None and local:
                        info.modules[local] = target
                    else:
                        bind_external(local)
                elif child.type == "named_imports":
                    for spec_node in child.named_children:
                        if spec_node.type != "import_specifier":
                            continue
                        name_node = spec_node.child_by_field_name("name")
                        alias_node = spec_node.child_by_field_name("alias")
                        if name_node is None:
                            continue
                        imported = _ts_text(src, name_node)
                        local = _ts_text(src, alias_node) if alias_node is not None else imported
                        if target is not None:
                            info.names[local] = (target, imported)
                        else:
                            bind_external(local)
        elif node.type == "export_statement":
            source = node.child_by_field_name("source")
            if source is None:
                continue
            spec = _ts_string(src, source)
            target = _ts_resolve(rel, spec, rels) if spec else None
            if target is None:
                continue
            if target != rel:
                info.imports.add(target)
            clause = next((c for c in node.named_children if c.type == "export_clause"), None)
            if clause is None:
                info.stars.append(target)
                continue
            for spec_node in clause.named_children:
                if spec_node.type != "export_specifier":
                    continue
                name_node = spec_node.child_by_field_name("name")
                alias_node = spec_node.child_by_field_name("alias")
                if name_node is None:
                    continue
                exported = _ts_text(src, name_node)
                local = _ts_text(src, alias_node) if alias_node is not None else exported
                info.names[local] = (target, exported)
        elif node.type == "variable_declarator":
            value = node.child_by_field_name("value")
            if value is None or value.type != "call_expression":
                continue
            fn = value.child_by_field_name("function")
            if fn is None or _ts_text(src, fn) != "require":
                continue
            args = value.child_by_field_name("arguments")
            if args is None:
                continue
            arg = next((c for c in args.named_children if c.type == "string"), None)
            spec = _ts_string(src, arg)
            target = _ts_resolve(rel, spec, rels) if spec else None
            name_node = node.child_by_field_name("name")
            local = (
                _ts_text(src, name_node) if name_node is not None and name_node.type == "identifier" else ""
            )
            if target is not None and local:
                info.modules[local] = target
                if target != rel:
                    info.imports.add(target)


def _ts_class_bases(src: bytes, node) -> list[str]:
    heritage = next((c for c in node.named_children if c.type == "class_heritage"), None)
    if heritage is None:
        return []
    match = re.search(r"\bextends\s+([A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_$][\w$]*)*)", _ts_text(src, heritage))
    if not match:
        return []
    return [".".join(part.strip() for part in match.group(1).split("."))]


def _ts_is_default_export(src: bytes, node) -> bool:
    return _ts_text(src, node).lstrip().startswith("export default")


def _scan_ts_decls(info: _File, root, src: bytes, rel: str) -> None:
    def add_function(node, doc: str, *, is_default: bool = False) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = _ts_text(src, name_node)
        info.syms[name] = _ts_symbol(src, node, name, is_class=False, owner=None, doc=doc)
        if is_default:
            info.default = name

    def add_class(node, doc: str, *, is_default: bool = False) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = _ts_text(src, name_node)
        cls = _ts_symbol(src, node, name, is_class=True, owner=None, doc=doc)
        cls.bases = _ts_class_bases(src, node)
        info.syms[name] = cls
        if is_default:
            info.default = name
        body = node.child_by_field_name("body")
        if body is None:
            return
        last_comment = ""
        for child in body.named_children:
            if child.type == "comment":
                last_comment = _ts_comment(src, child)
                continue
            mdoc = last_comment or _ts_leading_comment(src, child)
            last_comment = ""
            if child.type in _TS_METHOD_TYPES:
                mname_node = child.child_by_field_name("name")
                if mname_node is None:
                    continue
                mname = _ts_text(src, mname_node)
                qual = f"{name}.{mname}"
                info.syms[qual] = _ts_symbol(src, child, qual, is_class=False, owner=name, doc=mdoc)
            elif child.type == "field_definition":
                mname_node = child.child_by_field_name("name")
                value = child.child_by_field_name("value")
                if mname_node is None or value is None or value.type not in _TS_FUNCTION_VALUES:
                    continue
                mname = _ts_text(src, mname_node)
                qual = f"{name}.{mname}"
                info.syms[qual] = _ts_symbol(src, child, qual, is_class=False, owner=name, doc=mdoc)

    def add_arrow_declaration(node, doc: str) -> None:
        for declarator in node.named_children:
            if declarator.type != "variable_declarator":
                continue
            value = declarator.child_by_field_name("value")
            if value is None or value.type not in _TS_FUNCTION_VALUES:
                continue
            name_node = declarator.child_by_field_name("name")
            if name_node is None or name_node.type != "identifier":
                continue
            name = _ts_text(src, name_node)
            info.syms[name] = _ts_symbol(src, declarator, name, is_class=False, owner=None, doc=doc)

    def handle_declaration(node, doc: str, *, is_default: bool = False) -> None:
        if node.type in ("function_declaration", "generator_function_declaration"):
            add_function(node, doc, is_default=is_default)
        elif node.type in _TS_CLASS_TYPES:
            add_class(node, doc, is_default=is_default)
        elif node.type in ("lexical_declaration", "variable_declaration"):
            add_arrow_declaration(node, doc)
        elif node.type in _TS_TYPE_DECL_TYPES:
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                name = _ts_text(src, name_node)
                info.syms[name] = _ts_symbol(src, node, name, is_class=True, owner=None, doc=doc)

    last_comment = ""
    for child in root.named_children:
        if child.type == "comment":
            last_comment = _ts_comment(src, child)
            continue
        doc = last_comment or _ts_leading_comment(src, child)
        last_comment = ""
        if child.type == "export_statement":
            decl = child.child_by_field_name("declaration")
            if decl is not None:
                handle_declaration(decl, doc, is_default=_ts_is_default_export(src, child))
        else:
            handle_declaration(child, doc)


def _scan_ts_file(path: Path, rel: str, rels: set[str]) -> _File:
    label = _LANGUAGE_LABEL[_language(rel)]
    text = f"{label} module {rel}"
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return _File(rel=rel, text=text)
        src = path.read_bytes()
    except OSError:
        return _File(rel=rel, text=text)
    try:
        root = _ts_parser(_ts_kind(rel)).parse(src).root_node
    except (ValueError, RuntimeError):
        return _File(rel=rel, text=text)
    first_child = root.named_children[0] if root.named_children else None
    if first_child is not None and first_child.type == "comment":
        first = _ts_comment(src, first_child)
        if first:
            text = first
    info = _File(rel=rel, text=text)
    _scan_ts_imports(info, root, src, rel, rels)
    _scan_ts_decls(info, root, src, rel)
    return info


def _scan_source_file(path: Path, rel: str, index: _ModuleIndex, rels: set[str]) -> _File:
    if _language(rel) == "python":
        return _scan_file(path, rel, index)
    return _scan_ts_file(path, rel, rels)


# --------------------------------------------------------------------------- #
# Per-file parse cache
# --------------------------------------------------------------------------- #


def _sym_to_dict(sym: _Sym) -> dict:
    return {
        "qual": sym.qual,
        "is_class": sym.is_class,
        "text": sym.text,
        "line": sym.line,
        "signature": sym.signature,
        "doc": sym.doc,
        "owner": sym.owner,
        "calls": [list(ref) for ref in sym.calls],
        "local_types": dict(sym.local_types),
        "bases": list(sym.bases),
        "attr_types": dict(sym.attr_types),
    }


def _sym_from_dict(data: dict) -> _Sym:
    return _Sym(
        qual=str(data["qual"]),
        is_class=bool(data["is_class"]),
        text=str(data["text"]),
        line=int(data.get("line", 0)),
        signature=str(data.get("signature", "")),
        doc=str(data.get("doc", "")),
        owner=data.get("owner"),
        calls={tuple(ref) for ref in data.get("calls", [])},
        local_types=dict(data.get("local_types", {})),
        bases=list(data.get("bases", [])),
        attr_types=dict(data.get("attr_types", {})),
    )


def _file_to_dict(info: _File) -> dict:
    return {
        "rel": info.rel,
        "text": info.text,
        "default": info.default,
        "syms": {qual: _sym_to_dict(sym) for qual, sym in info.syms.items()},
        "modules": dict(info.modules),
        "names": {name: list(value) for name, value in info.names.items()},
        "stars": list(info.stars),
        "external": sorted(info.external),
        "imports": sorted(info.imports),
    }


def _file_from_dict(data: dict) -> _File:
    return _File(
        rel=str(data["rel"]),
        text=str(data["text"]),
        default=data.get("default"),
        syms={str(q): _sym_from_dict(s) for q, s in data.get("syms", {}).items()},
        modules={str(k): str(v) for k, v in data.get("modules", {}).items()},
        names={str(k): (str(v[0]), str(v[1])) for k, v in data.get("names", {}).items()},
        stars=[str(s) for s in data.get("stars", [])],
        external={str(e) for e in data.get("external", [])},
        imports={str(i) for i in data.get("imports", [])},
    )


def _cache_usable(cache: object, pkg_root: str, rels: list[str]) -> bool:
    return (
        isinstance(cache, dict)
        and cache.get("v") == CACHE_VERSION
        and cache.get("pkg_root") == pkg_root
        and cache.get("rels") == rels
        and isinstance(cache.get("files"), dict)
        and set(cache["files"]) == set(rels)
    )


def parse_tree_cached(
    tree: Path,
    *,
    pkg_root: str,
    file_cache: dict | None = None,
    co_edits: dict[tuple[str, str], int] | None = None,
    paths: list[Path] | None = None,
) -> tuple[dict, dict]:
    """Parse a source tree, reusing per-file parse results from ``file_cache``.

    The cache is keyed by relative path plus (size, mtime_ns); when the file
    set or ``pkg_root`` changes the whole cache is ignored because module
    resolution for unchanged files may differ. Returns ``(graph, new_cache)``.
    """
    tree = Path(tree)
    if not tree.is_dir():
        raise FileNotFoundError(
            f"Source tree not found: {tree}. Point parse_tree() at a real source tree directory."
        )

    paths = paths if paths is not None else _iter_source_files(tree)
    rels = [_rel(tree, p) for p in paths]
    py_rels = [rel for rel in rels if _language(rel) == "python"]
    index = _ModuleIndex(py_rels, pkg_root)
    rel_set = set(rels)
    prev_files = (
        file_cache["files"] if file_cache is not None and _cache_usable(file_cache, pkg_root, rels) else {}
    )
    files: dict[str, _File] = {}
    new_files: dict[str, dict] = {}
    for path, rel in zip(paths, rels, strict=True):
        try:
            st = path.stat()
        except OSError:
            continue
        entry = prev_files.get(rel)
        if (
            isinstance(entry, dict)
            and entry.get("size") == st.st_size
            and entry.get("mtime_ns") == st.st_mtime_ns
            and isinstance(entry.get("info"), dict)
        ):
            try:
                info = _file_from_dict(entry["info"])
            except (KeyError, TypeError, ValueError):
                info = None
            if info is not None and info.rel == rel:
                files[rel] = info
                new_files[rel] = entry
                continue
        info = _scan_source_file(path, rel, index, rel_set)
        files[rel] = info
        new_files[rel] = {
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "info": _file_to_dict(info),
        }

    nodes: dict[str, dict] = {}
    edges: list[dict] = []
    for rel, info in files.items():
        file_id = f"file:{rel}"
        nodes[file_id] = {
            "id": file_id,
            "kind": "file",
            "text": info.text,
            "lang": _language(rel),
        }
        for qual, sym in info.syms.items():
            sid = f"sym:{rel}::{qual}"
            node: dict = {"id": sid, "kind": "sym", "text": sym.text}
            if sym.line > 0:
                node["line"] = sym.line
            if sym.signature:
                node["signature"] = sym.signature
            if sym.doc:
                node["doc"] = sym.doc
            nodes[sid] = node
            edges.append({"src": file_id, "dst": sid, "kind": "contains"})

    for rel, info in files.items():
        for imported in sorted(info.imports):
            edges.append({"src": f"file:{rel}", "dst": f"file:{imported}", "kind": "import"})

    resolver = _Resolver(files)
    call_edges: set[tuple[str, str]] = set()
    for rel, info in files.items():
        for qual, sym in info.syms.items():
            caller = f"sym:{rel}::{qual}"
            for ref in sym.calls:
                target = resolver.call_target(info, sym, ref)
                if target is not None and target != caller:
                    call_edges.add((caller, target))
    for src, dst in sorted(call_edges):
        edges.append({"src": src, "dst": dst, "kind": "call"})

    if co_edits is None:
        co_edits = _detect_co_edits(tree, known_files=set(files))
    else:
        co_edits = {
            (a, b): count for (a, b), count in co_edits.items() if a in files and b in files and count > 0
        }
    for (a, b), count in sorted(co_edits.items()):
        edges.append(
            {
                "src": f"file:{a}",
                "dst": f"file:{b}",
                "kind": "co_edit",
                "weight": count,
            }
        )

    graph = {
        "nodes": nodes,
        "edges": edges,
        "meta": {
            "schema": SCHEMA_VERSION,
            "n_files": len(files),
            "n_nodes": len(nodes),
            "n_edges": len(edges),
            "pkg_root": pkg_root,
            "languages": sorted({_language(rel) for rel in files}),
        },
    }
    cache = {
        "v": CACHE_VERSION,
        "pkg_root": pkg_root,
        "rels": rels,
        "files": new_files,
    }
    return graph, cache


def parse_tree(
    tree: Path,
    *,
    pkg_root: str,
    co_edits: dict[tuple[str, str], int] | None = None,
) -> dict:
    """Parse a source tree into a code graph.

    Args:
        tree: Root of the project or package to parse.
        pkg_root: Import name of ``tree`` when it is itself a Python package
            (``import pkg_root.mod`` then resolves to ``tree/mod.py``).
        co_edits: Precomputed co-edit edges; when omitted they are read from
            git history.

    Returns:
        dict with keys:
          - nodes: {node_id: {id, kind, text[, line, signature, doc, lang]}}
          - edges: list of {src, dst, kind[, weight]}
          - meta: {schema, n_files, n_nodes, n_edges, pkg_root, languages}

    Raises:
        FileNotFoundError: if tree is not a directory.
    """
    return parse_tree_cached(tree, pkg_root=pkg_root, co_edits=co_edits)[0]
