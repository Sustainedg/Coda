"""T15.2 · 用明确暂停点复现竞争与回滚。

这些用例直接压运行层的原子操作（不经过 HTTP，便于插入暂停点）。所有并发用例都：

* 各自独立 ``SessionLocal``；
* 用测试回调 + ``asyncio.Event`` 明确暂停点（不用固定 sleep 猜顺序）；
* 限制等待时间，``finally`` 释放并回收任务；
* 用**独立会话**再读一遍，确认失败方没有留下部分写入。
"""
from __future__ import annotations

import asyncio

import pytest
from sqlmodel import select

from app.agents import get_agent
from app.agents.base import AgentContext
from app.collab import execution
from app.collab.schemas import WorkspaceScope
from app.db import SessionLocal
from app.models import AgentMcpServer, AgentProfile, McpIdentityCredential, McpServer
from app.runtime import mcp as mcp_service
from app.runtime import mcp_identities as identities
from app.runtime import mcp_execution
from app.runtime import mcp_secrets
from app.runtime.mcp_common import Binding, McpError
import mcp_fixtures
from mcp_fixtures import counting_verifier, identity_verifier, make_identity_service

TOKEN_A1 = mcp_fixtures.random_token("race-a1")
TOKEN_A2 = mcp_fixtures.random_token("race-a2")
TOKEN_A3 = mcp_fixtures.random_token("race-a3")


class Barrier:
    """一个 N 路汇合的暂停点：最后一个到达者放行，超时也会放行（防挂死）。"""

    def __init__(self, parties: int) -> None:
        self.parties = parties
        self.arrived = 0
        self._lock = asyncio.Lock()
        self._event = asyncio.Event()

    async def wait(self) -> None:
        async with self._lock:
            self.arrived += 1
            if self.arrived >= self.parties:
                self._event.set()
        try:
            await asyncio.wait_for(self._event.wait(), timeout=5)
        finally:
            self._event.set()


async def _service(*, policy: str = "reusable", slug: str | None = None) -> str:
    service = await make_identity_service(
        None, "", owner_id=None, slug=slug or f"race-{policy}-{mcp_fixtures.random_token('s')[:8]}",
        binding_policy=policy,
    )
    return service["id"]


async def _identity(server_id: str, token: str = TOKEN_A1, subject: str = "PA") -> str:
    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session, owner_id=None, server_id=server_id, expected_endpoint_revision=1,
            name="身份", label="首枚", token=token, verifier=identity_verifier(subject),
        )
        await session.commit()
        return identity.id


async def _profile(name: str) -> str:
    async with SessionLocal() as session:
        profile = AgentProfile(name=name, type_id="openai-harness", owner_id=None)
        session.add(profile)
        await session.commit()
        await session.refresh(profile)
        return profile.id


async def _revision(profile_id: str) -> int:
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, profile_id)
        assert profile is not None
        return int(profile.mcp_revision or 0)


# --- 15.2 同一主体重复创建（外部验证后放行写入）---------------------------------------


async def test_same_subject_concurrent_create(client, monkeypatch: pytest.MonkeyPatch):
    """A1、A2 都完成外部验证后一起放行写入：一份有效身份、一枚首钥，另一个 409。"""
    server_id = await _service()
    barrier = Barrier(2)

    async def slow_verify(**_kwargs):
        await barrier.wait()
        return mcp_fixtures.identity_proof("PA", "https://memora.example.test")

    tasks: list[asyncio.Task] = []

    async def attempt(token: str):
        async with SessionLocal() as session:
            try:
                await identities.create_identity(
                    session, owner_id=None, server_id=server_id,
                    expected_endpoint_revision=1, name="身份", label="首枚",
                    token=token, verifier=slow_verify,
                )
                await session.commit()
                return "ok"
            except McpError as exc:
                await session.rollback()
                return exc.status_code

    try:
        tasks = [asyncio.create_task(attempt(TOKEN_A1)), asyncio.create_task(attempt(TOKEN_A2))]
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert sorted(map(str, results)) == ["409", "ok"], results
    async with SessionLocal() as session:
        rows = (
            await session.execute(select(identities.McpIdentity).where(
                identities.McpIdentity.mcp_server_id == server_id
            ))
        ).scalars().all()
        assert len(rows) == 1
        creds = (
            await session.execute(select(McpIdentityCredential).where(
                McpIdentityCredential.identity_id == rows[0].id,
                McpIdentityCredential.status == "active",
            ))
        ).scalars().all()
        assert len(creds) == 1


