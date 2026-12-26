"""对外 MCP 的工具 / 资源注册中心：按令牌作用域动态裁剪、统一校验与错误包装。"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Awaitable, Callable
from urllib.parse import unquote

from pydantic import BaseModel, ValidationError

from .auth import McpCallContext
from .protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    METHOD_NOT_FOUND,
    JsonRpcError,
    ResourceSpec,
    ToolError,
    ToolSpec,
    tool_error,
    tool_result,
)

logger = logging.getLogger("coda")

_tools: dict[str, ToolSpec] = {}
_resources: dict[str, ResourceSpec] = {}
_templates: list[ResourceSpec] = []
_loaded = False


def register_tool(
    name: str,
    description: str,
    input_model: type[BaseModel],
    scopes: tuple[str, ...],
    *,
    supports_progress: bool = False,
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """注册一个 MCP 工具（装饰器）。"""

    def decorator(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        _tools[name] = ToolSpec(
            name=name,
            description=description,
            input_model=input_model,
            scopes=tuple(scopes),
            handler=handler,
            supports_progress=supports_progress,
        )
        return handler

    return decorator


def register_resource(
    *,
    uri: str | None = None,
    uri_template: str | None = None,
    name: str,
    description: str,
    scopes: tuple[str, ...],
    mime_type: str = "application/json",
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """注册一个 MCP Resource（静态 URI 或 URI 模板）。"""
    if bool(uri) == bool(uri_template):
        raise ValueError("资源必须且只能声明 uri 或 uri_template 之一")

    def decorator(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        spec = ResourceSpec(
            name=name,
            description=description,
            scopes=tuple(scopes),
            handler=handler,
            uri=uri,
            uri_template=uri_template,
            mime_type=mime_type,
        )
        if uri:
            _resources[uri] = spec
        else:
            _templates.append(spec)
        return handler

    return decorator


def ensure_loaded() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    from .tools import load_all

    load_all()


def _scope_allowed(ctx: McpCallContext, scopes: tuple[str, ...]) -> bool:
    return all(ctx.has_scope(scope) for scope in scopes)


def list_tools(ctx: McpCallContext) -> list[dict[str, Any]]:
    ensure_loaded()
    return [
        spec.to_mcp()
        for spec in _tools.values()
        if _scope_allowed(ctx, spec.scopes)
    ]


def tool_spec(name: str) -> ToolSpec | None:
    ensure_loaded()
    return _tools.get(name)


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for item in exc.errors()[:8]:
        loc = ".".join(str(part) for part in item.get("loc", ()) if part not in ("body",))
        message = str(item.get("msg", "参数不合法"))
        parts.append(f"{loc or '参数'}：{message}")
    return "参数校验失败：" + "；".join(parts)


async def call_tool(
    ctx: McpCallContext,
    name: str,
    arguments: Any,
) -> dict[str, Any]:
    """执行一次工具调用：权限 → 防环 → 参数校验 → handler → 统一包装。"""
    ensure_loaded()
    spec = _tools.get(name)
    if spec is None or not _scope_allowed(ctx, spec.scopes):
        raise JsonRpcError(METHOD_NOT_FOUND, f"未知工具或当前令牌无权调用：{name}")
    if ctx.hop_depth >= ctx.max_hop_depth:
        return tool_error(
            f"已达到最大调用深度（{ctx.max_hop_depth}），疑似发生 Coda 自身回环调用，已拦截"
        )
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise JsonRpcError(INVALID_PARAMS, "参数校验失败：arguments 必须是 JSON 对象")
    try:
        parsed = spec.input_model.model_validate(arguments)
    except ValidationError as exc:
        raise JsonRpcError(INVALID_PARAMS, _format_validation_error(exc)) from None
    try:
        result = await spec.handler(ctx, parsed)
    except ToolError as exc:
        return tool_error(str(exc))
    except JsonRpcError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转内部错误，绝不泄露堆栈与密钥
        logger.error("对外 MCP 工具 %s 执行失败（%s）", name, type(exc).__name__)
        raise JsonRpcError(INTERNAL_ERROR, "服务器内部错误，请稍后重试") from None
    return tool_result(result)


def list_resources(ctx: McpCallContext) -> list[dict[str, Any]]:
    ensure_loaded()
    return [
        spec.to_mcp()
        for spec in _resources.values()
        if _scope_allowed(ctx, spec.scopes)
    ]


def list_resource_templates(ctx: McpCallContext) -> list[dict[str, Any]]:
    ensure_loaded()
    return [
        spec.to_mcp()
        for spec in _templates
        if _scope_allowed(ctx, spec.scopes)
    ]


_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def _compile_template(template: str) -> re.Pattern[str]:
    parts: list[str] = []
    last = 0
    for match in _PLACEHOLDER_RE.finditer(template):
        parts.append(re.escape(template[last : match.start()]))
        name = match.group(1)
        # 文件路径允许包含斜杠；其它占位符只匹配单个 URI 段。
        parts.append(f"(?P<{name}>.+)" if name == "path" else f"(?P<{name}>[^/]+)")
        last = match.end()
    parts.append(re.escape(template[last:]))
    return re.compile("^" + "".join(parts) + "$")


def _match_resource(uri: str) -> tuple[ResourceSpec, dict[str, str]] | None:
    spec = _resources.get(uri)
    if spec is not None:
        return spec, {}
    for template in _templates:
        assert template.uri_template is not None
        matched = _compile_template(template.uri_template).match(uri)
        if matched:
            params = {key: unquote(value) for key, value in matched.groupdict().items()}
            return template, params
    return None


async def read_resource(ctx: McpCallContext, uri: str) -> dict[str, Any]:
    """读取一个 MCP Resource：严格校验作用域与归属（归属在 handler / bridge 内校验）。"""
    ensure_loaded()
    found = _match_resource(uri)
    if found is None:
        raise JsonRpcError(METHOD_NOT_FOUND, "资源不存在或当前令牌无权访问")
    spec, params = found
    if not _scope_allowed(ctx, spec.scopes):
        raise JsonRpcError(METHOD_NOT_FOUND, "资源不存在或当前令牌无权访问")
    try:
        result = await spec.handler(ctx, params)
    except ToolError as exc:
        raise JsonRpcError(INVALID_PARAMS, str(exc)) from None
    except JsonRpcError:
        raise
    except Exception as exc:  # noqa: BLE001 - 绝不泄露堆栈与密钥
        logger.error("对外 MCP 资源 %s 读取失败（%s）", uri, type(exc).__name__)
        raise JsonRpcError(INTERNAL_ERROR, "服务器内部错误，请稍后重试") from None
    if isinstance(result, tuple) and len(result) == 2:
        mime_type, text = result
    else:
        mime_type = spec.mime_type
        text = json.dumps(result, ensure_ascii=False, default=str)
    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": mime_type,
                "text": str(text),
            }
        ]
    }


__all__ = [
    "call_tool",
    "ensure_loaded",
    "list_resource_templates",
    "list_resources",
    "list_tools",
    "read_resource",
    "register_resource",
    "register_tool",
    "tool_spec",
]
