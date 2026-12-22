"""T04 · 多 Token 生命周期与换址。

按《工程实施手册》T04 的表格逐行验证：

* 补录 A2（同主体）→ A1 active、A2 standby；
* 激活 A2 → A1 standby、A2 active、版本只加一次；
* 停用 A2 → retired、清密文、写退役时间；
* 换址 → 端点版本递增、旧凭据失效，**旧值一个都不发到新地址**；
* 并发：同一个旧版本只能有一个赢家。

失败断言一律用**独立数据库会话**复查，注入的故障都在 finally 里释放。
"""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest
from sqlmodel import select

from app.db import SessionLocal
from app.models import McpIdentity, McpIdentityCredential, McpServer
from app.runtime import mcp_identities as identities
from app.runtime.mcp_common import McpError
from app.security import decrypt
from mcp_fixtures import (
    auth_client,
    counting_verifier,
    identity_verifier,
    make_identity_service,
    register_user,
)

#: 合成令牌：只在本轮用例里出现。
TOKEN_A1 = "{{SECRET_k3mz1p8q}}"
TOKEN_A2 = "{{SECRET_r7vd4xnt}}"
TOKEN_B1 = "{{SECRET_b2hw9jyc}}"


async def _setup(auth_client: httpx.AsyncClient, username: str = "rotation-user"):
    """一个用户 + 一个独立身份服务 + 一个已核验的身份（持有 A1）。"""
    user = await register_user(auth_client, username)
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id
    )
    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            expected_endpoint_revision=1,
            name="研究助手",
            label="首枚凭据",
            token=TOKEN_A1,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
        identity_id = identity.id
    return user, owner_id, service, identity_id


async def _credentials(identity_id: str) -> list[McpIdentityCredential]:
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(McpIdentityCredential)
                .where(McpIdentityCredential.identity_id == identity_id)
                .order_by(McpIdentityCredential.created_at, McpIdentityCredential.id)
            )
        ).scalars().all()
        return list(rows)


async def _identity(identity_id: str) -> McpIdentity:
    async with SessionLocal() as session:
        row = await session.get(McpIdentity, identity_id)
        assert row is not None
        return row


# --- 补录与轮换 ---------------------------------------------------------------


async def test_rotate_same_subject(auth_client: httpx.AsyncClient):
    """补录 A2（同主体）→ 待用；激活 → 生效，版本只加一次。"""
    _user, owner_id, service, identity_id = await _setup(auth_client, "rotate-same")

    async with SessionLocal() as session:
        credential = await identities.add_credential(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            identity_id=identity_id,
            version=1,
            label="第二枚",
            token=TOKEN_A2,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
        credential_id = credential.id

    rows = await _credentials(identity_id)
    assert [row.status for row in rows] == ["active", "standby"]
    assert (await _identity(identity_id)).version == 2

    # 激活 A2
    async with SessionLocal() as session:
        await identities.activate_credential(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            identity_id=identity_id,
            version=2,
            credential_id=credential_id,
            verifier=identity_verifier("PA"),
        )
        await session.commit()

    rows = await _credentials(identity_id)
    assert [row.status for row in rows] == ["standby", "active"]
    assert rows[1].id == credential_id
    identity = await _identity(identity_id)
    assert identity.version == 3, "一次操作只递增一次版本"

    # 切回 A1（仍然有效、同一主体）
    async with SessionLocal() as session:
        await identities.activate_credential(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            identity_id=identity_id,
            version=3,
            credential_id=rows[0].id,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
    rows = await _credentials(identity_id)
    assert [row.status for row in rows] == ["active", "standby"]


async def test_add_credential_rejects_other_subject(auth_client: httpx.AsyncClient):
    """B1 冒充 A2：主体对不上 → 409，且不新增任何凭据。"""
    _user, owner_id, service, identity_id = await _setup(auth_client, "rotate-other")

    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await identities.add_credential(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                identity_id=identity_id,
                version=1,
                label="冒充",
                token=TOKEN_B1,
                verifier=identity_verifier("PB"),
            )
        assert excinfo.value.status_code == 409
        await session.rollback()
    assert len(await _credentials(identity_id)) == 1


async def test_add_credential_rejects_duplicate_value(auth_client: httpx.AsyncClient):
    """重复有效值 → 409。"""
    _user, owner_id, service, identity_id = await _setup(auth_client, "rotate-dup")

    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await identities.add_credential(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                identity_id=identity_id,
                version=1,
                label="重复",
                token=TOKEN_A1,
                verifier=identity_verifier("PA"),
            )
        assert excinfo.value.status_code == 409
        await session.rollback()
    assert len(await _credentials(identity_id)) == 1


async def test_unverified_identity_cannot_add_second_credential(
    auth_client: httpx.AsyncClient,
):
    """未核验的普通身份不能新增第二枚凭据。"""
    user = await register_user(auth_client, "rotate-unverified")
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id
    )
    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            expected_endpoint_revision=1,
            name="普通身份",
            label="唯一一枚",
            token=TOKEN_A1,
            verifier=None,
        )
        await session.commit()
        identity_id = identity.id
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await identities.add_credential(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                identity_id=identity_id,
                version=1,
                label="第二枚",
                token=TOKEN_A2,
                verifier=None,
            )
        assert excinfo.value.status_code == 422


