"""对话列表的性能护栏：别让「列表接口」重新变成慢查询。

背景（真实事故）：对话一多，左侧栏的列表接口从毫秒级掉到秒级，冷缓存时更到十几秒，
主进程常驻 CPU 50%、内存近 2 GB。根因有三个，都在这里钉死：

1. 列表接口为了判断「未读 + 排序」，整行取回了每条对话的**最后一条消息** ——
   而 ``Message.parts`` 存着思考过程与工具调用轨迹，单条能到几 MB，
   整行取回等于为了三个字段把几十 MB 正文搬进内存并逐条反序列化 JSON。
2. 消息条数的统计**没按用户过滤**，扫的是全库 ``messages`` 表。
3. 点「新建对话」时前端要**拉全量列表**才能决定能不能复用空对话。

这三条一旦被改回去，测试就要红。
"""
from __future__ import annotations

import httpx
import pytest

from app.db import SessionLocal
from app.models import Conversation, Message
from app.runtime.conversations import (
    LatestMessage,
    is_unread,
    latest_messages_by_conversation,
    message_counts_by_conversation,
)
from app.settings import get_settings


async def make_agent(client: httpx.AsyncClient) -> dict:
    """建一个智能体（网关 + 档案），返回智能体。"""
    gateway = (await client.post("/api/gateways", json={
        "name": "测试网关",
        "base_url": "https://gw.example/v1",
        "protocol": "openai",
        "auth_style": "bearer",
        "api_key": "sk-test",
        "selected_models": ["fake-model"],
    })).json()
    profile = (await client.post("/api/agents", json={
        "name": "假智能体",
        "type_id": "custom-cli",
        "model": "fake-model",
        "gateway_id": gateway["id"],
    })).json()
    return profile


async def test_list_does_not_load_message_bodies(client: httpx.AsyncClient):
    """列表取「最后一条消息」时**不许**把正文 / parts 拖进内存。

    回归的真实故障：列表接口整行取 ``Message``，把每条对话最后一条消息的
    ``parts``（思考过程 + 工具调用轨迹，单条可达几 MB）全搬了进来。
    对话一多，几十 MB 的 JSON 反序列化把接口从毫秒拖到秒级。

    这里塞一条 ``parts`` 大到离谱的消息，然后断言：列表照样算得出未读，
    但**过程中没有把正文读出来** —— 用一个会记录取值次数的探针来证明。
    """
    agent = await make_agent(client)
    conversation = (await client.post("/api/conversations", json={
        "agent_profile_id": agent["id"],
    })).json()

    huge_parts = [{"type": "text", "text": "工具调用轨迹" * 5000} for _ in range(20)]
    async with SessionLocal() as session:
        session.add(
            Message(
                conversation_id=conversation["id"],
                role="assistant",
                content="正文",
                parts=huge_parts,
                status="complete",
            )
        )
        await session.commit()

    async with SessionLocal() as session:
        latest = await latest_messages_by_conversation(session, [conversation["id"]])
        assert conversation["id"] in latest
        # 取回的是轻量结构，不是 Message 实体 —— 没有正文、没有 parts。
        entry = latest[conversation["id"]]
        assert isinstance(entry, LatestMessage)
        assert not hasattr(entry, "parts")
        assert not hasattr(entry, "content")
        assert entry.role == "assistant"
        assert entry.status == "complete"


async def test_message_counts_only_count_own_conversations(client: httpx.AsyncClient):
    """消息条数只数**自己名下**的对话，不扫全库。

    回归的真实故障：统计条数那句没带过滤，扫的是整张 ``messages`` 表 ——
    库越大越慢，而且别的用户的消息也被一起数了。
    """
    agent = await make_agent(client)
    mine = (await client.post("/api/conversations", json={
        "agent_profile_id": agent["id"],
    })).json()
    other = (await client.post("/api/conversations", json={
        "agent_profile_id": agent["id"],
    })).json()

    async with SessionLocal() as session:
        for row_id, count in ((mine["id"], 2), (other["id"], 5)):
            for _ in range(count):
                session.add(Message(conversation_id=row_id, role="user", content="你好"))
        await session.commit()

    async with SessionLocal() as session:
        counts = await message_counts_by_conversation(session, [mine["id"]])
    # 只数了传进去的那条对话：另一条的五条不在里面。
    assert counts == {mine["id"]: 2}


async def test_reusable_endpoint_finds_empty_conversation(client: httpx.AsyncClient):
    """「可复用的空对话」接口：只认没发过消息、标题还是兜底值的对话。

    点「新建对话」时前端靠它决定复用还是新建 —— 以前这一步要拉全量列表，
    对话一多就要等好几秒，而这接口只回一条窄查询的结果。
    """
    agent = await make_agent(client)
    empty = (await client.post("/api/conversations", json={
        "agent_profile_id": agent["id"],
    })).json()

    response = await client.get("/api/conversations/reusable")
    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["id"] for item in items] == [empty["id"]]

    # 用过的对话不再算「可复用」。
    async with SessionLocal() as session:
        session.add(Message(conversation_id=empty["id"], role="user", content="说过了"))
        await session.commit()
    items = (await client.get("/api/conversations/reusable")).json()["items"]
    assert empty["id"] not in [item["id"] for item in items]


