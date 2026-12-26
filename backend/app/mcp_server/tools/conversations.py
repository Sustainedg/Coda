"""对外 MCP 的历史对话与工作目录只读工具。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from .. import bridge
from ..auth import McpCallContext
from ..registry import register_tool


class ListConversationsInput(BaseModel):
    agent_id: str | None = Field(default=None, description="按智能体 id 过滤")
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class GetConversationInput(BaseModel):
    conversation_id: str = Field(..., description="对话 id")
    limit: int = Field(default=20, ge=1, le=100, description="读取最近多少条消息")
    include_tool_summary: bool = Field(default=False, description="是否附带工具名摘要")


class ListWorkspaceFilesInput(BaseModel):
    conversation_id: str = Field(..., description="对话 id")
    subdir: str = Field(default="", description="相对工作目录的子目录（留空为根目录）")
    max_entries: int = Field(default=100, ge=1, le=500)


class ReadWorkspaceFileInput(BaseModel):
    conversation_id: str = Field(..., description="对话 id")
    path: str = Field(..., min_length=1, description="工作目录内的相对文件路径")
    offset: int = Field(default=0, ge=0, description="字符偏移量")
    limit: int = Field(default=12000, ge=100, le=24000, description="单次最多返回字符数")


@register_tool(
    "coda_list_conversations",
    "列出当前用户可见（且在当前令牌白名单内）的历史对话摘要，含最新消息的 run_id 与状态。",
    ListConversationsInput,
    ("conversations_ro",),
)
async def coda_list_conversations(ctx: McpCallContext, args: ListConversationsInput) -> dict[str, Any]:
    return await bridge.list_conversations(
        ctx,
        agent_id=args.agent_id,
        limit=args.limit,
        offset=args.offset,
    )


@register_tool(
    "coda_get_conversation",
    "读取一条历史对话的最近消息与任务进度卡（严格归属校验）。",
    GetConversationInput,
    ("conversations_ro",),
)
async def coda_get_conversation(ctx: McpCallContext, args: GetConversationInput) -> dict[str, Any]:
    return await bridge.get_conversation(
        ctx,
        conversation_id=args.conversation_id,
        limit=args.limit,
        include_tool_summary=args.include_tool_summary,
    )


@register_tool(
    "coda_list_workspace_files",
    "列出对话工作目录内的文件清单（过滤隐藏目录与软链接越界）。",
    ListWorkspaceFilesInput,
    ("files_ro",),
)
async def coda_list_workspace_files(
    ctx: McpCallContext, args: ListWorkspaceFilesInput
) -> dict[str, Any]:
    return await bridge.list_workspace_files(
        ctx,
        conversation_id=args.conversation_id,
        subdir=args.subdir,
        max_entries=args.max_entries,
    )


@register_tool(
    "coda_read_workspace_file",
    "按字符偏移分段读取对话工作目录内的文本文件；二进制文件只返回 MIME 与字节数。",
    ReadWorkspaceFileInput,
    ("files_ro",),
)
async def coda_read_workspace_file(
    ctx: McpCallContext, args: ReadWorkspaceFileInput
) -> dict[str, Any]:
    return await bridge.read_workspace_file(
        ctx,
        conversation_id=args.conversation_id,
        path=args.path,
        offset=args.offset,
        limit=args.limit,
    )
