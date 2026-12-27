"""MCP server over stdio: the graph as tools for any MCP client.

Three tools, each answering a question grep cannot: which files a task is
about (``ckg_map``), what a change affects (``ckg_impact``), and who uses a
symbol (``ckg_symbol``). The protocol is newline-delimited JSON-RPC, small
enough to speak without a dependency.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import IO

from ckg import __version__
from ckg.context import inject_context
from ckg.graph.builder import CodeGraph
from ckg.graph.cache import GraphMemo
from ckg.graph.structure_map import DEFAULT_MAX_TOKENS
from ckg.project import default_jobs, detect_project, load_project_graph
from ckg.report import UnknownName, find_symbols, impact_report, render_symbol

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

_ROOT = {"type": "string", "description": "Project directory. Defaults to the one the server was started in."}
TOOLS = [
    {
        "name": "ckg_map",
        "title": "Map a task to code",
        "description": (
            "Given a task or a pasted issue, return the files it is about with their most relevant "
            "symbols and line numbers, the files connected to them, and the tests that cover them. "
            "Call it once at the start of a coding task, before searching. Paste error messages and "
            "tracebacks in full: they improve the result."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "What to do, in the user's words"},
                "max_tokens": {
                    "type": "integer",
                    "minimum": 100,
                    "description": f"Size limit of the map (default {DEFAULT_MAX_TOKENS})",
                },
                "root": _ROOT,
            },
            "required": ["task"],
        },
    },
    {
        "name": "ckg_impact",
        "title": "Impact of a change",
        "description": (
            "What a change may affect: code that uses it, files that usually change with it, and the "
            "tests to run. Name the files or symbols, or leave both out to analyse the uncommitted "
            "changes. Call it before editing shared code and before finishing a task."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Paths of changed files",
                },
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Changed functions, methods or classes, e.g. Session.request",
                },
                "since": {"type": "string", "description": "Compare with this git revision (default HEAD)"},
                "root": _ROOT,
            },
        },
    },
    {
        "name": "ckg_symbol",
        "title": "Look up a symbol",
        "description": (
            "Where a function, method or class is defined, its signature, who calls it and what it "
            "calls. Resolved through imports and types, so same-named code elsewhere is not mixed in."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Name, Class.method, or path::Name"},
                "root": _ROOT,
            },
            "required": ["name"],
        },
    },
]


class ToolError(Exception):
    """A tool call that cannot be answered; the message goes to the model."""


class Server:
    def __init__(self, *, retrieval: dict | None = None) -> None:
        self.memo = GraphMemo()
        self.retrieval = retrieval or {}
        self.tools: dict[str, Callable[[dict], str]] = {
            "ckg_map": self._map,
            "ckg_impact": self._impact,
            "ckg_symbol": self._symbol,
        }

    # -- tools --------------------------------------------------------------- #

    def _root(self, args: dict) -> Path:
        given = _text(args, "root") if args.get("root") else None
        root = Path(given).expanduser().resolve() if given else detect_project()
        if root is None or not root.is_dir():
            raise ToolError(f"No project at {given or Path.cwd()}. Pass the project directory as root.")
        return root

    def _graph(self, root: Path) -> CodeGraph:
        graph = load_project_graph(root, refresh="sync", memo=self.memo, jobs=default_jobs())
        if graph is None:
            raise ToolError(f"Could not build a graph for {root}.")
        return graph

    def _map(self, args: dict) -> str:
        root = self._root(args)
        task = _text(args, "task")
        found = inject_context(
            task,
            root,
            max_tokens=max(_number(args, "max_tokens", DEFAULT_MAX_TOKENS), 100),
            refresh="sync",
            memo=self.memo,
            jobs=default_jobs(),
            **self.retrieval,
        )
        return found or (
            "Nothing in this codebase matches the task. Name an identifier, file or error message "
            "from the code, or search the files directly."
        )

    def _impact(self, args: dict) -> str:
        root = self._root(args)
        graph = self._graph(root)
        try:
            return impact_report(
                graph,
                root,
                files=_names(args, "files"),
                symbols=_names(args, "symbols"),
                since=_text(args, "since") if args.get("since") else None,
            )
        except UnknownName as exc:
            raise ToolError(str(exc)) from exc

    def _symbol(self, args: dict) -> str:
        graph = self._graph(self._root(args))
        name = _text(args, "name")
        found = find_symbols(graph, name)
        if not found:
            raise ToolError(f"No function, method or class called {name!r} in the graph.")
        return render_symbol(graph, found)

    # -- protocol ------------------------------------------------------------ #

    def handle(self, message: object) -> dict | None:
        """Response to one JSON-RPC message; None for a notification."""
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            return _error(None, -32600, "Invalid request")
        method, request_id = message["method"], message.get("id")
        params = _object(message.get("params"))
        if "id" not in message:
            return None
        if method == "initialize":
            wanted = params.get("protocolVersion")
            return _result(
                request_id,
                {
                    "protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "ckg", "title": "Code Knowledge Graph", "version": __version__},
                },
            )
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            return _result(request_id, {"tools": TOOLS})
        if method == "tools/call":
            tool = self.tools.get(str(params.get("name")))
            if tool is None:
                return _error(request_id, -32602, f"Unknown tool: {params.get('name')}")
            try:
                text, failed = tool(_object(params.get("arguments"))), False
            except ToolError as exc:
                text, failed = str(exc), True
            except Exception as exc:  # one failed call must not end the session
                text, failed = f"{type(exc).__name__}: {exc}", True
            return _result(request_id, {"content": [{"type": "text", "text": text}], "isError": failed})
        return _error(request_id, -32601, f"Method not found: {method}")

    def run(self, stdin: IO[str], stdout: IO[str]) -> None:
        for line in stdin:
            if not line.strip():
                continue
            try:
                response = self.handle(json.loads(line))
            except ValueError:
                response = _error(None, -32700, "Parse error")
            if response is not None:
                stdout.write(json.dumps(response) + "\n")
                stdout.flush()


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _text(args: dict, key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{key} must be a non-empty string.")
    return value


def _names(args: dict, key: str) -> list[str]:
    """A list of names; models often send a lone string instead."""
    value = args.get(key) or []
    value = [value] if isinstance(value, str) else value
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ToolError(f"{key} must be a list of strings.")
    return value


def _number(args: dict, key: str, default: int) -> int:
    value = args.get(key)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{key} must be a whole number.") from None


def _result(request_id: object, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: object, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def serve(*, retrieval: dict | None = None) -> None:
    Server(retrieval=retrieval).run(sys.stdin, sys.stdout)