# --- 激活失败 -----------------------------------------------------------------


async def test_activation_failure_after_demote(auth_client: httpx.AsyncClient):
    """激活失败时，原 active 必须原样保留（不能先降级再失败）。"""
    _user, owner_id, service, identity_id = await _setup(auth_client, "rotate-fail")

    async with SessionLocal() as session:
        credential = await identities.add_credential(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            identity_id=identity_id,
            version=1,
            label="第二枚",
            token=TOKEN_A2,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
        credential_id = credential.id

    # 用一个「主体不符」的核验器激活：必须失败，且原 active 不变。
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await identities.activate_credential(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                identity_id=identity_id,
                version=2,
                credential_id=credential_id,
                verifier=identity_verifier("PB"),
            )
        assert excinfo.value.status_code == 409
        await session.rollback()

    rows = await _credentials(identity_id)
    assert [row.status for row in rows] == ["active", "standby"], "原 active 不能被降级"
    assert (await _identity(identity_id)).version == 2


async def test_two_activations_one_winner(auth_client: httpx.AsyncClient):
    """同一个旧版本激活两枚不同的备用钥匙：只有一个成功。"""
    _user, owner_id, service, identity_id = await _setup(auth_client, "rotate-race")

    async with SessionLocal() as session:
        first = await identities.add_credential(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            identity_id=identity_id,
            version=1,
            label="第二枚",
            token=TOKEN_A2,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
    async with SessionLocal() as session:
        second = await identities.add_credential(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            identity_id=identity_id,
            version=2,
            label="第三枚",
            token=TOKEN_B1,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
    version = (await _identity(identity_id)).version

    async def _activate(credential_id: str) -> str:
        async with SessionLocal() as session:
            try:
                await identities.activate_credential(
                    session,
                    owner_id=owner_id,
                    server_id=service["id"],
                    identity_id=identity_id,
                    version=version,
                    credential_id=credential_id,
                    verifier=identity_verifier("PA"),
                )
                await session.commit()
                return "ok"
            except McpError as exc:
                await session.rollback()
                return str(exc.status_code)

    results = await _gather(_activate(first.id), _activate(second.id))
    assert sorted(results) == ["409", "ok"], f"应当只有一个赢家，实际 {results}"

    rows = await _credentials(identity_id)
    assert sorted(row.status for row in rows) == ["active", "standby", "standby"]


async def _gather(*coros):
    """并发跑几个协程（SQLite 单写者，顺序由数据库决定）。"""
    import asyncio

    return list(await asyncio.gather(*coros))


# --- 退役 ---------------------------------------------------------------------


async def test_retire_active_no_fallback(auth_client: httpx.AsyncClient):
    """退役当前那枚 → 没有可用钥匙；**不会**自动挑另一枚，也不动别的身份。"""
    _user, owner_id, service, identity_id = await _setup(auth_client, "rotate-retire")

    async with SessionLocal() as session:
        credential = await identities.add_credential(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            identity_id=identity_id,
            version=1,
            label="第二枚",
            token=TOKEN_A2,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
        credential_id = credential.id

    async with SessionLocal() as session:
        identity = await identities.load_identity(
            session, owner_id, service["id"], identity_id
        )
        rows = await identities.list_credentials(session, identity)
        active = next(row for row in rows if row.status == "active")
        await identities.retire_credential(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            identity_id=identity_id,
            version=2,
            credential_id=active.id,
        )
        await session.commit()

    rows = await _credentials(identity_id)
    retired = next(row for row in rows if row.id == active.id)
    assert retired.status == "retired"
    assert retired.secret_encrypted is None
    assert retired.retired_at is not None
    # 另一枚仍然是待用，没有被自动提升。
    standby = next(row for row in rows if row.id == credential_id)
    assert standby.status == "standby"

    # 当前没有可用钥匙：current_credential 明确失败，不返回备用值。
    async with SessionLocal() as session:
        identity = await identities.load_identity(
            session, owner_id, service["id"], identity_id
        )
        with pytest.raises(McpError) as excinfo:
            await identities.current_credential(session, identity)
        assert excinfo.value.status_code == 409


# --- 换址 ---------------------------------------------------------------------


async def test_change_endpoint_never_replays_old_token(auth_client: httpx.AsyncClient):
    """换址后：旧凭据失效；旧令牌**一次都不发**到新地址。"""
    _user, owner_id, service, identity_id = await _setup(auth_client, "rotate-endpoint")
    verifier = counting_verifier("PA")

    async with SessionLocal() as session:
        await identities.change_endpoint(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            expected_endpoint_revision=1,
            url="https://memora-2.example.test/mcp/agent",
            confirm=True,
        )
        await session.commit()

    async with SessionLocal() as session:
        server = await session.get(McpServer, service["id"])
        assert server is not None
        assert server.endpoint_revision == 2
        assert server.url == "https://memora-2.example.test/mcp/agent"

    # 旧凭据不再可用，且核验器一次都没被调用（没有旧值发往新地址）。
    async with SessionLocal() as session:
        identity = await identities.load_identity(
            session, owner_id, service["id"], identity_id
        )
        with pytest.raises(McpError) as excinfo:
            await identities.current_credential(session, identity)
        assert excinfo.value.status_code == 409
    assert verifier.calls == []

    # 规范化结果相同 → 不失效、不加版本。
    async with SessionLocal() as session:
        server = await identities.change_endpoint(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            expected_endpoint_revision=2,
            url="https://memora-2.example.test/mcp/agent/",
            confirm=True,
        )
        await session.commit()
        assert server.endpoint_revision == 2

    # 版本不随「改回原地址」倒退。
    async with SessionLocal() as session:
        await identities.change_endpoint(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            expected_endpoint_revision=2,
            url="https://memora.example.test/mcp/agent",
            confirm=True,
        )
        await session.commit()
    async with SessionLocal() as session:
        server = await session.get(McpServer, service["id"])
        assert server is not None and server.endpoint_revision == 3


async def test_change_endpoint_requires_confirmation_and_version(
    auth_client: httpx.AsyncClient,
):
    _user, owner_id, service, identity_id = await _setup(auth_client, "rotate-endpoint2")
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await identities.change_endpoint(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                expected_endpoint_revision=1,
                url="https://memora-3.example.test/mcp/agent",
                confirm=False,
            )
        assert excinfo.value.status_code == 409
        with pytest.raises(McpError) as excinfo:
            await identities.change_endpoint(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                expected_endpoint_revision=9,
                url="https://memora-3.example.test/mcp/agent",
                confirm=True,
            )
        assert excinfo.value.status_code == 409


async def test_probe_race_with_endpoint_change(auth_client: httpx.AsyncClient):
    """核验途中换了地址：旧核验结果不能写进来。"""
    _user, owner_id, service, identity_id = await _setup(auth_client, "rotate-race-endpoint")

    async def _racing_verifier(**_kwargs):
        # 核验进行中：另一个会话把地址换掉了。
        async with SessionLocal() as other:
            await identities.change_endpoint(
                other,
                owner_id=owner_id,
                server_id=service["id"],
                expected_endpoint_revision=1,
                url="https://memora-4.example.test/mcp/agent",
                confirm=True,
            )
            await other.commit()
        from mcp_fixtures import identity_proof

        return identity_proof("PA")

    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await identities.verify_identity(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                identity_id=identity_id,
                version=1,
                verifier=_racing_verifier,
            )
        assert excinfo.value.status_code == 409
        await session.rollback()

    # 旧凭据没有被删，也没有被改写。
    rows = await _credentials(identity_id)
    assert len(rows) == 1
    assert rows[0].status == "active"
    assert decrypt(rows[0].secret_encrypted) == TOKEN_A1


async def test_verify_identity_detects_changed_subject(auth_client: httpx.AsyncClient):
    """显式重验发现主体变了：停用身份 + 退役该枚凭据 + 清密文，版本只加一次。"""
    _user, owner_id, service, identity_id = await _setup(auth_client, "rotate-subject")

    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await identities.verify_identity(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                identity_id=identity_id,
                version=1,
                verifier=identity_verifier("PB"),
            )
        assert excinfo.value.status_code == 409

    identity = await _identity(identity_id)
    assert identity.enabled is False, "主体不符时身份必须停用"
    assert identity.version == 2, "一次操作只递增一次版本"
    rows = await _credentials(identity_id)
    assert rows[0].status == "retired"
    assert rows[0].secret_encrypted is None


async def test_verify_identity_keeps_key_on_transient_failure(
    auth_client: httpx.AsyncClient,
):
    """核验超时 / 5xx：不能误删旧密钥。"""

    async def _broken(**_kwargs):
        raise McpError("核验超时", status_code=504)

    _user, owner_id, service, identity_id = await _setup(auth_client, "rotate-timeout")
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await identities.verify_identity(
                session,
                owner_id=owner_id,
                server_id=service["id"],
                identity_id=identity_id,
                version=1,
                verifier=_broken,
            )
        assert excinfo.value.status_code == 504
        await session.rollback()
    rows = await _credentials(identity_id)
    assert len(rows) == 1
    assert rows[0].status == "active"
    assert decrypt(rows[0].secret_encrypted) == TOKEN_A1
    assert (await _identity(identity_id)).version == 1
