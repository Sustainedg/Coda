"""一次操作内的原子性、并发占用和历史路由回归。"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from app.db import SessionLocal
from app.runtime import service, titles
from app.runtime.manager import registry
from app.schemas import SendMessage
from helpers import make_agent


@pytest.fixture(autouse=True)
def disable_titles(monkeypatch):
    """用假内核验证消息，避免后台标题任务访问测试网关。"""
    monkeypatch.setattr(titles, "schedule", lambda *args: None)


async def new_chat(client: httpx.AsyncClient, agent: dict) -> str:
    response = await client.post("/api/conversations", json={"agent_profile_id": agent["id"]})
    assert response.status_code == 201
    return "/api/conversations/" + response.json()["id"]


async def test_invalid_credentials_roll_back_every_write(client: httpx.AsyncClient):
    agent = await make_agent(client)
    bad = {"name": "不应保存", "is_default": True, "credentials": [{"name": "MISSING_VALUE"}]}
    result = await client.post("/api/agents", json={**bad, "type_id": "custom-cli"})
    assert result.status_code == 422
    assert [a["id"] for a in (await client.get("/api/agents")).json()["items"]] == [agent["id"]]
    path = "/api/agents/" + agent["id"]
    result = await client.patch(path, json={**bad, "model": "other-model"})
    assert result.status_code == 422
    current = (await client.get(path)).json()
    assert current["is_default"]
    assert current["name"] == agent["name"]
    assert current["model"] == agent["model"]


async def test_history_keeps_route_and_can_continue_after_delete(client: httpx.AsyncClient):
    agent = await make_agent(client)
    path = "/api/agents/" + agent["id"]
    original = await new_chat(client, agent)
    assert (await client.patch(path, json={"model": "other-model"})).status_code == 200
    recent = await new_chat(client, agent)
    assert (await client.get(original)).json()["conversation"]["agent_model"] == agent["model"]
    assert (await client.get(recent)).json()["conversation"]["agent_model"] == "other-model"
    assert (await client.delete(path)).status_code == 204
    async with SessionLocal() as session:
        prepared = await service.prepare_run(session, original.split("/")[-1], SendMessage(content="继续"))
        try:
            assert prepared.ctx.model == agent["model"]
        finally:
            registry.finish(prepared.run)
    assert (await client.post(recent + "/messages", json={"content": "继续"})).status_code == 200


async def test_prepare_excludes_competing_turns(client: httpx.AsyncClient, monkeypatch):
    path = await new_chat(client, await make_agent(client))
    cid = path.split("/")[-1]
    entered, proceed = asyncio.Event(), asyncio.Event()
    original = service._bound_device

    async def hold(*args, **kwargs):
        entered.set()
        await proceed.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(service, "_bound_device", hold)
    async with SessionLocal() as session:
        task = asyncio.create_task(service.prepare_run(session, cid, SendMessage(content="第一轮")))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert (await client.post(path + "/regenerate")).status_code == 409
            assert (await client.post(path + "/messages", json={"content": "竞争"})).status_code == 409
        finally:
            proceed.set()
            prepared = await task
        try:
            assert (await client.post(path + "/regenerate")).status_code == 409
            assert len((await client.get(path)).json()["messages"]) == 2
            with pytest.raises(RuntimeError, match="重复登记"):
                registry.register(cid, "竞争者")
        finally:
            registry.finish(prepared.run)
    assert not registry.busy(cid)


async def test_regenerate_only_replaces_on_success(client: httpx.AsyncClient, monkeypatch):
    from app.agents.events import error, run_finished

    path = await new_chat(client, await make_agent(client))
    assert (await client.post(path + "/regenerate")).status_code == 409
    assert (await client.post(path + "/messages", json={"content": "原问题"})).status_code == 200
    old = (await client.get(path)).json()["messages"]
    assert old[-1]["status"] == "complete"

    async def failed(*args):
        yield error("模拟失败")
        yield run_finished("error")

    with monkeypatch.context() as patch:
        patch.setattr(service, "stream_run", failed)
        await client.post(path + "/regenerate")
    assert (await client.get(path)).json()["messages"][:2] == old
    assert (await client.post(path + "/regenerate")).status_code == 200
    new = (await client.get(path)).json()["messages"]
    assert len(new) == 2 and new[0] == old[0]
    assert new[1]["status"] == "complete" and new[1]["id"] != old[1]["id"]


async def test_slow_subscriber_replays_without_losing_events():
    from app.runtime.manager import ActiveRun

    run = ActiveRun("运行", "对话", "智能体")
    slow, fast = run.subscribe(), run.subscribe()
    waiting = asyncio.create_task(anext(fast))
    await asyncio.sleep(0)
    run.publish({"seq": 0})
    assert await waiting == await anext(slow) == {"seq": 0}
    for i in range(1, 101):
        run.publish({"seq": i})
        assert await anext(fast) == {"seq": i}
    run.close()
    assert [event["seq"] async for event in slow] == list(range(1, 101))
    assert [event["seq"] async for event in run.subscribe()] == list(range(101))


def test_route_migration_preserves_old_rows():
    from sqlalchemy import create_engine

    from app.db import _add_missing_columns
    from app.models import ADDITIVE_COLUMNS

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT)")
        conn.exec_driver_sql("INSERT INTO conversations VALUES ('old', '历史对话')")
        for _ in range(2):
            _add_missing_columns(conn, ADDITIVE_COLUMNS)
        row = conn.exec_driver_sql("SELECT title, route_snapshot FROM conversations").one()
        assert tuple(row) == ("历史对话", None)
    engine.dispose()


async def test_history_skips_large_parts_but_keeps_tool_turns(client: httpx.AsyncClient):
    from sqlalchemy import inspect

    from app.models import Conversation, Message
    from app.runtime import context

    path = await new_chat(client, await make_agent(client))
    cid = path.split("/")[-1]
    async with SessionLocal() as session:
        for content in ("可见正文", ""):
            session.add(Message(conversation_id=cid, role="assistant", content=content,
                                parts=[{"kind": "tool_call", "name": "查询"}]))
        await session.commit()
    async with SessionLocal() as session:
        chat = await session.get(Conversation, cid)
        rows = await context.load_history(session, chat)
        assert "parts" in inspect(rows[0]).unloaded
        assert len(context.active_messages(rows, chat)) == 2
        assert rows[1].parts[0]["name"] == "查询"
        chat.session_id = "会话"
        rows = await context.load_history(session, chat)
        assert rows[0].parts[0]["name"] == "查询"


async def test_cancelled_regeneration_keeps_original(client: httpx.AsyncClient, monkeypatch):
    from app.agents.events import run_finished

    path = await new_chat(client, await make_agent(client))
    await client.post(path + "/messages", json={"content": "不要丢失"})
    old = (await client.get(path)).json()["messages"]

    async def cancelled(*args):
        yield run_finished("cancelled")

    monkeypatch.setattr(service, "stream_run", cancelled)
    await client.post(path + "/regenerate")
    messages = (await client.get(path)).json()["messages"]
    assert messages[:2] == old and messages[-1]["status"] == "interrupted"


async def test_kernel_switch_preserves_old_execution(client: httpx.AsyncClient):
    agent = await make_agent(client)
    path = await new_chat(client, agent)
    result = await client.patch("/api/agents/" + agent["id"], json={
        "type_id": "openai-harness", "options": {}, "gateway_id": None, "model": "新模型",
    })
    assert result.status_code == 200
    async with SessionLocal() as session:
        prepared = await service.prepare_run(session, path.split("/")[-1], SendMessage(content="继续"))
        try:
            assert prepared.definition.id == agent["type_id"]
            assert prepared.gateway.id == agent["gateway_id"]
            assert prepared.ctx.options["command"] == agent["options"]["command"]
        finally:
            registry.finish(prepared.run)


async def test_regeneration_checks_auto_device_before_writing(client: httpx.AsyncClient, monkeypatch):
    from types import SimpleNamespace

    from app.models import Conversation

    path = await new_chat(client, await make_agent(client))
    await client.post(path + "/messages", json={"content": "原问题"})
    old = (await client.get(path)).json()["messages"]
    async with SessionLocal() as session:
        chat = await session.get(Conversation, path.split("/")[-1])
        chat.device_id = service.device_service.AUTO_DEVICE_ID
        await session.commit()

    async def remote(*args, **kwargs):
        return SimpleNamespace(kind="remote")

    monkeypatch.setattr(service.device_service, "pick_online_device", remote)
    response = await client.post(path + "/regenerate")
    assert response.status_code == 409 and "远程" in response.json()["detail"]
    assert (await client.get(path)).json()["messages"] == old
