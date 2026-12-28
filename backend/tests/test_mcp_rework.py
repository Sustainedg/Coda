"""MCP 多内核路由 · 审查返工 R1–R9 的复现用例。

本文件先于修复编写：每条用例都对应一个真实缺陷，修复前应当失败，
修复后应通过。分组与《审查与返工清单》一致：

* R1–R4　第一批：默认运行路径（桥接关闭时的常规路径）。
* R5–R7　第二批：桥接协议与生命周期。
* R8　　　架构复用（旧 SSE 原始会话抽成共享叶子并被 harness 复用）。
* R9　　　执行环境能力判断（无证据默认保守、远程执行不得用控制端本机事实）。
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest

import mcp_fixtures
from app.agents import get_agent
from app.agents.base import McpBridgeContext
from app.agents.builtin import harness_mcp, mcp_wire
from app.agents.mcp import McpMount, McpServerSpec
from app.db import SessionLocal
from app.models import McpServer
from app.runtime import mcp as mcp_service
from app.runtime import mcp_bridge, mcp_execution
from app.runtime import mcp_bridge_protocol as protocol
from app.runtime.mcp_common import McpError
from app.runtime.mcp_bridge import BridgeLease, BridgeManager

auth_client = mcp_fixtures.auth_client

# R1 / R5–R7 复用既有夹具，避免重复造轮子。
from test_mcp_execution import _selections, _setup  # noqa: E402
from test_mcp_bridge_protocol import (  # noqa: E402
    _FakeLease,
    _FakeRaw,
    _Resolver,
    _auth,
    _client,
    _initialize,
)


# ---------------------------------------------------------------------------
# 第一批：默认运行路径
# ---------------------------------------------------------------------------


async def test_r1_disabled_required_identity_is_rejected_before_any_read(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """必需独立身份对应的服务被停用/不可用时，必须在任何 reader 取密前中止。

    缺陷：resolve_bindings 的独立身份分支不检查 server.enabled/available，
    选择照常返回；失败被拖到 _selection_reader 才发生（排在前面的项已解密）。
    修复后：resolve_bindings 直接抛 McpError，解密次数为 0。
    """
    _user, owner_id, _service, _identity_id, profile = await _setup(
        auth_client, "rework-r1"
    )
    async with SessionLocal() as session:
        row = await session.get(McpServer, _service["id"])
        assert row is not None
        row.enabled = False
        session.add(row)
        await session.commit()

    decrypts: list[int] = []
    monkeypatch.setattr(
        "app.runtime.mcp.decrypt", lambda *a, **k: decrypts.append(1) or None
    )
    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=profile.id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    async with SessionLocal() as session:
        with pytest.raises(McpError):
            await mcp_execution.resolve_bindings(session, scope, profile)
    assert decrypts == [], "必需项停用必须在任何取密之前失败"


def test_r2_optional_drop_rerenders_with_pruned_specs() -> None:
    """可选遗漏后「剔除再渲染一次」必须真的用剩余项重渲染。

    缺陷：第二次 render_mount() 仍从含被剔除项的 ctx.mcp_servers 生成，
    从未把 remaining 传下去。修复后：render_mount 收到的是剪枝后的列表。
    """
    a = McpServerSpec(name="A", slug="a", transport="http", url="https://a.test/mcp")
    b = McpServerSpec(name="B", slug="b", transport="http", url="https://b.test/mcp")
    # 首轮只写了 a，b 作为可选遗漏。
    first = McpMount(home_name="home", files={"mcp.json": "{}"}, mounted_names={"a": "a"})
    seen: list[list[str] | None] = []

    def render(specs: list[McpServerSpec]) -> McpMount:
        seen.append([s.slug for s in specs])
        return McpMount(
            home_name="home", files={"mcp.json": "{}"}, mounted_names={"a": "a"}
        )

    _mount, remaining, warnings = mcp_service._audit_mount_and_rerender(
        [a, b], first, label="测试配置", render_mount=render
    )
    assert seen == [["a"]], "第二次渲染必须基于剔除后的剩余项"
    assert [s.slug for s in remaining] == ["a"]
    assert any("b" in item for item in warnings)


def test_r3_write_files_existing_flag_does_not_leak_between_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多文件写入时，前一个文件「已存在」不能污染后一个文件的 guard_existing 判定。"""
    base = tmp_path
    (base / "sub1").mkdir()
    (base / "sub1" / "a.json").write_text("旧内容", encoding="utf-8")
    real_mkdir = Path.mkdir

    def flaky_mkdir(self: Path, *args, **kwargs):
        if str(self).endswith("sub2"):
            raise OSError("模拟目录不可写")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", flaky_mkdir)
    # sub2/b.json 原本不存在 → 普通配置写失败只应告警，而不是「旧配置残留」阻断启动。
    warnings = mcp_service._write_files(
        base,
        {"sub1/a.json": "x", "sub2/b.json": "y"},
        label="项目配置",
        guard_existing=True,
    )
    assert any("sub2/b.json" in item for item in warnings)


