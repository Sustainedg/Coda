"""在仓库根目录单独运行。只创建临时库，不启动模型或生产桥接。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import httpx
import pytest
from sqlalchemy import select

if __name__ != "__main__":
    raise SystemExit("请单独运行本脚本")

backend = Path.cwd() / "backend"
if not (backend / "conftest.py").is_file():
    raise SystemExit("请从 Coda 仓库根目录运行")
sys.path[:0] = [str(backend), str(backend / "tests")]
import conftest  # 使用仓库隔离引导
from db_reset import assert_isolated_database

assert_isolated_database()
os.environ["HOME"] = os.environ["CODA_TEST_ROOT"]
import helpers
from app.agents.events import run_finished, text_delta
from app.db import SessionLocal, engine, init_db
from app.main import app
from app.models import Conversation, Message
from app.runtime import service
from app.schemas import SendMessage


async def create(client: httpx.AsyncClient, agent: dict, name: str) -> str:
    path = Path(os.environ["CODA_TEST_ROOT"]) / name
    path.mkdir()
    r = await client.post("/api/conversations", json={
        "agent_profile_id": agent["id"], "workspace_dir": str(path)
    })
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def prepare(cid: str) -> service.PreparedRun:
    payload = SendMessage(content="你好")
    async with SessionLocal() as s:
        return await service.prepare_run(s, cid, payload)


async def observe(cid: str) -> tuple[list[str], bool]:
    async with SessionLocal() as s:
        states = list((await s.execute(select(Message.status).where(
            Message.conversation_id == cid, Message.role == "assistant"
        ))).scalars())
        return states, bool(service.registry.active_for(cid))


async def reject_save() -> None:
    # 此处仅拒绝将本轮标记为成功，允许后续另开事务补写 error。
    async with engine.begin() as db:
        await db.exec_driver_sql("""
            CREATE TRIGGER fail_reply BEFORE UPDATE OF status ON messages
            WHEN NEW.role = 'assistant' AND NEW.status = 'complete'
            BEGIN SELECT RAISE(ABORT, '模拟回复保存失败'); END
        """)


async def allow_save() -> None:
    async with engine.begin() as db:
        await db.exec_driver_sql("DROP TRIGGER fail_reply")


async def regenerate(client: httpx.AsyncClient, cid: str) -> bool:
    """从真实 HTTP 入口观察重新生成的终态以及下一轮能否发送。"""
    async with SessionLocal() as s:
        c = await s.get(Conversation, cid)
        c.title = "隔离测试"
        await s.commit()

    async def stream(*args):
        yield text_delta("模拟回复")
        yield run_finished("ok")

    path = f"/api/conversations/{cid}"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(service, "stream_run", stream)
        first = await client.post(f"{path}/messages", json={"content": "首次发送"})
        assert first.status_code == 200
        async with SessionLocal() as s:
            old = (await s.execute(select(Message.id).where(
                Message.conversation_id == cid, Message.role == "assistant",
                Message.status == "complete",
            ))).scalar_one()
        await reject_save()
        try:
            response = await client.post(f"{path}/regenerate")
        finally:
            await allow_save()
        events = [json.loads(line[5:]) for line in response.text.splitlines()
                  if line.startswith("data:")]
        terminal = [e["payload"]["status"] for e in events if e["type"] == "run.finished"]
        states, active = await observe(cid)
        async with SessionLocal() as s:
            previous = await s.get(Message, old)
            kept = previous is not None and previous.status == "complete"
        retry = await client.post(f"{path}/messages", json={"content": "下一轮"})
    print("重生成回滚", states, "原回复保留", kept, "终态事件", terminal, "仍有活动运行", active,
          "下轮 HTTP", retry.status_code)
    return (kept and sorted(states) == ["complete", "error"] and terminal == ["error"]
            and not active and retry.status_code == 200)


async def reply(cid: str, mode: str) -> bool:
    """用真实的消息保存事务隔离验证回滚。仅替换模型流。"""
    async def stream(*args):
        yield text_delta("本轮回复")
        yield run_finished("ok")

    p = await prepare(cid)
    run = p.run
    if mode == "回滚":
        await reject_save()
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(service, "stream_run", stream)
            service.start_run(p)
            if mode == "立即取消":
                run.task.cancel()
            result, = await asyncio.wait_for(
                asyncio.gather(run.task, return_exceptions=True), 8
            )
            if mode == "立即取消":
                assert isinstance(result, asyncio.CancelledError)
            else:
                assert result is None, result

            async def drain():
                async for _ in run.subscribe():
                    pass

            try:
                await asyncio.wait_for(drain(), 3)
            except TimeoutError:
                print(mode, "订阅未关闭")
    finally:
        if mode == "回滚":
            await allow_save()

    states, active = await observe(cid)
    terminal = [e["payload"].get("status") for e in run.events if e["type"] == "run.finished"]
    try:
        other = await prepare(cid)
    except service.ConfigurationError as exc:
        print(mode, "重试被拒", str(exc))
        retried = False
    else:
        await service.abort_prepared(other)
        retried = True
    print(mode, "消息", states, "终态事件", terminal, "仍有活动运行", active,
          "已关闭", run.ended, "可重试", retried)
    state, event = {
        "对照": ("complete", "ok"),
        "回滚": ("error", "error"),
        "立即取消": ("interrupted", "cancelled"),
    }[mode]
    return states == [state] and terminal == [event] and not active and run.ended and retried


async def ack(cid: str, remote: bool) -> bool:
    """仅首次提交模拟驱动在真实提交之后报错，补写事务可正常运行。"""
    original = aiosqlite.Connection.commit
    hit = False

    async def fail(connection):
        nonlocal hit
        await original(connection)
        if not hit:
            hit = True
            raise aiosqlite.OperationalError("模拟提交确认失败")

    async def fake_device(*args, **kwargs):
        return SimpleNamespace(kind="remote", workspace_dir=None)

    with pytest.MonkeyPatch.context() as mp:
        if remote:
            mp.setattr(service, "_bound_device", fake_device)
        mp.setattr(aiosqlite.Connection, "commit", fail)
        try:
            p = await prepare(cid)
        except Exception as exc:
            print("提交确认异常", "远端" if remote else "本地", type(exc).__name__)
        else:
            await service.abort_prepared(p)
            raise AssertionError("提交确认异常没有传播")
    states, active = await observe(cid)
    print("提交确认异常", "消息", states, "仍有活动运行", active)
    return hit and states == ["error"] and not active


async def summon(cid: str, guest: dict, mode: str) -> bool:
    """Claude Code 主场，Codex 召唤。用真实的 Codex 解析器处理本地样例通知。"""
    await service.abort_prepared(await prepare(cid))
    old = "10000000-0000-4000-a000-000000000002"
    async with SessionLocal() as s:
        c = await s.get(Conversation, cid)
        c.session_id = old
        c.context_kernel_window_tokens = 200000
        for i in range(15):
            s.add(Message(conversation_id=cid, role="user", content=f"第{i}个问题"))
            s.add(Message(conversation_id=cid, role="assistant", content=f"第{i}个答复",
                          status="complete"))
        s.add(Message(conversation_id=cid, role="user", content="你好"))
        s.add(Message(conversation_id=cid, role="assistant", content="已有答复",
                      status="complete", context_tokens=40000))
        await s.commit()

    async def stream(definition, ctx, run):
        parser = definition.create_run(ctx)
        notices = {
            "窗口": '{"method":"thread/tokenUsage/updated","params":{"tokenUsage":{"modelContextWindow":32768}}}',
            "压缩": '{"method":"thread/compacted","params":{}}',
        }
        if mode in notices:
            events = list(definition.parse_line(notices[mode], parser))
            assert events, "样例未触发 Codex 上报"
            for event in events:
                yield event
        yield text_delta("好的")
        yield run_finished()

    async with SessionLocal() as s:
        p = await service.prepare_run(
            s, cid, SendMessage(content="另一位", summon_profile_id=guest["id"])
        )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(service, "stream_run", stream)
        service.start_run(p)
        await asyncio.wait_for(p.run.task, 8)
    async with SessionLocal() as s:
        c = await s.get(Conversation, cid)
        rows = await service.context_service.load_history(s, c)
        used, snapshot = service.context_service.estimate_conversation(rows, c, None)
        window = c.context_kernel_window_tokens
        compacted = c.context_kernel_compacted_at is not None
    follow = await prepare(cid)
    try:
        resumed = follow.ctx.session_id == old
        print("召唤", mode, "主场窗口", window, "内核压缩", compacted, "估算", used,
              "采用主场快照", snapshot, "下轮续接", resumed, follow.context_notices)
        return (p.run.status == "complete" and window == 200000 and not compacted
                and snapshot and resumed and follow.ctx.context_limit_tokens == 200000)
    finally:
        await service.abort_prepared(follow)


async def main() -> int:
    try:
        await init_db()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            a = await helpers.make_agent(client, type_id="claude-code", options={})
            b = await helpers.make_agent(client, type_id="codex", options={})
            results = []
            for mode in ("对照", "回滚", "立即取消"):
                results.append(await reply(await create(client, a, mode), mode))
            cid = await create(client, a, "重生成")
            results.append(await asyncio.wait_for(regenerate(client, cid), 20))
            for remote in (False, True):
                results.append(await ack(await create(client, a, f"提交-{remote}"), remote))
            for mode in ("对照", "窗口", "压缩"):
                results.append(await summon(await create(client, a, f"召唤-{mode}"), b, mode))
            print(f"通过 {sum(results)}/{len(results)}")
            return int(not all(results))
    finally:
        await engine.dispose()


sys.exit(asyncio.run(main()))