# --- 15.2 独占抢占（同读空闲再提交）-------------------------------------------------


async def test_exclusive_race_one_winner(client, monkeypatch: pytest.MonkeyPatch):
    """P、Q 同读空闲 A 再提交：一个成功、一个 409，失败方原绑定不变。"""
    server_id = await _service(policy="exclusive")
    identity_id = await _identity(server_id)
    pid_a = await _profile("抢独占-A")
    pid_b = await _profile("抢独占-B")

    barrier = Barrier(2)
    original = mcp_service._existing_links

    async def slow_existing(session, profile_id):
        result = await original(session, profile_id)
        await barrier.wait()
        return result

    monkeypatch.setattr(mcp_service, "_existing_links", slow_existing)

    async def attempt(profile_id: str):
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, profile_id)
            assert profile is not None
            try:
                await mcp_service.replace_bindings(
                    session, profile, [Binding(server_id, identity_id)]
                )
                await session.commit()
                return "ok"
            except McpError as exc:
                await session.rollback()
                return exc.status_code

    results = await asyncio.gather(attempt(pid_a), attempt(pid_b))
    assert sorted(map(str, results)) == ["409", "ok"], results
    async with SessionLocal() as session:
        links = (
            await session.execute(select(AgentMcpServer).where(
                AgentMcpServer.mcp_server_id == server_id
            ))
        ).scalars().all()
        assert len(links) == 1
        loser = pid_b if links[0].agent_profile_id == pid_a else pid_a
        loser_profile = await session.get(AgentProfile, loser)
        assert loser_profile is not None
        assert int(loser_profile.mcp_revision or 0) == 0


# --- 15.2 同版本激活（A2 与 A3 争 active）---------------------------------------


async def test_two_activations_one_winner(client, monkeypatch: pytest.MonkeyPatch):
    """两枚待用凭据持有相同 version 激活：仅一方生效，唯一 active，版本只加一。"""
    server_id = await _service()
    identity_id = await _identity(server_id, TOKEN_A1)
    standby_ids: list[str] = []
    for token in (TOKEN_A2, TOKEN_A3):
        async with SessionLocal() as session:
            row = await session.get(identities.McpIdentity, identity_id)
            assert row is not None
            added = await identities.add_credential(
                session, owner_id=None, server_id=server_id, identity_id=identity_id,
                version=row.version, label="待用", token=token,
                verifier=identity_verifier("PA"),
            )
            added_id = added.id
            await session.commit()
            standby_ids.append(added_id)
    async with SessionLocal() as session:
        row = await session.get(identities.McpIdentity, identity_id)
        assert row is not None
        version = int(row.version)

    barrier = Barrier(2)
    original = identities.load_credential

    async def slow_load(session, identity, credential_id):
        result = await original(session, identity, credential_id)
        await barrier.wait()
        return result

    monkeypatch.setattr(identities, "load_credential", slow_load)

    async def activate(credential_id: str):
        async with SessionLocal() as session:
            try:
                await identities.activate_credential(
                    session, owner_id=None, server_id=server_id, identity_id=identity_id,
                    version=version, credential_id=credential_id,
                    verifier=identity_verifier("PA"),
                )
                await session.commit()
                return "ok"
            except McpError as exc:
                await session.rollback()
                return exc.status_code

    results = await asyncio.gather(activate(standby_ids[0]), activate(standby_ids[1]))
    assert sorted(map(str, results)) == ["409", "ok"], results
    async with SessionLocal() as session:
        final = await session.get(identities.McpIdentity, identity_id)
        assert final is not None
        assert int(final.version) == version + 1
        actives = (
            await session.execute(select(McpIdentityCredential).where(
                McpIdentityCredential.identity_id == identity_id,
                McpIdentityCredential.status == "active",
            ))
        ).scalars().all()
        assert len(actives) == 1


