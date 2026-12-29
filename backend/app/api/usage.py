"""用量：把统一账本的 token 消耗与技能调用汇总给「用量」页。

token 用量的权威来源是运行时写入的 ``usage_records``（一手账本）。历史 ``messages.usage``
由启动期一次性回填成 ``source=legacy`` 账本行（见 ``runtime.usage_ledger.backfill_legacy_messages``），
所以本模块**只读一张表**即可覆盖全历史，不再按消息 / 账本双源分段拼接。归一化在
``runtime.usage_ledger`` / ``agents.metering`` 里完成，与前端 ``lib/usage.ts`` 同一口径。

技能调用由 ``runtime.skill_usage`` 维护的轻量索引表 ``skill_usage_records`` 提供
（实时写入 + 启动后台回填），查询不再扫描体积巨大的 ``messages.parts``；某次工具调用
是不是「技能调用」仍由**适配器**判定（见 ``AgentDefinition.skill_invocation``）。
"""
from __future__ import annotations

import csv
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from io import StringIO
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..agents import get_agent
from ..auth_deps import require_owned
from ..db import get_session
from ..models import (
    AgentProfile,
    Conversation,
    Skill,
    UsagePricing,
    UsageRecord,
    User,
)
from ..runtime import skill_usage
from ..runtime import skills as skill_service
from ..runtime import usage_ledger
from .auth import current_user, owner_id_for

router = APIRouter(prefix="/usage", tags=["usage"])

#: 「按对话」「按技能」两张榜单各自最多展示这么多条（再多就该去列表页翻了）。
TOP_CONVERSATIONS = 20
TOP_SKILLS = 20

def _type_name(type_id: str | None) -> str | None:
    if not type_id:
        return None
    try:
        return get_agent(type_id).name
    except KeyError:
        return None


def _instant(value: Any) -> datetime | None:
    """把库里取出的时间统一成带 UTC 时区的 datetime（SQLite 存的是裸 UTC）。"""
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def _check_agent(session: AsyncSession, agent_id: str, user: User) -> AgentProfile:
    """校验按智能体过滤的目标存在且属于当前用户。

    不存在 / 已软删除 → 422（这是查询参数里的取值问题，不是路由资源）
    不属于当前用户 → 404（`require_owned` 与其他资产接口口径一致）
    """
    profile = await session.get(AgentProfile, agent_id)
    if profile is None or profile.deleted_at is not None:
        raise HTTPException(status_code=422, detail="指定的智能体不存在")
    require_owned(profile, user)
    return profile


