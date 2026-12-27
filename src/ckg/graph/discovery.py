"""Which files belong to a project, and what each one is.

Two tiers of support: Python, TypeScript and JavaScript are parsed into
symbols, imports and calls; other languages are indexed by content and git
history only, so they can be found and related but have no call edges.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

MAX_FILE_BYTES = 1_000_000

_SKIP_DIRS = frozenset(
    ".git .hg .svn .ckg __pycache__ .venv venv .tox .nox .eggs .mypy_cache .pytest_cache "
    ".ruff_cache node_modules site-packages .next .nuxt .turbo bower_components".split()
)
# Build output: only at the top of the tree, where a real package of that name
# is not expected.
_SKIP_TOP_DIRS = frozenset({"build", "dist", "target", "out"})

PY_EXTS = (".py",)
TS_EXTS = (".ts", ".tsx", ".mts", ".cts")
JS_EXTS = (".js", ".jsx", ".mjs", ".cjs")
_LANGUAGES = {
    "python": PY_EXTS,
    "typescript": TS_EXTS,
    "javascript": JS_EXTS,
    "go": (".go",),
    "rust": (".rs",),
    "java": (".java",),
    "kotlin": (".kt", ".kts"),
    "scala": (".scala",),
    "c": (".c", ".h"),
    "cpp": (".cc", ".cpp", ".cxx", ".hpp", ".hh"),
    "csharp": (".cs",),
    "ruby": (".rb",),
    "php": (".php",),
    "swift": (".swift",),
    "cython": (".pyx", ".pxd"),
    "vue": (".vue",),
    "svelte": (".svelte",),
    "sql": (".sql",),
    "shell": (".sh", ".bash"),
}
PARSED_LANGUAGES = frozenset({"python", "typescript", "javascript"})
LANGUAGE_LABEL = {
    "python": "Python",
    "typescript": "TypeScript",
    "javascript": "JavaScript",
    "cpp": "C++",
    "csharp": "C#",
    "php": "PHP",
    "sql": "SQL",
}
_LANGUAGE_BY_EXT = {ext: lang for lang, exts in _LANGUAGES.items() for ext in exts}
SOURCE_EXTS = tuple(_LANGUAGE_BY_EXT)

# Minified and generated bundles are source files in name only.
_GENERATED_RE = re.compile(r"(\.min\.(js|css)|\.bundle\.js|_pb2(_grpc)?\.py|\.pb\.go)\Z")

_TEST_RE = re.compile(
    r"(^|/)(tests?|testing|__tests__|specs?|e2e|test_\w+|\w+_tests?)/"
    r"|(^|/)(test_[^/]*|[^/]*_test|conftest|tests)\.\w+\Z"
    r"|\.(test|spec)\.\w+\Z"
    r"|(^|/)[^/]*[a-z0-9]Tests?\.(java|kt|cs|swift|scala|php)\Z"
)
_PYTHON_TEST_RE = re.compile(r"(^|/)(test_[^/]*|[^/]*_test|tests?)\.py\Z")
_SCRIPT_TEST_RE = re.compile(r"\.(test|spec)\.\w+\Z|(^|/)(__tests__/|tests?/|test[-_.]|test\.)[^/]*\Z")
_AUXILIARY_RE = re.compile(
    r"(^|/)(docs?|examples?|benchmarks?|bench|asv_bench|tutorials?|galleries|build_tools|scripts|tools"
    r"|extern|externals|vendor|vendored|_vendor|third_party|migrations|locale|release)/"
    r"|(^|/)(setup|conf|__init__)\.py\Z"
)


def language_of(rel: str) -> str:
    """Language name of a source path; ``""`` for anything else."""
    return _LANGUAGE_BY_EXT.get(os.path.splitext(rel)[1].lower(), "")


def language_label(lang: str) -> str:
    return LANGUAGE_LABEL.get(lang, lang.capitalize() or "Source")


def is_source_path(rel: str) -> bool:
    return bool(language_of(rel)) and not _GENERATED_RE.search(rel)


def is_test_path(rel: str) -> bool:
    """Whether a path is test code by the usual conventions."""
    return _TEST_RE.search(rel) is not None


def is_runnable_test(rel: str) -> bool:
    """Whether a test runner would pick the file up, as opposed to fixtures and
    helpers that live next to tests."""
    lang = language_of(rel)
    if lang == "python":
        return _PYTHON_TEST_RE.search(rel) is not None
    if lang in ("typescript", "javascript"):
        return _SCRIPT_TEST_RE.search(rel) is not None
    return is_test_path(rel)


def is_auxiliary_path(rel: str) -> bool:
    """Docs, examples, vendored code, migrations: rarely where a change starts."""
    return _AUXILIARY_RE.search(rel) is not None


def _skipped(parts: list[str]) -> bool:
    dirs = parts[:-1]
    return bool(_SKIP_DIRS.intersection(dirs)) or bool(dirs and dirs[0] in _SKIP_TOP_DIRS)


# Files that decide where a TypeScript or JavaScript import leads.
_RESOLUTION_PATTERNS = ("*tsconfig*.json", "*jsconfig*.json", "*package.json")


def _git_files(tree: Path, patterns: Iterable[str]) -> list[str] | None:
    """Tracked and untracked-but-not-ignored paths, or None outside git."""
    cmd = ["git", "-C", str(tree), "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--"]
    try:
        result = subprocess.run([*cmd, *patterns], capture_output=True, timeout=60)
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
        out.extend(Path(dirpath, name).relative_to(tree).as_posix() for name in filenames)
    return out


def source_files(tree: Path) -> list[str]:
    """Paths of the project's source files relative to ``tree``, sorted.

    Inside a git work tree the file list comes from git, so ``.gitignore`` is
    honoured; elsewhere the tree is walked. Either way caches, virtualenvs,
    build output and generated bundles are skipped (only path components
    *below* ``tree`` count, so a tree that lives under e.g. ``~/venv/`` is
    still parsed), and symlinks pointing outside the tree are not followed.
    """
    rels = _git_files(tree, (f"*{ext}" for ext in SOURCE_EXTS)) or _walk_source_files(tree)
    return _usable(tree, filter(is_source_path, rels))


def resolution_files(tree: Path) -> list[str]:
    """The configuration files import resolution depends on."""
    return _usable(tree, _git_files(tree, _RESOLUTION_PATTERNS) or ())


def _usable(tree: Path, rels: Iterable[str]) -> list[str]:
    base = str(tree)
    root = tree.resolve()
    out: list[str] = []
    for rel in sorted(set(rels)):
        if _skipped(rel.split("/")):
            continue
        path = f"{base}/{rel}"  # plain strings: this runs before every query
        try:
            if os.path.islink(path) and not Path(path).resolve().is_relative_to(root):
                continue
            if os.path.isfile(path):
                out.append(rel)
        except OSError:
            continue
    return out
