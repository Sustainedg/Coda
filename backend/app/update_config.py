"""自更新配置层：合并数据库 / 环境变量 / 内置默认，并负责校验与 Token 加解密。

优先级固定为：``PlatformSetting（界面保存） > 环境变量（CODA_UPDATE_*） > 代码内置默认``。
本模块不导入任何 ``app.api.*`` / ``app.runtime.*``：代理地址直接查 ``PlatformSetting``，
GitHub Token 只经 :mod:`app.security` 加密、解密与掩码，明文永不进入 API 响应或日志。
"""

from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from sqlmodel import select

from . import security
from .db import SessionLocal
from .models import PlatformSetting
from .settings import get_settings

logger = logging.getLogger("coda.selfupdate")

#: GitHub 默认仓库（可用 ``CODA_UPDATE_REPO`` 覆盖）。
DEFAULT_REPO = "Sustainedg/Coda"

#: GitHub API 默认基址（私有 GitHub Enterprise 可用 ``CODA_UPDATE_GITHUB_API`` 覆盖）。
DEFAULT_API_BASE = "https://api.github.com"

#: 内置 Cloudflare R2 / 静态备用源基址（公开自定义域名，匿名只读）。
#: 用户无需在界面配置；GitHub 快就不请求它，慢 / 不稳时自动切换。
DEFAULT_R2_BASE_URL: str | None = "https://git.nihilo.date/coda"

#: 选源策略枚举（默认 github_first：GitHub 快速稳定时不请求 R2）。
STRATEGIES = ("github_first", "r2_first", "race")
DEFAULT_STRATEGY = "github_first"

#: GitHub 快速判定与冷却默认值。
DEFAULT_GITHUB_FAST_TIMEOUT = 3.0
DEFAULT_GITHUB_LATENCY_MS = 1500.0
DEFAULT_GITHUB_COOLDOWN_SECONDS = 600.0
DEFAULT_MIN_DOWNLOAD_BPS = 128 * 1024

#: 数据库键名。
_KEY_R2_BASE_URL = "update_r2_base_url"
_KEY_GITHUB_TOKEN = "update_github_token"
_KEY_PROXY_URL = "proxy_url"

#: API 请求中「未传该字段」的哨兵（与显式传空串 / null 区分）。
UNSET: Any = object()

_HOST_RE = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


class UpdateConfigError(ValueError):
    """更新配置非法。消息面向用户且可操作，可安全回传到 422 响应。"""


@dataclass(frozen=True)
class UpdateConfig:
    """一次读取得到的生效配置快照（明文 Token 只在内存里，不进视图响应）。"""

    repo: str
    github_api: str
    r2_base_url: str | None
    r2_source: str
    default_r2_base_url: str | None
    strategy: str
    github_token: str | None = field(repr=False)
    github_token_source: str
    github_fast_timeout: float
    github_latency_ms: float
    github_cooldown_seconds: float
    min_download_bps: int
    update_pubkeys: tuple[str, ...]
    update_sources_raw: str | None

    @property
    def has_custom_sources(self) -> bool:
        return bool((self.update_sources_raw or "").strip())

    @property
    def has_r2_source(self) -> bool:
        return bool(self.r2_base_url)


def validate_update_base_url(raw: str | None) -> str:
    """校验并规范化备用更新源基址；空串返回空串（表示清除配置）。

    规则：去首尾空白、只允许 http/https、必须含合法 hostname、拒绝空白 / 换行 /
    控制字符、禁止填 ``api.github.com``；通过后去掉末尾多余的 ``/``。
    """
    value = (raw or "").strip()
    if not value:
        return ""
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise UpdateConfigError("更新源地址不能包含空白、换行或控制字符")
    parsed = urlparse(value)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise UpdateConfigError("更新源地址必须以 http:// 或 https:// 开头")
    hostname = (parsed.hostname or "").strip().rstrip(".")
    if not hostname or not _valid_hostname(hostname):
        raise UpdateConfigError("更新源地址缺少合法的主机名")
    if hostname.lower() == "api.github.com":
        raise UpdateConfigError("更新源地址不能填 api.github.com（GitHub 源由系统内置）")
    try:
        _ = parsed.port
    except ValueError:
        raise UpdateConfigError("更新源地址的端口不合法") from None
    return value.rstrip("/")


