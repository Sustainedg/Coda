"""设备域的领域逻辑：登记、配对、心跳、审计、自动路由。

这一层是**叶子层**（与 ``app.egress`` / ``app.credentials`` 同级）：只依赖
``app.models`` / ``app.db`` / ``app.security`` / ``app.settings`` 与标准库，
**不 import** ``app.api.*`` / ``app.runtime.*`` / ``app.agents``。

两个角色（同一个 ``devices`` 表，用 ``kind`` 区分）：

* **执行端**（``kind="local"`` / ``"remote"``）：对话真正跑在哪台机器上。
  发起方 P 存一行 ``kind="remote"``（地址 + 持有的令牌），把每一轮转发过去。
* **已授权客户端**（``kind="client"``）：执行方 Q 记下「哪个客户端可以向我发起执行」。
  Q 只存令牌的哈希（它只需要校验）。

配对流程（发起方 P ↔ 执行方 Q，两边都是 Coda）::

    Q：设置 → 设备 → 生成配对码（6 位，5 分钟有效，一次性）
    P：新建对话 → 选设备 → 配对新设备 → 填 Q 的地址 + 配对码
       └─ P 调 Q 的 POST /api/devices/pair  →  Q 签发设备令牌并返回
    P：把令牌加密落库（执行方 Q 只留哈希）

令牌形如 ``dev_<64 位 hex>``（256 位熵），与 PAT 同一口径：明文只在签发时出现一次。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import platform as _platform
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..db import SessionLocal
from ..models import User
from ..security import decrypt, encrypt
from .tables import Device, DeviceAuditEvent, DevicePairingCode

logger = logging.getLogger("coda")

#: 本机设备的固定 id：对话默认绑到它（``Conversation.device_id`` 为空也按它处理）。
#: 固定值而不是随机 id —— 界面与日志里看到 "local" 一眼就知道是本机。
LOCAL_DEVICE_ID = "local"

#: 本机设备的显示名（用户可在界面上改，改了只影响显示）。
LOCAL_DEVICE_NAME = "本机"

#: 远程设备多久没心跳就算离线（秒）。设备端按这个节奏续命。
OFFLINE_AFTER = timedelta(seconds=90)

#: 设备令牌当登录态用时，``last_seen_at`` 的最小写库间隔。
#: 远程 UI 每个请求都带令牌，不能每次都写库（SQLite 只有一个写者）。
TOKEN_TOUCH_INTERVAL = timedelta(minutes=5)

#: 配对码有效期（秒）与长度：短 TTL、单次使用。
PAIRING_CODE_TTL = timedelta(minutes=5)
PAIRING_CODE_LENGTH = 6

#: 设备令牌前缀（与 PAT 的 ``pat_`` 同一思路：靠前缀分流，不查库猜）。
DEVICE_TOKEN_PREFIX = "dev_"

#: 设备令牌随机部分的字节数：32 字节 = 256 位熵，hex 后 64 字符。
DEVICE_TOKEN_BYTES = 32

#: 公开配对接口的限流：同一 IP 每分钟最多试这么多次（配对码只有 6 位，必须限流）。
PAIR_ATTEMPTS_PER_MINUTE = 10

#: 后台探测远程设备的间隔（秒）与单次超时（秒）。
PROBE_INTERVAL = 30.0
PROBE_TIMEOUT = 5.0


class DeviceError(Exception):
    """设备域的业务错误：消息面向用户，可直接展示。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    """把时间统一成带 UTC 时区的 ``datetime``（``None`` 原样返回）。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def issue_device_token() -> tuple[str, str]:
    """签发一个设备令牌，返回 ``(明文令牌, 哈希)``。

    明文形如 ``dev_<64 位 hex>``；库里只存哈希（执行方校验用）与加密后的明文
    （发起方转发时要出示它）。明文只在签发响应里出现一次。
    """
    raw = DEVICE_TOKEN_PREFIX + secrets.token_hex(DEVICE_TOKEN_BYTES)
    return raw, device_token_hash(raw)


def device_token_hash(token: str) -> str:
    """设备令牌的存储哈希：sha256 一层就够（令牌本身有 256 位随机熵）。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def code_hash(code: str) -> str:
    """配对码的存储哈希：sha256。"""
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def normalize_code(code: str) -> str:
    """配对码归一：只留数字（用户常带空格或连字符），长度不足直接判无效。"""
    digits = "".join(ch for ch in code if ch.isdigit())
    return digits


