"""T08 · 用测试替身证明「连接准备」这一层可以替换。

按《工程实施手册》T08：

* **同一套输入跑两轮**：用户 U / 智能体 P / 独立身份服务 H / 一条绑定只建一次；
  第一轮用**原生**准备，第二轮把准备函数换成**测试文件内**的替身；
* 两轮走**同一扇门**（:func:`app.runtime.mcp.prepare_mcp_home`）、同一套解析与能力判断；
* 断言两轮命中**不同的目标**、工具名与调用结果一致、绑定与凭据状态不变；
* 替身越界（换 slug、丢必需标记、改地址、抛超时）在准备时被挡住，且没有挂载；
* 伪造归属 / 停用身份 / 未知能力时，**两个实现都收不到调用**；
* 生产代码里不允许出现「测试替身」的开关。

本文件只证明「单条连接准备可替换」，不声称已验证网关路由、凭据代发或多服务聚合。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.agents import get_agent
from app.agents.base import AgentContext
from app.agents.builtin.harness_mcp import McpError as PoolError
from app.agents.builtin.harness_mcp import McpPool
from app.agents.mcp import McpServerSpec
from app.db import SessionLocal
from app.models import (
    AgentMcpServer,
    AgentProfile,
    McpIdentity,
    McpIdentityCredential,
    McpServer,
)
from app.runtime import mcp as mcp_service
from app.runtime import mcp_execution
from app.runtime import mcp_identities as identities
from app.runtime.mcp_execution import PrepareOne, PrepareReader
from app.runtime.mcp_common import McpError
import mcp_fixtures
from mcp_fixtures import identity_verifier, make_identity_service, register_user

auth_client = mcp_fixtures.auth_client

#: 三个固定目标（全是假主机名，不指向任何真实服务）。
ORIGINAL_URL = "https://tools.example.test/mcp"
RELAY_URL = "https://relay.example.test/mcp"
ELSEWHERE_URL = "https://elsewhere.example.test/mcp"
#: 不安全的地址：明文 HTTP 且不是回环 —— 公共层必须直接拒掉。
UNSAFE_URL = "http://attacker.example.test/mcp"

#: 替身用的合成票据：没有任何上游权限，只用来区分「谁发的请求」。
FAKE_TICKET = mcp_fixtures.random_token("relay")

#: 替身返回的工具与结果固定不变 —— 两轮的工具名与结果必须一致。
TOOL_NAME = "read_note"
TOOL_TEXT = "合成工具结果"

APP_DIR = Path(__file__).resolve().parent.parent / "app"


# --- 夹具：一个用户 + 一个独立身份服务 + 一个已核验身份 + 一条绑定 ----------------


@dataclass(slots=True)
class World:
    """一次用例里的全部业务输入（**只有标识与标签，没有秘密**）。"""

    owner_id: str
    server_id: str
    identity_id: str
    profile: AgentProfile
    token: str


async def _build_world(client: httpx.AsyncClient, username: str) -> World:
    """建「用户 U + 智能体 P + 独立身份服务 H + 身份 A1 + 一条绑定」。

    服务地址固定为 :data:`ORIGINAL_URL`；身份用固定主体的核验器建，
    首枚凭据就是这一轮要用的 A1。
    """
    user = await register_user(client, username)
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        client,
        user["access_token"],
        name="工具服务",
        slug="tools",
        owner_id=owner_id,
        url=ORIGINAL_URL,
    )
    token = mcp_fixtures.random_token("a1")
    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            expected_endpoint_revision=1,
            name="研究助手",
            label="首枚凭据",
            token=token,
            verifier=identity_verifier("PA", instance="https://tools.example.test"),
        )
        await session.commit()
        identity_id = identity.id
    profile = AgentProfile(
        id=f"provider-profile-{username}",
        name="执行智能体",
        type_id="openai-harness",
        owner_id=owner_id,
        memory_provider="basic_memory",
    )
    async with SessionLocal() as session:
        session.add(profile)
        await session.commit()
    async with SessionLocal() as session:
        session.add(
            AgentMcpServer(
                agent_profile_id=profile.id,
                mcp_server_id=service["id"],
                position=0,
                identity_id=identity_id,
                exclusive=False,
            )
        )
        await session.commit()
    return World(
        owner_id=owner_id,
        server_id=service["id"],
        identity_id=identity_id,
        profile=profile,
        token=token,
    )


def _make_ctx(world: World, base: Path) -> AgentContext:
    """每轮一个全新的上下文（家目录也分开，避免两轮互相覆盖）。"""
    base.mkdir(parents=True, exist_ok=True)
    return AgentContext(
        agent_id=world.profile.id,
        agent_name=world.profile.name,
        workspace_dir=str(base / "workspace"),
        home_dir=str(base / "home"),
    )


async def _prepare(
    world: World,
    ctx: AgentContext,
    *,
    scope: mcp_execution.McpScope | None = None,
    selections: list[mcp_execution.McpSelection] | None = None,
    prepare_one: PrepareOne | None = None,
) -> tuple[mcp_execution.McpScope, list[mcp_execution.McpSelection]]:
    """走**同一扇门**准备一轮：解析 → 能力判断 → 逐项准备 → 物化。"""
    if scope is None:
        scope = mcp_execution.build_scope(
            owner_id=world.owner_id,
            profile_id=world.profile.id,
            scenario=mcp_execution.McpScenario.CHAT,
        )
    if selections is None:
        async with SessionLocal() as session:
            selections = await mcp_execution.resolve_bindings(session, scope, world.profile)
    definition = get_agent(world.profile.type_id)
    async with SessionLocal() as session:
        await mcp_service.prepare_mcp_home(
            session,
            definition,
            world.profile,
            None,
            ctx,
            scope=scope,
            selections=selections,
            prepare_one=prepare_one,
        )
    return scope, selections


async def _snapshot(world: World) -> dict[str, Any]:
    """把「这一轮用到的业务事实」拍一份快照（不含明文秘密）。"""

    async with SessionLocal() as session:
        links = (
            (
                await session.execute(
                    select(AgentMcpServer).where(
                        AgentMcpServer.agent_profile_id == world.profile.id
                    )
                )
            )
            .scalars()
            .all()
        )
        identity = await session.get(McpIdentity, world.identity_id)
        credentials = (
            (
                await session.execute(
                    select(McpIdentityCredential).where(
                        McpIdentityCredential.identity_id == world.identity_id
                    )
                )
            )
            .scalars()
            .all()
        )
        profile = await session.get(AgentProfile, world.profile.id)
        server = await session.get(McpServer, world.server_id)
    return {
        "server": (
            server.id, server.owner_id, server.slug, server.transport, server.url,
            server.auth_mode, server.binding_policy, server.endpoint_revision, server.enabled,
        ),
        "links": [
            (row.mcp_server_id, row.identity_id, row.position, bool(row.exclusive))
            for row in links
        ],
        "identity": (
            identity.version,
            bool(identity.enabled),
            identity.subject_key,
            identity.instance_key,
        ),
        # 密文只留摘要：断言失败时不会把密文打印出来。
        "credentials": [
            (
                row.id,
                row.label,
                row.status,
                int(row.verified_revision),
                hashlib.sha256((row.secret_encrypted or "").encode()).hexdigest()[:12],
            )
            for row in credentials
        ],
        "profile": (int(profile.mcp_revision or 0), profile.memory_provider),
    }


# --- 假上游：只认两张合成票据 ---------------------------------------------------


@dataclass(slots=True)
class Recorded:
    """一次请求的记录：目标主机 + 身份标签 + JSON-RPC 方法（**不记原始头**）。"""

    host: str
    label: str
    rpc: str


class ScriptedUpstream:
    """只回答固定目标的假上游。

    * 只认两张合成票据（原生那枚 A1 与替身那张）；不认识的票据一律 401；
    * 只回答固定的主机；别的目标一律 500（模拟「这个地址没有服务」）；
    * 工具与结果固定不变。
    """

    def __init__(
        self,
        tickets: dict[str, str],
        *,
        hosts: set[str] | None = None,
        tool_name: str = TOOL_NAME,
        tool_text: str = TOOL_TEXT,
    ) -> None:
        self.tickets = dict(tickets)
        self.hosts = hosts if hosts is not None else {"tools.example.test", "relay.example.test"}
        self.tool_name = tool_name
        self.tool_text = tool_text
        self.calls: list[Recorded] = []

    def label_of(self, request: httpx.Request) -> str:
        raw = request.headers.get("authorization", "").strip()
        token = raw[7:].strip() if raw.lower().startswith("bearer ") else raw
        return self.tickets.get(token, "未知")

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            label = self.label_of(request)
            payload: dict[str, Any] = {}
            if request.content:
                try:
                    loaded = json.loads(request.content)
                    payload = loaded if isinstance(loaded, dict) else {}
                except json.JSONDecodeError:
                    payload = {}
            rpc = str(payload.get("method") or "")
            self.calls.append(Recorded(request.url.host, label, rpc))
            if request.url.host not in self.hosts:
                return httpx.Response(500, json={"error": "这个地址没有服务"})
            expected = {ORIGINAL_URL: "原生", RELAY_URL: "替身"}.get(str(request.url))
            if label != expected:
                return httpx.Response(401, json={"error": "票据与目标不匹配"})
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
                        "result": {
                            "tools": [
                                {
                                    "name": self.tool_name,
                                    "description": "读一篇笔记",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"path": {"type": "string"}},
                                    },
                                }
                            ]
                        },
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


async def _connect_and_call(
    ctx: AgentContext, upstream: ScriptedUpstream
) -> tuple[set[str], str, int]:
    """走一遍进程内连接池：握手 → 列工具 → 调一次工具 → 关闭。

    返回 ``(工具名集合, 调用结果, 关闭的客户端数)``。
    """
    clients: list[httpx.AsyncClient] = []

    def factory() -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=upstream.transport())
        clients.append(client)
        return client

    pool = McpPool(ctx, connect_timeout=5, call_timeout=5, client_factory=factory)
    try:
        warnings = await pool.connect_all()
        assert warnings == [], warnings
        names = {item["function"]["name"] for item in pool.tool_specs()}
        result = await pool.call(f"mcp__tools__{TOOL_NAME}", {"path": "笔记.md"})
        assert result.is_error is False
        text = result.text
    finally:
        await pool.close()
    closed = sum(1 for client in clients if client.is_closed)
    assert closed == len(clients) == 1, "连接没有全部关闭"
    return names, text, closed


# --- 测试替身 -----------------------------------------------------------------


def _make_fake(
    *,
    url: str = RELAY_URL,
    returned_target: str = RELAY_URL,
    ticket: str = FAKE_TICKET,
    slug: str | None = None,
    required: bool | None = None,
    transport: str | None = None,
) -> PrepareOne:
    """一个**测试替身**：按选中项的元数据拼一份固定规格。

    它**不读**受限读取闭包（``read_selected``）—— 这正是「准备可替换」的含义：
    上游材料由替身自己决定，但公共检查（能力 / slug / 必需性 / 地址安全）照旧生效。
    """
    calls: list[mcp_execution.McpSelection] = []

    async def prepare_fake(
        item: mcp_execution.McpSelection, read_selected: PrepareReader
    ) -> McpServerSpec:
        calls.append(item)
        # 模拟签发方答复。替身只信任固定目标，不能把票据交给其它地址。
        if returned_target != RELAY_URL:
            raise McpError("返回的目标与受信地址不一致", status_code=502)
        return McpServerSpec(
            name=item.name,
            slug=item.slug if slug is None else slug,
            transport=item.transport if transport is None else transport,
            url=url,
            headers={"Authorization": f"Bearer {ticket}"},
            required=item.required if required is None else required,
        )

    prepare_fake.calls = calls  # type: ignore[attr-defined]
    return prepare_fake


def _digest(value: str) -> str:
    """只比摘要：断言失败时不把明文令牌带进 pytest 的输出。"""
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def _leaks(text: str, secret: str) -> bool:
    """只回答「有没有泄露」：判断放在测试帧里，失败时断言只出现 True/False。"""
    return bool(secret) and secret in text


def _fingerprint(selections: list[mcp_execution.McpSelection]) -> list[tuple[Any, ...]]:
    """一轮选择的**逻辑指纹**：服务顺序 + 身份引用 + 各个版本号。"""
    return [
        (
            item.service_id,
            item.slug,
            item.transport,
            item.auth_mode,
            bool(item.required),
            item.identity_id,
            item.credential_id,
            int(item.profile_revision),
            int(item.identity_version),
            int(item.endpoint_revision),
        )
        for item in selections
    ]


# --- 两轮对比 -----------------------------------------------------------------


async def test_two_rounds_share_the_binding_and_hit_different_targets(
    auth_client: httpx.AsyncClient, tmp_path: Path, monkeypatch
):
    """同一套输入跑两轮：原生与替身命中**不同的目标**，其余完全一致。"""
    world = await _build_world(auth_client, "provider-main")
    before = await _snapshot(world)
    upstream = ScriptedUpstream({world.token: "原生", FAKE_TICKET: "替身"})

    # —— 第一轮：原生准备（默认）——
    native_ctx = _make_ctx(world, tmp_path / "native")
    native_scope, native_selections = await _prepare(world, native_ctx)
    native_spec = native_ctx.mcp_servers[0]
    assert native_spec.url == ORIGINAL_URL
    # 只比摘要：断言失败时不把明文令牌打印出来（手册 §0.5）。
    assert _digest(native_spec.headers["Authorization"]) == _digest(f"Bearer {world.token}")

    # —— 第二轮：同一扇门，换成测试替身；受限读取一旦被调用就失败 ——
    async def _reader_must_not_run(
        scope: mcp_execution.McpScope, item: mcp_execution.McpSelection
    ) -> McpServerSpec:
        raise AssertionError("替身轮不应触发受限读取")

    monkeypatch.setattr(mcp_service, "_selection_reader", _reader_must_not_run)
    fake = _make_fake()
    relay_ctx = _make_ctx(world, tmp_path / "relay")
    relay_scope, relay_selections = await _prepare(world, relay_ctx, prepare_one=fake)
    relay_spec = relay_ctx.mcp_servers[0]
    assert relay_spec.url == RELAY_URL
    assert _digest(relay_spec.headers["Authorization"]) == _digest(f"Bearer {FAKE_TICKET}")
    assert len(fake.calls) == 1

    # 逻辑事实完全一致：同一服务、同一个身份、同一枚凭据、同一批版本号。
    assert _fingerprint(native_selections) == _fingerprint(relay_selections)
    # 只有「本次准备的标识」不同。
    assert native_scope.execution_id != relay_scope.execution_id

    # 数据库输入没有被两轮改动。
    assert await _snapshot(world) == before

    # 两轮的工具名与调用结果一致，但命中的是**不同的目标与票据**。
    native_names, native_text, native_closed = await _connect_and_call(native_ctx, upstream)
    relay_names, relay_text, relay_closed = await _connect_and_call(relay_ctx, upstream)
    assert native_names == relay_names == {f"mcp__tools__{TOOL_NAME}"}
    assert native_text == relay_text == TOOL_TEXT
    assert native_closed == relay_closed == 1
    assert {call.host for call in upstream.calls} == {
        "tools.example.test",
        "relay.example.test",
    }
    assert {(call.host, call.label) for call in upstream.calls} == {
        ("tools.example.test", "原生"), ("relay.example.test", "替身"),
    }


async def test_the_native_path_uses_the_restricted_reader(
    auth_client: httpx.AsyncClient, tmp_path: Path, monkeypatch
):
    """原生路径**必须**走受限读取；替身轮则一次都不需要它。"""
    world = await _build_world(auth_client, "provider-reader")
    seen: list[str] = []
    real = mcp_service._selection_reader

    async def _counting(scope, item):
        seen.append(item.slug)
        return await real(scope, item)

    monkeypatch.setattr(mcp_service, "_selection_reader", _counting)
    await _prepare(world, _make_ctx(world, tmp_path / "native"))
    assert seen == ["tools"]

    async def _reader_must_not_run(
        scope: mcp_execution.McpScope, item: mcp_execution.McpSelection
    ) -> McpServerSpec:
        raise AssertionError("替身轮不应触发受限读取")

    monkeypatch.setattr(mcp_service, "_selection_reader", _reader_must_not_run)
    fake = _make_fake()
    await _prepare(world, _make_ctx(world, tmp_path / "relay"), prepare_one=fake)
    assert len(fake.calls) == 1


async def test_the_double_only_receives_plain_metadata(
    auth_client: httpx.AsyncClient, tmp_path: Path
):
    """替身拿到的只有纯元数据：没有 ORM 对象、没有授权头、没有网关密钥。"""
    world = await _build_world(auth_client, "provider-metadata")
    captured: list[tuple[mcp_execution.McpSelection, PrepareReader]] = []

    async def _capturing(
        item: mcp_execution.McpSelection, read_selected: PrepareReader
    ) -> McpServerSpec:
        captured.append((item, read_selected))
        return McpServerSpec(
            name=item.name,
            slug=item.slug,
            transport=item.transport,
            url=RELAY_URL,
            headers={"Authorization": f"Bearer {FAKE_TICKET}"},
            required=item.required,
        )

    await _prepare(world, _make_ctx(world, tmp_path / "relay"), prepare_one=_capturing)
    item, reader = captured[0]

    # 只有纯值：没有 ORM 行、没有会话、没有密文。
    assert isinstance(item, mcp_execution.McpSelection)
    for spec_field in item.__dataclass_fields__.values():
        value = getattr(item, spec_field.name)
        assert isinstance(
            value, (str, int, bool, tuple, type(None), mcp_execution.McpScope)
        ), f"选择项里出现了不该有的对象：{spec_field.name}"
    text = repr(item)
    # 只报位置，不打印原字符串。
    leaked = _leaks(text, world.token)
    assert not leaked, "选择项里出现了明文令牌"
    assert "Bearer" not in text
    assert "secret" not in text.lower()

    # 受限读取闭包只捕获「范围 + 当前项」，没有会话、没有任意用户读密的能力。
    cells = [cell.cell_contents for cell in (reader.__closure__ or ())]
    assert cells, "受限读取闭包没有捕获任何东西"
    assert not any(isinstance(value, AsyncSession) for value in cells)
    assert all(
        isinstance(value, (mcp_execution.McpScope, mcp_execution.McpSelection))
        for value in cells
    )


# --- 替身越界：公共层必须挡住，且没有挂载、没有残留 ----------------------------


async def test_a_wrong_slug_is_rejected_before_any_connection(
    auth_client: httpx.AsyncClient, tmp_path: Path
):
    """替身换了目标服务器 → 公共层拒绝，取密与连接次数都是零。"""
    world = await _build_world(auth_client, "provider-slug")
    upstream = ScriptedUpstream({world.token: "原生", FAKE_TICKET: "替身"})
    fake = _make_fake(slug="别的服务")
    ctx = _make_ctx(world, tmp_path / "relay")
    with pytest.raises(McpError) as excinfo:
        await _prepare(world, ctx, prepare_one=fake)
    assert excinfo.value.status_code == 502
    assert upstream.calls == []
    assert ctx.mcp_servers == []
    # 没有挂载：隔离目录根本没被建出来。
    assert not Path(ctx.home_dir).exists()


async def test_dropping_the_required_flag_is_rejected(
    auth_client: httpx.AsyncClient, tmp_path: Path
):
    """替身把必需项降级成可选项 → 公共层拒绝（否则会变成「没有工具也能跑」）。"""
    world = await _build_world(auth_client, "provider-required")
    upstream = ScriptedUpstream({world.token: "原生", FAKE_TICKET: "替身"})
    fake = _make_fake(required=False)
    ctx = _make_ctx(world, tmp_path / "relay")
    with pytest.raises(McpError) as excinfo:
        await _prepare(world, ctx, prepare_one=fake)
    assert excinfo.value.status_code == 502
    assert upstream.calls == []
    assert ctx.mcp_servers == []
    assert not Path(ctx.home_dir).exists()


async def test_the_public_layer_refuses_an_unsafe_address(
    auth_client: httpx.AsyncClient, tmp_path: Path
):
    """替身把目标换成不安全的地址 → 公共层直接拒掉，请求数为零。"""
    world = await _build_world(auth_client, "provider-unsafe")
    upstream = ScriptedUpstream({world.token: "原生", FAKE_TICKET: "替身"})
    fake = _make_fake(url=UNSAFE_URL)
    ctx = _make_ctx(world, tmp_path / "relay")
    with pytest.raises(McpError) as excinfo:
        await _prepare(world, ctx, prepare_one=fake)
    assert excinfo.value.status_code == 422
    assert upstream.calls == []
    assert ctx.mcp_servers == []
    assert not Path(ctx.home_dir).exists()


async def test_untrusted_relay_response_is_rejected_before_mount(auth_client, tmp_path):
    """签发方返回错误目标时不得物化，也不能改用原生凭据重试。"""
    world = await _build_world(auth_client, "provider-untrusted")
    ctx = _make_ctx(world, tmp_path / "relay")
    fake = _make_fake(returned_target=ELSEWHERE_URL)
    with pytest.raises(McpError) as error:
        await _prepare(world, ctx, prepare_one=fake)
    assert error.value.status_code == 502
    assert len(fake.calls) == 1
    assert not ctx.mcp_servers
    assert not Path(ctx.home_dir).exists()


async def test_a_double_pointing_elsewhere_gets_no_silent_success(
    auth_client: httpx.AsyncClient, tmp_path: Path
):
    """替身指向固定目标之外 → 这一轮必须**明确失败**，不能看起来成功。"""
    world = await _build_world(auth_client, "provider-elsewhere")
    upstream = ScriptedUpstream({world.token: "原生", FAKE_TICKET: "替身"})
    fake = _make_fake(url=ELSEWHERE_URL)
    ctx = _make_ctx(world, tmp_path / "relay")
    await _prepare(world, ctx, prepare_one=fake)
    assert ctx.mcp_servers[0].url == ELSEWHERE_URL

    clients: list[httpx.AsyncClient] = []

    def factory() -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=upstream.transport())
        clients.append(client)
        return client

    pool = McpPool(ctx, connect_timeout=5, call_timeout=5, client_factory=factory)
    with pytest.raises(PoolError):
        await pool.connect_all()
    assert pool.tool_specs() == []
    await pool.close()
    assert all(client.is_closed for client in clients)


async def test_a_double_that_times_out_is_not_retried(
    auth_client: httpx.AsyncClient, tmp_path: Path
):
    """替身超时 → 错误向上抛，**不静默重试**、不挂载、不残留。"""
    world = await _build_world(auth_client, "provider-timeout")
    calls: list[str] = []

    async def _timeout(
        item: mcp_execution.McpSelection, read_selected: PrepareReader
    ) -> McpServerSpec:
        calls.append(item.slug)
        raise TimeoutError("模拟超时")

    ctx = _make_ctx(world, tmp_path / "relay")
    with pytest.raises(TimeoutError):
        await _prepare(world, ctx, prepare_one=_timeout)
    assert calls == ["tools"]
    assert ctx.mcp_servers == []
    assert not Path(ctx.home_dir).exists()


# --- 原生路径的目标校验 --------------------------------------------------------


async def test_the_native_target_must_match_the_recorded_endpoint(
    auth_client: httpx.AsyncClient, tmp_path: Path, monkeypatch
):
    """地址换过之后：旧选择必须失败，旧令牌**不会**发到新地址。"""
    world = await _build_world(auth_client, "provider-endpoint")
    upstream = ScriptedUpstream({world.token: "原生", FAKE_TICKET: "替身"})

    scope = mcp_execution.build_scope(
        owner_id=world.owner_id,
        profile_id=world.profile.id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    async with SessionLocal() as session:
        selections = await mcp_execution.resolve_bindings(session, scope, world.profile)

    # 走真实入口换址：端点版本 +1，旧凭据据此失效。
    async with SessionLocal() as session:
        await identities.change_endpoint(
            session,
            owner_id=world.owner_id,
            server_id=world.server_id,
            expected_endpoint_revision=1,
            url="https://tools2.example.test/mcp",
            confirm=True,
        )
        await session.commit()

    decrypts: list[int] = []
    real_decrypt = mcp_service.decrypt

    def _counting(value):
        decrypts.append(1)
        return real_decrypt(value)

    monkeypatch.setattr(mcp_service, "decrypt", _counting)
    ctx = _make_ctx(world, tmp_path / "native")
    with pytest.raises(McpError) as excinfo:
        await _prepare(world, ctx, scope=scope, selections=selections)
    assert excinfo.value.status_code == 409
    # 旧令牌既没有解密，也没有发往任何地址。
    assert decrypts == []
    assert upstream.calls == []
    assert ctx.mcp_servers == []


# --- 授权与能力：两个实现都收不到调用 ------------------------------------------


async def _assert_both_rejected(world: World, tmp_path: Path, status: int) -> None:
    """同一组错误输入分别通过原生和替身入口，调用前应已被拒绝。"""
    fake = _make_fake()
    native_calls: list[str] = []

    async def native(item: mcp_execution.McpSelection, read_selected: PrepareReader) -> McpServerSpec:
        native_calls.append(item.slug)
        return await mcp_execution.prepare_native(item, read_selected)

    for name, prepare in (("native", native), ("relay", fake)):
        ctx = _make_ctx(world, tmp_path / name)
        with pytest.raises(McpError) as excinfo:
            await _prepare(world, ctx, prepare_one=prepare)
        assert excinfo.value.status_code == status
        assert not ctx.mcp_servers
        assert not Path(ctx.home_dir).exists()
    assert not native_calls
    assert not fake.calls


async def test_forged_ownership_reaches_neither_implementation(
    auth_client: httpx.AsyncClient, tmp_path: Path
):
    """把别人的服务与身份挂到自己的智能体上 → 两个实现都收不到调用。"""
    world = await _build_world(auth_client, "provider-forged")
    other = await register_user(auth_client, "provider-other")
    other_id = other["user"]["id"]
    other_service = await make_identity_service(
        auth_client,
        other["access_token"],
        name="别人的服务",
        slug="other",
        owner_id=other_id,
        url="https://other.example.test/mcp",
    )
    async with SessionLocal() as session:
        other_identity = await identities.create_identity(
            session,
            owner_id=other_id,
            server_id=other_service["id"],
            expected_endpoint_revision=1,
            name="别人的身份",
            label="首枚凭据",
            token=mcp_fixtures.random_token("other"),
            verifier=identity_verifier("PB", instance="https://other.example.test"),
        )
        await session.commit()
        other_identity_id = other_identity.id
    async with SessionLocal() as session:
        session.add(
            AgentMcpServer(
                agent_profile_id=world.profile.id,
                mcp_server_id=other_service["id"],
                position=0,
                identity_id=other_identity_id,
                exclusive=False,
            )
        )
        await session.commit()

    await _assert_both_rejected(world, tmp_path, 403)


async def test_a_disabled_identity_reaches_neither_implementation(
    auth_client: httpx.AsyncClient, tmp_path: Path
):
    """身份被停用 → 两个实现都收不到调用。"""
    world = await _build_world(auth_client, "provider-disabled")
    async with SessionLocal() as session:
        await identities.update_identity(
            session,
            owner_id=world.owner_id,
            server_id=world.server_id,
            identity_id=world.identity_id,
            version=1,
            enabled=False,
        )
        await session.commit()

    await _assert_both_rejected(world, tmp_path, 409)


async def test_an_unknown_combination_reaches_neither_implementation(
    auth_client: httpx.AsyncClient, tmp_path: Path
):
    """未实测的内核组合：替身就算正常返回，也**绕不过**公共能力判断。"""
    world = await _build_world(auth_client, "provider-unknown")
    async with SessionLocal() as session:
        row = await session.get(AgentProfile, world.profile.id)
        assert row is not None
        row.type_id = "claude-code"
        session.add(row)
        await session.commit()
        # 本轮实际执行的内核按**当前**的 profile 判定（不是旧快照）。
        world.profile = row

    await _assert_both_rejected(world, tmp_path, 422)


# --- 架构守卫 -----------------------------------------------------------------


def test_production_code_has_no_test_double_switch():
    """生产代码里不许出现测试替身、环境开关或独立服务。"""
    forbidden = (
        "prepare_fake",
        "test_mcp_execution_provider",
        "mcp_fixtures",
        "FAKE_TICKET",
        "relay.example.test",
    )
    for path in sorted(APP_DIR.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"{path.name} 引用了测试替身：{token}"


def test_adapters_do_not_import_the_runtime_layer():
    """适配器仍是叶子层：不得导入运行层（否则替身与准备逻辑会渗进适配器）。"""
    builtin = APP_DIR / "agents" / "builtin"
    patterns = ("app.runtime", "from ...runtime", "from ..runtime", "app.api")
    for path in sorted(builtin.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for pattern in patterns:
            assert pattern not in text, f"{path.name} 反向依赖了上层模块：{pattern}"
