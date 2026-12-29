"""对外 MCP 的 JSON-RPC 协议层：握手、方法分发、错误码与作用域裁剪。"""
from __future__ import annotations

import json

import httpx
from app.mcp_server.protocol import tool_result
from mcp_helpers import (
    auth_header,
    call_tool,
    create_token,
    initialize,
    register,
    rpc,
)


async def test_initialize_negotiates_protocol_and_returns_session(client: httpx.AsyncClient):
    session_id, result = await initialize(client, protocol_version="2024-11-05")
    assert session_id
    assert result["protocolVersion"] == "2024-11-05"
    assert result["serverInfo"]["name"] == "coda"
    assert "version" in result["serverInfo"]
    assert result["capabilities"]["tools"] == {"listChanged": False}
    assert result["capabilities"]["resources"]["subscribe"] is False
    assert result["capabilities"]["logging"] == {}
    assert "coda_get_run_summary" in result["instructions"]

    _sid, latest = await initialize(client, protocol_version="1999-01-01")
    assert latest["protocolVersion"] == "2025-03-26"


async def test_mcp_cors_exposes_session_header(client: httpx.AsyncClient):
    """浏览器类 MCP 客户端跨域访问时能读到 Mcp-Session-Id 会话头。"""
    response = await client.post(
        "/api/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "cors-test"},
            },
        },
        headers={
            "Accept": "application/json",
            "Origin": "http://192.168.1.50:3000",
        },
    )
    assert response.status_code == 200, response.text
    expose = response.headers.get("access-control-expose-headers", "")
    assert "mcp-session-id" in expose.lower()


async def test_ping_notification_and_method_not_found(client: httpx.AsyncClient):
    ping = await rpc(client, "ping", request_id="p-1")
    assert ping.status_code == 200
    assert ping.json() == {"jsonrpc": "2.0", "id": "p-1", "result": {}}

    notification = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"Content-Type": "application/json"},
    )
    assert notification.status_code == 202
    assert notification.text == ""

    unknown = await rpc(client, "does/not/exist", request_id=7)
    data = unknown.json()
    assert data["error"]["code"] == -32601
    assert data["id"] == 7


async def test_json_rpc_error_codes(client: httpx.AsyncClient):
    parse = await client.post(
        "/api/mcp",
        content=b"{not-json",
        headers={"Content-Type": "application/json"},
    )
    assert parse.status_code == 200
    assert parse.json()["error"]["code"] == -32700
    assert parse.json()["id"] is None

    invalid = await client.post(
        "/api/mcp",
        json={"jsonrpc": "1.0", "id": 2, "method": "ping"},
        headers={"Content-Type": "application/json"},
    )
    assert invalid.json()["error"]["code"] == -32600

    bad_params = await rpc(
        client,
        "tools/call",
        {"name": "coda_chat", "arguments": {"prompt": ""}},
        request_id=3,
    )
    data = bad_params.json()
    assert data["error"]["code"] == -32602
    assert "参数校验失败" in data["error"]["message"]

    bad_arguments = await rpc(
        client,
        "tools/call",
        {"name": "coda_list_agents", "arguments": []},
        request_id=4,
    )
    assert bad_arguments.json()["error"]["code"] == -32602


async def test_business_error_is_returned_as_tool_error(client: httpx.AsyncClient):
    is_error, payload, data = await call_tool(
        client, "coda_get_run_summary", {"run_id": "missing-run"}
    )
    assert is_error is True
    assert "运行任务不存在或无权访问" in str(payload)
    assert data["result"]["isError"] is True


