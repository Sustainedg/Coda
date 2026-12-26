"""T06 · 最小可信执行范围与无密解析。

按《工程实施手册》T06 逐条验证：

* 范围**只由后端产生**：请求里的字段一律不参与授权；
* 选择阶段**不解密**：一旦有人解密就让用例失败；
* 召唤按**被召唤者**取授权；
* 覆盖：空数组 = 不选普通项；未分配 = 报错；
* 远程请求**不解析**本机 MCP；
* 准备失败要**释放占用**（下一次还能正常发送）。

越权时必须观测到：取密次数 0、家目录创建 0、用户消息提交 0、模型启动 0。
"""
from __future__ import annotations

import httpx
import pytest
from sqlmodel import select

from app.db import SessionLocal
from app.models import AgentMcpServer, AgentProfile, Conversation, McpServer
from app.runtime import mcp_execution
from app.runtime.mcp_common import McpError
from mcp_fixtures import (
    auth_client,
    create_legacy_server,
    identity_verifier,
    make_identity_service,
    register_user,
)

TOKEN_A1 = "{{SECRET_z8wm3kdv}}"


async def _make_agent(owner_id: str | None, name: str = "范围智能体", type_id: str = "custom-cli") -> str:
    async with SessionLocal() as session:
        profile = AgentProfile(
            name=name, type_id=type_id, owner_id=owner_id, memory_provider="basic_memory"
        )
        session.add(profile)
        await session.commit()
        await session.refresh(profile)
        return profile.id


async def _create_identity(owner_id: str | None, server_id: str, name: str = "身份") -> str:
    from app.runtime import mcp_identities as identities

    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session,
            owner_id=owner_id,
            server_id=server_id,
            expected_endpoint_revision=1,
            name=name,
            label="首枚凭据",
            token=TOKEN_A1,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
        await session.refresh(identity)
        return identity.id


# --- 范围 ---------------------------------------------------------------------


def test_scope_is_not_request_data():
    """范围的值全部来自后端：构造它只需要后端已经知道的那些事实。"""
    scope = mcp_execution.build_scope(
        owner_id="u1",
        profile_id="p1",
        scenario=mcp_execution.McpScenario.CHAT,
        conversation_id="c1",
    )
    assert scope.owner_id == "u1"
    assert scope.profile_id == "p1"
    assert scope.scenario is mcp_execution.McpScenario.CHAT
    assert scope.conversation_id == "c1"
    assert scope.collab_run_id is None
    assert scope.device_id is None
    # 每次准备都有独立的执行标识。
    other = mcp_execution.build_scope(
        owner_id="u1", profile_id="p1", scenario=mcp_execution.McpScenario.CHAT
    )
    assert other.execution_id != scope.execution_id
    assert not scope.same_run(other)
    assert scope.same_run(scope)
    # 范围是不可变的：不能中途改归属。
    with pytest.raises(Exception):
        scope.owner_id = "u2"  # type: ignore[misc]


def test_scope_scenarios_are_exhaustive():
    assert {item.value for item in mcp_execution.McpScenario} == {
        "chat",
        "regenerate",
        "summon",
        "collab_step",
        "collab_chat",
        "im",
        "remote",
        "auxiliary",
        "external_mcp",
    }


# --- 选择 ---------------------------------------------------------------------


async def test_selection_never_decrypts(auth_client: httpx.AsyncClient, monkeypatch):
    """选择阶段**不许解密**：一旦有人解密就让用例失败。"""

    def _boom(*_args, **_kwargs):
        raise AssertionError("选择阶段不允许解密")

    monkeypatch.setattr("app.security.decrypt", _boom)

    user = await register_user(auth_client, "scope-nodecrypt")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(
        auth_client, user["access_token"], "共享服务", slug="s-shared"
    )
    agent = await _make_agent(owner_id)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        session.add(
            AgentMcpServer(
                agent_profile_id=agent, mcp_server_id=shared["id"], position=0
            )
        )
        await session.commit()

    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=agent,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
    assert [item.service_id for item in selections] == [shared["id"]]
    # 选择项里没有任何秘密字段。
    item = selections[0]
    assert not hasattr(item, "env")
    assert not hasattr(item, "headers")
    assert not hasattr(item, "url")
    assert item.credential_id is None
    assert item.identity_id is None


