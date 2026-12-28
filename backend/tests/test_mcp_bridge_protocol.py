"""T08–T09 · 本机受管 MCP 桥协议层（不连真实网络 / 不读数据库）。"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.runtime import mcp_bridge_protocol as protocol
from app.agents.builtin.mcp_wire import RawSseSession, RawWireError


class _FakeRaw:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.notifications: list[tuple[str, dict]] = []
        self.closed = False
        self.tools_pages: list[dict] = []
        self.tools_error: Exception | None = None
        self.call_result: dict = {
            "content": [
                {"type": "text", "text": "echo:你好"},
                {"type": "image", "mimeType": "image/png", "data": "AAAA"},
            ],
            "structuredContent": {"ok": True},
            "isError": False,
        }
        self.call_error: Exception | None = None
        self.call_gate: asyncio.Event | None = None
        self.calls_seen = 0

    async def connect(self, timeout: float) -> None:
        return None

    async def request(self, method: str, params: dict, *, timeout: float) -> dict:
        self.calls.append((method, dict(params or {})))
        if method == "initialize":
            return {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-upstream", "version": "1"},
            }
        if method == "tools/list":
            if self.tools_error is not None:
                raise self.tools_error
            if not self.tools_pages:
                return {"tools": []}
            index = min(self.calls_seen, len(self.tools_pages) - 1)
            self.calls_seen += 1
            return self.tools_pages[index]
        if method == "tools/call":
            if self.call_gate is not None:
                await self.call_gate.wait()
            if self.call_error is not None:
                raise self.call_error
            return self.call_result
        raise AssertionError(f"unexpected upstream method {method}")

    async def notify(self, method: str, params: dict | None = None, *, timeout: float) -> None:
        self.notifications.append((method, dict(params or {})))

    async def close(self) -> None:
        self.closed = True


class _FakeLease:
    def __init__(self, ticket: str, raw: _FakeRaw, *, lease_id: str = "lease-1") -> None:
        self.lease_id = lease_id
        self.service_id = "svc-1"
        self.slug = "search"
        self.ticket = ticket
        self.raw = raw
        self.valid = True
        self.validations = 0
        self.opened = 0

    def active_now(self) -> bool:
        return self.valid

    async def validate(self) -> None:
        self.validations += 1
        if not self.valid:
            raise RuntimeError("lease invalid")

    async def open_upstream(self, timeout: float):
        self.opened += 1
        return self.raw

    def timeout_for(self, operation: str) -> float:
        return 5.0


class _Resolver:
    def __init__(self, lease: _FakeLease) -> None:
        self.lease = lease

    async def resolve_ticket(self, ticket: str):
        return self.lease if ticket == self.lease.ticket else None


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
        base_url="http://127.0.0.1:9999",
    )


def _auth(ticket: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {ticket}"}


async def _initialize(client: httpx.AsyncClient, ticket: str, version: str = "2024-11-05"):
    return await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": version,
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
        headers=_auth(ticket),
    )


async def _tools_list(client, ticket, session_id, request_id=2):
    return await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": request_id, "method": "tools/list", "params": {}},
        headers={
            **_auth(ticket),
            "Mcp-Session-Id": session_id,
            "MCP-Protocol-Version": "2024-11-05",
        },
    )


async def _call(client, ticket, session_id, name, arguments, request_id=3):
    return await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers={
            **_auth(ticket),
            "Mcp-Session-Id": session_id,
            "MCP-Protocol-Version": "2024-11-05",
        },
    )


async def test_initialize_handshake_hides_upstream_and_declares_only_tools():
    raw = _FakeRaw()
    lease = _FakeLease("brg_ticket_1", raw)
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        response = await _initialize(client, lease.ticket)
        assert response.status_code == 200
        body = response.json()
        result = body["result"]
        assert result["protocolVersion"] == "2024-11-05"
        assert result["capabilities"] == {"tools": {}}
        assert result["serverInfo"]["name"] == "coda-mcp-bridge"
        session_id = response.headers["mcp-session-id"]
        assert session_id.startswith("sess_")
        assert lease.opened == 1 and lease.validations >= 1
        assert [call[0] for call in raw.calls] == ["initialize"]
        assert raw.notifications == [("notifications/initialized", {})]
        text = response.text
        assert "fake-upstream" not in text
        assert "brg_ticket_1" not in text
        # 初始化后的通知返回 202 空体，不重复转发上游 initialized。
        notif = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            headers={**_auth(lease.ticket), "Mcp-Session-Id": session_id},
        )
        assert notif.status_code == 202 and notif.content == b""
        assert raw.notifications == [("notifications/initialized", {})]
        await state.close_all()


async def test_tools_list_preserves_contract_and_validates_limits():
    raw = _FakeRaw()
    raw.tools_pages = [
        {
            "tools": [
                {
                    "name": "search",
                    "description": "检索",
                    "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
                    "outputSchema": {"type": "object"},
                    "annotations": {"readOnlyHint": True},
                    "unexpected": "drop",
                }
            ],
            "nextCursor": "page-2",
        },
        {
            "tools": [
                {
                    "name": "read",
                    "description": "读取",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]
        },
    ]
    lease = _FakeLease("brg_ticket_2", raw)
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        init = await _initialize(client, lease.ticket)
        session_id = init.headers["mcp-session-id"]
        response = await _tools_list(client, lease.ticket, session_id)
        assert response.status_code == 200
        tools = response.json()["result"]["tools"]
        assert [tool["name"] for tool in tools] == ["search", "read"]
        assert tools[0]["inputSchema"]["properties"]["q"]["type"] == "string"
        assert tools[0]["outputSchema"] == {"type": "object"}
        assert tools[0]["annotations"] == {"readOnlyHint": True}
        assert "unexpected" not in tools[0]
        assert "nextCursor" not in response.json()["result"]

        # 重复工具名、循环游标、超过工具上限都必须报错，不能改名或截断。
        for pages in (
            [{"tools": [{"name": "x"}, {"name": "x"}]}],
            [{"tools": [{"name": "x"}], "nextCursor": "loop"}, {"tools": [], "nextCursor": "loop"}],
            [{"tools": [{"name": f"t{i}"} for i in range(protocol.MAX_TOOLS + 1)]}],
            [
                {"tools": [], "nextCursor": f"c{i}"}
                for i in range(protocol.MAX_PAGES + 1)
            ],
        ):
            raw.calls_seen = 0
            raw.tools_pages = pages
            # 重新建会话，避免上一次的 allowed_tools 干扰。
            init = await _initialize(client, lease.ticket)
            sid = init.headers["mcp-session-id"]
            bad = await _tools_list(client, lease.ticket, sid)
            assert bad.status_code == 502, bad.text
            assert bad.json()["error"]["code"] == -32000
        await state.close_all()


async def test_tools_call_preserves_result_and_rejects_unpublished_or_retries():
    raw = _FakeRaw()
    raw.tools_pages = [{"tools": [{"name": "search", "inputSchema": {"type": "object"}}]}]
    lease = _FakeLease("brg_ticket_3", raw)
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        init = await _initialize(client, lease.ticket)
        sid = init.headers["mcp-session-id"]
        # 未先枚举工具：拒绝。
        early = await _call(client, lease.ticket, sid, "search", {"q": "x"})
        assert early.status_code == 200 and early.json()["error"]["code"] == -32602
        listed = await _tools_list(client, lease.ticket, sid)
        assert listed.status_code == 200
        before_calls = len([c for c in raw.calls if c[0] == "tools/call"])
        called = await _call(client, lease.ticket, sid, "search", {"q": "x"})
        assert called.status_code == 200
        result = called.json()["result"]
        assert result["isError"] is False
        assert result["structuredContent"] == {"ok": True}
        assert result["content"][1]["type"] == "image"
        assert len([c for c in raw.calls if c[0] == "tools/call"]) == before_calls + 1
        # 业务错误保留 isError 结果，不变成 JSON-RPC 协议错误。
        raw.call_result = {
            "isError": True,
            "content": [{"type": "text", "text": "boom"}],
        }
        business = await _call(client, lease.ticket, sid, "search", {"q": "x"})
        assert business.json()["result"]["isError"] is True
        # 未公布工具拒绝。
        unknown = await _call(client, lease.ticket, sid, "other", {})
        assert unknown.json()["error"]["code"] == -32602
        # 上游失败只尝试一次，不自动重放。
        raw.call_result = {"content": []}
        raw.call_error = Exception("timeout")
        before = len([c for c in raw.calls if c[0] == "tools/call"])
        failed = await _call(client, lease.ticket, sid, "search", {"q": "x"})
        assert failed.status_code == 502
        assert len([c for c in raw.calls if c[0] == "tools/call"]) == before + 1
        # 授权失效后调用被拒绝。
        raw.call_error = None
        lease.valid = False
        invalid = await _call(client, lease.ticket, sid, "search", {"q": "x"})
        assert invalid.status_code in (401, 403, 404)
        await state.close_all()


async def test_protocol_rejects_bad_requests_versions_batches_and_hosts():
    raw = _FakeRaw()
    lease = _FakeLease("brg_ticket_4", raw)
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        # GET 不提供独立事件流。
        get = await client.get("/mcp", headers=_auth(lease.ticket))
        assert get.status_code == 405
        # 无票据 / 非桥接前缀 / 错误 content-type / 非法 JSON / 批量 / 未知版本。
        assert (await client.post("/mcp", json={})).status_code == 401
        bad_ticket = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=_auth("pat_x")
        )
        assert bad_ticket.status_code == 401
        assert (
            await client.post(
                "/mcp",
                content=b"{}",
                headers={**_auth(lease.ticket), "Content-Type": "text/plain"},
            )
        ).status_code == 415
        bad_json = await client.post(
            "/mcp",
            content=b"{not json",
            headers={**_auth(lease.ticket), "Content-Type": "application/json"},
        )
        assert bad_json.status_code == 400
        batch = await client.post(
            "/mcp",
            json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
            headers=_auth(lease.ticket),
        )
        assert batch.status_code == 400
        # 格式非法（非日期版本字符串）仍明确拒绝，且不能触发上游连接。
        malformed = await _initialize(client, lease.ticket, version="not-a-version")
        assert malformed.json()["error"]["code"] == -32602
        assert lease.opened == 0, "格式非法的版本不能触发上游连接"
        # 格式正确但未支持的日期版本按规范协商回最新支持版本（HTTP 200 正常初始化）。
        negotiated = await _initialize(client, lease.ticket, version="1999-01-01")
        assert negotiated.status_code == 200
        assert negotiated.json()["result"]["protocolVersion"] == max(
            protocol.SUPPORTED_PROTOCOL_VERSIONS
        )
        assert lease.opened == 1
        await state.close_session(negotiated.headers["mcp-session-id"])
        # 非回环 Host / Origin 拒绝。
        bad_host = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={**_auth(lease.ticket), "Host": "evil.example"},
        )
        assert bad_host.status_code == 403
        bad_origin = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={**_auth(lease.ticket), "Origin": "https://evil.example"},
        )
        assert bad_origin.status_code == 403
        # 请求体过大。
        huge = await client.post(
            "/mcp",
            content=b"{" + b" " * (protocol.MAX_BODY_BYTES + 1) + b"}",
            headers={**_auth(lease.ticket), "Content-Type": "application/json"},
        )
        assert huge.status_code == 413
        # 缺失 / 错误会话与协议头不一致。
        init = await _initialize(client, lease.ticket)
        sid = init.headers["mcp-session-id"]
        missing = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
            headers=_auth(lease.ticket),
        )
        assert missing.status_code == 400
        wrong = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
            headers={**_auth(lease.ticket), "Mcp-Session-Id": "sess_unknown"},
        )
        assert wrong.status_code == 404
        wrong_proto = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
            headers={
                **_auth(lease.ticket),
                "Mcp-Session-Id": sid,
                "MCP-Protocol-Version": "2025-03-26",
            },
        )
        assert wrong_proto.status_code == 400
        # 未知方法不转交上游。
        unknown = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "resources/list"},
            headers={**_auth(lease.ticket), "Mcp-Session-Id": sid},
        )
        assert unknown.json()["error"]["code"] == -32601
        assert all(call[0] in ("initialize",) for call in raw.calls)
        await state.close_all()


async def test_multiple_sessions_delete_and_cancel_are_isolated():
    raw = _FakeRaw()
    raw.tools_pages = [{"tools": [{"name": "slow"}]}]
    raw.call_gate = asyncio.Event()
    lease = _FakeLease("brg_ticket_5", raw)
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        first = await _initialize(client, lease.ticket)
        second = await _initialize(client, lease.ticket)
        sid1 = first.headers["mcp-session-id"]
        sid2 = second.headers["mcp-session-id"]
        assert sid1 != sid2
        await _tools_list(client, lease.ticket, sid1)
        await _tools_list(client, lease.ticket, sid2)
        # 取消只影响对应调用。
        pending = asyncio.create_task(
            _call(client, lease.ticket, sid1, "slow", {}, request_id=77)
        )
        await asyncio.sleep(0.05)
        cancel = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 77},
            },
            headers={**_auth(lease.ticket), "Mcp-Session-Id": sid1},
        )
        assert cancel.status_code == 202
        response = await pending
        assert response.json()["error"]["code"] == -32800
        # DELETE 只关闭指定会话，另一个仍可用。
        deleted = await client.delete(
            "/mcp", headers={**_auth(lease.ticket), "Mcp-Session-Id": sid1}
        )
        assert deleted.status_code == 204
        assert sid1 not in state.sessions and sid2 in state.sessions
        still = await _tools_list(client, lease.ticket, sid2)
        assert still.status_code == 200
        # 关闭租约回收全部会话。
        await state.close_lease(lease.lease_id)
        assert state.sessions == {}
        assert raw.closed is True


async def test_raw_sse_rejects_cross_origin_message_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=b"event: endpoint\ndata: http://evil.example/messages\n\n",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        session = RawSseSession("http://127.0.0.1:9999/sse", client=client)
        with pytest.raises(RawWireError) as excinfo:
            await session.connect(2)
        assert "跨来源" in str(excinfo.value)
