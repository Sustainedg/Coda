"""内核账号池调度核心：排序、选号、并发租约与冻结/解冻。

本模块位于 ``runtime/`` 框架层：**代码、注释、docstring 中不得出现任何内置内核 id
或内核隔离环境变量字面量**（架构守卫会校验）。「凭据存在哪、怎么隔离」全部由适配器通过
``AccountProvider`` 契约负责，这里只做与具体内核无关的调度。

拍板语义（见《统一凭据池与轮询层方案》§5）：
* 管理员拖拽排序确定环序 ``#1 → #2 → #3``；
* **同会话粘性**：留在当前账号，冻结 / 满载后顺时针顺延，不因前序账号解冻而回跳；
* **新会话队首**：从 ``#1`` 起按顺序挑第一个未冻结且并发未满的账号；
* **单账号并发上限**：未满集中复用，满载自动溢出到下一账号；
* **额度冻结**：默认 24 小时，惰性到期恢复，支持手动解冻回队列。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..agents.base import AccountProvider, AgentDefinition
from ..credentials import scrub
from ..models import (
    Conversation,
    Gateway,
    KernelCredentialLease,
    KernelCredentialMember,
    KernelCredentialPool,
    AgentProfile,
    utcnow,
)
from ..db import SessionLocal
from .accounts import AccountError

logger = logging.getLogger("coda")

#: 目前只支持「队首 + 同会话粘性环形顺延」这一种策略（预留扩展点）。
STRATEGIES = ("sequential_sticky",)
DEFAULT_CONCURRENCY = 3
DEFAULT_FREEZE_SECONDS = 86400
DEFAULT_MAX_RETRIES = 2
#: 租约兜底过期时间（35 分钟）：防进程崩溃后残留租约把账号永久占满。
DEFAULT_LEASE_TTL_SECONDS = 35 * 60
#: 有明确超时上限时，在超时时间之外额外预留的缓冲秒数。
LEASE_TIMEOUT_GRACE_SECONDS = 5 * 60
#: 长运行期间轻量续期租约的最小间隔（10 分钟）。
LEASE_RENEW_INTERVAL_SECONDS = 10 * 60

#: 进程内按内核串行选号 + 登记租约，杜绝并发超发。键带事件循环 id，避免跨测试复用
#: 已关闭事件循环上的锁。
_kernel_locks: dict[tuple[int, str], asyncio.Lock] = {}


def _lock_for(type_id: str) -> asyncio.Lock:
    loop_key = (id(asyncio.get_running_loop()), type_id)
    lock = _kernel_locks.get(loop_key)
    if lock is None:
        lock = asyncio.Lock()
        _kernel_locks[loop_key] = lock
    return lock


@dataclass(slots=True)
class CredentialLease:
    """一次运行对某个账号成员的租约。"""

    run_id: str
    type_id: str
    member_id: str
    slot_ref: str
    label: str
    provider: AccountProvider
    freeze_seconds: int
    auto_retry_on_quota: bool
    max_retries: int
    auth_revision: int = 0
    ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS


# ---------------------------------------------------------------------------
# 轮询策略配置
# ---------------------------------------------------------------------------
def _pool_defaults() -> dict[str, Any]:
    return {
        "type_id": "",
        "enabled": False,
        "strategy": "sequential_sticky",
        "sticky": True,
        "max_concurrent_per_member": DEFAULT_CONCURRENCY,
        "freeze_seconds": DEFAULT_FREEZE_SECONDS,
        "auto_retry_on_quota": True,
        "max_retries": DEFAULT_MAX_RETRIES,
        "updated_by": None,
    }


def _pool_to_dict(row: KernelCredentialPool | None, type_id: str) -> dict[str, Any]:
    if row is None:
        data = _pool_defaults()
        data["type_id"] = type_id
        return data
    return {
        "type_id": row.type_id,
        "enabled": bool(row.enabled),
        "strategy": row.strategy,
        "sticky": bool(row.sticky),
        "max_concurrent_per_member": int(row.max_concurrent_per_member),
        "freeze_seconds": int(row.freeze_seconds),
        "auto_retry_on_quota": bool(row.auto_retry_on_quota),
        "max_retries": int(row.max_retries),
        "updated_by": row.updated_by,
    }


async def get_pool_config(session: AsyncSession, type_id: str) -> dict[str, Any]:
    """读取内核轮询配置；缺行返回默认配置，不强迫写库。"""
    row = await session.get(KernelCredentialPool, type_id)
    return _pool_to_dict(row, type_id)


async def save_pool_config(
    session: AsyncSession,
    type_id: str,
    payload: Any,
    *,
    updated_by: str | None = None,
) -> dict[str, Any]:
    """保存内核轮询配置（upsert）。"""
    if payload.strategy not in STRATEGIES:
        raise ValueError("不支持的轮询策略")
    row = await session.get(KernelCredentialPool, type_id)
    if row is None:
        row = KernelCredentialPool(type_id=type_id)
        session.add(row)
    row.enabled = bool(payload.enabled)
    row.strategy = payload.strategy
    row.sticky = bool(payload.sticky)
    row.max_concurrent_per_member = int(payload.max_concurrent_per_member)
    row.freeze_seconds = int(payload.freeze_seconds)
    row.auto_retry_on_quota = bool(payload.auto_retry_on_quota)
    row.max_retries = int(payload.max_retries)
    row.updated_by = updated_by
    row.updated_at = utcnow()
    await session.commit()
    await session.refresh(row)
    return _pool_to_dict(row, type_id)


# ---------------------------------------------------------------------------
# 成员对账 / 列表 / 排序
# ---------------------------------------------------------------------------
async def _load_member_rows(session: AsyncSession, type_id: str) -> list[KernelCredentialMember]:
    result = await session.execute(
        select(KernelCredentialMember).where(KernelCredentialMember.type_id == type_id)
    )
    return list(result.scalars().all())


async def sync_and_list_members(
    session: AsyncSession,
    type_id: str,
    live_accounts: list[Any],
    *,
    now: datetime | None = None,
) -> list[KernelCredentialMember]:
    """以适配器真实槽位为准做轻量对账，返回按 (sort_order, created_at) 排序的成员。"""
    now = now or utcnow()
    rows = await _load_member_rows(session, type_id)
    by_slot = {row.slot_ref: row for row in rows}
    live_map = {account.id: account for account in live_accounts}
    max_sort = max((row.sort_order for row in rows), default=-1)
    changed = False

    for account in live_accounts:
        if account.id in by_slot:
            continue
        max_sort += 1
        row = KernelCredentialMember(
            type_id=type_id,
            slot_ref=account.id,
            label=account.label,
            sort_order=max_sort,
            enabled=True,
            state="ready",
        )
        session.add(row)
        rows.append(row)
        by_slot[account.id] = row
        changed = True

    for row in rows:
        live = live_map.get(row.slot_ref)
        if live is not None and live.label != row.label:
            row.label = live.label
            changed = True
        if row.state == "frozen" and (row.frozen_until is None or row.frozen_until <= now):
            # 惰性到期：规整为可用
            row.state = "ready"
            row.frozen_at = None
            row.frozen_until = None
            row.freeze_reason = None
            changed = True

    if changed:
        await session.commit()

    live_members = [row for row in rows if row.slot_ref in live_map]
    live_members.sort(key=lambda m: (m.sort_order, m.created_at or now))
    return live_members


async def _count_active_leases(
    session: AsyncSession, type_id: str, now: datetime
) -> dict[str, int]:
    result = await session.execute(
        select(KernelCredentialLease.member_id, func.count())
        .where(
            KernelCredentialLease.type_id == type_id,
            KernelCredentialLease.expires_at > now,
        )
        .group_by(KernelCredentialLease.member_id)
    )
    return {member_id: int(count) for member_id, count in result.all()}


async def _purge_expired_leases(session: AsyncSession, type_id: str, now: datetime) -> None:
    await session.execute(
        delete(KernelCredentialLease).where(
            KernelCredentialLease.type_id == type_id,
            KernelCredentialLease.expires_at <= now,
        )
    )


def _member_status(row: KernelCredentialMember, now: datetime) -> str:
    if not row.enabled or row.state == "disabled":
        return "disabled"
    if row.frozen_until is not None and row.frozen_until > now:
        return "frozen"
    return "ready"


async def merge_auth_accounts(
    session: AsyncSession,
    type_id: str,
    live_accounts: list[Any],
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """把调度元数据合并进账号列表（供 ``GET /auth`` 返回）。"""
    now = now or utcnow()
    members = await sync_and_list_members(session, type_id, live_accounts, now=now)
    counts = await _count_active_leases(session, type_id, now)
    live_map = {account.id: account for account in live_accounts}

    out: list[dict[str, Any]] = []
    for m in members:
        live = live_map.get(m.slot_ref)
        out.append(
            {
                "id": m.slot_ref,
                "label": m.label,
                "detail": getattr(live, "detail", None),
                "active": bool(getattr(live, "active", False)),
                "member_id": m.id,
                "sort_order": m.sort_order,
                "enabled": m.enabled,
                "status": _member_status(m, now),
                "frozen_at": m.frozen_at.isoformat() if m.frozen_at else None,
                "frozen_until": m.frozen_until.isoformat() if m.frozen_until else None,
                "freeze_reason": m.freeze_reason,
                "active_leases": counts.get(m.id, 0),
                "last_used_at": m.last_used_at.isoformat() if m.last_used_at else None,
            }
        )
    return out


async def reorder_members(
    session: AsyncSession,
    type_id: str,
    account_ids: list[str],
    live_accounts: list[Any],
) -> list[dict[str, Any]]:
    """持久化拖拽排序结果，返回最新合并列表。"""
    members = await sync_and_list_members(session, type_id, live_accounts)
    by_slot = {m.slot_ref: m for m in members}
    if len(set(account_ids)) != len(account_ids):
        raise KeyError("排序列表包含重复账号")
    for account_id in account_ids:
        if account_id not in by_slot:
            raise KeyError(account_id)

    order_index = {account_id: idx for idx, account_id in enumerate(account_ids)}
    tail = len(account_ids)
    for m in members:
        if m.slot_ref in order_index:
            m.sort_order = order_index[m.slot_ref]
    # 不在列表里但仍存在的槽位顺延排在后面（保持原有相对顺序）
    remainders = sorted(
        (m for m in members if m.slot_ref not in order_index),
        key=lambda m: (m.sort_order, m.created_at),
    )
    for m in remainders:
        m.sort_order = tail
        tail += 1
    await session.commit()
    return await merge_auth_accounts(session, type_id, live_accounts)


# ---------------------------------------------------------------------------
# 冻结 / 解冻 / 启停 / 删除
# ---------------------------------------------------------------------------
async def _locate_member(
    session: AsyncSession, type_id: str, account_id_or_member_id: str
) -> KernelCredentialMember:
    row = await session.get(KernelCredentialMember, account_id_or_member_id)
    if row is not None and row.type_id == type_id:
        return row
    result = await session.execute(
        select(KernelCredentialMember).where(
            KernelCredentialMember.type_id == type_id,
            KernelCredentialMember.slot_ref == account_id_or_member_id,
        )
    )
    row = result.scalars().first()
    if row is None:
        raise KeyError(account_id_or_member_id)
    return row


async def freeze_member(
    session: AsyncSession,
    type_id: str,
    account_id_or_member_id: str,
    *,
    duration_seconds: int | None = None,
    reason: str | None = None,
    secrets: Sequence[str] = (),
) -> KernelCredentialMember:
    """冻结一个成员（额度用尽 / 手动）。返回更新后的行。"""
    row = await _locate_member(session, type_id, account_id_or_member_id)
    pool = await session.get(KernelCredentialPool, type_id)
    freeze_seconds = (
        int(pool.freeze_seconds)
        if pool is not None and duration_seconds is None
        else (duration_seconds if duration_seconds is not None else DEFAULT_FREEZE_SECONDS)
    )
    now = utcnow()
    safe_reason = (scrub(reason or "额度已用尽", secrets) or "额度已用尽")[:200]
    row.state = "frozen"
    row.frozen_at = now
    row.frozen_until = now + timedelta(seconds=int(freeze_seconds))
    row.freeze_reason = safe_reason
    row.failure_count = int(row.failure_count or 0) + 1
    row.last_error = safe_reason
    row.updated_at = now
    await session.commit()
    await session.refresh(row)
    return row


async def unfreeze_member(
    session: AsyncSession, type_id: str, account_id_or_member_id: str
) -> KernelCredentialMember:
    """解冻回队列：仅清空冻结状态，不动排序、不动运行中租约。"""
    row = await _locate_member(session, type_id, account_id_or_member_id)
    row.state = "ready"
    row.frozen_at = None
    row.frozen_until = None
    row.freeze_reason = None
    row.enabled = True
    row.updated_at = utcnow()
    await session.commit()
    await session.refresh(row)
    return row


async def disable_member(
    session: AsyncSession,
    type_id: str,
    account_id_or_member_id: str,
    *,
    reason: str | None = None,
    secrets: Sequence[str] = (),
    expected_auth_revision: int | None = None,
) -> KernelCredentialMember:
    """标记成员为登录失效（401/403），不参与选号。

    传入 ``expected_auth_revision`` 时执行原子条件更新：若该成员已被重新授权
    （``auth_revision`` 已递增），则忽略这次来自旧凭据运行的迟到认证错误。
    """
    row = await _locate_member(session, type_id, account_id_or_member_id)
    safe_reason = (scrub(reason or "登录态失效", secrets) or "登录态失效")[:200]
    now = utcnow()
    if expected_auth_revision is None:
        row.state = "disabled"
        row.last_error = safe_reason
        row.failure_count = int(row.failure_count or 0) + 1
        row.updated_at = now
        await session.commit()
        await session.refresh(row)
        return row

    from sqlalchemy import update

    stmt = (
        update(KernelCredentialMember)
        .where(
            KernelCredentialMember.id == row.id,
            KernelCredentialMember.auth_revision == int(expected_auth_revision),
        )
        .values(
            state="disabled",
            last_error=safe_reason,
            failure_count=KernelCredentialMember.failure_count + 1,
            updated_at=now,
        )
    )
    res = await session.execute(stmt)
    await session.commit()
    await session.refresh(row)
    if res.rowcount == 0:
        logger.info(
            "忽略账号成员 %s 的迟到认证失效（预期版本 %s，当前版本 %s）",
            row.slot_ref[:8],
            expected_auth_revision,
            row.auth_revision,
        )
    return row


async def set_member_enabled(
    session: AsyncSession, type_id: str, slot_ref: str, enabled: bool
) -> KernelCredentialMember:
    """手动启用 / 停用槽位。"""
    row = await _locate_member(session, type_id, slot_ref)
    row.enabled = bool(enabled)
    if enabled and row.state == "disabled":
        row.state = "ready"
    row.updated_at = utcnow()
    await session.commit()
    await session.refresh(row)
    return row


async def recover_auth_disabled_member(
    session: AsyncSession, type_id: str, slot_ref: str
) -> bool:
    """重新授权成功后递增认证版本，并仅恢复「因登录失效停用」的账号池成员。

    * 无论当前处于什么状态，均原子递增 ``auth_revision``（使并发旧任务迟到的
      认证错误无法停用刚重新授权的新凭据）；
    * 认证失效（``state == "disabled"`` 且 ``enabled is True``）：恢复为 ``ready``；
    * 管理员主动停用（``enabled is False``）：保持停用；
    * 额度耗尽冻结（``state == "frozen"``）：保持原冻结状态与期限。
    """
    result = await session.execute(
        select(KernelCredentialMember).where(
            KernelCredentialMember.type_id == type_id,
            KernelCredentialMember.slot_ref == slot_ref,
        )
    )
    row = result.scalars().first()
    if row is None:
        return False
    row.auth_revision = int(row.auth_revision or 0) + 1
    recovered = False
    if row.enabled and row.state == "disabled":
        row.state = "ready"
        row.last_error = None
        recovered = True
    row.updated_at = utcnow()
    await session.commit()
    return recovered


async def ensure_slot_not_leased(session: AsyncSession, type_id: str, slot_ref: str) -> None:
    """只读检查槽位是否有活跃租约；有则抛 ``AccountError``（不写库、不提交）。"""
    now = utcnow()
    row = await session.execute(
        select(KernelCredentialMember).where(
            KernelCredentialMember.type_id == type_id,
            KernelCredentialMember.slot_ref == slot_ref,
        )
    )
    member = row.scalars().first()
    if member is None:
        return
    active = await session.execute(
        select(func.count()).select_from(KernelCredentialLease).where(
            KernelCredentialLease.member_id == member.id,
            KernelCredentialLease.expires_at > now,
        )
    )
    if int(active.scalar_one()) > 0:
        raise AccountError("该账号正在运行中，请等任务结束后再删除")


async def delete_member_for_slot(session: AsyncSession, type_id: str, slot_ref: str) -> None:
    """删除槽位对应的成员记录；仍有活跃租约时拒绝。"""
    now = utcnow()
    await _purge_expired_leases(session, type_id, now)
    row = await session.execute(
        select(KernelCredentialMember).where(
            KernelCredentialMember.type_id == type_id,
            KernelCredentialMember.slot_ref == slot_ref,
        )
    )
    member = row.scalars().first()
    if member is None:
        return
    active = await session.execute(
        select(func.count()).select_from(KernelCredentialLease).where(
            KernelCredentialLease.member_id == member.id,
            KernelCredentialLease.expires_at > now,
        )
    )
    if int(active.scalar_one()) > 0:
        raise AccountError("该账号正在运行中，请等任务结束后再删除")
    await session.delete(member)
    await session.commit()


# ---------------------------------------------------------------------------
# 选号与租约
# ---------------------------------------------------------------------------
def _format_frozen_error(row: KernelCredentialMember, now: datetime) -> str:
    until = row.frozen_until.isoformat() if row.frozen_until else "未知"
    return f"账号「{row.label or row.slot_ref}」已冻结至 {until}，请稍候或在内核管理中手动解冻"


def _build_all_frozen_error(members: list[KernelCredentialMember], now: datetime) -> AccountError:
    frozen = [m for m in members if m.frozen_until is not None and m.frozen_until > now]
    if not frozen:
        return AccountError("当前内核没有可用账号，请先在「设置 → 内核管理」登录新账号")
    earliest = min(m.frozen_until for m in frozen if m.frozen_until is not None)
    return AccountError(
        f"当前内核的账号已全部冻结，最早将于 {earliest.isoformat()} 自动解冻；"
        "可前往内核管理手动解冻或登录新账号"
    )


def _lease_ttl_seconds(timeout_seconds: int | None) -> int:
    if timeout_seconds is not None and timeout_seconds > 0:
        return max(
            DEFAULT_LEASE_TTL_SECONDS,
            int(timeout_seconds) + LEASE_TIMEOUT_GRACE_SECONDS,
        )
    return DEFAULT_LEASE_TTL_SECONDS


async def acquire(
    session: AsyncSession | None = None,
    *,
    definition: AgentDefinition,
    gateway: Gateway | None,
    profile: AgentProfile,
    conversation: Conversation | None,
    run_id: str,
    exclude_member_ids: set[str] | None = None,
    timeout_seconds: int | None = None,
    now: datetime | None = None,
) -> CredentialLease | None:
    """申请一个账号租约；返回 ``None`` 表示不走池（用现状）。

    使用独立短会话 + 内核锁串行完成「读策略 → 对账 → 清过期租约 → 统计并发 → 写入租约 → 提交」，
    绝不提前提交调用方主事务 ``session``，也避免 SQLite WAL 下的 ``SQLITE_BUSY_SNAPSHOT``。
    """
    del session  # 保留形参兼容现有调用方，事务隔离由内部短会话负责。
    # 1. 作用域守卫
    if gateway is not None and gateway.kind == "custom":
        return None
    provider = definition.account_provider()
    if provider is None:
        return None

    now = now or utcnow()
    exclude = exclude_member_ids or set()
    ttl_seconds = _lease_ttl_seconds(timeout_seconds)

    # 2. 进程内按内核串行对账 + 选号 + 登记租约
    async with _lock_for(definition.id):
        async with SessionLocal() as lease_session:
            pool_dict = await get_pool_config(lease_session, definition.id)
            if not pool_dict["enabled"]:
                return None

            live_accounts = await asyncio.to_thread(provider.list_accounts)
            ordered = await sync_and_list_members(
                lease_session, definition.id, live_accounts, now=now
            )
            if not ordered:
                raise AccountError("当前内核还没有已保存的账号，请先在「设置 → 内核管理」登录")

            await _purge_expired_leases(lease_session, definition.id, now)
            active_counts = await _count_active_leases(lease_session, definition.id, now)
            max_concurrent = int(pool_dict["max_concurrent_per_member"])

            # 2a. 固定账号（不参与轮询）
            if profile.account_id:
                pinned = next((m for m in ordered if m.slot_ref == profile.account_id), None)
                if pinned is None:
                    raise AccountError("该智能体指定的内核账号已不存在，请重新选择")
                if not pinned.enabled or pinned.state == "disabled":
                    raise AccountError(
                        f"账号「{pinned.label or pinned.slot_ref}」已被停用，请在内核管理中恢复"
                    )
                if pinned.frozen_until is not None and pinned.frozen_until > now:
                    raise AccountError(_format_frozen_error(pinned, now))
                if active_counts.get(pinned.id, 0) >= max_concurrent:
                    raise AccountError(
                        f"账号「{pinned.label or pinned.slot_ref}」已达到并发上限（{max_concurrent}），请稍候重试"
                    )
                await _insert_lease(
                    lease_session,
                    run_id,
                    definition.id,
                    pinned.id,
                    conversation,
                    now,
                    ttl_seconds=ttl_seconds,
                )
                await lease_session.commit()
                return _build_lease(run_id, pinned, provider, pool_dict, ttl_seconds=ttl_seconds)

            # 2b. 候选环序
            sticky_id = (
                conversation.credential_member_id if (pool_dict["sticky"] and conversation) else None
            )
            if sticky_id:
                start_idx = next((i for i, m in enumerate(ordered) if m.id == sticky_id), 0)
                ring = ordered[start_idx:] + ordered[:start_idx]
            else:
                ring = list(ordered)

            # 2c. 区分冻结/停用 与 并发已满
            ready_members = [
                m
                for m in ring
                if m.enabled
                and m.state != "disabled"
                and not (m.frozen_until is not None and m.frozen_until > now)
                and m.id not in exclude
            ]
            if not ready_members:
                raise _build_all_frozen_error(ordered, now)

            chosen = next(
                (m for m in ready_members if active_counts.get(m.id, 0) < max_concurrent),
                None,
            )
            if chosen is None:
                raise AccountError(
                    f"当前内核可用账号并发已满（单账号上限 {max_concurrent}），"
                    "请稍候重试或在内核设置中调高并发上限"
                )

            await _insert_lease(
                lease_session,
                run_id,
                definition.id,
                chosen.id,
                conversation,
                now,
                ttl_seconds=ttl_seconds,
            )
            chosen.last_used_at = now
            await lease_session.commit()
            return _build_lease(run_id, chosen, provider, pool_dict, ttl_seconds=ttl_seconds)


def _build_lease(
    run_id: str,
    member: KernelCredentialMember,
    provider: AccountProvider,
    pool_dict: dict[str, Any],
    *,
    ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
) -> CredentialLease:
    return CredentialLease(
        run_id=run_id,
        type_id=member.type_id,
        member_id=member.id,
        slot_ref=member.slot_ref,
        label=member.label,
        provider=provider,
        freeze_seconds=int(pool_dict["freeze_seconds"]),
        auto_retry_on_quota=bool(pool_dict["auto_retry_on_quota"]),
        max_retries=int(pool_dict["max_retries"]),
        auth_revision=int(member.auth_revision or 0),
        ttl_seconds=ttl_seconds,
    )


async def _insert_lease(
    session: AsyncSession,
    run_id: str,
    type_id: str,
    member_id: str,
    conversation: Conversation | None,
    now: datetime,
    *,
    ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
) -> None:
    lease = KernelCredentialLease(
        run_id=run_id,
        type_id=type_id,
        member_id=member_id,
        conversation_id=conversation.id if conversation else None,
        leased_at=now,
        expires_at=now + timedelta(seconds=ttl_seconds),
    )
    session.add(lease)


# ---------------------------------------------------------------------------
# 租约释放 / 计量（用独立短会话，任何调用方回滚都不影响清理）
# ---------------------------------------------------------------------------
async def renew_lease(run_id: str, *, ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS) -> None:
    """延长一次运行租约的过期时间（幂等，独立短会话）。"""
    if not run_id:
        return
    now = utcnow()
    ttl = max(DEFAULT_LEASE_TTL_SECONDS, int(ttl_seconds))
    async with SessionLocal() as session:
        row = await session.get(KernelCredentialLease, run_id)
        if row is not None:
            row.expires_at = now + timedelta(seconds=ttl)
            await session.commit()


async def release(run_id: str) -> None:
    """释放一次运行的租约（幂等）。"""
    if not run_id:
        return
    async with SessionLocal() as session:
        await session.execute(
            delete(KernelCredentialLease).where(KernelCredentialLease.run_id == run_id)
        )
        await session.commit()


async def record_success(member_id: str) -> None:
    """累加成功计数。"""
    if not member_id:
        return
    async with SessionLocal() as session:
        row = await session.get(KernelCredentialMember, member_id)
        if row is not None:
            row.success_count = int(row.success_count or 0) + 1
            row.updated_at = utcnow()
            await session.commit()


async def purge_all_leases_on_startup() -> int:
    """启动清扫上次崩溃残留的租约，返回清理行数。"""
    async with SessionLocal() as session:
        result = await session.execute(delete(KernelCredentialLease))
        await session.commit()
        rowcount = result.rowcount if result.rowcount is not None else 0
    if rowcount:
        logger.info("启动清理了 %s 条残留账号租约", rowcount)
    return int(rowcount)
