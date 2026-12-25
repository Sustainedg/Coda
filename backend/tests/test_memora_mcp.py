"""T12 · Memora 内置 HTTP 服务与主体核验。

对照《工程实施手册》§12.2 / §12.3：

* **配置**：首配校验地址路径与格式（只接受根路径的 ``/mcp/agent``）、待配置阶段
  不得录入秘密、内置项改名不重算标识、重复播种 / 停用 / 换址不丢用户配置；
* **核验器**：只发一次 ``GET {origin}/api/agent/v1/projects``、只带 Bearer 与
  ``Accept: application/json``、拒绝重定向、总超时 10 秒、1 MiB 上限、精确 MIME、
  严格字段类型；失败消息不带上游正文或秘密；
* **双链路**：一条直接测验证函数，另一条走真实 ``HttpConnection`` / ``McpPool``
  跑握手 → 列工具 → ``tools/call list_projects``；两边模拟同一私有项目，并注入
  「REST 成功 ≠ MCP 成功」的反例；两条链路不共用登录态；
* **身份与主体**：A2 同主体可补录并激活、B1 异主体被拒、A2 另建身份冲突、
  项目可见性更新、显式重验发现主体变化时停用并清密文、零请求发给被拒目标。

断言输出只出现角色标签（A1 / A2 / B1）；令牌是随机合成值。
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlmodel import select

from app.agents import get_agent
from app.agents.base import AgentContext
from app.agents.builtin.harness_mcp import HttpConnection, McpError as HarnessMcpError, McpPool
from app.agents.mcp import McpServerSpec
from app.db import SessionLocal
from app.models import AgentMcpServer, AgentProfile, McpIdentity, McpServer
from app.runtime import mcp as mcp_service
from app.runtime import mcp_execution
from app.runtime import mcp_identities as identities
from app.runtime import memora_verifier
from app.runtime.mcp_common import McpError
from app.runtime.memora_verifier import (
    MAX_BODY_BYTES,
    MemoraProjectsVerifier,
)
from app.settings import get_settings
from mcp_fixtures import (
    FakeMcpUpstream,
    auth_client,
    auth_headers,
    create_harness_agent,
    default_projects,
    random_token,
    register_user,
)

MEMORA_HOST = "memora.example.test"
ORIGIN = f"https://{MEMORA_HOST}"
SERVICE_URL = f"{ORIGIN}/mcp/agent"
PROJECTS_PATH = "/api/agent/v1/projects"

TOKEN_A1 = random_token("a1")
TOKEN_A2 = random_token("a2")
TOKEN_B1 = random_token("b1")
SYNTHETIC_SECRET = "synthetic-memora-secret"

#: 主体 B 的项目清单（与主体 A 的私有项目不同，团队库权限只读）。
SUBJECT_B_PROJECTS: list[dict[str, Any]] = [
    {"id": "PB", "name": "B 的私有库", "visibility": "agent_private", "access": "delete"},
    {"id": "G", "name": "团队库", "visibility": "workspace_shared", "access": "read"},
]


# --- 夹具与辅助 -----------------------------------------------------------------


def _list_projects_tool() -> list[dict[str, Any]]:
    return [
        {
            "name": "list_projects",
            "description": "列出当前身份可见的项目",
            "inputSchema": {"type": "object", "properties": {}},
        }
    ]


def _mock_verifier(
    *,
    projects: Any = None,
    headers: dict[str, str] | None = None,
    status_code: int = 200,
    raw: bytes | None = None,
    stream: Any = None,
    follow_redirects: bool = False,
    on_request: Any = None,
    clients: list[httpx.AsyncClient] | None = None,
) -> MemoraProjectsVerifier:
    """用本地模拟传输拼一个核验器；记录建过的客户端以便断言关闭。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if on_request is not None:
            on_request(request)
        response_headers = (
            {"content-type": "application/json"} if headers is None else headers
        )
        if stream is not None:
            return httpx.Response(
                status_code,
                headers=response_headers,
                stream=stream,
            )
        if raw is not None:
            return httpx.Response(
                status_code,
                headers=response_headers,
                content=raw,
            )
        return httpx.Response(
            status_code,
            headers=response_headers,
            json=default_projects() if projects is None else projects,
        )

    def factory() -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=follow_redirects,
            timeout=5,
        )
        if clients is not None:
            clients.append(client)
        return client

    return MemoraProjectsVerifier(client_factory=factory)


def _upstream(*, require_auth: bool = False) -> FakeMcpUpstream:
    return FakeMcpUpstream(
        labels={TOKEN_A1: "A1", TOKEN_A2: "A2", TOKEN_B1: "B1"},
        projects=default_projects(),
        tools=_list_projects_tool(),
        tool_text=json.dumps(default_projects(), ensure_ascii=False),
        require_auth=require_auth,
    )


def _install_verifier(monkeypatch: pytest.MonkeyPatch, upstream: FakeMcpUpstream) -> None:
    """把 API 的核验器入口换成「真实 MemoraProjectsVerifier + 本地模拟传输」。"""

    def fake_verifier_for(server: McpServer):
        return MemoraProjectsVerifier(
            client_factory=lambda: httpx.AsyncClient(transport=upstream.transport())
        )

    monkeypatch.setattr(identities, "verifier_for", fake_verifier_for)


async def _memora_row(client: httpx.AsyncClient, token: str) -> dict[str, Any]:
    response = await client.get("/api/mcp-servers", headers=auth_headers(token))
    assert response.status_code == 200, response.text
    items = [item for item in response.json()["items"] if item["builtin_key"] == "memora"]
    assert len(items) == 1
    return items[0]


async def _configure_memora(
    client: httpx.AsyncClient,
    token: str,
    mcp_id: str,
    *,
    url: str = SERVICE_URL,
    enabled: bool = True,
) -> httpx.Response:
    return await client.patch(
        f"/api/mcp-servers/{mcp_id}",
        json={"url": url, "enabled": enabled},
        headers=auth_headers(token),
    )


async def _ready_memora(
    client: httpx.AsyncClient, username: str
) -> tuple[str, str, dict[str, Any]]:
    """注册用户并把 Memora 配好地址 + 启用，返回 ``(access_token, owner_id, row)``。"""
    user = await register_user(client, username)
    token = user["access_token"]
    owner_id = user["user"]["id"]
    row = await _memora_row(client, token)
    response = await _configure_memora(client, token, row["id"])
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["available"] is True and updated["enabled"] is True
    return token, owner_id, updated


async def _stored_row(mcp_id: str) -> McpServer:
    async with SessionLocal() as session:
        row = await session.get(McpServer, mcp_id)
        assert row is not None
        return row


async def _create_identity(
    client: httpx.AsyncClient,
    token: str,
    mcp_id: str,
    *,
    name: str = "研究助手",
    label: str = "首枚凭据",
    secret: str = TOKEN_A1,
    expected_revision: int = 1,
) -> httpx.Response:
    return await client.post(
        f"/api/mcp-servers/{mcp_id}/identities",
        json={
            "name": name,
            "label": label,
            "token": secret,
            "expected_endpoint_revision": expected_revision,
        },
        headers=auth_headers(token),
    )


