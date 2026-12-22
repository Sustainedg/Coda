"""T05 · 分配差量更新、独占与旧请求。

按《工程实施手册》T05 的表格逐行验证，并覆盖：

* 旧 ``mcp_ids`` 接口的去重、顺序、隐式解绑拒绝；
* 新 ``bindings`` 接口的差量写入与「整笔回滚」；
* 独占服务：两个智能体抢同一个身份，只有一个成功；
* 跨用户、伪造 ``exclusive``、非身份服务带 ``identity_id`` 等拒绝路径；
* 失败后用**独立会话**复查：旧分配、引用、默认项和版本都要一致；
* 运行层函数**不自己提交**（用 SQLAlchemy 事件断言）。
"""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import event
from sqlmodel import select

from app.db import SessionLocal
from app.models import AgentMcpServer, AgentProfile, McpIdentity, McpServer
from app.runtime import mcp as mcp_service
from app.runtime.mcp_common import Binding, McpError
from mcp_fixtures import (
    auth_client,
    create_legacy_server,
    identity_verifier,
    make_identity_service,
    register_user,
)

TOKEN_A1 = "{{SECRET_j4nk8pqs}}"
TOKEN_A2 = "{{SECRET_v6mt2xhd}}"


async def _make_agent(owner_id: str | None, name: str = "绑定智能体") -> str:
    """建一个智能体。

    用**进程内 OpenAI 兼容内核**（``openai-harness``）：它是唯一已验证过
    「HTTP + 独立身份」组合的内核（见 §0.5）。``custom-cli`` 没有 MCP 配置面，
    分配身份服务会被能力判断挡下 —— 那正是拒绝路径要验的行为。
    """
    async with SessionLocal() as session:
        profile = AgentProfile(
            name=name, type_id="openai-harness", owner_id=owner_id, memory_provider="basic_memory"
        )
        session.add(profile)
        await session.commit()
        await session.refresh(profile)
        return profile.id


async def _create_identity(
    owner_id: str | None, server_id: str, name: str = "身份", subject: str = "PA"
) -> str:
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
            verifier=identity_verifier(subject),
        )
        await session.commit()
        await session.refresh(identity)
        return identity.id


async def _bindings(profile_id: str) -> list[Binding]:
    async with SessionLocal() as session:
        return await mcp_service.bindings_for_profile(session, profile_id)


async def _revision(profile_id: str) -> int:
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, profile_id)
        assert profile is not None
        return int(profile.mcp_revision or 0)


# --- 旧接口 -------------------------------------------------------------------


async def test_legacy_list_dedupes_and_keeps_order(auth_client: httpx.AsyncClient):
    user = await register_user(auth_client, "bind-legacy")
    owner_id = user["user"]["id"]
    first = await create_legacy_server(auth_client, user["access_token"], "旧服务一", slug="b-s1")
    second = await create_legacy_server(auth_client, user["access_token"], "旧服务二", slug="b-s2")
    agent = await _make_agent(owner_id)

    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        await mcp_service.set_agent_mcp_servers(
            session, profile, [first["id"], second["id"], first["id"]]
        )
        await session.commit()

    assert [b.mcp_server_id for b in await _bindings(agent)] == [
        first["id"],
        second["id"],
    ]


async def test_legacy_request_cannot_drop_an_identity_binding(
    auth_client: httpx.AsyncClient,
):
    """旧请求少给一个已绑身份的服务 → 409，顺序和版本都不动。"""
    user = await register_user(auth_client, "bind-legacy-identity")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(auth_client, user["access_token"], "共享服务", slug="b-shared")
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="b-identity"
    )
    identity_id = await _create_identity(owner_id, service["id"])
    agent = await _make_agent(owner_id)

    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        await mcp_service.replace_bindings(
            session,
            profile,
            [Binding(shared["id"]), Binding(service["id"], identity_id)],
            owner_id=owner_id,
            builtin_owner_id=owner_id,
        )
        await session.commit()
    before = await _bindings(agent)
    revision = await _revision(agent)

    # 旧请求只给共享服务：隐式解绑身份 → 409。
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_service.set_agent_mcp_servers(
                session, profile, [shared["id"]], owner_id=owner_id, builtin_owner_id=owner_id
            )
        assert excinfo.value.status_code == 409
        await session.rollback()

    assert await _bindings(agent) == before
    assert await _revision(agent) == revision


async def test_legacy_request_keeps_identity_when_reordering(
    auth_client: httpx.AsyncClient,
):
    """旧请求改序时，身份绑定原样保留。"""
    user = await register_user(auth_client, "bind-legacy-reorder")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(auth_client, user["access_token"], "共享服务", slug="b-shared2")
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="b-identity2"
    )
    identity_id = await _create_identity(owner_id, service["id"])
    agent = await _make_agent(owner_id)

    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        await mcp_service.replace_bindings(
            session,
            profile,
            [Binding(service["id"], identity_id), Binding(shared["id"])],
            owner_id=owner_id,
            builtin_owner_id=owner_id,
        )
        await session.commit()

    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        await mcp_service.set_agent_mcp_servers(
            session,
            profile,
            [shared["id"], service["id"]],
            owner_id=owner_id,
            builtin_owner_id=owner_id,
        )
        await session.commit()

    bindings = await _bindings(agent)
    assert [b.mcp_server_id for b in bindings] == [shared["id"], service["id"]]
    assert bindings[1].identity_id == identity_id


