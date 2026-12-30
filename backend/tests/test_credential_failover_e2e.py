"""T07：对话编排端到端失败转移（首响前切号、副作用红线、跨号 session 保护、租约清理）。

用假 ``AccountProvider`` + 内联 fake CLI 走真实 ``prepare_run`` / ``consume_run``。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import pytest_asyncio

from app.agents.base import (
    AccountFailure,
    AccountMount,
    AgentContext,
    AgentDefinition,
    Invocation,
    Runtime,
    RuntimeAccount,
)
from app.agents.events import text_delta, error
from app.agents.registry import register_instance, unregister
from app.db import SessionLocal
from app.models import (
    AgentProfile,
    Conversation,
    KernelCredentialLease,
    KernelCredentialMember,
    Message,
)
from app.runtime import credential_broker
from app.runtime import service
from app.schemas import KernelAccountPoolUpdate, SendMessage
from db_reset import reset_database

FAKE_ID = "fake-pool-e2e"

_FAKE_CLI = r"""
import json, os, sys
behavior = sys.argv[1]
slot = os.environ.get("FAKE_SLOT", "")
def emit(obj):
    print(json.dumps(obj), flush=True)
if behavior == "quota" and slot == "a1":
    emit({"type": "error", "text": "QUOTA_EXCEEDED 429"})
elif behavior == "side_effect" and slot == "a1":
    emit({"type": "message", "delta": "partial"})
    emit({"type": "error", "text": "QUOTA_EXCEEDED 429"})
else:
    emit({"type": "message", "delta": f"ok from {slot}"})