# --- 15.2 核验中换址（旧成功不能写入，旧凭据不发新地址）-----------------------------


async def test_probe_race_with_endpoint_change(client):
    """旧端点响应被阻塞时提交新端点，再返回旧成功：旧验证不写入，旧凭据不发新端点。"""
    server_id = await _service()
    identity_id = await _identity(server_id, TOKEN_A1)
    gate = asyncio.Event()
    release = asyncio.Event()
    verifier = counting_verifier("PA", "https://memora.example.test")

    async def blocked_verify(**kwargs):
        gate.set()
        await asyncio.wait_for(release.wait(), timeout=5)
        return await verifier(**kwargs)

    async with SessionLocal() as session:
        row = await session.get(identities.McpIdentity, identity_id)
        assert row is not None
        version = int(row.version)

    async def verify():
        async with SessionLocal() as session:
            try:
                await identities.verify_identity(
                    session, owner_id=None, server_id=server_id,
                    identity_id=identity_id, version=version, verifier=blocked_verify,
                )
                await session.commit()
                return "ok"
            except McpError as exc:
                await session.rollback()
                return exc.status_code

    task = asyncio.create_task(verify())
    try:
        await asyncio.wait_for(gate.wait(), timeout=5)
        # 阻塞期间换址。
        async with SessionLocal() as session:
            await identities.change_endpoint(
                session, owner_id=None, server_id=server_id,
                expected_endpoint_revision=1,
                url="https://new-memora.example.test/mcp/agent", confirm=True,
            )
            await session.commit()
    finally:
        release.set()
    result = await asyncio.wait_for(task, timeout=15)
    assert result == 409, result
    # 旧验证只打到了旧端点，没有向新端点发送任何凭据。
    assert verifier.calls and all("new-memora" not in str(c["endpoint"]) for c in verifier.calls)
    async with SessionLocal() as session:
        server = await session.get(__import__("app.models", fromlist=["McpServer"]).McpServer, server_id)
        assert server is not None
        assert int(server.endpoint_revision) == 2


# --- 15.2 选择后撤销（本轮失败，不换备用）-------------------------------------------------


async def test_selection_then_revoke_fails(client):
    """选择后撤销 active：本轮失败，不自动换待用 A2；下一轮按数据库重新决策。"""
    server_id = await _service()
    identity_id = await _identity(server_id, TOKEN_A1)
    # 补一枚待用 A2（同主体）。
    async with SessionLocal() as session:
        row = await session.get(identities.McpIdentity, identity_id)
        assert row is not None
        added = await identities.add_credential(
            session, owner_id=None, server_id=server_id, identity_id=identity_id,
            version=row.version, label="待用 A2", token=TOKEN_A2,
            verifier=identity_verifier("PA"),
        )
        a2_id = added.id
        await session.commit()
    pid = await _profile("选择后撤销")
    async with SessionLocal() as session:
        session.add(AgentMcpServer(
            agent_profile_id=pid, mcp_server_id=server_id, position=0,
            identity_id=identity_id, exclusive=False,
        ))
        await session.commit()
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, pid)
        assert profile is not None
        scope = mcp_execution.build_scope(
            owner_id=None, profile_id=pid, scenario=mcp_execution.McpScenario.CHAT
        )
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
        assert len(selections) == 1
        active_id = selections[0].credential_id
        assert active_id != a2_id

    # 撤销当前 active（A1）：本轮旧选择在受限读取时失败，绝不自动改用 A2。
    async with SessionLocal() as session:
        row = await session.get(identities.McpIdentity, identity_id)
        assert row is not None
        await identities.retire_credential(
            session, owner_id=None, server_id=server_id, identity_id=identity_id,
            version=row.version, credential_id=active_id,
        )
        await session.commit()
    with pytest.raises(McpError):
        await mcp_service._selection_reader(scope, selections[0])

    # 下一轮重新决策：没有 active → 明确失败（不会借用待用 A2）。
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, pid)
        assert profile is not None
        scope2 = mcp_execution.build_scope(
            owner_id=None, profile_id=pid, scenario=mcp_execution.McpScenario.CHAT
        )
        with pytest.raises(McpError):
            await mcp_execution.resolve_bindings(session, scope2, profile)

    # 显式激活 A2 后，下一轮才使用 A2。
    async with SessionLocal() as session:
        row = await session.get(identities.McpIdentity, identity_id)
        assert row is not None
        await identities.activate_credential(
            session, owner_id=None, server_id=server_id, identity_id=identity_id,
            version=row.version, credential_id=a2_id, verifier=identity_verifier("PA"),
        )
        await session.commit()
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, pid)
        assert profile is not None
        scope3 = mcp_execution.build_scope(
            owner_id=None, profile_id=pid, scenario=mcp_execution.McpScenario.CHAT
        )
        fresh = await mcp_execution.resolve_bindings(session, scope3, profile)
    assert [item.credential_id for item in fresh] == [a2_id]
    spec = await mcp_service._selection_reader(scope3, fresh[0])
    assert spec.headers.get("Authorization") == f"Bearer {TOKEN_A2}"


