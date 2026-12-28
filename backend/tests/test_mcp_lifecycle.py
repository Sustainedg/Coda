"""增量复审 R7d / R7c / R4c 的正式回归测试（生命周期与消息一致性）。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

import helpers
from app.db import SessionLocal
from app.models import Conversation, Message
from app.runtime import service


async def _conversation(client: httpx.AsyncClient, tmp_path: Path, name: str = "life") -> str:
    agent = await helpers.make_agent(client, type_id="claude-code", options={})
    root = tmp_path / name
    root.mkdir()
    response = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(root)},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _payload(content: str = "你好", **extra):
    return SimpleNamespace(
        content=content,
        attachments=None,
        workspace_dir=None,
        reset_session=False,
        **extra,
    )


async def _assistant_statuses(cid: str) -> list[str]:
    async with SessionLocal() as session:
        return list(
            (
                await session.execute(
                    select(Message.status)
                    .where(
                        Message.conversation_id == cid,
                        Message.role == "assistant",
                    )
                    .order_by(Message.created_at)
                )
            ).scalars()
        )


# ---------------------------------------------------------------------------
# R7d：中止过程再次被取消，清理所有者继续完成且可重试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r7d_abort_owner_survives_caller_cancel_and_is_retryable(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cid = await _conversation(client, tmp_path, "r7d-cancel")
    async with SessionLocal() as session:
        prepared = await service.prepare_run(session, cid, _payload())
    mid = prepared.assistant_message.id
    entered = asyncio.Event()
    proceed = asyncio.Event()
    original_execute = SessionLocal.class_.execute

    async def pause_update(session, stmt, *args, **kwargs):
        if getattr(stmt, "is_update", False):
            entered.set()
            await asyncio.wait_for(proceed.wait(), 8)
        return await original_execute(session, stmt, *args, **kwargs)

    monkeypatch.setattr(SessionLocal.class_, "execute", pause_update)
    cleaned: list[object] = []
    original_cleanup = service._cleanup_managed_files

    async def spy_cleanup(record):
        cleaned.append(record)
        await original_cleanup(record)

    monkeypatch.setattr(service, "_cleanup_managed_files", spy_cleanup)
    task = asyncio.create_task(service.abort_prepared(prepared))
    await asyncio.wait_for(entered.wait(), 8)
    task.cancel()
    proceed.set()
    (result,) = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 8)
    assert isinstance(result, asyncio.CancelledError), "取消必须向调用者传播"
    # 内部收尾任务拥有清理，不因调用者取消而丢；再次调用等待/确认完成。
    await asyncio.wait_for(service.abort_prepared(prepared), 8)
    assert await _assistant_statuses(cid) == ["error"]
    assert service.registry.active_for(cid) is None
    assert cleaned, "即使调用者取消，受管文件/租约清理仍要执行"
    # 事件只发布一次（error + run_finished 各一条）。
    error_events = [
        e for e in prepared.run.events if e.get("type") == "error"
    ]
    finished = [
        e for e in prepared.run.events if e.get("type") == "run.finished"
    ]
    assert len(error_events) == 1 and len(finished) == 1
    # 下轮能启动。
    async with SessionLocal() as session:
        nxt = await service.prepare_run(session, cid, _payload("下一轮"))
    await service.abort_prepared(nxt)


@pytest.mark.asyncio
async def test_r7d_terminal_write_failure_still_releases_and_can_retry(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cid = await _conversation(client, tmp_path, "r7d-retry")
    async with SessionLocal() as session:
        prepared = await service.prepare_run(session, cid, _payload())
    mid = prepared.assistant_message.id
    calls = {"n": 0}
    original_mark = service._mark_turn_terminal

    async def flaky_mark(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("模拟终态写入失败")
        return await original_mark(*args, **kwargs)

    monkeypatch.setattr(service, "_mark_turn_terminal", flaky_mark)
    await service.abort_prepared(prepared)
    assert prepared._abort_done is False
    # 即使写入异常，也必须释放活动登记与订阅。
    assert service.registry.active_for(cid) is None
    assert prepared.run.ended is True
    assert await _assistant_statuses(cid) == ["streaming"]
    # 再次收尾重试成功，不重复发布事件。
    await service.abort_prepared(prepared)
    assert prepared._abort_done is True
    assert await _assistant_statuses(cid) == ["error"]
    assert len([e for e in prepared.run.events if e.get("type") == "run.finished"]) == 1


# ---------------------------------------------------------------------------
# R7c：已提交消息但准备未返回（本地 / 远端 / 注册后轨迹初始化 / 重生成）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_r7c_cancel_after_commit_before_return_marks_interrupted(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: bool
):
    cid = await _conversation(client, tmp_path, f"r7c-{remote}")
    entered = asyncio.Event()
    original_refresh = SessionLocal.class_.refresh

    async def pause(session, obj, *args, **kwargs):
        if isinstance(obj, Message):
            entered.set()
            await asyncio.Event().wait()
        return await original_refresh(session, obj, *args, **kwargs)

    async def fake_device(*_args, **_kwargs):
        return SimpleNamespace(kind="remote", workspace_dir=None)

    if remote:
        monkeypatch.setattr(service, "_bound_device", fake_device)
    monkeypatch.setattr(SessionLocal.class_, "refresh", pause)

    async def run_prepare():
        async with SessionLocal() as s:
            return await service.prepare_run(s, cid, _payload())

    task = asyncio.create_task(run_prepare())
    await asyncio.wait_for(entered.wait(), 8)
    task.cancel()
    (result,) = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(result, asyncio.CancelledError)
    assert await _assistant_statuses(cid) == ["interrupted"]
    assert service.registry.active_for(cid) is None


@pytest.mark.asyncio
async def test_r7c_cancel_during_trace_init_after_register_cleans_everything(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cid = await _conversation(client, tmp_path, "r7c-trace")
    entered = asyncio.Event()

    async def slow_trace(*_args, **_kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "_start_trace", slow_trace)

    async def run_prepare():
        async with SessionLocal() as s:
            return await service.prepare_run(s, cid, _payload(), trace_enabled=True)

    task = asyncio.create_task(run_prepare())
    await asyncio.wait_for(entered.wait(), 8)
    task.cancel()
    (result,) = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(result, asyncio.CancelledError)
    assert await _assistant_statuses(cid) == ["interrupted"]
    assert service.registry.active_for(cid) is None


@pytest.mark.asyncio
async def test_r7c_failure_after_commit_marks_error_and_rollback_does_not_fabricate(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1) 提交之后（轨迹初始化）失败 → error 终态。
    cid = await _conversation(client, tmp_path, "r7c-error")

    async def boom_trace(*_args, **_kwargs):
        raise RuntimeError("模拟轨迹初始化失败")

    monkeypatch.setattr(service, "_start_trace", boom_trace)
    with pytest.raises(RuntimeError):
        async with SessionLocal() as s:
            await service.prepare_run(s, cid, _payload())
    assert await _assistant_statuses(cid) == ["error"]
    assert service.registry.active_for(cid) is None
    monkeypatch.undo()

    # 2) 提交之前失败（事务回滚）不得补造/改为终态消息。
    cid2 = await _conversation(client, tmp_path, "r7c-rollback")
    original_commit = SessionLocal.class_.commit

    async def fail_commit(self):
        raise RuntimeError("模拟提交前失败")

    monkeypatch.setattr(SessionLocal.class_, "commit", fail_commit)
    with pytest.raises(RuntimeError):
        async with SessionLocal() as s:
            await service.prepare_run(s, cid2, _payload())
    monkeypatch.setattr(SessionLocal.class_, "commit", original_commit)
    assert await _assistant_statuses(cid2) == []


@pytest.mark.asyncio
async def test_r7c_regenerate_cancel_after_commit_keeps_previous_reply(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cid = await _conversation(client, tmp_path, "r7c-regen")
    async with SessionLocal() as session:
        session.add(Message(conversation_id=cid, role="user", content="旧问题"))
        old = Message(
            conversation_id=cid,
            role="assistant",
            content="旧回复",
            status="complete",
        )
        session.add(old)
        await session.commit()
        old_id = old.id
    entered = asyncio.Event()
    original_refresh = SessionLocal.class_.refresh

    async def pause(session, obj, *args, **kwargs):
        if isinstance(obj, Message):
            entered.set()
            await asyncio.Event().wait()
        return await original_refresh(session, obj, *args, **kwargs)

    monkeypatch.setattr(SessionLocal.class_, "refresh", pause)

    async def run_regen():
        async with SessionLocal() as s:
            return await service.regenerate_last(s, cid)

    task = asyncio.create_task(run_regen())
    await asyncio.wait_for(entered.wait(), 8)
    task.cancel()
    (result,) = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(result, asyncio.CancelledError)
    async with SessionLocal() as verify:
        old_row = await verify.get(Message, old_id)
        assert old_row is not None and old_row.status == "complete" and old_row.content == "旧回复"
        new_rows = list(
            (
                await verify.execute(
                    select(Message).where(
                        Message.conversation_id == cid, Message.role == "assistant"
                    )
                )
            ).scalars()
        )
    new_row = [row for row in new_rows if row.id != old_id][0]
    assert new_row.status == "interrupted"


# ---------------------------------------------------------------------------
# R4c：隔离目录重建导致的会话失效跨轮持久化
# ---------------------------------------------------------------------------


async def _seed_stale_session(cid: str) -> str:
    old_session = "10000000-0000-4000-a000-000000000001"
    async with SessionLocal() as session:
        conversation = await session.get(Conversation, cid)
        assert conversation is not None
        conversation.session_id = old_session
        session.add(Message(conversation_id=cid, role="user", content="旧问题"))
        session.add(
            Message(
                conversation_id=cid,
                role="assistant",
                content="上一轮完整答复",
                status="complete",
            )
        )
        session.add(conversation)
        await session.commit()
    return old_session


@pytest.mark.asyncio
async def test_r4c_fresh_home_failure_then_retry_keeps_replaying_history(
    client: httpx.AsyncClient, tmp_path: Path
):
    cid = await _conversation(client, tmp_path, "r4c-retry")
    await _seed_stale_session(cid)
    async with SessionLocal() as session:
        first = await service.prepare_run(session, cid, _payload())
    await service.abort_prepared(first)
    async with SessionLocal() as session:
        second = await service.prepare_run(session, cid, _payload())
    try:
        for prepared in (first, second):
            assert prepared.ctx.session_id is None
            assert "上一轮完整答复" in prepared.ctx.prompt
            assert "--resume" not in prepared.definition.build_invocation(prepared.ctx).argv
        async with SessionLocal() as verify:
            row = await verify.get(Conversation, cid)
            assert row is not None and row.session_id is None
    finally:
        await service.abort_prepared(second)


@pytest.mark.asyncio
async def test_r4c_rollback_after_home_created_still_persists_invalidation(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cid = await _conversation(client, tmp_path, "r4c-rollback")
    old_session = await _seed_stale_session(cid)

    async def boom_compact(*_args, **_kwargs):
        raise RuntimeError("模拟提交前失败/回滚")

    monkeypatch.setattr(service, "_auto_compact_context", boom_compact)
    with pytest.raises(RuntimeError):
        async with SessionLocal() as s:
            await service.prepare_run(s, cid, _payload())
    async with SessionLocal() as verify:
        row = await verify.get(Conversation, cid)
        assert row is not None
        assert row.session_id is None, "目录已创建但事务回滚时，旧会话也必须已失效"
    monkeypatch.undo()
    # 重试：目录已存在，但仍不能续接旧会话，要回放历史。
    async with SessionLocal() as session:
        retry = await service.prepare_run(session, cid, _payload())
    try:
        assert retry.ctx.session_id is None
        assert "上一轮完整答复" in retry.ctx.prompt
        assert "--resume" not in retry.definition.build_invocation(retry.ctx).argv
    finally:
        await service.abort_prepared(retry)


@pytest.mark.asyncio
async def test_r4c_valid_old_home_resumes_only_and_new_session_resumes_new(
    client: httpx.AsyncClient, tmp_path: Path
):
    cid = await _conversation(client, tmp_path, "r4c-valid")
    # 先建立隔离目录（新家不续接）。
    async with SessionLocal() as session:
        warmup = await service.prepare_run(session, cid, _payload())
    await service.abort_prepared(warmup)
    old_session = "10000000-0000-4000-a000-000000000002"
    async with SessionLocal() as session:
        row = await session.get(Conversation, cid)
        assert row is not None
        row.session_id = old_session
        session.add(row)
        await session.commit()
    async with SessionLocal() as session:
        valid = await service.prepare_run(session, cid, _payload())
    try:
        assert valid.ctx.session_id == old_session
        argv = valid.definition.build_invocation(valid.ctx).argv
        assert "--resume" in argv and old_session in argv
    finally:
        await service.abort_prepared(valid)
    # 成功拿到新会话 ID 后只续接新会话。
    new_session = "10000000-0000-4000-a000-000000000003"
    async with SessionLocal() as session:
        row = await session.get(Conversation, cid)
        assert row is not None
        row.session_id = new_session
        session.add(row)
        await session.commit()
    async with SessionLocal() as session:
        fresh = await service.prepare_run(session, cid, _payload())
    try:
        assert fresh.ctx.session_id == new_session
        argv = fresh.definition.build_invocation(fresh.ctx).argv
        assert "--resume" in argv and new_session in argv
        assert "上一轮完整答复" not in fresh.ctx.prompt
    finally:
        await service.abort_prepared(fresh)


@pytest.mark.asyncio
async def test_r4c_summon_does_not_clear_main_conversation_session(
    client: httpx.AsyncClient, tmp_path: Path
):
    cid = await _conversation(client, tmp_path, "r4c-summon")
    async with SessionLocal() as session:
        main = await session.get(Conversation, cid)
        assert main is not None
        main.session_id = "main-session-keep"
        session.add(main)
        await session.commit()
    other = await helpers.make_agent(client, type_id="claude-code", options={})
    async with SessionLocal() as session:
        prepared = await service.prepare_run(
            session, cid, _payload(summon_profile_id=other["id"])
        )
    try:
        assert prepared.ctx.session_id is None
        async with SessionLocal() as verify:
            row = await verify.get(Conversation, cid)
            assert row is not None and row.session_id == "main-session-keep"
    finally:
        await service.abort_prepared(prepared)


@pytest.mark.asyncio
async def test_r7d_concurrent_abort_calls_share_one_settlement(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cid = await _conversation(client, tmp_path, "r7d-concurrent")
    async with SessionLocal() as session:
        prepared = await service.prepare_run(session, cid, _payload())
    entered = asyncio.Event()
    proceed = asyncio.Event()
    original_execute = SessionLocal.class_.execute

    async def pause_update(session, stmt, *args, **kwargs):
        if getattr(stmt, "is_update", False):
            entered.set()
            await asyncio.wait_for(proceed.wait(), 8)
        return await original_execute(session, stmt, *args, **kwargs)

    monkeypatch.setattr(SessionLocal.class_, "execute", pause_update)
    first = asyncio.create_task(service.abort_prepared(prepared))
    await asyncio.wait_for(entered.wait(), 8)
    second = asyncio.create_task(service.abort_prepared(prepared))
    await asyncio.sleep(0.05)
    proceed.set()
    await asyncio.wait_for(asyncio.gather(first, second), 8)
    assert await _assistant_statuses(cid) == ["error"]
    assert service.registry.active_for(cid) is None
    assert len([e for e in prepared.run.events if e.get("type") == "error"]) == 1


@pytest.mark.asyncio
async def test_r7b_rotating_lease_objects_are_bounded_and_still_reject_reuse():
    from app.runtime.mcp_bridge_protocol import BridgeProtocolState

    class _Lease:
        def __init__(self, index: int) -> None:
            self.lease_id = f"lease-obj-{index}"
            self.bridge_closed = False

    state = BridgeProtocolState()
    leases: list[_Lease] = []
    loop = asyncio.get_running_loop()
    for i in range(1000):
        lease = _Lease(i)
        leases.append(lease)
        future = loop.create_future()
        assert (
            await state.register_inflight(lease.lease_id, future, lease=lease) == "ok"
        )
        await state.close_lease(lease.lease_id)
        assert lease.bridge_closed is True
    assert len(state._closed_recent) <= state._RECENT_CLOSED_LIMIT
    assert len(state._closed_recent) == state._RECENT_CLOSED_LIMIT
    old = leases[0]
    assert old.lease_id not in state._closed_recent_set
    assert state.is_lease_closed(old) is True
    future2 = loop.create_future()
    assert (
        await state.register_inflight(old.lease_id, future2, lease=old) == "closed"
    )
    await state.close_all()
    assert len(state._closed_recent) == 0
    assert state.inflight_count() == 0
