#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook: adds the CKG structure map to prompts.

  - ckg decides whether a prompt is about the code; small talk and chores get
    nothing.
  - It never holds up a prompt for long: 8 s at most, and the graph is never
    built here. The first prompt in a project starts a background
    build; the map appears from the next one on.
  - It never fails: any problem yields an empty hook output.
  - CKG_INJECT=0, or {"inject": false} in .ckg/pi.json, turns it off.
  - When the ckg command is missing it says so, once per project.

Protocol: {"prompt": ..., "cwd": ...} on stdin;
{"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
"additionalContext": ...}} on stdout.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TIMEOUT_SECONDS = 8

INSTALL_GUIDANCE = """The CKG plugin is enabled, but its `ckg` command is not installed.
Tell the user once that this installs it:

    uv tool install git+https://github.com/jasperan/ckg.git

(or `pip install git+https://github.com/jasperan/ckg.git`)"""


MAX_QUERY_CHARS = 8000
MANIFESTS = ("pyproject.toml", "package.json")


def _project_setting(project_root: Path, key: str, default):
    """Read one key from ``<project>/.ckg/pi.json``, ignoring bad values."""
    try:
        cfg_path = project_root / ".ckg" / "pi.json"
        if cfg_path.exists():
            value = json.loads(cfg_path.read_text()).get(key, default)
            return value if isinstance(value, type(default)) else default
    except Exception:
        pass
    return default


def injection_enabled(project_root: Path) -> bool:
    """CKG_INJECT env > .ckg/pi.json > default on."""
    env = os.environ.get("CKG_INJECT")
    if env is not None:
        return env.strip().lower() not in ("0", "false", "off", "no")
    return _project_setting(project_root, "inject", True)


def detect_project(cwd: str) -> Path | None:
    """The git work tree around ``cwd``, or without git the nearest directory
    with a manifest (mirrors ckg.project)."""
    here = Path(cwd)
    shared = (Path(os.path.expanduser("~")), Path(tempfile.gettempdir()))
    nearest = None
    for parent in [here, *here.parents]:
        if parent in shared or parent == parent.parent:
            break  # never treat $HOME, /tmp or / as one project
        if (parent / ".git").exists():  # a file in worktrees and submodules
            return parent
        if nearest is None and any((parent / m).exists() for m in MANIFESTS):
            nearest = parent
    return nearest


def find_ckg() -> list[str] | None:
    """Locate the ckg CLI: env override → bundled venv → common locations → PATH."""
    env = os.environ.get("CKG_CLI")
    if env:
        return [env]
    here = Path(__file__).resolve()
    home = Path(os.path.expanduser("~"))
    candidates = [
        here.parent.parent / ".venv" / "bin" / "ckg",  # repo checkout
        here.parent.parent.parent / ".venv" / "bin" / "ckg",  # plugin cache
        home / "ckg" / ".venv" / "bin" / "ckg",  # curl installer default
        home / ".local" / "bin" / "ckg",  # uv tool / pip --user
    ]
    for cand in candidates:
        if cand.exists():
            return [str(cand)]
    if shutil.which("ckg"):
        return ["ckg"]
    return None


def install_guidance_once(root: Path) -> str | None:
    """The install hint the first time it is needed in a project, else None."""
    base = Path(
        os.environ.get("CKG_CACHE_DIR")
        or Path(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")) / "ckg"
    )
    marker = base / "hinted" / hashlib.sha256(os.fsencode(os.path.realpath(root))).hexdigest()[:12]
    if marker.exists():
        return None
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        return None  # better no hint than one on every prompt
    return INSTALL_GUIDANCE


def emit(context: str | None) -> int:
    if not context:
        print("{}")
        return 0
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": context,
                }
            }
        )
    )
    return 0


def main() -> int:
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        payload = json.loads(raw) if raw.strip() else {}
        raw_prompt = str(payload.get("prompt", ""))
        cwd = str(payload.get("cwd") or os.getcwd())
        if not raw_prompt.strip():
            return emit(None)

        root = detect_project(cwd)
        if root is None or not injection_enabled(root):
            return emit(None)

        cmd = find_ckg()
        if cmd is None:
            return emit(install_guidance_once(root))

        # "--refresh background": a missing graph is built by a detached process.
        args = [*cmd, "map", "--root", str(root), "--refresh", "background"]
        if _project_setting(root, "semantic", False):
            args.append("--semantic")
        proc = subprocess.run(
            [*args, "-"],
            input=raw_prompt[:MAX_QUERY_CHARS],
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            cwd=cwd,
        )
        return emit(proc.stdout.strip() if proc.returncode == 0 else None)
    except Exception:
        return emit(None)


if __name__ == "__main__":
    sys.exit(main())