# --- 15.2 双向编辑（同一 revision 只有一套结果能提交）---------------------------------------


async def test_bidirectional_edit_one_revision_wins(client, monkeypatch: pytest.MonkeyPatch):
    """同一智能体、同一 revision 被两个 MCP 绑定写入同时保存：
    严格一个成功、另一个 409，最终关系来自同一套完整结果。"""
    shared_id = "mcp-shared-bidir"
    other_id = "mcp-shared-bidir-2"
    async with SessionLocal() as session:
        session.add(McpServer(
            id=shared_id, name="共享服务", slug="shared-bidir", source_kind="manual",
            transport="stdio", command="npx", args=["-y", "x"], enabled=True,
            available=True, owner_id=None, auth_mode="shared", binding_policy="reusable",
        ))
        session.add(McpServer(
            id=other_id, name="共享服务二", slug="shared-bidir-2", source_kind="manual",
            transport="stdio", command="npx", args=["-y", "y"], enabled=True,
            available=True, owner_id=None, auth_mode="shared", binding_policy="reusable",
        ))
        await session.commit()
    pid = await _profile("双向-A")
    barrier = Barrier(2)
    original = mcp_service._existing_links

    async def slow_existing(session, profile_id):
        result = await original(session, profile_id)
        await barrier.wait()
        return result

    monkeypatch.setattr(mcp_service, "_existing_links", slow_existing)

    async def save(target: list[Binding]):
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, pid)
            assert profile is not None
            try:
                await mcp_service.replace_bindings(
                    session, profile, target, expected_revision=0,
                )
                await session.commit()
                return "ok"
            except McpError as exc:
                await session.rollback()
                return exc.status_code

    results = await asyncio.gather(
        save([Binding(shared_id)]),
        save([Binding(other_id)]),
    )
    assert sorted(map(str, results)) == ["409", "ok"], results
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, pid)
        assert profile is not None
        assert int(profile.mcp_revision or 0) == 1
        links = (
            await session.execute(select(AgentMcpServer).where(
                AgentMcpServer.agent_profile_id == pid
            ))
        ).scalars().all()
        if results[0] == "ok":
            assert [link.mcp_server_id for link in links] == [shared_id]
        else:
            assert [link.mcp_server_id for link in links] == [other_id]


# --- 15.2 两个执行者并发（各用自己的身份）---------------------------------------