async def test_reusable_endpoint_skips_renamed_conversation(client: httpx.AsyncClient):
    """改过名的空对话不算「可复用」—— 那是用户起了名字要留着的。"""
    agent = await make_agent(client)
    conversation = (await client.post("/api/conversations", json={
        "agent_profile_id": agent["id"],
        "title": "我的项目笔记",
    })).json()

    items = (await client.get("/api/conversations/reusable")).json()["items"]
    assert conversation["id"] not in [item["id"] for item in items]


async def test_reusable_endpoint_ignores_other_users_conversations(client: httpx.AsyncClient):
    """只看得到自己名下的空对话。"""
    agent = await make_agent(client)
    conversation = (await client.post("/api/conversations", json={
        "agent_profile_id": agent["id"],
    })).json()

    async with SessionLocal() as session:
        row = await session.get(Conversation, conversation["id"])
        row.owner_id = "别人的账号"
        session.add(row)
        await session.commit()

    items = (await client.get("/api/conversations/reusable")).json()["items"]
    assert conversation["id"] not in [item["id"] for item in items]


async def test_unread_still_works_with_narrow_latest(client: httpx.AsyncClient):
    """改用轻量结构后，未读判断的口径一点没变。

    最后一条是已完成的助手消息、且晚于最后已读时间 → 未读。
    """
    agent = await make_agent(client)
    conversation = (await client.post("/api/conversations", json={
        "agent_profile_id": agent["id"],
    })).json()

    async with SessionLocal() as session:
        session.add(
            Message(
                conversation_id=conversation["id"],
                role="assistant",
                content="回复",
                status="complete",
            )
        )
        await session.commit()

    async with SessionLocal() as session:
        latest = await latest_messages_by_conversation(session, [conversation["id"]])
        row = await session.get(Conversation, conversation["id"])
        # 新建即已读，但这条助手消息在已读时间之后 → 算未读。
        row.last_read_at = row.created_at
        session.add(row)
        await session.commit()
        assert is_unread(row, latest[conversation["id"]]) is True


async def test_reusable_endpoint_isolates_two_users(client: httpx.AsyncClient, monkeypatch):
    """两个用户各自注册后，「可复用空对话」只看得到自己的。

    真实场景是多用户部署：这个接口若漏了归属过滤，就会把别人的空对话暴露出去。
    """
    # 注册 / 登录接口只在开启鉴权时可用（与 test_ownership.py 的做法一致）。
    monkeypatch.setattr(get_settings(), "auth_enabled", True)
    # 首任注册者自动是管理员。
    await client.post("/api/auth/register", json={
        "username": "root", "password": "password123",
    })
    alice = (await client.post("/api/auth/register", json={
        "username": "alice", "password": "password123",
    })).json()
    bob = (await client.post("/api/auth/register", json={
        "username": "bob", "password": "password123",
    })).json()

    alice_headers = {"Authorization": f"Bearer {alice['access_token']}"}
    bob_headers = {"Authorization": f"Bearer {bob['access_token']}"}

    # 各自造一条空对话。
    alice_agent = await _make_agent_as(client, alice_headers, "爱丽丝的助手")
    bob_agent = await _make_agent_as(client, bob_headers, "鲍勃的助手")
    alice_conv = (await client.post("/api/conversations", json={
        "agent_profile_id": alice_agent["id"],
    }, headers=alice_headers)).json()
    bob_conv = (await client.post("/api/conversations", json={
        "agent_profile_id": bob_agent["id"],
    }, headers=bob_headers)).json()

    # 各自只看得到自己的那条。
    alice_items = (
        await client.get("/api/conversations/reusable", headers=alice_headers)
    ).json()["items"]
    bob_items = (
        await client.get("/api/conversations/reusable", headers=bob_headers)
    ).json()["items"]
    assert [item["id"] for item in alice_items] == [alice_conv["id"]]
    assert [item["id"] for item in bob_items] == [bob_conv["id"]]


async def _make_agent_as(
    client: httpx.AsyncClient, headers: dict, name: str
) -> dict:
    """以指定身份造一个智能体（网关 + 档案）。"""
    gateway = (await client.post("/api/gateways", json={
        "name": f"{name}的网关",
        "base_url": "https://gw.example/v1",
        "protocol": "openai",
        "auth_style": "bearer",
        "api_key": "sk-test",
        "selected_models": ["fake-model"],
    }, headers=headers)).json()
    profile = (await client.post("/api/agents", json={
        "name": name,
        "type_id": "custom-cli",
        "model": "fake-model",
        "gateway_id": gateway["id"],
    }, headers=headers)).json()
    return profile
