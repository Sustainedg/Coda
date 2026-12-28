"""T05 · 批量只读路由预览接口与 AgentMcpBrief.route_preview。"""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import event

from app.db import SessionLocal, engine
from app.models import McpServer
import mcp_fixtures
from mcp_fixtures import auth_headers, create_agent, register_user

auth_client = mcp_fixtures.auth_client

SSE_URL = "https://tools.example.test/mcp"


async def _add_server(
    *,
    owner_id: str | None,
    svc_id: str,
    slug: str,
    transport: str,
    url: str = SSE_URL,
    name: str | None = None,
    enabled: bool = True,
    available: bool = True,
    deleted: bool = False,
) -> None:
    async with SessionLocal() as session:
        session.add(
            McpServer(
                id=svc_id,
                name=name or slug,
                slug=slug,
                source_kind="manual",
                transport=transport,
                url=url,
                env_encrypted={},
                headers_encrypted={},
                enabled=enabled,
                available=available,
                owner_id=owner_id,
                deleted_at=datetime.now(timezone.utc) if deleted else None,
            )
        )
        await session.commit()


async def test_preview_example_dsh_blocked_and_claude_code_direct(auth_client):
    user = await register_user(auth_client, "preview-example")
    owner = user["user"]["id"]
    await _add_server(owner_id=owner, svc_id="svc-search", slug="svc-search", transport="sse")
    response = await auth_client.post(
        "/api/mcp-servers/route-preview",
        json={
            "pairs": [
                {"type_id": "deepseek-harness", "mcp_server_id": "svc-search"},
                {"type_id": "claude-code", "mcp_server_id": "svc-search"},
            ]
        },
        headers=auth_headers(user["access_token"]),
    )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["type_id"] for item in items] == ["deepseek-harness", "claude-code"]
    first, second = items
    assert first["native_status"] == "unsupported"
    assert first["route"] == "blocked"
    assert first["target_transport"] is None
    assert first["reason_code"] == "transport_unsupported"
    assert "旧 SSE" in first["reason"] or "SSE" in first["reason"]
    assert first["can_add"] is False
    assert second["native_status"] == "supported"
    assert second["route"] == "direct"
    assert second["target_transport"] == "sse"
    assert second["reason_code"] == "native_supported"
    assert second["reason"] is None
    assert second["can_add"] is True


async def test_preview_a1_same_url_http_changes_result_and_codex_pi(auth_client):
    user = await register_user(auth_client, "preview-a1")
    owner = user["user"]["id"]
    await _add_server(owner_id=owner, svc_id="svc-sse", slug="svc-sse", transport="sse")
    await _add_server(
        owner_id=owner,
        svc_id="svc-http",
        slug="svc-http",
        transport="http",
        url=SSE_URL,
    )
    headers = auth_headers(user["access_token"])
    for type_id in ("deepseek-harness", "pi", "codex"):
        payload = await auth_client.post(
            "/api/mcp-servers/route-preview",
            json={"pairs": [{"type_id": type_id, "mcp_server_id": "svc-sse"}]},
            headers=headers,
        )
        item = payload.json()["items"][0]
        assert item["route"] == "blocked", (type_id, item)
        assert item["reason_code"] == "transport_unsupported", (type_id, item)
    adapted = await auth_client.post(
        "/api/mcp-servers/route-preview",
        json={
            "pairs": [
                {"type_id": "deepseek-harness", "mcp_server_id": "svc-http"},
                {"type_id": "pi", "mcp_server_id": "svc-http"},
                {"type_id": "codex", "mcp_server_id": "svc-http"},
            ]
        },
        headers=headers,
    )
    assert adapted.status_code == 200
    for item in adapted.json()["items"]:
        assert item["route"] == "direct", item
        assert item["reason_code"] == "native_supported", item
        assert item["target_transport"] == "http"
        assert item["can_add"] is True