def test_r4_run_path_honors_availability_before_reader() -> None:
    """运行路由层必须按真实 available/enabled 判定，不能把恒为 True 的请求交给 reader。

    覆盖范围说明（对应第二轮复审补充检查）：本用例直接构造带真实可用状态的
    ``McpSelection``，验证 ``_route_selections`` 路由层。``resolve_bindings`` 对
    停用/不可用共享项的既有过滤发生在更早阶段且保持静默（升级前约定）；因此
    该用例不声称能覆盖 resolve_bindings 的筛选。必需身份停用已由 R1 在取密前拒绝。
    """
    definition = get_agent("openai-harness")
    scope = mcp_execution.build_scope(
        owner_id="u1", profile_id="p1", scenario=mcp_execution.McpScenario.CHAT
    )
    common = dict(
        scope=scope,
        service_id="svc-off",
        slug="svc-off",
        name="停用服务",
        source_kind="manual",
        transport="http",
        auth_mode="shared",
    )
    optional = mcp_execution.McpSelection(
        **common, required=False, available=False, enabled=True
    )
    kept, warnings, _decisions = mcp_execution._route_selections(definition, [optional])
    assert kept == [], "停用的可选项不该进入本轮准备"
    assert any("停用服务" in item for item in warnings)

    required = mcp_execution.McpSelection(
        **common, required=True, available=True, enabled=False
    )
    with pytest.raises(McpError):
        mcp_execution._route_selections(definition, [required])


# ---------------------------------------------------------------------------
# 第二批：桥接协议与生命周期
# ---------------------------------------------------------------------------


class _AwaitingCloseRaw(_FakeRaw):
    """close() 里带一个挂起点，才能暴露「取消自身」被吞掉的取消异常。"""

    async def close(self) -> None:  # type: ignore[override]
        await asyncio.sleep(0)
        self.closed = True


class _ActiveButInvalidLease(_FakeLease):
    """租约仍「活跃」但 validate 会失败：模拟分配在会话进行中被撤销。"""

    def active_now(self) -> bool:
        return True


async def test_r5_auth_failure_does_not_cancel_its_own_request() -> None:
    """租约失效时关闭会话不能把当前正在处理的请求一起取消（否则 403 变 CancelledError）。"""
    raw = _AwaitingCloseRaw()
    raw.tools_pages = [{"tools": [{"name": "echo"}]}]
    lease = _ActiveButInvalidLease("brg_r5", raw)
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        init = await _initialize(client, lease.ticket)
        sid = init.headers["mcp-session-id"]
        await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers={
                **_auth(lease.ticket),
                "Mcp-Session-Id": sid,
                "MCP-Protocol-Version": "2024-11-05",
            },
        )
        lease.valid = False  # 分配被撤销：下一次调用应明确 403
        resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "echo", "arguments": {}},
            },
            headers={
                **_auth(lease.ticket),
                "Mcp-Session-Id": sid,
                "MCP-Protocol-Version": "2024-11-05",
            },
        )
        assert resp.status_code == 403
    await state.close_all()


class _VersionRaw(_FakeRaw):
    def __init__(self, version: str) -> None:
        super().__init__()
        self.version = version

    async def request(self, method: str, params: dict, *, timeout: float) -> dict:
        if method == "initialize":
            self.calls.append((method, dict(params or {})))
            return {
                "protocolVersion": self.version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-upstream", "version": "1"},
            }
        return await super().request(method, params, timeout=timeout)


