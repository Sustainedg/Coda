"""技能调用统计的轻量索引：提取、实时写入、后台回填与用量查询。

技能调用存在 ``Message.parts`` 的完整工具轨迹里，但 ``parts`` 体积很大，且 SQLite
行内溢出的物理结构使得「读一条消息的其它列」也可能被迫遍历整条溢出页链。为了把
「用量」页与 ``messages`` 表彻底隔离，这里维护一张极轻量的 ``skill_usage_records``：
每条助手消息调用的每个技能记一行（同条消息多次调用同一技能合并进 ``calls``）。

写入有两条路径，靠 ``platform_settings.skill_usage_backfilled_at`` 标记平滑过渡：

* **实时写入**：``runtime/service.py`` 在落库助手消息的同一事务里调用
  :func:`record_message_skill_calls`（只 ``flush`` / 不 ``commit``，随外层事务一起
  提交或回滚）；
* **历史回填**：启动后的后台预热调用 :func:`backfill_skill_usage`，用 keyset 游标
  分批扫描历史消息，``INSERT OR IGNORE`` 幂等写入并落完成标记。

用量查询 :func:`query_skill_calls` 在回填完成后只聚合这张轻量表；回填前（或单测
不跑 lifespan 的场景）走精准下推的回退路径，并与已实时入表的记录按 ``message_id``
去重合并。两条路径结果一致。
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import Text, and_, cast, false, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..agents import all_agents, get_agent
from ..db import SessionLocal
from ..models import (
    AgentProfile,
    Conversation,
    Message,
    PlatformSetting,
    SkillUsageRecord,
    new_id,
    utcnow,
)

#: 平台设置键：历史技能调用回填完成标记。
SKILL_USAGE_BACKFILLED_KEY = "skill_usage_backfilled_at"


def skill_capable_specs() -> dict[str, tuple[str, ...]]:
    """返回「支持技能调用识别」的内核及其技能工具名：``{type_id: (工具名, ...)}``。"""
    specs: dict[str, tuple[str, ...]] = {}
    for definition in all_agents():
        names = tuple(
            name
            for name in definition.skill_invocation_tool_names
            if isinstance(name, str) and name.strip()
        )
        if names:
            specs[definition.id] = names
    return specs


def extract_skill_calls(parts: Any, type_id: str) -> dict[str, int]:
    """从一条消息的 ``parts`` 里数出技能调用：``{技能 slug: 调用次数}``。

    识别方式由适配器的 :meth:`AgentDefinition.skill_invocation` 声明；未知内核返回空。
    """
    try:
        definition = get_agent(type_id)
    except KeyError:
        return {}
    counts: dict[str, int] = {}
    for part in parts or ():
        if not isinstance(part, dict) or part.get("kind") != "tool_call":
            continue
        slug = definition.skill_invocation(
            part.get("name") or "", part.get("input") or {}
        )
        if slug:
            key = str(slug)
            counts[key] = counts.get(key, 0) + 1
    return counts


def _parts_prefilter_expr(tool_names: Iterable[str]) -> Any:
    """SQLite 级预筛选：JSON 文本里同时出现 ``tool_call`` 与至少一个技能工具名。"""
    names = sorted({name for name in tool_names if name})
    if not names:
        return false()
    parts_text = cast(Message.parts, Text)
    return and_(
        func.instr(parts_text, '"tool_call"') > 0,
        or_(*(func.instr(parts_text, f'"{name}"') > 0 for name in names)),
    )


def _rows_to_values(
    *,
    message_id: str,
    conversation_id: str,
    owner_id: str | None,
    agent_profile_id: str | None,
    type_id: str,
    calls: dict[str, int],
    created_at: datetime,
) -> list[dict[str, Any]]:
    return [
        {
            "id": new_id(),
            "message_id": message_id,
            "conversation_id": conversation_id,
            "owner_id": owner_id,
            "agent_profile_id": agent_profile_id,
            "type_id": type_id,
            "skill_slug": slug,
            "calls": count,
            "created_at": created_at,
        }
        for slug, count in calls.items()
    ]


async def _insert_rows_ignore(
    session: AsyncSession, values: list[dict[str, Any]]
) -> int:
    """幂等写入技能调用行：SQLite 用 ``INSERT OR IGNORE``（唯一键冲突直接跳过）。

    多行 VALUES 会按列数放大绑定参数（SQLite 默认上限 999），因此按 50 行一批插入。
    """
    if not values:
        return 0
    if session.get_bind().dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        written = 0
        for start in range(0, len(values), 50):
            batch = values[start : start + 50]
            stmt = (
                sqlite_insert(SkillUsageRecord)
                .values(batch)
                .on_conflict_do_nothing(
                    index_elements=["message_id", "type_id", "skill_slug"]
                )
            )
            result = await session.execute(stmt)
            rowcount = result.rowcount
            written += (
                rowcount if isinstance(rowcount, int) and rowcount >= 0 else len(batch)
            )
        return written
    # 非 SQLite 仅作通用兜底（本项目只跑 SQLite）。
    for row in values:  # pragma: no cover - 本项目只跑 SQLite
        session.add(SkillUsageRecord(**row))
    return len(values)


async def record_message_skill_calls(
    session: AsyncSession,
    *,
    message_id: str,
    conversation_id: str,
    owner_id: str | None,
    agent_profile_id: str | None,
    type_id: str,
    parts: Any,
    created_at: datetime,
) -> int:
    """把一条助手消息里的技能调用写入轻量表（**不提交**，由外层事务统一提交）。

    调用方需保证父消息已 ``flush`` 进当前事务（满足 ``message_id`` 外键）。没有技能
    调用时零写库、直接返回 0。
    """
    calls = extract_skill_calls(parts, type_id)
    if not calls:
        return 0
    values = _rows_to_values(
        message_id=message_id,
        conversation_id=conversation_id,
        owner_id=owner_id,
        agent_profile_id=agent_profile_id,
        type_id=type_id,
        calls=calls,
        created_at=created_at,
    )
    return await _insert_rows_ignore(session, values)


async def is_backfilled(session: AsyncSession) -> bool:
    """历史技能调用是否已经回填完成（有非空完成标记）。"""
    row = (
        await session.execute(
            select(PlatformSetting).where(
                PlatformSetting.key == SKILL_USAGE_BACKFILLED_KEY
            )
        )
    ).scalar_one_or_none()
    return bool(row is not None and (row.value or "").strip())


async def backfill_skill_usage(batch_size: int = 200) -> dict[str, int]:
    """把历史助手消息里的技能调用一次性、幂等地回填进轻量表。

    每批使用独立 ``SessionLocal()`` 短事务提交，避免长事务占住 SQLite 写锁；批与批之间
    ``asyncio.sleep(0)`` 让出事件循环。完成标记写入后再次调用直接跳过。
    """
    stats = {"skipped": 0, "scanned": 0, "inserted": 0}
    async with SessionLocal() as probe:
        if await is_backfilled(probe):
            return {"skipped": 1, "scanned": 0, "inserted": 0}

    anchor = utcnow()
    specs = skill_capable_specs()
    if not specs:
        async with SessionLocal() as session:
            await _mark_backfilled(session, anchor.isoformat())
            await session.commit()
        return stats

    all_tool_names = {name for names in specs.values() for name in names}
    prefilter = _parts_prefilter_expr(all_tool_names)
    last_ts: datetime | None = None
    last_id: str | None = None

    while True:
        async with SessionLocal() as session:
            stmt = (
                select(
                    Message.id,
                    Message.conversation_id,
                    Message.agent_profile_id.label("message_agent_profile_id"),
                    Message.created_at,
                    Message.parts,
                    Conversation.owner_id,
                    Conversation.agent_profile_id.label("conversation_agent_profile_id"),
                    AgentProfile.type_id,
                )
                .join(Conversation, Conversation.id == Message.conversation_id)
                .join(
                    AgentProfile,
                    AgentProfile.id
                    == func.coalesce(
                        Message.agent_profile_id, Conversation.agent_profile_id
                    ),
                )
                .where(
                    Message.role == "assistant",
                    AgentProfile.type_id.in_(list(specs.keys())),
                    prefilter,
                )
            )
            if last_ts is not None and last_id is not None:
                stmt = stmt.where(
                    or_(
                        Message.created_at > last_ts,
                        and_(
                            Message.created_at == last_ts,
                            Message.id > last_id,
                        ),
                    )
                )
            stmt = stmt.order_by(Message.created_at.asc(), Message.id.asc()).limit(
                batch_size
            )
            rows = (await session.execute(stmt)).all()
            if not rows:
                break

            values: list[dict[str, Any]] = []
            for row in rows:
                last_ts = row.created_at
                last_id = row.id
                stats["scanned"] += 1
                calls = extract_skill_calls(row.parts, row.type_id)
                if not calls:
                    continue
                values.extend(
                    _rows_to_values(
                        message_id=row.id,
                        conversation_id=row.conversation_id,
                        owner_id=row.owner_id,
                        agent_profile_id=(
                            row.message_agent_profile_id
                            or row.conversation_agent_profile_id
                        ),
                        type_id=row.type_id,
                        calls=calls,
                        created_at=row.created_at,
                    )
                )
            stats["inserted"] += await _insert_rows_ignore(session, values)
            await session.commit()
            if len(rows) < batch_size:
                break
        await asyncio.sleep(0)

    async with SessionLocal() as session:
        await _mark_backfilled(session, anchor.isoformat())
        await session.commit()
    return stats


async def _mark_backfilled(session: AsyncSession, value: str) -> None:
    """写入回填完成标记（幂等）。不提交，由调用方统一提交。"""
    if session.get_bind().dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        stmt = (
            sqlite_insert(PlatformSetting)
            .values(
                key=SKILL_USAGE_BACKFILLED_KEY,
                value=value,
                updated_at=utcnow(),
            )
            .on_conflict_do_nothing(index_elements=["key"])
        )
        await session.execute(stmt)
        return
    exists = (
        await session.execute(
            select(PlatformSetting).where(
                PlatformSetting.key == SKILL_USAGE_BACKFILLED_KEY
            )
        )
    ).scalar_one_or_none()  # pragma: no cover - 本项目只跑 SQLite
    if exists is None:  # pragma: no cover
        session.add(
            PlatformSetting(
                key=SKILL_USAGE_BACKFILLED_KEY, value=value, updated_at=utcnow()
            )
        )


def _sorted_counts(counts: dict[str, int]) -> dict[str, int]:
    """返回按键排序的新字典，保证回填前后两条路径的并列项顺序一致。"""
    return {key: counts[key] for key in sorted(counts)}


async def query_skill_calls(
    session: AsyncSession,
    *,
    lower: datetime | None,
    upper: datetime | None,
    owner_id: str | None,
    agent_profile_id: str | None,
) -> dict[str, int]:
    """按时间窗 / 归属 / 智能体汇总技能调用：``{"<type_id>:<slug>": 调用次数}``。

    ``owner_id=None`` 表示管理员口径（不限归属）；非管理员传自己的 ``user.id``。
    回填完成后只查轻量 ``skill_usage_records``（0 次访问 ``messages``）；回填前走
    精准下推的回退路径，并与已实时入表的记录按 ``message_id`` 去重合并。
    """
    if await is_backfilled(session):
        stmt = select(
            SkillUsageRecord.type_id,
            SkillUsageRecord.skill_slug,
            func.sum(SkillUsageRecord.calls),
        ).group_by(SkillUsageRecord.type_id, SkillUsageRecord.skill_slug)
        if lower is not None:
            stmt = stmt.where(SkillUsageRecord.created_at >= lower)
        if upper is not None:
            stmt = stmt.where(SkillUsageRecord.created_at < upper)
        if owner_id is not None:
            stmt = stmt.where(SkillUsageRecord.owner_id == owner_id)
        if agent_profile_id is not None:
            stmt = stmt.where(SkillUsageRecord.agent_profile_id == agent_profile_id)
        rows = (await session.execute(stmt)).all()
        return _sorted_counts(
            {
                f"{type_id}:{slug}": int(total or 0)
                for type_id, slug, total in rows
            }
        )

    # 路径 B：回填前 / 单元测试（不跑 lifespan）—— 精准下推后回退扫描。
    counts: dict[str, int] = {}
    recorded_stmt = select(
        SkillUsageRecord.message_id,
        SkillUsageRecord.type_id,
        SkillUsageRecord.skill_slug,
        SkillUsageRecord.calls,
    )
    if lower is not None:
        recorded_stmt = recorded_stmt.where(SkillUsageRecord.created_at >= lower)
    if upper is not None:
        recorded_stmt = recorded_stmt.where(SkillUsageRecord.created_at < upper)
    if owner_id is not None:
        recorded_stmt = recorded_stmt.where(SkillUsageRecord.owner_id == owner_id)
    if agent_profile_id is not None:
        recorded_stmt = recorded_stmt.where(
            SkillUsageRecord.agent_profile_id == agent_profile_id
        )
    recorded_msg_ids: set[str] = set()
    for message_id, type_id, slug, calls in (
        await session.execute(recorded_stmt)
    ).all():
        recorded_msg_ids.add(message_id)
        key = f"{type_id}:{slug}"
        counts[key] = counts.get(key, 0) + int(calls or 0)

    specs = skill_capable_specs()
    if not specs:
        return _sorted_counts(counts)
    if agent_profile_id is not None:
        target_type = (
            await session.execute(
                select(AgentProfile.type_id).where(
                    AgentProfile.id == agent_profile_id
                )
            )
        ).scalar_one_or_none()
        if target_type is None or target_type not in specs:
            return _sorted_counts(counts)

    all_tool_names = {name for names in specs.values() for name in names}
    effective_profile = func.coalesce(
        Message.agent_profile_id, Conversation.agent_profile_id
    )
    stmt = (
        select(Message.id, Message.parts, AgentProfile.type_id)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .join(AgentProfile, AgentProfile.id == effective_profile)
        .where(
            Message.role == "assistant",
            AgentProfile.type_id.in_(list(specs.keys())),
            _parts_prefilter_expr(all_tool_names),
        )
    )
    if lower is not None:
        stmt = stmt.where(Message.created_at >= lower)
    if upper is not None:
        stmt = stmt.where(Message.created_at < upper)
    if owner_id is not None:
        stmt = stmt.where(Conversation.owner_id == owner_id)
    if agent_profile_id is not None:
        stmt = stmt.where(effective_profile == agent_profile_id)
    for message_id, parts, type_id in (await session.execute(stmt)).all():
        if message_id in recorded_msg_ids:
            continue
        for slug, count in extract_skill_calls(parts, type_id).items():
            key = f"{type_id}:{slug}"
            counts[key] = counts.get(key, 0) + count
    return _sorted_counts(counts)


__all__ = [
    "SKILL_USAGE_BACKFILLED_KEY",
    "skill_capable_specs",
    "extract_skill_calls",
    "record_message_skill_calls",
    "is_backfilled",
    "backfill_skill_usage",
    "query_skill_calls",
]
