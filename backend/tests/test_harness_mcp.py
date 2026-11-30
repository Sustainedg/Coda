from __future__ import annotations

import asyncio
import json
import sys

import httpx
import pytest

from app.agents import AgentContext
from app.agents.builtin.harness_mcp import (
    HttpConnection,
    McpPool,
    McpError,
    SseConnection,
    _iter_sse,
    _PendingRpc,
    normalize_call_result,
    wire_name,
)
from app.agents.builtin.util import kernel_http_client
from app.agents.mcp import McpServerSpec

#: 一个最小 stdio MCP 服务器：逐行读 JSON-RPC，逐行回响应。
FAKE_SERVER = r"""
import json
import sys


def send(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        continue
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "serverInfo": {"name": "fake", "version": "1"},
        }})
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": [
            {"name": "echo", "description": "回显文本",
             "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
            {"name": "read_file", "description": "与内置工具同名，必须改名",
             "inputSchema": {"type": "object", "properties": {}}},
        ]}})
    elif method == "tools/call":
        arguments = (message.get("params") or {}).get("arguments") or {}
        if arguments.get("fail"):
            send({"jsonrpc": "2.0", "id": request_id, "result": {
                "isError": True, "content": [{"type": "text", "text": "boom"}],
            }})
        else:
            send({"jsonrpc": "2.0", "id": request_id, "result": {
                "content": [{"type": "text", "text": "echo:" + str(arguments.get("text", ""))}],
            }})
    elif request_id is not None:
        send({"jsonrpc": "2.0", "id": request_id,
              "error": {"code": -32601, "message": "Method not found"}})
"""


def _stdio_spec(*, command: str | None = None, args: list[str] | None = None) -> McpServerSpec:
    return McpServerSpec(
        name="假服务器",
        slug="fake",
        transport="stdio",
        command=command or sys.executable,
        args=args if args is not None else ["-u", "-c", FAKE_SERVER],
    )


def _context(specs: list[McpServerSpec], tmp_path) -> AgentContext:
    return AgentContext(
        agent_id="a1", agent_name="Harness", workspace_dir=str(tmp_path), mcp_servers=specs
    )


def test_spawn_argv_wraps_windows_cmd_shims(monkeypatch):
    from app.agents.builtin.util import spawn_argv

    monkeypatch.setenv("COMSPEC", "cmd.exe")
    argv = spawn_argv(
        ["claude", "-p"], os_name="nt", resolver=lambda _: r"C:\npm\claude.cmd"
    )
    assert argv[:4] == ["cmd.exe", "/d", "/s", "/c"]
    assert "claude -p" in argv[4]
    # POSIX 原样返回，不额外包一层 shell。
    assert spawn_argv(["claude", "-p"], os_name="posix") == ["claude", "-p"]


def test_wire_name_sanitises_and_avoids_reserved_names():
    assert wire_name("github", "search_repositories") == "mcp__github__search_repositories"
    reserved = wire_name("server", "read_file")
    assert reserved != "read_file"
    assert len(reserved) <= 64
    long_name = wire_name("server", "x" * 200)
    assert len(long_name) <= 64
    assert long_name.startswith("mcp__server__")


def test_normalize_call_result_handles_multimodal_and_structured():
    assert normalize_call_result(
        {"content": [{"type": "text", "text": "hi"}]}
    ).text == "hi"
    assert normalize_call_result(
        {"content": [{"type": "image", "mimeType": "image/png", "data": "AAAA"}]}
    ).text == "[image/png, 3 bytes]"
    assert "root" in normalize_call_result(
        {"structuredContent": {"root": "/tmp"}}
    ).text
    error = normalize_call_result(
        {"isError": True, "content": [{"type": "text", "text": "boom"}]}
    )
    assert error.is_error is True and error.text == "boom"


async def test_iter_sse_parses_event_frames():
    async def lines():
        for line in (
            "event: endpoint",
            "data: /messages?session=1",
            "",
            "event: message",
            'data: {"jsonrpc":"2.0","id":1,"result":{}}',
            "",
        ):
            yield line

    frames = [frame async for frame in _iter_sse(lines())]
    assert frames[0] == ("endpoint", "/messages?session=1")
    assert frames[1][0] == "message" and '"id":1' in frames[1][1]


async def test_stdio_pool_lists_and_calls_tools(tmp_path):
    ctx = _context([_stdio_spec()], tmp_path)
    pool = McpPool(ctx, connect_timeout=10, call_timeout=10)
    warnings = await pool.connect_all()
    try:
        assert warnings == []
        names = {spec["function"]["name"] for spec in pool.tool_specs()}
        assert "mcp__fake__echo" in names
        renamed = next(name for name in names if name.startswith("mcp__fake__read_file"))
        assert renamed != "read_file"

        result = await pool.call("mcp__fake__echo", {"text": "你好"})
        assert result.text == "echo:你好" and result.is_error is False

        failed = await pool.call("mcp__fake__echo", {"fail": True})
        assert failed.is_error is True and failed.text == "boom"

        assert pool.owns("mcp__fake__echo")
        unknown = await pool.call("mcp__unknown__tool", {})
        assert unknown.is_error is True and "未知" in unknown.text
    finally:
        await pool.close()
        await pool.close()  # 幂等


async def test_pool_reports_server_that_exits_immediately(tmp_path):
    spec = _stdio_spec(args=["-c", "pass"])
    pool = McpPool(_context([spec], tmp_path), connect_timeout=5, call_timeout=5)
    warnings = await pool.connect_all()
    try:
        assert warnings and "连接失败" in warnings[0]
        assert pool.tool_specs() == []
    finally:
        await pool.close()


