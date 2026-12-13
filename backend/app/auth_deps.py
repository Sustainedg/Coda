"""鉴权依赖项：解析请求里的 Bearer 令牌，返回当前用户。

刻意放在顶层 ``app/`` 而不是 ``app/api/`` 下：协作域（``app/collab/``）有架构守卫
禁止依赖 ``app.api.*``，但协作域的路由同样需要鉴权，所以这份依赖项必须住在协作域
允许依赖的层里（与 ``models`` / ``db`` / ``settings`` 同层）。

用户管理接口（登录 / 注册 / 用户 CRUD）仍在 ``app/api/auth.py``，那才是 ``api`` 层；
这里只提供「取当前用户」「要求管理员」「检查归属」「拒绝设备令牌发新凭据」四个
依赖项与虚拟管理员。

令牌有三类（都走 Authorization Bearer 头，按前缀区分）：

* 会话 JWT（登录 / 注册时签发，7 天过期，界面用）——吊销走 ``token_version`` 比对；
* 个人访问令牌 PAT（``pat_`` 前缀，长效不过期，MCP 服务器等程序化调用用，
  在「设置 → 账号」生成与吊销）——吊销就是清空 ``pat_hash``，按哈希查不到即 401；
* 设备令牌（``dev_`` 前缀，配对时签发，**远程桌面直接加载远端 UI** 时当登录态用）——
  按哈希查 ``devices`` 表，命中即返回配对时那个归属用户；吊销 / 归属用户被禁用即 401。

设备令牌能当登录态用，但**不能**再造设备令牌 / 配对码 / PAT（见
:func:`require_user_token`）：令牌被盗时不给横向续命的口子。
"""
from __future__ import annotations

import secrets
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Query, Request
from sqlalchemy import or_
from sqlmodel import select

from .auth import PAT_PREFIX, TokenError, parse_token, pat_hash
from .db import SessionLocal
from .devices import service as device_service
from .models import User
from .settings import get_settings

#: 虚拟管理员：鉴权关闭时所有接口视为管理员调用。id 用固定串，避免与真实用户 id 冲突。
_SYSTEM_USER = User(
    id="__system__",
    username="__system__",
    display_name="系统",
    role="admin",
    password_hash="",
    is_active=True,
)


async def current_user(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    access_token: Annotated[str | None, Query()] = None,
) -> User:
    """解析请求里的 Bearer 令牌，返回当前用户。

    鉴权关闭时返回虚拟管理员；令牌缺失 / 过期 / 无效时抛 401。

    ``access_token`` 查询参数只为 ``<img src>`` 这类**无法自定义请求头**的资源请求保留
    （对话工作目录里的图片、附件预览）。普通接口一律走 Authorization 头，不要把令牌
    拼进 URL —— URL 会进访问日志与浏览器历史。
    """
    settings = get_settings()
    if not settings.auth_enabled:
        return _SYSTEM_USER
    token = None
    if authorization and authorization.startswith("Bearer "):
        token = authorization[len("Bearer ") :]
    elif access_token:
        # 查询参数令牌只给「浏览器会自己发起的资源请求」用；普通接口一律走请求头。
        if "/files/" not in request.url.path:
            raise HTTPException(status_code=401, detail="令牌只能放在 Authorization 请求头里")
        token = access_token
    if not token:
        # 桌面本机模式：回环请求免令牌（浏览器直接打开 127.0.0.1 也能用，身份记到本机
        # owner 名下）。仍然挡住两件事：局域网地址（非回环）照样 401；本机其他进程
        # 虽然能访问，但这是「桌面单机」形态的已知取舍（settings.desktop_local 的说明）。
        if (
            settings.desktop_local
            and settings.desktop_session_token
            and request.client is not None
            and request.client.host in ("127.0.0.1", "::1", "localhost")
        ):
            return await _load_desktop_owner(request)
        raise HTTPException(status_code=401, detail="未登录或令牌缺失")
    # 桌面本机模式：Electron 每次启动注入的令牌 → 本机 owner（不是虚拟管理员）。
    # 仍保留 Bearer 校验，127.0.0.1 上的其他进程拿不到令牌照样 401。
    if (
        settings.desktop_local
        and settings.desktop_session_token
        # 用 bytes 比较：请求头可能带非 ASCII 字符，str 版本会抛 TypeError。
        and secrets.compare_digest(
            token.encode("utf-8"), settings.desktop_session_token.encode("utf-8")
        )
    ):
        return await _load_desktop_owner(request)
    if token.startswith(device_service.DEVICE_TOKEN_PREFIX):
        # 远程桌面把配对换来的设备令牌注入远端页面，远端 UI 的每个请求都带它。
        resolved = await device_service.authenticate_device_token(token)
        if resolved is None:
            raise HTTPException(status_code=401, detail="设备连接已失效，请重新配对")
        _device, device_user = resolved
        request.state.token_kind = "device"
        return device_user
    request.state.token_kind = "user"
    async with SessionLocal() as session:
        if token.startswith(PAT_PREFIX):
            # 长效个人访问令牌：库里按哈希找用户（256 位随机熵，哈希即唯一键），
            # 找不到 = 令牌无效或已被吊销（吊销就是清空 pat_hash，见 api/auth.py）。
            # 系统管理 MCP 使用另一列 ``builtin_mcp_pat_hash``，两列都认。
            digest = pat_hash(token)
            user = (
                await session.execute(
                    select(User).where(
                        or_(User.pat_hash == digest, User.builtin_mcp_pat_hash == digest)
                    )
                )
            ).scalars().first()
            if user is None or not user.is_active:
                raise HTTPException(status_code=401, detail="个人访问令牌无效或已吊销")
            return user
        # 会话 JWT：签名与过期在 parse_token 里校验。
        try:
            payload = parse_token(token)
        except TokenError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from None
        user_id = payload.get("sub")
        if not user_id:
            raise HTTPException(status_code=401, detail="令牌载荷不完整")
        user = await session.get(User, user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="用户不存在或已被禁用")
    # 改口令 / 重置口令会 +1：旧 JWT 即使未过期也不再有效。
    if payload.get("ver", 0) != (user.token_version or 0):
        raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录")
    return user


