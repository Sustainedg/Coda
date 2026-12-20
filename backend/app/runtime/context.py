"""上下文窗口：近似 token 估算、上限设置与自动压缩。

**口径（唯一一份）**：所有「已用 / 上限 / 阈值 / 压缩决策」都走本模块。

取数优先级（两档，展示与压缩决策共用同一份结果）：

1. **内核上报的真实快照**：会话型内核（Claude Code / CodeBuddy…）自己维护上下文，
   平台看不到它内部的历史。适配器每次 API 调用上报 ``context.usage`` 事件，
   运行层把它记在 ``messages.context_tokens`` 上；下一次估算直接以最近一次请求的
   输入 token 为基准，再加上之后新增的正文。
2. **按内容估算**（没有快照时的兜底）：一条消息 = 正文 + 工具调用入参 + 工具结果 +
   推理内容 + :data:`MESSAGE_OVERHEAD_TOKENS` 的角色 / 分隔开销。
   * 中日韩文字（含全角标点、假名、谚文）按 **1 字 ≈ 1 token**；
   * 其余字符按 **4 字符 ≈ 1 token**；
   * ``text`` 片段与 ``content`` 是同一份内容，只计一次。

估算范围按内核能力区分，保证「算的就是真正会发出去的」：

* 会话型内核且 ``conversation.session_id`` 还在：内核那份转录里装着工具调用与工具结果，
  因此按全部有效消息 + 工具片段估算；
* 非会话型内核（或会话已被压缩 / 重置）：平台只回放最近
  :data:`MAX_HISTORY_MESSAGES` 条 / :data:`MAX_HISTORY_CHARS` 字符的**最终回复**
  （与 ``runtime.service`` 实际发送的历史同一份），工具片段不计。

这是近似值，不是计费口径：各内核上报的 ``usage`` 才是真实消耗（见
``app/api/usage.py``）。展示、阈值判断、压缩决策必须共用本模块，禁止各处各算一套。

配置沿用仓库现有的键值配置表（:class:`app.models.PlatformSetting`，与
``runtime/titles.py`` 的标题设置同一套读写约定）：

* 键 ``context_settings:<owner_id>``，值为 JSON ``{"limit_tokens", "threshold_ratio"}``；
* 键不存在 / 值损坏 = 用默认值（上限 128k、阈值 80%），不让坏数据把界面弄崩。

压缩是**确定性裁剪 + 摘要**：保留系统提示与最近若干条消息（按目标用量从新往旧
保留，最多 :data:`KEEP_RECENT_MESSAGES`、最少 :data:`MIN_KEEP_MESSAGES` 条），
更早的消息折叠成一段短摘要；原始消息仍完整留在 ``messages`` 表里（对话记录不丢），
失败时也不改任何已存的上下文。
"""
from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, load_only
from sqlmodel import select
from starlette.concurrency import run_in_threadpool

from ..models import Conversation, Message, PlatformSetting, UsageRecord
from . import usage_ledger

logger = logging.getLogger("coda")

#: 默认上下文上限（tokens）。用户可在详情面板里改，存进平台设置表。
DEFAULT_LIMIT_TOKENS = 128_000
#: 默认触发阈值：上限的 80%。
DEFAULT_THRESHOLD_RATIO = 0.8
#: 上限的合理下限：低于这个数连一轮正常对话都放不下，直接判非法。
MIN_LIMIT_TOKENS = 1_000
#: 压缩后最多保留的最近消息条数（约 :data:`KEEP_RECENT_MESSAGES` // 2 轮对话）。
KEEP_RECENT_MESSAGES = 8
#: 压缩后至少保留的消息条数（一轮问答）：再少就不像「最近若干轮」了，
#: 也因此「最近两条本身就超上限」时判定为无法压缩（保留原上下文）。
MIN_KEEP_MESSAGES = 2
#: 压缩后的目标用量 = 上限 × 这个比例；留出余量，避免刚压完又立刻触发。
TARGET_AFTER_RATIO = 0.5
#: 折叠摘要的最大字符数；再长就只留尾部（越靠近现在越重要）。
MAX_SUMMARY_CHARS = 1_200
#: 摘要里每条消息保留的首段字符数。
MAX_SUMMARY_LINE_CHARS = 80
#: 每条消息的角色 / 分隔开销（近似值）。
MESSAGE_OVERHEAD_TOKENS = 4
#: 非会话型内核实际回放的历史上限（与 ``runtime.service`` 共用同一份，别各写一套）。
MAX_HISTORY_MESSAGES = 24
MAX_HISTORY_CHARS = 40_000
#: 摘要块的开头（同时用于展示与估算，保证两处口径一致）。
SUMMARY_HEADER = "【较早对话摘要（自动压缩，原文仍保留在对话记录中）】"