async def test_preview_validation_limits_and_duplicates(auth_client):
    user = await register_user(auth_client, "preview-validate")
    owner = user["user"]["id"]
    await _add_server(owner_id=owner, svc_id="svc-v", slug="svc-v", transport="http", url=SSE_URL)
    headers = auth_headers(user["access_token"])
    url = "/api/mcp-servers/route-preview"
    pair = {"type_id": "deepseek-harness", "mcp_server_id": "svc-v"}
    for body in (
        {"pairs": []},
        {"pairs": [pair, pair]},
        {"pairs": [{**pair, "extra": 1}]},
        {"pairs": [{**pair, "type_id": ""}]},
        {"pairs": [{**pair, "type_id": "   "}]},
        {"pairs": [pair], "extra": True},
        {"pairs": [{**pair, "token": "x"}]},
        {"pairs": [{**pair, "mcp_server_id": f"s-{i}"} for i in range(201)]},
    ):
        response = await auth_client.post(url, json=body, headers=headers)
        assert response.status_code == 422, (body, response.text)


async def test_preview_batch_one_and_two_hundred_same_sql_count(auth_client):
    user = await register_user(auth_client, "preview-sql")
    owner = user["user"]["id"]
    async with SessionLocal() as session:
        for index in range(10):
            session.add(
                McpServer(
                    id=f"svc-{index}",
                    name=f"服务{index}",
                    slug=f"svc-{index}",
                    source_kind="manual",
                    transport="http",
                    url=SSE_URL,
                    env_encrypted={},
                    headers_encrypted={},
                    enabled=True,
                    available=True,
                    owner_id=owner,
                )
            )
        await session.commit()
    type_ids = [
        "claude-code", "codex", "deepseek-harness", "codebuddy-cli", "pi",
        "qwen-cli", "hermes-agent", "openclaw", "openai-harness", "custom-cli",
        "unknown-0", "unknown-1", "unknown-2", "unknown-3", "unknown-4",
        "unknown-5", "unknown-6", "unknown-7", "unknown-8", "unknown-9",
    ]
    all_pairs = [
        {"type_id": type_id, "mcp_server_id": f"svc-{index}"}
        for type_id in type_ids
        for index in range(10)
    ]
    assert len(all_pairs) == 200
    headers = auth_headers(user["access_token"])
    counted: list[str] = []

    def _before(_conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("SELECT"):
            counted.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _before)
    try:
        await auth_client.post(
            "/api/mcp-servers/route-preview",
            json={"pairs": all_pairs[:1]},
            headers=headers,
        )
        one_count = len(counted)
        counted.clear()
        response = await auth_client.post(
            "/api/mcp-servers/route-preview",
            json={"pairs": all_pairs},
            headers=headers,
        )
        many_count = len(counted)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _before)
    assert response.status_code == 200, response.text
    assert one_count == many_count, (one_count, many_count)
    items = response.json()["items"]
    assert len(items) == 200
    assert [item["type_id"] for item in items] == [pair["type_id"] for pair in all_pairs]
    assert [item["mcp_server_id"] for item in items] == [
        pair["mcp_server_id"] for pair in all_pairs
    ]


async def test_preview_errors_are_uniform_404_no_partial_data(auth_client):
    await register_user(auth_client, "root-preview")
    user_a = await register_user(auth_client, "preview-a")
    user_b = await register_user(auth_client, "preview-b")
    owner_a = user_a["user"]["id"]
    owner_b = user_b["user"]["id"]
    await _add_server(owner_id=owner_a, svc_id="mine", slug="mine", transport="http", url=SSE_URL)
    await _add_server(
        owner_id=owner_a,
        svc_id="deleted",
        slug="deleted",
        transport="http",
        url=SSE_URL,
        deleted=True,
    )
    await _add_server(
        owner_id=owner_b, svc_id="theirs", slug="theirs", transport="http", url=SSE_URL
    )
    headers = auth_headers(user_a["access_token"])
    base_pair = {"type_id": "deepseek-harness", "mcp_server_id": "mine"}
    for bad in ("missing", "deleted", "theirs"):
        response = await auth_client.post(
            "/api/mcp-servers/route-preview",
            json={
                "pairs": [
                    base_pair,
                    {"type_id": "claude-code", "mcp_server_id": bad},
                ]
            },
            headers=headers,
        )
        assert response.status_code == 404, (bad, response.text)
        assert "items" not in response.text


