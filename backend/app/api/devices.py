"""设备域的接口。

方案 07「新建会话先选设备」落地在这里。设备 = **执行端**：对话与它强绑定，
这一轮真的跑在它上面。

路由分三类：

* **用户接口**（要登录）：列设备、生成配对码、登记远程设备、吊销、探活、读审计。
* **公开接口**（不要登录，但要配对码）：``/info``（确认对面确实是 Coda）与
  ``/pair``（用配对码换设备令牌）。配对码一次性 + 短 TTL + 按 IP 限流。
* **设备令牌接口**：``/runs``（对面向我发起执行）与 ``/runs/{id}/cancel``。
  令牌是 ``dev_`` 前缀的长效凭据，**只**认它，不认用户令牌。

依赖方向：本模块属于 ``api`` 层，可以依赖 ``runtime``（远端执行要用运行层）与
设备域（叶子层）。设备域不依赖本模块。
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import __version__
from ..auth_deps import require_user_token
from ..db import SessionLocal, get_session
from ..devices import service as device_service
from ..devices.service import DeviceError
from ..devices.tables import Device
from ..models import AgentProfile, Conversation, User
from ..runtime import registry
from ..runtime.mcp_execution import McpScenario
from ..runtime.service import abort_prepared, is_trace_debug_enabled, new_conversation, prepare_run, start_run
from ..schemas import SendMessage
from ..settings import get_settings
from ..transport.sse import sse_stream
from .auth import current_user, owner_id_for, require_owned

router = APIRouter(prefix="/devices", tags=["devices"])

#: 与对面握手（配对）时的超时（秒）：对面不回应就别让界面干等。
PAIR_TIMEOUT = 15.0

#: 公开配对接口的限流窗口与配额（按 IP 计）。
PAIR_WINDOW_SECONDS = 60.0
PAIR_MAX_ATTEMPTS = device_service.PAIR_ATTEMPTS_PER_MINUTE

#: 限流表最多记多少个来源 IP（超过就整体清空，防内存无限增长）。
PAIR_MAX_TRACKED_IPS = 10_000

#: 进程内的限流计数（IP → 时间戳列表）。刻意放内存：这是防「6 位码被暴力猜」的
#: 护栏，重启清空无妨；跨实例部署时各自限流也够用。
_pair_attempts: dict[str, list[float]] = {}


# --- 请求 / 响应模型 --------------------------------------------------------


class PairingCodeResponse(BaseModel):
    """生成配对码的响应：明文只在这一次出现。"""

    code: str
    expires_at: datetime
    #: 话术直接带回来，省得前端自己拼。
    hint: str = (
        "在另一台机器「新建对话 → 选设备 → ＋配对新设备」，"
        "填入本机地址与这个配对码"
    )


class PairRequest(BaseModel):
    """用配对码换设备令牌（发给执行方）。"""

    code: str
    #: 来客自报的名字（默认「远程客户端」）：这是**对端**看到的本机名字。
    name: str = "远程客户端"
    platform: str = "unknown"
    capabilities: dict = Field(default_factory=dict)
    #: 来客自报的地址（可选）：执行方据此反向连回来（双向配对）。
    endpoint: str | None = None
    #: 来客自签的令牌（可选，双向配对）：执行方拿它向**来客**发起执行。
    #: 明文只在这一趟里出现一次，执行方加密落库；来客那边只留哈希。
    callback_token: str | None = None


class PairResponse(BaseModel):
    """配对结果：令牌明文**只在这里出现一次**。"""

    token: str
    device: dict
    #: 执行方（响应方）自己的身份：名字 / 平台 / 能力。
    #: 发起方靠它把对端登记成「有名字的设备」，而不是两边都叫「本机」。
    executor: dict = Field(default_factory=dict)


class RemoteRegisterRequest(BaseModel):
    """在发起方登记一台远程执行端。"""

    #: 执行方的地址（``http://host:port``）。
    endpoint: str
    #: 执行方给的配对码。
    code: str
    #: 用户给这台设备起的名字（界面上「配对新设备」表单里填的）。
    name: str | None = None
    platform: str | None = None
    #: 本机在**对端**可被访问的地址（双向配对时对端要靠它连回来）。
    #: 桌面端填局域网地址，网页端填当前站点的 origin。
    callback_endpoint: str | None = None


class DeviceRunRequest(BaseModel):
    """转发一轮执行（发给执行方）。"""

    #: 内核类型 id：执行方据此挑同类型的智能体来跑。
    agent_type_id: str
    prompt: str
    model: str | None = None
    title: str | None = None
    workspace_dir: str | None = None
    #: 执行方那条对话的 id（续接用）；为空表示在执行方新开一条。
    conversation_id: str | None = None
    #: 发起方选定的**执行方那边**的智能体 id（空 = 按内核类型挑）。
    agent_profile_id: str | None = None


class DeviceUpdate(BaseModel):
    """设备的可配置项。"""

    #: 「记住这台设备」：新建对话时默认选中它。
    pinned: bool | None = None
    #: 设备显示名（用户自己起的）。
    name: str | None = None


# --- 设备令牌鉴权 -----------------------------------------------------------


@dataclass(slots=True)
class DeviceGrant:
    """设备令牌鉴权的结果。"""

    #: 来客在执行方那边登记的授权行。
    device: Device
    #: 授权的归属用户（这一轮以谁的身份跑）。
    user: User | None


def _bearer(authorization: str | None) -> str | None:
    if authorization and authorization.startswith("Bearer "):
        return authorization[len("Bearer ") :]
    return None


async def device_grant(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> DeviceGrant:
    """设备令牌鉴权：把 ``dev_`` 令牌换成「哪个来客、归谁」。

    令牌无效 / 已吊销 / 不是执行授权，一律 401。
    """
    token = _bearer(authorization)
    if not token or not token.startswith(device_service.DEVICE_TOKEN_PREFIX):
        raise HTTPException(status_code=401, detail="需要设备令牌")
    digest = device_service.device_token_hash(token)
    async with SessionLocal() as session:
        device = await device_service.find_grant_device(session, token)
    if device is None or device.revoked_at is not None:
        raise HTTPException(status_code=401, detail="设备令牌无效或已吊销")
    if device.kind != "client" and device.peer_token_hash != digest:
        # 「remote」行的 ``token_hash`` 是**我出示**给对端的凭据，拿它来调用属于
        # 用错方向（自己进自己家门），直接拒绝；只有「对端出示给我」的那枚
        # （``peer_token_hash``）或老式 ``client`` 行才是入站授权。
        raise HTTPException(status_code=401, detail="这个令牌不能用来发起执行")
    user = await device_service.owner_of_device(device)
    return DeviceGrant(device=device, user=user)


def _too_many(request: Request) -> bool:
    """公开配对接口的按 IP 限流：窗口内超配额就拒绝。"""
    host = request.client.host if request.client else "unknown"
    # 表按 IP 累积；被大量伪造来源扫时整体清空，避免这张进程内表无限长大
    # （清空最多让攻击者多试几轮，不影响正常用户）。
    if len(_pair_attempts) > PAIR_MAX_TRACKED_IPS:
        _pair_attempts.clear()
    now = time.monotonic()
    hits = [t for t in _pair_attempts.get(host, []) if now - t < PAIR_WINDOW_SECONDS]
    if len(hits) >= PAIR_MAX_ATTEMPTS:
        _pair_attempts[host] = hits
        return True
    hits.append(now)
    _pair_attempts[host] = hits
    return False


# --- 公开接口 ---------------------------------------------------------------


@router.get("/info")
async def device_info() -> dict:
    """公开信息：让对面确认「这确实是个 Coda」，并知道自己该怎么配对。"""
    return {
        "app": "coda",
        "version": __version__,
        "auth_enabled": get_settings().auth_enabled,
        "pairing_supported": True,
        # 桌面壳「连接远程设备」要直接加载远端 UI，需要远端把 dev_ 令牌当登录态。
        # 旧版本（只有执行端转发）没有这个能力，桌面据此给出明确升级提示。
        "remote_ui_supported": True,
        "device": device_service.device_view(
            Device(
                id=device_service.LOCAL_DEVICE_ID,
                name=device_service.LOCAL_DEVICE_NAME,
                kind="local",
                platform=device_service.detect_platform(),
                status="online",
            )
        ),
    }


@router.post("/pair")
async def pair_device(
    payload: PairRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> PairResponse:
    """用配对码换设备令牌（**执行方**这一侧）。

    配对码一次性、5 分钟有效；这里再叠一层按 IP 限流，防 6 位码被暴力猜。

    **双向配对**：来客可以额外带上自己的地址（``endpoint``）与自签的令牌
    （``callback_token``）。带了就说明「我也想反向连你」—— 执行方于是也给来客登记一行
    ``kind="remote"``（地址 + 那枚令牌的哈希），两个方向就都能派活了。
    不带就退回到老行为（单方向：只有来客能派活给执行方）。
    """
    if _too_many(request):
        raise HTTPException(status_code=429, detail="配对尝试过于频繁，请稍后再试")
    try:
        code_row = await device_service.consume_pairing_code(session, payload.code)
    except DeviceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    token, _digest = device_service.issue_device_token()
    if payload.callback_token and payload.endpoint:
        # 双向：执行方也登记来客为「可派活的执行端」，凭来客自签的那枚令牌反向连回去。
        # 本行上两枚令牌各管一个方向：
        #   * ``token``（来客自签的那枚）= **我出示给来客**的凭据（加密落库）；
        #   * ``peer_token``（本机刚签的那枚）= **来客出示给我**的凭据（只留哈希）。
        device = await device_service.register_remote_device(
            session,
            code_row.owner_id,
            name=payload.name,
            endpoint=payload.endpoint,
            platform=payload.platform,
            capabilities=payload.capabilities,
            token=payload.callback_token,
            peer_token=token,
        )
        # 来客刚找上门来：先记一次在线，界面立刻能选它（否则要等下一轮探活）。
        await device_service.touch_device(session, device)
    else:
        device = await device_service.register_client_grant(
            session,
            code_row.owner_id,
            name=payload.name,
            token=token,
            platform=payload.platform,
            capabilities=payload.capabilities,
            endpoint=payload.endpoint,
        )
    await device_service.record_audit(
        session,
        code_row.owner_id,
        action="pair",
        device_id=device.id,
        detail=f"配对了「{device.name}」",
    )
    return PairResponse(
        token=token,
        device=device_service.device_view(device),
        # 把**本机**的身份报回去：发起方靠它把对端显示成「NAS」这类认得出的名字，
        # 而不是把来客自报的名字原样弹回来（那会让两边都显示成「本机」）。
        executor=await device_service.local_identity(session),
    )


# --- 用户接口 ---------------------------------------------------------------


@router.get("")
async def list_devices(
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """列出设备：执行端（本机 + 远程）与已授权的客户端。"""
    devices = await device_service.list_devices(session, owner_id_for(user))
    return {
        "devices": [device_service.device_view(device) for device in devices],
        "local_id": device_service.LOCAL_DEVICE_ID,
    }


@router.post("/pairing-codes", status_code=201, dependencies=[Depends(require_user_token)])
async def create_pairing_code(
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> PairingCodeResponse:
    """生成一次性配对码（**执行方**这一侧）：让别人来连我。

    同一个用户同时只留一枚有效码：生成新的就把旧的作废。
    """
    code = await device_service.create_pairing_code(session, owner_id_for(user))
    return PairingCodeResponse(
        code=code,
        expires_at=datetime.now(timezone.utc) + device_service.PAIRING_CODE_TTL,
    )


@router.post("/remote", status_code=201, dependencies=[Depends(require_user_token)])
async def register_remote_device(
    payload: RemoteRegisterRequest,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """登记一台远程执行端（**发起方**这一侧）。

    本机代为与对面握手：先探 ``/info`` 确认那确实是 Coda，再用配对码换令牌，
    令牌**加密**落库（转发每一轮都要出示它）。

    **双向配对**：握手时本机额外报上自己的地址与一枚自签的令牌，对面就能反向
    派活给本机 —— 两台设备从此互为执行端（详见 ``devices.service`` 里两枚令牌的分工）。
    """
    endpoint = payload.endpoint.strip().rstrip("/")
    if not endpoint.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="设备地址要以 http:// 或 https:// 开头")
    info = await _probe_info(endpoint)
    if info is None:
        raise HTTPException(status_code=502, detail=f"连不上设备（{endpoint}），确认它开着没")
    if not info.get("pairing_supported"):
        raise HTTPException(status_code=409, detail="对面这台设备不支持配对，请先升级它")
    #: 本机在**对端**那边显示的名字：主机名（不是「本机」—— 两边都叫「本机」等于没名字）。
    identity = await device_service.local_identity(session)
    local_device = await session.get(Device, device_service.LOCAL_DEVICE_ID)
    local_capabilities = (local_device.capabilities if local_device else {}) or {}
    #: 本机自签的一枚令牌：给对面拿着反向派活给本机（双向配对）。
    callback_token, _digest = device_service.issue_device_token()
    #: 本机在对端可被访问的地址：对端靠它反向连回来；没有就退回老行为（单方向）。
    callback_endpoint = (payload.callback_endpoint or "").strip().rstrip("/")
    mutual = bool(
        callback_endpoint
        and callback_endpoint.startswith(("http://", "https://"))
        # 回环地址对端根本连不上（开发模式的前端端口、桌面端的 127.0.0.1）：
        # 与其登记一个连不上的地址，不如老实退回单方向。
        and not _is_loopback_url(callback_endpoint)
    )
    try:
        async with httpx.AsyncClient(timeout=PAIR_TIMEOUT) as client:
            response = await client.post(
                f"{endpoint}/api/devices/pair",
                json={
                    "code": payload.code,
                    "name": identity.get("name") or "Coda 客户端",
                    "platform": identity.get("platform") or "unknown",
                    "capabilities": local_capabilities,
                    # 双向：带上本机的地址与自签令牌，对面才能反向派活。
                    "endpoint": callback_endpoint if mutual else None,
                    "callback_token": callback_token if mutual else None,
                },
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"配对失败：连不上设备（{exc}）") from None
    if response.status_code >= 400:
        raise HTTPException(
            status_code=response.status_code, detail=f"配对失败：{_response_detail(response)}"
        )
    data = response.json()
    token = data.get("token")
    if not isinstance(token, str) or not token:
        raise HTTPException(status_code=502, detail="对面没有返回设备令牌")
    remote_view = data.get("device") or {}
    #: 对面自报的身份：新版本会回 ``executor``（名字 / 平台 / 能力）；
    #: 老版本没有这一段，就退回用地址里的主机名（至少不是「本机」）。
    executor_view = data.get("executor") or {}
    peer_name = (
        payload.name
        or executor_view.get("name")
        or remote_view.get("name")
        or urlparse(endpoint).hostname
        or "远程设备"
    )
    device = await device_service.register_remote_device(
        session,
        owner_id_for(user),
        name=peer_name,
        endpoint=endpoint,
        platform=payload.platform or executor_view.get("platform") or "unknown",
        capabilities=executor_view.get("capabilities") or remote_view.get("capabilities") or {},
        token=token,
        # 双向：本机自签的那枚留给对面 —— 对面拿它向本机发起执行。
        peer_token=callback_token if mutual else None,
    )
    # 刚配上就先记一次在线：界面立刻能看到「在线」，而不是等下一轮心跳。
    await device_service.touch_device(session, device)
    await device_service.record_audit(
        session,
        owner_id_for(user),
        action="create",
        device_id=device.id,
        detail=f"登记了远程设备「{device.name}」",
    )
    return device_service.device_view(device)


@router.patch("/{device_id}")
async def update_device(
    device_id: str,
    payload: DeviceUpdate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """改设备的可配置项：显示名（用户自己起的）与「记住这台设备」。"""
    device = await session.get(Device, device_id)
    if device is None or device.kind == "local":
        raise HTTPException(status_code=404, detail="设备不存在")
    require_owned(device, user)
    changed = False
    if payload.name is not None:
        # 用户自己起的名字：清一色的「本机」最没用，起个能认出来的。
        name = payload.name.strip()
        if name:
            device.name = name[:120]
            changed = True
    if payload.pinned is not None:
        device.pinned = bool(payload.pinned)
        changed = True
    if changed:
        device.updated_at = datetime.now(timezone.utc)
        session.add(device)
        await session.commit()
        await session.refresh(device)
    return device_service.device_view(device)


@router.delete("/{device_id}", dependencies=[Depends(require_user_token)])
async def revoke_device(
    device_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """吊销一台设备：令牌立刻失效，历史对话仍能显示它当时的名字。"""
    device = await session.get(Device, device_id)
    if device is None or device.kind == "local":
        raise HTTPException(status_code=404, detail="设备不存在")
    require_owned(device, user)
    await device_service.revoke_device(session, device)
    await device_service.record_audit(
        session,
        owner_id_for(user),
        action="revoke",
        device_id=device.id,
        detail=f"吊销了「{device.name}」",
    )
    return {"ok": True}


@router.post("/{device_id}/probe")
async def probe_device(
    device_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """探一次远程设备：能连上就算在线（界面上的「连接」按钮走这里）。"""
    device = await session.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    if device.kind != "local":
        require_owned(device, user)
    if device.kind != "remote":
        return device_service.device_view(device)
    if await _probe_info(device.endpoint or "") is not None:
        await device_service.touch_device(session, device)
    else:
        device.status = "offline"
        session.add(device)
        await session.commit()
    return device_service.device_view(device)


@router.get("/{device_id}/audit")
async def device_audit(
    device_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """读设备的审计流水。"""
    device = await session.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    if device.kind != "local":
        require_owned(device, user)
    rows = await device_service.list_audit(session, owner_id_for(user), device_id=device_id)
    return {
        "events": [
            {
                "id": row.id,
                "action": row.action,
                "detail": row.detail,
                "conversation_id": row.conversation_id,
                "device_id": row.device_id,
                "created_at": row.created_at,
            }
            for row in rows
        ]
    }


@router.get("/{device_id}/agents")
async def list_device_agents(
    device_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """读一台设备上的智能体名单。

    绑到远程设备的对话，挑的应该是**那台设备上的**智能体 —— 这里把对面那台机器
    的名单代理回来（本机就直接读本地库）。

    名单是**只读**的：对面给什么就是什么（那是它的智能体 id，本地没有这行）。
    """
    device = await session.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    if device.kind == "local":
        # 本机：与「智能体」页同一口径（管理员看全部，别人只看自己的）。
        return {
            "agents": await _owned_agents(
                session, owner_id_for(user), include_all=user.role == "admin"
            )
        }
    require_owned(device, user)
    if device.kind != "remote":
        raise HTTPException(status_code=404, detail="设备不存在")
    token = device_service.device_token(device)
    if not token:
        raise HTTPException(status_code=409, detail="这台设备的令牌缺失，请重新配对")
    endpoint = (device.endpoint or "").rstrip("/")
    if not endpoint:
        raise HTTPException(status_code=409, detail="这台设备的地址缺失，请重新配对")
    try:
        async with httpx.AsyncClient(timeout=device_service.PROBE_TIMEOUT) as client:
            response = await client.get(
                f"{endpoint}/api/devices/agents",
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"读不到那台设备的智能体：{exc}") from None
    if response.status_code >= 400:
        raise HTTPException(
            status_code=response.status_code,
            detail=f"读不到那台设备的智能体：{_response_detail(response)}",
        )
    data = response.json()
    agents = data.get("agents") if isinstance(data, dict) else None
    return {"agents": agents if isinstance(agents, list) else []}


# --- 设备令牌接口（对面向我发起执行） ---------------------------------------


@router.get("/agents")
async def list_grant_agents(
    grant: Annotated[DeviceGrant, Depends(device_grant)],
    session: AsyncSession = Depends(get_session),
) -> dict:
    """列出**这台设备上**的智能体（设备令牌鉴权）。

    来客在「新建对话 → 选设备」时挑的应该是**那台设备上的**智能体，
    而不是本机的 —— 这份名单由执行方自己给。

    只给归属用户自己的智能体：对端不需要知道我这边还有谁在用。
    """
    return {"agents": await _owned_agents(session, grant.device.owner_id)}


async def _owned_agents(
    session: AsyncSession, owner_id: str | None, *, include_all: bool = False
) -> list[dict]:
    """取某个用户在这台机器上可用的智能体（执行方侧与代理侧共用一份口径）。

    ``include_all`` 只给**本机**的用户接口用（与 ``GET /api/agents`` 同一口径：
    管理员看全部）；设备令牌那一侧永远只看归属用户自己的 —— 来客只能用它的
    智能体跑，不许挑别人的。
    """
    rows = (
        await session.execute(
            select(AgentProfile)
            .where(AgentProfile.deleted_at.is_(None))
            .order_by(AgentProfile.created_at)
        )
    ).scalars().all()
    usable = [row for row in rows if row.enabled]
    if include_all:
        picked = usable
    else:
        # 精确归属：只给归属用户自己的行。``owner_id`` 为 ``None``（鉴权关闭 / 本机）
        # 时也只匹配无主行，绝不能退回到「别人的智能体」——那会让来客借身份越权。
        picked = [row for row in usable if row.owner_id == owner_id]
    return [
        {
            "id": row.id,
            "name": row.name,
            "type_id": row.type_id,
            "avatar_preset": row.avatar_preset,
            "avatar_file": row.avatar_file,
            "tagline": row.tagline,
            "model": row.model,
        }
        for row in picked
    ]


@router.post("/runs")
async def run_on_device(
    payload: DeviceRunRequest,
    grant: Annotated[DeviceGrant, Depends(device_grant)],
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    """在执行方跑一轮（来客通过设备令牌发起）。

    以**授权归属用户**的身份跑：用的是那边用户的智能体与网关凭据，
    来客只负责发指令，不碰凭据。
    """
    owner_id = grant.device.owner_id
    # 来客点名要哪一个智能体（「对话页选了对应设备的智能体」）时先解析出来；没点名就留给
    # 续接 / 新建逻辑按原对话或内核类型决定。
    explicit_profile = None
    if payload.agent_profile_id:
        # 只认归属用户自己的、没删掉、还能用的那一个。
        explicit_profile = await _named_profile(session, owner_id, payload.agent_profile_id)
        if explicit_profile is None:
            raise HTTPException(
                status_code=404,
                detail="指定的智能体不在我这边（可能已删除），请重新选一个",
            )
    conversation, profile = await _remote_conversation(
        session, payload, explicit_profile, owner_id
    )
    trace_enabled = await is_trace_debug_enabled(session, owner_id)
    try:
        prepared = await prepare_run(
            session,
            conversation.id,
            SendMessage(content=payload.prompt, workspace_dir=payload.workspace_dir),
            scenario=McpScenario.REMOTE,
            owner_id=owner_id,
            trace_enabled=trace_enabled,
        )
    except Exception as exc:  # noqa: BLE001 - 运行层的配置错误要变成可读的 409
        raise HTTPException(status_code=409, detail=str(exc)) from None
    try:
        start_run(prepared)
    except BaseException as exc:
        await abort_prepared(
            prepared, cancelled=isinstance(exc, asyncio.CancelledError)
        )
        raise

    async def event_source() -> AsyncIterator[dict]:
        async for event in prepared.run.subscribe():
            yield event

    return StreamingResponse(
        sse_stream(event_source()),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
            # 来客据此续接下一轮（远端对话 id）与取消这一轮（远端 run id）。
            "X-Coda-Conversation": prepared.conversation.id,
            "X-Coda-Run": prepared.run.id,
        },
    )


@router.post("/runs/{run_id}/cancel")
async def cancel_device_run(
    run_id: str,
    grant: Annotated[DeviceGrant, Depends(device_grant)],
) -> dict:
    """取消来客发起的那一轮。"""
    return {"ok": registry.cancel(run_id)}


# --- 内部辅助 ---------------------------------------------------------------


def _response_detail(response: httpx.Response) -> str:
    """把对面的错误响应读成人能看懂的一句话。"""
    try:
        payload = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail:
            return detail
    return f"HTTP {response.status_code}"


def _is_loopback_url(url: str) -> bool:
    """这个地址是不是回环（``127.0.0.1`` / ``localhost`` / ``[::1]``）—— 对端连不上。"""
    host = (urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1", ""}


async def _probe_info(endpoint: str) -> dict | None:
    """探一次对面是不是 Coda；连不上返回 ``None``（实现与后台探活共用一份）。"""
    return await device_service.probe_info(endpoint)


async def _named_profile(
    session: AsyncSession, owner_id: str | None, profile_id: str
) -> AgentProfile | None:
    """按 id 取一个**归属用户自己的**智能体；取不到（不存在 / 已删 / 不是他的）返回 ``None``。

    来客可以指定要用执行方那边的哪一个智能体，但不能指定别人的 —— 那是越权。
    """
    row = await session.get(AgentProfile, profile_id)
    if row is None or row.deleted_at is not None or not row.enabled:
        return None
    if row.owner_id != owner_id:
        return None
    return row


async def _pick_profile(
    session: AsyncSession, owner_id: str | None, type_id: str
) -> AgentProfile | None:
    """挑一个能跑这个内核的智能体：优先用归属用户自己的。"""
    rows = (
        await session.execute(
            select(AgentProfile).where(
                AgentProfile.type_id == type_id,
                AgentProfile.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    usable = [row for row in rows if row.enabled]
    if not usable:
        return None
    owned = [row for row in usable if row.owner_id == owner_id]
    if not owned:
        # 精确归属：没有自己的就用不了别人的（``None`` 只匹配无主行）。
        return None
    # 多个时优先用设为默认的那个（界面上的五角星）。
    owned.sort(key=lambda row: (not bool(row.is_default), row.created_at))
    return owned[0]


async def _remote_conversation(
    session: AsyncSession,
    payload: DeviceRunRequest,
    explicit_profile: AgentProfile | None,
    owner_id: str | None,
) -> tuple[Conversation, AgentProfile]:
    """取（续）或建执行方那条对话，并返回**本轮实际执行**的智能体。

    续接旧对话时必须核对「点名目标」与旧对话实际绑定的智能体是否一致：

    * 显式点名了别的智能体 → 409，绝不能继续以旧对话的智能体运行（会串身份 / 串历史）；
    * 没点名（旧客户端）→ 按旧对话实际绑定的 profile 重新校验，而不是随便挑一个同类型；
    * 跨归属一律 404。
    """
    if payload.conversation_id:
        conversation = await session.get(Conversation, payload.conversation_id)
        if conversation is None or conversation.owner_id != owner_id:
            raise HTTPException(status_code=404, detail="要续接的对话不存在")
        if explicit_profile is not None:
            if (
                conversation.agent_profile_id
                and conversation.agent_profile_id != explicit_profile.id
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "这条对话属于另一个智能体，不能改用点名的智能体继续；"
                        "请新建一条对话"
                    ),
                )
            profile = explicit_profile
        elif conversation.agent_profile_id:
            profile = await _named_profile(
                session, owner_id, conversation.agent_profile_id
            )
            if profile is None:
                raise HTTPException(
                    status_code=409,
                    detail="这条对话原来的智能体已不可用，请重新选择智能体",
                )
        else:
            profile = await _pick_profile(session, owner_id, payload.agent_type_id)
            if profile is None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"这边没有可用的「{payload.agent_type_id}」智能体，"
                        "先在「智能体」页建一个"
                    ),
                )
        if payload.model:
            conversation.model = payload.model
        session.add(conversation)
        await session.commit()
        return conversation, profile
    profile = explicit_profile or await _pick_profile(
        session, owner_id, payload.agent_type_id
    )
    if profile is None:
        raise HTTPException(
            status_code=409,
            detail=f"这边没有可用的「{payload.agent_type_id}」智能体，先在「智能体」页建一个",
        )
    conversation = new_conversation(profile, payload.title, payload.workspace_dir)
    conversation.owner_id = owner_id
    if payload.model:
        conversation.model = payload.model
    session.add(conversation)
    await session.commit()
    await session.refresh(conversation)
    return conversation, profile
