"""设备域（执行端）的测试：方案 07「新建会话先选设备」。

覆盖四件事：

1. **本机设备**：启动即登记，永远在线，列表里永远有它；
2. **配对**：配对码一次性、短 TTL，公开的配对接口按 IP 限流；
3. **强绑定**：对话绑在哪台设备就跑在哪台；转移要写审计；跨用户不能引用别人的设备；
4. **远程执行**：绑到远程设备后，这一轮真的被转发过去，事件原样接回来。
"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from datetime import timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

from app.api import devices as api_devices
from app.db import SessionLocal
from app.devices import service as device_service
from app.devices.tables import Device, DeviceAuditEvent, DevicePairingCode
from app.main import app
from app.models import Conversation
from app.settings import get_settings
from db_reset import reset_database
from helpers import cli_options, make_profile


@pytest_asyncio.fixture
async def client():
    await reset_database()
    # 配对接口有「按 IP 每分钟 10 次」的限流（防 6 位码被暴力猜）：测试里全是
    # 同一个来源 IP，攒够次数就会被 429 拒掉。清掉计数，各测各的。
    api_devices._pair_attempts.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def read_sse(response: httpx.Response) -> list[dict]:
    events: list[dict] = []
    async for line in response.aiter_lines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


async def ensure_local(client: httpx.AsyncClient) -> dict:
    """登记本机设备（启动时会做；测试里手动补一次）。"""
    async with SessionLocal() as session:
        await device_service.ensure_local_device(session, {"kernels": ["custom-cli"]})
    listed = (await client.get("/api/devices")).json()
    local = next(d for d in listed["devices"] if d["kind"] == "local")
    return local


async def register_remote(client: httpx.AsyncClient, endpoint: str) -> dict:
    """登记一台远程设备（走真实的配对流程：探活 → 换令牌 → 落库）。"""
    response = await client.post(
        "/api/devices/remote",
        json={"endpoint": endpoint, "code": "482913", "name": "假远端"},
    )
    assert response.status_code == 201, response.text
    return response.json()


# --- 本机设备 ---------------------------------------------------------------


async def test_local_device_is_always_listed(client: httpx.AsyncClient):
    """本机设备是平台级的执行资源：对所有人可见、永远在线。"""
    local = await ensure_local(client)
    assert local["id"] == device_service.LOCAL_DEVICE_ID
    assert local["kind"] == "local"
    assert local["status"] == "online"


async def test_local_device_registration_is_idempotent(client: httpx.AsyncClient):
    """登记本机设备跑两次也只有一行（启动时每次都会调）。"""
    await ensure_local(client)
    async with SessionLocal() as session:
        await device_service.ensure_local_device(session, {"kernels": ["custom-cli"]})
        rows = (await session.execute(select(Device))).scalars().all()
    assert len([row for row in rows if row.kind == "local"]) == 1


# --- 配对 -------------------------------------------------------------------


async def test_pairing_code_is_single_use(client: httpx.AsyncClient):
    """配对码只能用一次：用掉之后同一个码再配对要报错。"""
    await ensure_local(client)
    created = await client.post("/api/devices/pairing-codes")
    assert created.status_code == 201, created.text
    code = created.json()["code"]
    assert len(code) == 6 and code.isdigit()

    first = await client.post("/api/devices/pair", json={"code": code, "name": "来客"})
    assert first.status_code == 200, first.text
    assert first.json()["token"].startswith("dev_")

    second = await client.post("/api/devices/pair", json={"code": code, "name": "来客"})
    assert second.status_code == 400, second.text
    assert "用过" in second.json()["detail"]


async def test_pairing_rejects_wrong_code(client: httpx.AsyncClient):
    """配对码不对就说不对，别把内部异常抛给用户。"""
    await ensure_local(client)
    response = await client.post("/api/devices/pair", json={"code": "000000"})
    assert response.status_code == 400, response.text
    assert "配对码" in response.json()["detail"]


async def test_pairing_code_expires(client: httpx.AsyncClient):
    """过期的配对码不能用。"""
    await ensure_local(client)
    created = await client.post("/api/devices/pairing-codes")
    code = created.json()["code"]
    async with SessionLocal() as session:
        digest = device_service.code_hash(code)
        row = (
            await session.execute(
                select(DevicePairingCode).where(DevicePairingCode.code_hash == digest)
            )
        ).scalars().first()
        assert row is not None
        row.expires_at = row.created_at
        session.add(row)
        await session.commit()
    response = await client.post("/api/devices/pair", json={"code": code})
    assert response.status_code == 400, response.text
    assert "过期" in response.json()["detail"]


async def test_device_token_logs_in_but_cannot_mint_credentials(
    member_client: httpx.AsyncClient,
):
    """设备令牌可以当远程桌面的登录态，但不能再造配对码 / PAT（横向续命的口子要堵住）。"""
    await _register(member_client, "alice")
    login = await member_client.post(
        "/api/auth/login", json={"username": "alice", "password": "pass-123456"}
    )
    user_token = login.json()["access_token"]
    created = await member_client.post(
        "/api/devices/pairing-codes", headers={"Authorization": f"Bearer {user_token}"}
    )
    code = created.json()["code"]
    token = (await member_client.post("/api/devices/pair", json={"code": code})).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 远端 UI 首屏会问「我是谁」：设备令牌必须能正常登录成配对时那个用户。
    me = await member_client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()["username"] == "alice"

    # 但配对码 / PAT 这类「发新凭据」的操作一律拒绝。
    response = await member_client.post("/api/devices/pairing-codes", headers=headers)
    assert response.status_code == 403, response.text
    response = await member_client.post("/api/auth/me/pat", headers=headers)
    assert response.status_code == 403, response.text
    response = await member_client.post(
        "/api/devices/remote",
        headers=headers,
        json={"endpoint": "http://127.0.0.1:9", "code": "123456"},
    )
    assert response.status_code == 403, response.text


async def test_revoked_device_token_stops_logging_in(member_client: httpx.AsyncClient):
    """远端吊销设备后，桌面拿着旧令牌再请求必须 401 —— 界面据此提示「连接已失效」。"""
    await _register(member_client, "alice")
    login = await member_client.post(
        "/api/auth/login", json={"username": "alice", "password": "pass-123456"}
    )
    user_token = login.json()["access_token"]
    headers = {"Authorization": f"Bearer {user_token}"}
    created = await member_client.post("/api/devices/pairing-codes", headers=headers)
    code = created.json()["code"]
    paired = (await member_client.post("/api/devices/pair", json={"code": code})).json()
    device_id = paired["device"]["id"]
    token = paired["token"]

    revoked = await member_client.delete(f"/api/devices/{device_id}", headers=headers)
    assert revoked.status_code == 200, revoked.text
    me = await member_client.get(
        "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert me.status_code == 401, me.text
    assert "失效" in me.json()["detail"]


async def test_ownerless_device_token_is_rejected_when_auth_is_on(
    member_client: httpx.AsyncClient,
):
    """鉴权关闭时配对出来的旧授权（owner_id 为空）不能在打开鉴权后当成管理员。"""
    await _register(member_client, "alice")
    async with SessionLocal() as session:
        token, _digest = device_service.issue_device_token()
        await device_service.register_client_grant(session, None, name="旧客户端", token=token)
    me = await member_client.get(
        "/api/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert me.status_code == 401, me.text


async def test_device_info_tells_desktop_whether_auth_is_on(member_client: httpx.AsyncClient):
    """桌面在配对前先探 /info：要知道对面是不是 Coda、开没开鉴权。"""
    response = await member_client.get("/api/devices/info")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["app"] == "coda"
    assert payload["pairing_supported"] is True
    assert payload["remote_ui_supported"] is True
    assert payload["auth_enabled"] is True


# --- 强绑定 -----------------------------------------------------------------


async def test_conversation_binds_to_chosen_device(client: httpx.AsyncClient):
    """新建对话的第一步就是选设备：选谁就绑谁。"""
    await ensure_local(client)
    profile = await make_profile(client)
    response = await client.post(
        "/api/conversations",
        json={"agent_profile_id": profile["id"], "device_id": device_service.LOCAL_DEVICE_ID},
    )
    assert response.status_code == 201, response.text
    assert response.json()["device_id"] == device_service.LOCAL_DEVICE_ID


async def test_conversation_without_device_stays_local(client: httpx.AsyncClient):
    """不选设备的老路径照旧跑在本机（升级前的对话不受影响）。"""
    profile = await make_profile(client)
    response = await client.post("/api/conversations", json={"agent_profile_id": profile["id"]})
    assert response.status_code == 201, response.text
    assert response.json()["device_id"] is None
    async with SessionLocal() as session:
        conversation = (
            await session.execute(select(Conversation).where(Conversation.id == response.json()["id"]))
        ).scalars().first()
    assert conversation is not None and conversation.device_id is None


async def test_transfer_writes_audit(client: httpx.AsyncClient):
    """转移执行端要留痕：换设备这件事必须查得到。"""
    await ensure_local(client)
    profile = await make_profile(client)
    conversation = (
        await client.post("/api/conversations", json={"agent_profile_id": profile["id"]})
    ).json()

    response = await client.post(
        f"/api/conversations/{conversation['id']}/device",
        json={"device_id": device_service.LOCAL_DEVICE_ID},
    )
    assert response.status_code == 200, response.text
    assert response.json()["device_id"] == device_service.LOCAL_DEVICE_ID

    async with SessionLocal() as session:
        events = (
            await session.execute(
                select(DeviceAuditEvent).where(DeviceAuditEvent.conversation_id == conversation["id"])
            )
        ).scalars().all()
    assert len(events) == 1
    assert events[0].action == "transfer"
    assert "本机" in events[0].detail


async def test_client_grant_is_not_an_execution_target(client: httpx.AsyncClient):
    """「已授权客户端」是来客，不是执行端：不能拿来开对话，自动路由也不能挑它。"""
    await ensure_local(client)
    async with SessionLocal() as session:
        grant = Device(
            owner_id=None,
            name="来客的机器",
            kind="client",
            platform="linux",
            status="online",
            last_seen_at=device_service._now(),
        )
        session.add(grant)
        await session.commit()
        await session.refresh(grant)
        grant_id = grant.id

    profile = await make_profile(client)
    response = await client.post(
        "/api/conversations", json={"agent_profile_id": profile["id"], "device_id": grant_id}
    )
    assert response.status_code == 409, response.text
    assert "客户端授权" in response.json()["detail"]

    async with SessionLocal() as session:
        picked = await device_service.pick_online_device(session, None)
    assert picked.kind in ("local", "remote"), "自动路由不能挑到客户端授权"


async def test_transfer_to_unknown_device_is_rejected(client: httpx.AsyncClient):
    """转移到不存在的设备要报错，别把对话改成悬空绑定。"""
    profile = await make_profile(client)
    conversation = (
        await client.post("/api/conversations", json={"agent_profile_id": profile["id"]})
    ).json()
    response = await client.post(
        f"/api/conversations/{conversation['id']}/device", json={"device_id": "no-such-device"}
    )
    assert response.status_code == 409, response.text


async def test_offline_device_cannot_be_bound(client: httpx.AsyncClient):
    """离线的设备不能拿来开对话（免得发出去没人接）。"""
    async with SessionLocal() as session:
        device = Device(
            owner_id=None,
            name="关机的机器",
            kind="remote",
            platform="linux",
            endpoint="http://127.0.0.1:9",
            status="offline",
        )
        session.add(device)
        await session.commit()
        await session.refresh(device)
        device_id = device.id
    profile = await make_profile(client)
    response = await client.post(
        "/api/conversations", json={"agent_profile_id": profile["id"], "device_id": device_id}
    )
    assert response.status_code == 409, response.text
    assert "离线" in response.json()["detail"]


async def test_bound_offline_device_blocks_sending(client: httpx.AsyncClient):
    """绑着的设备掉线了就不能继续发消息 —— 强绑定不偷偷退回本机。"""
    await ensure_local(client)
    profile = await make_profile(client)
    async with SessionLocal() as session:
        device = Device(
            owner_id=None,
            name="会掉线的机器",
            kind="remote",
            platform="linux",
            endpoint="http://127.0.0.1:9",
            status="online",
            last_seen_at=device_service._now(),
        )
        session.add(device)
        await session.commit()
        await session.refresh(device)
        device_id = device.id
    conversation = (
        await client.post(
            "/api/conversations",
            json={"agent_profile_id": profile["id"], "device_id": device_id},
        )
    ).json()
    # 绑定之后设备掉线（心跳停了）：这时发消息必须被挡住。
    async with SessionLocal() as session:
        row = await session.get(Device, device_id)
        # 心跳停了：超过离线判定窗口（90 秒）就当它掉线了。
        row.last_seen_at = row.created_at - timedelta(minutes=10)
        session.add(row)
        await session.commit()

    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages", json={"content": "在吗"}
    )
    assert response.status_code == 409, response.text
    assert "离线" in response.json()["detail"]


# --- 远程执行 ---------------------------------------------------------------


async def test_executor_without_matching_agent_says_which_one(client: httpx.AsyncClient):
    """执行方这边没有对应内核的智能体：说清楚要建哪个，别含糊。"""
    await ensure_local(client)
    created = await client.post("/api/devices/pairing-codes")
    code = created.json()["code"]
    token = (await client.post("/api/devices/pair", json={"code": code})).json()["token"]
    response = await client.post(
        "/api/devices/runs",
        json={"agent_type_id": "no-such-kernel", "prompt": "在吗"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "no-such-kernel" in detail, detail
    assert "智能体" in detail, detail


class FakeRemote:
    """一台假的远程设备：真的起 HTTP 服务，跑真的配对与转发。

    它模拟「另一台跑着 Coda 的机器」：``/info`` 说自己是 Coda、``/pair`` 换设备令牌、
    ``/runs`` 收下转发的一轮并把执行事件按 SSE 吐回来。
    """

    def __init__(self) -> None:
        from fastapi import FastAPI
        from fastapi.responses import StreamingResponse

        self.runs: list[dict[str, Any]] = []
        self.pair_codes: list[str] = []
        self._server = None

        api = FastAPI()

        @api.get("/api/devices/info")
        async def info():
            return {
                "app": "coda",
                "version": "9.9.9",
                "pairing_supported": True,
                "device": {
                    "id": "remote-1",
                    "name": "假远端",
                    "kind": "remote",
                    "platform": "linux",
                    "status": "online",
                    "capabilities": {"kernels": ["custom-cli"]},
                },
            }

        @api.post("/api/devices/pair")
        async def pair(payload: dict):
            self.pair_codes.append(payload.get("code", ""))
            return {
                "token": "dev_" + "a" * 64,
                "device": {
                    "id": "remote-1",
                    "name": "假远端",
                    "kind": "remote",
                    "platform": "linux",
                    "status": "online",
                    "capabilities": {"kernels": ["custom-cli"]},
                },
            }

        @api.post("/api/devices/runs")
        async def runs(payload: dict):
            self.runs.append(payload)

            async def events():
                yield 'event: message.delta\ndata: {"type": "message.delta", "text": "远端回复"}\n\n'
                yield (
                    'event: run.finished\n'
                    'data: {"type": "run.finished", "payload": {"status": "ok"}}\n\n'
                )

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
            # 服务跑在自己的线程里，用自己的事件循环。
            # 这里**不**走 ``Server.run()``：它会调 ``setup_event_loop()`` 去装 uvloop，
            # 那会把全局的事件循环策略换掉，顺手弄没了主线程当前的循环
            # （pytest-asyncio 随后就找不到循环了）。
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


async def test_remote_device_is_forwarded_and_replied(client: httpx.AsyncClient, fake_remote):
    """绑到远程设备后，这一轮被转发过去，事件原样接回来。"""
    remote, url = fake_remote
    await ensure_local(client)
    device = await register_remote(client, url)
    assert device["status"] == "online"
    assert remote.pair_codes == ["482913"], "配对码要带到对面"

    profile = await make_profile(client)
    conversation = (
        await client.post(
            "/api/conversations",
            json={"agent_profile_id": profile["id"], "device_id": device["id"]},
        )
    ).json()

    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages", json={"content": "在吗"}
    )
    assert response.status_code == 200, response.text
    events = await read_sse(response)
    texts = [e.get("text") for e in events if e.get("type") == "message.delta"]
    assert "远端回复" in texts, events

    # 请求确实发到了对面，且带的是这一轮的话。
    assert len(remote.runs) == 1
    assert remote.runs[0]["prompt"].startswith("在吗")
    assert remote.runs[0]["agent_type_id"] == "custom-cli"

    # 本地留了一份副本，界面上照常显示历史。
    detail = (await client.get(f"/api/conversations/{conversation['id']}")).json()
    assert [m["content"] for m in detail["messages"]] == ["在吗", "远端回复"]


async def test_remote_conversation_remembers_remote_session(client: httpx.AsyncClient, fake_remote):
    """远端那条对话的 id 要记下来：下一轮转发时带回去才能续上。"""
    remote, url = fake_remote
    await ensure_local(client)
    device = await register_remote(client, url)
    profile = await make_profile(client)
    conversation = (
        await client.post(
            "/api/conversations",
            json={"agent_profile_id": profile["id"], "device_id": device["id"]},
        )
    ).json()
    await client.post(f"/api/conversations/{conversation['id']}/messages", json={"content": "第一句"})

    async with SessionLocal() as session:
        row = await session.get(Conversation, conversation["id"])
        assert row is not None
        assert row.device_session_id == "remote-conv-1"


async def test_transfer_clears_remote_session(client: httpx.AsyncClient, fake_remote):
    """换设备后，远端那条对话的 id 作废（它属于另一台机器）。"""
    remote, url = fake_remote
    await ensure_local(client)
    device = await register_remote(client, url)
    profile = await make_profile(client)
    conversation = (
        await client.post(
            "/api/conversations",
            json={"agent_profile_id": profile["id"], "device_id": device["id"]},
        )
    ).json()
    await client.post(f"/api/conversations/{conversation['id']}/messages", json={"content": "第一句"})

    response = await client.post(
        f"/api/conversations/{conversation['id']}/device",
        json={"device_id": device_service.LOCAL_DEVICE_ID},
    )
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        row = await session.get(Conversation, conversation["id"])
        assert row is not None
        assert row.device_session_id is None
        assert row.device_id == device_service.LOCAL_DEVICE_ID


# --- 归属隔离 ---------------------------------------------------------------


@pytest_asyncio.fixture
async def member_client(monkeypatch):
    """开鉴权的多用户夹具：普通成员只能用自己的设备。"""
    monkeypatch.setattr(get_settings(), "auth_enabled", True)
    await reset_database()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _register(client: httpx.AsyncClient, username: str) -> dict:
    response = await client.post(
        "/api/auth/register", json={"username": username, "password": "pass-123456"}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_cannot_bind_another_users_device(member_client: httpx.AsyncClient):
    """别人的设备不能拿来开对话。"""
    await _register(member_client, "alice")
    await _register(member_client, "bob")
    async with SessionLocal() as session:
        device = Device(
            owner_id="alice",
            name="爱丽丝的机器",
            kind="remote",
            platform="linux",
            endpoint="http://127.0.0.1:9",
            status="online",
            last_seen_at=device_service._now(),
        )
        session.add(device)
        await session.commit()
        await session.refresh(device)
        device_id = device.id

    bob = await member_client.post(
        "/api/auth/login", json={"username": "bob", "password": "pass-123456"}
    )
    token = bob.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    # 鲍勃自己的智能体（跨用户引用智能体同样要拒绝）。
    created = await member_client.post(
        "/api/agents",
        json={
            "name": "鲍勃的智能体",
            "type_id": "custom-cli",
            "options": cli_options("sess-42"),
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    response = await member_client.post(
        "/api/conversations",
        json={"agent_profile_id": created.json()["id"], "device_id": device_id},
        headers=headers,
    )
    assert response.status_code == 409, response.text
    assert "设备" in response.json()["detail"]