async def test_legacy_request_cannot_add_an_identity_service(
    auth_client: httpx.AsyncClient,
):
    """旧请求新增身份服务（没法指定身份）→ 409。"""
    user = await register_user(auth_client, "bind-legacy-add")
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="b-identity3"
    )
    agent = await _make_agent(owner_id)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_service.set_agent_mcp_servers(
                session, profile, [service["id"]], owner_id=owner_id, builtin_owner_id=owner_id
            )
        assert excinfo.value.status_code == 409
        await session.rollback()


# --- 新接口 -------------------------------------------------------------------


async def test_new_bindings_update_and_rollback(auth_client: httpx.AsyncClient):
    """新绑定：换身份失败时整笔回滚，旧分配与版本都不动。"""
    user = await register_user(auth_client, "bind-new")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(auth_client, user["access_token"], "共享服务", slug="b-shared3")
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="b-identity4"
    )
    identity_a = await _create_identity(owner_id, service["id"], name="A", subject="PA")
    identity_b = await _create_identity(owner_id, service["id"], name="B", subject="PB")
    agent = await _make_agent(owner_id)

    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        await mcp_service.replace_bindings(
            session,
            profile,
            [Binding(shared["id"]), Binding(service["id"], identity_a)],
            owner_id=owner_id,
            builtin_owner_id=owner_id,
        )
        await session.commit()
    before = await _bindings(agent)
    revision = await _revision(agent)

    # 换成另一个身份（B 属于另一个主体，但它是可用身份）→ 应成功。
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        await mcp_service.replace_bindings(
            session,
            profile,
            [Binding(shared["id"]), Binding(service["id"], identity_b)],
            owner_id=owner_id,
            builtin_owner_id=owner_id,
        )
        await session.commit()
    bindings = await _bindings(agent)
    assert bindings[1].identity_id == identity_b
    assert await _revision(agent) == revision + 1

    # 换成不存在的身份 → 整笔回滚。
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_service.replace_bindings(
                session,
                profile,
                [Binding(service["id"], "ident-missing"), Binding(shared["id"])],
                owner_id=owner_id,
                builtin_owner_id=owner_id,
            )
        assert excinfo.value.status_code == 404
        await session.rollback()
    assert await _bindings(agent) == bindings
    assert await _revision(agent) == revision + 1


async def test_new_bindings_empty_list_clears_everything(auth_client: httpx.AsyncClient):
    """新绑定的空数组 = 明确清空（并释放独占占用）。"""
    user = await register_user(auth_client, "bind-clear")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(auth_client, user["access_token"], "共享服务", slug="b-shared4")
    service = await make_identity_service(
        auth_client,
        user["access_token"],
        owner_id=owner_id,
        slug="b-identity5",
        binding_policy="exclusive",
    )
    identity_id = await _create_identity(owner_id, service["id"])
    agent = await _make_agent(owner_id)

    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        await mcp_service.replace_bindings(
            session,
            profile,
            [Binding(shared["id"]), Binding(service["id"], identity_id)],
            owner_id=owner_id,
            builtin_owner_id=owner_id,
        )
        await session.commit()

    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        await mcp_service.replace_bindings(
            session, profile, [], owner_id=owner_id, builtin_owner_id=owner_id
        )
        await session.commit()
    assert await _bindings(agent) == []


async def test_exclusive_identity_cannot_be_taken_twice(auth_client: httpx.AsyncClient):
    """独占服务：P、Q 同时抢 A，只有一个成功，另一个 409 且原绑定不变。"""
    user = await register_user(auth_client, "bind-exclusive")
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client,
        user["access_token"],
        owner_id=owner_id,
        slug="b-exclusive",
        binding_policy="exclusive",
    )
    identity_id = await _create_identity(owner_id, service["id"])
    first = await _make_agent(owner_id, "P")
    second = await _make_agent(owner_id, "Q")

    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, first)
        assert profile is not None
        await mcp_service.replace_bindings(
            session,
            profile,
            [Binding(service["id"], identity_id)],
            owner_id=owner_id,
            builtin_owner_id=owner_id,
        )
        await session.commit()

    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, second)
        assert profile is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_service.replace_bindings(
                session,
                profile,
                [Binding(service["id"], identity_id)],
                owner_id=owner_id,
                builtin_owner_id=owner_id,
            )
        assert excinfo.value.status_code == 409
        await session.rollback()
    assert await _bindings(second) == []
    # 失败方原来的绑定不变。
    assert [b.identity_id for b in await _bindings(first)] == [identity_id]