def _valid_hostname(hostname: str) -> bool:
    """校验主机名：支持域名 / IPv4，也支持 IPv6 字面量（urlparse 返回去括号形式）。"""
    if ":" in hostname:
        try:
            return ipaddress.ip_address(hostname).version == 6
        except ValueError:
            return False
    return bool(_HOST_RE.match(hostname))


async def _read_platform_settings() -> dict[str, str]:
    """一次读取需要的平台设置；数据库尚未初始化 / 不可用时按空处理（有诊断日志）。"""
    keys = (_KEY_R2_BASE_URL, _KEY_GITHUB_TOKEN, _KEY_PROXY_URL)
    try:
        async with SessionLocal() as session:
            rows = (
                await session.execute(
                    select(PlatformSetting).where(PlatformSetting.key.in_(keys))
                )
            ).scalars().all()
    except Exception as exc:  # noqa: BLE001 - 测试 / 首启尚未建表时按未配置处理
        logger.debug("更新配置：读取平台设置失败，按环境变量 / 默认值处理：%s", exc)
        return {}
    return {row.key: (row.value or "") for row in rows}


async def read_proxy_url() -> str | None:
    """直接读平台代理（``PlatformSetting.proxy_url``），不反向依赖 ``app.api.system``。"""
    rows = await _read_platform_settings()
    value = (rows.get(_KEY_PROXY_URL) or "").strip()
    return value or None


