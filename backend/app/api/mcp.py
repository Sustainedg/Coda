"""MCP 服务器：统一编目、智能体分配与独立身份管理。

各内核已有的 MCP 配置由适配器只读扫描，与用户新建的「平台通用」服务器一起汇成一份
统一目录；智能体能挂哪些只能通过这里的分配关系获得（``agent_mcp_servers`` 表）。

三类形态：

* ``shared``：共享材料（env / headers），与升级前一致；
* ``none``：不配置任何鉴权材料；
* ``identity``：**独立身份** —— 服务本身只留地址，凭据按「身份」单独录入，
  一个智能体对同一服务只选一个身份（绑定指向身份，绝不指向当前那枚 Token）。

密钥永远只回键名与掩码；身份与凭据的接口也永远不回显明文。
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..agents import get_agent
from ..auth_deps import require_owned_strict
from ..db import get_session
from ..models import (
    AgentMcpServer,
    AgentProfile,
    McpIdentity,
    McpIdentityCredential,
    McpServer,
    User,
)
from ..runtime import mcp as mcp_service
from ..runtime import mcp_identities as identities
from ..runtime.mcp_common import normalize_endpoint
from ..schemas import (
    McpCredentialCreate,
    McpCredentialListRead,
    McpCredentialRead,
    McpIdentityBindingRead,
    McpIdentityCreate,
    McpIdentityListRead,
    McpIdentityRead,
    McpIdentityUpdate,
    McpIdentityVerifyRead,
    McpRescanResult,
    McpRoutePreviewItem,
    McpRoutePreviewRead,
    McpRoutePreviewRequest,
    McpServerCreate,
    McpServerDetail,
    McpServerRead,
    McpServerUpdate,
    McpVersionRequest,
)
from .auth import current_user, owner_id_for, require_owned

router = APIRouter(prefix="/mcp-servers", tags=["mcp"])


def _type_name(type_id: str | None) -> str | None:
    if not type_id:
        return None
    try:
        return get_agent(type_id).name
    except KeyError:
        return None


def _describe(row: McpServer, counts: dict[str, int]) -> McpServerRead:
    return McpServerRead(
        **mcp_service.read_view(
            row, used_by=counts.get(row.id, 0), type_name=_type_name(row.type_id)
        )
    )


async def _active_row(mcp_id: str, session: AsyncSession) -> McpServer:
    row = await mcp_service.get_row(session, mcp_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"MCP 服务器不存在：{mcp_id}")
    return row


def _require_visible(row: McpServer, user: User) -> None:
    """列表里能看到的行，详情 / 编辑入口也要能进。

    扫描来的服务器（``type_id`` 非空）是各内核配置的共享目录，所有登录用户可读；
    平台通用服务器按 ``owner_id`` 隔离。内置服务器按用户各播种一份，管理员也只能
    打开自己的那一份（系统管理 MCP 的 PAT 不跨用户共用）。写操作仍由
    ``_ensure_editable`` 拒绝扫描项。
    """
    if row.builtin_key is not None or row.auth_mode == "identity":
        require_owned_strict(row, user)
        return
    if row.type_id is None:
        require_owned(row, user)


def _fail(exc: mcp_service.McpError) -> HTTPException:
    """运行层错误 → HTTP 状态码；消息面向用户，不带 SQL 参数或上游正文。"""
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@router.get("")
async def list_mcp_servers(
    type_id: str | None = None,
    source_kind: str | None = None,
    available: bool | None = None,
    q: str | None = None,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """列出统一目录里的 MCP 服务器（可按来源内核 / 来源 / 可用性 / 关键词过滤）。

    非管理员只看到自己的平台通用服务器 + 各内核配置扫来的共享服务器；管理员看全部
    自定义服务器与扫描项，但内置服务器同样只看自己那一份（不跨用户展示重复副本）。

    请求带了 ``type_id`` 时，额外回答「这个内核能不能用独立身份」——
    没有内核信息时按 ``unknown``（没有证据就不开放）。
    """
    owner_id = None if user.role == "admin" else user.id
    rows = await mcp_service.list_rows(
        session,
        type_id=type_id,
        source_kind=source_kind,
        available=available,
        query=q,
        owner_id=owner_id,
        builtin_owner_id=owner_id_for(user),
        scope_builtins=True,
    )
    counts = await mcp_service.usage_counts(session, owner_id)
    support, reason = mcp_service.identity_support_for(type_id)
    return {
        "items": [_describe(row, counts).model_dump() for row in rows],
        "source_labels": mcp_service.SOURCE_LABELS,
        "identity_support": support,
        "support_reason": reason,
    }


@router.post("", status_code=201)
async def create_mcp_server(
    payload: McpServerCreate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """新建一个「平台通用」的 MCP 服务器（可分配给任意内核的智能体）。

    ``auth_mode="identity"`` 建的是「独立身份服务」：只留地址，凭据之后按身份录入。
    """
    try:
        row = await mcp_service.create_row(
            session,
            name=payload.name,
            slug=payload.slug,
            description=payload.description,
            transport=payload.transport,
            command=payload.command,
            args=payload.args,
            url=payload.url,
            env=payload.env,
            headers=payload.headers,
            enabled=payload.enabled,
            owner_id=owner_id_for(user),
            auth_mode=payload.auth_mode,
        )
    except mcp_service.McpError as exc:
        await session.rollback()
        raise _fail(exc) from None
    return _describe(row, {}).model_dump()


@router.post("/rescan")
async def rescan_mcp_servers(
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """重新扫描各内核配置里的 MCP 服务器，并同步到统一目录。"""
    result = await mcp_service.rescan(session, owner_id=owner_id_for(user))
    return McpRescanResult(**result).model_dump()


@router.post("/route-preview")
async def preview_mcp_routes(
    payload: McpRoutePreviewRequest,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """只读批量路由预览：给定内核与可见服务，返回逐项静态判断。

    不写库、不解密、不创建任务进度卡、不启动 CLI 或网络探针；客户端不能提交
    身份令牌、目标地址、归属或设备等字段（嵌套模型均 ``extra="forbid"``）。
    """
    unique_ids = list(dict.fromkeys(pair.mcp_server_id for pair in payload.pairs))
    rows = {
        row.id: row
        for row in (
            await session.execute(select(McpServer).where(McpServer.id.in_(unique_ids)))
        ).scalars().all()
    }
    # 先整批校验：不存在、已删、越权统一 404，不返回部分数据。
    for pair in payload.pairs:
        row = rows.get(pair.mcp_server_id)
        if row is None or row.deleted_at is not None:
            raise HTTPException(status_code=404, detail="资源不存在或无权访问")
        _require_visible(row, user)
    definitions: dict[str, Any] = {}
    items: list[McpRoutePreviewItem] = []
    for pair in payload.pairs:
        if pair.type_id not in definitions:
            try:
                definitions[pair.type_id] = get_agent(pair.type_id)
            except KeyError:
                definitions[pair.type_id] = None
        item = mcp_service.route_preview_for_row(
            rows[pair.mcp_server_id],
            pair.type_id,
            definition=definitions[pair.type_id],
        )
        # definition 为 None 时（内核已下线）上面的 helper 会再查一次注册表并回退，
        # 结果一致；这里显式覆盖 type_id 保证输出与请求完全一致。
        item["type_id"] = pair.type_id
        items.append(McpRoutePreviewItem(**item))
    return McpRoutePreviewRead(items=items).model_dump()


@router.get("/{mcp_id}")
async def get_mcp_server(
    mcp_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    row = await _active_row(mcp_id, session)
    _require_visible(row, user)
    counts = await mcp_service.usage_counts(
        session, None if user.role == "admin" else user.id
    )
    agents = await mcp_service.agents_using(session, mcp_id)
    if user.role != "admin" or row.auth_mode == "identity":
        # 共享的扫描项对所有登录用户可见，但「谁在用」只该列出自己的智能体。
        agents = [profile for profile in agents if profile.owner_id == owner_id_for(user)]
    detail = McpServerDetail(
        **_describe(row, counts).model_dump(),
        agents=[
            {"id": profile.id, "name": profile.name, "avatar": profile.avatar, "avatar_preset": profile.avatar_preset}
            for profile in agents
        ],
    )
    return detail.model_dump()


@router.patch("/{mcp_id}")
async def update_mcp_server(
    mcp_id: str,
    payload: McpServerUpdate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """更新一个平台通用的 MCP 服务器（扫描来的由内核配置说了算，改不了）。

    * 已保存的**认证方式锁定**：要换请新建一个服务并改绑；
    * 独立身份服务换地址要走「旧端点版本 + 明确确认」，换址后旧凭据据此失效。
    """
    row = await _active_row(mcp_id, session)
    _require_visible(row, user)
    stored_mode = str(row.auth_mode or "shared")
    if payload.auth_mode is not None and payload.auth_mode != stored_mode:
        raise HTTPException(
            status_code=409,
            detail="已保存的 MCP 服务不能切换认证方式；请新建一个服务并重新绑定",
        )
    try:
        # 独立身份服务：地址由用户维护，但要区分「首次配置」与「换址」。
        # * 首次配置（库里还没有地址）：不是换址，不需要确认，也不会让旧凭据失效；
        # * 换址：端点版本 +1，旧凭据据此失效（与凭据在同一事务里提交）。
        if stored_mode == "identity" and payload.url is not None:
            desired = payload.url.strip()
            current = (row.url or "").strip()
            if not current:
                if not desired:
                    raise mcp_service.McpError(
                        "独立身份服务需要填写服务器地址", status_code=422
                    )
                # 地址按端点规则规范化：拒绝 userinfo / query / fragment，
                # 非回环地址只允许 HTTPS；内置服务声明的路径约定（例如 Memora 的
                # /mcp/agent）也在同一处校验。规范化结果写回请求，供下面统一落库。
                normalized, _origin = mcp_service.normalize_server_endpoint(row, desired)
                payload = payload.model_copy(update={"url": normalized})
            else:
                same_endpoint = desired == current
                if not same_endpoint:
                    current_norm, _ = normalize_endpoint(current)
                    requested_norm, _ = mcp_service.normalize_server_endpoint(row, desired)
                    same_endpoint = current_norm == requested_norm
                if not same_endpoint:
                    if not payload.confirm_endpoint_change:
                        raise mcp_service.McpError(
                            "更换服务器地址需要明确确认", status_code=409
                        )
                    if payload.expected_endpoint_revision is None:
                        raise mcp_service.McpError(
                            "更换服务器地址需要带上当前的地址版本", status_code=409
                        )
                    row = await identities.change_endpoint(
                        session,
                        owner_id=owner_id_for(user),
                        server_id=row.id,
                        expected_endpoint_revision=payload.expected_endpoint_revision,
                        url=payload.url,
                        confirm=True,
                    )
                # 换址由 change_endpoint 写好地址；规范化后等价（例如仅末尾斜杠不同）
                # 视为未换址。两种情况都不再用请求里的 url 覆盖服务行。
                payload = payload.model_copy(update={"url": None})
        row = await mcp_service.update_row(
            session,
            row,
            name=payload.name,
            slug=payload.slug,
            description=payload.description,
            transport=payload.transport,
            command=payload.command,
            args=payload.args,
            url=payload.url,
            env=payload.env,
            headers=payload.headers,
            enabled=payload.enabled,
            owner_id=row.owner_id,
            # 独立身份服务：换址与字段更新要在**同一事务**里提交（由本入口提交）。
            # 其它服务沿用原来的行为：运行层自己提交。
            commit=stored_mode != "identity",
        )
        if stored_mode == "identity":
            # 换址与字段更新在同一事务里提交。
            await session.commit()
            await session.refresh(row)
    except mcp_service.McpError as exc:
        await session.rollback()
        raise _fail(exc) from None
    counts = await mcp_service.usage_counts(
        session, None if user.role == "admin" else user.id
    )
    return _describe(row, counts).model_dump()


@router.delete("/{mcp_id}", status_code=204)
async def delete_mcp_server(
    mcp_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> Response:
    """删除一个平台通用的 MCP 服务器（软删除）。

    仍被**未删除**的智能体引用时返回 409：先解除分配，避免那些智能体运行时悄悄少了一组工具。
    服务下还有独立身份时同样 409：身份带着本人的授权，不能顺手删掉。
    """
    row = await _active_row(mcp_id, session)
    _require_visible(row, user)
    used = await mcp_service.agents_using(session, row.id)
    if user.role != "admin" or row.auth_mode == "identity":
        used = [profile for profile in used if profile.owner_id == owner_id_for(user)]
    if used:
        names = "、".join(profile.name for profile in used[:5])
        raise HTTPException(
            status_code=409,
            detail=f"还有 {len(used)} 个智能体挂着这个 MCP 服务器（{names}），请先解除分配再删除",
        )
    try:
        await mcp_service.delete_row(session, row)
    except mcp_service.McpError as exc:
        await session.rollback()
        raise _fail(exc) from None
    return Response(status_code=204)


# --- 独立身份 -----------------------------------------------------------------
#
# 「服务 / 身份 / 凭据 / 绑定」四者分离。身份接口的路径都以
# ``/mcp-servers/{服务 id}/identities`` 开头：每个入口都要核对
# **当前用户 → 服务 → 身份 → 凭据** 这一整条父子关系，对不上一律 404。


async def _identity_service(
    mcp_id: str, session: AsyncSession, user: User
) -> McpServer:
    """取「本人的」独立身份服务；不是本人或不是身份服务一律 404 / 422。"""
    row = await mcp_service.get_row(session, mcp_id)
    if row is None or row.deleted_at is not None:
        raise HTTPException(status_code=404, detail="MCP 服务器不存在")
    require_owned_strict(row, user)
    if str(row.auth_mode or "shared") != "identity":
        raise HTTPException(
            status_code=422, detail="这个 MCP 服务不是独立身份服务，不能管理身份"
        )
    return row


def _credential_read(credential: McpIdentityCredential) -> McpCredentialRead:
    """凭据的对外投影：固定掩码，绝不为展示解密。"""
    return McpCredentialRead(**identities.credential_view(credential))


async def _identity_read(
    session: AsyncSession, identity: McpIdentity, server: McpServer
) -> McpIdentityRead:
    """身份的对外投影（不含任何秘密）。"""
    active = await identities.active_credential(session, identity)
    credentials = await identities.list_credentials(session, identity)
    state = identities.identity_state(
        identity, server, active=active, credentials=credentials
    )
    verified_at = active.verified_at if active is not None else None
    if verified_at is None:
        for credential in credentials:
            if credential.verified_at is not None:
                verified_at = credential.verified_at
                break
    bindings: list[McpIdentityBindingRead] = []
    for link in await identities.identity_bindings(session, identity):
        profile = await session.get(AgentProfile, link.agent_profile_id)
        if profile is None or profile.owner_id != identity.owner_id:
            # 只列本人的占用；别人的智能体不在这里露面。
            continue
        bindings.append(
            McpIdentityBindingRead(
                profile_id=profile.id,
                name=profile.name,
                deleted=profile.deleted_at is not None,
                mcp_revision=int(profile.mcp_revision or 0),
            )
        )
    return McpIdentityRead(
        id=identity.id,
        mcp_server_id=identity.mcp_server_id,
        name=identity.name,
        enabled=bool(identity.enabled),
        version=int(identity.version or 1),
        state=state,
        verified_at=verified_at,
        updated_at=identity.updated_at,
        active_credential=_credential_read(active) if active is not None else None,
        bindings=bindings,
    )


@router.get("/{mcp_id}/identities")
async def list_mcp_identities(
    mcp_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """列出这个服务下的独立身份（只含本人的）。"""
    server = await _identity_service(mcp_id, session, user)
    try:
        rows = await identities.list_identities(session, owner_id_for(user), mcp_id)
    except mcp_service.McpError as exc:
        raise _fail(exc) from None
    items = [await _identity_read(session, row, server) for row in rows]
    return McpIdentityListRead(items=items).model_dump()


@router.post("/{mcp_id}/identities", status_code=201)
async def create_mcp_identity(
    mcp_id: str,
    payload: McpIdentityCreate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """新建一个身份，并录入它的**第一枚**凭据。"""
    server = await _identity_service(mcp_id, session, user)
    try:
        identity = await identities.create_identity(
            session,
            owner_id=owner_id_for(user),
            server_id=mcp_id,
            expected_endpoint_revision=payload.expected_endpoint_revision,
            name=payload.name,
            label=payload.label,
            token=payload.token.get_secret_value(),
            expires_at=payload.expires_at,
            verifier=identities.verifier_for(server),
        )
        await session.commit()
        await session.refresh(identity)
    except mcp_service.McpError as exc:
        await session.rollback()
        raise _fail(exc) from None
    return (await _identity_read(session, identity, server)).model_dump()


@router.patch("/{mcp_id}/identities/{identity_id}")
async def update_mcp_identity(
    mcp_id: str,
    identity_id: str,
    payload: McpIdentityUpdate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """改身份的名字或启用状态（只允许这两项）。"""
    server = await _identity_service(mcp_id, session, user)
    try:
        identity = await identities.update_identity(
            session,
            owner_id=owner_id_for(user),
            server_id=mcp_id,
            identity_id=identity_id,
            version=payload.version,
            name=payload.name,
            enabled=payload.enabled,
        )
        await session.commit()
        await session.refresh(identity)
    except mcp_service.McpError as exc:
        await session.rollback()
        raise _fail(exc) from None
    return (await _identity_read(session, identity, server)).model_dump()


@router.delete("/{mcp_id}/identities/{identity_id}", status_code=204)
async def delete_mcp_identity(
    mcp_id: str,
    identity_id: str,
    version: int,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> Response:
    """删除一个身份（软删除）：清掉它的凭据密文并退役凭据。

    仍被智能体占用时返回 409：占用必须由本人显式解除。
    """
    server = await _identity_service(mcp_id, session, user)
    try:
        await identities.delete_identity(
            session,
            owner_id=owner_id_for(user),
            server_id=mcp_id,
            identity_id=identity_id,
            version=version,
        )
        await session.commit()
    except mcp_service.McpError as exc:
        await session.rollback()
        raise _fail(exc) from None
    return Response(status_code=204)


@router.get("/{mcp_id}/identities/{identity_id}/credentials")
async def list_mcp_credentials(
    mcp_id: str,
    identity_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """列出这个身份下的凭据（固定掩码，不回显明文）。"""
    server = await _identity_service(mcp_id, session, user)
    try:
        identity = await identities.load_identity(
            session, owner_id_for(user), mcp_id, identity_id
        )
        rows = await identities.list_credentials(session, identity)
    except mcp_service.McpError as exc:
        raise _fail(exc) from None
    return McpCredentialListRead(
        version=int(identity.version or 1),
        items=[_credential_read(row) for row in rows],
    ).model_dump()


@router.post("/{mcp_id}/identities/{identity_id}/credentials", status_code=201)
async def add_mcp_credential(
    mcp_id: str,
    identity_id: str,
    payload: McpCredentialCreate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """补录一枚凭据（同主体的新钥匙；提交后是「待用」，要显式激活）。"""
    server = await _identity_service(mcp_id, session, user)
    try:
        await identities.add_credential(
            session,
            owner_id=owner_id_for(user),
            server_id=mcp_id,
            identity_id=identity_id,
            version=payload.version,
            label=payload.label,
            token=payload.token.get_secret_value(),
            expires_at=payload.expires_at,
            verifier=identities.verifier_for(server),
        )
        await session.commit()
        identity = await identities.load_identity(
            session, owner_id_for(user), mcp_id, identity_id
        )
        await session.refresh(identity)
    except mcp_service.McpError as exc:
        await session.rollback()
        raise _fail(exc) from None
    return (await _identity_read(session, identity, server)).model_dump()


@router.post("/{mcp_id}/identities/{identity_id}/credentials/{credential_id}/activate")
async def activate_mcp_credential(
    mcp_id: str,
    identity_id: str,
    credential_id: str,
    payload: McpVersionRequest,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """把一枚待用凭据切成当前生效的那一枚（原 active 转待用）。"""
    server = await _identity_service(mcp_id, session, user)
    try:
        identity = await identities.activate_credential(
            session,
            owner_id=owner_id_for(user),
            server_id=mcp_id,
            identity_id=identity_id,
            version=payload.version,
            credential_id=credential_id,
            verifier=identities.verifier_for(server),
        )
        await session.commit()
        await session.refresh(identity)
    except mcp_service.McpError as exc:
        await session.rollback()
        raise _fail(exc) from None
    return (await _identity_read(session, identity, server)).model_dump()


@router.delete(
    "/{mcp_id}/identities/{identity_id}/credentials/{credential_id}", status_code=204
)
async def retire_mcp_credential(
    mcp_id: str,
    identity_id: str,
    credential_id: str,
    version: int,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> Response:
    """停用（退役）一枚凭据：清密文、写退役时间。

    退役当前那枚之后，这个身份就没有可用钥匙了（**不会**自动挑另一枚顶上）。
    """
    await _identity_service(mcp_id, session, user)
    try:
        await identities.retire_credential(
            session,
            owner_id=owner_id_for(user),
            server_id=mcp_id,
            identity_id=identity_id,
            version=version,
            credential_id=credential_id,
        )
        await session.commit()
    except mcp_service.McpError as exc:
        await session.rollback()
        raise _fail(exc) from None
    return Response(status_code=204)


@router.post("/{mcp_id}/identities/{identity_id}/verify")
async def verify_mcp_identity(
    mcp_id: str,
    identity_id: str,
    payload: McpVersionRequest,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """显式重验：当前那枚凭据现在还是不是同一个主体。

    成功返回身份与本次看到的项目摘要（只读，不落库）。
    """
    server = await _identity_service(mcp_id, session, user)
    try:
        identity, projects = await identities.verify_identity(
            session,
            owner_id=owner_id_for(user),
            server_id=mcp_id,
            identity_id=identity_id,
            version=payload.version,
            verifier=identities.verifier_for(server),
        )
        await session.commit()
        await session.refresh(identity)
    except mcp_service.McpError as exc:
        await session.rollback()
        raise _fail(exc) from None
    return McpIdentityVerifyRead(
        identity=(await _identity_read(session, identity, server)).model_dump(),
        projects=[project.to_dict() for project in projects],
    ).model_dump()


@router.delete("/{mcp_id}/identities/{identity_id}/bindings/{profile_id}", status_code=204)
async def release_mcp_identity_binding(
    mcp_id: str,
    identity_id: str,
    profile_id: str,
    version: int,
    expected_revision: int,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> Response:
    """解除一个**已软删**智能体对身份的占用。

    活跃智能体走整表分配接口（``PUT /api/agents/{id}/mcp-servers``），
    不能用这个入口只删一行 —— 否则知识库那边会与这里不一致（T13 同步）。
    """
    await _identity_service(mcp_id, session, user)
    try:
        identity = await identities.load_identity(
            session, owner_id_for(user), mcp_id, identity_id
        )
    except mcp_service.McpError as exc:
        raise _fail(exc) from None
    if int(identity.version or 1) != int(version):
        raise HTTPException(status_code=409, detail="身份已被修改，请刷新后重试")
    profile = await session.get(AgentProfile, profile_id)
    if profile is None or profile.owner_id != identity.owner_id:
        raise HTTPException(status_code=404, detail="资源不存在或无权访问")
    if profile.deleted_at is None:
        raise HTTPException(
            status_code=409,
            detail="这个智能体还在使用中，请在智能体页解绑，或先删除它",
        )
    link = (
        await session.execute(
            select(AgentMcpServer).where(
                AgentMcpServer.agent_profile_id == profile.id,
                AgentMcpServer.mcp_server_id == mcp_id,
                AgentMcpServer.identity_id == identity_id,
            )
        )
    ).scalars().first()
    if link is None:
        raise HTTPException(status_code=404, detail="这个智能体并没有占用该身份")
    try:
        current = await mcp_service.bindings_for_profile(session, profile.id)
        remaining = [
            item
            for item in current
            if not (item.mcp_server_id == mcp_id and item.identity_id == identity_id)
        ]
        await mcp_service.set_agent_mcp_bindings(
            session,
            profile,
            remaining,
            owner_id=identity.owner_id,
            builtin_owner_id=identity.owner_id,
            expected_revision=expected_revision,
            # 这个智能体已经软删：解除占用是它唯一的归宿。
            allow_deleted=True,
        )
        await session.commit()
    except mcp_service.McpError as exc:
        await session.rollback()
        raise _fail(exc) from None
    return Response(status_code=204)