async def test_r6_bridge_echoes_requested_protocol_version() -> None:
    """两跳各自协商：桥支持下游请求的版本时，MUST 回同一版本，不照搬上游版本。"""
    # 下游要 2025-03-26，上游却回 2024-11-05：桥应回 2025-03-26。
    raw_low = _VersionRaw("2024-11-05")
    lease = _FakeLease("brg_r6a", raw_low)
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        init = await _initialize(client, lease.ticket, version="2025-03-26")
        assert init.json()["result"]["protocolVersion"] == "2025-03-26"
    await state.close_all()

    # 下游要 2024-11-05，上游回 2025-03-26：桥应回 2024-11-05（不伪装成新版）。
    raw_high = _VersionRaw("2025-03-26")
    lease2 = _FakeLease("brg_r6b", raw_high)
    state2 = protocol.BridgeProtocolState()
    app2 = protocol.create_bridge_app(_Resolver(lease2), state2)
    async with _client(app2) as client:
        init = await _initialize(client, lease2.ticket, version="2024-11-05")
        assert init.json()["result"]["protocolVersion"] == "2024-11-05"
    await state2.close_all()


async def test_r6b_raw_http_session_sends_negotiated_protocol_header() -> None:
    """共享的 RawStreamableHttpSession 协商后必须带上 MCP-Protocol-Version 头。"""
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({k.lower(): v for k, v in request.headers.items()})
        payload = json.loads(request.content)
        if payload.get("method") == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload.get("id"),
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                    },
                },
            )
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": payload.get("id"), "result": {"tools": []}},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    session = mcp_wire.RawStreamableHttpSession(
        "https://upstream.test/mcp", client=client, owns_client=True
    )
    await session.request("initialize", {}, timeout=5)
    await session.request("tools/list", {}, timeout=5)
    assert seen[1].get("mcp-protocol-version") == "2025-03-26"
    await session.close()


def test_r7_expired_lease_is_pruned_and_not_counted() -> None:
    """过期/废弃租约应从管理表剔除，active_lease_count 不能把死租约算成活跃。"""
    manager = BridgeManager()
    spec = McpServerSpec(
        name="搜索", slug="search", transport="sse", url="https://up.test/sse"
    )
    scope = mcp_execution.build_scope(
        owner_id=None,
        profile_id="profile-1",
        scenario=mcp_execution.McpScenario.CHAT,
    )
    now = time.monotonic()
    lease = BridgeLease(
        manager=manager,
        lease_id="lease_expired",
        ticket="brg_expired",
        service_id="svc-1",
        slug="search",
        owner_id=None,
        profile_id="profile-1",
        profile_revision=0,
        service_updated_at=None,
        normalized_url="https://up.test/sse",
        upstream_spec=spec,
        scope=scope,
        created_at=now - 100,
        expires_at=now - 10,
        hard_expires_at=now - 5,
        operation_timeout_seconds=5.0,
        connect_timeout_seconds=5.0,
        execution_id="exec-1",
    )
    manager._leases_by_id[lease.lease_id] = lease
    manager._leases_by_ticket[lease.ticket] = lease

    assert manager.active_lease_count == 0
    assert asyncio.run(manager.resolve_ticket(lease.ticket)) is None
    assert lease.lease_id not in manager._leases_by_id
    assert lease.ticket not in manager._leases_by_ticket


# ---------------------------------------------------------------------------
# 架构复用
# ---------------------------------------------------------------------------


async def test_r8_harness_reuses_the_shared_sse_frame_parser() -> None:
    """旧 SSE 帧解析只能有一份实现：harness 必须复用 mcp_wire 的共享叶子。"""
    assert harness_mcp._iter_sse is mcp_wire.iter_sse_frames

    async def lines():
        for raw in ("event: message", "data: {", "data: }", "", "data: 尾"):
            yield raw

    frames = [frame async for frame in mcp_wire.iter_sse_frames(lines())]
    assert frames == [("message", "{\n}"), ("message", "尾")]


# ---------------------------------------------------------------------------
# 执行环境能力判断
# ---------------------------------------------------------------------------


def test_r9_bridge_context_defaults_are_conservative() -> None:
    """无证据时 McpBridgeContext 的四个环境事实必须是 False（保守 unknown）。"""
    ctx = McpBridgeContext()
    assert ctx.isolation is False
    assert ctx.env_credential_delivery is False
    assert ctx.loopback_reachable is False
    assert ctx.resume_refresh is False


def test_r9_bridge_context_demotes_remote_execution() -> None:
    """远程执行端的能力判断不得拿控制端本机事实冒充（回环/续接刷新都不成立）。"""
    remote = mcp_execution.build_scope(
        owner_id="u1",
        profile_id="p1",
        scenario=mcp_execution.McpScenario.REMOTE,
        device_id="device-remote",
    )
    ctx = mcp_service._bridge_context(remote)
    assert ctx.loopback_reachable is False
    assert ctx.resume_refresh is False


# ---------------------------------------------------------------------------
# 第二轮加固：协议错误处理与生命周期回收
# ---------------------------------------------------------------------------


