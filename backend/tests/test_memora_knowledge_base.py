"""Memora 内置 MCP 与声明式 ``prompt_notice`` 的回归测试。

Basic Memory 捆绑功能已彻底移除，Memora 下沉为普通内置 MCP 服务：

* ``builtin_mcp.MEMORA.prompt_notice`` 声明提示文案；框架层只认「声明了
  ``prompt_notice`` 的内置服务」，零硬编码 ``memora`` / 具体 ``type_id``；
* 运行层只在**最终实际挂载**后注入提示（辅助运行、协作 ``node.mcp_ids`` 排除、
  挂载未生效都不注入）；
* 身份失效时普通运行 409 阻断；
* 估算点只读元数据、不可用时降级为近似；
* 克隆不继承身份绑定；换核遇身份不兼容要阻断；管理员跨用户换核 404；
* 换核丢弃不兼容 MCP 时 ``mcp_revision`` 递增；
* 旧库 ``NOT NULL`` 无 SQL 默认值的兼容列、旧 ``/api/system/memory/*`` 路由已下线。
"""
from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import builtin_mcp
from app.agents.mcp import McpServerSpec
from app.collab import execution as collab_execution
from app.collab.schemas import NodeSpec
from app.collab.tables import CollabRun
from app.db import SessionLocal, engine
from app.models import (
    AgentMcpServer,
    AgentProfile,
    McpIdentity,
    McpServer,
)
from app.runtime import mcp as mcp_service
from app.runtime import mcp_execution
from app.runtime import mcp_identities as identities
from app.runtime import service as runtime_service
from app.runtime.service import ConfigurationError, prepare_run
from app.schemas import SendMessage
from mcp_fixtures import (
    auth_client,
    auth_headers,
    create_harness_agent,
    identity_verifier,
    random_token,
    register_user,
)

MEMORA_HOST = "memora.example.test"
ORIGIN = f"https://{MEMORA_HOST}"
SERVICE_URL = f"{ORIGIN}/mcp/agent"

TOKEN_A = random_token("a")
TOKEN_B = random_token("b")


# --- 夹具与辅助 -----------------------------------------------------------------


async def _ready_memora(
    client: httpx.AsyncClient, username: str
) -> tuple[str, str, str]:
    """注册用户并配置好内置 Memora 地址，返回 ``(token, owner_id, mcp_id)``。"""
    user = await register_user(client, username)
    token = user["access_token"]
    owner_id = user["user"]["id"]
    response = await client.get("/api/mcp-servers", headers=auth_headers(token))
    assert response.status_code == 200, response.text
    row = next(
        item for item in response.json()["items"] if item.get("builtin_key") == "memora"
    )
    configured = await client.patch(
        f"/api/mcp-servers/{row['id']}",
        json={"url": SERVICE_URL, "enabled": True},
        headers=auth_headers(token),
    )
    assert configured.status_code == 200, configured.text
    return token, owner_id, row["id"]


async def _create_identity(
    owner_id: str,
    server_id: str,
    *,
    name: str = "研究助手",
    subject: str = "PA",
    token: str | None = None,
) -> str:
    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session,
            owner_id=owner_id,
            server_id=server_id,
            expected_endpoint_revision=1,
            name=name,
            label="首枚凭据",
            token=token or TOKEN_A,
            verifier=identity_verifier(subject, instance=ORIGIN),
        )
        await session.commit()
        return identity.id


async def _profile_row(profile_id: str) -> AgentProfile:
    async with SessionLocal() as session:
        row = await session.get(AgentProfile, profile_id)
        assert row is not None
        return row


async def _bindings(profile_id: str) -> list[mcp_service.Binding]:
    async with SessionLocal() as session:
        return await mcp_service.bindings_for_profile(session, profile_id)


async def _bind(
    client: httpx.AsyncClient,
    token: str,
    profile_id: str,
    mcp_id: str,
    identity_id: str,
    *,
    expected_revision: int | None = None,
) -> httpx.Response:
    if expected_revision is None:
        profile = await _profile_row(profile_id)
        expected_revision = int(profile.mcp_revision or 0)
    return await client.put(
        f"/api/agents/{profile_id}/mcp-servers",
        json={
            "bindings": [{"mcp_server_id": mcp_id, "identity_id": identity_id}],
            "expected_revision": expected_revision,
        },
        headers=auth_headers(token),
    )


