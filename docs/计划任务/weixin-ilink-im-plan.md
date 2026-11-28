# 微信个人号（iLink Bot）接入 IM 域方案

> 状态：**待开工**。方案已评审，§13 五项决策已拍板，按 §9 的阶段推进；落地后按
> `docs/README.md` 的维护约定改写进 `docs/功能文档/im.md`，不在本目录留痕。
> 相关文档：`AGENTS.md` §2（分层）、§4.9（接入新 IM 平台）；`docs/功能文档/im.md`（现有 IM 行为）；
> `docs/架构/architecture.md`（IM 表结构与运行域交界）。

---

## 0. 一句话结论

在现有 IM 域补上**一个平台适配器 + 一套框架级扫码登录通道**：

- 适配器 `backend/app/im/platforms/weixin.py` 负责 iLink 协议的全部细节（扫码、长轮询、发送、媒体解密）；
- 扫码登录做成**平台无关的通用能力**（`base.py` 声明 + `im/onboarding.py` 管会话 + 两个 REST 接口），
  `im/` 框架层不出现任何 `"weixin"` 字面量，不破坏 `test_im_architecture.py` 的分层守卫；
- 复用现有的长轮询骨架、`RuntimeState`、配对（`ImPeer`）与 `bridge.py`，**不新增数据表、不新增依赖、
  不改对话域**。

协议与风险全部锁在一个叶子文件里；iLink 将来改字段，只动这一个文件。

---

## 1. 需求与边界

### 1.1 目标

1. 在「智能体 → 设定 → IM」里可以添加微信连接；
2. 用**微信扫码**完成登录，不需要用户手动抄 `account_id` / `token`；
3. 微信里给机器人发消息，消息进入绑定的智能体；智能体的回复发回同一个微信私聊；
4. 陌生微信账号第一次发消息时走现有的配对流程（pending → 用户在控制台允许）；
5. 支持入站图片、文件、视频，以及语音消息的 ASR 文本（语音按文本交给智能体）。

### 1.2 非目标

- 微信群：iLink bot **无法加入微信群**，不做；
- 主动推送：没有 `context_token` 就不能给陌生用户发消息，不做"定时任务推微信"；
- 公众号 / 服务号 / 企业微信：已有独立平台或不属于本方案；
- 多开/账号池：**不存在这个需求**。iLink 必须先收消息才能回（L2）、仅 1v1 私聊（L1），
  没有「批量出站触达」可扩；真实需求只是每个智能体连各自的微信号（多次扫码 → 多条连接），
  现有模型天然满足；
- 流式回复、卡片按钮：iLink 当前协议与现有 IM 运行链路都不支持。

### 1.3 平台硬限制（设计必须接受）

| # | 限制 | 设计落点 |
| --- | --- | --- |
| L1 | 仅 1v1 私聊，不能进群 | `Platform(groups=False)`；适配器只产生 `kind="direct"` |
| L2 | 必须先收到对方消息才有 `context_token` | 入站时把 `context_token` 记进 `RuntimeState.peers`；发送时必须带上 |
| L3 | 会话会过期（`ret=-14`） | 收：有游标就重置状态续拉；发：去 token 重试一次，仍失败则明确报错 |
| L4 | 不是公开文档化的开放 API | 协议只出现在 `platforms/weixin.py`；文档标注"字段可能变化" |
| L5 | `bot_type=3` 可能有准入/风控 | 扫码失败时把上游 `ret` / `errmsg` 原样展示；不猜测原因 |

---

## 2. 现状核对

### 2.1 项目里已经预留了坑位

`backend/app/im/base.py` 的 `PLATFORMS` 末尾：

```python
Platform(
    id="weixin",
    name="微信",
    icon="/icons/im/weixin.webp",
    available=False,
    note="微信个人号（iLink 扫码）暂未支持；企业场景请用企业微信。",
    groups=False,
    buttons=False,
),
```

- 图标 `frontend/public/icons/im/weixin.webp` 已存在；
- `backend/tests/test_im_architecture.py` 的
  `test_platform_metadata_is_localised_and_complete` 已经为它留了
  `platform.fields or platform.id == "weixin"` 的豁免（允许它暂时没有静态字段）；
- `backend/tests/test_im.py` 目前断言 `items["weixin"]["available"] is False`，落地时要改。

### 2.2 现有机制与 iLink 需求的对应关系

| iLink 需要的能力 | 现有机制 | 结论 |
| --- | --- | --- |
| 客户端主动往外连、长轮询 | `ConnectionBase.open()` + `spawn()`（Telegram 已这么做） | 直接复用 |
| 断点游标 `get_updates_buf` | `RuntimeState` → 节流落库到 `im_connections.runtime` | 直接复用 |
| 每用户 `context_token` | 同上，存 `runtime.peers` | 直接复用 |
| 只回来源聊天 | `bridge.py` 的 `ReplySink` | 直接复用 |
| 陌生人配对 | `ImPeer` + `ConnectionManager.handle_message` | 直接复用 |
| 图片/文件入站 | `InboundFile` + `bridge` 落 `attachments/` | 直接复用 |
| 凭据加密 | `app/security.encrypt` / `runtime_fields()` | 直接复用 |
| 平台适配器叶子化 | `platforms/*.py` 只依赖 `base` / `format` / `crypto` + 标准库 + `httpx` | 遵守 |
| 扫码登录 | 无 | **本方案新增** |

### 2.3 实测记录（2026-11-28，从本机发起）

```text
GET https://ilinkai.weixin.qq.com/ilink/bot/get_bot_qrcode?bot_type=3
Headers: iLink-App-Id: bot, iLink-App-ClientVersion: 131584
→ 200 {"qrcode":"25e2...","qrcode_img_content":"https://liteapp.weixin.qq.com/q/...","ret":0}

GET https://ilinkai.weixin.qq.com/ilink/bot/get_qrcode_status?qrcode=...
→ 200 {"ret":0,"status":"wait"}
```

