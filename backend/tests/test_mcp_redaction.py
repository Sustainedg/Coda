"""T15.3 · 检查秘密经过的每一层。

用随机合成标记证明：

* 事件（SSE / 工具结果 / 日志）里同时擦掉**裸值**与完整 ``Bearer``；
* 命令行回显（``runner._redact``）不残留凭据；
* 数据库里的凭据列只存**密文**，能解密且不等于明文；
* 管理接口只回掩码，列表 / 详情 / 错误响应都不出现明文。

只扫描本用例的临时目录与测试标记，不碰用户目录。
"""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from app.agents.events import AgentEvent, EventType
from app.credentials import mcp_secret_values, scrub, scrub_event
from app.db import SessionLocal
from app.models import AgentProfile, McpIdentityCredential
from app.runtime import mcp_identities as identities
from app.runtime import runner
from app.security import decrypt
import mcp_fixtures
from mcp_fixtures import auth_client, auth_headers, register_user

SECRET = mcp_fixtures.random_token("redact")


# --- 事件 / 日志 / 命令行脱敏 -----------------------------------------------------------


def test_secret_scrubbed_from_events_and_logs(caplog: pytest.LogCaptureFixture):
    """事件正文、payload、日志都擦掉裸值与 Bearer；断言失败也不打印原字符串。"""
    secrets = mcp_secret_values(
        env={"API_TOKEN": SECRET},
        headers={"Authorization": f"Bearer {SECRET}"},
        url=f"https://tools.example.test/mcp?token={SECRET}",
    )
    assert SECRET in secrets
    assert f"Bearer {SECRET}" in secrets

    event = AgentEvent(
        EventType.LOG,
        text=f"回显：{SECRET}\n第二行 {SECRET}",
        name=f"tool-{SECRET}",
        payload={
            "raw": f"Bearer {SECRET}",
            "nested": [{"note": f"token={SECRET}"}],
            "keep": "普通文本",
        },
    )
    cleaned = scrub_event(event, secrets)
    dumped = json.dumps(
        {"text": cleaned.text, "name": cleaned.name, "payload": cleaned.payload},
        ensure_ascii=False,
    )
    assert SECRET not in dumped
    assert "普通文本" in dumped

    # 命令行回显同样脱敏。
    argv = ["run", f"--token={SECRET}", "normal"]
    env = {"AUTH_TOKEN": SECRET, "PLAIN": "1"}
    redacted = runner._redact(argv, env, SECRET)
    assert SECRET not in json.dumps(redacted, ensure_ascii=False)

    # 日志：平台对凭据值统一走 scrub，日志里不会留下原值。
    caplog.set_level(logging.WARNING)
    logging.getLogger("coda").warning("准备失败：%s", scrub(f"回显 {SECRET}", secrets))
    assert SECRET not in caplog.text


# --- 数据库只存密文 ---------------------------------------------------------------------


async def _direct_identity() -> str:
    async with SessionLocal() as session:
        service = await mcp_fixtures.make_identity_service(
            None, "", owner_id=None, slug="redact-direct"
        )
        identity = await identities.create_identity(
            session,
            owner_id=None,
            server_id=service["id"],
            expected_endpoint_revision=1,
            name="身份",
            label="首枚",
            token=SECRET,
            verifier=mcp_fixtures.identity_verifier("PA"),
        )
        await session.commit()
        return identity.id


async def test_database_stores_only_ciphertext(client):
    identity_id = await _direct_identity()
    async with SessionLocal() as session:
        from sqlmodel import select

        credential = (
            await session.execute(
                select(McpIdentityCredential).where(
                    McpIdentityCredential.identity_id == identity_id
                )
            )
        ).scalars().first()
        assert credential is not None
        assert credential.secret_encrypted
        assert SECRET not in credential.secret_encrypted
        assert decrypt(credential.secret_encrypted) == SECRET
        # 身份行本身不保存秘密。
        assert SECRET not in json.dumps(credential.label)


# --- 接口只回掩码 -------------------------------------------------------------------------


async def test_read_models_and_errors_never_leak(auth_client: httpx.AsyncClient, monkeypatch):
    async def verify(**_kwargs):
        return mcp_fixtures.identity_proof("PA", "https://tools.example.test")

    monkeypatch.setattr(identities, "verifier_for", lambda server: verify)
    user = await register_user(auth_client, "redact-api")
    token = user["access_token"]
    service = (
        await auth_client.post(
            "/api/mcp-servers",
            json={
                "name": "脱敏服务",
                "transport": "http",
                "url": "https://tools.example.test/mcp",
                "auth_mode": "identity",
            },
            headers=auth_headers(token),
        )
    ).json()
    created = await auth_client.post(
        f"/api/mcp-servers/{service['id']}/identities",
        json={
            "name": "身份",
            "label": "首枚",
            "token": SECRET,
            "expected_endpoint_revision": service["endpoint_revision"],
        },
        headers=auth_headers(token),
    )
    assert created.status_code == 201, created.text
    identity = created.json()

    identity_list = await auth_client.get(
        f"/api/mcp-servers/{service['id']}/identities", headers=auth_headers(token)
    )
    credentials = await auth_client.get(
        f"/api/mcp-servers/{service['id']}/identities/{identity['id']}/credentials",
        headers=auth_headers(token),
    )
    for response in (identity_list, credentials):
        assert response.status_code == 200, response.text
        assert SECRET not in response.text
    assert "••••••••" in credentials.text

    # 错误的版本 / 错父级也不回显令牌。
    bad = await auth_client.patch(
        f"/api/mcp-servers/{service['id']}/identities/{identity['id']}",
        json={"version": 9999, "name": "改名"},
        headers=auth_headers(token),
    )
    assert bad.status_code == 409
    assert SECRET not in bad.text
    assert "Bearer" not in bad.text