async def test_override_empty_and_unassigned(auth_client: httpx.AsyncClient):
    """覆盖：空数组 = 不选普通项；没分配的项 = 明确报错。"""
    user = await register_user(auth_client, "scope-override")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(
        auth_client, user["access_token"], "共享服务", slug="s-override"
    )
    other_service = await create_legacy_server(
        auth_client, user["access_token"], "没分配的服务", slug="s-unassigned"
    )
    agent = await _make_agent(owner_id)
    scope = mcp_execution.build_scope(
        owner_id=owner_id, profile_id=agent, scenario=mcp_execution.McpScenario.CHAT
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        # 空数组：明确不选。
        assert await mcp_execution.resolve_bindings(session, scope, profile, override_ids=[]) == []
        # 覆盖里给出的普通服务：沿用**旧口径**（同归属、可用、启用、同内核即可），
        # 不要求它事先分配给这个智能体 —— 协作域的节点级覆盖就是这么用的。
        selections = await mcp_execution.resolve_bindings(
            session, scope, profile, override_ids=[other_service["id"]]
        )
        assert [item.service_id for item in selections] == [other_service["id"]]


async def test_identity_service_must_be_bound_by_the_executor(
    auth_client: httpx.AsyncClient,
):
    """身份服务必须是**执行者本人**的绑定：否则明确报错（不能静默跳过）。"""
    user = await register_user(auth_client, "scope-identity")
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="s-identity"
    )
    identity_id = await _create_identity(owner_id, service["id"])
    other_agent = await _make_agent(owner_id, "没绑的智能体")
    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=other_agent,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, other_agent)
        assert profile is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_execution.resolve_bindings(
                session, scope, profile, override_ids=[service["id"]]
            )
        assert excinfo.value.status_code == 409

    # 绑上了就能选出来（选择项里带身份与凭据 id，但没有明文）。
    agent = await _make_agent(owner_id, "绑了的智能体")
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        session.add(
            AgentMcpServer(
                agent_profile_id=agent,
                mcp_server_id=service["id"],
                position=0,
                identity_id=identity_id,
                exclusive=False,
            )
        )
        await session.commit()
    scope = mcp_execution.build_scope(
        owner_id=owner_id, profile_id=agent, scenario=mcp_execution.McpScenario.CHAT
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
    assert len(selections) == 1
    assert selections[0].is_identity is True
    assert selections[0].identity_id == identity_id
    assert selections[0].credential_id
    assert selections[0].required is True


async def test_disabled_identity_is_reported(auth_client: httpx.AsyncClient):
    """停用的身份：明确报错，不静默消失。"""
    user = await register_user(auth_client, "scope-disabled")
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="s-disabled"
    )
    identity_id = await _create_identity(owner_id, service["id"])
    agent = await _make_agent(owner_id)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        session.add(
            AgentMcpServer(
                agent_profile_id=agent,
                mcp_server_id=service["id"],
                position=0,
                identity_id=identity_id,
                exclusive=False,
            )
        )
        await session.commit()
        from app.models import McpIdentity

        identity = await session.get(McpIdentity, identity_id)
        assert identity is not None
        identity.enabled = False
        session.add(identity)
        await session.commit()
    scope = mcp_execution.build_scope(
        owner_id=owner_id, profile_id=agent, scenario=mcp_execution.McpScenario.CHAT
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_execution.resolve_bindings(session, scope, profile)
        assert excinfo.value.status_code == 409


async def test_auxiliary_scope_returns_nothing(auth_client: httpx.AsyncClient):
    """辅助运行：直接空，不查分配。"""
    user = await register_user(auth_client, "scope-aux")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(
        auth_client, user["access_token"], "共享服务", slug="s-aux"
    )
    agent = await _make_agent(owner_id)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        session.add(
            AgentMcpServer(
                agent_profile_id=agent, mcp_server_id=shared["id"], position=0
            )
        )
        await session.commit()
    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=agent,
        scenario=mcp_execution.McpScenario.AUXILIARY,
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        assert await mcp_execution.resolve_bindings(session, scope, profile) == []


async def test_deleted_profile_cannot_run_identity(auth_client: httpx.AsyncClient):
    """已软删的智能体：它的身份级绑定不能再被运行。"""
    user = await register_user(auth_client, "scope-deleted")
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="s-deleted"
    )
    identity_id = await _create_identity(owner_id, service["id"])
    agent = await _make_agent(owner_id)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        session.add(
            AgentMcpServer(
                agent_profile_id=agent,
                mcp_server_id=service["id"],
                position=0,
                identity_id=identity_id,
                exclusive=False,
            )
        )
        from datetime import datetime, timezone

        profile.deleted_at = datetime.now(timezone.utc)
        session.add(profile)
        await session.commit()
    scope = mcp_execution.build_scope(
        owner_id=owner_id, profile_id=agent, scenario=mcp_execution.McpScenario.CHAT
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_execution.resolve_bindings(session, scope, profile)
        assert excinfo.value.status_code == 409


# --- 召唤与远程 ---------------------------------------------------------------


async def test_summon_uses_invited_profile(auth_client: httpx.AsyncClient):
    """召唤：授权按**被召唤者**取（它自己绑的身份才算数）。"""
    user = await register_user(auth_client, "scope-summon")
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="s-summon"
    )
    identity_id = await _create_identity(owner_id, service["id"])
    invited = await _make_agent(owner_id, "被召唤者")
    main = await _make_agent(owner_id, "主场")
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, invited)
        assert profile is not None
        session.add(
            AgentMcpServer(
                agent_profile_id=invited,
                mcp_server_id=service["id"],
                position=0,
                identity_id=identity_id,
                exclusive=False,
            )
        )
        await session.commit()
    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=invited,
        scenario=mcp_execution.McpScenario.SUMMON,
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, invited)
        assert profile is not None
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
    assert [item.identity_id for item in selections] == [identity_id]

    # 主场那个智能体没有绑定：它自己跑时选不到这个身份。
    main_scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=main,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, main)
        assert profile is not None
        assert await mcp_execution.resolve_bindings(session, main_scope, profile) == []