async def test_tools_list_and_dynamic_scope_trimming(mcp_auth_client: httpx.AsyncClient):
    alice = await register(mcp_auth_client, "alice")
    headers = auth_header(alice["access_token"])
    agents_only = await create_token(mcp_auth_client, headers=headers, scopes=["agents"])
    conversations_only = await create_token(
        mcp_auth_client, headers=headers, scopes=["conversations_ro"]
    )

    _sid, result = await initialize(mcp_auth_client, token=agents_only["token"])
    assert "tools" in result["capabilities"]
    assert "resources" in result["capabilities"]
    listed = await rpc(
        mcp_auth_client, "tools/list", token=agents_only["token"], request_id=2
    )
    names = {tool["name"] for tool in listed.json()["result"]["tools"]}
    assert {"coda_list_agents", "coda_chat", "coda_get_run_summary"} <= names
    assert "coda_list_conversations" not in names
    assert "coda_start_collab" not in names
    for tool in listed.json()["result"]["tools"]:
        assert tool["inputSchema"]["type"] == "object"

    listed_conv = await rpc(
        mcp_auth_client,
        "tools/list",
        token=conversations_only["token"],
        request_id=3,
    )
    conv_names = {tool["name"] for tool in listed_conv.json()["result"]["tools"]}
    assert conv_names == {
        "coda_list_conversations",
        "coda_get_conversation",
    }

    denied = await rpc(
        mcp_auth_client,
        "tools/call",
        {"name": "coda_list_conversations", "arguments": {}},
        token=agents_only["token"],
        request_id=4,
    )
    assert denied.json()["error"]["code"] == -32601


async def test_hop_depth_guard_returns_tool_error(client: httpx.AsyncClient):
    response = await rpc(
        client,
        "tools/call",
        {"name": "coda_list_agents", "arguments": {}},
        request_id=9,
        extra_headers={"X-Coda-Hop-Count": "2"},
    )
    result = response.json()["result"]
    assert result["isError"] is True
    assert "最大调用深度" in result["content"][0]["text"]

    # 普通查询不受深度限制影响
    listed = await rpc(
        client, "tools/list", request_id=10, extra_headers={"X-Coda-Hop-Count": "2"}
    )
    assert "result" in listed.json()


async def test_get_method_is_not_allowed_and_delete_session(client: httpx.AsyncClient):
    get_response = await client.get("/api/mcp")
    assert get_response.status_code == 405

    session_id, _ = await initialize(client)
    deleted = await client.delete(
        "/api/mcp", headers={"Mcp-Session-Id": session_id or ""}
    )
    assert deleted.status_code == 204
    again = await rpc(client, "ping", session_id=session_id, request_id=5)
    assert again.status_code == 404


async def test_content_type_must_be_json(client: httpx.AsyncClient):
    response = await client.post(
        "/api/mcp", content=b"{}", headers={"Content-Type": "text/plain"}
    )
    assert response.status_code == 415


async def test_resources_list_and_templates(client: httpx.AsyncClient):
    listed = await rpc(client, "resources/list", request_id=1)
    uris = {item["uri"] for item in listed.json()["result"]["resources"]}
    assert "coda://agents" in uris

    templates = await rpc(client, "resources/templates/list", request_id=2)
    template_uris = {
        item["uriTemplate"] for item in templates.json()["result"]["resourceTemplates"]
    }
    assert {
        "coda://runs/{run_id}/summary",
        "coda://runs/{run_id}/output",
        "coda://runs/{run_id}/tools",
        "coda://runs/{run_id}/tools/{call_id}",
        "coda://runs/{run_id}/logs",
        "coda://conversations/{id}/messages",
        "coda://conversations/{id}/task-card",
        "coda://conversations/{id}/files/{path}",
        "coda://collab/{collab_run_id}/tickets",
        "coda://collab/{collab_run_id}/steps/{step_id}",
    } <= template_uris

    read = await rpc(client, "resources/read", {"uri": "coda://agents"}, request_id=3)
    contents = read.json()["result"]["contents"]
    assert contents[0]["uri"] == "coda://agents"
    assert json.loads(contents[0]["text"])["total"] >= 0

    missing = await rpc(
        client, "resources/read", {"uri": "coda://nope"}, request_id=4
    )
    assert missing.json()["error"]["code"] == -32601


def test_tool_result_truncates_by_utf8_bytes():
    result = tool_result({"text": "中" * 30_000})
    raw = result["content"][0]["text"]
    assert len(raw.encode("utf-8")) <= 24 * 1024
    payload = json.loads(raw)
    assert payload["truncated"] is True
    assert payload["preview"]
    assert "\ufffd" not in payload["preview"]
