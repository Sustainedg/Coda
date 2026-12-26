"""MCP 协议层（纯叶子模块）：JSON-RPC 2.0 封包、错误码与协议数据结构。

只依赖标准库与 Pydantic，绝不依赖任何 ``app.*`` 模块（由架构守卫测试固定）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from pydantic import BaseModel

JSONRPC_VERSION = "2.0"

#: 支持的 MCP 协议版本（新版本在前；客户端请求未知版本时回最新版）。
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

#: JSON-RPC 标准错误码。
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class JsonRpcError(Exception):
    """协议层错误：由传输层转换成 ``{"jsonrpc":"2.0","id":...,"error":{...}}``。"""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_error(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            error["data"] = self.data
        return error


class ToolError(Exception):
    """业务执行错误：返回正常 JSON-RPC result 且 ``isError: true``，让外部 AI 能读懂并自纠。"""


@dataclass(slots=True)
class ToolSpec:
    """一个可调用工具的声明与实现。"""

    name: str
    description: str
    input_model: type[BaseModel]
    scopes: tuple[str, ...]
    handler: Callable[..., Awaitable[Any]]
    supports_progress: bool = False

    def to_mcp(self) -> dict[str, Any]:
        schema = self.input_model.model_json_schema()
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": schema,
        }


@dataclass(slots=True)
class ResourceSpec:
    """一个只读 MCP Resource（静态 URI 或 URI 模板）。"""

    name: str
    description: str
    scopes: tuple[str, ...]
    handler: Callable[..., Awaitable[Any]]
    uri: str | None = None
    uri_template: str | None = None
    mime_type: str = "application/json"

    @property
    def is_template(self) -> bool:
        return self.uri_template is not None

    def to_mcp(self) -> dict[str, Any]:
        if self.is_template:
            return {
                "uriTemplate": self.uri_template,
                "name": self.name,
                "description": self.description,
                "mimeType": self.mime_type,
            }
        return {
            "uri": self.uri,
            "name": self.name,
            "description": self.description,
            "mimeType": self.mime_type,
        }


def success_response(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def error_response(
    request_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "error": error}


def tool_result(data: Any) -> dict[str, Any]:
    """把工具返回值包成 MCP ``tools/call`` result（JSON 文本放在 content[0].text）。"""
    import json

    if isinstance(data, dict) and "content" in data and "isError" in data:
        return data

    def _default(value: Any) -> Any:
        if hasattr(value, "isoformat"):
            return value.isoformat()
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        return str(value)

    text = json.dumps(data, ensure_ascii=False, default=_default)
    # 单次返回体积上限 24 KiB：超出时给出明确的截断标记与分页读取指引。
    if len(text.encode("utf-8")) > 24 * 1024:
        encoded = text.encode("utf-8")
        # 按 UTF-8 字节截断（不是按字符数）：纯中文文本按字符切会得到约 3 倍体积。
        preview_bytes = encoded[: 24 * 1024 - 1024]
        preview = preview_bytes.decode("utf-8", errors="ignore")
        note = "结果超过 24 KiB，已截断；请改用分页 / 分段工具读取完整内容。"
        payload = {"truncated": True, "note": note, "preview": preview}
        text = json.dumps(payload, ensure_ascii=False)
        # JSON 转义可能让体积再次膨胀（引号 / 换行 / 控制字符），继续按字节收敛。
        limit = 24 * 1024
        while len(text.encode("utf-8")) > limit and preview:
            excess = len(text.encode("utf-8")) - limit
            shrink = max(256, excess + 128)
            preview_bytes = preview.encode("utf-8")
            preview_bytes = preview_bytes[: max(0, len(preview_bytes) - shrink)]
            preview = preview_bytes.decode("utf-8", errors="ignore")
            payload["preview"] = preview
            text = json.dumps(payload, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], "isError": False}


def tool_error(message: str) -> dict[str, Any]:
    """业务执行错误：正常 result + isError=true，文本直接给可读中文原因。"""
    return {"content": [{"type": "text", "text": message}], "isError": True}


__all__ = [
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "JSONRPC_VERSION",
    "LATEST_PROTOCOL_VERSION",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "ResourceSpec",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "ToolError",
    "ToolSpec",
    "JsonRpcError",
    "error_response",
    "success_response",
    "tool_error",
    "tool_result",
]
