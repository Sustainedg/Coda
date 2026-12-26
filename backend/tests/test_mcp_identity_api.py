"""T09 · 管理 API 与双向分配契约。

按《工程实施手册》T09 的表格逐条验证：

* **服务与读模型**：独立身份服务只由服务端生成认证形状与绑定策略；请求自定
  独占 / 核验器 / 内置标记 / 归属 / 版本一律拒绝；已保存的认证方式锁定；
  换址要带旧端点版本并明确确认；
* **身份 API**：新建 / 改名 / 停用 / 删除 / 补录 / 激活 / 退役 / 重验 / 解除占用，
  每一条都要核对「用户 → 服务 → 身份 → 凭据」整条父子关系；
* **智能体接口**：旧 ``mcp_ids`` 与新 ``bindings`` **恰有一项**，缺省不能当清空；
  ``expected_revision`` 做并发检测；
* **错误与安全**：任何响应都不含明文令牌、密文或可写权限字段；上游 401 不退出登录。

本文件不碰真实 Memora：核验器用**测试替身**注入运行层的本地入口。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
from sqlmodel import select

from app.db import SessionLocal
from app.models import AgentMcpServer, AgentProfile, McpIdentity, McpServer
from app.runtime import mcp, mcp_identities as identities
import mcp_fixtures
from mcp_fixtures import auth_headers, create_harness_agent, register_user

auth_client = mcp_fixtures.auth_client

#: 合成令牌：随机生成，只在这一轮用例里用。
TOKEN_A1 = mcp_fixtures.random_token("a1")
TOKEN_A2 = mcp_fixtures.random_token("a2")
#: 服务地址（假主机名，不指向任何真实服务）。
SERVICE_URL = "https://tools.example.test/mcp"
#: 核验器替身认定的主体与实例。
SUBJECT = "PA"
INSTANCE = "https://tools.example.test"


# --- 夹具 ---------------------------------------------------------------------


@dataclass(slots=True)
class World:
    """一次用例里的业务事实。"""

    client: httpx.AsyncClient
    token: str
    owner_id: str
    service: dict[str, Any]
    agent: dict[str, Any]


async def _make_service(
    client: httpx.AsyncClient, token: str, name: str = "独立测试工具", **extra: Any
) -> dict[str, Any]:
    """建一个独立身份服务（``auth_mode=identity``）。"""
    payload: dict[str, Any] = {
        "name": name,
        "transport": "http",
        "url": SERVICE_URL,
        "auth_mode": "identity",
    }
    payload.update(extra)
    response = await client.post(
        "/api/mcp-servers", json=payload, headers=auth_headers(token)
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _setup(client: httpx.AsyncClient, username: str) -> World:
    """一个用户 + 一个独立身份服务 + 一个智能体。"""
    user = await register_user(client, username)
    token = user["access_token"]
    owner_id = user["user"]["id"]
    service = await _make_service(client, token)
    agent = await create_harness_agent(client, token, "研究助手")
    return World(client, token, owner_id, service, agent)


async def _create_identity(world: World, *, name: str = "研究助手") -> dict[str, Any]:
    """在世界的服务下建一个身份（带首枚凭据）。"""
    response = await world.client.post(
        f"/api/mcp-servers/{world.service['id']}/identities",
        json={
            "name": name,
            "label": "首枚凭据",
            "token": TOKEN_A1,
            "expected_endpoint_revision": world.service["endpoint_revision"],
        },
        headers=auth_headers(world.token),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _fake_verifier(monkeypatch: pytest.MonkeyPatch, subject: str = SUBJECT):
    """把运行层的「取核验器」入口换成测试替身（生产里没有这个开关）。"""

    async def verify(**_kwargs):
        return mcp_fixtures.identity_proof(subject, INSTANCE)

    monkeypatch.setattr(identities, "verifier_for", lambda server: verify)
    return verify


def _secret_problems(payload: Any, secret: str) -> list[str]:
    """检查响应里有没有泄露，返回**只含位置标签**的问题清单。

    这里刻意返回「标签」而不是直接断言：pytest 的断言重写与失败回溯会把实参值和
    所在帧的局部变量展开进输出 —— 在断言里直接带上令牌或响应正文，失败时就会
    把明文抄进日志。因此判断放在测试帧里，只断言这个清单。
    """
    text = payload if isinstance(payload, str) else repr(payload)
    problems: list[str] = []
    if secret and secret in text:
        problems.append("明文令牌")
    if "Bearer" in text:
        problems.append("Bearer 头")
    if "secret_encrypted" in text:
        problems.append("密文")
    return problems


# --- 服务与读模型 -------------------------------------------------------------


async def test_identity_service_read_model(auth_client: httpx.AsyncClient):
    """独立身份服务的读模型：认证形状与绑定策略由**服务端**生成。"""
    world = await _setup(auth_client, "api-service")
    row = world.service
    assert row["auth_mode"] == "identity"
    assert row["auth_schema"] == {"kind": "http_bearer"}
    assert row["binding_policy"] == "reusable"
    assert row["endpoint_revision"] == 1
    assert row["endpoint_editable"] is True
    assert row["supports_verification"] is False
    assert row["memory_provider"] is None
    # 服务行本身不承载任何鉴权材料。
    assert row["env_keys"] == [] and row["header_keys"] == []


async def test_create_rejects_forbidden_fields(auth_client: httpx.AsyncClient):
    """请求不得自定独占、核验器、内置标记、归属与版本结果。"""
    world = await _setup(auth_client, "api-forbidden")
    for payload in (
        {"name": "x", "transport": "http", "url": SERVICE_URL, "auth_mode": "identity",
         "exclusive": True},
        {"name": "x", "transport": "http", "url": SERVICE_URL, "auth_mode": "identity",
         "binding_policy": "exclusive"},
        {"name": "x", "transport": "http", "url": SERVICE_URL, "auth_mode": "identity",
         "owner_id": "someone-else"},
        {"name": "x", "transport": "http", "url": SERVICE_URL, "auth_mode": "identity",
         "builtin_key": "memora"},
        {"name": "x", "transport": "http", "url": SERVICE_URL, "auth_mode": "identity",
         "auth_schema": {"kind": "whatever"}},
        {"name": "x", "transport": "http", "url": SERVICE_URL, "auth_mode": "identity",
         "env": {"TOKEN": "s3cret-value"}},
        {"name": "x", "transport": "http", "url": SERVICE_URL, "auth_mode": "identity",
         "headers": {"Authorization": "Bearer s3cret-value"}},
        {"name": "x", "transport": "http", "url": SERVICE_URL, "auth_mode": "identity",
         "command": "npx"},
        {"name": "x", "transport": "stdio", "command": "npx", "auth_mode": "identity"},
        {"name": "x", "transport": "http", "url": SERVICE_URL, "auth_mode": "none",
         "env": {"TOKEN": "s3cret-value"}},
        {"name": "x", "transport": "http", "url": SERVICE_URL, "auth_mode": "weird"},
    ):
        response = await auth_client.post(
            "/api/mcp-servers", json=payload, headers=auth_headers(world.token)
        )
        assert response.status_code == 422, (payload, response.text)
        problems = _secret_problems(response.text, "s3cret-value")
        assert problems == []


async def test_saved_auth_mode_is_locked(auth_client: httpx.AsyncClient):
    """已保存的服务不能切换认证方式（要换请新建并改绑）。"""
    world = await _setup(auth_client, "api-locked")
    response = await auth_client.patch(
        f"/api/mcp-servers/{world.service['id']}",
        json={"auth_mode": "shared"},
        headers=auth_headers(world.token),
    )
    assert response.status_code == 409
    assert "不能切换认证方式" in response.json()["detail"]


async def test_endpoint_change_requires_version_and_confirmation(
    auth_client: httpx.AsyncClient
):
    """换址要带旧端点版本并明确确认；成功后端点版本 +1。"""
    world = await _setup(auth_client, "api-endpoint")
    url = f"/api/mcp-servers/{world.service['id']}"
    new_url = "https://tools2.example.test/mcp"

    missing = await auth_client.patch(
        url, json={"url": new_url}, headers=auth_headers(world.token)
    )
    assert missing.status_code == 409

    stale = await auth_client.patch(
        url,
        json={"url": new_url, "expected_endpoint_revision": 9, "confirm_endpoint_change": True},
        headers=auth_headers(world.token),
    )
    assert stale.status_code == 409

    ok = await auth_client.patch(
        url,
        json={"url": new_url, "expected_endpoint_revision": 1, "confirm_endpoint_change": True},
        headers=auth_headers(world.token),
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["url"] == new_url
    assert ok.json()["endpoint_revision"] == 2


async def test_patch_equivalent_endpoint_is_not_a_change(auth_client: httpx.AsyncClient):
    """规范化后等价的地址（例如多一个末尾斜杠）不算换址，不需要确认也不加版本。"""
    world = await _setup(auth_client, "api-endpoint-equivalent")
    url = f"/api/mcp-servers/{world.service['id']}"
    # 同一地址的等价写法：末尾斜杠、默认端口、主机大小写。
    for raw in (
        f"{SERVICE_URL}/",
        "https://TOOLS.EXAMPLE.TEST:443/mcp/",
    ):
        response = await auth_client.patch(
            url, json={"url": raw}, headers=auth_headers(world.token)
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["url"] == SERVICE_URL
        assert payload["endpoint_revision"] == 1


async def test_create_identity_requires_current_endpoint_revision(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """创建身份必须带当前端点版本；旧页面提交的令牌在核验前就被拒绝。"""
    world = await _setup(auth_client, "api-create-revision")
    base = f"/api/mcp-servers/{world.service['id']}/identities"
    headers = auth_headers(world.token)

    missing = await auth_client.post(
        base,
        json={"name": "缺少版本", "label": "凭据", "token": TOKEN_A1},
        headers=headers,
    )
    assert missing.status_code == 422
    problems = _secret_problems(missing.text, TOKEN_A1)
    assert problems == []

    async with SessionLocal() as session:
        server = await session.get(McpServer, world.service["id"])
        assert server is not None
        server.auth_schema = {"kind": "http_bearer", "verification": "example_projects"}
        await session.commit()
    verifier = mcp_fixtures.counting_verifier("PA", instance=INSTANCE)
    monkeypatch.setattr(identities, "verifier_for", lambda server: verifier)

    stale = await auth_client.post(
        base,
        json={
            "name": "旧版本",
            "label": "凭据",
            "token": TOKEN_A1,
            "expected_endpoint_revision": 9,
        },
        headers=headers,
    )
    assert stale.status_code == 409
    assert not verifier.calls

    changed = await auth_client.patch(
        f"/api/mcp-servers/{world.service['id']}",
        json={
            "url": "https://tools2.example.test/mcp",
            "expected_endpoint_revision": 1,
            "confirm_endpoint_change": True,
        },
        headers=headers,
    )
    assert changed.status_code == 200
    verifier = mcp_fixtures.counting_verifier(
        "PA", instance="https://tools2.example.test"
    )
    monkeypatch.setattr(identities, "verifier_for", lambda server: verifier)
    stale_after_change = await auth_client.post(
        base,
        json={
            "name": "旧页面提交",
            "label": "凭据",
            "token": TOKEN_A2,
            "expected_endpoint_revision": 1,
        },
        headers=headers,
    )
    assert stale_after_change.status_code == 409
    assert not verifier.calls
    listed = await auth_client.get(base, headers=headers)
    assert listed.json()["items"] == []


async def test_service_with_identity_cannot_be_deleted(auth_client: httpx.AsyncClient):
    """服务下还有身份时拒绝删除（身份带着本人的授权）。"""
    world = await _setup(auth_client, "api-delete")
    await _create_identity(world)
    response = await auth_client.delete(
        f"/api/mcp-servers/{world.service['id']}", headers=auth_headers(world.token)
    )
    assert response.status_code == 409
    assert "身份" in response.json()["detail"]


async def test_catalog_reports_identity_support(auth_client: httpx.AsyncClient):
    """目录按请求的内核回答「能不能用独立身份」；没有内核信息时是 unknown。"""
    world = await _setup(auth_client, "api-catalog")
    supported = await auth_client.get(
        "/api/mcp-servers", params={"type_id": "openai-harness"},
        headers=auth_headers(world.token),
    )
    assert supported.status_code == 200
    assert supported.json()["identity_support"] == "supported"

    # 四个已开放的 CLI 内核从目录接口角度同样报告 supported。
    for type_id in ("claude-code", "codex", "deepseek-harness", "codebuddy-cli"):
        cli = await auth_client.get(
            "/api/mcp-servers", params={"type_id": type_id},
            headers=auth_headers(world.token),
        )
        assert cli.status_code == 200, type_id
        assert cli.json()["identity_support"] == "supported", type_id

    unknown = await auth_client.get(
        "/api/mcp-servers", params={"type_id": "qwen-cli"},
        headers=auth_headers(world.token),
    )
    assert unknown.json()["identity_support"] == "unknown"
    assert unknown.json()["support_reason"]

    plain = await auth_client.get("/api/mcp-servers", headers=auth_headers(world.token))
    assert plain.json()["identity_support"] == "unknown"


# --- 身份 API -----------------------------------------------------------------


async def test_identity_lifecycle(auth_client: httpx.AsyncClient):
    """新建 → 改名 → 版本冲突 → 删除（表格逐行）。"""
    world = await _setup(auth_client, "api-lifecycle")
    base = f"/api/mcp-servers/{world.service['id']}/identities"

    created = await _create_identity(world)
    assert created["name"] == "研究助手"
    assert created["version"] == 1
    assert created["state"] == "unverified"
    assert created["enabled"] is True
    assert created["active_credential"]["mask"] == "••••••••"
    assert created["active_credential"]["status"] == "active"
    assert created["bindings"] == []
    problems = _secret_problems(created, TOKEN_A1)
    assert problems == []
    identity_id = created["id"]

    listed = await auth_client.get(base, headers=auth_headers(world.token))
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["items"]] == [identity_id]

    credentials = await auth_client.get(
        f"{base}/{identity_id}/credentials", headers=auth_headers(world.token)
    )
    assert credentials.status_code == 200
    assert credentials.json()["version"] == 1
    assert len(credentials.json()["items"]) == 1
    problems = _secret_problems(credentials.text, TOKEN_A1)
    assert problems == []

    # 改名：版本 +1。
    renamed = await auth_client.patch(
        f"{base}/{identity_id}",
        json={"version": 1, "name": "研究助手（换名）"},
        headers=auth_headers(world.token),
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "研究助手（换名）"
    assert renamed.json()["version"] == 2

    # 用旧版本改 / 删都要 409。
    stale = await auth_client.patch(
        f"{base}/{identity_id}",
        json={"version": 1, "name": "再改一次"},
        headers=auth_headers(world.token),
    )
    assert stale.status_code == 409
    stale_delete = await auth_client.delete(
        f"{base}/{identity_id}", params={"version": 1}, headers=auth_headers(world.token)
    )
    assert stale_delete.status_code == 409

    # 名字仍是新的。
    again = await auth_client.get(base, headers=auth_headers(world.token))
    assert again.json()["items"][0]["name"] == "研究助手（换名）"

    # 用新版本删（没有占用）→ 204。
    removed = await auth_client.delete(
        f"{base}/{identity_id}", params={"version": 2}, headers=auth_headers(world.token)
    )
    assert removed.status_code == 204
    assert removed.content == b""
    empty = await auth_client.get(base, headers=auth_headers(world.token))
    assert empty.json()["items"] == []


async def test_identity_update_requires_one_field(auth_client: httpx.AsyncClient):
    """PATCH 至少要改一项（name / enabled）。"""
    world = await _setup(auth_client, "api-update-fields")
    identity = await _create_identity(world)
    response = await auth_client.patch(
        f"/api/mcp-servers/{world.service['id']}/identities/{identity['id']}",
        json={"version": 1},
        headers=auth_headers(world.token),
    )
    assert response.status_code == 422


async def test_identity_disable_then_delete(auth_client: httpx.AsyncClient):
    """先停用再删除：停用不释放占用，删除在没有占用时才成功。"""
    world = await _setup(auth_client, "api-disable")
    identity = await _create_identity(world)
    base = f"/api/mcp-servers/{world.service['id']}/identities/{identity['id']}"

    disabled = await auth_client.patch(
        base, json={"version": 1, "enabled": False}, headers=auth_headers(world.token)
    )
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert disabled.json()["state"] == "disabled"
    assert disabled.json()["version"] == 2

    removed = await auth_client.delete(
        base, params={"version": 2}, headers=auth_headers(world.token)
    )
    assert removed.status_code == 204


async def test_other_users_identity_is_invisible(auth_client: httpx.AsyncClient):
    """别人的身份一律 404：不暴露名称与占用信息。"""
    world = await _setup(auth_client, "api-owner-a")
    identity = await _create_identity(world)
    other = await register_user(auth_client, "api-owner-b")
    other_token = other["access_token"]
    base = f"/api/mcp-servers/{world.service['id']}/identities"

    listed = await auth_client.get(base, headers=auth_headers(other_token))
    assert listed.status_code == 404
    problems = _secret_problems(listed.text, TOKEN_A1)
    assert problems == []

    created = await auth_client.post(
        base,
        json={
            "name": "别人的",
            "label": "凭据",
            "token": TOKEN_A2,
            "expected_endpoint_revision": 1,
        },
        headers=auth_headers(other_token),
    )
    assert created.status_code == 404

    patched = await auth_client.patch(
        f"{base}/{identity['id']}",
        json={"version": 1, "name": "改别人的"},
        headers=auth_headers(other_token),
    )
    assert patched.status_code == 404

    deleted = await auth_client.delete(
        f"{base}/{identity['id']}", params={"version": 1}, headers=auth_headers(other_token)
    )
    assert deleted.status_code == 404


async def test_wrong_parent_records_are_404(auth_client: httpx.AsyncClient):
    """身份 / 凭据的父记录对不上，一律 404。"""
    world = await _setup(auth_client, "api-parent")
    identity = await _create_identity(world)
    other_service = await _make_service(world.client, world.token, name="另一个服务")
    base = f"/api/mcp-servers/{world.service['id']}/identities"

    # 另一个服务下的身份 id 放到这个服务下 → 404。
    crossed = await auth_client.get(
        f"/api/mcp-servers/{other_service['id']}/identities/{identity['id']}",
        headers=auth_headers(world.token),
    )
    assert crossed.status_code == 404

    # 这个身份下的凭据 id 挂到另一个身份上 → 404。
    another = await _create_identity(world, name="另一个身份")
    credentials = await auth_client.get(
        f"{base}/{identity['id']}/credentials", headers=auth_headers(world.token)
    )
    credential_id = credentials.json()["items"][0]["id"]
    wrong = await auth_client.post(
        f"{base}/{another['id']}/credentials/{credential_id}/activate",
        json={"version": another["version"]},
        headers=auth_headers(world.token),
    )
    assert wrong.status_code == 404


async def test_validation_error_does_not_echo_the_token(auth_client: httpx.AsyncClient):
    """请求体不合法时，错误响应里不能出现令牌原文。"""
    world = await _setup(auth_client, "api-validation")
    base = f"/api/mcp-servers/{world.service['id']}/identities"

    empty_token = await auth_client.post(
        base,
        json={
            "name": "研究助手",
            "label": "凭据",
            "token": "",
            "expected_endpoint_revision": 1,
        },
        headers=auth_headers(world.token),
    )
    assert empty_token.status_code == 422
    problems = _secret_problems(empty_token.text, "")
    assert problems == []

    extra = await auth_client.post(
        base,
        json={
            "name": "研究助手",
            "label": "凭据",
            "token": TOKEN_A1,
            "expected_endpoint_revision": 1,
            "owner_id": "someone-else",
        },
        headers=auth_headers(world.token),
    )
    assert extra.status_code == 422
    problems = _secret_problems(extra.text, TOKEN_A1)
    assert problems == []
    assert "Bearer" not in extra.text

    broken = await auth_client.post(
        base,
        content=b"{not json",
        headers={**auth_headers(world.token), "Content-Type": "application/json"},
    )
    assert broken.status_code == 422
    problems = _secret_problems(broken.text, TOKEN_A1)
    assert problems == []


async def test_multi_key_flow_requires_verification(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    """补录 → 激活 → 退役；没有核验器的服务不许多钥切换。"""
    world = await _setup(auth_client, "api-multi-key")
    base = f"/api/mcp-servers/{world.service['id']}/identities"

    # 没有核验器：补录第二枚直接 422（未核实的普通身份不许加第二枚）。
    plain = await _create_identity(world)
    rejected = await auth_client.post(
        f"{base}/{plain['id']}/credentials",
        json={"version": plain["version"], "label": "第二枚", "token": TOKEN_A2},
        headers=auth_headers(world.token),
    )
    assert rejected.status_code == 422

    # 有核验器：补录 → 待用；激活 → 当前生效；退役 → 退役。
    _fake_verifier(monkeypatch)
    identity = await _create_identity(world, name="已核验")
    assert identity["state"] == "ready"
    added = await auth_client.post(
        f"{base}/{identity['id']}/credentials",
        json={"version": identity["version"], "label": "第二枚", "token": TOKEN_A2},
        headers=auth_headers(world.token),
    )
    assert added.status_code == 201, added.text
    assert added.json()["version"] == identity["version"] + 1
    credentials = await auth_client.get(
        f"{base}/{identity['id']}/credentials", headers=auth_headers(world.token)
    )
    standby = [item for item in credentials.json()["items"] if item["status"] == "standby"]
    assert len(standby) == 1
    standby_id = standby[0]["id"]
    current = added.json()["active_credential"]["id"]

    activated = await auth_client.post(
        f"{base}/{identity['id']}/credentials/{standby_id}/activate",
        json={"version": added.json()["version"]},
        headers=auth_headers(world.token),
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["active_credential"]["id"] == standby_id
    problems = _secret_problems(activated.text, TOKEN_A2)
    assert problems == []

    retired = await auth_client.delete(
        f"{base}/{identity['id']}/credentials/{current}",
        params={"version": activated.json()["version"]},
        headers=auth_headers(world.token),
    )
    assert retired.status_code == 204


async def test_verify_requires_a_verifier(auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """没有核验器时重验 422；有核验器时返回身份与项目摘要。"""
    world = await _setup(auth_client, "api-verify")
    base = f"/api/mcp-servers/{world.service['id']}/identities"

    plain = await _create_identity(world)
    unsupported = await auth_client.post(
        f"{base}/{plain['id']}/verify",
        json={"version": plain["version"]},
        headers=auth_headers(world.token),
    )
    assert unsupported.status_code == 422

    _fake_verifier(monkeypatch)
    identity = await _create_identity(world, name="可核验")
    verified = await auth_client.post(
        f"{base}/{identity['id']}/verify",
        json={"version": identity["version"]},
        headers=auth_headers(world.token),
    )
    assert verified.status_code == 200, verified.text
    payload = verified.json()
    assert payload["identity"]["version"] == identity["version"] + 1
    assert [item["id"] for item in payload["projects"]] == [SUBJECT]
    problems = _secret_problems(payload, TOKEN_A1)
    assert problems == []


async def test_upstream_failure_does_not_log_out(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    """上游 401 不退出登录：接口报错，但会话仍然有效。"""
    world = await _setup(auth_client, "api-upstream")
    base = f"/api/mcp-servers/{world.service['id']}/identities"

    _fake_verifier(monkeypatch)
    identity = await _create_identity(world, name="核验失败")

    async def _unauthorized(**_kwargs):
        raise identities.McpError("上游拒绝了这次核验", status_code=502)

    monkeypatch.setattr(identities, "verifier_for", lambda server: _unauthorized)
    failed = await auth_client.post(
        f"{base}/{identity['id']}/verify",
        json={"version": identity["version"]},
        headers=auth_headers(world.token),
    )
    assert failed.status_code in (502, 504)
    problems = _secret_problems(failed.text, TOKEN_A1)
    assert problems == []

    # 会话仍然有效：还能读列表。
    listed = await auth_client.get(base, headers=auth_headers(world.token))
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1


# --- 智能体接口：双向分配 -----------------------------------------------------


async def test_bindings_form_writes_the_identity(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    """新形态：``bindings`` 能显式指定身份；读模型带出身份信息。"""
    world = await _setup(auth_client, "api-bindings")
    _fake_verifier(monkeypatch)
    identity = await _create_identity(world)

    response = await auth_client.put(
        f"/api/agents/{world.agent['id']}/mcp-servers",
        json={
            "expected_revision": 0,
            "bindings": [
                {"mcp_server_id": world.service["id"], "identity_id": identity["id"]}
            ],
        },
        headers=auth_headers(world.token),
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mcp_ids"] == [world.service["id"]]
    brief = payload["mcp_servers"][0]
    assert brief["identity_id"] == identity["id"]
    assert brief["identity_name"] == "研究助手"
    assert brief["identity_state"] == "ready"
    assert payload["mcp_revision"] == 1
    assert payload["mcp_identity_support"] == "supported"
    problems = _secret_problems(payload, TOKEN_A1)
    assert problems == []

    # 分配行确实写进了绑定表。
    async with SessionLocal() as session:
        links = (
            await session.execute(
                select(AgentMcpServer).where(
                    AgentMcpServer.agent_profile_id == world.agent["id"]
                )
            )
        ).scalars().all()
        assert len(links) == 1
        assert links[0].identity_id == identity["id"]
        assert links[0].position == 0


async def test_agent_mcp_update_requires_exactly_one_form(
    auth_client: httpx.AsyncClient
):
    """缺省、双传、null、空对象都要 422 —— 缺省不能被当成清空。"""
    world = await _setup(auth_client, "api-form")
    url = f"/api/agents/{world.agent['id']}/mcp-servers"
    for payload in (
        {},
        {"mcp_ids": [world.service["id"]], "bindings": []},
        {"mcp_ids": None},
        {"bindings": None},
        {"bindings": [{"mcp_server_id": world.service["id"], "identity_id": None, "x": 1}]},
        {"bindings": [{"mcp_server_id": world.service["id"], "identity_id": None}], "x": 1},
    ):
        response = await auth_client.put(
            url, json=payload, headers=auth_headers(world.token)
        )
        assert response.status_code == 422, (payload, response.text)

    # 分配仍是空的（没有任何一次误清空）。
    async with SessionLocal() as session:
        links = (
            await session.execute(
                select(AgentMcpServer).where(
                    AgentMcpServer.agent_profile_id == world.agent["id"]
                )
            )
        ).scalars().all()
        assert links == []


async def test_expected_revision_detects_concurrent_edits(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    """两端同时提交同一个版本：只有一方成功，另一方 409。"""
    world = await _setup(auth_client, "api-revision")
    _fake_verifier(monkeypatch)
    identity = await _create_identity(world)
    url = f"/api/agents/{world.agent['id']}/mcp-servers"

    first = await auth_client.put(
        url,
        json={
            "expected_revision": 0,
            "bindings": [
                {"mcp_server_id": world.service["id"], "identity_id": identity["id"]}
            ],
        },
        headers=auth_headers(world.token),
    )
    assert first.status_code == 200

    # 仍用旧版本再提交一次 → 409。
    second = await auth_client.put(
        url,
        json={
            "expected_revision": 0,
            "bindings": [
                {"mcp_server_id": world.service["id"], "identity_id": identity["id"]}
            ],
        },
        headers=auth_headers(world.token),
    )
    assert second.status_code == 409
    assert "刷新" in second.json()["detail"]


async def test_old_mcp_ids_form_still_works(auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """旧形态照旧可用；省略已绑身份的服务要 409（不许隐式解绑）。"""
    world = await _setup(auth_client, "api-old-form")
    _fake_verifier(monkeypatch)
    identity = await _create_identity(world)
    url = f"/api/agents/{world.agent['id']}/mcp-servers"

    bound = await auth_client.put(
        url,
        json={
            "bindings": [
                {"mcp_server_id": world.service["id"], "identity_id": identity["id"]}
            ]
        },
        headers=auth_headers(world.token),
    )
    assert bound.status_code == 200

    # 旧接口省略这个服务 → 409（不许隐式解绑身份）。
    omitted = await auth_client.put(
        url, json={"mcp_ids": []}, headers=auth_headers(world.token)
    )
    assert omitted.status_code == 409
    assert "独立身份" in omitted.json()["detail"]

    # 旧接口原样提交同一个服务 → 保留身份绑定。
    kept = await auth_client.put(
        url,
        json={"mcp_ids": [world.service["id"]]},
        headers=auth_headers(world.token),
    )
    assert kept.status_code == 200
    assert kept.json()["mcp_servers"][0]["identity_id"] == identity["id"]


async def test_release_binding_of_a_deleted_agent(auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """软删智能体后要显式解除占用；活跃智能体不许走这个入口。"""
    world = await _setup(auth_client, "api-release")
    _fake_verifier(monkeypatch)
    identity = await _create_identity(world)
    agent_url = f"/api/agents/{world.agent['id']}/mcp-servers"
    bound = await auth_client.put(
        agent_url,
        json={
            "bindings": [
                {"mcp_server_id": world.service["id"], "identity_id": identity["id"]}
            ]
        },
        headers=auth_headers(world.token),
    )
    assert bound.status_code == 200

    # 活跃智能体 → 409（要走整表分配）。
    alive = await auth_client.delete(
        f"/api/mcp-servers/{world.service['id']}/identities/{identity['id']}"
        f"/bindings/{world.agent['id']}",
        params={"version": identity["version"], "expected_revision": 1},
        headers=auth_headers(world.token),
    )
    assert alive.status_code == 409

    # 软删智能体。
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, world.agent["id"])
        assert profile is not None
        profile.deleted_at = datetime.now(timezone.utc)
        session.add(profile)
        await session.commit()

    released = await auth_client.delete(
        f"/api/mcp-servers/{world.service['id']}/identities/{identity['id']}"
        f"/bindings/{world.agent['id']}",
        params={"version": identity["version"], "expected_revision": 1},
        headers=auth_headers(world.token),
    )
    assert released.status_code == 204
    async with SessionLocal() as session:
        links = (
            await session.execute(
                select(AgentMcpServer).where(
                    AgentMcpServer.agent_profile_id == world.agent["id"]
                )
            )
        ).scalars().all()
        assert links == []


async def test_identity_state_after_endpoint_change(auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """换址之后身份变成「地址已变」，不能再当作可用身份分配。"""
    world = await _setup(auth_client, "api-endpoint-state")
    _fake_verifier(monkeypatch)
    identity = await _create_identity(world)
    changed = await auth_client.patch(
        f"/api/mcp-servers/{world.service['id']}",
        json={
            "url": "https://tools3.example.test/mcp",
            "expected_endpoint_revision": 1,
            "confirm_endpoint_change": True,
        },
        headers=auth_headers(world.token),
    )
    assert changed.status_code == 200
    listed = await auth_client.get(
        f"/api/mcp-servers/{world.service['id']}/identities",
        headers=auth_headers(world.token),
    )
    assert listed.json()["items"][0]["state"] == "endpoint_changed"


async def test_identity_rows_are_not_leaked_by_the_agent_read_model(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    """管理员读别人的智能体时，不能通过读模型看到身份摘要。"""
    # 首任注册者是管理员：他读别人的智能体是允许的，但**看不到**身份摘要。
    admin = await register_user(auth_client, "api-admin")
    admin_token = admin["access_token"]
    world = await _setup(auth_client, "api-admin-read")
    _fake_verifier(monkeypatch)
    identity = await _create_identity(world)
    await auth_client.put(
        f"/api/agents/{world.agent['id']}/mcp-servers",
        json={
            "bindings": [
                {"mcp_server_id": world.service["id"], "identity_id": identity["id"]}
            ]
        },
        headers=auth_headers(world.token),
    )

    response = await auth_client.get(
        f"/api/agents/{world.agent['id']}", headers=auth_headers(admin_token)
    )
    assert response.status_code == 200, response.text
    brief = response.json()["mcp_servers"][0]
    assert brief["id"] == world.service["id"]
    assert brief["identity_id"] is None
    assert brief["identity_name"] is None
    assert brief["identity_state"] is None
    problems = _secret_problems(response.text, TOKEN_A1)
    assert problems == []

    # 本人读自己的智能体时，身份摘要照常给出。
    own = await auth_client.get(
        f"/api/agents/{world.agent['id']}", headers=auth_headers(world.token)
    )
    assert own.json()["mcp_servers"][0]["identity_id"] == identity["id"]


async def test_identity_service_row_never_carries_auth_material(
    auth_client: httpx.AsyncClient
):
    """独立身份服务的「行」不承载鉴权材料：改 env / headers / 传输方式都要 422。"""
    world = await _setup(auth_client, "api-no-material")
    url = f"/api/mcp-servers/{world.service['id']}"
    for payload in (
        {"env": {"TOKEN": "s3cret-value"}},
        {"headers": {"Authorization": "Bearer s3cret-value"}},
        {"transport": "sse"},
        {"command": "npx"},
    ):
        response = await auth_client.patch(
            url, json=payload, headers=auth_headers(world.token)
        )
        assert response.status_code == 422, (payload, response.text)
        problems = _secret_problems(response.text, "s3cret-value")
        assert problems == []

    # 服务本身仍然没有鉴权材料。
    after = await auth_client.get(url, headers=auth_headers(world.token))
    assert after.json()["env_keys"] == []
    assert after.json()["header_keys"] == []


async def test_empty_bindings_clears_the_assignment(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    """新形态的**空数组**是明确清空（与「字段没传」不是一回事）。"""
    world = await _setup(auth_client, "api-clear")
    _fake_verifier(monkeypatch)
    identity = await _create_identity(world)
    url = f"/api/agents/{world.agent['id']}/mcp-servers"

    bound = await auth_client.put(
        url,
        json={
            "bindings": [
                {"mcp_server_id": world.service["id"], "identity_id": identity["id"]}
            ]
        },
        headers=auth_headers(world.token),
    )
    assert bound.status_code == 200
    assert bound.json()["mcp_servers"][0]["identity_id"] == identity["id"]

    cleared = await auth_client.put(
        url, json={"bindings": []}, headers=auth_headers(world.token)
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["mcp_servers"] == []
    assert cleared.json()["mcp_ids"] == []
    async with SessionLocal() as session:
        links = (
            await session.execute(
                select(AgentMcpServer).where(
                    AgentMcpServer.agent_profile_id == world.agent["id"]
                )
            )
        ).scalars().all()
        assert links == []


async def test_exclusive_identity_can_only_be_used_by_one_agent(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    """独占服务的身份只能被一个智能体占用（数据库唯一索引兜底）。"""
    world = await _setup(auth_client, "api-exclusive")
    _fake_verifier(monkeypatch)

    # 独占策略由服务端按服务声明写入：接口不开放自定，测试直接落库。
    async with SessionLocal() as session:
        row = await session.get(McpServer, world.service["id"])
        assert row is not None
        row.binding_policy = "exclusive"
        session.add(row)
        await session.commit()

    identity = await _create_identity(world)
    first = await auth_client.put(
        f"/api/agents/{world.agent['id']}/mcp-servers",
        json={
            "bindings": [
                {"mcp_server_id": world.service["id"], "identity_id": identity["id"]}
            ]
        },
        headers=auth_headers(world.token),
    )
    assert first.status_code == 200, first.text
    async with SessionLocal() as session:
        links = (
            await session.execute(
                select(AgentMcpServer).where(
                    AgentMcpServer.agent_profile_id == world.agent["id"]
                )
            )
        ).scalars().all()
        assert len(links) == 1
        assert links[0].exclusive is True

    # 另一个智能体抢同一个身份 → 409。
    other_agent = await create_harness_agent(world.client, world.token, "写作助手")
    second = await auth_client.put(
        f"/api/agents/{other_agent['id']}/mcp-servers",
        json={
            "bindings": [
                {"mcp_server_id": world.service["id"], "identity_id": identity["id"]}
            ]
        },
        headers=auth_headers(world.token),
    )
    assert second.status_code == 409
    assert "占用" in second.json()["detail"]


async def test_identity_owner_applies_to_all_routes(auth_client: httpx.AsyncClient):
    """管理员仍可改普通资料，不能查看、覆盖或清空他人的独立授权。"""
    admin = await register_user(auth_client, "strict-admin")
    headers = auth_headers(admin["access_token"])
    world = await _setup(auth_client, "strict-member")
    identity = await _create_identity(world)
    sid = world.service["id"]
    pid = world.agent["id"]
    service = f"/api/mcp-servers/{sid}"
    agent = f"/api/agents/{pid}"
    bindings = agent + "/mcp-servers"
    data = {"bindings": [{"mcp_server_id": sid, "identity_id": identity["id"]}]}
    own = await auth_client.put(bindings, json=data, headers=auth_headers(world.token))
    assert own.status_code == 200
    catalog = await auth_client.get("/api/mcp-servers", headers=headers)
    assert sid not in {row["id"] for row in catalog.json()["items"]}
    assert (await auth_client.get(service, headers=headers)).status_code == 404
    assert (await auth_client.patch(service, json={"enabled": False}, headers=headers)).status_code == 404
    assert (await auth_client.delete(service, headers=headers)).status_code == 404
    edited = await auth_client.patch(agent, json={"name": "改名"}, headers=headers)
    assert edited.status_code == 200
    assert edited.json()["mcp_servers"][0]["identity_id"] is None
    for body in ({"bindings": []}, data, {"mcp_ids": [sid]}):
        result = await auth_client.put(bindings, json=body, headers=headers)
        assert result.status_code == 404
    other = await create_harness_agent(auth_client, world.token, "另一位助手")
    result = await auth_client.put(
        f"/api/agents/{other['id']}/mcp-servers", json=data, headers=headers
    )
    assert result.status_code == 404
    async with SessionLocal() as session:
        assert (await session.get(McpServer, sid)).enabled
        assert (await session.get(AgentProfile, pid)).mcp_revision == own.json()["mcp_revision"]
        assert (await mcp.bindings_for_profile(session, pid))[0].identity_id == identity["id"]
        assert await mcp.bindings_for_profile(session, other["id"]) == []


async def test_reusable_identity_two_agents(auth_client: httpx.AsyncClient):
    """手建服务的同一身份可以同时分配给本人的两个智能体。"""
    world = await _setup(auth_client, "reuse-owner")
    identity = await _create_identity(world)
    other = await create_harness_agent(auth_client, world.token, "另一位助手")
    headers = auth_headers(world.token)
    sid = world.service["id"]
    for agent in (world.agent, other):
        result = await auth_client.put(
            f"/api/agents/{agent['id']}/mcp-servers", headers=headers,
            json={"bindings": [{"mcp_server_id": sid, "identity_id": identity["id"]}]},
        )
        assert result.status_code == 200
    listed = await auth_client.get(f"/api/mcp-servers/{sid}/identities", headers=headers)
    assert len(listed.json()["items"][0]["bindings"]) == 2


async def test_mcp_invalid_writes_are_safe(auth_client: httpx.AsyncClient, caplog):
    """拒绝无鉴权追加凭据、显式空值、非法嵌套字段及含秘密的错误输入。"""
    world = await _setup(auth_client, "invalid-owner")
    identity = await _create_identity(world)
    headers = auth_headers(world.token)
    service = f"/api/mcp-servers/{world.service['id']}"
    base = f"{service}/identities/{identity['id']}"
    bindings = f"/api/agents/{world.agent['id']}/mcp-servers"
    row = await auth_client.post(
        "/api/mcp-servers", headers=headers,
        json={"name": "无鉴权", "auth_mode": "none", "transport": "http", "url": SERVICE_URL},
    )
    assert row.status_code == 201
    none = f"/api/mcp-servers/{row.json()['id']}"
    for method, url, body in (
        ("PATCH", service, {"token": TOKEN_A2}),
        ("PUT", bindings, {"bindings": [{"mcp_server_id": "x", "token": TOKEN_A2}]}),
        ("PATCH", base, {"version": 1, TOKEN_A2: True}),
        ("PATCH", base, {"version": 1, "name": None}),
        ("PATCH", base, {"version": 1, "enabled": None, "name": "不应生效"}),
        ("PUT", bindings, {"bindings": [], "expected_revision": None}),
        ("PATCH", none, {"headers": {"Authorization": "Bearer " + TOKEN_A2}}),
        ("PATCH", none, {"env": {"TOKEN": TOKEN_A2}}),
    ):
        response = await auth_client.request(method, url, json=body, headers=headers)
        assert response.status_code == 422
        problems = _secret_problems(response.text + caplog.text, TOKEN_A2)
        assert problems == []
    async with SessionLocal() as session:
        server = await session.get(McpServer, row.json()["id"])
        assert not server.headers_encrypted and not server.env_encrypted
        assert (await session.get(McpIdentity, identity["id"])).version == 1


async def test_missing_verifier_and_stale_key_fail_closed(auth_client, monkeypatch):
    """已声明核验时不能降级，旧备用钥匙在换址后不能交给核验器。"""
    world = await _setup(auth_client, "verify-required")
    sid = world.service["id"]
    service = f"/api/mcp-servers/{sid}"
    headers = auth_headers(world.token)
    async with SessionLocal() as session:
        server = await session.get(McpServer, sid)
        server.auth_schema = {"kind": "http_bearer", "verification": "example_projects"}
        await session.commit()
    body = {
        "name": "甲",
        "label": "首枚",
        "token": TOKEN_A1,
        "expected_endpoint_revision": 1,
    }
    rejected = await auth_client.post(service + "/identities", headers=headers, json=body)
    assert rejected.status_code == 422
    with monkeypatch.context() as patch:
        _fake_verifier(patch)
        identity = await _create_identity(world)
        base = f"{service}/identities/{identity['id']}/credentials"
        add = {"label": "备用", "version": 1, "token": TOKEN_A2}
        added = await auth_client.post(base, headers=headers, json=add)
        assert added.status_code == 201
    credentials = (await auth_client.get(base, headers=headers)).json()
    key = next(item for item in credentials["items"] if item["status"] == "standby")
    activate = f"{base}/{key['id']}/activate"
    version = {"version": credentials["version"]}
    add.update(version, token=mcp_fixtures.random_token("third"))
    for url, payload in ((base, add), (activate, version)):
        result = await auth_client.post(url, json=payload, headers=headers)
        assert result.status_code == 422
    changed = await auth_client.patch(service, headers=headers, json={
        "url": "https://changed.example.test/mcp", "expected_endpoint_revision": 1,
        "confirm_endpoint_change": True,
    })
    assert changed.status_code == 200
    verifier = mcp_fixtures.counting_verifier()
    monkeypatch.setattr(identities, "verifier_for", lambda server: verifier)
    for url, payload in ((activate, version), (base, add)):
        result = await auth_client.post(url, json=payload, headers=headers)
        assert result.status_code == 409
    assert not verifier.calls
    assert (await auth_client.get(base, headers=headers)).json() == credentials


@pytest.mark.parametrize("operation", ["identity", "endpoint", "binding", "exclusive"])
async def test_parallel_mcp_writes_have_one_winner(auth_client, monkeypatch, operation):
    """两个请求都读完同一份旧数据再放行，复查失败方没有留下部分写入。"""
    world = await _setup(auth_client, "parallel-user")
    identity = await _create_identity(world)
    sid, pid = world.service["id"], world.agent["id"]
    service = f"/api/mcp-servers/{sid}"
    targets = [pid, pid]
    if operation == "exclusive":
        async with SessionLocal() as session:
            row = await session.get(McpServer, sid)
            row.binding_policy = "exclusive"
            await session.commit()
        targets[1] = (await create_harness_agent(auth_client, world.token, "第二位"))["id"]
    module, name = {
        "identity": (identities, "load_identity"),
        "endpoint": (identities, "_load_server"),
    }.get(operation, (mcp, "_resolve_bindings"))
    original = getattr(module, name)
    barrier = asyncio.Barrier(2)

    async def synchronized(*args, **kwargs):
        result = await original(*args, **kwargs)
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return result

    monkeypatch.setattr(module, name, synchronized)
    headers = auth_headers(world.token)

    async def submit(index: int):
        if operation == "identity":
            return await auth_client.patch(
                f"{service}/identities/{identity['id']}", headers=headers,
                json={"name": f"新名称{index}", "version": 1},
            )
        if operation == "endpoint":
            return await auth_client.patch(service, headers=headers, json={
                "url": f"https://new{index}.example.test/mcp", "expected_endpoint_revision": 1,
                "confirm_endpoint_change": True,
            })
        return await auth_client.put(
            f"/api/agents/{targets[index]}/mcp-servers", headers=headers,
            json={"expected_revision": 0, "bindings": [
                {"mcp_server_id": sid, "identity_id": identity["id"]},
            ]},
        )

    responses = await asyncio.wait_for(asyncio.gather(submit(0), submit(1)), timeout=12)
    codes = [response.status_code for response in responses]
    assert sorted(codes) == [200, 409]
    winner = codes.index(200)
    async with SessionLocal() as session:
        if operation == "identity":
            row = await session.get(McpIdentity, identity["id"])
            assert (row.name, row.version) == (f"新名称{winner}", 2)
        elif operation == "endpoint":
            row = await session.get(McpServer, sid)
            assert (row.url, row.endpoint_revision) == (f"https://new{winner}.example.test/mcp", 2)
        else:
            for target in set(targets):
                expected = int(target == targets[winner])
                assert (await session.get(AgentProfile, target)).mcp_revision == expected
                assert len(await mcp.bindings_for_profile(session, target)) == expected


async def test_unknown_mcp_error_is_redacted(auth_client, monkeypatch, caplog):
    """含请求参数的未知异常不能回显，也不能穿透到服务器日志。"""
    world = await _setup(auth_client, "safe-errors")

    async def fail(*args, **kwargs):
        raise RuntimeError("Bearer " + TOKEN_A1)

    monkeypatch.setattr(mcp, "set_agent_mcp_bindings", fail)
    response = await auth_client.put(
        f"/api/agents/{world.agent['id']}/mcp-servers",
        json={"bindings": []}, headers=auth_headers(world.token),
    )
    assert response.status_code == 500
    assert "RuntimeError" in caplog.text
    problems = _secret_problems(response.text + caplog.text, TOKEN_A1)
    assert problems == []
