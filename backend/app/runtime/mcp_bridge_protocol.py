"""本机受管 MCP 桥的协议层（独立回环应用，不导入主应用公共路由）。

只负责下游 Streamable HTTP 入口与上游 MCP 的原始 JSON-RPC 转换：
校验请求形状、票据/会话、能力、分页与大小限制，保留工具名 / 结构 / 结果 / 错误，
不把上游地址、响应头或会话 ID 暴露给内核。协议代码只接收连接所需数据、
超时与受控 HTTP 客户端，不接触数据库会话或整轮凭据。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import weakref
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from ..agents.builtin.mcp_wire import RawWireError

logger = logging.getLogger("coda")

#: 明确支持的 MCP 协议版本；格式正确但不在集合内的版本按规范协商回最新支持版本。
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26"})
#: 下游协商失败（日期格式但未支持）时回给客户端的最新支持版本。
_LATEST_SUPPORTED_PROTOCOL_VERSION = max(SUPPORTED_PROTOCOL_VERSIONS)
_PROTOCOL_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
#: 入口与操作上限（沿用项目既有限额作为起点）。
MAX_BODY_BYTES = 1 << 20
MAX_TOOLS = 32
MAX_PAGES = 20
#: 单条租约允许的并发会话上限，防止同一票据反复 initialize 耗尽上游连接。
MAX_SESSIONS_PER_LEASE = 8
MAX_RESPONSE_BYTES = 512 << 10
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_CALL_TIMEOUT = 60.0
TICKET_PREFIX = "brg_"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class BridgeLeaseView(Protocol):
    """协议层需要的租约最小视图（由 ``runtime/mcp_bridge.py`` 实现）。"""

    lease_id: str
    service_id: str
    slug: str

    def active_now(self) -> bool: ...

    async def validate(self) -> None: ...

    async def open_upstream(self, timeout: float): ...

    def timeout_for(self, operation: str) -> float: ...


class BridgeTicketResolver(Protocol):
    async def resolve_ticket(self, ticket: str) -> BridgeLeaseView | None: ...


class _ProtocolError(Exception):
    def __init__(self, message: str, *, code: int = -32600, status: int = 200) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


@dataclass(slots=True)
class BridgeSession:
    session_id: str
    lease: BridgeLeaseView
    upstream: Any
    #: 下游协商版本（后续请求的 MCP-Protocol-Version 必须与它一致）。
    protocol_version: str
    #: 上游独立协商版本（不冒充下游版本，仅用于核对上游握手结果）。
    upstream_version: str = ""
    tools: list[dict[str, Any]] | None = None
    allowed_tools: set[str] = field(default_factory=set)
    pending: dict[Any, asyncio.Task[dict[str, Any]]] = field(default_factory=dict)
    cancelled_requests: set[Any] = field(default_factory=set)
    closed: bool = False


class BridgeProtocolState:
    """进程内会话表与在途初始化登记；由租约管理器调用 :meth:`close_lease` 回收。"""

    #: 仅作为无租约对象可绑定时有界兜底的最近关闭 id 数量（不影响长驻进程内存）。
    _RECENT_CLOSED_LIMIT = 256

    def __init__(self) -> None:
        self.sessions: dict[str, BridgeSession] = {}
        self._lock = asyncio.Lock()
        self._inflight: dict[str, set[asyncio.Task[Any]]] = {}
        #: 已知租约对象 → 弱引用：关闭标记绑在租约对象上，对象被回收即释放（R7b）。
        self._leases: weakref.WeakValueDictionary[str, Any] = (
            weakref.WeakValueDictionary()
        )
        #: 仅对「只拿到 lease_id、没有对象」的关闭做有界近期兜底，close_all 时清空。
        self._closed_recent: deque[str] = deque()
        self._closed_recent_set: set[str] = set()
        self._closing_all = 0

    def _remember_lease(self, lease: Any) -> None:
        if lease is None:
            return
        lease_id = getattr(lease, "lease_id", None)
        if not isinstance(lease_id, str) or not lease_id:
            return
        try:
            self._leases[lease_id] = lease
        except TypeError:
            # 不支持弱引用的替身（例如 slots 不带 weakref）仍可靠属性标记关闭。
            pass

    def _mark_lease_closed(self, lease_id: str, lease: Any = None) -> None:
        if lease is None:
            try:
                lease = self._leases.get(lease_id)
            except Exception:  # noqa: BLE001 - 弱引用表读取失败按无对象处理
                lease = None
        if lease is not None:
            try:
                setattr(lease, "bridge_closed", True)
            except Exception:  # noqa: BLE001 - 替身不可写属性时退回近期 id 集合
                pass
        if lease_id in self._closed_recent_set:
            return
        if len(self._closed_recent) >= self._RECENT_CLOSED_LIMIT:
            oldest = self._closed_recent.popleft()
            self._closed_recent_set.discard(oldest)
        self._closed_recent.append(lease_id)
        self._closed_recent_set.add(lease_id)

    def _closed_by_id(self, lease_id: str) -> bool:
        try:
            lease = self._leases.get(lease_id)
        except Exception:  # noqa: BLE001
            lease = None
        if lease is not None and bool(getattr(lease, "bridge_closed", False)):
            return True
        return lease_id in self._closed_recent_set

    async def register_inflight(
        self,
        lease_id: str,
        task: asyncio.Task[Any],
        *,
        limit: int | None = None,
        lease: Any = None,
    ) -> str:
        """登记在途初始化任务；返回 ``ok`` / ``closed`` / ``limit``。"""
        self._remember_lease(lease)
        async with self._lock:
            if (
                self._closing_all
                or self._closed_by_id(lease_id)
                or (lease is not None and bool(getattr(lease, "bridge_closed", False)))
            ):
                return "closed"
            bucket = self._inflight.setdefault(lease_id, set())
            if limit is not None:
                active = len(bucket) + sum(
                    1
                    for session in self.sessions.values()
                    if session.lease.lease_id == lease_id and not session.closed
                )
                if active >= limit:
                    if not bucket:
                        self._inflight.pop(lease_id, None)
                    return "limit"
            bucket.add(task)
            return "ok"

    async def unregister_inflight(
        self, lease_id: str, task: asyncio.Task[Any]
    ) -> None:
        async with self._lock:
            bucket = self._inflight.get(lease_id)
            if bucket is None:
                return
            bucket.discard(task)
            if not bucket:
                self._inflight.pop(lease_id, None)

    def is_lease_closed(self, lease: Any) -> bool:
        """租约是否已被关闭（接受 lease 对象或 lease_id）。

        状态绑定在租约对象上；对象被回收后状态一起释放，只保留有界近期 id 兜底。
        """
        if not isinstance(lease, str):
            if bool(getattr(lease, "bridge_closed", False)):
                return True
            lease_id = str(getattr(lease, "lease_id", ""))
        else:
            lease_id = lease
        if self._closing_all:
            return True
        return self._closed_by_id(lease_id)

    def inflight_count(self, lease_id: str | None = None) -> int:
        if lease_id is None:
            return sum(len(bucket) for bucket in self._inflight.values())
        return len(self._inflight.get(lease_id, ()))

    async def publish(self, session: BridgeSession) -> bool:
        """在锁内复核租约有效性并发布会话；与释放互斥，避免遗留会话。"""
        lease = session.lease
        self._remember_lease(lease)
        if (
            self._closing_all
            or bool(getattr(lease, "bridge_closed", False))
            or self._closed_by_id(lease.lease_id)
            or not lease.active_now()
        ):
            return False
        # 授权复核不放在状态锁内，避免外部等待阻塞 release；发布前会在锁内再核对。
        try:
            await lease.validate()
        except asyncio.CancelledError:
            raise
        except Exception:
            return False
        async with self._lock:
            if (
                self._closing_all
                or bool(getattr(lease, "bridge_closed", False))
                or self._closed_by_id(lease.lease_id)
                or not lease.active_now()
            ):
                return False
            self.sessions[session.session_id] = session
            return True

    async def add(self, session: BridgeSession) -> None:
        """兼容旧调用：发布前同样复核租约有效性，失败则回收刚建好的上游。"""
        if not await self.publish(session):
            await _close_bridge_session(session)

    async def get(self, session_id: str) -> BridgeSession | None:
        async with self._lock:
            return self.sessions.get(session_id)

    async def close_session(self, session_id: str) -> bool:
        async with self._lock:
            session = self.sessions.pop(session_id, None)
        if session is None:
            return False
        await _close_bridge_session(session)
        return True

    async def count_for_lease(self, lease_id: str) -> int:
        async with self._lock:
            return sum(
                1
                for session in self.sessions.values()
                if session.lease.lease_id == lease_id and not session.closed
            )

    async def close_lease(self, lease_id: str) -> int:
        async with self._lock:
            # 先禁止该租约的新任务与新发布（关闭标记绑到租约对象；无对象时近期兜底），
            # 再在锁外取消并等待在途任务。
            self._mark_lease_closed(lease_id)
            tasks = list(self._inflight.get(lease_id, ()))
            targets = [
                session
                for session in self.sessions.values()
                if session.lease.lease_id == lease_id
            ]
            for session in targets:
                self._mark_lease_closed(lease_id, session.lease)
                self.sessions.pop(session.session_id, None)
            if not tasks and not targets:
                # 已无任何在途任务/会话：弱引用对象与有界近期标记都不再需要额外保留；
                # 对象若仍存活仍可通过 bridge_closed 拒绝复用（若有对象）。
                pass
        current = asyncio.current_task()
        for task in tasks:
            if task is not current:
                task.cancel()
        waiting = [task for task in tasks if task is not current]
        try:
            if waiting:
                await asyncio.gather(*waiting, return_exceptions=True)
        finally:
            async with self._lock:
                bucket = self._inflight.get(lease_id)
                if bucket is not None:
                    leftover = {
                        task
                        for task in bucket
                        if not task.done() and task is not current
                    }
                    if leftover:
                        self._inflight[lease_id] = leftover
                    else:
                        self._inflight.pop(lease_id, None)
            for session in targets:
                await _close_bridge_session(session)
        return len(targets)

    async def close_all(self) -> None:
        async with self._lock:
            self._closing_all += 1
            known_leases = [session.lease for session in self.sessions.values()]
            try:
                known_leases.extend(list(self._leases.values()))
            except Exception:  # noqa: BLE001 - 弱引用表遍历失败不影响关闭
                pass
            for lease in known_leases:
                lease_id = getattr(lease, "lease_id", None)
                if isinstance(lease_id, str) and lease_id:
                    self._mark_lease_closed(lease_id, lease)
            # close_all 是整进程收口：近期 id 兜底记录一并清空（租约对象自身仍带关闭标记）。
            self._closed_recent.clear()
            self._closed_recent_set.clear()
            targets = list(self.sessions.values())
            tasks = [
                task
                for bucket in self._inflight.values()
                for task in bucket
            ]
            self.sessions.clear()
        current = asyncio.current_task()
        for task in tasks:
            if task is not current:
                task.cancel()
        waiting = [task for task in tasks if task is not current]
        try:
            if waiting:
                await asyncio.gather(*waiting, return_exceptions=True)
        finally:
            for session in targets:
                await _close_bridge_session(session)
            async with self._lock:
                self._closing_all -= 1
                if self._closing_all == 0:
                    self._inflight.clear()


async def _close_bridge_session(session: BridgeSession) -> None:
    if session.closed:
        return
    session.closed = True
    current = asyncio.current_task()
    for task in list(session.pending.values()):
        # 不能取消「正在执行关闭」的当前任务（鉴权失败时会话就是由当前请求关闭的），
        # 否则会让本该返回 403 的请求被 CancelledError 吞掉，且中断上游清理。
        if task is not current:
            task.cancel()
    session.pending.clear()
    try:
        await session.upstream.close()
    except Exception as exc:  # noqa: BLE001 - 清理失败不能掩盖首次异常
        logger.warning(
            "关闭本机桥接会话失败：session=%s 原因=%s",
            session.session_id[:12],
            type(exc).__name__,
        )


def _error(request_id: Any, code: int, message: str, status: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "jsonrpc": "2.0",
            "id": (
                request_id
                if isinstance(request_id, (str, int)) and not isinstance(request_id, bool)
                else None
            ),
            "error": {"code": code, "message": message},
        },
    )


def _result(request_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse(
        status_code=200,
        content={"jsonrpc": "2.0", "id": request_id, "result": result},
    )


def _loopback_request(request: Request) -> bool:
    client = request.client.host if request.client is not None else ""
    if client not in _LOOPBACK_HOSTS:
        return False
    host_header = request.headers.get("host") or ""
    host = urlsplit("//" + host_header).hostname or ""
    if host not in _LOOPBACK_HOSTS:
        return False
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http", "https"):
            return False
        if (parsed.hostname or "") not in _LOOPBACK_HOSTS:
            return False
        host_port = urlsplit("//" + host_header).port
        origin_port = parsed.port
        if host_port is not None and origin_port is not None and host_port != origin_port:
            return False
    return True


def _bearer_token(request: Request) -> str | None:
    raw = (request.headers.get("authorization") or "").strip()
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token if token.startswith(TICKET_PREFIX) else None


async def _read_body(request: Request) -> bytes:
    length_header = request.headers.get("content-length")
    if length_header:
        try:
            if int(length_header) > MAX_BODY_BYTES:
                raise _ProtocolError("请求体过大", code=-32600, status=413)
        except ValueError:
            raise _ProtocolError("Content-Length 不合法", code=-32600, status=400) from None
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise _ProtocolError("请求体过大", code=-32600, status=413)
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_envelope(raw: bytes) -> tuple[dict[str, Any], Any, bool]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _ProtocolError("请求体不是合法 JSON", code=-32700, status=400) from None
    if isinstance(payload, list):
        raise _ProtocolError("不支持批量 JSON-RPC 请求", code=-32600, status=400)
    if not isinstance(payload, dict):
        raise _ProtocolError("JSON-RPC 请求必须是对象", code=-32600, status=400)
    if payload.get("jsonrpc") != "2.0":
        raise _ProtocolError("jsonrpc 必须为 2.0", code=-32600, status=400)
    method = payload.get("method")
    if not isinstance(method, str) or not method.strip():
        raise _ProtocolError("缺少合法的 method", code=-32600, status=400)
    has_id = "id" in payload
    request_id = payload.get("id")
    if has_id and (
        isinstance(request_id, bool) or not isinstance(request_id, (str, int))
    ):
        raise _ProtocolError("id 必须是字符串或整数", code=-32600, status=400)
    params = payload.get("params", {})
    if params is not None and not isinstance(params, (dict, list)):
        raise _ProtocolError("params 必须是对象或数组", code=-32600, status=400)
    return payload, request_id, has_id


def _validate_params_dict(payload: dict[str, Any]) -> dict[str, Any]:
    params = payload.get("params")
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise _ProtocolError("params 必须是对象", code=-32602, status=200)
    return params


def _upstream_tools(result: dict[str, Any]) -> list[dict[str, Any]]:
    capabilities = result.get("capabilities")
    if not isinstance(capabilities, dict) or not isinstance(capabilities.get("tools"), dict):
        raise _ProtocolError("上游 MCP 未声明 tools 能力", code=-32000, status=502)
    return []


def _sanitize_tool(tool: Any) -> dict[str, Any]:
    if not isinstance(tool, dict):
        raise _ProtocolError("上游工具条目结构无效", code=-32000, status=502)
    name = tool.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _ProtocolError("上游工具缺少合法名称", code=-32000, status=502)
    if "inputSchema" in tool and not isinstance(tool["inputSchema"], dict):
        raise _ProtocolError("上游工具 inputSchema 结构无效", code=-32000, status=502)
    output: dict[str, Any] = {"name": name}
    for key in ("description", "inputSchema", "outputSchema", "annotations"):
        if key in tool:
            output[key] = tool[key]
    return output


async def _fetch_tools(session: BridgeSession, timeout: float) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + max(float(timeout), 0.0)
    tools: list[dict[str, Any]] = []
    names: set[str] = set()
    seen_cursors: set[str] = set()
    cursor: str | None = None
    total_bytes = 0
    for _page in range(MAX_PAGES):
        params = {"cursor": cursor} if cursor else {}
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise _ProtocolError("上游工具枚举超时", code=-32000, status=502)
        try:
            result = await asyncio.wait_for(
                session.upstream.request("tools/list", params, timeout=remaining),
                timeout=remaining,
            )
        except asyncio.TimeoutError:
            raise _ProtocolError("上游工具枚举超时", code=-32000, status=502) from None
        except Exception as exc:  # noqa: BLE001 - 统一转成脱敏的上游错误
            raise _ProtocolError(
                "上游工具枚举失败",
                code=exc.code if isinstance(exc, RawWireError) and exc.code is not None else -32000,
                status=502,
            ) from None
        encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
        total_bytes += len(encoded)
        if total_bytes > MAX_RESPONSE_BYTES:
            raise _ProtocolError("上游工具清单超过大小上限", code=-32000, status=502)
        batch = result.get("tools")
        if not isinstance(batch, list):
            raise _ProtocolError("上游 tools/list 缺少 tools 数组", code=-32000, status=502)
        for item in batch:
            tool = _sanitize_tool(item)
            if tool["name"] in names:
                raise _ProtocolError("上游工具清单存在重名工具", code=-32000, status=502)
            names.add(tool["name"])
            tools.append(tool)
            if len(tools) > MAX_TOOLS:
                raise _ProtocolError("上游工具数量超过上限", code=-32000, status=502)
        next_cursor = result.get("nextCursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            break
        if next_cursor in seen_cursors:
            raise _ProtocolError("上游工具分页出现循环游标", code=-32000, status=502)
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    else:
        raise _ProtocolError("上游工具分页超过上限", code=-32000, status=502)
    session.tools = tools
    session.allowed_tools = set(names)
    return {"tools": tools}


def _timeout_for(lease: BridgeLeaseView, operation: str) -> float:
    getter = getattr(lease, "timeout_for", None)
    if callable(getter):
        try:
            value = float(getter(operation))
            if value > 0:
                return value
        except Exception as exc:  # noqa: BLE001 - 回落到默认上限并记脱敏诊断
            logger.warning(
                "读取本机桥接超时配置失败：操作=%s 原因=%s",
                operation,
                type(exc).__name__,
            )
    return DEFAULT_CALL_TIMEOUT if operation == "call" else DEFAULT_CONNECT_TIMEOUT


def _negotiate_downstream_protocol_version(value: Any) -> str:
    """按 MCP 版本协商规范处理下游请求版本。

    格式非法的版本直接拒绝；受支持的版本原样回显；格式正确但未支持的日期版本
    协商回服务端最新支持版本（HTTP 200 正常 initialize）。
    """
    if not isinstance(value, str) or not _PROTOCOL_VERSION_RE.fullmatch(value):
        raise _ProtocolError("MCP 协议版本格式无效", code=-32602, status=200)
    try:
        date.fromisoformat(value)
    except ValueError:
        raise _ProtocolError("MCP 协议版本格式无效", code=-32602, status=200) from None
    if value in SUPPORTED_PROTOCOL_VERSIONS:
        return value
    return _LATEST_SUPPORTED_PROTOCOL_VERSION


def _time_left(deadline: float) -> float:
    return deadline - asyncio.get_running_loop().time()


async def _await_before(awaitable: Any, deadline: float) -> Any:
    """在统一单调截止时间前等待单个握手阶段；超时关闭协程并抛 TimeoutError。"""
    remaining = _time_left(deadline)
    if remaining <= 0:
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()
        raise asyncio.TimeoutError
    return await asyncio.wait_for(awaitable, timeout=remaining)


async def _close_upstream(upstream: Any) -> None:
    if upstream is None:
        return
    try:
        await upstream.close()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 清理失败记脱敏诊断，不覆盖首次异常
        logger.warning("关闭上游 MCP 会话失败：原因=%s", type(exc).__name__)


async def _open_upstream_session(
    lease: BridgeLeaseView,
    protocol_version: str = "2024-11-05",
) -> BridgeSession:
    try:
        await lease.validate()
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - 授权失效只回允许公开的原因，且不是「上游连不上」
        raise _ProtocolError("桥接授权已失效，请重新运行", code=-32001, status=403) from None
    # 建连、响应头、endpoint 与 initialize/initialized 共享同一个单调时钟预算。
    deadline = asyncio.get_running_loop().time() + _timeout_for(lease, "connect")
    upstream = None
    handed_over = False
    try:
        remaining = _time_left(deadline)
        if remaining <= 0:
            raise asyncio.TimeoutError
        upstream = await lease.open_upstream(remaining)
        await _await_before(
            upstream.connect(max(_time_left(deadline), 0.001)), deadline
        )
        # 向上游发出「桥支持、且下游请求」的版本；若上游不支持它会回自己的版本。
        init_result = await _await_before(
            upstream.request(
                "initialize",
                {
                    "protocolVersion": protocol_version,
                    "capabilities": {},
                    "clientInfo": {"name": "coda-mcp-bridge", "version": "1"},
                },
                timeout=max(_time_left(deadline), 0.001),
            ),
            deadline,
        )
        _upstream_tools(init_result)
        upstream_version = init_result.get("protocolVersion")
        if (
            not isinstance(upstream_version, str)
            or upstream_version not in SUPPORTED_PROTOCOL_VERSIONS
        ):
            raise _ProtocolError("上游 MCP 协议版本不受支持", code=-32000, status=502)
        await _await_before(
            upstream.notify(
                "notifications/initialized",
                {},
                timeout=max(_time_left(deadline), 0.001),
            ),
            deadline,
        )
        handed_over = True
    except _ProtocolError:
        raise
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        raise _ProtocolError(
            "上游 MCP 连接或握手超时", code=-32000, status=502
        ) from None
    except Exception:  # noqa: BLE001 - 不把上游地址 / 头 / 令牌写进错误
        raise _ProtocolError("上游 MCP 连接或握手失败", code=-32000, status=502) from None
    finally:
        if not handed_over and upstream is not None:
            await _close_upstream(upstream)
    session = BridgeSession(
        session_id=f"sess_{secrets.token_hex(16)}",
        lease=lease,
        upstream=upstream,
        # 下游协商版本独立决定，不照搬 / 伪造上游版本。
        protocol_version=protocol_version,
        upstream_version=upstream_version,
    )
    return session


async def _initialize_and_publish(
    state: BridgeProtocolState,
    lease: BridgeLeaseView,
    protocol_version: str,
    start_gate: asyncio.Event,
) -> BridgeSession | None:
    """在途初始化任务：打开并握手上游，复核后发布会话。

    注册到状态表后才允许越过 ``start_gate`` 等待上游；发布失败或被释放取消时
    在此 finally 关闭刚建好的上游，避免遗留会话。
    """
    await start_gate.wait()
    session: BridgeSession | None = None
    try:
        session = await _open_upstream_session(lease, protocol_version)
        if not await state.publish(session):
            await _close_bridge_session(session)
            session = None
            return None
        published = session
        session = None
        return published
    finally:
        if session is not None:
            await _close_bridge_session(session)


async def _dispatch_request(
    state: BridgeProtocolState,
    session: BridgeSession,
    payload: dict[str, Any],
    request_id: Any,
) -> dict[str, Any]:
    method = str(payload.get("method") or "")
    params = _validate_params_dict(payload)
    if method == "ping":
        return {}
    if method == "tools/list":
        if session.closed:
            raise _ProtocolError("会话已关闭", code=-32001, status=404)
        try:
            await session.lease.validate()
        except Exception:  # noqa: BLE001 - 授权失效只回允许公开的原因
            await state.close_session(session.session_id)
            raise _ProtocolError("桥接授权已失效，请重新运行", code=-32001, status=403) from None
        return await _fetch_tools(session, _timeout_for(session.lease, "list"))
    if method == "tools/call":
        if session.closed:
            raise _ProtocolError("会话已关闭", code=-32001, status=404)
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise _ProtocolError("tools/call 缺少工具名称", code=-32602, status=200)
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _ProtocolError("tools/call arguments 必须是对象", code=-32602, status=200)
        if not session.allowed_tools or name not in session.allowed_tools:
            raise _ProtocolError("只能调用 tools/list 已公布的工具", code=-32602, status=200)
        try:
            await session.lease.validate()
        except Exception:  # noqa: BLE001 - 授权失效只回允许公开的原因
            # 授权失效后关闭对应会话，后续调用不能继续使用旧授权。
            await state.close_session(session.session_id)
            raise _ProtocolError("桥接授权已失效，请重新运行", code=-32001, status=403) from None
        try:
            result = await session.upstream.request(
                "tools/call",
                {"name": name, "arguments": arguments},
                timeout=_timeout_for(session.lease, "call"),
            )
        except Exception as exc:  # noqa: BLE001 - 统一转成脱敏的上游错误
            # 不自动重放；上游失败只返回脱敏错误，不切换路径或匿名。
            raise _ProtocolError(
                "上游 MCP 调用失败",
                code=exc.code if isinstance(exc, RawWireError) and exc.code is not None else -32000,
                status=502,
            ) from None
        encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
        if len(encoded) > MAX_RESPONSE_BYTES:
            raise _ProtocolError("上游工具结果超过大小上限", code=-32000, status=502)
        return result
    raise _ProtocolError("不支持的方法", code=-32601, status=200)


async def _handle_post(
    request: Request, manager: BridgeTicketResolver, state: BridgeProtocolState
) -> Response:
    if not _loopback_request(request):
        return _error(None, -32600, "只接受本机回环来源与主机", status=403)
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return _error(None, -32600, "Content-Type 必须是 application/json", status=415)
    ticket = _bearer_token(request)
    if ticket is None:
        return _error(None, -32001, "缺少有效的桥接授权", status=401)
    lease = await manager.resolve_ticket(ticket)
    if lease is None or not lease.active_now():
        return _error(None, -32001, "桥接授权无效或已过期", status=401)
    try:
        raw = await _read_body(request)
        payload, request_id, has_id = _parse_envelope(raw)
    except _ProtocolError as exc:
        return _error(None, exc.code, exc.message, status=exc.status)
    method = str(payload.get("method") or "")
    if method == "initialize":
        if not has_id:
            return _error(None, -32600, "initialize 必须是 JSON-RPC 请求", status=400)
        params = _validate_params_dict(payload)
        try:
            negotiated_version = _negotiate_downstream_protocol_version(
                params.get("protocolVersion")
            )
        except _ProtocolError as exc:
            return _error(request_id, exc.code, exc.message, status=exc.status)
        start_gate = asyncio.Event()
        init_task = asyncio.create_task(
            _initialize_and_publish(state, lease, negotiated_version, start_gate)
        )
        registration = await state.register_inflight(
            lease.lease_id,
            init_task,
            limit=MAX_SESSIONS_PER_LEASE,
            lease=lease,
        )
        if registration != "ok":
            init_task.cancel()
            await asyncio.gather(init_task, return_exceptions=True)
            if registration == "closed":
                return _error(
                    request_id, -32001, "桥接授权已失效，请重新运行", status=403
                )
            return _error(
                request_id,
                -32000,
                "这条桥接授权同时打开的会话超过上限",
                status=429,
            )
        start_gate.set()
        try:
            try:
                session = await init_task
            except _ProtocolError as exc:
                return _error(request_id, exc.code, exc.message, status=exc.status)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                outer_cancelled = current is not None and current.cancelling() > 0
                if state.is_lease_closed(lease.lease_id) and not outer_cancelled:
                    # 释放流程已取消本次握手并回收上游；返回公开的授权失效错误。
                    return _error(
                        request_id,
                        -32001,
                        "桥接授权已失效，请重新运行",
                        status=403,
                    )
                # 外部取消：向上传播前确保在途握手任务与上游已回收。
                if not init_task.done():
                    init_task.cancel()
                await asyncio.gather(init_task, return_exceptions=True)
                raise
            if (
                session is None
                or session.closed
                or state.is_lease_closed(lease.lease_id)
                or not lease.active_now()
            ):
                if session is not None:
                    await state.close_session(session.session_id)
                    await _close_bridge_session(session)
                return _error(
                    request_id, -32001, "桥接授权已失效，请重新运行", status=403
                )
        finally:
            await state.unregister_inflight(lease.lease_id, init_task)
        response = _result(
            request_id,
            {
                "protocolVersion": session.protocol_version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "coda-mcp-bridge", "version": "1"},
            },
        )
        response.headers["Mcp-Session-Id"] = session.session_id
        return response
    session_id = request.headers.get("mcp-session-id")
    if not session_id:
        return _error(request_id, -32600, "缺少 Mcp-Session-Id", status=400)
    session = await state.get(session_id)
    if session is None or session.closed or session.lease.lease_id != lease.lease_id:
        return _error(request_id, -32001, "会话不存在或已失效", status=404)
    protocol_header = request.headers.get("mcp-protocol-version")
    if protocol_header and protocol_header != session.protocol_version:
        return _error(request_id, -32600, "协议版本与协商结果不一致", status=400)
    if not has_id:
        # 只有 notifications/* 才是通知（已接收即 202 空体）；请求类方法缺 id 不能
        # 被当成通知静默吞掉，否则一次 tools/call 会「成功返回却根本没执行」。
        if not method.startswith("notifications/"):
            return _error(
                request_id,
                -32600,
                "请求类方法必须带合法 id（只有 notifications/* 可省略）",
                status=400,
            )
        if method == "notifications/cancelled":
            params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
            target_id = params.get("requestId")
            task = session.pending.get(target_id)
            if task is not None:
                session.cancelled_requests.add(target_id)
                task.cancel()
        return Response(status_code=202)
    if method == "notifications/initialized":
        return _result(request_id, {})
    task = asyncio.create_task(
        _dispatch_request(state, session, payload, request_id)
    )
    session.pending[request_id] = task
    try:
        result = await task
    except _ProtocolError as exc:
        return _error(request_id, exc.code, exc.message, status=exc.status)
    except asyncio.CancelledError:
        if request_id in session.cancelled_requests:
            session.cancelled_requests.discard(request_id)
            return _error(request_id, -32800, "请求已取消", status=200)
        raise
    finally:
        session.pending.pop(request_id, None)
        # 取消通知与正常完成可能赛跑：无论走哪条分支，都清掉该 id 的取消标记，
        # 避免 cancelled_requests 逐次累积（也避免同 id 复用被误判为「已取消」）。
        session.cancelled_requests.discard(request_id)
    return _result(request_id, result)


async def _handle_delete(
    request: Request, manager: BridgeTicketResolver, state: BridgeProtocolState
) -> Response:
    if not _loopback_request(request):
        return _error(None, -32600, "只接受本机回环来源与主机", status=403)
    ticket = _bearer_token(request)
    if ticket is None:
        return _error(None, -32001, "缺少有效的桥接授权", status=401)
    lease = await manager.resolve_ticket(ticket)
    if lease is None or not lease.active_now():
        return _error(None, -32001, "桥接授权无效或已过期", status=401)
    session_id = request.headers.get("mcp-session-id")
    if not session_id:
        return _error(None, -32600, "缺少 Mcp-Session-Id", status=400)
    session = await state.get(session_id)
    if session is None or session.closed or session.lease.lease_id != lease.lease_id:
        return _error(None, -32001, "会话不存在或已失效", status=404)
    await state.close_session(session_id)
    return Response(status_code=204)


def create_bridge_app(
    manager: BridgeTicketResolver, state: BridgeProtocolState
) -> FastAPI:
    """创建**独立的回环应用**（不挂主应用公共路由，不启用访问日志）。"""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.api_route("/mcp", methods=["POST"])
    async def mcp_post(request: Request) -> Response:
        return await _handle_post(request, manager, state)

    @app.api_route("/mcp", methods=["DELETE"])
    async def mcp_delete(request: Request) -> Response:
        return await _handle_delete(request, manager, state)

    @app.api_route("/mcp", methods=["GET"])
    async def mcp_get() -> Response:
        return JSONResponse(
            status_code=405,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "不提供独立事件流，请使用 POST"},
            },
            headers={"Allow": "POST, DELETE"},
        )

    return app


__all__ = [
    "BridgeLeaseView",
    "BridgeProtocolState",
    "BridgeSession",
    "MAX_BODY_BYTES",
    "MAX_PAGES",
    "MAX_RESPONSE_BYTES",
    "MAX_SESSIONS_PER_LEASE",
    "MAX_TOOLS",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "create_bridge_app",
]
