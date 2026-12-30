"""T08：内核账号池管理员接口（轮询配置 / 排序 / 冻结解冻 / 启停 / 删除保护 / 权限）。

用注册的假适配器 + 管理员/普通成员双身份验证接口契约。
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import httpx
import pytest_asyncio

from app.agents.base import (
    AccountMount,
    AgentContext,
    AgentDefinition,
    AuthStatus,
    Invocation,
    Runtime,
    RuntimeAccount,
)
from app.agents.registry import register_instance, unregister
from app.db import SessionLocal
from app.main import app
from app.models import (
    KernelCredentialLease,
    KernelCredentialMember,
    utcnow,
)
from app.runtime import credential_broker
from app.schemas import KernelAccountPoolUpdate
from app.settings import get_settings
from db_reset import reset_database

FAKE_ID = "fake-pool-api"


class _Provider:
    def list_accounts(self) -> list[RuntimeAccount]:
        return [
            RuntimeAccount(id="a1", label="#1", active=True),
            RuntimeAccount(id="a2", label="#2"),
        ]

    def materialize(self, account_id, *, run_dir: Path, home_dir: Path | None) -> AccountMount:
        return AccountMount(env={"FAKE_SLOT": account_id}, base_sha256="x")

    def capture(self, account_id, *, run_dir, home_dir, base_sha256) -> None:
        return None

    def classify_failure(self, text, *, status_code=None):
        return None


_PROVIDER = _Provider()


class _FakeAgent(AgentDefinition):
    id = FAKE_ID
    name = "假池接口内核"
    runtime = Runtime.CLI

    def build_invocation(self, ctx: AgentContext) -> Invocation:  # pragma: no cover
        raise NotImplementedError

    def parse_line(self, line, run):  # pragma: no cover
        return iter(())

    def auth_status(self) -> AuthStatus:
        return AuthStatus(
            required=True,
            logged_in=True,
            detail="演示",
            account="#1",
            accounts=_PROVIDER.list_accounts(),
        )

    def activate_account(self, account_id: str) -> None:
        if account_id not in {"a1", "a2"}:
            raise KeyError(account_id)

    def remove_account(self, account_id: str) -> None:
        if account_id not in {"a1", "a2"}:
            raise KeyError(account_id)

    def account_provider(self):
        return _PROVIDER


@pytest_asyncio.fixture
async def client(monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_enabled", True)
    await reset_database()
    register_instance(_FakeAgent())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    unregister(FAKE_ID)


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(c: httpx.AsyncClient, username: str) -> dict:
    resp = await c.post(
        "/api/auth/register", json={"username": username, "password": "password-123"}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _admin_and_member(c: httpx.AsyncClient) -> tuple[str, str]:
    admin = await _register(c, "root")
    member = await _register(c, "alice")
    return admin["access_token"], member["access_token"]


async def _enable_pool() -> None:
    async with SessionLocal() as session:
        await credential_broker.save_pool_config(
            session,
            FAKE_ID,
            KernelAccountPoolUpdate(enabled=True, max_concurrent_per_member=3),
        )


async def test_pool_config_validation_and_roundtrip(client):
    admin, _ = await _admin_and_member(client)

    bad = await client.put(
        f"/api/runtimes/{FAKE_ID}/account-pool",
        json={"enabled": True, "max_concurrent_per_member": 0},
        headers=_auth(admin),
    )
    assert bad.status_code == 422

    bad2 = await client.put(
        f"/api/runtimes/{FAKE_ID}/account-pool",
        json={"enabled": True, "freeze_seconds": 10},
        headers=_auth(admin),
    )
    assert bad2.status_code == 422

    saved = await client.put(
        f"/api/runtimes/{FAKE_ID}/account-pool",
        json={"enabled": True, "max_concurrent_per_member": 2, "freeze_seconds": 3600},
        headers=_auth(admin),
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["max_concurrent_per_member"] == 2
    assert saved.json()["freeze_seconds"] == 3600

    got = await client.get(f"/api/runtimes/{FAKE_ID}/account-pool", headers=_auth(admin))
    assert got.status_code == 200
    assert got.json()["enabled"] is True


async def test_reorder_then_auth_returns_sorted(client):
    admin, _ = await _admin_and_member(client)
    await _enable_pool()

    resp = await client.put(
        f"/api/runtimes/{FAKE_ID}/accounts/order",
        json={"account_ids": ["a2", "a1"]},
        headers=_auth(admin),
    )
    assert resp.status_code == 200, resp.text
    accounts = resp.json()["accounts"]
    assert [item["id"] for item in accounts] == ["a2", "a1"]
    assert [item["sort_order"] for item in accounts] == [0, 1]

    auth = await client.get(f"/api/runtimes/{FAKE_ID}/auth", headers=_auth(admin))
    assert auth.status_code == 200
    assert [item["id"] for item in auth.json()["accounts"]] == ["a2", "a1"]


async def test_freeze_and_unfreeze_keep_order(client):
    admin, _ = await _admin_and_member(client)
    await _enable_pool()

    froze = await client.post(
        f"/api/runtimes/{FAKE_ID}/accounts/a2/freeze",
        json={"reason": "测试手动冻结"},
        headers=_auth(admin),
    )
    assert froze.status_code == 200, froze.text
    a2 = next(a for a in froze.json()["accounts"] if a["id"] == "a2")
    assert a2["status"] == "frozen" and a2["frozen_until"]

    unfroze = await client.post(
        f"/api/runtimes/{FAKE_ID}/accounts/a2/unfreeze", headers=_auth(admin)
    )
    assert unfroze.status_code == 200, unfroze.text
    a2 = next(a for a in unfroze.json()["accounts"] if a["id"] == "a2")
    assert a2["status"] == "ready" and a2["frozen_until"] is None
    assert a2["sort_order"] == 1


async def test_member_cannot_write_and_auth_hides_accounts(client):
    admin, member = await _admin_and_member(client)
    await _enable_pool()

    for method, path, body in [
        ("put", f"/api/runtimes/{FAKE_ID}/account-pool", {"enabled": True}),
        ("put", f"/api/runtimes/{FAKE_ID}/accounts/order", {"account_ids": ["a1"]}),
        ("post", f"/api/runtimes/{FAKE_ID}/accounts/a1/freeze", {}),
        ("post", f"/api/runtimes/{FAKE_ID}/accounts/a1/unfreeze", {}),
        ("patch", f"/api/runtimes/{FAKE_ID}/accounts/a1", {"enabled": False}),
    ]:
        resp = await getattr(client, method)(path, json=body, headers=_auth(member))
        assert resp.status_code == 403, (method, path, resp.status_code, resp.text)

    auth = await client.get(f"/api/runtimes/{FAKE_ID}/auth", headers=_auth(member))
    assert auth.status_code == 200
    data = auth.json()
    assert data["accounts"] is None
    assert data["pool"] is None


async def test_delete_account_blocked_by_active_lease(client):
    admin, _ = await _admin_and_member(client)
    await _enable_pool()

    async with SessionLocal() as session:
        await credential_broker.sync_and_list_members(
            session, FAKE_ID, _PROVIDER.list_accounts()
        )
        from sqlalchemy import select

        member = (
            await session.execute(
                select(KernelCredentialMember).where(
                    KernelCredentialMember.type_id == FAKE_ID,
                    KernelCredentialMember.slot_ref == "a1",
                )
            )
        ).scalars().first()
        assert member is not None
        session.add(
            KernelCredentialLease(
                run_id="active-run",
                type_id=FAKE_ID,
                member_id=member.id,
                expires_at=utcnow() + timedelta(minutes=30),
            )
        )
        await session.commit()

    resp = await client.delete(
        f"/api/runtimes/{FAKE_ID}/accounts/a1", headers=_auth(admin)
    )
    assert resp.status_code == 409
