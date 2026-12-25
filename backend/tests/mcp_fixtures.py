"""MCP 身份相关用例共用的夹具（实施手册 §0.5）。

约定（与《工程实施手册》T01 第 2 条一致）：

* 归属用例**显式开启鉴权**并使用真实成员账号；不拿「鉴权关闭时的虚拟管理员」代替成员。
  复用 ``tests/conftest.py`` 的临时库重置，每个用户分开发送 ``Authorization`` 头。
* 成功路径用进程内 OpenAI 兼容内核（``openai-harness``，``selectable=False``）；
  模型请求由本地桩接管，本文件不碰任何真实模型。
* 拒绝路径用 ``custom-cli``（不依赖模型请求，也不会起真实子进程）。
* 假上游只记录「方法 / 目标 / 次数 / 身份标签」，**禁止记录原始请求头**：
  断言失败时只报标签与位置，不把原字符串打印出来。
* 令牌一律是随机合成值；用例输出只写 ``A1`` / ``A2`` / ``B1`` 这类标签。

标识命名（``§0.5``）：

* 用户：管理员 ``R``、普通用户 ``U`` / ``V``；
* 智能体：``U`` 拥有研究助手 ``P`` 与写作助手 ``Q``，``V`` 拥有 ``X``；
* 服务：``U`` 的旧共享服务 ``S``、手建 HTTP 身份服务 ``H``、模拟的独占 HTTP 服务 ``M``；
  ``V`` 有一个**同名但不同 id** 的 ``Mv``；
* 主体：``M`` 下有主体 ``A`` 与 ``B``；``A1`` / ``A2`` 同属 ``A``，``B1`` 属 ``B``；
* 项目：``A`` / ``B`` 唯一的私有项目分别是 ``PA`` / ``PB``，团队项目 ``G`` 对 ``A`` 可写、
  对 ``B`` 只读。

上面的编号只是用例代号；真实夹具一律使用格式合法的不同 id。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

from app.db import SessionLocal
from app.main import app
from app.models import McpServer, User
from app.settings import get_settings
from db_reset import reset_database

#: 用例里出现的角色标签（只用于断言输出，不进业务代码）。
LABEL_ADMIN = "R"
LABEL_USER = "U"
LABEL_OTHER = "V"


def auth_headers(token: str) -> dict[str, str]:
    """成员请求头：每个用户各自一份令牌。"""
    return {"Authorization": f"Bearer {token}"}


async def register_user(client: httpx.AsyncClient, username: str) -> dict:
    """注册一个普通成员并返回登录结果（``access_token`` 与 ``user``）。"""
    response = await client.post(
        "/api/auth/register",
        json={"username": username, "password": "Passw0rd!test"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def member_pair(client: httpx.AsyncClient) -> tuple[dict, dict]:
    """一个管理员 + 两个普通成员（首任注册者自动是管理员）。

    与 ``test_ownership.py`` 的 ``_member_pair`` 语义一致，只是用户名不同，
    避免同一份库里重名。
    """
    await register_user(client, "root-baseline")
    first = await register_user(client, "alice-baseline")
    second = await register_user(client, "bob-baseline")
    return first, second


async def create_gateway(client: httpx.AsyncClient, token: str, name: str = "测试网关") -> dict:
    """建一个测试网关（进程内内核的模型请求由本地桩接管，不需要真实可达）。"""
    response = await client.post(
        "/api/gateways",
        json={
            "name": name,
            "base_url": "https://gw.example.test/v1",
            "protocol": "openai",
            "auth_style": "bearer",
            "api_key": "sk-test-gateway-key",
            "selected_models": ["fake-model"],
        },
        headers=auth_headers(token),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def create_agent(
    client: httpx.AsyncClient,
    token: str,
    name: str,
    *,
    type_id: str = "custom-cli",
    **extra: Any,
) -> dict:
    """建一个智能体。默认用 ``custom-cli``（拒绝路径不需要模型）。"""
    payload: dict[str, Any] = {"name": name, "type_id": type_id}
    payload.update(extra)
    response = await client.post("/api/agents", json=payload, headers=auth_headers(token))
    assert response.status_code == 201, response.text
    return response.json()


async def create_harness_agent(
    client: httpx.AsyncClient, token: str, name: str
) -> dict:
    """建一个进程内 OpenAI 兼容内核的智能体（``openai-harness`` + 测试网关）。

    它的 ``selectable`` 为 False（不在「新建智能体」下拉里），但后端用例可以直接
    指定 ``type_id`` 使用 —— 成功路径要验的就是这条真实内核。
    """
    gateway = await create_gateway(client, token, f"{name} 网关")
    return await create_agent(
        client,
        token,
        name,
        type_id="openai-harness",
        gateway_id=gateway["id"],
        model="fake-model",
    )


async def create_legacy_server(
    client: httpx.AsyncClient,
    token: str,
    name: str,
    *,
    slug: str | None = None,
    transport: str = "stdio",
    command: str | None = "npx",
    url: str | None = None,
    env: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
) -> dict:
    """建一个**旧式共享** MCP 服务器（``auth_mode=shared`` 的既有形态）。"""
    payload: dict[str, Any] = {"name": name, "transport": transport}
    if slug:
        payload["slug"] = slug
    if transport == "stdio":
        payload["command"] = command
        payload["args"] = ["-y", "server"]
    else:
        payload["url"] = url or "https://tools.example.test/mcp"
    if env:
        payload["env"] = dict(env)
    if headers:
        payload["headers"] = dict(headers)
    response = await client.post("/api/mcp-servers", json=payload, headers=auth_headers(token))
    assert response.status_code == 201, response.text
    return response.json()


async def assign_mcp(
    client: httpx.AsyncClient, token: str, profile_id: str, mcp_ids: Iterable[str]
) -> httpx.Response:
    """用**旧接口**整表替换 MCP 分配（顺序即请求顺序）。"""
    return await client.put(
        f"/api/agents/{profile_id}/mcp-servers",
        json={"mcp_ids": list(mcp_ids)},
        headers=auth_headers(token),
    )


async def stored_server(mcp_id: str) -> McpServer | None:
    """在**独立会话**里读一行服务器（失败断言要用它确认回滚后的状态）。"""
    async with SessionLocal() as session:
        return await session.get(McpServer, mcp_id)


async def stored_env_cipher(mcp_id: str, key: str) -> str | None:
    """读某个环境变量键的**密文**（用于确认「留空＝保持原值」没改动密文）。"""
    async with SessionLocal() as session:
        row = await session.get(McpServer, mcp_id)
        if row is None:
            return None
        return (row.env_encrypted or {}).get(key)


async def builtin_rows(owner_id: str | None = None) -> list[McpServer]:
    """读某个用户名下的内置服务器行（按 ``builtin_key`` 排序）。"""
    statement = select(McpServer).where(
        McpServer.builtin_key.is_not(None), McpServer.deleted_at.is_(None)
    )
    if owner_id is None:
        statement = statement.where(McpServer.owner_id.is_(None))
    else:
        statement = statement.where(McpServer.owner_id == owner_id)
    async with SessionLocal() as session:
        rows = list((await session.execute(statement)).scalars().all())
    return sorted(rows, key=lambda row: str(row.builtin_key))


async def user_row(user_id: str) -> User | None:
    async with SessionLocal() as session:
        return await session.get(User, user_id)


# --- 假上游 -------------------------------------------------------------------


@dataclass(slots=True)
class UpstreamCall:
    """一次假上游请求的记录。

    只保留「方法 / 目标 / 身份标签」三样：**不保存原始请求头**，
    断言失败时也只报标签与位置。
    """

    method: str
    target: str
    label: str
    #: JSON-RPC 方法名（HTTP 层的 body 里取；REST 请求为空串）
    rpc: str = ""
    #: 只记录「有没有某个头」，**不记录头的原值**：
    #: ``auth``（带了 Authorization）/ ``session``（带了会话 id）/ ``proto``（带了协议版本）。
    flags: tuple[str, ...] = ()


@dataclass(slots=True)
class FakeMcpUpstream:
    """合成的上游：项目列表（REST）+ MCP（JSON-RPC over HTTP）。

    * ``GET /api/agent/v1/projects`` → ``projects``（JSON 数组）；
    * 其它路径按 JSON-RPC 方法分发：``initialize`` / ``notifications/initialized`` /
      ``tools/list`` / ``tools/call``。

    ``labels`` 是「令牌 → 身份标签」的映射（例如 ``{令牌: "A1"}``）；
    认不出来的令牌一律记成 ``匿名``。
    """

    labels: dict[str, str] = field(default_factory=dict)
    projects: list[dict[str, Any]] = field(default_factory=list)
    #: 按身份标签区分的项目列表（缺省回落到 ``projects``）；用于「同主体 / 异主体」场景。
    projects_by_label: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: 为 True 时，匿名（没带可识别令牌）请求在项目接口与 MCP 上都返回 401。
    require_auth: bool = False
    tools: list[dict[str, Any]] = field(default_factory=list)
    tool_text: str = "合成笔记正文"
    calls: list[UpstreamCall] = field(default_factory=list)
    #: 命中这些路径前缀的请求直接 500（用于「可选服务故障只告警」）。
    fail_paths: tuple[str, ...] = ()

    def label_for(self, request: httpx.Request) -> str:
        """从请求头里认出身份标签；**不保存也不回显原始头**。"""
        raw = ""
        for key, value in request.headers.items():
            if key.lower() == "authorization":
                raw = value
                break
        token = raw.strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        return self.labels.get(token, "匿名")

    @staticmethod
    def _flags(request: httpx.Request) -> tuple[str, ...]:
        """只记「有没有某个头」，不记原值。"""
        names = {key.lower() for key in request.headers.keys()}
        flags: list[str] = []
        if "authorization" in names:
            flags.append("auth")
        if "mcp-session-id" in names:
            flags.append("session")
        if "mcp-protocol-version" in names:
            flags.append("proto")
        return tuple(flags)

    def count(self, *, rpc: str = "", target: str = "") -> int:
        """统计请求次数（可按 JSON-RPC 方法 / 目标路径过滤）。"""
        return len(
            [
                call
                for call in self.calls
                if (not rpc or call.rpc == rpc) and (not target or target in call.target)
            ]
        )

    def calls_for(self, label: str) -> list[UpstreamCall]:
        return [call for call in self.calls if call.label == label]

    def transport(self) -> httpx.MockTransport:
        """给 ``httpx.AsyncClient`` 用的本地传输（不做任何真实 DNS 查询）。"""

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            label = self.label_for(request)
            flags = self._flags(request)
            if any(path.startswith(prefix) for prefix in self.fail_paths):
                self.calls.append(UpstreamCall(request.method, path, label, "", flags))
                return httpx.Response(500, json={"detail": "合成故障"})
            payload: dict[str, Any] = {}
            if request.content:
                try:
                    loaded = json.loads(request.content)
                    payload = loaded if isinstance(loaded, dict) else {}
                except json.JSONDecodeError:
                    payload = {}
            rpc = str(payload.get("method") or "")
            self.calls.append(UpstreamCall(request.method, path, label, rpc, flags))
            if self.require_auth and label == "匿名":
                return httpx.Response(401, json={"detail": "需要有效的 Bearer 令牌"})
            if path.endswith("/api/agent/v1/projects"):
                projects = self.projects_by_label.get(label, self.projects)
                return httpx.Response(200, json=projects)
            if rpc == "initialize":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": payload.get("id"),
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {},
                        },
                    },
                )
            if rpc == "notifications/initialized":
                return httpx.Response(202)
            if rpc == "tools/list":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": payload.get("id"),
                        "result": {"tools": self.tools},
                    },
                )
            if rpc == "tools/call":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": payload.get("id"),
                        "result": {"content": [{"type": "text", "text": self.tool_text}]},
                    },
                )
            return httpx.Response(202)

        return httpx.MockTransport(handler)


def default_tools() -> list[dict[str, Any]]:
    """一份最小的工具清单（形状与 MCP ``tools/list`` 一致）。"""
    return [
        {
            "name": "read_note",
            "description": "读一篇笔记",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        }
    ]


def default_projects() -> list[dict[str, Any]]:
    """一份最小的项目清单（合成数据，不含任何真实笔记）。"""
    return [
        {"id": "PA", "name": "研究私有库", "visibility": "agent_private", "access": "delete"},
        {"id": "G", "name": "团队库", "visibility": "workspace_shared", "access": "write"},
    ]


def random_token(prefix: str = "tok") -> str:
    """随机合成令牌；只在本轮用例里用，不落任何真实账号。"""
    return f"{prefix}-{os.urandom(12).hex()}"


# --- 独立身份服务（多身份形态的夹具）-------------------------------------------


async def make_identity_service(
    client: httpx.AsyncClient,
    token: str,
    name: str = "身份服务",
    *,
    slug: str = "identity-service",
    owner_id: str | None = None,
    url: str = "https://memora.example.test/mcp/agent",
    auth_schema: Mapping[str, Any] | None = None,
    binding_policy: str = "reusable",
    endpoint_revision: int = 1,
) -> dict:
    """建一个「独立身份」形态的 MCP 服务并直接落库。

    这种形态在旧库里还不存在（``auth_mode='identity'``），因此这里绕过接口，
    直接写库 —— 免得依赖尚未开放的 API（T09 才开放）。
    """
    from app.models import McpServer

    async with SessionLocal() as session:
        row = McpServer(
            id=f"mcp-{os.urandom(8).hex()}",
            name=name,
            slug=slug,
            source_kind="manual",
            transport="http",
            url=url,
            env_encrypted={},
            headers_encrypted={},
            enabled=True,
            available=True,
            owner_id=owner_id,
            auth_mode="identity",
            auth_schema=dict(auth_schema or {"kind": "http_bearer"}),
            binding_policy=binding_policy,
            endpoint_revision=endpoint_revision,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return {"id": row.id, "owner_id": row.owner_id, "url": row.url}


def identity_proof(subject: str = "PA", instance: str = "https://memora.example.test"):
    """一份核验结论（合成数据）。"""
    from app.runtime.mcp_identities import IdentityProof, IdentityProject

    return IdentityProof(
        instance_key=instance,
        subject_key=subject,
        endpoint_revision=1,
        verified_at=datetime.now(timezone.utc),
        projects=(
            IdentityProject(
                id=subject, name="研究私有库", visibility="agent_private", access="delete"
            ),
        ),
    )


def identity_verifier(subject: str = "PA", instance: str = "https://memora.example.test"):
    """一个只认固定主体的核验器替身。"""

    async def verify(**_kwargs):
        return identity_proof(subject, instance)

    return verify


def counting_verifier(subject: str = "PA", instance: str = "https://memora.example.test"):
    """带计数器的核验器替身：记录每次核验用的端点与主体。"""
    calls: list[dict[str, Any]] = []

    async def verify(**kwargs):
        calls.append(
            {
                "endpoint": kwargs.get("endpoint"),
                "instance_key": kwargs.get("instance_key"),
                "endpoint_revision": kwargs.get("endpoint_revision"),
            }
        )
        return identity_proof(subject, instance)

    verify.calls = calls  # type: ignore[attr-defined]
    return verify


# --- pytest 夹具 --------------------------------------------------------------


@pytest_asyncio.fixture
async def auth_client(monkeypatch):
    """开启鉴权的测试客户端：每个用户各自带令牌，库每次都重置。

    ``registration_open`` 也一并打开：宿主机可能把注册关掉（例如桌面壳的环境变量），
    用例不该依赖外部环境 —— 显式写清楚。
    """
    monkeypatch.setattr(get_settings(), "auth_enabled", True)
    monkeypatch.setattr(get_settings(), "registration_open", True)
    await reset_database()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client