def new_pairing_code() -> str:
    """生成一个 6 位配对码（数字，避免 0/O、1/I 的辨认歧义）。"""
    alphabet = "23456789"
    return "".join(secrets.choice(alphabet) for _ in range(PAIRING_CODE_LENGTH))


# --- 本机设备 ---------------------------------------------------------------


async def ensure_local_device(session: AsyncSession, capabilities: dict | None = None) -> Device:
    """登记（或更新）本机设备；幂等，启动时调用。

    本机设备没有令牌（它不需要被别的机器调用），永远在线。
    它的 ``owner_id`` 记空：它是平台级的执行资源，不是某个用户的私产。
    ``capabilities`` 由调用方给（内核清单要问适配器注册表，设备域自己不碰那一层）。
    """
    device = await session.get(Device, LOCAL_DEVICE_ID)
    if device is None:
        device = Device(
            id=LOCAL_DEVICE_ID,
            name=LOCAL_DEVICE_NAME,
            kind="local",
            platform=detect_platform(),
            status="online",
            capabilities=capabilities or {},
        )
    else:
        device.status = "online"
        device.kind = "local"
        if capabilities is not None:
            device.capabilities = capabilities
        device.updated_at = _now()
    session.add(device)
    await session.commit()
    await session.refresh(device)
    return device


def detect_platform() -> str:
    """粗粒度地认出本机操作系统（只用于展示）。"""
    system = _platform.system().lower()
    if system == "windows":
        return "windows"
    if system == "darwin":
        return "macos"
    if system == "linux":
        return "linux"
    return "unknown"


def local_capabilities(kernels: list[str]) -> dict:
    """本机设备的能力：装好的内核清单（界面据此提示「这台机器没有某个内核」）。"""
    return {"kernels": sorted(kernels), "shell": True, "local": True}


# --- 读 ---------------------------------------------------------------------


async def get_device(session: AsyncSession, device_id: str) -> Device | None:
    """按 id 取设备；不存在返回 ``None``。"""
    return await session.get(Device, device_id)


async def find_grant_device(session: AsyncSession, token: str) -> Device | None:
    """找出「持有这个令牌的设备行」—— 鉴权用（发起执行 / 当登录态）。

    两处来源，对应两种配对形态：

    * **老式单向配对**：来客令牌存在 ``kind="client"`` 行的 ``token_hash`` 上。
      执行方只留哈希，所以来客拿它来用 —— 这条路天生单向。
    * **双向配对**：双方各签一枚令牌，**对方持有**的那枚存在 ``peer_token_hash`` 上。
      我签的那枚在 ``token_hash`` 上，是**我出示**给对方的，不能拿来自己进自己家门
      （否则一把钥匙就开两扇门）。
    """
    digest = device_token_hash(token)
    row = (
        await session.execute(select(Device).where(Device.peer_token_hash == digest))
    ).scalars().first()
    if row is not None:
        return row
    return (
        await session.execute(
            select(Device).where(
                Device.kind == "client",
                Device.token_hash == digest,
            )
        )
    ).scalars().first()


async def list_devices(session: AsyncSession, owner_id: str | None) -> list[Device]:
    """列出设备：执行端（本机 + 远程）+ 已授权的客户端。

    本机设备对所有人可见（它是平台级的执行资源）；其余按归属过滤。
    """
    rows = (
        await session.execute(select(Device).order_by(Device.kind, Device.created_at))
    ).scalars().all()
    result: list[Device] = []
    for row in rows:
        if row.kind == "local":
            result.append(row)
        elif row.owner_id == owner_id:
            result.append(row)
    return result


def is_online(device: Device) -> bool:
    """设备当前是否在线。

    本机永远在线；远程设备靠心跳续命，超过 ``OFFLINE_AFTER`` 没动静就算离线。
    """
    if device.kind == "local":
        return True
    if device.revoked_at is not None:
        return False
    seen = _as_utc(device.last_seen_at)
    if seen is None:
        return False
    return _now() - seen <= OFFLINE_AFTER


