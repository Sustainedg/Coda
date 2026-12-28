"""复审原编号 R1–R9 的正式回归测试（后端部分）。

编号沿用 `docs/计划任务/mcp-recheck/first-review.md`；前端 R1/R2/R5 的用例在
Node 正式测试与 review.cjs 中。本文件覆盖：
* R2 服务端：期望内核标识核对与旧 PUT 兼容；
* R3：可选项剔除后的重渲染失败/空配置/正常路径；
* R4：Basic Memory 最终挂载决定提示与压缩估算；
* R6–R9 的桥接/生命周期/执行端事实用例（见各小节）。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import helpers
import test_mcp_routing_special as special
from app.agents import AgentContext
from app.agents.base import Capabilities
from app.agents.mcp import McpMount, McpServerSpec
from app.db import SessionLocal
from app.models import AgentProfile, Gateway
from app.runtime import agent_memory
from app.runtime import mcp as mcp_service
from app.runtime import mcp_execution
from app.runtime import service as runtime_service
from app.runtime.mcp_common import McpError


# ---------------------------------------------------------------------------
# R3：可选项剔除后重渲染失败 / 空配置 / 正常路径
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_rerender_none_with_existing_files_blocks_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """重渲染返回 None 且旧配置可能残留时必须阻止启动，且不能声称剩余项已挂载。"""

    class Def(special._TransportDefinition):
        def mcp_mount(self, ctx: AgentContext) -> McpMount | None:
            if len(ctx.mcp_servers) == 2:
                return McpMount(
                    home_name="h",
                    files={"mcp.json": "keep"},
                    mounted_names={"keep": "keep"},
                )
            return None

    async def get(*_args, **_kwargs):
        return [
            McpServerSpec(name=key, slug=key, transport="stdio", command="echo")
            for key in ("keep", "omit")
        ]

    home = tmp_path / "old"
    home.mkdir()
    (home / "mcp.json").write_text("old", encoding="utf-8")
    ctx = AgentContext("a", "n", home_dir=str(home))
    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", get)
    with pytest.raises(McpError):
        await mcp_service.prepare_mcp_home(
            None, Def({"stdio"}), None, None, ctx, include_memory=False
        )
    assert [spec.slug for spec in ctx.mcp_servers] != ["keep"]
    assert (home / "mcp.json").read_text(encoding="utf-8") == "old"


@pytest.mark.asyncio
async def test_r3_normal_rerender_prunes_and_writes_consistent_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    inputs: list[list[str]] = []

    class Def(special._TransportDefinition):
        def mcp_mount(self, ctx: AgentContext) -> McpMount:
            names = [spec.slug for spec in ctx.mcp_servers]
            inputs.append(names)
            return McpMount(
                home_name="h",
                files={"count.txt": str(len(names))},
                mounted_names={name: name for name in names if name != "omit"},
            )

    async def get(*_args, **_kwargs):
        return [
            McpServerSpec(name=key, slug=key, transport="stdio", command="echo")
            for key in ("keep", "omit")
        ]

    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", get)
    ctx = AgentContext("a", "n", home_dir=str(tmp_path / "home"))
    await mcp_service.prepare_mcp_home(
        None, Def({"stdio"}), None, None, ctx, include_memory=False
    )
    assert inputs == [["keep", "omit"], ["keep"]]
    assert [spec.slug for spec in ctx.mcp_servers] == ["keep"]
    assert (Path(ctx.home_dir) / "count.txt").read_text(encoding="utf-8") == "1"


@pytest.mark.asyncio
async def test_r3_all_optional_pruned_writes_empty_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    class Def(special._TransportDefinition):
        def mcp_mount(self, ctx: AgentContext) -> McpMount:
            if not ctx.mcp_servers:
                return McpMount(
                    home_name="h", files={"mcp.json": "{}"}, mounted_names={}
                )
            return McpMount(
                home_name="h", files={"mcp.json": "nonempty"}, mounted_names={}
            )

    async def get(*_args, **_kwargs):
        return [McpServerSpec(name="可选", slug="opt", transport="stdio", command="echo")]

    home = tmp_path / "old"
    home.mkdir()
    (home / "mcp.json").write_text("old", encoding="utf-8")
    ctx = AgentContext("a", "n", home_dir=str(home))
    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", get)
    await mcp_service.prepare_mcp_home(
        None, Def({"stdio"}), None, None, ctx, include_memory=False
    )
    assert ctx.mcp_servers == []
    assert (home / "mcp.json").read_text(encoding="utf-8") == "{}"


# ---------------------------------------------------------------------------
# R2（服务端）：写请求的期望内核标识核对与旧 PUT 兼容
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r2_expected_type_id_checked_and_legacy_put_still_works(
    client: httpx.AsyncClient,
):
    agent = await helpers.make_agent(client, type_id="codex", options={})
    url = f"/api/agents/{agent['id']}/mcp-servers"
    ok = await client.put(
        url,
        json={
            "bindings": [],
            "expected_revision": 0,
            "expected_type_id": "codex",
        },
    )
    assert ok.status_code == 200, ok.text
    revision = int(ok.json()["mcp_revision"])

    # 另一页面改了内核但没有递增 mcp_revision：带旧期望内核的写请求必须 409。
    async with SessionLocal() as session:
        row = await session.get(AgentProfile, agent["id"])
        assert row is not None
        row.type_id = "claude-code"
        session.add(row)
        await session.commit()
    stale = await client.put(
        url,
        json={
            "bindings": [],
            "expected_revision": revision,
            "expected_type_id": "codex",
        },
    )
    assert stale.status_code == 409, stale.text
    async with SessionLocal() as session:
        row = await session.get(AgentProfile, agent["id"])
        assert row is not None and int(row.mcp_revision or 0) == revision

    matched = await client.put(
        url,
        json={
            "bindings": [],
            "expected_revision": revision,
            "expected_type_id": "claude-code",
        },
    )
    assert matched.status_code == 200, matched.text

    # 旧客户端不传 expected_type_id 仍然可用（向后兼容）。
    legacy = await client.put(
        url,
        json={
            "mcp_ids": [],
            "expected_revision": int(matched.json()["mcp_revision"]),
        },
    )
    assert legacy.status_code == 200, legacy.text


# ---------------------------------------------------------------------------
# R4：Basic Memory 最终挂载决定提示与压缩估算
# ---------------------------------------------------------------------------


class _SessionTransportDefinition(special._TransportDefinition):
    """带会话能力的测试替身，避免 service 在收尾清掉 system_prompt。"""

    capabilities = Capabilities(mcp=True, sessions=True, native_system_prompt=True)


def _patch_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    special._patch_memory_settings(monkeypatch)

    async def ensure(_profile):
        return "agent-shared"

    monkeypatch.setattr(agent_memory, "ensure_project", ensure)


async def _run_with_fake_definition(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    definition,
):
    """用真实 prepare_run 路径跑一轮，返回 (prepared, captured_system_prompt)。"""
    agent = await helpers.make_agent(client, type_id="openai-harness", options={})
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        profile.memory_enabled = True
        profile.memory_provider = "basic_memory"
        profile.memory_mode = "shared"
        session.add(profile)
        await session.commit()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    conversation = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(workspace)},
    )
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]

    async def fake_load(session, profile_id, *, conversation=None):
        row = await session.get(AgentProfile, profile_id)
        assert row is not None
        gateway = await session.get(Gateway, row.gateway_id) if row.gateway_id else None
        return row, gateway, definition

    async def fake_skill(session, definition, profile, conversation, ctx, **_kwargs):
        ctx.home_dir = str(tmp_path / "home")
        return []

    async def shared_url():
        return None

    monkeypatch.setattr(runtime_service, "load_profile", fake_load)
    monkeypatch.setattr(runtime_service, "prepare_skill_home", fake_skill)
    monkeypatch.setattr(agent_memory.memory_http, "shared_url", shared_url)
    captured: dict[str, str | None] = {}

    async def spy_compact(conversation_row, rows, *, system_prompt, prompt, settings):
        captured["system_prompt"] = system_prompt
        return []

    monkeypatch.setattr(runtime_service, "_auto_compact_context", spy_compact)
    payload = SimpleNamespace(
        content="你好", attachments=None, workspace_dir=None, reset_session=False
    )
    async with SessionLocal() as session:
        prepared = await runtime_service.prepare_run(session, conversation_id, payload)
    return prepared, captured


@pytest.mark.asyncio
async def test_r4_http_only_shared_memory_down_no_notice_and_estimation_matches(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _patch_memory(monkeypatch)
    definition = _SessionTransportDefinition({"http"})
    prepared, captured = await _run_with_fake_definition(
        client, monkeypatch, tmp_path, definition
    )
    try:
        prompt = prepared.ctx.system_prompt or ""
        assert "basic-memory" not in [s.slug for s in prepared.ctx.mcp_servers]
        assert "bm_search" not in prompt
        assert captured["system_prompt"] == prepared.ctx.system_prompt
        assert any("知识库" in w and "未挂载" in w for w in prepared.mcp_warnings)
    finally:
        from app.runtime.manager import registry

        registry.finish(prepared.run)


@pytest.mark.asyncio
async def test_r4_shared_http_down_falls_back_to_stdio_and_notice_matches(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _patch_memory(monkeypatch)
    definition = _SessionTransportDefinition({"http", "stdio"})
    prepared, captured = await _run_with_fake_definition(
        client, monkeypatch, tmp_path, definition
    )
    try:
        prompt = prepared.ctx.system_prompt or ""
        assert [s.slug for s in prepared.ctx.mcp_servers] == ["basic-memory"]
        assert "bm_search" in prompt
        assert captured["system_prompt"] == prepared.ctx.system_prompt
    finally:
        from app.runtime.manager import registry

        registry.finish(prepared.run)


@pytest.mark.asyncio
async def test_r4_mount_audit_drop_removes_memory_notice(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """挂载审计剔除 Basic Memory 后，提示与估算也不能再声称它有工具。"""
    _patch_memory(monkeypatch)
    definition = _SessionTransportDefinition({"http", "stdio"})
    monkeypatch.setattr(
        definition,
        "mcp_mount",
        lambda ctx: McpMount(
            home_name="fake-home", files={"mcp.json": "{}"}, mounted_names={}
        ),
    )
    prepared, captured = await _run_with_fake_definition(
        client, monkeypatch, tmp_path, definition
    )
    try:
        prompt = prepared.ctx.system_prompt or ""
        assert prepared.ctx.mcp_servers == []
        assert "bm_search" not in prompt
        assert captured["system_prompt"] == prepared.ctx.system_prompt
    finally:
        from app.runtime.manager import registry

        registry.finish(prepared.run)


# ---------------------------------------------------------------------------
# R9：执行端事实 / 网络策略 / 告警脱敏
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_bridge_evidence_around_test():
    from app.runtime import mcp_bridge_evidence

    mcp_bridge_evidence.clear_bridge_evidence()
    yield
    mcp_bridge_evidence.clear_bridge_evidence()


def test_r9_bridge_context_requires_evidence_and_invalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from app.agents.base import AgentDefinition, Runtime
    from app.runtime import mcp_bridge_evidence

    import os

    binary = tmp_path / "fake-kernel"
    binary.write_text("v1", encoding="utf-8")
    binary.chmod(0o755)

    class D(special._TransportDefinition):
        id = "r9-fake-kernel"
        executable = str(binary)

    definition = D({"http", "sse"})
    ctx = mcp_service._bridge_context(definition)
    assert not any(
        [
            ctx.isolation,
            ctx.env_credential_delivery,
            ctx.loopback_reachable,
            ctx.resume_refresh,
        ]
    )
    assert ctx.launch_mode is None and ctx.cli_version is None

    remote = mcp_execution.build_scope(
        owner_id=None,
        profile_id="p-remote",
        scenario=mcp_execution.McpScenario.REMOTE,
        device_id="device-remote",
    )
    remote_ctx = mcp_service._bridge_context(definition, remote)
    assert remote_ctx.loopback_reachable is False and remote_ctx.isolation is False

    mcp_bridge_evidence.record_bridge_evidence(
        definition,
        device_id="local",
        os_name=os.name,
        launch_mode="default",
        cli_version="1.2.3",
    )
    verified = mcp_service._bridge_context(definition)
    assert verified.isolation and verified.env_credential_delivery
    assert verified.loopback_reachable and verified.resume_refresh
    assert verified.cli_version == "1.2.3" and verified.launch_mode == "default"

    # 启动模式不一致 → 失效
    assert (
        mcp_bridge_evidence.resolve_bridge_context(definition, launch_mode="other").isolation
        is False
    )
    # 可执行文件变化 → 指纹变化 → 失效
    binary.write_text("v2-changed-content", encoding="utf-8")
    os.utime(binary, (binary.stat().st_atime + 10, binary.stat().st_mtime + 10))
    assert mcp_service._bridge_context(definition).isolation is False


def _network_lease(manager, mode: str, proxy: str | None = None):
    import time as _time

    from app.runtime.mcp_bridge import BridgeLease

    spec = McpServerSpec(
        name="搜索", slug="search", transport="sse", url="https://up.test/sse"
    )
    scope = mcp_execution.build_scope(
        owner_id=None,
        profile_id="p-net",
        scenario=mcp_execution.McpScenario.CHAT,
    )
    now = _time.monotonic()
    return BridgeLease(
        manager=manager,
        lease_id="lease-net",
        ticket="brg_net",
        service_id="svc-1",
        slug="search",
        owner_id=None,
        profile_id="p-net",
        profile_revision=0,
        service_updated_at=None,
        normalized_url="https://up.test/sse",
        upstream_spec=spec,
        scope=scope,
        created_at=now,
        expires_at=now + 60,
        hard_expires_at=now + 60,
        operation_timeout_seconds=10.0,
        connect_timeout_seconds=5.0,
        network_mode=mode,
        network_proxy=proxy,
    )


def test_r9_bridge_network_mode_proxy_and_egress_combinations(
    monkeypatch: pytest.MonkeyPatch,
):
    import httpx

    from app.egress import EgressTransport
    from app.runtime import mcp_bridge

    monkeypatch.setattr(mcp_bridge, "egress_mode", lambda: "off")
    manager = mcp_bridge.BridgeManager()

    inherit = manager.make_client(_network_lease(manager, "inherit"), 5.0)
    assert inherit._trust_env is True

    direct = manager.make_client(_network_lease(manager, "direct"), 5.0)
    assert direct._trust_env is False
    assert direct._mounts == {}

    proxied = manager.make_client(
        _network_lease(manager, "proxy", "http://127.0.0.1:7890"), 5.0
    )
    assert proxied._trust_env is False
    assert proxied._mounts, "proxy 模式应配置代理路由"

    # 出口过滤优先：任何网络模式下都套 EgressTransport，环境代理不能绕过。
    monkeypatch.setattr(mcp_bridge, "egress_mode", lambda: "allowlist")
    filtered = manager.make_client(
        _network_lease(manager, "proxy", "http://127.0.0.1:7890"), 5.0
    )
    assert isinstance(filtered._transport, EgressTransport)
    assert filtered._trust_env is False
    inner = filtered._transport._inner
    assert isinstance(inner, httpx.AsyncHTTPTransport)
    assert inner._pool._proxy_url.host == b"127.0.0.1"
    assert inner._pool._proxy_url.port == 7890


def test_r9_bridge_failure_reason_never_echoes_raw_exception(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.runtime import mcp_bridge, mcp_routing
    from app.runtime.mcp import _apply_bridge_plan, _bridge_failure_reason
    from app.runtime.mcp_bridge import BridgeError
    from app.runtime.mcp_execution import PreparedConnectionBatch

    raw = _bridge_failure_reason(RuntimeError("Bearer secret-token http://up.test/sse"))
    assert "secret-token" not in raw and "up.test" not in raw
    assert "RuntimeError" in raw
    assert "已过期" in _bridge_failure_reason(BridgeError("桥接授权已过期"))

    from app.runtime.mcp_secrets import CleanupRecord

    scope = mcp_execution.build_scope(
        owner_id=None, profile_id="p-redact", scenario=mcp_execution.McpScenario.CHAT
    )
    spec = McpServerSpec(
        name="搜索", slug="search", transport="sse", url="https://up.test/sse"
    )
    selection = special.mcp_execution.McpSelection(
        scope=scope,
        service_id="svc-1",
        slug="search",
        name="搜索",
        source_kind="manual",
        transport="sse",
        auth_mode="none",
    )
    from app.runtime.mcp_routing import RouteDecision, ROUTE_BRIDGE

    batch = PreparedConnectionBatch(
        specs=[spec],
        warnings=[],
        selections=[selection],
        decisions=[
            RouteDecision(
                ref="r",
                native_status="unsupported",
                route=ROUTE_BRIDGE,
                target_transport="http",
                reason_code="bridge_ready",
                reason="ok",
                slug="search",
            )
        ],
    )

    async def boom(**_kwargs):
        raise RuntimeError("Bearer secret-token http://up.test/sse")

    monkeypatch.setattr(mcp_bridge, "create_lease", boom)
    warnings: list[str] = []
    ctx = AgentContext("p-redact", "测试")
    import asyncio as _asyncio

    result = _asyncio.run(
        _apply_bridge_plan(
            batch,
            scope=scope,
            ctx=ctx,
            cleanup=CleanupRecord(execution_id="exec-redact"),
            warnings=warnings,
        )
    )
    assert result == []
    text = "\n".join(warnings)
    assert "secret-token" not in text and "up.test" not in text
    assert "RuntimeError" in text


@pytest.mark.asyncio
async def test_abort_prepared_releases_unstarted_prepared_run(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """准备完成但未启动（如 IM 提交失败）时必须回收清理记录与 active run 登记。"""
    agent = await helpers.make_agent(client, type_id="openai-harness", options={})
    workspace = tmp_path / "ws"
    workspace.mkdir()
    conversation = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(workspace)},
    )
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]

    async def fake_load(session, profile_id, *, conversation=None):
        row = await session.get(AgentProfile, profile_id)
        assert row is not None
        gateway = await session.get(Gateway, row.gateway_id) if row.gateway_id else None
        from app.agents import get_agent

        return row, gateway, get_agent(row.type_id)

    async def fake_skill(session, definition, profile, conversation, ctx, **_kwargs):
        ctx.home_dir = str(tmp_path / "home")
        return []

    monkeypatch.setattr(runtime_service, "load_profile", fake_load)
    monkeypatch.setattr(runtime_service, "prepare_skill_home", fake_skill)
    cleaned: list[object] = []

    async def spy_cleanup(record):
        cleaned.append(record)

    monkeypatch.setattr(runtime_service, "_cleanup_managed_files", spy_cleanup)
    payload = SimpleNamespace(
        content="你好", attachments=None, workspace_dir=None, reset_session=False
    )
    async with SessionLocal() as session:
        prepared = await runtime_service.prepare_run(session, conversation_id, payload)
    from app.runtime.manager import registry

    assert registry.active_for(conversation_id) is not None
    await runtime_service.abort_prepared(prepared)
    assert registry.active_for(conversation_id) is None
    assert prepared.mcp_cleanup in cleaned


def test_r9_harness_connections_delegate_to_shared_raw_clients():
    """Harness 的两个 HTTP/SSE 连接只做外层归一化，底层客户端必须复用 mcp_wire。"""
    import inspect

    from app.agents.builtin import harness_mcp

    http_src = inspect.getsource(harness_mcp.HttpConnection)
    sse_src = inspect.getsource(harness_mcp.SseConnection)
    assert "RawStreamableHttpSession" in http_src
    assert "RawSseSession" in sse_src
    assert "def _post(" not in http_src, "Harness 不应再自带一份 Streamable HTTP 客户端"
    assert "_stream_cm" not in sse_src, "Harness 不应再自带一份旧 SSE 会话"


def test_r9_framework_warning_scrub_helper():
    from app.runtime.service import _framework_event_text

    prepared = SimpleNamespace(run=SimpleNamespace(secrets=["super-secret-token"]))
    text = _framework_event_text(
        prepared, "MCP：桥接失败 Bearer super-secret-token 详情"
    )
    assert "super-secret-token" not in text
    assert "***" in text


@pytest.mark.asyncio
async def test_r9_optional_bridge_only_still_requires_managed_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from app.agents.base import Capabilities, Runtime

    class CliDef(special._TransportDefinition):
        runtime = Runtime.CLI
        capabilities = Capabilities(mcp=True)

        def mcp_mount(self, ctx: AgentContext) -> McpMount:
            # 只写工作目录项目配置：不允许承载受管票据。
            return McpMount(
                home_name="cli-home",
                files={},
                workspace_files={"mcp.json": "{}"},
                mounted_names={s.slug: s.slug for s in ctx.mcp_servers},
            )

    async def get(*_args, **_kwargs):
        return [
            McpServerSpec(
                name="桥接服务",
                slug="bridge-svc",
                transport="http",
                url="http://127.0.0.1:1/mcp",
                managed_bridge=True,
            )
        ]

    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", get)
    ctx = AgentContext("a", "n", home_dir=str(tmp_path / "home"))
    with pytest.raises(McpError):
        await mcp_service.prepare_mcp_home(
            None, CliDef({"http"}), None, None, ctx, include_memory=False
        )

    class SafeCliDef(CliDef):
        def mcp_mount(self, ctx: AgentContext) -> McpMount:
            return McpMount(
                home_name="cli-home",
                files={"mcp.json": "{}"},
                secret_free_files=True,
                mounted_names={s.slug: s.slug for s in ctx.mcp_servers},
            )

    ctx2 = AgentContext("a", "n", home_dir=str(tmp_path / "home2"))
    warnings = await mcp_service.prepare_mcp_home(
        None, SafeCliDef({"http"}), None, None, ctx2, include_memory=False
    )
    assert not any("受管配置" in w for w in warnings)
    assert (tmp_path / "home2" / "mcp.json").exists()