结论：网络可达、二维码可下发、状态轮询正常。**可行性已由实测确认**，不是纸面推演。

---

## 3. 协议基线

> 以下字段来自腾讯官方 npm 插件 `@tencent-weixin/openclaw-weixin`（MIT）及其开源复刻
> （Python `zongrongjin/weixin-ilink`、Go `dobest1024/go-weixin-ilink`）。
> 这是当前实现的事实，不是公开文档里的承诺；升级协议只改适配器。

### 3.1 公共约定

| 项 | 值 |
| --- | --- |
| Base URL | `https://ilinkai.weixin.qq.com` |
| CDN | `https://novac2c.cdn.weixin.qq.com/c2c`（下载可用 `full_url` 时优先用 `full_url`） |
| `iLink-App-Id` | `bot` |
| `iLink-App-ClientVersion` | `131584`（即 2.2.0；与实测可用值一致） |
| `base_info.channel_version` | `2.2.0` |
| 鉴权头 | `Authorization: Bearer <bot_token>`、`AuthorizationType: ilink_bot_token` |
| `X-WECHAT-UIN` | `base64(str(random_uint32))`，每次请求随机 |
| 长轮询超时 | 约 35 秒（响应里的 `longpolling_timeout_ms` 可覆盖） |

### 3.2 端点

| 用途 | 方法 | 路径 | 关键字段 |
| --- | --- | --- | --- |
| 取二维码 | GET | `/ilink/bot/get_bot_qrcode?bot_type=3` | 返回 `qrcode`、`qrcode_img_content` |
| 轮询扫码 | GET | `/ilink/bot/get_qrcode_status?qrcode=` | `status`：`wait` / `scaned` / `scaned_but_redirect` / `expired` / `confirmed` |
| 收消息 | POST | `/ilink/bot/getupdates` | 请求 `{get_updates_buf}`；响应 `{msgs, get_updates_buf, longpolling_timeout_ms, ret, errcode}` |
| 发消息 | POST | `/ilink/bot/sendmessage` | 请求 `{msg:{...}}` |
| 输入状态 | POST | `/ilink/bot/getconfig` → `/ilink/bot/sendtyping` | 先拿 `typing_ticket` |
| 媒体上传 | POST | `/ilink/bot/getuploadurl` + CDN `/upload` | AES-128-ECB 加密后上传 |

### 3.3 扫码状态机

```text
get_bot_qrcode
      │ qrcode / qrcode_img_content(URL)
      ▼
   wait ──扫码──▶ scaned ──手机确认──▶ confirmed
      │               │
      │               └─ scaned_but_redirect：换 redirect_host 继续轮询
      └─ expired：重新取二维码
```

`confirmed` 返回：

```json
{
  "status": "confirmed",
  "ilink_bot_id": "xxx@im.bot",
  "bot_token": "...",
  "baseurl": "https://ilinkai.weixin.qq.com",
  "ilink_user_id": "xxx@im.wechat"
}
```

- `qrcode_img_content` 是**一个 URL**，不是图片；用户扫的是"编码了这个 URL 的二维码"。
  服务端用 `segno` 把它渲染成 PNG（`data:image/png;base64,...`）交给前端，前端不需要 QR 库。
- `scaned_but_redirect` 的 `redirect_host` 只允许 `weixin.qq.com` 及其子域（防止被引到野地址），
  校验通过后把后续轮询的 base URL 换过去。
- **媒体下载地址同样只认微信系域名**：`full_url` / CDN 地址只允许
  `weixin.qq.com`、`qq.com` 及其子域（`novac2c.cdn.weixin.qq.com` 自然命中），并拒绝
  环回 / 内网 / 链路本地地址（`127.0.0.1`、`10.x`、`169.254.169.254` 云元数据等）。
  这个校验与 `redirect_host` 白名单是同一张表、同一个函数——只做重定向校验而放任
  媒体地址，等于门上了锁窗户开着。

### 3.4 入站消息

`getupdates` 响应里的 `msgs` 是数组。单条消息的关键字段：

```json
{
  "message_id": 123456789,
  "from_user_id": "peer@im.wechat",
  "message_type": 1,
  "message_state": 2,
  "context_token": "...",
  "item_list": [
    {"type": 1, "text_item": {"text": "你好"}}
  ]
}
```

- `message_type`：`1` = 用户，`2` = 机器人。只处理 `1`，并跳过 `from_user_id == account_id`；
- `item_list[].type`：`1` 文本、`2` 图片、`3` 语音、`4` 文件、`5` 视频；
- 语音消息的 `voice_item.text` 是服务端 ASR 文本，优先当正文；
- 引用消息的 `text_item.ref_msg.title` 可拼成 `[引用: ...]` 前缀；
- 媒体项在 `image_item` / `video_item` / `file_item` / `voice_item` 的 `media` 里，
  带 `encrypt_query_param`、`aes_key`（有时是 `full_url`）。

### 3.5 出站消息

```json
{
  "msg": {
    "from_user_id": "",
    "to_user_id": "peer@im.wechat",
    "client_id": "coda-<uuid>",
    "message_type": 2,
    "message_state": 2,
    "context_token": "...",
    "item_list": [
      {"type": 1, "text_item": {"text": "回复正文"}}
    ]
  }
}
```

- `context_token` 必填（否则无法路由回会话）；缺失时只能尝试不带 token 发送；
- `to_user_id` 用入站消息的 `from_user_id`；
- 单条正文建议 ≤ 2000 字（本项目统一用 `chunk_markdown` 切分）。

### 3.6 错误语义

