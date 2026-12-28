"""T13 · Memora 知识库提供方、绑定事务与提示词。

按《工程实施手册》T13 验收：

* 知识库提供方只有 ``basic_memory | memora``，旧行默认旧库；``memory_mode`` 只属于
  Basic Memory，切走保留旧值；
* 两条写入口（``PATCH /api/agents/{id}`` 与 ``PUT .../mcp-servers``）共用同一事务
  逻辑：先算出最终完整绑定与提供方，校验权限 / 确认 / 能力 / 占用 / 版本，再由
  ``replace_bindings`` 写关系与 profile；同一保存操作 ``mcp_revision`` 最多加一；
* 13.1 的状态表逐行覆盖；失败断言用**独立数据库会话**读回；
* 纯 Memora 场景不触发任何 Basic Memory 外部操作；
* 每轮只挂一个 Memora、不挂 Basic；提示词与压缩估算使用同一份文本；
* 辅助任务与节点排除均不追加提示；
* 启用 Memora 却缺少绑定时普通运行明确失败，不退回 Basic。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlmodel import select

from app import knowledge_base
from app.agents.mcp import McpServerSpec
from app.bootstrap import backfill_agent_memory
from app.db import SessionLocal
from app.models import (
    AgentMcpServer,
    AgentProfile,
    McpIdentity,
    McpServer,
)
from app.persona import compose_system_prompt
from app.runtime import agent_memory
from app.runtime import mcp as mcp_service
from app.runtime import mcp_execution
from app.runtime import mcp_identities as identities
from app.runtime import memory_http
from app.runtime import memory_settings
from app.runtime import service as runtime_service
from app.runtime.mcp_common import McpError
from app.runtime.memory_settings import MemorySettingsError
from app.runtime.service import ConfigurationError, prepare_run
from app.schemas import SendMessage
from mcp_fixtures import (
    auth_client,
    auth_headers,
    create_harness_agent,
    create_legacy_server,
    identity_verifier,
    random_token,
    register_user,
)

MEMORA_HOST = "memora.example.test"
ORIGIN = f"https://{MEMORA_HOST}"
SERVICE_URL = f"{ORIGIN}/mcp/agent"

TOKEN_A = random_token("a")
TOKEN_B = random_token("b")
TOKEN_C = random_token("c")


# --- 夹具与辅助 -----------------------------------------------------------------


@pytest.fixture(autouse=True)
def basic_ops(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """禁用所有 Basic Memory 外部操作；记录是否有调用（纯 Memora 必须为 0）。"""
    calls: list[str] = []

    async def fake_ensure(name: str) -> Path:
        calls.append(f"ensure:{name}")
        return Path("/tmp/coda-fake-bm")

    async def fake_warm() -> None:
        calls.append("warm")

    async def no_shared() -> None:
        return None

    monkeypatch.setattr(memory_settings, "ensure_project", fake_ensure)
    monkeypatch.setattr(agent_memory, "warm_shared", fake_warm)
    monkeypatch.setattr(memory_http, "shared_url", no_shared)
    return calls


async def _ready_memora(
    client: httpx.AsyncClient, username: str
) -> tuple[str, str, str]:
    """注册用户并配置好内置 Memora 地址，返回 ``(token, owner_id, mcp_id)``。"""
    user = await register_user(client, username)
    token = user["access_token"]
    owner_id = user["user"]["id"]
    response = await client.get("/api/mcp-servers", headers=auth_headers(token))
    assert response.status_code == 200, response.text
    row = next(
        item for item in response.json()["items"] if item.get("builtin_key") == "memora"
    )
    configured = await client.patch(
        f"/api/mcp-servers/{row['id']}",
        json={"url": SERVICE_URL, "enabled": True},
        headers=auth_headers(token),
    )
    assert configured.status_code == 200, configured.text
    return token, owner_id, row["id"]


async def _create_identity(
    owner_id: str,
    server_id: str,
    *,
    name: str = "研究助手",
    subject: str = "PA",
    token: str | None = None,
) -> str:
    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session,
            owner_id=owner_id,
            server_id=server_id,
            expected_endpoint_revision=1,
            name=name,
            label="首枚凭据",
            token=token or TOKEN_A,
            verifier=identity_verifier(subject, instance=ORIGIN),
        )
        await session.commit()
        return identity.id


async def _profile_row(profile_id: str) -> AgentProfile:
    async with SessionLocal() as session:
        row = await session.get(AgentProfile, profile_id)
        assert row is not None
        return row


async def _bindings(profile_id: str) -> list[mcp_service.Binding]:
    async with SessionLocal() as session:
        return await mcp_service.bindings_for_profile(session, profile_id)


async def _snapshot(profile_id: str) -> dict[str, Any]:
    profile = await _profile_row(profile_id)
    return {
        "enabled": bool(profile.memory_enabled),
        "provider": knowledge_base.memory_provider(profile),
        "mode": knowledge_base.memory_mode(profile),
        "revision": int(profile.mcp_revision or 0),
        "core": profile.core_memory,
        "bindings": [
            (item.mcp_server_id, item.identity_id)
            for item in await _bindings(profile_id)
        ],
    }


def _binding_payload(mcp_id: str, identity_id: str | None) -> dict[str, Any]:
    return {"mcp_server_id": mcp_id, "identity_id": identity_id}


async def _patch_agent(
    client: httpx.AsyncClient, token: str, profile_id: str, body: dict[str, Any]
) -> httpx.Response:
    return await client.patch(
        f"/api/agents/{profile_id}", json=body, headers=auth_headers(token)
    )


async def _put_bindings(
    client: httpx.AsyncClient,
    token: str,
    profile_id: str,
    bindings: list[dict[str, Any]],
    expected_revision: int,
    *,
    confirm: bool = False,
) -> httpx.Response:
    return await client.put(
        f"/api/agents/{profile_id}/mcp-servers",
        json={
            "bindings": bindings,
            "expected_revision": expected_revision,
            "confirm_memory_switch": confirm,
        },
        headers=auth_headers(token),
    )


# --- 纯函数与提示词 ---------------------------------------------------------


def test_knowledge_base_provider_and_turn_notice_are_pure():
    basic = AgentProfile(
        id="p1",
        name="旧库",
        type_id="openai-harness",
        system_prompt="你是测试员。",
        memory_enabled=True,
        memory_mode="private",
    )
    assert knowledge_base.memory_provider(basic) == "basic_memory"
    assert knowledge_base.uses_basic_memory(basic) is True
    assert knowledge_base.uses_memora(basic) is False
    basic_notice = knowledge_base.notice(basic)
    assert basic_notice and "bm_search" in basic_notice
    assert knowledge_base.turn_notice(
        basic, knowledge_base.MemoryTurn("basic_memory")
    ) == basic_notice

    memora = AgentProfile(
        id="p2",
        name="新库",
        type_id="openai-harness",
        system_prompt="你是测试员。",
        memory_enabled=True,
        memory_provider="memora",
        memory_mode="private",
    )
    assert knowledge_base.uses_basic_memory(memora) is False
    assert knowledge_base.uses_memora(memora) is True
    assert knowledge_base.memory_mode(memora) == "private"  # 旧 mode 保留
    assert knowledge_base.notice(memora) is None
    # 默认拼装（未提供哨兵）只沿用旧库提示：新库不会被塞进 bm_* 规则。
    assert "【知识库】" not in (compose_system_prompt(memora, None) or "")

    memora_prompt = knowledge_base.turn_notice(
        memora, knowledge_base.MemoryTurn("memora", "Memora")
    )
    assert memora_prompt is not None
    assert "【知识库】" in memora_prompt
    for needle in (
        "list_projects",
        "project_id",
        "search_notes",
        "read_note",
        "create_note",
        "sha256",
        "expected_sha256",
        "write",
        "delete",
    ):
        assert needle in memora_prompt, needle
    assert "bm_" not in memora_prompt
    assert "agent-shared" not in memora_prompt
    # 显式不追加（None）优先于默认；显式字符串原样使用。
    assert compose_system_prompt(basic, None, knowledge_notice=None) == basic.system_prompt
    explicit = compose_system_prompt(memora, None, knowledge_notice=memora_prompt)
    assert explicit and "【知识库】" in explicit
    assert compose_system_prompt(memora, None, knowledge_notice=None) == memora.system_prompt
    # 无 Memora 选择时不生成新提示；辅助运行 / 排除同理。
    assert knowledge_base.turn_notice(memora, None) is None


def test_knowledge_base_gate_helpers_keep_old_profile_default():
    legacy = AgentProfile(id="old", name="老库", type_id="openai-harness")
    assert knowledge_base.memory_provider(legacy) == "basic_memory"
    assert knowledge_base.uses_basic_memory(legacy) is False
    legacy.memory_enabled = True
    assert knowledge_base.uses_basic_memory(legacy) is True
    dirty = AgentProfile(
        id="dirty", name="脏值", type_id="openai-harness", memory_provider="weird"
    )
    assert knowledge_base.memory_provider(dirty) == "basic_memory"


@pytest.mark.asyncio
async def test_memora_does_not_trigger_basic_external_operations(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    basic_ops: list[str],
):
    async def forbidden(*_args, **_kwargs):
        raise AssertionError("纯 Memora 场景不应触发旧 Basic Memory 操作")

    monkeypatch.setattr(memory_settings, "ensure_project", forbidden)
    monkeypatch.setattr(agent_memory, "warm_shared", forbidden)
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-no-basic")
    identity_id = await _create_identity(owner_id, mcp_id)
    agent = await create_harness_agent(auth_client, token, "纯Memora")
    response = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_id),
            "expected_revision": 0,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["memory_enabled"] is True
    assert response.json()["memory_provider"] == "memora"
    assert basic_ops == []

    # 旧项目补登记跳过新提供方。
    await agent_memory.ensure_enabled_projects()
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        await agent_memory.ensure_project(profile)
    assert basic_ops == []


# --- 两条写入口与状态表 -------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_put_switch_table_and_confirm(
    auth_client: httpx.AsyncClient, basic_ops: list[str]
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-mcp-put")
    identity_a = await _create_identity(owner_id, mcp_id, name="A", subject="PA", token=TOKEN_A)
    identity_b = await _create_identity(owner_id, mcp_id, name="B", subject="PB", token=TOKEN_B)
    identity_c = await _create_identity(owner_id, mcp_id, name="C", subject="PC", token=TOKEN_C)
    shared = await create_legacy_server(
        auth_client, token, "普通共享服务", slug="t13-shared"
    )

    # 1) 关闭 → 从 MCP 页加 M→A：启用 memora，唯一有效绑定，其他项顺序不变。
    off_agent = await create_harness_agent(auth_client, token, "关闭状态")
    first = await _put_bindings(
        auth_client,
        token,
        off_agent["id"],
        [_binding_payload(shared["id"], None), _binding_payload(mcp_id, identity_a)],
        expected_revision=0,
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["memory_enabled"] is True
    assert body["memory_provider"] == "memora"
    assert body["memory_mode"] == "shared"  # 旧 mode 保留
    assert [b.mcp_server_id for b in await _bindings(off_agent["id"])] == [
        shared["id"],
        mcp_id,
    ]
    assert body["mcp_revision"] == 1

    # 2) Basic 开启 → 从 MCP 页加 M：未确认 409，原库不动；确认后切换。
    basic_agent = await create_harness_agent(auth_client, token, "基本库开启")
    enabled = await _patch_agent(
        auth_client,
        token,
        basic_agent["id"],
        {
            "memory_enabled": True,
            "memory_mode": "private",
            "memory_provider": "basic_memory",
        },
    )
    assert enabled.status_code == 200, enabled.text
    before = await _snapshot(basic_agent["id"])
    assert before["enabled"] is True and before["provider"] == "basic_memory"
    conflict = await _put_bindings(
        auth_client,
        token,
        basic_agent["id"],
        [_binding_payload(mcp_id, identity_a)],
        expected_revision=before["revision"],
    )
    assert conflict.status_code == 409
    assert await _snapshot(basic_agent["id"]) == before
    switched = await _put_bindings(
        auth_client,
        token,
        basic_agent["id"],
        [_binding_payload(mcp_id, identity_c)],
        expected_revision=before["revision"],
        confirm=True,
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["memory_provider"] == "memora"
    assert switched.json()["memory_enabled"] is True
    assert switched.json()["memory_mode"] == "private"  # 切走保留旧 mode

    # 3) 换身份 B：未确认 409 原库不动；确认后原位替换，其他项顺序不变。
    put_shared = await _put_bindings(
        auth_client,
        token,
        basic_agent["id"],
        [
            _binding_payload(mcp_id, identity_c),
            _binding_payload(shared["id"], None),
        ],
        expected_revision=switched.json()["mcp_revision"],
    )
    assert put_shared.status_code == 200, put_shared.text
    before_change = await _snapshot(basic_agent["id"])
    unconfirmed = await _put_bindings(
        auth_client,
        token,
        basic_agent["id"],
        [
            _binding_payload(mcp_id, identity_b),
            _binding_payload(shared["id"], None),
        ],
        expected_revision=before_change["revision"],
    )
    assert unconfirmed.status_code == 409
    assert await _snapshot(basic_agent["id"]) == before_change
    changed = await _put_bindings(
        auth_client,
        token,
        basic_agent["id"],
        [
            _binding_payload(mcp_id, identity_b),
            _binding_payload(shared["id"], None),
        ],
        expected_revision=before_change["revision"],
        confirm=True,
    )
    assert changed.status_code == 200, changed.text
    assert [b.mcp_server_id for b in await _bindings(basic_agent["id"])] == [
        mcp_id,
        shared["id"],
    ]
    assert (await _bindings(basic_agent["id"]))[0].identity_id == identity_b

    # 4) B 已被另一个智能体独占时，换绑整笔失败、原绑定不变。
    occupant = await create_harness_agent(auth_client, token, "占用者")
    back_to_a = await _put_bindings(
        auth_client,
        token,
        basic_agent["id"],
        [
            _binding_payload(mcp_id, identity_c),
            _binding_payload(shared["id"], None),
        ],
        expected_revision=changed.json()["mcp_revision"],
        confirm=True,
    )
    assert back_to_a.status_code == 200, back_to_a.text
    occupied = await _put_bindings(
        auth_client,
        token,
        occupant["id"],
        [_binding_payload(mcp_id, identity_b)],
        expected_revision=0,
    )
    assert occupied.status_code == 200, occupied.text
    before_conflict = await _snapshot(basic_agent["id"])
    taken = await _put_bindings(
        auth_client,
        token,
        basic_agent["id"],
        [
            _binding_payload(mcp_id, identity_b),
            _binding_payload(shared["id"], None),
        ],
        expected_revision=before_conflict["revision"],
        confirm=True,
    )
    assert taken.status_code == 409
    assert await _snapshot(basic_agent["id"]) == before_conflict


@pytest.mark.asyncio
async def test_patch_transitions_old_requests_and_project_failure(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    basic_ops: list[str],
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-patch")
    identity_a = await _create_identity(owner_id, mcp_id, name="A", subject="PA", token=TOKEN_A)
    identity_b = await _create_identity(owner_id, mcp_id, name="B", subject="PB", token=TOKEN_B)
    agent = await create_harness_agent(auth_client, token, "PATCH 切换")

    # Basic 开启（private）→ PATCH 切 Memora：未确认 409，确认后切。
    basic_on = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_mode": "private",
            "memory_provider": "basic_memory",
        },
    )
    assert basic_on.status_code == 200, basic_on.text
    before = await _snapshot(agent["id"])
    unconfirmed = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": before["revision"],
            "confirm_memory_switch": False,
        },
    )
    assert unconfirmed.status_code == 409
    assert await _snapshot(agent["id"]) == before
    switched = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": before["revision"],
            "confirm_memory_switch": True,
        },
    )
    assert switched.status_code == 200, switched.text
    after_switch = await _snapshot(agent["id"])
    assert after_switch["enabled"] is True
    assert after_switch["provider"] == "memora"
    assert after_switch["mode"] == "private"
    assert after_switch["bindings"] == [(mcp_id, identity_a)]
    revision_after = after_switch["revision"]

    # 修改核心记忆 + 旧请求重复相同开关：不隐式切库，身份保持，revision 不变。
    old_repeat = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {"core_memory": "新记忆", "memory_enabled": True, "memory_mode": "shared"},
    )
    assert old_repeat.status_code == 200, old_repeat.text
    repeated = await _snapshot(agent["id"])
    assert repeated["provider"] == "memora"
    assert repeated["enabled"] is True
    assert repeated["mode"] == "private"
    assert repeated["bindings"] == [(mcp_id, identity_a)]
    assert repeated["core"] == "新记忆"
    assert repeated["revision"] == revision_after

    # 旧请求试图关闭 Memora：409 提示升级。
    old_close = await _patch_agent(
        auth_client, token, agent["id"], {"memory_enabled": False}
    )
    assert old_close.status_code == 409
    assert await _snapshot(agent["id"]) == repeated

    # Memora → 关闭（新协议）：enabled=false，保留 provider=memora，移除绑定；身份仍在。
    closed = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": False,
            "memory_provider": "memora",
            "expected_revision": repeated["revision"],
        },
    )
    assert closed.status_code == 200, closed.text
    closed_snapshot = await _snapshot(agent["id"])
    assert closed_snapshot["enabled"] is False
    assert closed_snapshot["provider"] == "memora"
    assert closed_snapshot["bindings"] == []
    assert closed_snapshot["revision"] == repeated["revision"] + 1
    async with SessionLocal() as session:
        assert await session.get(McpIdentity, identity_a) is not None

    # 再次启用（已关闭，不需要 confirm；需要 binding 与 expected_revision）。
    reopened = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": closed_snapshot["revision"],
        },
    )
    assert reopened.status_code == 200, reopened.text
    reopened_snapshot = await _snapshot(agent["id"])
    assert reopened_snapshot["enabled"] is True
    assert reopened_snapshot["bindings"] == [(mcp_id, identity_a)]

    # 换身份 B 未确认 409；确认后原位替换。
    bad_rebind = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_b),
            "expected_revision": reopened_snapshot["revision"],
            "confirm_memory_switch": False,
        },
    )
    assert bad_rebind.status_code == 409
    assert await _snapshot(agent["id"]) == reopened_snapshot
    rebound = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_b),
            "expected_revision": reopened_snapshot["revision"],
            "confirm_memory_switch": True,
        },
    )
    assert rebound.status_code == 200, rebound.text
    rebound_snapshot = await _snapshot(agent["id"])
    assert rebound_snapshot["bindings"] == [(mcp_id, identity_b)]

    # Memora → 开启 Basic：旧项目准备失败则整笔不改（绑定与 profile 均不动）。
    async def fail_ensure(_name: str) -> Path:
        raise MemorySettingsError("模拟旧项目准备失败")

    monkeypatch.setattr(memory_settings, "ensure_project", fail_ensure)
    failed_switch = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "basic_memory",
            "expected_revision": rebound_snapshot["revision"],
            "confirm_memory_switch": True,
        },
    )
    assert failed_switch.status_code == 422
    assert await _snapshot(agent["id"]) == rebound_snapshot

    # 恢复成功：移除 M 绑定、启用 basic_memory、保留旧 mode。
    async def ok_ensure(name: str) -> Path:
        basic_ops.append(f"ensure:{name}")
        return Path("/tmp/coda-fake-bm")

    monkeypatch.setattr(memory_settings, "ensure_project", ok_ensure)
    to_basic = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "basic_memory",
            "expected_revision": rebound_snapshot["revision"],
            "confirm_memory_switch": True,
        },
    )
    assert to_basic.status_code == 200, to_basic.text
    basic_snapshot = await _snapshot(agent["id"])
    assert basic_snapshot["enabled"] is True
    assert basic_snapshot["provider"] == "basic_memory"
    assert basic_snapshot["mode"] == "private"
    assert basic_snapshot["bindings"] == []
    assert any(call.startswith("ensure:agent-") for call in basic_ops)


@pytest.mark.asyncio
async def test_mcp_put_remove_memora_and_old_form_is_rejected(
    auth_client: httpx.AsyncClient,
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-remove")
    identity_a = await _create_identity(owner_id, mcp_id)
    shared = await create_legacy_server(
        auth_client, token, "共享二", slug="t13-shared-2"
    )
    agent = await create_harness_agent(auth_client, token, "移除绑定")
    enabled = await _put_bindings(
        auth_client,
        token,
        agent["id"],
        [_binding_payload(shared["id"], None), _binding_payload(mcp_id, identity_a)],
        expected_revision=0,
    )
    assert enabled.status_code == 200, enabled.text
    revision = enabled.json()["mcp_revision"]

    # 旧 mcp_ids 试图移除 M：409（提示升级），数据库不动。
    before = await _snapshot(agent["id"])
    legacy_remove = await auth_client.put(
        f"/api/agents/{agent['id']}/mcp-servers",
        json={"mcp_ids": [shared["id"]]},
        headers=auth_headers(token),
    )
    assert legacy_remove.status_code == 409
    assert "Memora" in legacy_remove.json()["detail"]
    assert await _snapshot(agent["id"]) == before

    # 新 PUT 显式移除 M 即可关闭：保留 provider=memora，移除绑定。
    removed = await _put_bindings(
        auth_client,
        token,
        agent["id"],
        [_binding_payload(shared["id"], None)],
        expected_revision=revision,
    )
    assert removed.status_code == 200, removed.text
    removed_snapshot = await _snapshot(agent["id"])
    assert removed_snapshot["enabled"] is False
    assert removed_snapshot["provider"] == "memora"
    assert removed_snapshot["bindings"] == [(shared["id"], None)]
    assert removed_snapshot["revision"] == revision + 1

    # 旧形态保留已存在的同一身份绑定可以，但不得新建 / 换绑 / 隐式删除。
    re_enabled = await _put_bindings(
        auth_client,
        token,
        agent["id"],
        [_binding_payload(shared["id"], None), _binding_payload(mcp_id, identity_a)],
        expected_revision=removed_snapshot["revision"],
    )
    assert re_enabled.status_code == 200, re_enabled.text
    old_form = await auth_client.put(
        f"/api/agents/{agent['id']}/mcp-servers",
        json={"mcp_ids": [mcp_id, shared["id"]]},
        headers=auth_headers(token),
    )
    assert old_form.status_code == 200, old_form.text
    assert [b.mcp_server_id for b in await _bindings(agent["id"])] == [
        mcp_id,
        shared["id"],
    ]
    assert (await _bindings(agent["id"]))[0].identity_id == identity_a


@pytest.mark.asyncio
async def test_create_reject_duplicate_soft_delete_and_kernel_change(
    auth_client: httpx.AsyncClient,
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-create-duplicate")
    identity_a = await _create_identity(owner_id, mcp_id)
    # 创建时试图启用 Memora：明确拒绝并提示先创建。
    rejected = await auth_client.post(
        "/api/agents",
        json={
            "name": "直接 Memora",
            "type_id": "openai-harness",
            "memory_enabled": True,
            "memory_provider": "memora",
        },
        headers=auth_headers(token),
    )
    assert rejected.status_code == 422
    assert "创建" in rejected.json()["detail"]

    agent = await create_harness_agent(auth_client, token, "源智能体")
    baseline = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_mode": "private",
            "memory_provider": "basic_memory",
        },
    )
    assert baseline.status_code == 200
    rev = baseline.json()["mcp_revision"]
    enabled = await _put_bindings(
        auth_client,
        token,
        agent["id"],
        [_binding_payload(mcp_id, identity_a)],
        expected_revision=rev,
        confirm=True,
    )
    assert enabled.status_code == 200, enabled.text

    # 副本：关闭、无身份、保留旧 memory_mode。
    clone = await auth_client.post(
        f"/api/agents/{agent['id']}/duplicate", headers=auth_headers(token)
    )
    assert clone.status_code == 201, clone.text
    clone_body = clone.json()
    assert clone_body["memory_enabled"] is False
    assert clone_body["memory_provider"] == "memora"
    assert clone_body["memory_mode"] == "private"
    assert clone_body["mcp_servers"] == []
    assert await _bindings(clone_body["id"]) == []

    # 换到不支持独立身份连接的内核：409 且不静默切换身份。
    before_change = await _snapshot(agent["id"])
    changed = await _patch_agent(
        auth_client, token, agent["id"], {"type_id": "qwen-cli"}
    )
    assert changed.status_code == 409
    assert await _snapshot(agent["id"]) == before_change

    # 软删除后通过解除占用入口显式解绑：同步关闭知识库，保留身份。
    deleted = await auth_client.delete(
        f"/api/agents/{agent['id']}", headers=auth_headers(token)
    )
    assert deleted.status_code == 204
    async with SessionLocal() as session:
        identity = await session.get(McpIdentity, identity_a)
        assert identity is not None
        version = int(identity.version or 1)
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        expected_revision = int(profile.mcp_revision or 0)
    released = await auth_client.delete(
        f"/api/mcp-servers/{mcp_id}/identities/{identity_a}/bindings/{agent['id']}",
        params={"version": version, "expected_revision": expected_revision},
        headers=auth_headers(token),
    )
    assert released.status_code == 204, released.text
    released_snapshot = await _snapshot(agent["id"])
    assert released_snapshot["enabled"] is False
    assert released_snapshot["provider"] == "memora"
    assert released_snapshot["bindings"] == []
    async with SessionLocal() as session:
        assert await session.get(McpIdentity, identity_a) is not None


# --- 原子性、失败恢复与旧库回填 --------------------------------------------------------


@pytest.mark.asyncio
async def test_transaction_failure_after_flush_rolls_back_independent_session(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-atomic")
    identity_a = await _create_identity(owner_id, mcp_id)
    agent = await create_harness_agent(auth_client, token, "原子性")
    baseline = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_mode": "private",
            "memory_provider": "basic_memory",
        },
    )
    assert baseline.status_code == 200
    before = await _snapshot(agent["id"])

    # 1) 运行层写完关系并 flush 后、commit 前失败：独立会话读回原状态。
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        await mcp_service.save_agent_memory(
            session,
            profile,
            enabled=True,
            provider="memora",
            binding=mcp_service.Binding(mcp_id, identity_a),
            binding_provided=True,
            new_protocol=True,
            expected_revision=before["revision"],
            expected_revision_provided=True,
            confirm=True,
            owner_id=owner_id,
            builtin_owner_id=owner_id,
        )
        # flush 已发生：同一会话可见新关系与新字段。
        assert profile.memory_provider == "memora"
        assert await mcp_service.bindings_for_profile(session, profile.id) == [
            mcp_service.Binding(mcp_id, identity_a)
        ]
        await session.rollback()
    assert await _snapshot(agent["id"]) == before

    # 2) API 入口在 profile 写入 / 关系 flush 后、commit 前的辅助步骤失败：整笔回滚。
    from app.credentials import CredentialError
    from app.api import agents as agents_api

    async def fail_credentials(*_args, **_kwargs):
        raise CredentialError("模拟写入失败", status_code=422)

    monkeypatch.setattr(
        agents_api.credential_service, "set_agent_credentials", fail_credentials
    )
    failed = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": before["revision"],
            "confirm_memory_switch": True,
            "credentials": [],
        },
    )
    assert failed.status_code == 422
    assert await _snapshot(agent["id"]) == before


@pytest.mark.asyncio
async def test_restart_backfill_and_basic_gates_do_not_override_memora(
    auth_client: httpx.AsyncClient, basic_ops: list[str]
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-backfill")
    identity_a = await _create_identity(owner_id, mcp_id)
    agent = await create_harness_agent(auth_client, token, "回填保护")
    enabled = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": 0,
        },
    )
    assert enabled.status_code == 200, enabled.text

    # 模拟旧库里残留的手工 Basic Memory 分配：旧回填不得覆盖已选 Memora。
    async with SessionLocal() as session:
        legacy = McpServer(
            id="legacy-basic-t13",
            name="Basic Memory",
            slug="Basic-Memory",
            command="/x/bm",
            args=["mcp"],
            owner_id=owner_id,
        )
        session.add(legacy)
        await session.flush()
        session.add(
            AgentMcpServer(
                agent_profile_id=agent["id"], mcp_server_id=legacy.id, position=5
            )
        )
        await session.commit()
    marker = None
    try:
        from app.settings import get_settings

        marker = get_settings().data_dir / ".agent_memory_backfilled"
        if marker.exists():
            marker.unlink()
        async with SessionLocal() as session:
            await backfill_agent_memory(session)
        snapshot = await _snapshot(agent["id"])
        assert snapshot["provider"] == "memora"
        assert snapshot["enabled"] is True
        assert (mcp_id, identity_a) in snapshot["bindings"]
    finally:
        if marker is not None and marker.exists():
            marker.unlink()
    assert basic_ops == []


# --- 运行、提示词与估算 -----------------------------------------------------------


@pytest.mark.asyncio
async def test_memora_run_mounts_once_prompt_matches_compaction_and_estimate(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    basic_ops: list[str],
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-run")
    identity_a = await _create_identity(owner_id, mcp_id)
    agent = await create_harness_agent(auth_client, token, "运行验证")
    enabled = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": 0,
        },
    )
    assert enabled.status_code == 200, enabled.text
    conversation = await auth_client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"]},
        headers=auth_headers(token),
    )
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]

    captured: dict[str, str | None] = {}

    async def spy_auto_compact(conversation_row, rows, *, system_prompt, prompt, settings):
        captured["system_prompt"] = system_prompt
        return []

    monkeypatch.setattr(runtime_service, "_auto_compact_context", spy_auto_compact)
    async with SessionLocal() as session:
        prepared = await prepare_run(
            session, conversation_id, SendMessage(content="你好")
        )
    prompt_text = prepared.ctx.system_prompt or ""
    assert prompt_text.count("【知识库】") == 1
    assert "list_projects" in prompt_text
    assert "bm_search" not in prompt_text
    assert captured["system_prompt"] == prompt_text
    assert [spec.slug for spec in prepared.ctx.mcp_servers] == ["memora"]
    assert len(prepared.ctx.mcp_servers) == 1
    assert all(spec.slug != "basic-memory" for spec in prepared.ctx.mcp_servers)
    assert basic_ops == []

    # 估算点：只读元数据（不调 mcp_service.decrypt），提示文本与实际发送一致。
    def forbidden_decrypt(*_args, **_kwargs):
        raise AssertionError("估算点不允许解密")

    monkeypatch.setattr(mcp_service, "decrypt", forbidden_decrypt)
    context_view = await auth_client.get(
        f"/api/conversations/{conversation_id}/context", headers=auth_headers(token)
    )
    assert context_view.status_code == 200, context_view.text
    assert "知识库提示当前不可用" not in context_view.json()["estimation"]
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        notice, approximate = await mcp_execution.estimate_memory_notice(session, profile)
    assert approximate is False
    assert notice == knowledge_base.memora_notice()

    # 身份停用后估算不可用：省略提示并注明近似，但接口本身仍 200。
    async with SessionLocal() as session:
        identity = await session.get(McpIdentity, identity_a)
        assert identity is not None
        identity.enabled = False
        session.add(identity)
        await session.commit()
    degraded = await auth_client.get(
        f"/api/conversations/{conversation_id}/context", headers=auth_headers(token)
    )
    assert degraded.status_code == 200, degraded.text
    assert "知识库提示当前不可用" in degraded.json()["estimation"]

    # system.py 的上下文上限校验同样降级为近似并注明（不因单个服务未就绪失败）。
    context_put = await auth_client.put(
        "/api/system/context",
        json={
            "conversation_id": conversation_id,
            "limit_tokens": 64000,
            "threshold_ratio": 0.8,
        },
        headers=auth_headers(token),
    )
    assert context_put.status_code == 200, context_put.text
    assert context_put.json().get("knowledge_base_estimate") == "approximate"
    assert "近似" in (context_put.json().get("knowledge_base_note") or "")


@pytest.mark.asyncio
async def test_memora_missing_binding_fails_run_and_auxiliary_or_override_has_no_prompt(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-run-fail")
    identity_a = await _create_identity(owner_id, mcp_id)
    agent = await create_harness_agent(auth_client, token, "失效运行")
    enabled = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": 0,
        },
    )
    assert enabled.status_code == 200, enabled.text
    conversation = (
        await auth_client.post(
            "/api/conversations",
            json={"agent_profile_id": agent["id"]},
            headers=auth_headers(token),
        )
    ).json()

    # 模拟已启用 Memora 却缺少绑定：普通运行显式失败，绝不降级为无工具 / Basic。
    async with SessionLocal() as session:
        link = (
            await session.execute(
                select(AgentMcpServer).where(
                    AgentMcpServer.agent_profile_id == agent["id"],
                    AgentMcpServer.mcp_server_id == mcp_id,
                )
            )
        ).scalars().first()
        assert link is not None
        await session.delete(link)
        await session.commit()
    with pytest.raises(ConfigurationError) as excinfo:
        async with SessionLocal() as session:
            await prepare_run(
                session, conversation["id"], SendMessage(content="不该发送")
            )
    assert "Memora" in str(excinfo.value)

    # 显式解绑后上下文提示不存在；辅助运行与节点排除也不生成提示。
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        assert mcp_execution.memory_turn_from_selections(
            profile, [], scenario=mcp_execution.McpScenario.AUXILIARY
        ) is None
        assert await mcp_execution.memory_turn_for_metadata(
            session,
            profile,
            override_ids=[],
            scenario=mcp_execution.McpScenario.COLLAB_STEP,
            strict=True,
        ) is None
        assert knowledge_base.turn_notice(profile, None) is None

        calls: dict[str, Any] = {}

        async def fake_skill(*_args, **_kwargs):
            calls["skill"] = _kwargs.get("override_ids")
            return []

        async def fake_mcp(*_args, **_kwargs):
            calls["mcp"] = _kwargs.get("override_ids")
            return []

        from app.collab import execution
        from app.collab.schemas import NodeSpec

        monkeypatch.setattr(execution, "prepare_skill_home", fake_skill)
        monkeypatch.setattr(execution, "prepare_mcp_home", fake_mcp)
        node = NodeSpec(
            key="worker",
            agent_profile_id=profile.id,
            mcp_ids=[],
        )
        ctx, _warnings = await execution._build_context(
            session,
            resolved=execution.ResolvedProfile(
                profile=profile,
                definition=execution.get_agent(profile.type_id),
                options={},
                model=None,
                gateway=None,
                gateway_kind=None,
                api_key=None,
                auth_style=None,
                credentials={},
                cwd="/tmp",
                scope=execution.WorkspaceScope.WRITE,
            ),
            home_scope="run-profile-step",
            prompt="干活",
            node=node,
        )
    assert "【知识库】" not in (ctx.system_prompt or "")
    assert calls == {"skill": None, "mcp": []}


@pytest.mark.asyncio
async def test_switch_back_to_basic_mounts_basic_only_and_prompt_reverses(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    basic_ops: list[str],
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-switch-back")
    identity_a = await _create_identity(owner_id, mcp_id)
    agent = await create_harness_agent(auth_client, token, "来回切换")
    enabled = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": 0,
        },
    )
    assert enabled.status_code == 200, enabled.text

    async def fake_basic_spec(_profile, **_kwargs):
        return McpServerSpec(
            name="记忆知识库",
            slug="basic-memory",
            transport="stdio",
            command="/fake/bm",
            args=["mcp"],
        )

    monkeypatch.setattr(agent_memory, "memory_spec", fake_basic_spec)
    conversation = (
        await auth_client.post(
            "/api/conversations",
            json={"agent_profile_id": agent["id"]},
            headers=auth_headers(token),
        )
    ).json()
    async with SessionLocal() as session:
        memora_prepared = await prepare_run(
            session, conversation["id"], SendMessage(content="第一轮")
        )
    assert [spec.slug for spec in memora_prepared.ctx.mcp_servers] == ["memora"]
    assert "list_projects" in (memora_prepared.ctx.system_prompt or "")
    assert "bm_search" not in (memora_prepared.ctx.system_prompt or "")

    # 切回 Basic：确认后移除 M、启用 basic_memory；运行只挂 Basic、提示换回 bm_*。
    profile = await _profile_row(agent["id"])
    switched = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "basic_memory",
            "expected_revision": int(profile.mcp_revision or 0),
            "confirm_memory_switch": True,
        },
    )
    assert switched.status_code == 200, switched.text
    conversation2 = (
        await auth_client.post(
            "/api/conversations",
            json={"agent_profile_id": agent["id"]},
            headers=auth_headers(token),
        )
    ).json()
    async with SessionLocal() as session:
        basic_prepared = await prepare_run(
            session, conversation2["id"], SendMessage(content="第二轮")
        )
    assert [spec.slug for spec in basic_prepared.ctx.mcp_servers] == ["basic-memory"]
    assert "bm_search" in (basic_prepared.ctx.system_prompt or "")
    assert "list_projects" not in (basic_prepared.ctx.system_prompt or "")

    # 再切回 Memora：确认后恢复；一轮只挂 M、不挂 Basic。
    profile = await _profile_row(agent["id"])
    back = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": int(profile.mcp_revision or 0),
            "confirm_memory_switch": True,
        },
    )
    assert back.status_code == 200, back.text
    conversation3 = (
        await auth_client.post(
            "/api/conversations",
            json={"agent_profile_id": agent["id"]},
            headers=auth_headers(token),
        )
    ).json()
    async with SessionLocal() as session:
        memora_again = await prepare_run(
            session, conversation3["id"], SendMessage(content="第三轮")
        )
    assert [spec.slug for spec in memora_again.ctx.mcp_servers] == ["memora"]
    assert "list_projects" in (memora_again.ctx.system_prompt or "")


@pytest.mark.asyncio
async def test_shared_mode_cycle_and_invalid_identity_keeps_binding_until_unbind(
    auth_client: httpx.AsyncClient, basic_ops: list[str]
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-shared-cycle")
    identity_a = await _create_identity(owner_id, mcp_id)
    agent = await create_harness_agent(auth_client, token, "共享库循环")
    # 原共享库（Basic 默认 shared）→ Memora → 关闭 → 原共享库。
    basic_shared = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_mode": "shared",
            "memory_provider": "basic_memory",
        },
    )
    assert basic_shared.status_code == 200, basic_shared.text
    rev = basic_shared.json()["mcp_revision"]
    to_memora = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": rev,
            "confirm_memory_switch": True,
        },
    )
    assert to_memora.status_code == 200, to_memora.text
    state = await _snapshot(agent["id"])
    assert state["provider"] == "memora" and state["mode"] == "shared"
    closed = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": False,
            "memory_provider": "memora",
            "expected_revision": state["revision"],
        },
    )
    assert closed.status_code == 200, closed.text
    state = await _snapshot(agent["id"])
    assert state["provider"] == "memora" and state["enabled"] is False
    assert state["bindings"] == []
    back_shared = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "basic_memory",
            "expected_revision": state["revision"],
            "confirm_memory_switch": True,
        },
    )
    assert back_shared.status_code == 200, back_shared.text
    state = await _snapshot(agent["id"])
    assert state["provider"] == "basic_memory"
    assert state["enabled"] is True and state["mode"] == "shared"
    assert any(call == "ensure:agent-shared" for call in basic_ops)

    # 再启用 Memora，然后模拟身份失效 / 服务暂停：
    # 绑定与配置保留、显示不可用、普通运行显式失败、允许解除、不退到 Basic。
    again = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": state["revision"],
            "confirm_memory_switch": True,
        },
    )
    assert again.status_code == 200, again.text
    async with SessionLocal() as session:
        identity = await session.get(McpIdentity, identity_a)
        assert identity is not None
        identity.enabled = False
        session.add(identity)
        await session.commit()
    read = await auth_client.get(
        f"/api/agents/{agent['id']}", headers=auth_headers(token)
    )
    assert read.status_code == 200
    briefs = read.json()["mcp_servers"]
    assert any(
        brief["memory_provider"] == "memora" and brief["identity_state"] == "disabled"
        for brief in briefs
    )
    conversation = (
        await auth_client.post(
            "/api/conversations",
            json={"agent_profile_id": agent["id"]},
            headers=auth_headers(token),
        )
    ).json()
    with pytest.raises(ConfigurationError):
        async with SessionLocal() as session:
            await prepare_run(
                session, conversation["id"], SendMessage(content="应显式失败")
            )
    retained = await _snapshot(agent["id"])
    assert retained["provider"] == "memora"
    assert retained["enabled"] is True
    assert retained["bindings"] == [(mcp_id, identity_a)]
    # 仍允许解除（关闭知识库）：保留身份与 provider，不自动开启旧库。
    unbound = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": False,
            "memory_provider": "memora",
            "expected_revision": retained["revision"],
        },
    )
    assert unbound.status_code == 200, unbound.text
    after = await _snapshot(agent["id"])
    assert after["provider"] == "memora" and after["enabled"] is False
    assert after["bindings"] == []


@pytest.mark.asyncio
async def test_admin_cannot_mutate_other_users_memora_identity(
    auth_client: httpx.AsyncClient,
):
    admin = await register_user(auth_client, "t13-admin-root")
    admin_token = admin["access_token"]
    assert admin["user"]["role"] == "admin"
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-user-owned")
    identity_a = await _create_identity(owner_id, mcp_id)
    agent = await create_harness_agent(auth_client, token, "用户自有智能体")
    enabled = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": 0,
        },
    )
    assert enabled.status_code == 200, enabled.text
    before = await _snapshot(agent["id"])

    # 管理员跨用户关闭 Memora：404，数据库不动。
    closed = await auth_client.patch(
        f"/api/agents/{agent['id']}",
        json={
            "memory_enabled": False,
            "memory_provider": "memora",
            "expected_revision": before["revision"],
        },
        headers=auth_headers(admin_token),
    )
    assert closed.status_code == 404
    assert await _snapshot(agent["id"]) == before

    # 管理员跨用户提交身份绑定 / 换绑：404，数据库不动。
    rebound = await auth_client.patch(
        f"/api/agents/{agent['id']}",
        json={
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": before["revision"],
            "confirm_memory_switch": True,
        },
        headers=auth_headers(admin_token),
    )
    assert rebound.status_code == 404
    assert await _snapshot(agent["id"]) == before

    # 不涉及独立授权 / Memora 状态的普通字段仍允许管理员维护。
    renamed = await auth_client.patch(
        f"/api/agents/{agent['id']}",
        json={"name": "管理员改名"},
        headers=auth_headers(admin_token),
    )
    assert renamed.status_code == 200, renamed.text
    assert (await _profile_row(agent["id"])).name == "管理员改名"
    assert await _snapshot(agent["id"]) == before


def test_is_memory_row_requires_real_bm_process_not_slug():
    real = McpServer(
        id="bm-real",
        name="Basic Memory",
        slug="bm-real",
        transport="stdio",
        command="/usr/local/bin/bm",
        args=["mcp"],
    )
    same_name_http = McpServer(
        id="bm-http",
        name="Basic Memory",
        slug="basic-memory",
        transport="http",
        url="https://other.example.test/mcp",
    )
    assert agent_memory.is_memory_row(real) is True
    assert agent_memory.is_memory_row(same_name_http) is False


@pytest.mark.asyncio
async def test_memora_conflict_blocks_real_bm_but_allows_same_name_http(
    auth_client: httpx.AsyncClient,
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-bm-conflict")
    identity_a = await _create_identity(owner_id, mcp_id, name="A", subject="PA")
    identity_b = await _create_identity(
        owner_id, mcp_id, name="B", subject="PB", token=TOKEN_B
    )
    # 同名陌生 HTTP 服务：不能靠 slug 误判成旧 Basic Memory，允许切到 Memora。
    http_svc = await create_legacy_server(
        auth_client,
        token,
        "Basic Memory",
        slug="basic-memory",
        transport="http",
        url="https://other.example.test/mcp",
    )
    agent = await create_harness_agent(auth_client, token, "同名HTTP放行")
    assigned = await _put_bindings(
        auth_client,
        token,
        agent["id"],
        [_binding_payload(http_svc["id"], None)],
        expected_revision=0,
    )
    assert assigned.status_code == 200, assigned.text
    switched = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": assigned.json()["mcp_revision"],
        },
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["memory_provider"] == "memora"

    # 真 `bm mcp` 旧服务：保存时明确提示先移除冲突项，整笔不动。
    other = await create_harness_agent(auth_client, token, "真bm冲突")
    async with SessionLocal() as session:
        legacy = McpServer(
            id="legacy-real-bm",
            name="旧 Basic Memory",
            slug="legacy-real-bm",
            transport="stdio",
            command="/usr/local/bin/bm",
            args=["mcp"],
            owner_id=owner_id,
        )
        session.add(legacy)
        await session.flush()
        session.add(
            AgentMcpServer(
                agent_profile_id=other["id"], mcp_server_id=legacy.id, position=0
            )
        )
        await session.commit()
    before = await _snapshot(other["id"])
    blocked = await _patch_agent(
        auth_client,
        token,
        other["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_b),
            "expected_revision": before["revision"],
        },
    )
    assert blocked.status_code == 409
    assert "冲突项" in blocked.json()["detail"]
    assert await _snapshot(other["id"]) == before


@pytest.mark.asyncio
async def test_memory_turn_metadata_does_not_leak_other_users_service_name(
    auth_client: httpx.AsyncClient,
):
    token_u, owner_u, mcp_u = await _ready_memora(auth_client, "t13-leak-u")
    identity_u = await _create_identity(owner_u, mcp_u)
    agent = await create_harness_agent(auth_client, token_u, "归属检查")
    enabled = await _patch_agent(
        auth_client,
        token_u,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_u, identity_u),
            "expected_revision": 0,
        },
    )
    assert enabled.status_code == 200, enabled.text
    _token_v, _owner_v, mcp_v = await _ready_memora(auth_client, "t13-leak-v")
    async with SessionLocal() as session:
        other_server = await session.get(McpServer, mcp_v)
        assert other_server is not None
        other_server.name = "V的机密知识库"
        session.add(other_server)
        await session.commit()
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        with pytest.raises(McpError) as excinfo:
            await mcp_execution.memory_turn_for_metadata(
                session,
                profile,
                override_ids=[mcp_v],
                scenario=mcp_execution.McpScenario.COLLAB_STEP,
                strict=True,
            )
        assert excinfo.value.status_code == 404
        assert "机密" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_closed_memora_to_basic_applies_explicit_memory_mode(
    auth_client: httpx.AsyncClient,
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-mode-explicit")
    identity_a = await _create_identity(owner_id, mcp_id)
    agent = await create_harness_agent(auth_client, token, "模式显式生效")
    enabled = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": 0,
        },
    )
    assert enabled.status_code == 200, enabled.text
    state = await _snapshot(agent["id"])
    closed = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": False,
            "memory_provider": "memora",
            "expected_revision": state["revision"],
        },
    )
    assert closed.status_code == 200, closed.text
    state = await _snapshot(agent["id"])
    assert state["mode"] == "shared"
    switched = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "basic_memory",
            "memory_mode": "private",
            "expected_revision": state["revision"],
            "confirm_memory_switch": True,
        },
    )
    assert switched.status_code == 200, switched.text
    final = await _snapshot(agent["id"])
    assert final["provider"] == "basic_memory"
    assert final["enabled"] is True
    assert final["mode"] == "private"


@pytest.mark.asyncio
async def test_system_context_override_estimation_degrades_without_decrypt(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    token, owner_id, mcp_id = await _ready_memora(auth_client, "t13-sys-ctx")
    identity_a = await _create_identity(owner_id, mcp_id)
    agent = await create_harness_agent(auth_client, token, "上下文设置估算")
    enabled = await _patch_agent(
        auth_client,
        token,
        agent["id"],
        {
            "memory_enabled": True,
            "memory_provider": "memora",
            "memory_binding": _binding_payload(mcp_id, identity_a),
            "expected_revision": 0,
        },
    )
    assert enabled.status_code == 200, enabled.text
    conversation_id = (
        await auth_client.post(
            "/api/conversations",
            json={"agent_profile_id": agent["id"]},
            headers=auth_headers(token),
        )
    ).json()["id"]

    def forbidden_decrypt(*_args, **_kwargs):
        raise AssertionError("上下文配置估算点不允许解密")

    monkeypatch.setattr(mcp_service, "decrypt", forbidden_decrypt)
    ok_resp = await auth_client.put(
        "/api/system/context",
        json={"conversation_id": conversation_id, "limit_tokens": 32000},
        headers=auth_headers(token),
    )
    assert ok_resp.status_code == 200, ok_resp.text
    assert "knowledge_base_estimate" not in ok_resp.json()

    async with SessionLocal() as session:
        identity = await session.get(McpIdentity, identity_a)
        assert identity is not None
        identity.enabled = False
        session.add(identity)
        await session.commit()
    degraded = await auth_client.put(
        "/api/system/context",
        json={"conversation_id": conversation_id, "limit_tokens": 32000},
        headers=auth_headers(token),
    )
    assert degraded.status_code == 200, degraded.text
    assert degraded.json().get("knowledge_base_estimate") == "approximate"
    assert "知识库提示当前不可用" in degraded.json().get("knowledge_base_note", "")
