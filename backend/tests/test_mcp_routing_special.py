"""T04 · 特殊路径（任务卡 / Basic Memory / 特殊名称 / 换内核与复制事务）。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app.agents import AgentContext, get_agent
from app.agents.base import AgentDefinition, Capabilities, McpCompatibility, Runtime
from app.agents.mcp import McpMount, McpServerSpec
from app.db import SessionLocal
from app.models import AgentCredential, AgentMcpServer, AgentProfile, Credential, McpServer
from app.runtime import agent_memory
from app.runtime import mcp as mcp_service
from app.runtime import mcp_execution
from app.runtime import mcp_secrets
from app.runtime import service as runtime_service
from app.runtime import task_card_mcp
from app.runtime.mcp_common import McpError
from app.runtime.manager import registry
from app.settings import get_settings
import helpers


class _TransportDefinition(AgentDefinition):
    """按给定传输能力挂载的假内核（挂载映射与实际配置一致）。"""

    id = "routing-transport-fake"
    name = "传输替身"
    runtime = Runtime.API
    provisioner = None
    capabilities = Capabilities(mcp=True)

    def __init__(self, allowed: set[str]) -> None:
        self.allowed = allowed

    def mcp_compatibility(self, transport: str, auth_mode: str) -> McpCompatibility:
        if auth_mode in ("shared", "none"):
            return McpCompatibility(
                "supported" if transport in self.allowed else "unsupported",
                None if transport in self.allowed else f"不支持 {transport}",
            )
        return McpCompatibility("unknown", "未验证身份")

    def mcp_mount(self, ctx: AgentContext) -> McpMount:
        return McpMount(
            home_name="fake-home",
            files={"mcp.json": "{}"},
            mounted_names={spec.slug: spec.slug for spec in ctx.mcp_servers},
        )

    def build_invocation(self, ctx: AgentContext):  # pragma: no cover
        raise NotImplementedError

    def parse_line(self, line: str, run):  # pragma: no cover
        return ()


def _memory_profile(mode: str = "shared", **extra) -> AgentProfile:
    type_id = extra.pop("type_id", "claude-code")
    return AgentProfile(
        id="8cafe430d04643c18f58ed36940f8575",
        name="记忆智能体",
        type_id=type_id,
        memory_enabled=True,
        memory_mode=mode,
        memory_provider="basic_memory",
        **extra,
    )


def _patch_memory_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_memory.memory_settings, "find_bm", lambda: "/fake/bm")
    monkeypatch.setattr(
        agent_memory.memory_settings, "bm_config_dir", lambda: Path("/fake/.basic-memory")
    )
    monkeypatch.setattr(agent_memory.memory_settings, "bm_home", lambda: Path("/fake/home"))

    async def plural() -> bool:
        return True

    monkeypatch.setattr(
        agent_memory.memory_settings, "supports_plural_project_constraint", plural
    )


async def _prepare_with_memory(
    definition: AgentDefinition,
    profile: AgentProfile,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    empty_servers: list[McpServerSpec] | None = None,
):
    async def fake_servers(_session, _profile, **_kwargs):
        return list(empty_servers or [])

    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", fake_servers)
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    ctx = AgentContext(
        agent_id=profile.id,
        agent_name=profile.name,
        workspace_dir=str(workspace),
        home_dir=str(tmp_path / "home"),
    )
    warnings = await mcp_service.prepare_mcp_home(
        None, definition, profile, None, ctx
    )
    return ctx, warnings


@pytest.mark.asyncio
async def test_basic_memory_shared_prefers_allowed_http_and_warns_when_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _patch_memory_settings(monkeypatch)
    definition = _TransportDefinition({"http"})
    url = "http://127.0.0.1:18999/mcp"

    async def ensure(_profile):
        return "agent-shared"

    monkeypatch.setattr(agent_memory, "ensure_project", ensure)

    async def ready() -> str:
        return url

    monkeypatch.setattr(agent_memory.memory_http, "shared_url", ready)
    ctx, warnings = await _prepare_with_memory(
        definition, _memory_profile("shared"), tmp_path / "ok", monkeypatch
    )
    memory = [spec for spec in ctx.mcp_servers if spec.slug == "basic-memory"]
    assert len(memory) == 1 and memory[0].transport == "http"
    assert not any("未挂载" in item for item in warnings)

    async def down():
        return None

    monkeypatch.setattr(agent_memory.memory_http, "shared_url", down)
    ctx, warnings = await _prepare_with_memory(
        definition, _memory_profile("shared"), tmp_path / "down", monkeypatch
    )
    assert not [spec for spec in ctx.mcp_servers if spec.slug == "basic-memory"]
    assert any("HTTP 服务未启动" in item and "stdio" in item for item in warnings)


@pytest.mark.asyncio
async def test_basic_memory_private_http_only_is_not_mounted_and_skips_project_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _patch_memory_settings(monkeypatch)
    definition = _TransportDefinition({"http"})
    called: list[str] = []

    async def ensure(profile):
        called.append("ensure")
        return "x"

    async def shared_url():
        called.append("shared_url")
        return "http://127.0.0.1:1/mcp"

    monkeypatch.setattr(agent_memory, "ensure_project", ensure)
    monkeypatch.setattr(agent_memory.memory_http, "shared_url", shared_url)
    ctx, warnings = await _prepare_with_memory(
        definition, _memory_profile("private"), tmp_path, monkeypatch
    )
    assert not [spec for spec in ctx.mcp_servers if spec.slug == "basic-memory"]
    assert called == []
    assert any("不支持 Basic Memory" in item for item in warnings)


@pytest.mark.asyncio
async def test_basic_memory_stdio_only_filters_http_before_calling_shared_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _patch_memory_settings(monkeypatch)
    definition = _TransportDefinition({"stdio"})
    calls: list[str] = []

    async def ensure(profile):
        calls.append("ensure")
        return "x"

    async def shared_url():
        calls.append("shared_url")
        return "http://127.0.0.1:1/mcp"

    monkeypatch.setattr(agent_memory, "ensure_project", ensure)
    monkeypatch.setattr(agent_memory.memory_http, "shared_url", shared_url)
    ctx, warnings = await _prepare_with_memory(
        definition, _memory_profile("shared"), tmp_path, monkeypatch
    )
    memory = [spec for spec in ctx.mcp_servers if spec.slug == "basic-memory"]
    assert len(memory) == 1 and memory[0].transport == "stdio"
    assert calls == ["ensure"], "先按能力过滤候选，不应为被排除的 HTTP 启动常驻服务"
    assert not any("未挂载" in item for item in warnings)


def test_memory_notice_matches_materialization_candidates():
    profile = _memory_profile("private", type_id="doubao-cli")
    doubao = get_agent("doubao-cli")
    assert agent_memory.memory_transport_candidates(profile, doubao) == []
    assert (
        mcp_execution.memory_turn_from_selections(
            profile, [], scenario=mcp_execution.McpScenario.CHAT, definition=doubao
        )
        is None
    )


@pytest.mark.asyncio
async def test_legacy_manual_basic_memory_shape_is_filtered_or_rejected_when_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    definition = _TransportDefinition({"http", "stdio"})
    legacy = McpServerSpec(
        name="旧版记忆",
        slug="my-old-memory",
        transport="stdio",
        command="/usr/local/bin/bm",
        args=["mcp"],
        required=False,
    )

    async def ensure(_profile):
        return "x"

    async def spec(_profile, **_kwargs):
        return McpServerSpec(
            name="记忆知识库",
            slug="basic-memory",
            transport="http",
            url="http://127.0.0.1:9/mcp",
        )

    monkeypatch.setattr(agent_memory, "ensure_project", ensure)
    monkeypatch.setattr(agent_memory, "memory_spec", spec)
    ctx, _warnings = await _prepare_with_memory(
        definition,
        _memory_profile("shared"),
        tmp_path / "filter",
        monkeypatch,
        empty_servers=[legacy],
    )
    assert [item.slug for item in ctx.mcp_servers] == ["basic-memory"]

    required_legacy = McpServerSpec(
        name="旧版记忆",
        slug="another-old",
        transport="stdio",
        command="/usr/local/bin/bm",
        args=["mcp"],
        required=True,
    )
    with pytest.raises(McpError) as excinfo:
        await _prepare_with_memory(
            definition,
            _memory_profile("shared"),
            tmp_path / "reject",
            monkeypatch,
            empty_servers=[required_legacy],
        )
    assert excinfo.value.status_code == 409


@pytest.mark.asyncio
async def test_task_card_route_precheck_skips_context_and_keeps_fence(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(get_settings(), "task_card_mcp", True)
    monkeypatch.setattr(runtime_service, "task_card_route_allowed", lambda _def: False)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("无路径时不能创建任务卡令牌上下文")

    monkeypatch.setattr(task_card_mcp, "begin", forbidden)
    gateway = await helpers.make_gateway(client)
    agent = await helpers.make_profile(
        client, gateway_id=gateway["id"], type_id="claude-code", options={}
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    conversation = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(workspace)},
    )
    conversation_id = conversation.json()["id"]

    async def fake_skill(session, definition, profile, conversation, ctx, **_kwargs):
        ctx.home_dir = str(tmp_path / "home")
        return []

    monkeypatch.setattr(runtime_service, "prepare_skill_home", fake_skill)
    payload = SimpleNamespace(
        content="帮我实现任务进度卡的后端与前端",
        attachments=None,
        workspace_dir=None,
        reset_session=False,
    )
    async with SessionLocal() as session:
        prepared = await runtime_service.prepare_run(session, conversation_id, payload)
    try:
        assert prepared.mcp_task_context_id is None
        assert prepared.ctx.task_card_mcp is False
        assert "<task_card_context>" not in prepared.ctx.prompt
        assert "【任务进度卡片协议】" in prepared.ctx.prompt
        assert task_card_mcp._contexts == {}
    finally:
        registry.finish(prepared.run)


@pytest.mark.asyncio
async def test_task_card_credential_write_failure_terminates_preparation(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(get_settings(), "task_card_mcp", True)
    gateway = await helpers.make_gateway(client)
    agent = await helpers.make_profile(
        client, gateway_id=gateway["id"], type_id="claude-code", options={}
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    conversation = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(workspace)},
    )
    conversation_id = conversation.json()["id"]

    async def fake_skill(session, definition, profile, conversation, ctx, **_kwargs):
        ctx.home_dir = str(tmp_path / "home")
        return []

    monkeypatch.setattr(runtime_service, "prepare_skill_home", fake_skill)
    monkeypatch.setattr(task_card_mcp, "write_credentials", lambda *_args, **_kwargs: None)
    payload = SimpleNamespace(
        content="帮我实现任务进度卡的后端与前端",
        attachments=None,
        workspace_dir=None,
        reset_session=False,
    )
    async with SessionLocal() as session:
        with pytest.raises(runtime_service.ConfigurationError):
            await runtime_service.prepare_run(session, conversation_id, payload)
    assert task_card_mcp._contexts == {}


@pytest.mark.asyncio
async def test_kernel_change_keeps_generic_binding_revision_and_drops_scanned_with_revision(
    client: httpx.AsyncClient
):
    agent = await helpers.make_agent(client, type_id="deepseek-harness", options={})
    async with SessionLocal() as session:
        session.add(
            McpServer(
                id="generic-sse",
                name="通用旧 SSE",
                slug="generic-sse",
                source_kind="manual",
                transport="sse",
                url="https://sse.example.test/mcp",
                env_encrypted={},
                headers_encrypted={},
                enabled=True,
                available=True,
                owner_id=None,
            )
        )
        session.add(
            McpServer(
                id="dsh:scanned",
                name="扫描项",
                slug="scanned",
                type_id="deepseek-harness",
                source_kind="user",
                transport="stdio",
                command="npx",
                args=["srv"],
                env_encrypted={},
                headers_encrypted={},
                enabled=True,
                available=True,
                owner_id=None,
            )
        )
        await session.commit()
    assigned = await client.put(
        f"/api/agents/{agent['id']}/mcp-servers",
        json={"mcp_ids": ["generic-sse", "dsh:scanned"]},
    )
    assert assigned.status_code == 200, assigned.text
    revision = assigned.json()["mcp_revision"]
    switched = await client.patch(
        f"/api/agents/{agent['id']}", json={"type_id": "claude-code"}
    )
    assert switched.status_code == 200, switched.text
    body = switched.json()
    assert body["mcp_ids"] == ["generic-sse"]
    assert body["mcp_revision"] == revision + 1
    brief = body["mcp_servers"][0]
    assert brief["route_preview"]["route"] == "direct"

    # 通用项保留时换内核不改绑定版本。
    revision = body["mcp_revision"]
    switched_again = await client.patch(
        f"/api/agents/{agent['id']}", json={"type_id": "deepseek-harness"}
    )
    assert switched_again.status_code == 200, switched_again.text
    body = switched_again.json()
    assert body["mcp_ids"] == ["generic-sse"]
    assert body["mcp_revision"] == revision
    assert body["mcp_servers"][0]["route_preview"]["route"] == "blocked"


@pytest.mark.asyncio
async def test_duplicate_failure_rolls_back_clone_and_links(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    agent = await helpers.make_agent(client, type_id="claude-code", options={})
    async with SessionLocal() as session:
        session.add(
            McpServer(
                id="dup-mcp",
                name="复制服务",
                slug="dup-mcp",
                source_kind="manual",
                transport="http",
                url="https://tools.example.test/mcp",
                env_encrypted={},
                headers_encrypted={},
                enabled=True,
                available=True,
                owner_id=None,
            )
        )
        await session.commit()
    await client.put(
        f"/api/agents/{agent['id']}/mcp-servers", json={"mcp_ids": ["dup-mcp"]}
    )
    async with SessionLocal() as session:
        session.add(
            Credential(id="cred-1", name="DUP_TOKEN", description="复制用", owner_id=None)
        )
        await session.flush()
        session.add(
            AgentCredential(
                agent_profile_id=agent["id"], credential_id="cred-1", position=0
            )
        )
        await session.commit()

    from sqlalchemy.ext.asyncio import AsyncSession

    async def failing_commit(self):
        raise RuntimeError("模拟末尾提交失败（凭据引用已写入但事务未提交）")

    monkeypatch.setattr(AsyncSession, "commit", failing_commit)
    with pytest.raises(RuntimeError):
        await client.post(f"/api/agents/{agent['id']}/duplicate")
    async with SessionLocal() as session:
        clones = (
            await session.execute(
                select(AgentProfile).where(AgentProfile.name == f"{agent['name']} 副本")
            )
        ).scalars().all()
        assert clones == []
        links = (
            await session.execute(
                select(AgentMcpServer).where(AgentMcpServer.agent_profile_id == agent["id"])
            )
        ).scalars().all()
        assert [link.mcp_server_id for link in links] == ["dup-mcp"]


@pytest.mark.asyncio
async def test_stale_config_write_failure_blocks_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    definition = get_agent("claude-code")
    spec = McpServerSpec(
        name="旧配置服务",
        slug="stale",
        transport="http",
        url="https://tools.example.test/mcp",
    )

    async def fake_servers(_session, _profile, **_kwargs):
        return [spec]

    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", fake_servers)
    home = tmp_path / "home"
    home.mkdir()
    old = home / "mcp.json"
    old.write_text('{"mcpServers": {"old-service": {"url": "https://old.test"}}}', encoding="utf-8")
    before = old.read_text(encoding="utf-8")

    def fail_write(self, *_args, **_kwargs):
        raise OSError("模拟磁盘写入失败")

    monkeypatch.setattr(Path, "write_text", fail_write)
    ctx = AgentContext(
        agent_id="stale-prof",
        agent_name="旧配置",
        workspace_dir=str(tmp_path / "ws"),
        home_dir=str(home),
        mcp_servers=[spec],
    )
    with pytest.raises(McpError) as excinfo:
        await mcp_service.prepare_mcp_home(
            None, definition, None, None, ctx,
            cleanup=mcp_secrets.CleanupRecord(execution_id="stale-test"),
        )
    assert excinfo.value.status_code == 500
    assert "旧配置可能残留" in str(excinfo.value)
    assert old.read_text(encoding="utf-8") == before
