"""智能体接口：人格 + 内核 + 网关 + 模型 + 技能分配。

智能体是用户配置与使用的最小单位（原「角色」与「智能体实例」合并而来），
它引用一个网关（密钥的唯一来源）与一个内核适配器（``type_id``）。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import avatars, knowledge_base
from ..agents import AgentContext, AgentDefinition, get_agent as get_definition
from ..agents.base import Availability
from ..builtin_mcp import builtin_by_key
from ..credentials import CredentialError
from ..credentials import reads as credential_reads
from ..db import SessionLocal, get_session
from ..settings import get_settings
from ..models import (
    AgentCredential,
    AgentMcpServer,
    AgentProfile,
    AgentSkill,
    Credential,
    CustomKernel,
    Gateway,
    McpIdentity,
    McpServer,
    Skill,
    User,
)
from ..persona import MAX_MEMORY_CHARS
from ..runtime import agent_memory
from ..runtime import availability as availability_service
from ..runtime import credentials as credential_service
from ..runtime import kernel_network
from ..runtime import mcp as mcp_service
from ..runtime import memory_settings as memory_service
from ..runtime import skills as skill_service
from ..runtime.gateway import bind_gateway
from ..runtime.profile_snapshot import freeze_before_edit
from ..schemas import (
    AgentCredentialBrief,
    AgentMcpBrief,
    AgentMcpUpdate,
    AgentProfileCreate,
    AgentProfileRead,
    AgentProfileUpdate,
    AgentSkillBrief,
    AgentSkillsUpdate,
    AgentTestResult,
    AttachmentUpload as AvatarUpload,
)
from .auth import current_user, owner_id_for, require_owned

router = APIRouter(prefix="/agents", tags=["agents"])

logger = logging.getLogger(__name__)

#: 不阻塞响应的后台任务集合。asyncio 只对任务持弱引用，不保存引用可能被提前回收；
#: 任务结束后自动移出，避免集合无限增长。
_background_tasks: set[asyncio.Task[None]] = set()


def _spawn_background(coro: Coroutine[Any, Any, None]) -> None:
    """启动后台任务并保留引用（用于保存后的知识库预热等一次性动作）。"""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _warn_memory_length(profile: AgentProfile) -> None:
    """记忆超软上限只提醒不拦截：记忆每轮占上下文，写得越长历史窗口越小。

    警告打在保存接口（低频）而不是 ``persona.compose_system_prompt``（被估算点
    定时轮询，在那里打会刷屏）——见方案 §2.6。
    """
    for label, value in (("核心记忆", profile.core_memory), ("用户偏好", profile.user_preferences)):
        if len(value or "") > MAX_MEMORY_CHARS:
            logger.warning(
                "智能体 %s 的「%s」有 %d 字，超过建议上限 %d 字；记忆不参与压缩折叠，"
                "过长会挤占对话历史的可用窗口",
                profile.id,
                label,
                len(value),
                MAX_MEMORY_CHARS,
            )


def _validate_memory_capability(definition: AgentDefinition) -> None:
    """知识库靠 MCP 挂载：内核不支持 MCP 时不能开启，否则模型根本看不到工具。"""
    if not definition.capabilities.mcp:
        raise HTTPException(
            status_code=422,
            detail=f"内核「{definition.name}」不支持 MCP，无法启用知识库；请换一个支持 MCP 的内核",
        )


async def _ensure_memory_project(profile: AgentProfile) -> None:
    """启用 / 切换模式时把项目准备好，失败直接回 422（别让用户以为已经生效）。"""
    if not knowledge_base.uses_basic_memory(profile):
        return
    try:
        await agent_memory.ensure_project(profile)
    except memory_service.MemoryNotInstalledError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"知识库尚未安装，无法启用：{exc}",
        ) from None
    except memory_service.MemorySettingsError as exc:
        raise HTTPException(status_code=422, detail=f"知识库项目准备失败：{exc}") from None
    if knowledge_base.memory_mode(profile) == "shared":
        # 共享库用常驻 HTTP MCP：保存后立刻后台预热，第一次对话也不用等冷启动。
        _spawn_background(agent_memory.warm_shared())


def _availability(profile: AgentProfile, statuses: dict[str, Availability]) -> Availability | None:
    try:
        get_definition(profile.type_id)
    except KeyError:
        return None
    return statuses.get(profile.type_id)


async def _gateway_for(profile: AgentProfile, session: AsyncSession) -> Gateway | None:
    if not profile.gateway_id:
        return None
    return await session.get(Gateway, profile.gateway_id)


async def _skill_briefs(
    profile_id: str, session: AsyncSession, owner_id: str | None = None
) -> list[AgentSkillBrief]:
    links = (
        await session.execute(
            select(AgentSkill).where(AgentSkill.agent_profile_id == profile_id).order_by(AgentSkill.position)
        )
    ).scalars().all()
    if not links:
        return []
    ids = [link.skill_id for link in links]
    rows = {
        row.id: row
        for row in (await session.execute(select(Skill).where(Skill.id.in_(ids)))).scalars().all()
    }
    briefs: list[AgentSkillBrief] = []
    for skill_id in ids:
        row = rows.get(skill_id)
        if row is None:
            continue
        # 用户技能库按用户隔离：旧分配关系里指向别人技能的条目不再展示。
        if row.owner_id is not None and row.owner_id != owner_id:
            continue
        briefs.append(
            AgentSkillBrief(
                id=row.id,
                name=row.name,
                type_id=row.type_id,
                source_kind=row.source_kind,
                available=row.available,
            )
        )
    return briefs


async def _mcp_briefs(
    profile_id: str,
    type_id: str,
    session: AsyncSession,
    *,
    viewer: User,
    hide_identity: bool,
) -> list[AgentMcpBrief]:
    """智能体挂着的 MCP 服务器摘要（只有名字、标识、开关与身份，没有密钥）。

    ``hide_identity=True`` 时**不带**身份摘要：管理员读别人的智能体时，
    不能通过这个读模型看到（更不能回写）他人的独立授权。
    """
    links = (
        await session.execute(
            select(AgentMcpServer)
            .where(AgentMcpServer.agent_profile_id == profile_id)
            .order_by(AgentMcpServer.position)
        )
    ).scalars().all()
    if not links:
        return []
    ids = [link.mcp_server_id for link in links]
    rows = {
        row.id: row
        for row in (await session.execute(select(McpServer).where(McpServer.id.in_(ids)))).scalars().all()
    }
    identity_ids = [] if hide_identity else [link.identity_id for link in links if link.identity_id]
    identities = {
        row.id: row
        for row in (
            (
                await session.execute(
                    select(McpIdentity).where(
                        McpIdentity.id.in_(set(identity_ids)),
                        McpIdentity.owner_id == owner_id_for(viewer),
                        McpIdentity.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
    } if identity_ids else {}
    # 身份状态批量算一次（凭据表只查一遍）。
    states = await mcp_service.identity_states(
        session,
        [
            (identities[link.identity_id], rows[link.mcp_server_id])
            for link in links
            if link.identity_id
            and link.identity_id in identities
            and link.mcp_server_id in rows
        ],
    )
    briefs: list[AgentMcpBrief] = []
    try:
        definition = get_definition(type_id)
    except KeyError:
        definition = None
    for link in links:
        mcp_id = link.mcp_server_id
        row = rows.get(mcp_id)
        if row is None:
            continue
        identity = identities.get(link.identity_id) if link.identity_id else None
        preset = builtin_by_key(row.builtin_key)
        briefs.append(
            AgentMcpBrief(
                id=row.id,
                name=row.name,
                slug=row.slug,
                transport=row.transport,
                type_id=row.type_id,
                available=row.available,
                enabled=row.enabled,
                identity_id=(
                    identity.id if identity is not None and not hide_identity else None
                ),
                identity_name=(
                    identity.name if identity is not None and not hide_identity else None
                ),
                identity_state=(
                    states.get(identity.id)
                    if identity is not None and not hide_identity
                    else None
                ),
                memory_provider=preset.memory_provider if preset is not None else None,
                route_preview=mcp_service.route_preview_for_row(
                    row, type_id, definition=definition
                ),
            )
        )
    return briefs


async def _credential_briefs(profile_id: str, session: AsyncSession) -> list[AgentCredentialBrief]:
    """智能体引用到的凭据摘要（只有名字、说明与掩码）。"""
    rows = await credential_service.linked_rows(session, profile_id)
    return [AgentCredentialBrief(**item) for item in credential_reads(rows)]


async def _to_read(
    profile: AgentProfile,
    session: AsyncSession,
    availability: Availability | None = None,
    *,
    viewer: User,
) -> AgentProfileRead:
    type_name = runtime = None
    try:
        definition = get_definition(profile.type_id)
        type_name, runtime = definition.name, definition.runtime.value
    except KeyError:
        availability = None
    gateway = await _gateway_for(profile, session)
    briefs = await _skill_briefs(profile.id, session, profile.owner_id)
    # 管理员读别人的智能体时隐藏身份摘要（不能借此看到或回写他人的独立授权）。
    hide_identity = profile.owner_id != owner_id_for(viewer)
    mcp_briefs = await _mcp_briefs(
        profile.id, profile.type_id, session, viewer=viewer, hide_identity=hide_identity
    )
    credentials = await _credential_briefs(profile.id, session)
    identity_support, identity_reason = mcp_service.identity_support_for(profile.type_id)
    return AgentProfileRead(
        id=profile.id,
        owner_id=profile.owner_id,
        name=profile.name,
        avatar=profile.avatar,
        avatar_preset=profile.avatar_preset,
        avatar_file=profile.avatar_file,
        tagline=profile.tagline,
        description=profile.description,
        system_prompt=profile.system_prompt,
        # 记忆两字段必须在这里显式透传：AgentProfileRead 靠手工构造而非 from_attributes
        # 自动转，漏了读取接口就不回传——前端 state 初始化成空串、整包 PATCH 一保存，
        # 记忆就被静默清空（方案 §2.1 的事故链条）。
        user_preferences=profile.user_preferences or "",
        core_memory=profile.core_memory or "",
        memory_enabled=bool(profile.memory_enabled),
        memory_mode=knowledge_base.memory_mode(profile),
        memory_provider=knowledge_base.memory_provider(profile),
        type_id=profile.type_id,
        gateway_id=profile.gateway_id,
        account_id=profile.account_id,
        model=profile.model,
        options=profile.options or {},
        enabled=profile.enabled,
        is_default=profile.is_default,
        group_name=profile.group_name or "",
        created_at=profile.created_at,
        updated_at=profile.updated_at,
        type_name=type_name,
        runtime=runtime,
        availability=availability.to_dict() if availability else None,
        gateway_name=gateway.name if gateway else None,
        gateway_base_url=gateway.base_url if gateway else None,
        gateway_kind=gateway.kind if gateway else None,
        gateway_api_key_set=bool(gateway and gateway.api_key_encrypted),
        credentials=credentials,
        skill_ids=[brief.id for brief in briefs],
        skills=briefs,
        mcp_ids=[brief.id for brief in mcp_briefs],
        mcp_servers=mcp_briefs,
        # 分配版本：双向整表编辑用它做条件更新（缺字段会让前端整包 PATCH 静默清空）。
        mcp_revision=int(profile.mcp_revision or 0),
        # 这个内核能不能用「独立身份」：能力判断只有适配器一处来源。
        mcp_identity_support=identity_support,
        mcp_identity_reason=identity_reason,
    )


async def _has_default(session: AsyncSession, owner_id: str | None) -> bool:
    stmt = select(AgentProfile.id).where(
        AgentProfile.is_default == True,  # noqa: E712
        AgentProfile.deleted_at.is_(None),
    )
    if owner_id is not None:
        stmt = stmt.where(AgentProfile.owner_id == owner_id)
    return (await session.execute(stmt.limit(1))).first() is not None


async def _clear_other_defaults(keep_id: str, session: AsyncSession, owner_id: str | None) -> None:
    """每个用户各自只有一颗五角星：点亮自己的同时把同一用户其它智能体的星摘掉。"""
    stmt = update(AgentProfile).where(AgentProfile.id != keep_id)
    if owner_id is not None:
        stmt = stmt.where(AgentProfile.owner_id == owner_id)
    await session.execute(stmt.values(is_default=False))


async def _promote_default(session: AsyncSession, owner_id: str | None) -> None:
    """默认智能体被删掉后补一颗星，免得「新建对话」突然没得用（按用户分别补）。"""
    if await _has_default(session, owner_id):
        return
    stmt = select(AgentProfile).where(AgentProfile.deleted_at.is_(None))
    if owner_id is not None:
        stmt = stmt.where(AgentProfile.owner_id == owner_id)
    nxt = (
        await session.execute(
            stmt.order_by(AgentProfile.enabled.desc(), AgentProfile.created_at).limit(1)
        )
    ).scalars().first()
    if nxt is None:
        return
    nxt.is_default = True
    session.add(nxt)


async def _active_profile(profile_id: str, session: AsyncSession) -> AgentProfile:
    """取一个**未删除**的智能体；软删除过的一律按不存在处理。"""
    profile = await session.get(AgentProfile, profile_id)
    if profile is None or profile.deleted_at is not None:
        raise HTTPException(status_code=404, detail="智能体不存在")
    return profile


async def _require_gateway(
    gateway_id: str | None, session: AsyncSession, user: User
) -> Gateway | None:
    """智能体引用的网关必须可用：官方链路所有人可选，自定义网关只能是自己的（管理员不限）。"""
    if not gateway_id:
        return None
    gateway = await session.get(Gateway, gateway_id)
    if gateway is None or gateway.deleted_at is not None:
        raise HTTPException(status_code=422, detail="指定的网关不存在")
    if user.role != "admin" and gateway.kind != "official" and gateway.owner_id != user.id:
        # 自建内核的网关是平台级资源：管理员添加的内核，所有用户都能直接选用，
        # 否则普通成员拿不到对应的密钥，内核等于不可用。
        kernel_gateway = (
            await session.execute(
                select(CustomKernel.id)
                .where(
                    CustomKernel.gateway_id == gateway.id,
                    CustomKernel.deleted_at.is_(None),
                    CustomKernel.enabled == True,  # noqa: E712 - SQLModel bool 比较
                )
                .limit(1)
            )
        ).first()
        if kernel_gateway is None:
            raise HTTPException(status_code=422, detail="指定的网关不存在")
    return gateway


def _validate_account(definition: AgentDefinition, account_id: str | None) -> str | None:
    """账号槽位是可选项：只有实现了多账号切换的内核才允许指定。"""
    account = (account_id or "").strip() or None
    if account and not definition.supports_accounts():
        raise HTTPException(
            status_code=422, detail=f"{definition.name} 不支持指定内核账号"
        )
    return account


def _owned_query(stmt, user: User):
    """列表只看自己的智能体；管理员看全部。"""
    if user.role == "admin":
        return stmt
    return stmt.where(AgentProfile.owner_id == user.id)


@router.get("")
async def list_agents(
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    rows = (
        await session.execute(
            _owned_query(
                select(AgentProfile)
                .where(AgentProfile.deleted_at.is_(None))
                .order_by(AgentProfile.created_at),
                user,
            )
        )
    ).scalars().all()
    # 可用性按 type_id 批量取一次，避免「每行都探测一遍」。
    statuses = await availability_service.for_types(row.type_id for row in rows)
    # 已有分组名（去重、排序）：编辑表单的「分组」输入框点开时给这些快捷选项。
    groups = sorted({row.group_name for row in rows if row.group_name})
    return {
        "items": [
            (await _to_read(row, session, statuses.get(row.type_id), viewer=user)).model_dump()
            for row in rows
        ],
        "groups": groups,
    }


@router.post("", status_code=201)
async def create_agent(
    payload: AgentProfileCreate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    try:
        definition = get_definition(payload.type_id)
    except KeyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    # 自建内核把「网关地址 + 密钥」绑在自己身上：没显式选网关时默认用它，
    # 否则这类内核会拿到空密钥（官方默认链路不注入凭据）。
    gateway_id = payload.gateway_id or definition.preferred_gateway_id
    gateway = await _require_gateway(gateway_id, session, user)
    # 账号槽位只对「官方默认」链路有意义：自定义网关自带地址与密钥，不看内核登录态。
    account_id = (
        None
        if gateway is not None and gateway.kind != "official"
        else _validate_account(definition, payload.account_id)
    )
    # 账号槽位是机器级资产（清单只对管理员可见），指定它等于替全机选登录态：只允许管理员。
    if account_id and user.role != "admin":
        raise HTTPException(status_code=403, detail="只有管理员能指定内核账号")
    target_owner = owner_id_for(user)
    # 不传 = 不用内置头像包（界面按 id 稳定兜底一张），只有真的带了编号才校验形状。
    if payload.avatar_preset is not None and not avatars.is_valid_preset(payload.avatar_preset):
        raise HTTPException(status_code=422, detail="头像包编号不合法")
    if payload.memory_provider == "memora":
        raise HTTPException(
            status_code=422,
            detail=(
                "Memora 知识库需要在创建智能体后再配置：请先完成创建，"
                "到「记忆」页选择 Memora 身份并启用"
            ),
        )
    if payload.memory_enabled:
        _validate_memory_capability(definition)
    profile = AgentProfile(
        name=payload.name,
        type_id=payload.type_id,
        avatar=payload.avatar or "",
        avatar_preset=payload.avatar_preset,
        tagline=payload.tagline,
        description=payload.description,
        system_prompt=payload.system_prompt or "",
        user_preferences=payload.user_preferences or "",
        core_memory=payload.core_memory or "",
        memory_enabled=payload.memory_enabled,
        memory_mode=payload.memory_mode,
        memory_provider=payload.memory_provider,
        gateway_id=gateway_id,
        account_id=account_id,
        model=payload.model,
        options=definition.coerce_options(payload.options or {}),
        enabled=payload.enabled,
        # 每个用户的第一个智能体自动戴上五角星（新建对话就能直接聊）；显式声明时以显式声明为准
        is_default=bool(payload.is_default) or not await _has_default(session, target_owner),
        group_name=(payload.group_name or "").strip()[:60],
        owner_id=target_owner,
    )
    if profile.memory_enabled:
        # 项目名只依赖 profile.id + mode，构造后就能建；建失败不落库。
        await _ensure_memory_project(profile)
    session.add(profile)
    if profile.is_default:
        await _clear_other_defaults(profile.id, session, target_owner)
    await session.flush()
    if payload.credentials:
        try:
            await credential_service.set_agent_credentials(
                session, profile, payload.credentials, owner_id=owner_id_for(user)
            )
        except CredentialError as exc:
            await session.rollback()
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    await session.commit()
    await session.refresh(profile)
    _warn_memory_length(profile)
    statuses = await availability_service.for_types([profile.type_id])
    return (await _to_read(profile, session, statuses.get(profile.type_id), viewer=user)).model_dump()


@router.get("/{profile_id}")
async def get_agent(
    profile_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    profile = await _active_profile(profile_id, session)
    require_owned(profile, user)
    statuses = await availability_service.for_types([profile.type_id])
    return (
        await _to_read(profile, session, statuses.get(profile.type_id), viewer=user)
    ).model_dump()


@router.patch("/{profile_id}")
async def update_agent(
    profile_id: str,
    payload: AgentProfileUpdate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    profile = await _active_profile(profile_id, session)
    require_owned(profile, user)
    data = payload.model_dump(exclude_unset=True)
    # 知识库字段在批量赋值之前取走并记下旧状态：否则先改对象再比较，切换检查会失效。
    was_memory_enabled = bool(profile.memory_enabled)
    was_memory_provider = knowledge_base.memory_provider(profile)
    was_memory_mode = knowledge_base.memory_mode(profile)
    req_memory_enabled = data.pop("memory_enabled", None)
    req_memory_mode = data.pop("memory_mode", None)
    req_memory_provider = data.pop("memory_provider", None)
    memory_binding_raw = data.pop("memory_binding", None)
    has_expected_revision = "expected_revision" in data
    req_expected_revision = data.pop("expected_revision", None)
    has_confirm_switch = "confirm_memory_switch" in data
    req_confirm_switch = bool(data.pop("confirm_memory_switch", False) or False)
    has_memory_binding = memory_binding_raw is not None
    new_memory_protocol = any(
        (
            req_memory_provider is not None,
            has_memory_binding,
            has_expected_revision,
            has_confirm_switch,
        )
    )
    memory_binding = (
        mcp_service.Binding(
            str(memory_binding_raw.get("mcp_server_id") or ""),
            memory_binding_raw.get("identity_id"),
        )
        if has_memory_binding
        else None
    )
    type_changed = bool(data.get("type_id")) and data["type_id"] != profile.type_id
    # 管理员在新身份操作中没有跨用户豁免：跨用户编辑只能改不涉及独立授权 / Memora
    # 知识库状态的普通字段（改名、核心记忆、Basic Memory 模式等）。
    if profile.owner_id != owner_id_for(user):
        target_provider = req_memory_provider or was_memory_provider
        target_enabled = (
            was_memory_enabled if req_memory_enabled is None else bool(req_memory_enabled)
        )
        memory_state_changed = (
            target_provider != was_memory_provider
            or target_enabled != was_memory_enabled
            or (
                target_provider == "basic_memory"
                and req_memory_mode is not None
                and req_memory_mode != was_memory_mode
            )
        )
        requested_ids = (
            [memory_binding.mcp_server_id] if memory_binding is not None else []
        )
        involves_identity = await mcp_service.involves_identity(
            session, profile.id, requested_ids
        )
        touches_identity = has_memory_binding or (
            involves_identity and (memory_state_changed or type_changed)
        )
        touches_memora = (
            (was_memory_provider == "memora" or target_provider == "memora")
            and memory_state_changed
        )
        if touches_identity or touches_memora or (
            type_changed and was_memory_provider == "memora"
        ):
            raise HTTPException(status_code=404, detail="资源不存在或无权访问")
    try:
        definition = get_definition(data.get("type_id") or profile.type_id)
    except KeyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    # 自建内核把「网关地址 + 密钥」绑在自己身上：没显式选网关时默认用它
    # （前端保存时通常会把空值写成 null，这里等价于「用内核自带的网关」）。
    if definition.preferred_gateway_id and (
        "gateway_id" not in data or data.get("gateway_id") is None
    ):
        data["gateway_id"] = definition.preferred_gateway_id
    # 最终生效的网关：请求里换了就用新的，没换就沿用当前绑定的那个。
    gateway = (
        await _require_gateway(data["gateway_id"], session, user)
        if "gateway_id" in data
        else await _gateway_for(profile, session)
    )
    official_route = gateway is None or gateway.kind == "official"

    # 换内核时旧账号槽位不再适用：没有显式指定就回到「跟随当前登录」。
    if type_changed and "account_id" not in data:
        data["account_id"] = None
    if not official_route:
        # 自定义网关不看内核登录态：清掉账号槽位，不往库里写残留值
        # （否则下次切回官方链路会意外用上一个没人再选的账号）。
        data["account_id"] = None
    elif "account_id" in data:
        try:
            account_definition = get_definition(data.get("type_id") or profile.type_id)
        except KeyError:
            if data["account_id"]:
                raise HTTPException(
                    status_code=422, detail="该内核已下线，无法指定内核账号"
                ) from None
        else:
            data["account_id"] = _validate_account(account_definition, data["account_id"])
    # 指到别的账号 = 替全机换登录态，只有管理员可以；保持原值 / 清空不拦（普通成员编辑时
    # 前端会把已有的 account_id 原样带回）。
    if (
        data.get("account_id")
        and data["account_id"] != profile.account_id
        and user.role != "admin"
    ):
        raise HTTPException(status_code=403, detail="只有管理员能指定内核账号")
    if data.get("avatar_preset") is not None and not avatars.is_valid_preset(data["avatar_preset"]):
        raise HTTPException(status_code=422, detail="头像包编号不合法")
    credentials: list = data.pop("credentials", None) or []
    if data.get("is_default") is not None:
        # 点星 / 取消星：点亮时把别人的摘掉（全局唯一）
        flag = bool(data.pop("is_default"))
        profile.is_default = flag
        if flag:
            await _clear_other_defaults(profile.id, session, profile.owner_id)
    if "options" in data and data["options"] is not None:
        type_id = data.get("type_id") or profile.type_id
        try:
            data["options"] = get_definition(type_id).coerce_options(data["options"])
        except KeyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    await freeze_before_edit(session, profile, data)
    for field, value in data.items():
        # 记忆两字段**刻意不进**可置 None 白名单：`None`（老客户端没带 / 显式 null）按
        # 「不改」处理，`""`（用户清空）经 value is not None 自然放行——语义见方案 §2.7。
        if value is not None or field in {
            "gateway_id",
            "account_id",
            "model",
            "tagline",
            "description",
            "avatar_preset",
        }:
            setattr(profile, field, value)
    # 换到不支持 MCP 的内核时，旧提供方（Basic Memory）沿用原行为静默关闭；
    # Memora 的绑定会在下面 _drop_incompatible_mcp_servers 里要求显式解绑。
    effective_enabled = req_memory_enabled
    effective_mode = req_memory_mode
    effective_provider = req_memory_provider
    if not definition.capabilities.mcp:
        wanted_provider = effective_provider or was_memory_provider
        wanted_enabled = (
            was_memory_enabled if effective_enabled is None else bool(effective_enabled)
        )
        if wanted_provider == "basic_memory" and wanted_enabled:
            effective_enabled = False
            effective_mode = "shared"
    dropped_mcp = False
    if data.get("type_id"):
        # 换内核后，原来分配的技能 / 内核专属 MCP 可能不属于新型号，直接丢弃并在响应里体现。
        try:
            await _drop_incompatible_skills(profile, session)
            dropped_mcp = await _drop_incompatible_mcp_servers(profile, session)
        except mcp_service.McpError as exc:
            # 换到不兼容的内核（例如带着独立身份换内核）：要求先显式解绑。
            await session.rollback()
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    owner_filter = None if user.role == "admin" else (profile.owner_id or user.id)
    builtin_owner_id = profile.owner_id or owner_id_for(user)
    try:
        await mcp_service.save_agent_memory(
            session,
            profile,
            enabled=effective_enabled,
            provider=effective_provider,
            mode=effective_mode,
            binding=memory_binding,
            binding_provided=has_memory_binding,
            new_protocol=new_memory_protocol,
            expected_revision=req_expected_revision,
            expected_revision_provided=has_expected_revision,
            confirm=req_confirm_switch,
            owner_id=owner_filter,
            builtin_owner_id=builtin_owner_id,
            force_revision=dropped_mcp,
        )
    except mcp_service.McpError as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    profile.updated_at = datetime.now(timezone.utc)
    session.add(profile)
    if "credentials" in payload.model_fields_set:
        try:
            await credential_service.set_agent_credentials(
                session, profile, credentials, owner_id=profile.owner_id or user.id
            )
        except CredentialError as exc:
            await session.rollback()
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    await session.commit()
    await session.refresh(profile)
    _warn_memory_length(profile)
    if (
        knowledge_base.uses_basic_memory(profile)
        and knowledge_base.memory_mode(profile) == "shared"
        and (
            not was_memory_enabled
            or was_memory_provider != "basic_memory"
            or was_memory_mode != "shared"
        )
    ):
        _spawn_background(agent_memory.warm_shared())
    statuses = await availability_service.for_types([profile.type_id])
    return (await _to_read(profile, session, statuses.get(profile.type_id), viewer=user)).model_dump()


@router.put("/{profile_id}/avatar")
async def upload_agent_avatar(
    profile_id: str,
    payload: AvatarUpload,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """上传 / 替换智能体的自定义头像（优先于 emoji 头像显示）。

    与用户头像同一条管线（``app/avatars``）：只收位图（PNG / JPEG / WebP，≤2 MB），
    文件名 = 智能体 id + 内容摘要，落在 ``<数据目录>/avatars/`` —— 智能体 id 与用户 id
    一样是 32 位 hex，同一套文件名规则直接复用。编辑表单「先建后传」：新建的智能体
    保存后前端立刻补一次上传。
    """
    profile = await _active_profile(profile_id, session)
    require_owned(profile, user)
    try:
        raw, extension = avatars.decode_avatar(payload.content_base64)
    except avatars.AvatarError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    data_dir = get_settings().data_dir
    try:
        stored = avatars.store_avatar(data_dir, profile.id, raw, extension)
    except avatars.AvatarError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    profile.avatar_file = stored.filename
    profile.updated_at = datetime.now(timezone.utc)
    session.add(profile)
    await session.commit()
    statuses = await availability_service.for_types([profile.type_id])
    return (await _to_read(profile, session, statuses.get(profile.type_id), viewer=user)).model_dump()


@router.delete("/{profile_id}/avatar")
async def delete_agent_avatar(
    profile_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """清掉智能体的自定义头像，界面回退到 emoji 头像。"""
    profile = await _active_profile(profile_id, session)
    require_owned(profile, user)
    previous = profile.avatar_file
    profile.avatar_file = None
    profile.updated_at = datetime.now(timezone.utc)
    session.add(profile)
    await session.commit()
    avatars.remove_avatar(get_settings().data_dir, previous)
    statuses = await availability_service.for_types([profile.type_id])
    return (await _to_read(profile, session, statuses.get(profile.type_id), viewer=user)).model_dump()


@router.get("/{profile_id}/avatar")
async def get_agent_avatar(
    profile_id: str,
    user: Annotated[User, Depends(current_user)] = None,
) -> FileResponse:
    """取智能体的自定义头像（任何登录用户都能看 —— 对话气泡里也要显示）。"""
    # 只读头像文件本身，不要求归属：别的用户建的智能体发来的消息也要能显示头像。
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, profile_id)
    if profile is None or not profile.avatar_file:
        raise HTTPException(status_code=404, detail="该智能体没有自定义头像")
    target = avatars.resolve_avatar(get_settings().data_dir, profile.avatar_file)
    if target is None:
        raise HTTPException(status_code=404, detail="该智能体没有自定义头像")
    return FileResponse(target, media_type=avatars.guess_media_type(target.name))


@router.delete("/{profile_id}", status_code=204)
async def delete_agent(
    profile_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> Response:
    """删除智能体（软删除）。

    智能体常被历史引用（对话外键是 ``RESTRICT``），硬删会连历史一起打断。
    因此统一打 ``deleted_at``：它从所有可选列表里消失，而历史对话仍能显示当时的
    名字与头像、也仍可继续对话。
    """
    profile = await _active_profile(profile_id, session)
    require_owned(profile, user)
    profile.deleted_at = datetime.now(timezone.utc)
    profile.updated_at = profile.deleted_at
    profile.is_default = False
    session.add(profile)
    # 删掉的正是那颗星时，从该用户剩下的智能体里补一颗（还有智能体就永远有一颗）
    await _promote_default(session, profile.owner_id)
    await session.commit()
    return Response(status_code=204)


async def _drop_incompatible_skills(profile: AgentProfile, session: AsyncSession) -> None:
    for link in (
        await session.execute(
            select(AgentSkill).where(AgentSkill.agent_profile_id == profile.id)
        )
    ).scalars().all():
        row = await session.get(Skill, link.skill_id)
        if row is None or row.type_id != profile.type_id:
            await session.delete(link)
    await session.flush()


async def _drop_incompatible_mcp_servers(profile: AgentProfile, session: AsyncSession) -> bool:
    """平台通用的 MCP 服务器与内核无关，保留；从某个内核配置扫来的要跟着内核一起换掉。

    **独立身份**不静默删除：它带着本人的授权，换内核时要求用户先显式解绑
    （否则一次换内核就把别人的私有项目悄悄解掉了）。目标内核不支持这个组合时，
    换内核本身要失败并提示先解绑。真删了东西要递增分配版本，
    让并发的双向编辑能发现冲突。
    """
    changed = False
    for link in (
        await session.execute(
            select(AgentMcpServer).where(AgentMcpServer.agent_profile_id == profile.id)
        )
    ).scalars().all():
        if link.identity_id:
            # 换到不兼容的内核 → 要求先显式解绑。
            server = await session.get(McpServer, link.mcp_server_id)
            transport = (server.transport if server is not None else "http") or "http"
            compatibility = mcp_service.identity_compatibility(
                profile.type_id, transport
            )
            if not compatibility.ok:
                raise mcp_service.McpError(
                    f"这个智能体绑定了独立身份，而内核「{profile.type_id}」"
                    f"{compatibility.reason or '不支持它'}；请先在「MCP」页解绑再更换内核",
                    status_code=409,
                )
            continue
        row = await session.get(McpServer, link.mcp_server_id)
        if row is None or (row.type_id is not None and row.type_id != profile.type_id):
            await session.delete(link)
            changed = True
    await session.flush()
    return changed


@router.put("/{profile_id}/mcp-servers")
async def set_agent_mcp_servers(
    profile_id: str,
    payload: AgentMcpUpdate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """整表替换智能体挂着的 MCP 服务器（界面已禁止选错内核，这里是服务端兜底）。

    两种请求形态**恰有一项**：

    * ``mcp_ids``（旧）：只有服务 id —— 不能新建、换绑或隐式删除身份；
    * ``bindings``（新）：服务 + 身份，可以显式指定身份，也可以显式清空。

    ``expected_revision`` 不一致返回 409（并发编辑的乐观锁）。

    提交由这个入口统一做：运行层只写关系、不提交，失败时整体回滚。
    """
    profile = await _active_profile(profile_id, session)
    require_owned(profile, user)
    # 整表替换也能隐式移除授权。先查原绑定和目标集合，保留管理员管理纯共享项的权限。
    if profile.owner_id != owner_id_for(user):
        requested = [item.mcp_server_id for item in payload.bindings or []] or payload.mcp_ids or []
        if await mcp_service.involves_identity(session, profile.id, requested):
            raise HTTPException(status_code=404, detail="资源不存在或无权访问")
    owner_id = None if user.role == "admin" else (profile.owner_id or user.id)
    builtin_owner_id = profile.owner_id or owner_id_for(user)
    try:
        if payload.bindings is not None:
            await mcp_service.set_agent_mcp_bindings(
                session,
                profile,
                [
                    mcp_service.Binding(
                        item.mcp_server_id, item.identity_id
                    )
                    for item in payload.bindings
                ],
                owner_id=owner_id,
                builtin_owner_id=builtin_owner_id,
                expected_revision=payload.expected_revision,
                expected_type_id=payload.expected_type_id,
                confirm_memory_switch=payload.confirm_memory_switch,
            )
        else:
            await mcp_service.set_agent_mcp_servers(
                session,
                profile,
                payload.mcp_ids or [],
                owner_id=owner_id,
                builtin_owner_id=builtin_owner_id,
                expected_revision=payload.expected_revision,
                expected_type_id=payload.expected_type_id,
            )
    except mcp_service.McpError as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    except ValueError:
        await session.rollback()
        raise HTTPException(status_code=422, detail="MCP 分配参数不合法，请检查后重试") from None
    await session.commit()
    await session.refresh(profile)
    statuses = await availability_service.for_types([profile.type_id])
    return (await _to_read(profile, session, statuses.get(profile.type_id), viewer=user)).model_dump()


@router.put("/{profile_id}/skills")
async def set_agent_skills(
    profile_id: str,
    payload: AgentSkillsUpdate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """整表替换智能体分配到的技能（界面已禁止选错类型，这里是服务端兜底）。"""
    profile = await _active_profile(profile_id, session)
    require_owned(profile, user)
    try:
        await skill_service.set_agent_skills(session, profile, payload.skill_ids)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    statuses = await availability_service.for_types([profile.type_id])
    return (await _to_read(profile, session, statuses.get(profile.type_id), viewer=user)).model_dump()


@router.post("/{profile_id}/duplicate", status_code=201)
async def duplicate_agent(
    profile_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    profile = await _active_profile(profile_id, session)
    require_owned(profile, user)
    # 复制出的智能体归当前用户：引用的私有网关 / 凭据若不属于他，就不要带过去。
    gateway_id = profile.gateway_id
    if gateway_id:
        gateway = await session.get(Gateway, gateway_id)
        if (
            gateway is None
            or gateway.deleted_at is not None
            or (gateway.kind != "official" and gateway.owner_id != user.id)
        ):
            gateway_id = None
    # 刻意不复制 account_id：账号槽位是机器级资产，普通成员复制管理员的智能体时不能
    # 顺带继承「替全机选登录态」的能力（否则管理员设的绑定就被复制绕过了）。
    source_provider = knowledge_base.memory_provider(profile)
    clone = AgentProfile(
        name=f"{profile.name} 副本",
        type_id=profile.type_id,
        avatar=profile.avatar,
        avatar_preset=profile.avatar_preset,
        tagline=profile.tagline,
        description=profile.description,
        system_prompt=profile.system_prompt,
        # 记忆跟人走：副本是「同一个智能体的拷贝」，人格与记忆都该完整带过去。
        user_preferences=profile.user_preferences or "",
        core_memory=profile.core_memory or "",
        # 知识库设置跟着智能体走：Basic Memory 照旧复制；来源是 Memora 时默认关闭，
        # 不带任何身份绑定（身份级授权属于本人，副本不能顺带继承）。
        memory_enabled=(
            False if source_provider == "memora" else bool(profile.memory_enabled)
        ),
        memory_mode=knowledge_base.memory_mode(profile),
        memory_provider=source_provider,
        gateway_id=gateway_id,
        model=profile.model,
        options=dict(profile.options or {}),
        enabled=profile.enabled,
        group_name=profile.group_name or "",
        owner_id=owner_id_for(user),
    )
    session.add(clone)
    # 先 flush 拿到主键，再在同一事务里写技能 / MCP / 凭据引用；
    # 末尾任何一步失败都会整体回滚，不留下半截副本。
    await session.flush()
    if knowledge_base.uses_basic_memory(clone):
        try:
            await _ensure_memory_project(clone)
        except HTTPException as exc:
            # 复制本身不该被记忆系统不可用卡住；运行时还会再兜底一次并给出提示。
            logger.warning("复制智能体时知识库项目未就绪：%s", exc.detail)
    links = (
        await session.execute(
            select(AgentSkill)
            .where(AgentSkill.agent_profile_id == profile.id)
            .order_by(AgentSkill.position)
        )
    ).scalars().all()
    for link in links:
        skill = await session.get(Skill, link.skill_id)
        # 用户技能库按用户隔离：复制别人的智能体时，不能把他库里的私有技能带过来。
        if skill is None or (skill.owner_id is not None and skill.owner_id != clone.owner_id):
            continue
        session.add(
            AgentSkill(agent_profile_id=clone.id, skill_id=link.skill_id, position=link.position)
        )
    for link in (
        await session.execute(
            select(AgentMcpServer)
            .where(AgentMcpServer.agent_profile_id == profile.id)
            .order_by(AgentMcpServer.position)
        )
    ).scalars().all():
        server = await session.get(McpServer, link.mcp_server_id)
        if server is None or server.deleted_at is not None:
            continue
        if server.type_id is None and server.owner_id != owner_id_for(user):
            continue
        # 独立身份**不复制**：身份级授权属于本人，副本不能顺带继承。
        if link.identity_id:
            continue
        session.add(
            AgentMcpServer(
                agent_profile_id=clone.id,
                mcp_server_id=link.mcp_server_id,
                position=link.position,
            )
        )
    for link in (
        await session.execute(
            select(AgentCredential)
            .where(AgentCredential.agent_profile_id == profile.id)
            .order_by(AgentCredential.position)
        )
    ).scalars().all():
        credential = await session.get(Credential, link.credential_id)
        if (
            credential is None
            or credential.deleted_at is not None
            or credential.owner_id != owner_id_for(user)
        ):
            continue
        session.add(
            AgentCredential(
                agent_profile_id=clone.id, credential_id=link.credential_id, position=link.position
            )
        )
    await session.commit()
    await session.refresh(clone)
    statuses = await availability_service.for_types([clone.type_id])
    return (await _to_read(clone, session, statuses.get(clone.type_id), viewer=user)).model_dump()


@router.post("/{profile_id}/test")
async def test_agent(
    profile_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """连通性测试：实时探测运行环境与网关（用户主动触发，走线程池，不冻住事件循环）。

    注意：连通性探测按内核**当前登录的账号**发起，不会切换到智能体指定的账号 ——
    探测本身不该改动机器登录态；指定账号是否可用请到「设置 → 内核管理」查看。
    """
    profile = await _active_profile(profile_id, session)
    require_owned(profile, user)
    try:
        definition = get_definition(profile.type_id)
    except KeyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    gateway = await _gateway_for(profile, session)

    probed = await availability_service.probe(definition)
    checks = [
        {"name": "适配器", "ok": True, "detail": f"{definition.name}（{definition.runtime.value}）"},
        {
            "name": "运行环境",
            "ok": bool(probed and probed.installed),
            "detail": (probed or availability_service.cheap_availability(definition)).detail,
        },
        {
            "name": "网关",
            "ok": bool(gateway),
            "detail": f"{gateway.name}（{gateway.base_url}）" if gateway else "未选择网关",
        },
    ]
    binding = bind_gateway(definition, gateway)
    network = await kernel_network.resolve(session, definition.id)
    ctx = AgentContext(
        agent_id=profile.id,
        agent_name=profile.name,
        options=definition.coerce_options(profile.options or {}),
        gateway_url=binding.url,
        api_key=binding.api_key,
        auth_style=binding.auth_style,
        model=profile.model or definition.default_model,
        network_mode=network.mode,
        network_proxy=network.proxy_url,
        system_prompt=None,
        prompt="ping",
    )
    ok, message = await definition.probe(ctx)
    checks.append({"name": "连通性", "ok": ok, "detail": message})
    return AgentTestResult(ok=all(c["ok"] for c in checks), message=message, checks=checks).model_dump()

__all__ = ["router"]
