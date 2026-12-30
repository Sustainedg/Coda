"""智能体运行时（各 CLI 内核）的安装 / 更新 / 卸载接口。

运行时 = 某个 CLI 适配器依赖的本机可执行文件。这里只做三件事：列出本机有哪些运行时、
汇报安装状态与当前版本、代用户执行安装 / 更新 / 卸载。具体命令由适配器声明
（``AgentDefinition.provisioner``），本层不认识任何具体内核（铁律 1）。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..agents import AgentDefinition, all_agents, get_agent
from ..agents.base import Availability
from ..db import get_session
from ..models import (
    AgentProfile,
    CustomKernel,
    Gateway,
    KernelCredentialLease,
    KernelCredentialMember,
    KernelCredentialPool,
    KernelNetworkSetting,
    RuntimeStatus,
    User,
)
from ..runtime import availability as availability_service
from ..runtime import credential_broker, custom_kernels, kernel_network, provisioning
from ..runtime.accounts import use_account
from ..schemas import (
    CustomKernelCreate,
    KernelAccountFreezeRequest,
    KernelAccountOrderUpdate,
    KernelAccountPatch,
    KernelAccountPoolUpdate,
    KernelNetworkSettings,
    RuntimeAction,
    RuntimeLoginInput,
)
from ..security import encrypt
from ..transport.sse import sse_stream
from .auth import current_user, owner_id_for, require_admin

#: 整个路由器都要求登录：运行时是平台级操作，任何登录用户都可查看 / 安装。
router = APIRouter(prefix="/runtimes", tags=["runtimes"], dependencies=[Depends(current_user)])


def _describe(
    definition: AgentDefinition, agents: int, availability: Availability, latest: dict
) -> dict:
    """一张运行时卡片的全部数据；安装状态与远端版本都来自框架缓存（不实时探测）。"""
    return {
        "id": definition.id,
        "name": definition.name,
        "vendor": definition.vendor,
        "description": definition.description,
        "runtime": definition.runtime.value,
        "docs_url": definition.docs_url,
        "logo": definition.logo,
        "logo_style": definition.logo_style,
        "executable": definition.executable,
        #: 用户自建内核：详情页据此显示「删除内核」。
        "custom": definition.custom,
        #: 新建智能体时默认绑定的网关（自建内核把地址 + 密钥绑在一起）。
        "preferred_gateway_id": definition.preferred_gateway_id,
        #: 自建内核的网关地址（详情页展示；内置内核不暴露，免得混淆）。
        "base_url": definition.default_gateway if definition.custom else None,
        #: 有多少个未删除的智能体在用这个内核（卸载前提示影响面）
        "agents": agents,
        #: 是否实现了登录态探测。与 `provisioning.commands.login` 分开：有些内核
        #: 只能交互式登录（平台代跑不了），但依然值得把登录状态展示出来。
        "auth_supported": definition.supports_auth(),
        "supports_accounts": definition.supports_accounts(),
        "supports_account_pool": definition.supports_account_pool(),
        "provisioning": definition.provisioning(availability),
        #: 远端最新版本的缓存（可能还没查过 / 上次查询失败，前端按已是最新兜底）。
        "latest": latest,
    }


@router.get("")
async def list_runtimes(session: AsyncSession = Depends(get_session)) -> dict:
    rows = (
        await session.execute(
            select(AgentProfile.type_id, func.count(AgentProfile.id))
            .where(AgentProfile.deleted_at.is_(None))
            .group_by(AgentProfile.type_id)
        )
    ).all()
    counts = {type_id: count for type_id, count in rows}
    definitions = all_agents()
    statuses = await availability_service.statuses(definitions)
    latests = await provisioning.latest_statuses(definitions)
    return {
        "items": [
            _describe(
                definition,
                counts.get(definition.id, 0),
                statuses[definition.id],
                latests[definition.id],
            )
            for definition in definitions
        ]
    }


@router.post("/custom", status_code=201, dependencies=[Depends(require_admin)])
async def create_custom_kernel(
    payload: CustomKernelCreate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """添加一个 OpenAI 兼容内核（直连 OpenAI 兼容网关）。

    这是「添加内核」当前唯一开放的类型：内核本身没有可执行文件，
    地址 / 密钥 / 模型白名单落在随行创建的自定义网关里（密钥只进网关表）。
    """
    name = payload.name.strip()
    base_url = payload.base_url.strip()
    if not name:
        raise HTTPException(status_code=422, detail="请填写内核名称")
    if not base_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="网关地址必须以 http:// 或 https:// 开头")
    models = list(dict.fromkeys(item.strip() for item in payload.selected_models if item.strip()))
    if not models:
        raise HTTPException(status_code=422, detail="至少配置一个模型")
    default_model = (payload.default_model or models[0]).strip()
    if default_model not in models:
        raise HTTPException(status_code=422, detail="默认模型必须在已配置的模型清单里")

    owner_id = owner_id_for(user)
    gateway = Gateway(
        name=name,
        kind="custom",
        type_id=None,
        #: 「添加内核」只开放 OpenAI 兼容：协议与鉴权方式固定，不给选择。
        protocol="openai",
        auth_style="bearer",
        base_url=base_url,
        api_key_encrypted=encrypt(payload.api_key) if payload.api_key else None,
        selected_models=models,
        model_catalog=models,
        owner_id=owner_id,
    )
    session.add(gateway)
    await session.flush()
    kernel = CustomKernel(
        name=name,
        gateway_id=gateway.id,
        default_model=default_model,
        owner_id=owner_id,
    )
    session.add(kernel)
    await session.commit()
    await session.refresh(kernel)

    definition = await custom_kernels.sync_one(session, kernel.id)
    if definition is None:  # pragma: no cover - 刚写入的行不可能立刻失效
        raise HTTPException(status_code=500, detail="内核登记失败")
    statuses = await availability_service.for_types([kernel.id])
    latests = await provisioning.latest_statuses([definition])
    return _describe(definition, 0, statuses[kernel.id], latests[kernel.id])


@router.delete("/custom/{kernel_id}", dependencies=[Depends(require_admin)])
async def delete_custom_kernel(
    kernel_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """删除一个自建内核；仍被智能体引用时拒绝（先改掉引用）。"""
    kernel = await session.get(CustomKernel, kernel_id)
    if kernel is None or kernel.deleted_at is not None:
        raise HTTPException(status_code=404, detail="内核不存在")
    in_use = (
        await session.execute(
            select(func.count(AgentProfile.id)).where(
                AgentProfile.type_id == kernel_id,
                AgentProfile.deleted_at.is_(None),
            )
        )
    ).scalar_one()
    if in_use:
        raise HTTPException(
            status_code=409,
            detail=f"还有 {in_use} 个智能体在使用这个内核，请先改掉它们的「内核」再删除",
        )
    gateway_in_use = (
        await session.execute(
            select(func.count(AgentProfile.id)).where(
                AgentProfile.gateway_id == kernel.gateway_id,
                AgentProfile.deleted_at.is_(None),
            )
        )
    ).scalar_one()
    if gateway_in_use:
        raise HTTPException(
            status_code=409,
            detail=f"还有 {gateway_in_use} 个智能体绑定着这个内核的网关，请先解除绑定再删除",
        )
    now = datetime.now(timezone.utc)
    kernel.deleted_at = now
    gateway = await session.get(Gateway, kernel.gateway_id)
    if gateway is not None:
        gateway.deleted_at = now
        gateway.updated_at = now
        session.add(gateway)
    session.add(kernel)
    await session.execute(delete(RuntimeStatus).where(RuntimeStatus.type_id == kernel_id))
    # 内核没了，它的网络设置也没有意义；留着只会成为孤儿行。
    await session.execute(
        delete(KernelNetworkSetting).where(KernelNetworkSetting.type_id == kernel_id)
    )
    # 内核账号池配置 / 成员 / 租约同样没有意义了（同 KernelNetworkSetting 的清理口径）。
    await session.execute(
        delete(KernelCredentialLease).where(KernelCredentialLease.type_id == kernel_id)
    )
    await session.execute(
        delete(KernelCredentialMember).where(KernelCredentialMember.type_id == kernel_id)
    )
    await session.execute(
        delete(KernelCredentialPool).where(KernelCredentialPool.type_id == kernel_id)
    )
    await session.commit()
    custom_kernels.drop(kernel_id)
    return {"ok": True}


@router.get("/{type_id}/network")
async def get_kernel_network(
    type_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """读取一个内核的网络设置（跟随全局 / 代理 / 直连）。"""
    try:
        get_agent(type_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    config = await kernel_network.resolve(session, type_id)
    return config.to_dict()


@router.put("/{type_id}/network", dependencies=[Depends(require_admin)])
async def set_kernel_network(
    type_id: str,
    payload: KernelNetworkSettings,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """保存内核网络设置（管理员）。只影响该内核的安装命令与运行出口。"""
    try:
        get_agent(type_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if payload.mode not in kernel_network.MODES:
        raise HTTPException(status_code=422, detail="网络模式只能是 inherit / proxy / direct")
    proxy = (payload.proxy_url or "").strip() or None
    if proxy and not proxy.startswith(
        ("http://", "https://", "socks5://", "socks5h://", "socks4://")
    ):
        raise HTTPException(
            status_code=422, detail="代理地址必须以 http:// / https:// / socks5:// 开头"
        )
    if payload.mode == "proxy" and not proxy:
        global_proxy = await kernel_network.global_proxy_url(session)
        if not global_proxy:
            raise HTTPException(
                status_code=422,
                detail="使用代理模式时请填写代理地址，或先在「设置 → 网络」配置全局代理",
            )
    row = await session.get(KernelNetworkSetting, type_id)
    if row is None:
        row = KernelNetworkSetting(type_id=type_id)
        session.add(row)
    row.mode = payload.mode
    row.proxy_url = proxy
    row.updated_at = datetime.now(timezone.utc)
    await session.commit()
    return (await kernel_network.resolve(session, type_id)).to_dict()


@router.post("/{type_id}/refresh", dependencies=[Depends(require_admin)])
async def refresh_runtime(type_id: str) -> dict:
    """强制重测一次安装状态与版本（卡片上的「重新检测」按钮）。

    这是唯一会同步等待探测的读接口 —— 但探测在后台线程里跑，且这是用户主动触发的，
    因此不会像「每次打开页面都探测」那样拖慢整站。
    """
    try:
        return (await availability_service.refresh_type(type_id)).to_dict()
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


async def _provision_stream(type_id: str, action: provisioning.Action) -> StreamingResponse:
    try:
        definition = get_agent(type_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    label = provisioning.ACTION_LABELS[action]
    if definition.provisioner is None:
        raise HTTPException(status_code=409, detail=f"{definition.name} 不由平台管理，无法{label}")
    if not definition.provisioner.supports(action):
        raise HTTPException(status_code=409, detail=f"{definition.name} 未声明「{label}」命令")
    #: 已有进行中的任务就直接订阅它，避免重复启动
    existing = provisioning.job_registry.get(type_id)
    if existing and existing.status == "running":
        job = existing
    else:
        job = await provisioning.run_provision_background(definition, action)
    return StreamingResponse(
        sse_stream(provisioning.stream_job(job)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@router.post("/{type_id}/install", dependencies=[Depends(require_admin)])
async def install_runtime(type_id: str) -> StreamingResponse:
    return await _provision_stream(type_id, "install")


@router.post("/{type_id}/update", dependencies=[Depends(require_admin)])
async def update_runtime(type_id: str) -> StreamingResponse:
    return await _provision_stream(type_id, "update")


@router.post("/{type_id}/uninstall", dependencies=[Depends(require_admin)])
async def uninstall_runtime(type_id: str, payload: RuntimeAction) -> StreamingResponse:
    if not payload.confirm:
        raise HTTPException(status_code=422, detail="卸载属于破坏性操作，需要显式确认（confirm=true）")
    return await _provision_stream(type_id, "uninstall")


async def _auth_payload(
    session: AsyncSession, type_id: str, *, include_accounts: bool
) -> dict:
    """登录状态响应体；``include_accounts`` 控制是否带出已保存的账号清单。"""
    try:
        definition = get_agent(type_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    status = await asyncio.to_thread(definition.auth_status)
    if status is None:
        return {
            "supported": False,
            "required": False,
            "logged_in": None,
            "detail": None,
            "account": None,
        }
    payload = {"supported": True, **status.to_dict()}
    payload["pool"] = None
    # 已保存账号的昵称 / 企业属于机器级（管理员）资产：普通成员只看到登录态，
    # 看不到这台机器登录过哪些账号（切换 / 删除本来就只对管理员开放）。
    if not include_accounts:
        payload["accounts"] = None
        payload["pool"] = None
        return payload
    if status.accounts is not None:
        payload["accounts"] = await credential_broker.merge_auth_accounts(
            session, type_id, status.accounts
        )
        if definition.supports_account_pool():
            payload["pool"] = await credential_broker.get_pool_config(session, type_id)
    return payload


def _pool_definition(type_id: str) -> AgentDefinition:
    """取一个支持内核账号池的适配器；未知 404、不支持 409。"""
    try:
        definition = get_agent(type_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if not definition.supports_account_pool():
        raise HTTPException(status_code=409, detail=f"{definition.name} 不支持内核账号池轮询")
    return definition


async def _sync_pool_members(
    session: AsyncSession, type_id: str, definition: AgentDefinition
) -> None:
    """以适配器真实槽位为准对账一次成员表（首次操作前也能定位到账号）。"""
    provider = definition.account_provider()
    if provider is None:
        return
    live = await asyncio.to_thread(provider.list_accounts)
    await credential_broker.sync_and_list_members(session, type_id, live)


@router.get("/{type_id}/auth")
async def runtime_auth(
    type_id: str,
    user: Annotated[User, Depends(current_user)],
    session: AsyncSession = Depends(get_session),
) -> dict:
    """账号型内核的登录状态（二维码登录 / OAuth）。

    这是用户主动打开详情弹层时才调的接口，探测在后台线程里跑，最多等一个内部超时，
    不影响内核列表的缓存探测策略。账号清单只回给管理员。
    """
    return await _auth_payload(session, type_id, include_accounts=user.role == "admin")


@router.get("/{type_id}/account-pool")
async def get_kernel_account_pool(
    type_id: str,
    admin: Annotated[User, Depends(require_admin)],
    session: AsyncSession = Depends(get_session),
) -> dict:
    """读取内核账号轮询策略配置（管理员）。"""
    _pool_definition(type_id)
    return await credential_broker.get_pool_config(session, type_id)


@router.put("/{type_id}/account-pool")
async def set_kernel_account_pool(
    type_id: str,
    payload: KernelAccountPoolUpdate,
    admin: Annotated[User, Depends(require_admin)],
    session: AsyncSession = Depends(get_session),
) -> dict:
    """保存内核账号轮询策略配置（管理员）。"""
    _pool_definition(type_id)
    try:
        return await credential_broker.save_pool_config(
            session, type_id, payload, updated_by=admin.id
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.put("/{type_id}/accounts/order")
async def reorder_runtime_accounts(
    type_id: str,
    payload: KernelAccountOrderUpdate,
    admin: Annotated[User, Depends(require_admin)],
    session: AsyncSession = Depends(get_session),
) -> dict:
    """持久化管理员拖拽排序结果，返回最新账号列表（管理员）。"""
    definition = _pool_definition(type_id)
    provider = definition.account_provider()
    live = await asyncio.to_thread(provider.list_accounts) if provider is not None else []
    try:
        await credential_broker.reorder_members(session, type_id, payload.account_ids, live)
    except KeyError:
        raise HTTPException(status_code=404, detail="排序列表包含不存在的账号") from None
    return await _auth_payload(session, type_id, include_accounts=True)


@router.post("/{type_id}/accounts/{account_id}/unfreeze")
async def unfreeze_runtime_account(
    type_id: str,
    account_id: str,
    admin: Annotated[User, Depends(require_admin)],
    session: AsyncSession = Depends(get_session),
) -> dict:
    """解冻回队列：清空冻结状态、保持原排序，不打断其他账号上的运行（管理员）。"""
    definition = _pool_definition(type_id)
    await _sync_pool_members(session, type_id, definition)
    try:
        await credential_broker.unfreeze_member(session, type_id, account_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="账号不存在") from None
    return await _auth_payload(session, type_id, include_accounts=True)


@router.post("/{type_id}/accounts/{account_id}/freeze")
async def freeze_runtime_account(
    type_id: str,
    account_id: str,
    payload: KernelAccountFreezeRequest,
    admin: Annotated[User, Depends(require_admin)],
    session: AsyncSession = Depends(get_session),
) -> dict:
    """手动冻结一个账号（可选自定义时长与原因，管理员）。"""
    definition = _pool_definition(type_id)
    await _sync_pool_members(session, type_id, definition)
    try:
        await credential_broker.freeze_member(
            session,
            type_id,
            account_id,
            duration_seconds=payload.duration_seconds,
            reason=payload.reason,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="账号不存在") from None
    return await _auth_payload(session, type_id, include_accounts=True)


@router.patch("/{type_id}/accounts/{account_id}")
async def patch_runtime_account(
    type_id: str,
    account_id: str,
    payload: KernelAccountPatch,
    admin: Annotated[User, Depends(require_admin)],
    session: AsyncSession = Depends(get_session),
) -> dict:
    """启用 / 停用单个账号槽位（不删磁盘凭据，管理员）。"""
    definition = _pool_definition(type_id)
    await _sync_pool_members(session, type_id, definition)
    try:
        await credential_broker.set_member_enabled(
            session, type_id, account_id, payload.enabled
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="账号不存在") from None
    return await _auth_payload(session, type_id, include_accounts=True)


@router.post("/{type_id}/login", dependencies=[Depends(require_admin)])
async def login_runtime(type_id: str) -> StreamingResponse:
    """启动一次内核登录（登录凭据走 SSE 的 ``provision.qr`` / ``provision.link`` / ``provision.code`` 事件推给前端）。"""
    return await _provision_stream(type_id, "login")


@router.post("/{type_id}/login/input", dependencies=[Depends(require_admin)])
async def login_runtime_input(type_id: str, payload: RuntimeLoginInput) -> dict:
    """把界面提交的文本写进正在进行的登录进程。

    只服务于双向登录（OAuth 授权码这类）：登录命令声明 ``INPUT_PROMPT=`` 后，
    前端据此弹出输入框，用户提交的授权码由这里写回子进程 stdin。
    没有进行中的登录任务、或登录进程已经结束，都显式报错而不是静默丢弃。
    """
    job = provisioning.job_registry.get(type_id)
    if job is None or job.action != "login" or job.status != "running":
        raise HTTPException(status_code=409, detail="没有正在进行的登录任务")
    if not await job.send_input(payload.text):
        raise HTTPException(status_code=409, detail="登录进程已结束或当前不接受输入")
    return {"ok": True}


@router.post("/{type_id}/accounts/{account_id}/activate", dependencies=[Depends(require_admin)])
async def activate_runtime_account(
    type_id: str,
    account_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """切换到一个已保存的账号（多账号内核），返回切换后的登录状态。

    账号槽位是适配器自己的存储（例如 CodeBuddy 的 session 快照），框架只调用
    ``activate_account()``；切换失败时把可读原因回给界面。
    """
    try:
        definition = get_agent(type_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if not definition.supports_accounts():
        raise HTTPException(status_code=409, detail=f"{definition.name} 不支持多账号切换")
    try:
        async with use_account(definition, account_id, manual=True):
            # 切号成功后，若该槽位在库里处于冻结 / 停用态，顺带恢复为可用。
            try:
                await credential_broker.unfreeze_member(session, type_id, account_id)
            except KeyError:
                pass
            return await _auth_payload(session, type_id, include_accounts=True)
    except KeyError:
        raise HTTPException(status_code=404, detail="账号不存在或槽位已损坏") from None
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.delete("/{type_id}/accounts/{account_id}", dependencies=[Depends(require_admin)])
async def remove_runtime_account(
    type_id: str,
    account_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """删除一个已保存的账号槽位；当前正在用的登录态不受影响。"""
    try:
        definition = get_agent(type_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if not definition.supports_accounts():
        raise HTTPException(status_code=409, detail=f"{definition.name} 不支持多账号切换")
    # 先只读校验无活跃租约，再删磁盘槽位，最后删 DB 成员行——避免磁盘删失败时误丢排序与冻结态。
    try:
        await credential_broker.ensure_slot_not_leased(session, type_id, account_id)
    except credential_broker.AccountError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    try:
        await asyncio.to_thread(definition.remove_account, account_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="账号不存在") from None
    except RuntimeError as exc:
        # 槽位文件删不掉（权限等）：显式告诉用户，别让界面以为已经删干净了。
        raise HTTPException(status_code=409, detail=str(exc)) from None
    try:
        await credential_broker.delete_member_for_slot(session, type_id, account_id)
    except credential_broker.AccountError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return await _auth_payload(session, type_id, include_accounts=True)


@router.post("/{type_id}/check", dependencies=[Depends(require_admin)])
async def check_runtime(type_id: str) -> dict:
    """查询该运行时的最新可用版本（给界面「检查更新」按钮用）。

    这是**用户主动点击**的强刷路径：真实跑一次查询命令并把结果写进缓存表；
    打开页面时的自动展示只读缓存（``latest_statuses``），绝不到这里来。
    """
    try:
        definition = get_agent(type_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    return await provisioning.refresh_latest_definition(definition)


@router.get("/provision/jobs", dependencies=[Depends(require_admin)])
async def list_provision_jobs() -> dict:
    """列出所有进行中 / 刚完成的安装任务（给前端刷新后恢复状态用）。

    任务的输出里可能带登录二维码 / 授权链接 / 配对码这类短期凭据，只允许管理员查看/订阅（AGENTS.md §7）。
    """
    return {"items": provisioning.job_registry.list()}


@router.get("/{type_id}/provision/stream", dependencies=[Depends(require_admin)])
async def stream_provision_job(type_id: str) -> StreamingResponse:
    """重连到一个进行中任务的输出流（刷新页面后查看实时进度）。

    重连会重放日志与登录动作的二维码 / 授权链接 / 配对码（都是短期凭据，只留在内存队列、
    任务收尾即清除），因此只对管理员开放。
    """
    job = provisioning.job_registry.get(type_id)
    if job is None:
        raise HTTPException(status_code=404, detail="没有进行中的任务")
    return StreamingResponse(
        sse_stream(provisioning.stream_job(job)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@router.delete("/{type_id}/provision", dependencies=[Depends(require_admin)])
async def clear_provision_job(type_id: str) -> dict:
    """清除一个已完成的任务记录（用户关掉结果弹窗时调用）。"""
    job = provisioning.job_registry.get(type_id)
    if job and job.status == "running":
        raise HTTPException(status_code=409, detail="任务进行中，无法清除")
    provisioning.job_registry.clear(type_id)
    return {"ok": True}
