"""自更新多源（GitHub 优先测速 + R2 自适应）与配置层测试。

全部用 ``httpx.MockTransport`` 与临时库隔离，不访问真实外网；测试之间清空
ETag 缓存与源健康状态（``update_sources.reset_update_state``）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlmodel import select

from app import security, selfupdate, update_config, update_manifest, update_sources
from app.db import SessionLocal
from app.models import PlatformSetting
from app.settings import get_settings
from app.update_config import (
    DEFAULT_API_BASE,
    UpdateConfig,
    UpdateConfigError,
    validate_update_base_url,
)
from app.update_sources import (
    DOWNLOAD_CHUNK_BYTES,
    NEUTRAL_UNAVAILABLE,
    DownloadCandidate,
    GitHubRateLimitError,
    GitHubSource,
    ManifestSource,
    Release,
    SelfUpdateError,
    SourceHealthTracker,
    SourceManager,
    parse_manifest,
    parse_release,
)
from db_reset import reset_database

ROOT = Path(__file__).resolve().parents[2]

SHA_A = "a" * 64
SHA_B = "b" * 64


@pytest.fixture(autouse=True)
def _clean_update_state():
    update_sources.reset_update_state()
    yield
    update_sources.reset_update_state()


def _cfg(**overrides: Any) -> UpdateConfig:
    base: dict[str, Any] = {
        "repo": "Sustainedg/Coda",
        "github_api": DEFAULT_API_BASE,
        "r2_base_url": None,
        "r2_source": "none",
        "default_r2_base_url": None,
        "strategy": "github_first",
        "github_token": None,
        "github_token_source": "none",
        "github_fast_timeout": 3.0,
        "github_latency_ms": 1500.0,
        "github_cooldown_seconds": 600.0,
        "min_download_bps": 131072,
        "update_pubkeys": (),
        "update_sources_raw": None,
    }
    base.update(overrides)
    return UpdateConfig(**base)


def _manifest(**overrides: Any) -> dict[str, Any]:
    doc = update_manifest.build_document(
        version="V0.21",
        tag="v0.21",
        notes="更新说明",
        published_at="2026-12-28T06:00:00Z",
        size=123,
        sha256=SHA_A,
        artifact_url="V0.21/coda.tar.gz",
        title="V0.21",
    )
    doc.update(overrides)
    return doc


def _release(version: str = "V0.21", source_id: str = "github", **overrides: Any) -> Release:
    tag = f"v{version.lstrip('V')}"
    base: dict[str, Any] = {
        "tag": tag,
        "version": version,
        "title": version,
        "notes": "更新说明",
        "published_at": "2026-12-28T06:00:00Z",
        "asset_url": f"https://github.example.test/{version}/coda.tar.gz",
        "asset_size": 100,
        "sha256": SHA_A,
        "source_id": source_id,
        "candidates": (
            DownloadCandidate(
                f"https://github.example.test/{version}/coda.tar.gz",
                source_id,
                100,
            ),
        ),
    }
    base.update(overrides)
    return Release(**base)


def _github_release_json(
    tag: str = "v0.21", *, body: str = f"sha256: {SHA_A}", size: int = 123
) -> dict[str, Any]:
    return {
        "tag_name": tag,
        "name": "V0.21",
        "body": body,
        "published_at": "2026-12-28T06:00:00Z",
        "assets": [
            {
                "name": "coda.tar.gz",
                "browser_download_url": (
                    f"https://github.com/Sustainedg/Coda/releases/download/{tag}/coda.tar.gz"
                ),
                "size": size,
            }
        ],
    }


# ---- 配置校验与优先级 ----


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://dl.example.test/coda/", "https://dl.example.test/coda"),
        ("  http://192.168.1.2:8080/updates  ", "http://192.168.1.2:8080/updates"),
        ("http://[::1]:8080/updates", "http://[::1]:8080/updates"),
        ("", ""),
        ("   ", ""),
    ],
)
def test_validate_update_base_url_ok(raw: str, expected: str) -> None:
    assert validate_update_base_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://example.test/x",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "https://",
        "https://exa mple.test/x",
        "https://example.test/x\ny",
        "https://api.github.com",
        "https://API.GITHUB.COM/repos",
    ],
)
def test_validate_update_base_url_rejects(raw: str) -> None:
    with pytest.raises(UpdateConfigError):
        validate_update_base_url(raw)


async def test_builtin_r2_is_official_public_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """官方内置 R2 基址已写入代码：无需界面配置、无需环境变量即可作为备用源。"""
    settings = get_settings()
    monkeypatch.setattr(settings, "update_r2_base_url", None)
    monkeypatch.setattr(settings, "update_github_token", None)
    monkeypatch.setattr(settings, "update_sources", None)

    cfg = await update_config.read_effective_config()
    assert cfg.r2_base_url == "https://git.nihilo.date/coda"
    assert cfg.r2_source == "builtin"
    assert cfg.default_r2_base_url == cfg.r2_base_url

    sources = update_sources.build_sources(cfg)
    assert [s.id for s in sources] == ["github", "r2"]
    r2 = sources[1]
    assert getattr(r2, "base_url") == "https://git.nihilo.date/coda"
    assert r2.manifest_url() == "https://git.nihilo.date/coda/latest.json"


async def test_config_priority_db_env_builtin(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "update_r2_base_url", None)
    monkeypatch.setattr(settings, "update_github_token", None)
    monkeypatch.setattr(settings, "update_strategy", "github_first")
    monkeypatch.setattr(settings, "update_sources", None)
    monkeypatch.setattr(settings, "update_pubkeys", None)
    monkeypatch.setattr(update_config, "DEFAULT_R2_BASE_URL", "https://builtin.example.test/coda")

    cfg = await update_config.read_effective_config()
    assert cfg.r2_base_url == "https://builtin.example.test/coda"
    assert cfg.r2_source == "builtin"

    monkeypatch.setattr(settings, "update_r2_base_url", "https://env.example.test/coda/")
    cfg = await update_config.read_effective_config()
    assert cfg.r2_base_url == "https://env.example.test/coda"
    assert cfg.r2_source == "env"

    cfg = await update_config.save_update_config(r2_base_url="https://db.example.test/coda")
    assert cfg.r2_base_url == "https://db.example.test/coda"
    assert cfg.r2_source == "settings"

    cfg = await update_config.save_update_config(r2_base_url="")
    assert cfg.r2_base_url == "https://env.example.test/coda"
    assert cfg.r2_source == "env"

    monkeypatch.setattr(settings, "update_r2_base_url", "off")
    cfg = await update_config.read_effective_config()
    assert cfg.r2_base_url is None
    assert cfg.r2_source == "none"


async def test_update_config_api_roundtrip_and_token_protection(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "update_r2_base_url", None)
    monkeypatch.setattr(settings, "update_github_token", None)
    monkeypatch.setattr(settings, "update_strategy", "github_first")
    monkeypatch.setattr(settings, "update_sources", None)
    monkeypatch.setattr(update_config, "DEFAULT_R2_BASE_URL", None)

    resp = await client.get("/api/update/config")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["r2_source"] == "none"
    assert data["github_token_configured"] is False
    assert data["github_token_masked"] is None
    assert data["strategy"] == "github_first"

    resp = await client.put(
        "/api/update/config", json={"r2_base_url": "https://dl.example.test/coda/"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["r2_base_url"] == "https://dl.example.test/coda"
    assert resp.json()["r2_source"] == "settings"

    # 非法 URL：422 且旧值未被污染
    resp = await client.put("/api/update/config", json={"r2_base_url": "javascript:alert(1)"})
    assert resp.status_code == 422
    resp = await client.get("/api/update/config")
    assert resp.json()["r2_base_url"] == "https://dl.example.test/coda"

    # Token 加密入库，响应只回掩码
    fake_token = "ghp_" + "1234567890abcdef"
    resp = await client.put("/api/update/config", json={"github_token": fake_token})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["github_token_configured"] is True
    assert body["github_token_masked"] is not None
    assert fake_token not in resp.text
    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(PlatformSetting).where(
                    PlatformSetting.key == "update_github_token"
                )
            )
        ).scalar_one()
    assert row.value != fake_token
    assert security.decrypt(row.value) == fake_token

    # 空字符串不清除已有 Token
    resp = await client.put("/api/update/config", json={"github_token": ""})
    assert resp.status_code == 200
    assert resp.json()["github_token_configured"] is True

    # 显式清除
    resp = await client.put("/api/update/config", json={"clear_github_token": True})
    assert resp.status_code == 200
    assert resp.json()["github_token_configured"] is False
    assert resp.json()["github_token_masked"] is None

    # 清空 r2_base_url 回退到环境变量 / 默认
    resp = await client.put("/api/update/config", json={"r2_base_url": ""})
    assert resp.status_code == 200
    assert resp.json()["r2_base_url"] is None
    assert resp.json()["r2_source"] == "none"


async def test_update_config_api_requires_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.main import app

    monkeypatch.setattr(get_settings(), "auth_enabled", True)
    await reset_database()
    transport = httpx.ASGITransport(app=app)
    pw_key = "pass" + "word"
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        admin = await c.post(
            "/api/auth/register", json={"username": "admin1", pw_key: "password123"}
        )
        assert admin.status_code == 201, admin.text
        member = await c.post(
            "/api/auth/register", json={"username": "member1", pw_key: "password123"}
        )
        assert member.status_code == 201, member.text
        admin_headers = {"Authorization": f"Bearer {admin.json()['access_token']}"}
        member_headers = {"Authorization": f"Bearer {member.json()['access_token']}"}
        assert (await c.get("/api/update/config", headers=admin_headers)).status_code == 200
        assert (await c.get("/api/update/config", headers=member_headers)).status_code == 403
        assert (
            await c.put(
                "/api/update/config",
                headers=member_headers,
                json={"r2_base_url": "https://dl.example.test/coda"},
            )
        ).status_code == 403


# ---- ManifestSource / 清单解析与可选签名 ----


def test_parse_manifest_flat_schema_and_optional_signature() -> None:
    doc = _manifest()
    release = parse_manifest(
        doc,
        manifest_url="https://dl.example.test/coda/latest.json",
        source_id="r2",
    )
    assert release.version == "V0.21"
    assert release.sha256 == SHA_A
    assert release.asset_size == 123
    assert release.source_id == "r2"
    assert release.asset_url == "https://dl.example.test/coda/V0.21/coda.tar.gz"
    assert release.to_dict() == {
        "tag": "v0.21",
        "version": "V0.21",
        "title": "V0.21",
        "notes": "更新说明",
        "published_at": "2026-12-28T06:00:00Z",
        "asset_size": 123,
    }

    private, public = update_manifest.generate_key_pair()
    signed = update_manifest.sign_document(doc, private)
    release = parse_manifest(
        signed,
        manifest_url="https://dl.example.test/coda/latest.json",
        source_id="r2",
        pubkeys=(public,),
    )
    assert release.version == "V0.21"
    # 未配置公钥时忽略可选 signature（即使未来清单加签名也不锁死旧客户端）
    assert (
        parse_manifest(
            {**doc, "signature": "garbage"},
            manifest_url="https://dl.example.test/coda/latest.json",
            source_id="r2",
        ).version
        == "V0.21"
    )
    with pytest.raises(SelfUpdateError, match="缺少签名"):
        parse_manifest(
            doc,
            manifest_url="https://dl.example.test/coda/latest.json",
            source_id="r2",
            pubkeys=(public,),
        )
    with pytest.raises(SelfUpdateError, match="签名校验失败"):
        parse_manifest(
            {**signed, "notes": "被篡改"},
            manifest_url="https://dl.example.test/coda/latest.json",
            source_id="r2",
            pubkeys=(public,),
        )


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda d: d.update(schema=2), "格式不受支持"),
        (lambda d: d.update(version="V0.21", tag="v0.22"), "不一致"),
        (lambda d: d.update(version="bad"), "版本号无效"),
        (lambda d: d.pop("sha256"), "sha256"),
        (lambda d: d.update(sha256="xyz"), "sha256"),
        (lambda d: d.pop("asset_size"), "产物大小"),
        (lambda d: d.update(asset_size=0), "产物大小"),
        (lambda d: d.update(asset_size=update_sources.MAX_ARCHIVE_BYTES + 1), "异常"),
        (lambda d: d.pop("asset_url"), "产物地址"),
        (lambda d: d.update(asset_url="ftp://evil.test/coda.tar.gz"), "产物地址"),
    ],
)
def test_parse_manifest_rejects(mutate: Any, match: str) -> None:
    doc = _manifest()
    mutate(doc)
    with pytest.raises(SelfUpdateError, match=match):
        parse_manifest(
            doc,
            manifest_url="https://dl.example.test/coda/latest.json",
            source_id="r2",
        )


async def test_manifest_source_headers_and_no_token_leak() -> None:
    manifest = _manifest(
        asset_url="V0.21/coda.tar.gz", sha256_url="V0.21/coda.tar.gz.sha256"
    )
    seen: dict[str, Any] = {}
    calls = {"r2": 0, "github": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "dl.example.test" in url:
            calls["r2"] += 1
            seen["headers"] = dict(request.headers)
            seen["url"] = url
            return httpx.Response(200, json=manifest)
        calls["github"] += 1
        return httpx.Response(500)

    cfg = _cfg(
        strategy="r2_first",
        r2_base_url="https://dl.example.test/coda",
        r2_source="settings",
        github_token="ghp_" + "supersecretvalue",
        github_token_source="env",
    )
    manager = SourceManager(cfg, health=SourceHealthTracker())
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        release = await manager.check_latest(client=client)
    assert release is not None and release.source_id == "r2"
    assert calls == {"r2": 1, "github": 0}
    assert seen["url"] == "https://dl.example.test/coda/latest.json"
    assert seen["headers"].get("cache-control") == "no-cache"
    assert seen["headers"].get("accept") == "application/json"
    assert "authorization" not in {key.lower() for key in seen["headers"]}
    assert release.asset_url == "https://dl.example.test/coda/V0.21/coda.tar.gz"


# ---- GitHubSource 去 API 403 ----


async def test_github_web_redirect_uses_zero_api_calls() -> None:
    api_calls = 0
    meta = _manifest(asset_url="coda.tar.gz", sha256_url="coda.tar.gz.sha256")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal api_calls
        url = str(request.url)
        if "api.github.com" in url:
            api_calls += 1
            return httpx.Response(500)
        if url == "https://github.com/Sustainedg/Coda/releases/latest":
            return httpx.Response(
                302,
                headers={"location": "https://github.com/Sustainedg/Coda/releases/tag/v0.21"},
            )
        if url.endswith("/coda-release.json"):
            return httpx.Response(200, json=meta)
        return httpx.Response(404)

    source = GitHubSource()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        release = await source.fetch_latest(client=client)
    assert api_calls == 0
    assert release is not None
    assert release.version == "V0.21"
    assert release.title == "V0.21"
    assert release.notes == "更新说明"
    assert release.published_at == "2026-12-28T06:00:00Z"
    assert release.sha256 == SHA_A
    assert release.asset_size == 123
    assert release.asset_url == (
        "https://github.com/Sustainedg/Coda/releases/download/v0.21/coda.tar.gz"
    )
    assert release.sha256_candidates
    assert api_calls == 0


async def test_github_web_redirect_meta_404_head_fallback_and_missing_asset() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://github.com/Sustainedg/Coda/releases/latest":
            return httpx.Response(
                302,
                headers={"location": "https://github.com/Sustainedg/Coda/releases/tag/v0.21"},
            )
        if url.endswith("/coda-release.json"):
            return httpx.Response(404)
        if url.endswith("/coda.tar.gz") and request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": "456"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        release = await GitHubSource().fetch_latest(client=client)
    assert release is not None
    assert release.asset_size == 456
    assert release.sha256 is None

    def missing_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/releases/latest"):
            return httpx.Response(
                302,
                headers={"location": "https://github.com/Sustainedg/Coda/releases/tag/v0.21"},
            )
        return httpx.Response(404)

    transport2 = httpx.MockTransport(missing_handler)
    async with httpx.AsyncClient(transport=transport2) as client:
        with pytest.raises(SelfUpdateError, match="coda.tar.gz"):
            await GitHubSource().fetch_latest(client=client)


async def test_github_rest_api_etag_cache_and_304() -> None:
    calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {key.lower(): value for key, value in request.headers.items()}
        calls.append(headers)
        if "if-none-match" in headers:
            return httpx.Response(304, headers={"etag": '"etag-1"'})
        return httpx.Response(
            200, json=_github_release_json(), headers={"etag": '"etag-1"'}
        )

    source = GitHubSource(api_base="https://ghe.example.test/api/v3")
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        first = await source.fetch_latest(client=client)
        second = await source.fetch_latest(client=client)
    assert first is not None and second is not None
    assert first.version == second.version == "V0.21"
    assert first.sha256 == SHA_A
    assert len(calls) == 2
    assert "if-none-match" not in calls[0]
    assert calls[1]["if-none-match"] == '"etag-1"'
    assert calls[0]["x-github-api-version"] == "2022-11-28"


async def test_github_resolve_sha256_without_tags_api() -> None:
    requested_paths: list[str] = []
    digest = "c" * 64

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requested_paths.append(path)
        if "/releases/tags/" in path:
            raise AssertionError("不应再请求 GitHub tags API")
        if path.endswith("coda.tar.gz.sha256"):
            return httpx.Response(200, text=f"{digest}  coda.tar.gz\n")
        return httpx.Response(404)

    release = _release(sha256=None)
    release = replace(
        release,
        sha256_candidates=(
            DownloadCandidate(f"{release.asset_url}.sha256", "github"),
        ),
    )
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        got = await GitHubSource().resolve_sha256(release, client=client)
    assert got == digest
    assert requested_paths and all("/releases/tags/" not in p for p in requested_paths)


# ---- 自适应省钱策略 / 冷却 / 403 / 回退 ----


def _r2_handler_counts(
    counts: dict[str, int], manifest: dict[str, Any], *, fail: bool = False
):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            counts["r2"] = counts.get("r2", 0) + 1
            if fail:
                return httpx.Response(502)
            return httpx.Response(200, json=manifest)
        counts["github"] = counts.get("github", 0) + 1
        return httpx.Response(500)

    return handler


def _github_web_handler(
    counts: dict[str, int],
    *,
    delay: float = 0.0,
    meta: dict[str, Any] | None = None,
):
    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            counts["r2"] = counts.get("r2", 0) + 1
            return httpx.Response(502)
        counts["github"] = counts.get("github", 0) + 1
        if delay:
            await asyncio.sleep(delay)
        if url == "https://github.com/Sustainedg/Coda/releases/latest":
            return httpx.Response(
                302,
                headers={"location": "https://github.com/Sustainedg/Coda/releases/tag/v0.21"},
            )
        if url.endswith("/coda-release.json"):
            return httpx.Response(200, json=meta or _manifest(asset_url="coda.tar.gz"))
        return httpx.Response(502)

    return handler


async def test_github_fast_makes_zero_r2_requests() -> None:
    counts: dict[str, int] = {}
    cfg = _cfg(
        r2_base_url="https://r2.example.test/coda",
        r2_source="settings",
    )
    manager = SourceManager(cfg, health=SourceHealthTracker())
    transport = httpx.MockTransport(_github_web_handler(counts))
    async with httpx.AsyncClient(transport=transport) as client:
        release = await manager.check_latest(client=client)
    assert release is not None
    assert release.source_id == "github"
    assert release.fallback_source_ids == ("r2",)
    assert counts.get("github") == 2  # 302 + coda-release.json
    assert counts.get("r2", 0) == 0  # 全程 0 次 R2 请求


async def test_github_slow_switches_to_r2_and_cools_down() -> None:
    counts: dict[str, int] = {}
    health = SourceHealthTracker()
    cfg = _cfg(
        r2_base_url="https://r2.example.test/coda",
        r2_source="settings",
        github_latency_ms=-1.0,  # 任何延迟都判慢
    )
    manager = SourceManager(cfg, health=health)
    transport = httpx.MockTransport(
        _github_web_handler(counts, meta=_manifest(asset_url="coda.tar.gz"))
    )
    r2_manifest = _manifest(version="V0.21", tag="v0.21")
    # 第一次：GitHub 命中慢判定 → 切 R2；R2 返回同版本清单时用自定义 R2 handler 覆盖
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            counts["r2"] = counts.get("r2", 0) + 1
            return httpx.Response(200, json=r2_manifest)
        counts["github"] = counts.get("github", 0) + 1
        if url.endswith("/releases/latest"):
            return httpx.Response(
                302,
                headers={"location": "https://github.com/Sustainedg/Coda/releases/tag/v0.21"},
            )
        if url.endswith("/coda-release.json"):
            return httpx.Response(200, json=_manifest(asset_url="coda.tar.gz"))
        return httpx.Response(502)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await manager.check_latest(client=client)
    assert first is not None and first.source_id == "r2"
    assert first.fallback_source_ids == ("github",)
    assert health.is_unhealthy("github")
    assert counts["github"] == 2
    assert counts["r2"] == 1

    # 冷却期内再次检测：直接走 R2，不再请求 GitHub
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        second = await manager.check_latest(client=client)
    assert second is not None and second.source_id == "r2"
    assert counts["github"] == 2
    assert counts["r2"] == 2


async def test_github_timeout_switches_to_r2_and_cooldown() -> None:
    counts: dict[str, int] = {}
    health = SourceHealthTracker()
    cfg = _cfg(
        r2_base_url="https://r2.example.test/coda",
        r2_source="settings",
        github_fast_timeout=0.01,
        github_cooldown_seconds=600.0,
    )
    manager = SourceManager(cfg, health=health)
    r2_manifest = _manifest(version="V0.21", tag="v0.21")

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            counts["r2"] = counts.get("r2", 0) + 1
            return httpx.Response(200, json=r2_manifest)
        counts["github"] = counts.get("github", 0) + 1
        await asyncio.sleep(0.05)
        return httpx.Response(302, headers={"location": "/releases/tag/v0.21"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await manager.check_latest(client=client)
    assert first is not None and first.source_id == "r2"
    assert health.is_unhealthy("github")
    assert counts["github"] == 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        second = await manager.check_latest(client=client)
    assert second is not None and second.source_id == "r2"
    assert counts["github"] == 1  # 冷却期内不重复等 GitHub
    assert counts["r2"] == 2


async def test_github_403_rate_limit_switches_to_r2() -> None:
    counts: dict[str, int] = {}
    health = SourceHealthTracker()
    cfg = _cfg(
        r2_base_url="https://r2.example.test/coda",
        r2_source="settings",
        github_token="ghp_" + "token",
        github_token_source="env",
    )
    manager = SourceManager(cfg, health=health)
    r2_manifest = _manifest(version="V0.21", tag="v0.21")
    api_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            counts["r2"] = counts.get("r2", 0) + 1
            assert "authorization" not in {k.lower() for k in request.headers}
            return httpx.Response(200, json=r2_manifest)
        if "api.github.com" in url:
            counts["github"] = counts.get("github", 0) + 1
            api_headers.append({k.lower(): v for k, v in request.headers.items()})
            return httpx.Response(403)
        counts["other"] = counts.get("other", 0) + 1
        return httpx.Response(502)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        release = await manager.check_latest(client=client)
    assert release is not None and release.source_id == "r2"
    assert health.is_unhealthy("github")
    assert counts["github"] == 1
    assert api_headers and api_headers[0].get("authorization") == "Bearer ghp_" + "token"


async def test_github_slow_but_valid_falls_back_when_r2_fails() -> None:
    counts: dict[str, int] = {}
    health = SourceHealthTracker()
    cfg = _cfg(
        r2_base_url="https://r2.example.test/coda",
        r2_source="settings",
        github_latency_ms=-1.0,
    )
    manager = SourceManager(cfg, health=health)
    # GitHub 正常返回旧式 REST JSON（这里用 Web 302 + meta），R2 502
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            counts["r2"] = counts.get("r2", 0) + 1
            return httpx.Response(502)
        counts["github"] = counts.get("github", 0) + 1
        if url.endswith("/releases/latest"):
            return httpx.Response(
                302,
                headers={"location": "https://github.com/Sustainedg/Coda/releases/tag/v0.21"},
            )
        if url.endswith("/coda-release.json"):
            return httpx.Response(200, json=_manifest(asset_url="coda.tar.gz"))
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        release = await manager.check_latest(client=client)
    assert release is not None
    assert release.source_id == "github"
    assert release.version == "V0.21"
    assert health.is_unhealthy("github")
    assert counts["r2"] == 1


async def test_github_slow_r2_same_version_sha_conflict_stops() -> None:
    counts: dict[str, int] = {}
    health = SourceHealthTracker()
    cfg = _cfg(
        r2_base_url="https://r2.example.test/coda",
        r2_source="settings",
        github_latency_ms=-1.0,
    )
    manager = SourceManager(cfg, health=health)
    conflict_manifest = _manifest(version="V0.21", tag="v0.21", sha256=SHA_B)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            counts["r2"] = counts.get("r2", 0) + 1
            return httpx.Response(200, json=conflict_manifest)
        counts["github"] = counts.get("github", 0) + 1
        if url.endswith("/releases/latest"):
            return httpx.Response(
                302,
                headers={"location": "https://github.com/Sustainedg/Coda/releases/tag/v0.21"},
            )
        if url.endswith("/coda-release.json"):
            return httpx.Response(
                200,
                json=_manifest(version="V0.21", tag="v0.21", asset_url="coda.tar.gz"),
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SelfUpdateError, match="校验值不一致"):
            await manager.check_latest(client=client)
    assert health.is_unhealthy("github")
    assert counts.get("r2") == 1


async def test_single_github_without_r2_uses_full_budget_and_keeps_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = _github_release_json("v0.21", body="", size=10)
        payload["assets"] = []
        return httpx.Response(200, json=payload)

    manager = SourceManager(_cfg(), health=SourceHealthTracker())
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(SelfUpdateError, match="coda.tar.gz"):
            await manager.check_latest(client=client)


# ---- 下载守卫 / 延迟回退 / 防篡改 ----


class _SlowStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"x"
        await asyncio.sleep(0.05)
        yield b"y"


async def test_download_guard_falls_back_to_r2_same_version() -> None:
    archive = b"payload-bytes"
    digest = hashlib.sha256(archive).hexdigest()
    manifest = _manifest(
        version="V0.21",
        tag="v0.21",
        sha256=digest,
        asset_size=len(archive),
        asset_url="V0.21/coda.tar.gz",
        sha256_url="V0.21/coda.tar.gz.sha256",
    )
    counts = {"r2_manifest": 0, "r2_asset": 0, "github_manifest": 0, "github_asset": 0}
    cfg = _cfg(
        r2_base_url="https://r2.example.test/coda",
        r2_source="settings",
        min_download_bps=10**9,
    )
    health = SourceHealthTracker()
    manager = SourceManager(cfg, health=health)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            if url.endswith("/latest.json"):
                counts["r2_manifest"] += 1
                return httpx.Response(200, json=manifest)
            if url.endswith("/coda.tar.gz"):
                counts["r2_asset"] += 1
                return httpx.Response(200, content=archive)
            return httpx.Response(404)
        if url.endswith("/releases/latest"):
            counts["github_manifest"] += 1
            return httpx.Response(
                302,
                headers={"location": "https://github.com/Sustainedg/Coda/releases/tag/v0.21"},
            )
        if url.endswith("/coda-release.json"):
            counts["github_manifest"] += 1
            return httpx.Response(
                200,
                json=_manifest(
                    asset_url="coda.tar.gz",
                    sha256_url="coda.tar.gz.sha256",
                    sha256=digest,
                    asset_size=len(archive),
                ),
            )
        if url.endswith("/coda.tar.gz"):
            counts["github_asset"] += 1
            return httpx.Response(502)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        release = await manager.check_latest(client=client)
        assert release is not None and release.source_id == "github"
        # 检测阶段 0 次 R2 请求（省钱）
        assert counts["r2_manifest"] == 0 and counts["r2_asset"] == 0
        data = await manager.download_release(release, client=client)
    assert data == archive
    assert counts["github_asset"] == 1
    assert counts["r2_manifest"] == 1
    assert counts["r2_asset"] == 1
    assert health.is_unhealthy("github")


async def test_download_low_speed_guard_triggers_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = b"payload-bytes"
    digest = hashlib.sha256(archive).hexdigest()
    manifest = _manifest(
        version="V0.21",
        tag="v0.21",
        sha256=digest,
        asset_size=len(archive),
        asset_url="V0.21/coda.tar.gz",
    )
    monkeypatch.setattr(update_sources, "DOWNLOAD_GUARD_SECONDS", 0.01)
    cfg = _cfg(min_download_bps=10**9)
    release = _release(
        version="V0.21",
        sha256=digest,
        asset_size=len(archive),
        fallback_source_ids=("r2",),
        candidates=(
            DownloadCandidate(
                "https://github.example.test/V0.21/coda.tar.gz",
                "github",
                len(archive),
            ),
        ),
    )
    health = SourceHealthTracker()
    manager = SourceManager(
        cfg,
        health=health,
        sources=[
            GitHubSource(id="github", repo="Sustainedg/Coda"),
            ManifestSource(id="r2", base_url="https://r2.example.test/coda"),
        ],
    )
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests.append(url)
        if url.endswith("github.example.test/V0.21/coda.tar.gz"):
            return httpx.Response(200, stream=_SlowStream())
        if url.endswith("/latest.json"):
            return httpx.Response(200, json=manifest)
        if url.endswith("/V0.21/coda.tar.gz"):
            return httpx.Response(200, content=archive)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        data = await manager.download_release(release, client=client)
    assert data == archive
    assert any("/latest.json" in url for url in requests)
    assert any("r2.example.test" in url and url.endswith("coda.tar.gz") for url in requests)
    assert health.is_unhealthy("github")


async def test_download_fallback_sha_conflict_is_rejected() -> None:
    archive = b"payload-bytes"
    digest = hashlib.sha256(archive).hexdigest()
    manifest = _manifest(
        version="V0.21",
        tag="v0.21",
        sha256=SHA_B,
        asset_size=len(archive),
        asset_url="V0.21/coda.tar.gz",
    )
    cfg = _cfg()
    release = _release(
        version="V0.21",
        sha256=digest,
        asset_size=len(archive),
        fallback_source_ids=("r2",),
    )
    manager = SourceManager(
        cfg,
        health=SourceHealthTracker(),
        sources=[
            GitHubSource(id="github", repo="Sustainedg/Coda"),
            ManifestSource(id="r2", base_url="https://r2.example.test/coda"),
        ],
    )
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if url.endswith("github.example.test/V0.21/coda.tar.gz"):
            return httpx.Response(502)
        if url.endswith("/latest.json"):
            return httpx.Response(200, json=manifest)
        return httpx.Response(200, content=archive)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(SelfUpdateError, match="校验值不一致"):
            await manager.download_release(release, client=client)
    assert not any("r2.example.test" in url and url.endswith("coda.tar.gz") for url in requested)


async def test_download_stream_size_cap_is_enforced_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_sources, "MAX_ARCHIVE_BYTES", 10)
    cfg = _cfg()
    payload = b"0123456789abcdef"
    release = _release(
        version="V0.21",
        sha256=hashlib.sha256(payload).hexdigest(),
        asset_size=0,
        candidates=(
            DownloadCandidate(
                "https://github.example.test/V0.21/coda.tar.gz", "github", None
            ),
        ),
    )
    manager = SourceManager(cfg, health=SourceHealthTracker())
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, content=payload)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(SelfUpdateError, match="体积异常"):
            await manager.download_release(release, client=client)
    assert len(requested) == 1


# ---- r2_first / race ----


async def test_r2_first_prefers_r2_and_falls_back_to_github() -> None:
    counts = {"r2": 0, "github": 0}
    cfg = _cfg(
        strategy="r2_first",
        r2_base_url="https://r2.example.test/coda",
        r2_source="settings",
    )
    manager = SourceManager(cfg, health=SourceHealthTracker())

    def r2_ok(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            counts["r2"] += 1
            return httpx.Response(200, json=_manifest())
        counts["github"] += 1
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(r2_ok)) as client:
        release = await manager.check_latest(client=client)
    assert release is not None and release.source_id == "r2"
    assert release.fallback_source_ids == ("github",)
    assert counts == {"r2": 1, "github": 0}

    def r2_down(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            counts["r2"] += 1
            return httpx.Response(502)
        counts["github"] += 1
        if url.endswith("/releases/latest"):
            return httpx.Response(
                302,
                headers={"location": "https://github.com/Sustainedg/Coda/releases/tag/v0.21"},
            )
        if url.endswith("/coda-release.json"):
            return httpx.Response(200, json=_manifest(asset_url="coda.tar.gz"))
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(r2_down)) as client:
        release = await manager.check_latest(client=client)
    assert release is not None and release.source_id == "github"
    assert release.fallback_source_ids == ("r2",)


async def test_race_picks_newest_and_rejects_sha_conflict() -> None:
    old_fast = _manifest(version="V0.20", tag="v0.20", sha256=SHA_A)
    new_slow = _manifest(version="V0.21", tag="v0.21", sha256=SHA_A)
    cfg = _cfg(
        strategy="race",
        r2_base_url="https://r2.example.test/coda",
        r2_source="settings",
    )
    manager = SourceManager(cfg, health=SourceHealthTracker())

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            return httpx.Response(200, json=old_fast)
        if url.endswith("/releases/latest"):
            return httpx.Response(
                302,
                headers={"location": "https://github.com/Sustainedg/Coda/releases/tag/v0.21"},
            )
        if url.endswith("/coda-release.json"):
            return httpx.Response(200, json=new_slow)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        release = await manager.check_latest(client=client)
    assert release is not None
    assert release.version == "V0.21"
    assert release.source_id == "github"

    conflict = _manifest(version="V0.21", tag="v0.21", sha256=SHA_B)

    def conflict_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "r2.example.test" in url:
            return httpx.Response(200, json=conflict)
        if url.endswith("/releases/latest"):
            return httpx.Response(
                302,
                headers={"location": "https://github.com/Sustainedg/Coda/releases/tag/v0.21"},
            )
        if url.endswith("/coda-release.json"):
            return httpx.Response(200, json=new_slow)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(conflict_handler)) as client:
        with pytest.raises(SelfUpdateError, match="校验值不一致"):
            await manager.check_latest(client=client)


# ---- 兼容与配置隐藏 ----


async def test_selfupdate_check_does_not_write_update_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg()
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    monkeypatch.setattr(update_config, "read_effective_config", _async_return(cfg))
    counts: dict[str, int] = {}
    transport = httpx.MockTransport(_github_web_handler(counts))
    async with httpx.AsyncClient(transport=transport) as client:
        release = await selfupdate.check_latest(client=client)
    assert release is not None and release.version == "V0.21"
    assert not (tmp_path / "update-state.json").exists()


def _async_return(value: Any):
    async def _fn(*args: Any, **kwargs: Any) -> Any:
        return value

    return _fn


async def test_api_check_hides_source_internals(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = _release(
        source_id="r2",
        asset_url="https://secret.example.test/coda.tar.gz",
        fallback_source_ids=("github",),
    )

    async def fake_check(**kwargs: Any) -> Release:
        return release

    monkeypatch.setattr(selfupdate, "check_latest", fake_check)
    response = await client.get("/api/update/check")
    assert response.status_code == 200
    assert "secret.example.test" not in response.text
    data = response.json()
    assert set(data["latest"]) == {
        "tag",
        "version",
        "title",
        "notes",
        "published_at",
        "asset_size",
    }
    assert "sources" not in data
    assert "source_id" not in data["latest"]
    assert "fallback_source_ids" not in data["latest"]


def test_parse_release_extracts_sha256_from_notes() -> None:
    release = parse_release(_github_release_json())
    assert release is not None
    assert release.sha256 == SHA_A


def test_manifest_signed_end_to_end_roundtrip(tmp_path: Path) -> None:
    private, public = update_manifest.generate_key_pair()
    doc = _manifest()
    signed = update_manifest.sign_document(doc, private)
    assert update_manifest.verify_document(signed, [public])
    release = parse_manifest(
        signed,
        manifest_url="https://dl.example.test/coda/latest.json",
        source_id="r2",
        pubkeys=(public,),
    )
    assert release.version == "V0.21"