async def _conversation(client: httpx.AsyncClient, token: str, agent_id: str) -> str:
    response = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent_id},
        headers=auth_headers(token),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _agent_with_memora(
    client: httpx.AsyncClient, username: str
) -> tuple[str, str, str, str, dict[str, Any]]:
    token, owner_id, mcp_id = await _ready_memora(client, username)
    identity_id = await _create_identity(owner_id, mcp_id)
    agent = await create_harness_agent(client, token, f"{username} 智能体")
    bound = await _bind(client, token, agent["id"], mcp_id, identity_id)
    assert bound.status_code == 200, bound.text
    return token, owner_id, mcp_id, identity_id, agent


async def _prepare_chat(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    conversation_id: str,
):
    captured: dict[str, str | None] = {}

    async def spy_auto_compact(conversation_row, rows, *, system_prompt, prompt, settings):
        captured["system_prompt"] = system_prompt
        return []

    monkeypatch.setattr(runtime_service, "_auto_compact_context", spy_auto_compact)
    async with SessionLocal() as session:
        prepared = await prepare_run(
            session, conversation_id, SendMessage(content="你好")
        )
    return prepared, captured


def _seed_run(tmp_path: Path, *, owner: str) -> CollabRun:
    return CollabRun(
        team_id="team-prompt-notice",
        goal="协作提示回归",
        workspace_dir=str(tmp_path / "ws"),
        owner_id=owner,
    )


# --- 声明式 prompt_notice 声明与纯函数 ---------------------------------------------


def test_builtin_memora_declares_prompt_notice_instead_of_memory_provider():
    """BuiltinServer 只有 prompt_notice，没有 knowledge base 专用字段。"""
    fields = {item.name for item in dataclasses.fields(builtin_mcp.BuiltinServer)}
    assert "prompt_notice" in fields
    assert "memory_provider" not in fields
    notice = builtin_mcp.MEMORA.prompt_notice
    assert notice is not None
    assert "【知识库】" in notice
    assert "list_projects" in notice
    # 普通内置项不声明提示文案。
    assert builtin_mcp.IMAGE_GEN.prompt_notice is None
    assert builtin_mcp.ADMIN.prompt_notice is None


def test_prompt_notice_helpers_are_generic_and_follow_mounted_slugs():
    """框架层只认「声明了 prompt_notice 的内置项」，不硬编码任何具体服务标识。"""
    scope = mcp_execution.build_scope(
        owner_id="u", profile_id="p", scenario=mcp_execution.McpScenario.CHAT
    )
    memora_item = mcp_execution.McpSelection(
        scope=scope,
        service_id="s1",
        slug="memora",
        name="Memora",
        source_kind="manual",
        transport="http",
        auth_mode="identity",
        builtin_key="memora",
    )
    plain_item = mcp_execution.McpSelection(
        scope=scope,
        service_id="s2",
        slug="plain",
        name="普通",
        source_kind="manual",
        transport="http",
        auth_mode="none",
    )
    notices = mcp_execution.prompt_notices_from_selections(
        [plain_item, memora_item], scenario=mcp_execution.McpScenario.CHAT
    )
    assert notices == (builtin_mcp.MEMORA.prompt_notice,)
    # 辅助运行不挂 MCP：绝不返回任何提示文案。
    assert (
        mcp_execution.prompt_notices_from_selections(
            [memora_item], scenario=mcp_execution.McpScenario.AUXILIARY
        )
        == ()
    )
    # 按最终实际挂载的 slug 筛选：没挂上就不注入。
    assert mcp_execution.mounted_prompt_notices([memora_item], []) == ()
    mounted = McpServerSpec(
        name="Memora", slug="memora", transport="http", url=SERVICE_URL
    )
    assert mcp_execution.mounted_prompt_notices([memora_item], [mounted]) == (
        builtin_mcp.MEMORA.prompt_notice,
    )