def device_view(device: Device) -> dict:
    """设备的对外视图（接口响应）：不含令牌，也不含端点的敏感部分。"""
    return {
        "id": device.id,
        "name": device.name,
        "kind": device.kind,
        "platform": device.platform,
        "status": "online" if is_online(device) else "offline",
        "endpoint": device.endpoint,
        "capabilities": device.capabilities or {},
        "workspace_dir": device.workspace_dir,
        "pinned": bool(device.pinned),
        "last_seen_at": _as_utc(device.last_seen_at),
        "created_at": device.created_at,
        "revoked": device.revoked_at is not None,
    }


# --- 配对码 -----------------------------------------------------------------


async def create_pairing_code(session: AsyncSession, owner_id: str | None) -> str:
    """生成一次性配对码，返回**明文**（只在这一次响应里出现）。

    同一个用户同时只留一枚有效码：生成新的就把旧的作废（避免界面上摆着好几枚）。
    """
    now = _now()
    rows = (
        await session.execute(
            select(DevicePairingCode).where(
                DevicePairingCode.owner_id == owner_id,
                DevicePairingCode.used_at.is_(None),
            )
        )
    ).scalars().all()
    for row in rows:
        row.used_at = now
        session.add(row)
    plain = new_pairing_code()
    session.add(
        DevicePairingCode(
            owner_id=owner_id,
            code_hash=code_hash(plain),
            created_at=now,
            expires_at=now + PAIRING_CODE_TTL,
        )
    )
    await session.commit()
    return plain


async def consume_pairing_code(session: AsyncSession, code: str) -> DevicePairingCode:
    """校验并作废一枚配对码；不匹配 / 过期 / 已用过都抛 :class:`DeviceError`。"""
    plain = normalize_code(code)
    if len(plain) != PAIRING_CODE_LENGTH:
        raise DeviceError("配对码格式不对（6 位数字）")
    row = (
        await session.execute(
            select(DevicePairingCode).where(DevicePairingCode.code_hash == code_hash(plain))
        )
    ).scalars().first()
    if row is None:
        raise DeviceError("配对码不正确")
    if row.used_at is not None:
        raise DeviceError("这个配对码已经用过了，重新生成一个")
    if _as_utc(row.expires_at) < _now():
        raise DeviceError("配对码已过期，重新生成一个")
    row.used_at = _now()
    session.add(row)
    return row


# --- 登记 / 吊销 ------------------------------------------------------------


async def register_remote_device(
    session: AsyncSession,
    owner_id: str | None,
    *,
    name: str,
    endpoint: str,
    platform: str,
    capabilities: dict,
    token: str,
    peer_token: str | None = None,
    workspace_dir: str | None = None,
) -> Device:
    """登记一台远程执行端（配对成功后调用）。

    **两边都调它**：发起方用它登记执行方，执行方在双向配对时用它登记来客 ——
    登记下来之后，两台机器互为执行端，谁发起都能派活。

    这一行上两枚令牌各管一个方向：

    * ``token`` = **我出示给对端**的凭据（加密落库，转发每一轮都要出示它）；
    * ``peer_token`` = **对端出示给我**的凭据（只留哈希 ``peer_token_hash``）。

    老式的单向配对没有 ``peer_token``：那一列留空 = 只接受单方向的执行请求
    （老配对就是这么工作的，行为不变）。

    同一台地址**只登记一次**：重新配对（换了令牌）时更新那一行，不堆重复设备。
    """
    existing = (
        await session.execute(
            select(Device).where(
                Device.kind == "remote",
                Device.endpoint == endpoint,
                Device.owner_id == owner_id,
            )
        )
    ).scalars().first()
    if existing is not None:
        existing.name = name or existing.name
        existing.platform = platform or existing.platform
        existing.token_hash = device_token_hash(token)
        existing.token_encrypted = encrypt(token)
        existing.peer_token_hash = (
            device_token_hash(peer_token) if peer_token else None
        )
        existing.capabilities = capabilities or existing.capabilities or {}
        existing.revoked_at = None
        existing.status = "offline"
        existing.updated_at = _now()
        session.add(existing)
        await session.commit()
        await session.refresh(existing)
        return existing
    device = Device(
        owner_id=owner_id,
        name=name or "远程设备",
        kind="remote",
        platform=platform or "unknown",
        endpoint=endpoint,
        token_hash=device_token_hash(token),
        token_encrypted=encrypt(token),
        peer_token_hash=device_token_hash(peer_token) if peer_token else None,
        capabilities=capabilities or {},
        workspace_dir=workspace_dir,
        status="offline",
    )
    session.add(device)
    await session.commit()
    await session.refresh(device)
    return device


