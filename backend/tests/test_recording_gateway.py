"""记录网关（P1）：令牌生命周期、URL 拼接、转发头、SSE/JSON usage 解析、
去重记账与路由安全。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

from app.agents import AgentContext, get_agent
from app.agents.events import context_usage, text_delta, usage
from app.api import usage_gateway as gateway_route
from app.db import SessionLocal, engine, init_db
from app.models import (
    AgentProfile,
    Conversation,
    Gateway,
    Message,
    SQLModel,
    TraceEvent,
    UsageRecord,
)
from app.runtime import context as context_service
from app.runtime import recording_gateway as gw
from app.runtime import service as runtime_service
from app.runtime import usage_ledger
from app.runtime.manager import ActiveRun
from app.runtime.manager import registry as run_registry
from app.runtime.trace import TraceRecorder
from app.security import encrypt
from db_reset import reset_database


def _now():
    return datetime.now(timezone.utc)


@pytest_asyncio.fixture(autouse=True)
async def _schema_and_registry():
    """每个用例一份干净库 + 空注册表（注册表是进程级全局）。"""
    gw.registry.clear()
    await reset_database()
    yield
    gw.registry.clear()


# ---------------------------------------------------------------------------
# 令牌注册表
# ---------------------------------------------------------------------------


def test_registry_register_resolve_and_revoke():
    target = gw.registry.register(
        run_id="run-1", upstream_url="https://up.example/v1", api_key="secret",
        agent_type_id="claude-code", model="m",
    )
    assert len(target.token) >= 32
    resolved = gw.registry.resolve(target.token)
    assert resolved is target
    gw.registry.revoke(target.token)
    assert gw.registry.resolve(target.token) is None


def test_registry_expired_token_is_rejected():
    target = gw.registry.register(
        run_id="run-2", upstream_url="https://up.example", ttl_seconds=0
    )
    assert gw.registry.resolve(target.token) is None


def test_registry_revoke_run_removes_all_its_tokens():
    first = gw.registry.register(run_id="run-3", upstream_url="https://up.example")
    second = gw.registry.register(run_id="run-3", upstream_url="https://up.example")
    other = gw.registry.register(run_id="run-4", upstream_url="https://up.example")
    gw.registry.revoke_run("run-3")
    assert gw.registry.resolve(first.token) is None
    assert gw.registry.resolve(second.token) is None
    assert gw.registry.resolve(other.token) is not None


# ---------------------------------------------------------------------------
# URL 拼接
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("base", "path", "query", "expected"),
    [
        ("https://api.anthropic.com", "v1/messages", "", "https://api.anthropic.com/v1/messages"),
        ("https://api.anthropic.com/", "/v1/messages", "", "https://api.anthropic.com/v1/messages"),
        ("https://gw.example/v1", "v1/messages", "", "https://gw.example/v1/messages"),
        ("https://gw.example/v1/", "v1/messages", "", "https://gw.example/v1/messages"),
        ("https://api.openai.com/v1", "chat/completions", "", "https://api.openai.com/v1/chat/completions"),
        ("https://api.openai.com/v1", "v1/responses", "", "https://api.openai.com/v1/responses"),
        ("https://gw.example/v1", "", "", "https://gw.example/v1"),
        ("https://gw.example", "v1/messages", "x=1&y=2", "https://gw.example/v1/messages?x=1&y=2"),
    ],
)
def test_join_upstream_url(base, path, query, expected):
    assert gw.join_upstream_url(base, path, query) == expected


# ---------------------------------------------------------------------------
# 转发头
# ---------------------------------------------------------------------------


def test_forward_headers_inject_replaces_client_auth():
    """inject：子进程带来的代理 token 不能透传，换成服务端上游密钥。"""
    target = gw.ProxyTarget(
        token="t", run_id="r", upstream_url="https://up", auth_style="x-api-key",
        api_key="REAL-KEY", inject_key=True,
    )
    incoming = {
        "host": "127.0.0.1:8010",
        "content-type": "application/json",
        "anthropic-version": "2023-06-01",
        "x-api-key": "PROXY-TOKEN",
        "authorization": "Bearer PROXY-TOKEN",
    }
    headers = gw.build_forward_headers(incoming, target, inject=True)
    assert headers["x-api-key"] == "REAL-KEY"
    assert "authorization" not in headers  # bearer 模式下不额外塞
    assert headers["anthropic-version"] == "2023-06-01"
    assert "host" not in headers


def test_forward_headers_bearer_inject():
    target = gw.ProxyTarget(
        token="t", run_id="r", upstream_url="https://up", auth_style="bearer",
        api_key="REAL-KEY", inject_key=True,
    )
    headers = gw.build_forward_headers({"authorization": "Bearer PROXY"}, target, inject=True)
    assert headers["authorization"] == "Bearer REAL-KEY"


def test_trace_headers_use_whitelist_and_drop_custom_secrets():
    """轨迹只留白名单头：自定义头可能夹带密钥，不能原样入库。"""
    headers = gw.trace_safe_headers(
        {
            "authorization": "Bearer CLIENT",
            "x-api-key": "CLIENT-KEY",
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
            "x-custom-secret": "LEAK-ME",
            "host": "127.0.0.1:8010",
        }
    )
    assert headers["authorization"] == "Bearer CLIENT"  # 键在，值由 sanitize 掩码
    assert headers["content-type"] == "application/json"
    assert headers["anthropic-version"] == "2023-06-01"
    assert "x-custom-secret" not in headers
    assert "host" not in headers


def test_forward_headers_passthrough_keeps_client_auth():
    target = gw.ProxyTarget(
        token="t", run_id="r", upstream_url="https://up", auth_style="bearer",
        api_key="REAL-KEY", inject_key=False,
    )
    headers = gw.build_forward_headers(
        {
            "authorization": "Bearer CLIENT",
            "chatgpt-account-id": "acct-1",
            "originator": "codex_cli_rs",
            "session_id": "s-1",
        },
        target,
        inject=False,
    )
    assert headers["authorization"] == "Bearer CLIENT"
    # Codex ChatGPT 登录的身份头必须原样透传，否则上游会拒。
    assert headers["chatgpt-account-id"] == "acct-1"
    assert headers["originator"] == "codex_cli_rs"
    assert headers["session_id"] == "s-1"


# ---------------------------------------------------------------------------
# usage 解析
# ---------------------------------------------------------------------------


def test_accumulator_anthropic_stream_start_zero_then_delta():
    """message_start 全 0、message_delta 才有值：以最终有效值覆盖，不丢缓存字段。"""
    accumulator = gw.UsageAccumulator()
    accumulator.feed(
        b'event: message_start\ndata: {"type":"message_start","message":'
        b'{"id":"msg_1","model":"claude-x","usage":{"input_tokens":0,"output_tokens":0}}}\n\n'
    )
    accumulator.feed(
        b'event: message_delta\ndata: {"type":"message_delta","usage":'
        b'{"input_tokens":75,"cache_read_input_tokens":14848,'
        b'"cache_creation_input_tokens":100,"output_tokens":12}}\n\n'
    )
    accumulator.feed(b'event: message_stop\ndata: {"type":"message_stop"}\n\n')
    accumulator.finish()
    counts = accumulator.counts()
    assert accumulator.request_id == "msg_1"
    assert accumulator.model == "claude-x"
    assert counts["input_tokens"] == 75
    assert counts["cache_read_tokens"] == 14_848
    assert counts["cache_creation_tokens"] == 100
    assert counts["output_tokens"] == 12
    assert counts["context_tokens"] == 75 + 14_848 + 100


def test_accumulator_openai_chat_final_chunk():
    accumulator = gw.UsageAccumulator()
    accumulator.feed(
        b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"gpt-x",'
        b'"choices":[{"delta":{"content":"hi"}}]}\n\n'
    )
    accumulator.feed(
        b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk",'
        b'"usage":{"prompt_tokens":100,"completion_tokens":7,'
        b'"prompt_tokens_details":{"cached_tokens":40}}}\n\n'
    )
    accumulator.feed(b"data: [DONE]\n\n")
    accumulator.finish()
    counts = accumulator.counts()
    assert accumulator.request_id == "chatcmpl-1"
    assert counts["input_tokens"] == 60
    assert counts["cache_read_tokens"] == 40
    assert counts["output_tokens"] == 7
    assert counts["context_tokens"] == 100


def test_accumulator_openai_responses_completed():
    accumulator = gw.UsageAccumulator()
    accumulator.feed(
        b'data: {"type":"response.completed","response":'
        b'{"id":"resp_1","model":"gpt-5",'
        b'"usage":{"input_tokens":800,"output_tokens":60,'
        b'"input_tokens_details":{"cached_tokens":200},'
        b'"output_tokens_details":{"reasoning_tokens":20}}}}\n\n'
    )
    accumulator.finish()
    counts = accumulator.counts()
    assert accumulator.request_id == "resp_1"
    assert counts["input_tokens"] == 600
    assert counts["cache_read_tokens"] == 200
    assert counts["reasoning_tokens"] == 20
    assert counts["context_tokens"] == 800


def test_accumulator_non_streaming_json_and_split_chunks():
    """非流式单体 JSON；且一行被拆成多块也要能拼回来。"""
    accumulator = gw.UsageAccumulator()
    payload = b'{"id":"msg_2","model":"claude-y","usage":{"input_tokens":11,"output_tokens":3}}'
    accumulator.feed(payload[:20])
    accumulator.feed(payload[20:])
    accumulator.finish()
    assert accumulator.request_id == "msg_2"
    assert accumulator.window_tokens() == 11


def test_accumulator_missing_usage_is_none_not_zero():
    accumulator = gw.UsageAccumulator()
    accumulator.feed(b'data: {"type":"message_stop"}\n\n')
    accumulator.finish()
    assert accumulator.window_tokens() is None
    assert all(value is None for value in accumulator.counts().values())


# ---------------------------------------------------------------------------
# 记账（去重 / unknown）
# ---------------------------------------------------------------------------


async def test_persist_usage_writes_one_row_and_dedups():
    target = gw.registry.register(
        run_id="persist-run", upstream_url="https://up.example/v1",
        protocol="anthropic", auth_style="x-api-key", api_key="k",
        agent_type_id="claude-code", model="claude-x", owner_id="u1", conversation_id="c1",
    )
    accumulator = gw.UsageAccumulator()
    accumulator.feed(
        b'data: {"type":"message_start","message":{"id":"msg_9","model":"claude-x",'
        b'"usage":{"input_tokens":10,"output_tokens":2}}}\n\n'
    )
    accumulator.finish()

    assert await gw.persist_usage(
        target, accumulator, status_code=200,
        started_at=_now(),
        duration_ms=12,
    )
    # 同一 request_id 再写：去重，不再新增。
    assert not await gw.persist_usage(
        target, accumulator, status_code=200,
        started_at=_now(),
        duration_ms=12,
    )

    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(UsageRecord).where(UsageRecord.run_id == "persist-run")
            )
        ).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.source == "gateway"
    assert row.request_id == "msg_9"
    assert row.input_tokens == 10
    assert row.output_tokens == 2
    assert row.context_tokens == 10


async def test_persist_usage_without_usage_records_unknown():
    target = gw.registry.register(run_id="unknown-run", upstream_url="https://up")
    accumulator = gw.UsageAccumulator()
    accumulator.finish()
    assert await gw.persist_usage(
        target, accumulator, status_code=500,
        started_at=_now(),
        duration_ms=5,
    )
    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(UsageRecord).where(UsageRecord.run_id == "unknown-run")
            )
        ).scalar_one()
    assert row.input_tokens is None
    assert row.output_tokens is None
    assert row.cost_source == "unknown"


# ---------------------------------------------------------------------------
# 路由（security + 端到端）
# ---------------------------------------------------------------------------


def test_is_loopback():
    assert gateway_route.is_loopback("127.0.0.1")
    assert gateway_route.is_loopback("127.0.0.42")
    assert gateway_route.is_loopback("::1")
    assert gateway_route.is_loopback("localhost")
    assert not gateway_route.is_loopback("10.0.0.1")
    assert not gateway_route.is_loopback(None)


async def test_route_rejects_unknown_token(client: httpx.AsyncClient):
    response = await client.post("/api/internal/usage-gateway/nope/v1/messages", content=b"{}")
    assert response.status_code == 401


async def test_route_rejects_non_loopback(client: httpx.AsyncClient, monkeypatch):
    monkeypatch.setattr(gateway_route, "is_loopback", lambda host: False)
    target = gw.registry.register(run_id="nb", upstream_url="https://up")
    response = await client.post(
        f"/api/internal/usage-gateway/{target.token}/v1/messages", content=b"{}"
    )
    assert response.status_code == 403


async def test_route_forwards_and_records(client: httpx.AsyncClient, monkeypatch):
    target = gw.registry.register(
        run_id="route-run", upstream_url="https://upstream.example/v1",
        protocol="anthropic", auth_style="x-api-key", api_key="REAL-KEY",
        agent_type_id="claude-code", model="claude-x", owner_id="u1", conversation_id="c1",
    )
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-api-key")
        body = (
            'event: message_start\n'
            'data: {"type":"message_start","message":{"id":"msg_route","model":"claude-x",'
            '"usage":{"input_tokens":10,"cache_read_input_tokens":5,"output_tokens":1}}}\n\n'
            'event: message_delta\n'
            'data: {"type":"message_delta","usage":{"output_tokens":7}}\n\n'
            'event: message_stop\n'
            'data: {"type":"message_stop"}\n\n'
        )
        return httpx.Response(
            200, content=body.encode(), headers={"content-type": "text/event-stream"}
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(gw, "make_http_client", lambda: httpx.AsyncClient(transport=transport))

    response = await client.post(
        f"/api/internal/usage-gateway/{target.token}/v1/messages",
        content=b'{"model":"claude-x"}',
        headers={"x-api-key": "PROXY-TOKEN", "content-type": "application/json"},
    )
    assert response.status_code == 200
    assert "message_start" in response.text
    # URL 拼接：上游 base 已带 /v1，CLI 又追加 /v1 → 不重复。
    assert seen["url"] == "https://upstream.example/v1/messages"
    # 鉴权注入：上游拿到真实密钥，而不是代理 token。
    assert seen["key"] == "REAL-KEY"

    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(UsageRecord).where(UsageRecord.run_id == "route-run")
            )
        ).scalar_one()
    assert row.request_id == "msg_route"
    assert row.input_tokens == 10
    assert row.cache_read_tokens == 5
    assert row.output_tokens == 7
    assert row.context_tokens == 15

# ---------------------------------------------------------------------------
# 运行级联调：gateway 优先不双记 / 原生兜底
# ---------------------------------------------------------------------------


async def _flow_rows(run_id: str, *, proxy_url: str):
    """造一条对话 + 智能体 + 自定义网关 + 一对消息，返回可执行的 PreparedRun。"""
    async with SessionLocal() as session:
        conversation = Conversation(
            id="flow-conv", agent_profile_id="flow-profile", title="联调", owner_id="u1"
        )
        profile = AgentProfile(id="flow-profile", name="cl", type_id="claude-code")
        gateway = Gateway(
            id="flow-gw", name="gw", kind="custom", protocol="anthropic",
            auth_style="x-api-key", base_url="https://up.example/v1",
            api_key_encrypted=encrypt("REAL"),
        )
        session.add_all([conversation, profile, gateway])
        await session.commit()
        user = Message(conversation_id="flow-conv", role="user", content="hi")
        assistant = Message(conversation_id="flow-conv", role="assistant", content="")
        session.add_all([user, assistant])
        await session.commit()
        await session.refresh(user)
        await session.refresh(assistant)
        ctx = AgentContext(
            agent_id="flow-profile", agent_name="cl", gateway_url=proxy_url,
            api_key="proxy-token", auth_style="x-api-key", model="claude-x",
        )
        run = ActiveRun(id=run_id, conversation_id="flow-conv", agent_name="cl")
        prepared = runtime_service.PreparedRun(
            conversation=conversation, profile=profile, gateway=gateway,
            definition=get_agent("claude-code"), ctx=ctx, run=run,
            user_message=user, assistant_message=assistant,
        )
        return prepared, assistant.id


async def test_consume_run_prefers_gateway_and_does_not_double_count(monkeypatch):
    """已有 gateway 行时：窗口快照取账本最新值，原生 usage 不再入账。"""
    prepared, assistant_id = await _flow_rows(
        "flow-run-gw", proxy_url="http://127.0.0.1:8010/api/internal/usage-gateway/tok"
    )
    # 预写一手账本：context = 1000 + 234 = 1234。
    await usage_ledger.record_isolated(
        usage_ledger.build_record(
            run_id="flow-run-gw", request_id="g1", source=usage_ledger.SOURCE_GATEWAY,
            counts=usage_ledger.normalize_usage(
                {"input_tokens": 1000, "cache_read_input_tokens": 234, "output_tokens": 10}
            ),
            owner_id="u1", conversation_id="flow-conv",
        )
    )

    async def fake_stream(definition, ctx, active_run):
        yield usage(input_tokens=9999, output_tokens=9999)
        yield context_usage(777)
        yield text_delta("ok")

    monkeypatch.setattr(runtime_service, "stream_run", fake_stream)
    async with SessionLocal() as session:
        async for _ in runtime_service.consume_run(session, prepared):
            pass

    async with SessionLocal() as session:
        assistant = await session.get(Message, assistant_id)
        rows = (
            await session.execute(
                select(UsageRecord).where(UsageRecord.run_id == "flow-run-gw")
            )
        ).scalars().all()
    assert assistant.context_tokens == 1234  # 账本覆盖原生 777
    assert len(rows) == 1  # 原生 usage 不再入账，不双记
    assert rows[0].source == usage_ledger.SOURCE_GATEWAY


async def test_consume_run_native_fallback_writes_native_row(monkeypatch):
    """没有 gateway 行时：本轮原生累计作为一行 native 入账，窗口快照来自 context.usage。"""
    prepared, assistant_id = await _flow_rows(
        "flow-run-native", proxy_url="https://up.example/v1"  # 非代理地址 = 未走记录网关
    )

    async def fake_stream(definition, ctx, active_run):
        yield usage(input_tokens=500, output_tokens=20)
        yield context_usage(480)
        yield text_delta("ok")

    monkeypatch.setattr(runtime_service, "stream_run", fake_stream)
    async with SessionLocal() as session:
        async for _ in runtime_service.consume_run(session, prepared):
            pass

    async with SessionLocal() as session:
        assistant = await session.get(Message, assistant_id)
        rows = (
            await session.execute(
                select(UsageRecord).where(UsageRecord.run_id == "flow-run-native")
            )
        ).scalars().all()
    assert assistant.context_tokens == 480
    assert len(rows) == 1
    assert rows[0].source == usage_ledger.SOURCE_NATIVE
    assert rows[0].input_tokens == 500
    assert rows[0].context_tokens == 480


async def test_native_context_event_lands_in_ledger_mid_run(monkeypatch):
    """plan A：原生 context.usage 在**运行中**就落账，面板当场就能读到（不再等收尾）。"""
    prepared, assistant_id = await _flow_rows(
        "flow-run-live", proxy_url="https://up.example/v1"  # 非代理地址 = 原生
    )
    observed: list = []

    async def fake_stream(definition, ctx, active_run):
        yield context_usage(333)
        # 事件被 consume_run 处理完、生成器恢复到这里：此时账本应已有行。
        async with SessionLocal() as probe:
            rows = (
                await probe.execute(
                    select(UsageRecord).where(UsageRecord.run_id == "flow-run-live")
                )
            ).scalars().all()
            observed.append(
                [(row.source, row.request_id, row.context_tokens, row.input_tokens) for row in rows]
            )
            used, measured = await context_service.conversation_usage(
                probe, prepared.conversation, None, active_run_id="flow-run-live"
            )
            observed.append((used, measured))
        yield usage(input_tokens=1000, output_tokens=50)
        yield text_delta("ok")

    monkeypatch.setattr(runtime_service, "stream_run", fake_stream)
    async with SessionLocal() as session:
        async for _ in runtime_service.consume_run(session, prepared):
            pass

    # 运行中：已经有一行 native，context 是刚上报的 333。
    assert len(observed) == 2
    assert observed[0][0][0] == "native"
    assert observed[0][0][2] == 333
    # 面板运行中直接读到真实快照（不是估算）。
    assert observed[1] == (333, True)

    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(UsageRecord).where(UsageRecord.run_id == "flow-run-live")
            )
        ).scalars().all()
    # 收尾更新同一行，不新增：计费计数补齐，窗口仍是最后一次请求的 333。
    assert len(rows) == 1
    row = rows[0]
    assert row.input_tokens == 1000
    assert row.output_tokens == 50
    assert row.context_tokens == 333
    assert row.source == "native"


# ---------------------------------------------------------------------------
# 轨迹采集：网关是 CLI 内核真实报文的唯一可见点
# ---------------------------------------------------------------------------


async def _cli_run_with_trace(*, conversation_id: str = "trace-conv") -> tuple[ActiveRun, TraceRecorder]:
    async with SessionLocal() as session:
        if await session.get(AgentProfile, "trace-profile") is None:
            session.add(
                AgentProfile(id="trace-profile", name="cl", type_id="claude-code")
            )
        session.add(
            Conversation(id=conversation_id, agent_profile_id="trace-profile", title="轨迹联调")
        )
        await session.commit()
        run = run_registry.register(conversation_id, "cl")
        ctx = AgentContext(
            agent_id="trace-profile", agent_name="cl", model="claude-x",
            api_key="PROXY-TOKEN",
        )
        recorder = await TraceRecorder.create(
            session,
            conversation_id=conversation_id,
            owner_id=None,
            run_id=run.id,
            turn_index=0,
            ctx=ctx,
            user_message_id=None,
        )
    run.trace = recorder
    return run, recorder


async def test_route_writes_gateway_trace_for_cli_run(client: httpx.AsyncClient, monkeypatch):
    """CLI 内核 + 开启轨迹：网关请求 / 响应各写一条，正文脱敏后可查。"""
    run, recorder = await _cli_run_with_trace()
    try:
        target = gw.registry.register(
            run_id=run.id,
            upstream_url="https://upstream.example/v1",
            protocol="anthropic",
            auth_style="x-api-key",
            api_key="REAL-UPSTREAM-KEY",
            owner_id="u1",
            conversation_id=run.conversation_id,
            model="claude-x",
            capture_trace=True,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            body = (
                'event: message_start\n'
                'data: {"type":"message_start","message":{"id":"msg_trace","model":"claude-x",'
                '"usage":{"input_tokens":10,"output_tokens":1},"echo":"REAL-UPSTREAM-KEY"}}\n\n'
                'event: message_stop\n'
                'data: {"type":"message_stop"}\n\n'
            )
            return httpx.Response(
                200, content=body.encode(), headers={"content-type": "text/event-stream"}
            )

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(gw, "make_http_client", lambda: httpx.AsyncClient(transport=transport))

        response = await client.post(
            f"/api/internal/usage-gateway/{target.token}/v1/messages",
            content=json.dumps(
                {
                    "model": "claude-x",
                    "note": "leaked REAL-UPSTREAM-KEY",
                    "messages": [{"role": "user", "content": "hi REAL-UPSTREAM-KEY"}],
                }
            ).encode(),
            headers={
                "x-api-key": "PROXY-TOKEN",
                "authorization": "Bearer PROXY-TOKEN",
                "content-type": "application/json",
            },
        )
        assert response.status_code == 200
        await recorder.flush()

        async with SessionLocal() as session:
            rows = (
                await session.execute(
                    select(TraceEvent)
                    .where(TraceEvent.run_id == run.id)
                    .order_by(TraceEvent.seq)
                )
            ).scalars().all()

        assert [row.type for row in rows] == ["context_snapshot", "request", "response"]
        request_row, response_row = rows[1:]
        assert request_row.payload["transport"] == "gateway"
        assert request_row.payload["path"] == "v1/messages"
        # 消息数组完整保留（这正是 CLI 内核过去看不到的东西）。
        assert request_row.payload["body"]["messages"] == [
            {"role": "user", "content": "hi ***"}
        ]
        # 鉴权头按敏感键掩码，正文里的上游密钥按值擦除。
        assert request_row.payload["headers"]["x-api-key"] == "***"
        assert request_row.payload["headers"]["authorization"] == "***"
        dumped_request = json.dumps(request_row.payload, ensure_ascii=False)
        assert "REAL-UPSTREAM-KEY" not in dumped_request
        assert "PROXY-TOKEN" not in dumped_request

        assert response_row.payload["transport"] == "gateway"
        assert response_row.payload["status_code"] == 200
        assert response_row.payload["body"]["sse_events"][0]["type"] == "message_start"
        assert "REAL-UPSTREAM-KEY" not in json.dumps(response_row.payload, ensure_ascii=False)
    finally:
        run_registry.finish(run)


async def test_route_skips_trace_when_capture_disabled(client: httpx.AsyncClient, monkeypatch):
    """API 内核（capture_trace=False）不重复写轨迹：它自己的采集已经更完整。"""
    run, recorder = await _cli_run_with_trace(conversation_id="trace-conv-api")
    try:
        target = gw.registry.register(
            run_id=run.id,
            upstream_url="https://upstream.example/v1",
            protocol="openai",
            capture_trace=False,
        )
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json={"usage": {"total_tokens": 3}})
        )
        monkeypatch.setattr(gw, "make_http_client", lambda: httpx.AsyncClient(transport=transport))

        response = await client.post(
            f"/api/internal/usage-gateway/{target.token}/chat/completions",
            content=b'{"messages":[]}',
        )
        assert response.status_code == 200
        await recorder.flush()

        async with SessionLocal() as session:
            rows = (
                await session.execute(select(TraceEvent).where(TraceEvent.run_id == run.id))
            ).scalars().all()
        # 只有建采集器时的 context_snapshot；转发层一条都不补。
        assert [row.type for row in rows] == ["context_snapshot"]
    finally:
        run_registry.finish(run)


async def test_passthrough_error_body_scrubs_client_oauth_token(
    client: httpx.AsyncClient, monkeypatch
):
    """官方 OAuth passthrough：平台没有密钥，也要把客户端带来的令牌从错误体里擦掉。"""
    oauth = "OAUTH-ACCESS-TOKEN-1234"
    target = gw.registry.register(
        run_id="pass-run",
        upstream_url="https://api.anthropic.com",
        protocol="anthropic",
        auth_style="bearer",
        api_key=None,
        inject_key=False,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        # passthrough：客户端自己的 Authorization 原样到上游。
        assert request.headers.get("authorization") == f"Bearer {oauth}"
        body = json.dumps({"error": f"invalid token {oauth}"})
        return httpx.Response(
            401, content=body.encode(), headers={"content-type": "application/json"}
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(gw, "make_http_client", lambda: httpx.AsyncClient(transport=transport))

    response = await client.post(
        f"/api/internal/usage-gateway/{target.token}/v1/messages",
        content=b"{}",
        headers={"authorization": f"Bearer {oauth}"},
    )
    assert response.status_code == 401
    assert oauth not in response.text
    assert "***" in response.text


async def test_gateway_trace_error_column_scrubs_query_key(
    client: httpx.AsyncClient, monkeypatch
):
    """上游异常文本可能带完整 URL：query 鉴权的密钥不能跟着进轨迹的 error 列。"""
    run, recorder = await _cli_run_with_trace(conversation_id="trace-conv-err")
    try:
        target = gw.registry.register(
            run_id=run.id,
            upstream_url="https://upstream.example/v1",
            protocol="anthropic",
            auth_style="query",
            api_key="QUERY-UPSTREAM-KEY",
            conversation_id=run.conversation_id,
            capture_trace=True,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(
                f"connection failed: {request.url}", request=request
            )

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(gw, "make_http_client", lambda: httpx.AsyncClient(transport=transport))

        response = await client.post(
            f"/api/internal/usage-gateway/{target.token}/v1/messages", content=b"{}"
        )
        assert response.status_code == 502
        await recorder.flush()

        async with SessionLocal() as session:
            rows = (
                await session.execute(
                    select(TraceEvent)
                    .where(TraceEvent.run_id == run.id, TraceEvent.type == "response")
                )
            ).scalars().all()
        assert len(rows) == 1
        assert rows[0].error
        assert "QUERY-UPSTREAM-KEY" not in rows[0].error
        assert "QUERY-UPSTREAM-KEY" not in json.dumps(rows[0].payload, ensure_ascii=False)
    finally:
        run_registry.finish(run)


def test_assemble_sse_response_supports_chat_anthropic_and_responses():
    chat = gw.assemble_sse_response(
        [
            {"id": "c1", "model": "gpt-4o", "choices": [{"delta": {"reasoning_content": "想"}}]},
            {
                "choices": [
                    {
                        "delta": {
                            "content": "答",
                            "tool_calls": [
                                {"index": 0, "id": "tc1", "function": {"name": "ls", "arguments": "{"}}
                            ],
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]},
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        ]
    )
    assert chat is not None
    assert chat["model"] == "gpt-4o"
    assert chat["thinking"] == "想"
    assert chat["text"] == "答"
    assert chat["finish_reason"] == "tool_calls"
    assert chat["tool_calls"] == [{"id": "tc1", "name": "ls", "arguments": "{}"}]
    assert chat["usage"] == {"prompt_tokens": 5, "completion_tokens": 2}

    anthropic = gw.assemble_sse_response(
        [
            {
                "type": "message_start",
                "message": {"id": "m1", "model": "claude-x", "usage": {"input_tokens": 10}},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "思考"},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "回复"},
            },
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {"type": "tool_use", "id": "tu1", "name": "read"},
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "input_json_delta", "partial_json": '{"p":1}'},
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 4},
            },
        ]
    )
    assert anthropic is not None
    assert anthropic["thinking"] == "思考"
    assert anthropic["text"] == "回复"
    assert anthropic["tool_calls"] == [{"id": "tu1", "name": "read", "arguments": '{"p":1}'}]
    assert anthropic["finish_reason"] == "end_turn"
    assert anthropic["usage"] == {"input_tokens": 10, "output_tokens": 4}

    responses = gw.assemble_sse_response(
        [
            {"type": "response.output_text.delta", "delta": "hi "},
            {"type": "response.output_text.delta", "delta": "there"},
            {
                "type": "response.completed",
                "response": {
                    "id": "r1",
                    "model": "gpt-5",
                    "status": "completed",
                    "usage": {"input_tokens": 3, "output_tokens": 2},
                },
            },
        ]
    )
    assert responses is not None
    assert responses["text"] == "hi there"
    assert responses["finish_reason"] == "completed"
    assert responses["model"] == "gpt-5"

    responses_tools = gw.assemble_sse_response(
        [
            {
                "type": "response.completed",
                "response": {
                    "id": "r2",
                    "model": "gpt-5",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "call_r1",
                            "name": "read_file",
                            "arguments": '{"path":"README.md"}',
                        }
                    ],
                    "usage": {"input_tokens": 12, "output_tokens": 7},
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            },
        ]
    )
    assert responses_tools is not None
    assert responses_tools["tool_calls"] == [
        {"id": "call_r1", "name": "read_file", "arguments": '{"path":"README.md"}'}
    ]
    assert responses_tools["usage"] == {"input_tokens": 12, "output_tokens": 7}


async def test_forward_trace_includes_response_headers_and_assembled_sse(
    client: httpx.AsyncClient, monkeypatch
):
    run, recorder = await _cli_run_with_trace(conversation_id="trace-conv-sse")
    try:
        target = gw.registry.register(
            run_id=run.id,
            upstream_url="https://upstream.example/v1",
            protocol="openai",
            auth_style="bearer",
            api_key="REAL-KEY",
            conversation_id=run.conversation_id,
            capture_trace=True,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            body = (
                'data: {"id":"c1","model":"gpt-4o","choices":[{"delta":{"content":"hello "}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"world"},"finish_reason":"stop"}],'
                '"usage":{"prompt_tokens":4,"completion_tokens":2}}\n\n'
                'data: [DONE]\n\n'
            )
            return httpx.Response(
                200,
                content=body.encode(),
                headers={
                    "content-type": "text/event-stream",
                    "x-request-id": "req-sse-1",
                    "x-secret-token": "nope",
                },
            )

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(gw, "make_http_client", lambda: httpx.AsyncClient(transport=transport))

        response = await client.post(
            f"/api/internal/usage-gateway/{target.token}/v1/chat/completions",
            json={"model": "gpt-4o", "stream": True, "messages": []},
        )
        assert response.status_code == 200
        _ = response.text
        await recorder.flush()

        async with SessionLocal() as session:
            row = (
                await session.execute(
                    select(TraceEvent).where(
                        TraceEvent.run_id == run.id, TraceEvent.type == "response"
                    )
                )
            ).scalar_one()
        assert row.payload["headers"]["x-request-id"] == "req-sse-1"
        assert "x-secret-token" not in row.payload["headers"]
        assert row.payload["assembled"]["text"] == "hello world"
        assert row.payload["assembled"]["finish_reason"] == "stop"
    finally:
        run_registry.finish(run)