async def test_http_connection_round_trip(tmp_path):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        method = payload.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": payload["id"], "result": {
                    "protocolVersion": "2024-11-05", "capabilities": {}
                }},
                headers={"mcp-session-id": "session-1"},
            )
        if method == "notifications/initialized":
            assert request.headers.get("mcp-session-id") == "session-1"
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": payload["id"], "result": {"tools": [
                    {"name": "fetch", "description": "抓网页",
                     "inputSchema": {"type": "object", "properties": {}}},
                ]}},
            )
        if method == "tools/call":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": payload["id"], "result": {
                    "content": [{"type": "text", "text": "ok"}]
                }},
            )
        return httpx.Response(500, text="unexpected")

    spec = McpServerSpec(
        name="HTTP 假服务器", slug="http-fake", transport="http",
        url="https://mcp.example/messages",
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    connection = HttpConnection(spec, _context([], tmp_path), client=client)
    await connection.connect(2)
    try:
        tools = await connection.list_tools(2)
        assert tools[0]["name"] == "fetch"
        result = await connection.call_tool("fetch", {}, 2)
        assert result.text == "ok"
        assert seen[0]["method"] == "initialize"
    finally:
        await connection.close()


class _QueueStream(httpx.AsyncByteStream):
    """先吐出 endpoint，之后把测试往队列里塞的消息逐条吐出来。"""

    def __init__(self, queue: asyncio.Queue) -> None:
        self._queue = queue

    async def __aiter__(self):
        yield b"event: endpoint\ndata: /messages?session=s1\n\n"
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def aclose(self) -> None:
        return


async def test_sse_connection_round_trip(tmp_path):
    queue: asyncio.Queue = asyncio.Queue()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_QueueStream(queue),
            )
        payload = json.loads(request.content)
        method = payload.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05", "capabilities": {}}
        elif method == "tools/list":
            result = {"tools": [{
                "name": "ping", "description": "ping",
                "inputSchema": {"type": "object", "properties": {}},
            }]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "pong"}]}
        else:
            return httpx.Response(202)
        message = {"jsonrpc": "2.0", "id": payload.get("id"), "result": result}
        queue.put_nowait(
            (f"event: message\ndata: {json.dumps(message)}\n\n").encode()
        )
        return httpx.Response(202)

    spec = McpServerSpec(
        name="SSE 假服务器", slug="sse-fake", transport="sse",
        url="https://mcp.example/sse",
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    connection = SseConnection(spec, _context([], tmp_path), client=client)
    await connection.connect(2)
    try:
        tools = await connection.list_tools(2)
        assert tools[0]["name"] == "ping"
        result = await connection.call_tool("ping", {}, 2)
        assert result.text == "pong"
    finally:
        queue.put_nowait(None)
        await connection.close()


async def test_pool_skips_unknown_transport(tmp_path):
    spec = McpServerSpec(name="怪传输", slug="odd", transport="carrier-pigeon")
    pool = McpPool(_context([spec], tmp_path), connect_timeout=2, call_timeout=2)
    warnings = await pool.connect_all()
    try:
        assert warnings and "不支持的 MCP 传输方式" in warnings[0]
    finally:
        await pool.close()


def test_call_result_is_truncated():
    result = normalize_call_result(
        {"content": [{"type": "text", "text": "x" * 20000}]}
    )
    assert result.text.endswith("个字符）")
    assert len(result.text) < 9000


@pytest.mark.parametrize("transport", ["stdio", "http", "sse"])
def test_spec_transports_are_accepted_by_pool_construction(tmp_path, transport):
    pool = McpPool(
        _context([McpServerSpec(name="x", slug="x", transport=transport)], tmp_path)
    )
    assert pool.tool_specs() == []


async def test_kernel_http_client_honors_network_mode():
    direct = AgentContext(agent_id="a", agent_name="a", network_mode="direct")
    client = kernel_http_client(direct)
    try:
        assert client.trust_env is False
    finally:
        await client.aclose()

    factory_calls: list[int] = []

    def factory() -> httpx.AsyncClient:
        factory_calls.append(1)
        return httpx.AsyncClient()

    inherit = AgentContext(agent_id="a", agent_name="a")
    client = kernel_http_client(inherit, factory=factory)
    try:
        assert factory_calls == [1]
    finally:
        await client.aclose()

    proxy = AgentContext(
        agent_id="a",
        agent_name="a",
        network_mode="proxy",
        network_proxy="http://127.0.0.1:7890",
    )
    client = kernel_http_client(proxy)
    try:
        # 显式代理会注册 mount；这里只确认没有退回「信任环境变量」的默认客户端。
        assert client._mounts
    finally:
        await client.aclose()


async def test_pool_secrets_include_header_variants_and_url_query(tmp_path):
    spec = McpServerSpec(
        name="坏传输",
        slug="bad",
        transport="carrier-pigeon",
        url="https://mcp.example/sse?token=sk-url",
        headers={"Authorization": "Bearer sk-header"},
    )
    pool = McpPool(_context([spec], tmp_path), connect_timeout=1, call_timeout=1)
    await pool.connect_all()
    try:
        secrets = pool.secrets()
        assert "Bearer sk-header" in secrets
        assert "sk-header" in secrets
        assert "sk-url" in secrets
    finally:
        await pool.close()


async def test_rpc_send_phase_is_bounded():
    """stdio 管道写满时，发送阶段也必须受 call_timeout 约束（铁律 10）。"""

    class SlowSend(_PendingRpc):
        async def _send(self, payload: dict) -> None:
            await asyncio.sleep(10)

    with pytest.raises(McpError, match="超时"):
        await SlowSend()._rpc("slow", {}, 0.01)
