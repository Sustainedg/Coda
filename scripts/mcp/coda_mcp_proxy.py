#!/usr/bin/env python3
"""Coda 对外 MCP Server 的极薄 stdio → Streamable HTTP 代理。

只做转发，不含任何业务逻辑：

* 逐行读 stdin 的 JSON-RPC 请求，POST 到 ``CODA_MCP_URL``（默认本机 ``/api/mcp``）；
* 请求头带 ``Authorization: Bearer $CODA_MCP_TOKEN`` 与
  ``Accept: application/json, text/event-stream``；
* 服务端返回 JSON 时原样写回 stdout；返回 SSE 时把每条 ``data:`` 里的
  JSON-RPC 通知 / 最终响应逐行写回 stdout；
* 自动记住 ``initialize`` 返回的 ``Mcp-Session-Id`` 并在后续请求带上；
* 所有诊断日志只写 stderr（stdout 是协议端口）。

环境变量：

* ``CODA_MCP_URL``       端点地址，默认 ``http://127.0.0.1:8010/api/mcp``
* ``CODA_MCP_TOKEN``     ``cmcp_...`` 令牌（鉴权关闭的本地模式可留空）
* ``CODA_MCP_TIMEOUT``   单次请求超时秒数，默认 ``240``
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

ENV_URL = "CODA_MCP_URL"
ENV_TOKEN = "CODA_MCP_TOKEN"
ENV_TIMEOUT = "CODA_MCP_TIMEOUT"
DEFAULT_URL = "http://127.0.0.1:8010/api/mcp"
DEFAULT_TIMEOUT = 240.0


def log(message: str) -> None:
    print(f"[coda-mcp-proxy] {message}", file=sys.stderr, flush=True)


def emit(payload: Any) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def error_response(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def parse_timeout(raw: str | None) -> float:
    try:
        value = float(raw) if raw else DEFAULT_TIMEOUT
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def _request_headers(token: str, session_id: str) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    return headers


def _emit_body(body: str) -> None:
    text = body.strip()
    if not text:
        return
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        log("服务端返回了非 JSON 响应，已忽略")
        return
    emit(payload)


def _emit_sse_lines(stream: Any) -> None:
    data_lines: list[str] = []
    for raw_line in stream:
        try:
            line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line
        except Exception:  # noqa: BLE001
            continue
        line = line.rstrip("\r\n")
        if not line:
            if data_lines:
                _emit_body("\n".join(data_lines))
                data_lines.clear()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            data_lines.append(line[len("data:") :].lstrip())
    if data_lines:
        _emit_body("\n".join(data_lines))


def forward(
    url: str,
    token: str,
    timeout: float,
    payload: Any,
    session_id: str,
) -> str:
    """转发一条 JSON-RPC 消息，返回更新后的 session id。"""
    return _forward_once(url, token, timeout, payload, session_id, allow_session_retry=True)


def _forward_once(
    url: str,
    token: str,
    timeout: float,
    payload: Any,
    session_id: str,
    *,
    allow_session_retry: bool,
) -> str:
    request_id = payload.get("id") if isinstance(payload, dict) and "id" in payload else None
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers=_request_headers(token, session_id),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            new_session = response.headers.get("Mcp-Session-Id") or session_id
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in content_type:
                _emit_sse_lines(response)
            else:
                body = response.read().decode("utf-8", errors="replace")
                _emit_body(body)
            return new_session
    except urllib.error.HTTPError as exc:
        # 服务端重启后进程内会话表会清空：旧 Mcp-Session-Id 会持续 404。
        # 清掉会话并重试一次（无状态请求按 Bearer 令牌仍可执行），避免客户端必须重启进程。
        if exc.code == 404 and session_id and allow_session_retry:
            log("MCP 会话已失效（HTTP 404），清空 Mcp-Session-Id 后重试一次")
            try:
                exc.close()
            except Exception:  # noqa: BLE001
                pass
            return _forward_once(
                url,
                token,
                timeout,
                payload,
                "",
                allow_session_retry=False,
            )
        details = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and "detail" in parsed:
                    details = str(parsed["detail"])
                elif isinstance(parsed, dict) and "error" in parsed:
                    if request_id is not None:
                        emit(parsed)
                    return session_id
                else:
                    details = raw[:300]
        except Exception:  # noqa: BLE001
            details = getattr(exc, "reason", "") or ""
        log(f"HTTP {exc.code}：{details}")
        if request_id is not None:
            emit(
                error_response(
                    request_id,
                    -32000,
                    f"Coda MCP 请求失败（HTTP {exc.code}）：{details or '请检查令牌与端点地址'}",
                )
            )
        return session_id
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        log(f"连接 Coda MCP 端点失败：{reason}")
        if request_id is not None:
            emit(
                error_response(
                    request_id,
                    -32000,
                    f"无法连接 Coda MCP 服务（{url}）：{reason}",
                )
            )
        return session_id


def main() -> int:
    url = (os.environ.get(ENV_URL) or DEFAULT_URL).strip()
    token = (os.environ.get(ENV_TOKEN) or "").strip()
    timeout = parse_timeout(os.environ.get(ENV_TIMEOUT))
    session_id = ""
    log(f"using endpoint {url}")
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            emit(error_response(None, -32700, "JSON 解析失败（Parse error）"))
            continue
        session_id = forward(url, token, timeout, payload, session_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
