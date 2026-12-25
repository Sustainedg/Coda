from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from pydantic import BaseModel, Field
from sqlmodel import select

from datetime import datetime, timezone
from typing import Annotated

from .. import VERSION_HISTORY, __version__
from ..agents import all_agents
from ..db import SessionLocal
from ..models import AgentProfile, Conversation, Gateway, PlatformSetting, User
from ..persona import compose_system_prompt
from ..runtime import availability as availability_service
from ..runtime import context as context_service
from ..runtime import mcp_execution
from ..runtime import memory_settings as memory_service
from ..runtime import registry
from ..runtime import titles
from ..settings import get_settings
from ..transport.sse import sse_stream
from ..warmup import warmup_state
from .auth import current_user, owner_id_for, require_admin, require_owned_strict

router = APIRouter(tags=["system"])

#: SSE 响应头：禁止缓存与反向代理缓冲，保持长连接。本文件的长任务接口共用一份。
_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


class ProxySettings(BaseModel):
    """网络代理设置（注入到安装 / 更新等子进程的环境变量里）。"""

    proxy_url: str | None = None


async def get_proxy_url() -> str | None:
    """从数据库读取代理地址；不存在或为空则返回 None。"""
    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(PlatformSetting).where(PlatformSetting.key == "proxy_url")
            )
        ).scalar_one_or_none()
        return row.value if row and row.value else None


@router.get("/system/proxy")
async def get_proxy(
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """获取当前代理设置。"""
    url = await get_proxy_url()
    return {"proxy_url": url}


@router.put("/system/proxy")
async def set_proxy(
    payload: ProxySettings,
    admin: Annotated[User, Depends(require_admin)] = None,
) -> dict:
    """保存代理设置。空字符串视为清除。"""
    value = (payload.proxy_url or "").strip() or None
    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(PlatformSetting).where(PlatformSetting.key == "proxy_url")
            )
        ).scalar_one_or_none()
        if row is None:
            row = PlatformSetting(key="proxy_url", value=value)
            session.add(row)
        else:
            row.value = value
            row.updated_at = datetime.now(timezone.utc)
        await session.commit()
    return {"proxy_url": value}


class TitleSettings(BaseModel):
    """自动起标题：是否开启、用哪个网关、哪个模型（都留空 = 默认网关 + 它的默认模型）。"""

    enabled: bool = True
    gateway_id: str | None = None
    model: str | None = None


async def _title_settings_view(session, user: User | None = None) -> dict:
    """把标题设置连同解析后的名字一起回给界面（界面只回名字，不必自己再查一遍）。

    另附上一次自动起标题的失败原因：起标题是后台增强，失败只在日志里，用户看不到；
    给它一个界面上能自查的出口（成功一次就清掉）。
    """
    settings = await titles.read_settings(session)
    diagnostics = await titles.read_diagnostics(session)
    owner_id = None if user is None or user.role == "admin" else user.id
    default_gateway, default_model = await titles.resolve_default(session, owner_id)
    chosen = None
    if settings.gateway_id:
        candidate = await session.get(Gateway, settings.gateway_id)
        if (
            candidate is not None
            and candidate.deleted_at is None
            and candidate.enabled
            and await titles.gateway_visible(session, candidate, owner_id)
        ):
            chosen = candidate
    effective = chosen or default_gateway
    if effective is None:
        effective_model = None
    elif settings.model:
        effective_model = settings.model
    elif effective is default_gateway and default_model:
        effective_model = default_model
    else:
        effective_model = titles.first_model(effective)
    return {
        "enabled": settings.enabled,
        "gateway_id": settings.gateway_id,
        "model": settings.model,
        "default_gateway_id": default_gateway.id if default_gateway else None,
        "default_gateway_name": default_gateway.name if default_gateway else None,
        "default_model": default_model,
        "effective_gateway_id": effective.id if effective else None,
        "effective_gateway_name": effective.name if effective else None,
        "effective_model": effective_model,
        "last_error": diagnostics.last_error,
        "last_error_at": diagnostics.last_error_at,
    }


