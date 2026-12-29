"""用量页性能护栏与技能索引一致性测试。

把「用量总览」不能退化的几条红线钉死：

1. 技能索引回填完成后，接口不再读取 ``messages.parts``，也不再访问 ``messages`` 表；
2. 账本汇总只投影标量列，绝不把 ``raw_usage`` / ``cost_pricing`` 大 JSON 拖进内存；
3. 没有技能调用时连 ``skills`` 表都不查；
4. 回填前后（回退路径 vs 轻量索引路径）返回的完整 JSON 逐字段一致；
5. 回填幂等、删消息 / 删对话时技能索引级联清理、实时写入与事务同进退。
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

import httpx
import pytest_asyncio
from sqlalchemy import event
from sqlmodel import select

from app.db import SessionLocal, engine
from app.main import app
from app.models import (
    AgentProfile,
    Conversation,
    Message,
    PlatformSetting,
    Skill,
    SkillUsageRecord,
)
from app.runtime import skill_usage, usage_ledger
from app.settings import get_settings
from db_reset import reset_database
from helpers import make_profile


@contextmanager
def capture_sql() -> Iterator[list[str]]:
    """记录区间内实际发给 SQLite 的全部 SQL 语句。"""
    statements: list[str] = []

    def _before(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _before)
    try:
        yield statements
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _before)


def _skill_part(slug: str) -> dict:
    """构造一条调用平台内置 ``Skill`` 工具的消息 part。"""
    return {
        "kind": "tool_call",
        "id": f"call-{slug}",
        "name": "Skill",
        "input": {"skill": slug},
    }


async def test_overview_does_not_read_message_parts_after_backfill(client: httpx.AsyncClient):
    """回填完成后总览不再读取 ``messages.parts``，技能调用数仍精确。"""
    profile = await make_profile(client, type_id="claude-code", options={})
    huge_text = "工具调用轨迹" * 20000
    async with SessionLocal() as session:
        conversation = Conversation(agent_profile_id=profile["id"], title="大消息性能")
        session.add(conversation)
        await session.flush()
        for index in range(2):
            session.add(
                Message(
                    conversation_id=conversation.id,
                    role="assistant",
                    content="回答",
                    parts=[
                        {"kind": "text", "text": huge_text},
                        _skill_part("dev-god"),
                    ],
                    created_at=datetime(2026, 11, 10 + index, 12, tzinfo=timezone.utc),
                )
            )
        await session.commit()

    stats = await skill_usage.backfill_skill_usage()
    assert stats["inserted"] == 2

    with capture_sql() as statements:
        ranged = (
            await client.get(
                "/api/usage/overview?start=2026-11-01T00:00:00Z&end=2026-12-01T00:00:00Z"
            )
        ).json()
        everything = (await client.get("/api/usage/overview")).json()
        by_agent = (
            await client.get(f"/api/usage/overview?agent_id={profile['id']}")
        ).json()

    joined = "\n".join(statements).lower()
    assert "messages.parts" not in joined
    for data in (ranged, everything, by_agent):
        assert data["skills"]["calls"] == 2
        assert data["skills"]["skills_used"] == 1
        assert data["skills"]["top"][0]["id"] == "claude-code:dev-god"
        assert data["skills"]["top"][0]["calls"] == 2


async def test_overview_skips_messages_table_when_range_is_after_ledger_start(
    client: httpx.AsyncClient,
):
    """技能回填完成且查询窗口落在账本启用之后：整条链路完全不访问 messages 表。"""
    profile = await make_profile(client, type_id="claude-code", options={})
    async with SessionLocal() as session:
        conversation = Conversation(agent_profile_id=profile["id"], title="账本窗口")
        session.add(conversation)
        await session.flush()
        session.add(
            Message(
                conversation_id=conversation.id,
                role="assistant",
                content="回答",
                parts=[_skill_part("dev-god")],
                created_at=datetime(2026, 11, 25, 12, tzinfo=timezone.utc),
            )
        )
        await session.commit()
    await skill_usage.backfill_skill_usage()
    async with SessionLocal() as session:
        await usage_ledger.mark_ledger_started(
            session, when=datetime(2026, 11, 20, tzinfo=timezone.utc)
        )

    with capture_sql() as statements:
        response = await client.get(
            "/api/usage/overview?start=2026-11-21T00:00:00Z"
        )
    assert response.status_code == 200, response.text
    joined = "\n".join(statements).lower()
    assert not re.search(r"\bmessages\b", joined), joined


async def test_overview_ledger_query_excludes_large_json_columns(
    client: httpx.AsyncClient,
):
    """账本汇总只查标量列，SQL 里不出现 ``raw_usage`` / ``cost_pricing``。"""
    profile = await make_profile(client)
    async with SessionLocal() as session:
        conversation = Conversation(agent_profile_id=profile["id"], title="账本投影")
        session.add(conversation)
        await session.flush()
        row = usage_ledger.build_record(
            run_id="perf-ledger",
            request_id="perf-ledger",
            source=usage_ledger.SOURCE_GATEWAY,
            counts=usage_ledger.normalize_usage(
                {"input_tokens": 120, "output_tokens": 30}
            ),
            owner_id=conversation.owner_id,
            conversation_id=conversation.id,
            agent_profile_id=profile["id"],
            cost_usd=0.75,
            cost_source=usage_ledger.COST_ESTIMATED,
            raw_usage={"blob": "x" * 20000},
            created_at=datetime(2026, 11, 10, 12, tzinfo=timezone.utc),
        )
        row.cost_pricing = {"source": "manual", "blob": "y" * 8000}
        await usage_ledger.record(session, row)
        await session.commit()

    with capture_sql() as statements:
        data = (await client.get("/api/usage/overview")).json()

    ledger_selects = [
        statement.lower()
        for statement in statements
        if "usage_records" in statement.lower()
        and statement.lstrip().lower().startswith("select")
    ]
    assert ledger_selects, "预期会发出 usage_records 的标量查询"
    for statement in ledger_selects:
        assert "raw_usage" not in statement
        assert "cost_pricing" not in statement
    assert data["tokens"]["input"] == 120
    assert data["tokens"]["output"] == 30
    assert data["cost_usd"] == 0.75
    assert data["cost_coverage"]["estimated"] == 1


async def test_overview_skips_skills_table_when_no_skill_calls(
    client: httpx.AsyncClient,
):
    """区间内没有技能调用时，连 ``skills`` 表都不查。"""
    profile = await make_profile(client, type_id="claude-code", options={})
    async with SessionLocal() as session:
        session.add(
            Skill(
                id="claude-code:unused",
                type_id="claude-code",
                slug="unused",
                name="未调用技能",
            )
        )
        conversation = Conversation(agent_profile_id=profile["id"], title="无技能")
        session.add(conversation)
        await session.flush()
        session.add(
            Message(
                conversation_id=conversation.id,
                role="assistant",
                content="回答",
                parts=[
                    {"kind": "tool_call", "id": "c1", "name": "Bash", "input": {"command": "ls"}}
                ],
            )
        )
        await session.commit()

    with capture_sql() as statements:
        data = (await client.get("/api/usage/overview")).json()

    joined = "\n".join(statements).lower()
    assert not re.search(r"\bfrom\s+skills\b", joined), joined
    assert data["skills"] == {"calls": 0, "skills_used": 0, "top": []}


@pytest_asyncio.fixture
async def auth_client(monkeypatch):
    """鉴权开启的客户端（多用户口径一致性用例使用）。"""
    monkeypatch.setattr(get_settings(), "auth_enabled", True)
    await reset_database()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def _register(client: httpx.AsyncClient, username: str) -> dict:
    response = await client.post(
        "/api/auth/register",
        json={"username": username, "password": "Passw0rd!123"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def test_overview_matches_before_and_after_skill_backfill(auth_client: httpx.AsyncClient):
    """混合数据集上，回填前（回退路径）与回填后（轻量索引）响应逐字段一致。"""
    root = await _register(auth_client, "root")
    alice = await _register(auth_client, "alice")
    root_id = root["user"]["id"]
    alice_id = alice["user"]["id"]
    root_headers = _auth_headers(root["access_token"])
    alice_headers = _auth_headers(alice["access_token"])
    ledger_start = datetime(2026, 11, 20, tzinfo=timezone.utc)

    async with SessionLocal() as session:
        root_main = AgentProfile(
            name="管理员智能体", type_id="claude-code", owner_id=root_id, options={}
        )
        alice_main = AgentProfile(
            name="爱丽丝主智能体", type_id="claude-code", owner_id=alice_id, options={}
        )
        alice_summon = AgentProfile(
            name="爱丽丝召唤智能体", type_id="claude-code", owner_id=alice_id, options={}
        )
        alice_custom = AgentProfile(
            name="爱丽丝自定义内核", type_id="custom-cli", owner_id=alice_id, options={}
        )
        alice_deleted = AgentProfile(
            name="爱丽丝已删除智能体",
            type_id="claude-code",
            owner_id=alice_id,
            options={},
            deleted_at=datetime(2026, 11, 24, tzinfo=timezone.utc),
        )
        session.add_all([root_main, alice_main, alice_summon, alice_custom, alice_deleted])
        await session.flush()

        session.add_all(
            [
                Skill(id="claude-code:alpha", type_id="claude-code", slug="alpha", name="共享技能甲"),
                Skill(
                    id="claude-code:beta",
                    type_id="claude-code",
                    slug="beta",
                    name="爱丽丝技能乙",
                    owner_id=alice_id,
                ),
                Skill(id="claude-code:gamma", type_id="claude-code", slug="gamma", name="技能丙"),
                Skill(id="claude-code:delta", type_id="claude-code", slug="delta", name="技能丁"),
            ]
        )

        conv_root = Conversation(
            title="管理员对话", agent_profile_id=root_main.id, owner_id=root_id
        )
        conv_alice = Conversation(
            title="爱丽丝对话", agent_profile_id=alice_main.id, owner_id=alice_id
        )
        conv_custom = Conversation(
            title="自定义内核对话", agent_profile_id=alice_custom.id, owner_id=alice_id
        )
        conv_deleted_agent = Conversation(
            title="软删智能体对话", agent_profile_id=alice_deleted.id, owner_id=alice_id
        )
        conv_deleted = Conversation(
            title="将被删除的对话", agent_profile_id=alice_main.id, owner_id=alice_id
        )
        session.add_all(
            [conv_root, conv_alice, conv_custom, conv_deleted_agent, conv_deleted]
        )
        await session.flush()

        async def seed_message(
            *,
            conversation: Conversation,
            run_id: str,
            created_at: datetime,
            parts: list[dict],
            usage: dict,
            message_agent_profile_id: str | None = None,
            ledger_agent_profile_id: str | None = None,
            source: str = usage_ledger.SOURCE_LEGACY,
        ) -> Message:
            message = Message(
                conversation_id=conversation.id,
                role="assistant",
                content="回答",
                parts=parts,
                usage=usage,
                agent_profile_id=message_agent_profile_id,
                created_at=created_at,
            )
            session.add(message)
            await session.flush()
            record = usage_ledger.build_record(
                run_id=run_id,
                request_id=run_id,
                source=source,
                counts=usage_ledger.normalize_usage(usage),
                owner_id=conversation.owner_id,
                conversation_id=conversation.id,
                agent_profile_id=ledger_agent_profile_id or conversation.agent_profile_id,
                usage_protocol=None,
                created_at=created_at,
                request_started_at=created_at,
            )
            await usage_ledger.record(session, record)
            return message

        await seed_message(
            conversation=conv_root,
            run_id="root-old",
            created_at=datetime(2026, 11, 10, 12, tzinfo=timezone.utc),
            parts=[_skill_part("alpha")],
            usage={"input_tokens": 100, "output_tokens": 10},
        )
        await seed_message(
            conversation=conv_alice,
            run_id="alice-old",
            created_at=datetime(2026, 11, 18, 20, tzinfo=timezone.utc),
            parts=[_skill_part("beta"), _skill_part("beta")],
            usage={"input_tokens": 50, "output_tokens": 5},
        )
        await seed_message(
            conversation=conv_alice,
            run_id="alice-summon",
            created_at=datetime(2026, 11, 22, 22, 30, tzinfo=timezone.utc),
            parts=[_skill_part("gamma")],
            usage={"input_tokens": 70, "output_tokens": 7},
            message_agent_profile_id=alice_summon.id,
            ledger_agent_profile_id=alice_summon.id,
            source=usage_ledger.SOURCE_GATEWAY,
        )
        await seed_message(
            conversation=conv_custom,
            run_id="alice-custom",
            created_at=datetime(2026, 11, 21, 12, tzinfo=timezone.utc),
            parts=[_skill_part("alpha")],
            usage={"input_tokens": 30, "output_tokens": 3},
            source=usage_ledger.SOURCE_GATEWAY,
        )
        await seed_message(
            conversation=conv_deleted_agent,
            run_id="alice-deleted-agent",
            created_at=datetime(2026, 11, 23, 13, tzinfo=timezone.utc),
            parts=[_skill_part("delta")],
            usage={"input_tokens": 40, "output_tokens": 4},
            source=usage_ledger.SOURCE_GATEWAY,
        )
        await seed_message(
            conversation=conv_deleted,
            run_id="alice-deleted-conversation",
            created_at=datetime(2026, 11, 24, 14, tzinfo=timezone.utc),
            parts=[_skill_part("alpha")],
            usage={"input_tokens": 60, "output_tokens": 6},
            source=usage_ledger.SOURCE_GATEWAY,
        )
        await session.delete(conv_deleted)
        await session.commit()

        conv_alice_id = conv_alice.id
        alice_main_id = alice_main.id
        alice_summon_id = alice_summon.id
        alice_custom_id = alice_custom.id

    async with SessionLocal() as session:
        await usage_ledger.mark_ledger_started(session, when=ledger_start)

    async def snapshots() -> dict[str, dict]:
        async def get(path: str, headers: dict) -> dict:
            response = await auth_client.get(path, headers=headers)
            assert response.status_code == 200, response.text
            return response.json()

        return {
            "admin_all": await get("/api/usage/overview?tz_offset=480", root_headers),
            "admin_window": await get(
                "/api/usage/overview?start=2026-11-19T00:00:00Z"
                "&end=2026-11-24T00:00:00Z&tz_offset=480",
                root_headers,
            ),
            "alice_all": await get("/api/usage/overview?tz_offset=480", alice_headers),
            "alice_window": await get(
                "/api/usage/overview?start=2026-11-19T00:00:00Z"
                "&end=2026-11-24T00:00:00Z&tz_offset=480",
                alice_headers,
            ),
            "alice_main": await get(
                f"/api/usage/overview?agent_id={alice_main_id}&tz_offset=480",
                alice_headers,
            ),
            "alice_summon": await get(
                f"/api/usage/overview?agent_id={alice_summon_id}",
                alice_headers,
            ),
            "alice_custom": await get(
                f"/api/usage/overview?agent_id={alice_custom_id}",
                alice_headers,
            ),
            "admin_alice_main": await get(
                f"/api/usage/overview?agent_id={alice_main_id}",
                root_headers,
            ),
        }

    before = await snapshots()
    assert before["admin_all"]["skills"]["calls"] == 5
    assert before["alice_all"]["skills"]["calls"] == 4
    assert before["alice_summon"]["skills"]["calls"] == 1
    assert before["alice_custom"]["skills"]["calls"] == 0
    assert conv_alice_id in {row["id"] for row in before["alice_all"]["by_conversation"]}

    stats = await skill_usage.backfill_skill_usage()
    assert stats["scanned"] == 4
    assert stats["inserted"] == 4

    after = await snapshots()
    assert after == before


async def test_skill_usage_backfill_is_idempotent_and_cascades_on_delete(
    client: httpx.AsyncClient,
):
    """回填幂等；删消息 / 删对话经外键级联清掉技能索引，不再计入用量。"""
    profile = await make_profile(client, type_id="claude-code", options={})
    async with SessionLocal() as session:
        conversation = Conversation(agent_profile_id=profile["id"], title="级联清理")
        session.add(conversation)
        await session.flush()
        first = Message(
            conversation_id=conversation.id,
            role="assistant",
            content="一",
            parts=[_skill_part("dev-god"), _skill_part("dev-god")],
            created_at=datetime(2026, 11, 10, 12, tzinfo=timezone.utc),
        )
        second = Message(
            conversation_id=conversation.id,
            role="assistant",
            content="二",
            parts=[_skill_part("other")],
            created_at=datetime(2026, 11, 11, 12, tzinfo=timezone.utc),
        )
        session.add_all([first, second])
        await session.commit()
        conversation_id = conversation.id
        first_id = first.id
        second_id = second.id

    first_run = await skill_usage.backfill_skill_usage()
    assert first_run == {"skipped": 0, "scanned": 2, "inserted": 2}
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(SkillUsageRecord).where(
                    SkillUsageRecord.conversation_id == conversation_id
                )
            )
        ).scalars().all()
        assert len(rows) == 2
        by_message = {row.message_id: row.calls for row in rows}
        assert by_message == {first_id: 2, second_id: 1}

    second_run = await skill_usage.backfill_skill_usage()
    assert second_run == {"skipped": 1, "scanned": 0, "inserted": 0}

    # 即使清掉完成标记强制重跑，也靠唯一约束 + INSERT OR IGNORE 保持幂等不双记。
    async with SessionLocal() as session:
        marker = (
            await session.execute(
                select(PlatformSetting).where(
                    PlatformSetting.key == skill_usage.SKILL_USAGE_BACKFILLED_KEY
                )
            )
        ).scalar_one()
        await session.delete(marker)
        await session.commit()
    forced_run = await skill_usage.backfill_skill_usage()
    assert forced_run["scanned"] == 2
    assert forced_run["inserted"] == 0
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(SkillUsageRecord).where(
                    SkillUsageRecord.conversation_id == conversation_id
                )
            )
        ).scalars().all()
        assert len(rows) == 2
        assert {row.message_id: row.calls for row in rows} == {
            first_id: 2,
            second_id: 1,
        }

    # 删消息：只清掉这条消息的技能行。
    async with SessionLocal() as session:
        await session.delete(await session.get(Message, first_id))
        await session.commit()
    async with SessionLocal() as session:
        remaining = (
            await session.execute(
                select(SkillUsageRecord).where(
                    SkillUsageRecord.conversation_id == conversation_id
                )
            )
        ).scalars().all()
        assert [row.message_id for row in remaining] == [second_id]
    overview = (await client.get("/api/usage/overview")).json()
    assert overview["skills"]["calls"] == 1

    # 删对话：剩余技能行级联清理，用量里不再出现任何技能调用。
    async with SessionLocal() as session:
        await session.delete(await session.get(Conversation, conversation_id))
        await session.commit()
    async with SessionLocal() as session:
        assert (
            await session.execute(
                select(SkillUsageRecord).where(
                    SkillUsageRecord.conversation_id == conversation_id
                )
            )
        ).scalars().all() == []
    overview = (await client.get("/api/usage/overview")).json()
    assert overview["skills"]["calls"] == 0


async def test_runtime_records_skill_calls_on_message_persist(
    client: httpx.AsyncClient,
):
    """实时写入不双记（回填前也按 message_id 去重），且随外层事务一起回滚。"""
    profile = await make_profile(client, type_id="claude-code", options={})
    async with SessionLocal() as session:
        conversation = Conversation(agent_profile_id=profile["id"], title="实时写入")
        session.add(conversation)
        await session.flush()
        message = Message(
            conversation_id=conversation.id,
            role="assistant",
            content="回答",
            parts=[_skill_part("dev-god"), _skill_part("dev-god")],
        )
        session.add(message)
        await session.flush()
        written = await skill_usage.record_message_skill_calls(
            session,
            message_id=message.id,
            conversation_id=conversation.id,
            owner_id=conversation.owner_id,
            agent_profile_id=profile["id"],
            type_id="claude-code",
            parts=message.parts,
            created_at=message.created_at,
        )
        await session.commit()
        conversation_id = conversation.id
        message_id = message.id
    assert written == 1

    async with SessionLocal() as session:
        counts = await skill_usage.query_skill_calls(
            session,
            lower=None,
            upper=None,
            owner_id=None,
            agent_profile_id=None,
        )
    # 回填前会同时扫 messages，但按 message_id 跳过已入索引的那条，不双记。
    assert counts == {"claude-code:dev-god": 2}

    # 同一条消息重复写：唯一约束冲突直接忽略，不新增行也不翻倍。
    async with SessionLocal() as session:
        existing = await session.get(Message, message_id)
        conversation = await session.get(Conversation, conversation_id)
        duplicate = await skill_usage.record_message_skill_calls(
            session,
            message_id=message_id,
            conversation_id=conversation_id,
            owner_id=conversation.owner_id,
            agent_profile_id=profile["id"],
            type_id="claude-code",
            parts=existing.parts,
            created_at=existing.created_at,
        )
        await session.commit()
    assert duplicate == 0
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(SkillUsageRecord).where(
                    SkillUsageRecord.message_id == message_id
                )
            )
        ).scalars().all()
        assert len(rows) == 1 and rows[0].calls == 2

    # 事务回滚：技能索引与父消息一起回滚，不留脏数据。
    async with SessionLocal() as session:
        conversation = await session.get(Conversation, conversation_id)
        rolled_back = Message(
            conversation_id=conversation_id,
            role="assistant",
            content="会被回滚",
            parts=[_skill_part("other")],
        )
        session.add(rolled_back)
        await session.flush()
        await skill_usage.record_message_skill_calls(
            session,
            message_id=rolled_back.id,
            conversation_id=conversation_id,
            owner_id=conversation.owner_id,
            agent_profile_id=profile["id"],
            type_id="claude-code",
            parts=rolled_back.parts,
            created_at=rolled_back.created_at,
        )
        rolled_back_id = rolled_back.id
        await session.rollback()
    async with SessionLocal() as session:
        assert await session.get(Message, rolled_back_id) is None
        rows = (
            await session.execute(
                select(SkillUsageRecord).where(
                    SkillUsageRecord.message_id == rolled_back_id
                )
            )
        ).scalars().all()
        assert rows == []
        counts = await skill_usage.query_skill_calls(
            session,
            lower=None,
            upper=None,
            owner_id=None,
            agent_profile_id=None,
        )
    assert counts == {"claude-code:dev-god": 2}
