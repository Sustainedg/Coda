"""局域网暴露面闸门（``app/lan_guard.py``）：桌面端「允许局域网连接」时只开放设备域。

背景：桌面本机形态的后端默认只监听 ``127.0.0.1``。要让「远端 Coda 把对话跑在本机」
成立（远端用「本机地址 + 配对码」换设备令牌，再把每一轮转发到
``/api/devices/runs``），本机必须能被远端访问。

直接监听 ``0.0.0.0`` 会把**整个平台**（登录、对话、凭据）暴露给局域网。这里把暴露面
**收窄到一小撮设备域接口**，其余路径对非回环来源一律 403。

测三件事：

1. 开关关着时闸门完全不生效（普通部署不受影响）；
2. 开关打开后，非回环来源只碰得到设备域那几个接口；
3. 回环来源（桌面壳自己、同机浏览器）永远不受闸门影响。
"""
from __future__ import annotations

import httpx
import pytest
import pytest_asyncio

from app.main import app
from app.settings import get_settings
from db_reset import reset_database


@pytest_asyncio.fixture
async def client():
    await reset_database()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest_asyncio.fixture
async def lan_client():
    """模拟**局域网里的另一台机器**：请求来源不是回环地址。"""
    await reset_database()
    transport = httpx.ASGITransport(app=app, client=("192.168.1.50", 5555))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def lan_enabled(monkeypatch):
    """打开「允许局域网连接」闸门。"""
    monkeypatch.setattr(get_settings(), "desktop_lan", True)
    yield
    monkeypatch.setattr(get_settings(), "desktop_lan", False)


async def test_lan_guard_is_off_by_default(client):
    """默认不开放：局域网来源访问普通接口时看到的是鉴权结果，不是闸门的 403。"""
    response = await client.get("/api/auth/me")
    assert response.status_code != 403, response.text


async def test_lan_guard_blocks_normal_paths_for_lan_clients(lan_client, lan_enabled):
    """闸门开着时，局域网来源碰不到登录 / 对话这类接口。"""
    for path in ("/api/auth/me", "/api/auth/login", "/api/conversations", "/api/devices"):
        response = await lan_client.get(path)
        assert response.status_code == 403, (path, response.text)
        assert "局域网" in response.json()["detail"]


async def test_lan_guard_allows_device_endpoints(lan_client, lan_enabled):
    """设备域接口照常可用 —— 这是「远端控制本机」唯一需要的入口。"""
    info = await lan_client.get("/api/devices/info")
    assert info.status_code == 200, info.text
    assert info.json()["app"] == "coda"

    # 配对码不对 → 400（业务错误），而不是被闸门拦掉的 403。
    pair = await lan_client.post("/api/devices/pair", json={"code": "000000"})
    assert pair.status_code == 400, pair.text

    # 执行接口要设备令牌：没有令牌 → 401（鉴权），不是 403（闸门）。
    runs = await lan_client.post("/api/devices/runs", json={"agent_type_id": "x", "prompt": "hi"})
    assert runs.status_code == 401, runs.text


async def test_lan_guard_allows_health_for_lan_clients(lan_client, lan_enabled):
    """探活放行：远端要能确认「对面这台机器还活着」。"""
    response = await lan_client.get("/api/health")
    assert response.status_code == 200, response.text


async def test_lan_guard_allows_mcp_endpoint_but_blocks_token_management(
    lan_client, lan_enabled, monkeypatch
):
    """局域网放行对外 MCP 端点，但令牌管理接口永远不放行。"""
    # 鉴权关闭：/api/mcp 正常返回协议结果（不是闸门 403）
    ping = await lan_client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Accept": "application/json"},
    )
    assert ping.status_code == 200, ping.text
    assert ping.json()["result"] == {}

    tokens = await lan_client.get("/api/mcp-tokens")
    assert tokens.status_code == 403
    assert "局域网" in tokens.json()["detail"]

    # 鉴权开启且无令牌：进入鉴权返回 401，而不是被闸门拦成 403
    monkeypatch.setattr(get_settings(), "auth_enabled", True)
    unauthorized = await lan_client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Accept": "application/json"},
    )
    assert unauthorized.status_code == 401, unauthorized.text


async def test_lan_client_can_pair_and_run_a_turn(client, lan_client, lan_enabled):
    """完整闭环：局域网里的远端用本机的配对码换令牌，再把一轮执行派发过来。

    这正是「让远程端控制本地端」要走的路：
    远端填「本机地址 + 配对码」→ 远端后端调本机 ``/api/devices/pair`` 换令牌 →
    之后每一轮都转发到本机 ``/api/devices/runs`` 由本机执行。
    """
    # 本机（本轮回环）生成配对码
    created = await client.post("/api/devices/pairing-codes")
    assert created.status_code == 201, created.text
    code = created.json()["code"]

    # 远端（局域网）换令牌
    paired = await lan_client.post("/api/devices/pair", json={"code": code, "name": "远端"})
    assert paired.status_code == 200, paired.text
    token = paired.json()["token"]
    assert token.startswith("dev_")

    # 没有令牌 → 401（鉴权），不是 403（闸门）
    anonymous = await lan_client.post(
        "/api/devices/runs", json={"agent_type_id": "custom-cli", "prompt": "在吗"}
    )
    assert anonymous.status_code == 401, anonymous.text

    # 带设备令牌 → 过了闸门与鉴权，进到「本机没有这个内核的智能体」的业务错误
    response = await lan_client.post(
        "/api/devices/runs",
        json={"agent_type_id": "custom-cli", "prompt": "在吗"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 409, response.text
    assert "智能体" in response.json()["detail"]


async def test_lan_guard_does_not_affect_loopback_clients(client, lan_enabled):
    """桌面壳自己与同机浏览器走回环，永远不受闸门影响。"""
    response = await client.get("/api/auth/me")
    assert response.status_code != 403, response.text
    info = await client.get("/api/devices/info")
    assert info.status_code == 200, info.text
