"""Memora 的主体核验：一次只读请求，换一个「这把钥匙属于哪个私有项目」。

声明在 :mod:`app.builtin_mcp`（``verification_kind="memora_projects"``），由
:mod:`app.runtime.mcp_identities` 的**静态工厂表**分发 —— 数据库里只存这个稳定标识，
后端不按字符串动态导入模块。

口径（《工程实施手册》T12 §12.2）：

* 输入必须是完整的 MCP 地址，首版只支持根路径部署的 ``/mcp/agent``；
* 只发**一次** ``GET {origin}/api/agent/v1/projects``，只带一个 Bearer 与
  ``Accept: application/json``，不携带人类 Cookie、管理令牌或其它 MCP 请求头；
* 先过网络出口策略，再套出口过滤传输层；拒绝重定向、默认校验 TLS；
* 一次操作总超时 10 秒，最多读取 1 MiB（解压后）响应；
* 只接受 ``200`` 的 JSON 数组；必须**恰好一个** ``agent_private`` 项目，用它作主体标识；
* 失败一律抛 :class:`~app.runtime.mcp_common.McpError`：消息面向用户，
  不回显上游正文、请求头或响应体。

本模块是运行层的叶子实现：只依赖标准库、``httpx``、出口过滤与共享的纯校验函数，
不碰数据库、不发接口层事件。
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from ..egress import blocked_message, host_allowed, wrap_client
from .mcp_common import McpError, normalize_endpoint
from .mcp_identities import IdentityProof, IdentityProject

#: 核验请求的总超时（含连接）：一次操作最多 10 秒。
TIMEOUT_SECONDS = 10.0

#: 响应体上限（解压后）：超过就中止，不把整份项目清单读进内存。
MAX_BODY_BYTES = 1 << 20

#: Memora 首版只支持根路径部署的这一个 MCP 路径。
MCP_PATH = "/mcp/agent"

#: 核验用的只读项目列表接口（由 MCP 地址的 origin 拼出来，用户不能另填）。
PROJECTS_PATH = "/api/agent/v1/projects"

#: 接受的可见性与权限取值；出现别的值按「格式不符」拒绝，不猜。
VISIBILITIES = ("agent_private", "workspace_shared")
ACCESSES = ("read", "write", "delete")


def _origin_for(endpoint: str) -> str:
    """校验并取出服务实例的 origin（scheme + 主机 + 非默认端口）。

    路径必须是 ``/mcp/agent``：不猜别的部署形态，也不接受含糊路径。
    """
    normalized, origin = normalize_endpoint(endpoint)
    # normalize_endpoint 已按约定去掉**单个**末尾斜杠；这里直接比完整路径，
    # 不再二次 rstrip，避免 ``/mcp/agent///`` 这类模糊路径混过校验。
    if urlsplit(normalized).path != MCP_PATH:
        raise McpError(
            "请填写 Memora 的 MCP 地址（形如 https://<主机>/mcp/agent）；"
            "首版只支持根路径部署",
            status_code=422,
        )
    return origin


def _default_client() -> httpx.AsyncClient:
    """核验专用的 HTTP 客户端：不跟随重定向、默认校验 TLS、不带任何 Cookie。"""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(TIMEOUT_SECONDS, connect=TIMEOUT_SECONDS),
        follow_redirects=False,
    )


async def _read_body(client: httpx.AsyncClient, url: str, secret: str) -> bytes:
    """发那一次 GET，并按状态码 / 类型 / 长度三重收口。"""
    headers = {"Authorization": f"Bearer {secret}", "Accept": "application/json"}
    try:
        # 单次 socket 超时管不住慢速分片：整次请求与读取都必须落在 10 秒总超时里。
        async with asyncio.timeout(TIMEOUT_SECONDS):
            async with client.stream("GET", url, headers=headers) as response:
                status = response.status_code
                if status in (401, 403):
                    raise McpError(
                        "Memora 拒绝了这个令牌：请确认令牌有效、属于这个地址且未过期",
                        status_code=422,
                    )
                if status != 200:
                    raise McpError(
                        f"Memora 返回了意外的状态码 {status}（核验只接受 200）",
                        status_code=502,
                    )
                # 只接受精确的 application/json（可带参数），
                # 不放行 application/jsonp、application/json-patch+json 这类近似类型。
                content_type = (response.headers.get("content-type") or "").split(";", 1)[0]
                if content_type.strip().lower() != "application/json":
                    raise McpError(
                        "Memora 的核验响应不是 JSON，请确认地址确实指向 Memora",
                        status_code=502,
                    )
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_BODY_BYTES:
                        raise McpError(
                            "Memora 的核验响应过大（超过 1 MiB），已中止",
                            status_code=502,
                        )
                    chunks.append(chunk)
                return b"".join(chunks)
    except McpError:
        raise
    except TimeoutError:
        raise McpError(
            f"核验 Memora 超时（{TIMEOUT_SECONDS:g} 秒），请检查地址与网络",
            status_code=504,
        ) from None
    except httpx.TimeoutException:
        raise McpError(
            f"核验 Memora 超时（{TIMEOUT_SECONDS:g} 秒），请检查地址与网络",
            status_code=504,
        ) from None
    except httpx.HTTPError:
        # 出口策略拦截也会走到这里（ConnectError）：消息面向用户，不带请求细节。
        raise McpError("连接 Memora 失败，请检查地址与网络", status_code=502) from None


def _parse_projects(raw: bytes) -> tuple[tuple[IdentityProject, ...], str]:
    """把项目数组解析成只读摘要 + 唯一私有项目 id（主体依据）。"""
    try:
        data: Any = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise McpError("Memora 的核验响应不是合法 JSON", status_code=502) from None
    if not isinstance(data, list):
        raise McpError("Memora 的核验响应必须是一个项目数组", status_code=502)
    projects: list[IdentityProject] = []
    private_ids: list[str] = []
    seen: set[str] = set()

    def text_field(item: dict[str, Any], field: str) -> str:
        """只接受字符串字段：数字 / 布尔 / 数组 / 对象一律按格式不符拒绝。"""
        value = item.get(field)
        if not isinstance(value, str):
            raise McpError("Memora 返回的项目格式不正确", status_code=502)
        return value.strip()

    for item in data:
        if not isinstance(item, dict):
            raise McpError("Memora 返回的项目格式不正确", status_code=502)
        project_id = text_field(item, "id")
        name = text_field(item, "name")
        visibility = text_field(item, "visibility")
        access = text_field(item, "access")
        if not project_id or not name:
            raise McpError("Memora 返回的项目缺少 id 或名称", status_code=502)
        if visibility not in VISIBILITIES or access not in ACCESSES:
            raise McpError("Memora 返回的项目可见性或权限不受支持", status_code=502)
        if project_id in seen:
            raise McpError(
                "Memora 返回的项目里有重复 ID，无法判定主体", status_code=502
            )
        seen.add(project_id)
        projects.append(
            IdentityProject(
                id=project_id,
                name=name,
                visibility=visibility,
                access=access,
            )
        )
        if visibility == "agent_private":
            private_ids.append(project_id)
    if not private_ids:
        raise McpError(
            "这个令牌没有私有项目，无法建立身份；请确认它是 Memora 的 Agent 令牌",
            status_code=422,
        )
    if len(private_ids) > 1:
        raise McpError(
            "这个令牌对应多个私有项目，无法判定主体；请核对 Memora 侧的 Agent 配置",
            status_code=422,
        )
    return tuple(projects), private_ids[0]


class MemoraProjectsVerifier:
    """Memora 的项目列表核验器（实现 :class:`IdentityVerifier` 协议）。

    ``client_factory`` 只为测试注入本地传输用（与 ``HttpConnection`` 同一做法）：
    生产路径不读环境变量、不读数据库，也不存在「跳过核验」的开关。
    """

    def __init__(
        self, *, client_factory: Callable[[], httpx.AsyncClient] | None = None
    ) -> None:
        self._client_factory = client_factory

    async def __call__(
        self,
        *,
        endpoint: str,
        secret: str,
        instance_key: str,
        endpoint_revision: int,
    ) -> IdentityProof:
        origin = _origin_for(endpoint)
        url = f"{origin}{PROJECTS_PATH}"
        # 先过出口策略再套过滤层：用户输入不允许被自行加进放行名单。
        if not host_allowed(url):
            raise McpError(blocked_message(url), status_code=422)
        client = (self._client_factory or _default_client)()
        wrap_client(client)
        try:
            raw = await _read_body(client, url, secret)
        finally:
            # 取消 / 超时 / 异常都要关掉客户端，不留下挂起的连接。
            await client.aclose()
        projects, subject_key = _parse_projects(raw)
        return IdentityProof(
            instance_key=instance_key,
            subject_key=subject_key,
            endpoint_revision=endpoint_revision,
            verified_at=datetime.now(timezone.utc),
            projects=projects,
        )


__all__ = [
    "ACCESSES",
    "MAX_BODY_BYTES",
    "MCP_PATH",
    "MemoraProjectsVerifier",
    "PROJECTS_PATH",
    "TIMEOUT_SECONDS",
    "VISIBILITIES",
]
