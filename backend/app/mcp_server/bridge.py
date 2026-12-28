"""对外 MCP 的唯一运行边界：所有对对话域 / 协作域的访问都经过本模块。

与 ``im/bridge.py`` 同一定位：工具、资源与观测投影只依赖本模块，
框架层（``runtime/`` / ``collab/`` / ``agents/`` / ``im/``）绝不反向依赖 ``mcp_server``。
"""
from __future__ import annotations

import asyncio
import codecs
import json
import logging
import mimetypes
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import attachments
from ..agents import get_agent
from ..collab import bus as collab_bus
from ..collab import engine as collab_engine
from ..collab import execution as collab_execution
from ..collab import graph as collab_graph
from ..collab import store as collab_store
from ..collab.schemas import RunCreate
from ..collab.tables import CollabRun, CollabStep, CollabTeam, CollabTicket
from ..db import SessionLocal
from ..models import AgentProfile, Conversation, Message, TraceEvent
from ..runtime import manager as run_manager
from ..runtime import task_cards as task_card_service
from ..runtime import titles
from ..runtime.mcp_execution import McpScenario
from ..runtime.service import (
    ConfigurationError,
    abort_prepared,
    new_conversation,
    pick_default_profile,
    prepare_run,
    resolve_workspace,
    start_run,
)
from ..schemas import SendMessage
from .auth import McpCallContext
from .protocol import ToolError

logger = logging.getLogger("coda")


def strip_task_card_text(text: str | None) -> str:
    """剥掉模型正文里的任务进度卡围栏块（观测投影与网页 / IM 保持同一口径）。"""
    return task_card_service.strip_task_card(text or "")


@dataclass(slots=True)
class RunSource:
    """一次运行的数据源（运行态或落库态）。"""

    mode: str
    run_id: str
    active_run: Any | None
    conversation: Conversation
    profile: AgentProfile | None
    message: Message | None
    task_card: dict[str, Any] | None


@dataclass(slots=True)
class AgentTurnHandle:
    """一次对话运行的启动句柄。"""

    run_id: str
    conversation_id: str
    assistant_message_id: str
    active_run: Any


@dataclass(slots=True)
class CollabStartHandle:
    """一次协作运行的启动句柄。"""

    collab_run_id: str
    team_id: str
    title: str
    status: str = "running"


def _owner_matches(ctx: McpCallContext, owner_id: str | None) -> bool:
    if ctx.owner_id is None:
        return True
    return owner_id == ctx.owner_id


def _agent_view(profile: AgentProfile) -> dict[str, Any]:
    capabilities = {
        "sessions": False,
        "tools": False,
        "mcp": False,
        "working_directory": False,
    }
    try:
        definition = get_agent(profile.type_id)
        caps = definition.capabilities
        capabilities = {
            "sessions": bool(caps.sessions),
            "tools": bool(caps.tools),
            "mcp": bool(caps.mcp),
            "working_directory": bool(caps.working_directory),
        }
    except Exception:  # noqa: BLE001 - 内核未安装时仍返回基础信息
        pass
    return {
        "id": profile.id,
        "name": profile.name,
        "tagline": profile.tagline,
        "description": profile.description,
        "group_name": profile.group_name,
        "type_id": profile.type_id,
        "model": profile.model,
        "is_default": bool(profile.is_default),
        "enabled": bool(profile.enabled),
        "capabilities": capabilities,
    }


async def list_agents(
    ctx: McpCallContext,
    *,
    keyword: str | None = None,
    group_name: str | None = None,
    include_disabled: bool = False,
) -> dict[str, Any]:
    async with SessionLocal() as session:
        stmt = select(AgentProfile).where(AgentProfile.deleted_at.is_(None))
        if ctx.owner_id is not None:
            stmt = stmt.where(AgentProfile.owner_id == ctx.owner_id)
        if not include_disabled:
            stmt = stmt.where(AgentProfile.enabled == True)  # noqa: E712
        rows = (
            await session.execute(
                stmt.order_by(AgentProfile.is_default.desc(), AgentProfile.created_at)
            )
        ).scalars().all()
    items: list[dict[str, Any]] = []
    needle = (keyword or "").strip().lower()
    group = (group_name or "").strip()
    for profile in rows:
        if not ctx.agent_allowed(profile.id):
            continue
        if group and (profile.group_name or "") != group:
            continue
        if needle:
            haystack = " ".join(
                [
                    profile.name or "",
                    profile.tagline or "",
                    profile.description or "",
                    profile.group_name or "",
                ]
            ).lower()
            if needle not in haystack:
                continue
        items.append(_agent_view(profile))
    return {"total": len(items), "items": items}