@router.get("/system/title")
async def get_title_settings(
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """读取「自动生成对话标题」的设置。"""
    async with SessionLocal() as session:
        return await _title_settings_view(session, user)


@router.put("/system/title")
async def set_title_settings(
    payload: TitleSettings,
    admin: Annotated[User, Depends(require_admin)] = None,
) -> dict:
    """保存标题设置（平台级设置，仅管理员）。指定网关必须存在、未删除且启用；留空 = 默认。"""
    gateway_id = (payload.gateway_id or "").strip() or None
    async with SessionLocal() as session:
        if gateway_id is not None:
            gateway = await session.get(Gateway, gateway_id)
            if gateway is None or gateway.deleted_at is not None:
                raise HTTPException(status_code=422, detail="指定的网关不存在")
            if not gateway.enabled:
                raise HTTPException(status_code=422, detail="指定的网关已停用")
        await titles.write_settings(session, payload.enabled, gateway_id, payload.model)
        return await _title_settings_view(session, admin)


class ContextSettingsBody(BaseModel):
    """上下文窗口配置：上限（tokens）、触发阈值（占上限的比例）与上限模式。

    ``conversation_id`` 可选：带了就写到**这条对话**的独立配置上（只影响这条对话，
    其它对话照旧跟随用户级配置），并顺手校验「上限不得低于该对话当前已用量」；
    不带则写到用户级配置（所有未单独设置的对话共用）。

    ``reset`` 只在 ``conversation_id`` 存在时有意义：为真时清除这条对话的独立配置，
    恢复跟随用户级配置（其余字段忽略、不落盘）。

    ``limit_mode``：``auto`` = 跟随内核上报的真实窗口（没报过才用 ``limit_tokens``），
    ``manual`` = 用户显式设定。缺省按 ``manual``（老客户端只传上限，视为显式设定）。
    """

    limit_tokens: int
    threshold_ratio: float = context_service.DEFAULT_THRESHOLD_RATIO
    limit_mode: str = context_service.LIMIT_MODE_MANUAL
    conversation_id: str | None = None
    reset: bool = False


def _context_settings_view(settings: context_service.ContextSettings) -> dict:
    return {
        "limit_tokens": settings.limit_tokens,
        "threshold_ratio": settings.threshold_ratio,
        "threshold_tokens": settings.threshold_tokens,
        "limit_mode": settings.limit_mode,
        "defaults": {
            "limit_tokens": context_service.DEFAULT_LIMIT_TOKENS,
            "threshold_ratio": context_service.DEFAULT_THRESHOLD_RATIO,
        },
        "min_limit_tokens": context_service.MIN_LIMIT_TOKENS,
    }


@router.get("/system/context")
async def get_context_settings(
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """读当前用户的**用户级**上下文窗口配置（键不存在 = 默认 128k / 80%）。

    某条对话单独设过的配置存在对话行上（见 ``PUT`` 带 ``conversation_id``），
    优先于这里的用户级配置；接口按「对话的归属」取用户：鉴权关闭时归属为空
    （单用户部署），与 ``prepare_run`` 读取时用的 ``conversation.owner_id`` 是同一个键。
    """
    async with SessionLocal() as session:
        settings = await context_service.read_settings(session, owner_id_for(user))
        return _context_settings_view(settings)


@router.put("/system/context")
async def set_context_settings(
    payload: ContextSettingsBody,
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """保存上下文窗口配置：非法输入返回 422 且**不落盘**。

    带 ``conversation_id`` 时写对话级覆盖（``reset=True`` 则清除覆盖、恢复跟随全局）；
    不带时写用户级配置。
    """
    async with SessionLocal() as session:
        if payload.conversation_id:
            conversation = await session.get(Conversation, payload.conversation_id)
            if conversation is None:
                raise HTTPException(status_code=404, detail="对话不存在")
            require_owned_strict(conversation, user)
            if payload.reset:
                context_service.clear_override(conversation)
                await session.commit()
                return {"reset": True}
            try:
                settings = context_service.validate_settings(
                    payload.limit_tokens, payload.threshold_ratio, payload.limit_mode
                )
            except context_service.ContextSettingsError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
            profile = await session.get(AgentProfile, conversation.agent_profile_id)
            active_run = registry.active_for(conversation.id)
            # 与对话面板同一口径：只读已授权元数据，不可用时省略知识库提示并降级为近似。
            knowledge_notice, _approximate = await mcp_execution.estimate_memory_notice(
                session, profile
            )
            used, _ = await context_service.conversation_usage(
                session,
                conversation,
                # 与面板 ⑤ 同一份拼装（记忆 + 人格，不带凭据块）：校验「上限不能低于
                # 当前已用量」时漏掉记忆块，用户就能把上限设到低于真实已用、压缩立刻触发。
                compose_system_prompt(profile, None, knowledge_notice=knowledge_notice),
                active_run_id=active_run.id if active_run else None,
            )
            # 校验用**实际生效**的上限：自动模式跟随内核窗口时，上限可能不是用户填的那个。
            effective = settings.for_window(conversation.context_kernel_window_tokens)
            if effective.limit_tokens < used:
                raise HTTPException(
                    status_code=422,
                    detail=f"上限不能低于当前上下文已用量（约 {used} tokens）",
                )
            context_service.write_override(conversation, settings)
            await session.commit()
            view = _context_settings_view(settings)
            if _approximate:
                view["knowledge_base_estimate"] = "approximate"
                view["knowledge_base_note"] = (
                    "知识库提示当前不可用，已省略该提示并按近似值估算上下文上限"
                )
            return view
        try:
            settings = context_service.validate_settings(
                payload.limit_tokens, payload.threshold_ratio, payload.limit_mode
            )
        except context_service.ContextSettingsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        saved = await context_service.write_settings(session, owner_id_for(user), settings)
        return _context_settings_view(saved)


@router.get("/health")
async def health() -> dict:
    # warmup：P1 启动预热进度（技能扫描 / 内置 MCP / 协作恢复是否完成）。
    # 只加不改——老壳 / 老 CI 不读这个字段，行为与以前完全一致。
    return {
        "status": "ok",
        "version": __version__,
        "warmup": warmup_state.as_dict(),
    }


# --- 记忆系统（Basic Memory）设置 ----------------------------------------------


class MemoryConfigSetBody(BaseModel):
    """写入一条记忆系统配置；值经 bm 的 Pydantic 校验，非法值直接拒绝。"""

    value: str


class MemoryStorageSettings(BaseModel):
    """知识库存储位置：笔记根目录 + 本体目录；空值 = 恢复默认。"""

    notes_root: str | None = Field(default=None, max_length=1000)
    state_root: str | None = Field(default=None, max_length=1000)


class MemoryReindexBody(BaseModel):
    """重建某个项目的向量索引。"""

    project: str = Field(min_length=1, max_length=200)


def _not_installed_response() -> dict:
    """bm 未安装时的统一响应：不是错误，而是「待安装」状态（前端展示安装引导）。"""
    return {
        "installed": False,
        "message": "知识库（Basic Memory）尚未安装",
        "install_command": "uv tool install basic-memory",
        "items": [],
    }


@router.get("/system/memory/config")
async def get_memory_config(
    refresh: bool = False,
    admin: Annotated[User, Depends(require_admin)] = None,
) -> dict:
    """列出记忆系统的全部配置（`bm config list` 的外壳）。

    默认命中 5 分钟进程内缓存（面板秒开）；缓存过期时先回旧值、后台重跑 bm，
    响应里的 ``refreshing: true`` 提示前端稍后静默补拉；``?refresh=true`` 强制同步重跑。
    敏感键（api_key 等）只回掩码；`source` 标记值来自文件还是环境变量
    （env 来源只读，界面要置灰）。bm 未安装时返回 ``installed: false``，
    由界面展示安装引导而不是报错。仅管理员。
    """
    try:
        items, refreshing = await memory_service.list_config_with_refreshing(force=refresh)
    except memory_service.MemoryNotInstalledError:
        return _not_installed_response()
    except memory_service.MemorySettingsError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    return {"installed": True, "items": memory_service.items_view(items), "refreshing": refreshing}


@router.put("/system/memory/config/{key}")
async def set_memory_config(
    key: str,
    payload: MemoryConfigSetBody,
    admin: Annotated[User, Depends(require_admin)] = None,
) -> dict:
    """写入一条记忆系统配置（敏感键传掩码字符串＝保持原值）。仅管理员。"""
    try:
        item = await memory_service.set_config(key, payload.value)
    except memory_service.MemoryNotInstalledError:
        raise HTTPException(status_code=503, detail="知识库尚未安装，请先安装 Basic Memory") from None
    except memory_service.MemorySettingsError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"item": {"key": item.key, "value": item.value, "source": item.source}}


@router.delete("/system/memory/config/{key}")
async def unset_memory_config(
    key: str,
    admin: Annotated[User, Depends(require_admin)] = None,
) -> dict:
    """恢复一条记忆系统配置为默认值。仅管理员。"""
    try:
        item = await memory_service.unset_config(key)
    except memory_service.MemoryNotInstalledError:
        raise HTTPException(status_code=503, detail="知识库尚未安装，请先安装 Basic Memory") from None
    except memory_service.MemorySettingsError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    return {"item": {"key": item.key, "value": item.value, "source": item.source}}


@router.get("/system/memory/storage")
async def get_memory_storage(
    admin: Annotated[User, Depends(require_admin)] = None,
) -> dict:
    """知识库存储位置：笔记根目录 + 本体目录 + 已有项目实际路径。仅管理员。"""
    return await memory_service.storage_view()


@router.put("/system/memory/storage")
async def set_memory_storage(
    payload: MemoryStorageSettings,
    admin: Annotated[User, Depends(require_admin)] = None,
) -> dict:
    """保存存储位置（笔记根目录只影响新建项目；本体目录会迁移存量文件）。仅管理员。

    语义：字段出现 = 这次要保存它（``None`` / 空字符串 = 恢复默认）；字段缺省 = 不动。
    本体目录先处理：迁移后 config.json 的解析位置就变了，笔记根的校验
    （要读 config.json 里的项目路径）基于迁移后的状态才准确。
    """
    try:
        if "state_root" in payload.model_fields_set:
            await memory_service.set_state_root(payload.state_root)
        if "notes_root" in payload.model_fields_set:
            return await memory_service.set_notes_root(payload.notes_root)
        return await memory_service.storage_view()
    except memory_service.MemorySettingsError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/system/memory/embedding")
async def get_memory_embedding(
    refresh: bool = False,
    admin: Annotated[User, Depends(require_admin)] = None,
) -> dict:
    """当前向量模型配置 + 各项目是否已按该模型重建索引。仅管理员。"""
    try:
        return await memory_service.embedding_status(force=refresh)
    except memory_service.MemoryNotInstalledError:
        return _not_installed_response()
    except memory_service.MemorySettingsError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@router.post("/system/memory/embedding/test")
async def test_memory_embedding(
    admin: Annotated[User, Depends(require_admin)] = None,
) -> dict:
    """用当前配置真实向量化一次，验证云端模型 / 密钥 / 地址是否可用。仅管理员。"""
    try:
        return await memory_service.test_embedding_model()
    except memory_service.MemoryNotInstalledError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except memory_service.MemorySettingsError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


async def _reindex_events(project: str) -> AsyncIterator[dict[str, Any]]:
    """把重建索引输出包装成 SSE 事件源（与安装输出同一形状）。"""
    try:
        async for line in memory_service.stream_reindex(project):
            yield {"type": "output", "text": line}
        yield {"type": "finished", "ok": True}
    except memory_service.MemorySettingsError as exc:
        yield {"type": "output", "text": str(exc), "level": "error"}
        yield {"type": "finished", "ok": False, "error": str(exc)}


@router.post("/system/memory/reindex")
async def reindex_memory(
    payload: MemoryReindexBody,
    admin: Annotated[User, Depends(require_admin)] = None,
) -> StreamingResponse:
    """重建指定项目的向量索引（`bm reindex --embeddings`），输出流式回显。仅管理员。"""
    return StreamingResponse(
        sse_stream(_reindex_events(payload.project)),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.get("/system/memory/health")
async def get_memory_health(
    deep: bool = False,
    self_test: bool = False,
    admin: Annotated[User, Depends(require_admin)] = None,
) -> dict:
    """记忆系统健康检查 + 存储概览。

    默认只做**轻量检查**（文件存在性 + config.json 项目数，毫秒级）；``?deep=true``
    才跑 `bm doctor`，默认跳过 embedding 自检（5~6 秒）；``?deep=true&self_test=true``
    才跑完整自检（20 秒+，可能因索引 / 模型忙而超时）。
    bm 未安装时返回 ``installed: false`` + 安装命令，界面展示安装引导。仅管理员。
    """
    try:
        if deep:
            check = await memory_service.doctor(self_test=self_test)
            stats = await memory_service.storage_stats()
            return {"installed": True, "doctor": check["output"], "deep": True, **stats}
        stats = await memory_service.quick_health()
        return {"installed": True, "deep": False, **stats}
    except memory_service.MemoryNotInstalledError:
        return _not_installed_response()
    except memory_service.MemorySettingsError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


async def _install_events() -> AsyncIterator[dict[str, Any]]:
    """把安装输出流包装成事件源（供 SSE；事件形如内核管理的 output 事件）。"""
    try:
        async for line in memory_service.install_basic_memory():
            yield {"type": "output", "text": line}
        yield {"type": "finished", "ok": True}
    except memory_service.MemorySettingsError as exc:
        yield {"type": "output", "text": str(exc), "level": "error"}
        yield {"type": "finished", "ok": False, "error": str(exc)}


@router.post("/system/memory/install", dependencies=[Depends(require_admin)])
async def install_memory() -> StreamingResponse:
    """一键安装 Basic Memory：受控子进程跑 `uv tool install basic-memory`，
    安装输出以 SSE 流式回显，结束后自动复测 bm 是否可用。仅管理员。"""
    return StreamingResponse(
        sse_stream(_install_events()),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )

@router.get("/system/overview")
async def overview(
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    settings = get_settings()
    agents = all_agents()
    # 可用性读缓存（缺行只查 PATH）：这里绝不能实时探测，否则每次打开页面都冻住几秒。
    statuses = await availability_service.statuses(agents)
    owner_id = None if user.role == "admin" else user.id
    # 绝对路径是服务器内部信息：非管理员只看「由管理员配置」，不暴露部署目录。
    return {
        "version": __version__,
        "version_history": [dict(item) for item in VERSION_HISTORY],
        "app_name": settings.app_name,
        "data_dir": str(settings.data_dir) if user.role == "admin" else "（仅管理员可见）",
        "workspaces_root": (
            str(settings.workspaces_root) if user.role == "admin" else "（仅管理员可见）"
        ),
        "agent_types": len(agents),
        "installed_types": sum(1 for a in agents if statuses[a.id].installed),
        "active_runs": registry.list(owner_id=owner_id),
    }


@router.get("/system/runs")
async def active_runs(
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    owner_id = None if user.role == "admin" else user.id
    return {"runs": registry.list(owner_id=owner_id)}