async def _add_credential(
    client: httpx.AsyncClient,
    token: str,
    mcp_id: str,
    identity_id: str,
    *,
    version: int,
    label: str,
    secret: str,
) -> httpx.Response:
    return await client.post(
        f"/api/mcp-servers/{mcp_id}/identities/{identity_id}/credentials",
        json={"version": version, "label": label, "token": secret},
        headers=auth_headers(token),
    )


async def _credentials(
    client: httpx.AsyncClient, token: str, mcp_id: str, identity_id: str
) -> dict[str, Any]:
    response = await client.get(
        f"/api/mcp-servers/{mcp_id}/identities/{identity_id}/credentials",
        headers=auth_headers(token),
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _verify(
    client: httpx.AsyncClient,
    token: str,
    mcp_id: str,
    identity_id: str,
    version: int,
) -> httpx.Response:
    return await client.post(
        f"/api/mcp-servers/{mcp_id}/identities/{identity_id}/verify",
        json={"version": version},
        headers=auth_headers(token),
    )


def _no_secret(payload: Any, *secrets: str) -> list[str]:
    """检查响应里有没有泄露，只返回位置标签（失败时不打印明文）。"""
    text = payload if isinstance(payload, str) else repr(payload)
    problems: list[str] = []
    for index, secret in enumerate(secrets):
        if secret and secret in text:
            problems.append(f"令牌#{index}")
    if "Bearer" in text:
        problems.append("Bearer 头")
    if "secret_encrypted" in text:
        problems.append("密文")
    return problems


# --- 核验器：直接测验证函数 ----------------------------------------------------------------


async def test_verifier_sends_one_request_and_returns_proof():
    """只发一次 GET、只带 Bearer 与 Accept，用私有项目 id 作主体依据。"""
    seen: list[dict[str, Any]] = []

    def on_request(request: httpx.Request) -> None:
        names = {key.lower() for key in request.headers.keys()}
        seen.append(
            {
                "method": request.method,
                "host": request.url.host,
                "path": request.url.path,
                "query": request.url.query.decode("ascii"),
                "auth_ok": request.headers.get("authorization")
                == f"Bearer {TOKEN_A1}",
                "accept": request.headers.get("accept"),
                "cookie": "cookie" in names,
                "session": "mcp-session-id" in names,
                "proto": "mcp-protocol-version" in names,
            }
        )

    verifier = _mock_verifier(on_request=on_request)
    proof = await verifier(
        endpoint=SERVICE_URL,
        secret=TOKEN_A1,
        instance_key=ORIGIN,
        endpoint_revision=3,
    )

    assert len(seen) == 1
    record = seen[0]
    assert record["method"] == "GET"
    assert record["host"] == MEMORA_HOST
    assert record["path"] == PROJECTS_PATH
    assert record["query"] == ""
    assert record["auth_ok"] is True
    assert record["accept"] == "application/json"
    assert record["cookie"] is False
    assert record["session"] is False
    assert record["proto"] is False

    assert proof.instance_key == ORIGIN
    assert proof.subject_key == "PA"
    assert proof.endpoint_revision == 3
    assert proof.verified_at.tzinfo is not None
    assert [project.id for project in proof.projects] == ["PA", "G"]
    private, shared = proof.projects
    assert (private.name, private.visibility, private.access) == (
        "研究私有库",
        "agent_private",
        "delete",
    )
    assert (shared.name, shared.visibility, shared.access) == (
        "团队库",
        "workspace_shared",
        "write",
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        f"{ORIGIN}/wrong",
        f"{ORIGIN}/mcp/agent/extra",
        f"{ORIGIN}/mcp/agent///",
        f"{ORIGIN}/mcp%2fagent",
        f"{ORIGIN}/%6dcp/agent",
        f"{ORIGIN}/mcp/./agent",
        f"http://{MEMORA_HOST}/mcp/agent",
        "https://user:pw@memora.example.test/mcp/agent",
        f"{SERVICE_URL}?x=1",
        f"{SERVICE_URL}#frag",
        "",
    ],
)
async def test_verifier_rejects_wrong_endpoint_without_sending(endpoint: str):
    """错误路径 / 编码混淆 / userinfo / query / fragment 都在请求前被拒。"""
    calls: list[str] = []

    def on_request(request: httpx.Request) -> None:
        calls.append(request.url.path)

    verifier = _mock_verifier(on_request=on_request)
    with pytest.raises(McpError) as excinfo:
        await verifier(
            endpoint=endpoint,
            secret=TOKEN_A1,
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    assert excinfo.value.status_code == 422
    assert calls == []
    assert TOKEN_A1 not in str(excinfo.value)


@pytest.mark.parametrize(
    ("body", "expected_status"),
    [
        (b"not-json", 502),
        (b'{"projects": []}', 502),
        ([], 422),
        (
            [
                {
                    "id": "G",
                    "name": "团队库",
                    "visibility": "workspace_shared",
                    "access": "write",
                }
            ],
            422,
        ),
        (
            [
                {"id": "PA", "name": "私有一", "visibility": "agent_private", "access": "read"},
                {"id": "PB", "name": "私有二", "visibility": "agent_private", "access": "read"},
            ],
            422,
        ),
        (
            [
                {"id": "PA", "name": "私有库", "visibility": "agent_private", "access": "delete"},
                {"id": "PA", "name": "重复", "visibility": "workspace_shared", "access": "read"},
            ],
            502,
        ),
        ([{"id": "", "name": "缺 ID", "visibility": "agent_private", "access": "read"}], 502),
        ([{"id": 123, "name": "数字 ID", "visibility": "agent_private", "access": "read"}], 502),
        ([{"id": True, "name": "布尔 ID", "visibility": "agent_private", "access": "read"}], 502),
        ([{"id": "PA", "name": "", "visibility": "agent_private", "access": "read"}], 502),
        ([{"id": "PA", "name": ["x"], "visibility": "agent_private", "access": "read"}], 502),
        (
            [
                {
                    "id": "PA",
                    "name": "私有库",
                    "visibility": "agent_private",
                    "access": "admin",
                }
            ],
            502,
        ),
        (
            [
                {
                    "id": "PA",
                    "name": "私有库",
                    "visibility": "public",
                    "access": "read",
                }
            ],
            502,
        ),
    ],
)
async def test_verifier_rejects_bad_project_payloads(body: Any, expected_status: int):
    """私有项目缺失 / 重复、重复 ID、字段类型不符、非法权限取值都要明确失败。"""
    if isinstance(body, bytes):
        verifier = _mock_verifier(raw=body)
    else:
        verifier = _mock_verifier(projects=body)
    with pytest.raises(McpError) as excinfo:
        await verifier(
            endpoint=SERVICE_URL,
            secret=TOKEN_A1,
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    assert excinfo.value.status_code == expected_status
    assert TOKEN_A1 not in str(excinfo.value)


async def test_verifier_accepts_json_with_charset_and_whitespace():
    """合法的 ``application/json; charset=utf-8`` 与 JSON 前后空白要接受。"""
    body = b"  \n" + json.dumps(default_projects()).encode("utf-8") + b"\n  "
    verifier = _mock_verifier(
        raw=body, headers={"content-type": "application/json; charset=utf-8"}
    )
    proof = await verifier(
        endpoint=SERVICE_URL,
        secret=TOKEN_A1,
        instance_key=ORIGIN,
        endpoint_revision=1,
    )
    assert proof.subject_key == "PA"


@pytest.mark.parametrize(
    "content_type",
    [
        "",
        "text/html",
        "application/jsonp",
        "application/json-patch+json",
        "application/json, text/plain",
    ],
)
async def test_verifier_rejects_wrong_mime_types(content_type: str):
    """近似 JSON 类型（jsonp / json-patch）不能混过 MIME 校验。"""
    headers = {"content-type": content_type} if content_type else {}
    verifier = _mock_verifier(
        raw=json.dumps(default_projects()).encode("utf-8"), headers=headers
    )
    with pytest.raises(McpError) as excinfo:
        await verifier(
            endpoint=SERVICE_URL,
            secret=TOKEN_A1,
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    assert excinfo.value.status_code == 502
    assert "不是 JSON" in str(excinfo.value)


@pytest.mark.parametrize(("status", "expected"), [(401, 422), (403, 422), (500, 502), (204, 502)])
async def test_verifier_maps_http_statuses(status: int, expected: int):
    """401 / 403 提示核对令牌；其余非 200 一律 502，不回显上游正文。"""
    marker = "synthetic-upstream-body-marker"
    verifier = _mock_verifier(status_code=status, projects={"detail": marker})
    with pytest.raises(McpError) as excinfo:
        await verifier(
            endpoint=SERVICE_URL,
            secret=TOKEN_A1,
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    assert excinfo.value.status_code == expected
    assert marker not in str(excinfo.value)
    assert TOKEN_A1 not in str(excinfo.value)


async def test_verifier_rejects_malicious_redirect_without_contacting_target():
    """3xx + 恶意 Location：不跟随重定向，被拒目标收到请求数为 0。"""
    hosts: Counter[str] = Counter()

    def handler(request: httpx.Request) -> httpx.Response:
        hosts[request.url.host] += 1
        return httpx.Response(
            302, headers={"Location": "https://attacker.example.test/steal"}
        )

    verifier = MemoraProjectsVerifier(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(McpError) as excinfo:
        await verifier(
            endpoint=SERVICE_URL,
            secret=TOKEN_A1,
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    assert excinfo.value.status_code == 502
    assert hosts[MEMORA_HOST] == 1
    assert hosts["attacker.example.test"] == 0


async def test_verifier_body_limit_boundary():
    """恰好 1 MiB 接受；多 1 字节中止。"""
    base = json.dumps(
        [
            {
                "id": "PA",
                "name": "研究私有库",
                "visibility": "agent_private",
                "access": "delete",
            }
        ],
        ensure_ascii=False,
    ).encode("utf-8")
    pad = MAX_BODY_BYTES - len(base)
    exact = b" " * (pad // 2) + base + b" " * (pad - pad // 2)
    assert len(exact) == MAX_BODY_BYTES

    ok = _mock_verifier(raw=exact)
    proof = await ok(
        endpoint=SERVICE_URL,
        secret=TOKEN_A1,
        instance_key=ORIGIN,
        endpoint_revision=1,
    )
    assert proof.subject_key == "PA"

    over_calls: list[str] = []

    def on_request(request: httpx.Request) -> None:
        over_calls.append(request.url.path)

    too_big = _mock_verifier(raw=exact + b" ", on_request=on_request)
    with pytest.raises(McpError) as excinfo:
        await too_big(
            endpoint=SERVICE_URL,
            secret=TOKEN_A1,
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    assert excinfo.value.status_code == 502
    assert "过大" in str(excinfo.value)
    assert len(over_calls) == 1


class _SlowBody(httpx.AsyncByteStream):
    """慢速分片响应：单次 socket 读写不超时，但整次操作会超时。"""

    def __init__(self, delay: float = 0.4) -> None:
        self._delay = delay

    async def __aiter__(self):
        yield b"["
        await asyncio.sleep(self._delay)
        yield b"]"


class _BlockingBody(httpx.AsyncByteStream):
    """一直等到释放信号的响应体，用于验证取消会中断并关闭客户端。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __aiter__(self):
        self.started.set()
        await self.release.wait()
        yield b"[]"


async def test_verifier_total_timeout_maps_to_504_and_closes_client(
    monkeypatch: pytest.MonkeyPatch,
):
    """总超时限制整次操作（含慢速分片），超时映射 504 并关闭客户端。"""
    monkeypatch.setattr(memora_verifier, "TIMEOUT_SECONDS", 0.05)
    clients: list[httpx.AsyncClient] = []
    verifier = _mock_verifier(stream=_SlowBody(delay=1.0), clients=clients)
    started = time.monotonic()
    with pytest.raises(McpError) as excinfo:
        await verifier(
            endpoint=SERVICE_URL,
            secret=TOKEN_A1,
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    elapsed = time.monotonic() - started
    assert excinfo.value.status_code == 504
    assert "超时" in str(excinfo.value)
    assert elapsed < 0.8, "总超时必须生效，不能等慢速分片读完"
    assert clients and all(client.is_closed for client in clients)


async def test_verifier_cancellation_interrupts_and_closes_client():
    """取消必须中断请求、关闭客户端并原样向上传播 CancelledError。"""
    body = _BlockingBody()
    clients: list[httpx.AsyncClient] = []
    calls: list[str] = []

    def on_request(request: httpx.Request) -> None:
        calls.append(request.url.path)

    verifier = _mock_verifier(stream=body, on_request=on_request, clients=clients)
    task = asyncio.create_task(
        verifier(
            endpoint=SERVICE_URL,
            secret=TOKEN_A1,
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    )
    await asyncio.wait_for(body.started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(calls) == 1
    assert clients and all(client.is_closed for client in clients)


async def test_verifier_egress_policy_blocks_before_request(monkeypatch: pytest.MonkeyPatch):
    """出口阻断 / 白名单不含主机时，在建立客户端之前就拒绝（目标请求数为 0）。"""
    created: list[httpx.AsyncClient] = []

    def factory() -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200)))
        created.append(client)
        return client

    verifier = MemoraProjectsVerifier(client_factory=factory)

    monkeypatch.setattr(get_settings(), "egress_mode", "block")
    with pytest.raises(McpError) as blocked:
        await verifier(
            endpoint=SERVICE_URL,
            secret=TOKEN_A1,
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    assert blocked.value.status_code == 422
    assert "阻断" in str(blocked.value)
    assert created == []

    monkeypatch.setattr(get_settings(), "egress_mode", "allowlist")
    monkeypatch.setattr(get_settings(), "egress_allowed_hosts", "allowed.example.test")
    with pytest.raises(McpError) as denied:
        await verifier(
            endpoint=SERVICE_URL,
            secret=TOKEN_A1,
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    assert denied.value.status_code == 422
    assert "白名单" in str(denied.value)
    assert created == []

    # 白名单命中时正常走过滤传输层并成功。
    monkeypatch.setattr(get_settings(), "egress_allowed_hosts", MEMORA_HOST)
    upstream = _upstream()
    allowed = MemoraProjectsVerifier(
        client_factory=lambda: httpx.AsyncClient(transport=upstream.transport())
    )
    proof = await allowed(
        endpoint=SERVICE_URL,
        secret=TOKEN_A1,
        instance_key=ORIGIN,
        endpoint_revision=1,
    )
    assert proof.subject_key == "PA"
    assert upstream.count(target=PROJECTS_PATH) == 1


# --- 双链路：验证函数与真实 MCP 连接互不替代 ---------------------------------------------------------------


async def test_verifier_and_real_mcp_connection_list_same_projects(tmp_path):
    """直接核验与真实 HttpConnection / McpPool 都看到同一个私有项目；两条链路不共用会话。"""
    upstream = _upstream()
    verifier = MemoraProjectsVerifier(
        client_factory=lambda: httpx.AsyncClient(transport=upstream.transport())
    )
    proof = await verifier(
        endpoint=SERVICE_URL,
        secret=TOKEN_A1,
        instance_key=ORIGIN,
        endpoint_revision=1,
    )
    assert proof.subject_key == "PA"

    spec = McpServerSpec(
        name="Memora",
        slug="memora",
        transport="http",
        url=SERVICE_URL,
        headers={"Authorization": f"Bearer {TOKEN_A1}"},
        required=True,
    )
    ctx = AgentContext(
        agent_id="agent-memora",
        agent_name="研究助手",
        workspace_dir=str(tmp_path),
        mcp_servers=[spec],
    )
    pool = McpPool(
        ctx,
        connect_timeout=5,
        call_timeout=5,
        client_factory=lambda: httpx.AsyncClient(transport=upstream.transport()),
    )
    try:
        warnings = await pool.connect_all()
        assert warnings == []
        tool_names = {item["function"]["name"] for item in pool.tool_specs()}
        assert "mcp__memora__list_projects" in tool_names
        result = await pool.call("mcp__memora__list_projects", {})
        assert result.is_error is False
        assert "PA" in result.text and "研究私有库" in result.text
    finally:
        await pool.close()

    rest_calls = [call for call in upstream.calls if call.target == PROJECTS_PATH]
    mcp_calls = [call for call in upstream.calls if call.target == "/mcp/agent"]
    assert len(rest_calls) == 1
    # REST 请求只带 Authorization：没有 MCP 会话头 / 协议头，说明两条链路不共用登录态。
    assert rest_calls[0].flags == ("auth",)
    assert rest_calls[0].rpc == ""
    assert rest_calls[0].label == "A1"
    # 真实 MCP 链路跑完握手 → 通知 → 列工具 → 调 list_projects。
    assert [call.rpc for call in mcp_calls] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]
    assert {call.label for call in mcp_calls} == {"A1"}
    assert all("auth" in call.flags for call in mcp_calls)


async def test_rest_success_does_not_imply_mcp_success(tmp_path):
    """反例：REST 项目接口成功但 MCP 不可用时，身份核验通过也拿不到工具；
    REST 失败而 MCP 可用时，工具链仍然独立成立。"""
    rest_ok_mcp_down = httpx.MockTransport(
        lambda request: (
            httpx.Response(200, json=default_projects())
            if request.url.path == PROJECTS_PATH
            else httpx.Response(502, json={"detail": "MCP unavailable"})
        )
    )
    verifier = MemoraProjectsVerifier(
        client_factory=lambda: httpx.AsyncClient(transport=rest_ok_mcp_down)
    )
    proof = await verifier(
        endpoint=SERVICE_URL,
        secret=TOKEN_A1,
        instance_key=ORIGIN,
        endpoint_revision=1,
    )
    assert proof.subject_key == "PA"

    spec = McpServerSpec(
        name="Memora",
        slug="memora",
        transport="http",
        url=SERVICE_URL,
        headers={"Authorization": f"Bearer {TOKEN_A1}"},
        required=True,
    )
    ctx = AgentContext(
        agent_id="agent-memora",
        agent_name="研究助手",
        workspace_dir=str(tmp_path),
        mcp_servers=[spec],
    )
    pool = McpPool(
        ctx,
        connect_timeout=2,
        call_timeout=2,
        client_factory=lambda: httpx.AsyncClient(transport=rest_ok_mcp_down),
    )
    with pytest.raises(HarnessMcpError):
        await pool.connect_all()
    await pool.close()
    assert pool.tool_specs() == []

    # 反向：REST 挂了，但 MCP 连接与工具照常可用（REST 与 MCP 互不代替）。
    upstream = _upstream()
    mcp_handler = upstream.transport().handler

    def mixed(request: httpx.Request) -> httpx.Response:
        if request.url.path == PROJECTS_PATH:
            return httpx.Response(500, json={"detail": "REST down"})
        return mcp_handler(request)

    rest_down = httpx.MockTransport(mixed)
    bad_verifier = MemoraProjectsVerifier(
        client_factory=lambda: httpx.AsyncClient(transport=rest_down)
    )
    with pytest.raises(McpError) as excinfo:
        await bad_verifier(
            endpoint=SERVICE_URL,
            secret=TOKEN_A1,
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    assert excinfo.value.status_code == 502

    upstream_down = FakeMcpUpstream(
        labels={TOKEN_A1: "A1"},
        projects=default_projects(),
        tools=_list_projects_tool(),
        tool_text=json.dumps(default_projects(), ensure_ascii=False),
    )
    handler = upstream_down.transport().handler

    def rest_fails_mcp_ok(request: httpx.Request) -> httpx.Response:
        if request.url.path == PROJECTS_PATH:
            return httpx.Response(500, json={"detail": "REST down"})
        return handler(request)

    transport = httpx.MockTransport(rest_fails_mcp_ok)
    pool2 = McpPool(
        ctx,
        connect_timeout=2,
        call_timeout=2,
        client_factory=lambda: httpx.AsyncClient(transport=transport),
    )
    try:
        assert await pool2.connect_all() == []
        result = await pool2.call("mcp__memora__list_projects", {})
        assert result.is_error is False
        assert "PA" in result.text
    finally:
        await pool2.close()


async def test_anonymous_requests_are_rejected_on_both_chains(tmp_path):
    """匿名（无有效令牌）请求在 REST 核验与 MCP 连接上都被上游拒绝。"""
    upstream = _upstream(require_auth=True)
    verifier = MemoraProjectsVerifier(
        client_factory=lambda: httpx.AsyncClient(transport=upstream.transport())
    )
    with pytest.raises(McpError) as excinfo:
        await verifier(
            endpoint=SERVICE_URL,
            secret="",
            instance_key=ORIGIN,
            endpoint_revision=1,
        )
    assert excinfo.value.status_code == 422
    assert "拒绝了这个令牌" in str(excinfo.value)
    assert upstream.calls[0].label == "匿名"

    spec = McpServerSpec(
        name="Memora",
        slug="memora",
        transport="http",
        url=SERVICE_URL,
    )
    ctx = AgentContext(
        agent_id="agent-memora",
        agent_name="研究助手",
        workspace_dir=str(tmp_path),
    )
    anonymous = HttpConnection(
        spec, ctx, client=httpx.AsyncClient(transport=upstream.transport())
    )
    with pytest.raises(HarnessMcpError):
        await anonymous.connect(2)
    await anonymous.close()
    assert upstream.calls[-1].label == "匿名"

    authorized = HttpConnection(
        McpServerSpec(
            name="Memora",
            slug="memora",
            transport="http",
            url=SERVICE_URL,
            headers={"Authorization": f"Bearer {TOKEN_A1}"},
        ),
        ctx,
        client=httpx.AsyncClient(transport=upstream.transport()),
    )
    await authorized.connect(2)
    await authorized.close()
    assert upstream.calls[-1].label == "A1"


async def test_memora_verified_identity_materializes_through_prepare_mcp_home(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    """§12.1.4：只在测试里用已核验数据直插绑定，走真实 T07 物化路径。

    验证物化结果带着 Memora 地址与当前激活凭据的 Bearer 头；激活 A2 后新一轮
    物化自动切换为新令牌，旧令牌不再发往上游。
    """
    upstream = _upstream()
    _install_verifier(monkeypatch, upstream)
    token, _owner_id, row = await _ready_memora(
        auth_client, "memora-t07-materialize"
    )
    mcp_id = row["id"]

    created = await _create_identity(auth_client, token, mcp_id)
    assert created.status_code == 201, created.text
    identity = created.json()
    identity_id = identity["id"]

    added = await _add_credential(
        auth_client,
        token,
        mcp_id,
        identity_id,
        version=identity["version"],
        label="备用钥匙",
        secret=TOKEN_A2,
    )
    assert added.status_code == 201, added.text
    version = added.json()["version"]
    standby_id = next(
        item["id"]
        for item in (await _credentials(auth_client, token, mcp_id, identity_id))["items"]
        if item["status"] == "standby"
    )

    agent = await create_harness_agent(auth_client, token, "物化验证智能体")
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        assert profile.memory_enabled is False
        assert profile.owner_id
        # 测试专用：T13 之前 API 不允许新增知识库绑定，这里直接用已核验数据落绑定。
        session.add(
            AgentMcpServer(
                agent_profile_id=profile.id,
                mcp_server_id=mcp_id,
                position=0,
                identity_id=identity_id,
                exclusive=True,
            )
        )
        profile.mcp_revision = int(profile.mcp_revision or 0) + 1
        session.add(profile)
        await session.commit()
        profile_id = profile.id
        owner_id = profile.owner_id

    async def materialize(
        workspace: Path, home: Path
    ) -> tuple[list[str], AgentContext, list[dict[str, Any]]]:
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, profile_id)
            assert profile is not None
            scope = mcp_execution.build_scope(
                owner_id=owner_id,
                profile_id=profile_id,
                scenario=mcp_execution.McpScenario.CHAT,
            )
            ctx = AgentContext(
                agent_id=profile_id,
                agent_name=profile.name,
                workspace_dir=str(workspace),
                home_dir=str(home),
            )
            warnings = await mcp_service.prepare_mcp_home(
                session,
                get_agent(profile.type_id),
                profile,
                None,
                ctx,
                scope=scope,
            )
        manifest = json.loads((home / "mcp-servers.json").read_text(encoding="utf-8"))
        return warnings, ctx, manifest

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    first_home = tmp_path / "home-a1"
    warnings, ctx, manifest = await materialize(workspace, first_home)
    assert warnings == []
    assert len(ctx.mcp_servers) == 1
    spec = ctx.mcp_servers[0]
    assert spec.slug == "memora"
    assert spec.transport == "http"
    assert spec.url == SERVICE_URL
    assert spec.headers == {"Authorization": f"Bearer {TOKEN_A1}"}
    assert spec.required is True
    # 进程内内核的落盘清单只写名字 / 标识 / 传输方式，地址与秘密留在 ctx 里按轮注入。
    assert manifest == [{"name": "Memora", "slug": "memora", "transport": "http"}]
    assert _no_secret(
        (first_home / "mcp-servers.json").read_text(encoding="utf-8"), TOKEN_A1
    ) == []

    pool = McpPool(
        ctx,
        connect_timeout=5,
        call_timeout=5,
        client_factory=lambda: httpx.AsyncClient(transport=upstream.transport()),
    )
    try:
        assert await pool.connect_all() == []
        result = await pool.call("mcp__memora__list_projects", {})
        assert result.is_error is False
        assert "PA" in result.text
    finally:
        await pool.close()
    assert {
        call.label for call in upstream.calls if call.target == "/mcp/agent"
    } == {"A1"}
    calls_after_first = len(upstream.calls)

    activated = await auth_client.post(
        f"/api/mcp-servers/{mcp_id}/identities/{identity_id}/credentials/{standby_id}/activate",
        json={"version": version},
        headers=auth_headers(token),
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["active_credential"]["label"] == "备用钥匙"

    second_home = tmp_path / "home-a2"
    warnings2, ctx2, _manifest2 = await materialize(workspace, second_home)
    assert warnings2 == []
    spec2 = ctx2.mcp_servers[0]
    assert spec2.url == SERVICE_URL
    assert spec2.headers == {"Authorization": f"Bearer {TOKEN_A2}"}
    pool2 = McpPool(
        ctx2,
        connect_timeout=5,
        call_timeout=5,
        client_factory=lambda: httpx.AsyncClient(transport=upstream.transport()),
    )
    try:
        assert await pool2.connect_all() == []
        result2 = await pool2.call("mcp__memora__list_projects", {})
        assert result2.is_error is False
        assert "PA" in result2.text
    finally:
        await pool2.close()
    second_round = upstream.calls[calls_after_first:]
    assert {
        call.label for call in second_round if call.target == "/mcp/agent"
    } == {"A2"}
    assert all(call.label != "A1" for call in second_round)


# --- API：首次配置与内置编辑限制 ------------------------------------------------------------------


async def test_memora_first_config_validates_endpoint_and_builtin_edits(
    auth_client: httpx.AsyncClient,
):
    """首配：路径约定 / 待配置禁止秘密 / 启用顺序 / 内置字段保护与 slug 稳定。"""
    user = await register_user(auth_client, "memora-first-config")
    token = user["access_token"]
    row = await _memora_row(auth_client, token)
    mcp_id = row["id"]

    assert not (row.get("url") or "")
    assert row["enabled"] is False and row["available"] is False
    assert row["endpoint_editable"] is True
    assert row["endpoint_hint"] and "/mcp/agent" in row["endpoint_hint"]
    assert row["memory_provider"] == "memora"
    assert row["supports_verification"] is True
    assert row["auth_schema"].get("verification") == "memora_projects"

    invalid_endpoints = [
        f"{ORIGIN}/wrong",
        f"{ORIGIN}/mcp/agent/extra",
        f"{ORIGIN}/mcp/agent///",
        f"{ORIGIN}/mcp%2fagent",
        f"{ORIGIN}/%6dcp/agent",
        f"{ORIGIN}/mcp/./agent",
        f"http://{MEMORA_HOST}/mcp/agent",
        "https://user:pw@memora.example.test/mcp/agent",
        f"{SERVICE_URL}?x=1",
        f"{SERVICE_URL}#frag",
    ]
    for endpoint in invalid_endpoints:
        response = await _configure_memora(
            auth_client, token, mcp_id, url=endpoint, enabled=False
        )
        assert response.status_code == 422, (endpoint, response.text)

    # 待配置阶段不得录入 URL、参数或秘密；启用也要先有地址。
    unconfigured = await auth_client.patch(
        f"/api/mcp-servers/{mcp_id}",
        json={"url": SERVICE_URL, "enabled": False},
        headers=auth_headers(token),
    )
    assert unconfigured.status_code == 200, unconfigured.text
    row = unconfigured.json()
    assert row["url"] == SERVICE_URL
    assert row["available"] is True and row["enabled"] is False

    # 改成一个新用户测试「未配置时」下的秘密拦截。
    other = await register_user(auth_client, "memora-unconfigured")
    other_token = other["access_token"]
    other_row = await _memora_row(auth_client, other_token)
    other_id = other_row["id"]

    secret_attempt = await auth_client.patch(
        f"/api/mcp-servers/{other_id}",
        json={"env": {"CUSTOM_SECRET": SYNTHETIC_SECRET}},
        headers=auth_headers(other_token),
    )
    assert secret_attempt.status_code in (403, 422)
    assert _no_secret(secret_attempt.text, SYNTHETIC_SECRET) == []
    header_attempt = await auth_client.patch(
        f"/api/mcp-servers/{other_id}",
        json={"headers": {"Authorization": "Bearer synthetic-header-value"}},
        headers=auth_headers(other_token),
    )
    assert header_attempt.status_code == 403
    assert _no_secret(header_attempt.text, "synthetic-header-value") == []
    stored = await _stored_row(other_id)
    assert not (stored.env_encrypted or {})
    assert not (stored.headers_encrypted or {})
    enable_before_url = await auth_client.patch(
        f"/api/mcp-servers/{other_id}",
        json={"enabled": True},
        headers=auth_headers(other_token),
    )
    assert enable_before_url.status_code == 422

    # 配置好之后：启用、改名不改标识、连接方式与标识仍不能被替换。
    enabled = await auth_client.patch(
        f"/api/mcp-servers/{mcp_id}",
        json={"enabled": True},
        headers=auth_headers(token),
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] is True

    renamed = await auth_client.patch(
        f"/api/mcp-servers/{mcp_id}",
        json={"name": "我的知识库"},
        headers=auth_headers(token),
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "我的知识库"
    assert renamed.json()["slug"] == "memora"
    assert renamed.json()["url"] == SERVICE_URL

    assert (
        await auth_client.patch(
            f"/api/mcp-servers/{mcp_id}",
            json={"slug": "other-slug"},
            headers=auth_headers(token),
        )
    ).status_code == 403
    for forbidden in (
        {"transport": "stdio"},
        {"command": "bash"},
        {"args": ["evil.py"]},
        {"headers": {"X-Test": "1"}},
        {"env": {"CUSTOM_SECRET": SYNTHETIC_SECRET}},
    ):
        response = await auth_client.patch(
            f"/api/mcp-servers/{mcp_id}",
            json=forbidden,
            headers=auth_headers(token),
        )
        assert response.status_code in (403, 422), (forbidden, response.text)
    stored = await _stored_row(mcp_id)
    assert stored.slug == "memora"
    assert stored.url == SERVICE_URL


async def test_memora_endpoint_change_requires_confirmation_and_invalidates(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """换址：必须带旧版本并确认；换址后旧身份显示端点已变更且旧令牌零外发。"""
    upstream = _upstream()
    _install_verifier(monkeypatch, upstream)
    token, _owner, row = await _ready_memora(auth_client, "memora-endpoint-change")
    mcp_id = row["id"]

    created = await _create_identity(auth_client, token, mcp_id)
    assert created.status_code == 201, created.text
    identity = created.json()
    identity_id = identity["id"]

    new_url = "https://memora2.example.test/mcp/agent"

    missing_confirm = await auth_client.patch(
        f"/api/mcp-servers/{mcp_id}",
        json={"url": new_url, "expected_endpoint_revision": 1},
        headers=auth_headers(token),
    )
    assert missing_confirm.status_code == 409

    stale = await auth_client.patch(
        f"/api/mcp-servers/{mcp_id}",
        json={
            "url": new_url,
            "expected_endpoint_revision": 9,
            "confirm_endpoint_change": True,
        },
        headers=auth_headers(token),
    )
    assert stale.status_code == 409

    bad_path = await auth_client.patch(
        f"/api/mcp-servers/{mcp_id}",
        json={
            "url": "https://memora2.example.test/wrong",
            "expected_endpoint_revision": 1,
            "confirm_endpoint_change": True,
        },
        headers=auth_headers(token),
    )
    assert bad_path.status_code == 422
    assert (await _stored_row(mcp_id)).endpoint_revision == 1

    changed = await auth_client.patch(
        f"/api/mcp-servers/{mcp_id}",
        json={
            "url": new_url,
            "expected_endpoint_revision": 1,
            "confirm_endpoint_change": True,
        },
        headers=auth_headers(token),
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["url"] == new_url
    assert changed.json()["endpoint_revision"] == 2

    identities_response = await auth_client.get(
        f"/api/mcp-servers/{mcp_id}/identities", headers=auth_headers(token)
    )
    listed = identities_response.json()["items"]
    assert listed[0]["id"] == identity_id
    assert listed[0]["state"] == "endpoint_changed"

    before_calls = len(upstream.calls)
    verify_failed = await _verify(
        auth_client, token, mcp_id, identity_id, listed[0]["version"]
    )
    assert verify_failed.status_code == 409
    # 旧令牌不能发往新地址（目标请求数 0，核验器都没被调用）。
    assert len(upstream.calls) == before_calls

    # 等价写法（末尾斜杠 / 大小写）不算换址，也不加版本。
    equivalent = await auth_client.patch(
        f"/api/mcp-servers/{mcp_id}",
        json={"url": f"{new_url}/"},
        headers=auth_headers(token),
    )
    assert equivalent.status_code == 200, equivalent.text
    assert equivalent.json()["url"] == new_url
    assert equivalent.json()["endpoint_revision"] == 2


async def test_memora_repeat_seeding_and_disable_preserve_config(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """重复播种 / 启动重扫 / 停用再启用都不覆盖地址、标识、版本、凭据与绑定。"""
    upstream = _upstream()
    _install_verifier(monkeypatch, upstream)
    token, owner_id, row = await _ready_memora(auth_client, "memora-repeat-seed")
    mcp_id = row["id"]
    created = await _create_identity(auth_client, token, mcp_id)
    assert created.status_code == 201, created.text
    identity_id = created.json()["id"]

    async with SessionLocal() as session:
        for _ in range(2):
            assert await mcp_service.ensure_builtin_servers(session, owner_id) == 0
        # 启动全量播种同样幂等，不误退役新项。
        await mcp_service.ensure_builtin_servers_for_all(session)
        memora_rows = (
            await session.execute(
                select(McpServer).where(
                    McpServer.owner_id == owner_id,
                    McpServer.builtin_key == "memora",
                    McpServer.deleted_at.is_(None),
                )
            )
        ).scalars().all()
        assert len(memora_rows) == 1
        stored = memora_rows[0]
        assert stored.url == SERVICE_URL
        assert stored.slug == "memora"
        assert stored.endpoint_revision == 1
        assert stored.enabled is True and stored.available is True
        identity = await session.get(McpIdentity, identity_id)
        assert identity is not None and identity.deleted_at is None

    # 停用：保留地址与版本；停用期间拒绝新身份 / 新凭据 / 激活 / 重验。
    listed_identity = (
        await auth_client.get(
            f"/api/mcp-servers/{mcp_id}/identities", headers=auth_headers(token)
        )
    ).json()["items"][0]
    version = listed_identity["version"]
    started = await _add_credential(
        auth_client,
        token,
        mcp_id,
        identity_id,
        version=version,
        label="备用钥匙",
        secret=TOKEN_A2,
    )
    assert started.status_code == 201, started.text
    version = started.json()["version"]
    standby_id = next(
        item["id"]
        for item in (
            await _credentials(auth_client, token, mcp_id, identity_id)
        )["items"]
        if item["status"] == "standby"
    )

    disabled = await auth_client.patch(
        f"/api/mcp-servers/{mcp_id}",
        json={"enabled": False},
        headers=auth_headers(token),
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["enabled"] is False
    assert disabled.json()["available"] is True
    assert disabled.json()["url"] == SERVICE_URL

    async with SessionLocal() as session:
        assert await mcp_service.ensure_builtin_servers(session, owner_id) == 0
    still_disabled = await _memora_row(auth_client, token)
    assert still_disabled["enabled"] is False
    assert still_disabled["url"] == SERVICE_URL
    assert still_disabled["endpoint_revision"] == 1

    calls_before = len(upstream.calls)
    denied_new_identity = await _create_identity(
        auth_client, token, mcp_id, name="停用期间", label="凭据", secret=TOKEN_A2
    )
    assert denied_new_identity.status_code == 409
    denied_add = await _add_credential(
        auth_client,
        token,
        mcp_id,
        identity_id,
        version=version,
        label="停用期间",
        secret=TOKEN_B1,
    )
    assert denied_add.status_code == 409
    denied_activate = await auth_client.post(
        f"/api/mcp-servers/{mcp_id}/identities/{identity_id}/credentials/{standby_id}/activate",
        json={"version": version},
        headers=auth_headers(token),
    )
    assert denied_activate.status_code == 409
    denied_verify = await _verify(auth_client, token, mcp_id, identity_id, version)
    assert denied_verify.status_code == 409
    assert len(upstream.calls) == calls_before

    # 重新启用后旧身份与凭据仍然有效。
    reenabled = await auth_client.patch(
        f"/api/mcp-servers/{mcp_id}",
        json={"enabled": True},
        headers=auth_headers(token),
    )
    assert reenabled.status_code == 200
    verified = await _verify(auth_client, token, mcp_id, identity_id, version)
    assert verified.status_code == 200, verified.text
    assert set(item["id"] for item in verified.json()["projects"]) == {"PA", "G"}


async def test_memora_slug_conflict_keeps_user_config_isolated(
    auth_client: httpx.AsyncClient,
):
    """同名冲突：用户已占用 ``memora`` 时播种自动换后缀，之后改名不再重算标识。"""
    user = await register_user(auth_client, "memora-slug-conflict")
    token = user["access_token"]
    owner_id = user["user"]["id"]
    row = await _memora_row(auth_client, token)
    mcp_id = row["id"]

    # 软删内置行并放一个手建同名服务，模拟「用户先占了 slug」的老库。
    async with SessionLocal() as session:
        stored = await session.get(McpServer, mcp_id)
        assert stored is not None
        stored.deleted_at = stored.updated_at
        session.add(stored)
        await session.commit()
        manual = McpServer(
            id="mcp-manual-memora",
            name="手建同名",
            slug="memora",
            source_kind="manual",
            transport="stdio",
            command="npx",
            args=["server"],
            env_encrypted={},
            headers_encrypted={},
            enabled=True,
            available=True,
            owner_id=owner_id,
        )
        session.add(manual)
        await session.commit()
        assert await mcp_service.ensure_builtin_servers(session, owner_id) == 1
        assert await mcp_service.ensure_builtin_servers(session, owner_id) == 0

    items = (await auth_client.get("/api/mcp-servers", headers=auth_headers(token))).json()[
        "items"
    ]
    memora = next(item for item in items if item["builtin_key"] == "memora")
    assert memora["slug"] == "memora-2"

    renamed = await auth_client.patch(
        f"/api/mcp-servers/{memora['id']}",
        json={"name": "知识库"},
        headers=auth_headers(token),
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["slug"] == "memora-2"


async def test_memora_identity_projects_and_subject_checks(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """A1 核验、A2 同主体补录激活、B1 异主体被拒、A2 另建身份冲突、可见性更新。"""
    upstream = _upstream()
    upstream.projects_by_label = {
        "A1": default_projects(),
        "A2": default_projects(),
        "B1": SUBJECT_B_PROJECTS,
    }
    _install_verifier(monkeypatch, upstream)
    token, _owner, row = await _ready_memora(auth_client, "memora-identity-flow")
    mcp_id = row["id"]

    created = await _create_identity(auth_client, token, mcp_id, name="研究助手")
    assert created.status_code == 201, created.text
    identity = created.json()
    identity_id = identity["id"]
    assert identity["state"] == "ready"
    assert identity["active_credential"]["status"] == "active"
    assert identity["active_credential"]["mask"] == "••••••••"
    assert _no_secret(identity, TOKEN_A1) == []

    verified = await _verify(auth_client, token, mcp_id, identity_id, identity["version"])
    assert verified.status_code == 200, verified.text
    body = verified.json()
    assert {item["id"] for item in body["projects"]} == {"PA", "G"}
    shared = next(item for item in body["projects"] if item["id"] == "G")
    assert shared["visibility"] == "workspace_shared" and shared["access"] == "write"
    version = body["identity"]["version"]

    # A2 另建身份冲突：同一服务实例上同一主体只能有一个身份。
    conflict = await _create_identity(
        auth_client, token, mcp_id, name="重复主体", label="另一枚", secret=TOKEN_A2
    )
    assert conflict.status_code == 409
    assert "同主体" in conflict.json()["detail"]
    listed = (
        await auth_client.get(
            f"/api/mcp-servers/{mcp_id}/identities", headers=auth_headers(token)
        )
    ).json()["items"]
    assert len(listed) == 1

    # A2 同主体：补录为待用，重复值拒绝，激活后 A1 转待用。
    added = await _add_credential(
        auth_client,
        token,
        mcp_id,
        identity_id,
        version=version,
        label="备用钥匙",
        secret=TOKEN_A2,
    )
    assert added.status_code == 201, added.text
    version = added.json()["version"]
    assert added.json()["active_credential"]["label"] == "首枚凭据"
    assert _no_secret(added, TOKEN_A2) == []

    duplicate = await _add_credential(
        auth_client,
        token,
        mcp_id,
        identity_id,
        version=version,
        label="重复值",
        secret=TOKEN_A2,
    )
    assert duplicate.status_code == 409
    assert "录入过" in duplicate.json()["detail"]

    credential_rows = await _credentials(auth_client, token, mcp_id, identity_id)
    statuses = {item["label"]: item["status"] for item in credential_rows["items"]}
    assert statuses == {"首枚凭据": "active", "备用钥匙": "standby"}
    standby_id = next(
        item["id"] for item in credential_rows["items"] if item["label"] == "备用钥匙"
    )
    activated = await auth_client.post(
        f"/api/mcp-servers/{mcp_id}/identities/{identity_id}/credentials/{standby_id}/activate",
        json={"version": version},
        headers=auth_headers(token),
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["active_credential"]["label"] == "备用钥匙"
    version = activated.json()["version"]
    after_activation = await _credentials(auth_client, token, mcp_id, identity_id)
    assert {
        item["label"]: item["status"] for item in after_activation["items"]
    } == {"首枚凭据": "standby", "备用钥匙": "active"}

    # 项目可见性更新：同样的主体，共享项目的权限变化要如实反映在本次结果里。
    updated_projects = [
        {"id": "PA", "name": "研究私有库", "visibility": "agent_private", "access": "delete"},
        {"id": "G", "name": "团队库", "visibility": "workspace_shared", "access": "read"},
        {"id": "G2", "name": "新共享库", "visibility": "workspace_shared", "access": "write"},
    ]
    upstream.projects_by_label["A2"] = updated_projects
    reverified = await _verify(auth_client, token, mcp_id, identity_id, version)
    assert reverified.status_code == 200, reverified.text
    body = reverified.json()
    assert {item["id"] for item in body["projects"]} == {"PA", "G", "G2"}
    shared = next(item for item in body["projects"] if item["id"] == "G")
    assert shared["access"] == "read"
    assert body["identity"]["state"] == "ready"
    version = body["identity"]["version"]

    # B1 异主体：不能补录到 A 的身份上，A 的当前生效钥匙保持不变。
    rejected = await _add_credential(
        auth_client,
        token,
        mcp_id,
        identity_id,
        version=version,
        label="B 的钥匙",
        secret=TOKEN_B1,
    )
    assert rejected.status_code == 409
    assert "另一个主体" in rejected.json()["detail"]
    remaining = await _credentials(auth_client, token, mcp_id, identity_id)
    active_rows = [item for item in remaining["items"] if item["status"] == "active"]
    assert [item["label"] for item in active_rows] == ["备用钥匙"]

    # B1 可以建立自己的身份（主体 PB），读到的项目与 A 不同。
    other_identity = await _create_identity(
        auth_client, token, mcp_id, name="B 的身份", label="B 凭据", secret=TOKEN_B1
    )
    assert other_identity.status_code == 201, other_identity.text
    other_id = other_identity.json()["id"]
    other_verified = await _verify(
        auth_client, token, mcp_id, other_id, other_identity.json()["version"]
    )
    assert other_verified.status_code == 200, other_verified.text
    other_projects = {item["id"]: item for item in other_verified.json()["projects"]}
    assert set(other_projects) == {"PB", "G"}
    assert other_projects["PB"]["visibility"] == "agent_private"
    assert other_projects["G"]["access"] == "read"


async def test_memora_verify_detects_changed_subject_and_disables_identity(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """显式重验发现当前钥匙指向别的私有项目：停用身份、退役凭据并清空密文。"""
    upstream = _upstream()
    _install_verifier(monkeypatch, upstream)
    token, _owner, row = await _ready_memora(auth_client, "memora-subject-change")
    mcp_id = row["id"]
    created = await _create_identity(auth_client, token, mcp_id)
    assert created.status_code == 201, created.text
    identity_id = created.json()["id"]

    # 同一个令牌在 Memora 侧被改配到主体 B。
    upstream.projects_by_label["A1"] = SUBJECT_B_PROJECTS
    changed = await _verify(
        auth_client, token, mcp_id, identity_id, created.json()["version"]
    )
    assert changed.status_code == 409
    assert "另一个主体" in changed.json()["detail"]

    async with SessionLocal() as session:
        identity = await session.get(McpIdentity, identity_id)
        assert identity is not None
        assert identity.enabled is False
        credentials = (
            await session.execute(
                select(identities.McpIdentityCredential).where(
                    identities.McpIdentityCredential.identity_id == identity_id
                )
            )
        ).scalars().all()
        assert credentials
        assert all(item.status == "retired" for item in credentials)
        assert all(item.secret_encrypted is None for item in credentials)

    listed = (
        await auth_client.get(
            f"/api/mcp-servers/{mcp_id}/identities", headers=auth_headers(token)
        )
    ).json()["items"][0]
    assert listed["enabled"] is False
    assert listed["state"] == "disabled"
    assert listed["active_credential"] is None


async def test_memora_binding_allowed_after_knowledge_base_switch(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """T13 起知识库提供方与绑定同事务切换；旧接口仍不得隐式关闭 Memora。"""
    upstream = _upstream()
    _install_verifier(monkeypatch, upstream)
    token, owner_id, row = await _ready_memora(auth_client, "memora-binding-guard")
    mcp_id = row["id"]
    created = await _create_identity(auth_client, token, mcp_id)
    assert created.status_code == 201, created.text
    identity_id = created.json()["id"]
    agent = await create_harness_agent(auth_client, token, "知识库智能体")

    async def bindings() -> list[AgentMcpServer]:
        async with SessionLocal() as session:
            return list(
                (
                    await session.execute(
                        select(AgentMcpServer).where(
                            AgentMcpServer.agent_profile_id == agent["id"]
                        )
                    )
                ).scalars().all()
            )

    async def revision() -> int:
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, agent["id"])
            assert profile is not None
            return int(profile.mcp_revision or 0)

    before_revision = await revision()
    new_form = await auth_client.put(
        f"/api/agents/{agent['id']}/mcp-servers",
        json={
            "bindings": [{"mcp_server_id": mcp_id, "identity_id": identity_id}],
            "expected_revision": before_revision,
        },
        headers=auth_headers(token),
    )
    assert new_form.status_code == 200, new_form.text
    body = new_form.json()
    assert body["memory_enabled"] is True
    assert body["memory_provider"] == "memora"
    assert body["mcp_revision"] == before_revision + 1
    stored = await bindings()
    assert len(stored) == 1
    assert stored[0].mcp_server_id == mcp_id
    assert stored[0].identity_id == identity_id
    assert await revision() == before_revision + 1

    # 旧 mcp_ids 接口试图移除 Memora 绑定 → 409 提示升级，关系与版本不变。
    old_form = await auth_client.put(
        f"/api/agents/{agent['id']}/mcp-servers",
        json={"mcp_ids": []},
        headers=auth_headers(token),
    )
    assert old_form.status_code == 409
    assert "Memora" in old_form.json()["detail"]
    assert len(await bindings()) == 1
    assert await revision() == before_revision + 1
    assert owner_id


async def test_memora_unknown_verification_source_fails_closed(
    auth_client: httpx.AsyncClient,
):
    """数据库里的核验方式标识认不出来时拒绝操作，不动态导入模块、不外发请求。"""
    token, owner_id, row = await _ready_memora(auth_client, "memora-unknown-source")
    mcp_id = row["id"]
    async with SessionLocal() as session:
        stored = await session.get(McpServer, mcp_id)
        assert stored is not None
        stored.auth_schema = {"kind": "http_bearer", "verification": "unknown_kind"}
        session.add(stored)
        await session.commit()

    response = await _create_identity(auth_client, token, mcp_id)
    assert response.status_code == 422
    assert "没有可用的核验方式" in response.json()["detail"]
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(McpIdentity).where(
                    McpIdentity.owner_id == owner_id,
                    McpIdentity.mcp_server_id == mcp_id,
                )
            )
        ).scalars().all()
        assert rows == []
