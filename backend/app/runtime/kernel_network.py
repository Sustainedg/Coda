"""内核级网络出口：跟随全局 / 使用代理 / 直连。

全局代理（``PlatformSetting.proxy_url``）原先只作用于「安装 / 更新 / 查询版本」。
但不同内核的诉求并不一样：有的必须走代理访问 GitHub，有的模型网关只允许内网直连。
这里把选择权下放到每个内核，存在 ``kernel_network_settings``：

* ``inherit``：沿用现有行为 —— 安装类命令用全局代理，运行时不额外干预；
* ``proxy``：安装类命令与运行都用这里指定的代理（留空回落到全局代理）；
* ``direct``：安装类命令与运行都**清除**代理环境变量，强制直连。

安全边界：出口过滤（``CODA_EGRESS_MODE``）始终优先 —— ``block`` / ``allowlist``
模式下，运行环境里的 blackhole 代理不会被 ``direct`` 去掉（见 :func:`apply_to_run_env`）。
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import SessionLocal
from ..egress import egress_mode
from ..models import KernelNetworkSetting, PlatformSetting

#: 合法模式（顺序即界面顺序）。
MODES = ("inherit", "proxy", "direct")

#: 注入给子进程的代理环境变量（大小写都写，兼容 curl / git / Node / Python）。
PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

#: 安装类命令额外需要给 git 注入的配置（git 不读环境变量里的代理）。
GIT_PROXY_ENV_KEYS = ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")


@dataclass(slots=True)
class NetworkConfig:
    """一个内核解析后的网络配置。"""

    mode: str
    #: proxy 模式下实际生效的代理地址；direct / inherit 恒为 None。
    proxy_url: str | None
    #: 全局代理地址（界面回显与 inherit 回落用），可能为 None。
    global_proxy_url: str | None

    def to_dict(self) -> dict[str, str | None]:
        return {
            "mode": self.mode,
            "proxy_url": self.proxy_url,
            "global_proxy_url": self.global_proxy_url,
        }


async def global_proxy_url(session: AsyncSession) -> str | None:
    """全局代理地址（设置 → 网络）。"""
    row = (
        await session.execute(
            select(PlatformSetting).where(PlatformSetting.key == "proxy_url")
        )
    ).scalar_one_or_none()
    return (row.value or None) if row else None


async def resolve(session: AsyncSession | None, type_id: str) -> NetworkConfig:
    """读取一个内核的网络配置（缺行 = inherit）。

    ``session=None`` 是「只拼上下文、不碰库」的调用方（例如协作域的物化单测）传进来的：
    这种场景没有网络设置可读，按 ``inherit`` 处理，别让一次纯计算因为缺 session 崩掉。
    """
    if session is None:
        return NetworkConfig(mode="inherit", proxy_url=None, global_proxy_url=None)
    row = await session.get(KernelNetworkSetting, type_id)
    global_proxy = await global_proxy_url(session)
    mode = row.mode if row and row.mode in MODES else "inherit"
    if mode != "proxy":
        return NetworkConfig(mode=mode, proxy_url=None, global_proxy_url=global_proxy)
    proxy = ((row.proxy_url or "").strip() if row else "") or global_proxy
    return NetworkConfig(mode="proxy", proxy_url=proxy or None, global_proxy_url=global_proxy)


async def resolve_for_type(type_id: str) -> NetworkConfig:
    """``resolve`` 的便捷版：自己开一个会话（安装类命令没有现成 session）。"""
    async with SessionLocal() as session:
        return await resolve(session, type_id)


#: 走代理时必须直连的本地地址：HTTP MCP（常驻记忆库）等本地服务不能被代理转发。
_LOCAL_NO_PROXY = ("127.0.0.1", "localhost", "::1")


def _ensure_local_bypass(env: dict[str, str]) -> None:
    for key in ("NO_PROXY", "no_proxy"):
        current = [item.strip() for item in (env.get(key) or "").split(",") if item.strip()]
        existing = {item.lower() for item in current}
        for host in _LOCAL_NO_PROXY:
            if host.lower() not in existing:
                current.append(host)
        env[key] = ",".join(current)


def set_proxy_env(env: dict[str, str], proxy: str, *, include_git: bool = True) -> None:
    """把代理写进子进程环境变量（安装类命令默认连 git 配置一起写）。"""
    for key in PROXY_ENV_KEYS:
        env[key] = proxy
    # 本地回环服务（记忆库 HTTP MCP、平台内部接口）不能走代理。
    _ensure_local_bypass(env)
    if include_git:
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.proxy"
        env["GIT_CONFIG_VALUE_0"] = proxy


def clear_proxy_env(env: dict[str, str], *, include_git: bool = True) -> None:
    """清除代理环境变量（直连模式）。"""
    for key in PROXY_ENV_KEYS:
        env.pop(key, None)
    if include_git:
        for key in GIT_PROXY_ENV_KEYS:
            env.pop(key, None)


def apply_to_run_env(env: dict[str, str], mode: str, proxy_url: str | None) -> None:
    """把内核网络设置应用到一次**智能体运行**的子进程环境。

    出口过滤优先：``block`` / ``allowlist`` 模式注入的 blackhole 代理不能被
    ``direct`` 去掉，否则用户配置就能绕过安全策略。
    """
    if egress_mode() != "off":
        return
    if mode == "direct":
        clear_proxy_env(env, include_git=False)
    elif mode == "proxy" and proxy_url:
        set_proxy_env(env, proxy_url, include_git=False)
    # inherit：不动现有环境（服务进程自身的代理变量继续生效）


def apply_to_context(ctx, config: NetworkConfig) -> None:
    """把解析结果写进 ``AgentContext``（适配器 / 运行层据此决定网络出口）。"""
    ctx.network_mode = config.mode
    ctx.network_proxy = config.proxy_url


__all__ = [
    "MODES",
    "NetworkConfig",
    "apply_to_context",
    "apply_to_run_env",
    "clear_proxy_env",
    "global_proxy_url",
    "resolve",
    "resolve_for_type",
    "set_proxy_env",
]