async def test_r6c_request_without_id_is_not_swallowed_as_notification() -> None:
    """请求类方法缺 id 必须回 -32600，不能当通知 202 吞掉（tools/call 会假成功）。"""
    raw = _FakeRaw()
    raw.tools_pages = [{"tools": [{"name": "echo"}]}]
    lease = _FakeLease("brg_r6c", raw)
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        init = await _initialize(client, lease.ticket)
        sid = init.headers["mcp-session-id"]
        headers = {
            **_auth(lease.ticket),
            "Mcp-Session-Id": sid,
            "MCP-Protocol-Version": "2024-11-05",
        }
        await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers=headers,
        )
        before = len([c for c in raw.calls if c[0] == "tools/call"])
        resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {"name": "echo", "arguments": {}},
            },
            headers=headers,
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == -32600
        assert len([c for c in raw.calls if c[0] == "tools/call"]) == before
        # 真正的 notifications/* 仍然是 202 空体。
        note = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=headers,
        )
        assert note.status_code == 202
    await state.close_all()


async def test_r6d_sessions_per_lease_are_capped() -> None:
    """同一租约反复 initialize 不能无限开上游连接/会话，必须受上限约束。"""
    raw = _FakeRaw()
    lease = _FakeLease("brg_r6d", raw)
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        opened = 0
        for i in range(protocol.MAX_SESSIONS_PER_LEASE + 1):
            init = await _initialize(client, lease.ticket)
            if init.status_code == 200:
                opened += 1
            else:
                assert init.status_code == 429, init.text
                assert init.json()["error"]["code"] == -32000
        assert opened == protocol.MAX_SESSIONS_PER_LEASE
    await state.close_all()


async def test_r7b_prune_expired_removes_dead_leases() -> None:
    """过期租约不能只靠「被再次访问」才剔除； prune 必须主动清理会话与条目。"""
    manager = BridgeManager()
    spec = McpServerSpec(
        name="搜索", slug="search", transport="sse", url="https://up.test/sse"
    )
    scope = mcp_execution.build_scope(
        owner_id=None, profile_id="profile-1", scenario=mcp_execution.McpScenario.CHAT
    )
    now = time.monotonic()
    lease = BridgeLease(
        manager=manager,
        lease_id="lease_dead",
        ticket="brg_dead",
        service_id="svc-1",
        slug="search",
        owner_id=None,
        profile_id="profile-1",
        profile_revision=0,
        service_updated_at=None,
        normalized_url="https://up.test/sse",
        upstream_spec=spec,
        scope=scope,
        created_at=now - 100,
        expires_at=now - 10,
        hard_expires_at=now - 5,
        operation_timeout_seconds=5.0,
        connect_timeout_seconds=5.0,
        execution_id="exec-1",
    )
    manager._leases_by_id[lease.lease_id] = lease
    manager._leases_by_ticket[lease.ticket] = lease
    assert await manager.prune_expired() == 1
    assert lease.lease_id not in manager._leases_by_id
    assert lease.ticket not in manager._leases_by_ticket
    assert await manager.prune_expired() == 0


# ---------------------------------------------------------------------------
# 第二轮要求：保留第一轮已经通过的四条行为
# ---------------------------------------------------------------------------


def test_preserve_mount_no_missing_returns_original_without_rerender() -> None:
    """重渲染正常路径：没有遗漏时不触发第二次渲染，原样返回首轮挂载。"""
    a = McpServerSpec(name="A", slug="a", transport="http", url="https://a.test/mcp")
    first = McpMount(home_name="home", files={"mcp.json": "{}"}, mounted_names={"a": "a"})
    calls: list[int] = []

    def render(specs):
        calls.append(len(list(specs)))
        return first

    mount, expected, warnings = mcp_service._audit_mount_and_rerender(
        [a], first, label="测试配置", render_mount=render
    )
    assert calls == []
    assert mount is first
    assert [s.slug for s in expected] == ["a"]
    assert warnings == []


async def test_preserve_old_protocol_version_negotiation() -> None:
    """旧版本（2024-11-05）协商保持通过：下游要旧版、上游回旧版 → 回旧版。"""
    raw = _FakeRaw()  # 其 initialize 固定回 2024-11-05
    lease = _FakeLease("brg_preserve_old", raw)
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        init = await _initialize(client, lease.ticket, version="2024-11-05")
        assert init.status_code == 200
        assert init.json()["result"]["protocolVersion"] == "2024-11-05"
    await state.close_all()