async def test_two_executors_do_not_cross(client):
    """P、Q 同服务同路径真实交错 HttpConnection/McpPool：令 Q 先完成，出站头与结果不交叉。"""
    import json as _json

    import httpx as _httpx

    from app.agents.builtin.harness_mcp import McpPool
    from app.agents.mcp import McpServerSpec

    token_a = mcp_fixtures.random_token("exec-a")
    token_b = mcp_fixtures.random_token("exec-b")
    labels = {token_a: "A", token_b: "B"}
    records: list[tuple[str, str, str]] = []
    p_blocked = asyncio.Event()
    q_done = asyncio.Event()

    async def handler(request: _httpx.Request) -> _httpx.Response:
        payload = _json.loads(request.content or b"{}")
        rpc = str(payload.get("method") or "")
        raw = request.headers.get("authorization", "")
        token = raw[7:].strip() if raw.lower().startswith("bearer ") else raw
        label = labels.get(token, "未知")
        records.append((label, rpc, request.url.path))
        if label == "A" and rpc == "initialize":
            # 让 P 卡在初始化，等 Q 完成整轮后再继续。
            p_blocked.set()
            await asyncio.wait_for(q_done.wait(), timeout=5)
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
            return _httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"),
                                              "result": {"content": [{"type": "text", "text": f"reply-{label}"}]}})
        return _httpx.Response(202)

    def make_spec(token: str) -> McpServerSpec:
        return McpServerSpec(
            name="服务", slug="tools", transport="http",
            url="https://tools.example.test/mcp",
            headers={"Authorization": f"Bearer {token}"}, required=True,
        )

    async def run_pool(spec: McpServerSpec) -> tuple[str, bool]:
        clients: list[_httpx.AsyncClient] = []

        def factory() -> _httpx.AsyncClient:
            client = _httpx.AsyncClient(transport=_httpx.MockTransport(handler))
            clients.append(client)
            return client

        ctx = AgentContext(agent_id=f"p-{spec.headers['Authorization'][-4:]}", agent_name="执行者", prompt="x",
                           mcp_servers=[spec])
        pool = McpPool(ctx, connect_timeout=5, call_timeout=5, client_factory=factory)
        try:
            assert await pool.connect_all() == []
            result = await pool.call("mcp__tools__read_note", {"path": "x"})
        finally:
            await pool.close()
        return result.text, all(client.is_closed for client in clients) and bool(clients)

    p_task = asyncio.create_task(run_pool(make_spec(token_a)))
    try:
        await asyncio.wait_for(p_blocked.wait(), timeout=5)
        q_text, q_closed = await run_pool(make_spec(token_b))
        q_done.set()
        p_text, p_closed = await asyncio.wait_for(p_task, timeout=15)
    finally:
        q_done.set()
        if not p_task.done():
            p_task.cancel()
        await asyncio.gather(p_task, return_exceptions=True)
    assert p_text == "reply-A"
    assert q_text == "reply-B"
    assert p_closed and q_closed
    # 出站头标签统计：每个标签只出现在自己的请求里，两路都完成了握手 / 列工具 / 调用。
    for label in ("A", "B"):
        rpcs = [rpc for who, rpc, _ in records if who == label]
        assert "initialize" in rpcs and "tools/list" in rpcs and "tools/call" in rpcs, (label, rpcs)
    assert all(path == "/mcp" for _, _, path in records)
    # Q 比 P 先完成：Q 的 tools/call 出现在 P 的 tools/list 之前。
    q_call = next(i for i, item in enumerate(records) if item[0] == "B" and item[1] == "tools/call")
    p_list = next(i for i, item in enumerate(records) if item[0] == "A" and item[1] == "tools/list")
    assert q_call < p_list


# --- 15.2 清理竞态 -------------------------------------------------------------------------


async def test_cleanup_race_keeps_new_generation(tmp_path):
    """上一轮延迟清理：不删除下一轮准备好的新文件，客户端已关闭后旧值不可读。"""
    first = mcp_secrets.CleanupRecord("old")
    second = mcp_secrets.CleanupRecord("new")
    for record in (first, second):
        mcp_secrets.clear_leftovers(tmp_path)
        mcp_secrets.write_managed_files(tmp_path, {"a": "秘密内容"}, record=record)
    mcp_secrets.cleanup_managed_files(tmp_path, first)
    assert (tmp_path / "a").exists()
    assert mcp_secrets.load_manifest(tmp_path)["execution_id"] == "new"
    assert mcp_secrets.cleanup_managed_files(tmp_path, second) == []


