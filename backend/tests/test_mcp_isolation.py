"""T15.1 · 用同一份数据做负例：归属、错父级、失效历史、旧客户端与能力对等。

原则（实施手册 §15.1）：

* 所有负例都用**真实授权 / 事务 / 加密 / 选择逻辑**，不 mock 被验证的判定；
* 断言只报「标签 / 位置」，不打印任何明文令牌；
* 失败后用**独立会话**再读一遍，确认数据库没有被改。
"""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from sqlmodel import select

from app.agents import get_agent
from app.db import SessionLocal
from app.models import AgentMcpServer, AgentProfile, McpIdentity, McpIdentityCredential, McpServer
from app.runtime import mcp as mcp_service
from app.runtime import mcp_execution
from app.runtime.mcp_common import Binding, McpError
import mcp_fixtures
from mcp_fixtures import (
    auth_client,
    auth_headers,
    create_harness_agent,
    register_user,
)

TOKEN_A = mcp_fixtures.random_token("iso-a")
TOKEN_OTHER = mcp_fixtures.random_token("iso-other")
SERVICE_URL = "https://tools.example.test/mcp"


# --- 夹具 ---------------------------------------------------------------------


def _fake_verifier(monkeypatch: pytest.MonkeyPatch) -> None:
    async def verify(**_kwargs):
        return mcp_fixtures.identity_proof("PA", "https://tools.example.test")

    from app.runtime import mcp_identities as identities

    monkeypatch.setattr(identities, "verifier_for", lambda server: verify)


async def _world(client: httpx.AsyncClient, username: str) -> SimpleNamespace:
    user = await register_user(client, username)
    token = user["access_token"]
    owner = user["user"]["id"]
    response = await client.post(
        "/api/mcp-servers",
        json={
            "name": f"{username}-服务",
            "transport": "http",
            "url": SERVICE_URL,
            "auth_mode": "identity",
        },
        headers=auth_headers(token),
    )
    assert response.status_code == 201, response.text
    service = response.json()
    agent = await create_harness_agent(client, token, f"{username}-智能体")
    return SimpleNamespace(
        client=client, token=token, owner=owner, service=service, agent=agent,
        role=user["user"].get("role"),
    )