def test_fictitious_builtin_with_prompt_notice_needs_zero_framework_changes(monkeypatch):
    """虚构一个声明 prompt_notice 的内置服务：不特判任何 key 也能注入 / 不注入。"""
    preset = builtin_mcp.BuiltinServer(
        key="demo-custom",
        name="演示自定义",
        slug="demo-custom",
        description="虚构内置项",
        transport="http",
        auth_mode="none",
        prompt_notice="【演示提示】\n只认声明文案。",
    )
    monkeypatch.setitem(builtin_mcp._BY_KEY, preset.key, preset)
    scope = mcp_execution.build_scope(
        owner_id="u", profile_id="p", scenario=mcp_execution.McpScenario.CHAT
    )
    item = mcp_execution.McpSelection(
        scope=scope,
        service_id="s-demo",
        slug="demo-custom",
        name="演示自定义",
        source_kind="manual",
        transport="http",
        auth_mode="none",
        builtin_key="demo-custom",
    )
    assert mcp_execution.prompt_notices_from_selections([item]) == (
        "【演示提示】\n只认声明文案。",
    )
    mounted = McpServerSpec(
        name="演示自定义", slug="demo-custom", transport="http", url="http://127.0.0.1:9/mcp"
    )
    assert mcp_execution.mounted_prompt_notices([item], [mounted]) == (
        "【演示提示】\n只认声明文案。",
    )
    assert mcp_execution.mounted_prompt_notices([item], []) == ()


# --- 实际挂载注入与排除 ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_memora_prompt_notice_injected_after_real_mount(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    token, _owner_id, _mcp_id, _identity_id, agent = await _agent_with_memora(
        auth_client, "kb-run"
    )
    conversation_id = await _conversation(auth_client, token, agent["id"])
    prepared, captured = await _prepare_chat(auth_client, monkeypatch, conversation_id)
    try:
        prompt_text = prepared.ctx.system_prompt or ""
        assert [spec.slug for spec in prepared.ctx.mcp_servers] == ["memora"]
        assert prompt_text.count("【知识库】") == 1
        assert "list_projects" in prompt_text
        assert "bm_search" not in prompt_text
        assert captured["system_prompt"] == prompt_text
    finally:
        await runtime_service.abort_prepared(prepared)


@pytest.mark.asyncio
async def test_auxiliary_run_and_unmounted_selection_get_no_prompt(
    auth_client: httpx.AsyncClient,
):
    token, _owner_id, _mcp_id, _identity_id, agent = await _agent_with_memora(
        auth_client, "kb-aux"
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        scope = mcp_execution.build_scope(
            owner_id=profile.owner_id,
            profile_id=profile.id,
            scenario=mcp_execution.McpScenario.CHAT,
        )
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
    assert [item.slug for item in selections] == ["memora"]
    # 辅助运行不挂 MCP：不产生任何提示。
    assert (
        mcp_execution.prompt_notices_from_selections(
            selections, scenario=mcp_execution.McpScenario.AUXILIARY
        )
        == ()
    )
    # 候选存在但最终没挂载：不注入。
    assert mcp_execution.mounted_prompt_notices(selections, []) == ()
    # 辅助运行的 prepare_mcp_home 直接不挂任何 MCP。
    from app.agents import AgentContext, get_agent

    ctx = AgentContext(agent_id="aux", agent_name="辅助", auxiliary=True)
    warnings = await mcp_service.prepare_mcp_home(
        None, get_agent(profile.type_id), profile, None, ctx
    )
    assert warnings == []
    assert ctx.mcp_servers == []


@pytest.mark.asyncio
async def test_collab_node_mcp_ids_exclusion_and_injection(
    auth_client: httpx.AsyncClient, tmp_path: Path
):
    token, owner_id, _mcp_id, _identity_id, agent = await _agent_with_memora(
        auth_client, "kb-collab"
    )
    run = _seed_run(tmp_path, owner=owner_id)
    async with SessionLocal() as session:
        included = await collab_execution.prepare_step(
            session,
            run=run,
            node=NodeSpec(key="solo", agent_profile_id=agent["id"], mcp_ids=None),
            step_id="s-inc",
            prompt="干活",
        )
    try:
        assert [spec.slug for spec in included.ctx.mcp_servers] == ["memora"]
        assert "【知识库】" in (included.ctx.system_prompt or "")
        assert "list_projects" in (included.ctx.system_prompt or "")
    finally:
        await collab_execution.release_prepared(included)

    async with SessionLocal() as session:
        excluded = await collab_execution.prepare_step(
            session,
            run=run,
            node=NodeSpec(key="solo", agent_profile_id=agent["id"], mcp_ids=[]),
            step_id="s-exc",
            prompt="干活",
        )
    try:
        assert excluded.ctx.mcp_servers == []
        assert "【知识库】" not in (excluded.ctx.system_prompt or "")
    finally:
        await collab_execution.release_prepared(excluded)


# --- 身份失效 / 估算降级 ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_identity_disabled_blocks_run_with_409(
    auth_client: httpx.AsyncClient,
):
    token, _owner_id, _mcp_id, identity_id, agent = await _agent_with_memora(
        auth_client, "kb-disabled-run"
    )
    conversation_id = await _conversation(auth_client, token, agent["id"])
    async with SessionLocal() as session:
        identity = await session.get(McpIdentity, identity_id)
        assert identity is not None
        identity.enabled = False
        session.add(identity)
        await session.commit()

    # prepare_run 明确抛配置错误；接口层转成 409（不降级成无工具运行）。
    with pytest.raises(ConfigurationError):
        async with SessionLocal() as session:
            await prepare_run(session, conversation_id, SendMessage(content="不该发送"))
    response = await auth_client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"content": "不该发送"},
        headers=auth_headers(token),
    )
    assert response.status_code == 409, response.text
    assert "身份" in response.json()["detail"]