"""


class _Provider:
    def list_accounts(self) -> list[RuntimeAccount]:
        return [
            RuntimeAccount(id="a1", label="#1"),
            RuntimeAccount(id="a2", label="#2"),
        ]

    def materialize(self, account_id: str, *, run_dir: Path, home_dir: Path | None) -> AccountMount:
        return AccountMount(env={"FAKE_SLOT": account_id}, base_sha256="base")

    def capture(self, account_id, *, run_dir, home_dir, base_sha256) -> None:
        return None

    def classify_failure(self, text: str, *, status_code: int | None = None) -> AccountFailure | None:
        if "QUOTA_EXCEEDED" in (text or "") or status_code == 429:
            return AccountFailure(kind="quota", reason="额度已用尽")
        if "AUTH_EXPIRED" in (text or "") or status_code == 401:
            return AccountFailure(kind="auth", reason="登录态失效")
        return None


_PROVIDER = _Provider()


class _FakeAgent(AgentDefinition):
    id = FAKE_ID
    name = "假账号池内核"
    runtime = Runtime.CLI

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        behavior = ctx.option("behavior", "ok")
        return Invocation(argv=[sys.executable, "-c", _FAKE_CLI, str(behavior)])

    def parse_line(self, line: str, run):
        try:
            data = json.loads(line)
        except ValueError:
            return
        if data.get("type") == "message":
            yield text_delta(data.get("delta", ""))
        elif data.get("type") == "error":
            yield error(data.get("text", ""))

    def account_provider(self):
        return _PROVIDER


@pytest_asyncio.fixture(autouse=True)
async def _env():
    await reset_database()
    register_instance(_FakeAgent())
    yield
    unregister(FAKE_ID)


async def _enable_pool(session) -> None:
    await credential_broker.save_pool_config(
        session,
        FAKE_ID,
        KernelAccountPoolUpdate(enabled=True, max_concurrent_per_member=3),
    )


async def _member_id(session, slot: str) -> str:
    from sqlalchemy import select

    result = await session.execute(
        select(KernelCredentialMember).where(
            KernelCredentialMember.type_id == FAKE_ID,
            KernelCredentialMember.slot_ref == slot,
        )
    )
    row = result.scalars().first()
    assert row is not None
    return row.id


async def _make_profile_conv(
    session, *, behavior: str = "quota", workspace_dir: str, **conv_kwargs
):
    await _enable_pool(session)
    profile = AgentProfile(
        name="失败转移测试",
        type_id=FAKE_ID,
        options={"behavior": behavior},
    )
    session.add(profile)
    await session.commit()
    conversation = Conversation(
        title="测试对话",
        agent_profile_id=profile.id,
        workspace_dir=workspace_dir,
        **conv_kwargs,
    )
    session.add(conversation)
    await session.commit()
    return profile, conversation


async def _run_events(conversation_id: str):
    async with SessionLocal() as session:
        prepared = await service.prepare_run(
            session, conversation_id, SendMessage(content="你好")
        )
        events = []
        async for event in service.consume_run(session, prepared):
            events.append(event)
        return prepared, events


async def _lease_count() -> int:
    from sqlalchemy import func, select

    async with SessionLocal() as check:
        result = await check.execute(select(func.count()).select_from(KernelCredentialLease))
        return int(result.scalar_one())


async def test_quota_failover_before_first_response(tmp_path):
    async with SessionLocal() as session:
        _, conv = await _make_profile_conv(
            session, behavior="quota", workspace_dir=str(tmp_path / "ws")
        )

    prepared, events = await _run_events(conv.id)

    kinds = [e.type.value for e in events]
    assert "log" in kinds
    assert any("切换至" in (e.text or "") for e in events if e.type.value == "log")
    assert any("ok from a2" in (e.text or "") for e in events if e.type.value == "message.delta")

    async with SessionLocal() as session:
        row = await session.get(Message, prepared.assistant_message.id)
        assert row is not None and row.status == "complete"
        assert row.content == "ok from a2"
        conv_row = await session.get(Conversation, conv.id)
        m2 = await _member_id(session, "a2")
        assert conv_row.credential_member_id == m2
        from sqlalchemy import select

        res = await session.execute(
            select(KernelCredentialMember).where(
                KernelCredentialMember.type_id == FAKE_ID,
                KernelCredentialMember.slot_ref == "a1",
            )
        )
        a1 = res.scalars().first()
        assert a1 is not None and a1.state == "frozen" and a1.frozen_until is not None
    assert await _lease_count() == 0


async def test_side_effects_never_retry(tmp_path):
    async with SessionLocal() as session:
        _, conv = await _make_profile_conv(
            session, behavior="side_effect", workspace_dir=str(tmp_path / "ws")
        )

    prepared, events = await _run_events(conv.id)

    assert not any("切换至" in (e.text or "") for e in events if e.type.value == "log")
    assert any("partial" in (e.text or "") for e in events if e.type.value == "message.delta")
    async with SessionLocal() as session:
        row = await session.get(Message, prepared.assistant_message.id)
        assert row is not None and row.status == "error"
        conv_row = await session.get(Conversation, conv.id)
        assert conv_row.credential_member_id is None
    assert await _lease_count() == 0


async def test_cross_account_invalidates_old_session_and_replays_history(tmp_path):
    async with SessionLocal() as session:
        await _enable_pool(session)
        profile = AgentProfile(
            name="跨号测试", type_id=FAKE_ID, options={"behavior": "ok"}
        )
        session.add(profile)
        await session.commit()
        # 先对账拿到成员 id
        await credential_broker.sync_and_list_members(session, FAKE_ID, _PROVIDER.list_accounts())
        m1 = await _member_id(session, "a1")
        await credential_broker.freeze_member(session, FAKE_ID, "a1")
        conv = Conversation(
            title="老对话",
            agent_profile_id=profile.id,
            workspace_dir=str(tmp_path / "ws"),
            session_id="old-thread",
            credential_member_id=m1,
        )
        session.add(conv)
        await session.commit()
        session.add(Message(conversation_id=conv.id, role="user", content="之前的问题"))
        session.add(Message(conversation_id=conv.id, role="assistant", content="之前的回答"))
        await session.commit()
        conv_id = conv.id

    async with SessionLocal() as session:
        prepared = await service.prepare_run(session, conv_id, SendMessage(content="继续"))
        try:
            assert prepared.credential_lease is not None
            assert prepared.credential_lease.slot_ref == "a2"
            assert prepared.ctx.session_id is None, "跨账号必须清空旧内核会话 id"
            assert "之前的回答" in (prepared.ctx.prompt or ""), "换号后应走历史回放"
        finally:
            events = [e async for e in service.consume_run(session, prepared)]

    assert any("ok from a2" in (e.text or "") for e in events if e.type.value == "message.delta")
    async with SessionLocal() as session:
        conv_row = await session.get(Conversation, conv_id)
        assert conv_row.session_id is None
    assert await _lease_count() == 0


async def test_cancelled_run_releases_lease(tmp_path):
    async with SessionLocal() as session:
        _, conv = await _make_profile_conv(
            session, behavior="ok", workspace_dir=str(tmp_path / "ws")
        )

    async with SessionLocal() as session:
        prepared = await service.prepare_run(session, conv.id, SendMessage(content="hi"))
        assert await _lease_count() == 1
        prepared.run.cancel_event.set()
        events = [e async for e in service.consume_run(session, prepared)]
    assert any(e.type.value == "run.finished" for e in events)
    assert await _lease_count() == 0
