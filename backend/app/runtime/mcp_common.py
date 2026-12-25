"""MCP 运行层的**共享**错误类型与纯校验。

这里只放**叶子**内容：一个异常类与若干纯函数（地址规范化、令牌校验、名称规整）。
它们同时被 :mod:`app.runtime.mcp`（门面）与 :mod:`app.runtime.mcp_identities`
（身份逻辑）使用，因此单独成模块，避免二者互相 import 形成环。

:class:`McpError` 从 :mod:`app.runtime.mcp` **原样移到这里**，门面再从本模块
重新导出 —— 异常类只有一份，调用方 ``from app.runtime.mcp import McpError``
照旧可用。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

#: 回环主机：这些地址允许用明文 HTTP（本地调试 / 本机反代）。
_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1", "[::1]")

#: 默认端口：规范化时去掉。
_DEFAULT_PORTS = {"http": "80", "https": "443"}

#: 控制字符（含换行、回车、制表符）：凭据与地址里都不允许出现。
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

#: 凭据在界面上显示的**固定**掩码：不回显长度，也不为展示解密。
CREDENTIAL_MASK = "••••••••"


class McpError(ValueError):
    """MCP 操作失败：消息面向用户、可直接展示；``status_code`` 交给 API 层当状态码。"""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class Binding:
    """一项绑定：**服务** + 可选**身份**。

    绑定指向身份，**绝不**直接指向「当前那枚 Token」——换钥只改身份里的凭据，
    绑定本身不用动。
    """

    mcp_server_id: str
    identity_id: str | None = None


# --- 纯校验 -------------------------------------------------------------------


def owner_key(value: str | None) -> str:
    """归属比较用的键：``None`` 与空串都归到同一个「无归属」。

    注意这只是**比较**用的规范化，查询时仍要显式写 ``IS NULL``：
    ``None`` 绝不等于「不限归属」。
    """
    return str(value) if value else ""


def normalize_name(raw: object, *, label: str, max_length: int) -> str:
    """规整一个展示名 / 标签：去首尾空格，空值报错。"""
    text = str(raw or "").strip()
    if not text:
        raise McpError(f"{label}不能为空")
    if len(text) > max_length:
        raise McpError(f"{label}最多 {max_length} 个字符")
    return text


def normalize_secret(raw: object) -> str:
    """校验一枚**原始**令牌：它要能直接放进 HTTP 头。

    拒绝：空值、控制字符、带 ``Bearer`` 前缀、界面回显的掩码。
    """
    if raw is None:
        raise McpError("请填写令牌")
    text = str(raw).strip()
    if not text:
        raise McpError("令牌不能为空")
    if _CONTROL_RE.search(text):
        raise McpError("令牌里含有控制字符，请重新复制")
    if text.lower().startswith("bearer "):
        raise McpError("令牌不要带 Bearer 前缀，平台会自己加上")
    if "…" in text or "•" in text:
        raise McpError("这是掩码，请填写原始令牌")
    if len(text) > 4096:
        raise McpError("令牌过长")
    return text


def normalize_expiry(raw: object) -> datetime | None:
    """规整一个过期时间：必须是带时区的时刻，统一换算成 UTC。"""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, datetime):
        raise McpError("过期时间格式不正确")
    if raw.tzinfo is None:
        raise McpError("过期时间必须带时区")
    return raw.astimezone(timezone.utc)


def normalize_endpoint(raw: object) -> tuple[str, str]:
    """规范化一个 HTTP(S) 端点，返回 ``(规范化地址, 实例标识)``。

    规则：

    * 必须是完整地址（带 scheme 与主机）；
    * 只允许 HTTPS；明确的回环地址（localhost / 127.0.0.1 / ::1）可用 HTTP；
    * 拒绝 userinfo（``user:pass@``）、query、fragment、控制字符与非法端口；
    * 拒绝含糊路径（含 ``.`` / ``..`` 段或编码斜杠）；
    * 规范化 scheme / 主机大小写与默认端口，保留有意义的路径。

    实例标识取规范化后的 **origin**（scheme + 主机 + 非默认端口）：
    同一台服务的不同路径算同一个实例。
    """
    text = str(raw or "").strip()
    if not text:
        raise McpError("请填写服务器地址")
    if _CONTROL_RE.search(text):
        raise McpError("服务器地址里含有控制字符，请重新复制")
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise McpError("服务器地址必须以 http:// 或 https:// 开头")
    if parts.username or "@" in (parts.netloc or ""):
        raise McpError("服务器地址里不能带用户名或口令")
    if parts.query:
        raise McpError("服务器地址里不能带查询参数")
    if parts.fragment:
        raise McpError("服务器地址里不能带 # 片段")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise McpError("服务器地址缺少主机名")
    try:
        port = parts.port
    except ValueError:
        raise McpError("服务器地址的端口不合法") from None
    if port is not None and not (1 <= port <= 65535):
        raise McpError("服务器地址的端口不合法")
    if scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise McpError("服务器地址必须使用 https（只有本机回环地址可以用 http）")
    netloc = host
    if ":" in host and not host.startswith("["):
        netloc = f"[{host}]"
    if port is not None and str(port) != _DEFAULT_PORTS.get(scheme):
        netloc = f"{netloc}:{port}"
    path = parts.path or ""
    if path.endswith("/") and path != "/":
        path = path[:-1]
    if path == "/":
        path = ""
    if path:
        lowered = path.lower()
        if "/." in f"{lowered}/" or "%2f" in lowered or "%5c" in lowered:
            raise McpError("服务器地址的路径不合法")
    normalized = urlunsplit((scheme, netloc, path, "", ""))
    origin = urlunsplit((scheme, netloc, "", "", ""))
    return normalized, origin


def normalize_declared_endpoint(
    raw: object,
    *,
    path: str = "",
    hint: str = "",
    name: str = "",
) -> tuple[str, str]:
    """规范化端点，并按服务声明校验路径约定（例如 Memora 只接受 ``/mcp/agent``）。

    ``path`` 为空表示不限制路径；仅接受规范化后**完全相等**的路径，
    不猜其它部署形态。校验失败的消息面向用户，不回显原始输入。
    """
    normalized, origin = normalize_endpoint(raw)
    if path and urlsplit(normalized).path != path:
        prefix = f"「{name}」的" if name else ""
        message = f"{prefix}服务器地址路径必须是 {path}"
        if hint:
            message = f"{message}（{hint}）"
        raise McpError(message, status_code=422)
    return normalized, origin


__all__ = [
    "Binding",
    "CREDENTIAL_MASK",
    "McpError",
    "normalize_declared_endpoint",
    "normalize_endpoint",
    "normalize_expiry",
    "normalize_name",
    "normalize_secret",
    "owner_key",
]
