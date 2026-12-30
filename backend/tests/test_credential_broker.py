"""T03：CredentialBroker 调度核心（粘性环形、队首、并发溢出、冻结/解冻、租约回收）。

用假 ``AccountProvider``（3 个槽位 #1/#2/#3）覆盖手册 T03 的全部用例。
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.agents.base import AccountMount, AgentDefinition, RuntimeAccount
from app.db import SessionLocal
from app.models import (
    Conversation,
    KernelCredentialLease,
    KernelCredentialMember,
    utcnow,
)
from app.runtime import credential_broker as broker
from app.runtime.accounts import AccountError
from app.schemas import KernelAccountPoolUpdate
from db_reset import reset_database

TYPE_ID = "demo-kernel"


class _FakeProvider:
    def __init__(self) -> None:
        self.accounts = [
            RuntimeAccount(id="a1", label="#1"),
            RuntimeAccount(id="a2", label="#2"),
            RuntimeAccount(id="a3", label="#3"),
        ]

    def list_accounts(self) -> list[RuntimeAccount]:
        return list(self.accounts)

    def materialize(self, account_id, *, run_dir: Path, home_dir: Path | None) -> AccountMount:
        return AccountMount(env={}, base_sha256="x")

    def capture(self, account_id, *, run_dir, home_dir, base_sha256) -> None:
        return None

    def classify_failure(self, text, *, status_code=None):
        return None


class _FakeAgent(AgentDefinition):
    id = TYPE_ID
    name = "假池内核"

    def __init__(self) -> None:
        self._provider = _FakeProvider()

    def build_invocation(self, ctx):  # type: ignore[override]
        raise NotImplementedError

    def parse_line(self, line, run):  # type: ignore[override]
        return iter(())

    def account_provider(self):
        return self._provider


def _definition():
    return _FakeAgent()


def _profile(account_id: str | None = None):
    return SimpleNamespace(account_id=account_id)


def _conversation(member_id: str | None = None) -> Conversation:
    return Conversation(agent_profile_id="agent-1", credential_member_id=member_id)


@pytest_asyncio.fixture(autouse=True)
async def _fresh_db():
    await reset_database()


async def _enable_pool(session, *, max_concurrent: int = 3, sticky: bool = True):
    await broker.save_pool_config(
        session,
        TYPE_ID,
        KernelAccountPoolUpdate(
            enabled=True,
            max_concurrent_per_member=max_concurrent,
            sticky=sticky,
        ),
    )


async def _member_id(session, slot_ref: str) -> str:
    row = await session.execute(
        select(KernelCredentialMember).where(
            KernelCredentialMember.type_id == TYPE_ID,
            KernelCredentialMember.slot_ref == slot_ref,
        )
    )
    member = row.scalars().first()
    assert member is not None
    return member.id


async def test_pool_disabled_returns_none():
    async with SessionLocal() as session:
        lease = await broker.acquire(
            session,
            definition=_definition(),
            gateway=None,
            profile=_profile(),
            conversation=None,
            run_id="r1",
        )
    assert lease is None


async def test_custom_gateway_skips_pool():
    async with SessionLocal() as session:
        await _enable_pool(session)
        lease = await broker.acquire(
            session,
            definition=_definition(),
            gateway=SimpleNamespace(kind="custom"),
            profile=_profile(),
            conversation=None,
            run_id="r1",
        )
    assert lease is None


async def test_reorder_then_new_session_picks_head():
    live = _definition().account_provider().list_accounts()
    async with SessionLocal() as session:
        await _enable_pool(session)
        await broker.reorder_members(session, TYPE_ID, ["a3", "a1", "a2"], live)
        lease = await broker.acquire(
            session,
            definition=_definition(),
            gateway=None,
            profile=_profile(),
            conversation=None,
            run_id="r1",
        )
    assert lease is not None
    assert lease.slot_ref == "a3", "新会话应从拖拽后的队首拿号"


async def test_concurrency_overflow():
    definition = _definition()
    async with SessionLocal() as session:
        await _enable_pool(session, max_concurrent=3)
        await session.commit()
        # 先对账入池
        await broker.sync_and_list_members(session, TYPE_ID, definition.account_provider().list_accounts())
        await broker.freeze_member(session, TYPE_ID, "a1")  # #1 冻结

        leases = []
        for i in range(4):
            lease = await broker.acquire(
                session,
                definition=definition,
                gateway=None,
                profile=_profile(),
                conversation=None,
                run_id=f"r{i}",
            )
            leases.append(lease)
        assert [lease.slot_ref for lease in leases[:3]] == ["a2", "a2", "a2"]
        assert leases[3].slot_ref == "a3"

        # 释放一条 #2 的租约后，新会话重新进入 #2
        await broker.release("r0")
        again = await broker.acquire(
            session,
            definition=definition,
            gateway=None,
            profile=_profile(),
            conversation=None,
            run_id="r9",
        )
        assert again.slot_ref == "a2"


async def test_sticky_ring_and_unfreeze_returns_queue():
    definition = _definition()
    async with SessionLocal() as session:
        await _enable_pool(session, max_concurrent=3)
        await broker.sync_and_list_members(session, TYPE_ID, definition.account_provider().list_accounts())
        m2 = await _member_id(session, "a2")

        await broker.freeze_member(session, TYPE_ID, "a1")  # #1 冻结
        conv = _conversation(m2)  # 老会话已绑定 #2

        lease = await broker.acquire(
            session, definition=definition, gateway=None, profile=_profile(),
            conversation=conv, run_id="r1",
        )
        assert lease.slot_ref == "a2"

        # 手动解冻 #1 回队列：老会话继续留在 #2，新会话取 #1
        await broker.unfreeze_member(session, TYPE_ID, "a1")
        lease2 = await broker.acquire(
            session, definition=definition, gateway=None, profile=_profile(),
            conversation=conv, run_id="r2",
        )
        assert lease2.slot_ref == "a2", "老会话不因 #1 解冻而跳回"

        new_lease = await broker.acquire(
            session, definition=definition, gateway=None, profile=_profile(),
            conversation=None, run_id="r3",
        )
        assert new_lease.slot_ref == "a1", "新会话直接用队首 #1"


async def test_ring_advances_on_freeze_and_wraps():
    definition = _definition()
    async with SessionLocal() as session:
        await _enable_pool(session, max_concurrent=3)
        await broker.sync_and_list_members(session, TYPE_ID, definition.account_provider().list_accounts())
        m2 = await _member_id(session, "a2")
        conv = _conversation(m2)

        await broker.freeze_member(session, TYPE_ID, "a2")
        lease = await broker.acquire(
            session, definition=definition, gateway=None, profile=_profile(),
            conversation=conv, run_id="r1",
        )
        assert lease.slot_ref == "a3", "#2 冻结后顺时针顺延到 #3"

        await broker.freeze_member(session, TYPE_ID, "a3")
        lease2 = await broker.acquire(
            session, definition=definition, gateway=None, profile=_profile(),
            conversation=conv, run_id="r2",
        )
        assert lease2.slot_ref == "a1", "#3 冻结后绕回 #1"


async def test_all_frozen_and_all_full_errors():
    definition = _definition()
    async with SessionLocal() as session:
        await _enable_pool(session, max_concurrent=1)
        await broker.sync_and_list_members(session, TYPE_ID, definition.account_provider().list_accounts())
        for slot in ("a1", "a2", "a3"):
            await broker.freeze_member(session, TYPE_ID, slot)
        with pytest.raises(AccountError) as frozen_exc:
            await broker.acquire(
                session, definition=definition, gateway=None, profile=_profile(),
                conversation=None, run_id="r0",
            )
        assert "已全部冻结" in str(frozen_exc.value)

    # 全部满载
    async with SessionLocal() as session:
        await _enable_pool(session, max_concurrent=1)
        for slot in ("a1", "a2", "a3"):
            await broker.unfreeze_member(session, TYPE_ID, slot)
        for i, slot in enumerate(("a1", "a2", "a3")):
            await broker.acquire(
                session, definition=definition, gateway=None, profile=_profile(),
                conversation=None, run_id=f"f{i}",
            )
        with pytest.raises(AccountError) as full_exc:
            await broker.acquire(
                session, definition=definition, gateway=None, profile=_profile(),
                conversation=None, run_id="f9",
            )
        assert "并发已满" in str(full_exc.value)


async def test_pinned_account_frozen_raises_without_switch():
    definition = _definition()
    async with SessionLocal() as session:
        await _enable_pool(session)
        await broker.sync_and_list_members(session, TYPE_ID, definition.account_provider().list_accounts())
        await broker.freeze_member(session, TYPE_ID, "a1")
        with pytest.raises(AccountError) as exc:
            await broker.acquire(
                session, definition=definition, gateway=None,
                profile=_profile(account_id="a1"), conversation=None, run_id="r1",
            )
        assert "冻结" in str(exc.value)


async def test_expired_lease_is_reclaimed():
    definition = _definition()
    async with SessionLocal() as session:
        await _enable_pool(session, max_concurrent=1)
        await broker.sync_and_list_members(session, TYPE_ID, definition.account_provider().list_accounts())
        m1 = await _member_id(session, "a1")
        # 插入一条过期僵死租约占住 #1
        session.add(
            KernelCredentialLease(
                run_id="stale",
                type_id=TYPE_ID,
                member_id=m1,
                expires_at=utcnow() - timedelta(minutes=5),
            )
        )
        await session.commit()

        lease = await broker.acquire(
            session, definition=definition, gateway=None, profile=_profile(),
            conversation=None, run_id="r1",
        )
        assert lease.slot_ref == "a1"


async def test_acquire_uses_timeout_ttl_and_does_not_commit_caller_session():
    definition = _definition()
    async with SessionLocal() as session:
        await _enable_pool(session, max_concurrent=2)
        await broker.sync_and_list_members(
            session, TYPE_ID, definition.account_provider().list_accounts()
        )
        # 在调用方主事务上挂一条未提交的变更（不提前 flush 占住写锁，与线上 _prepare_reserved 一致）
        pool_row = await session.get(broker.KernelCredentialPool, TYPE_ID)
        assert pool_row is not None
        original_max = pool_row.max_concurrent_per_member
        pool_row.max_concurrent_per_member = 99
        session.add(pool_row)

        base = utcnow()
        lease = await broker.acquire(
            session,
            definition=definition,
            gateway=None,
            profile=_profile(),
            conversation=None,
            run_id="long-run",
            timeout_seconds=7200,
            now=base,
        )
        assert lease is not None
        assert lease.ttl_seconds == 7500

        # 主事务回滚后，独立会话里策略仍是原值（证明 acquire 没有提前提交主事务）
        await session.rollback()

    async with SessionLocal() as verify:
        pool_after = await verify.get(broker.KernelCredentialPool, TYPE_ID)
        assert pool_after is not None
        assert pool_after.max_concurrent_per_member == original_max
        row = await verify.get(KernelCredentialLease, "long-run")
        assert row is not None
        assert (row.expires_at - base).total_seconds() == pytest.approx(7500, abs=1)


async def test_renew_lease_and_ensure_slot_not_leased():
    definition = _definition()
    async with SessionLocal() as session:
        await _enable_pool(session, max_concurrent=1)
        base = utcnow()
        lease = await broker.acquire(
            session,
            definition=definition,
            gateway=None,
            profile=_profile(),
            conversation=None,
            run_id="renew-run",
            now=base,
        )
        assert lease is not None
        with pytest.raises(AccountError):
            await broker.ensure_slot_not_leased(session, TYPE_ID, "a1")
        await broker.ensure_slot_not_leased(session, TYPE_ID, "a2")

        await broker.renew_lease("renew-run", ttl_seconds=5400)
        row = await session.get(KernelCredentialLease, "renew-run")
        assert row is not None
        assert (row.expires_at - base).total_seconds() >= 5390
        await broker.release("renew-run")
        await broker.ensure_slot_not_leased(session, TYPE_ID, "a1")
