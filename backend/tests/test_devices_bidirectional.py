"""**双向配对**的测试：两台设备配好以后，谁发起都能用对方的智能体。

用户要的三件事，这里逐条钉住：

1. **双向**：配对握手带上本机地址与自签令牌后，对面把来客也登记成「可派活的
   执行端」，两个方向都能派活（令牌分工见 ``devices.service.register_remote_device``）。
2. **自定义名称**：配对表单里起的名字要真的显示出来（不是清一色的「本机」）。
3. **智能体跟着设备走**：选了设备就列**那台设备上的**智能体，远端点名要哪一个
   就用哪一个。
"""
from __future__ import annotations

import asyncio
import socket
import threading
import time
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

from app.api import devices as api_devices
from app.db import SessionLocal
from app.devices import service as device_service
from app.devices.tables import Device
from app.main import app
from app.models import Conversation
from db_reset import reset_database
from helpers import make_profile


@pytest_asyncio.fixture
async def client():
    await reset_database()
    # 配对接口有「按 IP 每分钟 10 次」的限流（防 6 位码被暴力猜）：测试里全是
    # 同一个来源 IP，攒够次数就会被 429 拒掉。清掉计数，各测各的。
    api_devices._pair_attempts.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def ensure_local(client: httpx.AsyncClient) -> dict:
    async with SessionLocal() as session:
        await device_service.ensure_local_device(session, {"kernels": ["custom-cli"]})
    listed = (await client.get("/api/devices")).json()
    return next(d for d in listed["devices"] if d["kind"] == "local")


class FakeRemote:
    """假的对端机器：探活、换令牌、给智能体名单、收转发的一轮。

    它把配对请求体记下来 —— 双向配对的关键就在这两个字段：
    ``endpoint``（来客的地址）与 ``callback_token``（来客自签的令牌）。
    """

    def __init__(self) -> None:
        from fastapi import FastAPI, Header
        from fastapi.responses import StreamingResponse

        self.pair_payloads: list[dict[str, Any]] = []
        self.runs: list[dict[str, Any]] = []
        self.agent_requests: list[str | None] = []
        self._server = None

        api = FastAPI()

        @api.get("/api/devices/info")
        async def info():
            return {
                "app": "coda",
                "version": "9.9.9",
                "pairing_supported": True,
                "device": {"id": "remote-1", "name": "假远端", "kind": "remote", "platform": "linux"},
            }

        @api.post("/api/devices/pair")
        async def pair(payload: dict):
            self.pair_payloads.append(payload)
            return {
                "token": "dev_" + "a" * 64,
                "device": {
                    "id": "remote-1",
                    "name": "假远端",
                    "kind": "remote",
                    "platform": "linux",
                },
                # 新版本会自报身份：发起方据此把对端显示成能认出来的名字。
                "executor": {
                    "name": "nas-01",
                    "platform": "linux",
                    "capabilities": {"kernels": ["custom-cli"]},
                },
            }

        @api.get("/api/devices/agents")
        async def agents(authorization: str | None = Header(default=None)):
            self.agent_requests.append(authorization)
            return {
                "agents": [
                    {"id": "remote-agent-1", "name": "远端写作", "type_id": "custom-cli"},
                ]
            }

        @api.post("/api/devices/runs")
        async def runs(payload: dict):
            self.runs.append(payload)

            async def events():
                yield 'data: {"type": "message.delta", "text": "远端回复"}\n\n'
                yield 'data: {"type": "run.finished", "payload": {"status": "ok"}}\n\n'

            return StreamingResponse(
                events(),
                media_type="text/event-stream",
                headers={"X-Coda-Conversation": "remote-conv-1"},
            )

        self._app = api

    def start(self) -> str:
        import uvicorn

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        config = uvicorn.Config(self._app, host="127.0.0.1", port=port, log_level="error")
        self._server = uvicorn.Server(config)

        def _serve() -> None:
            asyncio.run(self._server.serve(sockets=None))

        thread = threading.Thread(target=_serve, daemon=True)
        thread.start()
        deadline = time.time() + 10
        while time.time() < deadline and not self._server.started:
            time.sleep(0.05)
        assert self._server.started, "假远端没能在十秒内起来"
        return f"http://127.0.0.1:{port}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True


