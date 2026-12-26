"""对外 MCP 的多智能体协作编排与观测工具。"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field

from .. import auth, bridge, observer
from ..auth import McpCallContext
from ..protocol import ToolError
from ..registry import register_tool

Channel = Literal["output", "thinking", "tools", "logs", "errors", "task_card"]

#: 保持协作槽位监听任务引用，避免被垃圾回收后漏释放并发槽位。
_watchers: set[asyncio.Task] = set()


class EmptyInput(BaseModel):
    pass


class StartCollabInput(BaseModel):
    team: str = Field(..., description="协作组 id 或唯一名称")
    goal: str = Field(..., min_length=1, max_length=100_000, description="交给协作组的目标")
    title: str | None = Field(default=None, max_length=200, description="本次协作标题（可选）")


class CollabRunInput(BaseModel):
    collab_run_id: str = Field(..., description="协作运行 id")


class ReadTimelineInput(BaseModel):
    collab_run_id: str = Field(..., description="协作运行 id")
    after_sequence: int = Field(default=0, ge=0, description="步骤序号游标")
    ticket_id: str | None = Field(default=None, description="只看某张工单的步骤")
    role_key: str | None = Field(default=None, description="只看某个岗位的步骤")
    limit: int = Field(default=30, ge=1, le=100)


class StepDetailInput(BaseModel):
    collab_run_id: str = Field(..., description="协作运行 id")
    step_id: str = Field(..., description="步骤 id")
    channels: list[Channel] = Field(
        default_factory=lambda: ["output", "tools", "logs", "errors"],
        description="要读取的观测通道",
    )
    only_errors: bool = Field(default=False, description="仅看错误与失败的工具返回")


class ReplyCollabInput(BaseModel):
    collab_run_id: str = Field(..., description="协作运行 id")
    message: str = Field(..., min_length=1, max_length=100_000, description="发给入口节点并恢复推进的回复")


def _watch_and_release(ctx: McpCallContext, slot_id: str, collab_run_id: str) -> None:
    async def runner() -> None:
        try:
            async for _event in bridge.watch_collab_run(collab_run_id):
                pass
        finally:
            auth.release_slot(ctx, slot_id)

    task = asyncio.create_task(runner())
    _watchers.add(task)
    task.add_done_callback(_watchers.discard)


def _acquire_slot(ctx: McpCallContext) -> str:
    slot_id = uuid.uuid4().hex
    if not auth.try_acquire_slot(ctx, slot_id):
        raise ToolError(
            f"当前 MCP 令牌的并发运行数已达上限（{ctx.max_concurrent_runs}），"
            "请等待已有任务完成后重试"
        )
    return slot_id


@register_tool(
    "coda_list_teams",
    "列出当前令牌可见（归属与白名单校验）的协作组。",
    EmptyInput,
    ("collab",),
)
async def coda_list_teams(ctx: McpCallContext, _args: EmptyInput) -> dict[str, Any]:
    return await bridge.list_teams(ctx)


@register_tool(
    "coda_start_collab",
    "创建一个协作运行并后台推进，立即返回 collab_run_id；用 coda_get_collab_summary 跟踪进度。",
    StartCollabInput,
    ("collab",),
)
async def coda_start_collab(ctx: McpCallContext, args: StartCollabInput) -> dict[str, Any]:
    slot_id = _acquire_slot(ctx)
    try:
        handle = await bridge.start_collab(
            ctx, team=args.team, goal=args.goal, title=args.title
        )
    except Exception:
        auth.release_slot(ctx, slot_id)
        raise
    _watch_and_release(ctx, slot_id, handle.collab_run_id)
    return {
        "collab_run_id": handle.collab_run_id,
        "team_id": handle.team_id,
        "title": handle.title,
        "status": "running",
        "next_step": (
            "请用 coda_get_collab_summary 查看工单状态，用 coda_read_collab_timeline "
            "增量读取时间线；若入口节点提问（waiting_user）请用 coda_reply_collab 回复。"
        ),
    }


@register_tool(
    "coda_get_collab_summary",
    "读取协作运行状态、预算消耗、工单树摘要、入口节点提问与当前活跃步骤。",
    CollabRunInput,
    ("collab",),
)
async def coda_get_collab_summary(ctx: McpCallContext, args: CollabRunInput) -> dict[str, Any]:
    return await bridge.get_collab_summary(ctx, args.collab_run_id)


@register_tool(
    "coda_read_collab_timeline",
    "按步骤序号游标增量读取协作时间线（每步摘要、工具统计与正文预览）。",
    ReadTimelineInput,
    ("collab",),
)
async def coda_read_collab_timeline(
    ctx: McpCallContext, args: ReadTimelineInput
) -> dict[str, Any]:
    return await bridge.read_collab_timeline(
        ctx,
        collab_run_id=args.collab_run_id,
        after_sequence=args.after_sequence,
        ticket_id=args.ticket_id,
        role_key=args.role_key,
        limit=args.limit,
    )


@register_tool(
    "coda_get_collab_step_detail",
    "下钻查看协作中某一个步骤的智能体输出、工具调用、报错与日志（复用统一观测投影）。",
    StepDetailInput,
    ("collab",),
)
async def coda_get_collab_step_detail(
    ctx: McpCallContext, args: StepDetailInput
) -> dict[str, Any]:
    step = await bridge.load_collab_step(
        ctx, collab_run_id=args.collab_run_id, step_id=args.step_id
    )
    entries = observer.project_parts(
        step.get("parts"),
        step.get("content"),
        step.get("error"),
    )
    filtered = observer.filter_entries(
        entries, channels=args.channels, only_errors=args.only_errors
    )
    status = "running" if step.get("status") == "streaming" else "complete"
    tool_views = observer.project_tool_calls(entries, status)
    return {
        "collab_run_id": step["collab_run_id"],
        "step": {
            "step_id": step["step_id"],
            "ticket_id": step["ticket_id"],
            "agent_profile_id": step["agent_profile_id"],
            "profile_name": step["profile_name"],
            "role_key": step["role_key"],
            "duty": step["duty"],
            "sequence": step["sequence"],
            "action": step["action"],
            "target_key": step["target_key"],
            "status": step["status"],
            "content": step["content"],
            "gist": step["gist"],
            "error": step["error"],
            "usage": step["usage"],
            "started_at": step["started_at"],
            "finished_at": step["finished_at"],
        },
        "entries": [observer.entry_public(entry, "full") for entry in filtered],
        "tool_calls": [
            {
                "index": view.index,
                "call_id": view.call_id,
                "name": view.name,
                "status": view.status,
                "duration_ms": view.duration_ms,
                "is_error": view.is_error,
                "output_bytes": view.output_bytes,
            }
            for view in tool_views
        ],
    }


@register_tool(
    "coda_reply_collab",
    "向协作运行入口节点发送回复并恢复推进（用于回答提问或补充要求）。",
    ReplyCollabInput,
    ("collab",),
)
async def coda_reply_collab(ctx: McpCallContext, args: ReplyCollabInput) -> dict[str, Any]:
    slot_id = _acquire_slot(ctx)
    try:
        handle = await bridge.reply_collab(
            ctx, collab_run_id=args.collab_run_id, message=args.message
        )
    except Exception:
        auth.release_slot(ctx, slot_id)
        raise
    _watch_and_release(ctx, slot_id, handle.collab_run_id)
    return {
        "collab_run_id": handle.collab_run_id,
        "status": "running",
        "message": "已发送给入口节点并开始推进，请用 coda_get_collab_summary 跟踪进度",
    }


@register_tool(
    "coda_cancel_collab",
    "取消一次正在运行的协作（中断后台推进并收尾残留步骤，不删除历史）。",
    CollabRunInput,
    ("collab",),
)
async def coda_cancel_collab(ctx: McpCallContext, args: CollabRunInput) -> dict[str, Any]:
    return await bridge.cancel_collab(ctx, args.collab_run_id)
