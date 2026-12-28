"""
v3.10.0 regression tests: MCP SDK 2.x.

The transport was written against the 1.x SDK, where handlers were registered
with `@server.list_tools()` decorators and returned bare lists. SDK 2.x removed
those decorators (`AttributeError: 'Server' object has no attribute
'list_tools'`) and moved to constructor-registered `(ctx, params) -> Result`
handlers, so these tests pin the surface that broke:

1. The server module imports and builds on the installed SDK, and still exposes
   all 20 tools with their JSON input schemas.
2. `tools/call` round-trips through the real handler: create_entities with the
   documented list-of-strings observations, then search_nodes finds it. This
   also covers the batch_create_entities list-vs-dict crash.
3. Both protocol eras negotiate: the legacy handshake (2025-11-25) and the
   modern per-request envelope (2026-07-28, server/discover + `_meta`).
"""
import asyncio
import json
import os
import subprocess
import sys
import time

import pytest

pytest.importorskip("mcp")

import mcp.types as types

from graph_memory.mcp import server as mcp_server

META_KEY = "io.modelcontextprotocol/protocolVersion"
MODERN_META = {
    META_KEY: "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
    "io.modelcontextprotocol/clientInfo": {"name": "pytest", "version": "0"},
}


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "graph_memory.sqlite")
    monkeypatch.setattr(mcp_server, "DB_PATH", path)
    return path


def test_tools_list_shape(db):
    result = asyncio.run(mcp_server.handle_list_tools(None, None))
    assert isinstance(result, types.ListToolsResult)
    names = [t.name for t in result.tools]
    assert len(names) == 20
    for expected in (
        "create_entities",
        "search_nodes",
        "read_graph",
        "ingest_file",
        "verify_memory",
    ):
        assert expected in names
    by_name = {t.name: t for t in result.tools}
    # SDK 2.x renamed the field to input_schema; the wire alias stays inputSchema.
    assert by_name["create_entities"].input_schema["required"] == ["entities"]
    assert by_name["create_entities"].model_dump(by_alias=True)["inputSchema"]["type"] == "object"


def test_tool_call_round_trip(db):
    created = asyncio.run(
        mcp_server.handle_call_tool(
            None,
            types.CallToolRequestParams(
                name="create_entities",
                arguments={
                    "db_path": db,
                    "entities": [
                        {"name": "SdkNode", "entityType": "test", "observations": ["sdk 2 works"]}
                    ],
                },
            ),
        )
    )
    assert isinstance(created, types.CallToolResult)
    assert not created.is_error
    assert "Created 1 entities" in created.content[0].text

    found = asyncio.run(
        mcp_server.handle_call_tool(
            None,
            types.CallToolRequestParams(
                name="search_nodes", arguments={"db_path": db, "query": "SdkNode"}
            ),
        )
    )
    assert not found.is_error
    payload = json.loads(found.content[0].text)
    assert payload[0]["id"] == "SdkNode"
    assert payload[0]["properties"]["observations"] == ["sdk 2 works"]


def test_unknown_tool_returns_error_result(db):
    res = asyncio.run(
        mcp_server.handle_call_tool(
            None, types.CallToolRequestParams(name="nope", arguments={})
        )
    )
    assert res.is_error
    assert "Unknown tool" in res.content[0].text


def _wire(binary, messages, expect_ids, timeout=25):
    """Send each message, then wait until every expected id has answered.

    A fixed sleep is a race: on a slower runner the modern path's first answer
    lands after the sleep and the process is closed mid-flight, which is how this
    test flaked on 3.11. Read on a thread and wait for the responses instead.
    """
    import threading

    env = {**os.environ, "GRAPH_MEMORY_DB_PATH": os.path.join(os.path.dirname(binary), "wire.sqlite")}
    proc = subprocess.Popen(
        [binary],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=env,
    )
    lines, lock = [], threading.Lock()

    def _read():
        for line in proc.stdout:
            line = line.strip()
            if line:
                with lock:
                    lines.append(line)

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    try:
        for msg in messages:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            time.sleep(0.1)
        deadline = time.time() + timeout
        while time.time() < deadline:
            with lock:
                seen = {json.loads(line).get("id") for line in lines}
            if all(i in seen for i in expect_ids):
                break
            time.sleep(0.1)
        try:
            proc.stdin.close()
        except (BrokenPipeError, ValueError):
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        reader.join(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
    with lock:
        return [json.loads(line) for line in lines]


def _server_binary():
    candidate = os.path.join(os.path.dirname(sys.executable), "graph-memory-mcp")
    return candidate if os.path.exists(candidate) else None


def test_stdio_legacy_handshake():
    binary = _server_binary()
    if not binary:
        pytest.skip("graph-memory-mcp console script not installed")
    out = _wire(
        binary,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ],
        expect_ids={1, 2},
    )
    init = next(m for m in out if m.get("id") == 1)["result"]
    assert init["protocolVersion"] == "2025-11-25"
    assert init["serverInfo"]["name"] == "graph-memory"
    listed = next(m for m in out if m.get("id") == 2)["result"]
    assert len(listed["tools"]) == 20


def test_stdio_modern_envelope():
    binary = _server_binary()
    if not binary:
        pytest.skip("graph-memory-mcp console script not installed")
    out = _wire(
        binary,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": MODERN_META}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": MODERN_META}},
        ],
        expect_ids={1, 2},
    )
    discovered = next(m for m in out if m.get("id") == 1)["result"]
    assert discovered["supportedVersions"] == ["2026-07-28"]
    assert discovered["capabilities"]["tools"] is not None
    listed = next(m for m in out if m.get("id") == 2)["result"]
    assert len(listed["tools"]) == 20