_SETTING_PREFIX = "context_settings:"

#: 中日韩文字范围：CJK 部首/假名/统一表意文字、谚文、兼容表意文字、全角形式。
_CJK_RE = re.compile(r"[⺀-鿿가-힯豈-﫿＀-￯]")


class ContextSettingsError(ValueError):
    """上限 / 阈值不合法：消息给用户看，调用方按 422 返回。"""


#: 上限模式：``auto`` = 跟随内核上报的真实窗口（没报过就回退到配置值），
#: ``manual`` = 用户显式设定的上限。旧配置行没有这个键 = ``manual``（他们是显式设过的）。
LIMIT_MODE_AUTO = "auto"
LIMIT_MODE_MANUAL = "manual"
VALID_LIMIT_MODES = (LIMIT_MODE_AUTO, LIMIT_MODE_MANUAL)


@dataclass(slots=True)
class ContextSettings:
    """上下文窗口配置；缺省值就是仓库约定的默认值。"""

    limit_tokens: int = DEFAULT_LIMIT_TOKENS
    threshold_ratio: float = DEFAULT_THRESHOLD_RATIO
    #: 见 :data:`LIMIT_MODE_AUTO` / :data:`LIMIT_MODE_MANUAL`。
    limit_mode: str = LIMIT_MODE_AUTO

    @property
    def threshold_tokens(self) -> int:
        """达到这个估算值就触发压缩；永远至少 1，避免除零式的「永远触发」。"""
        return max(1, int(math.floor(self.limit_tokens * self.threshold_ratio)))

    def for_window(self, kernel_window: int | None) -> ContextSettings:
        """返回一条对话实际生效的配置：自动模式下上限跟随内核真实窗口。

        内核窗口（Claude Code ``effective_window`` / Codex ``modelContextWindow``）才是
        模型真正的上限；平台默认 128k 只是不知道时的保守值。用户显式设过上限（manual）
        时**永远以用户的为准**——自动对齐不能反过来覆盖人的选择。
        """
        if (
            self.limit_mode == LIMIT_MODE_AUTO
            and isinstance(kernel_window, int)
            and kernel_window >= MIN_LIMIT_TOKENS
        ):
            return ContextSettings(
                limit_tokens=kernel_window,
                threshold_ratio=self.threshold_ratio,
                limit_mode=self.limit_mode,
            )
        return self

    def limit_source(self, kernel_window: int | None) -> str:
        """上限来源：``kernel`` / ``user`` / ``default``（给界面解释这个数从哪来）。"""
        if (
            self.limit_mode == LIMIT_MODE_AUTO
            and isinstance(kernel_window, int)
            and kernel_window >= MIN_LIMIT_TOKENS
        ):
            return "kernel"
        return "user" if self.limit_mode == LIMIT_MODE_MANUAL else "default"


@dataclass(slots=True)
class CompactionOutcome:
    """一次压缩的结果：新摘要、折叠掉的条数、前后估算量。"""

    summary: str
    dropped: int
    before_tokens: int
    after_tokens: int


# ---------------------------------------------------------------------------
# 口径：近似 token 估算
# ---------------------------------------------------------------------------


def estimate_tokens(text: str | None) -> int:
    """按模块 docstring 的口径估算一段文字的 token 数。"""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    return math.ceil(cjk + (len(text) - cjk) / 4)


def _part_tokens(part: object) -> int:
    """一个时间线片段的估算量（``text`` 片段与正文重复，交给调用方决定）。"""
    if not isinstance(part, dict):
        return 0
    kind = part.get("kind")
    if kind == "thinking":
        return estimate_tokens(part.get("text"))
    if kind == "tool_call":
        raw_input = json.dumps(part.get("input") or {}, ensure_ascii=False)
        return estimate_tokens(part.get("name")) + estimate_tokens(raw_input)
    if kind == "tool_result":
        return estimate_tokens(part.get("output"))
    return 0


