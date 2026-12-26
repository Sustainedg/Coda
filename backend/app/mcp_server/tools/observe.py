"""对外 MCP 的多视图观测与排障工具。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from .. import bridge, observer
from ..auth import McpCallContext
from ..protocol import ToolError
from ..registry import register_tool

Channel = Literal["output", "thinking", "tools", "logs", "errors", "task_card"]


class RunIdInput(BaseModel):
    run_id: str = Field(..., description="coda_chat 返回的运行 id")


class ReadRunLogInput(BaseModel):
    run_id: str = Field(..., description="运行 id")
    channels: list[Channel] = Field(
        default_factory=lambda: ["output", "tools", "logs", "errors"],
        description="要读取的观测通道（默认不含 thinking）",
    )
    after_cursor: int = Field(default=0, ge=0, description="游标：只返回 cursor > after_cursor 的新记录")
    limit: int = Field(default=30, ge=1, le=100, description="单页最多返回条数")
    detail: Literal["compact", "full"] = Field(
        default="compact",
        description="compact=摘要（约 300 字）；full=较完整内容（单条上限 4000 字）",
    )


class ListToolCallsInput(BaseModel):
    run_id: str = Field(..., description="运行 id")
    only_errors: bool = Field(default=False, description="仅看失败或未正常返回的工具调用")
    tool_name: str | None = Field(default=None, description="按工具名称过滤（精确或子串匹配）")
    status: Literal["running", "ok", "error"] | None = Field(
        default=None, description="按状态过滤"
    )
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class GetToolCallInput(BaseModel):
    run_id: str = Field(..., description="运行 id")
    call_id: str = Field(..., description="从 coda_list_tool_calls 或 coda_read_run_log 获得的 call_id")
    offset: int = Field(default=0, ge=0, description="输出正文字符偏移量")
    limit: int = Field(default=8000, ge=100, le=24000, description="单次最多返回字符数")
    include_input: bool = Field(default=True, description="是否返回完整入参")


class GetRunTraceInput(BaseModel):
    run_id: str = Field(..., description="运行 id")
    after_seq: int = Field(default=0, ge=0, description="轨迹序号游标（TraceEvent.seq）")
    types: list[str] | None = Field(
        default=None,
        description="按轨迹类型过滤（context_snapshot / request / response / tool_call 等）",
    )
    limit: int = Field(default=20, ge=1, le=100)


async def _require_source(ctx: McpCallContext, run_id: str):
    source = await bridge.load_run_source(ctx, run_id)
    if source is None:
        raise ToolError("运行任务不存在或无权访问")
    return source


@register_tool(
    "coda_get_run_summary",
    "视图 1：一次运行的轻量仪表盘（状态、当前阶段、活跃工具、统计、最近活动、错误与回复尾部）。",
    RunIdInput,
    ("agents",),
)
async def coda_get_run_summary(ctx: McpCallContext, args: RunIdInput) -> dict[str, Any]:
    source = await _require_source(ctx, args.run_id)
    return observer.build_summary(source)


@register_tool(
    "coda_read_run_log",
    "视图 2：按通道增量读取一次运行的输出 / 思考 / 工具 / 日志 / 错误 / 任务卡（像读日志文件）。",
    ReadRunLogInput,
    ("agents",),
)
async def coda_read_run_log(ctx: McpCallContext, args: ReadRunLogInput) -> dict[str, Any]:
    source = await _require_source(ctx, args.run_id)
    return observer.read_log_page(
        source,
        channels=args.channels,
        after_cursor=args.after_cursor,
        limit=args.limit,
        detail=args.detail,
    )


@register_tool(
    "coda_list_tool_calls",
    "视图 3A：一次运行的工具执行审计清单（可按失败 / 名称 / 状态过滤并分页）。",
    ListToolCallsInput,
    ("agents",),
)
async def coda_list_tool_calls(ctx: McpCallContext, args: ListToolCallsInput) -> dict[str, Any]:
    source = await _require_source(ctx, args.run_id)
    return observer.list_tool_calls(
        source,
        only_errors=args.only_errors,
        tool_name=args.tool_name,
        status_filter=args.status,
        limit=args.limit,
        offset=args.offset,
    )


@register_tool(
    "coda_get_tool_call",
    "视图 3B：按偏移量分段精读单次工具调用的完整入参 / 输出（用于长日志与报错栈）。",
    GetToolCallInput,
    ("agents",),
)
async def coda_get_tool_call(ctx: McpCallContext, args: GetToolCallInput) -> dict[str, Any]:
    source = await _require_source(ctx, args.run_id)
    result = observer.get_tool_call_chunk(
        source,
        call_id=args.call_id,
        offset=args.offset,
        limit=args.limit,
        include_input=args.include_input,
    )
    if result is None:
        raise ToolError(f"找不到工具调用：{args.call_id}")
    return result


@register_tool(
    "coda_get_run_trace",
    "视图 4：读取一次运行的深度调试轨迹（已脱敏，需要 trace_ro 权限）。",
    GetRunTraceInput,
    ("trace_ro",),
)
async def coda_get_run_trace(ctx: McpCallContext, args: GetRunTraceInput) -> dict[str, Any]:
    return await bridge.get_run_trace(
        ctx,
        run_id=args.run_id,
        after_seq=args.after_seq,
        types=args.types,
        limit=args.limit,
    )