async def _load_desktop_owner(request: Request) -> User:
    """按启动时登记的 ``desktop_owner_id`` 载入本机 owner；没登记 / 已失效一律 401。"""
    owner_id = getattr(request.app.state, "desktop_owner_id", None)
    if not owner_id:
        raise HTTPException(status_code=401, detail="本机会话未初始化")
    async with SessionLocal() as session:
        owner = await session.get(User, owner_id)
    if owner is None or not owner.is_active:
        raise HTTPException(status_code=401, detail="本机用户不可用")
    return owner


async def require_admin(user: Annotated[User, Depends(current_user)]) -> User:
    """要求当前用户是管理员；否则 403。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


def require_user_token(authorization: Annotated[str | None, Header()] = None) -> None:
    """拒绝「设备令牌」做会发新凭据的操作（配对码 / 登记远程设备 / PAT / 改口令 / 用户管理）。

    设备令牌本身就是一把长效凭据：如果它能再造出新的配对码或 PAT，令牌一旦泄露
    就能横向续命、把临时盗用变成长期控制。普通业务接口不受影响 —— 远程 UI 要能正常用。

    这里直接看请求头前缀，而不是 ``request.state.token_kind``：FastAPI 的
    路由级 ``dependencies`` 会先于 ``current_user`` 求值，依赖它设置的状态会踩空。
    """
    # 鉴权关闭时本来所有请求都按管理员处理，没有「设备令牌」这层身份可谈。
    if not get_settings().auth_enabled:
        return
    if authorization and authorization.startswith(f"Bearer {device_service.DEVICE_TOKEN_PREFIX}"):
        raise HTTPException(
            status_code=403,
            detail="设备连接令牌不能执行这个操作，请在远端用自己的账号登录后再试",
        )


def owner_id_for(user: User) -> str | None:
    """写入资产时该记的 ``owner_id``：鉴权关闭时记空（老库语义），不要写虚拟管理员 id。

    这样之后把 ``CODA_AUTH_ENABLED`` 打开，存量行仍能被 ``backfill_ownership``
    回填给首任管理员，而不是留在一个永远登录不了的 ``__system__`` 名下。
    """
    return None if user.id == _SYSTEM_USER.id else user.id


def require_owned(row: Any, user: User) -> None:
    """检查某行资产是否属于当前用户；不属于则 404（不说 403，避免泄露「存在但无权」）。

    管理员跳过检查。鉴权关闭时 ``user`` 是虚拟管理员，同样跳过。
    """
    if user.role == "admin":
        return
    if getattr(row, "owner_id", None) != user.id:
        raise HTTPException(status_code=404, detail="资源不存在或无权访问")


def require_owned_strict(row: Any, user: User) -> None:
    """严格归属检查：**管理员也不豁免**（用于对话内容这类只属于本人的隐私数据）。

    与 :func:`require_owned` 的区别只有一点：管理员不能靠角色看到别人的行。
    比较用 :func:`owner_id_for`：鉴权关闭时返回 ``None``，正好匹配老库里
    ``owner_id`` 为空的对话。不满足一律 404。
    """
    if getattr(row, "owner_id", None) != owner_id_for(user):
        raise HTTPException(status_code=404, detail="资源不存在或无权访问")


__all__ = [
    "current_user",
    "require_admin",
    "require_user_token",
    "require_owned",
    "require_owned_strict",
    "owner_id_for",
    "_SYSTEM_USER",
]
