"""平台自更新的多源引擎：GitHub 优先测速 + Cloudflare R2 自适应切换。

核心策略（默认 ``github_first``）：
1. GitHub 网络快速且稳定时直接走 GitHub，**0 次请求 R2**（最省钱）；
2. GitHub 慢 / 超时 / 403 / 断流 / 龟速时自动切换 Cloudflare R2（或任意静态清单源），
   并把 GitHub 记入内存不稳冷却期；
3. 下载阶段采用流式分块读取，带体积上限与低速 / 断流守卫，必要时延迟解析备用源同版本包。

本模块是纯网络 / 协议层：不依赖 ``app.api.*`` / ``app.runtime.*``；代理读取与 Token
加解密由 :mod:`app.update_config` 提供，清单规范化与可选 Ed25519 验签由
:mod:`app.update_manifest` 提供。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol
from urllib.parse import quote, unquote, urljoin, urlparse

import httpx

from . import update_config, update_manifest
from .update_config import DEFAULT_API_BASE, DEFAULT_REPO

logger = logging.getLogger("coda.selfupdate")

#: 一次完整检测 / 下载请求的预算（秒）；未配置备用源时 GitHub 走完整预算。
CHECK_TIMEOUT = httpx.Timeout(20.0, connect=10.0)

#: 产物包下载预算：大包在慢链路上可能跑几分钟，读超时放宽到 120 秒。
DOWNLOAD_TIMEOUT = httpx.Timeout(600.0, connect=10.0, read=120.0)

#: 清单源单次探测默认预算（秒）。
MANIFEST_TIMEOUT = 8.0

#: 产物包体积上限：backend 源码 + dist 也就几十 MB，给三倍余量防失控下载。
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024

#: 流式下载分块大小与低速守卫观察窗口（秒）。
DOWNLOAD_CHUNK_BYTES = 64 * 1024
DOWNLOAD_GUARD_SECONDS = 5.0

#: 发往 GitHub 的 User-Agent（GitHub API 要求带 UA）。
USER_AGENT = "Coda-SelfUpdate"

#: 产物包文件名（与 ``release.sh`` 打包名一致）。
_ASSET_NAME = update_manifest.ARTIFACT_NAME

#: 版本号里允许的字符（tag 形如 v0.44 / V0.44，目录名要拿它拼，不能放任任意串）。
_VERSION_RE = re.compile(r"^[vV]\d+(?:\.\d+)*$")

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

#: 多源全部失败时的中性文案。
NEUTRAL_UNAVAILABLE = "更新源暂时不可用，请稍后重试"

#: 进程内 REST API ETag 缓存：键为 ``(url, token_fingerprint)``，只存密文指纹不存明文 Token。
_etag_cache: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}


class SelfUpdateError(Exception):
    """自更新失败。message 面向用户，可直接透传到界面。"""


class GitHubRateLimitError(SelfUpdateError):
    """GitHub API 命中 403 / 429 限流：用于触发备用源切换与明确提示。"""


class _WebFallback(Exception):
    """Web Redirect 通道遇到非确定结果，需要降级到 REST API。"""


@dataclass(frozen=True)
class DownloadCandidate:
    """同一版本的一条具体下载路径。"""

    url: str
    source_id: str
    expected_size: int | None = None
    #: 仅发往该候选的专属请求头（例如直连官方 GitHub API 域的鉴权头）；绝不跨候选复用。
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Release:
    """一个可安装版本的摘要（来自 GitHub Release 或签名清单）。"""

    tag: str
    version: str
    title: str
    notes: str
    published_at: str
    asset_url: str
    asset_size: int
    sha256: str | None
    #: 以下为内部多源调度字段，不进入 to_dict() 对外响应。
    source_id: str = "github"
    candidates: tuple[DownloadCandidate, ...] = ()
    sha256_candidates: tuple[DownloadCandidate, ...] = ()
    #: 当前主源失败 / 龟速时，按需延迟解析备用源同版本包。
    fallback_source_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "version": self.version,
            "title": self.title,
            "notes": self.notes,
            "published_at": self.published_at,
            "asset_size": self.asset_size,
        }


@dataclass(frozen=True)
class SourceProbeResult:
    """一次单源探测的结果。"""

    source_id: str
    kind: str
    release: Release | None
    latency_ms: float | None
    error: str | None = None
    rate_limited: bool = False


class UpdateSource(Protocol):
    """一个可查询最新版本、并可补齐校验值的更新源。"""

    id: str
    kind: str
    priority: int
    timeout: float

    async def fetch_latest(
        self,
        *,
        client: httpx.AsyncClient,
        timeout_override: float | None = None,
    ) -> Release | None: ...

    async def resolve_sha256(
        self, release: Release, *, client: httpx.AsyncClient
    ) -> str | None: ...


class SourceHealthTracker:
    """内存级源健康状态：记录不稳冷却窗口，进程重启清零。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._unhealthy_until: dict[str, float] = {}

    def mark_unhealthy(self, source_id: str, cooldown_seconds: float) -> None:
        self._unhealthy_until[source_id] = self._clock() + max(0.0, cooldown_seconds)

    def is_unhealthy(self, source_id: str) -> bool:
        until = self._unhealthy_until.get(source_id)
        if until is None:
            return False
        if self._clock() >= until:
            self._unhealthy_until.pop(source_id, None)
            return False
        return True

    def mark_healthy(self, source_id: str) -> None:
        self._unhealthy_until.pop(source_id, None)

    def reset(self) -> None:
        self._unhealthy_until.clear()


#: 进程级健康状态与 ETag 缓存（配置保存后由 :func:`reset_update_state` 清理）。
DEFAULT_HEALTH = SourceHealthTracker()


def reset_update_state() -> None:
    """清理进程内 ETag 缓存与源健康冷却（配置保存后调用）。"""
    _etag_cache.clear()
    DEFAULT_HEALTH.reset()