async def register_client_grant(
    session: AsyncSession,
    owner_id: str | None,
    *,
    name: str,
    token: str,
    platform: str = "unknown",
    capabilities: dict | None = None,
    endpoint: str | None = None,
) -> Device:
    """在**执行方**登记一条授权（配对成功后调用）：这个客户端可以向我发起执行。

    执行方只留令牌的哈希 —— 它不需要出示令牌，只需要校验来客。
    明文只在配对响应里出现一次，库里不留（与「凭据只经过 security.py」一致）。
    """
    device = Device(
        owner_id=owner_id,
        name=name or "已配对客户端",
        kind="client",
        platform=platform or "unknown",
        endpoint=endpoint,
        token_hash=device_token_hash(token),
        capabilities=capabilities or {},
        status="online",
        last_seen_at=_now(),
    )
    session.add(device)
    await session.commit()
    await session.refresh(device)
    return device


async def revoke_device(session: AsyncSession, device: Device) -> None:
    """吊销一台设备（软删除）：令牌立刻失效，历史对话仍能显示它当时的名字。"""
    device.revoked_at = _now()
    device.status = "offline"
    device.updated_at = _now()
    session.add(device)
    await session.commit()


async def touch_device(
    session: AsyncSession,
    device: Device,
    *,
    capabilities: dict | None = None,
    workspace_dir: str | None = None,
) -> None:
    """心跳：续命并更新设备自报的能力。"""
    device.last_seen_at = _now()
    device.status = "online"
    if capabilities is not None:
        device.capabilities = capabilities
    if workspace_dir:
        device.workspace_dir = workspace_dir
    device.updated_at = _now()
    session.add(device)
    await session.commit()


# --- 选设备 -----------------------------------------------------------------


@dataclass(slots=True)
class DeviceChoice:
    """一次「选设备」的结论。"""

    #: 选中的设备；``None`` 表示交给自动路由（调用方按能力与负载挑一台）。
    device: Device | None
    #: **落库用的绑定值**：设备 id，或 ``"auto"``（自动路由）。
    #: 为空（``None``）表示没选 —— 按本机处理。
    device_id: str | None
    #: 说明文字（写进审计与界面提示）。
    note: str = ""


#: 「自动路由」在绑定值里的写法：对话不固定绑某台设备，每一轮按能力与负载挑。
AUTO_DEVICE_ID = "auto"


async def resolve_device(
    session: AsyncSession,
    device_id: str | None,
    owner_id: str | None,
) -> DeviceChoice:
    """把「界面传来的设备 id」解析成一台设备。

    * 空 = 本机（对话默认就跑在本机，升级前的行为完全一致）；
    * ``"auto"`` = 自动路由（运行时按能力与在线状态挑）；
    * 其它 = 指定设备，必须存在、未吊销、且属于当前用户。
    """
    if not device_id:
        device = await session.get(Device, LOCAL_DEVICE_ID)
        if device is None:
            device = await ensure_local_device(session)
        return DeviceChoice(device=device, device_id=device.id, note="本机")
    if device_id == AUTO_DEVICE_ID:
        return DeviceChoice(device=None, device_id=AUTO_DEVICE_ID, note="自动路由")
    device = await session.get(Device, device_id)
    if device is None or device.revoked_at is not None:
        raise DeviceError("设备不存在或已吊销")
    if device.kind == "client":
        # 「已授权客户端」是执行方记下的来客，不是可选的执行端。
        raise DeviceError("这是一条客户端授权，不是执行端")
    if device.kind != "local" and device.owner_id != owner_id:
        raise DeviceError("设备不存在或已吊销")
    if device.kind == "remote" and not is_online(device):
        raise DeviceError(f"设备「{device.name}」当前离线，连上后才能用")
    return DeviceChoice(device=device, device_id=device.id, note=device.name)