@pytest.mark.asyncio
async def test_context_estimate_degrades_to_approximate_without_decrypt(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    token, _owner_id, _mcp_id, identity_id, agent = await _agent_with_memora(
        auth_client, "kb-estimate"
    )
    conversation_id = await _conversation(auth_client, token, agent["id"])

    # 估算点只读元数据：绝不解密。
    def forbidden_decrypt(*_args, **_kwargs):
        raise AssertionError("估算点不允许解密")

    monkeypatch.setattr(mcp_service, "decrypt", forbidden_decrypt)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        notices, approximate = await mcp_execution.estimate_mcp_notices(session, profile)
    assert approximate is False
    assert notices == (builtin_mcp.MEMORA.prompt_notice,)

    view = await auth_client.get(
        f"/api/conversations/{conversation_id}/context", headers=auth_headers(token)
    )
    assert view.status_code == 200, view.text
    assert "MCP 服务说明当前不可用" not in view.json()["estimation"]

    # 身份停用后估算跳过该服务并标记近似，接口本身仍 200。
    async with SessionLocal() as session:
        identity = await session.get(McpIdentity, identity_id)
        assert identity is not None
        identity.enabled = False
        session.add(identity)
        await session.commit()
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        degraded_notices, degraded_approximate = await mcp_execution.estimate_mcp_notices(
            session, profile
        )
    assert degraded_notices == ()
    assert degraded_approximate is True
    degraded = await auth_client.get(
        f"/api/conversations/{conversation_id}/context", headers=auth_headers(token)
    )
    assert degraded.status_code == 200, degraded.text
    assert "MCP 服务说明当前不可用" in degraded.json()["estimation"]

    context_put = await auth_client.put(
        "/api/system/context",
        json={
            "conversation_id": conversation_id,
            "limit_tokens": 64000,
            "threshold_ratio": 0.8,
        },
        headers=auth_headers(token),
    )
    assert context_put.status_code == 200, context_put.text
    assert context_put.json().get("mcp_notices_estimate") == "approximate"
    assert "近似" in (context_put.json().get("mcp_notices_note") or "")


@pytest.mark.asyncio
async def test_estimate_swallows_unexpected_errors_and_returns_approximate():
    """估算辅助异常只脱敏记日志：返回空文案 + 近似，不拖垮概览。"""

    class BrokenSession:
        async def execute(self, *_args, **_kwargs):
            raise RuntimeError("boom")

        async def get(self, *_args, **_kwargs):
            raise RuntimeError("boom")

    profile = AgentProfile(
        id="p-est", name="估算", type_id="openai-harness", owner_id="u-est"
    )
    notices, approximate = await mcp_execution.estimate_mcp_notices(
        BrokenSession(), profile
    )
    assert notices == ()
    assert approximate is True


# --- 克隆 / 换核 / 管理员保护 --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_clone_does_not_inherit_identity_binding(auth_client: httpx.AsyncClient):
    token, _owner_id, _mcp_id, _identity_id, agent = await _agent_with_memora(
        auth_client, "kb-clone"
    )
    patched = await auth_client.patch(
        f"/api/agents/{agent['id']}",
        json={"core_memory": "要带走的记忆"},
        headers=auth_headers(token),
    )
    assert patched.status_code == 200, patched.text
    clone = await auth_client.post(
        f"/api/agents/{agent['id']}/duplicate", headers=auth_headers(token)
    )
    assert clone.status_code == 201, clone.text
    body = clone.json()
    assert body["mcp_ids"] == []
    assert body["mcp_servers"] == []
    assert body["core_memory"] == "要带走的记忆"
    # 独立会话复核：副本没有任何 MCP 绑定。
    assert await _bindings(body["id"]) == []


@pytest.mark.asyncio
async def test_kernel_change_with_incompatible_identity_is_blocked(
    auth_client: httpx.AsyncClient,
):
    token, _owner_id, mcp_id, identity_id, agent = await _agent_with_memora(
        auth_client, "kb-switch"
    )
    before = await _profile_row(agent["id"])
    blocked = await auth_client.patch(
        f"/api/agents/{agent['id']}",
        json={"type_id": "custom-cli"},
        headers=auth_headers(token),
    )
    assert blocked.status_code == 409, blocked.text
    assert "独立身份" in blocked.json()["detail"]
    # 独立会话复核：内核、绑定与版本都没变。
    after = await _profile_row(agent["id"])
    assert after.type_id == before.type_id
    assert int(after.mcp_revision or 0) == int(before.mcp_revision or 0)
    assert [(item.mcp_server_id, item.identity_id) for item in await _bindings(agent["id"])] == [
        (mcp_id, identity_id)
    ]


@pytest.mark.asyncio
async def test_admin_cross_user_kernel_change_with_identity_returns_404(
    auth_client: httpx.AsyncClient,
):
    admin = await register_user(auth_client, "kb-admin")
    admin_token = admin["access_token"]
    owner = await register_user(auth_client, "kb-owner")
    owner_token = owner["access_token"]
    owner_id = owner["user"]["id"]

    response = await auth_client.get(
        "/api/mcp-servers", headers=auth_headers(owner_token)
    )
    assert response.status_code == 200, response.text
    memora = next(
        item for item in response.json()["items"] if item.get("builtin_key") == "memora"
    )
    configured = await auth_client.patch(
        f"/api/mcp-servers/{memora['id']}",
        json={"url": SERVICE_URL, "enabled": True},
        headers=auth_headers(owner_token),
    )
    assert configured.status_code == 200, configured.text
    identity_id = await _create_identity(owner_id, memora["id"])
    agent = await create_harness_agent(auth_client, owner_token, "成员智能体")
    bound = await _bind(auth_client, owner_token, agent["id"], memora["id"], identity_id)
    assert bound.status_code == 200, bound.text
    before = await _profile_row(agent["id"])

    # 管理员改普通字段（改名）仍允许。
    renamed = await auth_client.patch(
        f"/api/agents/{agent['id']}",
        json={"name": "管理员改名"},
        headers=auth_headers(admin_token),
    )
    assert renamed.status_code == 200, renamed.text

    # 但带着独立身份跨用户换核：404（不泄露存在性，也不静默丢授权）。
    cross = await auth_client.patch(
        f"/api/agents/{agent['id']}",
        json={"type_id": "custom-cli"},
        headers=auth_headers(admin_token),
    )
    assert cross.status_code == 404, cross.text
    after = await _profile_row(agent["id"])
    assert after.type_id == before.type_id
    assert int(after.mcp_revision or 0) == int(before.mcp_revision or 0)
    assert len(await _bindings(agent["id"])) == 1


@pytest.mark.asyncio
async def test_dropped_incompatible_mcp_increments_mcp_revision(
    auth_client: httpx.AsyncClient,
):
    """换内核丢弃不兼容的扫描项时，必须显式递增 mcp_revision。"""
    user = await register_user(auth_client, "kb-drop")
    token = user["access_token"]
    owner_id = user["user"]["id"]
    agent = await auth_client.post(
        "/api/agents",
        json={"name": "换核智能体", "type_id": "deepseek-harness"},
        headers=auth_headers(token),
    )
    assert agent.status_code == 201, agent.text
    agent_id = agent.json()["id"]
    # 造一条属于 deepseek-harness 的扫描项，再换成 openai-harness（内核不匹配 → 被丢弃）。
    async with SessionLocal() as session:
        session.add(
            McpServer(
                id="scan-drop",
                name="扫描项",
                slug="scan-drop",
                type_id="deepseek-harness",
                source_kind="user",
                transport="stdio",
                command="npx",
                args=["srv"],
                env_encrypted={},
                headers_encrypted={},
                enabled=True,
                available=True,
                owner_id=owner_id,
            )
        )
        await session.flush()
        session.add(
            AgentMcpServer(
                agent_profile_id=agent_id, mcp_server_id="scan-drop", position=0
            )
        )
        await session.commit()
    before = await _profile_row(agent_id)
    switched = await auth_client.patch(
        f"/api/agents/{agent_id}",
        json={"type_id": "openai-harness"},
        headers=auth_headers(token),
    )
    assert switched.status_code == 200, switched.text
    body = switched.json()
    assert body["mcp_ids"] == []
    assert body["mcp_revision"] == int(before.mcp_revision or 0) + 1
    assert await _bindings(agent_id) == []


# --- 旧路由已下线、旧库 NOT NULL 兼容 -------------------------------------------------


@pytest.mark.asyncio
async def test_removed_memory_system_routes_return_404(auth_client: httpx.AsyncClient):
    await register_user(auth_client, "kb-routes")
    for method, path in (
        ("GET", "/api/system/memory/config"),
        ("GET", "/api/system/memory/health"),
        ("GET", "/api/system/memory/storage"),
        ("GET", "/api/system/memory/embedding"),
        ("POST", "/api/system/memory/install"),
        ("POST", "/api/system/memory/reindex"),
    ):
        response = await auth_client.request(method, path)
        # 已下线路由：GET 命中 SPA 兜底后明确 404；POST 没匹配任何路由时框架回 405。
        assert response.status_code in (404, 405), (
            f"{method} {path} → {response.status_code}"
        )


_OLD_PROFILES_DDL = """
CREATE TABLE agent_profiles (
    id VARCHAR NOT NULL PRIMARY KEY,
    name VARCHAR(120) NOT NULL,
    avatar VARCHAR(16) NOT NULL,
    avatar_preset VARCHAR(32),
    avatar_file VARCHAR(120),
    tagline VARCHAR(200),
    description TEXT,
    system_prompt TEXT NOT NULL,
    user_preferences TEXT NOT NULL,
    core_memory TEXT NOT NULL,
    memory_enabled BOOLEAN NOT NULL,
    memory_mode VARCHAR(16) NOT NULL,
    memory_provider VARCHAR(24) NOT NULL,
    mcp_revision INTEGER NOT NULL,
    type_id VARCHAR(64) NOT NULL,
    gateway_id VARCHAR(64),
    model VARCHAR(160),
    account_id VARCHAR(64),
    options JSON NOT NULL,
    enabled BOOLEAN NOT NULL,
    is_default BOOLEAN NOT NULL,
    group_name VARCHAR(60) NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    deleted_at DATETIME,
    owner_id VARCHAR(64),
    FOREIGN KEY(gateway_id) REFERENCES gateways (id) ON DELETE RESTRICT
)
"""


def _old_profile_values(
    *,
    profile_id: str,
    name: str,
    owner_id: str,
    memory_enabled: int,
    memory_mode: str,
    memory_provider: str,
) -> dict[str, Any]:
    return {
        "id": profile_id,
        "name": name,
        "avatar": "",
        "system_prompt": "",
        "user_preferences": "",
        "core_memory": "",
        "memory_enabled": memory_enabled,
        "memory_mode": memory_mode,
        "memory_provider": memory_provider,
        "mcp_revision": 0,
        "type_id": "openai-harness",
        "options": "{}",
        "enabled": 1,
        "is_default": 0,
        "group_name": "",
        "created_at": "2024-01-01 00:00:00",
        "updated_at": "2024-01-01 00:00:00",
        "owner_id": owner_id,
    }


@pytest.mark.asyncio
async def test_old_db_not_null_columns_and_legacy_records(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """旧库三列 NOT NULL 且没有 SQL 默认值：新写入成功，旧记录不挂 bm、Memora 无缝继续。

    手工建旧 ``agent_profiles`` 表结构 → 插入旧 ``basic_memory`` 与旧 ``memora``
    （带 ``agent_mcp_servers`` 绑定）记录 → 验证：

    1. ``POST /api/agents`` 写入成功（ORM 仍保留三个兼容列的默认值）；
    2. 旧 ``basic_memory`` 智能体不挂载 ``bm`` 且提示词里没有 ``bm_*``；
    3. 旧 ``memora`` 智能体无缝继续挂载并注入 ``MEMORA.prompt_notice``。
    """
    token, owner_id, mcp_id = await _ready_memora(auth_client, "kb-olddb")
    identity_id = await _create_identity(owner_id, mcp_id)

    # —— 手工重建旧表：三列 NOT NULL 且**没有** SQL 默认值 ——
    async with engine.begin() as conn:
        await conn.exec_driver_sql("DROP TABLE agent_profiles")
        await conn.exec_driver_sql(_OLD_PROFILES_DDL)
    # 确认旧表确实没有靠 SQL 默认值兜底。
    table_sql = _OLD_PROFILES_DDL.lower()
    for column in ("memory_enabled", "memory_mode", "memory_provider"):
        line = next(
            row.strip() for row in table_sql.splitlines() if row.strip().startswith(column)
        )
        assert "default" not in line, f"{column} 旧表不应有 SQL 默认值"

    basic_values = _old_profile_values(
        profile_id="old-basic",
        name="旧 Basic Memory 智能体",
        owner_id=owner_id,
        memory_enabled=1,
        memory_mode="shared",
        memory_provider="basic_memory",
    )
    memora_values = _old_profile_values(
        profile_id="old-memora",
        name="旧 Memora 智能体",
        owner_id=owner_id,
        memory_enabled=1,
        memory_mode="shared",
        memory_provider="memora",
    )
    async with engine.begin() as conn:
        for values in (basic_values, memora_values):
            columns = ", ".join(values)
            placeholders = ", ".join(f":{key}" for key in values)
            await conn.exec_driver_sql(
                f"INSERT INTO agent_profiles ({columns}) VALUES ({placeholders})",
                values,
            )
    async with SessionLocal() as session:
        session.add(
            AgentMcpServer(
                agent_profile_id="old-memora",
                mcp_server_id=mcp_id,
                position=0,
                identity_id=identity_id,
                exclusive=True,
            )
        )
        await session.commit()

    # 1) 新智能体写入成功（兼容列仍有 Python 侧默认值）。
    created = await auth_client.post(
        "/api/agents",
        json={"name": "新建智能体", "type_id": "openai-harness"},
        headers=auth_headers(token),
    )
    assert created.status_code == 201, created.text
    created_id = created.json()["id"]
    async with engine.connect() as conn:
        raw = (
            await conn.exec_driver_sql(
                "SELECT memory_enabled, memory_mode, memory_provider "
                "FROM agent_profiles WHERE id = :pid",
                {"pid": created_id},
            )
        ).one()
    assert tuple(raw) == (0, "shared", "basic_memory")

    # 2) 旧 basic_memory 智能体不挂 bm、提示词里没有 bm_*。
    basic_conversation = await _conversation(auth_client, token, "old-basic")
    basic_prepared, _captured = await _prepare_chat(
        auth_client, monkeypatch, basic_conversation
    )
    try:
        assert basic_prepared.ctx.mcp_servers == []
        basic_prompt = basic_prepared.ctx.system_prompt or ""
        assert "bm_search" not in basic_prompt
        assert "basic-memory" not in basic_prompt
        assert "【知识库】" not in basic_prompt
    finally:
        await runtime_service.abort_prepared(basic_prepared)

    # 3) 旧 memora 智能体无缝继续挂载并注入声明式 prompt_notice。
    memora_conversation = await _conversation(auth_client, token, "old-memora")
    memora_prepared, _captured = await _prepare_chat(
        auth_client, monkeypatch, memora_conversation
    )
    try:
        assert [spec.slug for spec in memora_prepared.ctx.mcp_servers] == ["memora"]
        memora_prompt = memora_prepared.ctx.system_prompt or ""
        assert builtin_mcp.MEMORA.prompt_notice in memora_prompt
        assert "bm_search" not in memora_prompt
    finally:
        await runtime_service.abort_prepared(memora_prepared)
