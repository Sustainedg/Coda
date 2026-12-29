"""桌面端「允许局域网连接」时的对外暴露面闸门。

背景：桌面本机形态的后端默认**只监听 127.0.0.1**，同机进程能碰、别的机器碰不到。
但「让远端 Coda 把对话跑在本机」这条链路（设备域的执行端）要求本机**能被远端访问**：
远端用「本机地址 + 配对码」换设备令牌，再把每一轮转发到 ``/api/devices/runs``。

直接改成监听 ``0.0.0.0`` 会把**整个平台**（含登录接口、对话、凭据）暴露给局域网，
风险太大。因此这里按方案（``docs/计划任务/desktop-remote-device.md`` §11 R1）把
暴露面**收窄到一小撮设备域接口**：其余路径对非回环来源一律 403。

允许的路径（其余一律拒绝）：

* ``GET  /api/health``          —— 探活与版本（无敏感信息）
* ``GET  /api/devices/info``    —— 公开信息：确认「对面确实是 Coda」
* ``POST /api/devices/pair``    —— 公开 + 配对码 + 按 IP 限流：换设备令牌
* ``POST /api/devices/runs``    —— 设备令牌：执行一轮
* ``POST /api/devices/runs/{id}/cancel`` —— 设备令牌：取消那一轮
* ``GET  /api/devices/agents``  —— 设备令牌：读这台机器上的智能体名单
  （「选了设备就选那台设备的智能体」要靠它；名单只含归属用户自己的智能体）
* ``/api/mcp``                  —— 对外 MCP 端点（Streamable HTTP）。受
  ``desktop_lan_mcp_enabled`` 控制，默认随 ``desktop_lan`` 放行；端点自身强制校验
  ``cmcp_`` 令牌（回环亦不豁免）。管理接口 ``/api/mcp-tokens`` 永远不放行。

这些接口**自己**还有一层鉴权（配对码 / 设备令牌），本闸门只负责「别的不给碰」。

实现刻意用**纯 ASGI 中间件**而不是 ``BaseHTTPMiddleware``：后者会包一层
StreamingResponse，SSE 长连接（对话流 / 协作流）会被它的缓冲语义影响。
"""
from __future__ import annotations

import re

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .settings import get_settings

#: 回环主机名 / 地址：桌面壳自己的页面与本机浏览器都走这里，**不受**本闸门限制。
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

#: 精确放行的路径。
ALLOWED_PATHS = frozenset(
    {
        "/api/health",
        "/api/devices/info",
        "/api/devices/pair",
        "/api/devices/runs",
        "/api/devices/agents",
    }
)

#: 放行的路径模板（``/api/devices/runs/{run_id}/cancel``）。
ALLOWED_PATTERNS = (re.compile(r"^/api/devices/runs/[^/]+/cancel$"),)


def is_loopback(host: str | None) -> bool:
    """判断来源是不是本机回环。

    IPv6 回环在有些栈里表示成 ``::ffff:127.0.0.1``（IPv4 映射），一并认掉。
    **拿不到来源（None / 空串）时一律当作非回环** —— 认成回环等于放行，宁可误伤。
    """
    if not host:
        return False
    normalized = host.strip().lower()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    if normalized.startswith("::ffff:"):
        normalized = normalized[len("::ffff:") :]
    return normalized in LOOPBACK_HOSTS


def allows_lan_path(path: str) -> bool:
    """局域网来源能不能碰这个路径。"""
    if get_settings().desktop_lan_mcp_enabled and path.rstrip("/") == "/api/mcp":
        return True
    if path in ALLOWED_PATHS:
        return True
    return any(pattern.match(path) for pattern in ALLOWED_PATTERNS)


class LanGuardMiddleware:
    """非回环来源只放行设备域的少量接口（见模块文档）。

    仅在 ``settings.desktop_lan`` 为真时生效 —— 网页 / Docker / 移动端不受影响。
    开关**按请求读**：测试可以改设置，不必重启进程。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        settings = get_settings()
        if scope.get("type") == "http" and settings.desktop_lan:
            client = scope.get("client")
            host = client[0] if client else None
            if not is_loopback(host) and not allows_lan_path(scope.get("path", "")):
                detail = (
                    "本机只对局域网开放设备配对接口（/api/devices/*）与外部 MCP 端点（/api/mcp），"
                    "其余接口不对外。"
                    if settings.desktop_lan_mcp_enabled
                    else "本机只对局域网开放设备配对接口（/api/devices/*），其余接口不对外。"
                )
                response = JSONResponse(status_code=403, content={"detail": detail})
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