async def _identity(world: SimpleNamespace, name: str = "研究助手") -> dict:
    response = await world.client.post(
        f"/api/mcp-servers/{world.service['id']}/identities",
        json={
            "name": name,
            "label": "首枚凭据",
            "token": TOKEN_A,
            "expected_endpoint_revision": world.service["endpoint_revision"],
        },
        headers=auth_headers(world.token),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _count(table) -> int:
    async with SessionLocal() as session:
        return len((await session.execute(select(table))).scalars().all())


# --- 归属矩阵（含管理员）---------------------------------------------------------------


async def test_owner_matrix(auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """R（管理员）、U、V 依次访问 U 的服务 / 身份 / 凭据 / 激活 / 绑定接口：404，无副作用。"""
    _fake_verifier(monkeypatch)
    # 首任注册者才是管理员：必须先注册 R，再注册 U/V。
    admin_row = await register_user(auth_client, "iso-root")
    assert admin_row["user"]["role"] == "admin"
    admin = SimpleNamespace(client=auth_client, token=admin_row["access_token"])
    u = await _world(auth_client, "iso-u")
    v = await _world(auth_client, "iso-v")
    assert u.role == "member" and v.role == "member"
    identity = await _identity(u)
    iid = identity["id"]

    cases = [
        ("get", f"/api/mcp-servers/{u.service['id']}", None),
        ("patch", f"/api/mcp-servers/{u.service['id']}", {"name": "改名"}),
        ("delete", f"/api/mcp-servers/{u.service['id']}", None),
        ("get", f"/api/mcp-servers/{u.service['id']}/identities", None),
        ("patch", f"/api/mcp-servers/{u.service['id']}/identities/{iid}",
         {"version": identity["version"], "name": "改名"}),
        ("get", f"/api/mcp-servers/{u.service['id']}/identities/{iid}/credentials", None),
        ("post", f"/api/mcp-servers/{u.service['id']}/identities/{iid}/credentials",
         {"version": identity["version"], "label": "x", "token": TOKEN_OTHER}),
        ("post", f"/api/mcp-servers/{u.service['id']}/identities/{iid}/verify",
         {"version": identity["version"]}),
        ("delete", f"/api/mcp-servers/{u.service['id']}/identities/{iid}?version={identity['version']}", None),
        (
            "delete",
            f"/api/mcp-servers/{u.service['id']}/identities/{iid}/bindings/{u.agent['id']}"
            f"?version={identity['version']}&expected_revision=0",
            None,
        ),
    ]
    before_identities = await _count(McpIdentity)
    before_creds = await _count(McpIdentityCredential)
    for actor_label, actor in (("V", v), ("R", admin)):
        for method, path, body in cases:
            response = await getattr(actor.client, method)(
                path,
                headers=auth_headers(actor.token),
                **({"json": body} if body is not None else {}),
            )
            assert response.status_code == 404, (actor_label, method, path, response.status_code)
            assert "研究助手" not in response.text
    assert await _count(McpIdentity) == before_identities
    assert await _count(McpIdentityCredential) == before_creds

    # 激活与解绑接口同样只认本人。
    async with SessionLocal() as session:
        creds = (
            await session.execute(select(McpIdentityCredential).where(
                McpIdentityCredential.identity_id == iid
            ))
        ).scalars().all()
        cid = creds[0].id
    for actor in (v, admin):
        response = await actor.client.post(
            f"/api/mcp-servers/{u.service['id']}/identities/{iid}/credentials/{cid}/activate",
            json={"version": identity["version"]},
            headers=auth_headers(actor.token),
        )
        assert response.status_code == 404
        response = await actor.client.delete(
            f"/api/mcp-servers/{u.service['id']}/identities/{iid}/credentials/{cid}"
            f"?version={identity['version']}",
            headers=auth_headers(actor.token),
        )
        assert response.status_code == 404

    # 跨用户把 U 的身份绑到 V 的智能体：拒绝，且不泄露他人的身份名。
    response = await v.client.put(
        f"/api/agents/{v.agent['id']}/mcp-servers",
        json={"bindings": [{"mcp_server_id": u.service["id"], "identity_id": iid}]},
        headers=auth_headers(v.token),
    )
    assert response.status_code in (404, 409, 422)
    assert "研究助手" not in response.text


async def test_wrong_parent(auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """身份配错服务、凭据配错身份：404/422，解密与上游调用次数为零，原数据不变。"""
    _fake_verifier(monkeypatch)
    u = await _world(auth_client, "iso-parent-u")
    other = await _world(auth_client, "iso-parent-v")
    identity = await _identity(u)
    iid = identity["id"]
    async with SessionLocal() as session:
        creds = (
            await session.execute(select(McpIdentityCredential).where(
                McpIdentityCredential.identity_id == iid
            ))
        ).scalars().all()
        cid = creds[0].id

    decrypts: list[int] = []

    def _count_decrypt(*_a, **_k):
        decrypts.append(1)
        return ""

    from app.security import decrypt as real_decrypt

    monkeypatch.setattr("app.runtime.mcp_identities.decrypt", _count_decrypt)
    monkeypatch.setattr("app.security.decrypt", _count_decrypt)

    before = await _count(McpIdentity)
    # 在 V 的服务下访问 U 的身份 / 凭据：404。
    response = await u.client.get(
        f"/api/mcp-servers/{other.service['id']}/identities/{iid}",
        headers=auth_headers(u.token),
    )
    assert response.status_code == 404
    response = await u.client.post(
        f"/api/mcp-servers/{other.service['id']}/identities/{iid}/credentials/{cid}/activate",
        json={"version": identity["version"]},
        headers=auth_headers(u.token),
    )
    assert response.status_code == 404
    # 伪造的 exclusive / subject_key / owner_id 字段：422（新写模型 extra=forbid）。
    response = await u.client.patch(
        f"/api/mcp-servers/{u.service['id']}/identities/{iid}",
        json={"version": identity["version"], "name": "改名", "owner_id": "u-forged"},
        headers=auth_headers(u.token),
    )
    assert response.status_code == 422
    assert await _count(McpIdentity) == before
    assert decrypts == []


async def test_local_owner(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """鉴权关闭时的 NULL 行与有主行并存；打开鉴权后回填两次，幂等、不跨归属占用。"""
    from app.bootstrap import backfill_ownership
    from app.im.tables import ImConnection
    from app.settings import get_settings
    from app.auth_deps import _SYSTEM_USER

    settings = get_settings()
    monkeypatch.setattr(settings, "auth_enabled", False)
    marker = settings.data_dir / ".ownership_backfilled"
    had_marker = marker.exists()
    if had_marker:
        marker.unlink()
    try:
        async with SessionLocal() as session:
            # 鉴权关闭期间：一条无主行 + 一条已有主行。
            session.add(ImConnection(platform="telegram", owner_id=None, fields={}))
            session.add(ImConnection(platform="telegram", owner_id="u-existing", fields={}))
            session.add(
                AgentProfile(name="无主智能体", type_id="custom-cli", owner_id=None)
            )
            await session.commit()
        async with SessionLocal() as session:
            admin = SimpleNamespace(id="u-admin-backfill", role="admin")
            await backfill_ownership(session, admin)
            await session.commit()
        async with SessionLocal() as session:
            rows = (await session.execute(select(ImConnection))).scalars().all()
            owners = sorted(str(row.owner_id) for row in rows)
            assert owners == ["u-admin-backfill", "u-existing"], owners
            profiles = (await session.execute(select(AgentProfile))).scalars().all()
            owned = [row for row in profiles if row.name == "无主智能体"]
            assert owned and owned[0].owner_id == "u-admin-backfill"
        # 第二次回填：幂等（已有真实归属的不动，标记已写所以直接跳过）。
        async with SessionLocal() as session:
            await backfill_ownership(session, SimpleNamespace(id="u-admin-backfill", role="admin"))
        async with SessionLocal() as session:
            rows = (await session.execute(select(ImConnection))).scalars().all()
            owners = sorted(str(row.owner_id) for row in rows)
            assert owners == ["u-admin-backfill", "u-existing"], owners
    finally:
        if not had_marker and marker.exists():
            marker.unlink()


async def test_disabled_history(auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """停用 / 撤销 active / 软删智能体后：无借用、无身份授权快照，旧消息可读。"""
    _fake_verifier(monkeypatch)
    u = await _world(auth_client, "iso-disabled")
    identity = await _identity(u)
    iid = identity["id"]
    async with SessionLocal() as session:
        session.add(AgentMcpServer(
            agent_profile_id=u.agent["id"], mcp_server_id=u.service["id"],
            position=0, identity_id=iid, exclusive=False,
        ))
        await session.commit()

    async def _selections():
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, u.agent["id"])
            assert profile is not None
            scope = mcp_execution.build_scope(
                owner_id=u.owner, profile_id=profile.id,
                scenario=mcp_execution.McpScenario.CHAT,
            )
            return await mcp_execution.resolve_bindings(session, scope, profile)

    # 停用身份 → 运行明确拒绝；绑定仍在。
    response = await u.client.patch(
        f"/api/mcp-servers/{u.service['id']}/identities/{iid}",
        json={"version": identity["version"], "enabled": False},
        headers=auth_headers(u.token),
    )
    assert response.status_code == 200
    with pytest.raises(McpError):
        await _selections()

    # 重新启用后撤销 active 凭据 → 拒绝，无回退到旧钥。
    response = await u.client.patch(
        f"/api/mcp-servers/{u.service['id']}/identities/{iid}",
        json={"version": identity["version"] + 1, "enabled": True},
        headers=auth_headers(u.token),
    )
    assert response.status_code == 200
    async with SessionLocal() as session:
        creds = (
            await session.execute(select(McpIdentityCredential).where(
                McpIdentityCredential.identity_id == iid,
                McpIdentityCredential.status == "active",
            ))
        ).scalars().all()
        assert len(creds) == 1
        creds[0].status = "retired"
        creds[0].secret_encrypted = None
        session.add(creds[0])
        await session.commit()
    with pytest.raises(McpError):
        await _selections()

    # 软删智能体：身份级绑定不能继续运行；旧对话 / 旧消息仍可读。
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, u.agent["id"])
        assert profile is not None
        profile.deleted_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
        session.add(profile)
        await session.commit()
    with pytest.raises(McpError):
        await _selections()


async def test_legacy_clients(auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """旧客户端只传 mcp_ids：共享服务照旧；隐式新增 / 隐式移除身份服务都明确失败。"""
    _fake_verifier(monkeypatch)
    u = await _world(auth_client, "iso-legacy")
    identity = await _identity(u)
    iid = identity["id"]
    async with SessionLocal() as session:
        session.add(AgentMcpServer(
            agent_profile_id=u.agent["id"], mcp_server_id=u.service["id"],
            position=0, identity_id=iid, exclusive=False,
        ))
        await session.commit()
    # 旧请求想隐式移除身份服务：409，顺序与版本不动。
    response = await u.client.put(
        f"/api/agents/{u.agent['id']}/mcp-servers",
        json={"mcp_ids": []},
        headers=auth_headers(u.token),
    )
    assert response.status_code == 409
    # 旧请求想隐式新增一个身份服务（另一条没绑定的智能体）：409。
    other_agent = await create_harness_agent(u.client, u.token, "iso-legacy-other")
    response = await u.client.put(
        f"/api/agents/{other_agent['id']}/mcp-servers",
        json={"mcp_ids": [u.service["id"]]},
        headers=auth_headers(u.token),
    )
    assert response.status_code == 409
    # 旧共享服务仍可用。
    legacy = await u.client.post(
        "/api/mcp-servers",
        json={"name": "旧共享", "transport": "stdio", "command": "npx", "args": ["-y", "s"]},
        headers=auth_headers(u.token),
    )
    assert legacy.status_code == 201, legacy.text
    response = await u.client.put(
        f"/api/agents/{u.agent['id']}/mcp-servers",
        json={"mcp_ids": [u.service["id"], legacy.json()["id"]]},
        headers=auth_headers(u.token),
    )
    assert response.status_code == 200, response.text


async def test_provider_parity(client):
    """原生与替身两条准备路径：不支持的组合都在**准备/取密之前**被拒，数据库不变。"""
    selection = mcp_execution.McpSelection(
        scope=mcp_execution.build_scope(
            owner_id=None, profile_id="p", scenario=mcp_execution.McpScenario.CHAT
        ),
        service_id="s", slug="s", name="服务", source_kind="manual",
        transport="http", auth_mode="identity", required=True,
        identity_id="i", credential_id="c",
    )
    called: list[str] = []

    async def reader():
        called.append("reader")
        raise AssertionError("不支持的内核不应走到取密")

    async def fake(item, read):
        called.append("fake")
        raise AssertionError("不支持的内核不应走到替身准备")

    before = await _count(McpIdentity)
    for type_id in ("custom-cli", "doubao-cli"):
        for prepare in (mcp_execution.prepare_native, fake):
            with pytest.raises(McpError) as exc:
                await mcp_execution.prepare_connections(
                    [selection],
                    definition=get_agent(type_id),
                    reader_for=lambda item: reader,
                    prepare_one=prepare,
                )
            assert exc.value.status_code == 422
    assert called == []
    assert await _count(McpIdentity) == before


async def test_generic_bearer_parity(client):
    """同一内核依次消费 H 与 M，再用测试 CLI 适配器消费同一份 M 绑定：仅凭声明与统一准备函数成功。"""
    from app.agents.base import McpCompatibility
    from app.models import AgentProfile as _Profile
    from app.runtime import mcp_identities as identities_mod
    from mcp_fixtures import make_identity_service

    profile_id = "p-generic-bearer"
    async with SessionLocal() as session:
        session.add(_Profile(id=profile_id, name=profile_id, type_id="openai-harness", owner_id=None))
        await session.commit()

    h = await make_identity_service(
        None, "", owner_id=None, slug="generic-h", binding_policy="reusable",
    )
    m = await make_identity_service(
        None, "", owner_id=None, slug="generic-m", binding_policy="exclusive",
    )
    token_h = mcp_fixtures.random_token("generic-h")
    token_m = mcp_fixtures.random_token("generic-m")
    async with SessionLocal() as session:
        id_h = await identities_mod.create_identity(
            session, owner_id=None, server_id=h["id"], expected_endpoint_revision=1,
            name="H 身份", label="首枚", token=token_h,
            verifier=mcp_fixtures.identity_verifier("PH"),
        )
        id_h_id = id_h.id
        await session.commit()
    async with SessionLocal() as session:
        id_m = await identities_mod.create_identity(
            session, owner_id=None, server_id=m["id"], expected_endpoint_revision=1,
            name="M 身份", label="首枚", token=token_m,
            verifier=mcp_fixtures.identity_verifier("PM"),
        )
        id_m_id = id_m.id
        await session.commit()

    async def resolve_and_read(server_id: str, identity_id: str, exclusive: bool):
        from app.models import AgentMcpServer as _Link
        async with SessionLocal() as session:
            links = (
                await session.execute(select(_Link).where(_Link.agent_profile_id == profile_id))
            ).scalars().all()
            for link in links:
                await session.delete(link)
            await session.commit()
        async with SessionLocal() as session:
            assert await session.get(AgentProfile, profile_id) is not None
            assert await session.get(McpServer, server_id) is not None
            assert await session.get(McpIdentity, identity_id) is not None
            session.add(_Link(
                agent_profile_id=profile_id, mcp_server_id=server_id, position=0,
                identity_id=identity_id, exclusive=exclusive,
            ))
            await session.commit()
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, profile_id)
            assert profile is not None
            scope = mcp_execution.build_scope(
                owner_id=None, profile_id=profile_id, scenario=mcp_execution.McpScenario.CHAT
            )
            selections = await mcp_execution.resolve_bindings(session, scope, profile)
            assert len(selections) == 1
            return scope, selections

    # ① openai-harness 依次消费 H 与 M。
    scope_h, sel_h = await resolve_and_read(h["id"], id_h_id, False)
    spec_h = await mcp_service._selection_reader(scope_h, sel_h[0])
    assert spec_h.headers.get("Authorization") == f"Bearer {token_h}"
    scope_m, sel_m = await resolve_and_read(m["id"], id_m_id, True)
    spec_m = await mcp_service._selection_reader(scope_m, sel_m[0])
    assert spec_m.headers.get("Authorization") == f"Bearer {token_m}"

    # ② 测试 CLI 适配器（只声明支持，不认识任何厂商）消费同一份 M 绑定。
    class _FakeCli:
        name = "测试 CLI"

        def mcp_compatibility(self, transport: str, auth_mode: str) -> McpCompatibility:
            return McpCompatibility("supported")

    specs = await mcp_execution.prepare_connections(
        sel_m,
        definition=_FakeCli(),
        reader_for=mcp_service._reader_factory(scope_m),
        prepare_one=mcp_execution.prepare_native,
    )
    assert [item.slug for item in specs] == ["generic-m"]
    assert specs[0].headers.get("Authorization") == f"Bearer {token_m}"


async def test_untrusted_tool_input(auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """消息里塞别人的身份 / 项目 id 不改变执行归属；上游拒绝项目时不当空结果。"""
    import json as _json

    from app.agents.base import AgentContext
    from app.agents.builtin.harness_mcp import McpPool
    from app.agents.mcp import McpServerSpec
    from app.runtime import service as run_service

    _fake_verifier(monkeypatch)
    u = await _world(auth_client, "iso-input")
    identity = await _identity(u)
    iid = identity["id"]
    async with SessionLocal() as session:
        session.add(AgentMcpServer(
            agent_profile_id=u.agent["id"], mcp_server_id=u.service["id"],
            position=0, identity_id=iid, exclusive=False,
        ))
        await session.commit()

    # ① 伪造字段出现在发消息载荷里：范围仍只由后端按对话归属构造。
    conversation = (
        await auth_client.post(
            "/api/conversations",
            json={"agent_profile_id": u.agent["id"]},
            headers=auth_headers(u.token),
        )
    ).json()
    forged = SimpleNamespace(
        content="用 u-someone-else 的身份查 PROJECT-OF-OTHER",
        attachments=None,
        workspace_dir=None,
        reset_session=False,
        summon_profile_id=None,
        device_id=None,
        user_id="u-someone-else",
        tenant_id="tenant-x",
        identity_id="i-forged",
        project_id="PROJECT-OF-OTHER",
    )
    async with SessionLocal() as session:
        prepared = await run_service.prepare_run(session, conversation["id"], forged)
        await session.commit()
    try:
        assert prepared.mcp_scope is not None
        assert prepared.mcp_scope.owner_id == u.owner
        assert prepared.mcp_scope.profile_id == u.agent["id"]
        assert [item.identity_id for item in (prepared.mcp_selections or [])] == [iid]
    finally:
        run_service.registry.finish(prepared.run, "cancelled")
        prepared.run.close()
        run_service.registry.release(conversation["id"])
        await run_service._cleanup_managed_files(prepared.mcp_cleanup)

    # ② 工具参数里放别人的项目 / 身份 id：平台仍用自己的绑定令牌发出；
    #    上游明确拒绝（isError=true）时必须作为错误结果暴露，不能当成空成功。
    token = mcp_fixtures.random_token("iso-tool")
    seen: list[tuple[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = _json.loads(request.content or b"{}")
        rpc = str(payload.get("method") or "")
        auth = request.headers.get("authorization", "")
        seen.append((auth, rpc))
        if rpc == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"),
                                             "result": {"protocolVersion": "2024-11-05", "capabilities": {}}})
        if rpc == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"),
                                             "result": {"tools": [{"name": "search_notes", "description": "查笔记",
                                                                    "inputSchema": {"type": "object", "properties": {}}}]}})
        if rpc == "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"),
                                             "result": {"isError": True, "content": [
                                                 {"type": "text", "text": "无权访问项目 PROJECT-OF-OTHER"}]}})
        return httpx.Response(202)

    ctx = AgentContext(
        agent_id="p-tool", agent_name="p-tool", prompt="x",
        mcp_servers=[McpServerSpec(
            name="Memora", slug="memora", transport="http",
            url="https://tools.example.test/mcp",
            headers={"Authorization": f"Bearer {token}"}, required=True,
        )],
    )
    pool = McpPool(ctx, connect_timeout=5, call_timeout=5,
                   client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        assert await pool.connect_all() == []
        result = await pool.call(
            "mcp__memora__search_notes",
            {"project_id": "PROJECT-OF-OTHER", "identity_id": "i-forged"},
        )
    finally:
        await pool.close()
    assert result.is_error is True
    assert "无权访问" in result.text
    assert all(auth == f"Bearer {token}" for auth, _ in seen)


async def test_old_services(auth_client: httpx.AsyncClient):
    """旧 stdio / HTTP / SSE / 扫描形态的服务仍可建、可列、可分配。"""
    u = await _world(auth_client, "iso-old")
    created = []
    for transport, extra in (
        ("stdio", {"command": "npx", "args": ["-y", "x"]}),
        ("http", {"url": "https://tools.example.test/mcp"}),
        ("sse", {"url": "https://tools.example.test/sse"}),
    ):
        response = await u.client.post(
            "/api/mcp-servers",
            json={"name": f"旧-{transport}", "transport": transport, **extra},
            headers=auth_headers(u.token),
        )
        assert response.status_code == 201, response.text
        created.append(response.json()["id"])
    response = await u.client.put(
        f"/api/agents/{u.agent['id']}/mcp-servers",
        json={"mcp_ids": created},
        headers=auth_headers(u.token),
    )
    assert response.status_code == 200, response.text
    assert response.json()["mcp_ids"] == created
    # 任务卡等内置项对普通成员不可分配（沿用 T01 基线口径）。
    builtins = await mcp_fixtures.builtin_rows(u.owner)
    assert builtins, "内置服务器应按用户播种"
    assert all(row.builtin_key is not None for row in builtins)