@pytest.fixture
def fake_remote():
    remote = FakeRemote()
    url = remote.start()
    try:
        yield remote, url
    finally:
        remote.stop()


# --- 发起方这一侧 -----------------------------------------------------------


async def test_remote_register_reports_own_address_and_token(client: httpx.AsyncClient, fake_remote):
    """双向的关键：配对握手要带上本机的地址与自签令牌，对面才连得回来。"""
    remote, url = fake_remote
    await ensure_local(client)

    response = await client.post(
        "/api/devices/remote",
        json={
            "endpoint": url,
            "code": "482913",
            "name": "我的 NAS",
            "callback_endpoint": "http://10.0.0.9:8010",
        },
    )
    assert response.status_code == 201, response.text

    payload = remote.pair_payloads[0]
    assert payload["endpoint"] == "http://10.0.0.9:8010", "本机地址要报给对面"
    assert payload["callback_token"].startswith("dev_"), "本机要自签一枚令牌给对面"
    # 对面看到的是**本机**的名字（不是「本机」这两个字）。
    assert payload["name"]
    assert payload["name"] != device_service.LOCAL_DEVICE_NAME


async def test_paired_device_uses_the_name_user_gave(client: httpx.AsyncClient, fake_remote):
    """用户给设备起的名字要真的显示出来 —— 不能清一色显示「本机」。"""
    remote, url = fake_remote
    await ensure_local(client)

    device = (
        await client.post(
            "/api/devices/remote",
            json={
                "endpoint": url,
                "code": "482913",
                "name": "我的 NAS",
                "callback_endpoint": "http://10.0.0.9:8010",
            },
        )
    ).json()
    assert device["name"] == "我的 NAS"

    listed = (await client.get("/api/devices")).json()["devices"]
    entry = next(d for d in listed if d["id"] == device["id"])
    assert entry["name"] == "我的 NAS"


async def test_paired_device_keeps_the_peer_token_for_reverse_dispatch(
    client: httpx.AsyncClient, fake_remote
):
    """本机留了对端持有令牌的哈希 —— 对端拿着它就能反向派活给本机。"""
    remote, url = fake_remote
    await ensure_local(client)

    device = (
        await client.post(
            "/api/devices/remote",
            json={
                "endpoint": url,
                "code": "482913",
                "callback_endpoint": "http://10.0.0.9:8010",
            },
        )
    ).json()

    async with SessionLocal() as session:
        row = await session.get(Device, device["id"])
        assert row is not None
        assert row.kind == "remote"
        assert row.peer_token_hash, "双向配对要留对端令牌的哈希"
        # 自己出示给对端的那枚令牌是加密落库的，明文不进库。
        assert row.token_encrypted
        assert "dev_" not in row.token_encrypted


async def test_legacy_pairing_stays_one_way(client: httpx.AsyncClient, fake_remote):
    """不带本机地址的旧配对仍然是单方向：老行为不变。"""
    remote, url = fake_remote
    await ensure_local(client)

    device = (
        await client.post("/api/devices/remote", json={"endpoint": url, "code": "482913"})
    ).json()
    payload = remote.pair_payloads[0]
    assert payload.get("callback_token") is None

    async with SessionLocal() as session:
        row = await session.get(Device, device["id"])
        assert row is not None
        assert row.peer_token_hash is None