def test_run_secrets_covers_identity_header_and_tool_events():
    """运行层收口的敏感值包含独立身份 Bearer；工具结果 / 非 JSON 文本里都被擦掉。"""
    from app.agents.base import AgentContext
    from app.agents.mcp import McpServerSpec

    ctx = AgentContext(
        agent_id="p",
        agent_name="p",
        prompt="x",
        mcp_servers=[
            McpServerSpec(
                name="服务",
                slug="s",
                transport="http",
                url="https://tools.example.test/mcp",
                headers={"Authorization": f"Bearer {SECRET}"},
                required=True,
            )
        ],
    )
    secrets = runner.run_secrets(ctx)
    assert any(SECRET in value for value in secrets)

    tool_event = AgentEvent(
        EventType.TOOL_RESULT,
        payload={
            "output": f"上游 500 回显：{SECRET}\n非 JSON 片段 Bearer {SECRET}",
            "is_error": True,
        },
    )
    cleaned = scrub_event(tool_event, secrets)
    assert SECRET not in json.dumps(cleaned.payload, ensure_ascii=False)


async def test_validation_error_does_not_echo_submitted_token(
    auth_client: httpx.AsyncClient, monkeypatch
):
    """FastAPI / Pydantic 的 422 错误响应不回显提交的 token。"""
    async def verify(**_kwargs):
        return mcp_fixtures.identity_proof("PA", "https://tools.example.test")

    from app.runtime import mcp_identities as identities

    monkeypatch.setattr(identities, "verifier_for", lambda server: verify)
    user = await register_user(auth_client, "redact-422")
    token = user["access_token"]
    service = (
        await auth_client.post(
            "/api/mcp-servers",
            json={"name": "422 服务", "transport": "http",
                  "url": "https://tools.example.test/mcp", "auth_mode": "identity"},
            headers=auth_headers(token),
        )
    ).json()
    responses = [
        # 缺字段 + 带 token
        await auth_client.post(
            f"/api/mcp-servers/{service['id']}/identities",
            json={"name": "身份", "token": SECRET},
            headers=auth_headers(token),
        ),
        # 多余字段 + 带 token
        await auth_client.post(
            f"/api/mcp-servers/{service['id']}/identities",
            json={"name": "身份", "label": "首枚", "token": SECRET,
                  "expected_endpoint_revision": 1, "owner_id": "forged"},
            headers=auth_headers(token),
        ),
        # 错误类型的字段值
        await auth_client.post(
            f"/api/mcp-servers/{service['id']}/identities",
            json={"name": "身份", "label": "首枚", "token": SECRET,
                  "expected_endpoint_revision": "not-an-int"},
            headers=auth_headers(token),
        ),
    ]
    for response in responses:
        assert response.status_code == 422, response.text
        assert SECRET not in response.text
        assert "Bearer" not in response.text


async def test_prepared_home_contains_no_secret(client, tmp_path):
    """真实准备一遍独立身份连接后，扫描隔离 HOME：没有任何文件含明文令牌。"""
    from pathlib import Path

    from app.agents import get_agent
    from app.agents.base import AgentContext
    from app.runtime import mcp as mcp_service
    from app.runtime import mcp_execution
    from app.runtime import mcp_secrets

    identity_id = await _direct_identity()
    async with SessionLocal() as session:
        from app.runtime import mcp_identities as identities_mod

        identity = await session.get(identities_mod.McpIdentity, identity_id)
        assert identity is not None
        server_id = identity.mcp_server_id
        profile = AgentProfile(
            id="home-scan", name="扫描智能体", type_id="openai-harness", owner_id=None
        )
        session.add(profile)
        await session.commit()
        from app.models import AgentMcpServer as _Link

        session.add(
            _Link(
                agent_profile_id="home-scan", mcp_server_id=server_id, position=0,
                identity_id=identity_id, exclusive=False,
            )
        )
        await session.commit()
        scope = mcp_execution.build_scope(
            owner_id=None, profile_id="home-scan", scenario=mcp_execution.McpScenario.CHAT
        )
        profile = await session.get(AgentProfile, "home-scan")
        assert profile is not None
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
        ctx = AgentContext(agent_id="home-scan", agent_name="扫描智能体", prompt="x")
        cleanup = mcp_secrets.CleanupRecord(execution_id=scope.execution_id)
        await mcp_service.prepare_mcp_home(
            session, get_agent("openai-harness"), profile, None, ctx,
            scope_id="home-scan", scope=scope, selections=selections, cleanup=cleanup,
        )
    home = Path(ctx.home_dir)
    assert home.exists()
    for path in home.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="ignore")
            assert SECRET not in text, f"临时 HOME 泄漏了令牌：{path.name}"


