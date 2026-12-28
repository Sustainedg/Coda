"""多内核 MCP 连接路由的纯决策层。

这一层只做「给定适配器与无密请求元数据，算出每项服务的路径决策」，
不读数据库、不取密、不联网、不创建目录。调用方负责把已校验的业务行投影成
:class:`RouteRequest`；适配器能力只问现有的
:meth:`AgentDefinition.mcp_compatibility`，不在框架层维护内核名单。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..agents.base import AgentDefinition, McpBridgeContext, McpCompatibility

#: 路径
ROUTE_DIRECT = "direct"
ROUTE_BLOCKED = "blocked"
ROUTE_BRIDGE = "bridge"

#: 原生能力三态
NATIVE_SUPPORTED = "supported"
NATIVE_UNSUPPORTED = "unsupported"
NATIVE_UNKNOWN = "unknown"

#: 原因码（固定词表；未知值由界面回退为「无法判断」）
REASON_NATIVE_SUPPORTED = "native_supported"
REASON_NATIVE_UNVERIFIED = "native_unverified"
REASON_NO_MCP = "no_mcp"
REASON_TRANSPORT_UNSUPPORTED = "transport_unsupported"
REASON_IDENTITY_UNVERIFIED = "identity_unverified"
REASON_SOURCE_MISMATCH = "source_mismatch"
REASON_UNAVAILABLE = "unavailable"
REASON_INTERNAL_ONLY = "internal_only"
REASON_BRIDGE_READY = "bridge_ready"

#: 策略动作
ACTION_ALLOW = "allow"
ACTION_WARN = "warn"
ACTION_REJECT = "reject"
ACTION_SKIP = "skip"

#: 操作（界面新增 / 接口写入 / 保留既有 / 实际运行）
OP_ADD = "add"
OP_SAVE = "save"
OP_KEEP = "keep"
OP_RUN = "run"

_AUTH_LABELS = {
    "shared": "共享凭据",
    "none": "无鉴权",
    "identity": "独立身份",
}
_TRANSPORT_LABELS = {
    "stdio": "stdio",
    "http": "Streamable HTTP",
    "sse": "旧 SSE",
}


@dataclass(frozen=True, slots=True)
class RouteRequest:
    """批内一项服务的**无密**路由请求。

    不包含 URL、命令、参数、env、headers、令牌、ORM 对象、身份或凭据对象。
    ``ref`` 是本批内唯一引用：数据库项与平台内部项使用不同命名空间。
    """

    ref: str
    slug: str
    source_kind: str
    transport: str
    auth_mode: str
    required: bool = False
    capabilities: tuple[str, ...] = ()
    #: 扫描项所属内核；平台通用项为空（仅用于「来源不匹配」判断，不参与协议推断）
    source_type_id: str | None = None
    available: bool = True
    enabled: bool = True
    builtin: bool = False


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """一项服务的路径决策。"""

    ref: str
    native_status: str
    route: str
    target_transport: str | None
    reason_code: str
    reason: str | None
    slug: str = ""
    required: bool = False

    @property
    def direct(self) -> bool:
        return self.route == ROUTE_DIRECT


@dataclass(frozen=True, slots=True)
class RoutePreview:
    """预览对外投影（含可用性 / 来源 / 内部能力等前置判断）。"""

    native_status: str
    route: str
    target_transport: str | None
    reason_code: str
    reason: str | None
    can_add: bool


def _reason_for_unknown(definition: AgentDefinition, request: RouteRequest) -> str:
    transport = _TRANSPORT_LABELS.get(request.transport, request.transport)
    auth = _AUTH_LABELS.get(request.auth_mode, request.auth_mode)
    return (
        f"内核「{definition.name}」尚未验证「{transport} + {auth}」组合，"
        "将按原配置兼容尝试。"
    )


def _has_mcp(definition: AgentDefinition) -> bool:
    """适配器是否声明 MCP 能力；只实现能力钩子的测试替身按可用处理。"""
    capabilities = getattr(definition, "capabilities", None)
    if capabilities is None:
        return True
    return bool(getattr(capabilities, "mcp", False))


def _blocked_reason(
    definition: AgentDefinition, request: RouteRequest, compatibility: McpCompatibility
) -> tuple[str, str]:
    """明确不支持 / 未知时给出稳定原因码与中文说明。"""
    transport = _TRANSPORT_LABELS.get(request.transport, request.transport)
    if not _has_mcp(definition):
        return REASON_NO_MCP, f"内核「{definition.name}」不支持 MCP。"
    if request.auth_mode == "identity":
        reason = compatibility.reason or (
            f"内核「{definition.name}」尚未验证「{transport} + 独立身份」的组合。"
        )
        return REASON_IDENTITY_UNVERIFIED, reason
    if compatibility.status == NATIVE_UNSUPPORTED:
        reason = compatibility.reason or (
            f"内核「{definition.name}」不支持「{transport} + "
            f"{_AUTH_LABELS.get(request.auth_mode, request.auth_mode)}」组合。"
        )
        return REASON_TRANSPORT_UNSUPPORTED, reason
    reason = _reason_for_unknown(definition, request)
    if request.required:
        reason = (
            f"「{request.slug}」是必需项，但{reason}"
        )
    return REASON_NATIVE_UNVERIFIED, reason


def _decision_for(
    definition: AgentDefinition,
    request: RouteRequest,
    cache: dict[tuple[str, str], McpCompatibility],
    bridge_cache: dict[tuple[str, str], McpCompatibility],
    *,
    sse_bridge_enabled: bool = False,
    bridge_context: McpBridgeContext | None = None,
) -> RouteDecision:
    if not _has_mcp(definition):
        return RouteDecision(
            ref=request.ref,
            native_status=NATIVE_UNSUPPORTED,
            route=ROUTE_BLOCKED,
            target_transport=None,
            reason_code=REASON_NO_MCP,
            reason=f"内核「{definition.name}」不支持 MCP。",
            slug=request.slug,
            required=request.required,
        )
    key = (request.transport, request.auth_mode)
    compatibility = cache.get(key)
    if compatibility is None:
        compatibility = definition.mcp_compatibility(request.transport, request.auth_mode)
        cache[key] = compatibility
    status = compatibility.status
    if status not in (NATIVE_SUPPORTED, NATIVE_UNSUPPORTED, NATIVE_UNKNOWN):
        status = NATIVE_UNKNOWN
    if status == NATIVE_SUPPORTED:
        return RouteDecision(
            ref=request.ref,
            native_status=status,
            route=ROUTE_DIRECT,
            target_transport=request.transport,
            reason_code=REASON_NATIVE_SUPPORTED,
            reason=None,
            slug=request.slug,
            required=request.required,
        )
    if (
        status == NATIVE_UNKNOWN
        and request.auth_mode in ("shared", "none")
        and not request.required
    ):
        # 共享 / 无鉴权的未验证组合：沿用升级前的兼容尝试，但明确标为未验证。
        return RouteDecision(
            ref=request.ref,
            native_status=status,
            route=ROUTE_DIRECT,
            target_transport=request.transport,
            reason_code=REASON_NATIVE_UNVERIFIED,
            reason=_reason_for_unknown(definition, request),
            slug=request.slug,
            required=request.required,
        )
    reason_code, reason = _blocked_reason(definition, request, compatibility)
    if (
        sse_bridge_enabled
        and bridge_context is not None
        and reason_code == REASON_TRANSPORT_UNSUPPORTED
        and request.transport == "sse"
        and request.auth_mode == "none"
        and not request.required
        and not request.builtin
        and request.available
        and request.enabled
        and request.source_kind == "manual"
        and request.source_type_id is None
        and set(request.capabilities) <= {"tools"}
    ):
        bridge = bridge_cache.get(("http", "identity"))
        if bridge is None:
            bridge = definition.mcp_compatibility(
                "http", "identity", bridge_context=bridge_context
            )
            bridge_cache[("http", "identity")] = bridge
        if bridge.status == NATIVE_SUPPORTED:
            return RouteDecision(
                ref=request.ref,
                native_status=status,
                route=ROUTE_BRIDGE,
                target_transport="http",
                reason_code=REASON_BRIDGE_READY,
                reason="预计经本机桥接（仅转发工具，连接时复核上游能力）。",
                slug=request.slug,
                required=request.required,
            )
    return RouteDecision(
        ref=request.ref,
        native_status=status,
        route=ROUTE_BLOCKED,
        target_transport=None,
        reason_code=reason_code,
        reason=reason,
        slug=request.slug,
        required=request.required,
    )


def plan_connections(
    definition: AgentDefinition,
    requests: Iterable[RouteRequest],
    *,
    sse_bridge_enabled: bool = False,
    bridge_context: McpBridgeContext | None = None,
) -> tuple[RouteDecision, ...]:
    """为一批请求计算路径决策；输出与输入等长、同序。

    只调用适配器现有的 ``mcp_compatibility(transport, auth_mode)``；
    同一批内相同组合复用结果（避免重复探测 / 重复计算），但不做跨请求缓存。
    """
    items = tuple(requests)
    seen_refs: set[str] = set()
    for item in items:
        if item.ref in seen_refs:
            raise ValueError(f"路由请求引用重复：{item.ref}")
        seen_refs.add(item.ref)
    cache: dict[tuple[str, str], McpCompatibility] = {}
    bridge_cache: dict[tuple[str, str], McpCompatibility] = {}
    return tuple(
        _decision_for(
            definition,
            item,
            cache,
            bridge_cache,
            sse_bridge_enabled=sse_bridge_enabled,
            bridge_context=bridge_context,
        )
        for item in items
    )


def route_action(
    decision: RouteDecision,
    *,
    operation: str,
    existing: bool = False,
) -> str:
    """把同一路径决策应用到不同动作上，返回 ``allow / warn / reject / skip``。

    ``operation`` 取 ``add``（界面新增）/ ``save``（接口写入）/ ``keep``（保留）/
    ``run``（实际运行）；调用方只传操作与「是否已有相同绑定」，不传「是否允许」。
    """
    if decision.route == ROUTE_DIRECT:
        if decision.reason_code == REASON_NATIVE_UNVERIFIED:
            return ACTION_WARN
        return ACTION_ALLOW
    if decision.route == ROUTE_BRIDGE:
        return ACTION_ALLOW
    op = operation
    if existing and op in (OP_SAVE, OP_ADD):
        op = OP_KEEP
    if decision.required:
        return ACTION_REJECT
    if op == OP_RUN:
        return ACTION_SKIP
    if op == OP_ADD:
        return ACTION_REJECT
    if op in (OP_SAVE, OP_KEEP):
        # 共享 / 无鉴权项保留旧 PUT 的存储兼容性，但回读必须标为 blocked / warn。
        return ACTION_WARN
    return ACTION_REJECT


def route_preview(
    definition: AgentDefinition | None,
    request: RouteRequest,
    *,
    available: bool = True,
    enabled: bool = True,
    assignable: bool = True,
    source_ok: bool = True,
    sse_bridge_enabled: bool = False,
    bridge_context: McpBridgeContext | None = None,
) -> RoutePreview:
    """把路径决策投影成只读预览项。

    可用性、来源、内部能力优先于传输判断；但 ``native_status`` 始终保留独立的
    原生能力结果，方便界面区分「内核不支持」与「只是当前服务不可用」。
    """
    if definition is None:
        decision = RouteDecision(
            ref=request.ref,
            native_status=NATIVE_UNSUPPORTED,
            route=ROUTE_BLOCKED,
            target_transport=None,
            reason_code=REASON_UNAVAILABLE,
            reason="内核不存在或已下线。",
            slug=request.slug,
            required=request.required,
        )
    else:
        decision = plan_connections(
            definition,
            [request],
            sse_bridge_enabled=sse_bridge_enabled,
            bridge_context=bridge_context,
        )[0]
    native_status = decision.native_status
    route = decision.route
    target = decision.target_transport
    reason_code = decision.reason_code
    reason = decision.reason
    if not assignable:
        route, target = ROUTE_BLOCKED, None
        reason_code, reason = REASON_INTERNAL_ONLY, "平台内部能力按轮自动挂载，无需分配。"
    elif not available or not enabled:
        route, target = ROUTE_BLOCKED, None
        reason_code, reason = REASON_UNAVAILABLE, "服务已停用或不可用，请先在「MCP」页检查。"
    elif not source_ok:
        route, target = ROUTE_BLOCKED, None
        reason_code, reason = (
            REASON_SOURCE_MISMATCH,
            "这个服务器来自其他内核的配置，不能分配给当前内核。",
        )
    can_add = route in (ROUTE_DIRECT, ROUTE_BRIDGE)
    return RoutePreview(
        native_status=native_status,
        route=route,
        target_transport=target,
        reason_code=reason_code,
        reason=reason,
        can_add=can_add,
    )


__all__ = [
    "ACTION_ALLOW",
    "ACTION_REJECT",
    "ACTION_SKIP",
    "ACTION_WARN",
    "NATIVE_SUPPORTED",
    "NATIVE_UNKNOWN",
    "NATIVE_UNSUPPORTED",
    "OP_ADD",
    "OP_KEEP",
    "OP_RUN",
    "OP_SAVE",
    "REASON_BRIDGE_READY",
    "REASON_IDENTITY_UNVERIFIED",
    "REASON_INTERNAL_ONLY",
    "REASON_NATIVE_SUPPORTED",
    "REASON_NATIVE_UNVERIFIED",
    "REASON_NO_MCP",
    "REASON_SOURCE_MISMATCH",
    "REASON_TRANSPORT_UNSUPPORTED",
    "REASON_UNAVAILABLE",
    "ROUTE_BLOCKED",
    "ROUTE_BRIDGE",
    "ROUTE_DIRECT",
    "RouteDecision",
    "RoutePreview",
    "RouteRequest",
    "plan_connections",
    "route_action",
    "route_preview",
]
