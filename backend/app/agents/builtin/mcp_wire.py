"""MCP 传输层的**原始 JSON-RPC** 共享叶子（标准库 + httpx）。

``harness_mcp.py`` 面向模型做工具归一化；本模块只保留连接、请求 ID、会话与
原始 JSON-RPC 结果，供本机受管桥透明转发工具名、输入结构、结构化内容、图片与
``isError``，不做改名或截断。这里不接触数据库会话、整轮凭据或平台设置。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncIterator
from urllib.parse import urljoin, urlsplit

import httpx

logger = logging.getLogger("coda")


class RawWireError(Exception):
    """传输、协议或上游 JSON-RPC 错误（消息可公开，不含 URL / 头 / 令牌）。"""

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


async def iter_sse_frames(
    lines: AsyncIterator[str],
    *,
    max_bytes: int | None = None,
) -> AsyncIterator[tuple[str, str]]:
    """把一个 SSE 行的迭代器解析成 ``(event, data)`` 帧。

    这是全平台**唯一**的 SSE 帧解析实现：``harness_mcp`` 与桥接共用它，避免两份
    客户端各写一套解析而逐渐漂移。``max_bytes`` 给定时按单个事件的 data 累计限长。
    """
    event = "message"
    data: list[str] = []
    data_bytes = 0
    async for line in lines:
        if line == "":
            if data:
                yield event, "\n".join(data)
            event, data, data_bytes = "message", [], 0
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
            data_bytes += len(value.encode("utf-8"))
            if max_bytes is not None and data_bytes > max_bytes:
                raise RawWireError("上游 MCP 事件超过大小上限")
    if data:
        yield event, "\n".join(data)


async def _iter_decoded_lines(
    response: httpx.Response,
    *,
    max_bytes: int = 1 << 20,
) -> AsyncIterator[str]:
    """把上游 SSE 的原始字节流解成有界、完整的行（先消费完整行再判缓冲上限）。"""
    buffer = bytearray()
    async for chunk in response.aiter_bytes():
        buffer.extend(chunk)
        while True:
            index = buffer.find(b"\n")
            if index < 0:
                break
            raw_line = bytes(buffer[:index])
            del buffer[: index + 1]
            yield raw_line.rstrip(b"\r").decode("utf-8", "replace")
        if len(buffer) > max_bytes:
            raise RawWireError("上游 MCP 事件流超过大小上限")
    if buffer:
        raise RawWireError("上游 MCP 事件流在完整行之前结束")


async def _iter_sse_response(
    response: httpx.Response,
    *,
    max_bytes: int = 1 << 20,
) -> AsyncIterator[tuple[str, str]]:
    """有界读取 SSE 响应：复用 :func:`iter_sse_frames`，不把无限正文读进内存。"""
    async for frame in iter_sse_frames(
        _iter_decoded_lines(response, max_bytes=max_bytes), max_bytes=max_bytes
    ):
        yield frame


def _same_origin(left: str, right: str) -> bool:
    a, b = urlsplit(left), urlsplit(right)
    def _port(part):
        if part.port:
            return part.port
        return 443 if part.scheme == "https" else 80
    return (
        a.scheme.lower() == b.scheme.lower()
        and (a.hostname or "").lower() == (b.hostname or "").lower()
        and _port(a) == _port(b)
    )


class RawSseSession:
    """旧式 HTTP + SSE 的原始 JSON-RPC 会话。

    ``endpoint`` 由服务端事件流给出；只接受与初始地址**同源**的消息端点，
    避免上游把请求引到别的主机。请求 ID 与 pending 状态按会话独立维护。
    """

    def __init__(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        client: httpx.AsyncClient,
        owns_client: bool = False,
    ) -> None:
        self.url = url
        self.headers = dict(headers or {})
        self._client = client
        self._owns_client = owns_client
        self._stream_cm: Any = None
        self._response: httpx.Response | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._endpoint_future: asyncio.Future[str] | None = None
        self._endpoint: str | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._closing = False
        self._background: set[asyncio.Task[None]] = set()

    async def connect(self, timeout: float) -> None:
        # 用单调时钟计算本次连接（TCP + 响应头 + endpoint）的统一截止时间；
        # 只约束握手阶段，建立后的长连接读取不受该超时影响。
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(float(timeout), 0.0)
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise RawWireError("上游旧 SSE 连接超时")
        headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache"}
        headers.update(self.headers)
        self._stream_cm = self._client.stream(
            "GET",
            self.url,
            headers=headers,
            timeout=httpx.Timeout(None, connect=remaining),
            follow_redirects=False,
        )
        stage = "headers"
        try:
            self._response = await asyncio.wait_for(
                self._stream_cm.__aenter__(), timeout=remaining
            )
            if self._response.status_code >= 400:
                raise RawWireError(f"上游旧 SSE 返回 {self._response.status_code}")
            self._endpoint_future = asyncio.get_running_loop().create_future()
            self._reader_task = asyncio.create_task(self._reader_loop())
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            stage = "endpoint"
            endpoint = await asyncio.wait_for(self._endpoint_future, remaining)
        except asyncio.TimeoutError:
            await self.close()
            if stage == "endpoint":
                raise RawWireError(
                    "上游旧 SSE 没有在限定时间内给出消息端点"
                ) from None
            raise RawWireError("上游旧 SSE 等待响应头超时") from None
        except httpx.HTTPError as exc:
            await self.close()
            raise RawWireError(
                f"上游旧 SSE 连接失败：{type(exc).__name__}"
            ) from None
        except BaseException:
            await self.close()
            raise
        resolved = urljoin(self.url, endpoint)
        if not _same_origin(self.url, resolved):
            await self.close()
            raise RawWireError("上游旧 SSE 返回了跨来源消息端点，已拒绝")
        self._endpoint = resolved

    # 与 Streamable HTTP 会话保持同一调用形状（SSE 需要先建立事件流）。
    async def _ensure_connected(self, timeout: float) -> None:
        if not self._endpoint:
            await self.connect(timeout)

    async def _reader_loop(self) -> None:
        if self._response is None:
            return
        reason = "上游旧 SSE 事件流已关闭"
        try:
            async for event, data in _iter_sse_response(self._response):
                if event == "endpoint":
                    if self._endpoint_future and not self._endpoint_future.done():
                        self._endpoint_future.set_result(data.strip())
                    continue
                if event != "message":
                    continue
                try:
                    message = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "method" in message:
                    if "id" in message:
                        task = asyncio.create_task(self._reject_server_request(message["id"]))
                        self._background.add(task)
                        task.add_done_callback(self._background.discard)
                    continue
                request_id = message.get("id")
                future = (
                    self._pending.pop(request_id, None)
                    if isinstance(request_id, int)
                    else None
                )
                if future is None or future.done():
                    continue
                error = message.get("error")
                if error:
                    code = error.get("code") if isinstance(error, dict) else None
                    detail = error.get("message") if isinstance(error, dict) else str(error)
                    future.set_exception(
                        RawWireError(
                            f"上游 MCP 返回错误：{detail or '未知错误'}",
                            code=code if isinstance(code, int) else None,
                        )
                    )
                else:
                    result = message.get("result")
                    future.set_result(result if isinstance(result, dict) else {})
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 读取失败必须转成会话错误
            reason = f"上游旧 SSE 读取失败：{type(exc).__name__}"
        finally:
            if not self._closing:
                self._fail_all(reason)
                if self._endpoint_future and not self._endpoint_future.done():
                    self._endpoint_future.set_exception(RawWireError(reason))

    async def _reject_server_request(self, request_id: Any) -> None:
        try:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": "Method not found"},
                },
                timeout=5.0,
            )
        except Exception as exc:  # noqa: BLE001 - 辅助应答失败只记脱敏诊断
            logger.debug("拒绝上游 MCP 请求失败：%s", type(exc).__name__)

    def _fail_all(self, reason: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(RawWireError(reason))
        self._pending.clear()

    async def _send(self, payload: dict[str, Any], *, timeout: float) -> None:
        if self._closing:
            raise RawWireError("上游旧 SSE 会话已关闭")
        if not self._endpoint:
            raise RawWireError("上游旧 SSE 端点尚未就绪")
        try:
            response = await self._client.post(
                self._endpoint,
                json=payload,
                headers={"Content-Type": "application/json", **self.headers},
                timeout=timeout,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise RawWireError(f"上游旧 SSE 请求失败：{type(exc).__name__}") from None
        if response.status_code >= 400:
            raise RawWireError(f"上游旧 SSE 返回 {response.status_code}")

    async def request(
        self, method: str, params: dict[str, Any] | None, *, timeout: float
    ) -> dict[str, Any]:
        if self._closing:
            raise RawWireError("上游旧 SSE 会话已关闭")
        await self._ensure_connected(timeout)
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params or {},
                },
                timeout=timeout,
            )
            try:
                return await asyncio.wait_for(future, timeout)
            except asyncio.TimeoutError:
                try:
                    await self._send(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/cancelled",
                            "params": {"requestId": request_id, "reason": "timeout"},
                        },
                        timeout=2.0,
                    )
                except Exception as exc:  # noqa: BLE001 - 超时取消失败只记脱敏诊断
                    logger.debug("发送上游 MCP 超时取消通知失败：%s", type(exc).__name__)
                raise RawWireError("上游 MCP 请求超时") from None
            except asyncio.CancelledError:
                try:
                    await asyncio.shield(
                        self._send(
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/cancelled",
                                "params": {"requestId": request_id, "reason": "cancelled"},
                            },
                            timeout=2.0,
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - 取消失败只记脱敏诊断
                    logger.debug("发送上游 MCP 取消通知失败：%s", type(exc).__name__)
                raise
        finally:
            self._pending.pop(request_id, None)

    async def notify(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float
    ) -> None:
        await self._ensure_connected(timeout)
        await self._send(
            {"jsonrpc": "2.0", "method": method, "params": params or {}},
            timeout=timeout,
        )

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._fail_all("上游旧 SSE 会话已关闭")
        for task in list(self._background):
            task.cancel()
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                logger.debug("上游 MCP 读取任务已取消")
            except Exception as exc:  # noqa: BLE001 - 关闭失败只记脱敏诊断
                logger.debug("关闭上游 MCP 读取任务失败：%s", type(exc).__name__)
            self._reader_task = None
        if self._stream_cm is not None:
            try:
                await self._stream_cm.__aexit__(None, None, None)
            except Exception as exc:  # noqa: BLE001 - 关闭失败只记脱敏诊断
                logger.debug("关闭上游 MCP 事件流失败：%s", type(exc).__name__)
            self._stream_cm = None
        if self._owns_client:
            await self._client.aclose()


class RawStreamableHttpSession:
    """Streamable HTTP 的原始 JSON-RPC 会话（JSON 或 SSE 响应都保留原始结果）。"""

    def __init__(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        client: httpx.AsyncClient,
        owns_client: bool = False,
        redact_error_detail: bool = False,
    ) -> None:
        self.url = url
        self.headers = dict(headers or {})
        self._client = client
        self._owns_client = owns_client
        self._redact_error_detail = redact_error_detail
        self._session_id: str | None = None
        self._protocol_version: str | None = None
        self._next_id = 0
        self._closing = False

    def set_protocol_version(self, value: str | None) -> None:
        """由上层协议协商（例如 Harness 的必需版本核对）回填后续请求头版本。"""
        self._protocol_version = value or None

    async def connect(self, timeout: float) -> None:
        # Streamable HTTP 无预先握手连接；initialize 由上层会话发送。
        return None

    async def request(
        self, method: str, params: dict[str, Any] | None, *, timeout: float
    ) -> dict[str, Any]:
        self._next_id += 1
        result = await self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id,
                "method": method,
                "params": params or {},
            },
            timeout=timeout,
        )
        if method == "initialize":
            # 回填协商后的协议版本：后续请求必须带 MCP-Protocol-Version 头。
            negotiated = result.get("protocolVersion")
            if isinstance(negotiated, str) and negotiated:
                self._protocol_version = negotiated
        return result

    async def notify(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float
    ) -> None:
        await self._post(
            {"jsonrpc": "2.0", "method": method, "params": params or {}},
            timeout=timeout,
            expect_response=False,
        )

    async def _post(
        self,
        payload: dict[str, Any],
        *,
        timeout: float,
        expect_response: bool = True,
    ) -> dict[str, Any]:
        if self._closing:
            raise RawWireError("上游 HTTP 会话已关闭")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol_version:
            headers["MCP-Protocol-Version"] = self._protocol_version
        headers.update(self.headers)
        try:
            async with self._client.stream(
                "POST",
                self.url,
                json=payload,
                headers=headers,
                timeout=timeout,
                follow_redirects=False,
            ) as response:
                session_id = response.headers.get("mcp-session-id")
                if session_id:
                    self._session_id = session_id
                if response.status_code == 202:
                    await response.aread()
                    return {}
                if response.status_code >= 400:
                    await response.aread()
                    raise RawWireError(f"上游 MCP HTTP 返回 {response.status_code}")
                content_type = response.headers.get("content-type", "")
                if "text/event-stream" in content_type:
                    async for event, data in _iter_sse_response(response):
                        if event != "message":
                            continue
                        try:
                            message = json.loads(data)
                        except ValueError:
                            continue
                        if isinstance(message, dict) and message.get("id") == payload.get("id"):
                            return _raw_result(
                                message, redact_error_detail=self._redact_error_detail
                            )
                    raise RawWireError("上游 MCP 事件流结束前没有收到响应")
                body = await response.aread()
                if not body or not expect_response:
                    return {}
                try:
                    message = json.loads(body)
                except ValueError:
                    raise RawWireError("上游 MCP 返回了非法 JSON") from None
                if not isinstance(message, dict):
                    raise RawWireError("上游 MCP 返回的 JSON 不是对象")
                return _raw_result(
                    message, redact_error_detail=self._redact_error_detail
                )
        except httpx.HTTPError as exc:
            raise RawWireError(f"上游 MCP HTTP 请求失败：{type(exc).__name__}") from None

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._owns_client:
            await self._client.aclose()


def _raw_result(
    message: dict[str, Any], *, redact_error_detail: bool = False
) -> dict[str, Any]:
    error = message.get("error")
    if error:
        code = error.get("code") if isinstance(error, dict) else None
        error_code = code if isinstance(code, int) else None
        if redact_error_detail:
            # 必需身份服务：不把上游原文（可能回显请求/凭据）交给调用方。
            suffix = f"（错误码 {error_code}）" if error_code is not None else ""
            raise RawWireError(
                f"MCP 服务器返回 JSON-RPC 错误{suffix}", code=error_code
            )
        detail = error.get("message") if isinstance(error, dict) else str(error)
        raise RawWireError(
            f"上游 MCP 返回错误：{detail or '未知错误'}",
            code=error_code,
        )
    result = message.get("result")
    return result if isinstance(result, dict) else {}


def open_raw_session(
    transport: str,
    url: str,
    headers: dict[str, str] | None,
    *,
    client: httpx.AsyncClient,
    owns_client: bool = False,
) -> RawSseSession | RawStreamableHttpSession:
    if transport == "sse":
        return RawSseSession(url, headers, client=client, owns_client=owns_client)
    if transport == "http":
        return RawStreamableHttpSession(url, headers, client=client, owns_client=owns_client)
    raise RawWireError(f"不支持的桥接上游传输方式：{transport}")


__all__ = [
    "RawSseSession",
    "RawStreamableHttpSession",
    "RawWireError",
    "iter_sse_frames",
    "open_raw_session",
]