| 返回值 | 含义 | 处理 |
| --- | --- | --- |
| `ret == 0 && errcode == 0` | 成功 | — |
| `ret == -14`（或 `errcode == -14`） | 会话过期 | 收：有本地状态就清空游标/peers 重来；无状态则判凭据失效；发：去 token 重试一次 |
| `ret == -2` 且 `errmsg == "unknown error"` | 发送时上下文失效 | 按 `-14` 同样处理 |
| HTTP 401 / 403 | 凭据被拒 | 永久失败，提示重新扫码 |
| 其它 4xx | 请求不合法 | 永久失败，展示上游 `errmsg` |
| 超时 / 5xx / 网络错误 | 暂时失败 | 交给 `ConnectionBase.retry()` 的退避序列 |

---

## 4. 总体设计

### 4.1 分层落点

```text
frontend/src/components/AgentImSettings.tsx   扫码面板（桌面 / 移动共用）
        │ REST
        ▼
backend/app/im/api.py                         两个二维码会话接口 + 建连接
backend/app/im/onboarding.py                  ★ 通用扫码会话表（内存 + TTL）
backend/app/im/qr.py                          segno：任意字符串 → PNG data URL
backend/app/im/service.py                     连接管理、RuntimeState 落库（仅小幅改）
backend/app/im/base.py                        平台元数据 + QrStart/QrPoll 契约
backend/app/im/platforms/weixin.py            ★ iLink 协议全部实现（叶子）
backend/app/im/crypto.py                      AES-128-ECB 解密（媒体）
```

约束：

- `im/onboarding.py`、`im/api.py`、`im/service.py` 里**不得出现 `"weixin"`**；
  平台 id 只允许出现在 `base.py`（元数据）和 `platforms/weixin.py`（适配器）。
- `platforms/weixin.py` 只允许 `from ..base import ...`、`from ..format import ...`、
  `from ..crypto import ...`、标准库、`httpx`；不得 import `app.api.*` / `app.runtime.*` / `app.db` / `app.models`。
- 二维码渲染放在 `im/qr.py`，不放进适配器，避免给适配器增加第三方依赖。

### 4.2 通用扫码能力（`base.py`）

#### 4.2.1 元数据扩展

```python
@dataclass(slots=True)
class PlatformField:
    key: str
    label: str
    secret: bool = False
    hint: str | None = None
    options: list[tuple[str, str]] = field(default_factory=list)
    #: 没有默认值时必须填写；可选字段（如 base_url）置 False
    required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "secret": self.secret,
            "hint": self.hint,
            "required": self.required,
            "options": [{"value": value, "label": label} for value, label in self.options],
        }


@dataclass(slots=True)
class Platform:
    ...
    #: 支持扫码登录：添加表单会多出一个「扫码登录」入口
    qr: bool = False
```

`Platform.to_dict()` 增加 `"qr": self.qr`。

`required_fields()` 改为：

```python
def required_fields(platform: Platform) -> list[str]:
    return [
        item.key
        for item in platform.fields
        if not item.options and item.required
    ]
```

`service._has_secrets()` 同步改成只要求 `item.required` 的非密钥字段。

#### 4.2.2 适配器契约

```python
@dataclass(slots=True)
class QrStart:
    #: 要编码成二维码的内容（iLink 是一个 URL）
    content: str
    #: 适配器自己的不透明状态（qrcode、base URL…）；框架只负责存取，不解释
    state: dict[str, Any]
    interval: float = 2.0
    expires_in: float = 480.0


@dataclass(slots=True)
class QrPoll:
    #: wait / scaned / expired / confirmed
    status: str
    #: confirmed 时返回凭据（明文，只在服务端流转，绝不进接口响应）
    fields: dict[str, Any] | None = None
    account: Account | None = None


class Adapter:
    ...
    async def qr_start(self) -> QrStart | None:
        """返回 None 表示这个平台不支持扫码登录。"""
        return None

    async def qr_poll(self, state: dict[str, Any]) -> QrPoll:
        raise NotImplementedError
```

设计取舍：

- 适配器**无状态**：扫码会话的 `state` 由框架保管，每次轮询原样传回；
- 框架不理解 `state` 的内容，因此不会为具体平台开分支；
- `content` 是"要编码的字符串"，框架统一用 `segno` 渲染。

### 4.3 扫码会话（`im/onboarding.py`）

```python
@dataclass(slots=True)
class QrSession:
    id: str
    user_id: str
    platform: str
    agent_profile_id: str
    options: dict[str, bool]
    state: dict[str, Any]
    interval: float
    created_at: float
    expires_in: float
```

- 会话只存在**进程内存**（`dict[str, QrSession]`），不落库；
- 每次 `start` / `poll` 先清理超过 `expires_in` 的会话（默认 10 分钟）；
- **每用户并发会话 ≤ 3**：`start` 会真实打一次上游 `get_bot_qrcode`，且 TTL 清理只在
  start / poll 时触发，没有上限的话刷接口可以无限拉二维码（也容易触发上游风控）；
  超限返回 429，文案「请先完成或等待已有的二维码过期」；
- 只允许创建者轮询：`session.user_id != current_user.id` → 403；
- 服务重启后未完成的扫码作废，用户重新点一次即可，不需要补偿逻辑。

### 4.4 适配器实现（`platforms/weixin.py`）

#### 4.4.1 平台元数据

