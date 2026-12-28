"""增量复审 R7g / R4f / R7h / R7i 的正式回归测试。

覆盖回复保存失败后的终态与资源收尾、召唤轮内核状态隔离、提交确认异常补写
以及后台任务首次调度前取消。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

import helpers
from app.agents.events import context_compacted, context_window, run_finished, text_delta
from app.db import SessionLocal, engine
from app.im.bridge import ChatRef, ReplySink, _collect
from app.models import AgentProfile, Conversation, Message
from app.runtime import context as context_service
from app.runtime import mcp_bridge, mcp_secrets, recording_gateway, service, task_card_mcp
from app.runtime import titles
from app.schemas import SendMessage
from mcp_helpers import call_tool


@pytest.fixture(autouse=True)
def _clean_task_card_contexts():
    task_card_mcp._contexts.clear()
    task_card_mcp._by_token.clear()
    task_card_mcp._pending_tokens.clear()
    yield
    task_card_mcp._contexts.clear()
    task_card_mcp._by_token.clear()
    task_card_mcp._pending_tokens.clear()


async def _conversation(
    client: httpx.AsyncClient, tmp_path: Path, name: str, type_id: str = "claude-code"
) -> tuple[str, dict]:
    agent = await helpers.make_agent(client, type_id=type_id, options={})
    root = tmp_path / name
    root.mkdir()
    response = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(root)},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"], agent


async def _assistant_rows(cid: str) -> list[Message]:
    async with SessionLocal() as session:
        return list(
            (
                await session.execute(
                    select(Message)
                    .where(Message.conversation_id == cid, Message.role == "assistant")
                    .order_by(Message.created_at)
                )
            ).scalars()
        )


async def _assistant_statuses(cid: str) -> list[str]:
    return [row.status for row in await _assistant_rows(cid)]


async def _reject_complete() -> None:
    async with engine.begin() as db:
        await db.exec_driver_sql(
            """
            CREATE TRIGGER fail_reply BEFORE UPDATE OF status ON messages
            WHEN NEW.role = 'assistant' AND NEW.status = 'complete'
            BEGIN SELECT RAISE(ABORT, '模拟回复保存失败'); END
            """
        )


async def _allow_complete() -> None:
    async with engine.begin() as db:
        await db.exec_driver_sql("DROP TRIGGER IF EXISTS fail_reply")


def _sse_events(text: str) -> list[dict]:
    return [
        json.loads(line[5:])
        for line in text.splitlines()
        if line.startswith("data:")
    ]


# ---------------------------------------------------------------------------
# R7g：回复保存失败后只发布失败终态，收尾不依赖过期 ORM
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r7g_reply_save_failure_publishes_single_error_terminal_and_recovers(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, _agent = await _conversation(client, tmp_path, "r7g-normal")
    monkeypatch.setattr(titles, "schedule", lambda *_args, **_kwargs: None)

    async def fake_stream(*_args, **_kwargs):
        yield text_delta("模拟回复")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", fake_stream)
    async with SessionLocal() as session:
        prepared = await service.prepare_run(
            session, cid, SendMessage(content="首次发送")
        )
    run = prepared.run
    await _reject_complete()
    try:
        service.start_run(prepared)
        (result,) = await asyncio.wait_for(
            asyncio.gather(run.task, return_exceptions=True), 8
        )
    finally:
        await _allow_complete()
    assert result is None
    # 订阅必须关闭；文本可先实时到达，但成功终态绝不能先发布。
    drained = [event async for event in run.subscribe()]
    terminals = [
        event.get("payload", {}).get("status")
        for event in drained
        if event.get("type") == "run.finished"
    ]
    errors = [event for event in drained if event.get("type") == "error"]
    assert terminals == ["error"]
    assert len(errors) == 1 and "回复保存失败" in (errors[0].get("text") or "")
    assert any(event.get("type") == "message.delta" for event in drained)
    assert run.ended is True
    assert await _assistant_statuses(cid) == ["error"]
    assert service.registry.active_for(cid) is None
    # IM 汇总投影：收到失败状态与可读错误，而不是先成功再补错。
    sink = ReplySink(chat=ChatRef(key="k"), options={})
    await _collect(run, sink)
    assert sink.status == "error"
    assert "模拟回复" in sink.text and "这一轮没能完成" in sink.text
    assert "回复保存失败" in sink.text
    # 下一轮可以正常发送。
    async with SessionLocal() as session:
        following = await service.prepare_run(
            session, cid, SendMessage(content="下一轮")
        )
    await service.abort_prepared(following)


@pytest.mark.asyncio
async def test_r7g_regenerate_save_failure_keeps_old_reply_and_allows_retry(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, _agent = await _conversation(client, tmp_path, "r7g-regenerate")
    monkeypatch.setattr(titles, "schedule", lambda *_args, **_kwargs: None)
    async with SessionLocal() as session:
        row = await session.get(Conversation, cid)
        assert row is not None
        row.title = "隔离测试"
        session.add(row)
        await session.commit()

    async def fake_stream(*_args, **_kwargs):
        yield text_delta("模拟回复")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", fake_stream)
    first = await client.post(
        f"/api/conversations/{cid}/messages", json={"content": "首次发送"}
    )
    assert first.status_code == 200
    async with SessionLocal() as session:
        old = (
            await session.execute(
                select(Message.id).where(
                    Message.conversation_id == cid,
                    Message.role == "assistant",
                    Message.status == "complete",
                )
            )
        ).scalar_one()
    await _reject_complete()
    try:
        response = await client.post(f"/api/conversations/{cid}/regenerate")
    finally:
        await _allow_complete()
    assert response.status_code == 200, response.text
    events = _sse_events(response.text)
    terminals = [
        event["payload"]["status"]
        for event in events
        if event["type"] == "run.finished"
    ]
    assert terminals == ["error"]
    assert not any(
        event["type"] == "run.finished" and event["payload"].get("status") == "ok"
        for event in events
    )
    states = sorted(await _assistant_statuses(cid))
    assert states == ["complete", "error"]
    async with SessionLocal() as session:
        previous = await session.get(Message, old)
        assert previous is not None and previous.status == "complete"
    assert service.registry.active_for(cid) is None
    retry = await client.post(
        f"/api/conversations/{cid}/messages", json={"content": "下一轮"}
    )
    assert retry.status_code == 200


@pytest.mark.asyncio
async def test_r7g_external_mcp_projects_save_failure_and_recovers(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _cid, agent = await _conversation(client, tmp_path, "r7g-mcp")
    monkeypatch.setattr(titles, "schedule", lambda *_args, **_kwargs: None)

    async def fake_stream(*_args, **_kwargs):
        yield text_delta("模拟回复")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", fake_stream)
    await _reject_complete()
    try:
        is_error, body, _ = await call_tool(
            client,
            "coda_chat",
            {"agent": agent["id"], "prompt": "保存失败测试", "wait_seconds": 10},
        )
    finally:
        await _allow_complete()
    assert is_error is False
    assert body["status"] == "error"
    assert "回复保存失败" in (body.get("error") or "")
    is_error, body, _ = await call_tool(
        client,
        "coda_chat",
        {"agent": agent["id"], "prompt": "下一轮", "wait_seconds": 10},
    )
    assert is_error is False
    assert body["status"] == "complete"


# ---------------------------------------------------------------------------
# R4f：召唤轮内核窗口 / 压缩事件不得污染主场会话
# ---------------------------------------------------------------------------


async def _seed_host_history(cid: str, old_session: str) -> None:
    async with SessionLocal() as session:
        conversation = await session.get(Conversation, cid)
        assert conversation is not None
        conversation.session_id = old_session
        conversation.context_kernel_window_tokens = 200000
        for index in range(15):
            session.add(
                Message(conversation_id=cid, role="user", content=f"第{index}个问题")
            )
            session.add(
                Message(
                    conversation_id=cid,
                    role="assistant",
                    content=f"第{index}个答复",
                    status="complete",
                )
            )
        session.add(Message(conversation_id=cid, role="user", content="你好"))
        session.add(
            Message(
                conversation_id=cid,
                role="assistant",
                content="已有答复",
                status="complete",
                context_tokens=40000,
            )
        )
        session.add(conversation)
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["窗口", "压缩", "同时"])
async def test_r4f_summon_kernel_state_does_not_pollute_host(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
):
    cid, _host = await _conversation(client, tmp_path, f"r4f-summon-{mode}")
    guest = await helpers.make_agent(client, type_id="codex", options={})
    async with SessionLocal() as session:
        warm = await service.prepare_run(session, cid, SendMessage(content="预热"))
    await service.abort_prepared(warm)
    old = "10000000-0000-4000-a000-000000000002"
    await _seed_host_history(cid, old)

    async def fake_stream(definition, ctx, run):
        parser = definition.create_run(ctx)
        notices = {
            "窗口": '{"method":"thread/tokenUsage/updated","params":{"tokenUsage":{"modelContextWindow":32768}}}',
            "压缩": '{"method":"thread/compacted","params":{}}',
        }
        if mode == "同时":
            lines = [notices["窗口"], notices["压缩"]]
        else:
            lines = [notices[mode]]
        for line in lines:
            events = list(definition.parse_line(line, parser))
            assert events, "样例未触发 Codex 上报"
            for event in events:
                yield event
        yield text_delta("好的")
        yield run_finished()

    async with SessionLocal() as session:
        prepared = await service.prepare_run(
            session,
            cid,
            SendMessage(content="另一位", summon_profile_id=guest["id"]),
        )
    # 主场内核上报的自动窗口不能充当另一个内核的窗口。
    assert prepared.ctx.context_limit_tokens == context_service.DEFAULT_LIMIT_TOKENS
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(service, "stream_run", fake_stream)
        service.start_run(prepared)
        await asyncio.wait_for(prepared.run.task, 8)
    assert prepared.run.status == "complete"
    # 召唤轮本身的消息与事件仍然保留。
    summon_rows = [
        row
        for row in await _assistant_rows(cid)
        if row.agent_profile_id == guest["id"]
    ]
    assert len(summon_rows) == 1
    assert summon_rows[0].status == "complete" and summon_rows[0].content == "好的"
    event_types = [event.get("type") for event in prepared.run.events]
    if mode in ("窗口", "同时"):
        assert "context.window" in event_types
    if mode in ("压缩", "同时"):
        assert any(
            event.get("type") == "log" and "内核自动压缩" in (event.get("text") or "")
            for event in prepared.run.events
        )
    # 主场窗口、内核压缩时间、快照与下一轮续接都不受影响。
    async with SessionLocal() as session:
        conversation = await session.get(Conversation, cid)
        assert conversation is not None
        rows = await context_service.load_history(session, conversation)
        used, snapshot = context_service.estimate_conversation(rows, conversation, None)
        assert conversation.context_kernel_window_tokens == 200000
        assert conversation.context_kernel_compacted_at is None
        assert snapshot is True and used == 40021
        follow = await service.prepare_run(
            session, cid, SendMessage(content="下一轮主场")
        )
    try:
        assert follow.ctx.session_id == old
        assert follow.ctx.context_limit_tokens == 200000
        assert follow.context_notices == []
    finally:
        await service.abort_prepared(follow)


@pytest.mark.asyncio
async def test_summon_respects_manual_limits_without_borrowing_host_window(
    client: httpx.AsyncClient, tmp_path: Path,
):
    cid, _ = await _conversation(client, tmp_path, "summon-manual")
    guest = await helpers.make_agent(client, type_id="codex", options={})
    async with SessionLocal() as session:
        host = await session.get(Conversation, cid)
        host.context_kernel_window_tokens = 200_000
        context_service.write_override(
            host, context_service.ContextSettings(
                limit_tokens=100_000, threshold_ratio=0.5, limit_mode="manual"
            )
        )
        await session.commit()
    async with SessionLocal() as session:
        prepared = await service.prepare_run(
            session, cid, SendMessage(content="你好", summon_profile_id=guest["id"])
        )
    try:
        assert prepared.ctx.context_limit_tokens == 100_000
        assert prepared.ctx.context_trigger_tokens == 50_000
    finally:
        await service.abort_prepared(prepared)


@pytest.mark.asyncio
async def test_r4f_host_run_still_updates_window_and_compaction_state(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, _agent = await _conversation(client, tmp_path, "r4f-host")
    old = "10000000-0000-4000-a000-000000000006"
    async with SessionLocal() as session:
        warm = await service.prepare_run(session, cid, SendMessage(content="预热"))
    await service.abort_prepared(warm)
    async with SessionLocal() as session:
        row = await session.get(Conversation, cid)
        assert row is not None
        row.session_id = old
        session.add(row)
        await session.commit()

    async def fake_stream(*_args, **_kwargs):
        yield context_window(32768)
        yield context_compacted(trigger="auto", post_tokens=5000)
        yield text_delta("主场答复")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", fake_stream)
    async with SessionLocal() as session:
        prepared = await service.prepare_run(
            session, cid, SendMessage(content="主场提问")
        )
    service.start_run(prepared)
    await asyncio.wait_for(prepared.run.task, 8)
    async with SessionLocal() as session:
        conversation = await session.get(Conversation, cid)
        assert conversation is not None
        assert conversation.context_kernel_window_tokens == 32768
        assert conversation.context_kernel_compacted_at is not None
        assert conversation.session_id == old
        rows = await _assistant_rows(cid)
    assert rows[-1].status == "complete"
    assert rows[-1].content == "主场答复"
    assert rows[-1].context_tokens == 5000
    assert any(
        event.get("type") == "context.window" for event in prepared.run.events
    )


# ---------------------------------------------------------------------------
# R7h：提交调用抛异常但数据库实际已提交
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_r7h_commit_ack_exception_updates_persisted_streaming_row(
    client: httpx.AsyncClient,
    tmp_path: Path,
    remote: bool,
):
    cid, _agent = await _conversation(client, tmp_path, f"r7h-{remote}")
    original_commit = aiosqlite.Connection.commit
    hit = False

    async def fail_ack(connection):
        nonlocal hit
        await original_commit(connection)
        if not hit:
            hit = True
            raise aiosqlite.OperationalError("模拟提交确认失败")

    async def fake_device(*_args, **_kwargs):
        return SimpleNamespace(kind="remote", workspace_dir=None)

    with pytest.MonkeyPatch.context() as mp:
        if remote:
            mp.setattr(service, "_bound_device", fake_device)
        mp.setattr(aiosqlite.Connection, "commit", fail_ack)
        with pytest.raises(OperationalError):
            async with SessionLocal() as session:
                await service.prepare_run(session, cid, SendMessage(content="你好"))
    assert hit is True
    assert await _assistant_statuses(cid) == ["error"]
    assert service.registry.active_for(cid) is None
    async with SessionLocal() as session:
        following = await service.prepare_run(
            session, cid, SendMessage(content="下一轮")
        )
    await service.abort_prepared(following)


@pytest.mark.asyncio
async def test_r7h_true_rollback_does_not_create_or_update_rows(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, _agent = await _conversation(client, tmp_path, "r7h-rollback")

    async def fail_commit(self):
        raise RuntimeError("模拟提交前失败")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(SessionLocal.class_, "commit", fail_commit)
        with pytest.raises(RuntimeError):
            async with SessionLocal() as session:
                await service.prepare_run(session, cid, SendMessage(content="你好"))
    async with SessionLocal() as session:
        rows = list(
            (
                await session.execute(
                    select(Message).where(Message.conversation_id == cid)
                )
            ).scalars()
        )
    assert rows == []
    assert service.registry.active_for(cid) is None


# ---------------------------------------------------------------------------
# R7i：后台任务首次调度前取消 / 正常完成不重复收尾 / 常规用户停止
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r7i_cancel_before_background_task_starts_settles_all_resources(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, _agent = await _conversation(client, tmp_path, "r7i-immediate-cancel")
    monkeypatch.setattr(service.get_settings(), "task_card_mcp", True)
    async with SessionLocal() as session:
        prepared = await service.prepare_run(
            session,
            cid,
            SendMessage(content="请帮我更新任务卡并总结本轮的进度"),
        )
    key = prepared.mcp_task_context_id
    assert key and key in task_card_mcp._contexts
    home = Path(prepared.ctx.home_dir)
    credential = home / task_card_mcp.credential_rel_path(key)
    assert credential.is_file()
    record = prepared.mcp_cleanup
    assert record is not None
    mcp_secrets.write_managed_files(
        home, {"managed-secret.json": "secret-value"}, record=record
    )
    record.bridge_lease_ids.append("lease-r7i-test")
    lease_calls: list[list[str]] = []
    revoked: list[str] = []

    async def release_leases(ids):
        lease_calls.append(list(ids))

    monkeypatch.setattr(mcp_bridge, "release_leases", release_leases)
    monkeypatch.setattr(
        recording_gateway.registry,
        "revoke_run",
        lambda run_id: revoked.append(run_id),
    )
    service.start_run(prepared)
    # 同一事件循环轮次内立即取消：后台协程尚未真正进入。
    prepared.run.task.cancel()
    (result,) = await asyncio.wait_for(
        asyncio.gather(prepared.run.task, return_exceptions=True), 8
    )
    assert isinstance(result, asyncio.CancelledError)

    async def drain():
        async for _event in prepared.run.subscribe():
            pass

    await asyncio.wait_for(drain(), 3)
    assert prepared.run.settlement_task is not None
    await asyncio.wait_for(prepared.run.settlement_task, 3)
    assert await _assistant_statuses(cid) == ["interrupted"]
    assert service.registry.active_for(cid) is None
    assert prepared.run.ended is True
    terminals = [
        event.get("payload", {}).get("status")
        for event in prepared.run.events
        if event.get("type") == "run.finished"
    ]
    assert terminals == ["cancelled"]
    assert key not in task_card_mcp._contexts
    assert not credential.exists()
    assert not (home / "managed-secret.json").exists()
    assert record.bridge_lease_ids == []
    assert lease_calls == [["lease-r7i-test"]]
    assert revoked.count(prepared.run.id) >= 1

    async def fake_stream(*_args, **_kwargs):
        yield text_delta("下一轮回复")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", fake_stream)
    monkeypatch.setattr(titles, "schedule", lambda *_args, **_kwargs: None)
    response = await client.post(
        f"/api/conversations/{cid}/messages", json={"content": "下一轮"}
    )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_r7i_normal_completion_is_not_double_settled(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, _agent = await _conversation(client, tmp_path, "r7i-normal")

    async def fake_stream(*_args, **_kwargs):
        yield text_delta("正常回复")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", fake_stream)
    async with SessionLocal() as session:
        prepared = await service.prepare_run(
            session, cid, SendMessage(content="你好")
        )
    service.start_run(prepared)
    await asyncio.wait_for(prepared.run.task, 8)
    await asyncio.sleep(0)
    terminals = [
        event.get("payload", {}).get("status")
        for event in prepared.run.events
        if event.get("type") == "run.finished"
    ]
    assert terminals == ["ok"]
    assert not any(event.get("type") == "error" for event in prepared.run.events)
    assert await _assistant_statuses(cid) == ["complete"]
    assert service.registry.active_for(cid) is None
    assert prepared.run.ended is True


@pytest.mark.asyncio
async def test_r7i_regular_user_stop_still_runs_through_cancel_event(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, _agent = await _conversation(client, tmp_path, "r7i-user-stop")
    started = asyncio.Event()

    async def fake_stream(definition, ctx, run):
        yield text_delta("开始")
        started.set()
        while not run.cancel_event.is_set():
            await asyncio.sleep(0.01)
        yield run_finished("cancelled")

    monkeypatch.setattr(service, "stream_run", fake_stream)
    async with SessionLocal() as session:
        prepared = await service.prepare_run(
            session, cid, SendMessage(content="你好")
        )
    service.start_run(prepared)
    await asyncio.wait_for(started.wait(), 8)
    assert service.registry.cancel_for_conversation(cid) is True
    await asyncio.wait_for(prepared.run.task, 8)
    terminals = [
        event.get("payload", {}).get("status")
        for event in prepared.run.events
        if event.get("type") == "run.finished"
    ]
    assert terminals == ["cancelled"]
    assert await _assistant_statuses(cid) == ["interrupted"]
    assert service.registry.active_for(cid) is None
    assert prepared.run.ended is True


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["确认异常", "确认前取消", "轨迹收尾取消"])
async def test_reply_already_committed_keeps_success_terminal(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
):
    """回复已经写入后，确认失败或后续取消不能把同一轮对外改报失败。"""
    cid, _ = await _conversation(client, tmp_path, f"reply-{fault}")
    async with SessionLocal() as session:
        prepared = await service.prepare_run(session, cid, SendMessage(content="测试回复"))
    run = prepared.run
    reached = asyncio.Event()
    release = asyncio.Event()

    async def stream(*args):
        yield text_delta("实际保存的回复")
        yield run_finished("ok", exit_code=0)

    class Trace:
        async def on_event(self, event) -> None:
            return None

        async def flush(self) -> None:
            reached.set()
            await asyncio.wait_for(release.wait(), 8)

    original = aiosqlite.Connection.commit

    async def commit(connection) -> None:
        await original(connection)
        if reached.is_set():
            return
        reached.set()
        if fault == "确认异常":
            raise aiosqlite.OperationalError("模拟回复提交确认失败")
        await asyncio.wait_for(release.wait(), 8)

    monkeypatch.setattr(service, "stream_run", stream)
    if fault == "轨迹收尾取消":
        prepared.trace = Trace()
    else:
        monkeypatch.setattr(aiosqlite.Connection, "commit", commit)
    service.start_run(prepared)
    await asyncio.wait_for(reached.wait(), 8)
    try:
        rows = await _assistant_rows(cid)
        assert [(row.status, row.content) for row in rows] == [("complete", "实际保存的回复")]
        if fault != "确认异常":
            run.task.cancel()
    finally:
        release.set()
    result, = await asyncio.wait_for(asyncio.gather(run.task, return_exceptions=True), 8)
    if fault != "确认异常":
        assert isinstance(result, asyncio.CancelledError)
    else:
        assert result is None
    assert service.registry.active_for(cid) is None
    assert run.ended and run.status == "complete"
    assert not any(e["type"] == "error" for e in run.events)
    assert [e["payload"] for e in run.events if e["type"] == "run.finished"] == [
        {"status": "ok", "exit_code": 0}
    ]