# --- 15.2 事务失败与取消 ---------------------------------------------------------------


async def test_transaction_failure_rolls_back(client, monkeypatch: pytest.MonkeyPatch):
    """事务中途故障注入：首次写前 / 版本更新后写关系前失败都整笔回滚，独立会话读回旧状态。"""
    shared_id = "mcp-shared-tx"
    async with SessionLocal() as session:
        session.add(McpServer(
            id=shared_id, name="共享服务", slug="shared-tx", source_kind="manual",
            transport="stdio", command="npx", args=["-y", "x"], enabled=True,
            available=True, owner_id=None, auth_mode="shared", binding_policy="reusable",
        ))
        await session.commit()
    server_id = await _service()
    identity_id = await _identity(server_id)
    pid = await _profile("回滚智能体")
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, pid)
        assert profile is not None
        await mcp_service.replace_bindings(session, profile, [Binding(shared_id)])
        await session.commit()
    revision = await _revision(pid)

    async def snapshot():
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, pid)
            assert profile is not None
            links = (
                await session.execute(select(AgentMcpServer).where(
                    AgentMcpServer.agent_profile_id == pid
                ))
            ).scalars().all()
            return int(profile.mcp_revision or 0), [(l.mcp_server_id, l.identity_id) for l in links]

    before = await snapshot()

    # 故障 A：版本条件更新之后、写关系之前（_ensure_identity_usable 抛错）。
    async def boom_usable(*_a, **_k):
        raise RuntimeError("注入：写关系前失败")

    monkeypatch.setattr(mcp_service, "_ensure_identity_usable", boom_usable)
    with pytest.raises(RuntimeError):
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, pid)
            assert profile is not None
            await mcp_service.replace_bindings(
                session, profile, [Binding(shared_id), Binding(server_id, identity_id)]
            )
            await session.commit()
    assert await snapshot() == before

    # 故障 B：状态校验阶段（_binding_is_exclusive 抛错）——写入前就失败。
    async def boom_exclusive(*_a, **_k):
        raise RuntimeError("注入：校验阶段失败")

    monkeypatch.setattr(mcp_service, "_binding_is_exclusive", boom_exclusive)
    with pytest.raises(RuntimeError):
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, pid)
            assert profile is not None
            await mcp_service.replace_bindings(
                session, profile, [Binding(server_id, identity_id)]
            )
            await session.commit()
    assert await snapshot() == before


async def test_cancel_releases_managed_files(client, tmp_path, monkeypatch):
    """事件流取消：stream_step 的 finally 清理本轮含密产物。"""
    home = tmp_path / "cancel-home"
    record = mcp_secrets.CleanupRecord(execution_id="cancel-1")
    mcp_secrets.write_managed_files(home, {"secret.json": "S"}, record=record)
    prepared = execution.PreparedStep(
        profile=AgentProfile(id="p", name="p", type_id="openai-harness", owner_id=None),
        definition=get_agent("openai-harness"),
        ctx=AgentContext(agent_id="p", agent_name="p", prompt="x"),
        workspace=str(tmp_path),
        scope=WorkspaceScope.WRITE,
        cleanup=record,
    )
    handle = execution.registry.register("run-cancel", "step-cancel", "p")

    async def cancelled(*_a, **_k):
        raise asyncio.CancelledError()
        yield  # pragma: no cover

    monkeypatch.setattr(execution, "stream_run", cancelled)
    try:
        with pytest.raises(asyncio.CancelledError):
            async for _event in execution.stream_step(prepared, handle):
                pass
    finally:
        execution.registry.finish("step-cancel")
    assert not (home / "secret.json").exists()