```python
Platform(
    id="weixin",
    name="微信",
    icon="/icons/im/weixin.webp",
    available=True,
    groups=False,
    buttons=False,
    qr=True,
    fields=(
        # label 必须含中文（test_platform_metadata_is_localised_and_complete 会断言），
        # 专有名词保留原文但不作唯一内容。
        PlatformField("account_id", "Bot Account ID（机器人标识）"),
        PlatformField("token", "Bot Token（机器人令牌）", secret=True),
        PlatformField(
            "base_url",
            "iLink 服务地址（Base URL）",
            required=False,
            hint="默认 https://ilinkai.weixin.qq.com，一般不用改",
        ),
    ),
    note="微信个人号（iLink Bot）：仅支持私聊，不能加入群聊。",
    docs="https://www.npmjs.com/package/@tencent-weixin/openclaw-weixin",
    steps=(
        "点「扫码登录」，用微信扫码并确认授权。",
        "扫码成功后会自动创建连接；也可以展开「手动填写凭据」兜底。",
        "第一次在微信里给机器人发消息后，在控制台允许配对。",
    ),
)
```

#### 4.4.2 扫码

```python
class WeixinAdapter(Adapter):
    id = "weixin"

    async def qr_start(self) -> QrStart:
        data = await _get("/ilink/bot/get_bot_qrcode", {"bot_type": 3})
        return QrStart(
            content=str(data["qrcode_img_content"]),
            state={
                "qrcode": str(data["qrcode"]),
                "base_url": ILINK_BASE_URL,
            },
            interval=2.0,
            expires_in=480.0,
        )

    async def qr_poll(self, state: dict[str, Any]) -> QrPoll:
        data = await _get(
            "/ilink/bot/get_qrcode_status",
            {"qrcode": state["qrcode"]},
            base_url=state.get("base_url"),
        )
        status = str(data.get("status") or "wait")
        if status == "scaned_but_redirect":
            host = _allowed_redirect_host(data.get("redirect_host"))
            if host:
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
            account=Account(
                id=str(data.get("ilink_bot_id") or ""),
                name="微信机器人",
            ),
        )
```

`_get` 使用模块级 `httpx.AsyncClient` 或每次创建；异常统一转 `AdapterError`，文本走
`reason_of` 脱敏。二维码接口的 15 秒超时、状态接口的 35 秒超时按实测值设置。

#### 4.4.3 连接与收发

```python
class WeixinConnection(ConnectionBase):
    runtime_secret = True   # context_token 是会话凭据，落库前加密（见 §4.6）

    def __init__(self, fields, handlers, runtime):
        super().__init__(handlers)
        self.token = fields["token"]
        self.account_id = fields["account_id"]
        self.base_url = fields.get("base_url") or ILINK_BASE_URL
        self.state = RuntimeState(runtime)
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=15.0))

    async def open(self, generation: int) -> None:
        self.status("ready", account=Account(id=self.account_id, name="微信机器人"))
        self.spawn(self._poll(generation))

    async def _poll(self, generation: int) -> None:
        attempt = 0
        while self.current(generation):
            try:
                data = await self._post(
                    "/ilink/bot/getupdates",
                    {"get_updates_buf": self.state.get().get("sync_buf", "")},
                    timeout=40.0,
                )
            except AdapterError as exc:
                if exc.permanent:
                    self.status("error", str(exc))
                    return
                self.status("retrying", str(exc))
                await sleep(retry_delay(attempt))
                attempt += 1
                continue
            attempt = 0
            # -14：有本地状态说明只是会话过期，清空重来；没状态说明 token 真的不行了
            if _code(data) == -14:
                if self.state.get().get("sync_buf") or self.state.get().get("peers"):
                    self.state.set(sync_buf="", peers={})
                    continue
                self.status("error", "微信登录已失效，请重新扫码")
                return
            error = _error_of(data)
            if error:
                self.status("retrying", error)
                continue
            await self._consume(data)
            self.status("ready")
```

`_consume(data)`：

- 用响应里的 `get_updates_buf` 覆盖 `sync_buf`；
- 遍历 `msgs`：
  - `message_type != 1` 跳过；
  - `from_user_id` 为空或等于 `self.account_id` 跳过；
  - **`message_id` 去重**：`runtime.seen` 存最近 N 条（建议 64）已处理 `message_id` 的
    环形队列——`-14` 清空 `sync_buf` 续拉时服务端会重新下发旧消息，没有去重用户会收到
    重复回复；命中 `seen` 直接跳过；
  - `peers[from_user_id] = {"context_token": ..., "last_seen": now}`；
  - **`peers` 限幅**：按 `last_seen` 只保留最近 200 个（LRU 淘汰）。`peers` 无上限增长
    会让 runtime JSON 越来越肥（`runtime_secret` 开启时密文更肥），而框架是 0.4 秒节流
    **全量**落库；被淘汰的 peer 下次发消息会带来新 `context_token`，自愈无损耗；
  - 组装 `InboundMessage`：
    - `chat=ChatRef(key=from_user_id, kind="direct", title=from_user_id)`
    - `sender=Sender(id=from_user_id)`
    - `text`：第一条 `text_item.text`，没有则用 `voice_item.text`（ASR）
    - `images` / `files`：媒体项下载解密后塞进 `InboundFile`；下载失败追加一句说明
    - `mentioned=True`（私聊不参与 @ 判定）
    - `message_id=str(message_id)`
  - `await self.handlers.on_message(...)`
- 单条消息解析失败只影响这一条，不中断读循环（沿用 Telegram 的写法）。

`send(chat, message)`：

```python
async def send(self, chat: ChatRef, message: OutboundMessage) -> None:
    peer = self.state.get().get("peers", {}).get(chat.key) or {}
    token = str(peer.get("context_token") or "")
    for part in chunk_markdown(to_plain(message.text), 2000):
        await self._send_once(chat.key, part, token)
```

`_send_once` 在 `-14` / `-2 unknown error` 时去掉 `context_token` 再试一次；
仍然失败则抛 `AdapterError(..., permanent=True)`，附一句可操作的提示：

> 这条消息没有发出去：微信会话已失效。请先在微信里给这个机器人发一条消息，再试一次。

