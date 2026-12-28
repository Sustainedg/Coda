"""T07 收尾：执行安全的失败用例。

这一份文件里的每个用例都**先写成会失败的**，再逐条修实现：

* P0-1 旧执行路径必须明确拒绝 identity 服务；
* P0-2 每一项选择都要核对执行范围（不能只看第一条）；
* P0-3 受限读取要复核智能体的 ``mcp_revision``；
* P1-4 分配与换内核都要执行 ``mcp_compatibility`` 判断；
* P1-5 准备函数的返回值要校验（类型 / slug / transport / 必需性 / 地址安全）；
* P1-6 必需连接不接受缺失或未经验证的协议版本；
* P1-7 工具额度被可选服务耗尽时，必需服务不能被静默跳过；
* P1-8 必需项遇到空 mount 或内部同名覆盖时必须明确失败；
* 含密产物的受管写入 / 清理 / 遗留 / 并发隔离；
* 共享扫描项的兼容性不能被新路径破坏。
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from sqlmodel import select

from app.agents.base import AgentContext, AgentDefinition, Capabilities, Runtime
from app.agents.builtin.harness_mcp import McpPool
from app.agents.mcp import McpMount, McpServerSpec
from app.db import SessionLocal
from app.models import AgentMcpServer, AgentProfile, McpServer
from app.runtime import mcp as mcp_service
from app.runtime import mcp_execution
from app.runtime.mcp_common import McpError
import mcp_fixtures
from mcp_fixtures import identity_verifier, make_identity_service, register_user

auth_client = mcp_fixtures.auth_client

TOKEN_A1 = "{{SECRET_b6qk3zmw}}"


# --- 共用夹具 -----------------------------------------------------------------


async def _identity_service_and_binding(
    auth_client: httpx.AsyncClient, username: str = "safety-user"
):
    """一个用户 + 一个独立身份服务 + 一个绑定了它的智能体。"""
    user = await register_user(auth_client, username)
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="s-safety"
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
        id="safety-profile",
        name="安全智能体",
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
    return user, owner_id, service, identity_id, profile


class _StubDefinition(AgentDefinition):
    """只做测试用的假内核：mount 形状由用例决定。"""

    id = "safety-stub"
    name = "安全替身内核"
    runtime = Runtime.CLI
    executable = None
    provisioner = None
    capabilities = Capabilities(mcp=True)

    def __init__(self, mount: McpMount | None) -> None:
        self._mount = mount

    def build_invocation(self, ctx: AgentContext):  # pragma: no cover - 契约占位
        raise NotImplementedError

    def parse_line(self, line: str, run):  # pragma: no cover - 契约占位
        return ()

    def mcp_mount(self, ctx: AgentContext) -> McpMount | None:
        return self._mount

    def mcp_compatibility(self, transport: str, auth_mode: str):
        """测试替身：声明它支持「HTTP + 独立身份」这一组合。

        真实 CLI 内核继续保持 ``unknown``（不开放）——这里只是让用例能走到
        准备阶段，验证机制本身。
        """
        from app.agents.base import McpCompatibility

        if auth_mode in ("shared", "none"):
            return McpCompatibility("supported")
        if auth_mode == "identity" and transport == "http":
            return McpCompatibility("supported")
        return super().mcp_compatibility(transport, auth_mode)


def _forged_selection(base, *, scope=None, slug=None, transport=None, auth_mode=None):
    """照着一条真实选择造一条「形状不对」的选择项。"""
    return base.__class__(
        scope=scope if scope is not None else base.scope,
        service_id=base.service_id,
        slug=slug if slug is not None else base.slug,
        name=base.name,
        source_kind=base.source_kind,
        transport=transport if transport is not None else base.transport,
        auth_mode=auth_mode if auth_mode is not None else base.auth_mode,
        required=True,
    )


# --- P0-1：旧执行路径必须明确拒绝 identity 服务 -------------------------------


async def test_legacy_path_refuses_identity_services(auth_client: httpx.AsyncClient):
    """旧路径（没有 selections）绝不能把 identity 服务当成普通服务连出去。

    那等于**匿名**访问别人的私有服务：服务行里没有 env / headers，
    ``spec_from_row`` 会造出一个没有任何鉴权的规格。
    """
    _user, owner_id, service, identity_id, profile = await _identity_service_and_binding(
        auth_client, "safety-legacy-refuse"
    )
    definition = _StubDefinition(McpMount(home_name="stub-home"))
    ctx = AgentContext(agent_id=profile.id, agent_name="安全智能体", options={})
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await mcp_service.prepare_mcp_home(session, definition, profile, None, ctx)
    assert excinfo.value.status_code == 409
    assert ctx.mcp_servers == [], "不能让 identity 服务落进旧的共享解密路径"


async def test_legacy_path_still_allows_shared_scanned_items(
    auth_client: httpx.AsyncClient, tmp_path: Path
):
    """共享扫描项（内核配置里来的）不受影响：旧路径照旧能挂。"""
    user = await register_user(auth_client, "safety-scanned")
    owner_id = user["user"]["id"]
    # 扫描来的服务器：type_id 非空，属于某个内核的共享目录。
    async with SessionLocal() as session:
        session.add(
            McpServer(
                id="codex:github",
                name="github",
                slug="github",
                type_id="codex",
                source_kind="user",
                transport="stdio",
                command="npx",
                args=["-y", "server"],
                env_encrypted={},
                headers_encrypted={},
                enabled=True,
                available=True,
                owner_id=owner_id,
            )
        )
        session.add(
            McpServer(
                id="shared-plain",
                name="共享平台服务",
                slug="shared-plain",
                type_id=None,
                source_kind="manual",
                transport="stdio",
                command="npx",
                args=["-y", "server"],
                env_encrypted={},
                headers_encrypted={},
                enabled=True,
                available=True,
                owner_id=owner_id,
            )
        )
        await session.commit()
    profile = AgentProfile(
        id="scanned-profile",
        name="扫描项智能体",
        type_id="codex",
        owner_id=owner_id,
        memory_provider="basic_memory",
    )
    async with SessionLocal() as session:
        session.add(profile)
        await session.commit()
    async with SessionLocal() as session:
        session.add(
            AgentMcpServer(
                agent_profile_id=profile.id, mcp_server_id="codex:github", position=0
            )
        )
        session.add(
            AgentMcpServer(
                agent_profile_id=profile.id, mcp_server_id="shared-plain", position=1
            )
        )
        await session.commit()

    definition = _StubDefinition(McpMount(home_name="codex-home"))
    ctx = AgentContext(
        agent_id=profile.id,
        agent_name="扫描项智能体",
        home_dir=str(tmp_path / "home"),
    )
    async with SessionLocal() as session:
        warnings = await mcp_service.prepare_mcp_home(session, definition, profile, None, ctx)
    assert warnings == []
    assert [spec.slug for spec in ctx.mcp_servers] == ["github", "shared-plain"]
    assert all(spec.required is False for spec in ctx.mcp_servers)


# --- P0-2：每一项选择都要核对执行范围 -----------------------------------------


async def test_every_selection_is_scope_checked(auth_client: httpx.AsyncClient):
    """只检查第一条 selection 的范围是不够的：后面的项也要核对。"""
    _user, owner_id, service, identity_id, profile = await _identity_service_and_binding(
        auth_client, "safety-scope-all"
    )
    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=profile.id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    async with SessionLocal() as session:
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
    assert len(selections) == 1
    # 伪造一条属于**别的**范围的选择，排在第二条。
    other_scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=profile.id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    forged = _forged_selection(selections[0], scope=other_scope)
    definition = _StubDefinition(McpMount(home_name="stub-home"))
    ctx = AgentContext(agent_id=profile.id, agent_name="安全智能体", options={})
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await mcp_service.prepare_mcp_home(
                session,
                definition,
                profile,
                None,
                ctx,
                scope=scope,
                selections=[selections[0], forged],
            )
    assert excinfo.value.status_code == 409


# --- P0-3：受限读取要复核 mcp_revision -----------------------------------------


async def test_reader_rechecks_the_profile_revision(auth_client: httpx.AsyncClient):
    """选择之后智能体的分配版本变了 → 受限读取必须失败（不能拿旧凭据继续跑）。"""
    _user, owner_id, service, identity_id, profile = await _identity_service_and_binding(
        auth_client, "safety-revision"
    )
    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=profile.id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    async with SessionLocal() as session:
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
    # 分配版本变了（别的入口改了绑定）。
    async with SessionLocal() as session:
        row = await session.get(AgentProfile, profile.id)
        assert row is not None
        row.mcp_revision = int(row.mcp_revision or 0) + 1
        session.add(row)
        await session.commit()
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await mcp_service._selection_reader(scope, selections[0])
    assert excinfo.value.status_code == 409


# --- P1-4：分配与换内核都要做能力判断 -----------------------------------------


async def test_assignment_refuses_an_incompatible_kernel(auth_client: httpx.AsyncClient):
    """把 identity 服务分给「不支持 MCP」的内核 → 直接拒绝（分配前就拦）。"""
    user = await register_user(auth_client, "safety-compat-assign")
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client, user["access_token"], owner_id=owner_id, slug="s-compat"
    )
    from app.runtime import mcp_identities as identities

    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            expected_endpoint_revision=1,
            name="身份",
            label="凭据",
            token=TOKEN_A1,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
        identity_id = identity.id
    profile = AgentProfile(
        id="compat-profile",
        name="豆包智能体",
        type_id="doubao-cli",  # capabilities.mcp = False
        owner_id=owner_id,
        memory_provider="basic_memory",
    )
    async with SessionLocal() as session:
        session.add(profile)
        await session.commit()
    async with SessionLocal() as session:
        row = await session.get(AgentProfile, profile.id)
        assert row is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_service.replace_bindings(
                session,
                row,
                [mcp_service.Binding(service["id"], identity_id)],
                owner_id=owner_id,
                builtin_owner_id=owner_id,
            )
        assert excinfo.value.status_code == 422
        await session.rollback()


async def test_kernel_change_requires_explicit_unbind(auth_client: httpx.AsyncClient):
    """换到不兼容的内核时，要用户**先显式解绑**，不能静默删掉独立身份。"""
    user, owner_id, service, identity_id, profile = await _identity_service_and_binding(
        auth_client, "safety-compat-switch"
    )
    # 换成 doubao-cli（不支持 MCP）→ 必须失败并提示先解绑。
    response = await auth_client.patch(
        f"/api/agents/{profile.id}",
        json={"type_id": "doubao-cli"},
        headers={"Authorization": f"Bearer {user['access_token']}"},
    )
    assert response.status_code == 409, response.text
    async with SessionLocal() as session:
        row = await session.get(AgentProfile, profile.id)
        assert row is not None
        assert row.type_id == "openai-harness", "失败的换内核不能改掉原内核"
        links = (
            await session.execute(
                select(AgentMcpServer).where(
                    AgentMcpServer.agent_profile_id == profile.id
                )
            )
        ).scalars().all()
    assert len(links) == 1 and links[0].identity_id == identity_id


# --- P1-5：准备函数的返回值要校验 ---------------------------------------------


async def test_prepare_connections_validates_the_returned_spec(
    auth_client: httpx.AsyncClient
):
    """替身返回的规格必须与选择项对得上：类型 / slug / transport / 必需性 / 地址。"""
    _user, owner_id, service, identity_id, profile = await _identity_service_and_binding(
        auth_client, "safety-spec-check"
    )
    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=profile.id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    async with SessionLocal() as session:
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
    definition = _StubDefinition(McpMount(home_name="stub-home"))

    async def _wrong_slug(item, reader):
        return McpServerSpec(name="别的", slug="别的", transport="http", url="https://x.test/mcp")

    async def _wrong_transport(item, reader):
        return McpServerSpec(name=item.name, slug=item.slug, transport="stdio", command="npx")

    async def _not_a_spec(item, reader):
        return "我不是规格"

    async def _unsafe_url(item, reader):
        return McpServerSpec(
            name=item.name, slug=item.slug, transport="http", url="http://evil.test/mcp"
        )

    for fake in (_wrong_slug, _wrong_transport, _not_a_spec, _unsafe_url):
        with pytest.raises(McpError):
            await mcp_execution.prepare_connections(
                selections,
                definition=definition,
                reader_for=mcp_service._reader_factory(scope),
                prepare_one=fake,
            )


# --- P1-6：必需连接的协议版本 ---------------------------------------------------


async def test_required_connection_requires_a_known_protocol_version(tmp_path: Path):
    """必需项的 initialize 必须回一个**已知**的协议版本；缺失或陌生都要报错。"""
    from app.agents.builtin.harness_mcp import McpError as PoolError

    def _make_handler(version: str | None):
        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            result: dict = {"capabilities": {}}
            if version is not None:
                result["protocolVersion"] = version
            if payload.get("method") == "initialize":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": payload["id"], "result": result},
                )
            if payload.get("method") == "tools/list":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {
                            "tools": [
                                {
                                    "name": "ping",
                                    "description": "ping",
                                    "inputSchema": {"type": "object", "properties": {}},
                                }
                            ]
                        },
                    },
                )
            return httpx.Response(202)

        return httpx.MockTransport(handler)

    for version in (None, "1999-01-01"):
        spec = McpServerSpec(
            name="必需服务",
            slug="required-proto",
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
            client_factory=lambda v=version: httpx.AsyncClient(transport=_make_handler(v)),
        )
        with pytest.raises(PoolError):
            await pool.connect_all()
        await pool.close()


# --- P1-7：工具额度不能把必需服务挤掉 -----------------------------------------


async def test_optional_services_cannot_starve_a_required_one(tmp_path: Path):
    """可选服务先耗尽工具额度时，后面的必需服务不能被静默跳过。"""
    from app.agents.builtin.harness_mcp import McpError as PoolError
    from mcp_fixtures import FakeMcpUpstream

    upstream = FakeMcpUpstream(
        tools=[
            {
                "name": f"tool-{index}",
                "description": "多",
                "inputSchema": {"type": "object", "properties": {}},
            }
            for index in range(5)
        ]
    )
    optional = McpServerSpec(
        name="可选服务",
        slug="optional-many",
        transport="http",
        url="https://mcp.example.test/messages",
        required=False,
    )
    required = McpServerSpec(
        name="必需服务",
        slug="required-after",
        transport="http",
        url="https://mcp.example.test/messages",
        required=True,
    )
    ctx = AgentContext(
        agent_id="a1",
        agent_name="a",
        workspace_dir=str(tmp_path),
        mcp_servers=[optional, required],
    )
    pool = McpPool(
        ctx,
        connect_timeout=5,
        call_timeout=5,
        max_tools=2,
        client_factory=lambda: httpx.AsyncClient(transport=upstream.transport()),
    )
    with pytest.raises(PoolError):
        await pool.connect_all()
    await pool.close()


# --- P1-8：空 mount 与内部同名覆盖 --------------------------------------------


async def test_required_item_without_mount_fails(auth_client: httpx.AsyncClient):
    """内核没有可写的 MCP 配置位置，而本轮有**必需**项 → 明确失败。"""
    _user, owner_id, service, identity_id, profile = await _identity_service_and_binding(
        auth_client, "safety-empty-mount"
    )
    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=profile.id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    async with SessionLocal() as session:
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
    definition = _StubDefinition(None)  # mount 为空
    ctx = AgentContext(agent_id=profile.id, agent_name="安全智能体", options={})
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await mcp_service.prepare_mcp_home(
                session,
                definition,
                profile,
                None,
                ctx,
                scope=scope,
                selections=selections,
            )
    assert excinfo.value.status_code == 409


async def test_internal_task_card_cannot_shadow_a_required_item(
    auth_client: httpx.AsyncClient
):
    """内部任务卡的同名覆盖不能把**必需**项挤掉。

    用例里真的建一个标识叫 ``coda-task-card`` 的独立身份服务：
    它与平台内部的任务进度卡同名，注入任务卡时不能把必需项顶掉。
    """
    user = await register_user(auth_client, "safety-task-card")
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client,
        user["access_token"],
        owner_id=owner_id,
        slug=mcp_service.INTERNAL_TASK_CARD_SLUG,
    )
    from app.runtime import mcp_identities as identities

    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            expected_endpoint_revision=1,
            name="身份",
            label="凭据",
            token=TOKEN_A1,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
        identity_id = identity.id
    profile = AgentProfile(
        id="task-card-profile",
        name="同名智能体",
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
    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=profile.id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    async with SessionLocal() as session:
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
    assert selections[0].slug == mcp_service.INTERNAL_TASK_CARD_SLUG
    definition = _StubDefinition(McpMount(home_name="stub-home"))
    ctx = AgentContext(agent_id=profile.id, agent_name="同名智能体", options={})
    async with SessionLocal() as session:
        with pytest.raises(McpError) as excinfo:
            await mcp_service.prepare_mcp_home(
                session,
                definition,
                profile,
                None,
                ctx,
                scope=scope,
                selections=selections,
                task_card_context_id="ctx-1",
            )
    assert excinfo.value.status_code == 409


@pytest.mark.parametrize("case", ["scan", "query", "lan", "history", "other-manual"])
async def test_real_selection_preserves_shared_rules(client, case, tmp_path):
    """走对话使用的选择与受限读取，覆盖旧接口无法测到的兼容行为。"""
    from app.models import utcnow

    profile = AgentProfile(
        id="profile", name="测试", type_id="codex", owner_id="owner",
        deleted_at=utcnow() if case == "history" else None,
    )
    server = McpServer(
        id="shared", name="共享", slug="shared",
        owner_id="other" if case in ("scan", "other-manual") else profile.owner_id,
        type_id="codex" if case == "scan" else None,
        source_kind="user" if case == "scan" else "manual",
        transport="sse" if case == "query" else "http",
        url={"query": "https://tool.test/mcp?mode=local", "lan": "http://tool.test/mcp"}.get(
            case, "https://tool.test/mcp"
        ),
    )
    scope = mcp_execution.build_scope(
        owner_id=profile.owner_id, profile_id=profile.id, scenario=mcp_execution.McpScenario.CHAT,
    )
    ctx = AgentContext(agent_id=profile.id, agent_name=profile.name, home_dir=str(tmp_path))
    async with SessionLocal() as session:
        session.add_all([profile, server])
        await session.flush()
        session.add(AgentMcpServer(agent_profile_id=profile.id, mcp_server_id=server.id))
        await session.commit()
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
        await mcp_service.prepare_mcp_home(
            session, _StubDefinition(McpMount(home_name="test")), profile, None, ctx,
            scope=scope, selections=selections,
        )
    assert [s.url for s in ctx.mcp_servers] == ([] if case == "other-manual" else [server.url])


@pytest.mark.parametrize("slug", ["basic-memory", "Basic-Memory-Shared", mcp_service.INTERNAL_TASK_CARD_SLUG])
async def test_reserved_slug_rejected_before_reading_secrets(slug, monkeypatch):
    """必需连接与内置服务冲突，在取密或启动旧库前阻止。"""
    profile = AgentProfile(id="p", name="测试", type_id="openai-harness", memory_enabled=True)
    scope = mcp_execution.build_scope(
        owner_id=None, profile_id=profile.id, scenario=mcp_execution.McpScenario.CHAT,
    )
    item = mcp_execution.McpSelection(
        scope=scope, service_id="s", slug=slug, name="必需", source_kind="manual",
        transport="http", auth_mode="identity", required=True,
    )

    async def forbidden(*_):
        pytest.fail("内置标识冲突必须在取密前被拒绝")

    monkeypatch.setattr(mcp_service, "_selection_reader", forbidden)
    monkeypatch.setattr(mcp_service.agent_memory, "ensure_project", forbidden)
    with pytest.raises(McpError) as exc:
        await mcp_service.prepare_mcp_home(
            None, _StubDefinition(McpMount(home_name="test")), profile, None,
            AgentContext(agent_id="p", agent_name="测试"), scope=scope, selections=[item],
            task_card_context_id="card",
        )
    assert exc.value.status_code == 409
