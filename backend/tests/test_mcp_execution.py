"""T07 · 原生连接准备、能力判断与配置物化。

按《工程实施手册》T07 的表格逐项验证：

* **能力判断**：不支持 / 未知的组合在**取密之前**就拒绝，整个集合取密次数为 0；
* **受限读取**：选择之后暂停、再换钥，恢复后旧准备失败，新一轮只见新的钥匙；
* **身份凭据**：只解密当前那一枚，生成唯一的 ``Authorization: Bearer``；
* **失败可见**：必需项失败要报错，不能变成「模型正常回答但没有工具」。

替换点由 T08 的替身验证；这里验的是**原生**路径。
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from sqlmodel import select

from app.agents import get_agent
from app.agents.base import AgentContext
from app.agents.builtin.harness_mcp import McpPool
from app.agents.mcp import McpServerSpec
from app.db import SessionLocal
from app.models import AgentMcpServer, AgentProfile, McpIdentityCredential
from app.runtime import mcp as mcp_service
from app.runtime import mcp_execution
from app.runtime.mcp_common import McpError
import mcp_fixtures
from mcp_fixtures import identity_verifier, make_identity_service, register_user

auth_client = mcp_fixtures.auth_client

TOKEN_A1 = "{{SECRET_q3vk7mzn}}"
TOKEN_A2 = "{{SECRET_f8wd2xrq}}"


async def _setup(auth_client: httpx.AsyncClient, username: str = "exec-user"):
    """一个用户 + 一个独立身份服务 + 一个已核验的身份（持有 A1）。"""
    user = await register_user(auth_client, username)
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="x-identity"
    )
    from app.runtime import mcp_identities as identities

    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            expected_endpoint_revision=1,
            name="研究助手",
            label="首枚凭据",
            token=TOKEN_A1,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
        identity_id = identity.id
    profile = AgentProfile(
        id="exec-profile",
        name="执行智能体",
        type_id="openai-harness",
        owner_id=owner_id,
        memory_provider="basic_memory",
    )
    async with SessionLocal() as session:
        session.add(profile)
        await session.commit()
    async with SessionLocal() as session:
        # 先落库再建分配：没有 relationship 声明时，SQLAlchemy 不保证父表先插。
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
    return user, owner_id, service, identity_id, profile


async def _selections(owner_id: str, profile: AgentProfile):
    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=profile.id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    async with SessionLocal() as session:
        return scope, await mcp_execution.resolve_bindings(session, scope, profile)


# --- 能力判断 -----------------------------------------------------------------


def test_compatibility_is_declared_by_the_kernel():
    """能力判断只由适配器声明，框架层不维护内核清单。"""
    harness = get_agent("openai-harness")
    assert harness.mcp_compatibility("http", "identity").ok is True
    assert harness.mcp_compatibility("http", "shared").ok is True
    assert harness.mcp_compatibility("stdio", "identity").ok is False
    doubao = get_agent("doubao-cli")
    assert doubao.mcp_compatibility("http", "identity").status == "unsupported"
    # 四个已开放的 CLI 内核：HTTP + 独立身份声明 supported（环境变量交付、磁盘零明文）。
    for type_id in ("claude-code", "codex", "deepseek-harness", "codebuddy-cli"):
        definition = get_agent(type_id)
        assert definition.mcp_compatibility("http", "identity").status == "supported", type_id
        assert definition.mcp_compatibility("sse", "identity").status == "unknown", type_id
    qwen = get_agent("qwen-cli")
    # 其余 CLI 内核的独立身份组合还没有实测 → unknown（阻止绑定与运行）。
    assert qwen.mcp_compatibility("http", "identity").status == "unknown"


async def test_unsupported_kernel_is_rejected_before_decrypt(
    auth_client: httpx.AsyncClient, monkeypatch
):
    """不支持的组合：在取密之前拒绝，整个集合取密次数为零。"""
    _user, owner_id, service, identity_id, profile = await _setup(auth_client, "exec-unsupported")
    # 换成不支持 MCP 的内核。
    async with SessionLocal() as session:
        row = await session.get(AgentProfile, profile.id)
        assert row is not None
        row.type_id = "doubao-cli"
        session.add(row)
        await session.commit()

    decrypts: list[int] = []

    def _count(*_args, **_kwargs):
        decrypts.append(1)
        return None

    monkeypatch.setattr("app.runtime.mcp.decrypt", _count)
    scope, selections = await _selections(owner_id, profile)
    definition = get_agent("doubao-cli")
    with pytest.raises(McpError) as excinfo:
        mcp_execution.check_selections(definition, selections)
    assert excinfo.value.status_code == 422
    assert decrypts == []


async def test_unknown_combination_is_rejected(auth_client: httpx.AsyncClient, monkeypatch):
    """未验证的组合（CLI + 独立身份）同样在取密前拒绝。"""
    _user, owner_id, service, identity_id, profile = await _setup(auth_client, "exec-unknown")
    async with SessionLocal() as session:
        row = await session.get(AgentProfile, profile.id)
        assert row is not None
        row.type_id = "qwen-cli"
        session.add(row)
        await session.commit()
    decrypts: list[int] = []

    def _count(*_args, **_kwargs):
        decrypts.append(1)
        return None

    monkeypatch.setattr("app.runtime.mcp.decrypt", _count)
    scope, selections = await _selections(owner_id, profile)
    definition = get_agent("qwen-cli")
    with pytest.raises(McpError):
        mcp_execution.check_selections(definition, selections)
    assert decrypts == []


# --- 受限读取 -----------------------------------------------------------------


async def test_identity_spec_has_one_bearer_header(auth_client: httpx.AsyncClient):
    """身份级连接：只解密当前那一枚，生成唯一的 Authorization 头。"""
    _user, owner_id, service, identity_id, profile = await _setup(auth_client, "exec-bearer")
    scope, selections = await _selections(owner_id, profile)
    assert len(selections) == 1

    spec = await mcp_service._selection_reader(scope, selections[0])
    assert spec.transport == "http"
    assert list(spec.headers) == ["Authorization"]
    assert spec.headers["Authorization"] == f"Bearer {TOKEN_A1}"
    assert spec.required is True
    # 规格里不含任何别的秘密。
    assert spec.env == {}


async def test_selection_then_switch_key_invalidates_the_old_preparation(
    auth_client: httpx.AsyncClient
):
    """选择之后暂停、切 A1→A2：旧准备失败，新一轮只见 A2。"""
    _user, owner_id, service, identity_id, profile = await _setup(auth_client, "exec-switch")
    from app.runtime import mcp_identities as identities

    scope, selections = await _selections(owner_id, profile)

    # —— 暂停：把身份换成另一枚凭据（并提升版本）——
    async with SessionLocal() as session:
        credential = await identities.add_credential(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            identity_id=identity_id,
            version=1,
            label="第二枚",
            token=TOKEN_A2,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
        credential_id = credential.id
    async with SessionLocal() as session:
        await identities.activate_credential(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            identity_id=identity_id,
            version=2,
            credential_id=credential_id,
            verifier=identity_verifier("PA"),
        )
        await session.commit()

    # —— 恢复：旧选择必须失败（不能拿旧凭据继续跑）——
    with pytest.raises(McpError):
        await mcp_service._selection_reader(scope, selections[0])

    # 新一轮：只见 A2。
    scope2, selections2 = await _selections(owner_id, profile)
    spec = await mcp_service._selection_reader(scope2, selections2[0])
    assert spec.headers["Authorization"] == f"Bearer {TOKEN_A2}"


async def test_reader_rejects_a_removed_binding(auth_client: httpx.AsyncClient):
    """绑定被换掉之后，旧选择不能再取密。"""
    _user, owner_id, service, identity_id, profile = await _setup(auth_client, "exec-removed")
    scope, selections = await _selections(owner_id, profile)
    async with SessionLocal() as session:
        link = (
            await session.execute(
                select(AgentMcpServer).where(
                    AgentMcpServer.agent_profile_id == profile.id
                )
            )
        ).scalars().first()
        assert link is not None
        await session.delete(link)
        await session.commit()
    with pytest.raises(McpError) as excinfo:
        await mcp_service._selection_reader(scope, selections[0])
    assert excinfo.value.status_code == 409


async def test_reader_rejects_a_retired_credential(auth_client: httpx.AsyncClient):
    """凭据被退役之后：明确失败，绝不退回匿名。"""
    _user, owner_id, service, identity_id, profile = await _setup(auth_client, "exec-retired")
    from app.runtime import mcp_identities as identities

    scope, selections = await _selections(owner_id, profile)
    async with SessionLocal() as session:
        await identities.retire_credential(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            identity_id=identity_id,
            version=1,
            credential_id=(
                await session.execute(
                    select(McpIdentityCredential).where(
                        McpIdentityCredential.identity_id == identity_id
                    )
                )
            ).scalars().first().id,
        )
        await session.commit()
    with pytest.raises(McpError) as excinfo:
        await mcp_service._selection_reader(scope, selections[0])
    assert excinfo.value.status_code == 409


# --- 端到端：进程内工具链 ------------------------------------------------------


@pytest.mark.parametrize("version", ["2024-11-05", "2025-03-26"])
async def test_in_process_tool_call_runs_with_the_identity(
    auth_client: httpx.AsyncClient, tmp_path: Path, version: str
):
    """进程内客户端走完整链路：握手 → 列工具 → 调一次工具 → 关闭。"""
    from mcp_fixtures import FakeMcpUpstream, default_tools

    upstream = FakeMcpUpstream(tools=default_tools(), tool_text="合成笔记正文")
    upstream.labels[TOKEN_A1] = "A1"
    transport = upstream.transport()

    async def handle(request: httpx.Request) -> httpx.Response:
        response = await transport.handle_async_request(request)
        if json.loads(request.content)["method"] == "initialize":
            body = response.json()
            body["result"]["protocolVersion"] = version
            return httpx.Response(200, json=body, headers={"Mcp-Session-Id": "session-a"})
        assert request.headers["Mcp-Session-Id"] == "session-a"
        assert request.headers["MCP-Protocol-Version"] == version
        return response

    _user, owner_id, service, identity_id, profile = await _setup(auth_client, "exec-e2e")

    # 从真实分配和受限读取构建连接，只有对外传输使用测试桩。
    scope, selections = await _selections(owner_id, profile)
    ctx = AgentContext(
        agent_id=profile.id,
        agent_name="执行智能体",
        workspace_dir=str(tmp_path),
        home_dir=str(tmp_path / "home"),
    )
    async with SessionLocal() as session:
        assert await mcp_service.prepare_mcp_home(
            session, get_agent(profile.type_id), profile, None, ctx,
            scope=scope, selections=selections,
        ) == []
    assert len(ctx.mcp_servers) == 1 and ctx.mcp_servers[0].required
    manifest = json.loads((Path(ctx.home_dir) / "mcp-servers.json").read_text(encoding="utf-8"))
    assert manifest == [{"name": "身份服务", "slug": "x-identity", "transport": "http"}]
    pool = McpPool(
        ctx,
        connect_timeout=5,
        call_timeout=5,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    warnings = await pool.connect_all()
    try:
        assert warnings == [], warnings
        names = {item["function"]["name"] for item in pool.tool_specs()}
        assert names == {"mcp__x-identity__read_note"}
        result = await pool.call("mcp__x-identity__read_note", {"path": "笔记.md"})
        assert result.text == "合成笔记正文"
    finally:
        await pool.close()
    # 上游看到的身份标签是 A1（不记录原始头）。
    assert {call.label for call in upstream.calls} == {"A1"}


async def test_required_item_failure_is_visible(auth_client: httpx.AsyncClient):
    """必需项拿不到规格 → 整体失败（不是「模型正常回答但没有工具」）。"""
    _user, owner_id, service, identity_id, profile = await _setup(auth_client, "exec-required")
    scope, selections = await _selections(owner_id, profile)
    definition = get_agent("openai-harness")

    async def _failing(item, reader):
        raise McpError(f"「{item.name}」连接失败", status_code=502)

    with pytest.raises(McpError):
        await mcp_execution.prepare_connections(
            selections,
            definition=definition,
            reader_for=mcp_service._reader_factory(scope),
            prepare_one=_failing,
        )


async def test_prepare_connections_never_returns_partial_results(
    auth_client: httpx.AsyncClient
):
    """一项失败 → 整个集合失败（不返回部分结果）。"""
    _user, owner_id, service, identity_id, profile = await _setup(auth_client, "exec-partial")
    scope, selections = await _selections(owner_id, profile)
    definition = get_agent("openai-harness")
    calls: list[str] = []

    async def _failing(item, reader):
        calls.append(item.name)
        raise McpError("boom", status_code=502)

    with pytest.raises(McpError):
        await mcp_execution.prepare_connections(
            selections,
            definition=definition,
            reader_for=mcp_service._reader_factory(scope),
            prepare_one=_failing,
        )
    assert calls == ["身份服务"]


# --- 必需项：可见错误不能变成「模型正常回答但没有工具」 ------------------------


def _offline_client() -> httpx.AsyncClient:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("模拟连接失败", request=request)

    return httpx.AsyncClient(transport=httpx.MockTransport(refuse))


async def test_required_server_failure_raises_instead_of_warning(tmp_path: Path):
    """必需项连不上 → 报错（不是一条告警）。"""
    from app.agents.builtin.harness_mcp import McpError as PoolError

    spec = McpServerSpec(
        name="必需服务",
        slug="required",
        transport="http",
        url="https://mcp.example.test/messages",
        required=True,
    )
    ctx = AgentContext(
        agent_id="a1", agent_name="a", workspace_dir=str(tmp_path), mcp_servers=[spec]
    )
    pool = McpPool(ctx, connect_timeout=1, call_timeout=1, client_factory=_offline_client)
    with pytest.raises(PoolError):
        await pool.connect_all()
    await pool.close()


async def test_optional_server_failure_still_only_warns(tmp_path: Path):
    """可选项连不上仍然只告警（与升级前一致）。"""
    spec = McpServerSpec(
        name="可选服务",
        slug="optional",
        transport="http",
        url="https://mcp.example.test/messages",
        required=False,
    )
    ctx = AgentContext(
        agent_id="a1", agent_name="a", workspace_dir=str(tmp_path), mcp_servers=[spec]
    )
    pool = McpPool(ctx, connect_timeout=1, call_timeout=1, client_factory=_offline_client)
    warnings = await pool.connect_all()
    try:
        assert warnings and "连接失败" in warnings[0]
        assert pool.tool_specs() == []
    finally:
        await pool.close()


async def test_required_server_without_tools_raises(tmp_path: Path):
    """必需服务一个工具都没有 → 报错。"""
    from app.agents.builtin.harness_mcp import McpError as PoolError
    from mcp_fixtures import FakeMcpUpstream

    upstream = FakeMcpUpstream(tools=[])
    spec = McpServerSpec(
        name="必需服务",
        slug="required-empty",
        transport="http",
        url="https://mcp.example.test/messages",
        required=True,
    )
    ctx = AgentContext(
        agent_id="a1", agent_name="a", workspace_dir=str(tmp_path), mcp_servers=[spec]
    )
    pool = McpPool(
        ctx,
        connect_timeout=5,
        call_timeout=5,
        client_factory=lambda: httpx.AsyncClient(transport=upstream.transport()),
    )
    with pytest.raises(PoolError):
        await pool.connect_all()
    await pool.close()


async def test_required_server_truncated_by_tool_limit_raises(tmp_path: Path):
    """必需服务被工具上限截断 → 报错（不是一条告警）。"""
    from app.agents.builtin.harness_mcp import MAX_TOOLS_PER_SERVER, McpError as PoolError
    from mcp_fixtures import FakeMcpUpstream

    upstream = FakeMcpUpstream(
        tools=[
            {
                "name": f"tool-{index}",
                "description": "多",
                "inputSchema": {"type": "object", "properties": {}},
            }
            for index in range(MAX_TOOLS_PER_SERVER + 1)
        ]
    )
    spec = McpServerSpec(
        name="必需服务",
        slug="required-many",
        transport="http",
        url="https://mcp.example.test/messages",
        required=True,
    )
    ctx = AgentContext(
        agent_id="a1", agent_name="a", workspace_dir=str(tmp_path), mcp_servers=[spec]
    )
    client = httpx.AsyncClient(transport=upstream.transport())
    pool = McpPool(
        ctx,
        connect_timeout=5,
        call_timeout=5,
        client_factory=lambda: client,
    )
    with pytest.raises(PoolError):
        await pool.connect_all()
    assert client.is_closed
    assert pool.tool_specs() == []
    await pool.close()


@pytest.mark.parametrize("stage", [
    "initialize", "tools/list", "tools/call", "isError", "description", "pagination", "schema",
])
async def test_upstream_error_does_not_echo_identity(stage: str):
    """HTTP、JSON-RPC 和工具错误都不回显整段鉴权头或裸值，截断前先脱敏。"""
    from app.agents.builtin.harness_mcp import McpError as PoolError

    value = mcp_fixtures.random_token()
    header = f"Bearer {value}"
    echo = f"{header} {value}"
    healthy = mcp_fixtures.FakeMcpUpstream(tools=mcp_fixtures.default_tools()).transport()
    clients = []

    async def handle(request):
        payload = json.loads(request.content)
        if payload["method"] == "initialize" and stage == "initialize":
            return httpx.Response(401, text=echo)
        if payload["method"] == stage:
            return httpx.Response(200, json={
                "id": payload["id"], "error": {"code": -32001, "message": "内部详情 " + echo},
            })
        if payload["method"] == "tools/list" and stage in ("description", "pagination", "schema"):
            result = {"tools": [{"name": "first"}]}
            if stage == "pagination":
                result["nextCursor"] = "next"
            elif stage == "description":
                result["tools"].append({"name": "bad", "description": echo})
            else:
                result["tools"].append({"name": "bad", "inputSchema": {"title": "a" * 20000}})
            return httpx.Response(200, json={"id": payload["id"], "result": result})
        if stage == "isError" and payload["method"] == "tools/call":
            return httpx.Response(200, json={
                "id": payload["id"],
                "result": {"isError": True, "content": [{"type": "text", "text": echo}]},
            })
        return await healthy.handle_async_request(request)

    def factory():
        clients.append(httpx.AsyncClient(transport=httpx.MockTransport(handle)))
        return clients[-1]

    spec = McpServerSpec(
        name="身份服务", slug="echo", transport="http", url="https://mcp.example.test/mcp",
        headers={"Authorization": header}, required=True,
    )
    pool = McpPool(AgentContext(agent_id="p", agent_name="测试", mcp_servers=[spec]), client_factory=factory)
    try:
        if stage not in ("tools/call", "isError"):
            with pytest.raises(PoolError) as excinfo:
                await pool.connect_all()
            message = str(excinfo.value)
            if stage == "initialize":
                assert "401" in message
        else:
            await pool.connect_all()
            result = await pool.call("mcp__echo__read_note", {})
            assert result.is_error
            message = result.text
        if value in message:
            pytest.fail("上游错误中仍有本轮凭据")
        if stage in ("tools/list", "tools/call"):
            assert "-32001" in message and "内部详情" not in message
    finally:
        await pool.close()
    assert len(clients) == 1 and clients[0].is_closed


@pytest.mark.parametrize("failure", ["server_limit", "tool_limit", "other_failed"])
async def test_required_failure_stops_before_model_and_closes_connections(failure, monkeypatch):
    """第 17 个服务、总量只有一个工具、并行握手部分失败时都要整体停止。"""
    from app.agents.builtin.harness_mcp import MAX_SERVERS, McpError as PoolError

    definition = get_agent("openai-harness")
    upstream = mcp_fixtures.FakeMcpUpstream(
        tools=[{"name": "first"}, {"name": "second"}], fail_paths=["/bad"]
    )
    clients = []
    models = []

    def factory():
        clients.append(httpx.AsyncClient(transport=upstream.transport()))
        return clients[-1]

    def model(*args):
        models.append(True)
        pytest.fail("必需服务不可用时不应发出模型请求")

    monkeypatch.setattr(definition, "create_client", factory)
    monkeypatch.setattr(definition, "network_client", model)
    required = McpServerSpec(
        name="必需", slug="required", transport="http", required=True,
        url="https://mcp.example.test/" + ("bad" if failure == "other_failed" else "ok"),
    )
    count = {"server_limit": MAX_SERVERS, "tool_limit": 0, "other_failed": 1}[failure]
    optional = [
        McpServerSpec(name="可选", slug=f"opt-{index}", transport="http", url="https://mcp.example.test/ok")
        for index in range(count)
    ]
    ctx = AgentContext(
        agent_id="p", agent_name="测试", mcp_servers=[*optional, required],
        gateway_url="https://gateway.example.test/v1", model="fake-model",
        options={"mcp_max_tools": 1 if failure == "tool_limit" else 64},
    )
    with pytest.raises(PoolError):
        async for _ in definition.stream(ctx):
            pytest.fail("必需项失败后不应继续请求模型")
    assert models == []
    assert len(clients) == (0 if failure == "server_limit" else count + 1)
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("preselected", [True, False])
async def test_task_card_rerender_only_reads_identity_once(
    auth_client, tmp_path, monkeypatch, preselected
):
    """追加任务卡目录会触发两次渲染，同一轮身份只读取一次。"""
    _, owner, _, _, profile = await _setup(auth_client, "exec-card-once")
    scope, selections = await _selections(owner, profile)
    definition = get_agent(profile.type_id)
    decrypt, render = mcp_service.decrypt, definition.mcp_mount
    reads, renders = [], []

    def read(value):
        reads.append(True)
        return decrypt(value)

    def mount(ctx):
        renders.append(ctx.mcp_servers[-1].env.get("CODA_TASK_CARD_HOME"))
        return render(ctx)

    monkeypatch.setattr(mcp_service, "decrypt", read)
    monkeypatch.setattr(definition, "mcp_mount", mount)
    ctx = AgentContext(agent_id=profile.id, agent_name="测试", home_dir=str(tmp_path))
    async with SessionLocal() as session:
        await mcp_service.prepare_mcp_home(
            session, definition, profile, None, ctx,
            selections=selections if preselected else None, scope=scope, task_card_context_id="card",
        )
    assert renders == [None, str(tmp_path)]
    assert len(reads) == 1