#### 4.4.4 `check()`

iLink 没有 `getMe` 这种便宜的"读身份"接口，只能探测：

- 用 `getupdates`（`get_updates_buf=""`）发一次，超时设 4 秒；
- 超时 / 网络错误 → **视为可用**（凭据无法证明无效；扫码流程本来就跳过了 check）；
- 返回 `ret=-14` / HTTP 401 / 403 → 抛 `AdapterError(permanent=True)`，提示重新扫码；
- 其它 4xx → 抛错并展示上游 `errmsg`。

这条弱校验会在代码注释与功能文档里写清楚，避免后来者误以为 `check()` 能证明 token 有效。

### 4.5 消息路由与配对

完全复用现有链路，不改 `service.py` / `bridge.py` 的路由逻辑：

```text
微信用户发消息
  → getupdates
  → InboundMessage(chat.key = from_user_id, direct)
  → ConnectionManager.handle_message()
      ├─ 未配对 → ImPeer(pending) + 回「已向 Coda 发出连接请求」
      └─ 已配对 → bridge.dispatch_message() → 智能体运行
                    → ReplySink → sender.send() → sendmessage
```

- `platform.groups=False`：适配器本身不会产生群消息，`service.py` 的群分支不会命中；
- 配对粒度是「连接 + 发送者」，与现有平台一致；
- `/stop`、`/start`、`/help` 命令天然可用（`service.py` 统一处理）。

### 4.6 状态与凭据安全

| 数据 | 存放位置 | 处理 |
| --- | --- | --- |
| `token` | `im_connections.secrets.token` | 走 `app/security.encrypt`，接口只回字段名 |
| `account_id` / `base_url` | `im_connections.fields` | 非密钥，明文 |
| `sync_buf` / `peers[].context_token` | `im_connections.runtime` | **`runtime_secret = True` 时整段加密** |

`context_token` 是会话级凭据（能代表该会话发消息），按铁律 6 不应明文入库。
框架新增一个通用开关，声明在 **`Adapter`** 基类上（不是 `ConnectionBase`）：

```python
class Adapter:
    #: runtime 里是否含凭据；为 True 时由框架在落库前加密、启动前解密。
    #: 声明在 Adapter 上而不是 ConnectionBase，是因为解密发生在 connect() 调用**之前**，
    #: 那时连接对象还不存在、无从读它的声明 —— 适配器实例随时可查。
    runtime_secret: bool = False
```

写入端按形状自描述：`_attach_state_saver()` 落库时若适配器声明 `runtime_secret`，
就写 `{"enc": encrypt(json.dumps(state.get()))}`；启动读取端**只看形状**——
runtime 里出现 `enc` 键就解密、没有就当明文老数据使用。这样兼容逻辑不依赖
“适配器声明与存储格式是否同步”这个易漂移的耦合，两边各自独立成立。

`ConnectionManager` 的两处小改：

- `_attach_state_saver()`：`adapter.runtime_secret` 为 True 时
  `row.runtime = {"enc": encrypt(json.dumps(state.get()))}`；
- `start()`：传给 `adapter.connect()` 前检测 `{"enc": ...}` 形状，有就解密；
- 兼容老数据：没有 `enc` 键的 runtime 原样使用（目前只有 Telegram 等非密状态，不受影响）。

> 本条已拍板本期实施（§13 决策 2）：`context_token` 能代表会话发消息，比对话内容
> 敏感一级，没有理由省；且后期补做要迁移存量数据，越早做越便宜。

### 4.7 前端

`frontend/src/components/AgentImSettings.tsx` 两端共用，改一处即可：

- 平台卡片按 `platform.qr` 决定是否显示扫码入口；
- 添加弹窗里，`platform.qr` 为 true 时：

```text
┌ 连接 微信 · 智能体名称 ─────────────────┐
│ [扫码登录]                              │
│   ┌──────────────┐                      │
│   │  二维码 PNG  │  请用微信扫码并确认  │
│   └──────────────┘                      │
│   状态：等待扫码 / 已扫码，请在手机上确认│
│                                          │
│ ▸ 手动填写凭据（兜底）                   │
│   Bot Account ID [____________]          │
│   Bot Token      [____________]          │
│   iLink 服务地址 [____________]          │
└──────────────────────────────────────────┘
```

- 轮询用 `setTimeout` 链（不要 `setInterval`，避免请求叠加）；
- `confirmed` → 关闭弹窗并刷新连接列表（连接已由服务端创建）；
- `expired` → 显示「二维码已过期，重新生成」；
- **移动端不显示扫码面板**：`AgentImSettings.tsx` 两端共用，但手机打开 `/m/` 时二维码
  就显示在手机自己屏幕上——同一部手机没法扫自己。移动端检测到 `platform.qr` 时展示
  提示「请在电脑端打开智能体设定页扫码，或在此手动填写凭据」，扫码入口只在桌面端
  渲染（判断走 `window.matchMedia` 或现成的移动端上下文，不按平台 id 分支）；
- `field.required === false` 的输入框不参与必填判断；
- 手动填写仍然走 `POST /api/im/connections`，行为与其它平台一致。

前端新增类型：

```ts
export interface ImPlatformField {
  key: string
  label: string
  secret: boolean
  required: boolean
  hint?: string | null
  options: { value: string; label: string }[]
}

export interface ImPlatform {
  ...
  qr: boolean
}
```

新增 API：

```ts
startImQr(body: {
  platform: string
  agent_profile_id: string
  options?: Partial<ImConnectionOptions>
}): Promise<{ session: string; image: string; interval: number; expires_in: number }>

pollImQr(session: string): Promise<{
  status: 'wait' | 'scaned' | 'expired' | 'confirmed'
  connection?: ImConnection
}>
```

---

## 5. 接口契约

### 5.1 开始扫码

