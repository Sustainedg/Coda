"""T08 / T10 / T11 · 受管桥路由、租约、凭据交付、隔离与回退（离线模拟）。"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.agents import AgentContext, get_agent
from app.agents.base import (
    AgentDefinition,
    Capabilities,
    Invocation,
    McpBridgeContext,
    McpCompatibility,
    Runtime,
)
from app.agents.mcp import (
    McpMount,
    McpServerSpec,
    plan_required_http_env,
    to_json_config_with_names,
)
from app.db import SessionLocal
from app.models import AgentMcpServer, AgentProfile, McpIdentityCredential, McpServer
from app.runtime import mcp as mcp_service
from app.runtime import mcp_bridge
from app.runtime import mcp_bridge_evidence as bridge_evidence
from app.runtime import mcp_identities as identities
from app.runtime import mcp_execution
from app.runtime import mcp_routing
from app.runtime import mcp_secrets
from app.runtime import runner
from app.runtime import service as runtime_service
from app.runtime.mcp_bridge import BridgeError, BridgeManager
from app.settings import get_settings
from mcp_fixtures import identity_verifier

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "verify_mcp_transports.py"


@pytest_asyncio.fixture(autouse=True)
async def _bridge_database():
    from db_reset import reset_database

    await reset_database()
    yield


@pytest.fixture(autouse=True)
def _verified_bridge_evidence():
    """这些用例验证执行端已具备桥接条件的路径：显式登记本机验证记录。

    没有验证记录时生产路径保持保守 unknown（见 mcp_bridge_evidence 与 R9 用例）。
    """
    bridge_evidence.clear_bridge_evidence()
    bridge_evidence.record_bridge_evidence(
        _BridgeFakeAgent(),
        device_id="local",
        os_name=__import__("os").name,
        launch_mode="default",
        cli_version="test-version",
        isolation=True,
        env_credential_delivery=True,
        loopback_reachable=True,
        resume_refresh=True,
    )
    yield
    bridge_evidence.clear_bridge_evidence()


def _load_script():
    spec = importlib.util.spec_from_file_location("verify_mcp_transports_bridge", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _BridgeFakeAgent(AgentDefinition):
    id = "bridge-fake"
    name = "桥接替身"
    runtime = Runtime.CLI
    executable = None
    provisioner = None
    capabilities = Capabilities(mcp=True)

    def __init__(self, *, bridge_ok: bool = True) -> None:
        self.bridge_ok = bridge_ok

    def mcp_compatibility(
        self,
        transport: str,
        auth_mode: str,
        *,
        bridge_context: McpBridgeContext | None = None,
    ) -> McpCompatibility:
        if bridge_context is not None:
            if (
                self.bridge_ok
                and bridge_context.isolation
                and bridge_context.env_credential_delivery
                and bridge_context.loopback_reachable
                and bridge_context.resume_refresh
                and set(bridge_context.capabilities) <= {"tools"}
            ):
                return McpCompatibility("supported")
            return McpCompatibility("unknown", "上下文未验证")
        if auth_mode in ("shared", "none"):
            if transport in ("stdio", "http"):
                return McpCompatibility("supported")
            return McpCompatibility("unsupported", "不支持旧 SSE")
        if auth_mode == "identity" and transport == "http":
            return McpCompatibility("supported")
        return McpCompatibility("unknown", "未验证")

    def mcp_mount(self, ctx: AgentContext) -> McpMount:
        plan = plan_required_http_env(ctx.mcp_servers or [])
        content, names = to_json_config_with_names(ctx.mcp_servers or [], env_plan=plan)
        return McpMount(
            home_name="bridge-home",
            files={"mcp.json": content},
            mounted_names=names,
            secret_free_files=any(spec.required or spec.managed_bridge for spec in ctx.mcp_servers or []),
        )

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        return Invocation(
            argv=["bridge-fake"],
            env=plan_required_http_env(ctx.mcp_servers or []).env_values,
            cwd=ctx.workspace_dir,
            stdin=ctx.prompt,
        )

    def parse_line(self, line: str, run):  # pragma: no cover
        return ()


def _selection(scope, *, service_id: str, slug: str, transport: str = "sse",
               auth_mode: str = "none", required: bool = False,
               source_kind: str = "manual", builtin: bool = False):
    return mcp_execution.McpSelection(
        scope=scope,
        service_id=service_id,
        slug=slug,
        name=slug,
        source_kind=source_kind,
        transport=transport,
        auth_mode=auth_mode,
        required=required,
        profile_revision=0,
        endpoint_revision=1,
        builtin=builtin,
    )


async def _make_world(
    url: str,
    *,
    profile_id: str = "bridge-profile",
    service_id: str = "svc-sse",
    slug: str = "search",
    transport: str = "sse",
    auth_mode: str = "none",
    source_kind: str = "manual",
    builtin_key: str | None = None,
    enabled: bool = True,
    available: bool = True,
    bind: bool = True,
):
    async with SessionLocal() as session:
        profile = AgentProfile(
            id=profile_id,
            name=f"桥接智能体-{profile_id}",
            type_id="bridge-fake",
            owner_id=None,
            mcp_revision=0,
            memory_provider="basic_memory",
        )
        server = McpServer(
            id=service_id,
            name=f"服务-{service_id}",
            slug=slug,
            source_kind=source_kind,
            transport=transport,
            url=url,
            env_encrypted={},
            headers_encrypted={},
            enabled=enabled,
            available=available,
            owner_id=None,
            auth_mode=auth_mode,
            builtin_key=builtin_key,
        )
        session.add(profile)
        session.add(server)
        await session.flush()
        if bind:
            session.add(
                AgentMcpServer(
                    agent_profile_id=profile_id,
                    mcp_server_id=service_id,
                    position=0,
                )
            )
        await session.commit()
    scope = mcp_execution.build_scope(
        owner_id=None,
        profile_id=profile_id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    selection = _selection(
        scope,
        service_id=service_id,
        slug=slug,
        transport=transport,
        auth_mode=auth_mode,
        source_kind=source_kind,
        builtin=builtin_key is not None,
    )
    return profile, scope, selection


@pytest.fixture(autouse=True)
async def _fresh_bridge_manager(monkeypatch: pytest.MonkeyPatch):
    manager = BridgeManager()
    monkeypatch.setattr(mcp_bridge, "manager", manager)
    yield manager
    await manager.shutdown()


def test_t08_bridge_decision_conditions_and_real_kernels_stay_closed():
    definition = _BridgeFakeAgent()
    context = McpBridgeContext(
        os_name="posix",
        isolation=True,
        env_credential_delivery=True,
        loopback_reachable=True,
        resume_refresh=True,
    )
    request = mcp_routing.RouteRequest(
        ref="r1",
        slug="search",
        source_kind="manual",
        transport="sse",
        auth_mode="none",
        required=False,
        capabilities=("tools",),
    )
    decision = mcp_routing.plan_connections(
        definition, [request], sse_bridge_enabled=True, bridge_context=context
    )[0]
    assert decision.route == mcp_routing.ROUTE_BRIDGE
    assert decision.target_transport == "http"
    assert decision.native_status == "unsupported"
    assert decision.reason_code == mcp_routing.REASON_BRIDGE_READY
    # 开关关闭 / 无上下文：回到第一批的 blocked。
    off = mcp_routing.plan_connections(definition, [request])[0]
    assert off.route == mcp_routing.ROUTE_BLOCKED
    assert off.reason_code == mcp_routing.REASON_TRANSPORT_UNSUPPORTED
    # 试点范围外：shared / identity / required / 扫描 / 内置 / 停用 / 非工具能力。
    excluded = [
        mcp_routing.RouteRequest(
            ref="shared", slug="s", source_kind="manual", transport="sse",
            auth_mode="shared", capabilities=("tools",),
        ),
        mcp_routing.RouteRequest(
            ref="identity", slug="i", source_kind="manual", transport="sse",
            auth_mode="identity", required=True, capabilities=("tools",),
        ),
        mcp_routing.RouteRequest(
            ref="required", slug="q", source_kind="manual", transport="sse",
            auth_mode="none", required=True, capabilities=("tools",),
        ),
        mcp_routing.RouteRequest(
            ref="scan", slug="sc", source_kind="user", transport="sse",
            auth_mode="none", capabilities=("tools",), source_type_id="codex",
        ),
        mcp_routing.RouteRequest(
            ref="builtin", slug="b", source_kind="manual", transport="sse",
            auth_mode="none", capabilities=("tools",), builtin=True,
        ),
        mcp_routing.RouteRequest(
            ref="disabled", slug="d", source_kind="manual", transport="sse",
            auth_mode="none", capabilities=("tools",), enabled=False,
        ),
        mcp_routing.RouteRequest(
            ref="unavailable", slug="u", source_kind="manual", transport="sse",
            auth_mode="none", capabilities=("tools",), available=False,
        ),
        mcp_routing.RouteRequest(
            ref="resources", slug="res", source_kind="manual", transport="sse",
            auth_mode="none", capabilities=("tools", "resources"),
        ),
    ]
    for item in excluded:
        decision = mcp_routing.plan_connections(
            definition, [item], sse_bridge_enabled=True, bridge_context=context
        )[0]
        assert decision.route != mcp_routing.ROUTE_BRIDGE, item
    # 适配器上下文缺隔离 / 环境交付 / 回环 / 续接刷新 → unknown 保持关闭。
    for field in ("isolation", "env_credential_delivery", "loopback_reachable", "resume_refresh"):
        bad_context = McpBridgeContext(os_name="posix", **{field: False})
        blocked = mcp_routing.plan_connections(
            definition, [request], sse_bridge_enabled=True, bridge_context=bad_context
        )[0]
        assert blocked.route == mcp_routing.ROUTE_BLOCKED, field
    # 真实内置适配器没有真机证据：本机受管入口一律 unknown。
    for type_id in (
        "claude-code",
        "codex",
        "deepseek-harness",
        "codebuddy-cli",
        "pi",
        "openai-harness",
    ):
        compatibility = get_agent(type_id).mcp_compatibility(
            "http", "identity", bridge_context=context
        )
        assert compatibility.status == "unknown", type_id
    # 预览同样遵守开关与上下文。
    preview = mcp_routing.route_preview(
        definition,
        request,
        sse_bridge_enabled=True,
        bridge_context=context,
    )
    assert preview.route == mcp_routing.ROUTE_BRIDGE
    assert preview.reason_code == mcp_routing.REASON_BRIDGE_READY
    assert preview.can_add is True


def test_bridge_env_namespace_is_independent_of_optional_service_order():
    identity = McpServerSpec(
        name="身份", slug="identity", transport="http", url="https://id.test/mcp",
        headers={"Authorization": "Bearer identity-token", "X-Trace": "id-trace"},
        required=True,
    )
    bridge_one = McpServerSpec(
        name="桥一", slug="bridge-one", transport="http", url="http://127.0.0.1:1/mcp",
        headers={"Authorization": "Bearer bridge-one-token"},
        managed_bridge=True,
    )
    bridge_two = McpServerSpec(
        name="桥二", slug="bridge-two", transport="http", url="http://127.0.0.1:1/mcp",
        headers={"Authorization": "Bearer bridge-two-token"},
        managed_bridge=True,
    )
    normal = McpServerSpec(
        name="普通", slug="normal", transport="http", url="https://normal.test/mcp",
        headers={"Authorization": "Bearer normal-token"},
    )
    for order in (
        [identity, bridge_one, bridge_two, normal],
        [normal, bridge_two, identity, bridge_one],
        [bridge_two, normal, bridge_one, identity],
    ):
        plan = plan_required_http_env(order)
        identity_var = plan.bearer_vars["identity"]
        assert identity_var.startswith("CODA_MCP_") and identity_var.endswith("BEARER_0")
        assert plan.header_vars["identity"]["X-Trace"] == "CODA_MCP_HEADER_0_0"
        assert plan.bearer_vars["bridge-one"].startswith("CODA_MCP_BRIDGE_")
        assert plan.bearer_vars["bridge-two"].startswith("CODA_MCP_BRIDGE_")
        assert plan.bearer_vars["bridge-one"] != plan.bearer_vars["bridge-two"]
        assert "normal" not in plan.bearer_vars
        values = set(plan.env_values.values())
        assert {"identity-token", "id-trace", "bridge-one-token", "bridge-two-token"} <= values
        text, names = to_json_config_with_names(order, env_plan=plan)
        assert set(names) == {"identity", "bridge-one", "bridge-two", "normal"}
        assert "identity-token" not in text
        assert "bridge-one-token" not in text
        assert "bridge-two-token" not in text
        assert "CODA_MCP_BRIDGE_" in text


async def test_bridge_lease_materializes_env_placeholder_and_forwards_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fresh_bridge_manager: BridgeManager
):
    script = _load_script()
    monkeypatch.setattr(get_settings(), "mcp_sse_bridge", True)
    with script.MockServers() as upstream:
        profile, scope, selection = await _make_world(f"{upstream.base_url}/sse")
        definition = _BridgeFakeAgent()
        workspace = tmp_path / "ws"
        workspace.mkdir()
        ctx = AgentContext(
            agent_id=profile.id,
            agent_name=profile.name,
            workspace_dir=str(workspace),
            home_dir=str(tmp_path / "home"),
        )
        cleanup = mcp_secrets.CleanupRecord(execution_id=scope.execution_id)
        async with SessionLocal() as session:
            warnings = await mcp_service.prepare_mcp_home(
                session,
                definition,
                profile,
                None,
                ctx,
                scope=scope,
                selections=[selection],
                cleanup=cleanup,
            )
        assert not any("不可用" in item for item in warnings)
        assert len(ctx.mcp_servers) == 1
        kernel = ctx.mcp_servers[0]
        assert kernel.slug == "search"
        assert kernel.transport == "http"
        assert kernel.managed_bridge is True
        assert kernel.url.startswith("http://127.0.0.1:")
        ticket = kernel.headers["Authorization"].split(" ", 1)[1]
        assert ticket.startswith("brg_")
        lease = _fresh_bridge_manager._leases_by_id
        assert len(lease) == 1 and len(cleanup.bridge_lease_ids) == 1
        # 数据库里的原始服务行保持旧 SSE 地址与传输方式，绝不写回桥地址。
        async with SessionLocal() as session:
            stored = await session.get(McpServer, "svc-sse")
            assert stored is not None
            assert stored.transport == "sse"
            assert stored.url == f"{upstream.base_url}/sse"
        # 落盘配置只有环境变量占位符，没有票据 / 上游地址 / 身份明文。
        config_text = (tmp_path / "home" / "mcp.json").read_text(encoding="utf-8")
        assert "${CODA_MCP_BRIDGE_0}" in config_text
        assert ticket not in config_text
        assert upstream.base_url not in config_text
        # 子进程环境变量拿到票据；运行层擦除名单包含票据。
        invocation = definition.build_invocation(ctx)
        assert invocation.env["CODA_MCP_BRIDGE_0"] == ticket
        assert ticket in runner.run_secrets(ctx)
        # 用内核侧规格走真实回环桥：握手 → 枚举 → 调用。
        async with httpx.AsyncClient(trust_env=False) as client:
            headers = {
                "Authorization": f"Bearer {ticket}",
                "Content-Type": "application/json",
            }
            init = await client.post(
                kernel.url,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
                headers=headers,
            )
            assert init.status_code == 200, init.text
            session_id = init.headers["mcp-session-id"]
            assert "fake-upstream" not in init.text and ticket not in init.text
            headers["Mcp-Session-Id"] = session_id
            headers["MCP-Protocol-Version"] = "2024-11-05"
            listed = await client.post(
                kernel.url,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                headers=headers,
            )
            assert listed.status_code == 200, listed.text
            assert [tool["name"] for tool in listed.json()["result"]["tools"]] == ["echo"]
            echo = f"bridge-{upstream.base_url[-5:]}"
            called = await client.post(
                kernel.url,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "echo", "arguments": {"text": echo}},
                },
                headers=headers,
            )
            assert called.status_code == 200, called.text
            assert called.json()["result"]["content"][0]["text"] == f"echo:{echo}"
            assert ticket not in called.text and upstream.base_url not in called.text
        # 上游实际收到四步与参数回显；诱饵零连接。
        upstream_calls = [
            item for item in upstream.state.snapshot() if item.server == "sse"
        ]
        assert {
            "initialize",
            "notifications/initialized",
            "tools/list",
            "tools/call",
        } <= {item.method for item in upstream_calls}
        call_entries = [item for item in upstream_calls if item.method == "tools/call"]
        assert call_entries and call_entries[0].arguments == {"text": echo}
        assert upstream.state.count_for("decoy") == 0
        # 服务编辑（即使端点版本没变）会使租约失效。
        async with SessionLocal() as session:
            row = await session.get(McpServer, "svc-sse")
            assert row is not None
            row.updated_at = datetime.now(timezone.utc)
            session.add(row)
            await session.commit()
        async with httpx.AsyncClient(trust_env=False) as client:
            stale = await client.post(
                kernel.url,
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "echo", "arguments": {"text": "x"}},
                },
                headers=headers,
            )
            assert stale.status_code == 403
        # 清理记录即使没有含密文件也会回收租约；回收后票据不可用。
        await runtime_service._cleanup_managed_files(cleanup)
        assert _fresh_bridge_manager.active_lease_count == 0
        async with httpx.AsyncClient(trust_env=False) as client:
            rejected = await client.post(
                kernel.url,
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers=headers,
            )
            assert rejected.status_code == 401
        assert _fresh_bridge_manager.state.sessions == {}


async def test_bridge_setting_off_and_pure_direct_never_start_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fresh_bridge_manager: BridgeManager
):
    script = _load_script()
    with script.MockServers() as upstream:
        profile, scope, selection = await _make_world(f"{upstream.base_url}/sse")
        definition = _BridgeFakeAgent()
        ctx = AgentContext(
            agent_id=profile.id,
            agent_name=profile.name,
            workspace_dir=str(tmp_path / "ws"),
            home_dir=str(tmp_path / "home"),
        )
        (tmp_path / "ws").mkdir()
        monkeypatch.setattr(get_settings(), "mcp_sse_bridge", False)
        cleanup = mcp_secrets.CleanupRecord(execution_id=scope.execution_id)
        async with SessionLocal() as session:
            warnings = await mcp_service.prepare_mcp_home(
                session, definition, profile, None, ctx,
                scope=scope, selections=[selection], cleanup=cleanup,
            )
        assert _fresh_bridge_manager.base_url is None
        assert _fresh_bridge_manager.active_lease_count == 0
        assert ctx.mcp_servers == []
        assert any("已跳过" in item for item in warnings)
        assert cleanup.bridge_lease_ids == []
        # 开关开启但只有原生直连（HTTP 共享）时也不启动桥。
        monkeypatch.setattr(get_settings(), "mcp_sse_bridge", True)
        profile2, scope2, _ = await _make_world(
            f"{upstream.base_url}/mcp/json",
            profile_id="direct-profile",
            service_id="svc-http",
            slug="direct",
            transport="http",
            auth_mode="shared",
        )
        selection2 = _selection(
            scope2,
            service_id="svc-http",
            slug="direct",
            transport="http",
            auth_mode="shared",
        )
        ctx2 = AgentContext(
            agent_id=profile2.id,
            agent_name=profile2.name,
            workspace_dir=str(tmp_path / "ws2"),
            home_dir=str(tmp_path / "home2"),
        )
        (tmp_path / "ws2").mkdir()
        cleanup2 = mcp_secrets.CleanupRecord(execution_id=scope2.execution_id)
        async with SessionLocal() as session:
            await mcp_service.prepare_mcp_home(
                session, definition, profile2, None, ctx2,
                scope=scope2, selections=[selection2], cleanup=cleanup2,
            )
        assert [spec.slug for spec in ctx2.mcp_servers] == ["direct"]
        assert ctx2.mcp_servers[0].managed_bridge is False
        assert _fresh_bridge_manager.base_url is None
        assert _fresh_bridge_manager.active_lease_count == 0


async def test_bridge_listener_failure_skips_optional_with_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fresh_bridge_manager: BridgeManager
):
    monkeypatch.setattr(get_settings(), "mcp_sse_bridge", True)
    profile, scope, selection = await _make_world("https://sse.example.test/sse")

    async def boom() -> str:
        raise BridgeError("监听器不可用")

    monkeypatch.setattr(_fresh_bridge_manager, "ensure_started", boom)
    definition = _BridgeFakeAgent()
    ctx = AgentContext(
        agent_id=profile.id,
        agent_name=profile.name,
        workspace_dir=str(tmp_path / "ws"),
        home_dir=str(tmp_path / "home"),
    )
    (tmp_path / "ws").mkdir()
    cleanup = mcp_secrets.CleanupRecord(execution_id=scope.execution_id)
    async with SessionLocal() as session:
        warnings = await mcp_service.prepare_mcp_home(
            session, definition, profile, None, ctx,
            scope=scope, selections=[selection], cleanup=cleanup,
        )
    assert ctx.mcp_servers == []
    assert any("本机桥接不可用" in item for item in warnings)
    config = json.loads((tmp_path / "home" / "mcp.json").read_text(encoding="utf-8"))
    assert config == {"mcpServers": {}}
    assert _fresh_bridge_manager.active_lease_count == 0


async def test_bridge_ticket_written_to_config_file_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fresh_bridge_manager: BridgeManager
):
    class _LeakyBridgeAgent(_BridgeFakeAgent):
        def mcp_mount(self, ctx: AgentContext) -> McpMount:
            # 故意不使用 env_plan，直接写出含票据的普通配置。
            content, names = to_json_config_with_names(ctx.mcp_servers or [])
            return McpMount(
                home_name="bridge-home",
                files={"mcp.json": content},
                mounted_names=names,
            )

    script = _load_script()
    monkeypatch.setattr(get_settings(), "mcp_sse_bridge", True)
    with script.MockServers() as upstream:
        profile, scope, selection = await _make_world(
            f"{upstream.base_url}/sse", profile_id="leaky-profile", service_id="svc-leaky"
        )
        ws = tmp_path / "ws"
        ws.mkdir()
        ctx = AgentContext(
            agent_id=profile.id,
            agent_name=profile.name,
            workspace_dir=str(ws),
            home_dir=str(tmp_path / "home"),
        )
        cleanup = mcp_secrets.CleanupRecord(execution_id=scope.execution_id)
        async with SessionLocal() as session:
            with pytest.raises(mcp_service.McpError) as excinfo:
                await mcp_service.prepare_mcp_home(
                    session, _LeakyBridgeAgent(), profile, None, ctx,
                    scope=scope, selections=[selection], cleanup=cleanup,
                )
        assert excinfo.value.status_code == 409
        # 准备失败后由调用方清理记录回收租约，不能留下可用授权。
        await runtime_service._cleanup_managed_files(cleanup)
        assert _fresh_bridge_manager.active_lease_count == 0


async def test_bridge_same_round_keeps_direct_service_and_bridges_only_sse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fresh_bridge_manager: BridgeManager
):
    script = _load_script()
    monkeypatch.setattr(get_settings(), "mcp_sse_bridge", True)
    with script.MockServers() as upstream:
        profile, scope, bridge_selection = await _make_world(
            f"{upstream.base_url}/sse", profile_id="mixed-profile", service_id="svc-bridge"
        )
        async with SessionLocal() as session:
            session.add(
                McpServer(
                    id="svc-direct",
                    name="原生直连",
                    slug="direct-stdio",
                    source_kind="manual",
                    transport="stdio",
                    command="npx",
                    args=["-y", "direct"],
                    env_encrypted={},
                    headers_encrypted={},
                    enabled=True,
                    available=True,
                    owner_id=None,
                    auth_mode="shared",
                )
            )
            await session.flush()
            session.add(
                AgentMcpServer(
                    agent_profile_id=profile.id,
                    mcp_server_id="svc-direct",
                    position=1,
                )
            )
            await session.commit()
        direct_selection = _selection(
            scope,
            service_id="svc-direct",
            slug="direct-stdio",
            transport="stdio",
            auth_mode="shared",
        )
        definition = _BridgeFakeAgent()
        ctx = AgentContext(
            agent_id=profile.id,
            agent_name=profile.name,
            workspace_dir=str(tmp_path / "ws"),
            home_dir=str(tmp_path / "home"),
        )
        (tmp_path / "ws").mkdir()
        cleanup = mcp_secrets.CleanupRecord(execution_id=scope.execution_id)
        async with SessionLocal() as session:
            await mcp_service.prepare_mcp_home(
                session, definition, profile, None, ctx,
                scope=scope, selections=[direct_selection, bridge_selection],
                cleanup=cleanup,
            )
        by_slug = {spec.slug: spec for spec in ctx.mcp_servers}
        assert set(by_slug) == {"direct-stdio", "search"}
        assert by_slug["direct-stdio"].managed_bridge is False
        assert by_slug["direct-stdio"].transport == "stdio"
        assert by_slug["search"].managed_bridge is True
        assert by_slug["search"].transport == "http"
        assert len(cleanup.bridge_lease_ids) == 1
        config_text = (tmp_path / "home" / "mcp.json").read_text(encoding="utf-8")
        assert "direct-stdio" in config_text
        assert "${CODA_MCP_BRIDGE_0}" in config_text
        assert "search" in config_text
        await runtime_service._cleanup_managed_files(cleanup)
        assert _fresh_bridge_manager.active_lease_count == 0


async def test_same_round_identity_two_bridges_and_plain_service_order_swapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fresh_bridge_manager: BridgeManager
):
    script = _load_script()
    monkeypatch.setattr(get_settings(), "mcp_sse_bridge", True)
    with script.MockServers() as upstream:
        async with SessionLocal() as session:
            session.add(
                AgentProfile(
                    id="mixed4-profile",
                    name="混合四服务智能体",
                    type_id="bridge-fake",
                    owner_id=None,
                    mcp_revision=0,
                    memory_provider="basic_memory",
                )
            )
            session.add_all(
                [
                    McpServer(
                        id="svc-id", name="身份 HTTP", slug="id-http",
                        source_kind="manual", transport="http",
                        url="https://id.example.test/mcp",
                        auth_mode="identity",
                        auth_schema={"kind": "http_bearer"},
                        binding_policy="reusable", endpoint_revision=1,
                        env_encrypted={}, headers_encrypted={},
                        enabled=True, available=True, owner_id=None,
                    ),
                    McpServer(
                        id="svc-b1", name="桥一", slug="bridge-1",
                        source_kind="manual", transport="sse",
                        url=f"{upstream.base_url}/sse",
                        auth_mode="none", env_encrypted={}, headers_encrypted={},
                        enabled=True, available=True, owner_id=None,
                    ),
                    McpServer(
                        id="svc-b2", name="桥二", slug="bridge-2",
                        source_kind="manual", transport="sse",
                        url=f"{upstream.base_url}/sse",
                        auth_mode="none", env_encrypted={}, headers_encrypted={},
                        enabled=True, available=True, owner_id=None,
                    ),
                    McpServer(
                        id="svc-plain", name="普通 stdio", slug="plain-stdio",
                        source_kind="manual", transport="stdio",
                        command="npx", args=["-y", "plain"],
                        auth_mode="shared", env_encrypted={}, headers_encrypted={},
                        enabled=True, available=True, owner_id=None,
                    ),
                ]
            )
            await session.commit()
        token_identity = "identity-token-for-mixed-order"
        async with SessionLocal() as session:
            identity = await identities.create_identity(
                session,
                owner_id=None,
                server_id="svc-id",
                expected_endpoint_revision=1,
                name="混合身份",
                label="首枚",
                token=token_identity,
                verifier=identity_verifier("PA", instance="https://id.example.test"),
            )
            await session.commit()
            identity_id = identity.id
        async with SessionLocal() as session:
            credential = (
                await session.execute(
                    select(McpIdentityCredential).where(
                        McpIdentityCredential.identity_id == identity_id,
                        McpIdentityCredential.status == "active",
                    )
                )
            ).scalars().first()
            assert credential is not None
            credential_id = credential.id
            for position, (server_id, link_identity) in enumerate(
                [
                    ("svc-id", identity_id),
                    ("svc-b1", None),
                    ("svc-b2", None),
                    ("svc-plain", None),
                ]
            ):
                session.add(
                    AgentMcpServer(
                        agent_profile_id="mixed4-profile",
                        mcp_server_id=server_id,
                        position=position,
                        identity_id=link_identity,
                        exclusive=False,
                    )
                )
            await session.commit()
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, "mixed4-profile")
        assert profile is not None
        scope = mcp_execution.build_scope(
            owner_id=None,
            profile_id="mixed4-profile",
            scenario=mcp_execution.McpScenario.CHAT,
        )
        identity_selection = mcp_execution.McpSelection(
            scope=scope,
            service_id="svc-id",
            slug="id-http",
            name="身份 HTTP",
            source_kind="manual",
            transport="http",
            auth_mode="identity",
            required=True,
            capabilities=("tools",),
            identity_id=identity_id,
            credential_id=credential_id,
            profile_revision=0,
            identity_version=1,
            endpoint_revision=1,
        )
        plain_selection = _selection(
            scope, service_id="svc-plain", slug="plain-stdio",
            transport="stdio", auth_mode="shared",
        )
        bridge1 = _selection(scope, service_id="svc-b1", slug="bridge-1")
        bridge2 = _selection(scope, service_id="svc-b2", slug="bridge-2")
        definition = _BridgeFakeAgent()
        for index, order in enumerate(
            (
                [plain_selection, identity_selection, bridge1, bridge2],
                [bridge2, bridge1, identity_selection, plain_selection],
            )
        ):
            ws = tmp_path / f"ws-{index}"
            ws.mkdir()
            ctx = AgentContext(
                agent_id="mixed4-profile",
                agent_name="混合四服务智能体",
                workspace_dir=str(ws),
                home_dir=str(tmp_path / f"home-{index}"),
            )
            cleanup = mcp_secrets.CleanupRecord(execution_id=scope.execution_id)
            async with SessionLocal() as session:
                await mcp_service.prepare_mcp_home(
                    session, definition, profile, None, ctx,
                    scope=scope, selections=order, cleanup=cleanup,
                )
            by_slug = {spec.slug: spec for spec in ctx.mcp_servers}
            assert set(by_slug) == {"plain-stdio", "id-http", "bridge-1", "bridge-2"}
            assert by_slug["plain-stdio"].managed_bridge is False
            assert by_slug["id-http"].required is True
            assert by_slug["id-http"].headers["Authorization"] == f"Bearer {token_identity}"
            assert by_slug["bridge-1"].managed_bridge is True
            assert by_slug["bridge-2"].managed_bridge is True
            assert len(cleanup.bridge_lease_ids) == 2
            config_text = (tmp_path / f"home-{index}" / "mcp.json").read_text(encoding="utf-8")
            assert token_identity not in config_text
            for spec in (by_slug["bridge-1"], by_slug["bridge-2"]):
                ticket = spec.headers["Authorization"].split(" ", 1)[1]
                assert ticket not in config_text
            assert "${CODA_MCP_BRIDGE_0}" in config_text
            assert "${CODA_MCP_BRIDGE_1}" in config_text
            invocation = definition.build_invocation(ctx)
            assert invocation.env["CODA_MCP_BRIDGE_0"] != invocation.env["CODA_MCP_BRIDGE_1"]
            assert token_identity in invocation.env.values()
            assert invocation.env["CODA_MCP_BRIDGE_0"] not in config_text
            await runtime_service._cleanup_managed_files(cleanup)
            assert _fresh_bridge_manager.active_lease_count == 0


async def test_two_leases_are_isolated_and_release_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _fresh_bridge_manager: BridgeManager
):
    script = _load_script()
    monkeypatch.setattr(get_settings(), "mcp_sse_bridge", True)
    with script.MockServers() as upstream:
        profile_a, scope_a, selection_a = await _make_world(
            f"{upstream.base_url}/sse", profile_id="bridge-a", service_id="svc-a", slug="search-a"
        )
        profile_b, scope_b, selection_b = await _make_world(
            f"{upstream.base_url}/sse", profile_id="bridge-b", service_id="svc-b", slug="search-b"
        )
        definition = _BridgeFakeAgent()
        prepared = []
        for profile, scope, selection, tag in (
            (profile_a, scope_a, selection_a, "a"),
            (profile_b, scope_b, selection_b, "b"),
        ):
            ws = tmp_path / f"ws-{tag}"
            ws.mkdir()
            ctx = AgentContext(
                agent_id=profile.id,
                agent_name=profile.name,
                workspace_dir=str(ws),
                home_dir=str(tmp_path / f"home-{tag}"),
            )
            cleanup = mcp_secrets.CleanupRecord(execution_id=scope.execution_id)
            async with SessionLocal() as session:
                await mcp_service.prepare_mcp_home(
                    session, definition, profile, None, ctx,
                    scope=scope, selections=[selection], cleanup=cleanup,
                )
            assert len(ctx.mcp_servers) == 1
            prepared.append((ctx.mcp_servers[0], cleanup, tag))
        assert _fresh_bridge_manager.active_lease_count == 2
        tickets = [
            spec.headers["Authorization"].split(" ", 1)[1] for spec, _, _ in prepared
        ]
        assert len(set(tickets)) == 2
        async with httpx.AsyncClient(trust_env=False) as client:
            sessions = []
            for spec, ticket in zip([item[0] for item in prepared], tickets):
                init = await client.post(
                    spec.url,
                    json={
                        "jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {},
                            "clientInfo": {"name": "test", "version": "1"},
                        },
                    },
                headers={
                    "Authorization": f"Bearer {ticket}",
                    "Content-Type": "application/json",
                },
                )
                assert init.status_code == 200
                sessions.append((spec, ticket, init.headers["mcp-session-id"]))
            # 每个服务一个独立会话；A 的会话 ID 不能配 B 的票据。
            spec_a, ticket_a, sid_a = sessions[0]
            spec_b, ticket_b, sid_b = sessions[1]
            cross = await client.post(
                spec_b.url,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                headers={
                    "Authorization": f"Bearer {ticket_b}",
                    "Content-Type": "application/json",
                    "Mcp-Session-Id": sid_a,
                },
            )
            assert cross.status_code == 404
            # 并发枚举互不影响。
            responses = await asyncio.gather(
                *[
                    client.post(
                        spec.url,
                        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                        headers={
                            "Authorization": f"Bearer {ticket}",
                            "Content-Type": "application/json",
                            "Mcp-Session-Id": sid,
                        },
                    )
                    for spec, ticket, sid in sessions
                ]
            )
            assert all(item.status_code == 200 for item in responses)
            # 回收 A 不影响 B。
            await runtime_service._cleanup_managed_files(prepared[0][1])
            assert _fresh_bridge_manager.active_lease_count == 1
            rejected_a = await client.post(
                spec_a.url,
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Authorization": f"Bearer {ticket_a}", "Content-Type": "application/json"},
            )
            assert rejected_a.status_code == 401
            ok_b = await client.post(
                spec_b.url,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                headers={
                    "Authorization": f"Bearer {ticket_b}",
                    "Content-Type": "application/json",
                    "Mcp-Session-Id": sid_b,
                },
            )
            assert ok_b.status_code == 200
            await runtime_service._cleanup_managed_files(prepared[1][1])
            assert _fresh_bridge_manager.active_lease_count == 0
        assert upstream.state.count_for("decoy") == 0
        # 关闭后监听器与端口一起回收。
        await _fresh_bridge_manager.shutdown()
        assert _fresh_bridge_manager.base_url is None


async def test_collab_release_record_also_releases_bridge_leases(
    monkeypatch: pytest.MonkeyPatch, _fresh_bridge_manager: BridgeManager
):
    from app.collab import execution as collab_execution

    script = _load_script()
    monkeypatch.setattr(get_settings(), "mcp_sse_bridge", True)
    with script.MockServers() as upstream:
        profile, scope, selection = await _make_world(
            f"{upstream.base_url}/sse", profile_id="collab-profile", service_id="svc-collab"
        )
        # 协作节点可显式覆盖未写回智能体绑定：这里不建 AgentMcpServer，走 collab scope。
        async with SessionLocal() as session:
            link = (
                await session.execute(
                    select(AgentMcpServer).where(
                        AgentMcpServer.agent_profile_id == profile.id
                    )
                )
            ).scalars().first()
            if link is not None:
                await session.delete(link)
                await session.commit()
        collab_scope = mcp_execution.build_scope(
            owner_id=None,
            profile_id=profile.id,
            scenario=mcp_execution.McpScenario.COLLAB_STEP,
            collab_run_id="run-1",
            collab_step_id="step-1",
        )
        selection = _selection(
            collab_scope, service_id="svc-collab", slug="search"
        )
        lease = await _fresh_bridge_manager.create_lease(
            upstream_spec=McpServerSpec(
                name="search", slug="search", transport="sse",
                url=f"{upstream.base_url}/sse",
            ),
            selection=selection,
            scope=collab_scope,
        )
        record = mcp_secrets.CleanupRecord(
            execution_id=collab_scope.execution_id,
            bridge_lease_ids=[lease.lease_id],
        )
        assert not record.is_empty()
        await collab_execution.release_prepared_record(record)
        assert record.bridge_lease_ids == []
        assert _fresh_bridge_manager.active_lease_count == 0