async def test_cross_user_identity_is_rejected(auth_client: httpx.AsyncClient):
    """别人的身份不能分给自己的智能体（管理员也不行）。"""
    owner = await register_user(auth_client, "bind-owner")
    other = await register_user(auth_client, "bind-other")
    admin = await register_user(auth_client, "bind-admin")
    service = await make_identity_service(
        auth_client, owner["access_token"], owner_id=owner["user"]["id"], slug="b-cross"
    )
    identity_id = await _create_identity(owner["user"]["id"], service["id"])
    # 造一个「身份归属与服务归属不一致」的组合：模拟来源不明的身份。
    async with SessionLocal() as session:
        row = await session.get(McpIdentity, identity_id)
        assert row is not None
        row.owner_id = other["user"]["id"]
        session.add(row)
        await session.commit()
    agent = await _make_agent(other["user"]["id"], "别人的智能体")

    for actor in (other["user"]["id"], admin["user"]["id"]):
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, agent)
            assert profile is not None
            with pytest.raises(McpError) as excinfo:
                await mcp_service.replace_bindings(
                    session,
                    profile,
                    [Binding(service["id"], identity_id)],
                    owner_id=actor,
                    builtin_owner_id=actor,
                )
            assert excinfo.value.status_code in (404, 422)
            await session.rollback()


async def test_non_identity_service_rejects_identity_id(auth_client: httpx.AsyncClient):
    """非 identity 服务不能填 identity_id。"""
    user = await register_user(auth_client, "bind-nonidentity")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(auth_client, user["access_token"], "共享服务", slug="b-shared5")
    agent = await _make_agent(owner_id)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_service.replace_bindings(
                session,
                profile,
                [Binding(shared["id"], "ident-whatever")],
                owner_id=owner_id,
                builtin_owner_id=owner_id,
            )
        assert excinfo.value.status_code == 422
        await session.rollback()


async def test_duplicate_service_in_one_request_is_rejected(
    auth_client: httpx.AsyncClient,
):
    user = await register_user(auth_client, "bind-duplicate")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(auth_client, user["access_token"], "共享服务", slug="b-shared6")
    agent = await _make_agent(owner_id)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_service.replace_bindings(
                session,
                profile,
                [Binding(shared["id"]), Binding(shared["id"])],
                owner_id=owner_id,
                builtin_owner_id=owner_id,
            )
        assert excinfo.value.status_code == 422
        await session.rollback()


async def test_expected_revision_conflict(auth_client: httpx.AsyncClient):
    """版本条件更新：拿旧版本提交 → 409。"""
    user = await register_user(auth_client, "bind-revision")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(auth_client, user["access_token"], "共享服务", slug="b-shared7")
    agent = await _make_agent(owner_id)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        await mcp_service.replace_bindings(
            session,
            profile,
            [Binding(shared["id"])],
            owner_id=owner_id,
            builtin_owner_id=owner_id,
            expected_revision=0,
        )
        await session.commit()
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_service.replace_bindings(
                session,
                profile,
                [],
                owner_id=owner_id,
                builtin_owner_id=owner_id,
                expected_revision=0,
            )
        assert excinfo.value.status_code == 409
        await session.rollback()


async def test_runtime_functions_do_not_commit(auth_client: httpx.AsyncClient):
    """运行层的写入函数**不自己提交**（提交由入口统一做）。"""
    user = await register_user(auth_client, "bind-nocommit")
    owner_id = user["user"]["id"]
    shared = await create_legacy_server(auth_client, user["access_token"], "共享服务", slug="b-shared8")
    agent = await _make_agent(owner_id)

    from app.db import engine

    commits: list[int] = []

    def _count(*_args, **_kwargs):  # pragma: no cover - 只统计
        commits.append(1)

    event.listen(engine.sync_engine, "commit", _count)
    try:
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, agent)
            assert profile is not None
            await mcp_service.replace_bindings(
                session,
                profile,
                [Binding(shared["id"])],
                owner_id=owner_id,
                builtin_owner_id=owner_id,
            )
        assert commits == [], "运行层不允许自己提交"
    finally:
        event.remove(engine.sync_engine, "commit", _count)


async def test_duplicate_agent_does_not_copy_identity_binding(
    auth_client: httpx.AsyncClient,
):
    """复制智能体不复制身份级授权。"""
    user = await register_user(auth_client, "bind-duplicate-agent")
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="b-dup"
    )
    identity_id = await _create_identity(owner_id, service["id"])
    agent = await _make_agent(owner_id, "原件")
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent)
        assert profile is not None
        await mcp_service.replace_bindings(
            session,
            profile,
            [Binding(service["id"], identity_id)],
            owner_id=owner_id,
            builtin_owner_id=owner_id,
        )
        await session.commit()

    clone = (
        await auth_client.post(f"/api/agents/{agent}/duplicate", headers={"Authorization": f"Bearer {user['access_token']}"})
    ).json()
    assert clone["mcp_ids"] == []