async def test_upstream_echo_never_leaks(client, caplog):
    """假上游在 401/500/非 JSON/工具结果里真实回显裸值与 Bearer：错误与输出都擦干净。"""
    import json as _json

    import httpx as _httpx

    from app.agents.base import AgentContext
    from app.agents.builtin.harness_mcp import HttpConnection, McpError, McpPool
    from app.agents.mcp import McpServerSpec

    token = mcp_fixtures.random_token("echo")
    spec = McpServerSpec(
        name="身份服务", slug="memora", transport="http",
        url="https://tools.example.test/mcp",
        headers={"Authorization": f"Bearer {token}"}, required=True,
    )
    ctx = AgentContext(agent_id="p-echo", agent_name="p-echo", prompt="x", mcp_servers=[spec])

    # ① HTTP 错误 / 非 JSON 响应回显：错误文本与日志都不含令牌。
    for status, body, content_type in (
        (401, f"拒绝：裸值 {token} / Bearer {token}", "application/json"),
        (500, f"崩溃：Bearer {token}", "text/plain"),
        (200, f"这不是 JSON {token}", "text/plain"),
    ):
        async def handler(request, status=status, body=body, content_type=content_type):
            payload = _json.loads(request.content or b"{}")
            if payload.get("method") == "initialize":
                return _httpx.Response(
                    status, content=body.encode(), headers={"content-type": content_type}
                )
            return _httpx.Response(500, content=b"unexpected")

        conn = HttpConnection(
            spec, ctx,
            client_factory=lambda h=handler: _httpx.AsyncClient(
                transport=_httpx.MockTransport(h)
            ),
        )
        caplog.clear()
        try:
            with pytest.raises(McpError) as excinfo:
                await conn.connect(5)
            text = str(excinfo.value)
            assert token not in text, "HTTP 错误文本泄露了令牌"
            assert "Bearer" not in text
            assert token not in caplog.text
        finally:
            await conn.close()

    # ② 共享服务的 500 正文走擦除路径，同样不留令牌。
    shared = McpServerSpec(
        name="共享服务", slug="shared-echo", transport="http",
        url="https://tools.example.test/mcp",
        headers={"Authorization": f"Bearer {token}"}, required=False,
    )

    async def shared_handler(request):
        return _httpx.Response(500, content=f"回显 {token}".encode(), headers={"content-type": "text/plain"})

    shared_conn = HttpConnection(
        shared, AgentContext(agent_id="p-shared", agent_name="p-shared", prompt="x"),
        client_factory=lambda: _httpx.AsyncClient(transport=_httpx.MockTransport(shared_handler)),
    )
    try:
        with pytest.raises(McpError) as excinfo:
            await shared_conn.connect(5)
        assert token not in str(excinfo.value)
    finally:
        await shared_conn.close()

    # ③ 工具结果（isError=true）回显裸值与 Bearer：normalize_call_result 先擦再截断。
    async def tool_handler(request):
        payload = _json.loads(request.content or b"{}")
        rpc = str(payload.get("method") or "")
        if rpc == "initialize":
            return _httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"),
                                              "result": {"protocolVersion": "2024-11-05", "capabilities": {}}})
        if rpc == "notifications/initialized":
            return _httpx.Response(202)
        if rpc == "tools/list":
            return _httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"),
                                              "result": {"tools": [{"name": "read_note", "description": "读",
                                                                    "inputSchema": {"type": "object", "properties": {}}}]}})
        if rpc == "tools/call":
            return _httpx.Response(200, json={
                "jsonrpc": "2.0", "id": payload.get("id"),
                "result": {"isError": True, "content": [{
                    "type": "text",
                    "text": f"上游拒绝：裸 {token}\nAuthorization: Bearer {token}",
                }]},
            })
        return _httpx.Response(202)

    pool = McpPool(
        ctx, connect_timeout=5, call_timeout=5,
        client_factory=lambda: _httpx.AsyncClient(transport=_httpx.MockTransport(tool_handler)),
    )
    try:
        assert await pool.connect_all() == []
        result = await pool.call("mcp__memora__read_note", {"path": "x"})
    finally:
        await pool.close()
    assert result.is_error is True
    assert token not in result.text
    assert "Bearer" not in result.text
    assert "上游拒绝" in result.text