```http
POST /api/im/qr/sessions
Content-Type: application/json

{
  "platform": "weixin",
  "agent_profile_id": "agt_xxx",
  "options": {"show_thinking": false, "show_tools": false, "show_logs": false}
}
```

```json
201 Created
{
  "session": "qrs_xxx",
  "image": "data:image/png;base64,iVBORw0KGgo...",
  "interval": 2.0,
  "expires_in": 480.0
}
```

规则：

- 平台必须存在、`available=true`、适配器 `qr_start()` 返回非 `None`；
- `agent_profile_id` 必填且属于当前用户（复用 `_check_profile`）；
- 失败返回 422 / 409，文案与现有连接接口一致。

### 5.2 轮询扫码

```http
GET /api/im/qr/sessions/{session}
```

```json
200 {"status": "wait"}
200 {"status": "scaned"}
200 {"status": "expired"}
200 {"status": "confirmed", "connection": { /* ImConnectionRead */ }}
```

规则：

- 会话不存在 / 已过期 → 404「二维码已过期，请重新生成」；
- 会话不属于当前用户 → 403；
- `QrPoll.status` 由适配器自由返回，接口层归一为四种枚举；**未知状态值一律归并为
  `wait`**（适配器协议升级时前端不会拿到没见过的字符串直接崩掉），并在服务端日志
  记一条 warning 留痕；
- `confirmed` 时服务端已经完成：

```text
_apply_fields(row, poll.fields)   # token 立刻加密
_validate_fields(row)
row.account_id / account_name = poll.account.*
session.add(row); commit
manager().sync(row.id)
```

- 响应里**绝不包含** `token`；`ImConnectionRead.secret_fields` 只回 `["token"]`。

### 5.3 复用现有接口

| 接口 | 用途 |
| --- | --- |
| `POST /api/im/connections` | 手动填凭据创建（兜底） |
| `PATCH /api/im/connections/{id}` | 启用/停用、换绑智能体、改过程内容开关 |
| `POST /api/im/connections/{id}/retry` | 重新连接（状态卡 error 时） |
| `GET /api/im/peers` / `POST .../peers/{peer}` | 配对允许/拒绝 |
| `GET /api/im/connections/{id}/chats` | 聊天列表与单独换绑 |

---

## 6. 数据与状态

**不新增表。** 复用 `im_connections` / `im_peers` / `im_chats`。

`im_connections` 的字段使用：

| 字段 | 微信连接的取值 |
| --- | --- |
| `platform` | `weixin` |
| `fields` | `{"account_id": "...", "base_url": "..."}` |
| `secrets` | `{"token": "<密文>"}` |
| `runtime` | `{"sync_buf": "...", "peers": {"peer@im.wechat": {"context_token": "...", "last_seen": "..."}}}`（`runtime_secret` 开启时为密文） |
| `account_id` / `account_name` | `ilink_bot_id` / `"微信机器人"` |
| `options` | 思考 / 工具 / 日志开关（复用） |

`ADDITIVE_COLUMNS` **不需要改**：没有新增列。

---

## 7. 关键流程

### 7.1 扫码登录并建连

```text
前端                      API                       onboarding              adapter                iLink
 │  POST /im/qr/sessions    │                           │                      │                      │
 │────────────────────────▶│  校验平台/智能体归属       │                      │                      │
 │                         │──────────────────────────▶│  qr_start()          │                      │
 │                         │                           │─────────────────────▶│  get_bot_qrcode      │
 │                         │                           │                      │─────────────────────▶│
 │                         │                           │◀── QrStart(state,content) ──────────────────│
 │                         │◀── session/image ─────────│  segno 渲染 PNG       │                      │
 │◀── image + interval ────│                           │                      │                      │
 │                         │                           │                      │                      │
 │  GET .../sessions/{id}  │                           │                      │                      │
 │────────────────────────▶│──────────────────────────▶│  qr_poll(state)      │                      │
 │                         │                           │─────────────────────▶│  get_qrcode_status   │
 │◀── wait/scaned ─────────│◀──────────────────────────│◀─────────────────────│─────────────────────▶│
 │                         │                           │                      │                      │
 │  GET .../sessions/{id}  │                           │  confirmed           │                      │
 │────────────────────────▶│  建连接 + 加密 token + sync│                      │                      │
 │◀── confirmed + 连接 ────│                           │                      │                      │
```

### 7.2 入站消息到回复

```text
微信用户 ──▶ getupdates ──▶ 更新 peers/sync_buf ──▶ InboundMessage
                                                      │
                                        未配对 ───────┴────── 已配对
                                          │                     │
                                   ImPeer(pending)        bridge.dispatch_message
                                   + 回一句请求             │
                                                     智能体运行（现有链路）
                                                           │
                                                     ReplySink.text
                                                           │
                                             sendmessage(context_token)
                                                           │
                                                      微信用户
```

### 7.3 过期与重连

| 场景 | 行为 |
| --- | --- |
| 长轮询网络失败 | `status("retrying")`，按 `retry_delay()` 退避，指数到 30 秒 |
| 收消息 `-14` + 有本地状态 | 清空 `sync_buf` / `peers`，立即续拉 |
| 收消息 `-14` + 无本地状态 | `permanent` 错误：「微信登录已失效，请重新扫码」 |
| 发消息 `-14` / `-2 unknown` | 去掉 `context_token` 重试一次 |
| 发送仍失败 | 抛 `AdapterError(permanent=True)`，提示「请先在微信里给机器人发一条消息」 |
| 服务重启 | `start_all()` 按 `runtime` 恢复游标，从上次位置继续，不重放旧消息 |

---

## 8. 改动清单

### 8.1 后端

