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
import helpers
from app.db import SessionLocal, engine, init_db
from app.main import app
from app.models import Conversation, Message
from app.runtime import service


async def create(client, agent, name):
    path = Path(os.environ["CODA_TEST_ROOT"]) / name
    path.mkdir()
    r = await client.post("/api/conversations", json={
        "agent_profile_id": agent["id"], "workspace_dir": str(path)
    })
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def prepare(cid):
    payload = SimpleNamespace(content="你好", attachments=None, workspace_dir=None, reset_session=False)
    async with SessionLocal() as s:
        return await service.prepare_run(s, cid, payload)


async def observe(cid):
    async with SessionLocal() as s:
        states = list((await s.execute(select(Message.status).where(
            Message.conversation_id == cid, Message.role == "assistant"
        ))).scalars())
        return states, bool(service.registry.active_for(cid))


async def retry(cid):
    async with SessionLocal() as s:
        c = await s.get(Conversation, cid)
        c.session_id = "10000000-0000-4000-a000-000000000001"
        s.add(Message(conversation_id=cid, role="user", content="旧问题"))
        s.add(Message(conversation_id=cid, role="assistant", content="上一轮完整答复", status="complete"))
        await s.commit()
    first = await prepare(cid)
    await service.abort_prepared(first)
    second = await prepare(cid)
    try:
        results = [
            (p.ctx.session_id, "上一轮完整答复" in p.ctx.prompt,
             "--resume" in p.definition.build_invocation(p.ctx).argv)
            for p in (first, second)
        ]
        print("R4c 新隔离目录首次启动中止，随后重试。两次 (会话 ID, 回放历史, --resume)", results)
        return results == [(None, True, False), (None, True, False)]
    finally:
        await service.abort_prepared(second)


async def cancel_at_refresh(cid, *, remote=False):
    entered = asyncio.Event()

    original = SessionLocal.class_.refresh

    async def fake_device(*args, **kwargs):
        return SimpleNamespace(kind="remote", workspace_dir=None)

    async def pause(session, obj, *args, **kwargs):
        if isinstance(obj, Message):
            entered.set()
            await asyncio.Event().wait()
        return await original(session, obj, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        if remote:
            mp.setattr(service, "_bound_device", fake_device)
        mp.setattr(SessionLocal.class_, "refresh", pause)
        task = asyncio.create_task(prepare(cid))
        await asyncio.wait_for(entered.wait(), 8)
        task.cancel()
        result, = await asyncio.gather(task, return_exceptions=True)
    states, active = await observe(cid)
    print("R7c 提交后、准备返回前取消", "远端替身" if remote else "本地",
          type(result).__name__, states, "仍有活动运行", active)
    return isinstance(result, asyncio.CancelledError) and "streaming" not in states and not active


async def cancel_at_remote_refresh(cid):
    return await cancel_at_refresh(cid, remote=True)


async def cancel_at_abort(cid):
    p = await prepare(cid)
    entered = asyncio.Event()
    proceed = asyncio.Event()
    original = SessionLocal.class_.execute

    async def pause(s, stmt, *args, **kwargs):
        if getattr(stmt, "is_update", False):
            entered.set()
            await asyncio.wait_for(proceed.wait(), 8)
        return await original(s, stmt, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(SessionLocal.class_, "execute", pause)
        task = asyncio.create_task(service.abort_prepared(p))
        await asyncio.wait_for(entered.wait(), 8)
        task.cancel()
        proceed.set()
        result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 8)
    await asyncio.wait_for(service.abort_prepared(p), 8)
    states, active = await observe(cid)
    print("R7d 启动失败收尾中被取消，再次调用收尾", type(result).__name__, states, "仍有活动运行", active)
    if active:
        try:
            next_run = await prepare(cid)
        except service.ConfigurationError as exc:
            print("下一轮发送结果", str(exc))
        else:
            await service.abort_prepared(next_run)
    return isinstance(result, asyncio.CancelledError) and states in (["error"], ["interrupted"]) and not active


async def main():
    try:
        await init_db()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            a = await helpers.make_agent(client, type_id="claude-code", options={})
            results = []
            for fn in (retry, cancel_at_refresh, cancel_at_remote_refresh, cancel_at_abort):
                cid = await create(client, a, fn.__name__)
                results.append(await asyncio.wait_for(fn(cid), timeout=30))
            return int(not all(results))
    finally:
        await engine.dispose()


sys.exit(asyncio.run(main()))
