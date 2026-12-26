"""T14 · 协作、IM、召唤与远程设备的执行路径。

这一组只验「身份 / 授权从哪来、到哪去」：

* 协作节点只能从**该节点智能体已绑定的身份服务**取身份，运行归属与智能体归属不一致时拒绝；
* 节点级覆盖 ``mcp_ids`` 保持 id 字符串数组，不接受身份 / Token / 归属字段；
* IM 复用对话链路时，别人的 / 伪造的对话 id 不会被借用；
* 远程设备发起方不把本机身份 / MCP 配置 / Token 发出去；
* 远程设备执行方续接旧对话时，显式点名的智能体必须与旧对话一致，否则 409；
* 召唤轮显式清空会话 id，不续接主场内核会话。

不做真实模型请求，也不起真实 CLI 子进程。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlmodel import select

from app.agents import get_agent
from app.collab import execution
from app.collab.schemas import GraphSpec, NodeSpec
from app.collab.tables import CollabRun
from app.db import SessionLocal
from app.devices import dispatch
from app.im import bridge
from app.im.tables import ImChat, ImConnection
from app.models import (
    AgentMcpServer,
    AgentProfile,
    Conversation,
    McpServer,
)
from app.runtime import mcp_identities as identities
from app.runtime import service as run_service
from app.runtime.mcp_common import McpError
from mcp_fixtures import identity_verifier

#: 只在本轮用例里使用的合成令牌。
TOKEN_A = "tok-t14-a-" + "0" * 8
TOKEN_B = "tok-t14-b-" + "1" * 8
SERVICE_URL = "https://tools.example.test/mcp"


# --- 夹具构造 --------------------------------------------------------------------


async def _mk_profile(
    *, pid: str, owner: str | None, memory_provider: str = "basic_memory",
    type_id: str = "openai-harness",
) -> None:
    memory_enabled = memory_provider == "memora"
    async with SessionLocal() as session:
        session.add(
            AgentProfile(
                id=pid,
                name=pid,
                type_id=type_id,
                owner_id=owner,
                memory_provider=memory_provider,
                memory_enabled=memory_enabled,
            )
        )
        await session.commit()


async def _mk_memora_service(*, owner: str | None, url: str = "https://memora.example.test/mcp/agent") -> str:
    """直接落一条内置 Memora 行的最小形态（不依赖启动播种 / 登录）。"""
    row = McpServer(
        id=f"mcp-memora-{owner or 'local'}",
        name="Memora",
        slug=f"memora-{owner or 'local'}",
        source_kind="builtin",
        transport="http",
        url=url,
        env_encrypted={},
        headers_encrypted={},
        enabled=True,
        available=True,
        owner_id=owner,
        auth_mode="identity",
        auth_schema={"kind": "http_bearer"},
        binding_policy="exclusive",
        endpoint_revision=1,
        builtin_key="memora",
    )
    async with SessionLocal() as session:
        session.add(row)
        await session.commit()
    return row.id


async def _mk_identity(*, owner: str | None, server_id: str, token: str = TOKEN_A) -> str:
    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session,
            owner_id=owner,
            server_id=server_id,
            expected_endpoint_revision=1,
            name="研究助手",
            label="首枚凭据",
            token=token,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
        return identity.id


async def _bind(*, profile_id: str, server_id: str, identity_id: str, exclusive: bool) -> None:
    async with SessionLocal() as session:
        session.add(
            AgentMcpServer(
                agent_profile_id=profile_id,
                mcp_server_id=server_id,
                position=0,
                identity_id=identity_id,
                exclusive=exclusive,
            )
        )
        await session.commit()


def _run(tmp_path: Path, *, owner: str | None) -> CollabRun:
    return CollabRun(
        team_id="team-t14",
        goal="执行路径",
        workspace_dir=str(tmp_path / "ws"),
        owner_id=owner,
    )


def _node(agent_id: str, *, mcp_ids: list[str] | None = None) -> NodeSpec:
    return NodeSpec(
        key="solo", agent_profile_id=agent_id, label="独岗", mcp_ids=mcp_ids
    )


# --- 14.1 节点契约 ----------------------------------------------------------------------


def test_node_rejects_authorization_fields_and_object_entries():
    """节点不新增身份 / Token / 归属字段，分配只接受 id 字符串数组。"""
    for bad in (
        {"key": "dev", "agent_profile_id": "a1", "identity_id": "i1"},
        {"key": "dev", "agent_profile_id": "a1", "token": "x"},
        {"key": "dev", "agent_profile_id": "a1", "owner_id": "u"},
    ):
        with pytest.raises(Exception):
            NodeSpec.model_validate(bad)
    with pytest.raises(Exception):
        NodeSpec.model_validate(
            {"key": "dev", "agent_profile_id": "a1", "mcp_ids": [{"id": "M"}]}
        )
    # 正常 id 数组仍可用，None 仍保持 None。
    node = NodeSpec.model_validate({"key": "dev", "agent_profile_id": "a1", "mcp_ids": ["M"]})
    assert node.mcp_ids == ["M"]
    assert NodeSpec.model_validate(
        {"key": "dev", "agent_profile_id": "a1"}
    ).mcp_ids is None


async def test_graph_refs_reject_foreign_identity_even_for_admin(client: httpx.AsyncClient):
    """协作图引用别人的独立身份服务：管理员也不放行（422）。"""
    from app.collab.api import _assert_graph_refs_owned

    owner = "u-owner"
    other = "u-other"
    await _mk_profile(pid="p-owner", owner=owner)
    await _mk_profile(pid="p-admin", owner="admin-1")
    server = await _mk_memora_service(owner=owner)
    identity_id = await _mk_identity(owner=owner, server_id=server)
    await _bind(profile_id="p-owner", server_id=server, identity_id=identity_id, exclusive=True)

    admin = SimpleNamespace(id="admin-1", role="admin")
    foreign = GraphSpec(nodes=[_node("p-owner", mcp_ids=[server])])
    async with SessionLocal() as session:
        with pytest.raises(Exception) as exc:
            await _assert_graph_refs_owned(session, admin, foreign)
        assert getattr(exc.value, "status_code", None) == 422


async def test_graph_refs_reject_unbound_identity(client: httpx.AsyncClient):
    """自己的身份服务但没有绑定到节点智能体：保存时拒绝。"""
    from app.collab.api import _assert_graph_refs_owned

    owner = "u-self"
    await _mk_profile(pid="p-self", owner=owner)
    server = await _mk_memora_service(owner=owner)
    await _mk_identity(owner=owner, server_id=server)
    user = SimpleNamespace(id=owner, role="user")
    node = _node("p-self", mcp_ids=[server])
    async with SessionLocal() as session:
        with pytest.raises(Exception) as exc:
            await _assert_graph_refs_owned(session, user, GraphSpec(nodes=[node]))
        assert getattr(exc.value, "status_code", None) == 422


async def test_graph_refs_allow_own_bound_identity(client: httpx.AsyncClient):
    """自己的服务 + 自己的智能体 + 已绑定身份：放行。"""
    from app.collab.api import _assert_graph_refs_owned

    owner = "u-ok"
    await _mk_profile(pid="p-ok", owner=owner)
    server = await _mk_memora_service(owner=owner)
    identity_id = await _mk_identity(owner=owner, server_id=server)
    await _bind(profile_id="p-ok", server_id=server, identity_id=identity_id, exclusive=True)
    user = SimpleNamespace(id=owner, role="user")
    node = _node("p-ok", mcp_ids=[server])
    async with SessionLocal() as session:
        await _assert_graph_refs_owned(session, user, GraphSpec(nodes=[node]))


# --- 14.1 协作执行：身份来自本人的绑定 -------------------------------------------------


async def test_collab_step_mounts_identity_and_keeps_token_off_disk(
    client: httpx.AsyncClient, tmp_path: Path
):
    """协作步骤按节点智能体的身份绑定取身份；清单不含 Token。"""
    owner = "u-collab"
    await _mk_profile(pid="p-collab", owner=owner, memory_provider="memora")
    server = await _mk_memora_service(owner=owner)
    identity_id = await _mk_identity(owner=owner, server_id=server)
    await _bind(profile_id="p-collab", server_id=server, identity_id=identity_id, exclusive=True)

    run = _run(tmp_path, owner=owner)
    async with SessionLocal() as session:
        prepared = await execution.prepare_step(
            session, run=run, node=_node("p-collab"), step_id="s1", prompt="干活"
        )
    # 选中了一个独立身份项，且只解密当前这一枚。
    identity_specs = [spec for spec in prepared.ctx.mcp_servers if spec.required]
    assert identity_specs, prepared.warnings
    auth = identity_specs[0].headers.get("Authorization", "")
    assert auth.startswith("Bearer ")
    assert TOKEN_A not in json.dumps(prepared.warnings)

    # 清单只写名称 / slug / transport，不含任何令牌。
    home = Path(prepared.ctx.home_dir)
    manifest = (home / "mcp-servers.json").read_text(encoding="utf-8")
    assert TOKEN_A not in manifest
    # 有 Memora 绑定 → 知识库提示在场。
    assert "Memora" in (prepared.ctx.system_prompt or "") or "知识库" in (
        prepared.ctx.system_prompt or ""
    )
    # 进程内清单不含密，清理记录为空。
    assert prepared.cleanup is not None and prepared.cleanup.is_empty()


async def test_collab_node_can_exclude_all_mcp(client: httpx.AsyncClient, tmp_path: Path):
    """节点 mcp_ids=[]：本轮不挂 M，也不追加 Memora 提示。"""
    owner = "u-exclude"
    await _mk_profile(pid="p-exclude", owner=owner, memory_provider="memora")
    server = await _mk_memora_service(owner=owner)
    identity_id = await _mk_identity(owner=owner, server_id=server)
    await _bind(profile_id="p-exclude", server_id=server, identity_id=identity_id, exclusive=True)

    run = _run(tmp_path, owner=owner)
    async with SessionLocal() as session:
        prepared = await execution.prepare_step(
            session, run=run, node=_node("p-exclude", mcp_ids=[]), step_id="s1", prompt="干活"
        )
    assert prepared.ctx.mcp_servers == []
    assert "【知识库】" not in (prepared.ctx.system_prompt or "")


async def test_collab_rejects_identity_when_run_owner_differs(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """运行归属与智能体归属不一致：在取密前就拒绝独立身份（StepError）。"""
    owner = "u-real"
    await _mk_profile(pid="p-real", owner=owner, memory_provider="memora")
    server = await _mk_memora_service(owner=owner)
    identity_id = await _mk_identity(owner=owner, server_id=server)
    await _bind(profile_id="p-real", server_id=server, identity_id=identity_id, exclusive=True)

    def _boom(*_a, **_k):
        raise AssertionError("归属不一致时不应解密任何凭据")

    monkeypatch.setattr(execution, "decrypt_for_profile", _boom)
    run = _run(tmp_path, owner="u-admin")  # 管理员跑别人的智能体
    async with SessionLocal() as session:
        with pytest.raises(execution.StepError):
            await execution.prepare_step(
                session, run=run, node=_node("p-real"), step_id="s1", prompt="干活"
            )


async def test_collab_rejects_unassigned_identity_override(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """节点引用了没绑定到这个智能体的身份服务：拒绝且零取密。"""
    owner = "u-unbound"
    await _mk_profile(pid="p-unbound", owner=owner)
    server = await _mk_memora_service(owner=owner)
    await _mk_identity(owner=owner, server_id=server)

    def _boom(*_a, **_k):
        raise AssertionError("未绑定的身份不应被解密")

    monkeypatch.setattr(execution, "decrypt_for_profile", _boom)
    run = _run(tmp_path, owner=owner)
    async with SessionLocal() as session:
        with pytest.raises(execution.StepError):
            await execution.prepare_step(
                session,
                run=run,
                node=_node("p-unbound", mcp_ids=[server]),
                step_id="s1",
                prompt="干活",
            )


async def test_collab_parallel_same_profile_gets_distinct_identity_homes(
    client: httpx.AsyncClient, tmp_path: Path
):
    """同一 profile 同一通道并行、且带独立身份时，隔离「家」按本轮 execution_id 分开。"""
    owner = "u-par"
    await _mk_profile(pid="p-par", owner=owner, memory_provider="memora")
    server = await _mk_memora_service(owner=owner)
    identity_id = await _mk_identity(owner=owner, server_id=server)
    await _bind(profile_id="p-par", server_id=server, identity_id=identity_id, exclusive=True)

    run = _run(tmp_path, owner=owner)
    async with SessionLocal() as a, SessionLocal() as b:
        first = await execution.prepare_step(
            a, run=run, node=_node("p-par"), step_id="s1", prompt="甲"
        )
        second = await execution.prepare_step(
            b, run=run, node=_node("p-par"), step_id="s2", prompt="乙"
        )
    assert first.ctx.home_dir != second.ctx.home_dir


# --- 14.2 IM：可信连接 + 对话归属 ---------------------------------------------------------


async def _mk_im(owner: str) -> tuple[str, str]:
    await _mk_profile(pid=f"p-im-{owner}", owner=owner)
    async with SessionLocal() as session:
        connection = ImConnection(
            platform="telegram",
            agent_profile_id=f"p-im-{owner}",
            owner_id=owner,
        )
        session.add(connection)
        await session.flush()
        chat = ImChat(connection_id=connection.id, chat_key="chat-1")
        session.add(chat)
        await session.commit()
        return connection.id, chat.id


async def test_im_does_not_reuse_foreign_conversation(client: httpx.AsyncClient):
    """伪造 / 别人的 conversation_id：禁止复用，另开新对话。"""
    owner = "u-im"
    conn_id, chat_id = await _mk_im(owner)
    async with SessionLocal() as session:
        foreign = Conversation(
            title="别人的对话", agent_profile_id=f"p-im-u-im", owner_id="u-stranger"
        )
        session.add(foreign)
        await session.flush()
        chat = await session.get(ImChat, chat_id)
        assert chat is not None
        chat.conversation_id = foreign.id
        session.add(chat)
        await session.commit()
        foreign_id = foreign.id

        connection = await session.get(ImConnection, conn_id)
        assert connection is not None
        chat = await session.get(ImChat, chat_id)
        assert chat is not None
        conversation = await bridge.ensure_conversation(session, connection, chat)
        await session.commit()
    assert conversation.id != foreign_id
    assert conversation.owner_id == owner


async def test_im_reuses_own_conversation(client: httpx.AsyncClient):
    """自己的同智能体对话照常复用（上下文连续）。"""
    owner = "u-im2"
    conn_id, chat_id = await _mk_im(owner)
    async with SessionLocal() as session:
        own = Conversation(title="我的对话", agent_profile_id=f"p-im-{owner}", owner_id=owner)
        session.add(own)
        await session.flush()
        chat = await session.get(ImChat, chat_id)
        assert chat is not None
        chat.conversation_id = own.id
        session.add(chat)
        await session.commit()
        own_id = own.id

        connection = await session.get(ImConnection, conn_id)
        assert connection is not None
        chat = await session.get(ImChat, chat_id)
        assert chat is not None
        conversation = await bridge.ensure_conversation(session, connection, chat)
    assert conversation.id == own_id


# --- 14.2 设备：发起方不携带本机身份，执行方续接要核对 -------------------------


async def test_remote_dispatch_sends_only_original_business_fields(monkeypatch: pytest.MonkeyPatch):
    """出站 JSON 只含原有业务参数，不携带本机身份 / 绑定 / 密钥 / MCP 地址 / Token。"""
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["json"] = json.loads(request.content)
        sse = (
            'data: {"type": "message.delta", "text": "远端回复"}\n\n'
            'data: {"type": "run.finished", "payload": {"status": "ok"}}\n\n'
        )
        return httpx.Response(
            200, content=sse.encode(), headers={"content-type": "text/event-stream"}
        )

    real_client = httpx.AsyncClient

    def factory(*_args, **_kwargs):
        return real_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(dispatch.httpx, "AsyncClient", factory)
    request = dispatch.RemoteRequest(
        endpoint="https://device.example.test",
        token="dev_outbound_token",
        agent_type_id="openai-harness",
        prompt="你好",
        model="m",
        title="t",
        workspace_dir=None,
        conversation_id="remote-conv",
        agent_profile_id="remote-profile",
    )
    events = [
        event
        async for event in dispatch.stream_remote_run(
            request, cancel_event=asyncio.Event(), state=dispatch.RemoteRun()
        )
    ]
    body = captured["json"]
    assert isinstance(body, dict)
    allowed = {
        "agent_type_id",
        "prompt",
        "model",
        "title",
        "workspace_dir",
        "conversation_id",
        "agent_profile_id",
    }
    assert set(body) <= allowed
    text = json.dumps(body).lower()
    for banned in ("identity", "mcp", "credential", "secret", "bearer", "api_key"):
        assert banned not in text
    assert any(getattr(event, "type", None) for event in events)


async def test_device_continue_rejects_explicit_other_profile(client: httpx.AsyncClient):
    """续接旧对话时显式点名另一个智能体：409（不能以旧对话的智能体继续）。"""
    from app.api.devices import _remote_conversation

    owner = "u-dev"
    await _mk_profile(pid="p-dev-a", owner=owner)
    await _mk_profile(pid="p-dev-b", owner=owner)
    async with SessionLocal() as session:
        conversation = Conversation(
            title="旧对话", agent_profile_id="p-dev-a", owner_id=owner
        )
        session.add(conversation)
        await session.commit()
        await session.refresh(conversation)
        conv_id = conversation.id
        profile_b = await session.get(AgentProfile, "p-dev-b")
        assert profile_b is not None

    payload = SimpleNamespace(
        conversation_id=conv_id,
        agent_profile_id="p-dev-b",
        agent_type_id="openai-harness",
        model=None,
        title=None,
        workspace_dir=None,
    )
    async with SessionLocal() as session:
        with pytest.raises(Exception) as exc:
            await _remote_conversation(session, payload, profile_b, owner)
    assert getattr(exc.value, "status_code", None) == 409


async def test_device_continue_uses_old_profile_when_not_named(client: httpx.AsyncClient):
    """老客户端没点名：按旧对话实际 profile 续接，而不是随便挑一个。"""
    from app.api.devices import _remote_conversation

    owner = "u-dev2"
    await _mk_profile(pid="p-dev2-a", owner=owner)
    await _mk_profile(pid="p-dev2-b", owner=owner)
    async with SessionLocal() as session:
        conversation = Conversation(
            title="旧对话", agent_profile_id="p-dev2-a", owner_id=owner
        )
        session.add(conversation)
        await session.commit()
        await session.refresh(conversation)
        conv_id = conversation.id
        profile_b = await session.get(AgentProfile, "p-dev2-b")
        assert profile_b is not None

    payload = SimpleNamespace(
        conversation_id=conv_id,
        agent_profile_id=None,
        agent_type_id="openai-harness",
        model=None,
        title=None,
        workspace_dir=None,
    )
    async with SessionLocal() as session:
        _conversation, profile = await _remote_conversation(session, payload, None, owner)
    assert profile.id == "p-dev2-a"


async def test_device_continue_cross_owner_is_404(client: httpx.AsyncClient):
    from app.api.devices import _remote_conversation

    owner = "u-dev3"
    await _mk_profile(pid="p-dev3", owner=owner)
    async with SessionLocal() as session:
        conversation = Conversation(
            title="别人的对话", agent_profile_id="p-dev3", owner_id="u-other3"
        )
        session.add(conversation)
        await session.commit()
        await session.refresh(conversation)
        conv_id = conversation.id
        profile = await session.get(AgentProfile, "p-dev3")
        assert profile is not None
    payload = SimpleNamespace(
        conversation_id=conv_id,
        agent_profile_id=None,
        agent_type_id="openai-harness",
        model=None,
        title=None,
        workspace_dir=None,
    )
    async with SessionLocal() as session:
        with pytest.raises(Exception) as exc:
            await _remote_conversation(session, payload, None, owner)
    assert getattr(exc.value, "status_code", None) == 404


# --- 14.2 召唤：显式清空会话 id -----------------------------------------------------------


async def test_summon_explicitly_clears_session_id(client: httpx.AsyncClient):
    """召唤轮显式传 session_id=None：不续接主场内核会话；不传则照旧沿用对话会话。"""
    await _mk_profile(pid="p-summon", owner=None)
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, "p-summon")
        assert profile is not None
        definition = get_agent(profile.type_id)
        conversation = SimpleNamespace(id="conv-1", model=None, session_id="main-session")
        base = await run_service.build_context(
            session,
            definition,
            profile,
            None,
            conversation,
            "你好",
            [],
            "/tmp",
            credentials={},
        )
        assert base.session_id == "main-session"
        summoned = await run_service.build_context(
            session,
            definition,
            profile,
            None,
            conversation,
            "你好",
            [],
            "/tmp",
            model_override=run_service.SUMMON_IGNORE_MODEL,
            session_id=None,
            credentials={},
        )
        assert summoned.session_id is None


# --- 14.1 节点覆盖表：继承 / 排除 / 只共享 / 未绑定 / 换身份 -------------------------


async def test_collab_node_override_matrix(client: httpx.AsyncClient, tmp_path: Path):
    """节点覆盖的几行：只共享、只身份、以及保存后解绑再运行被拒。"""
    from app.models import McpServer

    owner = "u-matrix"
    await _mk_profile(pid="p-matrix", owner=owner, memory_provider="memora")
    memora = await _mk_memora_service(owner=owner)
    identity_id = await _mk_identity(owner=owner, server_id=memora)
    await _bind(profile_id="p-matrix", server_id=memora, identity_id=identity_id, exclusive=True)
    shared = McpServer(
        id="mcp-shared-matrix", name="共享", slug="shared-matrix", source_kind="manual",
        transport="stdio", command="npx", args=["-y", "s"], enabled=True, available=True,
        owner_id=owner, auth_mode="shared", binding_policy="reusable",
    )
    async with SessionLocal() as session:
        session.add(shared)
        await session.commit()
        session.add(
            AgentMcpServer(
                agent_profile_id="p-matrix", mcp_server_id=shared.id, position=1
            )
        )
        await session.commit()

    run = _run(tmp_path, owner=owner)
    # [S]：只挂共享服务，M 不出现且无 Memora 提示。
    async with SessionLocal() as session:
        only_shared = await execution.prepare_step(
            session, run=run, node=_node("p-matrix", mcp_ids=[shared.id]),
            step_id="s-shared", prompt="干活",
        )
    assert [spec.slug for spec in only_shared.ctx.mcp_servers] == ["shared-matrix"]
    assert "【知识库】" not in (only_shared.ctx.system_prompt or "")

    # [M]：只挂 M，且只解密本人绑定的那一个身份。
    async with SessionLocal() as session:
        only_identity = await execution.prepare_step(
            session, run=run, node=_node("p-matrix", mcp_ids=[memora]),
            step_id="s-id", prompt="干活",
        )
    assert [spec.slug for spec in only_identity.ctx.mcp_servers] == [f"memora-{owner}"]


async def test_collab_saved_then_unbound_identity_is_rejected(
    client: httpx.AsyncClient, tmp_path: Path
):
    """图里还引用 M，但运行前把身份解绑：拒绝且零取密。"""
    owner = "u-unbind"
    await _mk_profile(pid="p-unbind", owner=owner, memory_provider="memora")
    memora = await _mk_memora_service(owner=owner)
    identity_id = await _mk_identity(owner=owner, server_id=memora)
    await _bind(profile_id="p-unbind", server_id=memora, identity_id=identity_id, exclusive=True)
    # 解绑（软删式地删掉关系）。
    async with SessionLocal() as session:
        from app.models import AgentMcpServer as _Link
        from sqlmodel import delete as _delete
        await session.execute(
            _delete(_Link).where(_Link.agent_profile_id == "p-unbind")
        )
        await session.commit()
    run = _run(tmp_path, owner=owner)
    async with SessionLocal() as session:
        with pytest.raises(execution.StepError):
            await execution.prepare_step(
                session, run=run, node=_node("p-unbind", mcp_ids=[memora]),
                step_id="s-unbind", prompt="干活",
            )


async def test_collab_identity_switch_uses_new_key(client: httpx.AsyncClient, tmp_path: Path):
    """保存后把 active 切到 A2：下一轮解析出 A2（图数据未变）。"""
    from app.models import McpIdentity
    from app.runtime import mcp_identities as identities

    owner = "u-switch"
    await _mk_profile(pid="p-switch", owner=owner, memory_provider="memora")
    memora = await _mk_memora_service(owner=owner)
    id1 = await _mk_identity(owner=owner, server_id=memora, token=TOKEN_A)
    await _bind(profile_id="p-switch", server_id=memora, identity_id=id1, exclusive=True)
    async with SessionLocal() as session:
        row = await session.get(McpIdentity, id1)
        assert row is not None
        version = row.version
        await identities.add_credential(
            session, owner_id=owner, server_id=memora, identity_id=id1,
            version=version, label="第二枚", token=TOKEN_B,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
    async with SessionLocal() as session:
        creds = (
            await session.execute(
                __import__("sqlmodel").select(
                    __import__("app.models", fromlist=["McpIdentityCredential"]).McpIdentityCredential
                ).where(
                    __import__("app.models", fromlist=["McpIdentityCredential"]).McpIdentityCredential.identity_id == id1
                )
            )
        ).scalars().all()
        standby = next(c for c in creds if c.status == "standby")
        row = await session.get(McpIdentity, id1)
        assert row is not None
        await identities.activate_credential(
            session, owner_id=owner, server_id=memora, identity_id=id1,
            version=row.version, credential_id=standby.id,
            verifier=identity_verifier("PA"),
        )
        await session.commit()
    run = _run(tmp_path, owner=owner)
    async with SessionLocal() as session:
        prepared = await execution.prepare_step(
            session, run=run, node=_node("p-switch"), step_id="s2", prompt="干活"
        )
    auth = [s.headers.get("Authorization") for s in prepared.ctx.mcp_servers if s.required]
    assert auth and auth[0] == f"Bearer {TOKEN_B}"


async def test_collab_parallel_nodes_one_identity_one_excluded(
    client: httpx.AsyncClient, tmp_path: Path
):
    """同一 profile 同一通道并行、一个继承 M 一个排除 M：家目录不同，释放其中一个不影响另一个。"""
    owner = "u-par2"
    await _mk_profile(pid="p-par2", owner=owner, memory_provider="memora")
    memora = await _mk_memora_service(owner=owner)
    identity_id = await _mk_identity(owner=owner, server_id=memora)
    await _bind(profile_id="p-par2", server_id=memora, identity_id=identity_id, exclusive=True)
    run = _run(tmp_path, owner=owner)
    async with SessionLocal() as a, SessionLocal() as b:
        inherit = await execution.prepare_step(
            a, run=run, node=_node("p-par2"), step_id="s1", prompt="继承"
        )
        excluded = await execution.prepare_step(
            b, run=run, node=_node("p-par2", mcp_ids=[]), step_id="s2", prompt="排除"
        )
    assert inherit.ctx.home_dir != excluded.ctx.home_dir
    assert excluded.ctx.mcp_servers == []
    # 释放其中一个（模拟取消）不影响另一个的上下文。
    await execution.release_prepared(inherit)
    assert excluded.ctx.mcp_servers == []


async def test_collab_prepare_chat_identity_and_cleanup(client: httpx.AsyncClient, tmp_path: Path):
    owner = "u-chatid"
    await _mk_profile(pid="p-chatid", owner=owner, memory_provider="memora")
    memora = await _mk_memora_service(owner=owner)
    identity_id = await _mk_identity(owner=owner, server_id=memora)
    await _bind(profile_id="p-chatid", server_id=memora, identity_id=identity_id, exclusive=True)
    run = _run(tmp_path, owner=owner)
    async with SessionLocal() as session:
        prepared = await execution.prepare_chat(session, run=run, node=_node("p-chatid"), prompt="进展")
    assert any(spec.required for spec in prepared.ctx.mcp_servers)
    await execution.release_prepared(prepared)  # 幂等，不报错
    await execution.release_prepared(prepared)


async def test_collab_prepare_failure_cleans_managed_files(
    client: httpx.AsyncClient, tmp_path: Path
):
    """把一次「含密产物」登记进准备记录，随后释放：文件被清理。"""
    import app.runtime.mcp_secrets as mcp_secrets

    home = tmp_path / "managed-home"
    record = mcp_secrets.CleanupRecord(execution_id="e1")
    mcp_secrets.write_managed_files(home, {"secret.json": "SECRET"}, record=record)
    assert (home / "secret.json").exists()
    await execution.release_prepared_record(record)
    assert not (home / "secret.json").exists()


async def test_collab_mcp_error_becomes_step_error(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """prepare_mcp_home 抛 McpError 时必须转成带节点名的 StepError（不能穿透到 engine）。"""
    owner = "u-mcperr"
    await _mk_profile(pid="p-mcperr", owner=owner, memory_provider="memora")
    memora = await _mk_memora_service(owner=owner)
    identity_id = await _mk_identity(owner=owner, server_id=memora)
    await _bind(profile_id="p-mcperr", server_id=memora, identity_id=identity_id, exclusive=True)

    async def boom(*_a, **_k):
        raise McpError("准备失败", status_code=409)

    monkeypatch.setattr(execution, "prepare_mcp_home", boom)
    run = _run(tmp_path, owner=owner)
    async with SessionLocal() as session:
        with pytest.raises(execution.StepError) as exc:
            await execution.prepare_step(
                session, run=run, node=_node("p-mcperr"), step_id="s1", prompt="干活"
            )
    assert "p-mcperr" in str(exc.value) or "独岗" in str(exc.value)


async def test_duplicate_team_validates_foreign_identity(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """复制协作组也要走归属校验：管理员复制含他人独立身份的图被拒。"""
    from app.settings import get_settings
    from mcp_fixtures import auth_headers, register_user

    monkeypatch.setattr(get_settings(), "auth_enabled", True)
    monkeypatch.setattr(get_settings(), "registration_open", True)
    c = client
    root = await register_user(c, "dup-root")
    u = await register_user(c, "dup-u")
    token = u["access_token"]
    owner = u["user"]["id"]
    # U 建身份服务 + 身份 + 智能体并绑定。
    service = await c.post(
        "/api/mcp-servers",
        json={"name": "U 的身份服务", "transport": "http", "url": SERVICE_URL, "auth_mode": "identity"},
        headers=auth_headers(token),
    )
    assert service.status_code == 201, service.text
    sid = service.json()["id"]
    identity = await c.post(
        f"/api/mcp-servers/{sid}/identities",
        json={"name": "研究助手", "label": "首枚", "token": TOKEN_A,
              "expected_endpoint_revision": service.json()["endpoint_revision"]},
        headers=auth_headers(token),
    )
    assert identity.status_code == 201, identity.text
    agent = await c.post(
        "/api/agents",
        json={"name": "U 的智能体", "type_id": "openai-harness"},
        headers=auth_headers(token),
    )
    assert agent.status_code == 201, agent.text
    aid = agent.json()["id"]
    from app.db import SessionLocal as _SL
    from app.models import AgentMcpServer as _L
    async with _SL() as s:
        s.add(_L(agent_profile_id=aid, mcp_server_id=sid, position=0,
                 identity_id=identity.json()["id"], exclusive=False))
        await s.commit()
    team = await c.post(
        "/api/collab/teams",
        json={
            "name": "U 的协作组", "entry_key": "dev",
            "graph": {"nodes": [{"key": "dev", "agent_profile_id": aid,
                                 "mcp_ids": [sid]}], "edges": []},
        },
        headers=auth_headers(token),
    )
    assert team.status_code == 201, team.text
    # 管理员复制 U 的协作组：图引用他人独立身份 → 422。
    copied = await c.post(
        f"/api/collab/teams/{team.json()['id']}/duplicate",
        headers=auth_headers(root["access_token"]),
    )
    assert copied.status_code == 422, copied.text


async def test_device_owner_none_isolation(client: httpx.AsyncClient):
    """设备执行方 owner_id=None 时不能落到有主智能体（精确归属）。"""
    from app.api.devices import _named_profile, _owned_agents, _pick_profile

    await _mk_profile(pid="p-owned-device", owner="some-user")
    async with SessionLocal() as session:
        assert await _named_profile(session, None, "p-owned-device") is None
        assert await _pick_profile(session, None, "openai-harness") is None
        agents = await _owned_agents(session, None)
        assert "p-owned-device" not in {item["id"] for item in agents}


async def test_device_executor_uses_target_identity(client: httpx.AsyncClient):
    """目标设备选定 Q 就用 Q 自己的身份（B1），本地同名智能体不影响。"""
    from app.api.devices import _remote_conversation
    from app.runtime import mcp_execution

    owner = "u-dev-target"
    await _mk_profile(pid="p-target-p", owner=owner)
    await _mk_profile(pid="p-target-q", owner=owner, memory_provider="memora")
    memora = await _mk_memora_service(owner=owner)
    id_q = await _mk_identity(owner=owner, server_id=memora)
    await _bind(profile_id="p-target-q", server_id=memora, identity_id=id_q, exclusive=True)

    payload = SimpleNamespace(
        conversation_id=None, agent_profile_id="p-target-q",
        agent_type_id="openai-harness", model=None, title="远端", workspace_dir=None,
    )
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, "p-target-q")
        assert profile is not None
        conversation, executed = await _remote_conversation(session, payload, profile, owner)
        assert executed.id == "p-target-q"
        scope = mcp_execution.build_scope(
            owner_id=owner, profile_id=executed.id, scenario=mcp_execution.McpScenario.REMOTE
        )
        selections = await mcp_execution.resolve_bindings(session, scope, executed)
    assert [item.identity_id for item in selections] == [id_q]


async def test_im_rebind_opens_new_conversation_and_rejects_foreign_chat(client: httpx.AsyncClient):
    """聊天换绑智能体后另开新对话；聊天不属于当前连接时拒绝。"""
    owner = "u-im-rebind"
    conn_id, chat_id = await _mk_im(owner)
    await _mk_profile(pid="p-im-rebind-b", owner=owner)
    async with SessionLocal() as session:
        connection = await session.get(ImConnection, conn_id)
        chat = await session.get(ImChat, chat_id)
        assert connection is not None and chat is not None
        old = Conversation(
            title="旧对话", agent_profile_id=f"p-im-{owner}", owner_id=owner
        )
        session.add(old)
        await session.flush()
        chat.conversation_id = old.id
        chat.agent_profile_id = "p-im-rebind-b"
        session.add(chat)
        await session.commit()
        old_id = old.id
        conversation = await bridge.ensure_conversation(session, connection, chat)
        await session.commit()
    assert conversation.id != old_id
    assert conversation.agent_profile_id == "p-im-rebind-b"

    # chat 属于别的连接 → 拒绝。
    from app.im.base import ChatRef  # noqa: F401
    async with SessionLocal() as session:
        other = ImConnection(platform="telegram", owner_id=owner)
        session.add(other)
        await session.commit()
        chat = await session.get(ImChat, chat_id)
        assert chat is not None
        with pytest.raises(bridge.ConfigurationError):
            await bridge.ensure_conversation(session, other, chat)


async def test_graph_refs_duplicate_node_key_cannot_bypass(client: httpx.AsyncClient):
    """同 key 的两个节点：后一个不能覆盖前一个的引用集合（按节点下标校验）。"""
    from app.collab.api import _assert_graph_refs_owned

    owner = "u-dup-admin"
    other = "u-dup-victim"
    await _mk_profile(pid="p-dup-admin", owner=owner)
    await _mk_profile(pid="p-dup-victim", owner=other)
    server = await _mk_memora_service(owner=other)
    id_victim = await _mk_identity(owner=other, server_id=server)
    await _bind(profile_id="p-dup-victim", server_id=server, identity_id=id_victim, exclusive=True)

    user = SimpleNamespace(id=owner, role="admin")
    graph = GraphSpec(nodes=[
        NodeSpec(key="dup", agent_profile_id="p-dup-victim", mcp_ids=[server]),
        NodeSpec(key="dup", agent_profile_id="p-dup-admin", mcp_ids=[]),
    ])
    async with SessionLocal() as session:
        with pytest.raises(Exception) as exc:
            await _assert_graph_refs_owned(session, user, graph)
        assert getattr(exc.value, "status_code", None) == 422


async def test_prepare_run_rejects_owner_mismatch(client: httpx.AsyncClient):
    """显式传入的可信 owner_id 与父对话归属不一致：准备阶段直接拒绝。"""
    await _mk_profile(pid="p-owner-mismatch", owner="u-owner-a")
    async with SessionLocal() as session:
        conversation = Conversation(
            title="归属不一致", agent_profile_id="p-owner-mismatch", owner_id="u-owner-b"
        )
        session.add(conversation)
        await session.commit()
        await session.refresh(conversation)
        conv_id = conversation.id
    payload = SimpleNamespace(
        content="你好", attachments=None, workspace_dir=None,
        reset_session=False, summon_profile_id=None, device_id=None,
    )
    with pytest.raises(run_service.ConfigurationError):
        async with SessionLocal() as session:
            await run_service.prepare_run(
                session, conv_id, payload, owner_id="u-owner-a"
            )
