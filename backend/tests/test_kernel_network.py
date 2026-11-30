"""内核级网络设置：跟随全局 / 代理 / 直连。"""
from __future__ import annotations

import httpx
import pytest

from app.runtime import kernel_network


def _reset_settings(monkeypatch, mode: str = "off") -> None:
    from app.settings import get_settings

    monkeypatch.setenv("CODA_EGRESS_MODE", mode)
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _restore_settings_cache():
    """用例会改出口模式；结束后清掉缓存，避免把 block 带进后面的用例。"""
    yield
    from app.settings import get_settings

    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_kernel_network_api_roundtrip(client: httpx.AsyncClient):
    initial = await client.get("/api/runtimes/openai-harness/network")
    assert initial.status_code == 200
    assert initial.json()["mode"] == "inherit"
    assert initial.json()["global_proxy_url"] is None

    saved = await client.put(
        "/api/runtimes/openai-harness/network",
        json={"mode": "proxy", "proxy_url": "http://127.0.0.1:7890"},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["mode"] == "proxy"
    assert saved.json()["proxy_url"] == "http://127.0.0.1:7890"

    direct = await client.put(
        "/api/runtimes/openai-harness/network", json={"mode": "direct"}
    )
    assert direct.status_code == 200
    assert direct.json()["mode"] == "direct"
    assert direct.json()["proxy_url"] is None

    # 未知内核 / 未知模式 / 代理模式但没有可用地址，都要给出可读错误。
    assert (await client.get("/api/runtimes/nope/network")).status_code == 404
    assert (
        await client.put("/api/runtimes/openai-harness/network", json={"mode": "weird"})
    ).status_code == 422
    assert (
        await client.put("/api/runtimes/openai-harness/network", json={"mode": "proxy"})
    ).status_code == 422


@pytest.mark.asyncio
async def test_kernel_network_proxy_falls_back_to_global(client: httpx.AsyncClient):
    await client.put("/api/system/proxy", json={"proxy_url": "http://global:8080"})
    saved = await client.put(
        "/api/runtimes/openai-harness/network", json={"mode": "proxy"}
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["proxy_url"] == "http://global:8080"
    assert saved.json()["global_proxy_url"] == "http://global:8080"


def test_apply_to_run_env_respects_proxy_and_direct(monkeypatch):
    _reset_settings(monkeypatch, "off")
    env = {"PATH": "/bin", "HTTP_PROXY": "http://old:1", "https_proxy": "http://old:1"}
    kernel_network.apply_to_run_env(env, "direct", None)
    assert "HTTP_PROXY" not in env and "https_proxy" not in env
    assert env["PATH"] == "/bin"

    kernel_network.apply_to_run_env(env, "proxy", "socks5://127.0.0.1:1080")
    assert env["HTTP_PROXY"] == "socks5://127.0.0.1:1080"
    assert env["ALL_PROXY"] == "socks5://127.0.0.1:1080"
    # 本地回环（记忆库 HTTP MCP）必须直连，不能被代理转发
    assert "127.0.0.1" in env["NO_PROXY"]
    assert "localhost" in env["no_proxy"]


def test_apply_to_run_env_never_bypasses_egress(monkeypatch):
    """出口过滤开启时，direct 不能把安全策略注入的 blackhole 代理去掉。"""
    _reset_settings(monkeypatch, "block")
    env = {"HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9"}
    kernel_network.apply_to_run_env(env, "direct", None)
    assert env["HTTP_PROXY"] == "http://127.0.0.1:9"
