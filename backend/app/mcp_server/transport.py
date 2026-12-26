"""对外 MCP 的 Streamable HTTP 传输层（``/api/mcp``）。"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .. import __version__
from . import auth, registry
from .auth import McpCallContext
from .protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    JSONRPC_VERSION,
    LATEST_PROTOCOL_VERSION,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    SUPPORTED_PROTOCOL_VERSIONS,
    JsonRpcError,
    error_response,
    success_response,
)

logger = logging.getLogger("coda")

router = APIRouter(prefix="/mcp", tags=["mcp-server"])

_SESSION_TTL_SECONDS = 2 * 3600
_sessions: dict[str, dict[str, Any]] = {}
_token_log_levels: dict[str, str] = {}
_inflight: dict[str, asyncio.Event] = {}

_LEVEL_ORDER = {"debug": 10, "info": 20, "warning": 30, "error": 40}


async def get_mcp_context(
    authorization: Annotated[str | None, Header()] = None,
    x_coda_hop_count: Annotated[str | None, Header()] = None,
) -> McpCallContext:
    try:
        return await auth.authenticate_mcp(authorization, x_coda_hop_count)
    except auth.McpAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None


def _cleanup_sessions(now: float) -> None:
    expired = [
        session_id
        for session_id, meta in _sessions.items()
        if now - float(meta.get("last_seen", 0)) > _SESSION_TTL_SECONDS
    ]
    for session_id in expired:
        _sessions.pop(session_id, None)


def _create_session(ctx: McpCallContext) -> str:
    now = time.monotonic()
    _cleanup_sessions(now)
    session_id = uuid.uuid4().hex
    _sessions[session_id] = {
        "token_id": ctx.token_id,
        "log_level": "info",
        "last_seen": now,
    }
    return session_id


def _validate_session(session_id: str, ctx: McpCallContext) -> dict[str, Any]:
    now = time.monotonic()
    _cleanup_sessions(now)
    meta = _sessions.get(session_id)
    if meta is None or meta.get("token_id") != ctx.token_id:
        raise HTTPException(status_code=404, detail="MCP 会话不存在或已过期")
    meta["last_seen"] = now
    return meta


def _normalize_level(level: str) -> str:
    value = str(level or "info").strip().lower()
    if value in ("warn", "warning"):
        return "warning"
    if value in ("debug", "info", "error"):
        return value
    return "info"


def _log_level_allowed(event_level: str, threshold: str) -> bool:
    return _LEVEL_ORDER.get(_normalize_level(event_level), 20) >= _LEVEL_ORDER.get(
        _normalize_level(threshold), 20
    )


def _request_id(body: dict[str, Any]) -> Any:
    value = body.get("id")
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        return value
    return None


def _inflight_key(ctx: McpCallContext, request_id: Any) -> str:
    return f"{ctx.token_id or '__local__'}:{request_id}"


def _tool_streaming_requested(request: Request, params: dict[str, Any]) -> tuple[bool, Any]:
    meta = params.get("_meta")
    progress_token = meta.get("progressToken") if isinstance(meta, dict) else None
    accept = (request.headers.get("accept") or "").lower()
    return (
        progress_token is not None and "text/event-stream" in accept,
        progress_token,
    )


async def _dispatch(
    request: Request,
    ctx: McpCallContext,
    body: dict[str, Any],
    request_id: Any,
    session_meta: dict[str, Any] | None,
) -> Any:
    method = str(body.get("method") or "")
    params = body.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise JsonRpcError(INVALID_PARAMS, "params 必须是对象")

    if method == "initialize":
        client_version = params.get("protocolVersion")
        protocol_version = (
            client_version
            if client_version in SUPPORTED_PROTOCOL_VERSIONS
            else LATEST_PROTOCOL_VERSION
        )
        capabilities: dict[str, Any] = {"logging": {}}
        if registry.list_tools(ctx):
            capabilities["tools"] = {"listChanged": False}
        if registry.list_resources(ctx) or registry.list_resource_templates(ctx):
            capabilities["resources"] = {"subscribe": False, "listChanged": False}
        session_id = _create_session(ctx)
        result = {
            "protocolVersion": protocol_version,
            "capabilities": capabilities,
            "serverInfo": {"name": "coda", "version": __version__},
            "instructions": (
                "Coda 对外 MCP Server。推荐排障流程：先用 coda_get_run_summary 看总览与当前阶段，"
                "再用 coda_read_run_log 按通道（output/tools/logs/errors）增量读取；"
                "遇到工具失败时用 coda_list_tool_calls(only_errors=true) 与 "
                "coda_get_tool_call 分段精读入参/报错栈；需要模型原始报文时在 coda_chat "
                "传 enable_trace=true 并调用 coda_get_run_trace。长任务可用 wait_seconds=0 "
                "立即拿 run_id 异步跟踪。"
            ),
        }
        response = JSONResponse(success_response(request_id, result))
        response.headers["Mcp-Session-Id"] = session_id
        return response

    if method == "ping":
        return success_response(request_id, {})

    if method == "logging/setLevel":
        level = params.get("level")
        if not isinstance(level, str) or level.strip().lower() not in (
            "debug",
            "info",
            "warning",
            "warn",
            "error",
        ):
            raise JsonRpcError(INVALID_PARAMS, "level 只能是 debug / info / warning / error")
        normalized = _normalize_level(level)
        if session_meta is not None:
            session_meta["log_level"] = normalized
        else:
            _token_log_levels[ctx.token_id or "__local__"] = normalized
        return success_response(request_id, {})

    if method == "tools/list":
        return success_response(request_id, {"tools": registry.list_tools(ctx)})

    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            raise JsonRpcError(INVALID_PARAMS, "tools/call 缺少工具名 name")
        arguments = params.get("arguments")
        spec = registry.tool_spec(name)
        streaming, progress_token = _tool_streaming_requested(request, params)
        streaming = bool(streaming and spec is not None and spec.supports_progress)
        cancel_event = asyncio.Event()
        key = _inflight_key(ctx, request_id) if request_id is not None else None
        if key is not None:
            _inflight[key] = cancel_event
        level = (
            session_meta.get("log_level", "info")
            if session_meta is not None
            else _token_log_levels.get(ctx.token_id or "__local__", "info")
        )
        if not streaming:
            tool_ctx = dataclasses.replace(ctx, cancel_event=cancel_event, log_level=level)
            try:
                result = await registry.call_tool(tool_ctx, name, arguments)
                return success_response(request_id, result)
            except JsonRpcError as exc:
                return error_response(request_id, exc.code, exc.message, exc.data)
            finally:
                if key is not None:
                    _inflight.pop(key, None)

        queue: asyncio.Queue[Any] = asyncio.Queue()
        done_marker = object()

        def progress_cb(progress: int, total: int | None, message: str) -> None:
            payload: dict[str, Any] = {
                "progressToken": progress_token,
                "progress": progress,
                "message": message,
            }
            if total is not None:
                payload["total"] = total
            queue.put_nowait(
                {
                    "jsonrpc": JSONRPC_VERSION,
                    "method": "notifications/progress",
                    "params": payload,
                }
            )

        def log_cb(event_level: str, message: str) -> None:
            if not _log_level_allowed(event_level, level):
                return
            queue.put_nowait(
                {
                    "jsonrpc": JSONRPC_VERSION,
                    "method": "notifications/message",
                    "params": {
                        "level": _normalize_level(event_level),
                        "logger": "coda",
                        "data": message,
                    },
                }
            )

        tool_ctx = ctx.with_channels(
            progress_cb=progress_cb,
            log_cb=log_cb,
            log_level=level,
            cancel_event=cancel_event,
        )

        async def runner() -> None:
            try:
                result = await registry.call_tool(tool_ctx, name, arguments)
                queue.put_nowait(success_response(request_id, result))
            except JsonRpcError as exc:
                queue.put_nowait(
                    error_response(request_id, exc.code, exc.message, exc.data)
                )
            except Exception:  # noqa: BLE001 - 绝不泄露堆栈
                logger.error("对外 MCP 流式工具执行失败", exc_info=True)
                queue.put_nowait(
                    error_response(request_id, INTERNAL_ERROR, "服务器内部错误，请稍后重试")
                )
            finally:
                if key is not None:
                    _inflight.pop(key, None)
                queue.put_nowait(done_marker)

        asyncio.create_task(runner())

        async def event_source():
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if item is done_marker:
                        break
                    yield (
                        "event: message\n"
                        f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
                    )
            finally:
                cancel_event.set()
                if key is not None:
                    _inflight.pop(key, None)

        return StreamingResponse(
            event_source(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    if method == "resources/list":
        return success_response(request_id, {"resources": registry.list_resources(ctx)})

    if method == "resources/templates/list":
        return success_response(
            request_id,
            {"resourceTemplates": registry.list_resource_templates(ctx)},
        )

    if method == "resources/read":
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            raise JsonRpcError(INVALID_PARAMS, "resources/read 缺少 uri")
        result = await registry.read_resource(ctx, uri)
        return success_response(request_id, result)

    raise JsonRpcError(METHOD_NOT_FOUND, f"未知方法：{method}")


@router.post("")
async def post_mcp(
    request: Request,
    ctx: McpCallContext = Depends(get_mcp_context),
    mcp_session_id: Annotated[str | None, Header(alias="Mcp-Session-Id")] = None,
) -> Any:
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="Content-Type 必须是 application/json")
    session_meta = _validate_session(mcp_session_id, ctx) if mcp_session_id else None
    raw = await request.body()
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse(
            error_response(None, PARSE_ERROR, "JSON 解析失败（Parse error）"),
            status_code=200,
        )
    if not isinstance(body, dict):
        return JSONResponse(
            error_response(None, INVALID_REQUEST, "请求体必须是单个 JSON-RPC 对象"),
            status_code=200,
        )
    is_notification = "id" not in body
    request_id = _request_id(body)
    if "id" in body and body.get("id") is not None and request_id is None:
        return JSONResponse(
            error_response(None, INVALID_REQUEST, "JSON-RPC id 必须是字符串或数字"),
            status_code=200,
        )
    if (
        body.get("jsonrpc") != JSONRPC_VERSION
        or not isinstance(body.get("method"), str)
        or not body.get("method")
    ):
        if is_notification:
            return Response(status_code=202)
        return JSONResponse(
            error_response(
                request_id,
                INVALID_REQUEST,
                '请求必须包含 jsonrpc: "2.0" 与 method',
            ),
            status_code=200,
        )
    method = str(body["method"])
    if is_notification:
        if method == "notifications/cancelled":
            params = body.get("params") if isinstance(body.get("params"), dict) else {}
            cancelled_id = params.get("requestId")
            if cancelled_id is not None:
                event = _inflight.get(_inflight_key(ctx, cancelled_id))
                if event is not None:
                    event.set()
        return Response(status_code=202)
    try:
        result = await _dispatch(request, ctx, body, request_id, session_meta)
    except JsonRpcError as exc:
        return JSONResponse(
            error_response(request_id, exc.code, exc.message, exc.data),
            status_code=200,
        )
    if isinstance(result, (JSONResponse, Response, StreamingResponse)):
        return result
    return JSONResponse(result, status_code=200)


@router.get("")
async def get_mcp(ctx: McpCallContext = Depends(get_mcp_context)) -> Response:
    """不开放独立 GET SSE 流（所有通知随 POST SSE 下发）。"""
    return Response(
        status_code=405,
        headers={"Allow": "POST, DELETE"},
        content="Streamable HTTP 端点不开放独立 GET 流，请用 POST /api/mcp",
        media_type="text/plain",
    )


@router.delete("")
async def delete_mcp(
    ctx: McpCallContext = Depends(get_mcp_context),
    mcp_session_id: Annotated[str | None, Header(alias="Mcp-Session-Id")] = None,
) -> Response:
    if mcp_session_id:
        _validate_session(mcp_session_id, ctx)
        _sessions.pop(mcp_session_id, None)
    return Response(status_code=204)


def reset_transport_state() -> None:
    """清空进程内会话 / 请求表（测试隔离用）。"""
    _sessions.clear()
    _token_log_levels.clear()
    _inflight.clear()


__all__ = ["get_mcp_context", "reset_transport_state", "router"]