def _normalize_version(tag: str) -> str | None:
    """tag → 本项目口径的版本号（``v0.44`` → ``V0.44``）；不是版本 tag 则 None。"""
    if not _VERSION_RE.match(tag or ""):
        return None
    return f"V{tag[1:]}"


def _version_sort_key(version: str) -> tuple[int, ...]:
    """``V0.43`` → ``(0, 43)``、``V0.1.1`` → ``(0, 1, 1)``，用于版本排序。"""
    parts = [int(part) for part in version.lstrip("vV").split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def version_gt(a: str, b: str) -> bool:
    return _version_sort_key(a) > _version_sort_key(b)


def version_eq(a: str, b: str) -> bool:
    return _version_sort_key(a) == _version_sort_key(b)


def _fetch_dict(data: dict[str, Any], key: str) -> str:
    """从 JSON 里取字符串字段（缺了给空串）。"""
    value = data.get(key)
    return value if isinstance(value, str) else ""


def parse_release(data: dict[str, Any]) -> Release | None:
    """把 GitHub Release JSON 翻成 :class:`Release`；不是版本 tag 或没有产物包则 None。

    SHA256 优先从 Release 正文的 ``sha256: <hex>`` 行提取（``release.sh`` 会写），
    让同名版本冲突校验不必再打一次 tags API。
    """
    tag = _fetch_dict(data, "tag_name")
    version = _normalize_version(tag)
    if version is None:
        return None
    assets = data.get("assets")
    if not isinstance(assets, list):
        return None
    target = None
    for item in assets:
        if not isinstance(item, dict):
            continue
        if _fetch_dict(item, "name") == _ASSET_NAME:
            target = item
    if target is None:
        return None
    size = target.get("size")
    notes = _fetch_dict(data, "body")
    return Release(
        tag=tag,
        version=version,
        title=_fetch_dict(data, "name") or tag,
        notes=notes,
        published_at=_fetch_dict(data, "published_at"),
        asset_url=_fetch_dict(target, "browser_download_url"),
        asset_size=size if isinstance(size, int) else 0,
        sha256=_extract_sha256_from_notes(notes),
    )


def _extract_sha256_from_notes(notes: str) -> str | None:
    """从 Release 正文里找 ``sha256: <64 位 hex>``。"""
    match = re.search(r"sha256\s*[:：]\s*([0-9a-fA-F]{64})", (notes or ""), re.IGNORECASE)
    return match.group(1).lower() if match else None


def _token_fingerprint(token: str | None) -> str:
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _api_headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _candidate_headers(candidate: DownloadCandidate) -> dict[str, str]:
    headers = dict(candidate.headers)
    headers.setdefault("User-Agent", USER_AGENT)
    return headers


async def _make_client(timeout: httpx.Timeout | float = CHECK_TIMEOUT) -> httpx.AsyncClient:
    """按平台代理创建客户端（代理直接读 PlatformSetting，无反向依赖）。"""
    proxy = await update_config.read_proxy_url()
    kwargs: dict[str, Any] = {"follow_redirects": True, "timeout": timeout}
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.AsyncClient(**kwargs)


@dataclass(frozen=True)
class GitHubSource:
    """GitHub Releases 源：免 API 302 探测 + REST API ETag 缓存 + 可选 Token。"""

    id: str = "github"
    kind: str = "github"
    priority: int = 10
    repo: str = DEFAULT_REPO
    api_base: str = DEFAULT_API_BASE
    token: str | None = None
    timeout: float = 20.0

    def _decorate(self, release: Release) -> Release:
        asset_url = release.asset_url
        candidates: tuple[DownloadCandidate, ...] = ()
        sha_candidates: tuple[DownloadCandidate, ...] = ()
        if asset_url:
            candidates = (
                DownloadCandidate(
                    asset_url,
                    self.id,
                    release.asset_size if release.asset_size > 0 else None,
                ),
            )
            sha_candidates = (DownloadCandidate(f"{asset_url}.sha256", self.id),)
        return replace(
            release,
            source_id=self.id,
            candidates=candidates,
            sha256_candidates=sha_candidates,
        )

    def _missing_asset_error(self, tag: str) -> SelfUpdateError:
        return SelfUpdateError(
            f"最新 Release {tag} 缺少 {_ASSET_NAME}（或产物名不正确），可能发布尚未完成；"
            "请维护者补传更新包与 .sha256 后再检测"
        )

    async def _release_from_tag(
        self, tag: str, version: str, client: httpx.AsyncClient
    ) -> Release:
        """由 tag 确定性拼出下载地址，先取 coda-release.json，404 再 HEAD 核验产物。"""
        download_base = (
            f"https://github.com/{self.repo}/releases/download/{quote(tag, safe='._-')}"
        )
        asset_url = f"{download_base}/{_ASSET_NAME}"
        meta_url = f"{download_base}/coda-release.json"
        sha_url = f"{download_base}/{_ASSET_NAME}.sha256"
        meta_headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        response: httpx.Response | None = None
        try:
            response = await client.get(meta_url, headers=meta_headers)
        except httpx.HTTPError as exc:
            logger.debug("更新检测：源 %s 读取版本元数据失败，改用 HEAD 核验：%s", self.id, exc)
        if response is not None and response.status_code == 200:
            try:
                data = response.json()
            except ValueError:
                data = None
            if isinstance(data, dict):
                try:
                    parsed = parse_manifest(
                        data,
                        manifest_url=meta_url,
                        source_id=self.id,
                        pubkeys=(),
                    )
                except SelfUpdateError as exc:
                    logger.debug("更新检测：源 %s 的 coda-release.json 不合规：%s", self.id, exc)
                    parsed = None
                if parsed is not None and version_eq(parsed.version, version):
                    return replace(
                        parsed,
                        tag=tag,
                        source_id=self.id,
                        sha256_candidates=(
                            DownloadCandidate(sha_url, self.id),
                            *[
                                holder
                                for holder in parsed.sha256_candidates
                                if holder.url != sha_url
                            ],
                        ),
                    )

        # 兼容历史 Release：没有 coda-release.json 时用 HEAD 核验产物包是否存在
        try:
            head = await client.head(
                asset_url, headers={"User-Agent": USER_AGENT}, follow_redirects=True
            )
        except httpx.HTTPError as exc:
            logger.debug("更新检测：源 %s HEAD 产物失败：%s", self.id, exc)
            raise SelfUpdateError(NEUTRAL_UNAVAILABLE) from None
        if head.status_code == 404:
            raise self._missing_asset_error(tag)
        if head.status_code >= 400:
            logger.debug("更新检测：源 %s HEAD 产物状态 %s", self.id, head.status_code)
            raise SelfUpdateError(NEUTRAL_UNAVAILABLE)
        content_length = head.headers.get("content-length", "")
        size = int(content_length) if content_length.isdigit() else 0
        return Release(
            tag=tag,
            version=version,
            title=tag,
            notes="",
            published_at="",
            asset_url=asset_url,
            asset_size=size,
            sha256=None,
            source_id=self.id,
            candidates=(
                DownloadCandidate(asset_url, self.id, size if size > 0 else None),
            ),
            sha256_candidates=(DownloadCandidate(sha_url, self.id),),
        )

    async def _fetch_web(self, client: httpx.AsyncClient) -> Release | None:
        """Web Redirect 免 API 探测：默认主通道，0 次 api.github.com 请求。"""
        web_url = f"https://github.com/{self.repo}/releases/latest"
        headers = {"Accept": "text/html,application/json", "User-Agent": USER_AGENT}
        try:
            response = await client.get(web_url, headers=headers, follow_redirects=False)
        except httpx.HTTPError as exc:
            logger.debug("更新检测：源 %s 访问发布页失败，降级 REST API：%s", self.id, exc)
            raise _WebFallback() from None
        if response.status_code == 404:
            raise SelfUpdateError("发布仓库还没有任何 Release（先去 GitHub 上发一个版本）")
        if response.status_code in (301, 302, 307, 308):
            location = response.headers.get("location") or ""
            match = re.search(r"/releases/tag/([^/?#]+)", location)
            if not match:
                raise SelfUpdateError("发布仓库还没有任何 Release（先去 GitHub 上发一个版本）")
            tag = unquote(match.group(1))
            version = _normalize_version(tag)
            if version is None:
                return None
            return await self._release_from_tag(tag, version, client)
        if response.status_code == 200:
            try:
                data = response.json()
            except ValueError:
                raise _WebFallback() from None
            if isinstance(data, dict) and "tag_name" in data:
                release = parse_release(data)
                if release is None:
                    tag = _fetch_dict(data, "tag_name")
                    if _normalize_version(tag):
                        raise self._missing_asset_error(tag)
                    return None
                return self._decorate(release)
            raise _WebFallback()
        raise _WebFallback()

    async def _fetch_api(self, client: httpx.AsyncClient) -> Release | None:
        """REST API 防线：ETag / If-None-Match 缓存；Token 只发往本 API 主机。"""
        url = f"{self.api_base.rstrip('/')}/repos/{self.repo}/releases/latest"
        headers = _api_headers(self.token)
        cache_key = (url, _token_fingerprint(self.token))
        cached = _etag_cache.get(cache_key)
        if cached is not None:
            headers["If-None-Match"] = cached[0]
        try:
            response = await client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            logger.debug("更新检测：源 %s API 请求失败：%s", self.id, exc)
            raise SelfUpdateError(NEUTRAL_UNAVAILABLE) from None
        data: Any = None
        if response.status_code == 304 and cached is not None:
            data = cached[1]
        elif response.status_code == 404:
            raise SelfUpdateError("发布仓库还没有任何 Release（先去 GitHub 上发一个版本）")
        elif response.status_code in (403, 429):
            raise GitHubRateLimitError(
                "GitHub API 请求被限流（403），请稍后重试或配置备用更新源"
            )
        elif response.status_code >= 400:
            logger.debug("更新检测：源 %s API 状态 %s", self.id, response.status_code)
            raise SelfUpdateError(NEUTRAL_UNAVAILABLE)
        else:
            try:
                data = response.json()
            except ValueError as exc:
                logger.debug("更新检测：源 %s API 返回无法解析：%s", self.id, exc)
                raise SelfUpdateError("更新源返回了意外的数据结构") from None
            if not isinstance(data, dict):
                raise SelfUpdateError("更新源返回了意外的数据结构")
            etag = response.headers.get("etag")
            if etag:
                _etag_cache[cache_key] = (etag, data)
        if not isinstance(data, dict):
            raise SelfUpdateError("更新源返回了意外的数据结构")
        release = parse_release(data)
        if release is None:
            tag = _fetch_dict(data, "tag_name")
            if _normalize_version(tag):
                raise self._missing_asset_error(tag)
            return None
        return self._decorate(release)

    async def fetch_latest(
        self,
        *,
        client: httpx.AsyncClient,
        timeout_override: float | None = None,
    ) -> Release | None:
        del timeout_override  # 超时预算由 SourceManager 的 wait_for 统一控制
        default_api = self.api_base.rstrip("/") == DEFAULT_API_BASE
        if default_api and not self.token:
            try:
                return await self._fetch_web(client)
            except _WebFallback:
                return await self._fetch_api(client)
        try:
            return await self._fetch_api(client)
        except GitHubRateLimitError:
            if default_api:
                logger.debug("更新检测：源 %s API 限流，降级 Web Redirect 通道", self.id)
                try:
                    return await self._fetch_web(client)
                except _WebFallback:
                    pass
            raise

    async def resolve_sha256(
        self, release: Release, *, client: httpx.AsyncClient
    ) -> str | None:
        """优先 release.sha256 → sha256 候选文件 → 正文 → asset_url.sha256；不再打 tags API。"""
        if release.sha256:
            return release.sha256
        for candidate in release.sha256_candidates:
            try:
                response = await client.get(
                    candidate.url, headers=_candidate_headers(candidate)
                )
            except httpx.HTTPError as exc:
                logger.debug("更新检测：源 %s 下载校验文件失败：%s", self.id, exc)
                continue
            if response.status_code != 200:
                continue
            match = re.search(r"[0-9a-fA-F]{64}", response.text)
            if match:
                return match.group(0).lower()
        note_sha = _extract_sha256_from_notes(release.notes)
        if note_sha:
            return note_sha
        if release.asset_url:
            try:
                response = await client.get(
                    f"{release.asset_url}.sha256", headers={"User-Agent": USER_AGENT}
                )
            except httpx.HTTPError as exc:
                logger.debug("更新检测：源 %s 下载产物校验值失败：%s", self.id, exc)
                return None
            if response.status_code == 200:
                match = re.search(r"[0-9a-fA-F]{64}", response.text)
                if match:
                    return match.group(0).lower()
        return None
def parse_manifest(
    data: Any,
    *,
    manifest_url: str,
    source_id: str,
    pubkeys: Sequence[str] = (),
) -> Release:
    """解析静态清单（``latest.json`` / ``coda-release.json`` v1）。

    清单字段为扁平结构：``schema/version/tag/title/notes/published_at/asset_name/
    asset_size/sha256/asset_url/sha256_url``。若配置了验签公钥则强制验签；未配置时
    允许带正确 ``signature`` 的可选签名清单。
    """
    if not isinstance(data, dict):
        raise SelfUpdateError("更新源返回了意外的数据结构")
    signature = data.get("signature")
    has_signature = isinstance(signature, str) and bool(signature.strip())
    if pubkeys:
        if not has_signature:
            raise SelfUpdateError("更新清单缺少签名")
        if not update_manifest.verify_document(data, pubkeys):
            raise SelfUpdateError("更新清单签名校验失败")
    # 未配置验签公钥时忽略可选 signature 字段：便于未来给清单加签名而不锁死旧客户端。

    if data.get("schema") != 1:
        raise SelfUpdateError("更新清单格式不受支持")
    version_raw = data.get("version")
    tag_raw = data.get("tag")
    if not isinstance(version_raw, str) or not isinstance(tag_raw, str):
        raise SelfUpdateError("更新清单缺少版本号")
    version = _normalize_version(version_raw)
    tag_version = _normalize_version(tag_raw)
    if version is None or tag_version is None:
        raise SelfUpdateError("更新清单的版本号无效")
    if version != tag_version:
        raise SelfUpdateError("更新清单的版本号与 tag 不一致")

    sha256 = data.get("sha256")
    if not isinstance(sha256, str) or not _SHA256_RE.match(sha256):
        raise SelfUpdateError("更新清单缺少有效的 sha256 校验值")
    size = data.get("asset_size")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise SelfUpdateError("更新清单缺少有效的产物大小")
    if size > MAX_ARCHIVE_BYTES:
        raise SelfUpdateError("更新清单的产物大小异常，已拒绝")
    asset_url = data.get("asset_url")
    if not isinstance(asset_url, str) or not asset_url.strip():
        raise SelfUpdateError("更新清单缺少产物地址")
    resolved_asset = urljoin(manifest_url, asset_url.strip())
    parsed_asset = urlparse(resolved_asset)
    if parsed_asset.scheme not in ("http", "https") or not parsed_asset.netloc:
        raise SelfUpdateError("更新清单的产物地址无效")

    sha_url = data.get("sha256_url")
    sha_candidates: tuple[DownloadCandidate, ...] = ()
    if isinstance(sha_url, str) and sha_url.strip():
        resolved_sha = urljoin(manifest_url, sha_url.strip())
        parsed_sha = urlparse(resolved_sha)
        if parsed_sha.scheme in ("http", "https") and parsed_sha.netloc:
            sha_candidates = (DownloadCandidate(resolved_sha, source_id),)

    title = data.get("title")
    notes = data.get("notes")
    published_at = data.get("published_at")
    return Release(
        tag=tag_raw,
        version=version,
        title=title if isinstance(title, str) and title else version,
        notes=notes if isinstance(notes, str) else "",
        published_at=published_at if isinstance(published_at, str) else "",
        asset_url=resolved_asset,
        asset_size=size,
        sha256=sha256.lower(),
        source_id=source_id,
        candidates=(
            DownloadCandidate(resolved_asset, source_id, expected_size=size),
        ),
        sha256_candidates=sha_candidates,
    )


@dataclass(frozen=True)
class ManifestSource:
    """签名 / 静态清单源（Cloudflare R2 及任意 S3 / OSS / CDN）。"""

    id: str = "r2"
    kind: str = "manifest"
    priority: int = 20
    base_url: str = ""
    pubkeys: tuple[str, ...] = ()
    timeout: float = MANIFEST_TIMEOUT

    def manifest_url(self) -> str:
        base = self.base_url.strip().rstrip("/")
        if base.lower().endswith(".json"):
            return base
        return f"{base}/latest.json"

    async def fetch_latest(
        self,
        *,
        client: httpx.AsyncClient,
        timeout_override: float | None = None,
    ) -> Release | None:
        del timeout_override
        url = self.manifest_url()
        headers = {
            "Accept": "application/json",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "User-Agent": USER_AGENT,
        }
        try:
            response = await client.get(url, headers=headers)
            if response.status_code == 404:
                raise SelfUpdateError("备用更新源还没有任何版本发布")
            if response.status_code in (403, 429):
                raise SelfUpdateError("备用更新源暂时不可用，请稍后重试")
            if response.status_code >= 400:
                logger.debug("更新检测：源 %s 状态 %s", self.id, response.status_code)
                raise SelfUpdateError("备用更新源暂时不可用，请稍后重试")
            data = response.json()
        except SelfUpdateError:
            raise
        except httpx.HTTPError as exc:
            logger.debug("更新检测：源 %s 请求失败：%s", self.id, exc)
            raise SelfUpdateError("备用更新源暂时不可用，请稍后重试") from None
        except ValueError as exc:
            logger.debug("更新检测：源 %s 返回无法解析：%s", self.id, exc)
            raise SelfUpdateError("更新源返回了意外的数据结构") from None
        return parse_manifest(data, manifest_url=url, source_id=self.id, pubkeys=self.pubkeys)

    async def resolve_sha256(
        self, release: Release, *, client: httpx.AsyncClient
    ) -> str | None:
        return release.sha256


def _positive_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _priority(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number


def _build_github_source(spec: dict[str, Any], cfg: update_config.UpdateConfig) -> GitHubSource:
    sid = spec.get("id") if isinstance(spec.get("id"), str) and spec.get("id").strip() else "github"
    repo = spec.get("repo") if isinstance(spec.get("repo"), str) and spec.get("repo").strip() else cfg.repo
    api_base = (
        spec.get("api_base")
        if isinstance(spec.get("api_base"), str) and spec.get("api_base").strip()
        else cfg.github_api
    )
    spec_token = spec.get("token")
    token = (
        spec_token
        if isinstance(spec_token, str) and spec_token.strip()
        else cfg.github_token
    )
    return GitHubSource(
        id=str(sid),
        repo=str(repo),
        api_base=str(api_base).rstrip("/"),
        token=token or None,
        priority=_priority(spec.get("priority"), 10),
        timeout=_positive_float(spec.get("timeout"), 20.0),
    )


def _build_manifest_source(
    spec: dict[str, Any], cfg: update_config.UpdateConfig
) -> ManifestSource | None:
    sid = spec.get("id") if isinstance(spec.get("id"), str) and spec.get("id").strip() else "manifest"
    base_url = spec.get("base_url")
    if not isinstance(base_url, str) or not base_url.strip():
        logger.debug("更新源 %s 未启用（缺少 base_url）", sid)
        return None
    base_url = base_url.strip()
    if "<" in base_url or ">" in base_url:
        logger.debug("更新源 %s 未启用（base_url 仍是占位符）", sid)
        return None
    return ManifestSource(
        id=str(sid),
        base_url=base_url.rstrip("/"),
        pubkeys=cfg.update_pubkeys,
        priority=_priority(spec.get("priority"), 20),
        timeout=_positive_float(spec.get("timeout"), MANIFEST_TIMEOUT),
    )


SOURCE_REGISTRY: dict[
    str, Callable[[dict[str, Any], update_config.UpdateConfig], Any]
] = {
    "github": _build_github_source,
    "manifest": _build_manifest_source,
}


def register_source(
    kind: str, builder: Callable[[dict[str, Any], update_config.UpdateConfig], Any]
) -> None:
    """注册新的源类型工厂（未来扩展 OSS / COS / 自建静态站零改主干）。"""
    SOURCE_REGISTRY[kind] = builder


def _parse_source_specs(raw: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw)
    except ValueError:
        logger.warning("更新源配置无效：源表不是有效的 JSON")
        raise SelfUpdateError("更新源配置无效，请联系维护者") from None
    if not isinstance(data, list) or not data:
        logger.warning("更新源配置无效：源表必须是非空数组")
        raise SelfUpdateError("更新源配置无效，请联系维护者") from None
    specs: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            logger.warning("更新源配置无效：源表每一项必须是对象")
            raise SelfUpdateError("更新源配置无效，请联系维护者") from None
        specs.append(item)
    return specs


def build_sources(cfg: update_config.UpdateConfig) -> list[UpdateSource]:
    """按配置构造源列表：默认 GitHub +（配置了则追加）R2；可用源表覆盖。"""
    specs: list[dict[str, Any]]
    if cfg.has_custom_sources:
        specs = _parse_source_specs(cfg.update_sources_raw or "")
    else:
        specs = [{"id": "github", "kind": "github"}]
        if cfg.r2_base_url:
            specs.append({"id": "r2", "kind": "manifest", "base_url": cfg.r2_base_url})

    sources: list[UpdateSource] = []
    for spec in specs:
        kind = str(spec.get("kind") or "").strip()
        builder = SOURCE_REGISTRY.get(kind)
        if builder is None:
            logger.warning("更新源配置无效：未知的源类型 %s", kind)
            raise SelfUpdateError("更新源配置无效，请联系维护者")
        source = builder(spec, cfg)
        if source is not None:
            sources.append(source)
    if not sources:
        raise SelfUpdateError(NEUTRAL_UNAVAILABLE)
    return sources


async def probe_source(
    source: UpdateSource,
    *,
    client: httpx.AsyncClient,
    timeout_override: float | None = None,
) -> SourceProbeResult:
    """探测单个源：捕获普通异常转为失败结果，取消信号照常向上传播。"""
    started = time.perf_counter()
    budget = timeout_override if timeout_override is not None else source.timeout
    try:
        release = await asyncio.wait_for(
            source.fetch_latest(client=client, timeout_override=timeout_override),
            timeout=budget,
        )
        latency = (time.perf_counter() - started) * 1000.0
        logger.info(
            "更新检测：源 %s 返回 %s",
            source.id,
            release.version if release is not None else "无版本",
        )
        return SourceProbeResult(
            source.id, source.kind, release, latency, None, False
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 单源失败不能拖垮整体
        logger.debug("更新检测：源 %s 失败：%s", source.id, exc)
        return SourceProbeResult(
            source.id,
            source.kind,
            None,
            None,
            str(exc) or "更新源探测失败",
            isinstance(exc, GitHubRateLimitError),
        )


def _pick_best_probe(probes: Sequence[SourceProbeResult]) -> SourceProbeResult | None:
    """选源：版本最新优先，同版本延迟最低优先；同版本 sha256 冲突则停止。"""
    ok = [item for item in probes if item.release is not None]
    if not ok:
        return None
    newest = max(
        (item.release.version for item in ok if item.release is not None),
        key=_version_sort_key,
    )
    same = [
        item
        for item in ok
        if item.release is not None and version_eq(item.release.version, newest)
    ]
    shas = {
        item.release.sha256
        for item in same
        if item.release is not None and item.release.sha256
    }
    if len(shas) > 1:
        raise SelfUpdateError(
            "多个更新源返回的校验值不一致，已停止自动更新，请检查发布流水线"
        )
    return min(
        same,
        key=lambda item: (
            item.latency_ms if item.latency_ms is not None else float("inf")
        ),
    )


def _combined_error(
    primary: SourceProbeResult | None,
    fallbacks: Sequence[SourceProbeResult],
) -> str:
    all_probes = ([primary] if primary is not None else []) + list(fallbacks)
    if any(item.rate_limited for item in all_probes):
        return "GitHub API 请求被限流（403），请稍后重试或配置备用更新源"
    if primary is not None and not fallbacks and primary.error:
        return primary.error
    if primary is None and len(fallbacks) == 1 and fallbacks[0].error:
        return fallbacks[0].error
    return NEUTRAL_UNAVAILABLE


class SourceManager:
    """多源编排器：自适应检测 + 流式下载守卫 + 延迟备用源回退。"""

    def __init__(
        self,
        config: update_config.UpdateConfig,
        *,
        health: SourceHealthTracker | None = None,
        sources: Sequence[UpdateSource] | None = None,
    ) -> None:
        self.config = config
        self.health = health or DEFAULT_HEALTH
        self.sources = list(sources) if sources is not None else build_sources(config)
        self._by_id = {source.id: source for source in self.sources}

    def _github_source(self) -> UpdateSource | None:
        for source in self.sources:
            if source.kind == "github":
                return source
        return None

    def _fallback_sources(self) -> list[UpdateSource]:
        return sorted(
            (source for source in self.sources if source.kind != "github"),
            key=lambda source: source.priority,
        )

    def _cooldown(self) -> float:
        return self.config.github_cooldown_seconds

    def _mark_unhealthy_if_github(self, source_id: str) -> None:
        source = self._by_id.get(source_id)
        if (source is not None and source.kind == "github") or source_id == "github":
            self.health.mark_unhealthy(source_id, self._cooldown())

    async def _probe_many(
        self, sources: Sequence[UpdateSource], client: httpx.AsyncClient
    ) -> list[SourceProbeResult]:
        return list(
            await asyncio.gather(
                *(
                    probe_source(source, client=client, timeout_override=source.timeout)
                    for source in sources
                )
            )
        )

    async def _select_fallback(
        self, fallbacks: Sequence[UpdateSource], client: httpx.AsyncClient
    ) -> tuple[SourceProbeResult | None, list[SourceProbeResult]]:
        results = await self._probe_many(fallbacks, client)
        return _pick_best_probe(results), results

    def _fallback_ids_except(
        self, fallbacks: Sequence[UpdateSource], best: SourceProbeResult | None
    ) -> tuple[str, ...]:
        if best is None:
            return tuple(source.id for source in fallbacks)
        return tuple(source.id for source in fallbacks if source.id != best.source_id)

    async def check_latest(
        self, *, client: httpx.AsyncClient | None = None
    ) -> Release | None:
        if client is not None:
            return await self._check_latest(client)
        async with await _make_client() as http:
            return await self._check_latest(http)

    async def _check_latest(self, client: httpx.AsyncClient) -> Release | None:
        strategy = self.config.strategy
        if strategy == "race":
            return await self._check_race(client)
        if strategy == "r2_first":
            return await self._check_r2_first(client)
        return await self._check_github_first(client)

    async def _check_single_github(
        self, github: UpdateSource, client: httpx.AsyncClient
    ) -> Release | None:
        """未配置备用源：不启用 3 秒短超时，走完整预算探测 GitHub。"""
        probe = await probe_source(
            github, client=client, timeout_override=github.timeout
        )
        if probe.release is not None:
            return replace(probe.release, fallback_source_ids=())
        if probe.error is None:
            return None
        raise SelfUpdateError(probe.error or NEUTRAL_UNAVAILABLE)

    async def _check_github_first(self, client: httpx.AsyncClient) -> Release | None:
        github = self._github_source()
        fallbacks = self._fallback_sources()
        if github is None:
            return await self._check_fallbacks_only(fallbacks, client, ())
        if not fallbacks:
            return await self._check_single_github(github, client)
        fallback_ids = tuple(source.id for source in fallbacks)

        if self.health.is_unhealthy(github.id):
            best, results = await self._select_fallback(fallbacks, client)
            if best is not None and best.release is not None:
                return replace(
                    best.release,
                    fallback_source_ids=(
                        github.id,
                        *self._fallback_ids_except(fallbacks, best),
                    ),
                )
            # R2 也挂：忽略冷却，放宽超时回退探测 GitHub（兜底保可用）
            probe = await probe_source(
                github, client=client, timeout_override=github.timeout
            )
            if probe.release is not None:
                return replace(probe.release, fallback_source_ids=fallback_ids)
            raise SelfUpdateError(_combined_error(probe, results))

        fast = await probe_source(
            github,
            client=client,
            timeout_override=self.config.github_fast_timeout,
        )
        if (
            fast.release is not None
            and fast.latency_ms is not None
            and fast.latency_ms <= self.config.github_latency_ms
        ):
            # GitHub 快速且稳定：直接走 GitHub，全程 0 次请求 R2
            return replace(fast.release, fallback_source_ids=fallback_ids)

        self.health.mark_unhealthy(github.id, self._cooldown())
        best, results = await self._select_fallback(fallbacks, client)
        if fast.release is not None:
            # 偏慢但拿到了有效结果：R2 成功且版本不落后才切 R2，否则兜底慢 GitHub
            if (
                best is not None
                and best.release is not None
                and (
                    version_gt(best.release.version, fast.release.version)
                    or version_eq(best.release.version, fast.release.version)
                )
            ):
                if (
                    version_eq(best.release.version, fast.release.version)
                    and fast.release.sha256
                    and best.release.sha256
                    and fast.release.sha256.lower() != best.release.sha256.lower()
                ):
                    raise SelfUpdateError(
                        "多个更新源返回的校验值不一致，已停止自动更新，请检查发布流水线"
                    )
                return replace(
                    best.release,
                    fallback_source_ids=(
                        github.id,
                        *self._fallback_ids_except(fallbacks, best),
                    ),
                )
            return replace(fast.release, fallback_source_ids=fallback_ids)

        # GitHub 失败 / 超时 / 403：切备用源
        if best is not None and best.release is not None:
            return replace(
                best.release,
                fallback_source_ids=(
                    github.id,
                    *self._fallback_ids_except(fallbacks, best),
                ),
            )
        raise SelfUpdateError(_combined_error(fast, results))

    async def _check_fallbacks_only(
        self,
        fallbacks: Sequence[UpdateSource],
        client: httpx.AsyncClient,
        extra_fallback_ids: tuple[str, ...],
    ) -> Release | None:
        if not fallbacks:
            raise SelfUpdateError(NEUTRAL_UNAVAILABLE)
        best, results = await self._select_fallback(fallbacks, client)
        if best is not None and best.release is not None:
            return replace(
                best.release,
                fallback_source_ids=(
                    *extra_fallback_ids,
                    *self._fallback_ids_except(fallbacks, best),
                ),
            )
        if all(item.error is None for item in results):
            return None
        raise SelfUpdateError(_combined_error(None, results))

    async def _check_r2_first(self, client: httpx.AsyncClient) -> Release | None:
        github = self._github_source()
        fallbacks = self._fallback_sources()
        if not fallbacks:
            if github is None:
                raise SelfUpdateError(NEUTRAL_UNAVAILABLE)
            return await self._check_single_github(github, client)
        best, results = await self._select_fallback(fallbacks, client)
        if best is not None and best.release is not None:
            ids: tuple[str, ...] = self._fallback_ids_except(fallbacks, best)
            if github is not None:
                ids = (github.id, *ids)
            return replace(best.release, fallback_source_ids=ids)
        if github is None:
            raise SelfUpdateError(_combined_error(None, results))
        probe = await probe_source(
            github, client=client, timeout_override=github.timeout
        )
        if probe.release is not None:
            return replace(
                probe.release,
                fallback_source_ids=tuple(source.id for source in fallbacks),
            )
        raise SelfUpdateError(_combined_error(probe, results))

    async def _check_race(self, client: httpx.AsyncClient) -> Release | None:
        results = await self._probe_many(self.sources, client)
        if not any(item.release is not None for item in results):
            if any(item.error is None for item in results):
                return None
            if len(self.sources) == 1:
                raise SelfUpdateError(results[0].error or NEUTRAL_UNAVAILABLE)
            raise SelfUpdateError(_combined_error(results[0], results[1:]))
        best = _pick_best_probe(results)
        if best is None or best.release is None:
            return None
        candidates = list(best.release.candidates)
        if not candidates and best.release.asset_url:
            candidates.append(
                DownloadCandidate(
                    best.release.asset_url,
                    best.release.source_id,
                    best.release.asset_size if best.release.asset_size > 0 else None,
                )
            )
        seen_urls = {candidate.url for candidate in candidates}
        for item in results:
            if item is best or item.release is None:
                continue
            if not version_eq(item.release.version, best.release.version):
                continue
            other_candidates = list(item.release.candidates)
            if not other_candidates and item.release.asset_url:
                other_candidates = [
                    DownloadCandidate(
                        item.release.asset_url,
                        item.release.source_id,
                        item.release.asset_size
                        if item.release.asset_size > 0
                        else None,
                    )
                ]
            for candidate in other_candidates:
                if candidate.url not in seen_urls:
                    seen_urls.add(candidate.url)
                    candidates.append(candidate)
        return replace(
            best.release,
            candidates=tuple(candidates),
            fallback_source_ids=(),
        )

    async def resolve_sha256(
        self, release: Release, *, client: httpx.AsyncClient | None = None
    ) -> str | None:
        if release.sha256:
            return release.sha256
        if client is not None:
            return await self._resolve_sha256(release, client)
        async with await _make_client() as http:
            return await self._resolve_sha256(release, http)

    async def _resolve_sha256(
        self, release: Release, client: httpx.AsyncClient
    ) -> str | None:
        if release.sha256:
            return release.sha256
        source = self._by_id.get(release.source_id)
        if source is not None:
            try:
                resolved = await source.resolve_sha256(release, client=client)
            except SelfUpdateError as exc:
                logger.debug("自更新：源补齐校验值失败：%s", exc)
                resolved = None
            if resolved:
                return resolved
        note_sha = _extract_sha256_from_notes(release.notes)
        if note_sha:
            return note_sha
        if release.asset_url:
            try:
                response = await client.get(
                    f"{release.asset_url}.sha256",
                    headers={"User-Agent": USER_AGENT},
                )
            except httpx.HTTPError as exc:
                logger.debug("自更新：下载产物校验值失败：%s", exc)
                return None
            if response.status_code == 200:
                match = re.search(r"[0-9a-fA-F]{64}", response.text)
                if match:
                    return match.group(0).lower()
        return None

    async def download_release(
        self, release: Release, *, client: httpx.AsyncClient | None = None
    ) -> bytes:
        if client is not None:
            return await self._download_release(release, client)
        async with await _make_client(DOWNLOAD_TIMEOUT) as http:
            return await self._download_release(release, http)

    async def _resolve_fallback_release(
        self,
        source: UpdateSource,
        target: Release,
        client: httpx.AsyncClient,
    ) -> Release | None:
        probe = await probe_source(
            source, client=client, timeout_override=source.timeout
        )
        if probe.release is None:
            logger.debug("自更新：备用源 %s 拉取失败：%s", source.id, probe.error)
            return None
        if not version_eq(probe.release.version, target.version):
            logger.debug(
                "自更新：备用源 %s 版本 %s 与目标 %s 不一致，跳过",
                source.id,
                probe.release.version,
                target.version,
            )
            return None
        if (
            target.sha256
            and probe.release.sha256
            and target.sha256.lower() != probe.release.sha256.lower()
        ):
            raise SelfUpdateError("备用更新源同版本的校验值不一致，已拒绝安装")
        return probe.release

    async def _download_release(
        self, release: Release, client: httpx.AsyncClient
    ) -> bytes:
        expected = release.sha256
        if expected is None:
            expected = await self._resolve_sha256(release, client)
        initial = list(release.candidates)
        if not initial and release.asset_url:
            initial.append(
                DownloadCandidate(
                    release.asset_url,
                    release.source_id,
                    release.asset_size if release.asset_size > 0 else None,
                )
            )
        queue: list[tuple[DownloadCandidate, str | None]] = [
            (candidate, expected) for candidate in initial
        ]
        initial_count = len(queue)
        fallback_ids = tuple(release.fallback_source_ids)
        fallback_attempted: set[str] = set()
        errors: list[str] = []
        last_error: SelfUpdateError | None = None

        while queue:
            candidate, verify_sha = queue.pop(0)
            has_backup = bool(fallback_ids) or bool(queue)
            try:
                if (
                    candidate.expected_size is not None
                    and candidate.expected_size > MAX_ARCHIVE_BYTES
                ):
                    raise SelfUpdateError("更新包体积异常，已拒绝安装")
                return await self._stream_download(
                    candidate,
                    expected_sha=verify_sha,
                    client=client,
                    allow_speed_guard=has_backup,
                )
            except SelfUpdateError as exc:
                errors.append(str(exc))
                last_error = exc
                logger.debug(
                    "自更新：下载候选失败（%s）：%s", candidate.source_id, exc
                )
                self._mark_unhealthy_if_github(candidate.source_id)
                if candidate.source_id == release.source_id and fallback_ids:
                    for fid in fallback_ids:
                        if fid in fallback_attempted:
                            continue
                        fallback_attempted.add(fid)
                        source = self._by_id.get(fid)
                        if source is None:
                            continue
                        fallback_release = await self._resolve_fallback_release(
                            source, release, client
                        )
                        if fallback_release is None:
                            continue
                        if expected is None and fallback_release.sha256:
                            expected = fallback_release.sha256
                        fallback_sha = fallback_release.sha256 or expected
                        fallback_candidates = list(fallback_release.candidates)
                        if not fallback_candidates and fallback_release.asset_url:
                            fallback_candidates = [
                                DownloadCandidate(
                                    fallback_release.asset_url,
                                    fallback_release.source_id,
                                    fallback_release.asset_size
                                    if fallback_release.asset_size > 0
                                    else None,
                                )
                            ]
                        for fc in fallback_candidates:
                            queue.append((fc, fallback_sha))
                        break
                    else:
                        continue
                    continue

        if initial_count == 1 and not fallback_ids and last_error is not None:
            raise last_error
        if errors:
            logger.debug("自更新：全部下载候选均失败：%s", "；".join(errors))
        raise SelfUpdateError("更新包下载失败，请稍后重试")

    async def _stream_download(
        self,
        candidate: DownloadCandidate,
        *,
        expected_sha: str | None,
        client: httpx.AsyncClient,
        allow_speed_guard: bool,
    ) -> bytes:
        headers = _candidate_headers(candidate)
        expected_size = candidate.expected_size
        if expected_size is not None and expected_size > MAX_ARCHIVE_BYTES:
            raise SelfUpdateError("更新包体积异常，已拒绝安装")
        started = time.monotonic()
        total = 0
        digest = hashlib.sha256()
        chunks: list[bytes] = []
        try:
            async with client.stream(
                "GET",
                candidate.url,
                headers=headers,
                follow_redirects=True,
                timeout=DOWNLOAD_TIMEOUT,
            ) as response:
                if response.status_code >= 400:
                    logger.debug(
                        "自更新：下载 %s 返回状态 %s",
                        candidate.source_id,
                        response.status_code,
                    )
                    raise SelfUpdateError("更新包下载失败，请稍后重试")
                content_length = response.headers.get("content-length", "")
                if content_length.isdigit() and int(content_length) > MAX_ARCHIVE_BYTES:
                    raise SelfUpdateError("更新包体积异常，已拒绝安装")
                iterator = response.aiter_bytes(DOWNLOAD_CHUNK_BYTES).__aiter__()
                while True:
                    try:
                        if allow_speed_guard:
                            chunk = await asyncio.wait_for(
                                iterator.__anext__(),
                                timeout=DOWNLOAD_GUARD_SECONDS,
                            )
                        else:
                            chunk = await iterator.__anext__()
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError:
                        raise SelfUpdateError(
                            "更新包下载长时间无数据，已中止并尝试备用源"
                        ) from None
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_ARCHIVE_BYTES:
                        raise SelfUpdateError("更新包体积异常，已拒绝安装")
                    digest.update(chunk)
                    chunks.append(chunk)
                    if allow_speed_guard:
                        elapsed = time.monotonic() - started
                        if elapsed >= DOWNLOAD_GUARD_SECONDS:
                            bps = total / max(elapsed, 0.001)
                            if bps < self.config.min_download_bps:
                                raise SelfUpdateError(
                                    "更新包下载速度过慢，已中止并尝试备用源"
                                )
        except SelfUpdateError:
            raise
        except httpx.HTTPError as exc:
            logger.debug("自更新：下载异常（%s）：%s", candidate.source_id, exc)
            raise SelfUpdateError("更新包下载失败，请稍后重试") from None
        data = b"".join(chunks)
        if not data:
            raise SelfUpdateError("下载到的更新包是空的")
        if expected_size and expected_size > 0 and len(data) != expected_size:
            raise SelfUpdateError("更新包大小与清单不一致，已拒绝安装")
        if expected_sha:
            actual = digest.hexdigest()
            if actual != expected_sha.lower():
                raise SelfUpdateError(
                    f"更新包校验失败（sha256 不匹配：期望 {expected_sha[:12]}…，实际 {actual[:12]}…）"
                )
        return data
