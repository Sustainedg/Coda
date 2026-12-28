"""增量复审 R4a / R4b / R2a / R7a / R7b 的正式回归测试。

对应 `docs/计划任务/mcp-recheck/followup.md`，保留原 R1–R9 用例不动。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import helpers
import test_mcp_routing_special as special
from app.agents import AgentContext, get_agent
from app.agents.base import Capabilities
from app.agents.mcp import McpMount
from app.agents.skills import SkillMount, SkillSpec
from app.collab import execution as collab_execution
from app.collab.schemas import NodeSpec
from app.db import SessionLocal
from app import builtin_mcp
from app.models import AgentMcpServer, AgentProfile, Conversation, McpServer, Message
from app.runtime import mcp as mcp_service
from app.runtime import service as runtime_service, skills
from app.runtime.mcp_execution import McpScenario, build_scope
from app.runtime.mcp_bridge_protocol import BridgeProtocolState


# ---------------------------------------------------------------------------
# R4a：技能索引不能被重建的知识库提示覆盖
# ---------------------------------------------------------------------------


class _SkillDefinition(special._TransportDefinition):
    """可挂技能并渲染索引的测试内核（不写死任何真实内核 / 标签）。"""

    capabilities = Capabilities(
        mcp=True,
        skills=True,
        sessions=True,
        native_system_prompt=True,
    )

    def skill_mount(self, ctx: AgentContext) -> SkillMount:
        return SkillMount(home_name="skill-home", skills_subdir="skills")

    def skill_prompt(self, ctx: AgentContext, *, skills_root: Path) -> str | None:
        names = [spec.slug for spec in ctx.skills]
        if not names:
            return None
        return (
            "<available_skills>\n"
            + "\n".join(f"- {name}" for name in names)
            + "\n</available_skills>"
        )

    def mcp_mount(self, ctx: AgentContext) -> McpMount:
        names = [spec.slug for spec in ctx.mcp_servers]
        return McpMount(
            home_name="skill-home",
            files={"mcp.json": "{}"},
            mounted_names={name: name for name in names},
        )


def _skill_spec(root: Path) -> SkillSpec:
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text(
        "---\nname: audit-demo\ndescription: 复审技能\n---\n测试正文",
        encoding="utf-8",
    )
    return SkillSpec(
        type_id="skill-fake",
        slug="audit-demo",
        name="audit-demo",
        path=str(root),
        description="复审技能",
        fingerprint="demo",
    )


DEMO_NOTICE = "【演示服务】\n请使用演示工具完成检索。"


def _install_demo_builtin(monkeypatch: pytest.MonkeyPatch) -> str:
    """虚构一个声明了 prompt_notice 的内置 MCP 服务（框架层零硬编码即可注入）。"""
    preset = builtin_mcp.BuiltinServer(
        key="demo-notice",
        name="演示内置",
        slug="demo-slug",
        description="演示用途",
        transport="http",
        auth_mode="none",
        prompt_notice=DEMO_NOTICE,
    )
    monkeypatch.setitem(builtin_mcp._BY_KEY, preset.key, preset)
    return preset.key


async def _bind_demo_server(
    profile_id: str, owner_id: str | None, *, enabled: bool = True
) -> None:
    async with SessionLocal() as session:
        session.add(
            McpServer(
                id="demo-notice-server",
                name="演示内置",
                slug="demo-slug",
                source_kind="manual",
                transport="http",
                url="http://127.0.0.1:9/mcp",
                builtin_key="demo-notice",
                auth_mode="none",
                binding_policy="reusable",
                enabled=enabled,
                available=enabled,
                owner_id=owner_id,
            )
        )
        await session.flush()
        session.add(
            AgentMcpServer(
                agent_profile_id=profile_id,
                mcp_server_id="demo-notice-server",
                position=0,
            )
        )
        await session.commit()


async def _run_service_prepare(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    notice_state: str,
):
    """用真实 prepare_run 跑一轮，注入技能分配与声明了 prompt_notice 的内置服务。"""
    agent = await helpers.make_agent(client, type_id="openai-harness", options={})
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        owner_id = profile.owner_id
    if notice_state != "off":
        _install_demo_builtin(monkeypatch)
        await _bind_demo_server(
            agent["id"], owner_id, enabled=notice_state == "mounted"
        )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    conversation = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(workspace)},
    )
    assert conversation.status_code == 201, conversation.text
    cid = conversation.json()["id"]
    definition = _SkillDefinition({"http", "stdio"})
    skill = _skill_spec(tmp_path / "skill-src")

    async def fake_skills(*_args, **_kwargs):
        return [skill]

    async def fake_load(session, profile_id, *, conversation=None):
        row = await session.get(AgentProfile, profile_id)
        assert row is not None
        return row, None, definition

    monkeypatch.setattr(skills, "skills_for_agent", fake_skills)
    monkeypatch.setattr(runtime_service, "load_profile", fake_load)
    payload = SimpleNamespace(
        content="你好", attachments=None, workspace_dir=None, reset_session=False
    )
    async with SessionLocal() as session:
        prepared = await runtime_service.prepare_run(session, cid, payload)
    return prepared


@pytest.mark.asyncio
@pytest.mark.parametrize("notice_state", ["off", "mounted", "disabled"])
async def test_r4a_skill_index_survives_prompt_notice_rebuild(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    notice_state: str,
):
    prepared = await _run_service_prepare(
        client, monkeypatch, tmp_path, notice_state=notice_state
    )
    try:
        prompt = prepared.ctx.system_prompt or ""
        assert prompt.count("<available_skills>") == 1, prompt
        assert "audit-demo" in prompt
        if notice_state == "mounted":
            assert DEMO_NOTICE in prompt
        else:
            assert DEMO_NOTICE not in prompt
    finally:
        await runtime_service.abort_prepared(prepared)


@pytest.mark.asyncio
async def test_r4a_auxiliary_run_has_no_skill_index(tmp_path: Path, monkeypatch):
    definition = get_agent("openai-harness")
    skill = _skill_spec(tmp_path / "aux-skill")

    async def fake_skills(*_args, **_kwargs):
        return [skill]

    monkeypatch.setattr(skills, "skills_for_agent", fake_skills)
    ctx = AgentContext(
        agent_id="aux",
        agent_name="辅助",
        auxiliary=True,
        home_dir=str(tmp_path / "home"),
    )
    await skills.prepare_skill_home(
        None, definition, AgentProfile(id="p", name="p", type_id="openai-harness"), None, ctx,
        scope_id=str(tmp_path / "aux-scope"),
    )
    assert ctx.skill_index_prompt is None
    assert "<available_skills>" not in (ctx.system_prompt or "")
    assert ctx.skills and ctx.skills[0].slug == "audit-demo"


@pytest.mark.asyncio
@pytest.mark.parametrize("excluded", [False, True])
async def test_r4a_collab_build_context_keeps_skill_index(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    excluded: bool,
):
    agent = await helpers.make_agent(client, type_id="openai-harness", options={})
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        owner_id = profile.owner_id
    _install_demo_builtin(monkeypatch)
    await _bind_demo_server(agent["id"], owner_id)
    skill = _skill_spec(tmp_path / "collab-skill")

    async def fake_skills(*_args, **_kwargs):
        return [skill]

    monkeypatch.setattr(skills, "skills_for_agent", fake_skills)
    definition = _SkillDefinition({"http", "stdio"})
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        scope = build_scope(
            owner_id=profile.owner_id,
            profile_id=profile.id,
            scenario=McpScenario.COLLAB_STEP,
            collab_run_id="run-1",
        )
        ctx, _warnings = await collab_execution._build_context(
            session,
            resolved=collab_execution.ResolvedProfile(
                profile=profile,
                definition=definition,
                options={},
                model=None,
                gateway=None,
                gateway_kind=None,
                api_key=None,
                auth_style=None,
                credentials={},
                cwd=str(tmp_path / "cwd"),
                scope=collab_execution.WorkspaceScope.WRITE,
                mcp_scope=scope,
            ),
            home_scope=str(tmp_path / "collab-home"),
            prompt="干活",
            node=NodeSpec(
                key="worker",
                agent_profile_id=profile.id,
                mcp_ids=[] if excluded else None,
            ),
        )
    prompt = ctx.system_prompt or ""
    assert prompt.count("<available_skills>") == 1, prompt
    assert "audit-demo" in prompt
    if excluded:
        assert DEMO_NOTICE not in prompt
    else:
        assert DEMO_NOTICE in prompt


# ---------------------------------------------------------------------------
# R4b：新建隔离目录 / 压缩导致的会话失效不能被旧值写回
# ---------------------------------------------------------------------------


async def _claude_conversation(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    agent = await helpers.make_agent(client, type_id="claude-code", options={})
    root = tmp_path / "ws"
    root.mkdir()
    response = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(root)},
    )
    assert response.status_code == 201, response.text
    return agent, response.json()["id"]


@pytest.mark.asyncio
async def test_r4b_fresh_home_clears_stale_session_and_replays_history(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(skills, "skills_for_agent", lambda *a, **k: _none())
    _agent, cid = await _claude_conversation(client, tmp_path, monkeypatch)
    async with SessionLocal() as session:
        conversation = await session.get(Conversation, cid)
        assert conversation is not None
        conversation.session_id = "stale-session"
        session.add(Message(conversation_id=cid, role="user", content="旧问题"))
        session.add(
            Message(
                conversation_id=cid,
                role="assistant",
                content="此前的最终回复",
                status="complete",
            )
        )
        session.add(conversation)
        await session.commit()
    payload = SimpleNamespace(
        content="新问题", attachments=None, workspace_dir=None, reset_session=False
    )
    async with SessionLocal() as session:
        prepared = await runtime_service.prepare_run(session, cid, payload)
    try:
        assert prepared.ctx.session_id is None
        assert any("新会话" in w for w in prepared.skill_warnings)
        assert "此前的最终回复" in prepared.ctx.prompt
    finally:
        await runtime_service.abort_prepared(prepared)


async def _none(*_args, **_kwargs):
    return []


@pytest.mark.asyncio
async def test_r4b_existing_home_keeps_session_and_compaction_clear_propagates(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(skills, "skills_for_agent", _none)
    _agent, cid = await _claude_conversation(client, tmp_path, monkeypatch)
    payload = SimpleNamespace(
        content="第一轮", attachments=None, workspace_dir=None, reset_session=False
    )
    # 第一轮建立隔离目录（新家：不续接）。
    async with SessionLocal() as session:
        first = await runtime_service.prepare_run(session, cid, payload)
    await runtime_service.abort_prepared(first)
    # 已存在隔离目录：保留有效会话。
    async with SessionLocal() as session:
        row = await session.get(Conversation, cid)
        assert row is not None
        row.session_id = "valid-session"
        session.add(row)
        await session.commit()
    async with SessionLocal() as session:
        second = await runtime_service.prepare_run(session, cid, payload)
    try:
        assert second.ctx.session_id == "valid-session"
        assert not any("新会话" in w for w in second.skill_warnings)
    finally:
        await runtime_service.abort_prepared(second)
    # 压缩清会话：最终上下文同步为 None。
    async def compact_clears(conversation, rows, *, system_prompt, prompt, settings):
        conversation.session_id = None
        return []

    monkeypatch.setattr(runtime_service, "_auto_compact_context", compact_clears)
    async with SessionLocal() as session:
        third = await runtime_service.prepare_run(session, cid, payload)
    try:
        assert third.ctx.session_id is None
    finally:
        await runtime_service.abort_prepared(third)


# ---------------------------------------------------------------------------
# R2a：期望内核校验与最终条件写入之间并发换核
# ---------------------------------------------------------------------------


async def _kernel_swap_fixture(client: httpx.AsyncClient):
    agent = await helpers.make_agent(client, type_id="claude-code", options={})
    aid = agent["id"]
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, aid)
        assert profile is not None
        session.add(
            McpServer(
                id="svc-r2a",
                owner_id=profile.owner_id,
                name="复审",
                slug="demo",
                source_kind="manual",
                transport="sse",
                url="http://localhost:12345/sse",
                auth_mode="none",
                env_encrypted={},
                headers_encrypted={},
                available=True,
                enabled=True,
            )
        )
        await session.commit()
    return aid


@pytest.mark.asyncio
async def test_r2a_concurrent_kernel_switch_before_conditional_update_is_409(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    aid = await _kernel_swap_fixture(client)
    profile_url = f"/api/agents/{aid}"
    original = mcp_service._resolve_bindings

    async def pause_after_read(*args, **kwargs):
        with pytest.MonkeyPatch.context() as inner:
            inner.setattr(mcp_service, "_resolve_bindings", original)
            changed = await client.patch(profile_url, json={"type_id": "codex"})
            assert changed.status_code == 200, changed.text
        return await original(*args, **kwargs)

    monkeypatch.setattr(mcp_service, "_resolve_bindings", pause_after_read)
    result = await client.put(
        profile_url + "/mcp-servers",
        json={
            "expected_type_id": "claude-code",
            "expected_revision": 0,
            "bindings": [{"mcp_server_id": "svc-r2a"}],
        },
    )
    assert result.status_code == 409, result.text
    saved = (await client.get(profile_url)).json()
    assert saved["type_id"] == "codex"
    assert saved["mcp_ids"] == []
    # 旧客户端不传 expected_type_id 仍兼容（同一内核下写入成功）。
    legacy = await client.put(
        profile_url + "/mcp-servers",
        json={"mcp_ids": ["svc-r2a"], "expected_revision": 0},
    )
    assert legacy.status_code == 200, legacy.text


@pytest.mark.asyncio
async def test_r2a_kernel_already_switched_before_put_rejects_stale_expectation(
    client: httpx.AsyncClient,
):
    aid = await _kernel_swap_fixture(client)
    profile_url = f"/api/agents/{aid}"
    changed = await client.patch(profile_url, json={"type_id": "codex"})
    assert changed.status_code == 200, changed.text
    stale = await client.put(
        profile_url + "/mcp-servers",
        json={
            "expected_type_id": "claude-code",
            "expected_revision": 0,
            "bindings": [{"mcp_server_id": "svc-r2a"}],
        },
    )
    assert stale.status_code == 409, stale.text
    saved = (await client.get(profile_url)).json()
    assert saved["type_id"] == "codex" and saved["mcp_ids"] == []


# ---------------------------------------------------------------------------
# R7a：准备成功后启动前中止的消息终态 / 网关回收 / 幂等 / 取消与重生成
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["openai-harness", "claude-code"])
async def test_r7a_abort_prepared_sets_terminal_status_and_revokes_gateway(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kind: str,
):
    agent = await helpers.make_agent(client, type_id=kind, options={})
    root = tmp_path / "ws"
    root.mkdir()
    conversation = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(root)},
    )
    assert conversation.status_code == 201, conversation.text
    cid = conversation.json()["id"]
    monkeypatch.setattr(skills, "skills_for_agent", _none)
    revoked: list[str] = []
    monkeypatch.setattr(
        runtime_service.recording_gateway.registry,
        "revoke_run",
        lambda run_id: revoked.append(run_id),
    )
    payload = SimpleNamespace(
        content="你好", attachments=None, workspace_dir=None, reset_session=False
    )
    async with SessionLocal() as session:
        prepared = await runtime_service.prepare_run(session, cid, payload)
    mid = prepared.assistant_message.id
    run_id = prepared.run.id
    await runtime_service.abort_prepared(prepared)
    async with SessionLocal() as verify:
        message = await verify.get(Message, mid)
        assert message is not None
        assert message.status == "error"
        assert message.error
    assert runtime_service.registry.active_for(cid) is None
    assert revoked.count(run_id) >= 1
    # 重复中止幂等：消息终态不被重复改写/再次吊销。
    await runtime_service.abort_prepared(prepared)
    async with SessionLocal() as verify:
        again = await verify.get(Message, mid)
        assert again is not None and again.status == "error"


@pytest.mark.asyncio
async def test_r7a_cancelled_abort_marks_interrupted(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    agent = await helpers.make_agent(client, type_id="openai-harness", options={})
    root = tmp_path / "ws"
    root.mkdir()
    conversation = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(root)},
    )
    cid = conversation.json()["id"]
    monkeypatch.setattr(skills, "skills_for_agent", _none)
    payload = SimpleNamespace(
        content="你好", attachments=None, workspace_dir=None, reset_session=False
    )
    async with SessionLocal() as session:
        prepared = await runtime_service.prepare_run(session, cid, payload)
    await runtime_service.abort_prepared(prepared, cancelled=True)
    async with SessionLocal() as verify:
        message = await verify.get(Message, prepared.assistant_message.id)
        assert message is not None and message.status == "interrupted"


@pytest.mark.asyncio
async def test_r7a_regenerate_abort_preserves_previous_reply(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    agent = await helpers.make_agent(client, type_id="openai-harness", options={})
    root = tmp_path / "ws"
    root.mkdir()
    conversation = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(root)},
    )
    cid = conversation.json()["id"]
    async with SessionLocal() as session:
        old_user = Message(conversation_id=cid, role="user", content="旧问题")
        old_reply = Message(
            conversation_id=cid,
            role="assistant",
            content="旧回复",
            status="complete",
        )
        session.add(old_user)
        session.add(old_reply)
        await session.commit()
        old_reply_id = old_reply.id
    monkeypatch.setattr(skills, "skills_for_agent", _none)
    async with SessionLocal() as session:
        prepared = await runtime_service.regenerate_last(session, cid)
    assert prepared.replaced_ids == (old_reply_id,)
    await runtime_service.abort_prepared(prepared)
    async with SessionLocal() as verify:
        old = await verify.get(Message, old_reply_id)
        assert old is not None and old.status == "complete" and old.content == "旧回复"
        new = await verify.get(Message, prepared.assistant_message.id)
        assert new is not None and new.status == "error"


@pytest.mark.asyncio
async def test_r7a_im_commit_or_start_failure_aborts_prepared(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    import app.im.bridge as im_bridge

    agent = await helpers.make_agent(client, type_id="openai-harness", options={})
    root = tmp_path / "ws"
    root.mkdir()
    conversation = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": str(root)},
    )
    cid = conversation.json()["id"]
    monkeypatch.setattr(skills, "skills_for_agent", _none)
    payload = SimpleNamespace(
        content="你好", attachments=None, workspace_dir=None, reset_session=False
    )
    async with SessionLocal() as session:
        real_prepared = await runtime_service.prepare_run(session, cid, payload)
    aborted: list[tuple[object, bool]] = []

    async def spy_abort(prepared, *, cancelled=False):
        aborted.append((prepared, cancelled))

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, _model, _id):
            return SimpleNamespace(owner_id=None)

        async def commit(self):
            if mode == "commit":
                raise RuntimeError("模拟提交失败")

    mode = "commit"

    async def fake_ensure_chat(*_a, **_k):
        return SimpleNamespace(id="chat")

    async def fake_ensure_conversation(*_a, **_k):
        return SimpleNamespace(id=cid)

    async def fake_prepare_run(*_a, **_k):
        return real_prepared

    monkeypatch.setattr(im_bridge, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(im_bridge, "ensure_chat", fake_ensure_chat)
    monkeypatch.setattr(im_bridge, "ensure_conversation", fake_ensure_conversation)
    monkeypatch.setattr(im_bridge, "resolve_workspace", lambda _c: str(root))
    monkeypatch.setattr(im_bridge, "store_files", lambda *a, **k: [])
    monkeypatch.setattr(im_bridge, "prepare_run", fake_prepare_run)
    monkeypatch.setattr(im_bridge, "abort_prepared", spy_abort)
    message = SimpleNamespace(
        chat=SimpleNamespace(), text="你好", images=[], files=[]
    )
    conn = SimpleNamespace(id="im-1", options={})
    with pytest.raises(RuntimeError, match="提交失败"):
        await im_bridge.dispatch_message(conn, message)
    assert aborted and aborted[-1] == (real_prepared, False)

    # 调度（start_run）失败同样回收。
    mode = "ok"
    aborted.clear()

    def boom_start(_prepared):
        raise RuntimeError("调度失败")

    monkeypatch.setattr(im_bridge, "start_run", boom_start)
    with pytest.raises(RuntimeError, match="调度失败"):
        await im_bridge.dispatch_message(conn, message)
    assert aborted and aborted[-1] == (real_prepared, False)
    # 收尾：清理真正的 prepared。
    await runtime_service.abort_prepared(real_prepared)


# ---------------------------------------------------------------------------
# R7b：关闭租约状态绑定租约对象，长驻进程不无限累积
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r7b_closed_lease_markers_do_not_accumulate():
    state = BridgeProtocolState()
    for i in range(1000):
        await state.close_lease(f"lease-{i}")
    assert len(getattr(state, "_closed_leases", ())) == 0
    assert len(state._closed_recent) <= state._RECENT_CLOSED_LIMIT

    class _Lease:
        lease_id = "lease-object"
        ticket = "brg_obj"

    lease = _Lease()
    # close_lease 只接收 id；先经 register_inflight/publish 见过的对象记录在弱表里，
    # 直接把对象放进弱表以模拟真实租约生命周期。
    state._remember_lease(lease)
    await state.close_lease(lease.lease_id)
    assert getattr(lease, "bridge_closed", False) is True
    assert state.is_lease_closed(lease) is True
    await state.close_all()
    assert len(state._closed_recent) == 0
    assert len(state._closed_recent_set) == 0