| 文件 | 改动 | 预估 |
| --- | --- | --- |
| `backend/app/im/platforms/weixin.py` | 新增：协议常量、`WeixinAdapter`、`WeixinConnection`、媒体下载 | ~450 行 |
| `backend/app/im/base.py` | `PlatformField.required`、`Platform.qr`、`QrStart`、`QrPoll`、`Adapter.qr_start/qr_poll`、`required_fields` | ~60 行 |
| `backend/app/im/onboarding.py` | 新增：扫码会话表、TTL、归属校验 | ~110 行 |
| `backend/app/im/qr.py` | 新增：`segno` → PNG data URL | ~30 行 |
| `backend/app/im/api.py` | 新增 `POST /im/qr/sessions`、`GET /im/qr/sessions/{id}`；抽出建连接公共函数 | ~120 行 |
| `backend/app/im/schemas.py` | `ImQrStartRequest`、`ImQrStartRead`、`ImQrPollRead` | ~40 行 |
| `backend/app/im/service.py` | `runtime_secret` 落库加密 / 启动解密；`_has_secrets` 支持可选字段 | ~30 行 |
| `backend/app/im/crypto.py` | `parse_aes_key`、`decrypt_aes128_ecb` | ~40 行 |
| `backend/app/im/platforms/__init__.py` | 注册 `WeixinAdapter()` | ~2 行 |

### 8.2 前端

| 文件 | 改动 | 预估 |
| --- | --- | --- |
| `frontend/src/components/AgentImSettings.tsx` | 扫码面板、轮询链、可选字段必填判断 | ~130 行 |
| `frontend/src/lib/api.ts` | `startImQr` / `pollImQr` | ~20 行 |
| `frontend/src/lib/types.ts` | `ImPlatformField.required`、`ImPlatform.qr`、二维码响应类型 | ~20 行 |

### 8.3 文档与测试

| 文件 | 改动 |
| --- | --- |
| `backend/tests/test_im_weixin.py` | 新增：协议、扫码状态机、收发、-14、媒体解密 |
| `backend/tests/test_im.py` | 更新：微信可用、`qr=true`、字段断言；`test_unavailable_platform_cannot_be_added` 改用假平台 id（微信可用后该用例会真的发起 HTTP），并新增"每用户会话上限 429"用例 |
| `backend/tests/test_im_architecture.py` | 更新：**删掉 `platform.fields or platform.id == "weixin"` 的临时豁免**（有字段后它恒真，守卫变摆设，违背"守卫测试是权威"）；检查：新适配器仍满足叶子依赖；框架层无平台 id |
| `docs/功能文档/im.md` | 落地后改写：微信平台从「暂不支持」改为正式章节（协议、限制、排错） |
| `README.md` | 平台一览表的微信一行改为「扫码登录」 |
| `AGENTS.md` §4.9 | 补一句：支持扫码登录的平台声明 `qr=True` 并实现 `qr_start` / `qr_poll` |
| `docs/README.md` | 本方案登记在「计划任务」索引 |

---

## 9. 实施阶段

| 阶段 | 内容 | 验收 |
| --- | --- | --- |
| **阶段 1：能聊起来** | `base.py` 契约 + `onboarding.py` + `qr.py` + 两个接口 + 适配器文本收发 + 前端扫码面板 + 测试 | 扫码 → 建连 → 微信发「你好」→ 智能体回复；`bash scripts/test.sh` 全绿 |
| **阶段 2：能发东西** | 图片 / 文件 / 视频入站（CDN AES-128-ECB）+ 语音 ASR 文本 | 微信发图片，智能体收到 `InboundFile`；语音转成文本进对话 |
| **阶段 3：体验** | typing、Markdown 过滤、错误文案打磨 | 「正在输入」可见；长回复正确切段 |

阶段 1 结束即可合入主线；阶段 2 / 3 独立提交，避免一次改动面过大。

---

## 10. 测试计划

### 10.1 后端单元 / 接口

用 `httpx.MockTransport` 替换网络，不连真实平台：

1. **扫码状态机**
   - `wait` → `scaned` → `confirmed`，`state` 原样传递、`base_url` 被重定向更新；
   - `scaned_but_redirect` 的非法 host 被拒绝；
   - `expired` 透传。
2. **建连**
   - `confirmed` 后连接入库，`secrets.token` 是密文、接口只回 `secret_fields`；
   - 会话归属错误 → 403；会话过期 → 404；
   - `agent_profile_id` 不属于当前用户 → 422；
   - 每用户并发扫码会话超过 3 → 429；
   - 手填 `base_url` 的 host 不在白名单 → 422，错误信息含「微信」字样。
3. **收消息**
   - `message_type=1` 的文本消息生成正确的 `InboundMessage`（`chat.key`、`sender.id`、`mentioned=True`）；
   - `message_type=2` / `from_user_id == account_id` 被跳过；
   - `-14` + 有状态 → 清空游标；`-14` + 无状态 → `error`；
   - 单条脏消息不影响后续消息。
4. **发消息**
   - `sendmessage` 带 `context_token`、`item_list[0].type == 1`；
   - `-14` 时去 token 重试一次；
   - 超长正文按 2000 字切分，顺序发送。
5. **媒体**
   - AES-128-ECB 已知向量解密；
   - `aes_key` 的两种编码（base64 raw16 / base64 hex32）都能识别；
   - 下载失败不丢整条消息，追加说明文本；
   - `full_url` 的 host 不在白名单 / 指向环回或内网 → 拒绝下载并追加说明文本（不抛错）。
6. **分层守卫**
   - `platforms/weixin.py` 不 import `app.api.*` / `app.runtime.*` / `app.db` / `app.models`；
   - `im/api.py` / `im/service.py` / `im/onboarding.py` 不出现 `"weixin"`。

### 10.2 前端