async def test_loopback_callback_endpoint_falls_back_to_one_way(
    client: httpx.AsyncClient, fake_remote
):
    """回环地址对端连不上（开发模式 / 桌面端 127.0.0.1）：老实退回单方向。"""
    remote, url = fake_remote
    await ensure_local(client)

    device = (
        await client.post(
            "/api/devices/remote",
            json={
                "endpoint": url,
                "code": "482913",
                "callback_endpoint": "http://127.0.0.1:5173",
            },
        )
    ).json()

    payload = remote.pair_payloads[0]
    assert payload.get("callback_token") is None
    async with SessionLocal() as session:
        row = await session.get(Device, device["id"])
        assert row is not None
        assert row.peer_token_hash is None


# --- 执行方这一侧 -----------------------------------------------------------


async def test_pair_registers_the_guest_as_a_dispatchable_device(client: httpx.AsyncClient):
    """双向配对：来客在执行方这边也成了「可派活的执行端」。"""
    await ensure_local(client)
    code = (await client.post("/api/devices/pairing-codes")).json()["code"]

    response = await client.post(
        "/api/devices/pair",
        json={
            "code": code,
            "name": "书房机",
            "platform": "linux",
            "endpoint": "http://10.0.0.9:8010",
            "callback_token": "dev_" + "b" * 64,
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["token"].startswith("dev_")

    # 执行方自报身份：发起方靠它把对端显示成能认出来的名字。
    assert data["executor"]["name"]
    assert data["executor"]["name"] != device_service.LOCAL_DEVICE_NAME

    listed = (await client.get("/api/devices")).json()["devices"]
    guest = next(d for d in listed if d["name"] == "书房机")
    assert guest["kind"] == "remote", "来客要能当执行端用（双向）"
    assert guest["endpoint"] == "http://10.0.0.9:8010"


async def test_guest_token_can_dispatch_back_to_the_executor(client: httpx.AsyncClient):
    """来客拿着执行方给的令牌，能反过来向执行方发起执行（入站授权）。"""
    await ensure_local(client)
    code = (await client.post("/api/devices/pairing-codes")).json()["code"]
    data = (
        await client.post(
            "/api/devices/pair",
            json={
                "code": code,
                "name": "书房机",
                "endpoint": "http://10.0.0.9:8010",
                "callback_token": "dev_" + "b" * 64,
            },
        )
    ).json()

    profile = await make_profile(client)
    response = await client.post(
        "/api/devices/runs",
        headers={"Authorization": f"Bearer {data['token']}"},
        json={"agent_type_id": profile["type_id"], "prompt": "在吗"},
    )
    assert response.status_code == 200, response.text
    await response.aread()


async def test_agent_list_endpoint_answers_device_tokens(client: httpx.AsyncClient):
    """执行方用设备令牌就能给出自己的智能体名单（来客要靠它列「那边」的智能体）。"""
    await ensure_local(client)
    profile = await make_profile(client, name="这边的写作")
    code = (await client.post("/api/devices/pairing-codes")).json()["code"]
    data = (
        await client.post(
            "/api/devices/pair",
            json={
                "code": code,
                "name": "书房机",
                "endpoint": "http://10.0.0.9:8010",
                "callback_token": "dev_" + "b" * 64,
            },
        )
    ).json()

    response = await client.get(
        "/api/devices/agents", headers={"Authorization": f"Bearer {data['token']}"}
    )
    assert response.status_code == 200, response.text
    agents = response.json()["agents"]
    assert any(item["id"] == profile["id"] for item in agents)


async def test_agent_list_endpoint_rejects_strangers(client: httpx.AsyncClient):
    """没有设备令牌就问不到智能体名单。"""
    await ensure_local(client)
    response = await client.get("/api/devices/agents")
    assert response.status_code == 401, response.text


async def test_outbound_token_cannot_be_used_as_inbound_grant(client: httpx.AsyncClient):
    """方向不能搞反：自己出示给对端的那枚令牌，不能拿来向自己发起执行。"""
    await ensure_local(client)
    code = (await client.post("/api/devices/pairing-codes")).json()["code"]
    peer_token = "dev_" + "b" * 64
    data = (
        await client.post(
            "/api/devices/pair",
            json={
                "code": code,
                "name": "书房机",
                "endpoint": "http://10.0.0.9:8010",
                "callback_token": peer_token,
            },
        )
    ).json()

    # 那枚是「我出示给来客」的凭据 —— 拿它向自己发起执行必须被拒。
    response = await client.post(
        "/api/devices/runs",
        headers={"Authorization": f"Bearer {peer_token}"},
        json={"agent_type_id": "custom-cli", "prompt": "在吗"},
    )
    assert response.status_code == 401, response.text
    assert data["token"] != peer_token


# --- 智能体跟着设备走 -------------------------------------------------------


async def test_agent_list_is_proxied_from_the_bound_device(
    client: httpx.AsyncClient, fake_remote
):
    """选了远程设备，列出来的就是**那台设备上的**智能体。"""
    remote, url = fake_remote
    await ensure_local(client)
    device = (
        await client.post("/api/devices/remote", json={"endpoint": url, "code": "482913"})
    ).json()

    response = await client.get(f"/api/devices/{device['id']}/agents")
    assert response.status_code == 200, response.text
    agents = response.json()["agents"]
    assert [item["id"] for item in agents] == ["remote-agent-1"]
    # 代理过去时必须带上设备令牌。
    assert remote.agent_requests and remote.agent_requests[0].startswith("Bearer dev_")


async def test_local_device_lists_local_agents(client: httpx.AsyncClient):
    """本机设备列的是本机的智能体。"""
    await ensure_local(client)
    profile = await make_profile(client, name="本地写作")

    response = await client.get(f"/api/devices/{device_service.LOCAL_DEVICE_ID}/agents")
    assert response.status_code == 200, response.text
    agents = response.json()["agents"]
    assert any(item["id"] == profile["id"] for item in agents)


async def test_remote_run_uses_the_agent_the_guest_picked(client: httpx.AsyncClient):
    """来客点名要哪一个智能体，执行方就跑那一个。"""
    await ensure_local(client)
    wanted = await make_profile(client, name="点名的那个")
    await make_profile(client, name="不要这个")

    code = (await client.post("/api/devices/pairing-codes")).json()["code"]
    data = (
        await client.post(
            "/api/devices/pair",
            json={
                "code": code,
                "name": "书房机",
                "endpoint": "http://10.0.0.9:8010",
                "callback_token": "dev_" + "b" * 64,
            },
        )
    ).json()

    response = await client.post(
        "/api/devices/runs",
        headers={"Authorization": f"Bearer {data['token']}"},
        json={
            "agent_type_id": "custom-cli",
            "prompt": "在吗",
            "agent_profile_id": wanted["id"],
        },
    )
    assert response.status_code == 200, response.text
    await response.aread()

    async with SessionLocal() as session:
        rows = (
            await session.execute(select(Conversation))
        ).scalars().all()
    assert rows, "执行方那边应该建了一条对话"
    assert rows[0].agent_profile_id == wanted["id"]


async def test_remote_agent_id_is_kept_on_the_conversation(client: httpx.AsyncClient, fake_remote):
    """对话上要记住「远端用哪个智能体」，下一轮才知道往对面报哪一个。"""
    remote, url = fake_remote
    await ensure_local(client)
    device = (
        await client.post("/api/devices/remote", json={"endpoint": url, "code": "482913"})
    ).json()
    profile = await make_profile(client)

    conversation = (
        await client.post(
            "/api/conversations",
            json={
                "agent_profile_id": profile["id"],
                "device_id": device["id"],
                "device_agent_profile_id": "remote-agent-1",
            },
        )
    ).json()
    assert conversation["device_agent_profile_id"] == "remote-agent-1"

    updated = (
        await client.patch(
            f"/api/conversations/{conversation['id']}",
            json={"device_agent_profile_id": "remote-agent-2"},
        )
    ).json()
    assert updated["device_agent_profile_id"] == "remote-agent-2"