async def _resolve_agent_row(
    session: AsyncSession,
    ctx: McpCallContext,
    ref: str | None,
) -> AgentProfile:
    if ref:
        profile = await session.get(AgentProfile, ref)
        if (
            profile is not None
            and profile.deleted_at is None
            and profile.enabled
            and _owner_matches(ctx, profile.owner_id)
            and ctx.agent_allowed(profile.id)
        ):
            return profile
        stmt = select(AgentProfile).where(
            AgentProfile.deleted_at.is_(None),
            AgentProfile.enabled == True,  # noqa: E712
            AgentProfile.name == ref,
        )
        if ctx.owner_id is not None:
            stmt = stmt.where(AgentProfile.owner_id == ctx.owner_id)
        rows = [
            row
            for row in (await session.execute(stmt)).scalars().all()
            if ctx.agent_allowed(row.id)
        ]
        if len(rows) == 1:
            return rows[0]
        if len(rows) > 1:
            raise ToolError(f"存在多个同名智能体「{ref}」，请改用智能体 id 指定")
        raise ToolError(f"找不到可用的智能体：{ref}（可能不存在、已停用或不在当前令牌白名单内）")
    profile = await pick_default_profile(session, ctx.owner_id)
    if profile is None or not ctx.agent_allowed(profile.id):
        raise ToolError("没有可用的默认智能体，请显式传入 agent（智能体 id 或唯一名称）")
    return profile


async def _load_owned_conversation(
    session: AsyncSession,
    ctx: McpCallContext,
    conversation_id: str,
) -> Conversation:
    conversation = await session.get(Conversation, conversation_id)
    if conversation is None or not _owner_matches(ctx, conversation.owner_id):
        raise ToolError("对话不存在或无权访问")
    if not ctx.agent_allowed(conversation.agent_profile_id):
        raise ToolError("这条对话绑定的智能体不在当前 MCP 令牌的白名单内")
    return conversation


async def start_agent_turn(
    ctx: McpCallContext,
    *,
    agent: str | None,
    prompt: str,
    conversation_id: str | None = None,
    title: str | None = None,
    enable_trace: bool = False,
) -> AgentTurnHandle:
    """准备并启动一轮对话运行（立即返回异步句柄，运行与 HTTP 连接解耦）。"""
    async with SessionLocal() as session:
        if conversation_id:
            conversation = await _load_owned_conversation(session, ctx, conversation_id)
            profile = await session.get(AgentProfile, conversation.agent_profile_id)
            if profile is None:
                raise ToolError("这条对话绑定的智能体已不存在")
            if agent:
                requested = await _resolve_agent_row(session, ctx, agent)
                if requested.id != profile.id:
                    raise ToolError(
                        "指定的智能体与这条对话绑定的智能体不一致；"
                        "续接已有对话时请省略 agent，或新建一条对话"
                    )
            else:
                if not ctx.agent_allowed(profile.id):
                    raise ToolError("这条对话绑定的智能体不在当前 MCP 令牌的白名单内")
        else:
            profile = await _resolve_agent_row(session, ctx, agent)
            conversation = new_conversation(profile, title, None)
            conversation.owner_id = ctx.owner_id
            session.add(conversation)
            # 只 flush，不提交：交给 prepare_run 内的统一提交；准备失败时整个事务回滚，
            # 不残留一条没有用户消息的空对话（AGENTS.md §1.1）。
            await session.flush()
        try:
            prepared = await prepare_run(
                session,
                conversation.id,
                SendMessage(content=prompt),
                trace_enabled=enable_trace,
                scenario=McpScenario.EXTERNAL_MCP,
                owner_id=conversation.owner_id,
            )
        except ConfigurationError as exc:
            raise ToolError(str(exc)) from None
        try:
            start_run(prepared)
        except BaseException as exc:
            await abort_prepared(
                prepared, cancelled=isinstance(exc, asyncio.CancelledError)
            )
            raise
        if prepared.title_pending:
            titles.schedule(
                prepared.conversation.id,
                prepared.conversation.title,
                prepared.user_message.content,
            )
        return AgentTurnHandle(
            run_id=prepared.run.id,
            conversation_id=prepared.conversation.id,
            assistant_message_id=prepared.assistant_message.id,
            active_run=prepared.run,
        )


