"""对外 MCP 的统一观测投影：运行态 / 落库态对齐、工具审计、日志分页与老库迁移。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx

from app.agents.events import (
    log,
    run_finished,
    session,
    text_delta,
    thinking_delta,
    tool_call,
    tool_result,
    usage,
)
from app.db import _add_missing_columns, _create_missing_indexes
from app.models import ADDITIVE_COLUMNS
from app.runtime import manager as run_manager
from app.runtime import service
from app.mcp_server import observer
from app.mcp_server.bridge import RunSource
from helpers import make_agent
from mcp_helpers import call_tool, wait_until


async def _disable_titles(client: httpx.AsyncClient) -> None:
    response = await client.put("/api/system/title", json={"enabled": False})
    assert response.status_code == 200, response.text


async def test_run_observation_live_and_persisted_are_cursor_aligned(
    client: httpx.AsyncClient, monkeypatch
):
    await _disable_titles(client)
    agent = await make_agent(client)
    gate = asyncio.Event()

    async def scripted_stream(definition, ctx, run):
        yield session("sess-observe")
        yield text_delta("分析中")
        yield thinking_delta("先思考")
        yield log("告警一", "warn")
        yield log("告警二", "warn")
        yield tool_call("run_shell", "tc_1", command="pytest")
        yield tool_result("tc_1", "ok", False)
        yield tool_call("run_shell", "tc_2", command="pytest broken")
        yield tool_result("tc_2", "FAILED " + "x" * 20_000, True)
        yield tool_call("read_file", "tc_3", path="a.py")
        yield tool_result("tc_3", "file content", False)
        await gate.wait()
        yield text_delta("最终回复")
        yield usage(input_tokens=100, output_tokens=50)
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", scripted_stream)

    is_error, start, _ = await call_tool(
        client,
        "coda_chat",
        {"agent": agent["id"], "prompt": "排查问题", "wait_seconds": 0},
    )
    assert is_error is False
    assert start["status"] == "running"
    run_id = start["run_id"]
    conversation_id = start["conversation_id"]
    assert start["assistant_message_id"]

    async def live_ready():
        is_err, summary, _ = await call_tool(
            client, "coda_get_run_summary", {"run_id": run_id}
        )
        return (
            not is_err
            and summary["source_mode"] == "live"
            and summary["stats"]["tool_calls_total"] == 3
            and summary["stats"]["warnings_count"] == 2
        )

    await wait_until(live_ready)

    is_error, summary, _ = await call_tool(
        client, "coda_get_run_summary", {"run_id": run_id}
    )
    assert is_error is False
    assert summary["status"] == "running"
    assert summary["source_mode"] == "live"
    assert summary["stats"]["tool_calls_total"] == 3
    assert summary["stats"]["tool_calls_failed"] == 1
    assert summary["stats"]["warnings_count"] == 2
    assert summary["stats"]["errors_count"] == 1
    assert summary["stats"]["output_chars"] >= 3
    assert summary["stats"]["thinking_chars"] >= 3
    assert summary["reply_tail"].endswith("分析中")
    assert summary["last_error"] and "FAILED" in summary["last_error"]

    channels = ["output", "thinking", "tools", "logs", "errors", "task_card"]
    is_error, live_page, _ = await call_tool(
        client,
        "coda_read_run_log",
        {
            "run_id": run_id,
            "channels": channels,
            "after_cursor": 0,
            "limit": 100,
            "detail": "full",
        },
    )
    assert is_error is False
    live_entries = live_page["entries"]
    assert [entry["kind"] for entry in live_entries] == [
        "text",
        "thinking",
        "log",
        "log",
        "tool_call",
        "tool_result",
        "tool_call",
        "tool_result",
        "tool_call",
        "tool_result",
    ]
    assert live_entries[0]["text"] == "分析中"
    assert live_entries[2]["level"] == "warn"
    assert live_entries[6]["call_id"] == "tc_2"
    assert live_entries[7]["is_error"] is True
    assert live_entries[7]["truncated"] is True
    assert len(live_entries[7]["tool_output"]) == 4000
    live_next = live_page["next_cursor"]
    assert live_next == 10

    is_error, failed, _ = await call_tool(
        client,
        "coda_list_tool_calls",
        {"run_id": run_id, "only_errors": True},
    )
    assert is_error is False
    assert failed["total"] == 1
    assert failed["failed_total"] == 1
    item = failed["items"][0]
    assert item["call_id"] == "tc_2"
    assert item["name"] == "run_shell"
    assert item["status"] == "error"
    assert item["is_error"] is True
    assert item["output_bytes"] > 20_000

    is_error, chunk, _ = await call_tool(
        client,
        "coda_get_tool_call",
        {
            "run_id": run_id,
            "call_id": "tc_2",
            "offset": 0,
            "limit": 1000,
            "include_input": True,
        },
    )
    assert is_error is False
    assert chunk["output_chunk"].startswith("FAILED ")
    assert chunk["has_more"] is True
    assert chunk["total_chars"] > 20_000
    assert chunk["input"] == {"command": "pytest broken"}

    is_error, tail_chunk, _ = await call_tool(
        client,
        "coda_get_tool_call",
        {
            "run_id": run_id,
            "call_id": "tc_2",
            "offset": 20_000,
            "limit": 20_000,
            "include_input": False,
        },
    )
    assert is_error is False
    assert tail_chunk["has_more"] is False
    assert tail_chunk["returned_chars"] > 0
    assert "input" not in tail_chunk

    gate.set()

    async def persisted_ready():
        is_err, data, _ = await call_tool(
            client, "coda_get_run_summary", {"run_id": run_id}
        )
        return not is_err and data["source_mode"] == "persisted" and data["status"] == "complete"

    await wait_until(persisted_ready)
    # 主动清掉内存里的 ActiveRun（正常情况下 registry.finish 已移除；这里显式再清一次）
    run_manager.registry._runs.pop(run_id, None)
    assert run_manager.registry.get(run_id) is None

    is_error, summary2, _ = await call_tool(
        client, "coda_get_run_summary", {"run_id": run_id}
    )
    assert is_error is False
    assert summary2["status"] == "complete"
    assert summary2["source_mode"] == "persisted"
    assert summary2["conversation_id"] == conversation_id
    assert summary2["stats"]["entries_total"] == 11
    assert summary2["stats"]["tool_calls_total"] == 3
    assert summary2["stats"]["tool_calls_failed"] == 1
    assert summary2["stats"]["warnings_count"] == 2
    assert summary2["usage"]["input_tokens"] == 100
    assert summary2["usage"]["output_tokens"] == 50
    assert "最终回复" in summary2["reply_tail"]
    assert summary2["last_error"] and "FAILED" in summary2["last_error"]

    # 用上一轮内存态的 next_cursor 继续读落库态：不重不漏
    is_error, persisted_next, _ = await call_tool(
        client,
        "coda_read_run_log",
        {
            "run_id": run_id,
            "channels": channels,
            "after_cursor": live_next,
            "limit": 100,
            "detail": "full",
        },
    )
    assert is_error is False
    assert [entry["cursor"] for entry in persisted_next["entries"]] == [11]
    assert persisted_next["entries"][0]["kind"] == "text"
    assert persisted_next["entries"][0]["text"] == "最终回复"
    assert persisted_next["next_cursor"] == 11

    is_error, persisted_all, _ = await call_tool(
        client,
        "coda_read_run_log",
        {
            "run_id": run_id,
            "channels": channels,
            "after_cursor": 0,
            "limit": 100,
            "detail": "full",
        },
    )
    assert is_error is False
    all_entries = persisted_all["entries"]
    assert len(all_entries) == 11
    assert [
        (entry["channel"], entry["kind"], entry.get("call_id"))
        for entry in all_entries[:10]
    ] == [
        (entry["channel"], entry["kind"], entry.get("call_id"))
        for entry in live_entries
    ]
    assert [entry["text"] for entry in all_entries if entry["kind"] == "log"] == [
        "告警一",
        "告警二",
    ]

    is_error, failed2, _ = await call_tool(
        client,
        "coda_list_tool_calls",
        {"run_id": run_id, "only_errors": True},
    )
    assert is_error is False
    assert failed2["total"] == 1
    assert failed2["items"][0]["call_id"] == "tc_2"


async def test_live_tail_boundary_does_not_advance_cursor_until_complete(
    client: httpx.AsyncClient, monkeypatch
):
    await _disable_titles(client)
    agent = await make_agent(client)
    gate = asyncio.Event()

    async def scripted_stream(definition, ctx, run):
        yield text_delta("正在")
        await gate.wait()
        yield text_delta("完成")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", scripted_stream)
    is_error, start, _ = await call_tool(
        client,
        "coda_chat",
        {"agent": agent["id"], "prompt": "流式", "wait_seconds": 0},
    )
    assert is_error is False
    run_id = start["run_id"]

    async def live_ready():
        is_err, data, _ = await call_tool(
            client, "coda_get_run_summary", {"run_id": run_id}
        )
        return not is_err and data["stats"]["output_chars"] == 2 and data["status"] == "running"

    await wait_until(live_ready)
    is_error, page, _ = await call_tool(
        client,
        "coda_read_run_log",
        {
            "run_id": run_id,
            "channels": ["output"],
            "after_cursor": 0,
            "limit": 30,
        },
    )
    assert is_error is False
    assert page["entries"] == []
    assert page["next_cursor"] == 0
    assert page["live_tail"] == {"channel": "output", "chars": 2, "preview": "正在"}

    gate.set()

    async def done():
        is_err, data, _ = await call_tool(
            client, "coda_get_run_summary", {"run_id": run_id}
        )
        return not is_err and data["status"] == "complete"

    await wait_until(done)
    is_error, final_page, _ = await call_tool(
        client,
        "coda_read_run_log",
        {
            "run_id": run_id,
            "channels": ["output"],
            "after_cursor": 0,
            "limit": 30,
        },
    )
    assert is_error is False
    assert final_page["live_tail"] is None
    assert [entry["cursor"] for entry in final_page["entries"]] == [1]
    assert final_page["entries"][0]["text"] == "正在完成"


def test_old_messages_table_gets_run_id_column_and_index():
    from sqlalchemy import create_engine
    from sqlmodel import SQLModel

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE messages ("
            "id TEXT PRIMARY KEY, conversation_id TEXT, "
            "role TEXT NOT NULL DEFAULT 'user', created_at DATETIME)"
        )
        conn.exec_driver_sql(
            "INSERT INTO messages (id, conversation_id, created_at) "
            "VALUES ('old-1', 'conv-old', '2025-01-01 00:00:00')"
        )
        # 模拟 init_db 顺序：create_all 先建缺失的新表（不会改已存在的 messages），
        # 再补列、再补建索引。
        SQLModel.metadata.create_all(conn)
        _add_missing_columns(conn, {"messages": ADDITIVE_COLUMNS["messages"]})
        _create_missing_indexes(conn)
        columns = {
            row[1] for row in conn.exec_driver_sql("PRAGMA table_info(messages)").all()
        }
        assert "run_id" in columns
        indexes = {
            row[1] for row in conn.exec_driver_sql("PRAGMA index_list(messages)").all()
        }
        assert "ix_messages_run_id" in indexes
        assert "ix_messages_role_created" in indexes
        old = conn.exec_driver_sql(
            "SELECT id, run_id FROM messages WHERE id = 'old-1'"
        ).one()
        assert tuple(old) == ("old-1", None)


async def test_new_conversation_rolls_back_when_prepare_fails(client: httpx.AsyncClient):
    from app.db import SessionLocal
    from app.models import AgentProfile, Conversation
    from sqlmodel import select

    async with SessionLocal() as session:
        broken = AgentProfile(
            name="坏内核智能体",
            type_id="missing-kernel",
            options={},
            enabled=True,
        )
        session.add(broken)
        await session.commit()
        await session.refresh(broken)
        broken_id = broken.id

    is_error, payload, _ = await call_tool(
        client,
        "coda_chat",
        {"agent": broken_id, "prompt": "hi", "wait_seconds": 0},
    )
    assert is_error is True
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(Conversation).where(
                    Conversation.agent_profile_id == broken_id
                )
            )
        ).scalars().all()
    assert rows == [], "prepare_run 失败不应残留空对话"


def test_task_card_fence_does_not_shift_live_to_persisted_cursor():
    run = run_manager.ActiveRun(id="run-card", conversation_id="conv-card", agent_name="测试")
    run.publish(
        {
            "type": "message.delta",
            "text": '```task_card\n{"action":"create","title":"T","items":[]}\n```',
        }
    )
    run.publish(
        {
            "type": "task_card",
            "payload": {"card": {"title": "T", "items": []}},
        }
    )
    run.publish({"type": "thinking.delta", "text": "思考"})
    run.publish({"type": "message.delta", "text": "正文"})
    run.publish({"type": "log", "text": "告警", "payload": {"level": "warn"}})
    live = RunSource(
        mode="live",
        run_id="run-card",
        active_run=run,
        conversation=SimpleNamespace(id="conv-card"),
        profile=None,
        message=None,
        task_card=None,
    )
    live_entries = observer.project_entries(live)
    assert [entry.kind for entry in live_entries] == ["thinking", "text", "log"]
    assert [entry.cursor for entry in live_entries] == [1, 2, 3]
    assert live_entries[1].text == "正文"

    persisted = RunSource(
        mode="persisted",
        run_id="run-card",
        active_run=None,
        conversation=SimpleNamespace(id="conv-card"),
        profile=None,
        message=SimpleNamespace(
            parts=[
                {"kind": "thinking", "text": "思考"},
                {"kind": "text", "text": "正文"},
                {"kind": "log", "level": "warn", "text": "告警"},
            ],
            content="正文",
            error=None,
        ),
        task_card=None,
    )
    persisted_entries = observer.project_entries(persisted)
    assert [
        (entry.cursor, entry.channel, entry.kind, entry.text)
        for entry in live_entries
    ] == [
        (entry.cursor, entry.channel, entry.kind, entry.text)
        for entry in persisted_entries
    ]