async def pick_online_device(
    session: AsyncSession,
    owner_id: str | None,
    *,
    kernel_type_id: str | None = None,
) -> Device:
    """自动路由：挑一台在线且跑得了这个内核的设备。

    规则很简单也很说明问题：**本机优先**（它一定有配置好的凭据与内核），
    本机离线（不可能）或跑不了这个内核时，才退到远程设备。
    """
    candidates = [
        device
        for device in await list_devices(session, owner_id)
        # 「已授权客户端」不是执行端，自动路由不能挑它。
        if device.kind in ("local", "remote") and is_online(device)
    ]
    if kernel_type_id:
        capable = [
            device
            for device in candidates
            if kernel_type_id in (device.capabilities or {}).get("kernels", [])
        ]
        if capable:
            candidates = capable
    for device in candidates:
        if device.kind == "local":
            return device
    if candidates:
        return candidates[0]
    raise DeviceError("当前没有可用的执行端（本机不可用，也没有在线的远程设备）")


# --- 审计 -------------------------------------------------------------------


async def record_audit(
    session: AsyncSession,
    owner_id: str | None,
    *,
    action: str,
    device_id: str | None = None,
    conversation_id: str | None = None,
    detail: str = "",
) -> None:
    """写一条设备域审计（绑定 / 转移 / 吊销 / 配对）。

    转移执行端必须留痕：换设备等于换了「这条对话在哪台机器上干活」，
    事后要能追。写审计失败不该拖垮主流程，所以异常在这里被吞掉并记日志。
    """
    try:
        session.add(
            DeviceAuditEvent(
                owner_id=owner_id,
                device_id=device_id,
                conversation_id=conversation_id,
                action=action,
                detail=detail[:300],
            )
        )
        await session.commit()
    except Exception:  # noqa: BLE001 - 审计是旁路：写不进去不该让主流程失败
        logger.warning("设备审计写入失败：%s", action, exc_info=True)
        await session.rollback()


