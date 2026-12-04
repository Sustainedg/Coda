"""微信（iLink）适配器的测试：扫码状态机、收发、会话过期与弱校验。

不连真实平台：``httpx.MockTransport`` 替换 ``weixin._mkclient`` 造出的客户端，
上游响应全部用假数据。协议字段来自 docs/计划任务/weixin-ilink-im-plan.md §3。
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.im import service as im_service
from app.im.base import ChatRef, Handlers, OutboundMessage
from app.im.platforms import weixin as wx
from app.im.platforms.weixin import WeixinAdapter, WeixinConnection


@pytest.fixture(autouse=True)
async def _reset_im_manager():
    yield
    await im_service.manager().stop_all()
    im_service.manager().resume()


@pytest.fixture(autouse=True)
def _mock_transport(monkeypatch: pytest.MonkeyPatch):
    """每个用例都强制走 MockTransport：忘记装 handler 时请求直接失败，而不是打真网。"""
    monkeypatch.setattr(
        wx, "_mkclient", lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(500, text="no mock")),
            **kwargs,
        )
    )


def _mock(handler: Any) -> None:
    wx._mkclient = lambda **kwargs: httpx.AsyncClient(  # type: ignore[assignment]
        transport=httpx.MockTransport(handler), **kwargs
    )


def _ok(**data: Any) -> httpx.Response:
    return httpx.Response(200, json={"ret": 0, "errcode": 0, **data})


# --- 白名单 -----------------------------------------------------------------


def test_host_whitelist_covers_weixin_domains_and_rejects_the_rest():
    assert wx._host_allowed("weixin.qq.com")
    assert wx._host_allowed("novac2c.cdn.weixin.qq.com")
    assert wx._host_allowed("ilinkai.weixin.qq.com")
    assert wx._host_allowed("weixin.qq.com.evil.io") is False
    assert wx._host_allowed("127.0.0.1") is False
    assert wx._host_allowed("169.254.169.254") is False
    assert wx._host_allowed("") is False


# --- 扫码状态机 -------------------------------------------------------------


async def test_qr_start_returns_content_and_state():
    _mock(lambda request: _ok(qrcode="qr-123", qrcode_img_content="https://liteapp.weixin.qq.com/q/x"))
    started = await WeixinAdapter().qr_start()
    assert started is not None
    assert started.content == "https://liteapp.weixin.qq.com/q/x"
    assert started.state["qrcode"] == "qr-123"


async def test_qr_poll_walks_the_state_machine():
    states = iter(["wait", "scaned", "confirmed"])

    def handler(request: httpx.Request) -> httpx.Response:
        status = next(states)
        if status == "confirmed":
            return _ok(
                status="confirmed",
                ilink_bot_id="bot@im.bot",
                bot_token="tok",
                baseurl="https://ilinkai.weixin.qq.com",
            )
        return _ok(status=status)

    _mock(handler)
    adapter = WeixinAdapter()
    state = {"qrcode": "qr-1", "base_url": wx.ILINK_BASE_URL}
    assert (await adapter.qr_poll(state)).status == "wait"
    assert (await adapter.qr_poll(state)).status == "scaned"
    done = await adapter.qr_poll(state)
    assert done.status == "confirmed"
    assert done.fields == {
        "account_id": "bot@im.bot",
        "token": "tok",
        "base_url": "https://ilinkai.weixin.qq.com",
    }
    assert done.account is not None and done.account.id == "bot@im.bot"


async def test_qr_poll_redirect_only_accepts_weixin_hosts(monkeypatch: pytest.MonkeyPatch):
    _mock(lambda request: _ok(status="scaned_but_redirect", redirect_host="evil.example.com"))
    adapter = WeixinAdapter()
    state = {"qrcode": "qr-1", "base_url": wx.ILINK_BASE_URL}
    assert (await adapter.qr_poll(state)).status == "scaned"
    assert state["base_url"] == wx.ILINK_BASE_URL, "非法 host 不得改写 base_url"

    monkeypatch.setattr(
        wx, "_mkclient", lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: _ok(
                    status="scaned_but_redirect", redirect_host="ilinkai2.weixin.qq.com"
                )
            ),
            **kwargs,
        )
    )
    assert (await adapter.qr_poll(state)).status == "scaned"
    assert state["base_url"] == "https://ilinkai2.weixin.qq.com"


# --- 收消息 -----------------------------------------------------------------


collected: list[Any] = []


async def _collect(message: Any) -> None:
    collected.append(message)


def _make_connection() -> WeixinConnection:
    return WeixinConnection(
        {"account_id": "bot@im.bot", "token": "tok"},
        Handlers(on_message=_collect, on_action=_collect, on_status=lambda **kw: None),
        {},
    )


@pytest.fixture(autouse=True)
def _quiet_status(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(WeixinConnection, "status", lambda self, *a, **kw: None)


@pytest.fixture(autouse=True)
def _fresh_collected():
    collected.clear()
    yield


@pytest.fixture(autouse=True)
def _fresh_qr_store():
    from app.im import api as im_api

    im_api._qr_store.sessions.clear()
    yield


async def _consume(handle: WeixinConnection, data: dict[str, Any]) -> None:
    await handle._consume(data)


async def test_inbound_text_messages_become_inbound_messages():
    handle = _make_connection()
    await _consume(handle, {
        "get_updates_buf": "buf-2",
        "msgs": [
            {"message_id": 1, "from_user_id": "peer@im.wechat", "message_type": 1,
             "context_token": "ctx-1",
             "item_list": [{"type": 1, "text_item": {"text": "你好"}}]},
            {"message_id": 2, "from_user_id": "bot@im.bot", "message_type": 1,
             "item_list": [{"type": 1, "text_item": {"text": "自己"}}]},
            {"message_id": 3, "from_user_id": "x", "message_type": 2,
             "item_list": [{"type": 1, "text_item": {"text": "机器人发的"}}]},
        ],
    })
    assert len(collected) == 1
    message = collected[0]
    assert message.text == "你好"
    assert message.chat.key == "peer@im.wechat" and message.chat.kind == "direct"
    assert message.mentioned is True and message.message_id == "1"
    assert handle.state.get()["sync_buf"] == "buf-2"
    assert handle.state.get()["peers"]["peer@im.wechat"]["context_token"] == "ctx-1"

    # 重发同一条（-14 续拉会重放）：去重
    await _consume(handle, {"msgs": [
        {"message_id": 1, "from_user_id": "peer@im.wechat", "message_type": 1,
         "context_token": "ctx-1", "item_list": [{"type": 1, "text_item": {"text": "你好"}}]},
    ]})
    assert len(collected) == 1


async def test_voice_asr_text_is_used_as_body():
    handle = _make_connection()
    await _consume(handle, {"msgs": [{
        "message_id": 9,
        "from_user_id": "p@im.wechat",
        "message_type": 1,
        "item_list": [{"type": 3, "voice_item": {"text": "语音识别的文本"}}],
    }]})
    assert collected[0].text == "语音识别的文本"


async def test_non_text_items_degrade_to_a_note():
    handle = _make_connection()
    await _consume(handle, {"msgs": [{
        "message_id": 10,
        "from_user_id": "p@im.wechat",
        "message_type": 1,
        "item_list": [{"type": 2, "image_item": {"media": {}}}],
    }]})
    assert "图片" in collected[0].text


# --- 会话过期 ---------------------------------------------------------------


async def test_poll_expiry_with_local_state_resets_and_continues(monkeypatch: pytest.MonkeyPatch):
    state_box = {"code": -14}

    async def fake_request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        # 第一次 -14（触发清空续拉），之后一直空响应
        code, state_box["code"] = state_box["code"], 0
        return {"ret": code, "msgs": [], "get_updates_buf": ""}

    monkeypatch.setattr(wx, "_request", fake_request)
    handle = _make_connection()
    handle.state.set(sync_buf="buf", peers={"p": {"context_token": "c", "last_seen": 0}})
    task = handle.spawn(handle._poll(handle.generation))
    import asyncio

    await asyncio.sleep(0.05)
    await handle.stop()
    with suppress_cancelled(task):
        pass
    assert handle.state.get()["sync_buf"] == ""
    assert handle.state.get()["peers"] == {}


class suppress_cancelled:
    def __init__(self, task: Any) -> None:
        self.task = task

    def __enter__(self) -> "suppress_cancelled":
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.task is not None and not self.task.cancelled():
            self.task.cancel()


async def test_send_retries_once_without_context_token_on_expiry(monkeypatch: pytest.MonkeyPatch):
    tokens: list[str] = []
    to_user: list[str] = []

    async def fake_request(client: Any, path: str, **kwargs: Any) -> dict[str, Any]:
        # payload 会被原地改（去 token 重试），按调用时刻记快照
        tokens.append(str(kwargs["payload"]["msg"]["context_token"]))
        to_user.append(str(kwargs["payload"]["msg"]["to_user_id"]))
        return {"ret": -14} if len(tokens) == 1 else {"ret": 0}

    monkeypatch.setattr(wx, "_request", fake_request)
    handle = _make_connection()
    handle.state.set(peers={"p@im.wechat": {"context_token": "ctx", "last_seen": 0}})
    await handle.send(ChatRef(key="p@im.wechat"), OutboundMessage(text="回复"))
    assert len(tokens) == 2
    assert tokens == ["ctx", ""]
    assert to_user == ["p@im.wechat", "p@im.wechat"]


async def test_send_fails_permanently_when_retry_also_expires(monkeypatch: pytest.MonkeyPatch):
    async def fake_request(client: Any, path: str, **kwargs: Any) -> dict[str, Any]:
        return {"ret": -14}

    monkeypatch.setattr(wx, "_request", fake_request)
    handle = _make_connection()
    handle.state.set(peers={"p@im.wechat": {"context_token": "ctx", "last_seen": 0}})
    with pytest.raises(wx.AdapterError) as exc_info:
        await handle.send(ChatRef(key="p@im.wechat"), OutboundMessage(text="回复"))
    assert exc_info.value.permanent
    assert "发一条消息" in str(exc_info.value)


async def test_long_replies_are_chunked(monkeypatch: pytest.MonkeyPatch):
    texts: list[str] = []

    async def fake_request(client: Any, path: str, **kwargs: Any) -> dict[str, Any]:
        texts.append(kwargs["payload"]["msg"]["item_list"][0]["text_item"]["text"])
        return {"ret": 0}

    monkeypatch.setattr(wx, "_request", fake_request)
    handle = _make_connection()
    handle.state.set(peers={"p": {"context_token": "ctx", "last_seen": 0}})
    body = "字" * 4500
    await handle.send(ChatRef(key="p"), OutboundMessage(text=body))
    assert len(texts) == 3
    assert all(len(item) <= wx.TEXT_LIMIT for item in texts)
    assert "".join(texts) == body


async def test_peers_are_capped_to_the_recent_window():
    handle = _make_connection()
    peers = {
        f"peer-{i}@im.wechat": {"context_token": f"c{i}", "last_seen": i}
        for i in range(wx.PEER_LIMIT + 50)
    }
    handle.state.set(peers=peers)
    await _consume(handle, {"msgs": [{
        "message_id": 77,
        "from_user_id": "new@im.wechat",
        "message_type": 1,
        "context_token": "ctx-new",
        "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
    }]})
    after = handle.state.get()["peers"]
    assert len(after) <= wx.PEER_LIMIT
    assert after["new@im.wechat"]["context_token"] == "ctx-new"


# --- 阶段 3：typing「正在输入」 ----------------------------------------------


async def test_typing_fetches_ticket_then_sends(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_request(client: Any, path: str, **kwargs: Any) -> dict[str, Any]:
        payload = kwargs["payload"]
        calls.append((path.rsplit("/", 1)[-1], payload))
        if "getconfig" in path:
            return {"ret": 0, "typing_ticket": "ticket-1"}
        return {"ret": 0}

    monkeypatch.setattr(wx, "_request", fake_request)
    handle = _make_connection()
    handle.state.set(peers={"p@im.wechat": {"context_token": "ctx", "last_seen": 0}})
    await handle.typing(ChatRef(key="p@im.wechat"))
    assert [name for name, _ in calls] == ["getconfig", "sendtyping"]
    assert calls[0][1] == {"ilink_user_id": "p@im.wechat", "context_token": "ctx"}
    assert calls[1][1]["typing_ticket"] == "ticket-1"
    assert calls[1][1]["status"] == wx.TYPING_STATUS
    peer = handle.state.get()["peers"]["p@im.wechat"]
    assert peer["typing_ticket"] == "ticket-1" and peer["ticket_at"] > 0


async def test_typing_reuses_cached_ticket(monkeypatch: pytest.MonkeyPatch):
    paths: list[str] = []

    async def fake_request(client: Any, path: str, **kwargs: Any) -> dict[str, Any]:
        paths.append(path.rsplit("/", 1)[-1])
        return {"ret": 0, "typing_ticket": "ticket-x"} if "getconfig" in path else {"ret": 0}

    monkeypatch.setattr(wx, "_request", fake_request)
    handle = _make_connection()
    handle.state.set(peers={"p": {"context_token": "c", "last_seen": 0}})
    await handle.typing(ChatRef(key="p"))
    await handle.typing(ChatRef(key="p"))
    assert paths == ["getconfig", "sendtyping", "sendtyping"]


async def test_typing_without_context_token_is_a_no_op():
    _mock(lambda request: pytest.fail("没有 context_token 不应发起任何请求"))
    handle = _make_connection()
    await handle.typing(ChatRef(key="stranger"))  # 不抛错即通过


async def test_typing_failure_clears_cached_ticket(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    async def fake_request(client: Any, path: str, **kwargs: Any) -> dict[str, Any]:
        name = path.rsplit("/", 1)[-1]
        calls.append(name)
        if name == "getconfig":
            return {"ret": 0, "typing_ticket": "stale"}
        raise wx.AdapterError("微信返回 -2: ticket 失效")

    monkeypatch.setattr(wx, "_request", fake_request)
    handle = _make_connection()
    handle.state.set(peers={"p": {"context_token": "c", "last_seen": 0}})
    await handle.typing(ChatRef(key="p"))
    peer = handle.state.get()["peers"]["p"]
    assert "typing_ticket" not in peer
    # 下一次节拍会重新 getconfig
    await handle.typing(ChatRef(key="p"))
    assert calls == ["getconfig", "sendtyping", "getconfig", "sendtyping"]


async def test_typing_swallows_getconfig_errors(monkeypatch: pytest.MonkeyPatch):
    async def fake_request(client: Any, path: str, **kwargs: Any) -> dict[str, Any]:
        raise wx.AdapterError("微信连接失败：超时")

    monkeypatch.setattr(wx, "_request", fake_request)
    handle = _make_connection()
    handle.state.set(peers={"p": {"context_token": "c", "last_seen": 0}})
    await handle.typing(ChatRef(key="p"))  # 不抛错即通过


# --- check 的弱校验 ---------------------------------------------------------


async def test_check_rejects_non_weixin_base_urls():
    with pytest.raises(wx.AdapterError):
        await WeixinAdapter().check(
            {"account_id": "bot@im.bot", "token": "t", "base_url": "https://evil.example.com"}
        )


async def test_check_treats_network_errors_as_available(monkeypatch: pytest.MonkeyPatch):
    async def fake_request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise wx.AdapterError("微信连接失败：超时")

    monkeypatch.setattr(wx, "_request", fake_request)
    account = await WeixinAdapter().check({"account_id": "bot@im.bot", "token": "t"})
    assert account.id == "bot@im.bot"


async def test_check_reports_expired_login(monkeypatch: pytest.MonkeyPatch):
    async def fake_request(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"ret": -14}

    monkeypatch.setattr(wx, "_request", fake_request)
    with pytest.raises(wx.AdapterError) as exc_info:
        await WeixinAdapter().check({"account_id": "bot@im.bot", "token": "t"})
    assert exc_info.value.permanent


# --- runtime_secret 的存储形状 -----------------------------------------------


def test_runtime_state_roundtrips_through_the_enc_shape():
    from app.im.service import _runtime_state
    from app.security import encrypt

    class SecretAdapter:
        runtime_secret = True

    class PlainAdapter:
        runtime_secret = False

    row = type("Row", (), {})()
    row.runtime = {"enc": encrypt(json.dumps({"sync_buf": "b", "peers": {"x": 1}}))}
    assert _runtime_state(SecretAdapter(), row) == {"sync_buf": "b", "peers": {"x": 1}}

    # 老数据（明文、无 enc 键）原样使用
    row.runtime = {"sync_buf": "old"}
    assert _runtime_state(SecretAdapter(), row) == {"sync_buf": "old"}

    # 密文坏了：按空状态继续，不抛错
    row.runtime = {"enc": "not-valid-cipher"}
    assert _runtime_state(SecretAdapter(), row) == {}

    # enc 只按形状解密：与适配器声明互相独立
    row.runtime = {"enc": encrypt("{}")}
    assert _runtime_state(PlainAdapter(), row) == {}


# --- 扫码会话接口 -----------------------------------------------------------


async def test_qr_session_end_to_end(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """扫码 → 确认 → 自动建连，token 加密落库、接口只回字段名。"""
    from helpers import make_agent

    agent = await make_agent(client)
    statuses = iter(["wait", "confirmed"])

    def handler(request: httpx.Request) -> httpx.Response:
        if "get_bot_qrcode" in str(request.url):
            return _ok(qrcode="qr-9", qrcode_img_content="https://liteapp.weixin.qq.com/q/9")
        status = next(statuses)
        if status == "confirmed":
            return _ok(
                status="confirmed", ilink_bot_id="bot@im.bot", bot_token="tok-plain",
                baseurl="https://ilinkai.weixin.qq.com",
            )
        return _ok(status=status)

    _mock(handler)

    real_request = wx._request

    async def quiet_updates(client: Any, path: str, **kwargs: Any) -> dict[str, Any]:
        # 只安静收消息路径；扫码接口仍走 MockTransport 的 handler
        if "getupdates" in path:
            return {"ret": 0, "msgs": [], "get_updates_buf": ""}
        return await real_request(client, path, **kwargs)

    monkeypatch.setattr(wx, "_request", quiet_updates)

    started = await client.post(
        "/api/im/qr/sessions",
        json={"platform": "weixin", "agent_profile_id": agent["id"]},
    )
    assert started.status_code == 201, started.text
    body = started.json()
    assert body["session"].startswith("qrs_")
    assert body["image"].startswith("data:image/png;base64,")

    polled = await client.get(f"/api/im/qr/sessions/{body['session']}")
    assert polled.status_code == 200 and polled.json()["status"] == "wait"

    done = await client.get(f"/api/im/qr/sessions/{body['session']}")
    assert done.status_code == 200 and done.json()["status"] == "confirmed"
    connection = done.json()["connection"]
    assert connection["account_id"] == "bot@im.bot"
    assert "tok-plain" not in json.dumps(done.json())
    assert connection["secret_fields"] == ["token"]

    # 会话用完即焚
    again = await client.get(f"/api/im/qr/sessions/{body['session']}")
    assert again.status_code == 404

    # 收尾删连接：不留一条会真去连上游的启用连接给后面的测试文件
    removed = await client.delete(f"/api/im/connections/{connection['id']}")
    assert removed.status_code == 204


async def test_qr_sessions_are_limited_per_user(client: httpx.AsyncClient):
    from helpers import make_agent

    agent = await make_agent(client)

    def handler(request: httpx.Request) -> httpx.Response:
        return _ok(qrcode="qr", qrcode_img_content="https://liteapp.weixin.qq.com/q/1")

    _mock(handler)
    for _ in range(3):
        response = await client.post(
            "/api/im/qr/sessions",
            json={"platform": "weixin", "agent_profile_id": agent["id"]},
        )
        assert response.status_code == 201
    fourth = await client.post(
        "/api/im/qr/sessions",
        json={"platform": "weixin", "agent_profile_id": agent["id"]},
    )
    assert fourth.status_code == 429


async def test_qr_session_rejects_strangers_and_bad_platforms(client: httpx.AsyncClient):
    from helpers import make_agent

    agent = await make_agent(client)

    def handler(request: httpx.Request) -> httpx.Response:
        return _ok(qrcode="qr", qrcode_img_content="https://liteapp.weixin.qq.com/q/1")

    _mock(handler)
    started = await client.post(
        "/api/im/qr/sessions",
        json={"platform": "weixin", "agent_profile_id": agent["id"]},
    )
    assert started.status_code == 201
    unknown = await client.get("/api/im/qr/sessions/qrs_missing")
    assert unknown.status_code == 404
    bad = await client.post(
        "/api/im/qr/sessions",
        json={"platform": "no-such-platform", "agent_profile_id": agent["id"]},
    )
    assert bad.status_code == 422


# --- 阶段 2：媒体入站 ---------------------------------------------------------


def _aes_key_b64_raw() -> str:
    import base64 as _b64

    return _b64.b64encode(b"0123456789abcdef").decode()


def _encrypt_ecb(plain: bytes, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    pad = 16 - len(plain) % 16
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(plain + bytes([pad]) * pad) + encryptor.finalize()


def test_parse_aes_key_accepts_both_encodings():
    import base64 as _b64

    assert wx.parse_aes_key(_b64.b64encode(b"0123456789abcdef").decode()) == b"0123456789abcdef"
    assert wx.parse_aes_key(_b64.b64encode(b"30313233343536373839616263646566").decode()) == (
        b"0123456789abcdef"
    )
    assert wx.parse_aes_key("not-a-key") == b""


def test_decrypt_aes128_ecb_known_vector():
    key = b"0123456789abcdef"
    encrypted = _encrypt_ecb("你好微信".encode(), key)
    assert wx.decrypt_aes128_ecb(encrypted, key) == "你好微信".encode()
    # 错误密钥：解不出合法填充也不崩（内容可能乱，但不抛）
    assert wx.decrypt_aes128_ecb(encrypted, b"fedcba9876543210")  # type: ignore[func-returns-value]


async def test_inbound_image_is_downloaded_and_decrypted():
    collected.clear()
    key = b"0123456789abcdef"
    png = _encrypt_ecb(b"\x89PNG-fake-bytes", key)

    def handler(request: httpx.Request) -> httpx.Response:
        assert "novac2c.cdn.weixin.qq.com" in str(request.url)
        return httpx.Response(200, content=png)

    _mock(handler)
    handle = _make_connection()
    await _consume(handle, {"msgs": [{
        "message_id": 20,
        "from_user_id": "p@im.wechat",
        "message_type": 1,
        "item_list": [{"type": 2, "image_item": {"media": {
            "encrypt_query_param": "abc123", "aes_key": _aes_key_b64_raw(),
        }}}],
    }]})
    assert len(collected) == 1
    message = collected[0]
    assert message.images and message.images[0].data == b"\x89PNG-fake-bytes"
    assert message.images[0].media_type == "image/jpeg"
    assert not message.files


async def test_inbound_file_uses_full_url_and_file_name():
    collected.clear()
    key = b"0123456789abcdef"
    blob = _encrypt_ecb(b"PDF-CONTENT", key)

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://novac2c.cdn.weixin.qq.com/c2c/fulltoken"
        return httpx.Response(200, content=blob)

    _mock(handler)
    handle = _make_connection()
    await _consume(handle, {"msgs": [{
        "message_id": 21,
        "from_user_id": "p@im.wechat",
        "message_type": 1,
        "item_list": [{"type": 4, "file_item": {
            "file_name": "报告.pdf",
            "media": {"full_url": "https://novac2c.cdn.weixin.qq.com/c2c/fulltoken",
                      "aes_key": _aes_key_b64_raw()},
        }}],
    }]})
    message = collected[0]
    assert message.files[0].name == "报告.pdf"
    assert message.files[0].data == b"PDF-CONTENT"
    assert message.files[0].media_type == "application/pdf"


async def test_media_with_evil_host_is_rejected_without_download():
    collected.clear()
    _mock(lambda request: pytest.fail("非法 host 不应发起下载"))
    handle = _make_connection()
    await _consume(handle, {"msgs": [{
        "message_id": 22,
        "from_user_id": "p@im.wechat",
        "message_type": 1,
        "item_list": [{"type": 2, "image_item": {"media": {
            "full_url": "https://weixin.qq.com.evil.io/steal",
            "aes_key": _aes_key_b64_raw(),
        }}}],
    }]})
    message = collected[0]
    assert not message.images
    assert "无法下载" in message.text and "拒绝" in message.text


async def test_media_download_failure_degrades_to_a_note():
    collected.clear()
    _mock(lambda request: httpx.Response(500, text="boom"))
    handle = _make_connection()
    await _consume(handle, {"msgs": [{
        "message_id": 23,
        "from_user_id": "p@im.wechat",
        "message_type": 1,
        "item_list": [{"type": 2, "image_item": {"media": {
            "encrypt_query_param": "q", "aes_key": _aes_key_b64_raw(),
        }}}],
    }]})
    message = collected[0]
    assert not message.images
    assert "无法下载" in message.text


async def test_text_and_image_together_arrive_as_one_message():
    collected.clear()
    key = b"0123456789abcdef"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_encrypt_ecb(b"IMG", key))

    _mock(handler)
    handle = _make_connection()
    await _consume(handle, {"msgs": [{
        "message_id": 24,
        "from_user_id": "p@im.wechat",
        "message_type": 1,
        "item_list": [
            {"type": 1, "text_item": {"text": "看看这张"}},
            {"type": 2, "image_item": {"media": {
                "encrypt_query_param": "q", "aes_key": _aes_key_b64_raw(),
            }}},
        ],
    }]})
    message = collected[0]
    assert message.text == "看看这张"
    assert message.images[0].data == b"IMG"
