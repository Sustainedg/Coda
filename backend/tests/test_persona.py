"""记忆拼装（app.persona）：核心记忆 + 用户偏好 + 人格 + 凭据说明只有一份实现。

六个消费点（runtime.service ×3 / collab.execution / 两个估算接口）都走
``compose_system_prompt``，这里的断言守住三件事：

1. 拼装顺序与空语义：记忆块最前、凭据块最尾；空字段整块省略、全空返回 None——
   保证无记忆智能体的产物与旧 ``with_notice`` 逐字节一致（回归基线）；
2. API 读写回路：Read 必须回传两字段（漏了 + 前端整包 PATCH = 静默清空记忆），
   Update 的 ``None``=不改、``""``=清空，克隆副本带记忆；
3. 老库兼容：后加的两列补上后旧行为空串（= 没有记忆，行为与升级前一致）。
"""
from __future__ import annotations

import logging

import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app import db
from app.db import SessionLocal
from app.models import AgentProfile
from app.persona import MAX_MEMORY_CHARS, compose_system_prompt
from app.runtime.service import prepare_run
from app.schemas import SendMessage
from helpers import cli_options, make_profile


def _profile(**overrides) -> AgentProfile:
    """纯内存构造（不落库）：拼装是纯函数，直接吃字段。"""
    base = {"name": "测试智能体", "type_id": "custom-cli", "system_prompt": "你是测试员。"}
    base.update(overrides)
    return AgentProfile(**base)


def test_all_empty_returns_none_without_credentials():
    """全空（无人格、无记忆、无凭据）返回 None——与旧 with_notice 的空语义一致。"""
    empty = _profile(system_prompt="")
    assert compose_system_prompt(empty, None) is None
    assert compose_system_prompt(empty, {}) is None


def test_profile_none_returns_none():
    """估算点的对话可能已换绑智能体：profile=None 直接返回 None（现状同款容忍）。"""
    assert compose_system_prompt(None, {"NAME": "x"}) is None


def test_memory_blocks_come_before_persona_and_credentials_last():
    """顺序断言：核心记忆 → 用户偏好 → 人格 → 凭据说明（凭据块永远在最尾）。"""
    prompt = compose_system_prompt(
        _profile(core_memory="记事 A", user_preferences="偏好 B"),
        {"MY_KEY": "secret-value"},
    )
    assert prompt is not None
    assert prompt.index("记事 A") < prompt.index("偏好 B") < prompt.index("你是测试员。")
    assert prompt.index("你是测试员。") < prompt.index("MY_KEY")
    # 块标题风格与压缩摘要的 SUMMARY_HEADER 一致：模型好分辨
    assert prompt.startswith("【核心记忆】\n记事 A")
    assert "【用户偏好】\n偏好 B" in prompt


def test_empty_fields_skip_their_blocks():
    """空字段整块省略：只写核心记忆时只出该块（不含另一块的标题）。"""
    prompt = compose_system_prompt(_profile(core_memory="只有记忆"), None)
    assert prompt == "【核心记忆】\n只有记忆\n\n你是测试员。"
    assert "【用户偏好】" not in prompt


def test_memory_matches_legacy_with_notice_output():
    """回归基线：无记忆智能体（空字段）的产物与旧 with_notice 逐字节一致。"""
    from app.credentials import with_notice

    profile = _profile()
    for credentials in (None, {}, {"MY_KEY": "v"}):
        assert compose_system_prompt(profile, credentials) == with_notice(
            profile.system_prompt or None, credentials
        )


def test_compose_is_silent_when_over_limit():
    """超软上限：compose 不抛错也**不打日志**（估算点被定时轮询，打日志会刷屏）。"""
    long_memory = "字" * (MAX_MEMORY_CHARS + 1)
    assert "字" * (MAX_MEMORY_CHARS + 1) in compose_system_prompt(
        _profile(core_memory=long_memory), None
    )


