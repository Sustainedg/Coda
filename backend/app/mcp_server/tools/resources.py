"""对外 MCP 的标准只读 Resources：与工具共用 bridge / observer 的口径。"""
from __future__ import annotations

import json
from typing import Any

from .. import bridge, observer
from ..auth import McpCallContext
from ..protocol import ToolError
from ..registry import register_resource


async def _require_source(ctx: McpCallContext, run_id: str):
    source = await bridge.load_run_source(ctx, run_id)
    if source is None:
        raise ToolError("运行任务不存在或无权访问")
    return source


@register_resource(
    uri="coda://agents",
    name="Coda 智能体目录",
    description="当前令牌可见的智能体 JSON 目录（按归属与白名单过滤）。",
    scopes=("agents",),
)
async def resource_agents(ctx: McpCallContext, _params: dict[str, str]) -> dict[str, Any]:
    return await bridge.list_agents(ctx)


@register_resource(
    uri_template="coda://runs/{run_id}/summary",
    name="运行总览",
    description="等同 coda_get_run_summary。",
    scopes=("agents",),
)
async def resource_run_summary(
    ctx: McpCallContext, params: dict[str, str]
) -> dict[str, Any]:
    source = await _require_source(ctx, params["run_id"])
    return observer.build_summary(source)


@register_resource(
    uri_template="coda://runs/{run_id}/output",
    name="运行正文",
    description="该轮完整正文（超过 64KB 截断并提示）。",
    scopes=("agents",),
    mime_type="text/plain",
)
async def resource_run_output(
    ctx: McpCallContext, params: dict[str, str]
) -> tuple[str, str]:
    source = await _require_source(ctx, params["run_id"])
    text = observer.reply_text(source)
    truncated = len(text) > 64 * 1024
    if truncated:
        text = (
            text[: 64 * 1024 - 200]
            + "\n…（正文超过 64KB 已截断，请用 coda_read_run_log 分段读取）"
        )
    return "text/plain", text


@register_resource(
    uri_template="coda://runs/{run_id}/tools",
    name="工具执行审计清单",
    description="该轮全部工具调用（含状态、耗时与输入输出预览）。",
    scopes=("agents",),
)
async def resource_run_tools(
    ctx: McpCallContext, params: dict[str, str]
) -> dict[str, Any]:
    source = await _require_source(ctx, params["run_id"])
    return observer.list_tool_calls(source, limit=200, offset=0)


@register_resource(
    uri_template="coda://runs/{run_id}/tools/{call_id}",
    name="单次工具调用",
    description="单次工具调用的完整入参 / 输出（过长自动截断）。",
    scopes=("agents",),
)
async def resource_run_tool_detail(
    ctx: McpCallContext, params: dict[str, str]
) -> dict[str, Any]:
    source = await _require_source(ctx, params["run_id"])
    result = observer.get_tool_call_chunk(
        source,
        call_id=params["call_id"],
        offset=0,
        limit=24000,
        include_input=True,
    )
    if result is None:
        raise ToolError(f"找不到工具调用：{params['call_id']}")
    return result


@register_resource(
    uri_template="coda://runs/{run_id}/logs",
    name="运行日志与错误",
    description="该轮系统日志与错误清单（最多 200 条）。",
    scopes=("agents",),
)
async def resource_run_logs(
    ctx: McpCallContext, params: dict[str, str]
) -> dict[str, Any]:
    source = await _require_source(ctx, params["run_id"])
    entries = observer.project_entries(source)
    filtered = observer.filter_entries(entries, channels=("logs", "errors"))
    page = filtered[:200]
    return {
        "run_id": params["run_id"],
        "total": len(filtered),
        "entries": [observer.entry_public(entry, "full") for entry in page],
        "truncated": len(filtered) > len(page),
    }


@register_resource(
    uri_template="coda://conversations/{id}/messages",
    name="对话消息记录",
    description="一条对话最近的消息记录与任务卡。",
    scopes=("conversations_ro",),
)
async def resource_conversation_messages(
    ctx: McpCallContext, params: dict[str, str]
) -> dict[str, Any]:
    return await bridge.get_conversation(
        ctx,
        conversation_id=params["id"],
        limit=20,
        include_tool_summary=True,
    )


@register_resource(
    uri_template="coda://conversations/{id}/task-card",
    name="对话任务进度卡",
    description="一条对话当前的任务进度卡片（无卡时为 null）。",
    scopes=("conversations_ro",),
)
async def resource_conversation_task_card(
    ctx: McpCallContext, params: dict[str, str]
) -> dict[str, Any]:
    data = await bridge.get_conversation(
        ctx, conversation_id=params["id"], limit=0, include_tool_summary=False
    )
    return {"conversation_id": params["id"], "task_card": data.get("task_card")}


@register_resource(
    uri_template="coda://conversations/{id}/files/{path}",
    name="工作目录文件",
    description="对话工作目录内的单个只读文件内容（严格路径沙箱）。",
    scopes=("files_ro",),
    mime_type="text/plain",
)
async def resource_conversation_file(
    ctx: McpCallContext, params: dict[str, str]
) -> tuple[str, str]:
    data = await bridge.read_workspace_file(
        ctx,
        conversation_id=params["id"],
        path=params["path"],
        offset=0,
        limit=12000,
    )
    if data.get("binary"):
        return "application/json", json.dumps(data, ensure_ascii=False)
    return "text/plain", str(data.get("content") or "")


@register_resource(
    uri_template="coda://collab/{collab_run_id}/tickets",
    name="协作工单树",
    description="协作运行的工单树与状态摘要。",
    scopes=("collab",),
)
async def resource_collab_tickets(
    ctx: McpCallContext, params: dict[str, str]
) -> dict[str, Any]:
    summary = await bridge.get_collab_summary(ctx, params["collab_run_id"])
    return {
        "collab_run_id": summary["collab_run_id"],
        "status": summary["status"],
        "steps_used": summary["steps_used"],
        "tickets_used": summary["tickets_used"],
        "tickets": summary["tickets"],
        "pending_question": summary["pending_question"],
        "error": summary["error"],
    }


@register_resource(
    uri_template="coda://collab/{collab_run_id}/steps/{step_id}",
    name="协作单步明细",
    description="协作中某一步的输出 + 工具 + 日志（统一观测投影）。",
    scopes=("collab",),
)
async def resource_collab_step(
    ctx: McpCallContext, params: dict[str, str]
) -> dict[str, Any]:
    step = await bridge.load_collab_step(
        ctx,
        collab_run_id=params["collab_run_id"],
        step_id=params["step_id"],
    )
    entries = observer.project_parts(step.get("parts"), step.get("content"), step.get("error"))
    return {
        "collab_run_id": step["collab_run_id"],
        "step": {
            "step_id": step["step_id"],
            "ticket_id": step["ticket_id"],
            "role_key": step["role_key"],
            "profile_name": step["profile_name"],
            "sequence": step["sequence"],
            "status": step["status"],
            "content": step["content"],
            "error": step["error"],
        },
        "entries": [observer.entry_public(entry, "full") for entry in entries],
    }
