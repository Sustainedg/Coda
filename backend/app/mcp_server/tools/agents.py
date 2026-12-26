"""对外 MCP 的智能体与执行工具：列智能体、同步 / 异步对话、取消运行。"""
from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from typing import Any

from pydantic import BaseModel, Field, model_validator

from .. import auth, bridge, observer
from ..auth import McpCallContext
from ..protocol import ToolError
from ..registry import register_tool


class ListAgentsInput(BaseModel):
    keyword: str | None = Field(default=None, description="按名称 / 简介 / 分组模糊筛选")
    group_name: str | None = Field(default=None, description="按分组精确筛选")
    include_disabled: bool = Field(default=False, description="是否包含已停用的智能体")


class ChatInput(BaseModel):
    agent: str | None = Field(
        default=None,
        description="智能体 id 或唯一名称；续接已有 conversation_id 时可省略；新建对话时省略则用默认智能体",
    )
    prompt: str = Field(..., min_length=1, max_length=100_000, description="发给智能体的任务或问题")
    conversation_id: str | None = Field(
        default=None, description="续接已有对话时传入；留空则自动新建一条对话"
    )
    title: str | None = Field(default=None, max_length=120, description="新建对话时的标题（可选）")
    wait_seconds: int = Field(
        default=45,
        ge=0,
        le=180,
        description=(
            "同步等待秒数：0=立即异步返回 run_id；>0 则在时限内等待完成，"
            "超时不取消任务并返回 running 句柄"
        ),
    )
    enable_trace: bool = Field(
        default=False,
        description="是否开启深度调试轨迹采集（需令牌拥有 trace_ro 权限）",
    )


class CancelRunInput(BaseModel):
    run_id: str | None = Field(default=None, description="要取消的运行 id")
    conversation_id: str | None = Field(
        default=None, description="要取消正在运行的那条对话（与 run_id 二选一）"
    )

    @model_validator(mode="after")
    def _require_one(self) -> "CancelRunInput":
        if bool(self.run_id) == bool(self.conversation_id):
            raise ValueError("run_id 与 conversation_id 必须且只能提供一个")
        return self


@register_tool(
    "coda_list_agents",
    "列出当前令牌可见的 Coda 智能体（按归属与白名单过滤，不含提示词与密钥）。",
    ListAgentsInput,
    ("agents",),
)
async def coda_list_agents(ctx: McpCallContext, args: ListAgentsInput) -> dict[str, Any]:
    return await bridge.list_agents(
        ctx,
        keyword=args.keyword,
        group_name=args.group_name,
        include_disabled=args.include_disabled,
    )


def _emit_progress(ctx: McpCallContext, counter: list[int], message: str) -> None:
    counter[0] += 1
    ctx.emit_progress(counter[0], None, message)


