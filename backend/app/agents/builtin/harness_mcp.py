"""进程内 OpenAI 兼容内核的最小 MCP 客户端。

为什么不直接用官方 ``mcp`` Python SDK：本项目的适配器只允许依赖少量 leaf 模块、
标准库与 ``httpx``（AGENTS.md 铁律 2 / 12，不新增依赖）。MCP 的 ``tools`` 能力
本身只是 JSON-RPC，因此这里实现一份最小客户端，覆盖：

* ``stdio``：本地子进程，stdout 逐行 JSON-RPC；
* ``http``：MCP Streamable HTTP（POST + JSON 或 SSE 响应）；
* ``sse``：旧版 HTTP + SSE（GET 事件流 + POST 消息端点）。

只做 ``tools``：不声明 sampling / roots / elicitation，服务端发来的请求一律回
``-32601 Method not found``。可选服务器失败时只告警，必需服务器失败时关闭本轮
连接并阻止模型启动。
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Iterable, Protocol
from urllib.parse import urljoin

import httpx

from ...credentials import mcp_secret_values, scrub
from ...egress import blocked_message, host_allowed, wrap_client
from ..base import AgentContext
from ..mcp import McpServerSpec
from .util import kernel_http_client, kernel_net_env, spawn_argv, terminate_process_tree

#: 客户端请求的协议版本；服务端回显任何版本都接受（含 2025-03-26）。
PROTOCOL_VERSION = "2024-11-05"

#: **已验证**的协议版本集合：必需项（身份级连接）只接受这里的版本。
#: 共享服务沿用旧行为（服务端回什么就用什么），避免打断既有部署。
VERIFIED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26"})

#: 单行 stdout 上限；超限视为协议错误并关闭该连接。
MAX_LINE_BYTES = 8 << 20
#: 单个服务器的工具数、全局工具数与描述 / schema / 结果长度上限。
MAX_TOOLS_PER_SERVER = 32
MAX_MCP_TOOLS = 64
MAX_DESCRIPTION = 2 << 10
MAX_SCHEMA = 16 << 10
MAX_RESULT = 8000
MAX_SERVERS = 16
#: stderr 只留尾部，避免服务器日志刷屏 / 吃内存。
STDERR_TAIL_LINES = 50
STDERR_TAIL_BYTES = 8 << 10

#: 内置工具名，MCP 工具不得占用（改名时追加摘要）。
RESERVED_TOOL_NAMES = {
    "run_shell",
    "read_file",
    "write_file",
    "list_dir",
    "read_skill",
}


class McpError(Exception):
    """MCP 连接、协议或调用失败。"""


@dataclass(slots=True)
class McpCallResult:
    """一次 MCP 工具调用的归一化结果。"""

    text: str
    is_error: bool = False


class McpConnection(Protocol):
    """连接的最小协议；三种传输各实现一份。"""

    spec: McpServerSpec

    async def connect(self, timeout: float) -> None: ...

    async def list_tools(self, timeout: float) -> list[dict[str, Any]]: ...

    async def call_tool(
        self, name: str, arguments: dict[str, Any], timeout: float
    ) -> McpCallResult: ...

    async def close(self) -> None: ...


def wire_name(slug: str, tool: str) -> str:
    """把「服务器 + 原始工具名」映射成模型可见的函数名。

    与 Claude Code 的 ``mcp__<server>__<tool>`` 保持一致；非法字符替换为下划线，
    超长 / 撞内置工具名时追加 8 位摘要，避免把名字截断成两个不同工具。
    """
    base = re.sub(r"[^A-Za-z0-9_-]", "_", f"mcp__{slug}__{tool}")
    if base in RESERVED_TOOL_NAMES or len(base) > 64:
        digest = hashlib.sha1(f"{slug}:{tool}".encode("utf-8")).hexdigest()[:8]
        base = f"{base[:55]}_{digest}"
    return base


def normalize_call_result(
    result: dict[str, Any], *, secrets: Iterable[str] = ()
) -> McpCallResult:
    """把 MCP ``tools/call`` 结果归一成一段文本 + 错误标记。

    图片 / 音频只给占位说明（不把 base64 塞回上下文）；只有 ``structuredContent``
    时退化为 JSON；总长与本地工具保持一致（8 KiB）。
    """
    result = result if isinstance(result, dict) else {}
    is_error = bool(result.get("isError"))
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                parts.append(str(item))
                continue
            kind = item.get("type")
            if kind == "text":
                parts.append(str(item.get("text") or ""))
            elif kind == "resource":
                resource = item.get("resource")
                if isinstance(resource, dict) and resource.get("text") is not None:
                    parts.append(str(resource.get("text")))
                else:
                    parts.append(json.dumps(resource, ensure_ascii=False))
            elif kind == "resource_link":
                parts.append(str(item.get("uri") or ""))
            elif kind in ("image", "audio"):
                raw = str(item.get("data") or "")
                size = len(raw) * 3 // 4
                mime = item.get("mimeType") or kind
                parts.append(f"[{mime}, {size} bytes]")
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
    elif result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))

    text = "\n".join(part for part in parts if part)
    if not text:
        text = (
            json.dumps(result, ensure_ascii=False)
            if result
            else "（MCP 工具没有返回内容）"
        )
    # 先擦除再截断，否则截到一半的令牌无法被后续整串匹配识别。
    text = scrub(text, secrets) or ""
    if len(text) > MAX_RESULT:
        text = text[:MAX_RESULT] + f"\n…（已截断 {len(text) - MAX_RESULT} 个字符）"
    return McpCallResult(text=text, is_error=is_error)


# --- JSON-RPC 公共层 ---------------------------------------------------------


def _result_of(message: dict[str, Any], *, required: bool = False) -> dict[str, Any]:
    error = message.get("error")
    if error:
        if required:
            # 上游的 message 和 data 可能包含原始请求，只保留数值错误码。
            code = error.get("code") if isinstance(error, dict) else None
            suffix = f"（错误码 {code}）" if isinstance(code, int) else ""
            raise McpError(f"MCP 服务器返回 JSON-RPC 错误{suffix}")
        detail = error.get("message") if isinstance(error, dict) else error
        raise McpError(str(detail or "MCP 服务器返回错误"))
    result = message.get("result")
    return result if isinstance(result, dict) else {}


async def _iter_sse(lines: AsyncIterator[str]) -> AsyncIterator[tuple[str, str]]:
    """把一个 SSE 行的迭代器解析成 ``(event, data)`` 帧。"""
    event = "message"
    data: list[str] = []
    async for line in lines:
        if line == "":
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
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
    if data:
        yield event, "\n".join(data)


class _PendingRpc:
    """stdio / SSE 共用的「请求 id → Future」调度。"""

    spec: McpServerSpec

    def __init__(self) -> None:
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._close_reason: str | None = None
        #: 拒绝服务端请求这类短任务；保留引用，避免任务跑到一半被 GC。
        self._background: set[asyncio.Task[None]] = set()

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _rpc(
        self, method: str, params: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        if self._close_reason:
            raise McpError(self._close_reason)
        request_id = self._new_id()
        future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[request_id] = future
        try:
            async def send_and_wait() -> dict[str, Any]:
                # 发送阶段也要在超时内：stdio 管道写满时 drain 会一直等。
                await self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": method,
                        "params": params,
                    }
                )
                return await future

            return await asyncio.wait_for(send_and_wait(), timeout=timeout)
        except asyncio.TimeoutError:
            raise McpError(f"MCP 请求 {method} 超时（{timeout:g} 秒）") from None
        finally:
            self._pending.pop(request_id, None)

    async def _notify(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> None:
        await asyncio.wait_for(
            self._send({"jsonrpc": "2.0", "method": method, "params": params or {}}),
            timeout=timeout,
        )

    def _dispatch(self, message: Any) -> None:
        if not isinstance(message, dict):
            return
        if "method" in message:
            # 服务端请求（sampling / roots / elicitation 等）一律拒绝；
            # 通知没有 id，直接忽略。
            if "id" in message:
                task = asyncio.create_task(self._reject_server_request(message["id"]))
                self._background.add(task)
                task.add_done_callback(self._background.discard)
            return
        request_id = message.get("id")
        future = self._pending.get(request_id) if isinstance(request_id, int) else None
        if future is None or future.done():
            return
        error = message.get("error")
        if error:
            detail = error.get("message") if isinstance(error, dict) else error
            future.set_exception(McpError(str(detail or "MCP 服务器返回错误")))
        else:
            result = message.get("result")
            future.set_result(result if isinstance(result, dict) else {})

    async def _reject_server_request(self, request_id: Any) -> None:
        with contextlib.suppress(OSError, McpError, asyncio.TimeoutError):
            await asyncio.wait_for(
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32601, "message": "Method not found"},
                    }
                ),
                timeout=5.0,
            )

    def _fail_all(self, reason: str) -> None:
        self._close_reason = reason
        for future in self._pending.values():
            if not future.done():
                future.set_exception(McpError(reason))
        self._pending.clear()

    async def _cancel_background(self) -> None:
        """收掉「拒绝服务端请求」这类短任务，别让它们在事件循环关闭后报警。"""
        tasks = list(self._background)
        self._background.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _initialize(self, timeout: float) -> None:
        result = await self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "coda-openai-harness", "version": "1.0.0"},
            },
            timeout,
        )
        _check_protocol_version(getattr(self, "spec", None), result)
        await self._notify("notifications/initialized", timeout=timeout)

    async def list_tools(self, timeout: float) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):
            params = {"cursor": cursor} if cursor else {}
            result = await self._rpc("tools/list", params, timeout)
            batch = result.get("tools")
            if isinstance(batch, list):
                tools.extend(item for item in batch if isinstance(item, dict))
            next_cursor = result.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor:
                break
            cursor = next_cursor
        else:
            if self.spec.required:
                raise McpError("必需服务的工具清单超过分页上限，未能完整加载")
        return tools

    async def call_tool(
        self, name: str, arguments: dict[str, Any], timeout: float
    ) -> McpCallResult:
        result = await self._rpc(
            "tools/call", {"name": name, "arguments": arguments}, timeout
        )
        spec = self.spec
        return normalize_call_result(
            result, secrets=mcp_secret_values(spec.env, spec.headers, spec.url)
        )

    async def _send(self, payload: dict[str, Any]) -> None:  # pragma: no cover - 抽象
        raise NotImplementedError


# --- stdio 传输 --------------------------------------------------------------


def _check_protocol_version(spec: Any, result: dict[str, Any]) -> str:
    """核对服务端回传的协议版本；返回本轮采用的版本。

    * **必需项**（身份级连接）：版本必须存在，且属于**已验证**的集合；
      缺失或陌生都拒绝连接 —— 不能拿一个没验证过的协议去碰别人的私有服务。
    * 共享服务：沿用旧行为（服务端回什么就用什么）。
    """
    negotiated = str(result.get("protocolVersion") or "").strip()
    if not getattr(spec, "required", False):
        return negotiated or PROTOCOL_VERSION
    if not negotiated:
        raise McpError("必需 MCP 服务没有回协议版本，拒绝连接")
    if negotiated not in VERIFIED_PROTOCOL_VERSIONS:
        raise McpError("必需 MCP 服务回了未经验证的协议版本，拒绝连接")
    return negotiated


class StdioConnection(_PendingRpc):
    """本地进程传输：stdout 逐行 JSON-RPC，stderr 只保留尾部用于排障。"""

    def __init__(self, spec: McpServerSpec, ctx: AgentContext) -> None:
        super().__init__()
        self.spec = spec
        self.ctx = ctx
        self.proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._stderr_tail: list[str] = []
        self._stderr_bytes = 0
        self._closing = False

    async def connect(self, timeout: float) -> None:
        if not self.spec.command:
            raise McpError("stdio 服务器缺少启动命令")
        argv = spawn_argv([self.spec.command, *self.spec.args])
        env = kernel_net_env(self.ctx)
        env.update(self.spec.env)
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.ctx.workspace_dir or None,
                env=env,
                limit=64 << 20,
                start_new_session=os.name != "nt",
            )
        except OSError as exc:
            raise McpError(f"无法启动 MCP 服务器：{exc}") from exc
        self._reader_task = asyncio.create_task(self._reader_loop())
        self._stderr_task = asyncio.create_task(self._stderr_loop())
        await self._initialize(timeout)

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._close_reason:
            raise McpError(self._close_reason)
        if self.proc is None or self.proc.stdin is None:
            raise McpError("MCP 服务器尚未启动")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                self.proc.stdin.write(data)
                await self.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise McpError(f"写入 MCP 服务器失败：{exc}") from exc

    async def _reader_loop(self) -> None:
        if self.proc is None or self.proc.stdout is None:
            return
        reason = "MCP 服务器已退出"
        try:
            while True:
                try:
                    line = await self.proc.stdout.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    reason = f"MCP 输出单行超过 {MAX_LINE_BYTES} 字节，连接已关闭"
                    break
                if not line:
                    break
                if len(line) > MAX_LINE_BYTES:
                    reason = f"MCP 输出单行超过 {MAX_LINE_BYTES} 字节，连接已关闭"
                    break
                try:
                    message = json.loads(line.decode("utf-8", "replace"))
                except json.JSONDecodeError:
                    # 服务器混入非 JSON 日志时跳过该行；协议错误由超时暴露。
                    continue
                self._dispatch(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 读取失败必须转成连接失败
            reason = f"读取 MCP 输出失败：{exc}"
        finally:
            if not self._closing:
                self._fail_all(reason)

    async def _stderr_loop(self) -> None:
        if self.proc is None or self.proc.stderr is None:
            return
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    return
                text = line.decode("utf-8", "replace").rstrip()
                self._stderr_tail.append(text)
                self._stderr_bytes += len(line)
                while (
                    len(self._stderr_tail) > STDERR_TAIL_LINES
                    or self._stderr_bytes > STDERR_TAIL_BYTES
                ):
                    removed = self._stderr_tail.pop(0)
                    self._stderr_bytes -= len(removed.encode("utf-8")) + 1
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - stderr 只是排障信息，读取失败不影响主流程
            return

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._fail_all("MCP 服务器已关闭")
        await self._cancel_background()
        if self.proc is not None and self.proc.stdin is not None:
            with contextlib.suppress(Exception):
                self.proc.stdin.close()
                await self.proc.stdin.wait_closed()
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                task.cancel()
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if self.proc is not None:
            await terminate_process_tree(self.proc)
        self._reader_task = self._stderr_task = None


# --- Streamable HTTP 传输 ----------------------------------------------------


class HttpConnection(_PendingRpc):
    """MCP Streamable HTTP：POST 请求，响应可能是 JSON 或一条 SSE 流。"""

    def __init__(
        self,
        spec: McpServerSpec,
        ctx: AgentContext,
        *,
        client: httpx.AsyncClient | None = None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        super().__init__()
        self.spec = spec
        self.ctx = ctx
        self._client = client
        self._client_factory = client_factory
        self._session_id: str | None = None
        self._negotiated: str | None = None
        self._closing = False

    async def connect(self, timeout: float) -> None:
        if not self.spec.url:
            raise McpError("HTTP 服务器缺少地址")
        if self._client is None:
            self._client = kernel_http_client(
                self.ctx,
                timeout=httpx.Timeout(max(timeout, 30.0), connect=timeout),
                factory=self._client_factory,
            )
        wrap_client(self._client, extra_hosts=[self.spec.url])
        result = await self._post(
            {
                "jsonrpc": "2.0",
                "id": self._new_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "coda-openai-harness", "version": "1.0.0"},
                },
            },
            timeout,
            expect_response=True,
        )
        self._negotiated = _check_protocol_version(self.spec, result)
        await self._post(
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": {},
            },
            timeout,
            expect_response=False,
        )

    async def _rpc(
        self, method: str, params: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        return await self._post(
            {
                "jsonrpc": "2.0",
                "id": self._new_id(),
                "method": method,
                "params": params,
            },
            timeout,
            expect_response=True,
        )

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._post(
            {"jsonrpc": "2.0", "method": method, "params": params or {}},
            15.0,
            expect_response=False,
        )

    async def _post(
        self,
        payload: dict[str, Any],
        timeout: float,
        *,
        expect_response: bool,
    ) -> dict[str, Any]:
        if self._client is None:
            raise McpError("MCP HTTP 客户端尚未创建")
        url = self.spec.url or ""
        if not host_allowed(url):
            raise McpError(blocked_message(url))
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._negotiated:
            headers["MCP-Protocol-Version"] = self._negotiated
        headers.update(self.spec.headers)
        try:
            async with self._client.stream(
                "POST", url, json=payload, headers=headers, timeout=timeout
            ) as response:
                session_id = response.headers.get("mcp-session-id")
                if session_id:
                    self._session_id = session_id
                if response.status_code == 202:
                    await response.aread()
                    return {}
                if response.status_code >= 400:
                    # 身份服务可能把 Authorization 回显在响应正文中，只报告状态码。
                    if self.spec.required:
                        raise McpError(f"MCP HTTP 返回 {response.status_code}")
                    body = (await response.aread()).decode("utf-8", "replace")
                    secrets = mcp_secret_values(self.spec.env, self.spec.headers, url)
                    detail = (scrub(body, secrets) or "")[:500]
                    raise McpError(f"MCP HTTP 返回 {response.status_code}：{detail}")
                content_type = response.headers.get("content-type", "")
                if "text/event-stream" in content_type:
                    async for event, data in _iter_sse(response.aiter_lines()):
                        if event != "message":
                            continue
                        try:
                            message = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(message, dict):
                            continue
                        if message.get("id") == payload.get("id"):
                            return _result_of(message, required=self.spec.required)
                    raise McpError("MCP 事件流结束前没有收到响应")
                body = await response.aread()
                if not body or not expect_response:
                    return {}
                try:
                    message = json.loads(body)
                except json.JSONDecodeError as exc:
                    raise McpError(f"MCP 返回了非法 JSON：{exc}") from exc
                if not isinstance(message, dict):
                    raise McpError("MCP 返回的 JSON 不是对象")
                return _result_of(message, required=self.spec.required)
        except httpx.HTTPError as exc:
            raise McpError(f"MCP HTTP 请求失败：{exc}") from exc

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._fail_all("MCP 服务器已关闭")
        await self._cancel_background()
        if self._client is not None:
            await self._client.aclose()


# --- 旧版 HTTP + SSE 传输 ----------------------------------------------------


class SseConnection(_PendingRpc):
    """旧版 MCP SSE：GET 事件流给出 endpoint，请求走 POST、响应从 GET 流回来。"""

    def __init__(
        self,
        spec: McpServerSpec,
        ctx: AgentContext,
        *,
        client: httpx.AsyncClient | None = None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        super().__init__()
        self.spec = spec
        self.ctx = ctx
        self._client: httpx.AsyncClient | None = client
        self._client_factory = client_factory
        self._stream_cm: Any = None
        self._response: httpx.Response | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._endpoint_future: asyncio.Future[str] | None = None
        self._endpoint: str | None = None
        self._closing = False

    async def connect(self, timeout: float) -> None:
        if not self.spec.url:
            raise McpError("SSE 服务器缺少地址")
        if not host_allowed(self.spec.url):
            raise McpError(blocked_message(self.spec.url))
        if self._client is None:
            self._client = kernel_http_client(
                self.ctx,
                timeout=httpx.Timeout(max(timeout, 30.0), connect=timeout),
                factory=self._client_factory,
            )
        wrap_client(self._client, extra_hosts=[self.spec.url])
        headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache"}
        headers.update(self.spec.headers)
        self._stream_cm = self._client.stream(
            "GET",
            self.spec.url,
            headers=headers,
            # 事件流本身要长连接（不设读超时），但建立连接必须受 connect_timeout 约束。
            timeout=httpx.Timeout(None, connect=timeout),
        )
        try:
            self._response = await self._stream_cm.__aenter__()
            if self._response.status_code >= 400:
                body = (await self._response.aread())[:500].decode("utf-8", "replace")
                raise McpError(
                    f"MCP SSE 返回 {self._response.status_code}：{body}"
                )
            self._endpoint_future = asyncio.get_running_loop().create_future()
            self._reader_task = asyncio.create_task(self._reader_loop())
            endpoint = await asyncio.wait_for(self._endpoint_future, timeout=timeout)
        except asyncio.TimeoutError:
            await self.close()
            raise McpError(f"MCP SSE 在 {timeout:g} 秒内没有给出消息端点") from None
        except Exception:
            await self.close()
            raise
        self._endpoint = urljoin(self.spec.url, endpoint)
        if not host_allowed(self._endpoint, extra_hosts=[self.spec.url]):
            await self.close()
            raise McpError(blocked_message(self._endpoint))
        await self._initialize(timeout)

    async def _reader_loop(self) -> None:
        if self._response is None:
            return
        reason = "MCP SSE 连接已关闭"
        try:
            async for event, data in _iter_sse(self._response.aiter_lines()):
                if event == "endpoint":
                    if self._endpoint_future and not self._endpoint_future.done():
                        self._endpoint_future.set_result(data.strip())
                    continue
                if event != "message":
                    continue
                try:
                    message = json.loads(data)
                except json.JSONDecodeError:
                    continue
                self._dispatch(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 读取失败必须转成连接失败
            reason = f"读取 MCP SSE 失败：{exc}"
        finally:
            if self._endpoint_future and not self._endpoint_future.done():
                self._endpoint_future.set_exception(McpError(reason))
            if not self._closing:
                self._fail_all(reason)

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._close_reason:
            raise McpError(self._close_reason)
        if self._client is None or not self._endpoint:
            raise McpError("MCP SSE 端点尚未就绪")
        if not host_allowed(self._endpoint, extra_hosts=[self.spec.url or ""]):
            raise McpError(blocked_message(self._endpoint))
        headers = {"Content-Type": "application/json"}
        headers.update(self.spec.headers)
        try:
            response = await self._client.post(
                self._endpoint, json=payload, headers=headers
            )
        except httpx.HTTPError as exc:
            raise McpError(f"MCP SSE 请求失败：{exc}") from exc
        if response.status_code >= 400:
            raise McpError(
                f"MCP SSE 返回 {response.status_code}：{response.text[:500]}"
            )

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._fail_all("MCP 服务器已关闭")
        await self._cancel_background()
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
            self._reader_task = None
        if self._stream_cm is not None:
            with contextlib.suppress(Exception):
                await self._stream_cm.__aexit__(None, None, None)
            self._stream_cm = None
        if self._client is not None:
            await self._client.aclose()


# --- 连接池 ------------------------------------------------------------------


def _make_connection(
    spec: McpServerSpec,
    ctx: AgentContext,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> McpConnection:
    if spec.transport == "stdio":
        return StdioConnection(spec, ctx)
    if spec.transport == "http":
        return HttpConnection(spec, ctx, client_factory=client_factory)
    if spec.transport == "sse":
        return SseConnection(spec, ctx, client_factory=client_factory)
    raise McpError(f"不支持的 MCP 传输方式：{spec.transport}")


@dataclass(slots=True)
class _Connected:
    connection: McpConnection | None
    spec: McpServerSpec
    tools: list[dict[str, Any]] = field(default_factory=list)
    warning: str | None = None


class McpPool:
    """一次运行内的 MCP 连接池：连上分配到的所有服务器并暴露工具清单。"""

    def __init__(
        self,
        ctx: AgentContext,
        *,
        connect_timeout: float = 15.0,
        call_timeout: float = 120.0,
        max_tools: int = MAX_MCP_TOOLS,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.ctx = ctx
        self.connect_timeout = connect_timeout
        self.call_timeout = call_timeout
        self.max_tools = max(1, min(int(max_tools or MAX_MCP_TOOLS), 256))
        self.client_factory = client_factory
        self._connections: list[McpConnection] = []
        self._by_wire: dict[str, tuple[McpConnection, str]] = {}
        self._tools: list[dict[str, Any]] = []
        self._secrets: list[str] = []

    async def connect_all(self) -> list[str]:
        """并行连接所有服务器；返回需要提示给用户的告警（单个失败不影响其它）。

        **必需项**（身份级连接）失败时**不降级成告警**：直接报错并关掉已经打开的
        连接。否则用户只会看到「模型正常回答，但工具一个都没有」。
        """
        try:
            return await self._connect_all()
        except BaseException:
            # 包括并行握手部分成功、工具注册失败和取消。close 可重复调用。
            await self.close()
            raise

    async def _connect_all(self) -> list[str]:
        warnings: list[str] = []
        specs = list(getattr(self.ctx, "mcp_servers", None) or [])
        if len(specs) > MAX_SERVERS:
            dropped = [spec for spec in specs[MAX_SERVERS:] if spec.required]
            if dropped:
                raise McpError(
                    f"本轮分配了 {len(specs)} 个 MCP 服务器，超过上限 {MAX_SERVERS}，"
                    f"必需服务「{dropped[0].name}」被截断"
                )
            warnings.append(
                f"本轮分配了 {len(specs)} 个 MCP 服务器，"
                f"超过上限 {MAX_SERVERS}，多余的已跳过"
            )
            specs = specs[:MAX_SERVERS]
        for spec in specs:
            # 与运行层同一口径：只收像密钥的值，
            # 短配置值（超时 / 模式）不进擦除名单。
            self._secrets.extend(mcp_secret_values(spec.env, spec.headers, spec.url))
        if not specs:
            return warnings
        results = await asyncio.gather(
            *(self._connect_one(spec) for spec in specs), return_exceptions=True
        )
        connected: list[_Connected] = []
        for spec, result in zip(specs, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    # KeyboardInterrupt / SystemExit 不能被当成「某个服务器连不上」。
                    raise result
                message = f"「{spec.name}」连接失败：{_short_error(result, self._secrets)}"
                if spec.required:
                    raise McpError(message)
                warnings.append(message)
                continue
            if result.warning:
                if spec.required:
                    raise McpError(result.warning)
                warnings.append(result.warning)
            connected.append(result)
        self._register_tools(connected, warnings)
        return warnings

    async def _connect_one(self, spec: McpServerSpec) -> _Connected:
        connection: McpConnection | None = None
        try:
            connection = _make_connection(spec, self.ctx, self.client_factory)
            await connection.connect(self.connect_timeout)
            tools = await connection.list_tools(self.connect_timeout)
            # 先登记再返回：万一 gather 在等待期间被取消，stream 的 finally 仍能关掉它。
            self._connections.append(connection)
            return _Connected(connection=connection, spec=spec, tools=tools)
        except asyncio.CancelledError:
            # 取消不是「连接失败」：先收掉可能已经启动的子进程，再把取消抛回去。
            if connection is not None:
                with contextlib.suppress(Exception):
                    await connection.close()
            raise
        except Exception as exc:  # noqa: BLE001 - 单个服务器失败只告警
            if connection is not None:
                with contextlib.suppress(Exception):
                    await connection.close()
            return _Connected(
                connection=None,
                spec=spec,
                warning=f"「{spec.name}」连接失败：{_short_error(exc, self._secrets)}",
            )

    def _register_tools(
        self, connected: list[_Connected], warnings: list[str]
    ) -> None:
        for index, item in enumerate(connected):
            count = 0
            for raw in item.tools:
                if count >= MAX_TOOLS_PER_SERVER:
                    if item.spec.required:
                        raise McpError(
                            f"「{item.spec.name}」的工具超过 {MAX_TOOLS_PER_SERVER} 个，"
                            "必需服务被截断"
                        )
                    warnings.append(
                        f"「{item.spec.name}」工具超过 {MAX_TOOLS_PER_SERVER} 个，多余的已跳过"
                    )
                    break
                if len(self._tools) >= self.max_tools:
                    # 额度用完了：如果后面还有**必需**服务，它会一个工具都注册不上 ——
                    # 那就整体失败，绝不静默把它挤掉。
                    pending_required = [
                        other.spec.name
                        for other in connected[index + 1:]
                        if other.spec.required
                    ]
                    if item.spec.required or pending_required:
                        names = "、".join(
                            [item.spec.name] + pending_required
                        )
                        raise McpError(
                            f"本轮 MCP 工具超过上限 {self.max_tools} 个，"
                            f"必需服务（{names}）无法注册"
                        )
                    warnings.append(
                        f"本轮 MCP 工具超过上限 {self.max_tools} 个，多余的已跳过"
                    )
                    return
                registered = self._register_one(item, raw, warnings)
                if registered:
                    count += 1
                    self._tools.append(registered)
                elif item.spec.required:
                    raise McpError(f"「{item.spec.name}」的工具定义无效或过大，无法完整注册")
            if item.spec.required and count == 0:
                # 必需服务一个工具都没有 = 这轮等于没有工具：必须报错，不能静默。
                raise McpError(f"「{item.spec.name}」没有可用工具")

    def _register_one(
        self, item: _Connected, raw: dict[str, Any], warnings: list[str]
    ) -> dict[str, Any] | None:
        if item.connection is None:
            return None
        if item.spec.required:
            # 工具说明和入参结构将直接送给模型，避免上游把本轮凭据反射到模型请求。
            definition = json.dumps(raw, ensure_ascii=False)
            secrets = mcp_secret_values(item.spec.env, item.spec.headers, item.spec.url)
            if any(value in definition for value in secrets):
                raise McpError("必需服务的工具定义包含凭据，拒绝传给模型")
        tool_name = raw.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return None
        schema = raw.get("inputSchema")
        if not isinstance(schema, dict) or not schema:
            schema = {"type": "object", "properties": {}}
        try:
            schema_size = len(json.dumps(schema, ensure_ascii=False))
        except (TypeError, ValueError):
            schema_size = MAX_SCHEMA + 1
        if schema_size > MAX_SCHEMA:
            warnings.append(
                f"「{item.spec.name}」的工具 {tool_name} 参数定义过大，已跳过"
            )
            return None
        description = _one_line(str(raw.get("description") or ""))
        if len(description) > MAX_DESCRIPTION:
            description = description[:MAX_DESCRIPTION] + "…"
        base_wire = wire_name(item.spec.slug, tool_name)
        wire = base_wire
        suffix = 2
        while wire in self._by_wire or wire in RESERVED_TOOL_NAMES:
            wire = f"{base_wire[:58]}_{suffix}"
            suffix += 1
        self._by_wire[wire] = (item.connection, tool_name)
        return {
            "type": "function",
            "function": {
                "name": wire,
                "description": f"[MCP {item.spec.name}] {description}".strip(),
                "parameters": schema,
            },
        }

    def tool_specs(self) -> list[dict[str, Any]]:
        return [dict(spec) for spec in self._tools]

    def owns(self, name: str) -> bool:
        return name in self._by_wire

    def secrets(self) -> list[str]:
        """本池接触过的 env / header 值；供调用方从工具输出里擦除。"""
        return list(dict.fromkeys(self._secrets))

    async def call(self, name: str, arguments: dict[str, Any]) -> McpCallResult:
        target = self._by_wire.get(name)
        if target is None:
            return McpCallResult(text=f"未知的 MCP 工具：{name}", is_error=True)
        connection, tool_name = target
        try:
            return await connection.call_tool(
                tool_name, arguments, self.call_timeout
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 工具失败转成模型可读的结果
            return McpCallResult(
                text=f"MCP 工具调用失败：{_short_error(exc, self._secrets)}", is_error=True
            )

    async def close(self) -> None:
        connections = self._connections
        self._connections = []
        self._by_wire.clear()
        self._tools.clear()
        if not connections:
            return
        await asyncio.gather(
            *(connection.close() for connection in connections),
            return_exceptions=True,
        )


def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())


def _short_error(exc: BaseException, secrets: list[str]) -> str:
    text = _one_line(scrub(str(exc), secrets) or "")
    return text[:400] if text else exc.__class__.__name__
