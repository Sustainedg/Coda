"""微信个人号（iLink Bot）适配器：扫码登录、长轮询收、sendmessage 发。

iLink 不是公开文档化的开放 API：以下端点与字段来自腾讯官方 npm 插件
``@tencent-weixin/openclaw-weixin``（MIT）及其开源复刻，是当前实现的事实而不是承诺；
协议将来变化只改这一个文件。平台硬限制（详见 docs/计划任务/weixin-ilink-im-plan.md）：

* 仅 1v1 私聊，不能进群；
* 必须先收到对方消息才有 ``context_token``，发送必须带上（会话级凭据，随 runtime 加密落库）；
* 会话会过期（``ret=-14``）：收——有本地游标就清空续拉；发——去 token 重试一次。
"""
from __future__ import annotations

import base64
import random
import time
from collections import deque
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..base import (
    Account,
    Adapter,
    AdapterError,
    ChatRef,
    ConnectionBase,
    Handlers,
    InboundFile,
    InboundMessage,
    OutboundMessage,
    QrPoll,
    QrStart,
    RuntimeState,
    Sender,
    int_or,
    json_body,
    reason_of,
    retry_delay,
    sleep,
)
from ..crypto import decrypt_aes128_ecb, parse_aes_key
from ..format import chunk_markdown, to_plain

ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
#: 协议版本收在常量里（不跟随 npm 包自动升级：私有协议没承诺过兼容）。
APP_ID = "bot"
CLIENT_VERSION = "131584"
#: 单条正文上限；超长回复由发送方按它切段。
TEXT_LIMIT = 2000
#: 媒体下载上限：超过就只回说明文本（与 Telegram 的 Bot API 上限同量级）。
MAX_MEDIA_BYTES = 20 * 1024 * 1024
#: 媒体下载超时（秒）。
MEDIA_TIMEOUT = 60.0
#: 长轮询超时（秒）；响应里的 ``longpolling_timeout_ms`` 可覆盖。
POLL_TIMEOUT = 35.0
#: typing_ticket 的缓存时长（秒）：官方插件按 24h 随机刷新，这里取整。
TYPING_TICKET_TTL = 24 * 3600
#: sendtyping 的 status：1 = 正在输入（协议没有明确的“停止”，指示会自己过期）。
TYPING_STATUS = 1

#: peers（每用户 context_token）只保留最近这么多个：runtime 是节流全量落库的 JSON，
#: 无上限增长会让库越来越肥；被淘汰的 peer 下次发消息会带来新 token，自愈无损耗。
PEER_LIMIT = 200
#: 已处理 message_id 的去重窗口：``-14`` 清游标续拉时服务端会重发旧消息。
SEEN_LIMIT = 64

#: 媒体下载 / 扫码重定向只认微信系域名：这张白名单同时挡「凭据被发往野地址」与 SSRF。
ALLOWED_HOST_SUFFIXES = (".weixin.qq.com", ".qq.com")
ALLOWED_HOSTS = ("weixin.qq.com", "qq.com")


def _host_allowed(host: str | None) -> bool:
    host = str(host or "").lower().rstrip(".")
    if not host:
        return False
    if host in ALLOWED_HOSTS:
        return True
    return any(host.endswith(suffix) for suffix in ALLOWED_HOST_SUFFIXES)


def _mkclient(**kwargs: Any) -> httpx.AsyncClient:
    """造一个 httpx 客户端；测试用 ``httpx.MockTransport`` 替换它，不连真实平台。"""
    return httpx.AsyncClient(**kwargs)


