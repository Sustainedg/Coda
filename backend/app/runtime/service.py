"""把一个 HTTP 请求变成一次真实的智能体运行，并把结果落库。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified, set_committed_value
from sqlmodel import select
from starlette.concurrency import run_in_threadpool

from ..agents import AgentContext, AgentDefinition, EventType, Runtime, get_agent
from ..agents.events import AgentEvent, error, log, run_finished
from ..attachments import AttachmentError, attachment_relative_path, compose_with_attachments
from ..credentials import scrub
from ..db import SessionLocal
from ..devices import dispatch as device_dispatch
from ..devices import service as device_service
from ..devices.tables import Device
from ..image_ingest import ingest_images
from ..models import AgentProfile, Conversation, Gateway, Message, PlatformSetting, User, new_id
from ..persona import compose_system_prompt
from ..settings import get_settings
from . import context as context_service
from . import credential_broker
from . import isolation
from . import kernel_network
from . import recording_gateway
from . import skill_usage
from . import task_card_mcp
from . import task_cards as task_card_service
from . import usage_ledger
from .credentials import decrypt_for_profile
from .accounts import AccountError
from .gateway import GatewayBinding, bind_gateway, bind_recording
from .manager import ActiveRun, registry
from .mcp import prepare_mcp_home, task_card_route_allowed
from . import mcp_execution
from . import mcp_secrets
from .profile_snapshot import conversation_profile
from .runner import resolve_timeout_limit, run_secrets, stream_run
from .skills import prepare_skill_home, system_prompt_with_skill_index
from .trace import TraceRecorder

DEFAULT_TITLE = "新对话"

logger = logging.getLogger(__name__)


@dataclass
class PreparedRun:
    conversation: Conversation
    profile: AgentProfile
    gateway: Gateway | None
    definition: AgentDefinition
    ctx: AgentContext
    run: ActiveRun
    user_message: Message
    assistant_message: Message
    #: 仅在重生成成功提交时删除这些旧回复，失败和取消保留原文。
    replaced_ids: tuple[str, ...] = ()
    #: 技能物化过程中的说明/告警，运行开始时以 log 事件暴露
    skill_warnings: list[str] = field(default_factory=list)
    #: MCP 物化过程中的说明/告警，同为 log 事件
    mcp_warnings: list[str] = field(default_factory=list)
    #: 本轮的**可信范围**与**已选好的 MCP 项**（没有秘密）。
    mcp_scope: mcp_execution.McpScope | None = None
    mcp_selections: list[mcp_execution.McpSelection] = field(default_factory=list)
    #: 本轮含密 MCP 产物的清理记录（相对路径 + 执行 id + 文件指纹，没有正文）。
    mcp_cleanup: mcp_secrets.CleanupRecord | None = None
    #: 上下文自动压缩的说明（成功 / 失败 / 正在压缩），以 log 事件推给界面
    context_notices: list[str] = field(default_factory=list)
    #: 这条对话是不是「刚开头」（标题还是兜底值）：是就交给调用方安排一次自动起标题
    title_pending: bool = False
    #: 是否把内核回报的 session_id 写回对话。主场运行为 True；@ 召唤轮恒为 False
    #: （召唤的智能体只回答这一轮，绝不续接 / 污染主场内核的会话记忆）。
    persist_session: bool = True
    #: 本轮的轨迹采集器；为 None 表示调试开关关闭（零写库）。
    trace: TraceRecorder | None = None
    #: 本轮任务卡的 MCP 绑定 id；为 None 表示走围栏通道或本轮不建卡。
    #: 收尾时据此判断「是否已通过 MCP 写过卡」并吊销令牌。
    mcp_task_context_id: str | None = None
    #: 本轮跑在哪台**远程设备**上；为 None = 跑在本机（升级前的行为）。
    #: 非空时这一轮不生成本机子进程，而是把请求转发给那台设备（见 ``devices/dispatch.py``）。
    remote_device: Device | None = None
    #: 远程执行的状态（远端对话 id / 远端 run id）：转发时填，事后读出来续接下一轮。
    remote_state: "device_dispatch.RemoteRun | None" = None
    #: 收尾任务由运行登记持有。只有终态写入成功才标记完成，失败后可重试。
    _abort_done: bool = field(default=False, repr=False)
    _abort_cancelled: bool = field(default=False, repr=False)
    _abort_detail: str | None = field(default=None, repr=False)
    _pending_terminal: AgentEvent | None = field(default=None, repr=False)
    #: 是否已经通过事件通道发布过 ``run.finished``：重复收尾不得再补发终态事件。
    _run_finished_published: bool = field(default=False, repr=False)
    #: 是否已经发布过 error 事件：失败轮只保留一个可读错误事件。
    _error_event_published: bool = field(default=False, repr=False)
    #: 回复事务真正提交成功后的落库状态与错误文案（供成功终态延后发布与归一化）。
    _persisted_status: str | None = field(default=None, repr=False)
    _persisted_error: str | None = field(default=None, repr=False)
    #: 账号池：本轮占用的账号租约（非池模式为 None）。
    credential_lease: "credential_broker.CredentialLease | None" = None
    #: 账号池：本轮未拼接前置上下文前的原始提示（首响前换号重试时重建提示用）。
    raw_prompt: str = ""
    #: 账号池：本轮用于历史回放的基础历史（首响前换号重试时重建提示用）。
    base_history: list[dict[str, str]] = field(default_factory=list)
    #: 账号池：本轮原始有效系统提示词（换号重试重建 transcript_prompt 时复用，避免被首轮清空）。
    base_system_prompt: str | None = None
    #: 记录网关的代理目标（读最近一次上游错误状态 / 摘要供失败分类）。
    recording_target: "recording_gateway.ProxyTarget | None" = None

    def owns_conversation_state(self) -> bool:
        """本轮是否拥有对话级内核状态（会话 id / 窗口 / 压缩时间）的写回权限。

        只有主场运行拥有；@ 召唤轮只保留自己的消息、计量与事件，不能改写主场
        的内核会话状态（R4e / R4f）。
        """
        return bool(self.persist_session)


@dataclass(frozen=True, slots=True)
class TurnCommit:
    """提交前固定本轮标识。提交调用报错时，以数据库中实际存在的行判定结果。"""

    assistant_message_id: str
    run_id: str


@dataclass(slots=True)
class SessionPlan:
    """一轮主场运行的会话决策（R4d）。

    分开记录准备前持久化的会话 ID、本轮是否主动要求新会话、隔离目录是否使其物理
    失效与是否允许写回，避免多个环节反复修改 ``conversation.session_id`` /
    ``ctx.session_id`` 导致状态互相覆盖。
    """

    persisted_id: str | None
    force_new: bool
    persist_session: bool
    invalidated: bool = False

    def resume_id(self) -> str | None:
        """本轮上下文应续接的会话 id；None = 新会话并回放历史。"""
        if not self.persist_session or self.force_new or self.invalidated:
            return None
        return self.persisted_id


@dataclass(slots=True)
class PrepareResources:
    """准备阶段逐步产生的可回收资源；由 ``_prepare_turn`` 统一按异常收尾。"""

    turn: TurnCommit | None = None
    run: ActiveRun | None = None
    task_context_id: str | None = None
    cleanup: mcp_secrets.CleanupRecord | None = None
    trace: TraceRecorder | None = None
    secrets: tuple[str, ...] = ()
    invalidation_needed: bool = False
    invalidation_done: bool = False
    invalidation_conversation_id: str | None = None
    invalidation_session_id: str | None = None
    #: 账号池：准备阶段已登记的租约 run_id（准备失败 / 取消时必须释放）。
    credential_lease_run_id: str | None = None


class ConfigurationError(Exception):
    pass


async def _load(session: AsyncSession, model: Any, pk: str) -> Any:
    entity = await session.get(model, pk)
    if entity is None:
        raise ConfigurationError(f"找不到 {model.__name__}：{pk}")
    return entity


def resolve_workspace(conversation: Conversation) -> str:
    """对话的工作目录：建对话时指定，没指定就按对话 ID 分配一个独立沙箱。"""
    settings = get_settings()
    raw = conversation.workspace_dir
    base = Path(raw).expanduser() if raw else settings.workspaces_root / conversation.id
    try:
        base = base.resolve()
        base.mkdir(parents=True, exist_ok=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigurationError(f"工作目录不可用：{base}（{exc}）") from exc
    return str(base)


def resolve_runtime(
    definition: AgentDefinition,
    profile: AgentProfile,
    gateway: Gateway | None,
    model_override: str | None = None,
) -> tuple[str | None, str | None, str | None, str | None]:
    """解析一次运行要用的网关地址 / API 密钥 / 鉴权方式 / 默认模型。

    地址、密钥与鉴权方式由 ``bind_gateway`` 统一决定（只有自定义网关才注入，
    官方链路与「没选网关」同义、由内核按自己的配置处理）。

    模型优先级：这条对话单独指定的模型 → 智能体的默认模型 → 内核默认模型。
    """
    binding = bind_gateway(definition, gateway)
    model = model_override or profile.model or definition.resolve_model(None)
    return binding.url, binding.api_key, binding.auth_style, model


#: 召唤轮的模型哨兵：召唤的智能体不认这条对话单独指定的模型（那是为主场
#: 智能体的网关挑的），用 ``None`` 之外的一个不可能值告诉 ``build_context``
#: 「显式忽略对话级模型」，与「主场没有对话级模型」（同为 None）区分开。
SUMMON_IGNORE_MODEL = "__summon_ignore_model__"

#: build_context 的「会话 id 未指定」哨兵：默认沿用 ``conversation.session_id``。
#: 召唤轮显式传 ``session_id=None``（不续接主场内核会话）必须与「没传」区分开，
#: 否则 ``None`` 会回退到对话的会话 id，把被召唤者接到主场的内核会话上。
_SESSION_AUTO = object()

#: prepare_run 的「归属未指定」哨兵：默认沿用 ``conversation.owner_id``。
#: 与「显式传入 None（本机 / 鉴权关闭）」区分开，避免可信调用方传 None 时被当成未传。
_OWNER_AUTO = object()


async def build_context(
    session: AsyncSession,
    definition: AgentDefinition,
    profile: AgentProfile,
    gateway: Gateway | None,
    conversation: Conversation,
    prompt: str,
    history: list[dict[str, str]],
    workspace: str,
    *,
    model_override: str | None = None,
    session_id: str | None | object = _SESSION_AUTO,
    credentials: dict[str, str] | None = None,
    mcp_notices: Sequence[str] | str | None = (),
) -> AgentContext:
    """组装一次运行的 :class:`AgentContext`。

    ``model_override`` / ``session_id`` 只在召唤轮使用：召唤的智能体不认这条对话
    单独指定的模型（那是为主场智能体的网关挑的），传 :data:`SUMMON_IGNORE_MODEL`
    表示显式忽略之（落回召唤者自己的默认模型）；也绝不续接主场内核的会话。
    主场运行不传 ``model_override``，沿用对话级模型 → 智能体默认 → 内核默认的优先级。

    ``credentials`` 可由调用方提前解密传入：上下文估算要在压缩前就把凭据说明块
    算进去，避免同一次运行解密两遍。
    """
    # 召唤轮的哨兵 = 显式忽略对话级模型（见 SUMMON_IGNORE_MODEL）。
    if model_override == SUMMON_IGNORE_MODEL:
        model_override = None
    else:
        model_override = model_override or conversation.model
    gateway_url, api_key, auth_style, model = resolve_runtime(
        definition, profile, gateway, model_override
    )
    options = definition.coerce_options(profile.options or {})
    if model:
        options.setdefault("model", model)
    # 凭据：本地加密保存、运行时解密后按环境变量注入（见 app.credentials），永远不进提示词。
    if credentials is None:
        credentials = await decrypt_for_profile(session, profile.id)
    network = await kernel_network.resolve(session, definition.id)
    return AgentContext(
        agent_id=profile.id,
        agent_name=profile.name,
        use_kernel_login=gateway is None or gateway.kind == "official",
        account_id=profile.account_id,
        options=options,
        gateway_url=gateway_url,
        api_key=api_key,
        auth_style=auth_style,
        model=model,
        # 内核级网络设置：CLI 子进程由运行层注入代理变量，API 内核自己建客户端时读取。
        network_mode=network.mode,
        network_proxy=network.proxy_url,
        # 统一拼装（核心记忆 + 用户偏好 + MCP 服务说明 + 人格 + 凭据说明）：只有这一份实现。
        system_prompt=compose_system_prompt(profile, credentials, mcp_notices=mcp_notices),
        credentials=credentials,
        workspace_dir=workspace,
        session_id=(
            conversation.session_id if session_id is _SESSION_AUTO else session_id
        ),
        history=history,
        prompt=prompt,
    )


def supports_sessions(definition: AgentDefinition, ctx: AgentContext) -> bool:
    if not definition.capabilities.sessions:
        return False
    probe = getattr(definition, "resume_supported", None)
    return bool(probe(ctx)) if callable(probe) else True


def apply_context_policy(
    ctx: AgentContext,
    settings: context_service.ContextSettings,
    conversation: Conversation | None,
) -> None:
    """把上下文上限 / 触发阈值写进上下文，供适配器生成内核原生压缩配置。

    - 上限按「自动跟随内核真实窗口」解析（见 ``ContextSettings.for_window``）；
    - 与平台压缩共用同一个 ``threshold_tokens``，避免「面板说没超、内核却提前压」。
    """
    # 召唤没有可复用的内核窗口，沿用用户设置的上限与阈值。
    window = conversation.context_kernel_window_tokens if conversation is not None else None
    effective = settings.for_window(window)
    ctx.context_limit_tokens = effective.limit_tokens
    ctx.context_trigger_tokens = effective.threshold_tokens


def _record_provider(prepared: PreparedRun) -> str:
    """账本行的 provider：网关协议优先，官方直连回落到适配器声明的协议。"""
    return (
        getattr(prepared.gateway, "protocol", None)
        or getattr(prepared.definition, "protocol", None)
        or ""
    )


#: 记录网关代理 URL 的稳定片段：收尾判定「本轮是否走了记录网关」。
RECORDING_GATEWAY_URL_MARKER = "/api/internal/usage-gateway/"


def _resolve_recording_gateway_binding(
    definition: AgentDefinition,
    gateway: Gateway | None,
    profile: AgentProfile,
    conversation: Conversation,
    run: ActiveRun,
    model: str | None,
    run_started_at: datetime | None = None,
    credential_member_id: str | None = None,
    *,
    trace_enabled: bool = False,
) -> tuple[GatewayBinding | None, dict[str, Any]]:
    """判定是否给本轮启用记录网关，同时返回结构化状态说明供 ``context_snapshot`` 记录。"""
    mode, explicit = recording_gateway.recording_gateway_mode_source()
    auto_enabled_by_trace = False
    if mode == recording_gateway.MODE_OFF:
        if not trace_enabled:
            return None, {"status": "disabled", "reason": "未开启记录网关"}
        if explicit:
            return None, {
                "status": "skipped_env_off",
                "reason": "环境变量 CODA_RECORDING_GATEWAY 显式设为 off",
            }
        if definition.runtime is Runtime.CLI and definition.capabilities.recording_gateway:
            mode = recording_gateway.MODE_AUTO
            auto_enabled_by_trace = True
        else:
            return None, {
                "status": "skipped_unsupported_kernel",
                "reason": "该内核未声明可注入的 base_url 通道",
            }
    if not definition.capabilities.recording_gateway:
        return None, {
            "status": "skipped_unsupported_kernel",
            "reason": "该内核未声明可注入的 base_url 通道",
        }
    if gateway is None:
        return None, {"status": "skipped_no_gateway", "reason": "本轮未绑定网关"}
    if gateway.kind == "custom":
        inject_key = True
    elif gateway.api_key_encrypted:
        # 官方链路填了 API Key：平台可以接管密钥注入。
        inject_key = True
    elif mode == recording_gateway.MODE_ON and definition.runtime is Runtime.CLI:
        # 官方 OAuth：平台没有密钥，只能原样透传内核自己的鉴权头。
        # 只对 CLI 内核有意义（账号登录态在那）；API 内核没有「自带登录」这回事。
        inject_key = False
    else:
        return None, {
            "status": "skipped_oauth_requires_on",
            "reason": "官方账号登录直通需设置 CODA_RECORDING_GATEWAY=on",
        }
    try:
        binding = bind_recording(
            definition,
            gateway,
            run_id=run.id,
            owner_id=conversation.owner_id,
            conversation_id=conversation.id,
            agent_type_id=definition.id,
            agent_profile_id=profile.id,
            model=model or "",
            provider=gateway.protocol or "",
            run_started_at=run_started_at,
            inject_key=inject_key,
            # 只有 CLI 内核需要网关补轨迹；API 内核自己的采集已经更完整（防双记）。
            capture_trace=definition.runtime is Runtime.CLI,
            usage_protocol=definition.usage_protocol,
            credential_member_id=credential_member_id,
        )
        return binding, {
            "status": "active_inject" if inject_key else "active_passthrough",
            "auto_enabled_by_trace": auto_enabled_by_trace,
        }
    except Exception:  # noqa: BLE001 - 代理注册失败必须回退直连，不能把整轮跑挂
        logger.warning("记录网关注册失败，本轮回退直连（原生解析兜底）", exc_info=True)
        return None, {"status": "error_fallback", "reason": "记录网关注册失败，已回退直连"}


def _recording_gateway_binding(
    definition: AgentDefinition,
    gateway: Gateway | None,
    profile: AgentProfile,
    conversation: Conversation,
    run: ActiveRun,
    model: str | None,
    run_started_at: datetime | None = None,
    credential_member_id: str | None = None,
    *,
    trace_enabled: bool = False,
) -> GatewayBinding | None:
    """按开关 / 能力 / 网关类型判断是否给本轮启用记录网关；不满足返回 ``None``。

    判据是适配器声明的 ``Capabilities.recording_gateway``（「有没有注入缝」），
    不再要求 ``base_url_env``。
    """
    binding, _ = _resolve_recording_gateway_binding(
        definition,
        gateway,
        profile,
        conversation,
        run,
        model,
        run_started_at=run_started_at,
        credential_member_id=credential_member_id,
        trace_enabled=trace_enabled,
    )
    return binding


def _apply_recording_gateway(ctx: AgentContext, binding: GatewayBinding | None) -> None:
    """把代理 URL / 一次性 token 写进上下文：子进程只拿代理 token，不拿上游密钥。"""
    if binding is None:
        return
    ctx.gateway_url = binding.url
    ctx.api_key = binding.api_key
    ctx.auth_style = binding.auth_style
    # passthrough（官方 OAuth）：base_url 指向代理，但平台不提供密钥，内核用自己的登录态。
    ctx.gateway_passthrough = binding.passthrough


async def _await_gateway_rows(run_id: str, timeout: float = 2.0) -> bool:
    """短暂等待记录网关把本 run 的行提交。

    代理在自己的会话里写账本；若收尾判定早于它提交，会误判成「网关没数据」而触发
    原生兜底，造成双记。这里只等一个很短的上限，拿不到就按现状继续（不阻塞用户）。

    **每次用独立会话**探测：SQLite 的读事务是快照隔离，复用主会话的旧事务会看不到
    别的连接新提交的账本行，轮询会白等。
    """
    deadline = time.monotonic() + timeout
    while True:
        async with SessionLocal() as probe:
            if await usage_ledger.has_gateway_rows(probe, run_id):
                return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.05)


async def _auto_compact_context(
    conversation: Conversation,
    rows: list[Message],
    *,
    system_prompt: str | None,
    prompt: str,
    settings: context_service.ContextSettings,
) -> list[str]:
    """用量达到阈值时压缩更早的历史；返回给运行日志的说明（失败也不打断本轮）。

    压缩是确定性的裁剪 + 摘要，不调模型、不阻塞用户继续输入；原始消息一条不删
    —— 只把「更早那一段」记进摘要并抬高偏移量，对话记录与导出保持完整。
    失败时**不改任何已存上下文**，本轮沿用原始历史。

    估算与裁剪都是纯 CPU（逐字扫正文）：丢进线程池执行，避免长对话把事件循环
    （以及正在推送的 SSE）堵住。
    """
    active = context_service.active_messages(rows, conversation)
    # 上限按「自动模式跟随内核真实窗口」解析：内核报的是模型真正的上限，
    # 平台默认 128k 只是不知道时的保守值（用户显式设过上限时以用户为准）。
    settings = settings.for_window(conversation.context_kernel_window_tokens)
    # 与面板展示同一个入口：有内核上报的快照就用快照，没有才按内容估算。
    used, _ = await run_in_threadpool(
        context_service.estimate_conversation,
        rows,
        conversation,
        system_prompt,
        prompt,
    )
    if used < settings.threshold_tokens:
        return []
    if not context_service.begin_compaction(conversation.id):
        return ["上下文压缩正在进行中，本轮沿用原上下文"]
    try:
        outcome = await run_in_threadpool(
            context_service.compact_context,
            active,
            previous_summary=conversation.context_summary,
            system_prompt=system_prompt,
            prompt=prompt,
            settings=settings,
            include_parts=bool(conversation.session_id),
            before_tokens=used,
        )
        conversation.context_summary = outcome.summary
        conversation.context_compacted_count += outcome.dropped
        conversation.context_compacted_at = datetime.now(timezone.utc)
        # 内核侧的会话不认我们裁剪后的历史：清掉会话 id，让本轮改用注入的历史（含摘要）。
        conversation.session_id = None
        context_service.finish_compaction(
            conversation.id,
            ok=True,
            before_tokens=outcome.before_tokens,
            after_tokens=outcome.after_tokens,
            dropped=outcome.dropped,
        )
        logger.info(
            "上下文已自动压缩：对话 %s 折叠 %s 条较早消息（估算 %s → %s tokens）",
            conversation.id,
            outcome.dropped,
            outcome.before_tokens,
            outcome.after_tokens,
        )
        return [
            f"上下文已自动压缩：{outcome.dropped} 条较早消息折叠为摘要"
            f"（估算 {outcome.before_tokens} → {outcome.after_tokens} tokens）"
        ]
    except Exception as exc:  # noqa: BLE001 - 压缩失败不能拖垮本轮对话
        context_service.finish_compaction(
            conversation.id, ok=False, before_tokens=used, error=str(exc)
        )
        logger.warning("上下文自动压缩失败，已保留原上下文", exc_info=True)
        return [f"上下文自动压缩失败，已保留原上下文继续本轮：{exc}"]


def _kernel_compact_notice(event: AgentEvent) -> str:
    """把内核原生压缩事件（``context.compacted``）翻成运行日志里的中文提醒。

    数字能对上就带上（压缩前后 token、折叠条数），对不上就只说发生了什么 ——
    各内核上报的字段参差，日志文案不依赖任何字段一定存在。
    """
    payload = event.payload or {}
    trigger = payload.get("trigger")
    label = "手动压缩" if trigger == "manual" else "内核自动压缩"
    pieces: list[str] = []

    def _int(value: Any) -> int | None:
        """数字字段取整；非数字 / 布尔一律 None（各内核上报字段参差）。"""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return int(value)

    pre, post, dropped = (
        _int(payload.get("pre_tokens")),
        _int(payload.get("post_tokens")),
        _int(payload.get("messages_summarized")),
    )
    if pre is not None:
        after = f"{post} tokens" if post is not None else "未知用量"
        pieces.append(f"{pre} → {after} tokens")
    if dropped is not None and dropped > 0:
        pieces.append(f"{dropped} 条较早消息")
    detail = f"（{'，'.join(pieces)}）" if pieces else ""
    return f"{label}：内核已把较早对话折叠为摘要{detail}，会话与上下文口径已按压缩后状态对齐"


def resolve_attachment(relative: str, workspace: str) -> str:
    """校验附件确实在本次运行的工作目录内，返回规范化的相对路径。

    实现与「📎 附件」提示块都在 :mod:`app.attachments`（协作域共用同一份），
    这里只把异常换成运行层的 ``ConfigurationError``。
    """
    try:
        return attachment_relative_path(relative, workspace)
    except AttachmentError as exc:
        raise ConfigurationError(str(exc)) from None


def compose_user_content(content: str, attachments: list[str] | None, workspace: str) -> str:
    """把附件写进用户提示词：文件已经落在工作目录里，这里明确点名让智能体去读。

    这样做的好处是与内核无关 —— 只要能读工作目录的文件（Claude Code / Codex / Gemini CLI /
    custom-cli 都行），附件就生效，不需要适配器或事件协议做任何改动。
    """
    paths = [resolve_attachment(item, workspace) for item in attachments or []]
    return compose_with_attachments(content, paths)


def transcript_prompt(system_prompt: str | None, history: list[dict[str, str]], prompt: str) -> str:
    """用于既不支持系统提示词参数、也不支持会话续接的智能体。"""
    lines = []
    if system_prompt:
        lines.append(f"[system]\n{system_prompt}")
    for turn in history:
        label = "user" if turn["role"] == "user" else "assistant"
        lines.append(f"[{label}]\n{turn['content']}")
    lines.append(f"[user]\n{prompt}\n\n[assistant]")
    return "\n\n".join(lines)


def prior_context_prompt(history: list[dict[str, str]], prompt: str) -> str:
    """session 型内核没有可续接会话时，把库里的最近几轮最终回复作为前置上下文。

    触发场景：刚换了智能体 / 工作目录（会话记忆被有意清掉）、手动重置记忆、
    隔离目录重建。历史只含每轮的最终回复（``context.clip_history`` 的产物），
    工具调用与推理过程不进上下文。一旦本轮跑出新的 session_id，下一轮就恢复
    内核原生续接，此注入自动退场。
    """
    if not history:
        return prompt
    lines = ["以下是本对话此前的交流记录（你尚未参与，作为背景参考）："]
    for turn in history:
        label = "用户" if turn["role"] == "user" else "智能体"
        lines.append(f"[{label}]\n{turn['content']}")
    lines.append("—— 请基于以上背景，回应用户下面这条最新的话：")
    lines.append(prompt)
    return "\n\n".join(lines)


async def load_profile(
    session: AsyncSession, profile_id: str, *, conversation: Conversation | None = None
) -> tuple[AgentProfile, Gateway | None, AgentDefinition]:
    profile = await _load(session, AgentProfile, profile_id)
    if conversation is not None:
        try:
            profile = conversation_profile(conversation, profile, for_run=True)
        except ValueError as exc:
            raise ConfigurationError("原内核配置无法读取，请重新选择智能体") from exc
    elif profile.deleted_at is not None:
        raise ConfigurationError(f"智能体「{profile.name}」已删除")
    if not profile.enabled:
        raise ConfigurationError(f"智能体「{profile.name}」已停用")
    gateway = await session.get(Gateway, profile.gateway_id) if profile.gateway_id else None
    try:
        definition = get_agent(profile.type_id)
    except KeyError as exc:
        raise ConfigurationError(str(exc)) from None
    return profile, gateway, definition


async def pick_default_profile(
    session: AsyncSession, owner_id: str | None = None
) -> AgentProfile | None:
    """新建对话时「不问就用它」的智能体，按顺序挑第一个命中的：

    1. 点过五角星的默认智能体（`is_default`）；
    2. 该用户只有一个启用的智能体时，就是它（刚装好、还没点过星的那会儿）；
    3. 都没有 → None，由调用方给出「去智能体页点个星」的中文提示。

    ``owner_id`` 非空时只在那个用户的智能体里挑；管理员传 None 才看全场。
    """
    stmt = select(AgentProfile).where(
        AgentProfile.deleted_at.is_(None),
        AgentProfile.enabled == True,  # noqa: E712
    )
    if owner_id is not None:
        stmt = stmt.where(AgentProfile.owner_id == owner_id)
    active = (await session.execute(stmt.order_by(AgentProfile.created_at))).scalars().all()
    for profile in active:
        if profile.is_default:
            return profile
    return active[0] if len(active) == 1 else None


async def prepare_run(
    session: AsyncSession,
    conversation_id: str,
    payload: Any,
    *,
    trace_enabled: bool = False,
    scenario: mcp_execution.McpScenario | None = None,
    owner_id: str | None | object = _OWNER_AUTO,
) -> PreparedRun:
    """准备一轮对话运行。

    ``scenario`` / ``owner_id`` 由**可信调用方**（IM 桥、设备执行方、API）显式传入：

    * ``owner_id`` 默认沿用 ``conversation.owner_id``；传入值必须是后端已核验的归属，
      绝不能用请求里的 user_id / tenant_id；
    * ``scenario`` 用于把 IM / 远程执行等入口标成本轮的真实场景（默认按发消息 / 重生成 / 召唤推断）。
    """
    return await _prepare_turn(
        session,
        conversation_id,
        payload,
        trace_enabled,
        scenario=scenario,
        owner_id=owner_id,
    )


async def regenerate_last(
    session: AsyncSession, conversation_id: str, *, trace_enabled: bool = False
) -> PreparedRun:
    """复用最后一条用户消息，与普通发送共用执行端、上下文和运行登记。"""
    return await _prepare_turn(session, conversation_id, None, trace_enabled)


async def _prepare_turn(
    session: AsyncSession,
    conversation_id: str,
    payload: Any,
    trace_enabled: bool,
    *,
    scenario: mcp_execution.McpScenario | None = None,
    owner_id: str | None | object = _OWNER_AUTO,
    resources: PrepareResources | None = None,
) -> PreparedRun:
    if not registry.reserve(conversation_id):
        raise ConfigurationError("这条对话正在回复，请等本轮结束后再发送")
    resources = resources or PrepareResources()
    try:
        return await _prepare_reserved(
            session,
            conversation_id,
            payload,
            trace_enabled,
            scenario=scenario,
            owner_id=owner_id,
            resources=resources,
        )
    except BaseException as exc:
        cancelled = isinstance(exc, asyncio.CancelledError)
        # 先让出 / 回滚主事务，独立终态或会话失效补写才不会被主事务写锁挡住。
        # 已提交成功后的 rollback 是空操作，不影响已落库消息。
        await _rollback_quietly(session)
        detail = None if cancelled else "本轮准备失败，请重试"
        settle_task = asyncio.create_task(
            _settle_prepare_resources(
                resources, cancelled=cancelled, detail=detail
            )
        )
        # 准备阶段的收尾由这个任务负责；等待期间再次收到取消也不打断清理。
        await _wait_owned_task(settle_task)
        raise
    finally:
        registry.release(conversation_id)


async def _cleanup_managed_files(record: mcp_secrets.CleanupRecord | None) -> None:
    """清掉本轮登记过的含密产物（幂等；只删登记过的文件）。

    运行结束（正常 / 取消 / 异常）都要调用它：含密配置不该在隔离目录里留一辈子。
    桥接租约与文件清理相互独立：任一步失败都不能阻止另一步执行。
    """
    if record is None:
        return
    if record.bridge_lease_ids:
        from . import mcp_bridge

        lease_ids = list(record.bridge_lease_ids)
        try:
            await mcp_bridge.release_leases(lease_ids)
        except Exception:  # noqa: BLE001 - 保留租约 id 供下次重试，文件仍要继续清理
            logger.warning("清理 MCP 桥接租约失败，已保留租约记录", exc_info=True)
        else:
            record.bridge_lease_ids.clear()
    if record.is_empty():
        return
    home = Path(record.home) if record.home else None
    if home is None:
        record.files.clear()
        return
    try:
        for warning in mcp_secrets.cleanup_managed_files(home, record):
            logger.warning("清理含密 MCP 产物未完成：%s", warning)
    except (OSError, mcp_execution.McpError):
        # 保留清单阻止再次使用，不能让清理故障覆盖原异常或取消。
        logger.warning("清理含密 MCP 产物失败，请检查隔离目录和清单")


async def _mark_turn_terminal(
    message_id: str | None,
    run_id: str | None,
    *,
    cancelled: bool,
    detail: str | None = None,
    secrets: tuple[str, ...] | list[str] = (),
) -> tuple[str, str | None] | None:
    """只补写本轮仍在生成的消息。未命中时读回同一轮已提交的结果，不补造消息。"""
    if not message_id or not run_id:
        raise RuntimeError("缺少本轮消息标识，无法写入终态")
    error_text = None if cancelled else (
        scrub(detail or "", secrets) or "本轮在启动前中止，请重试"
    )
    identity = (Message.id == message_id, Message.run_id == run_id)
    async with SessionLocal() as verify:
        result = await verify.execute(
            update(Message)
            .where(*identity, Message.status == "streaming")
            .values(status="interrupted" if cancelled else "error", error=error_text)
        )
        # 提交确认丢失时，数据库可能已经保存了回复。不能再对外宣告失败。
        if result.rowcount == 0:
            row = (await verify.execute(
                select(Message.status, Message.error).where(*identity)
            )).one_or_none()
            if row is not None:
                return ("cancelled" if row.status == "interrupted" else row.status, row.error)
        await verify.commit()
    return None


async def _rollback_quietly(session: AsyncSession) -> None:
    """尽力回滚主事务以释放写锁；失败只记日志，不覆盖原始异常或取消。"""
    try:
        await session.rollback()
    except BaseException as error:  # noqa: BLE001 - 清理失败不能掩盖原始异常
        logger.warning(
            "回滚主事务失败：%s",
            type(error).__name__,
            exc_info=(type(error), error, error.__traceback__),
        )


async def _commit_turn(session: AsyncSession) -> None:
    """在传播取消前等提交结束，由调用方释放事务后按本轮标识核对结果。"""
    task = asyncio.create_task(session.commit())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await _wait_owned_task(task)
        raise


async def _clear_session_invalidation_row(
    conversation_id: str, previous_session_id: str
) -> None:
    """独立短事务按「仍等于旧值」条件清空旧会话，随后移除持久失效标记。"""
    async with SessionLocal() as clear:
        await clear.execute(
            update(Conversation)
            .where(
                Conversation.id == conversation_id,
                Conversation.session_id == previous_session_id,
            )
            .values(session_id=None)
        )
        await clear.commit()
    isolation.forget_session_invalidation(
        isolation.scope_home_root(conversation_id), previous_session_id
    )


async def _persist_session_invalidation(
    conversation_id: str,
    previous_session_id: str | None,
    *,
    resources: PrepareResources | None = None,
) -> bool:
    """把隔离目录新建导致的旧会话失效显式持久化（R4c / R4d）。

    目录新建时已在作用域目录写下持久失效标记；这里用独立短事务条件清除数据库
    里的旧值，成功后移除标记。若清除被取消，先等独立写事务真正结束再传播取消
    （避免调用方立刻读到旧值）；若失败则保留标记，下次准备自动识别并重试。
    """
    if not previous_session_id:
        if resources is not None:
            resources.invalidation_done = True
        return True
    task = asyncio.create_task(
        _clear_session_invalidation_row(conversation_id, previous_session_id)
    )
    cancelled_exc: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled_exc = exc
            continue
        except BaseException:
            break
    success = False
    if task.done():
        if task.cancelled():
            success = False
        else:
            error = task.exception()
            if error is None:
                success = True
            else:
                logger.warning(
                    "持久化会话失效失败（新隔离目录已建立），已保留失效标记供下次重试：%s",
                    type(error).__name__,
                    exc_info=(type(error), error, error.__traceback__),
                )
    if success and resources is not None:
        resources.invalidation_done = True
    if cancelled_exc is not None:
        raise cancelled_exc
    return success


async def _settle_prepare_resources(
    resources: PrepareResources,
    *,
    cancelled: bool,
    detail: str | None,
) -> None:
    """准备流程未交出 ``PreparedRun`` 时的统一收尾（R7c / R7e / R7f / R4d）。

    主事务此时已经回滚/结束；每一步独立兜底，辅助清理失败不阻止其余释放，
    原始异常（或取消）由调用方继续传播。
    """
    status = "cancelled" if cancelled else "error"
    if resources.credential_lease_run_id:
        try:
            await credential_broker.release(resources.credential_lease_run_id)
        except Exception:  # noqa: BLE001 - 租约释放失败不能掩盖原始异常
            logger.warning("准备失败收尾释放账号租约失败", exc_info=True)
        resources.credential_lease_run_id = None
    if (
        not resources.invalidation_done
        and resources.invalidation_conversation_id
        and resources.invalidation_session_id
    ):
        if not resources.invalidation_needed:
            # 隔离层可能在抛错前已经写下持久失效标记（例如写入阶段失败）；
            # 按标记补做一次数据库清除，避免回滚后旧会话被错误续接。
            pending = isolation.pending_invalidated_sessions(
                isolation.scope_home_root(resources.invalidation_conversation_id)
            )
            resources.invalidation_needed = (
                resources.invalidation_session_id in pending
            )
        if resources.invalidation_needed:
            try:
                await _persist_session_invalidation(
                    resources.invalidation_conversation_id,
                    resources.invalidation_session_id,
                    resources=resources,
                )
            except (Exception, asyncio.CancelledError):  # noqa: BLE001
                # 保留失效标记给下次重试；辅助清理失败不阻止其余收尾。
                logger.warning("准备失败后持久化会话失效失败", exc_info=True)
    run = resources.run
    if run is not None:
        try:
            recording_gateway.registry.revoke_run(run.id)
        except Exception:  # noqa: BLE001
            logger.warning("准备失败收尾吊销记录网关失败", exc_info=True)
    try:
        await _cleanup_managed_files(resources.cleanup)
    except Exception:  # noqa: BLE001
        logger.warning("准备失败收尾清理受管文件失败", exc_info=True)
    if resources.task_context_id:
        try:
            task_card_mcp.finish(
                resources.task_context_id,
                "interrupted" if cancelled else "failed",
            )
        except Exception:  # noqa: BLE001
            logger.warning("准备失败收尾结束任务卡上下文失败", exc_info=True)
    turn = resources.turn
    if turn is not None:
        # 提交调用抛异常时无法仅凭返回值判断事务结果：原事务已结束/回滚、写锁已
        # 释放，这里按保存的消息 id + run_id + streaming 条件更新实际存在的行；
        # 真正回滚时 UPDATE 命中 0 行，不会补造消息（R7h）。
        try:
            await _mark_turn_terminal(
                turn.assistant_message_id,
                turn.run_id,
                cancelled=cancelled,
                detail=detail,
                secrets=resources.secrets,
            )
        except Exception:  # noqa: BLE001 - 终态补写失败不能掩盖原始异常
            logger.warning("准备失败后补写助手消息终态失败", exc_info=True)
    if resources.trace is not None:
        try:
            await resources.trace.flush()
        except Exception:  # noqa: BLE001
            logger.warning("准备失败收尾 flush 轨迹失败", exc_info=True)
    if run is not None:
        try:
            registry.finish(run, status)
        except Exception:  # noqa: BLE001
            logger.warning("准备失败收尾释放运行登记失败", exc_info=True)
        with contextlib.suppress(Exception):
            run.close()


async def _settle_prepared(prepared: PreparedRun) -> None:
    """统一终态收尾执行者（启动前中止 / 后台首次读取失败或取消 / 消费异常）。

    每项资源清理独立兜底，确保即使终态写入异常也释放运行登记与订阅；只有终态
    成功写入后 ``_abort_done`` 才为真，从而允许因写异常失败时再调用重试。
    所有步骤幂等：重复收尾不重复发布终态事件，也不会覆盖已经完成的回复。

    收尾只使用运行登记里的稳定标识（``run.id`` / ``run.assistant_message_id``），
    绝不读取可能已随事务回滚而过期 / 脱离会话的 ORM 实例（R7g / R7h）。
    """
    run = prepared.run
    cancelled = bool(getattr(prepared, "_abort_cancelled", False))
    status = "cancelled" if cancelled else "error"
    detail = getattr(prepared, "_abort_detail", None)
    secrets = getattr(run, "secrets", ()) or ()
    error_text = None if cancelled else (
        scrub(detail or "", secrets) or "本轮在启动前中止，请重试"
    )
    persisted = getattr(prepared, "_persisted_status", None)
    written = persisted is not None
    if written:
        status = persisted
        error_text = getattr(prepared, "_persisted_error", None)
    try:
        try:
            recording_gateway.registry.revoke_run(run.id)
        except Exception:  # noqa: BLE001
            logger.warning("运行收尾吊销记录网关失败", exc_info=True)
        if prepared.credential_lease is not None:
            try:
                await credential_broker.release(prepared.credential_lease.run_id)
            except Exception:  # noqa: BLE001
                logger.warning("运行收尾释放账号租约失败", exc_info=True)
        try:
            await _cleanup_managed_files(getattr(prepared, "mcp_cleanup", None))
        except Exception:  # noqa: BLE001
            logger.warning("运行收尾清理受管文件失败", exc_info=True)
        # 回滚后 ORM 对象可能已经脱离会话。只有运行登记中的标识可用于补写。
        if not written and run.assistant_message_id:
            try:
                existing = await _mark_turn_terminal(
                    run.assistant_message_id,
                    run.id,
                    cancelled=cancelled,
                    detail=detail,
                    secrets=secrets,
                )
                if existing is not None:
                    status, error_text = existing
                written = True
            except Exception:  # noqa: BLE001 - 写入失败不阻止释放，后续可重试
                logger.warning("运行收尾补写助手消息终态失败", exc_info=True)
        task_context_id = getattr(prepared, "mcp_task_context_id", None)
        if task_context_id:
            try:
                card_status = {"cancelled": "interrupted", "complete": "complete"}.get(
                    status, "failed"
                )
                task_card_mcp.finish(task_context_id, card_status)
            except Exception:  # noqa: BLE001
                logger.warning("运行收尾结束任务卡上下文失败", exc_info=True)
        trace = getattr(prepared, "trace", None)
        if trace is not None:
            try:
                await trace.flush()
            except Exception:  # noqa: BLE001
                logger.warning("运行收尾 flush 轨迹失败", exc_info=True)
        try:
            _publish_terminal(prepared, status, error_text, settling=True)
        except Exception:  # noqa: BLE001 - 订阅释放比事件更优先
            logger.warning("运行收尾发布终态事件失败", exc_info=True)
    finally:
        # 无论前面哪一步意外失败，都必须释放运行登记并关闭订阅。
        try:
            registry.finish(run, status)
        except Exception:  # noqa: BLE001
            logger.warning("运行收尾释放运行登记失败", exc_info=True)
        finally:
            with contextlib.suppress(Exception):
                run.close()
    if written:
        prepared._abort_done = True


def _start_settlement(
    prepared: PreparedRun,
    *,
    cancelled: bool,
    detail: str | None = None,
) -> asyncio.Task[None]:
    """同步获取或创建共享收尾任务（供异步入口与任务完成回调复用）。"""
    task = prepared.run.settlement_task
    if task is not None and (not task.done() or prepared._abort_done):
        return task
    # 第一次收尾决定异常原因；并发调用或失败后的重试不能改写已经发布的终态。
    if task is None:
        prepared._abort_cancelled = cancelled
        prepared._abort_detail = detail
    task = asyncio.create_task(_settle_prepared(prepared))
    prepared.run.settlement_task = task
    return task


async def _ensure_settlement(
    prepared: PreparedRun,
    *,
    cancelled: bool,
    detail: str | None = None,
) -> None:
    """启动或等待本轮共享收尾任务：并发 / 重复调用共用同一次清理（R7d / R7f）。"""
    if getattr(prepared, "_abort_done", False):
        return
    task = _start_settlement(prepared, cancelled=cancelled, detail=detail)
    await asyncio.shield(task)


async def abort_prepared(
    prepared: PreparedRun, *, cancelled: bool = False, detail: str | None = None
) -> None:
    """准备完成但**尚未启动**就失败时（提交 / 调度异常）回收本轮全部资源。

    并发调用等待同一次清理；调用者被取消只向调用者传播 CancelledError，由内部
    持有的清理任务继续完成（明确的资源所有者）；物理清理/终态写入/登记释放
    均幂等，终态写入失败时允许再次调用重试。已经交给后台任务的运行不受影响。
    """
    run = prepared.run
    if getattr(run, "task", None) is not None:
        # 已有后台任务（运行中或已结束）：不属于「启动前中止」，不再抢收。
        return
    if getattr(prepared, "_abort_done", False):
        return
    if not cancelled and detail is None:
        detail = "本轮在启动前中止，请重试"
    await _ensure_settlement(prepared, cancelled=cancelled, detail=detail)


async def _prepare_reserved(
    session: AsyncSession,
    conversation_id: str,
    payload: Any,
    trace_enabled: bool,
    *,
    scenario: mcp_execution.McpScenario | None = None,
    owner_id: str | None | object = _OWNER_AUTO,
    resources: PrepareResources,
) -> PreparedRun:
    regenerate = payload is None
    conversation = await _load(session, Conversation, conversation_id)
    #: 本轮运行的稳定标识：准备期就要用于账号池租约与日志，落库消息与本轮全程共用同一值。
    run_id = uuid.uuid4().hex

    # —— @ 召唤：这一轮换被召唤的智能体作答，对话归属与会话记忆保持主场 ——————————
    # 召唤轮的三条铁规矩（都在下面逐条落实）：
    #   1. 不续接主场内核的会话（session_id=None），自己回报的 session_id 也不写回对话；
    #   2. 技能与 MCP 按「严格仅分配」物化到独立的一次性隔离目录（作用域带 run 前缀），
    #      绝不碰主场智能体在这条对话里的隔离目录 —— 同内核时两边会共用目录名；
    #   3. 不用这条对话单独指定的模型（那是为主场智能体的网关挑的），跟召唤者自己的默认。
    summon_profile_id = getattr(payload, "summon_profile_id", None)
    if summon_profile_id:
        if summon_profile_id == conversation.agent_profile_id:
            raise ConfigurationError("这个智能体就是本对话的智能体，直接发消息即可")
        profile, gateway, definition = await load_profile(session, summon_profile_id)
        persist_session = False
        home_scope = f"summon-{uuid.uuid4().hex}"
    else:
        profile, gateway, definition = await load_profile(
            session, conversation.agent_profile_id, conversation=conversation
        )
        persist_session = True
        home_scope = None

    #: 这条对话绑在哪台执行端上（方案 07）：本机照旧；远程设备走「转发」路径。
    try:
        device = await _bound_device(session, conversation, kernel_type_id=definition.id)
    except device_service.DeviceError as exc:
        raise ConfigurationError(str(exc)) from exc
    if regenerate and (
        (device is not None and device.kind == "remote")
        or (conversation.device_id == device_service.AUTO_DEVICE_ID and conversation.device_session_id)
    ):
        raise ConfigurationError("远程执行的对话暂不支持重新生成，请先转移执行端")
    if device is not None and device.kind == "remote":
        if summon_profile_id:
            raise ConfigurationError("绑在远程设备上的对话暂不支持 @ 召唤")
        return await prepare_remote_run(
            session,
            conversation,
            payload,
            profile,
            definition,
            device,
            trace_enabled=trace_enabled,
            resources=resources,
        )

    #: 只有「主场运行 + 持久会话 + MCP 内核 + 灰度开关打开」才挂任务卡 MCP。
    mcp_task_card_enabled = bool(
        persist_session
        and not summon_profile_id
        and definition.capabilities.mcp
        and get_settings().task_card_mcp
        and task_card_route_allowed(definition)
    )
    mcp_task_context_id: str | None = None

    # —— 范围与选择：先确定「这一轮是谁在跑、能用什么」，再读历史 / 取密 / 物化 ——
    # 范围**只由后端构造**：对话归属是可信来源，绝不从请求字段推导。
    if summon_profile_id:
        scope_scenario = mcp_execution.McpScenario.SUMMON
    elif scenario is not None:
        # 可信调用方（IM / 远程执行等）显式声明的真实场景。
        scope_scenario = scenario
    elif regenerate:
        scope_scenario = mcp_execution.McpScenario.REGENERATE
    else:
        scope_scenario = mcp_execution.McpScenario.CHAT
    scope_owner = conversation.owner_id if owner_id is _OWNER_AUTO else owner_id
    if owner_id is not _OWNER_AUTO and conversation.owner_id != scope_owner:
        # 可信调用方传来的归属必须与父对话一致：不一致说明上游授权与对话不匹配，
        # 直接拒绝，绝不按外部传入的 owner 去取密。
        raise ConfigurationError("本轮运行归属与对话归属不一致，已拒绝执行")
    scope = mcp_execution.build_scope(
        owner_id=scope_owner,
        profile_id=profile.id,
        scenario=scope_scenario,
        conversation_id=conversation.id,
        device_id=device.id if device is not None else None,
    )
    cleanup_record = mcp_secrets.CleanupRecord(execution_id=scope.execution_id)
    resources.cleanup = cleanup_record
    # —— 会话决策：先记录准备前持久化的原会话与当轮意图，不在读取历史前改脏 ORM ——
    # 召唤轮严格不改动主场会话（R4e：reset_session 只在主场生效）。
    persisted_session_id = conversation.session_id
    reset_requested = bool(getattr(payload, "reset_session", False)) and not summon_profile_id
    plan = SessionPlan(
        persisted_id=persisted_session_id,
        force_new=bool(regenerate or reset_requested),
        persist_session=persist_session,
    )
    # —— 内核账号池：选号 + 申请并发租约（自定义网关 / 池关闭 / 不支持池 → 返回 None）——
    credential_lease = None
    try:
        credential_lease = await credential_broker.acquire(
            session,
            definition=definition,
            gateway=gateway,
            profile=profile,
            conversation=None if summon_profile_id else conversation,
            run_id=run_id,
            timeout_seconds=get_settings().run_timeout_seconds,
        )
    except AccountError as exc:
        raise ConfigurationError(str(exc)) from None
    if credential_lease is not None:
        resources.credential_lease_run_id = credential_lease.run_id
    # 跨账号会话保护：本轮选中的账号不是该对话的粘性账号 → 失效旧会话 id，改走历史回放。
    if (
        not summon_profile_id
        and persist_session
        and credential_lease is not None
        and conversation.credential_member_id
        and credential_lease.member_id != conversation.credential_member_id
    ):
        plan.invalidated = True
    if not summon_profile_id and persist_session and persisted_session_id:
        resources.invalidation_conversation_id = conversation.id
        resources.invalidation_session_id = persisted_session_id
        pending = isolation.pending_invalidated_sessions(
            isolation.scope_home_root(conversation.id)
        )
        if persisted_session_id in pending:
            # 上一轮目录新建后数据库清除被取消/失败：本轮继续按物理失效处理并重试清除。
            plan.invalidated = True
            resources.invalidation_needed = True
    if not summon_profile_id and (plan.force_new or plan.invalidated):
        # 只改内存对象上的有效会话视图（不标脏 ORM，避免 autoflush 抢占 SQLite 写锁）；
        # 主事务确实需要持久化 NULL 时在提交前显式 flag_modified。
        set_committed_value(conversation, "session_id", None)
    if plan.invalidated and plan.persisted_id:
        await _persist_session_invalidation(
            conversation.id, plan.persisted_id, resources=resources
        )
    try:
        selections = await mcp_execution.resolve_bindings(session, scope, profile)
    except mcp_execution.McpError as exc:
        raise ConfigurationError(str(exc)) from None
    # 服务说明（声明式 prompt_notice）只在**准备阶段真正尝试一次**；压缩前的估算
    # 按已选好的无密选择生成，最终提示等 prepare_mcp_home 后按实际挂载重拼（R4）。
    provisional_notices = mcp_execution.prompt_notices_from_selections(
        selections, scenario=scope_scenario
    )

    async def _record_invalidation() -> None:
        """隔离层明确标记失效后，持久化旧会话失效并同步有效视图（幂等）。"""
        if summon_profile_id or not persist_session or not persisted_session_id:
            return
        if not (ctx.session_invalidated or plan.invalidated):
            return
        plan.invalidated = True
        resources.invalidation_needed = True
        resources.invalidation_conversation_id = conversation.id
        resources.invalidation_session_id = persisted_session_id
        set_committed_value(conversation, "session_id", None)
        if not resources.invalidation_done:
            await _persist_session_invalidation(
                conversation.id, persisted_session_id, resources=resources
            )

    try:
        workspace = getattr(payload, "workspace_dir", None) or resolve_workspace(conversation)

        existing = await context_service.load_history(session, conversation)
        replaced_ids: tuple[str, ...] = ()
        if regenerate:
            last = next((i for i in reversed(range(len(existing))) if existing[i].role == "user"), None)
            if last is None:
                raise ConfigurationError("没有可用于重新生成的用户消息")
            user_message = existing[last]
            replaced_ids = tuple(m.id for m in existing[last + 1:] if m.role == "assistant")
            existing = existing[:last]
            content = request_text = user_message.content
        else:
            request_text = payload.content
            content = compose_user_content(request_text, getattr(payload, "attachments", None), workspace)
            user_message = Message(conversation_id=conversation.id, role="user", content=content)
        turn_index = sum(1 for row in existing if row.role == "user")
        # 任务卡协议与凭据说明块都要在估算之前并进提示词：它们同样占窗口。
        notice = ""
        if mcp_task_card_enabled:
            mcp_task_context_id, notice = await _begin_task_card_context(
                session, conversation, request_text
            )
            resources.task_context_id = mcp_task_context_id
        if not notice and persist_session:
            notice = await _task_card_notice(session, conversation.id, request_text)
        prompt_text = f"{content}\n\n{notice}" if notice else content
        credentials = await decrypt_for_profile(session, profile.id)
        context_settings = await context_service.resolve_settings(session, conversation)
        pre_history = context_service.build_history(existing, conversation)
        if summon_profile_id:
            # 召唤轮：无可续接会话是常态，共享对话历史（只含最终回复）作为前置上下文。
            ctx = await build_context(
                session, definition, profile, gateway, conversation, prompt_text, pre_history, workspace,
                model_override=SUMMON_IGNORE_MODEL, session_id=None, credentials=credentials,
                mcp_notices=provisional_notices,
            )
        else:
            ctx = await build_context(
                session, definition, profile, gateway, conversation, prompt_text, pre_history, workspace,
                session_id=plan.resume_id(), credentials=credentials,
                mcp_notices=provisional_notices,
            )
            ctx.persisted_session_id = persisted_session_id
        if credential_lease is not None:
            # 账号池选号结果注入上下文：runner 据此做隔离物化，绝不覆写全局登录态。
            ctx.credential_member_id = credential_lease.member_id
            ctx.credential_slot_ref = credential_lease.slot_ref
        # 原生压缩口径：上限 / 阈值在估算与压缩都算完之后再下发，保证与平台压缩同一份。
        apply_context_policy(ctx, context_settings, conversation if plan.persist_session else None)
        # 适配器据此只预允许任务卡工具（见 Claude Code / CodeBuddy 的权限配置）。
        ctx.task_card_mcp = bool(mcp_task_context_id)
        skill_warnings = await prepare_skill_home(
            session, definition, profile, conversation, ctx, scope_id=home_scope
        )
        await _record_invalidation()
        try:
            mcp_warnings = await prepare_mcp_home(
                session,
                definition,
                profile,
                conversation,
                ctx,
                scope_id=home_scope,
                task_card_context_id=mcp_task_context_id,
                scope=scope,
                selections=selections,
                cleanup=cleanup_record,
            )
        except mcp_execution.McpError as exc:
            # 运行前的 MCP 失败要转成配置错误：接口层据此给 409，而不是 500。
            raise ConfigurationError(str(exc)) from None
        # 无技能挂载面、由 MCP 物化首次建家的情况也要持久化失效（R4c）。
        await _record_invalidation()
        if mcp_task_context_id:
            # 家目录已物化：把令牌落进 task-card/，MCP 子进程才读得到。
            root = (
                task_card_mcp.write_credentials(mcp_task_context_id, ctx.home_dir)
                if ctx.home_dir
                else None
            )
            if root is None:
                logger.warning("任务卡 MCP 凭据无法落盘，本轮工具调用会失败")
                task_card_mcp.finish(mcp_task_context_id, "failed")
                mcp_task_context_id = None
                resources.task_context_id = None
                ctx.task_card_mcp = False
                raise ConfigurationError(
                    "任务进度卡 MCP 凭据写入失败，已终止本轮准备，请检查隔离目录权限"
                )
        # 最终提示只看真实挂载结果（准备失败、可回退项、挂载审计剔除都反映在这里），
        # 并统一并入适配器渲染的技能索引（R4a：不能把物化阶段写入的索引覆盖掉）。
        mounted_notices = mcp_execution.mounted_prompt_notices(selections, ctx.mcp_servers)
        ctx.system_prompt = system_prompt_with_skill_index(
            compose_system_prompt(profile, credentials, mcp_notices=mounted_notices),
            ctx.skill_index_prompt,
        )
        effective_system_prompt = ctx.system_prompt

        # 落库的仍是用户原文 + 附件说明；任务卡协议只进本轮请求，不污染对话记录。
        if not regenerate:
            session.add(user_message)

        # —— 上下文自动压缩：先量一量这一轮会不会顶到阈值，再决定历史怎么裁 ————————
        # 召唤轮是隔离的一次性作答，不修改主场会话的压缩摘要 / 会话 id（R4e）；
        # 否则一次大上下文召唤可能替主场清空会话，违反召唤隔离约定。
        if summon_profile_id:
            context_notices = []
            compaction_cleared = False
        else:
            session_before_compact = conversation.session_id
            context_notices = await _auto_compact_context(
                conversation,
                existing,
                system_prompt=effective_system_prompt,
                prompt=prompt_text,
                settings=context_settings,
            )
            compaction_cleared = bool(
                session_before_compact is not None and conversation.session_id is None
            )
        history = context_service.build_history(existing, conversation)
        ctx.history = history
        if not summon_profile_id and compaction_cleared:
            # 压缩清掉内核会话 id（改用注入的历史与摘要），同步到本轮上下文；
            # 物化 / 新建隔离目录 / 主动重置已置空的决定不能被旧值写回（R4b）。
            ctx.session_id = None
        if summon_profile_id:
            ctx.prompt = prior_context_prompt(history, ctx.prompt)
        session_invalidated_by_pool = False
        if not summon_profile_id and not supports_sessions(definition, ctx):
            # 进入不支持原生续接的账号池模式时，把进入前保存的旧原生会话标记为失效，
            # 避免切回普通模式后跳到旧会话而遗漏账号池期间的中间历史。
            if ctx.credential_member_id and conversation.session_id is not None:
                session_invalidated_by_pool = True
            ctx.session_id = None
            if not definition.capabilities.native_system_prompt:
                ctx.prompt = transcript_prompt(ctx.system_prompt, history, prompt_text)
                ctx.system_prompt = None
        elif not summon_profile_id and ctx.session_id is None:
            # session 型内核但没有可续接的会话（刚换智能体 / 换目录 / 重置记忆 / 隔离目录重建）：
            # 把库里的最近几轮最终回复作为前置上下文兜底，杜绝换智能体后彻底失忆。
            # 一旦本轮建立新的内核会话，下一轮自动恢复原生续接。
            ctx.prompt = prior_context_prompt(history, ctx.prompt)

        # 主事务需要持久化会话清空的情况（主动重置/重生成、物理失效、压缩、进入无续接账号池）：
        # 到提交前才标脏，避免提前 autoflush 与独立失效写事务抢 SQLite 写锁（R4d）。
        if not summon_profile_id and persist_session and (
            plan.force_new or plan.invalidated or compaction_cleared or session_invalidated_by_pool
        ):
            set_committed_value(conversation, "session_id", None)
            flag_modified(conversation, "session_id")

        assistant_message = Message(
            id=new_id(),
            conversation_id=conversation.id,
            role="assistant",
            content="",
            status="streaming",
            agent_profile_id=summon_profile_id,
            run_id=run_id,
        )
        session.add(assistant_message)

        # 标题还是兜底值＝这条对话刚开头：先用首行当临时标题（侧边栏立刻有名字），
        # 之后由调用方安排一次「自动起标题」把它换成概括得更准的名字（见 runtime/titles.py）。
        title_pending = not regenerate and conversation.title in (DEFAULT_TITLE, "")
        if title_pending and payload.content.strip():
            conversation.title = payload.content.strip().splitlines()[0][:80]
        conversation.updated_at = datetime.now(timezone.utc)

        # 提交之前保存不可变消息标识与 run_id（R7e）：即使提交成功但驱动尚未返回时
        # 被取消，也能用独立短事务条件更新本轮消息；提交失败/回滚不会补造。
        resources.turn = TurnCommit(assistant_message.id, run_id)
        await _commit_turn(session)
        if resources.invalidation_needed and persisted_session_id:
            # 主事务已确认提交：清掉持久失效标记（若独立清除曾失败，这里已由主事务兜底）。
            with contextlib.suppress(Exception):
                isolation.forget_session_invalidation(
                    isolation.scope_home_root(conversation.id), persisted_session_id
                )
        # 从这一刻起消息已落库：后续 refresh / 注册 / 轨迹初始化失败或取消都由
        # 准备流程负责按本轮消息标识补写终态（R7c）；提交前失败不得补造消息。
        await session.refresh(user_message)
        await session.refresh(assistant_message)

        run = registry.register(
            conversation.id,
            profile.name,
            conversation.owner_id,
            run_id=run_id,
            agent_profile_id=profile.id,
            agent_avatar=profile.avatar,
            agent_avatar_preset=profile.avatar_preset,
        )
        resources.run = run
        run.user_message_id = user_message.id
        run.assistant_message_id = assistant_message.id
        # 任务卡等旁路写入口不走 scrub_event，收口前先记住本轮敏感值。
        run.secrets = run_secrets(ctx)
        resources.secrets = tuple(run.secrets)
        if mcp_task_context_id:
            # run_id / 锚点消息只有注册之后才有；此前没有 agent 在跑，不可能收到工具调用。
            task_card_mcp.bind(
                mcp_task_context_id,
                conversation.id,
                conversation.owner_id,
                run.id,
                assistant_message.id,
            )
        # 记录网关：满足条件或开启调试模式时把 base_url 指向本机代理、密钥换成一次性 token。
        gateway_binding, recording_gateway_status = _resolve_recording_gateway_binding(
            definition, gateway, profile, conversation, run, ctx.model,
            run_started_at=assistant_message.created_at,
            credential_member_id=credential_lease.member_id if credential_lease else None,
            trace_enabled=trace_enabled,
        )
        _apply_recording_gateway(ctx, gateway_binding)
        recording_target = (
            recording_gateway.registry.resolve(gateway_binding.proxy_token)
            if gateway_binding is not None and gateway_binding.proxy_token
            else None
        )
        raw_attachments = getattr(payload, "attachments", None) or []
        attachment_meta = [
            {
                "name": getattr(item, "name", None) or (item.get("name") if isinstance(item, dict) else None),
                "path": getattr(item, "path", None) or (item.get("path") if isinstance(item, dict) else None),
                "mime": getattr(item, "mime", None) or (item.get("mime") if isinstance(item, dict) else None),
                "size": getattr(item, "size", None) or (item.get("size") if isinstance(item, dict) else None),
            }
            if not isinstance(item, str)
            else {"path": item}
            for item in raw_attachments
        ]
        gateway_meta = (
            {
                "id": gateway.id,
                "name": gateway.name,
                "kind": gateway.kind,
                "protocol": gateway.protocol,
                "base_url": gateway.base_url,
                "passthrough": bool(ctx.gateway_passthrough),
                "recording_gateway": recording_gateway_status,
            }
            if gateway is not None
            else {"recording_gateway": recording_gateway_status}
        )
        run_mode = (
            "summon"
            if summon_profile_id
            else ("regenerate" if regenerate else scope_scenario.value)
        )
        snapshot_metadata: dict[str, Any] = {
            "agent_type_id": definition.id,
            "runtime": definition.runtime.value,
            "run_mode": run_mode,
            "gateway": gateway_meta,
            "attachments": attachment_meta,
            "session_plan": {
                "persisted_id": persisted_session_id,
                "resumed_id": ctx.session_id,
                "force_new": bool(plan.force_new),
                "invalidated": bool(plan.invalidated),
                "compaction_cleared": bool(compaction_cleared),
            },
            "skill_warnings": list(skill_warnings),
            "mcp_warnings": list(mcp_warnings),
            "context_notices": list(context_notices),
        }
        trace = await _start_trace(
            session,
            conversation=conversation,
            run=run,
            ctx=ctx,
            turn_index=turn_index,
            user_message_id=user_message.id,
            assistant_message_id=assistant_message.id,
            snapshot_metadata=snapshot_metadata,
            trace_enabled=trace_enabled,
        )
        resources.trace = trace
        return PreparedRun(
            conversation=conversation,
            profile=profile,
            gateway=gateway,
            definition=definition,
            ctx=ctx,
            run=run,
            user_message=user_message,
            assistant_message=assistant_message,
            skill_warnings=skill_warnings,
            mcp_warnings=mcp_warnings,
            context_notices=context_notices,
            replaced_ids=replaced_ids,
            title_pending=title_pending,
            persist_session=persist_session,
            trace=trace,
            mcp_task_context_id=mcp_task_context_id,
            mcp_scope=scope,
            mcp_selections=selections,
            mcp_cleanup=cleanup_record,
            credential_lease=credential_lease,
            raw_prompt=prompt_text,
            base_history=history,
            base_system_prompt=effective_system_prompt,
            recording_target=recording_target,
        )
    except BaseException:
        # 收尾统一交给 _prepare_turn 持有的 PrepareResources（回滚主事务后再补写）；
        # 这里只负责把取消/原始异常原样传出去，不再各写一套清理。
        raise


async def _bound_device(
    session: AsyncSession,
    conversation: Conversation,
    kernel_type_id: str | None = None,
) -> Device | None:
    """这条对话绑定的执行端；``None`` = 本机。

    强绑定的语义：**绑了就只能在它上面跑**。设备被吊销或离线时直接报错，
    绝不悄悄退回本机 —— 那会让「这条对话在哪台机器上干活」变得没准头。

    绑的是 ``"auto"``（自动路由）时按能力与在线状态挑一台：本机优先。
    """
    if not conversation.device_id:
        return None
    if conversation.device_id == device_service.AUTO_DEVICE_ID:
        return await device_service.pick_online_device(
            session, conversation.owner_id, kernel_type_id=kernel_type_id
        )
    device = await session.get(Device, conversation.device_id)
    if device is None:
        raise ConfigurationError("这条对话绑定的设备已经不在了，请先转移执行端")
    if device.revoked_at is not None:
        raise ConfigurationError(f"设备「{device.name}」已被吊销，请先转移执行端")
    if device.kind == "remote" and not device_service.is_online(device):
        raise ConfigurationError(
            f"设备「{device.name}」当前离线，等它连上再发消息（或先转移执行端）"
        )
    return device


async def prepare_remote_run(
    session: AsyncSession,
    conversation: Conversation,
    payload: Any,
    profile: AgentProfile,
    definition: AgentDefinition,
    device: Device,
    *,
    trace_enabled: bool = False,
    resources: PrepareResources,
) -> PreparedRun:
    """为「绑在远程设备上的对话」准备一轮。

    本机只做三件事：**留一份消息副本**（本地界面照常显示历史）、**记一次运行**
    （取消 / 围观照常）、**把请求组装好**。真正干活的是那台设备 ——
    它的智能体、网关凭据、工作目录全在它自己那边，本机一个密钥都不碰。
    """
    content = getattr(payload, "content", "") or ""
    attachments = getattr(payload, "attachments", None) or []
    if attachments:
        # 附件落在本机工作目录，远端读不到：先照常校验路径，再明说，别让用户以为图传过去了。
        workspace = resolve_workspace(conversation)
        for item in attachments:
            resolve_attachment(item, workspace)
        content = (
            f"{content}\n\n"
            f"（这一轮带了 {len(attachments)} 个附件，但附件留在本机工作目录，远程设备读不到。）"
        )

    # 远端自己管理上下文，本机只需要轮次，不加载整段历史和工具轨迹。
    turn_index = await session.scalar(
        select(func.count()).select_from(Message).where(
            Message.conversation_id == conversation.id, Message.role == "user"
        )
    )

    user_message = Message(conversation_id=conversation.id, role="user", content=content)
    session.add(user_message)
    run_id = uuid.uuid4().hex
    assistant_message = Message(
        id=new_id(),
        conversation_id=conversation.id,
        role="assistant",
        content="",
        status="streaming",
        agent_profile_id=profile.id,
        run_id=run_id,
    )
    session.add(assistant_message)

    title_pending = conversation.title in (DEFAULT_TITLE, "")
    if title_pending and content.strip():
        conversation.title = content.strip().splitlines()[0][:80]
    conversation.updated_at = datetime.now(timezone.utc)

    # 与本地准备共用提交 / 取消恢复逻辑（R7e）：提交前保存本轮不可变标识。
    resources.turn = TurnCommit(assistant_message.id, run_id)
    await _commit_turn(session)
    await session.refresh(user_message)
    await session.refresh(assistant_message)

    run = registry.register(
        conversation.id,
        profile.name,
        conversation.owner_id,
        run_id=run_id,
        agent_profile_id=profile.id,
        agent_avatar=profile.avatar,
        agent_avatar_preset=profile.avatar_preset,
    )
    resources.run = run
    run.user_message_id = user_message.id
    run.assistant_message_id = assistant_message.id
    resources.secrets = tuple(run.secrets)

    #: 远端那台机器自己挑智能体、网关与凭据；本机的上下文只是「把这一轮说清楚」。
    ctx = AgentContext(
        agent_id=profile.id,
        agent_name=profile.name,
        model=conversation.model,
        workspace_dir=device.workspace_dir,
        prompt=content,
        credentials={},
    )
    trace = await _start_trace(
        session,
        conversation=conversation,
        run=run,
        ctx=ctx,
        turn_index=turn_index,
        user_message_id=user_message.id,
        assistant_message_id=assistant_message.id,
        snapshot_metadata={
            "agent_type_id": definition.id,
            "runtime": definition.runtime.value,
            "run_mode": "remote",
            "remote_device": {"id": device.id, "name": device.name},
        },
        trace_enabled=trace_enabled,
    )
    resources.trace = trace
    return PreparedRun(
        conversation=conversation,
        profile=profile,
        gateway=None,
        definition=definition,
        ctx=ctx,
        run=run,
        user_message=user_message,
        assistant_message=assistant_message,
        title_pending=title_pending,
        persist_session=True,
        trace=trace,
        remote_device=device,
        remote_state=device_dispatch.RemoteRun(),
    )


async def is_trace_debug_enabled(
    session: AsyncSession, owner_id: str | None
) -> bool:
    """读取轨迹调试开关（单一权威入口）。

    * 鉴权开启且有 ``owner_id``：读 ``users.trace_debug``；
    * 无鉴权部署（``CODA_AUTH_ENABLED=false``）：读 ``platform_settings`` 中
      ``key="trace_debug"``（JSON 字符串 ``{"enabled": true}``）。
    """
    if get_settings().auth_enabled:
        if not owner_id:
            return False
        user = await session.get(User, owner_id)
        return bool(user and user.trace_debug)
    row = await session.get(PlatformSetting, "trace_debug")
    if row is None or not row.value:
        return False
    try:
        parsed = json.loads(row.value) if isinstance(row.value, str) else row.value
    except (ValueError, TypeError):
        logger.warning("解析 platform_settings.trace_debug 失败，按关闭处理", exc_info=True)
        return False
    return bool(parsed.get("enabled", False)) if isinstance(parsed, dict) else False


async def _start_trace(
    session: AsyncSession,
    *,
    conversation: Conversation,
    run: ActiveRun,
    ctx: AgentContext,
    turn_index: int,
    user_message_id: str | None,
    assistant_message_id: str | None = None,
    snapshot_metadata: dict[str, Any] | None = None,
    trace_enabled: bool,
) -> TraceRecorder | None:
    """开关打开时建采集器并同步写一条 ``context_snapshot``。

    判定点唯一在这里（由 API 层从 ``current_user.trace_debug`` 传入），
    不读请求体里任何开关字段；关闭时返回 ``None``，适配器拿到的是零开销的空值。
    """
    if not trace_enabled:
        return None
    try:
        recorder = await TraceRecorder.create(
            session,
            conversation_id=conversation.id,
            owner_id=conversation.owner_id,
            run_id=run.id,
            turn_index=turn_index,
            ctx=ctx,
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
            snapshot_metadata=snapshot_metadata,
            extra_secrets=run.secrets,
        )
    except Exception:  # noqa: BLE001 - 采集失败不能影响本轮正常启动
        logger.warning("初始化轨迹采集失败", exc_info=True)
        return None
    ctx.trace = recorder
    # 记录网关转发层按 run_id 反查采集器：CLI 内核的真实报文只能从这里补进轨迹。
    run.trace = recorder
    return recorder


def _merge_part(parts: list[dict[str, Any]], kind: str, text: str) -> None:
    """把增量文本并入时间线：与上一段同类则续写，否则另起一段。

    这样落库的 ``parts`` 会保留「思考 → 正文 → 工具调用 → 工具结果 → 正文 …」
    的真实先后顺序，而不是按类型归组。
    """
    if parts and parts[-1].get("kind") == kind:
        parts[-1]["text"] = (parts[-1].get("text") or "") + text
    else:
        parts.append({"kind": kind, "text": text})


async def _task_card_notice(
    session: AsyncSession, conversation_id: str, user_text: str
) -> str:
    """按设计 §6.2 生成任务卡协议的提示词追加段（没有就返回空串）。

    条件：已有卡 → 每轮都注入（模型要能补报勾选）；无卡且用户正文像多步任务 →
    注入建卡协议；其余不注入，闲聊不产生额外 token。

    必须在上下文估算**之前**调用：这段协议本身也占窗口，后追加会让面板少算。
    """
    try:
        card = await task_card_service.load_card(session, conversation_id)
    except Exception:  # noqa: BLE001 - 读卡失败不影响本轮正常作答
        logger.warning("读取任务进度卡片失败，本轮不注入协议", exc_info=True)
        return ""
    if card is None and not task_card_service.looks_like_task_request(user_text or ""):
        return ""
    notice = task_card_service.render_notice(card, allow_create=card is None)
    return notice or ""


async def _begin_task_card_context(
    session: AsyncSession, conversation: Conversation, user_text: str
) -> tuple[str | None, str]:
    """为 MCP 内核开启本轮任务卡能力，返回 ``(context_id, 提示词段)``。

    只在「有卡 / 用户正文像多步任务」时开启：闲聊轮不挂工具、不产生额外 token。
    读卡失败按「没有卡」处理并记日志，不影响本轮正常运行。
    """
    try:
        card = await task_card_service.load_card(session, conversation.id)
    except Exception:  # noqa: BLE001 - 读卡失败不影响本轮正常作答
        logger.warning("读取任务进度卡片失败，本轮不注入 MCP 协议", exc_info=True)
        card = None
    if card is None and not task_card_service.looks_like_task_request(user_text or ""):
        return None, ""
    context_id, _home = task_card_mcp.begin(conversation.id, conversation.owner_id)
    return context_id, task_card_mcp.render_notice(context_id, card)


async def _execute_prepared(prepared: PreparedRun) -> None:
    """在后台把一轮运行跑完，与 HTTP 连接解耦。

    浏览器刷新 / 关页面只会让 SSE 订阅者离开，**不能**终止这次运行：
    事件仍写进 ``ActiveRun`` 的缓冲与数据库，重新打开对话（或另一台设备）再订阅
    就能从缓冲重放，接着看实时输出。

    后台任务接手后（``start_run`` 交接完成）即由它负责本轮全部资源：首次读取
    对话 / 消息时失败或被取消，同样进入统一收尾（R7f），不能把任务卡上下文、
    受管文件、记录网关绑定或运行登记留在半途。
    """
    run = prepared.run
    try:
        # 请求作用域的 session 在响应返回后就关闭了，后台运行必须自己开一个。
        async with SessionLocal() as session:
            conversation = await session.get(Conversation, run.conversation_id)
            assistant = await session.get(Message, run.assistant_message_id)
            if conversation is not None:
                prepared.conversation = conversation
            if assistant is not None:
                prepared.assistant_message = assistant
            async for event in consume_run(session, prepared):
                if event.type is EventType.RUN_FINISHED:
                    # 回复事务成功后才能把内核终态发布给订阅者。
                    prepared._pending_terminal = event
                    continue
                run.publish(event.to_dict())
                if event.type is EventType.ERROR:
                    prepared._error_event_published = True
    except asyncio.CancelledError:
        # 后台任务取消（含首次读取阶段 / 服务关闭）：由统一收尾补终态、释放资源；
        # 原始取消信号仍然向上传播（保留后台任务被取消的语义）。
        await _settle_background(prepared, cancelled=True, detail=None)
        raise
    except Exception as exc:  # noqa: BLE001 - 后台任务绝不能静默消失
        detail = scrub(str(exc), getattr(run, "secrets", ()) or ()) or "智能体运行失败"
        await _settle_background(prepared, cancelled=False, detail=detail)
    else:
        # consume_run 正常结束 = 回复事务已经提交成功；此时才发布与落库结果一致的
        # 唯一成功/失败终态事件（没有收到适配器终态时按实际落库状态补齐）。
        try:
            _publish_terminal(prepared, prepared._persisted_status, prepared._persisted_error)
        except Exception:  # noqa: BLE001 - 发布失败不能掩盖已经完成的落库
            logger.warning("发布持久化后的运行终态事件失败", exc_info=True)
    finally:
        with contextlib.suppress(Exception):
            run.close()


async def _wait_owned_task(task: asyncio.Task[Any]) -> None:
    """等待已交出的提交或收尾任务结束，期间再次收到取消也不打断它。"""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except BaseException:
            break
    if task.done() and not task.cancelled():
        error = task.exception()
        if error is not None:
            logger.warning(
                "等待运行任务结束时出现异常：%s",
                type(error).__name__,
                exc_info=(type(error), error, error.__traceback__),
            )


async def _settle_background(
    prepared: PreparedRun, *, cancelled: bool, detail: str | None
) -> None:
    """后台任务接手后的统一收尾（R7f）：复用幂等结算，取消时等收尾完成再传播。"""
    if prepared.run.finished and getattr(prepared, "_persisted_status", None) is not None:
        # 登记已释放，可能只剩轨迹刷新或关闭会话。保留落库结果，不重复清理。
        _publish_terminal(prepared, prepared._persisted_status, prepared._persisted_error)
        return
    try:
        await _ensure_settlement(prepared, cancelled=cancelled, detail=detail)
    except asyncio.CancelledError:
        task = prepared.run.settlement_task
        if task is not None:
            await _wait_owned_task(task)
        raise
    except Exception:  # noqa: BLE001 - 后台任务不能因收尾辅助异常静默消失
        logger.warning("后台收尾异常", exc_info=True)


def _publish_terminal(
    prepared: PreparedRun, status: str | None, detail: str | None, *, settling: bool = False
) -> None:
    """正常消费和异常收尾共用一次终态发布，保留与实际结果匹配的内核运行信息。"""
    run = prepared.run
    if run.ended or getattr(prepared, "_run_finished_published", False):
        return
    pending = getattr(prepared, "_pending_terminal", None)
    payload = dict(pending.payload) if pending else {}
    outcome = {"complete": "ok", "error": "error", "cancelled": "cancelled"}.get(status)
    if outcome is None:
        outcome = str(payload.get("status") or "error")
    if settling and outcome != "ok" and not getattr(prepared, "_error_event_published", False):
        text = "运行已中断" if outcome == "cancelled" else detail or "本轮运行失败，请重试"
        run.publish(error(text).to_dict())
        prepared._error_event_published = True
    if payload.pop("status", None) != outcome:
        payload.clear()
    if outcome == "error" and detail:
        payload.setdefault("detail", detail)
    run.publish(run_finished(outcome, **payload).to_dict())
    prepared._run_finished_published = True


def _on_background_task_done(prepared: PreparedRun, task: asyncio.Task[Any]) -> None:
    """后台任务结束后的兜底清理（R7i）。

    任务可能在首次调度前就被取消，此时 ``_execute_prepared`` 的 ``finally`` 不会
    执行；由完成回调识别「任务已结束但运行尚未收尾」的情况，交给有明确持有者的
    共享收尾任务处理。正常完成或已在后台协程内收尾的运行不会重复收尾。
    """
    run = prepared.run
    if run.finished or prepared._abort_done:
        return
    cancelled = task.cancelled()
    detail = None
    if not cancelled:
        failure = task.exception()
        detail = (scrub(str(failure), run.secrets) if failure else "") or "智能体运行失败"
    try:
        _start_settlement(prepared, cancelled=cancelled, detail=detail)
    except RuntimeError:
        # 事件循环已关闭（应用退出）：同步释放登记与订阅，避免残留占用。
        try:
            registry.finish(run, "cancelled" if cancelled else "error")
        except Exception:  # noqa: BLE001
            logger.warning("后台任务结束回调释放运行登记失败", exc_info=True)
        with contextlib.suppress(Exception):
            run.close()


def start_run(prepared: PreparedRun) -> None:
    """把已准备好的一轮运行交给后台任务执行（立即返回，SSE 只负责订阅）。

    ``turn.started`` 是框架自有的传输层事件：在启动后台任务前**同步**写进缓冲，
    保证任何订阅者（包括紧接着打开的另一台设备）都能先看到它。
    """
    run = prepared.run
    run.publish(
        {
            "type": "turn.started",
            "run_id": run.id,
            "conversation_id": prepared.conversation.id,
            "user_message_id": run.user_message_id,
            "assistant_message_id": run.assistant_message_id,
            "agent": prepared.profile.name,
        }
    )
    task = asyncio.create_task(_execute_prepared(prepared))
    run.task = task
    # 首次调度前被取消时协程体不会执行，由完成回调接手幂等收尾（R7i）。
    task.add_done_callback(
        lambda done, prepared=prepared: _on_background_task_done(prepared, done)
    )


def _publish_task_card(prepared: PreparedRun, card: Any) -> None:
    """把刚落库的卡片快照推给当前 SSE 订阅者。

    ``task_card`` 是框架自有的**传输层事件**（与 ``turn.started`` / ``stream.closed``
    同类，不进入适配器事件协议）：MCP 通道每次写卡都会触发；围栏 / 内核快照在收尾
    落库后也补发一次，保证订阅者即使错过详情刷新也能立即看到最终状态。
    """
    if card is None or prepared.run is None:
        return
    prepared.run.publish(
        {
            "type": "task_card",
            "conversation_id": prepared.conversation.id,
            "run_id": prepared.run.id,
            "payload": {"card": task_card_service.public_card(card)},
        }
    )


def _remote_stream(prepared: PreparedRun) -> AsyncIterator[AgentEvent]:
    """把这一轮转发给绑定的远程设备，产出本机形态的事件。

    请求里只有「要干什么」：内核类型、这一轮的话、对话标题、远端那条对话的 id。
    凭据、人格、技能、MCP 全在远端自己那边 —— 本机一个密钥都不往外送。
    """
    device = prepared.remote_device
    if device is None:  # pragma: no cover - 调用方已判过
        raise ConfigurationError("这一轮没有绑定远程设备")
    token = device_service.device_token(device)
    if not token:
        raise ConfigurationError(f"设备「{device.name}」的令牌缺失，请重新配对")
    request = device_dispatch.RemoteRequest(
        endpoint=device.endpoint or "",
        token=token,
        agent_type_id=prepared.definition.id,
        prompt=prepared.ctx.prompt,
        title=prepared.conversation.title,
        model=prepared.conversation.model,
        workspace_dir=device.workspace_dir,
        conversation_id=prepared.conversation.device_session_id,
        # 对话里选定的**远端**智能体（远端智能体的 id 属于对面那台机器）。
        # 没选就留空：远端按内核类型自己挑一个（老行为）。
        agent_profile_id=prepared.conversation.device_agent_profile_id,
    )
    return device_dispatch.stream_remote_run(
        request,
        cancel_event=prepared.run.cancel_event,
        timeout_seconds=resolve_timeout_limit(prepared.run),
        state=prepared.remote_state,
    )


def _framework_event_text(prepared: PreparedRun, text: str) -> str:
    """框架自产日志/告警统一脱敏后再推事件：不依赖适配器通道的 scrub_event。"""
    secrets = prepared.run.secrets if prepared.run is not None else ()
    return scrub(text or "", secrets) or ""


async def consume_run(session: AsyncSession, prepared: PreparedRun) -> AsyncIterator[AgentEvent]:
    """执行运行、产出事件，并把最终状态写入数据库。"""
    #: 单轮日志落库上限：普通 info 日志最多 200 条；超限后仍尽量保留至多 50 条
    #: warn/error 日志兜底，并在尾部记一条截断说明。单条日志文本最多 2000 字。
    MAX_PERSISTED_LOG_PARTS = 200
    MAX_PERSISTED_WARN_ERROR_LOGS = 50
    MAX_LOG_PART_CHARS = 2000
    text_parts: list[str] = []
    parts: list[dict[str, Any]] = []
    usage_totals: dict[str, Any] = {}
    #: 内核原始 usage 小票（`usage.raw`）：保留嵌套/驼峰，供对账与统一归一化。
    raw_usage_totals: dict[str, Any] = {}
    extra: dict[str, Any] = {}
    status = "complete"
    error_text: str | None = None
    #: 本轮最后一次模型请求的输入 token（上下文窗口真实占用）；没有上报就留空。
    context_tokens: int | None = None
    #: 上面那个快照的采集时刻。必须记「事件到达的时刻」而不是消息创建时刻——本轮消息
    #: 在开始时就建好了，而快照在本轮中间才产生（见 models.Message.context_snapshot_at）。
    context_snapshot_at: datetime | None = None
    #: 本轮内内核是否发生了原生压缩（Claude Code auto-compact 等）；落库后用于
    #: 让旧快照失效（压缩前的 context_tokens 不再代表当前窗口）。
    kernel_compacted_at: datetime | None = None
    #: 内核上报的真实上下文窗口（tokens）。上限设为「自动」时跟随它。
    kernel_window: int | None = None

    # —— 原生事件实时入账（plan A） ——
    # record 模式下 gateway 是权威源，原生 usage 只用于展示；否则每个 context.usage
    # 都实时更新本 run 唯一的一行 native/harness 账本，运行中的上下文面板即可读到。
    record_mode = RECORDING_GATEWAY_URL_MARKER in (
        (prepared.ctx.gateway_url if prepared.ctx else "") or ""
    )
    can_record_native = (
        not record_mode
        and prepared.definition is not None
        and prepared.profile is not None
        and prepared.ctx is not None
    )
    native_source = (
        usage_ledger.SOURCE_HARNESS
        if prepared.definition is not None and prepared.definition.runtime is Runtime.API
        else usage_ledger.SOURCE_NATIVE
    )
    #: 本轮原生 usage 的协议（由适配器声明 / Custom CLI 配置决定）。
    #: 收尾归一化用它，字段名探测只作兜底；未验证协议保持 None。
    native_usage_protocol = (
        prepared.definition.usage_protocol_for(prepared.ctx)
        if prepared.definition is not None and prepared.ctx is not None
        else None
    )
    #: 上一次已写入账本的窗口值：同值重复上报不重复写库（app-server 可能高频上报）。
    live_context_written: int | None = None
    #: 工具调用开始时刻（call_id → monotonic），用于给 tool_result 补 duration_ms。
    tool_started_at: dict[str, float] = {}
    log_parts_count = 0
    warn_error_logs_count = 0
    log_truncated_notice_added = False

    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _append_log_part(text: str, level: str = "info") -> None:
        nonlocal log_parts_count, warn_error_logs_count, log_truncated_notice_added
        level = str(level or "info").lower()
        # 内核启动命令行（command）与调试级（debug）日志属于执行层内部诊断，
        # 不进用户消息的持久化过程（避免把完整命令行与路径写进对话历史）。
        if level in ("command", "debug"):
            return
        cleaned = (scrub(text or "", prepared.run.secrets) or "")[:MAX_LOG_PART_CHARS]
        is_important = level in ("warn", "warning", "error")
        if log_parts_count < MAX_PERSISTED_LOG_PARTS:
            parts.append({"kind": "log", "level": level, "text": cleaned, "ts": _now_iso()})
            log_parts_count += 1
            return
        if is_important and warn_error_logs_count < MAX_PERSISTED_WARN_ERROR_LOGS:
            parts.append({"kind": "log", "level": level, "text": cleaned, "ts": _now_iso()})
            warn_error_logs_count += 1
            return
        if not log_truncated_notice_added:
            log_truncated_notice_added = True
            parts.append(
                {
                    "kind": "log",
                    "level": "warn",
                    "text": "本轮日志过多，后续日志已省略；请用 coda_read_run_log 或轨迹视图排查。",
                    "ts": _now_iso(),
                }
            )

    def _append_error_part(text: str) -> None:
        parts.append(
            {
                "kind": "error",
                "text": (scrub(text or "", prepared.run.secrets) or "智能体运行失败")[
                    :MAX_LOG_PART_CHARS
                ],
                "ts": _now_iso(),
            }
        )

    for warning in prepared.skill_warnings:
        raw = f"技能：{warning}"
        # 框架自产告警同样要过脱敏：它们不经过适配器事件通道的 scrub_event。
        text = _framework_event_text(prepared, raw)
        _append_log_part(text, "warn")
        if prepared.trace is not None:
            await prepared.trace.runtime_event("prepare_warning", {"source": "skill", "message": text})
        yield log(text, "warn")
    for warning in prepared.mcp_warnings:
        raw = f"MCP：{warning}"
        text = _framework_event_text(prepared, raw)
        _append_log_part(text, "warn")
        if prepared.trace is not None:
            await prepared.trace.runtime_event("prepare_warning", {"source": "mcp", "message": text})
        yield log(text, "warn")
    for notice in prepared.context_notices:
        # 上下文自动压缩的说明：成功 / 失败都要让用户看得到（按钮与详情面板也会展示）。
        text = _framework_event_text(prepared, f"{notice}")
        _append_log_part(text, "info")
        if prepared.trace is not None:
            await prepared.trace.runtime_event("prepare_warning", {"source": "context", "message": text})
        yield log(text, "info")

    # —— 账号池：首响应前失败自动切号重试（无副作用红线）——
    active_lease = prepared.credential_lease
    last_lease_renew = time.monotonic()
    exclude_member_ids: set[str] = set()
    retry_attempt = 0
    has_side_effects = False
    terminal_buffer: list[AgentEvent] = []

    def _snapshot_attempt() -> dict[str, Any]:
        return {
            "text_parts": list(text_parts),
            "parts": [dict(part) for part in parts],
            "usage_totals": dict(usage_totals),
            "raw_usage_totals": dict(raw_usage_totals),
            "extra": dict(extra),
            "status": status,
            "error_text": error_text,
            "context_tokens": context_tokens,
            "context_snapshot_at": context_snapshot_at,
            "kernel_compacted_at": kernel_compacted_at,
            "kernel_window": kernel_window,
            "log_parts_count": log_parts_count,
            "warn_error_logs_count": warn_error_logs_count,
            "log_truncated_notice_added": log_truncated_notice_added,
            "has_side_effects": has_side_effects,
            "conversation_session_id": prepared.conversation.session_id,
        }

    def _restore_attempt(snap: dict[str, Any]) -> None:
        nonlocal text_parts, parts, usage_totals, raw_usage_totals, extra, status, error_text
        nonlocal context_tokens, context_snapshot_at, kernel_compacted_at, kernel_window
        nonlocal log_parts_count, warn_error_logs_count, log_truncated_notice_added
        nonlocal has_side_effects
        text_parts = snap["text_parts"]
        parts = snap["parts"]
        usage_totals = snap["usage_totals"]
        raw_usage_totals = snap["raw_usage_totals"]
        extra = snap["extra"]
        status = snap["status"]
        error_text = snap["error_text"]
        context_tokens = snap["context_tokens"]
        context_snapshot_at = snap["context_snapshot_at"]
        kernel_compacted_at = snap["kernel_compacted_at"]
        kernel_window = snap["kernel_window"]
        log_parts_count = snap["log_parts_count"]
        warn_error_logs_count = snap["warn_error_logs_count"]
        log_truncated_notice_added = snap["log_truncated_notice_added"]
        has_side_effects = snap["has_side_effects"]
        prepared.conversation.session_id = snap["conversation_session_id"]

    def _rebuild_prompt_for_retry() -> None:
        """换号重试：清空旧会话 id，恢复原始系统提示词后按准备阶段规则用历史回放重建提示。"""
        ctx = prepared.ctx
        history = prepared.base_history
        raw = prepared.raw_prompt
        ctx.session_id = None
        ctx.system_prompt = prepared.base_system_prompt
        if not supports_sessions(prepared.definition, ctx):
            if not prepared.definition.capabilities.native_system_prompt:
                ctx.prompt = transcript_prompt(ctx.system_prompt, history, raw)
                ctx.system_prompt = None
        else:
            ctx.prompt = prior_context_prompt(history, raw)

    try:
        while True:
            attempt_snapshot = _snapshot_attempt()
            terminal_buffer = []
            status = "complete"
            error_text = None
            extra = {}
            attempt_errors: list[str] = []
            finish_detail: str | None = None

            #: 显式持有事件流：消费端被取消时，下面的 finally 要主动 aclose，
            #: 才能立刻执行 API 内核 `stream()` 的 finally（关 MCP 子进程 / HTTP 连接）。
            if prepared.remote_device is not None:
                stream = _remote_stream(prepared)
            else:
                stream = stream_run(prepared.definition, prepared.ctx, prepared.run)
            try:
                async for event in stream:
                    if (
                        active_lease is not None
                        and time.monotonic() - last_lease_renew
                        >= credential_broker.LEASE_RENEW_INTERVAL_SECONDS
                    ):
                        last_lease_renew = time.monotonic()
                        try:
                            await credential_broker.renew_lease(
                                active_lease.run_id,
                                ttl_seconds=active_lease.ttl_seconds,
                            )
                        except Exception:  # noqa: BLE001 - 续期失败不中断当前回复
                            logger.warning("续期账号租约失败", exc_info=True)
                    # 采集是旁路：工具事件在这里统一落轨迹（两条 runtime 汇合后唯一的稳定位置）。
                    if prepared.trace is not None:
                        await prepared.trace.on_event(event)
                    if event.type is EventType.MESSAGE_DELTA and event.text:
                        has_side_effects = True
                        text_parts.append(event.text)
                        _merge_part(parts, "text", event.text)
                    elif event.type is EventType.THINKING_DELTA and event.text:
                        has_side_effects = True
                        _merge_part(parts, "thinking", event.text)
                    elif event.type is EventType.TOOL_CALL:
                        has_side_effects = True
                        now_iso = _now_iso()
                        if event.call_id:
                            tool_started_at[event.call_id] = time.monotonic()
                        parts.append(
                            {
                                "kind": "tool_call",
                                "id": event.call_id,
                                "name": event.name,
                                **(event.payload or {}),
                                "ts": now_iso,
                            }
                        )
                    elif event.type is EventType.TOOL_RESULT:
                        now_iso = _now_iso()
                        duration_ms: int | None = None
                        if event.call_id:
                            started = tool_started_at.pop(event.call_id, None)
                            if started is not None:
                                duration_ms = int((time.monotonic() - started) * 1000)
                        result_part: dict[str, Any] = {
                            "kind": "tool_result",
                            "id": event.call_id,
                            "output": event.payload.get("output"),
                            "is_error": event.payload.get("is_error", False),
                            "ts": now_iso,
                        }
                        if duration_ms is not None:
                            result_part["duration_ms"] = duration_ms
                        parts.append(result_part)
                    elif event.type is EventType.LOG:
                        _append_log_part(
                            event.text or (event.payload or {}).get("message") or "",
                            (event.payload or {}).get("level") or "info",
                        )
                    elif event.type is EventType.USAGE:
                        usage_totals.update(
                            {k: v for k, v in (event.payload or {}).items() if v is not None}
                        )
                    elif event.type is EventType.USAGE_RAW:
                        raw_usage_totals.update(
                            {k: v for k, v in (event.payload or {}).items() if v is not None}
                        )
                    elif event.type is EventType.CONTEXT_USAGE:
                        # 只记最后一次（最接近当前窗口的占用）；非法值不能污染落库。
                        tokens = (event.payload or {}).get("tokens")
                        if (
                            isinstance(tokens, (int, float))
                            and not isinstance(tokens, bool)
                            and tokens > 0
                        ):
                            context_tokens = int(tokens)
                            context_snapshot_at = datetime.now(timezone.utc)
                            if can_record_native and context_tokens != live_context_written:
                                # 实时入账：独立会话提交，运行中的面板轮询即可看到原生窗口。
                                live_context_written = context_tokens
                                await usage_ledger.record_native_snapshot_isolated(
                                    run_id=prepared.run.id,
                                    source=native_source,
                                    context_tokens=context_tokens,
                                    usage_protocol=native_usage_protocol,
                                    started_at_hint=prepared.assistant_message.created_at,
                                    owner_id=prepared.conversation.owner_id,
                                    conversation_id=prepared.conversation.id,
                                    agent_type_id=prepared.definition.id,
                                    agent_profile_id=prepared.profile.id,
                                    model=prepared.ctx.model or "",
                                    provider=_record_provider(prepared),
                                    credential_member_id=(
                                        active_lease.member_id if active_lease is not None else None
                                    ),
                                )
                    elif event.type is EventType.CONTEXT_WINDOW:
                        # 内核上报的真实上下文窗口（Claude Code effective_window / Codex
                        # modelContextWindow）。上限设为「自动」时平台跟着它走，避免在 200k / 1M
                        # 窗口的内核上仍按 128k 默认值提前压缩。非法值不污染落库。
                        window = (event.payload or {}).get("tokens")
                        if (
                            isinstance(window, (int, float))
                            and not isinstance(window, bool)
                            and window >= 1
                        ):
                            kernel_window = int(window)
                    elif event.type is EventType.CONTEXT_COMPACTED:
                        # 内核原生压缩（如 Claude Code auto-compact）：旧消息已在内核侧折叠成摘要。
                        # 快照口径必须重置——之前上报的 context_tokens 已不代表压缩后的窗口，
                        # 下一轮估算回落到「按内容估算」档，避免面板拿着旧快照说「已用 150k」。
                        #
                        # 时间戳取**事件到达时刻**（而不是本轮收尾时刻）：失效判定要和快照的
                        # 采集时刻比大小，用收尾时刻会把本轮压缩后重新上报的快照一起误杀。
                        kernel_compacted_at = datetime.now(timezone.utc)
                        # 压缩后的窗口占用若内核有报（post_tokens），它就是最新快照。
                        post = (event.payload or {}).get("post_tokens")
                        if (
                            isinstance(post, (int, float))
                            and not isinstance(post, bool)
                            and post > 0
                        ):
                            context_tokens = int(post)
                            context_snapshot_at = datetime.now(timezone.utc)
                        compact_notice = _kernel_compact_notice(event)
                        _append_log_part(compact_notice, "info")
                        yield log(compact_notice, "info")
                    elif event.type is EventType.SESSION:
                        # 只有主场运行才把内核回报的会话 id 写回对话；@ 召唤轮回报的
                        # session_id 属于召唤者自己的一次性会话，写回去会让主场内核下一轮
                        # 拿别人的会话 id 去 resume（直接报错或张冠李戴）。
                        if prepared.owns_conversation_state():
                            prepared.conversation.session_id = event.payload.get("session_id")
                            session.add(prepared.conversation)
                    elif event.type is EventType.ERROR:
                        status = "error"
                        # 适配器把错误文案放在事件的 ``text`` 上（``events.error()``）；只有个别
                        # 适配器会额外塞进 payload，所以两处都看，别丢掉真正的原因。
                        error_text = event.text or event.payload.get("message") or "智能体返回了错误"
                        attempt_errors.append(error_text)
                        _append_error_part(error_text)
                        terminal_buffer.append(event)
                        continue
                    elif event.type is EventType.RUN_FINISHED:
                        extra = dict(event.payload or {})
                        if extra.get("status") in ("error", "cancelled"):
                            status = extra["status"]
                        if extra.get("detail"):
                            finish_detail = str(extra.get("detail"))
                        terminal_buffer.append(event)
                        continue

                    yield event
            except (asyncio.CancelledError, GeneratorExit):
                status = "cancelled"
                raise
            except Exception as exc:  # noqa: BLE001 - 绝不让异常静默地中断整条事件流
                # 抛出的异常不经过 runner 的事件脱敏。SSE 和消息落库共用同一份安全文案。
                error_text = scrub(str(exc), prepared.run.secrets) or "智能体运行失败"
                status = "error"
                attempt_errors.append(error_text)
                _append_error_part(error_text)
                if prepared.trace is not None:
                    await prepared.trace.runtime_event(
                        "error",
                        {"message": error_text, "exception_type": type(exc).__name__},
                        error=error_text,
                    )
                terminal_buffer.extend(
                    [error(error_text), run_finished("error", detail=error_text)]
                )
            finally:
                with contextlib.suppress(Exception):
                    await stream.aclose()

            # —— 首响应前失败转移判定（额度 / 登录失效）——
            if status == "error" and active_lease is not None:
                gw_target = prepared.recording_target
                gw_status = getattr(gw_target, "last_error_status", None)
                gw_preview = getattr(gw_target, "last_error_preview", None)
                combined = "\n".join(
                    [*attempt_errors, finish_detail or "", gw_preview or ""]
                ).strip()
                try:
                    failure = active_lease.provider.classify_failure(
                        combined, status_code=gw_status
                    )
                except Exception:  # noqa: BLE001 - 分类失败按普通错误透传
                    failure = None
                    logger.warning("账号失败分类异常，不自动重试", exc_info=True)
                if failure is not None:
                    # 落库冻结 / 停用（独立短会话，不受主事务影响）
                    try:
                        async with SessionLocal() as mark_session:
                            if failure.kind == "quota":
                                await credential_broker.freeze_member(
                                    mark_session,
                                    active_lease.type_id,
                                    active_lease.member_id,
                                    duration_seconds=active_lease.freeze_seconds,
                                    reason=failure.reason,
                                    secrets=prepared.run.secrets,
                                )
                            else:
                                await credential_broker.disable_member(
                                    mark_session,
                                    active_lease.type_id,
                                    active_lease.member_id,
                                    reason=failure.reason,
                                    secrets=prepared.run.secrets,
                                    expected_auth_revision=active_lease.auth_revision,
                                )
                    except Exception:  # noqa: BLE001 - 标记失败不改变本轮错误透传
                        logger.warning("记录账号失败状态失败", exc_info=True)

                    can_retry = bool(
                        not has_side_effects
                        and active_lease.auto_retry_on_quota
                        and retry_attempt < active_lease.max_retries
                        and not prepared.run.cancel_event.is_set()
                        and not prepared.profile.account_id
                    )
                    if can_retry:
                        old_lease = active_lease
                        old_label = old_lease.label
                        exclude_member_ids.add(old_lease.member_id)
                        try:
                            await credential_broker.release(old_lease.run_id)
                        except Exception:  # noqa: BLE001
                            logger.warning("释放旧账号租约失败", exc_info=True)
                        next_lease = None
                        acquire_error: str | None = None
                        try:
                            async with SessionLocal() as next_session:
                                next_lease = await credential_broker.acquire(
                                    next_session,
                                    definition=prepared.definition,
                                    gateway=prepared.gateway,
                                    profile=prepared.profile,
                                    conversation=(
                                        prepared.conversation
                                        if prepared.owns_conversation_state()
                                        else None
                                    ),
                                    run_id=f"{prepared.run.id}:r{retry_attempt + 1}",
                                    exclude_member_ids=exclude_member_ids,
                                    timeout_seconds=resolve_timeout_limit(prepared.run),
                                )
                        except AccountError as exc:
                            acquire_error = str(exc)
                        if next_lease is not None:
                            active_lease = next_lease
                            last_lease_renew = time.monotonic()
                            retry_attempt += 1
                            prepared.credential_lease = next_lease
                            prepared.ctx.credential_member_id = next_lease.member_id
                            prepared.ctx.credential_slot_ref = next_lease.slot_ref
                            prepared.ctx.credential_env = {}
                            prepared.ctx.credential_base_sha256 = None
                            _restore_attempt(attempt_snapshot)
                            status = "complete"
                            error_text = None
                            if prepared.trace is not None and hasattr(
                                prepared.trace, "reset_finished"
                            ):
                                prepared.trace.reset_finished()
                            _rebuild_prompt_for_retry()
                            # 刷新记录网关绑定前先吊销旧令牌，避免旧代理目标残留
                            old_target = prepared.recording_target
                            if old_target is not None and getattr(old_target, "token", None):
                                recording_gateway.registry.revoke(old_target.token)
                            # 刷新记录网关绑定，使其指向新账号成员（调试模式同样保持自动联动）
                            new_binding = _recording_gateway_binding(
                                prepared.definition,
                                prepared.gateway,
                                prepared.profile,
                                prepared.conversation,
                                prepared.run,
                                prepared.ctx.model,
                                run_started_at=prepared.assistant_message.created_at,
                                credential_member_id=next_lease.member_id,
                                trace_enabled=prepared.trace is not None,
                            )
                            _apply_recording_gateway(prepared.ctx, new_binding)
                            prepared.recording_target = (
                                recording_gateway.registry.resolve(new_binding.proxy_token)
                                if new_binding is not None and new_binding.proxy_token
                                else None
                            )
                            if failure.kind == "quota":
                                hours = active_lease.freeze_seconds / 3600
                                notice = (
                                    f"账号「{old_label}」{failure.reason}（已冻结 {hours:g} 小时），"
                                    f"已自动切换至「{next_lease.label}」重试"
                                )
                            else:
                                notice = (
                                    f"账号「{old_label}」{failure.reason}，"
                                    f"已自动切换至「{next_lease.label}」重试"
                                )
                            notice = _framework_event_text(prepared, notice)
                            _append_log_part(notice, "warn")
                            yield log(notice, "warn")
                            continue
                        # 无法切到下一个账号：回滚 attempt 残留错误，只保留清晰的汇总错误
                        if acquire_error:
                            _restore_attempt(attempt_snapshot)
                            status = "error"
                            error_text = acquire_error
                            _append_error_part(acquire_error)
                            terminal_buffer = [
                                error(acquire_error),
                                run_finished("error", detail=acquire_error),
                            ]
            for buffered in terminal_buffer:
                yield buffered
            break
    finally:
        # 账号池租约：事件流已结束，先释放（幂等，主事务回滚也不影响）。
        if active_lease is not None:
            try:
                await credential_broker.release(active_lease.run_id)
            except Exception:  # noqa: BLE001
                logger.warning("释放账号租约失败", exc_info=True)
        # —— 计量收尾：记录网关优先、原生兜底、互斥不双记（计划 §5.2 / §5.5） ——
        # 网关在自己的会话里写账本，可能比内核退出晚几十毫秒：短暂等一下再判权。
        authority = "none"
        ledger_context: int | None = None
        ledger_at: datetime | None = None
        try:
            # 独立会话判权 / 读快照：SQLite 读事务是快照隔离，复用主会话看不到
            # 记录网关在别的连接上刚提交的账本行。
            async with SessionLocal() as probe:
                authority = await usage_ledger.resolve_authority(probe, prepared.run.id)
                if record_mode and authority != usage_ledger.SOURCE_GATEWAY:
                    if await _await_gateway_rows(prepared.run.id):
                        authority = usage_ledger.SOURCE_GATEWAY
                if authority == usage_ledger.SOURCE_GATEWAY:
                    ledger_context, ledger_at = await usage_ledger.latest_context_for_run(
                        probe, prepared.run.id
                    )
        except Exception:  # noqa: BLE001 - 判权失败不能影响落库，按原生口径继续
            logger.warning("解析计量权威源失败，按原生口径继续", exc_info=True)

        # 优先用原始小票归一化；没有原始小票的适配器（Codex/Harness/Custom）继续用数值 usage。
        raw_for_ledger = raw_usage_totals or usage_totals
        if authority == usage_ledger.SOURCE_GATEWAY:
            # 一手窗口快照：取该 run 最新一次请求的 context_tokens 校准消息快照。
            if ledger_context:
                context_tokens = ledger_context
                context_snapshot_at = ledger_at or context_snapshot_at
        else:
            # 原生 / harness 收尾：把整轮计费计数补进本 run **唯一**那一行。
            # 运行中若已随 context.usage 实时建过行，这里是 update；否则是 create。
            if (
                prepared.definition is not None
                and prepared.profile is not None
                and (raw_for_ledger or context_tokens)
            ):
                counts = (
                    usage_ledger.normalize_usage(
                        raw_for_ledger, protocol=native_usage_protocol
                    )
                    if raw_for_ledger
                    else None
                )
                await usage_ledger.record_native_snapshot_isolated(
                    run_id=prepared.run.id,
                    source=native_source,
                    context_tokens=context_tokens,
                    counts=counts,
                    raw_usage=raw_for_ledger or None,
                    usage_protocol=native_usage_protocol,
                    finalize=True,
                    started_at_hint=prepared.assistant_message.created_at,
                    owner_id=prepared.conversation.owner_id,
                    conversation_id=prepared.conversation.id,
                    agent_type_id=prepared.definition.id,
                    agent_profile_id=prepared.profile.id,
                    model=(prepared.ctx.model if prepared.ctx else "") or "",
                    provider=_record_provider(prepared),
                    credential_member_id=(
                        active_lease.member_id if active_lease is not None else None
                    ),
                )

        # 本轮结束：吊销代理 token（在途代理请求已持有目标对象，不受影响）。
        recording_gateway.registry.revoke_run(prepared.run.id)
        # 含密产物：内核已经用完配置 → 当场清掉（只删本轮登记过的文件）。
        await _cleanup_managed_files(prepared.mcp_cleanup)

        raw_text = "".join(text_parts)
        # 任务卡协议块永远不展示给用户：运行失败 / 解析失败也要剥掉原文再落库。
        content = task_card_service.strip_task_card(raw_text)
        parts = task_card_service.strip_task_card_from_parts(parts)
        # 网关生成的图只在 MCP 侧有一份：落库前取回工作目录并改写为相对路径，
        # 保证对话历史自包含（网关下线/清缓存后老对话仍能显示）。
        prefixes = get_settings().image_ingest_prefix_list
        if prefixes:
            try:
                content, parts, ingested = await ingest_images(
                    content, parts, resolve_workspace(prepared.conversation), prefixes
                )
                if ingested:
                    logger.info("已取回 %d 张生成图片到对话工作目录", ingested)
            except Exception:  # noqa: BLE001 - 取图失败不能影响落库
                logger.warning("取回生成图片失败，保留原链接", exc_info=True)
        message = prepared.assistant_message
        # 保留准备阶段写入的 run_id（外部 MCP 结束后按它反查消息）。
        message.run_id = prepared.run.id
        message.content = content
        message.parts = parts
        message.usage = raw_for_ledger
        # 前端按同一协议归一化，避免 DeepSeek 等“分离式”被当成包含式。
        message.usage_protocol = native_usage_protocol
        message.context_tokens = context_tokens
        message.context_snapshot_at = context_snapshot_at
        message.error = error_text
        message.status = "error" if status == "error" else ("interrupted" if status == "cancelled" else "complete")
        # 对话级内核状态（窗口 / 压缩时间）只允许拥有对话归属的主场运行写回；
        # @ 召唤轮的窗口与压缩通知只属于它自己的本轮事件，不能污染主场（R4f）。
        # 消息级快照仍保留在召唤轮自己的消息上，由 agent_profile_id 与主场隔离。
        if prepared.owns_conversation_state():
            if kernel_compacted_at is not None:
                # 内核压缩发生在本轮：记下事件时刻，估算层据此让更早的快照失效
                # （见 runtime/context._snapshot_index 的内核压缩失效线）。
                prepared.conversation.context_kernel_compacted_at = kernel_compacted_at
            if kernel_window is not None:
                # 内核窗口（模型真正的上限）：落库后「自动」模式下限跟随它。
                prepared.conversation.context_kernel_window_tokens = kernel_window
            if status == "complete" and active_lease is not None:
                # 成功提交后确立 / 更新同会话粘性账号。
                prepared.conversation.credential_member_id = active_lease.member_id
        prepared.conversation.updated_at = datetime.now(timezone.utc)
        # 远端那条对话的 id：记下来，下一轮转发时带回去就能续上远端的历史与内核会话。
        if prepared.remote_state is not None and prepared.remote_state.conversation_id:
            prepared.conversation.device_session_id = prepared.remote_state.conversation_id
        session.add(message)
        session.add(prepared.conversation)
        try:
            if (
                prepared.replaced_ids
                and status == "complete"
                and extra.get("status") == "ok"
                and not prepared.run.cancel_event.is_set()
            ):
                for old_id in prepared.replaced_ids:
                    old = await session.get(Message, old_id)
                    if old is not None and old.conversation_id == message.conversation_id:
                        await session.delete(old)
            # 技能调用轻量索引随助手消息在同一事务写入：先 flush 满足外键，再写索引，
            # 最后由 _commit_turn 统一提交（失败一起回滚）。
            await session.flush()
            profile_type_id = (
                getattr(prepared.profile, "type_id", None)
                if prepared.profile is not None
                else None
            )
            if profile_type_id:
                await skill_usage.record_message_skill_calls(
                    session,
                    message_id=message.id,
                    conversation_id=message.conversation_id,
                    owner_id=prepared.conversation.owner_id,
                    agent_profile_id=(
                        message.agent_profile_id
                        or getattr(prepared.profile, "id", None)
                    ),
                    type_id=profile_type_id,
                    parts=parts,
                    created_at=message.created_at,
                )
            await _commit_turn(session)
        except Exception:
            await _rollback_quietly(session)
            raise RuntimeError("回复保存失败，请刷新对话确认历史记录") from None
        # 回复事务已提交成功：记录落库结果，供后台入口发布与之匹配的成功终态。
        prepared._persisted_status = status
        prepared._persisted_error = error_text
        if status == "complete" and active_lease is not None:
            try:
                await credential_broker.record_success(active_lease.member_id)
            except Exception:  # noqa: BLE001 - 计数失败不影响本轮成功落库
                logger.warning("记录账号成功计数失败", exc_info=True)
        # 任务进度卡片只在「消息已提交 + 本轮成功结束 + 主场运行」时应用。
        # 卡片写入内部吞异常（独立会话），绝不影响上面的消息落库。
        #
        # 双写优先级：本轮已经通过 MCP 成功写过卡 → 忽略正文围栏；否则围栏兜底。
        # 无论哪条通道，上面的 strip_task_card* 都**无条件执行**，防止模型两边都写时
        # 协议 JSON 泄漏到消息里。
        used_mcp = bool(
            prepared.mcp_task_context_id
            and task_card_mcp.was_used(prepared.mcp_task_context_id)
        )
        if status == "complete" and prepared.persist_session and not used_mcp:
            block, parse_error = task_card_service.parse_task_card(raw_text)
            if block is not None:
                block = task_card_service.scrub_block(block, prepared.run.secrets)
                card = await task_card_service.apply_block(
                    prepared.conversation.id,
                    message.id,
                    block,
                    prepared.run.id,
                    source="fence",
                )
                _publish_task_card(prepared, card)
                if prepared.trace is not None and card is not None:
                    await prepared.trace.runtime_event(
                        "task_card",
                        {
                            "source": "fence",
                            "version": getattr(card, "version", None),
                            "title": getattr(card, "title", None),
                            "items_count": len(getattr(card, "items", None) or []),
                        },
                    )
            elif prepared.run.task_card_block:
                # 围栏没写 / 写坏：用适配器从内核任务工具归一的快照兜底。
                if parse_error:
                    logger.warning(
                        "任务卡片块解析失败，改用内核任务快照：%s", parse_error
                    )
                kernel_block, kernel_error = task_card_service.normalize_block(
                    prepared.run.task_card_block
                )
                if kernel_block is not None:
                    kernel_block = task_card_service.scrub_block(
                        kernel_block, prepared.run.secrets
                    )
                    card = await task_card_service.apply_block(
                        prepared.conversation.id,
                        message.id,
                        kernel_block,
                        prepared.run.id,
                        source="kernel",
                    )
                    _publish_task_card(prepared, card)
                    if prepared.trace is not None and card is not None:
                        await prepared.trace.runtime_event(
                            "task_card",
                            {
                                "source": "kernel",
                                "version": getattr(card, "version", None),
                                "title": getattr(card, "title", None),
                                "items_count": len(getattr(card, "items", None) or []),
                            },
                        )
                else:
                    logger.warning("内核任务卡快照不合法，已忽略：%s", kernel_error)
            elif parse_error:
                logger.warning("任务卡片块解析失败，已忽略：%s", parse_error)
        elif used_mcp:
            logger.info("本轮已通过 MCP 更新任务卡，忽略正文围栏块")
        # 轮末吊销令牌、删除凭据目录：成功 / 失败 / 取消都要走（finish 幂等）。
        if prepared.mcp_task_context_id:
            finish_status = (
                "complete"
                if status == "complete"
                else ("interrupted" if status == "cancelled" else "failed")
            )
            task_card_mcp.finish(prepared.mcp_task_context_id, finish_status)
        # 先落库再登记结束：重连方看到 active_run 消失时，数据库里一定已经是最终消息，
        # 不会出现「运行没了、消息还停在 streaming」的空窗。
        registry.finish(prepared.run, status)
        # 消息 commit 之后再 flush 轨迹：保证「消息已可见 → 轨迹也可读」。
        if prepared.trace is not None:
            try:
                if hasattr(prepared.trace, "emit_finish_fallback"):
                    await prepared.trace.emit_finish_fallback(status, error_text)
                await prepared.trace.flush()
            except Exception:  # noqa: BLE001 - 轨迹落盘失败不能影响运行收尾
                logger.warning("轨迹落盘失败", exc_info=True)


def new_conversation(profile: AgentProfile, title: str | None, workspace_dir: str | None) -> Conversation:
    # 工作目录统一清洗：空白串视为「未指定」（与 PATCH /api/conversations/{id} 口径一致）。
    normalized_workspace = (workspace_dir or "").strip() or None
    return Conversation(
        title=(title or DEFAULT_TITLE).strip() or DEFAULT_TITLE,
        agent_profile_id=profile.id,
        workspace_dir=normalized_workspace,
        # 新建即视为已读：之后只有智能体真回复了，才可能变成未读。
        last_read_at=datetime.now(timezone.utc),
    )


def ephemeral_id() -> str:
    return uuid.uuid4().hex