async def list_audit(
    session: AsyncSession,
    owner_id: str | None,
    *,
    conversation_id: str | None = None,
    device_id: str | None = None,
    limit: int = 50,
) -> list[DeviceAuditEvent]:
    """读审计流水（按对话 / 按设备）。"""
    stmt = select(DeviceAuditEvent)
    if conversation_id:
        stmt = stmt.where(DeviceAuditEvent.conversation_id == conversation_id)
    if device_id:
        stmt = stmt.where(DeviceAuditEvent.device_id == device_id)
    if owner_id is not None:
        stmt = stmt.where(
            (DeviceAuditEvent.owner_id == owner_id)
            | (DeviceAuditEvent.owner_id.is_(None))
        )
    stmt = stmt.order_by(DeviceAuditEvent.created_at.desc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


# --- 令牌解密 ---------------------------------------------------------------


def device_token(device: Device) -> str | None:
    """取出发起方持有的设备令牌明文；没有（执行方那一侧）返回 ``None``。"""
    return decrypt(device.token_encrypted)


async def owner_of_device(device: Device) -> User | None:
    """设备归属的用户（执行方用它决定「以谁的身份跑这一轮」）。"""
    if not device.owner_id:
        return None
    async with SessionLocal() as session:
        return await session.get(User, device.owner_id)


async def authenticate_device_token(token: str) -> tuple[Device, User] | None:
    """把设备令牌换成「哪个来客、归谁」；无效 / 已吊销 / 归属用户被禁用返回 ``None``。

    远程桌面的主路径会把这个 ``dev_`` 令牌注入远端页面的 localStorage，让远端 UI
    直接以配对时那个账号的身份打开（见 ``docs/计划任务/desktop-remote-device.md``）。
    因此这里把 ``last_seen_at`` 的续命做成**节流**更新：每个请求都写库会撑爆 SQLite。

    认两种令牌（见 :func:`find_grant_device`）：老式单向配对的来客令牌（``client`` 行），
    与双向配对的反向令牌（对端持有、用来向我发起执行）。

    ``owner_id`` 为空只可能来自「鉴权关闭时配对」：鉴权一旦打开，这种旧授权不能再
    自动当成系统管理员（那会把临时开放期变成永久提权），一律按失效处理、要求重新配对。
    """
    async with SessionLocal() as session:
        device = await find_grant_device(session, token)
        if device is None:
            return None
        # 已吊销立刻失效。
        if device.revoked_at is not None:
            return None
        if not device.owner_id:
            return None
        user = await session.get(User, device.owner_id)
        if user is None or not user.is_active:
            return None
        seen = _as_utc(device.last_seen_at)
        if seen is None or _now() - seen > TOKEN_TOUCH_INTERVAL:
            await touch_device(session, device)
        return device, user


def local_display_name() -> str:
    """本机在**对端**那边显示的名字。

    本机设备的显示名是「本机」（对本地用户有意义：就是这台），但对端看到「本机」
    毫无信息量 —— 两台机器都叫「本机」。所以配对时报给对端的是**主机名**
    （``kim-mbp`` / ``office-nas``），对端一眼能认出这是哪台机器。
    """
    try:
        host = _platform.node().strip()
    except Exception:  # noqa: BLE001 - 取不到主机名不该让配对失败
        host = ""
    return host or "Coda 客户端"


async def local_identity(session: AsyncSession) -> dict:
    """本机对外的自述：名字 / 平台 / 能力。

    配对时把它报给对端，对端就能把「本机」显示成「kim-mbp」这类能认出来的名字。
    """
    device = await session.get(Device, LOCAL_DEVICE_ID)
    name = device.name if device is not None else ""
    if not name or name == LOCAL_DEVICE_NAME:
        name = local_display_name()
    return {
        "name": name,
        "platform": device.platform if device is not None else detect_platform(),
        "capabilities": (device.capabilities if device is not None else {}) or {},
    }


# --- 探活 -------------------------------------------------------------------


async def probe_info(endpoint: str) -> dict | None:
    """探一次对面是不是 Coda；连不上（或不是 Coda）返回 ``None``。

    这是「在线 / 离线」的唯一判据：能拉到 ``/api/devices/info`` 就算在线。
    """
    if not endpoint:
        return None
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT) as client:
            response = await client.get(f"{endpoint.rstrip('/')}/api/devices/info")
    except httpx.HTTPError:
        return None
    if response.status_code >= 400:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


async def refresh_local_capabilities(session: AsyncSession, kernels: list[str]) -> None:
    """刷新本机设备的能力清单（装好的内核变了要能看出来）。"""
    device = await session.get(Device, LOCAL_DEVICE_ID)
    if device is None:
        return
    device.capabilities = local_capabilities(kernels)
    device.platform = detect_platform()
    device.updated_at = _now()
    session.add(device)
    await session.commit()


async def probe_remote_devices(session: AsyncSession) -> None:
    """探一遍远程设备并刷新在线状态。"""
    rows = (
        await session.execute(select(Device).where(Device.kind == "remote"))
    ).scalars().all()
    for device in rows:
        if device.revoked_at is not None:
            continue
        reachable = await probe_info(device.endpoint or "") is not None
        device.status = "online" if reachable else "offline"
        if reachable:
            device.last_seen_at = _now()
        device.updated_at = _now()
        session.add(device)
    await session.commit()


async def scheduler(kernels_provider: Callable[[], list[str]]) -> None:
    """后台任务：定期探远程设备、刷新本机能力清单。

    「在线 / 离线」是**探测**出来的，不是猜的：能拉到对面的 ``/info`` 就算在线。
    探测放在后台，绝不在请求路径上（设备列表不该被一台关机的机器拖住）。
    """
    logger = logging.getLogger("coda")
    while True:
        try:
            async with SessionLocal() as session:
                await refresh_local_capabilities(session, kernels_provider())
                await probe_remote_devices(session)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 探测失败不该拖垮后台任务
            logger.warning("探测远程设备失败", exc_info=True)
        await asyncio.sleep(PROBE_INTERVAL)