def _headers(token: str = "") -> dict[str, str]:
    headers = {
        "iLink-App-Id": APP_ID,
        "iLink-App-ClientVersion": CLIENT_VERSION,
        # 协议要求每次请求带一个随机的 UIN（base64 的十进制串），值本身不参与鉴权。
        "X-WECHAT-UIN": _random_uin(),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["AuthorizationType"] = "ilink_bot_token"
    return headers


def _random_uin() -> str:
    return base64.b64encode(str(random.getrandbits(32)).encode()).decode("ascii")


def _code_of(data: dict[str, Any]) -> int:
    """上游业务码：``ret`` / ``errcode`` 任一非 0 都算失败。"""
    for key in ("ret", "errcode"):
        try:
            value = int(data.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if value != 0:
            return value
    return 0


def _error_message(data: dict[str, Any], status: int | None = None) -> str:
    text = str(data.get("errmsg") or data.get("error") or "").strip()
    code = _code_of(data)
    if code == -14:
        return "微信会话已过期"
    if text:
        return f"微信返回 {code or status or ''}: {text}".replace("  ", " ")
    return f"微信返回 {status or code or '未知错误'}"


async def _request(
    client: httpx.AsyncClient,
    path: str,
    *,
    token: str = "",
    payload: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """一次 iLink 调用：网络异常统一转 ``AdapterError``，业务码非 0 同样报错。

    ``-14``（会话过期）不在这里抛——收发两条路径对它的处理不同，交给调用方。
    """
    try:
        response = await client.request(
            "POST" if payload is not None else "GET",
            path,
            json=payload,
            params=params,
            headers=_headers(token),
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise AdapterError(f"微信连接失败：{reason_of(exc)}") from None
    if response.status_code in (401, 403):
        raise AdapterError("微信拒绝了这份凭据，请重新扫码", permanent=True)
    data = json_body(response)
    if response.status_code >= 400:
        raise AdapterError(_error_message(data, response.status_code), permanent=True)
    code = _code_of(data)
    if code not in (0, -14):
        raise AdapterError(_error_message(data, response.status_code))
    return data


# --- 扫码登录 ---------------------------------------------------------------


class WeixinAdapter(Adapter):
    id = "weixin"
    runtime_secret = True

    async def qr_start(self) -> QrStart | None:
        async with _mkclient(timeout=httpx.Timeout(20.0, connect=15.0)) as client:
            data = await _request(
                client, f"{ILINK_BASE_URL}/ilink/bot/get_bot_qrcode",
                params={"bot_type": 3}, timeout=15.0,
            )
        content = str(data.get("qrcode_img_content") or "")
        qrcode = str(data.get("qrcode") or "")
        if not content or not qrcode:
            raise AdapterError("微信没有给出扫码二维码，请稍后再试")
        return QrStart(
            content=content,
            state={"qrcode": qrcode, "base_url": ILINK_BASE_URL},
            interval=2.0,
            expires_in=480.0,
        )

    async def qr_poll(self, state: dict[str, Any]) -> QrPoll:
        base_url = str(state.get("base_url") or ILINK_BASE_URL)
        async with _mkclient(timeout=httpx.Timeout(40.0, connect=15.0)) as client:
            data = await _request(
                client, f"{base_url}/ilink/bot/get_qrcode_status",
                params={"qrcode": str(state.get("qrcode") or "")}, timeout=35.0,
            )
        status = str(data.get("status") or "wait")
        if status == "scaned_but_redirect":
            # 手机确认后上游可能把我们引到另一个微信系 host；只认白名单内的域名。
            host = str(data.get("redirect_host") or "")
            if _host_allowed(host):
                state["base_url"] = f"https://{host}"
            return QrPoll(status="scaned")
        if status != "confirmed":
            return QrPoll(status=status)
        return QrPoll(
            status="confirmed",
            fields={
                "account_id": str(data.get("ilink_bot_id") or ""),
                "token": str(data.get("bot_token") or ""),
                "base_url": str(data.get("baseurl") or state.get("base_url") or ILINK_BASE_URL),
            },
            account=Account(id=str(data.get("ilink_bot_id") or ""), name="微信机器人"),
        )

    async def check(self, fields: dict[str, Any]) -> Account:
        """弱校验：iLink 没有 getMe 这类便宜的读身份接口，只能探测一次收消息。

        超时 / 网络错误视为可用（扫码流程本来就跳过这里）；明确被拒（-14 / 401 / 403）
        才报错。这条校验证明不了 token 有效，只能拦住明显填错的。
        """
        token = str(fields.get("token") or "").strip()
        account_id = str(fields.get("account_id") or "").strip()
        if not token or not account_id:
            raise AdapterError("请先填写 Bot Account ID 与 Bot Token")
        base_url = str(fields.get("base_url") or "").strip() or ILINK_BASE_URL
        if not _host_allowed(urlsplit(base_url).hostname):
            raise AdapterError("iLink 服务地址必须是微信（weixin.qq.com / qq.com）域名")
        async with _mkclient(timeout=httpx.Timeout(10.0, connect=4.0)) as client:
            try:
                data = await _request(
                    client, f"{base_url}/ilink/bot/getupdates",
                    token=token, payload={"get_updates_buf": ""}, timeout=4.0,
                )
            except AdapterError as exc:
                if exc.permanent:
                    raise
                return Account(id=account_id, name="微信机器人")  # 网络不通不否定凭据
        if _code_of(data) == -14:
            raise AdapterError("微信登录已失效，请重新扫码", permanent=True)
        return Account(id=account_id, name="微信机器人")

    async def connect(
        self,
        fields: dict[str, Any],
        handlers: Handlers,
        runtime: dict[str, Any] | None = None,
    ) -> ConnectionBase:
        return WeixinConnection(fields, handlers, runtime or {})


# --- 连接 -------------------------------------------------------------------


class WeixinConnection(ConnectionBase):
    def __init__(self, fields: dict[str, Any], handlers: Handlers, runtime: dict[str, Any]) -> None:
        super().__init__(handlers)
        self.token = str(fields.get("token") or "").strip()
        self.account_id = str(fields.get("account_id") or "").strip()
        base_url = str(fields.get("base_url") or "").strip() or ILINK_BASE_URL
        if not _host_allowed(urlsplit(base_url).hostname):
            raise AdapterError("iLink 服务地址必须是微信（weixin.qq.com / qq.com）域名")
        self.base_url = base_url
        self.state = RuntimeState(runtime)
        self.client = _mkclient(timeout=httpx.Timeout(45.0, connect=15.0))

    async def open(self, generation: int) -> None:
        self.status("ready", account=Account(id=self.account_id, name="微信机器人"))
        self.spawn(self._poll(generation))

    async def _poll(self, generation: int) -> None:
        attempt = 0
        while self.current(generation):
            try:
                data = await _request(
                    self.client, f"{self.base_url}/ilink/bot/getupdates",
                    token=self.token,
                    payload={"get_updates_buf": str(self.state.get().get("sync_buf") or "")},
                    timeout=POLL_TIMEOUT + 5.0,
                )
            except AdapterError as exc:
                if not self.current(generation):
                    return
                if exc.permanent:
                    self.status("error", str(exc))
                    return
                self.status("retrying", str(exc))
                await sleep(retry_delay(attempt))
                attempt += 1
                continue
            attempt = 0
            if _code_of(data) == -14:
                # 有本地状态说明只是会话过期，清空游标与 peers 续拉；
                # 没状态说明 token 真的失效了。
                local = self.state.get()
                if local.get("sync_buf") or local.get("peers"):
                    self.state.set(sync_buf="", peers={}, seen=[])
                    await sleep(1.0)  # 立即续拉也要让出事件循环
                    continue
                self.status("error", "微信登录已失效，请重新扫码")
                return
            try:
                await self._consume(data)
            except Exception as exc:  # noqa: BLE001 - 一批消息里的一条脏数据不拖垮读循环
                self.status("retrying", reason_of(exc))
                continue
            if self.current(generation):
                self.status("ready")
            # 没拿到消息就歇一秒：正常情况下服务端长轮询会阻塞 ~35 秒，这里只是
            # 给「空响应立即返回」的场景（如代理降级）兜底，避免热循环空转。
            if not (data.get("msgs") or []):
                await sleep(1.0)

    async def _consume(self, data: dict[str, Any]) -> None:
        buf = str(data.get("get_updates_buf") or "")
        if buf:
            self.state.set(sync_buf=buf)
        seen: deque[str] = deque(self.state.get().get("seen") or [], maxlen=SEEN_LIMIT)
        peers: dict[str, dict[str, Any]] = dict(self.state.get().get("peers") or {})
        changed = False
        for msg in data.get("msgs") or []:
            if not isinstance(msg, dict):
                continue
            if int_or(msg.get("message_type"), 0) != 1:
                continue
            sender_id = str(msg.get("from_user_id") or "")
            if not sender_id or sender_id == self.account_id:
                continue
            message_id = str(msg.get("message_id") or "")
            if message_id and message_id in seen:
                continue
            if message_id:
                seen.append(message_id)
            token = str(msg.get("context_token") or "")
            if token:
                peers[sender_id] = {"context_token": token, "last_seen": time.time()}
                if len(peers) > PEER_LIMIT:
                    for stale in sorted(peers, key=lambda k: peers[k].get("last_seen", 0))[
                        : len(peers) - PEER_LIMIT
                    ]:
                        peers.pop(stale, None)
            changed = True
            try:
                await self._dispatch(msg, sender_id)
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响后续消息
                self.status("retrying", reason_of(exc))
        if changed:
            self.state.set(peers=peers, seen=list(seen))

    async def _dispatch(self, msg: dict[str, Any], sender_id: str) -> None:
        text = ""
        images: list[InboundFile] = []
        files: list[InboundFile] = []
        notes: list[str] = []
        for item in msg.get("item_list") or []:
            if not isinstance(item, dict):
                continue
            kind = int_or(item.get("type"), 0)
            if kind == 1:
                text_item = item.get("text_item") or {}
                body = str(text_item.get("text") or "")
                ref = text_item.get("ref_msg") or {}
                title = str((ref or {}).get("title") or "")
                text = f"[引用: {title}] {body}".strip() if title else body
                continue
            if kind == 3:
                # 语音：上游已经做了 ASR，优先当正文；没有文本才留一句说明。
                voice_text = str((item.get("voice_item") or {}).get("text") or "")
                if voice_text and not text:
                    text = voice_text
                continue
            got = await self._fetch_media(kind, item)
            if isinstance(got, InboundFile):
                (images if kind == 2 else files).append(got)
            else:
                notes.append(got)
        if not text and not images and not files:
            text = " ".join(notes) if notes else "[收到一条媒体消息，请在微信里查看]"
        elif notes:
            text = "\n".join(part for part in [text, *notes] if part)
        await self.handlers.on_message(
            InboundMessage(
                chat=ChatRef(key=sender_id, kind="direct", title=sender_id),
                sender=Sender(id=sender_id),
                text=text,
                images=images,
                files=files,
                mentioned=True,  # 私聊不参与 @ 判定
                message_id=str(msg.get("message_id") or ""),
            )
        )

    async def _fetch_media(self, kind: int, item: dict[str, Any]) -> InboundFile | str:
        """下载一个媒体项并解密；失败返回一句给模型看的说明（不抛错，消息照样进智能体）。"""
        buckets = {
            2: ("image_item", "图片"),
            4: ("file_item", "文件"),
            5: ("video_item", "视频"),
        }
        bucket, label = buckets.get(kind, (None, "媒体"))
        payload = item.get(bucket) if bucket else None
        payload = payload if isinstance(payload, dict) else {}
        media = payload.get("media") if isinstance(payload.get("media"), dict) else payload
        name = str(
            payload.get("file_name") or media.get("file_name") or f"微信{label}"
        )
        full_url = str(media.get("full_url") or "")
        if full_url:
            url = full_url
        else:
            query = str(media.get("encrypt_query_param") or "")
            if not query:
                return f"[微信 {label} 无法下载：上游没有给出媒体地址，请告诉用户]"
            url = f"{CDN_BASE_URL}/{query}"
        if not _host_allowed(urlsplit(url).hostname):
            return f"[微信 {label} 无法下载：媒体地址不在微信域名内，已拒绝下载，请告诉用户]"
        aes_key = parse_aes_key(media.get("aes_key"))
        if not aes_key:
            return f"[微信 {label} 无法下载：上游没有给出可识别的解密密钥，请告诉用户]"
        try:
            async with _mkclient(timeout=httpx.Timeout(MEDIA_TIMEOUT, connect=15.0)) as client:
                response = await client.get(url, headers=_headers())
            if response.status_code >= 400:
                raise AdapterError(f"微信媒体服务返回 {response.status_code}")
            if int_or(response.headers.get("content-length"), 0) > MAX_MEDIA_BYTES:
                return f"[微信 {label} 无法下载：超过 20 MB 上限，请告诉用户]"
            if len(response.content) > MAX_MEDIA_BYTES:
                return f"[微信 {label} 无法下载：超过 20 MB 上限，请告诉用户]"
            plain = decrypt_aes128_ecb(response.content, aes_key)
            if not plain:
                raise AdapterError("解密后没有内容（密钥或数据可能已变化）")
        except (AdapterError, httpx.HTTPError) as exc:
            return f"[微信 {label} 无法下载：{reason_of(exc)}，请告诉用户]"
        return InboundFile(
            name=name,
            data=plain,
            media_type=_guess_media_type(kind, name),
        )

    async def typing(self, chat: ChatRef) -> None:
        """「正在输入」：先经 getconfig 拿 typing_ticket（按 peer 缓存 24h），再 sendtyping。

        全程尽力而为：拿不到 ticket（对方没发过消息、上游拒绝）或发送失败都静默返回，
        不影响正常收发。ticket 失效时清缓存，下一次节拍会重新取。
        """
        peer = (self.state.get().get("peers") or {}).get(chat.key) or {}
        context_token = str(peer.get("context_token") or "")
        if not context_token:
            return
        ticket = str(peer.get("typing_ticket") or "")
        cached_at = float(peer.get("ticket_at") or 0.0)
        if not ticket or time.time() - cached_at > TYPING_TICKET_TTL:
            try:
                data = await _request(
                    self.client, f"{self.base_url}/ilink/bot/getconfig",
                    token=self.token,
                    payload={"ilink_user_id": chat.key, "context_token": context_token},
                    timeout=10.0,
                )
            except AdapterError:
                return
            if _code_of(data) != 0:
                return
            ticket = str(data.get("typing_ticket") or "")
            if not ticket:
                return
            peers = dict(self.state.get().get("peers") or {})
            if chat.key in peers:
                peers[chat.key] = {**peers[chat.key], "typing_ticket": ticket, "ticket_at": time.time()}
                self.state.set(peers=peers)
        try:
            await _request(
                self.client, f"{self.base_url}/ilink/bot/sendtyping",
                token=self.token,
                payload={"ilink_user_id": chat.key, "typing_ticket": ticket, "status": TYPING_STATUS},
                timeout=10.0,
            )
        except AdapterError:
            # ticket 可能已被上游轮换：清掉缓存，下次节拍重新 getconfig。
            peers = dict(self.state.get().get("peers") or {})
            if chat.key in peers and peers[chat.key].get("typing_ticket") == ticket:
                peers[chat.key] = {k: v for k, v in peers[chat.key].items() if k not in ("typing_ticket", "ticket_at")}
                self.state.set(peers=peers)

    async def send(self, chat: ChatRef, message: OutboundMessage) -> None:
        peer = (self.state.get().get("peers") or {}).get(chat.key) or {}
        token = str(peer.get("context_token") or "")
        chunks = chunk_markdown(to_plain(message.text), TEXT_LIMIT)
        if not chunks:
            chunks = [""]
        for part in chunks:
            await self._send_once(chat.key, part, token)

    async def _send_once(self, to_user_id: str, text: str, context_token: str) -> None:
        payload: dict[str, Any] = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": f"coda-{to_user_id}-{time.time_ns()}",
                "message_type": 2,
                "message_state": 2,
                "context_token": context_token,
                "item_list": [{"type": 1, "text_item": {"text": text}}],
            }
        }
        data = await _request(
            self.client, f"{self.base_url}/ilink/bot/sendmessage",
            token=self.token, payload=payload, timeout=15.0,
        )
        code = _code_of(data)
        if code == 0:
            return
        if code in (-14, -2):
            # 会话失效：去掉 context_token 再试一次；仍失败就只能请对方先说话。
            payload["msg"]["context_token"] = ""
            retry = await _request(
                self.client, f"{self.base_url}/ilink/bot/sendmessage",
                token=self.token, payload=payload, timeout=15.0,
            )
            if _code_of(retry) == 0:
                return
        raise AdapterError(
            "这条消息没有发出去：微信会话已失效。"
            "请先在微信里给这个机器人发一条消息，再试一次。",
            permanent=True,
        )

    async def stop(self) -> None:
        await super().stop()
        await self.client.aclose()


def _guess_media_type(kind: int, name: str) -> str:
    """按扩展名粗猜 MIME；猜不出按类型给通用值（bridge 落盘主要用名字）。"""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    by_ext = {
        "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
        "gif": "image/gif", "webp": "image/webp",
        "mp4": "video/mp4", "mov": "video/quicktime",
        "pdf": "application/pdf", "txt": "text/plain",
        "doc": "application/msword",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "zip": "application/zip",
    }
    if ext in by_ext:
        return by_ext[ext]
    return {2: "image/jpeg", 5: "video/mp4"}.get(kind, "application/octet-stream")


__all__ = ["WeixinAdapter", "WeixinConnection", "_host_allowed"]