def estimate_message_tokens(message: Message, *, include_parts: bool = False) -> int:
    """一条消息的估算量：正文 + 固定角色开销（可选：工具调用 / 结果 / 推理）。

    ``include_parts`` 只在「内核自己维护上下文」时打开：工具调用与工具结果确实在
    内核的转录里占窗口。非会话型内核只回放最终回复，打开它就会把根本没发送的内容
    算进去。``text`` 片段与 ``content`` 是同一份内容，永远只计一次。
    """
    total = estimate_tokens(message.content) + MESSAGE_OVERHEAD_TOKENS
    if not include_parts:
        return total
    parts = message.parts or []
    if not message.content:
        # 正常落库时 content == text 片段；只有正文为空时才需要单独补 text 片段。
        total += sum(
            estimate_tokens(part.get("text"))
            for part in parts
            if isinstance(part, dict) and part.get("kind") == "text"
        )
    total += sum(_part_tokens(part) for part in parts)
    return total


def estimate_usage(
    system_prompt: str | None,
    summary: str | None,
    messages: Iterable[Message],
    prompt: str = "",
    *,
    include_parts: bool = False,
) -> int:
    """估算下一次请求的上下文大小（系统提示 + 摘要 + 历史 + 本轮提示）。

    展示（``GET /conversations/{id}/context``）与压缩决策（``prepare_run``）都用它。
    """
    total = estimate_tokens(system_prompt)
    total += estimate_tokens(_with_header(summary))
    total += estimate_tokens(prompt)
    for message in messages:
        total += estimate_message_tokens(message, include_parts=include_parts)
    return total


def clip_messages(rows: Iterable[Message]) -> list[Message]:
    """非会话型内核真正会回放的历史：最近 24 条 / 40k 字符的最终回复。

    与 ``runtime.service`` 发送历史时用的是同一份规则（那里直接引用本函数），
    否则「估算」和「实际发送」会各算一套。
    """
    picked: list[Message] = []
    budget = MAX_HISTORY_CHARS
    rows = list(rows)
    for row in reversed(rows[-MAX_HISTORY_MESSAGES:]):
        if row.role not in ("user", "assistant") or not row.content:
            continue
        budget -= len(row.content)
        if budget < 0:
            break
        picked.append(row)
    return list(reversed(picked))


def clip_history(rows: Iterable[Message]) -> list[dict[str, str]]:
    """把 :func:`clip_messages` 的结果转成内核请求需要的 ``{role, content}``。"""
    return [{"role": row.role, "content": row.content} for row in clip_messages(rows)]


def _aware(value: datetime | None) -> datetime | None:
    """SQLite 取出的时间可能是裸 UTC；统一补上时区再比较。"""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def _snapshot_time(message: Message) -> datetime | None:
    """快照的采集时刻：优先 ``context_snapshot_at``，老行回退到 ``created_at``。

    不能直接用 ``created_at`` 当采集时刻：本轮的消息在**轮次开始时**就建好了，而
    快照产生于**本轮中间**某次 API 调用。内核原生压缩后上报的 ``post_tokens`` 正是
    这种情况 —— 用 ``created_at`` 判定会让压缩后的新快照被自己的失效线误杀。
    """
    return _aware(message.context_snapshot_at) or _aware(message.created_at)


