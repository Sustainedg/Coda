"""在仓库根目录单独运行。只创建临时库，不启动模型或生产桥接。"""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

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
from app.db import SessionLocal, engine, init_db
from app.main import app
from app.models import Conversation, Message
from app.runtime import service
from app.schemas import SendMessage


async def create(client, agent, name):
    path = Path(os.environ["CODA_TEST_ROOT"]) / name
    path.mkdir()
    r = await client.post("/api/conversations", json={
        "agent_profile_id": agent["id"], "workspace_dir": str(path)
    })
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def prepare(cid):
    payload = SendMessage(content="你好")
    async with SessionLocal() as s:
        return await service.prepare_run(s, cid, payload)


async def observe(cid):
    async with SessionLocal() as s:
        states = list((await s.execute(select(Message.status).where(
            Message.conversation_id == cid, Message.role == "assistant"
        ))).scalars())
        return states, bool(service.registry.active_for(cid))


async def cancel_at_commit(cid, remote):
    import aiosqlite

    entered = asyncio.Event()
    release = asyncio.Event()
    original = aiosqlite.Connection.commit

    async def fake_device(*args, **kwargs):
        return SimpleNamespace(kind="remote", workspace_dir=None)

    # 真实提交完成后暂停驱动返回，通过另一条连接确认消息确实可见。
    async def pause(connection):
        await original(connection)
        if not entered.is_set():
            entered.set()
            await asyncio.wait_for(release.wait(), 8)

    with pytest.MonkeyPatch.context() as mp:
        if remote:
            mp.setattr(service, "_bound_device", fake_device)
        mp.setattr(aiosqlite.Connection, "commit", pause)
        task = asyncio.create_task(prepare(cid))
        await asyncio.wait_for(entered.wait(), 8)
        before, _ = await observe(cid)
        task.cancel()
        release.set()
        result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 8)
    states, active = await observe(cid)
    print("R7e", "远端替身" if remote else "本地", "取消前", before, type(result).__name__, "取消后", states, "仍有活动运行", active)
    return before == ["streaming"] and isinstance(result, asyncio.CancelledError) and states == ["interrupted"] and not active


async def cancel_invalidation(cid):
    entered = asyncio.Event()
    release = asyncio.Event()
    original = SessionLocal.class_.execute

    async def pause(s, stmt, *args, **kwargs):
        if (getattr(stmt, "is_update", False) and stmt.table.name == Conversation.__tablename__
                and not entered.is_set()):
            entered.set()
            await asyncio.wait_for(release.wait(), 8)
        return await original(s, stmt, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(SessionLocal.class_, "execute", pause)
        task = asyncio.create_task(prepare(cid))
        await asyncio.wait_for(entered.wait(), 8)
        task.cancel()
        release.set()
        result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 8)
        assert isinstance(result, asyncio.CancelledError), type(result)


async def summon(client, cid, other_id, reset):
    from fastapi import HTTPException
    from app.api import conversations

    await service.abort_prepared(await prepare(cid))
    old = "10000000-0000-4000-a000-000000000002"
    async with SessionLocal() as s:
        c = await s.get(Conversation, cid)
        c.session_id = old
        await s.commit()

    reached = False

    def stop_before_model(prepared):
        nonlocal reached
        reached = True
        raise HTTPException(status_code=503, detail="模拟启动前中止")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(conversations, "start_run", stop_before_model)
        response = await client.post(f"/api/conversations/{cid}/messages", json={
            "content": "你好", "summon_profile_id": other_id, "reset_session": reset,
        })
        status = "已进入启动阶段" if reached else response.status_code
    async with SessionLocal() as s:
        saved = (await s.get(Conversation, cid)).session_id
    print("R4e 召唤", "重置" if reset else "普通", status, "主场会话保留", saved == old)
    return saved == old and (status == "已进入启动阶段" or (reset and status in (409, 422)))


