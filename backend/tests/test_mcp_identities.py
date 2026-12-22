"""T03 · 身份服务与首枚凭据。

覆盖《工程实施手册》T03 要求的关键行为：

* **原子性**：首枚凭据与身份同存同失（第一次 flush 之后注入失败 → 全部回滚）；
* **归属**：用户 / 服务 / 身份 / 凭据四层交叉错配一律 404（管理员也不例外）；
* **主体唯一**：同一服务实例上的同一主体只能有一个身份；
* **读模型不含秘密**：列表 / 详情阶段**一旦有人解密就让用例失败**；
* **输入校验**：空令牌、控制字符、带 Bearer 前缀、掩码、过期时间都在写库前被拒。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlmodel import select

from app.db import SessionLocal
from app.models import AgentMcpServer, AgentProfile, McpIdentity, McpIdentityCredential, McpServer
from app.runtime import mcp_identities as identities
from app.runtime.mcp_common import McpError, normalize_endpoint
from app.security import decrypt
from mcp_fixtures import (
    auth_client,
    create_legacy_server,
    register_user,
)

#: 合成令牌：只在本轮用例里出现，断言失败时不打印原值。
TOKEN_A1 = "synthetic-token-a1-0001"
TOKEN_A2 = "synthetic-token-a2-0002"


async def _make_identity_service(
    client: httpx.AsyncClient, token: str, name: str = "身份服务", **extra
) -> dict:
    """建一个「独立身份」形态的 MCP 服务（旧库里还不存在这种形态，这里直接落库）。"""
    async with SessionLocal() as session:
        row = McpServer(
            id=f"mcp-{os.urandom(8).hex()}",
            name=name,
            slug=extra.pop("slug", "identity-service"),
            source_kind="manual",
            transport="http",
            url=extra.pop("url", "https://memora.example.test/mcp/agent"),
            env_encrypted={},
            headers_encrypted={},
            enabled=True,
            available=True,
            owner_id=extra.pop("owner_id", None),
            auth_mode="identity",
            auth_schema=extra.pop("auth_schema", {"kind": "http_bearer"}),
            binding_policy=extra.pop("binding_policy", "reusable"),
            endpoint_revision=1,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return {"id": row.id, "owner_id": row.owner_id}


async def _make_agent(owner_id: str | None, name: str = "身份智能体") -> str:
    async with SessionLocal() as session:
        profile = AgentProfile(
            name=name, type_id="custom-cli", owner_id=owner_id, memory_provider="basic_memory"
        )
        session.add(profile)
        await session.commit()
        await session.refresh(profile)
        return profile.id


def _proof(subject: str = "PA", instance: str = "https://memora.example.test") -> identities.IdentityProof:
    return identities.IdentityProof(
        instance_key=instance,
        subject_key=subject,
        endpoint_revision=1,
        verified_at=datetime.now(timezone.utc),
        projects=(
            identities.IdentityProject(
                id=subject, name="研究私有库", visibility="agent_private", access="delete"
            ),
        ),
    )


async def _verifier(subject: str = "PA", instance: str = "https://memora.example.test"):
    async def verify(**_kwargs) -> identities.IdentityProof:
        return _proof(subject, instance)

    return verify


#: 「调用方没传核验器」的哨兵：``None`` 表示**显式**不核验。
_UNSET = object()


async def _create(
    session,
    *,
    owner_id,
    server_id: str,
    token: str = TOKEN_A1,
    label: str = "首枚凭据",
    name: str = "研究助手",
    verifier=_UNSET,
    expires_at=None,
):
    if verifier is _UNSET:
        verifier = await _verifier()
    return await identities.create_identity(
        session,
        owner_id=owner_id,
        server_id=server_id,
        expected_endpoint_revision=1,
        name=name,
        label=label,
        token=token,
        expires_at=expires_at,
        verifier=verifier,
    )


# --- 正常路径 -----------------------------------------------------------------


async def test_create_identity_writes_first_credential(auth_client: httpx.AsyncClient):
    user = await register_user(auth_client, "identity-owner")
    owner_id = user["user"]["id"]
    service = await _make_identity_service(auth_client, user["access_token"], owner_id=owner_id)

    async with SessionLocal() as session:
        identity = await _create(session, owner_id=owner_id, server_id=service["id"])
        await session.commit()
        identity_id = identity.id

    async with SessionLocal() as session:
        stored = await session.get(McpIdentity, identity_id)
        assert stored is not None
        assert stored.name == "研究助手"
        assert stored.subject_key == "PA"
        assert stored.instance_key == "https://memora.example.test"
        assert stored.version == 1
        assert stored.enabled is True
        credentials = (
            await session.execute(
                select(McpIdentityCredential).where(
                    McpIdentityCredential.identity_id == identity_id
                )
            )
        ).scalars().all()
        assert len(credentials) == 1
        assert credentials[0].status == "active"
        assert credentials[0].label == "首枚凭据"
        # 库里存的是密文。
        assert credentials[0].secret_encrypted != TOKEN_A1
        assert decrypt(credentials[0].secret_encrypted) == TOKEN_A1


async def test_create_identity_without_verifier_is_unverified(auth_client: httpx.AsyncClient):
    """没有核验器的手建服务：只校验配置格式，主体与核验时间留空。"""
    user = await register_user(auth_client, "identity-unverified")
    owner_id = user["user"]["id"]
    service = await _make_identity_service(auth_client, user["access_token"], owner_id=owner_id)

    async with SessionLocal() as session:
        identity = await _create(
            session, owner_id=owner_id, server_id=service["id"], verifier=None
        )
        await session.commit()
        identity_id = identity.id

    async with SessionLocal() as session:
        stored = await session.get(McpIdentity, identity_id)
        assert stored is not None
        assert stored.subject_key is None
        credentials = (
            await session.execute(
                select(McpIdentityCredential).where(
                    McpIdentityCredential.identity_id == identity_id
                )
            )
        ).scalars().all()
        assert credentials[0].verified_at is None


async def test_service_requiring_verification_fails_without_verifier(
    auth_client: httpx.AsyncClient,
):
    """声明了必须核验主体却没有核验器：必须失败，不能建「未核实」的身份。"""
    user = await register_user(auth_client, "identity-requires")
    owner_id = user["user"]["id"]
    service = await _make_identity_service(
        auth_client,
        user["access_token"],
        owner_id=owner_id,
        auth_schema={"kind": "http_bearer", "verification": "required"},
    )
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await _create(
                session, owner_id=owner_id, server_id=service["id"], verifier=None
            )
        assert excinfo.value.status_code == 422


# --- 原子性 -------------------------------------------------------------------


async def test_create_is_atomic(auth_client: httpx.AsyncClient, monkeypatch):
    """第一次 flush 之后注入失败：身份与凭据**同存同失**。"""
    user = await register_user(auth_client, "identity-atomic")
    owner_id = user["user"]["id"]
    service = await _make_identity_service(auth_client, user["access_token"], owner_id=owner_id)

    original = identities.McpIdentityCredential
    state = {"calls": 0}

    def _boom(*args, **kwargs):
        state["calls"] += 1
        raise RuntimeError("注入的故障")

    monkeypatch.setattr(identities, "McpIdentityCredential", _boom)
    async with SessionLocal() as session:
        with pytest.raises(RuntimeError):
            await _create(session, owner_id=owner_id, server_id=service["id"])
        await session.rollback()
    monkeypatch.setattr(identities, "McpIdentityCredential", original)

    # 独立会话复查：一条都没留下。
    async with SessionLocal() as session:
        identities_rows = (
            await session.execute(select(McpIdentity).where(McpIdentity.mcp_server_id == service["id"]))
        ).scalars().all()
        credential_rows = (
            await session.execute(select(McpIdentityCredential))
        ).scalars().all()
    assert identities_rows == []
    assert credential_rows == []


async def test_distinct_tokens_same_subject_is_rejected(auth_client: httpx.AsyncClient):
    """同一个主体（同服务实例 + 同一私有项目）只能有一个身份。"""
    user = await register_user(auth_client, "identity-same-subject")
    owner_id = user["user"]["id"]
    service = await _make_identity_service(auth_client, user["access_token"], owner_id=owner_id)

    async with SessionLocal() as session:
        await _create(session, owner_id=owner_id, server_id=service["id"], token=TOKEN_A1)
        await session.commit()

    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await _create(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                token=TOKEN_A2,
                label="第二枚",
                name="研究助手二",
            )
        assert excinfo.value.status_code == 409
        # 错误消息里不能带 SQL 参数或原始令牌。
        assert TOKEN_A2 not in str(excinfo.value)

    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(McpIdentity).where(McpIdentity.mcp_server_id == service["id"])
            )
        ).scalars().all()
        credentials = (await session.execute(select(McpIdentityCredential))).scalars().all()
    assert len(rows) == 1
    assert len(credentials) == 1


# --- 归属 ---------------------------------------------------------------------


async def test_wrong_parent_and_owner(auth_client: httpx.AsyncClient):
    """交叉替换服务 / 身份 / 凭据 id（含管理员）一律 404。"""
    admin = await register_user(auth_client, "identity-admin")
    owner = await register_user(auth_client, "identity-owner2")
    other = await register_user(auth_client, "identity-other")
    owner_id = owner["user"]["id"]
    other_id = other["user"]["id"]

    service = await _make_identity_service(
        auth_client, owner["access_token"], owner_id=owner_id, slug="svc-owner"
    )
    other_service = await _make_identity_service(
        auth_client, other["access_token"], owner_id=other_id, slug="svc-other"
    )
    async with SessionLocal() as session:
        identity = await _create(session, owner_id=owner_id, server_id=service["id"])
        await session.commit()
        identity_id = identity.id
        credential = (
            await session.execute(
                select(McpIdentityCredential).where(
                    McpIdentityCredential.identity_id == identity_id
                )
            )
        ).scalars().first()
        credential_id = credential.id

    # 别人的服务 + 本人的身份 → 404
    with pytest.raises(McpError) as excinfo:
        async with SessionLocal() as session:
            await identities.load_identity(session, owner_id, other_service["id"], identity_id)
    assert excinfo.value.status_code == 404

    # 别人的归属 → 404（管理员也不例外）
    for actor in (other["user"]["id"], admin["user"]["id"]):
        with pytest.raises(McpError) as excinfo:
            async with SessionLocal() as session:
                await identities.load_identity(session, actor, service["id"], identity_id)
        assert excinfo.value.status_code == 404

    # 凭据不属于该身份 → 404
    with pytest.raises(McpError) as excinfo:
        async with SessionLocal() as session:
            loaded = await identities.load_identity(session, owner_id, service["id"], identity_id)
            await identities.load_credential(session, loaded, "cred-does-not-exist")
    assert excinfo.value.status_code == 404


# --- 读模型 -------------------------------------------------------------------


async def test_no_secret_in_read_models(auth_client: httpx.AsyncClient, monkeypatch):
    """列表与凭据投影阶段**不许解密**：一旦调用就失败。"""

    def _boom(*_args, **_kwargs):
        raise AssertionError("读模型阶段不允许解密凭据")

    monkeypatch.setattr("app.security.decrypt", _boom)
    monkeypatch.setattr("app.runtime.mcp_common.decrypt", _boom, raising=False)

    user = await register_user(auth_client, "identity-readonly")
    owner_id = user["user"]["id"]
    service = await _make_identity_service(auth_client, user["access_token"], owner_id=owner_id)
    async with SessionLocal() as session:
        await _create(session, owner_id=owner_id, server_id=service["id"])
        await session.commit()

    async with SessionLocal() as session:
        rows = await identities.list_identities(session, owner_id, service["id"])
        assert len(rows) == 1
        loaded = rows[0]
        credentials = await identities.list_credentials(session, loaded)
        assert len(credentials) == 1
        view = identities.credential_view(credentials[0])
        assert view["mask"] == "••••••••"
        assert TOKEN_A1 not in str(view)


# --- 输入校验 -----------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_token",
    ["", "   ", "Bearer abc", "Bearer  abc", "tok…1234", "tok•1234", "tok\n1234"],
)
async def test_invalid_tokens_are_rejected_before_writing(
    auth_client: httpx.AsyncClient, bad_token: str
):
    user = await register_user(auth_client, "identity-badtoken")
    owner_id = user["user"]["id"]
    service = await _make_identity_service(auth_client, user["access_token"], owner_id=owner_id)
    async with SessionLocal() as session:
        with pytest.raises(McpError):
            await _create(session, owner_id=owner_id, server_id=service["id"], token=bad_token)
        await session.rollback()
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(McpIdentity).where(McpIdentity.mcp_server_id == service["id"])
            )
        ).scalars().all()
    assert rows == []


async def test_blank_name_and_expired_time_are_rejected(auth_client: httpx.AsyncClient):
    user = await register_user(auth_client, "identity-badmeta")
    owner_id = user["user"]["id"]
    service = await _make_identity_service(auth_client, user["access_token"], owner_id=owner_id)
    async with SessionLocal() as session:
        with pytest.raises(McpError):
            await _create(session, owner_id=owner_id, server_id=service["id"], name="   ")
        with pytest.raises(McpError):
            await _create(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            )
        with pytest.raises(McpError):
            await _create(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                expires_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
        await session.rollback()


# --- 更新与删除 ---------------------------------------------------------------


async def test_update_and_delete_identity(auth_client: httpx.AsyncClient):
    user = await register_user(auth_client, "identity-lifecycle")
    owner_id = user["user"]["id"]
    service = await _make_identity_service(auth_client, user["access_token"], owner_id=owner_id)
    async with SessionLocal() as session:
        identity = await _create(session, owner_id=owner_id, server_id=service["id"])
        await session.commit()
        identity_id = identity.id

    # 改名：版本 +1。
    async with SessionLocal() as session:
        updated = await identities.update_identity(
            session, owner_id, service["id"], identity_id, version=1, name="改过的名字"
        )
        await session.commit()
        assert updated.name == "改过的名字"
        assert updated.version == 2

    # 旧版本再改一次 → 409。
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await identities.update_identity(
                session, owner_id, service["id"], identity_id, version=1, name="再来一次"
            )
        assert excinfo.value.status_code == 409

    # 被占用（含已软删的智能体）→ 409。
    agent_id = await _make_agent(owner_id)
    async with SessionLocal() as session:
        session.add(
            AgentMcpServer(
                agent_profile_id=agent_id,
                mcp_server_id=service["id"],
                position=0,
                identity_id=identity_id,
                exclusive=False,
            )
        )
        await session.commit()
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await identities.delete_identity(
                session, owner_id, service["id"], identity_id, version=2
            )
        assert excinfo.value.status_code == 409

    # 解除占用后删除：凭据退役、密文清空、身份软删。
    async with SessionLocal() as session:
        link = (
            await session.execute(
                select(AgentMcpServer).where(
                    AgentMcpServer.agent_profile_id == agent_id,
                    AgentMcpServer.mcp_server_id == service["id"],
                )
            )
        ).scalars().first()
        assert link is not None
        await session.delete(link)
        await session.commit()
    async with SessionLocal() as session:
        await identities.delete_identity(
            session, owner_id, service["id"], identity_id, version=2
        )
        await session.commit()
    async with SessionLocal() as session:
        stored = await session.get(McpIdentity, identity_id)
        assert stored is not None and stored.deleted_at is not None
        credential = (
            await session.execute(
                select(McpIdentityCredential).where(
                    McpIdentityCredential.identity_id == identity_id
                )
            )
        ).scalars().first()
        assert credential is not None
        assert credential.status == "retired"
        assert credential.secret_encrypted is None
        assert credential.retired_at is not None


# --- 地址规范化 ---------------------------------------------------------------


def test_normalize_endpoint_rules():
    normalized, origin = normalize_endpoint("https://Memora.Example.test/mcp/agent/")
    assert normalized == "https://memora.example.test/mcp/agent"
    assert origin == "https://memora.example.test"
    # 默认端口去掉
    assert normalize_endpoint("https://a.test:443/x")[1] == "https://a.test"
    # 回环允许 http
    assert normalize_endpoint("http://127.0.0.1:8080/mcp")[1] == "http://127.0.0.1:8080"
    # 以下都必须拒绝
    for bad in (
        "https://user:pw@a.test/mcp",
        "https://a.test/mcp?x=1",
        "https://a.test/mcp#frag",
        "http://a.test/mcp",
        "https://a.test:99999/mcp",
        "ftp://a.test/mcp",
        "https://a.test/../etc",
    ):
        with pytest.raises(McpError):
            normalize_endpoint(bad)