def _snapshot_index(active: list[Message], conversation: Conversation) -> int | None:
    """最近一条可用的内核上下文快照下标；没有就返回 None。

    可用条件：
    * 会话 id 还在（内核没有因为压缩 / 重置被换成新会话）；
    * 快照来自本对话的主场智能体（@ 召唤轮不写回会话记忆，不能拿它的数）；
    * 快照晚于最近一次平台压缩（压缩会清 session_id，旧快照随之失效）；
    * 快照晚于最近一次内核原生压缩（内核压缩不动会话，但压缩前的窗口占用
      已不代表当前上下文）。**比的是快照采集时刻，不是消息创建时刻** ——
      压缩发生在轮次中间时，本轮消息的 ``created_at`` 早于压缩，拿它比较会把
      压缩后新上报的 ``post_tokens`` 一起作废（见 :func:`_snapshot_time`）。
    """
    if not conversation.session_id or not active:
        return None
    compacted_at = _aware(conversation.context_compacted_at)
    kernel_compacted_at = _aware(conversation.context_kernel_compacted_at)
    for index in range(len(active) - 1, -1, -1):
        message = active[index]
        if message.role != "assistant" or not message.context_tokens:
            continue
        if message.agent_profile_id and message.agent_profile_id != conversation.agent_profile_id:
            continue
        taken_at = _snapshot_time(message)
        if compacted_at is not None and taken_at is not None and taken_at <= compacted_at:
            continue
        # 严格早于压缩时刻才算过期：压缩事件之后（同一轮内）上报的 post_tokens
        # 与压缩时刻几乎相同，它代表压缩**后**的窗口，必须保留。
        if (
            kernel_compacted_at is not None
            and taken_at is not None
            and taken_at < kernel_compacted_at
        ):
            continue
        return index
    return None


def estimate_conversation(
    rows: Iterable[Message],
    conversation: Conversation,
    system_prompt: str | None,
    prompt: str = "",
) -> tuple[int, bool]:
    """估算下一次请求的上下文大小，返回 ``(tokens, 是否用了内核上报的快照)``。

    这是展示与压缩决策**唯一**的入口：两条路径必须拿到同一个数，否则会出现
    「面板说没超，压缩却触发了」这种自相矛盾。
    """
    active = active_messages(rows, conversation)
    index = _snapshot_index(active, conversation)
    if index is not None:
        snapshot = active[index]
        # 快照是那一轮最后一次 API 调用的输入：已包含系统提示、工具定义、工具调用与结果；
        # 唯一还没进去的是这次调用产出的正文，因此只补它自己的正文。
        total = int(snapshot.context_tokens or 0)
        total += estimate_tokens(snapshot.content) + MESSAGE_OVERHEAD_TOKENS
        for later in active[index + 1:]:
            total += estimate_message_tokens(later, include_parts=True)
        return total + estimate_tokens(prompt), True

    # 会话型内核：工具调用 / 结果确实在内核的转录里，按全量 + 工具片段估算；
    # 非会话型内核：平台只回放裁剪后的最终回复，裁剪规则与实际发送共用。
    include_parts = bool(conversation.session_id)
    sent = active if include_parts else clip_messages(active)
    return (
        estimate_usage(
            system_prompt,
            conversation.context_summary,
            sent,
            prompt,
            include_parts=include_parts,
        ),
        False,
    )


# ---------------------------------------------------------------------------
# 配置读写（PlatformSetting，与 titles.py 同一套约定）
# ---------------------------------------------------------------------------


def _setting_key(owner_id: str | None) -> str:
    """一个用户一条配置；未登录 / 鉴权关闭时落到 ``default``。"""
    return f"{_SETTING_PREFIX}{owner_id or 'default'}"


def validate_settings(
    limit_tokens: object,
    threshold_ratio: object,
    limit_mode: object = LIMIT_MODE_MANUAL,
) -> ContextSettings:
    """校验并归一化配置；非法输入抛 :class:`ContextSettingsError`，调用方**不得落盘**。"""
    if isinstance(limit_tokens, bool) or not isinstance(limit_tokens, int):
        raise ContextSettingsError("上下文上限必须是整数（tokens）")
    if limit_tokens <= 0:
        raise ContextSettingsError("上下文上限必须大于 0")
    if limit_tokens < MIN_LIMIT_TOKENS:
        raise ContextSettingsError(f"上下文上限至少为 {MIN_LIMIT_TOKENS} tokens")
    if isinstance(threshold_ratio, bool) or not isinstance(threshold_ratio, (int, float)):
        raise ContextSettingsError("触发阈值必须是数字（上限的比例）")
    ratio = float(threshold_ratio)
    if not (0 < ratio <= 1):
        raise ContextSettingsError("触发阈值必须满足 0 < 阈值 ≤ 上限（比例在 0 到 1 之间）")
    if limit_mode not in VALID_LIMIT_MODES:
        raise ContextSettingsError("上限模式只能是 auto（跟随内核窗口）或 manual（手动设置）")
    return ContextSettings(
        limit_tokens=limit_tokens, threshold_ratio=ratio, limit_mode=str(limit_mode)
    )