def _setting_str(name: str, default: str | None = None) -> str | None:
    value = getattr(get_settings(), name, default)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _setting_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = getattr(get_settings(), name, default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def _setting_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = getattr(get_settings(), name, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def _resolve_r2(
    db_rows: dict[str, str], settings: Any
) -> tuple[str | None, str]:
    """解析生效的 R2 基址与来源：settings > env > builtin。"""
    raw_db = (db_rows.get(_KEY_R2_BASE_URL) or "").strip()
    if raw_db:
        try:
            normalized = validate_update_base_url(raw_db)
        except UpdateConfigError as exc:
            logger.warning("更新配置：数据库里的备用更新源地址无效，已忽略：%s", exc)
            normalized = ""
        if normalized:
            return normalized, "settings"

    raw_env = getattr(settings, "update_r2_base_url", None)
    env_text = raw_env.strip() if isinstance(raw_env, str) else ""
    if env_text:
        if env_text.lower() in ("off", "disabled"):
            return None, "none"
        try:
            return validate_update_base_url(env_text), "env"
        except UpdateConfigError as exc:
            logger.warning("更新配置：环境变量里的备用更新源地址无效，已忽略：%s", exc)

    if DEFAULT_R2_BASE_URL:
        try:
            return validate_update_base_url(DEFAULT_R2_BASE_URL), "builtin"
        except UpdateConfigError as exc:
            logger.warning("更新配置：内置备用更新源地址无效，已忽略：%s", exc)
    return None, "none"


def _resolve_token(
    db_rows: dict[str, str], settings: Any
) -> tuple[str | None, str]:
    """解析 GitHub Token 与来源：settings（库内加密） > env > none。"""
    encrypted = (db_rows.get(_KEY_GITHUB_TOKEN) or "").strip()
    if encrypted:
        plain = security.decrypt(encrypted)
        if plain and plain.strip():
            return plain.strip(), "settings"
        logger.warning("更新配置：数据库里的 GitHub Token 无法解密，已忽略")
    env_token = getattr(settings, "update_github_token", None)
    if isinstance(env_token, str) and env_token.strip():
        return env_token.strip(), "env"
    return None, "none"


def _decode_pubkeys(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, str) or not raw.strip():
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


async def read_effective_config() -> UpdateConfig:
    """读取当前生效配置（DB PlatformSetting > 环境变量 > 内置默认）。"""
    settings = get_settings()
    db_rows = await _read_platform_settings()
    r2_base_url, r2_source = _resolve_r2(db_rows, settings)
    token, token_source = _resolve_token(db_rows, settings)

    strategy_raw = (_setting_str("update_strategy") or DEFAULT_STRATEGY).lower()
    if strategy_raw not in STRATEGIES:
        logger.warning("更新配置：未知的选源策略 %s，已回退默认 %s", strategy_raw, DEFAULT_STRATEGY)
        strategy_raw = DEFAULT_STRATEGY

    return UpdateConfig(
        repo=_setting_str("update_repo") or DEFAULT_REPO,
        github_api=(_setting_str("update_github_api") or DEFAULT_API_BASE).rstrip("/"),
        r2_base_url=r2_base_url,
        r2_source=r2_source,
        default_r2_base_url=DEFAULT_R2_BASE_URL,
        strategy=strategy_raw,
        github_token=token,
        github_token_source=token_source,
        github_fast_timeout=_setting_float(
            "update_github_fast_timeout", DEFAULT_GITHUB_FAST_TIMEOUT, minimum=0.1
        ),
        github_latency_ms=_setting_float(
            "update_github_latency_ms", DEFAULT_GITHUB_LATENCY_MS, minimum=0.0
        ),
        github_cooldown_seconds=_setting_float(
            "update_github_cooldown_seconds", DEFAULT_GITHUB_COOLDOWN_SECONDS, minimum=0.0
        ),
        min_download_bps=_setting_int(
            "update_min_download_bps", DEFAULT_MIN_DOWNLOAD_BPS, minimum=0
        ),
        update_pubkeys=_decode_pubkeys(_setting_str("update_pubkeys")),
        update_sources_raw=_setting_str("update_sources"),
    )


def config_view(cfg: UpdateConfig) -> dict[str, Any]:
    """给界面的当前配置视图：永不返回明文 Token。"""
    return {
        "r2_base_url": cfg.r2_base_url,
        "r2_source": cfg.r2_source,
        "default_r2_base_url": cfg.default_r2_base_url,
        "strategy": cfg.strategy,
        "github_token_configured": bool(cfg.github_token),
        "github_token_masked": security.mask(cfg.github_token),
        "github_token_source": cfg.github_token_source,
        "has_custom_sources": cfg.has_custom_sources,
    }


async def _upsert_setting(session: Any, key: str, value: str) -> None:
    row = (
        await session.execute(
            select(PlatformSetting).where(PlatformSetting.key == key)
        )
    ).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if row is None:
        session.add(PlatformSetting(key=key, value=value, updated_at=now))
    else:
        row.value = value
        row.updated_at = now


async def _delete_setting(session: Any, key: str) -> None:
    row = (
        await session.execute(
            select(PlatformSetting).where(PlatformSetting.key == key)
        )
    ).scalar_one_or_none()
    if row is not None:
        await session.delete(row)


def _validate_token(raw: str) -> str:
    value = raw.strip()
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise UpdateConfigError("GitHub Token 不能包含空白、换行或控制字符")
    return value


async def save_update_config(
    *,
    r2_base_url: Any = UNSET,
    github_token: Any = UNSET,
    clear_github_token: bool = False,
) -> UpdateConfig:
    """保存界面提交的配置（先全量校验，再在同一事务里一次提交）。

    * ``r2_base_url`` 传了：空串 / None = 删除 DB 记录（回退环境变量 / 内置默认）；
      非空 = 校验后写库。
    * ``clear_github_token`` 为 True：删除库内 Token；
    * 否则 ``github_token`` 传了非空字符串：校验后经 ``security.encrypt`` 写库；
      传空串 / None 时保持原值不变（防止表单空框误删已有 Token）。
    """
    r2_action: str | None = None
    if r2_base_url is not UNSET:
        normalized = validate_update_base_url(r2_base_url if isinstance(r2_base_url, str) else "")
        r2_action = normalized  # 空串表示清除 DB 记录

    token_action: str | None = None
    if clear_github_token:
        token_action = ""
    elif github_token is not UNSET and isinstance(github_token, str) and github_token.strip():
        encrypted = security.encrypt(_validate_token(github_token))
        if not encrypted:
            raise UpdateConfigError("GitHub Token 加密失败，请稍后重试")
        token_action = encrypted

    if r2_action is not None or token_action is not None:
        async with SessionLocal() as session:
            if r2_action is not None:
                if r2_action:
                    await _upsert_setting(session, _KEY_R2_BASE_URL, r2_action)
                else:
                    await _delete_setting(session, _KEY_R2_BASE_URL)
            if token_action is not None:
                if token_action:
                    await _upsert_setting(session, _KEY_GITHUB_TOKEN, token_action)
                else:
                    await _delete_setting(session, _KEY_GITHUB_TOKEN)
            await session.commit()
    return await read_effective_config()
