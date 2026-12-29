"""对外 MCP 的独立令牌鉴权、作用域 / 白名单、归属隔离与局域网闸门。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app.db import SessionLocal
from app.main import app
from app.mcp_server.tables import McpAccessToken
from app.models import AgentProfile, User
from app.settings import get_settings
from helpers import cli_options
from mcp_helpers import (
    DEFAULT_PASSWORD,
    auth_header,
    call_tool,
    create_token,
    initialize,
    register,
    rpc,
)


async def _make_owned_agent(
    client: httpx.AsyncClient,
    token: str,
    *,
    name: str = "外部智能体",
) -> dict:
    headers = auth_header(token)
    response = await client.post(
        "/api/gateways",
        json={
            "name": f"{name} 网关",
            "base_url": "https://gw.example/v1",
            "protocol": "openai",
            "auth_style": "bearer",
            "api_key": "sk-test",
            "selected_models": ["fake-model"],
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    gateway = response.json()
    response = await client.post(
        "/api/agents",
        json={
            "name": name,
            "type_id": "custom-cli",
            "gateway_id": gateway["id"],
            "model": "fake-model",
            "options": cli_options("sess-42"),
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_issue_token_returns_plaintext_once_and_stores_hash_only(
    mcp_auth_client: httpx.AsyncClient,
):
    alice = await register(mcp_auth_client, "alice")
    headers = auth_header(alice["access_token"])
    agent = await _make_owned_agent(mcp_auth_client, alice["access_token"])
    created = await create_token(
        mcp_auth_client,
        headers=headers,
        name="本地 Cursor",
        scopes=["agents"],
        allowed_agent_ids=[agent["id"]],
        max_concurrent_runs=2,
    )
    token = created["token"]
    assert token.startswith("cmcp_")
    assert len(token) == 69
    assert created["key_mask"].startswith("cmcp_")
    assert "…" in created["key_mask"]
    assert "key_hash" not in created
    assert created["client_config"]["claude_code"].startswith("claude mcp add")
    assert token in created["client_config"]["claude_code"]
    assert token in created["client_config"]["stdio_proxy"]
    proxy_path = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "mcp"
        / "coda_mcp_proxy.py"
    )
    # 解析 JSON 后比较路径值：Windows 路径在 JSON 里反斜杠会被转义，直接子串匹配会误报
    proxy_config = json.loads(created["client_config"]["stdio_proxy"])
    assert proxy_config["mcpServers"]["coda"]["args"][0] == str(proxy_path)
    assert created["endpoint_url"].endswith("/api/mcp")

    async with SessionLocal() as session:
        row = await session.get(McpAccessToken, created["id"])
        assert row is not None
        assert row.key_hash != token
        assert len(row.key_hash) == 64
        assert row.key_mask == created["key_mask"]

    listed = await mcp_auth_client.get("/api/mcp-tokens", headers=headers)
    data = listed.json()
    assert len(data["tokens"]) == 1
    assert "token" not in data["tokens"][0]
    assert "key_hash" not in data["tokens"][0]
    assert {item["id"] for item in data["available_scopes"]} >= {
        "agents",
        "conversations_ro",
        "files_ro",
        "trace_ro",
        "collab",
    }

    # 明文令牌可以直接调用协议端点
    ping = await rpc(mcp_auth_client, "ping", token=token, request_id=1)
    assert ping.status_code == 200 and ping.json()["result"] == {}


async def test_token_validation_rejects_unknown_scope_and_foreign_whitelist(
    mcp_auth_client: httpx.AsyncClient,
):
    await register(mcp_auth_client, "root")  # 管理员，不参与归属断言
    alice = await register(mcp_auth_client, "alice")
    bob = await register(mcp_auth_client, "bob")
    alice_agent = await _make_owned_agent(mcp_auth_client, alice["access_token"])
    bob_agent = await _make_owned_agent(
        mcp_auth_client, bob["access_token"], name="Bob 的智能体"
    )

    bad_scope = await mcp_auth_client.post(
        "/api/mcp-tokens",
        json={"name": "坏作用域", "scopes": ["root"]},
        headers=auth_header(alice["access_token"]),
    )
    assert bad_scope.status_code == 422
    assert "未知的作用域" in bad_scope.json()["detail"]

    foreign = await mcp_auth_client.post(
        "/api/mcp-tokens",
        json={
            "name": "越权白名单",
            "scopes": ["agents"],
            "allowed_agent_ids": [bob_agent["id"]],
        },
        headers=auth_header(alice["access_token"]),
    )
    assert foreign.status_code == 422
    assert "不属于令牌归属用户" in foreign.json()["detail"]

    # 非管理员列表只看自己的
    await create_token(
        mcp_auth_client,
        headers=auth_header(bob["access_token"]),
        allowed_agent_ids=[bob_agent["id"]],
    )
    listed = await mcp_auth_client.get(
        "/api/mcp-tokens", headers=auth_header(alice["access_token"])
    )
    assert listed.json()["tokens"] == []


async def test_bearer_required_and_non_cmcp_tokens_rejected(
    mcp_auth_client: httpx.AsyncClient,
):
    alice = await register(mcp_auth_client, "alice")
    jwt = alice["access_token"]
    missing = await rpc(mcp_auth_client, "ping")
    assert missing.status_code == 401
    assert "cmcp_" in missing.json()["detail"]
    for token in (jwt, "pat_" + "x" * 60, "dev_" + "x" * 60):
        response = await rpc(mcp_auth_client, "ping", token=token)
        assert response.status_code == 401
        assert token not in response.text


async def test_desktop_local_loopback_does_not_bypass_mcp_auth(
    mcp_auth_client: httpx.AsyncClient, monkeypatch
):
    await register(mcp_auth_client, "alice")
    monkeypatch.setattr(get_settings(), "desktop_local", True)
    monkeypatch.setattr(get_settings(), "desktop_session_token", "desktop-token")
    response = await rpc(mcp_auth_client, "ping")
    assert response.status_code == 401
    assert "cmcp_" in response.json()["detail"]


async def test_revoke_disable_expire_and_owner_disabled(
    mcp_auth_client: httpx.AsyncClient,
):
    alice = await register(mcp_auth_client, "alice")
    headers = auth_header(alice["access_token"])

    created = await create_token(mcp_auth_client, headers=headers)
    token = created["token"]
    revoked = await mcp_auth_client.post(
        f"/api/mcp-tokens/{created['id']}/revoke", headers=headers
    )
    assert revoked.status_code == 200
    assert revoked.json()["revoked_at"]
    assert (await rpc(mcp_auth_client, "ping", token=token)).status_code == 401

    second = await create_token(mcp_auth_client, headers=headers)
    patched = await mcp_auth_client.patch(
        f"/api/mcp-tokens/{second['id']}",
        json={"enabled": False},
        headers=headers,
    )
    assert patched.status_code == 200 and patched.json()["enabled"] is False
    assert (await rpc(mcp_auth_client, "ping", token=second["token"])).status_code == 401

    third = await create_token(mcp_auth_client, headers=headers)
    async with SessionLocal() as session:
        row = await session.get(McpAccessToken, third["id"])
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.add(row)
        await session.commit()
    expired = await rpc(mcp_auth_client, "ping", token=third["token"])
    assert expired.status_code == 401
    assert "过期" in expired.json()["detail"]

    fourth = await create_token(mcp_auth_client, headers=headers)
    async with SessionLocal() as session:
        user = await session.get(User, alice["user"]["id"])
        user.is_active = False
        session.add(user)
        await session.commit()
    disabled = await rpc(mcp_auth_client, "ping", token=fourth["token"])
    assert disabled.status_code == 401


async def test_change_and_reset_password_revoke_all_mcp_tokens(
    mcp_auth_client: httpx.AsyncClient,
):
    root = await register(mcp_auth_client, "root")
    alice = await register(mcp_auth_client, "alice")
    headers = auth_header(alice["access_token"])
    token1 = (await create_token(mcp_auth_client, headers=headers))["token"]

    changed = await mcp_auth_client.put(
        "/api/auth/me/password",
        json={
            "old_password": DEFAULT_PASSWORD,
            "new_password": "coda-test-pass-654321",
        },
        headers=headers,
    )
    assert changed.status_code == 200, changed.text
    assert (await rpc(mcp_auth_client, "ping", token=token1)).status_code == 401

    token2 = (
        await create_token(
            mcp_auth_client, headers=auth_header(root["access_token"])
        )
    )["token"]
    # 管理员重置自己口令：全部 MCP 令牌吊销
    reset = await mcp_auth_client.post(
        f"/api/auth/users/{root['user']['id']}/reset-password",
        json={
            "old_password": "ignored",
            "new_password": "coda-test-pass-999999",
        },
        headers=auth_header(root["access_token"]),
    )
    assert reset.status_code == 200, reset.text
    assert (await rpc(mcp_auth_client, "ping", token=token2)).status_code == 401


async def test_cross_user_isolation_and_admin_strict_conversation_ownership(
    mcp_auth_client: httpx.AsyncClient,
):
    root = await register(mcp_auth_client, "root")
    alice = await register(mcp_auth_client, "alice")
    bob = await register(mcp_auth_client, "bob")
    alice_headers = auth_header(alice["access_token"])
    bob_headers = auth_header(bob["access_token"])
    root_headers = auth_header(root["access_token"])
    alice_agent = await _make_owned_agent(mcp_auth_client, alice["access_token"])

    alice_token = (
        await create_token(mcp_auth_client, headers=alice_headers)
    )["token"]
    bob_token = (
        await create_token(
            mcp_auth_client,
            headers=bob_headers,
            scopes=["agents", "conversations_ro"],
        )
    )["token"]
    root_token = (
        await create_token(
            mcp_auth_client,
            headers=root_headers,
            scopes=["agents", "conversations_ro"],
        )
    )["token"]

    # bob 看不到 alice 的智能体，也不能通过 id 越权调用
    is_error, payload, _ = await call_tool(
        mcp_auth_client, "coda_list_agents", token=bob_token
    )
    assert is_error is False and payload["total"] == 0
    is_error, payload, _ = await call_tool(
        mcp_auth_client,
        "coda_chat",
        {"agent": alice_agent["id"], "prompt": "hi", "wait_seconds": 0},
        token=bob_token,
    )
    assert is_error is True and "找不到可用的智能体" in str(payload)

    # alice 建一条对话（不运行）
    conversation = await mcp_auth_client.post(
        "/api/conversations",
        json={"agent_profile_id": alice_agent["id"]},
        headers=alice_headers,
    )
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]

    # 管理员令牌也不能读别人的对话（严格归属）
    is_error, payload, _ = await call_tool(
        mcp_auth_client,
        "coda_get_conversation",
        {"conversation_id": conversation_id},
        token=root_token,
    )
    assert is_error is True
    assert "对话不存在或无权访问" in str(payload)

    # bob 读 alice 的对话同样拒绝
    is_error, _, _ = await call_tool(
        mcp_auth_client,
        "coda_get_conversation",
        {"conversation_id": conversation_id},
        token=bob_token,
    )
    assert is_error is True


async def test_agent_whitelist_blocks_list_and_existing_conversation(
    mcp_auth_client: httpx.AsyncClient,
):
    alice = await register(mcp_auth_client, "alice")
    headers = auth_header(alice["access_token"])
    agent_a = await _make_owned_agent(mcp_auth_client, alice["access_token"], name="甲")
    agent_b = await _make_owned_agent(mcp_auth_client, alice["access_token"], name="乙")
    conversation_b = await mcp_auth_client.post(
        "/api/conversations",
        json={"agent_profile_id": agent_b["id"]},
        headers=headers,
    )
    assert conversation_b.status_code == 201
    cid_b = conversation_b.json()["id"]
    token = (
        await create_token(
            mcp_auth_client,
            headers=headers,
            allowed_agent_ids=[agent_a["id"]],
        )
    )["token"]
    is_error, payload, _ = await call_tool(
        mcp_auth_client, "coda_list_agents", token=token
    )
    assert is_error is False
    assert [item["id"] for item in payload["items"]] == [agent_a["id"]]
    is_error, payload, _ = await call_tool(
        mcp_auth_client,
        "coda_chat",
        {"agent": agent_b["id"], "prompt": "hi", "wait_seconds": 0},
        token=token,
    )
    assert is_error is True
    is_error, payload, _ = await call_tool(
        mcp_auth_client,
        "coda_chat",
        {"conversation_id": cid_b, "prompt": "hi", "wait_seconds": 0},
        token=token,
    )
    assert is_error is True
    assert "白名单" in str(payload)


async def test_lan_guard_allows_mcp_by_default_and_blocks_management_always(
    mcp_auth_client: httpx.AsyncClient, monkeypatch
):
    alice = await register(mcp_auth_client, "alice")
    token = (
        await create_token(
            mcp_auth_client, headers=auth_header(alice["access_token"])
        )
    )["token"]
    settings = get_settings()
    monkeypatch.setattr(settings, "desktop_lan", True)
    # 默认值即为放行（不显式修改 desktop_lan_mcp_enabled）
    assert settings.desktop_lan_mcp_enabled is True
    lan_transport = httpx.ASGITransport(app=app, client=("192.168.1.50", 5555))
    async with httpx.AsyncClient(transport=lan_transport, base_url="http://test") as lan:
        # 无令牌 → 过了闸门，进入 MCP 鉴权（401 而不是 403）
        no_token = await rpc(lan, "ping")
        assert no_token.status_code == 401
        allowed = await rpc(lan, "ping", token=token)
        assert allowed.status_code == 200
        # 带尾斜杠同样不被闸门 403 拦截（是否重定向或落到路由层错误不是本用例关注点）
        trailing = await lan.post(
            "/api/mcp/",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        assert trailing.status_code != 403, trailing.text
        # 管理接口绝不随局域网放行
        tokens_blocked = await lan.get("/api/mcp-tokens")
        assert tokens_blocked.status_code == 403
        me_blocked = await lan.get("/api/auth/me")
        assert me_blocked.status_code == 403
        assert "局域网" in me_blocked.json()["detail"]
        health = await lan.get("/api/health")
        assert health.status_code == 200

        # 显式关闭逃生阀：即便开启局域网访问，/api/mcp 仍返回 403
        monkeypatch.setattr(settings, "desktop_lan_mcp_enabled", False)
        blocked = await rpc(lan, "ping", token=token)
        assert blocked.status_code == 403

        # 总开关关闭：/api/mcp 返回 404
        monkeypatch.setattr(settings, "desktop_lan_mcp_enabled", True)
        monkeypatch.setattr(settings, "mcp_server_enabled", False)
        disabled = await rpc(lan, "ping", token=token)
        assert disabled.status_code == 404


async def test_list_mcp_tokens_reports_lan_accessibility_flags(
    mcp_auth_client: httpx.AsyncClient, monkeypatch
):
    alice = await register(mcp_auth_client, "alice")
    headers = auth_header(alice["access_token"])
    settings = get_settings()
    monkeypatch.setattr(settings, "mcp_server_enabled", True)

    # 1. 非桌面模式（Docker / 网页 / 直接运行）：天然对外可访问
    monkeypatch.setattr(settings, "desktop_local", False)
    monkeypatch.setattr(settings, "desktop_lan", False)
    monkeypatch.setattr(settings, "desktop_lan_mcp_enabled", True)
    data = (await mcp_auth_client.get("/api/mcp-tokens", headers=headers)).json()
    assert data["desktop_local"] is False
    assert data["lan_mcp_accessible"] is True

    # 2. 桌面模式未开启局域网访问：不可达
    monkeypatch.setattr(settings, "desktop_local", True)
    monkeypatch.setattr(settings, "desktop_lan", False)
    data = (await mcp_auth_client.get("/api/mcp-tokens", headers=headers)).json()
    assert data["desktop_local"] is True
    assert data["desktop_lan_enabled"] is False
    assert data["lan_mcp_accessible"] is False

    # 3. 桌面模式开启局域网访问且默认放行 /api/mcp：可达
    monkeypatch.setattr(settings, "desktop_lan", True)
    monkeypatch.setattr(settings, "desktop_lan_mcp_enabled", True)
    data = (await mcp_auth_client.get("/api/mcp-tokens", headers=headers)).json()
    assert data["desktop_lan_enabled"] is True
    assert data["desktop_lan_mcp_enabled"] is True
    assert data["lan_mcp_accessible"] is True

    # 4. 桌面模式开启局域网访问但显式禁用 LAN MCP：不可达
    monkeypatch.setattr(settings, "desktop_lan_mcp_enabled", False)
    data = (await mcp_auth_client.get("/api/mcp-tokens", headers=headers)).json()
    assert data["desktop_lan_mcp_enabled"] is False
    assert data["lan_mcp_accessible"] is False


async def test_device_token_cannot_manage_mcp_tokens(
    mcp_auth_client: httpx.AsyncClient,
):
    await register(mcp_auth_client, "alice")
    response = await mcp_auth_client.post(
        "/api/mcp-tokens",
        json={"name": "设备令牌越权", "scopes": ["agents"]},
        headers={"Authorization": "Bearer dev_fake-device-token"},
    )
    assert response.status_code == 403


async def test_delete_token_removes_record(
    mcp_auth_client: httpx.AsyncClient,
):
    alice = await register(mcp_auth_client, "alice")
    headers = auth_header(alice["access_token"])
    created = await create_token(mcp_auth_client, headers=headers)
    deleted = await mcp_auth_client.delete(
        f"/api/mcp-tokens/{created['id']}", headers=headers
    )
    assert deleted.status_code == 200
    assert deleted.json()["ok"] is True
    assert (await rpc(mcp_auth_client, "ping", token=created["token"])).status_code == 401


async def test_admin_can_edit_other_token_whitelist_by_target_owner(
    mcp_auth_client: httpx.AsyncClient,
):
    root = await register(mcp_auth_client, "root")
    alice = await register(mcp_auth_client, "alice")
    root_headers = auth_header(root["access_token"])
    alice_headers = auth_header(alice["access_token"])
    root_agent = await _make_owned_agent(
        mcp_auth_client, root["access_token"], name="管理员智能体"
    )
    alice_agent = await _make_owned_agent(
        mcp_auth_client, alice["access_token"], name="Alice 智能体"
    )
    alice_team = await mcp_auth_client.post(
        "/api/collab/teams", json={"name": "Alice 协作组"}, headers=alice_headers
    )
    assert alice_team.status_code == 201, alice_team.text
    alice_team_id = alice_team.json()["id"]

    created = await create_token(
        mcp_auth_client,
        headers=alice_headers,
        allowed_agent_ids=[alice_agent["id"]],
        allowed_team_ids=[alice_team_id],
    )
    # 管理员编辑他人令牌：白名单按令牌主人（alice）校验，alice 的资产应通过
    patched = await mcp_auth_client.patch(
        f"/api/mcp-tokens/{created['id']}",
        json={
            "allowed_agent_ids": [alice_agent["id"]],
            "allowed_team_ids": [alice_team_id],
            "name": "管理员代改",
        },
        headers=root_headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["allowed_agent_ids"] == [alice_agent["id"]]
    assert patched.json()["allowed_team_ids"] == [alice_team_id]

    # 管理员不能把自己的智能体塞进他人令牌白名单
    wrong_owner = await mcp_auth_client.patch(
        f"/api/mcp-tokens/{created['id']}",
        json={"allowed_agent_ids": [root_agent["id"]]},
        headers=root_headers,
    )
    assert wrong_owner.status_code == 422
    assert "不属于令牌归属用户" in wrong_owner.json()["detail"]

    revoked = await mcp_auth_client.post(
        f"/api/mcp-tokens/{created['id']}/revoke", headers=root_headers
    )
    assert revoked.status_code == 200
    # 已吊销令牌禁止再 PATCH（不能把 enabled 改回 true 形成矛盾状态）
    again = await mcp_auth_client.patch(
        f"/api/mcp-tokens/{created['id']}",
        json={"enabled": True},
        headers=root_headers,
    )
    assert again.status_code == 409
    assert "已吊销" in again.json()["detail"]


async def test_conversation_list_pushes_agent_whitelist_into_sql(
    mcp_auth_client: httpx.AsyncClient,
):
    alice = await register(mcp_auth_client, "alice")
    headers = auth_header(alice["access_token"])
    agent_a = await _make_owned_agent(mcp_auth_client, alice["access_token"], name="甲")
    agent_b = await _make_owned_agent(mcp_auth_client, alice["access_token"], name="乙")
    conv_a = await mcp_auth_client.post(
        "/api/conversations",
        json={"agent_profile_id": agent_a["id"], "title": "允许的旧对话"},
        headers=headers,
    )
    assert conv_a.status_code == 201, conv_a.text
    # 后建的对话都不在白名单内，且排在前面（旧实现先 limit 再过滤会返回空页）
    for index in range(3):
        response = await mcp_auth_client.post(
            "/api/conversations",
            json={"agent_profile_id": agent_b["id"], "title": f"不允许-{index}"},
            headers=headers,
        )
        assert response.status_code == 201, response.text

    token = (
        await create_token(
            mcp_auth_client,
            headers=headers,
            scopes=["conversations_ro"],
            allowed_agent_ids=[agent_a["id"]],
        )
    )["token"]
    is_error, page, _ = await call_tool(
        mcp_auth_client,
        "coda_list_conversations",
        {"limit": 1, "offset": 0},
        token=token,
    )
    assert is_error is False
    assert [item["id"] for item in page["items"]] == [conv_a.json()["id"]]