async def read_settings(session: AsyncSession, owner_id: str | None) -> ContextSettings:
    """读配置：键不存在、为空或损坏时一律回到默认值。"""
    row = (
        await session.execute(
            select(PlatformSetting).where(PlatformSetting.key == _setting_key(owner_id))
        )
    ).scalar_one_or_none()
    if row is None or not row.value:
        return ContextSettings()
    try:
        data = json.loads(row.value)
        return validate_settings(
            int(data["limit_tokens"]),
            float(data["threshold_ratio"]),
            # 升级前保存的行没有 limit_mode：那时用户是显式设上限的，按 manual 读。
            data.get("limit_mode", LIMIT_MODE_MANUAL),
        )
    except (ValueError, KeyError, TypeError):
        # 坏数据不能让设置页 / 输入区直接崩：按默认值继续，日志留痕。
        logger.warning("上下文配置损坏，已回退默认值：%s", row.value[:200])
        return ContextSettings()


async def write_settings(
    session: AsyncSession, owner_id: str | None, settings: ContextSettings
) -> ContextSettings:
    """保存配置（调用前必须已 :func:`validate_settings`）。"""
    key = _setting_key(owner_id)
    value = json.dumps(
        {
            "limit_tokens": settings.limit_tokens,
            "threshold_ratio": settings.threshold_ratio,
            "limit_mode": settings.limit_mode,
        },
        ensure_ascii=False,
    )
    row = (
        await session.execute(select(PlatformSetting).where(PlatformSetting.key == key))
    ).scalar_one_or_none()
    if row is None:
        session.add(PlatformSetting(key=key, value=value))
    else:
        row.value = value
        row.updated_at = datetime.now(timezone.utc)
    await session.commit()
    return settings


# ---------------------------------------------------------------------------
# 对话级覆盖：某条对话显式设过的配置只影响这条对话
# ---------------------------------------------------------------------------


def read_override(conversation: Conversation) -> ContextSettings | None:
    """读一条对话的独立配置；没设过 / 值损坏返回 ``None``（跟随用户级配置）。"""
    raw = conversation.context_settings_json
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return validate_settings(
            int(data["limit_tokens"]),
            float(data["threshold_ratio"]),
            data.get("limit_mode", LIMIT_MODE_MANUAL),
        )
    except (ValueError, KeyError, TypeError):
        # 坏数据不能弄崩面板：按「没设过」处理，日志留痕。
        logger.warning("对话级上下文配置损坏，已回退用户级：%s", raw[:200])
        return None


async def resolve_settings(
    session: AsyncSession, conversation: Conversation
) -> ContextSettings:
    """一条对话实际生效的配置：对话覆盖优先，没有就回退用户级配置。

    展示、压缩决策与原生压缩下发**必须**都走这里，否则三条路径会各拿一份配置。
    """
    override = read_override(conversation)
    if override is not None:
        return override
    return await read_settings(session, conversation.owner_id)


def write_override(conversation: Conversation, settings: ContextSettings) -> None:
    """把对话级配置写回对话行（不提交，调用方统一 commit）。"""
    conversation.context_settings_json = json.dumps(
        {
            "limit_tokens": settings.limit_tokens,
            "threshold_ratio": settings.threshold_ratio,
            "limit_mode": settings.limit_mode,
        },
        ensure_ascii=False,
    )


def clear_override(conversation: Conversation) -> None:
    """清除对话级配置：恢复跟随用户级配置。"""
    conversation.context_settings_json = None


# ---------------------------------------------------------------------------
# 压缩：确定性裁剪 + 摘要（不调模型、不阻塞输入）
# ---------------------------------------------------------------------------


