"""Tests for the MCP server, over a real stdio session."""

import json
import subprocess
import sys

import pytest

from tests.conftest import write_files


@pytest.fixture
def session(tmp_path):
    write_files(
        tmp_path,
        {
            "pyproject.toml": "",
            "billing.py": "from tax import vat\n\ndef charge_card(amount):\n    return vat(amount)\n",
            "tax.py": "def vat(amount):\n    return amount * 1.2\n",
            "other.py": "X = 1\n",
        },
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "ckg", "mcp", "--no-pgq"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        cwd=tmp_path,
    )
    assert proc.stdin and proc.stdout

    def ask(line: str) -> dict:
        proc.stdin.write(line + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    def request(method: str, params: dict | None = None) -> dict:
        return ask(json.dumps({"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}}))

    def call(tool: str, /, **arguments) -> tuple[str, bool]:
        result = request("tools/call", {"name": tool, "arguments": arguments})["result"]
        return result["content"][0]["text"], result["isError"]

    request.raw = ask  # type: ignore[attr-defined]
    request.call = call  # type: ignore[attr-defined]
    request.proc = proc  # type: ignore[attr-defined]
    request.root = tmp_path  # type: ignore[attr-defined]
    yield request
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0


def test_handshake_and_tool_list(session):
    hello = session("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {}})
    assert hello["id"] == 7 and hello["result"]["protocolVersion"] == "2025-03-26"
    assert (
        session("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-06-18"
    )
    # A notification gets no response: the next line answers the next request.
    session.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    tools = session("tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == ["ckg_map", "ckg_impact", "ckg_symbol"]


def test_tools_answer_from_the_current_code(session):
    text, failed = session.call("ckg_map", task="charge the card twice")
    assert not failed and "`billing.py`" in text
    text, failed = session.call("ckg_impact", symbols=["vat"])
    assert not failed and "charge_card uses vat" in text
    text, failed = session.call("ckg_symbol", name="charge_card")
    assert not failed and text.startswith("billing.py:3")
    write_files(session.root, {"refunds.py": "def refund_card(): pass\n"})
    text, failed = session.call("ckg_symbol", name="refund_card")
    assert not failed and text.startswith("refunds.py:1")


def test_mistakes_are_answered_and_the_session_survives(session):
    assert session.raw("{not json")["error"]["code"] == -32700
    assert session.raw("[1, 2]")["error"]["code"] == -32600
    assert session("no/such/method")["error"]["code"] == -32601
    assert session("tools/call", {"name": "rm"})["error"]["code"] == -32602
    for arguments in ({}, {"name": ""}, {"name": 5}, {"name": "missing_function"}):
        text, failed = session.call("ckg_symbol", **arguments)
        assert failed and text
    text, failed = session.call("ckg_impact", files="tax.py")  # a lone string, as models send it
    assert not failed and text.startswith("Change: tax.py")
    for name, arguments in (
        ("ckg_impact", {"files": [1]}),
        ("ckg_map", {"task": "tax", "max_tokens": "many"}),
    ):
        text, failed = session.call(name, **arguments)
        assert failed and "must be a" in text
    text, failed = session.call("ckg_map", task="x", root="/no/such/dir")
    assert failed and "No project at /no/such/dir" in text
    assert session("ping")["result"] == {}