async def retry(cid, mode, existing):
    if existing:
        # 在写入旧会话之前正常建好目录，作为无需强制失效的对照。
        await service.abort_prepared(await prepare(cid))
    old = "10000000-0000-4000-a000-000000000001"
    async with SessionLocal() as s:
        c = await s.get(Conversation, cid)
        c.session_id = old
        s.add(Message(conversation_id=cid, role="user", content="旧问题"))
        s.add(Message(conversation_id=cid, role="assistant", content="上一轮完整答复", status="complete"))
        await s.commit()

    async def fail(*args, **kwargs):
        raise service.mcp_execution.McpError("模拟物化失败")

    if mode == "取消失效写入":
        await cancel_invalidation(cid)
    else:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(service, "prepare_mcp_home", fail)
            async with SessionLocal() as s:
                try:
                    if mode == "重生成":
                        await service.regenerate_last(s, cid)
                    else:
                        payload = SendMessage(content="你好", reset_session=mode == "重置")
                        await service.prepare_run(s, cid, payload)
                except service.ConfigurationError as exc:
                    assert "模拟物化失败" in str(exc), str(exc)
                    await s.rollback()
                else:
                    raise AssertionError("未触发物化失败")
    async with SessionLocal() as s:
        saved = (await s.get(Conversation, cid)).session_id
    p = await prepare(cid)
    try:
        result = (saved, p.ctx.session_id, "上一轮完整答复" in p.ctx.prompt,
                  "--resume" in p.definition.build_invocation(p.ctx).argv)
        expected = (old, old, False, True) if existing else (None, None, True, False)
        print("R4d", "已有目录" if existing else "新目录", mode, "回滚后和重试时的会话、回放、续接", result)
        return result == expected
    finally:
        await service.abort_prepared(p)


async def before_consume(cid, cancel):
    cards = service.task_card_mcp
    entered = asyncio.Event()
    original = SessionLocal.class_.get

    async def read(s, entity, key, *args, **kwargs):
        if entity is Conversation and key == cid and not entered.is_set():
            entered.set()
            if cancel:
                await asyncio.wait_for(asyncio.Event().wait(), 8)
            raise RuntimeError("模拟后台首次读取对话失败")
        return await original(s, entity, key, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(service.get_settings(), "task_card_mcp", True)
        async with SessionLocal() as s:
            p = await service.prepare_run(s, cid, SendMessage(content="请帮我更新任务卡并总结本轮的进度"))
        key = p.mcp_task_context_id
        assert key and key in cards._contexts
        try:
            mp.setattr(SessionLocal.class_, "get", read)
            service.start_run(p)
            await asyncio.wait_for(entered.wait(), 8)
            if cancel:
                p.run.task.cancel()
            result, = await asyncio.wait_for(asyncio.gather(p.run.task, return_exceptions=True), 8)
            if cancel:
                assert isinstance(result, asyncio.CancelledError)
            else:
                assert result is None
            states, active = await observe(cid)
            remains = key in cards._contexts
            print("R7f 后台首次读取", "取消" if cancel else "异常", states,
                  "仍有活动运行", active, "任务卡仍登记", remains)
            return states == ["interrupted" if cancel else "error"] and not active and not remains
        finally:
            cards.finish(key, "failed")


async def main():
    try:
        await init_db()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            a = await helpers.make_agent(client, type_id="claude-code", options={})
            results = []
            for existing in (False, True):
                for mode in ("普通", "重生成", "重置"):
                    cid = await create(client, a, f"{mode}-{int(existing)}")
                    results.append(await asyncio.wait_for(retry(cid, mode, existing), timeout=45))
            cid = await create(client, a, "取消失效写入")
            results.append(await retry(cid, "取消失效写入", False))
            b = await helpers.make_agent(client, type_id="claude-code", options={})
            for reset in (False, True):
                cid = await create(client, a, f"召唤-{int(reset)}")
                results.append(await summon(client, cid, b["id"], reset))
            for remote in (False, True):
                cid = await create(client, a, "远端" if remote else "本地")
                results.append(await asyncio.wait_for(cancel_at_commit(cid, remote), timeout=30))
            for cancel in (False, True):
                cid = await create(client, a, f"后台-{int(cancel)}")
                results.append(await before_consume(cid, cancel))
            print(f"通过 {sum(results)}/{len(results)}")
            return int(not all(results))
    finally:
        await engine.dispose()


sys.exit(asyncio.run(main()))