async def wait_for_run(
    run: Any,
    timeout_seconds: float,
    *,
    on_event: Any = None,
    cancel_event: asyncio.Event | None = None,
) -> bool:
    """等待运行结束；超时或被客户端取消等待时返回 False（绝不取消底层运行）。"""
    if timeout_seconds <= 0:
        return bool(getattr(run, "ended", False))
    deadline = time.monotonic() + timeout_seconds
    cursor = 0
    while True:
        events = getattr(run, "events", [])
        while cursor < len(events):
            event = events[cursor]
            cursor += 1
            if on_event is not None:
                try:
                    on_event(event)
                except Exception:  # noqa: BLE001 - 进度回调失败不能影响等待
                    logger.debug("外部 MCP 进度回调失败", exc_info=True)
        if getattr(run, "ended", False):
            return True
        if cancel_event is not None and cancel_event.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        changed = run.changed
        changed.clear()
        if cancel_event is None:
            try:
                await asyncio.wait_for(changed.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return False
            continue
        changed_task = asyncio.create_task(changed.wait())
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {changed_task, cancel_task},
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (changed_task, cancel_task):
                if not task.done():
                    task.cancel()
            for task in (changed_task, cancel_task):
                if task.done():
                    try:
                        task.result()
                    except (asyncio.CancelledError, Exception):
                        pass
        if not done:
            return False
        # ended 与 cancel 同 tick 触发时优先把剩余事件消费完，避免把已完成误判为 running。
        if getattr(run, "ended", False):
            continue
        if cancel_task in done and cancel_task.done() and not cancel_task.cancelled():
            try:
                if cancel_task.result():
                    return False
            except Exception:  # noqa: BLE001
                pass


async def cancel_run(
    ctx: McpCallContext,
    *,
    run_id: str | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    async with SessionLocal() as session:
        if run_id:
            active = run_manager.registry.get(run_id)
            if active is not None:
                if not _owner_matches(ctx, active.owner_id):
                    raise ToolError("运行任务不存在或无权访问")
                conversation = await session.get(Conversation, active.conversation_id)
                if (
                    conversation is None
                    or not _owner_matches(ctx, conversation.owner_id)
                    or not ctx.agent_allowed(conversation.agent_profile_id)
                ):
                    raise ToolError("运行任务不存在或无权访问")
                cancelled = run_manager.registry.cancel(run_id)
                return {
                    "ok": True,
                    "run_id": run_id,
                    "status": "cancelling" if cancelled else "already_finished",
                }
            message = (
                await session.execute(
                    select(Message).where(
                        Message.run_id == run_id, Message.role == "assistant"
                    )
                )
            ).scalars().first()
            if message is not None:
                conversation = await session.get(Conversation, message.conversation_id)
                if (
                    conversation is not None
                    and _owner_matches(ctx, conversation.owner_id)
                    and ctx.agent_allowed(conversation.agent_profile_id)
                ):
                    return {"ok": True, "run_id": run_id, "status": "already_finished"}
            raise ToolError("运行任务不存在或无权访问")
        if conversation_id:
            conversation = await _load_owned_conversation(session, ctx, conversation_id)
            active = run_manager.registry.active_for(conversation.id)
            if active is not None:
                cancelled = run_manager.registry.cancel(active.id)
                return {
                    "ok": True,
                    "run_id": active.id,
                    "status": "cancelling" if cancelled else "already_finished",
                }
            message = (
                await session.execute(
                    select(Message)
                    .where(
                        Message.conversation_id == conversation.id,
                        Message.role == "assistant",
                    )
                    .order_by(Message.created_at.desc())
                    .limit(1)
                )
            ).scalars().first()
            return {
                "ok": True,
                "run_id": (message.run_id if message else None) or "",
                "status": "already_finished",
            }
    raise ToolError("请提供 run_id 或 conversation_id")


async def _load_run_source(
    session: AsyncSession,
    ctx: McpCallContext,
    run_id: str,
) -> RunSource | None:
    active = run_manager.registry.get(run_id)
    if active is not None:
        if not _owner_matches(ctx, active.owner_id):
            return None
        conversation = await session.get(Conversation, active.conversation_id)
        if (
            conversation is None
            or not _owner_matches(ctx, conversation.owner_id)
            or not ctx.agent_allowed(conversation.agent_profile_id)
        ):
            return None
        if active.agent_profile_id and not ctx.agent_allowed(active.agent_profile_id):
            return None
        profile = await session.get(AgentProfile, conversation.agent_profile_id)
        message = (
            await session.get(Message, active.assistant_message_id)
            if active.assistant_message_id
            else None
        )
        if message is None:
            message = (
                await session.execute(
                    select(Message).where(
                        Message.run_id == run_id, Message.role == "assistant"
                    )
                )
            ).scalars().first()
        card = await task_card_service.load_card(session, conversation.id)
        return RunSource(
            mode="live",
            run_id=run_id,
            active_run=active,
            conversation=conversation,
            profile=profile,
            message=message,
            task_card=task_card_service.public_card(card) if card is not None else None,
        )
    message = (
        await session.execute(
            select(Message).where(Message.run_id == run_id, Message.role == "assistant")
        )
    ).scalars().first()
    if message is None:
        return None
    conversation = await session.get(Conversation, message.conversation_id)
    if (
        conversation is None
        or not _owner_matches(ctx, conversation.owner_id)
        or not ctx.agent_allowed(conversation.agent_profile_id)
    ):
        return None
    if message.agent_profile_id and not ctx.agent_allowed(message.agent_profile_id):
        return None
    profile = await session.get(AgentProfile, conversation.agent_profile_id)
    card = await task_card_service.load_card(session, conversation.id)
    return RunSource(
        mode="persisted",
        run_id=run_id,
        active_run=None,
        conversation=conversation,
        profile=profile,
        message=message,
        task_card=task_card_service.public_card(card) if card is not None else None,
    )


async def load_run_source(ctx: McpCallContext, run_id: str) -> RunSource | None:
    async with SessionLocal() as session:
        return await _load_run_source(session, ctx, run_id)


async def list_conversations(
    ctx: McpCallContext,
    *,
    agent_id: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    async with SessionLocal() as session:
        stmt = select(Conversation)
        if ctx.owner_id is not None:
            stmt = stmt.where(Conversation.owner_id == ctx.owner_id)
        if ctx.allowed_agent_ids:
            stmt = stmt.where(
                Conversation.agent_profile_id.in_(list(ctx.allowed_agent_ids))
            )
        if agent_id:
            stmt = stmt.where(Conversation.agent_profile_id == agent_id)
        rows = (
            await session.execute(
                stmt.order_by(Conversation.updated_at.desc()).offset(offset).limit(limit)
            )
        ).scalars().all()
        items: list[dict[str, Any]] = []
        for conversation in rows:
            profile = await session.get(AgentProfile, conversation.agent_profile_id)
            latest = (
                await session.execute(
                    select(
                        Message.id,
                        Message.role,
                        Message.status,
                        Message.run_id,
                        Message.error,
                        Message.created_at,
                    )
                    .where(Message.conversation_id == conversation.id)
                    .order_by(Message.created_at.desc())
                    .limit(1)
                )
            ).first()
            items.append(
                {
                    "id": conversation.id,
                    "title": conversation.title,
                    "agent_id": conversation.agent_profile_id,
                    "agent_name": profile.name if profile else None,
                    "archived": bool(conversation.archived),
                    "created_at": conversation.created_at.isoformat()
                    if conversation.created_at
                    else None,
                    "updated_at": conversation.updated_at.isoformat()
                    if conversation.updated_at
                    else None,
                    "latest_message": (
                        {
                            "message_id": latest.id,
                            "role": latest.role,
                            "status": latest.status,
                            "run_id": latest.run_id,
                            "error": latest.error,
                            "created_at": latest.created_at.isoformat()
                            if latest.created_at
                            else None,
                        }
                        if latest is not None
                        else None
                    ),
                }
            )
    return {"items": items, "limit": limit, "offset": offset}


def _tool_stats(parts: list[dict[str, Any]] | None) -> dict[str, Any]:
    total = 0
    failed = 0
    names: list[str] = []
    for part in parts or []:
        kind = part.get("kind")
        if kind == "tool_call":
            total += 1
            name = part.get("name")
            if name and name not in names:
                names.append(str(name))
        elif kind == "tool_result" and part.get("is_error"):
            failed += 1
    return {"tool_calls_total": total, "tool_calls_failed": failed, "tool_names": names}


async def get_conversation(
    ctx: McpCallContext,
    *,
    conversation_id: str,
    limit: int = 20,
    include_tool_summary: bool = False,
) -> dict[str, Any]:
    async with SessionLocal() as session:
        conversation = await _load_owned_conversation(session, ctx, conversation_id)
        profile = await session.get(AgentProfile, conversation.agent_profile_id)
        rows = (
            await session.execute(
                select(Message)
                .where(Message.conversation_id == conversation.id)
                .order_by(Message.created_at.desc())
                .limit(max(0, limit))
            )
        ).scalars().all()
        rows = list(reversed(rows))
        messages: list[dict[str, Any]] = []
        for message in rows:
            stats = _tool_stats(message.parts)
            content = message.content or ""
            truncated = len(content) > 4000
            item: dict[str, Any] = {
                "message_id": message.id,
                "run_id": message.run_id,
                "role": message.role,
                "status": message.status,
                "error": message.error,
                "created_at": message.created_at.isoformat() if message.created_at else None,
                "content": content[:4000],
                "truncated": truncated,
                "tool_calls_total": stats["tool_calls_total"],
                "tool_calls_failed": stats["tool_calls_failed"],
            }
            if include_tool_summary:
                item["tool_names"] = stats["tool_names"]
            messages.append(item)
        card = await task_card_service.load_card(session, conversation.id)
        return {
            "conversation": {
                "id": conversation.id,
                "title": conversation.title,
                "agent_id": conversation.agent_profile_id,
                "agent_name": profile.name if profile else None,
                "archived": bool(conversation.archived),
                "created_at": conversation.created_at.isoformat()
                if conversation.created_at
                else None,
                "updated_at": conversation.updated_at.isoformat()
                if conversation.updated_at
                else None,
            },
            "messages": messages,
            "task_card": task_card_service.public_card(card) if card is not None else None,
        }


def _workspace_root(conversation: Conversation) -> Path:
    try:
        return Path(resolve_workspace(conversation)).resolve()
    except ConfigurationError as exc:
        raise ToolError(str(exc)) from None


def _reject_hidden_or_traversal(relative: str) -> str:
    text = (relative or "").replace("\\", "/").strip()
    text = text.lstrip("/") if text.startswith("/") else text
    if not text or text == ".":
        return ""
    parts = Path(text).parts
    for part in parts:
        if part in ("..", "") or part.startswith("."):
            raise ToolError("路径不合法：不能访问隐藏文件 / 目录，也不能使用 .. 越界")
    return Path(*parts).as_posix()


def _resolve_workspace_target(root: Path, relative: str, *, allow_dir: bool) -> Path:
    clean = _reject_hidden_or_traversal(relative)
    candidate = (root / clean).resolve()
    if not candidate.is_relative_to(root):
        raise ToolError("路径越界：只能访问该对话工作目录内的文件")
    try:
        rel_parts = candidate.relative_to(root).parts
    except ValueError:
        raise ToolError("路径越界：只能访问该对话工作目录内的文件") from None
    if any(part.startswith(".") for part in rel_parts):
        raise ToolError("路径不合法：不能访问隐藏文件 / 目录")
    if candidate.is_dir() and not allow_dir:
        raise ToolError("目标是一个目录，不是文件")
    if not candidate.exists():
        raise ToolError(f"文件不存在：{clean or relative}")
    return candidate


async def list_workspace_files(
    ctx: McpCallContext,
    *,
    conversation_id: str,
    subdir: str = "",
    max_entries: int = 100,
) -> dict[str, Any]:
    async with SessionLocal() as session:
        conversation = await _load_owned_conversation(session, ctx, conversation_id)
        root = _workspace_root(conversation)
        directory = _resolve_workspace_target(root, subdir, allow_dir=True)
        if not directory.is_dir():
            raise ToolError(f"子目录不存在：{subdir}")
        items: list[dict[str, Any]] = []
        try:
            entries = sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError as exc:
            raise ToolError(f"读取工作目录失败：{exc}") from None
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                resolved = entry.resolve()
            except (OSError, RuntimeError):
                continue
            if not resolved.is_relative_to(root):
                continue
            if any(part.startswith(".") for part in resolved.relative_to(root).parts):
                continue
            try:
                stat = resolved.stat()
            except OSError:
                continue
            items.append(
                {
                    "path": resolved.relative_to(root).as_posix(),
                    "name": entry.name,
                    "is_dir": resolved.is_dir(),
                    "size": stat.st_size,
                    "modified_at": datetime.fromtimestamp(
                        stat.st_mtime, tz=timezone.utc
                    ).isoformat(),
                }
            )
            if len(items) >= max_entries:
                break
        return {
            "conversation_id": conversation.id,
            "subdir": _reject_hidden_or_traversal(subdir),
            "items": items,
            "truncated": len(entries) > len(items),
        }


def _read_workspace_file_blocks(
    target: Path,
    *,
    start: int,
    need: int,
    mime: str,
) -> tuple[int, bool, str, int]:
    """同步读取工作目录文件（由调用方放进线程执行，避免大文件扫描阻塞事件循环）。"""
    size = target.stat().st_size
    with target.open("rb") as handle:
        head = handle.read(4096)
        is_binary = (
            b"\x00" in head
            or mime.startswith(("image/", "audio/", "video/"))
            or mime
            in ("application/octet-stream", "application/pdf", "application/zip")
        )
        if is_binary:
            return size, True, "", 0
        handle.seek(0)
        collected: list[str] = []
        collected_len = 0
        total = 0
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        def consume(text: str) -> None:
            nonlocal total, collected_len
            if not text:
                return
            seg_start = total
            total += len(text)
            remaining = need - collected_len
            if total <= start or remaining <= 0:
                return
            begin = max(0, start - seg_start)
            piece = text[begin : begin + remaining]
            if piece:
                collected.append(piece)
                collected_len += len(piece)

        while True:
            block = handle.read(64 * 1024)
            if not block:
                break
            consume(decoder.decode(block, final=False))
        consume(decoder.decode(b"", final=True))
    return size, False, "".join(collected), total


async def read_workspace_file(
    ctx: McpCallContext,
    *,
    conversation_id: str,
    path: str,
    offset: int = 0,
    limit: int = 12000,
) -> dict[str, Any]:
    async with SessionLocal() as session:
        conversation = await _load_owned_conversation(session, ctx, conversation_id)
        root = _workspace_root(conversation)
        target = _resolve_workspace_target(root, path, allow_dir=False)
        if not target.is_file():
            raise ToolError("目标不是文件")
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        rel = target.relative_to(root).as_posix()
        start = max(0, offset)
        need = max(1, limit)
        try:
            size, is_binary, chunk, total = await asyncio.to_thread(
                _read_workspace_file_blocks,
                target,
                start=start,
                need=need,
                mime=mime,
            )
        except OSError as exc:
            raise ToolError(f"读取文件失败：{exc}") from None
        if is_binary:
            return {
                "conversation_id": conversation.id,
                "path": rel,
                "mime": mime,
                "bytes": size,
                "binary": True,
                "content": None,
                "note": "二进制文件不返回正文",
            }
        return {
            "conversation_id": conversation.id,
            "path": rel,
            "mime": mime,
            "bytes": size,
            "binary": False,
            "content": chunk,
            "offset": start,
            "returned_chars": len(chunk),
            "total_chars": total,
            "has_more": start + len(chunk) < total,
        }


def _clip_payload(payload: Any, max_chars: int = 6000) -> Any:
    if payload is None:
        return None
    try:
        text = json.dumps(payload, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        return {"truncated": True, "preview": str(payload)[:max_chars]}
    if len(text) <= max_chars:
        return payload
    return {"truncated": True, "preview": text[:max_chars]}


async def get_run_trace(
    ctx: McpCallContext,
    *,
    run_id: str,
    after_seq: int = 0,
    types: list[str] | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    async with SessionLocal() as session:
        source = await _load_run_source(session, ctx, run_id)
        if source is None:
            raise ToolError("运行任务不存在或无权访问")
        conversation_id = source.conversation.id
        stmt = select(TraceEvent).where(
            TraceEvent.conversation_id == conversation_id,
            TraceEvent.run_id == run_id,
            TraceEvent.seq > after_seq,
        )
        if types:
            stmt = stmt.where(TraceEvent.type.in_(types))
        rows = (
            await session.execute(stmt.order_by(TraceEvent.seq).limit(limit + 1))
        ).scalars().all()
        has_more = len(rows) > limit
        rows = rows[:limit]
        if not rows:
            exists = (
                await session.execute(
                    select(TraceEvent.id)
                    .where(
                        TraceEvent.conversation_id == conversation_id,
                        TraceEvent.run_id == run_id,
                    )
                    .limit(1)
                )
            ).first()
            if exists is None:
                return {
                    "run_id": run_id,
                    "items": [],
                    "has_more": False,
                    "note": (
                        "该运行未开启调试轨迹，如需排查模型原始报文请在调用 "
                        "coda_chat 时传 enable_trace=true"
                    ),
                }
        items = [
            {
                "id": row.id,
                "seq": row.seq,
                "timestamp": row.created_at.isoformat() if row.created_at else None,
                "type": row.type,
                "payload": _clip_payload(row.payload or {}),
                "duration_ms": row.duration_ms,
                "error": row.error,
                "truncated": bool(row.truncated),
                "bytes": row.bytes,
            }
            for row in rows
        ]
        return {
            "run_id": run_id,
            "items": items,
            "has_more": has_more,
            "next_after_seq": rows[-1].seq if has_more and rows else None,
        }


# --- 协作域桥接 -----------------------------------------------------------------


async def _load_owned_team(
    session: AsyncSession,
    ctx: McpCallContext,
    ref: str,
) -> CollabTeam:
    team = await session.get(CollabTeam, ref)
    if team is None:
        stmt = select(CollabTeam).where(CollabTeam.name == ref)
        if ctx.owner_id is not None:
            stmt = stmt.where(CollabTeam.owner_id == ctx.owner_id)
        rows = (await session.execute(stmt)).scalars().all()
        if len(rows) > 1:
            raise ToolError(f"存在多个同名协作组「{ref}」，请改用协作组 id 指定")
        team = rows[0] if rows else None
    if team is None or not _owner_matches(ctx, team.owner_id):
        raise ToolError(f"协作组不存在或无权访问：{ref}")
    if not ctx.team_allowed(team.id):
        raise ToolError("该协作组不在当前 MCP 令牌的白名单内")
    return team


async def _load_owned_collab_run(
    session: AsyncSession,
    ctx: McpCallContext,
    run_id: str,
) -> CollabRun:
    run = await session.get(CollabRun, run_id)
    if run is None or not _owner_matches(ctx, run.owner_id):
        raise ToolError("协作运行不存在或无权访问")
    if not ctx.team_allowed(run.team_id):
        raise ToolError("该协作组不在当前 MCP 令牌的白名单内")
    return run


async def _drive_collab_turn(run_id: str, prepared: Any) -> AsyncIterator[dict[str, Any]]:
    async with SessionLocal() as session:
        run = await session.get(CollabRun, run_id)
        if run is not None:
            prepared.run = run
        async for event in collab_engine.consume_turn(session, prepared):
            yield event.to_dict()


async def list_teams(ctx: McpCallContext) -> dict[str, Any]:
    async with SessionLocal() as session:
        stmt = select(CollabTeam).order_by(CollabTeam.updated_at.desc())
        if ctx.owner_id is not None:
            stmt = stmt.where(CollabTeam.owner_id == ctx.owner_id)
        rows = (await session.execute(stmt)).scalars().all()
    items: list[dict[str, Any]] = []
    for team in rows:
        if not ctx.team_allowed(team.id):
            continue
        try:
            graph = collab_graph.from_storable(team.graph)
            node_count = len(graph.nodes)
        except ValueError:
            node_count = 0
        try:
            budget = collab_graph.budget_from_storable(team.budget).model_dump(mode="json")
        except ValueError:
            budget = {}
        items.append(
            {
                "id": team.id,
                "name": team.name,
                "description": team.description,
                "entry_key": team.entry_key,
                "node_count": node_count,
                "budget": budget,
                "created_at": team.created_at.isoformat() if team.created_at else None,
                "updated_at": team.updated_at.isoformat() if team.updated_at else None,
            }
        )
    return {"total": len(items), "items": items}


async def start_collab(
    ctx: McpCallContext,
    *,
    team: str,
    goal: str,
    title: str | None = None,
) -> CollabStartHandle:
    async with SessionLocal() as session:
        team_row = await _load_owned_team(session, ctx, team)
        try:
            graph = collab_graph.from_storable(team_row.graph)
        except ValueError as exc:
            raise ToolError(f"编排图无法解析：{exc}") from None
        if not graph.nodes:
            raise ToolError("这个协作组还没有可运行的编排图，请先在画布上配置节点")
        for node in graph.nodes:
            profile = await session.get(AgentProfile, node.agent_profile_id)
            if profile is None or profile.deleted_at is not None:
                raise ToolError(f"节点「{node.label or node.key}」绑定的智能体不存在")
            if ctx.owner_id is not None and profile.owner_id != ctx.owner_id:
                raise ToolError(
                    f"节点「{node.label or node.key}」引用了不属于当前账号的智能体，拒绝启动"
                )
        run = await collab_store.create_run(
            session,
            RunCreate(team_id=team_row.id, title=title or None),
            owner_id=ctx.owner_id,
        )
        try:
            prepared = await collab_engine.prepare_turn(session, run.id, goal)
        except collab_engine.TurnError as exc:
            try:
                await collab_store.delete_run(session, run.id)
            except Exception:  # noqa: BLE001 - 清理失败不能掩盖原始错误
                logger.warning("清理未启动的协作运行失败", exc_info=True)
            raise ToolError(str(exc)) from None
        collab_bus.bus.start(run.id, lambda: _drive_collab_turn(run.id, prepared))
        return CollabStartHandle(
            collab_run_id=run.id,
            team_id=team_row.id,
            title=run.title,
        )


async def watch_collab_run(run_id: str) -> AsyncIterator[dict[str, Any]]:
    async for event in collab_bus.bus.subscribe(run_id):
        yield event


async def get_collab_summary(ctx: McpCallContext, collab_run_id: str) -> dict[str, Any]:
    async with SessionLocal() as session:
        run = await _load_owned_collab_run(session, ctx, collab_run_id)
        team = await session.get(CollabTeam, run.team_id)
        tickets = (
            await session.execute(
                select(CollabTicket)
                .where(CollabTicket.run_id == run.id)
                .order_by(CollabTicket.created_at, CollabTicket.id)
            )
        ).scalars().all()
        pending_question = None
        for ticket in reversed(tickets):
            if ticket.state == "blocked" and (ticket.result or {}).get("question"):
                pending_question = {
                    "ticket_id": ticket.id,
                    "title": ticket.title,
                    "question": (ticket.result or {}).get("question"),
                    "options": (ticket.result or {}).get("options") or [],
                }
                break
        active_steps = (
            await session.execute(
                select(
                    CollabStep.id,
                    CollabStep.ticket_id,
                    CollabStep.role_key,
                    CollabStep.sequence,
                    CollabStep.duty,
                ).where(CollabStep.run_id == run.id, CollabStep.status == "streaming")
            )
        ).all()
        try:
            budget = collab_graph.budget_from_storable(run.budget).model_dump(mode="json")
        except ValueError:
            budget = {}
        return {
            "collab_run_id": run.id,
            "team_id": run.team_id,
            "team_name": team.name if team else None,
            "title": run.title,
            "goal": run.goal,
            "status": run.status,
            "entry_key": run.entry_key,
            "workspace_dir": run.workspace_dir,
            "steps_used": run.steps_used,
            "tickets_used": run.tickets_used,
            "budget": budget,
            "usage": run.usage or {},
            "error": run.error,
            "created_at": run.created_at.isoformat() if run.created_at else None,
            "updated_at": run.updated_at.isoformat() if run.updated_at else None,
            "tickets": [
                {
                    "id": ticket.id,
                    "parent_ticket_id": ticket.parent_ticket_id,
                    "title": ticket.title,
                    "holder_key": ticket.holder_key,
                    "to_agent_profile_id": ticket.to_agent_profile_id,
                    "state": ticket.state,
                    "round": ticket.round,
                    "max_rounds": ticket.max_rounds,
                    "verdict": ticket.verdict,
                    "review_comment": ticket.review_comment,
                    "escalation": ticket.escalation or {},
                    "created_at": ticket.created_at.isoformat()
                    if ticket.created_at
                    else None,
                    "updated_at": ticket.updated_at.isoformat()
                    if ticket.updated_at
                    else None,
                    "closed_at": ticket.closed_at.isoformat()
                    if ticket.closed_at
                    else None,
                }
                for ticket in tickets
            ],
            "pending_question": pending_question,
            "active_steps": [
                {
                    "step_id": row.id,
                    "ticket_id": row.ticket_id,
                    "role_key": row.role_key,
                    "sequence": row.sequence,
                    "duty": row.duty,
                }
                for row in active_steps
            ],
            "running": collab_bus.bus.is_running(run.id)
            or collab_execution.is_running(run.id),
        }


async def read_collab_timeline(
    ctx: McpCallContext,
    *,
    collab_run_id: str,
    after_sequence: int = 0,
    ticket_id: str | None = None,
    role_key: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    async with SessionLocal() as session:
        run = await _load_owned_collab_run(session, ctx, collab_run_id)
        stmt = select(
            CollabStep.id,
            CollabStep.ticket_id,
            CollabStep.agent_profile_id,
            CollabStep.role_key,
            CollabStep.duty,
            CollabStep.sequence,
            CollabStep.action,
            CollabStep.target_key,
            CollabStep.status,
            CollabStep.content,
            CollabStep.gist,
            CollabStep.error,
            CollabStep.started_at,
            CollabStep.finished_at,
        ).where(
            CollabStep.run_id == run.id,
            CollabStep.sequence > after_sequence,
        )
        if ticket_id:
            stmt = stmt.where(CollabStep.ticket_id == ticket_id)
        if role_key:
            stmt = stmt.where(CollabStep.role_key == role_key)
        rows = (
            await session.execute(stmt.order_by(CollabStep.sequence).limit(limit + 1))
        ).all()
        has_more = len(rows) > limit
        rows = rows[:limit]
        ids = [row.id for row in rows]
        parts_rows = (
            await session.execute(
                select(CollabStep.id, CollabStep.parts).where(CollabStep.id.in_(ids))
            )
        ).all()
        stats = {
            row_id: _tool_stats(parts or [])
            for row_id, parts in parts_rows
        }
        profile_ids = {row.agent_profile_id for row in rows if row.agent_profile_id}
        profiles = {
            row.id: row
            for row in (
                await session.execute(
                    select(AgentProfile).where(AgentProfile.id.in_(profile_ids))
                )
            ).scalars().all()
        }
        items = []
        for row in rows:
            profile = profiles.get(row.agent_profile_id or "")
            tool_stats = stats.get(row.id, {"tool_calls_total": 0, "tool_calls_failed": 0})
            content = row.content or ""
            items.append(
                {
                    "step_id": row.id,
                    "sequence": row.sequence,
                    "ticket_id": row.ticket_id,
                    "role_key": row.role_key,
                    "profile_name": profile.name if profile else None,
                    "duty": row.duty,
                    "action": row.action,
                    "target_key": row.target_key,
                    "status": row.status,
                    "gist": row.gist,
                    "content_preview": content[:500],
                    "error": row.error,
                    "tool_calls_total": tool_stats["tool_calls_total"],
                    "tool_calls_failed": tool_stats["tool_calls_failed"],
                    "started_at": row.started_at.isoformat() if row.started_at else None,
                    "finished_at": row.finished_at.isoformat() if row.finished_at else None,
                }
            )
        return {
            "collab_run_id": run.id,
            "items": items,
            "has_more": has_more,
            "next_after_sequence": rows[-1].sequence if rows else after_sequence,
        }


async def load_collab_step(
    ctx: McpCallContext,
    *,
    collab_run_id: str,
    step_id: str,
) -> dict[str, Any]:
    async with SessionLocal() as session:
        run = await _load_owned_collab_run(session, ctx, collab_run_id)
        step = (
            await session.execute(
                select(CollabStep).where(
                    CollabStep.run_id == run.id, CollabStep.id == step_id
                )
            )
        ).scalars().first()
        if step is None:
            raise ToolError(f"找不到协作步骤：{step_id}")
        profile = (
            await session.get(AgentProfile, step.agent_profile_id)
            if step.agent_profile_id
            else None
        )
        return {
            "collab_run_id": run.id,
            "step_id": step.id,
            "ticket_id": step.ticket_id,
            "agent_profile_id": step.agent_profile_id,
            "profile_name": profile.name if profile else None,
            "role_key": step.role_key,
            "duty": step.duty,
            "sequence": step.sequence,
            "action": step.action,
            "target_key": step.target_key,
            "status": step.status,
            "content": step.content,
            "gist": step.gist,
            "parts": step.parts or [],
            "error": step.error,
            "usage": step.usage or {},
            "audit": step.audit or {},
            "started_at": step.started_at.isoformat() if step.started_at else None,
            "finished_at": step.finished_at.isoformat() if step.finished_at else None,
        }


async def reply_collab(
    ctx: McpCallContext,
    *,
    collab_run_id: str,
    message: str,
) -> CollabStartHandle:
    async with SessionLocal() as session:
        run = await _load_owned_collab_run(session, ctx, collab_run_id)
        if collab_bus.bus.is_running(run.id) or collab_execution.is_running(run.id):
            raise ToolError("这次协作正在推进中，请稍候或先取消")
        if collab_bus.chat_bus.is_running(run.id):
            raise ToolError("入口智能体正在回复上一条消息，请稍候")
        if collab_execution.is_chat_running(run.id):
            raise ToolError("入口智能体正在回复上一条消息，请稍候")
        try:
            prepared = await collab_engine.prepare_turn(session, run.id, message)
        except collab_engine.TurnError as exc:
            raise ToolError(str(exc)) from None
        collab_bus.bus.start(run.id, lambda: _drive_collab_turn(run.id, prepared))
        return CollabStartHandle(
            collab_run_id=run.id,
            team_id=run.team_id,
            title=run.title,
        )


async def cancel_collab(ctx: McpCallContext, collab_run_id: str) -> dict[str, Any]:
    from ..collab.bus import chat_bus

    async with SessionLocal() as session:
        run = await _load_owned_collab_run(session, ctx, collab_run_id)
        cancelled = collab_execution.cancel_run(run.id)
        cancelled = collab_bus.bus.cancel(run.id) or cancelled
        cancelled = chat_bus.cancel(run.id) or cancelled
        if run.status == "running":
            await collab_store.mark_interrupted(session, run.id, "已通过外部 MCP 停止")
        await collab_store.mark_chat_interrupted(session, run.id, "已通过外部 MCP 停止")
        await session.refresh(run)
        return {
            "ok": True,
            "collab_run_id": run.id,
            "status": run.status,
            "cancelled": bool(cancelled),
        }


__all__ = [
    "AgentTurnHandle",
    "CollabStartHandle",
    "RunSource",
    "cancel_collab",
    "cancel_run",
    "get_collab_summary",
    "get_conversation",
    "get_run_trace",
    "list_agents",
    "list_conversations",
    "list_teams",
    "list_workspace_files",
    "load_collab_step",
    "load_run_source",
    "read_collab_timeline",
    "read_workspace_file",
    "reply_collab",
    "start_agent_turn",
    "start_collab",
    "strip_task_card_text",
    "wait_for_run",
    "watch_collab_run",
]
