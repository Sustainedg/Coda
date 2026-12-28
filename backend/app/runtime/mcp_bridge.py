"""本机受管 MCP 桥：回环监听器、租约与生命周期（T08–T11 试点基础）。

只有 ``CODA_MCP_SSE_BRIDGE`` 打开、且适配器在给定无密上下文里明确声明支持
本机受管 HTTP 入口时才会创建租约。监听器按需启动，绑定 ``127.0.0.1`` 的
系统分配端口；租约以执行范围 / 服务 / 绑定版本约束，运行结束、取消、准备失败
或应用关闭时回收。默认关闭时等价于第一批行为。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import socket
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import httpx
import uvicorn
from sqlmodel import select

from ..agents.mcp import McpServerSpec
from ..db import SessionLocal
from ..egress import EgressTransport, egress_mode, wrap_client
from ..models import AgentMcpServer, AgentProfile, McpServer
from .mcp_bridge_protocol import (
    BridgeProtocolState,
    TICKET_PREFIX,
    create_bridge_app,
)
from .mcp_common import normalize_endpoint
from .mcp_execution import McpScope

logger = logging.getLogger("coda")


class BridgeError(RuntimeError):
    """桥接不可用 / 授权失效（消息面向用户，不含上游地址或令牌）。"""


class BridgeLeaseInvalid(BridgeError):
    """租约已失效：服务被改删、绑定版本变化、授权撤销或过期。"""


@dataclass(slots=True, weakref_slot=True)
class BridgeLease:
    manager: "BridgeManager"
    lease_id: str
    ticket: str
    service_id: str
    slug: str
    owner_id: str | None
    profile_id: str
    profile_revision: int
    service_updated_at: datetime | None
    normalized_url: str
    upstream_spec: McpServerSpec
    scope: McpScope
    created_at: float
    expires_at: float
    hard_expires_at: float
    operation_timeout_seconds: float
    connect_timeout_seconds: float
    execution_id: str = ""
    #: 内核级网络设置（inherit / proxy / direct）；上游连接复用同一出口策略。
    network_mode: str = "inherit"
    network_proxy: str | None = None
    released: bool = False
    #: 协议状态表在 close_lease/close_all 时绑定到租约对象上的关闭标记（R7b）：
    #: 拒绝新初始化/发布的状态随对象回收，不再在状态表里永久累积租约 id。
    bridge_closed: bool = False

    def active_now(self) -> bool:
        if self.released:
            return False
        now = time.monotonic()
        return now < self.expires_at and now < self.hard_expires_at

    def _touch(self) -> None:
        now = time.monotonic()
        self.expires_at = min(
            now + self.manager.idle_ttl, self.hard_expires_at
        )

    def timeout_for(self, operation: str) -> float:
        remaining = max(self.hard_expires_at - time.monotonic(), 0.001)
        cap = (
            self.connect_timeout_seconds
            if operation == "connect"
            else self.operation_timeout_seconds
        )
        return max(min(cap, remaining), 0.001)

    async def validate(self) -> None:
        """用短读会话复核用户、范围、服务状态、绑定版本与地址。"""
        if not self.active_now():
            raise BridgeLeaseInvalid("桥接授权已过期")
        async with SessionLocal() as session:
            profile = await session.get(AgentProfile, self.profile_id)
            if (
                profile is None
                or profile.owner_id != self.owner_id
                or profile.deleted_at is not None
            ):
                raise BridgeLeaseInvalid("智能体已不存在或归属变化")
            if int(profile.mcp_revision or 0) != int(self.profile_revision):
                raise BridgeLeaseInvalid("智能体的 MCP 分配已变化")
            server = await session.get(McpServer, self.service_id)
            if (
                server is None
                or server.deleted_at is not None
                or not server.enabled
                or not server.available
                or str(server.auth_mode or "shared") != "none"
                or server.transport != "sse"
                or server.source_kind != "manual"
                or server.type_id is not None
                or server.builtin_key is not None
            ):
                raise BridgeLeaseInvalid("服务已停用、删除或不再适合桥接")
            if server.owner_id != self.owner_id:
                raise BridgeLeaseInvalid("服务归属已变化")
            if (
                self.service_updated_at is not None
                and server.updated_at is not None
                and server.updated_at != self.service_updated_at
            ):
                raise BridgeLeaseInvalid("服务配置已变化")
            current_url, _ = normalize_endpoint(server.url or "")
            if current_url != self.normalized_url:
                raise BridgeLeaseInvalid("服务地址已变化")
            # 绑定仍指向这个服务（协作覆盖仍以原执行范围为准）。
            link = (
                await session.execute(
                    select(AgentMcpServer).where(
                        AgentMcpServer.agent_profile_id == self.profile_id,
                        AgentMcpServer.mcp_server_id == self.service_id,
                    )
                )
            ).scalars().first()
            if link is None:
                # 协作节点可以显式覆盖选择（不写回智能体绑定）：范围与归属已核对，
                # 仍要求 profile 版本未变；普通对话必须有绑定。
                if self.scope.scenario.value not in ("collab_step", "collab_chat"):
                    raise BridgeLeaseInvalid("服务绑定已移除")
        self._touch()

    async def open_upstream(self, timeout: float) -> Any:
        from ..agents.builtin.mcp_wire import open_raw_session

        client = self.manager.make_client(self, timeout)
        headers = dict(self.upstream_spec.headers or {})
        return open_raw_session(
            self.upstream_spec.transport,
            self.upstream_spec.url or "",
            headers,
            client=client,
            owns_client=True,
        )


class _QuietServer(uvicorn.Server):
    """不覆盖主应用信号处理、不输出访问日志的回环 uvicorn。"""

    @contextlib.contextmanager
    def capture_signals(self):  # type: ignore[override]
        yield


class BridgeManager:
    def __init__(
        self,
        *,
        idle_ttl: float = 1800.0,
        hard_ttl: float = 6 * 3600.0,
        connect_timeout: float = 10.0,
        operation_timeout: float = 60.0,
        transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
    ) -> None:
        self.idle_ttl = idle_ttl
        self.hard_ttl = hard_ttl
        self.connect_timeout = connect_timeout
        self.operation_timeout = operation_timeout
        self._transport_factory = transport_factory
        self.state = BridgeProtocolState()
        self._leases_by_ticket: dict[str, BridgeLease] = {}
        self._leases_by_id: dict[str, BridgeLease] = {}
        self._lock = asyncio.Lock()
        self._server: _QuietServer | None = None
        self._server_task: asyncio.Task[None] | None = None
        self._socket: socket.socket | None = None
        self._base_url: str | None = None

    # --- 监听器 ---

    @property
    def base_url(self) -> str | None:
        return self._base_url

    @property
    def active_lease_count(self) -> int:
        # 只统计仍然活跃的租约；过期/已释放 / 漏回收的死租约不能虚报为活跃。
        return sum(1 for lease in self._leases_by_id.values() if lease.active_now())

    async def ensure_started(self) -> str:
        if self._base_url and self._server_task is not None and not self._server_task.done():
            return self._base_url
        async with self._lock:
            if self._base_url and self._server_task is not None and not self._server_task.done():
                return self._base_url
            app = create_bridge_app(self, self.state)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", 0))
                sock.listen(64)
                sock.setblocking(False)
                host, port = sock.getsockname()[:2]
                config = uvicorn.Config(
                    app,
                    host=host,
                    port=port,
                    log_config=None,
                    access_log=False,
                    lifespan="off",
                    http="h11",
                    ws="none",
                )
                server = _QuietServer(config)
                task = asyncio.create_task(server.serve(sockets=[sock]))
                deadline = time.monotonic() + 5.0
                while not server.started:
                    if task.done():
                        raise BridgeError("本机桥接监听器启动失败")
                    if time.monotonic() > deadline:
                        server.should_exit = True
                        task.cancel()
                        raise BridgeError("本机桥接监听器启动超时")
                    await asyncio.sleep(0.01)
            except BaseException:
                try:
                    sock.close()
                except OSError as exc:
                    logger.debug("关闭未启动成功的桥接监听 socket 失败：%s", type(exc).__name__)
                raise
            self._socket = sock
            self._server = server
            self._server_task = task
            self._base_url = f"http://{host}:{port}"
            return self._base_url

    def make_client(self, lease: BridgeLease, timeout: float) -> httpx.AsyncClient:
        timeout_obj = httpx.Timeout(
            timeout, connect=min(timeout, lease.connect_timeout_seconds)
        )
        extra_hosts = [lease.upstream_spec.url or ""]
        mode = lease.network_mode or "inherit"
        proxy_url = lease.network_proxy if mode == "proxy" else None
        egress_on = egress_mode() != "off"
        if self._transport_factory is not None:
            # 测试替身传输：保持原有注入点，出口策略仍套在最外层。
            client = httpx.AsyncClient(
                timeout=timeout_obj,
                follow_redirects=False,
                transport=self._transport_factory(),
                trust_env=False,
            )
            wrap_client(client, extra_hosts=extra_hosts)
            return client
        if egress_on:
            # 出口过滤优先：显式构造底层传输并套 EgressTransport，避免环境代理绕过过滤。
            inner = (
                httpx.AsyncHTTPTransport(proxy=proxy_url)
                if proxy_url
                else httpx.AsyncHTTPTransport()
            )
            return httpx.AsyncClient(
                timeout=timeout_obj,
                follow_redirects=False,
                transport=EgressTransport(inner, extra_hosts),
                trust_env=False,
            )
        if proxy_url:
            # kernel 网络设置=proxy：上游连接走同一代理；direct 不读取环境代理；
            # inherit（或 proxy 未配回落）与子进程一致沿用进程环境变量。
            return httpx.AsyncClient(
                timeout=timeout_obj,
                follow_redirects=False,
                proxy=proxy_url,
                trust_env=False,
            )
        return httpx.AsyncClient(
            timeout=timeout_obj,
            follow_redirects=False,
            trust_env=(mode != "direct"),
        )

    # --- 租约 ---

    async def prune_expired(self) -> int:
        """清理已过期/已释放的租约（含关闭其会话），防止管理表无界增长。"""
        dead = [
            lease
            for lease in list(self._leases_by_id.values())
            if not lease.active_now()
        ]
        for lease in dead:
            self._leases_by_id.pop(lease.lease_id, None)
            self._leases_by_ticket.pop(lease.ticket, None)
            lease.released = True
            try:
                await self.state.close_lease(lease.lease_id)
            except Exception as exc:  # noqa: BLE001 - 清理失败记脱敏诊断
                logger.debug(
                    "回收过期桥接租约失败：lease=%s 原因=%s",
                    lease.lease_id[:12],
                    type(exc).__name__,
                )
        return len(dead)

    async def resolve_ticket(self, ticket: str) -> BridgeLease | None:
        if not ticket.startswith(TICKET_PREFIX):
            return None
        lease = self._leases_by_ticket.get(ticket)
        if lease is None:
            return None
        if not lease.active_now():
            # 过期 / 已释放的租约当场从管理表剔除，避免内存与观测指标无界增长；
            # 同时关掉它名下的会话（幂等，失败只记诊断）。
            self._leases_by_ticket.pop(ticket, None)
            self._leases_by_id.pop(lease.lease_id, None)
            lease.released = True
            try:
                await self.state.close_lease(lease.lease_id)
            except Exception as exc:  # noqa: BLE001 - 清理失败不能影响授权判定
                logger.debug(
                    "回收过期桥接租约失败：lease=%s 原因=%s",
                    lease.lease_id[:12],
                    type(exc).__name__,
                )
            return None
        return lease

    async def create_lease(
        self,
        *,
        upstream_spec: McpServerSpec,
        selection: Any,
        scope: McpScope,
        operation_timeout: float | None = None,
        network_mode: str = "inherit",
        network_proxy: str | None = None,
    ) -> BridgeLease:
        """创建一条受管租约并返回内核侧端点信息（不写服务表 / 绑定表）。"""
        await self.prune_expired()
        existing_for_execution = sum(
            1
            for item in self._leases_by_id.values()
            if item.execution_id == scope.execution_id and item.active_now()
        )
        if existing_for_execution >= 16:
            raise BridgeError("本轮桥接服务数量超过上限（最多 16 个）")
        await self.ensure_started()
        normalized_url, _ = normalize_endpoint(upstream_spec.url or "")
        async with SessionLocal() as session:
            server = await session.get(McpServer, selection.service_id)
            if (
                server is None
                or server.deleted_at is not None
                or not server.enabled
                or not server.available
                or server.transport != "sse"
                or str(server.auth_mode or "shared") != "none"
                or server.source_kind != "manual"
                or server.type_id is not None
                or server.builtin_key is not None
                or server.owner_id != scope.owner_id
            ):
                raise BridgeError("这个服务已不适合本机桥接")
            profile = await session.get(AgentProfile, scope.profile_id)
            if (
                profile is None
                or profile.owner_id != scope.owner_id
                or profile.deleted_at is not None
            ):
                raise BridgeError("智能体已不存在或归属变化")
            updated_at = server.updated_at
        now = time.monotonic()
        lease = BridgeLease(
            manager=self,
            lease_id="lease_" + secrets.token_hex(8),
            ticket=TICKET_PREFIX + secrets.token_urlsafe(32),
            service_id=selection.service_id,
            slug=selection.slug,
            owner_id=scope.owner_id,
            profile_id=scope.profile_id,
            profile_revision=int(profile.mcp_revision or 0),
            service_updated_at=updated_at,
            normalized_url=normalized_url,
            upstream_spec=upstream_spec,
            scope=scope,
            created_at=now,
            expires_at=now + self.idle_ttl,
            hard_expires_at=now + self.hard_ttl,
            operation_timeout_seconds=float(
                operation_timeout or self.operation_timeout
            ),
            connect_timeout_seconds=float(self.connect_timeout),
            execution_id=scope.execution_id,
            network_mode=str(network_mode or "inherit"),
            network_proxy=network_proxy,
        )
        self._leases_by_ticket[lease.ticket] = lease
        self._leases_by_id[lease.lease_id] = lease
        return lease

    def kernel_spec(self, lease: BridgeLease, upstream_spec: McpServerSpec) -> McpServerSpec:
        """生成仅限本轮该服务的内核侧规格（不含上游真实地址与凭据）。"""
        return McpServerSpec(
            name=upstream_spec.name,
            slug=upstream_spec.slug,
            description=upstream_spec.description,
            transport="http",
            url=f"{self._base_url}/mcp",
            headers={"Authorization": f"Bearer {lease.ticket}"},
            source_kind=upstream_spec.source_kind,
            required=False,
            managed_bridge=True,
        )

    async def release_leases(self, lease_ids: list[str] | tuple[str, ...]) -> None:
        for lease_id in list(dict.fromkeys(lease_ids)):
            lease = self._leases_by_id.pop(lease_id, None)
            if lease is None:
                continue
            lease.released = True
            self._leases_by_ticket.pop(lease.ticket, None)
            try:
                await self.state.close_lease(lease_id)
            except Exception as exc:  # noqa: BLE001 - 清理失败记脱敏诊断，不覆盖首次异常
                logger.warning(
                    "回收本机桥接租约失败：lease=%s 原因=%s",
                    lease_id[:12],
                    type(exc).__name__,
                )

    async def release_all(self) -> None:
        await self.release_leases(list(self._leases_by_id))

    async def shutdown(self) -> None:
        await self.release_all()
        await self.state.close_all()
        server, task, sock = self._server, self._server_task, self._socket
        self._server = self._server_task = None
        self._socket = None
        self._base_url = None
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=3.0)
            except asyncio.CancelledError:
                logger.debug("桥接监听任务已取消")
            except Exception as exc:  # noqa: BLE001 - 关闭失败记脱敏诊断
                logger.warning(
                    "关闭本机桥接监听器失败：原因=%s", type(exc).__name__
                )
        if sock is not None:
            try:
                sock.close()
            except OSError as exc:
                logger.debug("关闭桥接监听 socket 失败：%s", type(exc).__name__)


#: 进程内单例：应用持有，测试可替换。
manager = BridgeManager()


async def ensure_started() -> str:
    return await manager.ensure_started()


async def create_lease(
    *,
    upstream_spec: McpServerSpec,
    selection: Any,
    scope: McpScope,
    operation_timeout: float | None = None,
    network_mode: str = "inherit",
    network_proxy: str | None = None,
) -> BridgeLease:
    return await manager.create_lease(
        upstream_spec=upstream_spec,
        selection=selection,
        scope=scope,
        operation_timeout=operation_timeout,
        network_mode=network_mode,
        network_proxy=network_proxy,
    )


async def release_leases(lease_ids: list[str] | tuple[str, ...]) -> None:
    await manager.release_leases(lease_ids)


async def shutdown() -> None:
    await manager.shutdown()


__all__ = [
    "BridgeError",
    "BridgeLease",
    "BridgeLeaseInvalid",
    "BridgeManager",
    "create_lease",
    "ensure_started",
    "manager",
    "release_leases",
    "shutdown",
]