async def test_preview_has_no_side_effects_and_distinguishes_unavailable_internal(
    auth_client, monkeypatch
):
    user = await register_user(auth_client, "preview-sideeffects")
    owner = user["user"]["id"]
    await _add_server(
        owner_id=owner, svc_id="off", slug="off", transport="http", url=SSE_URL, enabled=False
    )
    await _add_server(
        owner_id=owner,
        svc_id="srv-sse",
        slug="srv-sse",
        transport="sse",
        name="检索",
    )
    headers = auth_headers(user["access_token"])
    import app.runtime.mcp as mcp_service
    import app.runtime.task_card_mcp as task_card_mcp

    def forbidden(*_args, **_kwargs):
        raise AssertionError("预览不能解密或创建任务卡上下文")

    monkeypatch.setattr(mcp_service, "decrypt", forbidden)
    monkeypatch.setattr(task_card_mcp, "begin", forbidden)
    async with SessionLocal() as session:
        before = (
            await session.execute(
                __import__("sqlmodel").select(McpServer).where(McpServer.id.in_(["off", "srv-sse"]))
            )
        ).scalars().all()
        before_state = [(row.id, row.deleted_at, row.enabled, row.available) for row in before]
    response = await auth_client.post(
        "/api/mcp-servers/route-preview",
        json={
            "pairs": [
                {"type_id": "claude-code", "mcp_server_id": "off"},
                {"type_id": "deepseek-harness", "mcp_server_id": "srv-sse"},
                {"type_id": "claude-code", "mcp_server_id": "srv-sse"},
            ]
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    # 不可用优先于传输；原生能力结果仍独立保留。
    assert items[0]["reason_code"] == "unavailable"
    assert items[0]["route"] == "blocked"
    assert items[0]["native_status"] == "supported"
    assert items[0]["can_add"] is False
    # 不可用项仍保留独立的原生能力结果（DSH 对 SSE 的 unsupported）。
    assert items[1]["reason_code"] == "transport_unsupported"
    assert items[1]["native_status"] == "unsupported"
    assert items[2]["native_status"] == "supported"
    async with SessionLocal() as session:
        after = (
            await session.execute(
                __import__("sqlmodel").select(McpServer).where(McpServer.id.in_(["off", "srv-sse"]))
            )
        ).scalars().all()
        assert [
            (row.id, row.deleted_at, row.enabled, row.available) for row in after
        ] == before_state
    assert task_card_mcp._contexts == {}


async def test_preview_internal_only_builtin(auth_client):
    user = await register_user(auth_client, "preview-internal")
    owner = user["user"]["id"]
    headers = auth_headers(user["access_token"])
    items = (
        await auth_client.get("/api/mcp-servers", headers=headers)
    ).json()["items"]
    task_card = next(item for item in items if item["builtin_key"] == "task-card")
    response = await auth_client.post(
        "/api/mcp-servers/route-preview",
        json={"pairs": [{"type_id": "claude-code", "mcp_server_id": task_card["id"]}]},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    item = response.json()["items"][0]
    assert item["reason_code"] == "internal_only"
    assert item["can_add"] is False


async def test_agent_brief_route_preview_and_old_put_storage_compat(auth_client):
    user = await register_user(auth_client, "preview-brief")
    token = user["access_token"]
    owner = user["user"]["id"]
    await _add_server(owner_id=owner, svc_id="svc-b", slug="svc-b", transport="sse")
    agent = await create_agent(auth_client, token, "DSH 预览", type_id="deepseek-harness")
    headers = auth_headers(token)
    # 旧 PUT 形态仍可保存「当前内核无法直连」的共享项（存储兼容）。
    saved = await auth_client.put(
        f"/api/agents/{agent['id']}/mcp-servers",
        json={"mcp_ids": ["svc-b"]},
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    brief = saved.json()["mcp_servers"][0]
    assert brief["route_preview"]["route"] == "blocked"
    assert brief["route_preview"]["reason_code"] == "transport_unsupported"
    assert brief["route_preview"]["can_add"] is False
    # 新形态同样可保存（两种请求形态一视同仁）。
    saved2 = await auth_client.put(
        f"/api/agents/{agent['id']}/mcp-servers",
        json={"bindings": [{"mcp_server_id": "svc-b", "identity_id": None}]},
        headers=headers,
    )
    assert saved2.status_code == 200, saved2.text
    # 换到支持旧 SSE 的内核：通用项保留并重新计算为可直连。
    switched = await auth_client.patch(
        f"/api/agents/{agent['id']}",
        json={"type_id": "claude-code"},
        headers=headers,
    )
    assert switched.status_code == 200, switched.text
    brief = switched.json()["mcp_servers"][0]
    assert brief["route_preview"]["route"] == "direct"
    assert brief["route_preview"]["reason_code"] == "native_supported"
    assert brief["route_preview"]["can_add"] is True
