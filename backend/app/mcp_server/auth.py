"""对外 MCP 的独立令牌鉴权、作用域与并发护栏。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable

from sqlmodel import select

from ..db import SessionLocal
from ..models import User
from ..settings import get_settings
from .tables import McpAccessToken

logger = logging.getLogger("coda")

MCP_TOKEN_PREFIX = "cmcp_"

#: 作用域元数据（管理接口的 available_scopes 与默认勾选都来自这一份）。
KNOWN_SCOPES: dict[str, dict[str, Any]] = {
    "agents": {
        "label": "智能体对话与运行观测",
        "description": "列智能体、发起 / 取消对话、查看运行总览 / 日志 / 工具审计",
        "default": True,
    },
    "conversations_ro": {
        "label": "历史对话只读",
        "description": "读取历史对话摘要、消息与任务进度卡",
        "default": False,
    },
    "files_ro": {
        "label": "工作目录产物只读",
        "description": "列出与分段读取对话工作目录内的文件",
        "default": False,
    },
    "trace_ro": {
        "label": "深度调试轨迹只读",
        "description": "开启调试轨迹采集并读取脱敏后的原始报文轨迹",
        "default": False,
    },
    "collab": {
        "label": "多智能体协作编排与观测",
        "description": "列出协作组、发起 / 回复 / 取消协作并读取工单与步骤明细",
        "default": False,
    },
    "admin_ro": {
        "label": "平台配置只读",
        "description": "只读查询平台配置（后续管理工具预留）",
        "default": False,
    },
    "admin_rw": {
        "label": "平台配置读写",
        "description": "读写平台配置（后续管理工具预留，所有写操作需 confirm=true）",
        "default": False,
    },
}

KNOWN_SCOPE_IDS: tuple[str, ...] = tuple(KNOWN_SCOPES)

#: 活跃运行槽位（进程内）：token_id → 正在执行的运行槽位 id 集合。
_slots: dict[str, set[str]] = {}


class McpAuthError(Exception):
    """鉴权失败（HTTP 状态码交给传输层），消息不包含任何令牌明文。"""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class McpCallContext:
    """一次 MCP 调用的不可变上下文（归属、权限、白名单与实时通道）。"""

    token_id: str | None
    owner_id: str | None
    scopes: frozenset[str]
    allowed_agent_ids: frozenset[str] | None
    allowed_team_ids: frozenset[str] | None
    max_concurrent_runs: int
    hop_depth: int = 0
    max_hop_depth: int = 2
    progress_cb: Callable[[int, int | None, str], None] | None = None
    log_cb: Callable[[str, str], None] | None = None
    log_level: str = "info"
    cancel_event: asyncio.Event | None = None

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes

    def agent_allowed(self, agent_id: str | None) -> bool:
        if not agent_id:
            return False
        if not self.allowed_agent_ids:
            return True
        return agent_id in self.allowed_agent_ids

    def team_allowed(self, team_id: str | None) -> bool:
        if not team_id:
            return False
        if not self.allowed_team_ids:
            return True
        return team_id in self.allowed_team_ids

    def with_channels(
        self,
        *,
        progress_cb: Callable[[int, int | None, str], None] | None = None,
        log_cb: Callable[[str, str], None] | None = None,
        log_level: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> "McpCallContext":
        return replace(
            self,
            progress_cb=progress_cb if progress_cb is not None else self.progress_cb,
            log_cb=log_cb if log_cb is not None else self.log_cb,
            log_level=log_level or self.log_level,
            cancel_event=cancel_event if cancel_event is not None else self.cancel_event,
        )

    def emit_progress(self, progress: int, total: int | None, message: str) -> None:
        if self.progress_cb is not None:
            self.progress_cb(int(progress), total, message)

    def emit_log(self, level: str, message: str) -> None:
        if self.log_cb is not None:
            self.log_cb(level, message)


def issue_mcp_token() -> tuple[str, str, str]:
    """签发一枚新令牌，返回 ``(明文, sha256 哈希, 展示掩码)``。"""
    # 256 位随机熵：32 字节转 64 位十六进制，总长 69 字符。
    raw = f"{MCP_TOKEN_PREFIX}{secrets.token_hex(32)}"
    return raw, hash_mcp_token(raw), mask_mcp_token(raw)


def hash_mcp_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def mask_mcp_token(raw: str) -> str:
    return f"{raw[:9]}…{raw[-4:]}"


def normalize_scopes(raw: Any) -> list[str]:
    """规整作用域列表：去重、保序、拒绝未知值。"""
    if raw is None:
        return ["agents"]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("scopes 必须是字符串数组")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("scopes 必须是字符串数组")
        scope = item.strip()
        if scope not in KNOWN_SCOPES:
            raise ValueError(f"未知的作用域：{scope}")
        if scope not in out:
            out.append(scope)
    if not out:
        raise ValueError("至少选择一个作用域")
    return out


def _parse_hop_header(raw: str | None) -> int:
    if raw is None or not str(raw).strip():
        return 0
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise McpAuthError(400, "X-Coda-Hop-Count 必须是非负整数") from None
    if value < 0:
        raise McpAuthError(400, "X-Coda-Hop-Count 必须是非负整数")
    return value


async def authenticate_mcp(
    authorization: str | None,
    hop_header: str | None = None,
) -> McpCallContext:
    """校验入站 MCP 请求的 Bearer 令牌并构造调用上下文。

    绝不接受 JWT / ``dev_`` / ``pat_`` / URL query 令牌；桌面本机回环也不豁免。
    仅当 ``settings.auth_enabled is False`` 时退回无鉴权本机模式。
    """
    settings = get_settings()
    if not settings.mcp_server_enabled:
        raise McpAuthError(404, "对外 MCP Server 已关闭")
    hop_depth = _parse_hop_header(hop_header)
    if not settings.auth_enabled:
        return McpCallContext(
            token_id=None,
            owner_id=None,
            scopes=frozenset(KNOWN_SCOPE_IDS),
            allowed_agent_ids=None,
            allowed_team_ids=None,
            max_concurrent_runs=100,
            hop_depth=hop_depth,
            max_hop_depth=settings.mcp_server_max_hop_depth,
        )
    token = None
    if authorization and authorization.startswith("Bearer "):
        token = authorization[len("Bearer ") :].strip()
    if not token or not token.startswith(MCP_TOKEN_PREFIX):
        raise McpAuthError(401, "缺少有效的对外 MCP 令牌（需要 Bearer cmcp_...）")
    digest = hash_mcp_token(token)
    now = datetime.now(timezone.utc)
    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(McpAccessToken).where(McpAccessToken.key_hash == digest)
            )
        ).scalars().first()
        if row is None or not row.enabled or row.revoked_at is not None:
            raise McpAuthError(401, "对外 MCP 令牌无效或已吊销")
        if row.expires_at is not None and row.expires_at <= now:
            raise McpAuthError(401, "对外 MCP 令牌已过期")
        if row.owner_id is not None:
            user = await session.get(User, row.owner_id)
            if user is None or not user.is_active:
                raise McpAuthError(401, "令牌所属用户不存在或已被禁用")
        # 节流更新 last_used_at：高并发读请求不能每次都写库（SQLite 单写者）。
        if row.last_used_at is None or (now - row.last_used_at).total_seconds() > 60:
            try:
                row.last_used_at = now
                row.updated_at = now
                session.add(row)
                await session.commit()
            except Exception:  # noqa: BLE001 - 使用时间更新失败不影响本次鉴权
                await session.rollback()
                logger.warning("更新对外 MCP 令牌最近使用时间失败", exc_info=True)
        scopes = frozenset(
            scope for scope in (row.scopes or []) if scope in KNOWN_SCOPES
        )
        allowed_agents = (
            frozenset(row.allowed_agent_ids)
            if row.allowed_agent_ids
            else None
        )
        allowed_teams = (
            frozenset(row.allowed_team_ids)
            if row.allowed_team_ids
            else None
        )
        return McpCallContext(
            token_id=row.id,
            owner_id=row.owner_id,
            scopes=scopes,
            allowed_agent_ids=allowed_agents,
            allowed_team_ids=allowed_teams,
            max_concurrent_runs=max(1, int(row.max_concurrent_runs or 3)),
            hop_depth=hop_depth,
            max_hop_depth=settings.mcp_server_max_hop_depth,
        )


def _slot_key(ctx: McpCallContext) -> str:
    return ctx.token_id or "__local__"


def try_acquire_slot(ctx: McpCallContext, slot_id: str) -> bool:
    """尝试占用一个运行槽位；达到令牌并发上限时返回 False。"""
    key = _slot_key(ctx)
    active = _slots.setdefault(key, set())
    if len(active) >= ctx.max_concurrent_runs:
        return False
    active.add(slot_id)
    return True


def release_slot(ctx: McpCallContext, slot_id: str) -> None:
    key = _slot_key(ctx)
    active = _slots.get(key)
    if not active:
        return
    active.discard(slot_id)
    if not active:
        _slots.pop(key, None)


def active_slot_count(ctx: McpCallContext) -> int:
    return len(_slots.get(_slot_key(ctx), set()))


def reset_slots() -> None:
    """清空进程内槽位（测试隔离用）。"""
    _slots.clear()


__all__ = [
    "KNOWN_SCOPES",
    "KNOWN_SCOPE_IDS",
    "MCP_TOKEN_PREFIX",
    "McpAuthError",
    "McpCallContext",
    "active_slot_count",
    "authenticate_mcp",
    "hash_mcp_token",
    "issue_mcp_token",
    "mask_mcp_token",
    "normalize_scopes",
    "release_slot",
    "reset_slots",
    "try_acquire_slot",
]
