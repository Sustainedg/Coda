"""对外 MCP 测试的共享小工具。"""
from __future__ import annotations

import json
from typing import Any

import httpx

DEFAULT_PASSWORD = "coda-test-pass-123456"


def auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def register(
    client: httpx.AsyncClient, username: str, password: str = DEFAULT_PASSWORD
) -> dict:
    response = await client.post(
        "/api/auth/register", json={"username": username, "password": password}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def create_token(
    client: httpx.AsyncClient,
    *,
    headers: dict[str, str] | None = None,
    **body: Any,
) -> dict:
    payload = {
        "name": body.pop("name", "测试令牌"),
        "scopes": body.pop("scopes", ["agents"]),
        **body,
    }
    response = await client.post("/api/mcp-tokens", json=payload, headers=headers or {})
    assert response.status_code == 200, response.text
    return response.json()


async def rpc(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    token: str | None = None,
    session_id: str | None = None,
    request_id: Any = 1,
    extra_headers: dict[str, str] | None = None,
) -> httpx.Response:
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers.update(auth_header(token))
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    if extra_headers:
        headers.update(extra_headers)
    body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        body["params"] = params
    if request_id is not None:
        body["id"] = request_id
    return await client.post("/api/mcp", json=body, headers=headers)


async def initialize(
    client: httpx.AsyncClient,
    *,
    token: str | None = None,
    protocol_version: str = "2025-03-26",
) -> tuple[str | None, dict[str, Any]]:
    response = await rpc(
        client,
        "initialize",
        {"protocolVersion": protocol_version, "capabilities": {}, "clientInfo": {"name": "test"}},
        token=token,
        request_id=1,
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert "result" in data, data
    return response.headers.get("Mcp-Session-Id"), data["result"]


async def call_tool(
    client: httpx.AsyncClient,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    token: str | None = None,
    session_id: str | None = None,
    request_id: Any = 10,
    extra_headers: dict[str, str] | None = None,
) -> tuple[bool, Any, dict[str, Any]]:
    """调用一个工具，返回 ``(is_error, 解析后的文本 / 原始文本, 完整响应)``。"""
    response = await rpc(
        client,
        "tools/call",
        {"name": name, "arguments": arguments or {}},
        token=token,
        session_id=session_id,
        request_id=request_id,
        extra_headers=extra_headers,
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert "result" in data, data
    result = data["result"]
    text = result["content"][0]["text"]
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = text
    return bool(result.get("isError")), parsed, data


async def wait_until(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> None:
    import asyncio
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        await asyncio.sleep(interval)
    raise AssertionError("等待条件超时")
