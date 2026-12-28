"""增量复审 R7e / R7f / R4d / R4e 的正式回归测试。

覆盖提交窗口取消、提交失败回滚、后台首次读取失败/取消、任务卡与受管资源
释放、清理中取消、新隔离目录导致的会话失效及召唤重置隔离。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import httpx
import pytest
from sqlalchemy import select

import helpers
from app.agents.events import run_finished, text_delta
from app.api import conversations as conversations_api
from app.db import SessionLocal
from app.models import AgentProfile, Conversation, Message
from app.runtime import isolation, mcp_bridge, mcp_execution, mcp_secrets, recording_gateway
from app.runtime import service, task_card_mcp
from app.schemas import SendMessage


@pytest.fixture(autouse=True)
def _clean_task_card_contexts():
    """任务卡绑定是进程内状态，用例前后都清空避免串扰。"""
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


async def _saved_session(cid: str) -> str | None:
    async with SessionLocal() as session:
        row = await session.get(Conversation, cid)
        assert row is not None
        return row.session_id


async def _seed_history(cid: str, old_session: str = "10000000-0000-4000-a000-000000000001") -> None:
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


# ---------------------------------------------------------------------------
# R7e：数据库提交完成但调用尚未返回时取消 / 提交失败回滚 / 提交后异常 / 重生成
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_r7e_cancel_after_commit_before_return_marks_interrupted(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    remote: bool,
):
    cid, _agent = await _conversation(client, tmp_path, f"r7e-{remote}")
    entered = asyncio.Event()
    release = asyncio.Event()
    original_commit = aiosqlite.Connection.commit

    async def pause_commit(connection):
        await original_commit(connection)
        if not entered.is_set():
            entered.set()
            await asyncio.wait_for(release.wait(), 8)

    async def fake_device(*_args, **_kwargs):
        return SimpleNamespace(kind="remote", workspace_dir=None)

    with pytest.MonkeyPatch.context() as mp:
        if remote:
            mp.setattr(service, "_bound_device", fake_device)
        mp.setattr(aiosqlite.Connection, "commit", pause_commit)

        async def run_prepare():
            async with SessionLocal() as session:
                return await service.prepare_run(session, cid, SendMessage(content="你好"))

        task = asyncio.create_task(run_prepare())
        await asyncio.wait_for(entered.wait(), 8)
        # 另一条连接已经能读到已提交的 streaming 占位消息，随后取消准备任务。
        assert await _assistant_statuses(cid) == ["streaming"]
        task.cancel()
        release.set()
        (result,) = await asyncio.wait_for(
            asyncio.gather(task, return_exceptions=True), 8
        )
    assert isinstance(result, asyncio.CancelledError)
    assert await _assistant_statuses(cid) == ["interrupted"]
    assert service.registry.active_for(cid) is None


@pytest.mark.asyncio
async def test_r7e_commit_failure_rolls_back_without_fabricating_and_allows_retry(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cid, _agent = await _conversation(client, tmp_path, "r7e-rollback")
    original_commit = SessionLocal.class_.commit

    async def fail_commit(self):
        raise RuntimeError("模拟提交失败")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(SessionLocal.class_, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="模拟提交失败"):
            async with SessionLocal() as session:
                await service.prepare_run(session, cid, SendMessage(content="你好"))
    # 真正未提交：用户消息与助手消息都不存在，也不得被补造成终态。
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
    assert SessionLocal.class_.commit is original_commit
    # 失败后对话占用已释放，下一轮可正常准备。
    async with SessionLocal() as session:
        prepared = await service.prepare_run(session, cid, SendMessage(content="重试"))
    try:
        assert prepared.assistant_message.id
    finally:
        await service.abort_prepared(prepared)


@pytest.mark.asyncio
async def test_r7e_post_commit_failure_cleans_task_card_and_managed_files(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, _agent = await _conversation(client, tmp_path, "r7e-post-commit")
    monkeypatch.setattr(service.get_settings(), "task_card_mcp", True)
    original_mcp = service.prepare_mcp_home
    managed_targets: list[Path] = []

    async def prepare_mcp_with_managed(*args, **kwargs):
        warnings = await original_mcp(*args, **kwargs)
        ctx = args[4]
        cleanup = kwargs.get("cleanup")
        home = Path(ctx.home_dir)
        mcp_secrets.write_managed_files(
            home, {"managed-secret.json": "secret-value"}, record=cleanup
        )
        managed_targets.append(home / "managed-secret.json")
        return warnings

    async def boom_trace(*_args, **_kwargs):
        raise RuntimeError("模拟提交后轨迹初始化失败")

    monkeypatch.setattr(service, "prepare_mcp_home", prepare_mcp_with_managed)
    monkeypatch.setattr(service, "_start_trace", boom_trace)
    with pytest.raises(RuntimeError, match="模拟提交后轨迹初始化失败"):
        async with SessionLocal() as session:
            await service.prepare_run(
                session,
                cid,
                SendMessage(content="请帮我更新任务卡并总结本轮的进度"),
            )
    assert managed_targets and not managed_targets[0].exists()
    assert await _assistant_statuses(cid) == ["error"]
    assert service.registry.active_for(cid) is None
    assert task_card_mcp._contexts == {}


@pytest.mark.asyncio
async def test_r7e_regenerate_commit_window_cancel_keeps_previous_reply(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, _agent = await _conversation(client, tmp_path, "r7e-regenerate")
    async with SessionLocal() as session:
        session.add(Message(conversation_id=cid, role="user", content="旧问题"))
        old = Message(
            conversation_id=cid, role="assistant", content="旧回复", status="complete"
        )
        session.add(old)
        await session.commit()
        old_id = old.id
    entered = asyncio.Event()
    release = asyncio.Event()
    original_commit = aiosqlite.Connection.commit

    async def pause_commit(connection):
        await original_commit(connection)
        if not entered.is_set():
            entered.set()
            await asyncio.wait_for(release.wait(), 8)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(aiosqlite.Connection, "commit", pause_commit)

        async def run_regen():
            async with SessionLocal() as session:
                return await service.regenerate_last(session, cid)

        task = asyncio.create_task(run_regen())
        await asyncio.wait_for(entered.wait(), 8)
        task.cancel()
        release.set()
        (result,) = await asyncio.wait_for(
            asyncio.gather(task, return_exceptions=True), 8
        )
    assert isinstance(result, asyncio.CancelledError)
    rows = await _assistant_rows(cid)
    old_row = next(row for row in rows if row.id == old_id)
    new_row = next(row for row in rows if row.id != old_id)
    assert old_row.status == "complete" and old_row.content == "旧回复"
    assert new_row.status == "interrupted"
    assert service.registry.active_for(cid) is None


# ---------------------------------------------------------------------------
# R7f：后台首次读取失败 / 取消后的完整收尾
# ---------------------------------------------------------------------------


async def _prepare_task_card_run(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
):
    cid, _agent = await _conversation(client, tmp_path, name)
    monkeypatch.setattr(service.get_settings(), "task_card_mcp", True)
    async with SessionLocal() as session:
        prepared = await service.prepare_run(
            session,
            cid,
            SendMessage(content="请帮我更新任务卡并总结本轮的进度"),
        )
    assert prepared.mcp_task_context_id
    home = Path(prepared.ctx.home_dir)
    assert (home / task_card_mcp.credential_rel_path(prepared.mcp_task_context_id)).is_file()
    # 受管文件与桥接租约由同一个清理记录持有。
    record = prepared.mcp_cleanup
    assert record is not None
    mcp_secrets.write_managed_files(
        home, {"managed-secret.json": "secret-value"}, record=record
    )
    record.bridge_lease_ids.append("lease-r7f-test")
    return cid, prepared


def _patch_first_read_failure(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cid: str,
    message_id: str | None,
    entity: type,
    cancel: bool,
    entered: asyncio.Event,
):
    original_get = SessionLocal.class_.get
    target = Conversation if entity is Conversation else Message
    target_key = cid if entity is Conversation else message_id

    async def read(session, model, key, *args, **kwargs):
        if model is target and key == target_key and not entered.is_set():
            entered.set()
            if cancel:
                await asyncio.wait_for(asyncio.Event().wait(), 8)
            raise RuntimeError("模拟后台首次读取失败")
        return await original_get(session, model, key, *args, **kwargs)

    monkeypatch.setattr(SessionLocal.class_, "get", read)


@pytest.mark.asyncio
@pytest.mark.parametrize("entity", [Conversation, Message])
@pytest.mark.parametrize("cancel", [False, True])
async def test_r7f_first_read_failure_or_cancel_settles_all_resources(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entity: type,
    cancel: bool,
):
    name = f"r7f-{entity.__name__}-{int(cancel)}"
    cid, prepared = await _prepare_task_card_run(client, tmp_path, monkeypatch, name)
    key = prepared.mcp_task_context_id
    assert key and key in task_card_mcp._contexts
    home = Path(prepared.ctx.home_dir)
    credential = home / task_card_mcp.credential_rel_path(key)
    assert credential.is_file()
    revoked: list[str] = []
    flushed: list[bool] = []

    class TraceSpy:
        async def flush(self) -> None:
            flushed.append(True)

    prepared.trace = TraceSpy()
    monkeypatch.setattr(
        recording_gateway.registry,
        "revoke_run",
        lambda run_id: revoked.append(run_id),
    )
    lease_calls: list[list[str]] = []

    async def release_leases(ids):
        lease_calls.append(list(ids))

    monkeypatch.setattr(mcp_bridge, "release_leases", release_leases)
    entered = asyncio.Event()
    _patch_first_read_failure(
        monkeypatch,
        cid=cid,
        message_id=prepared.assistant_message.id,
        entity=entity,
        cancel=cancel,
        entered=entered,
    )

    service.start_run(prepared)
    await asyncio.wait_for(entered.wait(), 8)
    if cancel:
        prepared.run.task.cancel()
    (result,) = await asyncio.wait_for(
        asyncio.gather(prepared.run.task, return_exceptions=True), 8
    )
    assert isinstance(result, asyncio.CancelledError) if cancel else result is None

    assert await _assistant_statuses(cid) == ["interrupted" if cancel else "error"]
    assert service.registry.active_for(cid) is None
    assert key not in task_card_mcp._contexts
    assert not credential.exists()
    assert not (home / "managed-secret.json").exists()
    assert prepared.mcp_cleanup is not None
    assert prepared.mcp_cleanup.files == []
    assert prepared.mcp_cleanup.bridge_lease_ids == []
    assert lease_calls == [["lease-r7f-test"]]
    assert revoked.count(prepared.run.id) >= 1
    assert flushed == [True]
    assert prepared.run.ended is True
    event_types = [event.get("type") for event in prepared.run.events]
    assert event_types.count("error") == 1
    assert event_types.count("run.finished") == 1
    # 重复收尾幂等，不重复发布终态事件。
    events_count = len(prepared.run.events)
    await service._ensure_settlement(
        prepared, cancelled=cancel, detail=None if cancel else "重复收尾"
    )
    assert len(prepared.run.events) == events_count

    # 下一轮可以正常发送（使用受控事件流替身，不启动真实模型）。
    async def fake_stream(*_args, **_kwargs):
        yield text_delta("下一轮回复")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", fake_stream)
    response = await client.post(
        f"/api/conversations/{cid}/messages", json={"content": "下一轮"}
    )
    assert response.status_code == 200, response.text
    rows = await _assistant_rows(cid)
    assert rows[-1].status == "complete"
    assert rows[-1].content == "下一轮回复"


@pytest.mark.asyncio
async def test_r7f_cleanup_step_failure_does_not_block_other_cleanup(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, prepared = await _prepare_task_card_run(client, tmp_path, monkeypatch, "r7f-aux-fail")
    key = prepared.mcp_task_context_id
    home = Path(prepared.ctx.home_dir)

    async def fail_leases(_ids):
        raise RuntimeError("模拟租约回收失败")

    def fail_revoke(_run_id):
        raise RuntimeError("模拟记录网关解绑失败")

    monkeypatch.setattr(mcp_bridge, "release_leases", fail_leases)
    monkeypatch.setattr(recording_gateway.registry, "revoke_run", fail_revoke)
    entered = asyncio.Event()
    _patch_first_read_failure(
        monkeypatch,
        cid=cid,
        message_id=prepared.assistant_message.id,
        entity=Conversation,
        cancel=False,
        entered=entered,
    )
    service.start_run(prepared)
    await asyncio.wait_for(entered.wait(), 8)
    await asyncio.wait_for(prepared.run.task, 8)
    assert await _assistant_statuses(cid) == ["error"]
    # 辅助清理失败不影响文件删除、任务卡收尾、运行登记释放与消息终态。
    assert not (home / "managed-secret.json").exists()
    assert prepared.mcp_cleanup is not None and prepared.mcp_cleanup.files == []
    assert key not in task_card_mcp._contexts
    assert service.registry.active_for(cid) is None
    assert prepared.run.ended is True


@pytest.mark.asyncio
async def test_r7f_cancel_during_background_settlement_still_completes(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, prepared = await _prepare_task_card_run(
        client, tmp_path, monkeypatch, "r7f-cancel-cleanup"
    )
    key = prepared.mcp_task_context_id
    entered = asyncio.Event()
    proceed = asyncio.Event()
    original_mark = service._mark_turn_terminal

    async def paused_mark(*args, **kwargs):
        entered.set()
        await asyncio.wait_for(proceed.wait(), 8)
        return await original_mark(*args, **kwargs)

    monkeypatch.setattr(service, "_mark_turn_terminal", paused_mark)
    first_read = asyncio.Event()
    _patch_first_read_failure(
        monkeypatch,
        cid=cid,
        message_id=prepared.assistant_message.id,
        entity=Conversation,
        cancel=False,
        entered=first_read,
    )
    service.start_run(prepared)
    await asyncio.wait_for(first_read.wait(), 8)
    await asyncio.wait_for(entered.wait(), 8)
    prepared.run.task.cancel()
    proceed.set()
    (result,) = await asyncio.wait_for(
        asyncio.gather(prepared.run.task, return_exceptions=True), 8
    )
    assert isinstance(result, asyncio.CancelledError)
    # 后台任务在收尾中被取消，收尾所有者仍完成终态写入与资源释放。
    assert await _assistant_statuses(cid) == ["error"]
    assert service.registry.active_for(cid) is None
    assert key not in task_card_mcp._contexts
    assert prepared.run.ended is True
    async with SessionLocal() as session:
        following = await service.prepare_run(session, cid, SendMessage(content="下一轮"))
    assert following.assistant_message.id
    await service.abort_prepared(following)


# ---------------------------------------------------------------------------
# R4d：新隔离目录建立后回滚 / 取消不得恢复失效会话
# ---------------------------------------------------------------------------


async def _warm_home(cid: str) -> None:
    """在写入旧会话之前先建好隔离目录，作为「已有有效目录」的对照。"""
    async with SessionLocal() as session:
        prepared = await service.prepare_run(session, cid, SendMessage(content="预热"))
    await service.abort_prepared(prepared)


async def _fail_prepare(cid: str, mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom_mcp(*_args, **_kwargs):
        raise mcp_execution.McpError("模拟物化失败")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(service, "prepare_mcp_home", boom_mcp)
        async with SessionLocal() as session:
            try:
                if mode == "重生成":
                    await service.regenerate_last(session, cid)
                else:
                    await service.prepare_run(
                        session,
                        cid,
                        SendMessage(content="你好", reset_session=mode == "重置"),
                    )
            except service.ConfigurationError as exc:
                assert "模拟物化失败" in str(exc)
                await session.rollback()
            else:
                raise AssertionError("未触发物化失败")


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("mode", ["普通", "重生成", "重置"])
async def test_r4d_failed_prepare_session_visibility_and_retry(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
    mode: str,
):
    cid, _agent = await _conversation(client, tmp_path, f"r4d-{mode}-{int(existing)}")
    if existing:
        await _warm_home(cid)
    old = "10000000-0000-4000-a000-000000000001"
    await _seed_history(cid, old)
    await _fail_prepare(cid, mode, monkeypatch)
    saved = await _saved_session(cid)
    async with SessionLocal() as session:
        retry = await service.prepare_run(session, cid, SendMessage(content="你好"))
    try:
        argv = retry.definition.build_invocation(retry.ctx).argv
        if existing:
            # 目录原本有效：准备失败回滚必须保留原会话并继续续接。
            assert saved == old
            assert retry.ctx.session_id == old
            assert "上一轮完整答复" not in retry.ctx.prompt
            assert "--resume" in argv and old in argv
        else:
            # 新目录已建立：旧会话物理失效，持久值、提示与真实 CLI 参数都不再续接旧 ID。
            assert saved is None
            assert retry.ctx.session_id is None
            assert "上一轮完整答复" in retry.ctx.prompt
            assert "--resume" not in argv
    finally:
        await service.abort_prepared(retry)


@pytest.mark.asyncio
async def test_r4d_cancel_during_invalidation_write_completes_before_retry(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, _agent = await _conversation(client, tmp_path, "r4d-cancel-invalidation")
    old = "10000000-0000-4000-a000-000000000001"
    await _seed_history(cid, old)
    entered = asyncio.Event()
    release = asyncio.Event()
    original_execute = SessionLocal.class_.execute

    async def pause_update(session, stmt, *args, **kwargs):
        if (
            getattr(stmt, "is_update", False)
            and stmt.table.name == Conversation.__tablename__
            and not entered.is_set()
        ):
            entered.set()
            await asyncio.wait_for(release.wait(), 8)
        return await original_execute(session, stmt, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(SessionLocal.class_, "execute", pause_update)

        async def run_prepare():
            async with SessionLocal() as session:
                return await service.prepare_run(
                    session, cid, SendMessage(content="你好")
                )

        task = asyncio.create_task(run_prepare())
        await asyncio.wait_for(entered.wait(), 8)
        assert await _saved_session(cid) == old
        task.cancel()
        release.set()
        (result,) = await asyncio.wait_for(
            asyncio.gather(task, return_exceptions=True), 8
        )
    assert isinstance(result, asyncio.CancelledError)
    # 取消传播前失效写入已完成，调用方 / 重试方立刻读到的就是已清空的值。
    assert await _saved_session(cid) is None
    async with SessionLocal() as session:
        retry = await service.prepare_run(session, cid, SendMessage(content="你好"))
    try:
        argv = retry.definition.build_invocation(retry.ctx).argv
        assert retry.ctx.session_id is None
        assert "上一轮完整答复" in retry.ctx.prompt
        assert "--resume" not in argv
    finally:
        await service.abort_prepared(retry)


@pytest.mark.asyncio
async def test_r4d_invalidation_write_failure_keeps_marker_and_retry_recovers(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cid, _agent = await _conversation(client, tmp_path, "r4d-marker-recovery")
    old = "10000000-0000-4000-a000-000000000001"
    await _seed_history(cid, old)
    marker = isolation.scope_home_root(cid) / isolation.SESSION_INVALIDATION_FILE

    async def boom_clear(*_args, **_kwargs):
        raise RuntimeError("模拟独立清除失败")

    async def boom_mcp(*_args, **_kwargs):
        raise mcp_execution.McpError("模拟物化失败")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(service, "prepare_mcp_home", boom_mcp)
        mp.setattr(service, "_clear_session_invalidation_row", boom_clear)
        async with SessionLocal() as session:
            with pytest.raises(service.ConfigurationError):
                await service.prepare_run(session, cid, SendMessage(content="你好"))
    assert marker.is_file()
    assert await _saved_session(cid) == old
    # 下次准备能凭持久标记识别旧会话已失效，重试清除并回放历史。
    assert old in isolation.pending_invalidated_sessions(isolation.scope_home_root(cid))
    async with SessionLocal() as session:
        retry = await service.prepare_run(session, cid, SendMessage(content="你好"))
    try:
        argv = retry.definition.build_invocation(retry.ctx).argv
        assert await _saved_session(cid) is None
        assert not marker.exists()
        assert retry.ctx.session_id is None
        assert "上一轮完整答复" in retry.ctx.prompt
        assert "--resume" not in argv
    finally:
        await service.abort_prepared(retry)


@pytest.mark.asyncio
async def test_r4d_new_session_is_resumed_without_old_history(
    client: httpx.AsyncClient, tmp_path: Path
):
    cid, _agent = await _conversation(client, tmp_path, "r4d-new-session")
    old = "10000000-0000-4000-a000-000000000001"
    await _seed_history(cid, old)
    # 新隔离目录：新会话建立前的准备不再续接旧 ID。
    async with SessionLocal() as session:
        first = await service.prepare_run(session, cid, SendMessage(content="你好"))
    try:
        assert first.ctx.session_id is None
        assert "--resume" not in first.definition.build_invocation(first.ctx).argv
    finally:
        await service.abort_prepared(first)
    new_session = "10000000-0000-4000-a000-000000000003"
    async with SessionLocal() as session:
        row = await session.get(Conversation, cid)
        assert row is not None
        row.session_id = new_session
        session.add(row)
        await session.commit()
    async with SessionLocal() as session:
        second = await service.prepare_run(session, cid, SendMessage(content="继续"))
    try:
        argv = second.definition.build_invocation(second.ctx).argv
        assert second.ctx.session_id == new_session
        assert "--resume" in argv and new_session in argv
        assert old not in argv
        assert "上一轮完整答复" not in second.ctx.prompt
    finally:
        await service.abort_prepared(second)


# ---------------------------------------------------------------------------
# R4e：召唤与 reset_session 的组合隔离
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", [False, True])
async def test_r4e_summon_with_or_without_reset_keeps_main_session(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reset: bool,
):
    from fastapi import HTTPException

    cid, _agent = await _conversation(client, tmp_path, f"r4e-summon-{int(reset)}")
    other = await helpers.make_agent(client, type_id="claude-code", options={})
    old = "10000000-0000-4000-a000-000000000002"
    async with SessionLocal() as session:
        main = await session.get(Conversation, cid)
        assert main is not None
        main.session_id = old
        session.add(main)
        await session.commit()
    reached: list[object] = []

    def stop_before_model(prepared):
        reached.append(prepared)
        raise HTTPException(status_code=503, detail="模拟启动前中止")

    async def compact_must_not_run(*_args, **_kwargs):
        raise AssertionError("召唤轮不应修改主场会话的压缩状态")

    monkeypatch.setattr(conversations_api, "start_run", stop_before_model)
    monkeypatch.setattr(service, "_auto_compact_context", compact_must_not_run)
    response = await client.post(
        f"/api/conversations/{cid}/messages",
        json={
            "content": "你好",
            "summon_profile_id": other["id"],
            "reset_session": reset,
        },
    )
    assert response.status_code == 503
    assert len(reached) == 1
    prepared = reached[0]
    assert prepared.persist_session is False
    assert prepared.ctx.session_id is None
    assert await _saved_session(cid) == old
    assert service.registry.active_for(cid) is None
    assert await _assistant_statuses(cid) == ["error"]


@pytest.mark.asyncio
async def test_r4e_host_reset_clears_session_and_start_failure_is_clean(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from fastapi import HTTPException

    cid, _agent = await _conversation(client, tmp_path, "r4e-host-reset-fail")
    old = "10000000-0000-4000-a000-000000000004"
    async with SessionLocal() as session:
        main = await session.get(Conversation, cid)
        assert main is not None
        main.session_id = old
        session.add(main)
        await session.commit()

    def stop_before_model(_prepared):
        raise HTTPException(status_code=503, detail="模拟启动前中止")

    monkeypatch.setattr(conversations_api, "start_run", stop_before_model)
    response = await client.post(
        f"/api/conversations/{cid}/messages",
        json={"content": "你好", "reset_session": True},
    )
    assert response.status_code == 503
    # 主场负责 reset_session：准备事务已提交清空；启动失败也必须收尾干净。
    assert await _saved_session(cid) is None
    assert service.registry.active_for(cid) is None
    assert await _assistant_statuses(cid) == ["error"]


@pytest.mark.asyncio
async def test_r4e_host_reset_success_then_next_turn_replays_history(
    client: httpx.AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from app.runtime import titles

    cid, _agent = await _conversation(client, tmp_path, "r4e-host-reset-ok")
    old = "10000000-0000-4000-a000-000000000005"
    await _seed_history(cid, old)

    async def fake_stream(*_args, **_kwargs):
        yield text_delta("重置后的答复")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", fake_stream)
    monkeypatch.setattr(titles, "schedule", lambda *_args, **_kwargs: None)
    response = await client.post(
        f"/api/conversations/{cid}/messages",
        json={"content": "重置后提问", "reset_session": True},
    )
    assert response.status_code == 200, response.text
    assert await _saved_session(cid) is None
    rows = await _assistant_rows(cid)
    assert rows[-1].status == "complete"
    assert rows[-1].content == "重置后的答复"
    # 下一轮仍没有旧会话可续接，必须回放历史且不带 --resume。
    async with SessionLocal() as session:
        following = await service.prepare_run(
            session, cid, SendMessage(content="下一轮")
        )
    try:
        argv = following.definition.build_invocation(following.ctx).argv
        assert following.ctx.session_id is None
        assert "重置后的答复" in following.ctx.prompt
        assert "--resume" not in argv
    finally:
        await service.abort_prepared(following)