def _parse_instant(value: str | None, label: str) -> datetime | None:
    """解析前端传来的 ISO 8601 时间点（范围过滤用）；非法输入直接 400。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{label} 不是合法的时间：{value}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _chunked(values: list[str], size: int = 500) -> Iterator[list[str]]:
    """按固定大小切分 ID 列表：SQLite 默认绑定参数上限是 999，分批避免超限。"""
    for start in range(0, len(values), size):
        yield values[start : start + size]


async def _skills_summary(
    session: AsyncSession, calls: dict[str, int], user: User
) -> dict[str, Any]:
    """技能用量：所选范围内的调用总次数，以及被调用最多的技能。

    工具调用只带得出 ``<内核>:<目录名>``，而统一技能中心里的平台库技能
    ``type_id == ""``：解析时先找当前用户自己的平台库技能，其次按来源内核精准匹配，
    最后按同名 slug 兜底，来源标签统一复用 ``origin_info``。
    """
    if not calls:
        return {"calls": 0, "skills_used": 0, "top": []}
    slugs: set[str] = set()
    for skill_id in calls:
        _, _, slug = skill_id.partition(":")
        if slug:
            slugs.add(slug)
    statement = select(Skill)
    if user.role != "admin":
        owner = owner_id_for(user)
        if owner is None:
            statement = statement.where(Skill.owner_id.is_(None))
        else:
            statement = statement.where(
                or_(Skill.owner_id.is_(None), Skill.owner_id == owner)
            )
    rows: list[Skill] = []
    for chunk in _chunked(sorted(slugs)):
        rows.extend(
            (await session.execute(statement.where(Skill.slug.in_(chunk)))).scalars().all()
        )
    own_id = owner_id_for(user)

    def _rank(row: Skill) -> int:
        if row.owner_id is not None and row.owner_id == own_id:
            return 0
        if row.owner_id is not None:
            return 1
        return 2

    by_key: dict[tuple[str, str], Skill] = {}
    by_slug: dict[str, list[Skill]] = {}
    for row in rows:
        key = (row.type_id, row.slug)
        current = by_key.get(key)
        if current is None or _rank(row) < _rank(current):
            by_key[key] = row
        by_slug.setdefault(row.slug, []).append(row)

    items: list[dict[str, Any]] = []
    for skill_id, count in calls.items():
        type_id, _, slug = skill_id.partition(":")
        row: Skill | None = None
        platform = by_key.get(("", slug))
        if (
            platform is not None
            and skill_service.is_library_row(platform)
            and platform.owner_id == own_id
        ):
            row = platform
        if row is None:
            row = by_key.get((type_id, slug))
        if row is None:
            candidates = by_slug.get(slug) or []
            if candidates:
                row = min(
                    candidates,
                    key=lambda item: (
                        _rank(item),
                        0 if item.type_id == type_id else 1,
                    ),
                )
        source_label = skill_service.origin_info(row)[2] if row is not None else ""
        items.append(
            {
                "id": row.id if row else skill_id,
                "name": row.name if row else slug,
                "type_id": type_id,
                "type_name": _type_name(type_id),
                "source_label": source_label,
                "calls": count,
            }
        )
    items.sort(key=lambda item: item["calls"], reverse=True)
    return {"calls": sum(calls.values()), "skills_used": len(calls), "top": items[:TOP_SKILLS]}


@router.get("/overview")
async def usage_overview(
    start: str | None = None,
    end: str | None = None,
    tz_offset: int = 0,
    agent_id: str | None = None,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """汇总 token 消耗与技能调用（「用量」页与智能体设定页「统计」标签的数据源）。

    ``start`` / ``end`` 是 ISO 8601 时间点（``end`` 为开区间），只统计这个窗口内的账本行；
    都不传则统计全部历史。``tz_offset`` 是「按天」分桶用的本地时区偏移（分钟，东为正）——
    过滤用绝对时刻，分桶按用户所在时区，两者才不会在跨零点的日子里打架。
    ``agent_id`` 传了就只统计这一个智能体（智能体设定页的「统计」标签用）；
    不存在的返回 422，不属于当前用户的返回 404（见 `_check_agent`）。
    非管理员只统计自己的对话；管理员统计平台总量，但「按对话」榜单仍只列自己的
    （对话标题取自用户正文，属于隐私，不能因为管理员角色就露出去）。
    """
    lower = _parse_instant(start, "开始时间")
    upper = _parse_instant(end, "结束时间")
    group_tz = timezone(timedelta(minutes=tz_offset))

    target: AgentProfile | None = None
    if agent_id is not None:
        target = await _check_agent(session, agent_id, user)
    scope_owner = None if user.role == "admin" else user.id

    totals = usage_ledger.new_bucket()
    per_agent: dict[str, dict[str, Any]] = {}
    per_conversation: dict[str, dict[str, Any]] = {}
    per_day: dict[str, dict[str, Any]] = {}
    per_source: dict[str, dict[str, Any]] = {}
    #: 每个对话的归属：账本行可能对应**已删除的对话**（消息已级联删除，账本仍在）。
    conv_owner: dict[str, str | None] = {}
    #: 成本总额（只有真正记到价的账本行才累加）与覆盖率（reported / estimated / unknown）。
    cost_total = 0.0
    cost_has_value = False
    cost_coverage: dict[str, int] = {"reported": 0, "estimated": 0, "unknown": 0}

    # —— 账本段：单一真相源，只投影标量列（绝不加载 raw_usage / cost_pricing / ORM 实例） ——
    ledger_stmt = select(
        UsageRecord.source,
        UsageRecord.agent_profile_id,
        UsageRecord.conversation_id,
        UsageRecord.owner_id,
        UsageRecord.created_at,
        UsageRecord.input_tokens,
        UsageRecord.output_tokens,
        UsageRecord.cache_read_tokens,
        UsageRecord.cache_creation_tokens,
        UsageRecord.cost_usd,
        UsageRecord.cost_source,
        UsageRecord.run_id,
    ).where(
        or_(
            UsageRecord.origin.is_(None),
            UsageRecord.origin != usage_ledger.ORIGIN_EXTERNAL,
        )
    )
    if lower is not None:
        ledger_stmt = ledger_stmt.where(UsageRecord.created_at >= lower)
    if upper is not None:
        ledger_stmt = ledger_stmt.where(UsageRecord.created_at < upper)
    if target is not None:
        ledger_stmt = ledger_stmt.where(UsageRecord.agent_profile_id == target.id)
    if scope_owner is not None:
        # 非管理员只看自己的；管理员看平台总量。
        ledger_stmt = ledger_stmt.where(UsageRecord.owner_id == scope_owner)
    for (
        source,
        agent_profile_id,
        conversation_id,
        owner_id,
        created_at,
        input_tokens,
        output_tokens,
        cache_read_tokens,
        cache_creation_tokens,
        cost_usd,
        cost_source,
        run_id,
    ) in (await session.execute(ledger_stmt)).all():
        # 空计费行（仅窗口快照 / 上游失败）不计入统计，也不虚增成本覆盖率。
        if all(
            value is None
            for value in (
                input_tokens,
                output_tokens,
                cache_read_tokens,
                cache_creation_tokens,
            )
        ):
            continue
        # 成本覆盖率：按账本行的 cost_source 计数；有金额才累加总额。
        source_cost = cost_source or usage_ledger.COST_UNKNOWN
        cost_coverage[source_cost] = cost_coverage.get(source_cost, 0) + 1
        if cost_usd is not None:
            cost_total += cost_usd
            cost_has_value = True
        usage_ledger.accumulate_counts(
            totals,
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_creation_tokens,
            run_id=run_id,
        )
        usage_ledger.accumulate_counts(
            per_source.setdefault(source, usage_ledger.new_bucket()),
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_creation_tokens,
            run_id=run_id,
        )
        usage_ledger.accumulate_counts(
            per_agent.setdefault(agent_profile_id or "", usage_ledger.new_bucket()),
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_creation_tokens,
            run_id=run_id,
        )
        if conversation_id:
            usage_ledger.accumulate_counts(
                per_conversation.setdefault(
                    conversation_id, usage_ledger.new_bucket()
                ),
                input_tokens,
                output_tokens,
                cache_read_tokens,
                cache_creation_tokens,
                run_id=run_id,
            )
            conv_owner.setdefault(conversation_id, owner_id)
        instant = _instant(created_at)
        if instant is not None:
            usage_ledger.accumulate_counts(
                per_day.setdefault(
                    instant.astimezone(group_tz).date().isoformat(),
                    usage_ledger.new_bucket(),
                ),
                input_tokens,
                output_tokens,
                cache_read_tokens,
                cache_creation_tokens,
                run_id=run_id,
            )

    # —— 技能调用：走轻量索引表（回填完成时 0 次访问 messages） ——
    skill_calls = await skill_usage.query_skill_calls(
        session,
        lower=lower,
        upper=upper,
        owner_id=scope_owner,
        agent_profile_id=target.id if target is not None else None,
    )

    # —— 辅助元数据按需列投影：只查结果里真正出现的 ID，且分批避免 SQLite 绑定参数超限 ——
    own_owner_id = owner_id_for(user)
    conversation_ids = list(per_conversation.keys())
    if user.role == "admin":
        # 管理员看平台总量，但「按对话」只展示自己名下（含归属缺失的已删对话）——
        # 其余对话最终一定会被过滤掉，没必要把它们的标题读进内存。
        conversation_ids = [
            conversation_id
            for conversation_id in conversation_ids
            if conv_owner.get(conversation_id) in (None, own_owner_id)
        ]
    conversation_rows: list[Any] = []
    for chunk in _chunked(conversation_ids):
        conversation_stmt = select(
            Conversation.id,
            Conversation.agent_profile_id,
            Conversation.owner_id,
            Conversation.title,
            Conversation.updated_at,
        ).where(Conversation.id.in_(chunk))
        conversation_rows.extend((await session.execute(conversation_stmt)).all())
    conversations = {row.id: row for row in conversation_rows}

    profile_ids = {profile_id for profile_id in per_agent if profile_id}
    profile_ids.update(
        row.agent_profile_id for row in conversations.values() if row.agent_profile_id
    )
    profile_rows: list[Any] = []
    for chunk in _chunked(sorted(profile_ids)):
        profile_stmt = select(
            AgentProfile.id,
            AgentProfile.name,
            AgentProfile.avatar,
            AgentProfile.avatar_preset,
            AgentProfile.type_id,
        ).where(AgentProfile.id.in_(chunk))
        profile_rows.extend((await session.execute(profile_stmt)).all())
    profiles = {row.id: row for row in profile_rows}

    by_agent: list[dict[str, Any]] = []
    for profile_id, bucket in per_agent.items():
        profile = profiles.get(profile_id)
        by_agent.append(
            {
                "id": profile_id,
                "name": profile.name if profile else "（已移除的智能体）",
                "avatar": profile.avatar if profile else "👤",
                "avatar_preset": profile.avatar_preset if profile else None,
                "type_id": profile.type_id if profile else None,
                "type_name": _type_name(profile.type_id) if profile else None,
                "tokens": usage_ledger.finalize_bucket(bucket),
            }
        )
    by_agent.sort(key=lambda item: item["tokens"]["total"], reverse=True)

    by_conversation: list[dict[str, Any]] = []
    for conversation_id, bucket in per_conversation.items():
        conversation = conversations.get(conversation_id)
        # 对话标题可能来自用户正文：管理员也只在自己的对话里看到名字，
        # 平台总量 / 按智能体 / 按天仍按管理员口径汇总（不含具体对话内容）。
        if conversation is not None:
            if conversation.owner_id != own_owner_id:
                continue
        elif user.role == "admin" and conv_owner.get(conversation_id) not in (None, own_owner_id):
            # 已删除的对话：标题不可见，但账本行仍带 owner_id，按归属过滤防止越权展示。
            continue
        profile = profiles.get(conversation.agent_profile_id) if conversation else None
        by_conversation.append(
            {
                "id": conversation_id,
                "title": conversation.title if conversation else "（已删除的对话）",
                "agent_name": profile.name if profile else None,
                "agent_avatar": profile.avatar if profile else None,
                "agent_avatar_preset": profile.avatar_preset if profile else None,
                "updated_at": conversation.updated_at if conversation else None,
                "tokens": usage_ledger.finalize_bucket(bucket),
            }
        )
    by_conversation.sort(key=lambda item: item["tokens"]["total"], reverse=True)

    daily = [
        {
            "date": day,
            "input": bucket["input"],
            "output": bucket["output"],
            "total": bucket["total"],
        }
        for day, bucket in sorted(per_day.items())
    ]

    by_source = {
        source: usage_ledger.finalize_bucket(bucket)
        for source, bucket in per_source.items()
        if bucket["messages"] > 0
    }

    return {
        "tokens": usage_ledger.finalize_bucket(totals),
        "conversations": len(per_conversation),
        "by_agent": by_agent,
        "by_conversation": by_conversation[:TOP_CONVERSATIONS],
        "daily": daily,
        # 新增可选字段：按权威源拆分（gateway / native / harness / legacy）。
        # 旧前端不认识它会忽略，不影响现有展示。
        "by_source": by_source,
        # 成本：没有任何已定价行时给 None（未知），给了金额才是已知；coverage 说明覆盖情况。
        "cost_usd": round(cost_total, 8) if cost_has_value else None,
        "cost_coverage": cost_coverage,
        "skills": await _skills_summary(session, skill_calls, user),
    }


def _record_to_dict(record: UsageRecord) -> dict[str, Any]:
    """账本行转成接口结构（token 字段保持「普通输入 / 缓存分离」口径）。"""
    return {
        "id": record.id,
        "run_id": record.run_id,
        "request_id": record.request_id,
        "source": record.source,
        "telemetry_source": record.telemetry_source,
        "origin": record.origin,
        "api_key_id": record.api_key_id,
        "conversation_id": record.conversation_id,
        "agent_type_id": record.agent_type_id,
        "agent_profile_id": record.agent_profile_id,
        "model": record.model,
        "provider": record.provider,
        "usage_protocol": record.usage_protocol,
        "normalizer_version": record.normalizer_version,
        "response_shape": record.response_shape,
        "upstream_request_id": record.upstream_request_id,
        "raw_usage": record.raw_usage,
        "input_tokens": record.input_tokens,
        "output_tokens": record.output_tokens,
        "cache_read_tokens": record.cache_read_tokens,
        "cache_creation_tokens": record.cache_creation_tokens,
        "reasoning_tokens": record.reasoning_tokens,
        "context_tokens": record.context_tokens,
        "api_calls": record.api_calls,
        "api_duration_ms": record.api_duration_ms,
        "cost_usd": record.cost_usd,
        "cost_source": record.cost_source,
        "cost_pricing": record.cost_pricing,
        "is_estimated": record.is_estimated,
        "created_at": record.created_at,
    }


def _apply_origin_filter(stmt: Any, include_external: bool) -> Any:
    """默认排除历史外部 API 残留（origin=external）；排障可显式带上。"""
    if include_external:
        return stmt
    return stmt.where(
        or_(
            UsageRecord.origin.is_(None),
            UsageRecord.origin != usage_ledger.ORIGIN_EXTERNAL,
        )
    )


def _apply_billing_filter(stmt: Any) -> Any:
    """只保留含真实计费 token 的行（与用量总览口径一致）；排障可传 include_empty。"""
    return stmt.where(
        or_(
            UsageRecord.input_tokens.is_not(None),
            UsageRecord.output_tokens.is_not(None),
            UsageRecord.cache_read_tokens.is_not(None),
            UsageRecord.cache_creation_tokens.is_not(None),
        )
    )


@router.get("/records")
async def usage_records(
    run_id: str | None = None,
    conversation_id: str | None = None,
    source: str | None = None,
    start: str | None = None,
    end: str | None = None,
    agent_id: str | None = None,
    include_empty: bool = False,
    include_external: bool = False,
    limit: int = 50,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """账本明细分页（用量页「账本明细」/ 排障 / 审计）。非管理员只返回自己的记录。

    支持 ``run_id`` / ``conversation_id`` / ``source`` / ``start``+``end``（与总览同一时间
    口径）/ ``agent_id`` 过滤；默认只看含真实计费 token 的行（``include_empty=true`` 可看
    仅窗口快照行），默认排除历史外部 API 残留（``include_external=true`` 可带上）。按完成
    时间倒序。
    """
    if source is not None and source not in usage_ledger.VALID_SOURCES:
        raise HTTPException(status_code=422, detail="source 只能是 gateway / native / harness / legacy")
    lower = _parse_instant(start, "开始时间")
    upper = _parse_instant(end, "结束时间")
    limit = max(1, min(limit, 200))
    offset = max(0, offset)

    stmt = select(UsageRecord)
    if run_id:
        stmt = stmt.where(UsageRecord.run_id == run_id)
    if conversation_id:
        stmt = stmt.where(UsageRecord.conversation_id == conversation_id)
    if source:
        stmt = stmt.where(UsageRecord.source == source)
    if lower is not None:
        stmt = stmt.where(UsageRecord.created_at >= lower)
    if upper is not None:
        stmt = stmt.where(UsageRecord.created_at < upper)
    if agent_id is not None:
        target = await _check_agent(session, agent_id, user)
        stmt = stmt.where(UsageRecord.agent_profile_id == target.id)
    stmt = _apply_origin_filter(stmt, include_external)
    if not include_empty:
        stmt = _apply_billing_filter(stmt)
    if user.role != "admin":
        stmt = stmt.where(UsageRecord.owner_id == user.id)
    stmt = stmt.order_by(UsageRecord.created_at.desc(), UsageRecord.id.desc())
    rows = (
        await session.execute(stmt.offset(offset).limit(limit + 1))
    ).scalars().all()
    has_more = len(rows) > limit
    return {
        "records": [_record_to_dict(row) for row in rows[:limit]],
        "has_more": has_more,
        "limit": limit,
        "offset": offset,
    }


# ---------------------------------------------------------------------------
# P3-3：成本单价（手工价 > 目录价；只对新写入的账本行生效，不重算历史）
# ---------------------------------------------------------------------------

#: CSV 导出的最大行数（本地单用户够用；再大请按时间窗分段导出）。
EXPORT_LIMIT = 50_000


class PricingCreate(BaseModel):
    model_pattern: str
    input_per_million: float = 0.0
    output_per_million: float = 0.0
    cache_read_per_million: float = 0.0
    cache_creation_per_million: float = 0.0
    #: 仅管理员可用：写一条平台级（所有用户可见）单价。
    owner_global: bool = False


def _pricing_view(row: UsagePricing) -> dict[str, Any]:
    return {
        "id": row.id,
        "model_pattern": row.model_pattern,
        "input_per_million": row.input_per_million,
        "output_per_million": row.output_per_million,
        "cache_read_per_million": row.cache_read_per_million,
        "cache_creation_per_million": row.cache_creation_per_million,
        "owner_global": row.owner_id is None,
        "enabled": row.enabled,
        "created_at": row.created_at,
    }


@router.get("/pricing")
async def list_pricing(
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """单价列表：非管理员看「自己的 + 平台级」，管理员看全部。"""
    stmt = select(UsagePricing)
    if user.role != "admin":
        stmt = stmt.where(
            or_(UsagePricing.owner_id.is_(None), UsagePricing.owner_id == owner_id_for(user))
        )
    rows = (await session.execute(stmt.order_by(UsagePricing.created_at.desc()))).scalars().all()
    return {"pricing": [_pricing_view(row) for row in rows]}


@router.post("/pricing")
async def create_pricing(
    body: PricingCreate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """新增一条手工单价。价格单位：美元 / 每百万 token。"""
    pattern = (body.model_pattern or "").strip()
    if not pattern:
        raise HTTPException(status_code=422, detail="model_pattern 不能为空")
    for value in (
        body.input_per_million,
        body.output_per_million,
        body.cache_read_per_million,
        body.cache_creation_per_million,
    ):
        if isinstance(value, bool) or value < 0:
            raise HTTPException(status_code=422, detail="单价必须是非负数")
    if body.owner_global and user.role != "admin":
        raise HTTPException(status_code=403, detail="只有管理员能创建平台级单价")
    row = UsagePricing(
        owner_id=None if body.owner_global else owner_id_for(user),
        model_pattern=pattern,
        input_per_million=body.input_per_million,
        output_per_million=body.output_per_million,
        cache_read_per_million=body.cache_read_per_million,
        cache_creation_per_million=body.cache_creation_per_million,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return _pricing_view(row)


@router.delete("/pricing/{pricing_id}")
async def delete_pricing(
    pricing_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    row = await session.get(UsagePricing, pricing_id)
    if row is None:
        raise HTTPException(status_code=404, detail="单价不存在")
    require_owned(row, user)
    await session.delete(row)
    await session.commit()
    return {"ok": True, "id": pricing_id}


# ---------------------------------------------------------------------------
# P3-5：账本 CSV 导出（管理员看全部，普通用户只看自己）
# ---------------------------------------------------------------------------

_EXPORT_HEADER = (
    "created_at", "source", "origin", "api_key_id", "agent_type_id", "agent_profile_id",
    "model", "provider", "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_creation_tokens", "reasoning_tokens", "context_tokens", "cost_usd",
    "cost_source", "run_id", "request_id",
)


@router.get("/records/export.csv")
async def export_usage_records(
    start: str | None = None,
    end: str | None = None,
    source: str | None = None,
    run_id: str | None = None,
    conversation_id: str | None = None,
    agent_id: str | None = None,
    include_empty: bool = False,
    include_external: bool = False,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> Response:
    """把账本明细导出成 CSV（按完成时间升序，最多 ``EXPORT_LIMIT`` 行）。

    过滤口径与 ``GET /api/usage/records`` 完全一致（时间 / 来源 / 智能体 / 默认排除空行与
    历史外部残留），保证导出的就是页面上看到的账本。
    """
    lower = _parse_instant(start, "开始时间")
    upper = _parse_instant(end, "结束时间")
    if source is not None and source not in usage_ledger.VALID_SOURCES:
        raise HTTPException(status_code=422, detail="source 不合法")

    stmt = select(UsageRecord)
    if run_id:
        stmt = stmt.where(UsageRecord.run_id == run_id)
    if conversation_id:
        stmt = stmt.where(UsageRecord.conversation_id == conversation_id)
    if source:
        stmt = stmt.where(UsageRecord.source == source)
    if lower is not None:
        stmt = stmt.where(UsageRecord.created_at >= lower)
    if upper is not None:
        stmt = stmt.where(UsageRecord.created_at < upper)
    if agent_id is not None:
        target = await _check_agent(session, agent_id, user)
        stmt = stmt.where(UsageRecord.agent_profile_id == target.id)
    stmt = _apply_origin_filter(stmt, include_external)
    if not include_empty:
        stmt = _apply_billing_filter(stmt)
    if user.role != "admin":
        stmt = stmt.where(UsageRecord.owner_id == user.id)
    stmt = stmt.order_by(UsageRecord.created_at).limit(EXPORT_LIMIT)
    rows = (await session.execute(stmt)).scalars().all()

    buffer = StringIO()
    buffer.write("﻿")  # Excel 识别 UTF-8 中文
    writer = csv.writer(buffer)
    writer.writerow(_EXPORT_HEADER)
    for row in rows:
        writer.writerow(
            [
                row.created_at.isoformat() if row.created_at else "",
                row.source,
                row.origin,
                row.api_key_id or "",
                row.agent_type_id or "",
                row.agent_profile_id or "",
                row.model or "",
                row.provider or "",
                row.input_tokens if row.input_tokens is not None else "",
                row.output_tokens if row.output_tokens is not None else "",
                row.cache_read_tokens if row.cache_read_tokens is not None else "",
                row.cache_creation_tokens if row.cache_creation_tokens is not None else "",
                row.reasoning_tokens if row.reasoning_tokens is not None else "",
                row.context_tokens if row.context_tokens is not None else "",
                row.cost_usd if row.cost_usd is not None else "",
                row.cost_source,
                row.run_id,
                row.request_id,
            ]
        )
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="usage-records.csv"'},
    )