@register_tool(
    "coda_chat",
    (
        "让 Coda 的某个智能体回复或执行任务。支持同步软等待（默认 45 秒）与异步句柄："
        "超时不取消任务并返回 running + run_id，之后可用 coda_get_run_summary / "
        "coda_read_run_log / coda_list_tool_calls 跟踪进度。"
    ),
    ChatInput,
    ("agents",),
    supports_progress=True,
)
async def coda_chat(ctx: McpCallContext, args: ChatInput) -> dict[str, Any]:
    if args.enable_trace and not ctx.has_scope("trace_ro"):
        raise ToolError("开启调试轨迹需要 trace_ro 权限，请使用带该作用域的令牌")
    slot_id = uuid.uuid4().hex
    if not auth.try_acquire_slot(ctx, slot_id):
        raise ToolError(
            f"当前 MCP 令牌的并发运行数已达上限（{ctx.max_concurrent_runs}），"
            "请等待已有任务完成后重试"
        )
    try:
        handle = await bridge.start_agent_turn(
            ctx,
            agent=args.agent,
            prompt=args.prompt,
            conversation_id=args.conversation_id,
            title=args.title,
            enable_trace=args.enable_trace,
        )
    except Exception:
        auth.release_slot(ctx, slot_id)
        raise
    run = handle.active_run
    task = getattr(run, "task", None)
    if task is not None:
        task.add_done_callback(lambda _task: auth.release_slot(ctx, slot_id))
    else:
        auth.release_slot(ctx, slot_id)
    base = {
        "run_id": handle.run_id,
        "conversation_id": handle.conversation_id,
        "assistant_message_id": handle.assistant_message_id,
    }
    if args.wait_seconds == 0:
        return {
            **base,
            "status": "running",
            "next_step": "请调用 coda_get_run_summary 或 coda_read_run_log 查看进度",
        }

    counter = [0]
    names: dict[str, str] = {}

    def on_event(event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "tool.call":
            call_id = event.get("call_id")
            name = str(event.get("name") or "工具")
            if call_id:
                names[str(call_id)] = name
            _emit_progress(ctx, counter, f"正在执行工具 {name}")
        elif kind == "tool.result":
            payload = event.get("payload") or {}
            call_id = event.get("call_id")
            name = names.get(str(call_id), "工具") if call_id else "工具"
            if payload.get("is_error"):
                _emit_progress(ctx, counter, f"工具 {name} 执行失败")
            else:
                _emit_progress(ctx, counter, f"工具 {name} 执行完成")
        elif kind == "log":
            payload = event.get("payload") or {}
            ctx.emit_log(
                str(payload.get("level") or "info"),
                str(event.get("text") or ""),
            )
        elif kind == "error":
            text = str(event.get("text") or "智能体返回了错误")
            ctx.emit_log("error", text)
            _emit_progress(ctx, counter, "运行发生错误")

    stop_ticker = asyncio.Event()

    async def ticker() -> None:
        started = time.monotonic()
        while True:
            try:
                await asyncio.wait_for(stop_ticker.wait(), timeout=5.0)
                return
            except asyncio.TimeoutError:
                _emit_progress(
                    ctx,
                    counter,
                    f"任务仍在运行（已耗时 {time.monotonic() - started:.0f}s）",
                )

    ticker_task = asyncio.create_task(ticker())
    try:
        finished = await bridge.wait_for_run(
            run,
            args.wait_seconds,
            on_event=on_event,
            cancel_event=ctx.cancel_event,
        )
    finally:
        stop_ticker.set()
        ticker_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await ticker_task

    source = await bridge.load_run_source(ctx, handle.run_id)
    if source is None:
        raise ToolError("运行已启动，但读取运行状态失败；请稍后用 coda_get_run_summary 重试")
    summary = observer.build_summary(source)
    if not finished:
        return {
            **base,
            "status": "running",
            "elapsed_seconds": summary["elapsed_seconds"],
            "current_phase": summary["current_phase"],
            "stats": summary["stats"],
            "partial_reply_tail": summary["reply_tail"],
            "task_card": summary["task_card"],
            "hint": (
                "任务仍在后台运行。请用 coda_get_run_summary 查看进展，"
                "用 coda_read_run_log 按通道拉取日志，或用 coda_list_tool_calls 查看工具执行记录。"
            ),
        }
    reply = observer.reply_text(source)
    reply_truncated = len(reply) > 16384
    if reply_truncated:
        reply = (
            reply[:16000]
            + "\n…（回复超过 16KB 已截断，完整内容请用 coda_read_run_log 读取）"
        )
    status = summary["status"]
    error = source.message.error if source.message is not None else summary.get("last_error")
    if status == "complete":
        error = None
    elif not error:
        error = summary.get("last_error") or ("运行已取消" if status == "cancelled" else None)
    stats = {
        **summary["stats"],
        "elapsed_seconds": summary["elapsed_seconds"],
    }
    return {
        **base,
        "status": status,
        "reply": reply,
        "reply_truncated": reply_truncated,
        "error": error,
        "stats": stats,
        "usage": summary["usage"],
        "task_card": summary["task_card"],
    }


@register_tool(
    "coda_cancel_run",
    "取消一次正在运行的对话任务（按 run_id 或 conversation_id）。不删除历史消息。",
    CancelRunInput,
    ("agents",),
)
async def coda_cancel_run(ctx: McpCallContext, args: CancelRunInput) -> dict[str, Any]:
    return await bridge.cancel_run(
        ctx,
        run_id=args.run_id,
        conversation_id=args.conversation_id,
    )