- `tsc --noEmit`；
- `npm run build`；
- 手动验收：桌面端与 `/m/` 移动端各走一次扫码流程（`AgentImSettings.tsx` 两端共用）。

### 10.3 真实联调（不进 CI）

- 用真实微信扫码登录一次；
- 微信发文本 / 图片 / 语音，确认回复与附件落盘；
- 停服重启，确认从游标继续、不重放旧消息；
- 等待 `-14`（或手动改坏 token）验证错误提示。

---

## 11. 风险与对策

| 风险 | 影响 | 对策 |
| --- | --- | --- |
| iLink 是私有协议，字段/域名可能变 | 适配器失效 | 协议全部锁在 `platforms/weixin.py`；错误显式上报；保留 `base_url` 字段以便切换 |
| `bot_type=3` 可能有准入/风控 | 扫码失败 | 原样展示上游 `ret` / `errmsg`；不把它包装成"网络错误" |
| 会话 `-14` 频繁 | 回复丢失 | 收：自动重置续拉；发：去 token 重试一次；仍失败给可操作提示 |
| `check()` 无法证明 token 有效 | 手动填错也能保存 | 扫码流程跳过 check；手动流程用 4 秒探测；文档写明弱校验 |
| `context_token` 明文入库 | 违反铁律 6 | `runtime_secret=True`，整段加密后落库（§4.6） |
| 二维码会话只在内存 | 服务重启丢失 | 重新扫码即可；TTL 10 分钟，不做补偿 |
| 只能私聊 | 用户预期落差 | 平台卡片与文档明确写「不支持群聊」；`groups=False` |
| 同一微信号重复扫码 | 旧连接的 token 可能被服务端作废（协议未文档化），出现"两条连接一条僵尸" | 建连前查同 `account_id` 的既有连接：提示"这个微信号已连过"，提供「重新扫码覆盖（停旧建新）」入口；真实联调（§10.3）时实测确认 token 是否失效 |
| 陌生人给机器人发消息 | 打扰 + 潜在滥用 | 复用现有配对流程；未允许不进入智能体 |
| 网络不可达 | 无法连接 | 明确报错并把 `last_error` 显示在连接卡片上 |
| 手填 `base_url` 指向第三方地址 | `bot_token` 被发往任意主机（凭据外泄） | 保存时校验 host 必须命中 `weixin.qq.com` / `qq.com` 白名单（与媒体下载同一张表）；`base_url` 本来就是给"iLink 换域名"留的逃生门，白名单放过"域内换 host"，挡住野地址 |
| 媒体 `full_url` 被指向野地址 / 内网 | SSRF：读内网与云元数据 | host 白名单 + 拒环回 / 内网 / 链路本地地址（§3.3） |

---

## 12. 验收标准

- [ ] 「智能体 → 设定 → IM」出现微信平台卡片，可点「连接」；
- [ ] 点「扫码登录」后显示二维码，微信扫码 → 手机确认 → 弹窗自动关闭并出现连接；
- [ ] 连接卡片显示 `account_id`、状态 `ready`、`token` 已填（不回明文）；
- [ ] 微信给机器人发第一条消息 → 控制台出现配对请求 → 允许后正常对话；
- [ ] 智能体回复回到同一个微信私聊，长回复按 2000 字分段；
- [ ] 停用 / 启用、重新扫码、删除连接均正常；
- [ ] 服务重启后从 `sync_buf` 续拉，不重放旧消息；
- [ ] `bash scripts/test.sh` 全绿（pytest + `tsc --noEmit` + 前端构建）；
- [ ] `docs/功能文档/im.md` / `README.md` / `AGENTS.md` 已同步，无「暂不支持」残留。

---

## 13. 已决问题（2026-11-28 评审拍板）

原则：**保守安全优先；成本为零的不砍；为假想需求开发的不做。**

1. **`base_url` 保留为用户可见字段，`required=False`。**
   扫码时自动回填；手动填写时 host 必须命中微信系白名单（与媒体下载同一张表，
   见 §11 风险表）——它实际只是「域内换 host」的逃生门，不构成凭据外泄面。
   label 为「iLink 服务地址（Base URL）」。

2. **`runtime_secret` 本期就做。**
   约 30 行，换来 `context_token` 不明文躺在 SQLite。`context_token` 能**代表会话发消息**，
   比对话内容敏感一级，没有理由省；且后期补做要迁移存量数据，越早做越便宜。
   声明在 `Adapter` 基类（`WeixinAdapter.runtime_secret = True`），存储按 `{"enc": ...}`
   形状自描述（§4.6）。

3. **手动填凭据的入口保留，放「高级」折叠区。**
   扫码接口异常（上游风控 / 协议变更）时用户仍有兜底，也方便排障；这是零运行成本
   的逃生门，删了只会增加支持负担。`check()` 的弱校验语义照 §4.4.4 写清楚。

4. **「账号池 / 多连接聚合」是伪需求，这个场景不存在；每个智能体连各自的微信号即可。**
   账号池是营销工具「横向扩出站触达」的模式，前提是能主动批量发消息；iLink 必须先收到
   对方消息才有 `context_token`（L2）、又仅支持 1v1 私聊（L1），没有可扩的东西。
   真实需求只是「每个智能体可连不同微信号」：`im_connections` 一行一条连接、各绑各的
   智能体，聊天级还能单独换绑（`ImChat.agent_profile_id`），现有模型已天然覆盖。
   唯一沾边的真实问题是**同一微信号重复扫码**的引导（§11 风险表），保留照做。

5. **协议版本收在适配器常量里，不跟随 npm 包自动升级。**
   `iLink-App-ClientVersion` / `channel_version` 是模块级常量，升级 = 改一处 + 跑测试；
   不做自动探测（私有协议没承诺过兼容，自动跟随 = 把未知变更引入生产）。