async def _running_ledger_tokens(
    session: AsyncSession, conversation: Conversation, active_run_id: str
) -> int | None:
    """运行中该对话最新一次请求的窗口占用（一手账本），不可用时返回 ``None``。

    只认**当前 run** 的行：运行结束后仍以 ``messages.context_tokens`` 快照为准，
    否则会把「最新一次请求」和「其后的消息」重复计算。失效线复用现有规则：
    快照必须晚于最近一次平台压缩 / 内核原生压缩。
    """
    row = (
        await session.execute(
            select(UsageRecord)
            .where(
                UsageRecord.run_id == active_run_id,
                UsageRecord.context_tokens.is_not(None),
                UsageRecord.source.in_(
                    (
                        usage_ledger.SOURCE_GATEWAY,
                        usage_ledger.SOURCE_NATIVE,
                        usage_ledger.SOURCE_HARNESS,
                    )
                ),
            )
            .order_by(UsageRecord.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None or not row.context_tokens:
        return None
    taken_at = _aware(row.created_at)
    compacted_at = _aware(conversation.context_compacted_at)
    if compacted_at is not None and taken_at is not None and taken_at <= compacted_at:
        return None
    kernel_compacted_at = _aware(conversation.context_kernel_compacted_at)
    if (
        kernel_compacted_at is not None
        and taken_at is not None
        and taken_at < kernel_compacted_at
    ):
        return None
    return int(row.context_tokens)


async def load_history(session: AsyncSession, conversation: Conversation) -> list[Message]:
    """只为上下文读取消息。无会话时只回放正文，空正文仍需识别纯工具轮次。"""
    query = (
        select(Message)
        .where(Message.conversation_id == conversation.id)
        .order_by(Message.created_at)
        .options(defer(Message.usage, raiseload=True))
    )
    if not conversation.session_id:
        query = query.options(defer(Message.parts, raiseload=True))
    rows = list((await session.execute(query)).scalars())
    if not conversation.session_id and any(not row.content for row in rows):
        # 在同一会话中批量补齐空正文行的 parts，压缩偏移量仍然包含纯工具轮次。
        empty_rows = await session.scalars(
            select(Message)
            .where(Message.conversation_id == conversation.id, Message.content == "")
            .options(load_only(Message.id, Message.parts))
        )
        empty_rows.all()
    return rows


async def conversation_usage(
    session: AsyncSession,
    conversation: Conversation,
    system_prompt: str | None,
    prompt: str = "",
    *,
    active_run_id: str | None = None,
) -> tuple[int, bool]:
    """一条对话当前的上下文用量，返回 ``(tokens, 是否用了真实快照)``。

    「展示」与「上限不得低于已用」校验共用（见 ``GET /conversations/{id}/context``）。

    **运行中优先读一手账本**：记录网关 / 原生 / harness 在请求终态就写下了
    ``usage_records.context_tokens``，此时消息还没落库，面板也能看到最新数字
    （比等 ``Message.context_tokens`` 落库更快）。没有账本行才回退现有快照 / 估算。
    """
    if active_run_id:
        ledger_tokens = await _running_ledger_tokens(session, conversation, active_run_id)
        if ledger_tokens is not None:
            return ledger_tokens, True

    rows = await load_history(session, conversation)
    # 估算要逐字扫全量正文，长对话时是纯 CPU 活：丢到线程池，别堵住事件循环
    # （这个接口会被前端在运行中定时轮询，堵住会拖慢正在推送的 SSE）。
    return await run_in_threadpool(
        estimate_conversation, list(rows), conversation, system_prompt, prompt
    )


def active_messages(rows: Iterable[Message], conversation: Conversation) -> list[Message]:
    """本轮真正还会进上下文的消息：跳过已折叠进摘要的那一段。

    正文为空但带 ``parts`` 的消息也要保留：只调了工具、还没来得及产出正文的回合
    同样占内核上下文（此前 ``and row.content`` 会把整条工具链一起丢掉）。
    """
    messages = [
        row
        for row in rows
        if row.role in ("user", "assistant") and (row.content or row.parts)
    ]
    return messages[max(0, conversation.context_compacted_count) :]


def build_history(
    rows: Iterable[Message],
    conversation: Conversation,
    clip: Callable[[list[Message]], list[dict[str, str]]] | None = None,
) -> list[dict[str, str]]:
    """把有效消息裁成历史；有摘要时作为第一段注在前面。

    默认用 :func:`clip_history`（24 条 / 40k 字符）；估算与实际发送共用这一份规则。
    """
    active = active_messages(rows, conversation)
    history = (clip or clip_history)(active)
    summary = _with_header(conversation.context_summary)
    if summary:
        history.insert(0, {"role": "user", "content": summary})
    return history


def _with_header(summary: str | None) -> str:
    if not summary:
        return ""
    return f"{SUMMARY_HEADER}\n{summary}"


def _digest(previous_summary: str | None, dropped: list[Message], cap: int) -> str:
    """把更早的消息折成一行一条的短摘要；保留已有的摘要内容。"""
    lines: list[str] = []
    if previous_summary:
        lines.append(previous_summary.strip())
    for message in dropped:
        text = " ".join((message.content or "").split())
        if not text:
            # 只有工具调用、没有可见正文的回合不必在摘要里占一行。
            continue
        if len(text) > MAX_SUMMARY_LINE_CHARS:
            text = text[:MAX_SUMMARY_LINE_CHARS] + "…"
        label = "用户" if message.role == "user" else "智能体"
        lines.append(f"{label}：{text}")
    digest = "\n".join(lines)
    if len(digest) > cap:
        # 越靠近现在的对话越重要：超长时保留尾部。
        digest = "…" + digest[-cap:]
    return digest


def _summary_cap(limit_tokens: int) -> int:
    """摘要最多占上限的 1/5（并封顶 :data:`MAX_SUMMARY_CHARS`），给最近几轮留够空间。"""
    return min(MAX_SUMMARY_CHARS, max(200, limit_tokens // 5))


def compact_context(
    messages: list[Message],
    *,
    previous_summary: str | None,
    system_prompt: str | None,
    prompt: str,
    settings: ContextSettings,
    include_parts: bool = False,
    before_tokens: int | None = None,
) -> CompactionOutcome:
    """把较早消息折叠成摘要，保留最近若干条（按目标用量从新往旧收）。

    保留条数不是死数：从最新一条往前装，装到「上限的一半」为止，最多
    :data:`KEEP_RECENT_MESSAGES` 条、最少 :data:`MIN_KEEP_MESSAGES` 条。这样
    压缩后真的落在阈值以下，而不是压完还超标、下一轮又立刻触发。

    ``include_parts`` 与 :func:`estimate_message_tokens` 同一含义：会话型内核的
    工具调用 / 结果占窗口，收消息时也要算进去。``before_tokens`` 由调用方传入
    （它可能来自内核上报的快照，压缩日志必须与面板显示同一个数）。

    - 失败（有效消息太少、或最近两条本身就超过目标）抛 ``ValueError``；
      调用方必须**保留原上下文**并给出可理解的提示。
    - 只返回新的摘要与统计，不改数据库、不改传进来的消息列表。
    """
    before = (
        before_tokens
        if before_tokens is not None
        else estimate_usage(
            system_prompt, previous_summary, messages, prompt, include_parts=include_parts
        )
    )
    if len(messages) <= MIN_KEEP_MESSAGES:
        raise ValueError(f"只有 {len(messages)} 条有效消息，已无法再安全压缩")

    target = max(1, int(settings.limit_tokens * TARGET_AFTER_RATIO))
    budget = target - estimate_tokens(system_prompt) - estimate_tokens(prompt)
    keep_count = 0
    for message in reversed(messages):
        if keep_count >= KEEP_RECENT_MESSAGES:
            break
        cost = estimate_message_tokens(message, include_parts=include_parts)
        if keep_count >= MIN_KEEP_MESSAGES and budget - cost < 0:
            break
        budget -= cost
        keep_count += 1
    keep_count = max(MIN_KEEP_MESSAGES, min(keep_count, len(messages)))
    if keep_count >= len(messages):
        raise ValueError("所有消息都在最近若干轮之内，无法再安全压缩")

    keep = messages[-keep_count:]
    dropped = messages[: len(messages) - keep_count]
    summary = _digest(previous_summary, dropped, _summary_cap(settings.limit_tokens))
    # 压缩后 session_id 会被清掉：下一轮注入的是「摘要 + 裁剪后的最终回复」，
    # 因此后量按非会话型口径（正文 + 摘要）算，和真正发出去的一致。
    after = estimate_usage(system_prompt, summary, clip_messages(keep), prompt)
    return CompactionOutcome(
        summary=summary, dropped=len(dropped), before_tokens=before, after_tokens=after
    )


# ---------------------------------------------------------------------------
# 压缩状态（供按钮 / 详情面板展示「进行中 / 成功 / 失败」）
# ---------------------------------------------------------------------------

#: 每条对话最近一次压缩的结果。进程内即可：重启后按钮回到「尚未压缩」，
#: 真正的上下文并没有依赖它（摘要与折叠条数已落库）。
_compaction_state: dict[str, dict] = {}
#: 正在压缩的对话：防止同一对话重复触发。
_compacting: set[str] = set()


def begin_compaction(conversation_id: str) -> bool:
    """占住这条对话的压缩位；已在压缩中返回 False（本轮沿用原上下文）。"""
    if conversation_id in _compacting:
        return False
    _compacting.add(conversation_id)
    _compaction_state[conversation_id] = {
        "status": "compacting",
        "at": datetime.now(timezone.utc).isoformat(),
    }
    return True


def finish_compaction(
    conversation_id: str,
    *,
    ok: bool,
    before_tokens: int = 0,
    after_tokens: int = 0,
    dropped: int = 0,
    error: str | None = None,
) -> None:
    """记下压缩终态并释放占位。"""
    _compacting.discard(conversation_id)
    _compaction_state[conversation_id] = {
        "status": "ok" if ok else "error",
        "at": datetime.now(timezone.utc).isoformat(),
        "before_tokens": before_tokens,
        "after_tokens": after_tokens,
        "dropped": dropped,
        "error": error,
    }


def compaction_state(conversation_id: str) -> dict | None:
    """最近一次压缩状态；从未压缩过返回 None。"""
    return _compaction_state.get(conversation_id)


def reset_state(conversation_id: str) -> None:
    """对话被清空记忆 / 删除时清掉状态（摘要本身由调用方清）。"""
    _compaction_state.pop(conversation_id, None)
    _compacting.discard(conversation_id)


def usage_view(
    used_tokens: int,
    settings: ContextSettings,
    conversation: Conversation,
    *,
    measured: bool = False,
) -> dict:
    """界面需要的上下文用量视图（展示与压缩决策共用同一份口径）。"""
    kernel_window = conversation.context_kernel_window_tokens
    effective = settings.for_window(kernel_window)
    limit = effective.limit_tokens
    # 真实百分比（可能超过 100，说明已经超限）；进度条宽度由界面自己截断。
    percent = round((used_tokens / limit * 100) if limit > 0 else 0.0, 2)
    return {
        "used_tokens": used_tokens,
        "limit_tokens": limit,
        "threshold_tokens": effective.threshold_tokens,
        "threshold_ratio": settings.threshold_ratio,
        # 上限从哪来：内核真实窗口（kernel）/ 用户设定（user）/ 平台默认（default）。
        "limit_mode": settings.limit_mode,
        "limit_source": settings.limit_source(kernel_window),
        # 配置挂在哪一层：conversation = 这条对话单独设过；global = 跟随用户级配置。
        "scope": "conversation" if read_override(conversation) is not None else "global",
        "configured_limit_tokens": settings.limit_tokens,
        # 内核上报的真实窗口；为空 = 该内核没报过。
        "kernel_window_tokens": kernel_window,
        "percent": percent,
        # 是否以内核上报的真实请求 token 为准（False = 按内容估算）。
        "measured": measured,
        "compacted_count": conversation.context_compacted_count,
        "compacted_at": (
            conversation.context_compacted_at.isoformat()
            if conversation.context_compacted_at
            else None
        ),
        "strategy": (
            "保留系统提示与最近若干轮消息（按上限从新往旧保留，"
            f"最多 {KEEP_RECENT_MESSAGES} 条、至少 {MIN_KEEP_MESSAGES} 条），"
            "更早的对话折叠成一段摘要（原文仍留在对话记录里）"
        ),
        "estimation": (
            "已用数以内核最近一次上报的请求 token 为准：包含系统提示、工具定义、"
            "工具调用入参与工具结果"
            if measured
            else "按字符近似估算：中日韩文字约 1 字 = 1 token，其余约 4 字符 = 1 token；"
            "已计入工具调用入参、工具结果与推理内容"
        ),
        "compaction": compaction_state(conversation.id),
    }