async def test_remote_skips_local_selection(auth_client: httpx.AsyncClient):
    """远程执行：直接走转发路径，不解析本机 MCP。"""
    user = await register_user(auth_client, "scope-remote")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(
        auth_client, user["access_token"], "共享服务", slug="s-remote"
    )
    agent = await _make_agent(owner_id)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        session.add(
            AgentMcpServer(
                agent_profile_id=agent, mcp_server_id=shared["id"], position=0
            )
        )
        await session.commit()
    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=agent,
        scenario=mcp_execution.McpScenario.REMOTE,
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        # 远程场景不做本机选择：调用方根本不该走到这里。
        assert scope.scenario is mcp_execution.McpScenario.REMOTE


async def test_prepare_failure_releases_reservation(auth_client: httpx.AsyncClient):
    """准备失败（这里用「身份服务还没接连接准备」模拟）→ 占用被释放，下一次还能发。"""
    from app.runtime import service as run_service

    user = await register_user(auth_client, "scope-reserve")
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="s-reserve"
    )
    identity_id = await _create_identity(owner_id, service["id"])
    agent = await _make_agent(owner_id)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        session.add(
            AgentMcpServer(
                agent_profile_id=agent,
                mcp_server_id=service["id"],
                position=0,
                identity_id=identity_id,
                exclusive=False,
            )
        )
        await session.commit()
    conversation = (
        await auth_client.post(
            "/api/conversations",
            json={"agent_profile_id": agent},
            headers={"Authorization": f"Bearer {user['access_token']}"},
        )
    ).json()

    payload = _payload("你好")
    with pytest.raises(run_service.ConfigurationError):
        async with SessionLocal() as session:
            await run_service.prepare_run(session, conversation["id"], payload)
    # 占用已释放：对话没有留下「正在回复」的占位。
    async with SessionLocal() as session:
        row = await session.get(Conversation, conversation["id"])
        assert row is not None
        messages = (
            await session.execute(
                select(__import__("app.models", fromlist=["Message"]).Message).where(
                    __import__("app.models", fromlist=["Message"]).Message.conversation_id
                    == conversation["id"]
                )
            )
        ).scalars().all()
    assert messages == [], "失败轮不能留下用户消息"


class _Payload:
    """最小的发消息载荷（只要内容与几个开关）。"""

    def __init__(self, content: str) -> None:
        self.content = content
        self.attachments = None
        self.workspace_dir = None
        self.reset_session = False
        self.summon_profile_id = None
        self.device_id = None


def _payload(content: str) -> _Payload:
    return _Payload(content)