async def test_api_roundtrip_returns_and_updates_memory(client: httpx.AsyncClient):
    """读写回路：创建带记忆 → Read 回传 → PATCH 不带字段不清空 → "" 清空。"""
    created = await make_profile(
        client, core_memory="用户在北方的机房", user_preferences="喜欢简短回复"
    )
    assert created["core_memory"] == "用户在北方的机房"
    assert created["user_preferences"] == "喜欢简短回复"

    # 模拟老客户端 / 其它调用方：PATCH 不带记忆字段（exclude_unset），记忆必须原样保留
    renamed = await client.patch(f"/api/agents/{created['id']}", json={"name": "改名不丢记忆"})
    assert renamed.json()["name"] == "改名不丢记忆"
    assert renamed.json()["core_memory"] == "用户在北方的机房"
    assert renamed.json()["user_preferences"] == "喜欢简短回复"

    # "" = 显式清空；null = 不改（语义见方案 §2.1）
    cleared = await client.patch(f"/api/agents/{created['id']}", json={"core_memory": ""})
    assert cleared.json()["core_memory"] == ""
    assert cleared.json()["user_preferences"] == "喜欢简短回复"
    nulled = await client.patch(f"/api/agents/{created['id']}", json={"user_preferences": None})
    assert nulled.json()["user_preferences"] == "喜欢简短回复"


async def test_duplicate_carries_memory(client: httpx.AsyncClient):
    """克隆智能体：记忆跟人走，副本带着本体的两块记忆。"""
    created = await make_profile(client, core_memory="要记住的事", user_preferences="要记住的偏好")
    clone = await client.post(f"/api/agents/{created['id']}/duplicate")
    assert clone.status_code == 201
    assert clone.json()["core_memory"] == "要记住的事"
    assert clone.json()["user_preferences"] == "要记住的偏好"


async def test_prepare_run_injects_memory_into_the_context(client: httpx.AsyncClient):
    """端到端（① 拼装点）：带记忆的智能体，一轮真实运行里内核收到的 system prompt
    最前方就是记忆块——网页对话走这里，IM 与 @ 召唤也经同一条 prepare_run。"""
    agent = await make_profile(
        client,
        options=cli_options("sess-42"),
        core_memory="机房在北方",
        user_preferences="回复要短",
        system_prompt="你是测试员。",
    )
    conversation = (
        await client.post("/api/conversations", json={"agent_profile_id": agent["id"]})
    ).json()

    async with SessionLocal() as session:
        prepared = await prepare_run(session, conversation["id"], SendMessage(content="你好"))

    prompt = prepared.ctx.system_prompt or ""
    assert prompt.startswith("【核心记忆】\n机房在北方")
    assert "【用户偏好】\n回复要短" in prompt
    assert "你是测试员。" in prompt
    # 顺序：记忆在人格之前（方案 §2.2 的注入格式）
    assert prompt.index("机房在北方") < prompt.index("你是测试员。")


async def test_oversize_memory_saves_with_warning(client: httpx.AsyncClient, caplog):
    """超软上限只警告不拦截：保存成功、日志出现一次提醒。"""
    long_memory = "超" * (MAX_MEMORY_CHARS + 10)
    with caplog.at_level(logging.WARNING, logger="app.api.agents"):
        created = await make_profile(client, core_memory=long_memory)
    assert created["core_memory"] == long_memory
    assert any("核心记忆" in record.message for record in caplog.records)


async def test_old_db_gets_memory_columns(monkeypatch, tmp_path):
    """老库（无新列）补列后旧行为空串：行为与升级前一致（铁律 9）。"""
    from app.models import ADDITIVE_COLUMNS

    old_schema = """
    CREATE TABLE agent_profiles (
        id VARCHAR NOT NULL PRIMARY KEY,
        name VARCHAR(120) NOT NULL,
        system_prompt TEXT NOT NULL DEFAULT ''
    )
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    async with engine.begin() as conn:
        await conn.exec_driver_sql(old_schema)
        await conn.exec_driver_sql(
            "INSERT INTO agent_profiles (id, name, system_prompt) VALUES ('老智能体', '历史智能体', '老人格')"
        )
        await conn.run_sync(db._add_missing_columns, ADDITIVE_COLUMNS)
        query = (
            "SELECT system_prompt, core_memory, user_preferences "
            "FROM agent_profiles WHERE id = '老智能体'"
        )
        row = (await conn.exec_driver_sql(query)).one()
    await engine.dispose()

    assert row == ("老人格", "", "")
    assert "agent_profiles" in ADDITIVE_COLUMNS
    assert "core_memory" in ADDITIVE_COLUMNS["agent_profiles"]
    assert "user_preferences" in ADDITIVE_COLUMNS["agent_profiles"]
