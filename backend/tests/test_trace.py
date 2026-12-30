"""轨迹调试视图（阶段 2）：开关、采集、脱敏、持久化、裁剪与分页。

本文件用**开启鉴权**的客户端跑接口，确保 ``users.trace_debug`` 是唯一的采集开关
（与 ``test_ownership.py`` 同一套 fixture 形态）。
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest_asyncio
from sqlmodel import select

from app.agents import AgentContext, get_agent
from app.db import SessionLocal, engine, init_db
from app.main import app
from app.models import SQLModel, TraceEvent
from app.runtime import trace as trace_mod
from app.runtime.trace import (
    MAX_EVENT_BYTES,
    RawCollector,
    TraceRecorder,
    build_context_snapshot,
    sanitize,
)
from app.settings import get_settings

from helpers import FAKE_AGENT, cli_options
from db_reset import reset_database

TRACE_SECRET = "sk-super-secret-value"
SYSTEM_PROMPT = "TOP-SECRET-SYSTEM-PROMPT"


@pytest_asyncio.fixture
async def client(monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_enabled", True)
    await reset_database()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _register(client: httpx.AsyncClient, username: str = "trace-user") -> dict:
    response = await client.post(
        "/api/auth/register",
        json={"username": username, "password": "password123"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _setup(client: httpx.AsyncClient, *, system_prompt: str = SYSTEM_PROMPT) -> dict:
    """建一个「管理员 + 网关 + custom-cli 智能体 + 对话」。"""
    user = await _register(client)
    token = user["access_token"]
    headers = _auth(token)
    # 关掉自动起标题：本文件验的是轨迹，不想让后台标题任务去起真实内核。
    await client.put("/api/system/title", json={"enabled": False}, headers=headers)

    gateway = await client.post(
        "/api/gateways",
        json={
            "name": "轨迹测试网关",
            "base_url": "https://gw.example/v1",
            "protocol": "openai",
            "auth_style": "bearer",
            "api_key": TRACE_SECRET,
            "selected_models": ["fake-model"],
        },
        headers=headers,
    )
    assert gateway.status_code == 201, gateway.text
    options = cli_options("trace-sess")
    # 让密钥也进 argv，验证运行层与采集层的双重脱敏；第三个位置参数是替身的延迟（0 秒）。
    options["args"] = [FAKE_AGENT, "trace-sess", "0", f"--key={TRACE_SECRET}"]
    agent = await client.post(
        "/api/agents",
        json={
            "name": "轨迹智能体",
            "type_id": "custom-cli",
            "system_prompt": system_prompt,
            "gateway_id": gateway.json()["id"],
            "model": "fake-model",
            "options": options,
        },
        headers=headers,
    )
    assert agent.status_code == 201, agent.text
    conversation = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent.json()["id"]},
        headers=headers,
    )
    assert conversation.status_code == 201, conversation.text
    return {
        "token": token,
        "headers": headers,
        "user": user["user"],
        "gateway": gateway.json(),
        "agent": agent.json(),
        "conversation": conversation.json(),
    }


async def _set_trace_debug(client: httpx.AsyncClient, ctx: dict, enabled: bool) -> dict:
    response = await client.put(
        "/api/auth/me", json={"trace_debug": enabled}, headers=ctx["headers"]
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _send(client: httpx.AsyncClient, ctx: dict, content: str) -> None:
    async with client.stream(
        "POST",
        f"/api/conversations/{ctx['conversation']['id']}/messages",
        json={"content": content},
        headers=ctx["headers"],
    ) as response:
        assert response.status_code == 200, await response.aread()
        async for _ in response.aiter_lines():
            pass


async def _trace_rows(conversation_id: str) -> list[TraceEvent]:
    async with SessionLocal() as session:
        return list(
            (
                await session.execute(
                    select(TraceEvent)
                    .where(TraceEvent.conversation_id == conversation_id)
                    .order_by(TraceEvent.seq)
                )
            ).scalars()
        )


async def test_trace_switch_defaults_off_then_collects_when_enabled(client: httpx.AsyncClient):
    ctx = await _setup(client)

    me = (await client.get("/api/auth/me", headers=ctx["headers"])).json()
    assert me["trace_debug"] is False

    # 默认关闭：发一条消息后一条轨迹都不该有。
    await _send(client, ctx, "first message")
    assert await _trace_rows(ctx["conversation"]["id"]) == []

    updated = await _set_trace_debug(client, ctx, True)
    assert updated["trace_debug"] is True

    await _send(client, ctx, "second message")
    rows = await _trace_rows(ctx["conversation"]["id"])
    assert rows, "打开开关后必须产生轨迹"

    types = [row.type for row in rows]
    assert types.count("context_snapshot") == 1
    assert "request" in types and "response" in types
    assert "tool_call" in types and "tool_result" in types
    # seq 在会话内严格递增，时间线与分页都依赖它。
    assert all(left.seq < right.seq for left, right in zip(rows, rows[1:]))

    snapshot = next(row for row in rows if row.type == "context_snapshot")
    assert snapshot.turn_index == 1  # 第二条 user 消息（0 起）
    assert snapshot.owner_id == ctx["user"]["id"]
    assert snapshot.payload["user_message_id"]
    assert snapshot.payload["prompt"].find("second message") >= 0
    # 系统提示词保留长度、哈希与限长正文（密钥经统一脱敏）。
    assert snapshot.payload["system_prompt"]["chars"] == len(SYSTEM_PROMPT)
    assert snapshot.payload["system_prompt"]["sha256_prefix"] == hashlib.sha256(
        SYSTEM_PROMPT.encode()
    ).hexdigest()[:16]
    assert snapshot.payload["system_prompt"]["content"] == SYSTEM_PROMPT
    assert snapshot.payload["assistant_message_id"]
    assert snapshot.payload["agent_type_id"] == "custom-cli"
    assert snapshot.payload["run_mode"]
    assert "gateway" in snapshot.payload
    assert "session_plan" in snapshot.payload
    assert TRACE_SECRET not in json.dumps(snapshot.payload, ensure_ascii=False)

    request = next(row for row in rows if row.type == "request")
    assert request.payload["transport"] == "cli"
    assert request.payload["invocation"]["argv"]
    assert TRACE_SECRET not in json.dumps(request.payload, ensure_ascii=False)

    response = next(row for row in rows if row.type == "response")
    assert response.payload["granularity"] == "run"
    assert response.payload["exit_code"] == 0
    assert response.payload["raw_lines"]

    tool_call = next(row for row in rows if row.type == "tool_call")
    assert tool_call.payload["name"] == "run_shell"
    assert tool_call.payload["call_id"] == "t1"
    assert "command" in tool_call.payload["input"]
    tool_result = next(row for row in rows if row.type == "tool_result")
    assert tool_result.payload["call_id"] == "t1"
    assert tool_result.payload["output"] == "a.txt"
    assert tool_result.payload["is_error"] is False


async def test_regenerate_with_trace_reuses_the_rerun_turn_index(client: httpx.AsyncClient):
    ctx = await _setup(client)
    await _set_trace_debug(client, ctx, True)
    await _send(client, ctx, "only message")
    first_run_ids = {row.run_id for row in await _trace_rows(ctx["conversation"]["id"]) if row.run_id}

    async with client.stream(
        "POST",
        f"/api/conversations/{ctx['conversation']['id']}/regenerate",
        headers=ctx["headers"],
    ) as response:
        assert response.status_code == 200, await response.aread()
        async for _ in response.aiter_lines():
            pass

    rows = await _trace_rows(ctx["conversation"]["id"])
    snapshots = [row for row in rows if row.type == "context_snapshot"]
    assert len(snapshots) == 2
    # 重生成复用被重跑那条 user 消息的序号（这里只有第 0 条）。
    assert {snapshot.turn_index for snapshot in snapshots} == {0}
    regenerated_run = snapshots[-1].run_id
    assert regenerated_run not in first_run_ids
    assert any(row.type == "response" and row.run_id == regenerated_run for row in rows)


async def test_trace_endpoint_paginates_with_after_seq(client: httpx.AsyncClient):
    ctx = await _setup(client)
    conversation_id = ctx["conversation"]["id"]
    async with SessionLocal() as session:
        for index in range(1, 521):
            session.add(
                TraceEvent(
                    conversation_id=conversation_id,
                    owner_id=ctx["user"]["id"],
                    run_id="seed-run",
                    turn_index=0,
                    seq=index,
                    type="request",
                    payload={"index": index},
                    bytes=10,
                )
            )
        await session.commit()

    async def page(**params) -> dict:
        response = await client.get(
            f"/api/conversations/{conversation_id}/trace",
            params=params,
            headers=ctx["headers"],
        )
        assert response.status_code == 200, response.text
        return response.json()

    first = await page(after_seq=0, limit=100)
    assert len(first["items"]) == 100
    assert first["items"][0]["seq"] == 1 and first["items"][-1]["seq"] == 100
    assert first["next_after_seq"] == 100

    second = await page(after_seq=first["next_after_seq"], limit=100)
    assert second["items"][0]["seq"] == 101 and second["items"][-1]["seq"] == 200
    assert second["next_after_seq"] == 200

    tail = await page(after_seq=500, limit=100)
    assert len(tail["items"]) == 20
    assert tail["next_after_seq"] is None

    # limit 上限生效：再大也只回 MAX_PAGE_LIMIT 条。
    clamped = await page(after_seq=0, limit=99999)
    assert len(clamped["items"]) == trace_mod.MAX_PAGE_LIMIT

    # 只读接口返回 §4.1 字段名（session_id / timestamp）。
    item = first["items"][0]
    assert item["session_id"] == conversation_id
    assert item["timestamp"]
    assert item["payload"] == {"index": 1}


async def test_trace_rows_follow_conversation_cascade_delete(client: httpx.AsyncClient):
    ctx = await _setup(client)
    await _set_trace_debug(client, ctx, True)
    await _send(client, ctx, "cascade message")
    conversation_id = ctx["conversation"]["id"]
    assert await _trace_rows(conversation_id)

    response = await client.delete(
        f"/api/conversations/{conversation_id}", headers=ctx["headers"]
    )
    assert response.status_code == 204, response.text
    assert await _trace_rows(conversation_id) == []


async def test_sanitize_masks_sensitive_keys_and_binary():
    safe, redacted = sanitize(
        {
            "headers": {
                "Authorization": f"Bearer {TRACE_SECRET}",
                "Cookie": "sid=abc",
                "Content-Type": "application/json",
            },
            "api_key": TRACE_SECRET,
            "nested": {"token": "abc", "safe": "visible"},
            "inline": "data:image/png;base64,AAAA",
            "raw": b"\x00\x01",
        },
        secrets=[TRACE_SECRET],
    )
    assert safe["headers"]["Authorization"] == "***"
    assert safe["headers"]["Cookie"] == "***"
    assert safe["headers"]["Content-Type"] == "application/json"
    assert safe["api_key"] == "***"
    assert safe["nested"]["token"] == "***"
    assert safe["nested"]["safe"] == "visible"
    assert safe["inline"] == {"__omitted__": "binary", "mime": "image/png", "bytes": len("data:image/png;base64,AAAA")}
    assert safe["raw"]["__omitted__"] == "binary"
    assert "headers.Authorization" in redacted
    assert "api_key" in redacted
    # 键名没命中但值里含凭据时也要擦掉。
    safe_text, _ = sanitize({"note": f"prefix {TRACE_SECRET} suffix"}, secrets=[TRACE_SECRET])
    assert safe_text["note"] == "prefix *** suffix"


async def test_recorder_never_writes_the_plaintext_secret(client: httpx.AsyncClient):
    ctx = await _setup(client)
    conversation_id = ctx["conversation"]["id"]
    recorder = TraceRecorder(
        conversation_id=conversation_id,
        owner_id=ctx["user"]["id"],
        run_id="secret-run",
        turn_index=0,
        secrets=[TRACE_SECRET],
    )
    await recorder.request(
        {
            "headers": {"Authorization": f"Bearer {TRACE_SECRET}"},
            "body": {"api_key": TRACE_SECRET, "note": f"before {TRACE_SECRET} after"},
        }
    )
    await recorder.flush()

    rows = await _trace_rows(conversation_id)
    assert len(rows) == 1
    assert TRACE_SECRET not in json.dumps(rows[0].payload, ensure_ascii=False)
    assert rows[0].payload["redacted_fields"]


async def test_payload_truncation_and_per_conversation_pruning(client: httpx.AsyncClient, monkeypatch):
    ctx = await _setup(client)
    conversation_id = ctx["conversation"]["id"]
    monkeypatch.setattr(trace_mod, "MAX_EVENTS_PER_CONV", 3)

    recorder = TraceRecorder(conversation_id=conversation_id, run_id="small-run", start_seq=0)
    for index in range(5):
        await recorder.response({"index": index, "blob": "x" * 1000})
    await recorder.flush()

    rows = await _trace_rows(conversation_id)
    assert len(rows) == 3
    # 按 created_at/seq 从旧到新裁剪，留下的必须是最新的三条。
    assert [row.payload["index"] for row in rows] == [2, 3, 4]

    big = TraceRecorder(conversation_id=conversation_id, run_id="big-run", start_seq=10)
    await big.response({"raw": "y!" * (MAX_EVENT_BYTES // 2 + 512)})
    await big.flush()

    rows = await _trace_rows(conversation_id)
    latest = next(row for row in rows if row.run_id == "big-run")
    assert latest.truncated is True
    assert latest.payload["__truncated__"] is True
    assert latest.payload["head"] and latest.payload["tail"]
    assert latest.bytes > MAX_EVENT_BYTES
    # 裁剪仍把最新一条留下（最新一轮始终可查）。
    assert len(rows) == 3


def test_structural_truncation_keeps_messages_and_valid_json():
    """超限时按消息条数裁剪：保留 system 与最新几条，JSON 仍可解析。"""
    messages = [{"role": "system", "content": "S" * 500}]
    for index in range(60):
        messages.append({"role": "user", "content": f"turn-{index:02d}-" + "x" * 1000})
    payload = {"transport": "gateway", "body": {"model": "m", "messages": messages}}
    limit = 30_000
    assert trace_mod._serialise(payload) > limit

    result = trace_mod._truncate_payload(payload, max_bytes=limit)
    raw = json.dumps(result, ensure_ascii=False).encode("utf-8")
    assert len(raw) <= limit
    parsed = json.loads(raw)  # 结构裁剪后必须是合法 JSON

    kept = parsed["body"]["messages"]
    assert kept[0]["role"] == "system"  # system 消息永不丢弃
    assert len(kept) < len(messages)
    assert parsed["truncated"] is True
    assert parsed["truncated_messages"] > 0
    assert parsed["original_messages"] == len(messages)
    assert kept[-1]["content"].startswith("turn-59-")  # 最新一轮保留


def test_structural_truncation_clips_single_huge_message():
    """单条消息里的超长字段按字节裁剪，保留结构而不是从 JSON 文本中间切断。"""
    payload = {
        "messages": [
            {"role": "assistant", "content": "a" * 400_000, "extra": "b" * 400_000}
        ]
    }
    limit = 600_000
    result = trace_mod._truncate_payload(payload, max_bytes=limit)
    assert trace_mod._serialise(result) <= limit
    message = result["messages"][0]
    assert message["role"] == "assistant"
    assert "已截断" in message["content"]
    assert "已截断" in message["extra"]


def test_structural_truncation_clips_oversized_system_prompt():
    """Anthropic 的 system 在消息数组之外：它太大时先裁它，保住整条消息链。"""
    payload = {
        "body": {
            "system": "S" * 400_000,
            "messages": [{"role": "user", "content": "hi"}],
        }
    }
    result = trace_mod._truncate_payload(payload, max_bytes=300_000)
    assert trace_mod._serialise(result) <= 300_000
    assert result["body"]["messages"] == [{"role": "user", "content": "hi"}]
    assert "已截断" in result["body"]["system"]


def test_truncation_fallback_is_still_valid_json():
    """没有消息数组可裁时退回头 / 尾摘要——摘要本身也必须是合法 JSON。"""
    payload = {"blob": "z" * 50_000}
    limit = 20_000
    result = trace_mod._truncate_payload(payload, max_bytes=limit)
    raw = json.dumps(result, ensure_ascii=False).encode("utf-8")
    assert len(raw) <= limit
    parsed = json.loads(raw)
    assert parsed["__truncated__"] is True
    assert parsed["head"] and parsed["tail"]


def test_new_volume_limits_are_balanced():
    """2 MiB × 500 ≈ 1 GiB 仍大于 100 MiB，但两个参数已大致同步（旧值差 20 倍）。"""
    assert trace_mod.MAX_EVENT_BYTES == 2 * 1024 * 1024
    assert trace_mod.MAX_EVENTS_PER_CONV == 500
    assert trace_mod.MAX_CONV_BYTES == 100 * 1024 * 1024


def test_raw_collector_keeps_head_and_tail():
    collector = RawCollector(head_bytes=200, tail_bytes=100)
    for index in range(200):
        collector.add(f"line-{index:03d}-" + "x" * 20)
    assert collector.truncated is True
    lines = collector.lines()
    assert lines[0].startswith("line-000")
    assert lines[-1].startswith("line-199")
    assert sum(len(line.encode("utf-8")) for line in lines) <= 300 + 21


def test_context_snapshot_includes_system_prompt_content_and_clips_history():
    ctx = SimpleNamespace(
        system_prompt="S" * 100,
        prompt="本轮用户消息",
        history=[{"role": "user", "content": "a" * 20_000}]
        + [{"role": "assistant", "content": "b" * 8_000} for _ in range(12)],
        model="fake-model",
        workspace_dir="/tmp/ws",
        session_id="kernel-sess",
        agent_id="profile-1",
        skills=[SimpleNamespace(name="skill-a")],
        mcp_servers=[SimpleNamespace(name="mcp-a")],
    )
    snapshot = build_context_snapshot(
        ctx,
        "user-message-1",
        assistant_message_id="assistant-message-1",
        metadata={"agent_type_id": "custom-cli", "run_mode": "chat"},
    )
    assert snapshot["system_prompt"] == {
        "chars": 100,
        "sha256_prefix": hashlib.sha256(("S" * 100).encode()).hexdigest()[:16],
        "content": "S" * 100,
    }
    assert snapshot["truncated"] is True
    total = sum(len(entry.get("content", "").encode("utf-8")) for entry in snapshot["history"])
    assert total <= 64 * 1024
    assert all(
        len(entry.get("content", "").encode("utf-8")) <= 16 * 1024
        for entry in snapshot["history"]
    )
    assert snapshot["history_count"] == 13
    assert snapshot["skills"] == ["skill-a"]
    assert snapshot["mcp_servers"] == ["mcp-a"]
    assert snapshot["user_message_id"] == "user-message-1"
    assert snapshot["assistant_message_id"] == "assistant-message-1"
    assert snapshot["agent_type_id"] == "custom-cli"
    assert snapshot["run_mode"] == "chat"


async def test_context_snapshot_scrubs_secret_in_system_prompt(client: httpx.AsyncClient):
    ctx = await _setup(client, system_prompt=f"prefix {TRACE_SECRET} suffix")
    await _set_trace_debug(client, ctx, True)
    await _send(client, ctx, "hello")
    rows = await _trace_rows(ctx["conversation"]["id"])
    snapshot = next(row for row in rows if row.type == "context_snapshot")
    assert TRACE_SECRET not in snapshot.payload["system_prompt"]["content"]
    assert "***" in snapshot.payload["system_prompt"]["content"]
    assert TRACE_SECRET not in json.dumps(snapshot.payload, ensure_ascii=False)


# --- API 内核（openai-harness）的请求 / 响应采集 -----------------------------


def _sse(*chunks: dict) -> bytes:
    return b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks) + b"data: [DONE]\n\n"


TOOL_CHUNK = {
    "choices": [
        {
            "delta": {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_1",
                        "function": {"name": "run_shell", "arguments": '{"command": "echo hi"}'},
                    }
                ]
            }
        }
    ]
}
FINAL_CHUNKS = [
    {"choices": [{"delta": {"content": "all "}}]},
    {"choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}]},
    {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}},
]


class _RecordingTrace:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict, dict]] = []

    async def request(self, payload: dict, **kwargs) -> None:
        self.events.append(("request", payload, kwargs))

    async def response(self, payload: dict, **kwargs) -> None:
        self.events.append(("response", payload, kwargs))

    async def on_event(self, event) -> None:  # pragma: no cover - 适配器不直接调它
        pass

    async def flush(self) -> None:  # pragma: no cover - 适配器不负责落盘
        pass


async def test_openai_harness_traces_each_step_and_reads_finish_reason(monkeypatch, tmp_path):
    definition = get_agent("openai-harness")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        chunks = [TOOL_CHUNK] if len(seen) == 1 else FINAL_CHUNKS
        return httpx.Response(
            200, content=_sse(*chunks), headers={"content-type": "text/event-stream"}
        )

    monkeypatch.setattr(
        definition,
        "create_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        raising=False,
    )
    trace = _RecordingTrace()
    ctx = AgentContext(
        agent_id="a1",
        agent_name="Harness",
        gateway_url="https://gateway.example/v1",
        api_key=TRACE_SECRET,
        model="gpt-4o-mini",
        workspace_dir=str(tmp_path),
        prompt="check the workspace",
        trace=trace,
    )

    events = [event async for event in definition.stream(ctx)]
    assert events and events[-1].type.value == "usage"

    requests = [payload for kind, payload, _ in trace.events if kind == "request"]
    responses = [payload for kind, payload, _ in trace.events if kind == "response"]
    assert len(requests) == 2 and len(responses) == 2
    assert [item["step"] for item in requests] == [0, 1]
    assert requests[0]["transport"] == "http"
    assert requests[0]["method"] == "POST"
    assert requests[0]["body"]["model"] == "gpt-4o-mini"
    # 白名单脱敏：Authorization 不会原样入库。
    assert requests[0]["headers"]["Authorization"] == "***"
    assert responses[0]["status_code"] == 200
    assert responses[0]["chunk_count"] >= 1
    assert responses[0]["raw_sse"]
    assert responses[-1]["finish_reason"] == "stop"
    assert responses[-1]["usage"] == {"prompt_tokens": 7, "completion_tokens": 3}


async def test_recorder_on_event_captures_all_event_types_and_merges_deltas(client: httpx.AsyncClient):
    from app.agents.events import AgentEvent, EventType

    ctx = await _setup(client)
    conversation_id = ctx["conversation"]["id"]
    recorder = TraceRecorder(
        conversation_id=conversation_id,
        owner_id=ctx["user"]["id"],
        run_id="all-events-run",
        turn_index=0,
    )
    await recorder.request({"transport": "http", "step": 2})

    events = [
        AgentEvent(type=EventType.RUN_STARTED, payload={"run_id": "all-events-run"}),
        AgentEvent(type=EventType.THINKING_DELTA, text="先想"),
        AgentEvent(type=EventType.THINKING_DELTA, text="一下"),
        AgentEvent(type=EventType.MESSAGE_DELTA, text="你好"),
        AgentEvent(type=EventType.MESSAGE_DELTA, text="世界"),
        AgentEvent(
            type=EventType.TOOL_CALL,
            name="run_shell",
            call_id="c1",
            payload={"input": {"cmd": "ls"}},
        ),
        AgentEvent(
            type=EventType.TOOL_RESULT,
            call_id="c1",
            payload={"output": "ok", "is_error": False},
        ),
        AgentEvent(type=EventType.USAGE, payload={"input_tokens": 10, "output_tokens": 5}),
        AgentEvent(type=EventType.USAGE_RAW, payload={"raw": True}),
        AgentEvent(type=EventType.CONTEXT_USAGE, payload={"used": 100}),
        AgentEvent(type=EventType.CONTEXT_WINDOW, payload={"limit": 1000}),
        AgentEvent(type=EventType.CONTEXT_COMPACTED, payload={"before": 900, "after": 200}),
        AgentEvent(type=EventType.SESSION, payload={"session_id": "s1"}),
        AgentEvent(type=EventType.LOG, text="日志内容", payload={"level": "debug"}),
        AgentEvent(type=EventType.ERROR, text="出错了"),
        AgentEvent(type=EventType.RUN_FINISHED, payload={"status": "done", "exit_code": 0}),
    ]
    for ev in events:
        await recorder.on_event(ev)
    await recorder.flush()

    rows = await _trace_rows(conversation_id)
    types = [row.type for row in rows]
    assert all(len(t) <= 24 for t in types)
    assert all(t in trace_mod.TRACE_EVENT_TYPES for t in types)

    # 多条 thinking / message delta 必须聚合为 1 条 model_output，且位于 tool_call 之前。
    assert types.count("model_output") == 1
    assert types.index("model_output") < types.index("tool_call")
    output = next(row for row in rows if row.type == "model_output")
    assert output.payload["thinking"] == "先想一下"
    assert output.payload["text"] == "你好世界"
    assert output.payload["segment_index"] == 0
    assert output.payload["thinking_chars"] == 4
    assert output.payload["text_chars"] == 4

    # tool_call 继承 request.step；tool_result 回填工具名与非负耗时。
    tool_call = next(row for row in rows if row.type == "tool_call")
    assert tool_call.payload["step"] == 2
    tool_result = next(row for row in rows if row.type == "tool_result")
    assert tool_result.payload["name"] == "run_shell"
    assert isinstance(tool_result.duration_ms, int) and tool_result.duration_ms >= 0

    # 用量与上下文指标全部入轨。
    usage_kinds = [row.payload["kind"] for row in rows if row.type == "usage_metrics"]
    assert usage_kinds == [
        "usage",
        "usage_raw",
        "context_usage",
        "context_window",
        "context_compacted",
    ]

    # 运行事件与生命周期完整。
    rt_kinds = [row.payload["kind"] for row in rows if row.type == "runtime_event"]
    assert rt_kinds == ["session", "log", "error"]
    lifecycles = [row for row in rows if row.type == "run_lifecycle"]
    assert [lc.payload["phase"] for lc in lifecycles] == ["started", "finished"]
    assert isinstance(lifecycles[1].duration_ms, int) and lifecycles[1].duration_ms >= 0
    assert lifecycles[1].payload["summary"] == {
        "text_chars": 4,
        "thinking_chars": 4,
        "tool_call_count": 1,
    }


async def test_recorder_flush_persists_partial_model_output_on_abort(client: httpx.AsyncClient):
    from app.agents.events import AgentEvent, EventType

    ctx = await _setup(client)
    conversation_id = ctx["conversation"]["id"]
    recorder = TraceRecorder(
        conversation_id=conversation_id,
        owner_id=ctx["user"]["id"],
        run_id="abort-run",
        turn_index=0,
    )
    await recorder.on_event(AgentEvent(type=EventType.THINKING_DELTA, text="半截思考"))
    await recorder.on_event(AgentEvent(type=EventType.MESSAGE_DELTA, text="半截正文"))
    await recorder.flush()

    rows = await _trace_rows(conversation_id)
    assert len(rows) == 1
    assert rows[0].type == "model_output"
    assert rows[0].payload["thinking"] == "半截思考"
    assert rows[0].payload["text"] == "半截正文"


async def test_cli_trace_captures_duration_env_safe_and_files_content_without_secrets(tmp_path):
    import sys
    from app.agents.base import AgentDefinition, Invocation, Runtime
    from app.runtime.manager import ActiveRun
    from app.runtime.runner import stream_cli_run

    class _DummyCliDef(AgentDefinition):
        id = "dummy-cli"
        name = "Dummy CLI"
        runtime = Runtime.CLI

        def build_invocation(self, ctx):
            return Invocation(
                argv=[sys.executable, "-c", "print('hello-cli')"],
                env={
                    "SAFE_MODE": "verbose",
                    "MY_API_KEY": TRACE_SECRET,
                    "NOTE": f"token={TRACE_SECRET}",
                },
                files={"config.json": json.dumps({"note": f"val={TRACE_SECRET}", "ok": True})},
                cwd=str(tmp_path),
            )

        def parse_line(self, line, run):
            return []

    trace = _RecordingTrace()
    ctx = AgentContext(
        agent_id="a1",
        agent_name="Dummy",
        api_key=TRACE_SECRET,
        workspace_dir=str(tmp_path),
        prompt="hi",
        trace=trace,
    )
    run = ActiveRun(id="r1", conversation_id="c1", agent_name="Dummy", owner_id=None)
    _ = [ev async for ev in stream_cli_run(_DummyCliDef(), ctx, run)]

    req = next(payload for kind, payload, _ in trace.events if kind == "request")
    inv = req["invocation"]
    assert inv["files_content"]["config.json"]
    assert TRACE_SECRET not in inv["files_content"]["config.json"]
    assert inv["env_safe"]["SAFE_MODE"] == "verbose"
    assert inv["env_safe"]["MY_API_KEY"] == "***"
    assert TRACE_SECRET not in inv["env_safe"]["NOTE"]

    resp_payload, resp_kwargs = next(
        (payload, kwargs) for kind, payload, kwargs in trace.events if kind == "response"
    )
    assert isinstance(resp_kwargs.get("duration_ms"), int) and resp_kwargs["duration_ms"] >= 0
    assert resp_payload["raw_line_count"] >= 1


async def test_openai_harness_trace_captures_error_body_headers_assembled_and_step(
    monkeypatch, tmp_path
):
    definition = get_agent("openai-harness")
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return httpx.Response(
                429,
                json={"error": {"message": "rate limited", "type": "rate_limit_error"}},
                headers={
                    "content-type": "application/json",
                    "x-request-id": "req-429",
                    "x-ratelimit-remaining-requests": "0",
                    "x-secret-header": "should-not-appear",
                },
            )
        chunks = [TOOL_CHUNK] if call_count == 2 else FINAL_CHUNKS
        return httpx.Response(
            200,
            content=_sse(*chunks),
            headers={
                "content-type": "text/event-stream",
                "x-request-id": f"req-{call_count}",
                "openai-processing-ms": "12",
            },
        )

    monkeypatch.setattr(
        definition,
        "create_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        raising=False,
    )
    trace = _RecordingTrace()
    ctx = AgentContext(
        agent_id="a1",
        agent_name="Harness",
        gateway_url="https://gateway.example/v1",
        api_key=TRACE_SECRET,
        model="gpt-4o-mini",
        workspace_dir=str(tmp_path),
        prompt="check error body",
        trace=trace,
    )
    try:
        _ = [event async for event in definition.stream(ctx)]
    except httpx.HTTPStatusError:
        pass
    err_resp = next(payload for kind, payload, _ in trace.events if kind == "response")
    assert err_resp["status_code"] == 429
    assert "rate limited" in err_resp["body"]
    assert err_resp["headers"]["x-request-id"] == "req-429"
    assert err_resp["headers"]["x-ratelimit-remaining-requests"] == "0"
    assert "x-secret-header" not in err_resp["headers"]

    trace2 = _RecordingTrace()
    ctx2 = AgentContext(
        agent_id="a1",
        agent_name="Harness",
        gateway_url="https://gateway.example/v1",
        api_key=TRACE_SECRET,
        model="gpt-4o-mini",
        workspace_dir=str(tmp_path),
        prompt="check assembled",
        trace=trace2,
    )
    events = [event async for event in definition.stream(ctx2)]
    tc_events = [ev for ev in events if ev.type.value == "tool.call"]
    assert tc_events and tc_events[0].payload.get("step") == 0
    responses = [payload for kind, payload, _ in trace2.events if kind == "response"]
    assert responses[-1]["headers"]["openai-processing-ms"] == "12"
    assert responses[-1]["assembled"]["content"] == "all done"


async def test_trace_endpoint_filters_by_run_id_and_types_and_reports_pruned(
    client: httpx.AsyncClient,
):
    ctx = await _setup(client)
    conversation_id = ctx["conversation"]["id"]
    async with SessionLocal() as session:
        session.add_all(
            [
                TraceEvent(
                    conversation_id=conversation_id,
                    owner_id=ctx["user"]["id"],
                    run_id="r1",
                    turn_index=0,
                    seq=5,
                    type="request",
                    payload={"n": 1},
                    bytes=10,
                ),
                TraceEvent(
                    conversation_id=conversation_id,
                    owner_id=ctx["user"]["id"],
                    run_id="r1",
                    turn_index=0,
                    seq=6,
                    type="tool_call",
                    payload={"name": "ls"},
                    bytes=10,
                ),
                TraceEvent(
                    conversation_id=conversation_id,
                    owner_id=ctx["user"]["id"],
                    run_id="r2",
                    turn_index=1,
                    seq=7,
                    type="runtime_event",
                    payload={"kind": "error", "message": "boom"},
                    bytes=10,
                ),
            ]
        )
        await session.commit()

    resp = await client.get(
        f"/api/conversations/{conversation_id}/trace",
        params={"run_id": "r1", "types": "request,tool_call"},
        headers=ctx["headers"],
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert [item["seq"] for item in data["items"]] == [5, 6]
    assert data["pruned"] is True
    assert data["min_seq"] == 5

    bad = await client.get(
        f"/api/conversations/{conversation_id}/trace",
        params={"types": "not_a_real_type"},
        headers=ctx["headers"],
    )
    assert bad.status_code == 400


async def test_trace_debug_works_when_auth_disabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_enabled", False)
    await reset_database()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        await c.put("/api/system/title", json={"enabled": False})
        me_before = (await c.get("/api/auth/me")).json()
        assert me_before["trace_debug"] is False

        updated = (await c.put("/api/auth/me", json={"trace_debug": True})).json()
        assert updated["trace_debug"] is True
        me_after = (await c.get("/api/auth/me")).json()
        assert me_after["trace_debug"] is True

        gw_resp = await c.post(
            "/api/gateways",
            json={
                "name": "本地测试网关",
                "base_url": "https://gw.example/v1",
                "protocol": "openai",
                "auth_style": "bearer",
                "api_key": TRACE_SECRET,
                "selected_models": ["fake-model"],
            },
        )
        assert gw_resp.status_code == 201, gw_resp.text
        agent = (
            await c.post(
                "/api/agents",
                json={
                    "name": "无鉴权测试智能体",
                    "type_id": "custom-cli",
                    "gateway_id": gw_resp.json()["id"],
                    "model": "fake-model",
                    "options": cli_options("noauth-sess"),
                },
            )
        ).json()
        conv = (
            await c.post("/api/conversations", json={"agent_profile_id": agent["id"]})
        ).json()
        async with c.stream(
            "POST",
            f"/api/conversations/{conv['id']}/messages",
            json={"content": "hello noauth"},
        ) as stream:
            assert stream.status_code == 200
            async for _ in stream.aiter_lines():
                pass
        rows = await _trace_rows(conv["id"])
        assert rows and any(row.type == "context_snapshot" for row in rows)


async def test_is_trace_debug_enabled_for_owner_and_local(client: httpx.AsyncClient, monkeypatch):
    from app.runtime.service import is_trace_debug_enabled

    ctx = await _setup(client)
    async with SessionLocal() as session:
        assert await is_trace_debug_enabled(session, ctx["user"]["id"]) is False
    await _set_trace_debug(client, ctx, True)
    async with SessionLocal() as session:
        assert await is_trace_debug_enabled(session, ctx["user"]["id"]) is True

    monkeypatch.setattr(get_settings(), "auth_enabled", False)
    async with SessionLocal() as session:
        assert await is_trace_debug_enabled(session, None) is False


async def test_auth_enabled_with_none_owner_never_reads_global_setting(
    client: httpx.AsyncClient, monkeypatch
):
    from app.models import PlatformSetting
    from app.runtime.service import is_trace_debug_enabled

    # 预先写入无鉴权全局开关为 True
    async with SessionLocal() as session:
        session.add(
            PlatformSetting(key="trace_debug", value=json.dumps({"enabled": True}))
        )
        await session.commit()

    # 鉴权开启时，owner_id=None 绝不能穿透读取全局开关
    monkeypatch.setattr(get_settings(), "auth_enabled", True)
    async with SessionLocal() as session:
        assert await is_trace_debug_enabled(session, None) is False


async def test_trace_recorder_scrubs_mcp_and_upstream_extra_secrets(
    client: httpx.AsyncClient,
):
    from app.agents.mcp import McpServerSpec

    ctx_setup = await _setup(client)
    conversation_id = ctx_setup["conversation"]["id"]
    mcp_secret = "mcp-super-secret-999"
    upstream_secret = "upstream-real-gateway-key-888"
    proxy_token = "proxy-token-placeholder"

    # 模拟记录网关已把 ctx.api_key 替换成 proxy_token，真实密钥通过 extra_secrets 传入
    agent_ctx = AgentContext(
        agent_id="a1",
        agent_name="TraceAgent",
        api_key=proxy_token,
        system_prompt=f"sys {mcp_secret} and {upstream_secret}",
        mcp_servers=[
            McpServerSpec(
                slug="demo-mcp",
                name="demo-mcp",
                transport="http",
                url="https://mcp.example",
                headers={"X-Custom-Auth": mcp_secret},
            )
        ],
    )
    async with SessionLocal() as session:
        recorder = await TraceRecorder.create(
            session,
            conversation_id=conversation_id,
            owner_id=ctx_setup["user"]["id"],
            run_id="sec-run",
            turn_index=0,
            ctx=agent_ctx,
            user_message_id="u1",
            extra_secrets=[upstream_secret, mcp_secret],
        )
    await recorder.runtime_event(
        "error",
        {"message": f"leaked {mcp_secret} {upstream_secret}"},
        error=f"err {mcp_secret} {upstream_secret}",
    )
    await recorder.flush()

    rows = await _trace_rows(conversation_id)
    assert rows
    for row in rows:
        blob = json.dumps(row.payload, ensure_ascii=False)
        assert mcp_secret not in blob
        assert upstream_secret not in blob
        if row.error:
            assert mcp_secret not in row.error
            assert upstream_secret not in row.error


async def test_mcp_task_card_writes_runtime_event(client: httpx.AsyncClient, tmp_path):
    from app.api.task_cards_internal import TaskCardUpdateRequest, update_task_card
    from app.runtime import task_card_mcp
    from app.runtime.manager import registry as run_registry

    ctx_setup = await _setup(client)
    conversation_id = ctx_setup["conversation"]["id"]
    run = run_registry.register(
        conversation_id, "TraceAgent", ctx_setup["user"]["id"], run_id="mcp-tc-run"
    )
    recorder = TraceRecorder(
        conversation_id=conversation_id,
        owner_id=ctx_setup["user"]["id"],
        run_id=run.id,
        turn_index=0,
    )
    run.trace = recorder
    context_id, _root = task_card_mcp.begin(
        conversation_id, ctx_setup["user"]["id"], home_dir=tmp_path
    )
    token = task_card_mcp.read_token(context_id)
    assert token
    task_card_mcp.bind(context_id, conversation_id, ctx_setup["user"]["id"], run.id, "msg-a1")
    try:
        req = TaskCardUpdateRequest(
            context_id=context_id,
            action="create",
            title="MCP 测试任务",
            items=[
                {"id": "1", "text": "第一步", "done": False},
                {"id": "2", "text": "第二步", "done": False},
            ],
        )
        result = await update_task_card(req, authorization=f"Bearer {token}")
        assert result["ok"] is True
        await recorder.flush()

        rows = await _trace_rows(conversation_id)
        tc_rows = [
            row
            for row in rows
            if row.type == "runtime_event" and row.payload.get("kind") == "task_card"
        ]
        assert len(tc_rows) == 1
        assert tc_rows[0].payload["source"] == "mcp"
        assert tc_rows[0].payload["items_count"] == 2
    finally:
        task_card_mcp.finish(context_id, "complete")
        run_registry.finish(run)


async def test_recorder_reset_finished_and_emit_finish_fallback(client: httpx.AsyncClient):
    from app.agents.events import AgentEvent, EventType

    ctx_setup = await _setup(client)
    conversation_id = ctx_setup["conversation"]["id"]
    recorder = TraceRecorder(
        conversation_id=conversation_id,
        owner_id=ctx_setup["user"]["id"],
        run_id="retry-fallback-run",
        turn_index=0,
    )
    await recorder.on_event(AgentEvent(type=EventType.MESSAGE_DELTA, text="abc"))
    await recorder.on_event(AgentEvent(type=EventType.RUN_FINISHED, payload={"status": "error"}))
    assert recorder.finished_emitted is True

    # 切号重试前重置终态标记
    recorder.reset_finished()
    assert recorder.finished_emitted is False
    await recorder.emit_finish_fallback("cancelled", "用户中断")
    await recorder.flush()

    rows = await _trace_rows(conversation_id)
    finishes = [
        row
        for row in rows
        if row.type == "run_lifecycle" and row.payload.get("phase") == "finished"
    ]
    assert len(finishes) == 2
    fallback = finishes[-1]
    assert fallback.payload["fallback"] is True
    assert fallback.payload["status"] == "cancelled"
    assert isinstance(fallback.duration_ms, int) and fallback.duration_ms >= 0
    assert fallback.payload["summary"]["text_chars"] == 3


async def test_im_bridge_and_devices_respect_owner_trace_debug(monkeypatch):
    import inspect
    from app.api import devices as devices_api
    from app.im import bridge as im_bridge

    im_src = inspect.getsource(im_bridge.dispatch_message)
    dev_src = inspect.getsource(devices_api.run_on_device)
    assert "is_trace_debug_enabled" in im_src
    assert "trace_enabled=" in im_src
    assert "is_trace_debug_enabled" in dev_src
    assert "trace_enabled=" in dev_src
