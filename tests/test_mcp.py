"""Unit and integration tests for aZoth-local MCP (Model Context Protocol) server."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from mcp_server import mcp_tool_definitions

ROOT = Path(__file__).resolve().parent.parent


def test_mcp_tool_definitions():
    tools = mcp_tool_definitions()
    assert isinstance(tools, list)
    assert len(tools) >= 5

    names = [t["name"] for t in tools]
    assert "azoth_agent_query" in names
    assert any("python" in n or "code" in n for n in names)

    for t in tools:
        assert "name" in t
        assert "description" in t
        assert "inputSchema" in t
        assert t["inputSchema"].get("type") == "object"


def test_mcp_stdio_server_lifecycle():
    """Verify MCP JSON-RPC protocol over stdin/stdout."""
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "agent.py"), "--mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    try:
        # 1. Initialize
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "test-client", "version": "1.0.0"}},
        }
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.flush()

        resp_line = proc.stdout.readline()
        resp = json.loads(resp_line)
        assert resp["id"] == 1
        assert resp["result"]["serverInfo"]["name"] == "azoth-local-agent"
        assert "tools" in resp["result"]["capabilities"]

        # 2. Ping
        ping_req = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
        proc.stdin.write(json.dumps(ping_req) + "\n")
        proc.stdin.flush()

        ping_resp = json.loads(proc.stdout.readline())
        assert ping_resp["id"] == 2
        assert "result" in ping_resp

        # 3. tools/list
        list_req = {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
        proc.stdin.write(json.dumps(list_req) + "\n")
        proc.stdin.flush()

        list_resp = json.loads(proc.stdout.readline())
        assert list_resp["id"] == 3
        tools = list_resp["result"]["tools"]
        assert len(tools) >= 5

        # 4. tools/call - execute safe python code in workspace
        call_req = {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "azoth_python_repl",
                "arguments": {"code": "print(21 * 2)"},
            },
        }
        proc.stdin.write(json.dumps(call_req) + "\n")
        proc.stdin.flush()

        call_resp = json.loads(proc.stdout.readline())
        assert call_resp["id"] == 4
        content = call_resp["result"]["content"]
        assert len(content) > 0
        parsed_out = json.loads(content[0]["text"])
        assert parsed_out.get("ok") is True
        assert "42" in parsed_out.get("output", "")

    finally:
        proc.stdin.close()
        proc.terminate()
        proc.wait(timeout=3)


class _RpcHarness:
    """Subprocess JSON-RPC client over stdio for mcp_server.py."""

    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "mcp_server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, cwd=str(ROOT),
        )
        self._rpc(1, "initialize", {})  # enter protocol

    def _rpc(self, req_id, method, params):
        self.proc.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def send_raw(self, s):
        self.proc.stdin.write(s + "\n")
        self.proc.stdin.flush()

    def read_any(self, timeout=3.0):
        """Blocking read; raises on nothing available within timeout."""
        import select
        r, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not r:
            raise AssertionError("expected a response line but got none")
        line = self.proc.stdout.readline()
        return json.loads(line)

    def close(self):
        self.proc.stdin.close()
        self.proc.terminate()
        self.proc.wait(timeout=3)


def test_mcp_notification_gets_no_response():
    """RFC/JSON-RPC 2.0: a Notification (no 'id') must NEVER draw a response,
    including for unknown methods. Only recognized no-op notifications return
    nothing; everything must stay silent."""
    import select
    h = _RpcHarness()
    try:
        # Unknown notification method -> server must stay silent.
        h.send_raw(json.dumps(
            {"jsonrpc": "2.0", "method": "notifications/canceled", "params": {}}))
        ready, _, _ = select.select([h.proc.stdout], [], [], 1.0)
        assert not ready, "notification must not produce a response"

        # Even malformed-params notification must not be answered.
        h.send_raw(json.dumps(
            {"jsonrpc": "2.0", "method": "notifications/progress", "params": "nope"}))
        ready, _, _ = select.select([h.proc.stdout], [], [], 1.0)
        assert not ready, "notification must not produce a response"

        # Server must still be fully responsive to a real request afterwards.
        resp = h._rpc(99, "ping", {})
        assert resp["id"] == 99 and "result" in resp
    finally:
        h.close()


def test_mcp_error_branches():
    """JSON-RPC protocol error branches must return the correct error codes."""
    h = _RpcHarness()
    try:
        # 1. Malformed JSON -> -32700 Parse error, echoing null id.
        h.send_raw("this is not json {{{{")
        err = h.read_any()
        assert err["error"]["code"] == -32700

        # 2. Non-dict request -> -32600 Invalid Request.
        h.send_raw("42")
        err = h.read_any()
        assert err["error"]["code"] == -32600

        # 3. Request with no method -> -32600 Invalid Request.
        h.send_raw(json.dumps({"jsonrpc": "2.0", "id": 3, "params": {}}))
        err = h.read_any()
        assert err["error"]["code"] == -32600

        # 4. Known method, invalid params -> -32602.
        err = h._rpc(4, "initialize", "not-a-dict")
        assert err["error"]["code"] == -32602

        # 5. Unknown method (has id) -> -32601, unlike notifications.
        err = h._rpc(5, "bogus/method", {})
        assert err["error"]["code"] == -32601

        # 6. tools/call with unknown tool -> -32602 (name/args validation).
        err = h._rpc(6, "tools/call", {"name": 123})
        assert err["error"]["code"] == -32602
    finally:
        h.close()
