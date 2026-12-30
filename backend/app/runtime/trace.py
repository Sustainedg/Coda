"""轨迹调试视图的采集与持久化（旁路，不参与对话业务）。

设计约束（见 ``docs/功能文档/轨迹调试视图.md`` §3/§5）：

* 采集只在运行层判定一次（``prepare_run`` / ``regenerate_last`` 的 ``trace_enabled``）；
  关闭时不创建 :class:`TraceRecorder`，零开销、零写库。
* 写库使用**独立引擎/会话**（见下方 ``_trace_engine``），不与消息落库共用事务；
  任何写入失败只 ``logger.warning(..., exc_info=True)``，绝不打断正常回复与 SSE。
* 入库前统一脱敏：复用 :func:`app.credentials.scrub` 擦掉凭据值，并按字段名掩码
  ``Authorization`` / ``Cookie`` / ``api_key`` / ``token`` / ``secret`` 等敏感键。
* 体积上限写死在本模块：单事件 2 MiB、单会话 500 条 / 100 MiB；超限按
  ``created_at`` 从旧到新裁剪，保证最新一轮仍然完整可查。
* 超限时**优先结构感知裁剪**：保留 ``messages`` 数组完整性（逐条保留结构，只裁单条
  超长字段、从最早的消息开始丢弃），排障时「少了几轮」比「整段 JSON 坏掉」有用得多；
  实在裁不动才退回「合法 JSON 的头 / 尾摘要」。
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
from typing import Any, Iterable, Sequence

from sqlalchemy import delete, event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ..agents.events import EventType
from ..credentials import mcp_secret_values, scrub
from ..models import TraceEvent, utcnow
from ..settings import get_settings

logger = logging.getLogger(__name__)

#: 轨迹写入用**独立引擎与会话**：与消息落库彻底解开事务，且给 SQLite 明确的等待窗口。
#: 主引擎（``db.py``）的 busy_timeout 较长，而轨迹是旁路采集、不能拖慢接口，所以这里
#: 只等 5 秒就退避重试：撞上瞬时写锁重试即可，绝不让整批轨迹丢掉。
_settings = get_settings()
_sqlite = _settings.sqlalchemy_url.startswith("sqlite")
_trace_engine = create_async_engine(
    _settings.sqlalchemy_url,
    echo=False,
    future=True,
    connect_args={"check_same_thread": False, "timeout": 30} if _sqlite else {},
)
if _sqlite:  # pragma: no cover - 仅在 SQLite 部署下注册

    @event.listens_for(_trace_engine.sync_engine, "connect")
    def _trace_sqlite_pragmas(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=5000")
        # 与主引擎同一套提交成本：轨迹是旁路写入，更要避免一次 commit 卡住几秒占着写锁。
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


_TraceSessionLocal = async_sessionmaker(_trace_engine, expire_on_commit=False)

#: 单条轨迹事件 payload 的上限（序列化后的 UTF-8 字节数）。
#: 完整上下文动辄几十到几百 KiB，256 KiB 会直接卡脖子；2 MiB 能容纳大多数整轮请求。
MAX_EVENT_BYTES = 2 * 1024 * 1024
#: 单对话最多保留的事件条数。与总量一起收紧：2 MiB × 2000 远超总量上限，
#: 条数永远不会触发，参数之间失去平衡；500 条与 100 MiB 大致同步。
MAX_EVENTS_PER_CONV = 500
#: 单对话轨迹数据的总体积上限（按 ``bytes`` 累加）。
MAX_CONV_BYTES = 100 * 1024 * 1024

#: 超限 payload 保留头 / 尾的字节数（结构裁剪失败时的兜底摘要）。
_TRUNCATE_HEAD_BYTES = 256 * 1024
_TRUNCATE_TAIL_BYTES = 128 * 1024

#: 结构裁剪：单条消息里单个字段（content / text / thinking…）的上限。
_MESSAGE_ITEM_BYTES = 256 * 1024
#: 结构裁剪时为 JSON 括号 / 逗号 / 标记字段预留的余量。
_STRUCTURAL_MARGIN = 512

#: 可能承载「消息数组」的字段名：Chat / Anthropic 的 ``messages``、
#: Responses 的 ``input``、Gemini 的 ``contents``。
_MESSAGE_KEYS = ("messages", "input", "contents")
#: 消息数组可能挂在这些包装层下面（网关轨迹是 ``{"transport", "body"}``）。
_MESSAGE_WRAPPERS = ("body", "request", "payload")

#: 上下文快照里每条历史正文、历史正文总量及系统提示词正文的上限。
_HISTORY_ENTRY_BYTES = 16 * 1024
_HISTORY_TOTAL_BYTES = 64 * 1024
_SYSTEM_PROMPT_SNAPSHOT_BYTES = 64 * 1024

#: 批量提交策略：积攒 20 条或距第一条 200 ms 时落一次库。
_BATCH_SIZE = 20
_FLUSH_INTERVAL = 0.2

#: 分页接口单页上限（防止 ``limit`` 被无限放大）。
MAX_PAGE_LIMIT = 500

#: 合法轨迹事件类型（全部 ``<= 24`` 字符，兼容既有 ``trace_events.type`` 列）。
TRACE_EVENT_TYPES = (
    "context_snapshot",
    "request",
    "response",
    "tool_call",
    "tool_result",
    "run_lifecycle",
    "model_output",
    "usage_metrics",
    "runtime_event",
)

_DATA_URL = re.compile(r"^data:([^;,]+)?;base64,", re.IGNORECASE)
_BASE64_BODY = re.compile(r"[A-Za-z0-9+/=\r\n]+")

#: 键名精确命中即掩码（统一转小写、``-`` 换 ``_`` 后比较）。
_SENSITIVE_KEYS = {
    "authorization",
    "cookie",
    "set_cookie",
    "x_api_key",
    "api_key",
    "apikey",
    "token",
    "access_token",
    "refresh_token",
    "auth_token",
    "secret",
    "client_secret",
    "passwd",
    "password",
}
#: 后缀命中即掩码（避免误伤 ``prompt_tokens`` / ``max_tokens`` 这类用量字段）。
_SENSITIVE_SUFFIXES = ("_token", "_secret", "_api_key", "_password", "_passwd")


def _normalise_key(key: str) -> str:
    return key.strip().lower().replace("-", "_")


def _is_sensitive_key(key: str) -> bool:
    normalised = _normalise_key(key)
    return normalised in _SENSITIVE_KEYS or normalised.endswith(_SENSITIVE_SUFFIXES)


def _binary_placeholder(text: str) -> dict[str, Any] | None:
    """把内联的二进制 / base64 内容换成可读引用，避免整段图片进库。"""
    match = _DATA_URL.match(text)
    if match:
        return {"__omitted__": "binary", "mime": match.group(1), "bytes": len(text)}
    stripped = text.strip()
    if (
        len(stripped) >= 1024
        and len(stripped) % 4 == 0
        and _BASE64_BODY.fullmatch(stripped)
    ):
        return {"__omitted__": "binary", "mime": None, "bytes": len(text)}
    return None


def sanitize(value: Any, *, secrets: Sequence[str] = (), _path: str = "") -> tuple[Any, list[str]]:
    """递归脱敏：擦掉凭据值、掩码敏感键、替换内联二进制。

    返回 ``(脱敏后的值, 被掩码的字段路径列表)``；路径形如
    ``headers.Authorization``，调用方会把它写进 payload 的 ``redacted_fields``。
    """
    redacted: list[str] = []

    def walk(item: Any, path: str) -> Any:
        if isinstance(item, dict):
            out: dict[str, Any] = {}
            for key, val in item.items():
                name = str(key)
                child = f"{path}.{name}" if path else name
                if _is_sensitive_key(name):
                    redacted.append(child)
                    out[name] = "***"
                else:
                    out[name] = walk(val, child)
            return out
        if isinstance(item, (list, tuple)):
            return [walk(val, f"{path}[{index}]") for index, val in enumerate(item)]
        if isinstance(item, (bytes, bytearray, memoryview)):
            return {"__omitted__": "binary", "mime": None, "bytes": len(item)}
        if isinstance(item, str):
            placeholder = _binary_placeholder(item)
            if placeholder is not None:
                return placeholder
            return scrub(item, secrets)
        return item

    result = walk(value, _path)
    return result, redacted


def _serialise(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))


def _clip_text(text: str, limit: int = _MESSAGE_ITEM_BYTES) -> tuple[str, bool]:
    """按 UTF-8 字节数截断一段文本；截断时附一句可读说明，不产生乱码。"""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, False
    head = raw[:limit].decode("utf-8", "ignore")
    return f"{head}\n…（已截断，原 {len(raw)} 字节）", True


def _clip_strings(value: Any, limit: int = _MESSAGE_ITEM_BYTES) -> tuple[Any, bool]:
    """递归裁剪一段结构里的超长字符串，保留 dict / list 的原始形状。"""
    if isinstance(value, str):
        return _clip_text(value, limit)
    if isinstance(value, dict):
        clipped = False
        out: dict[str, Any] = {}
        for key, item in value.items():
            out[key], item_clipped = _clip_strings(item, limit)
            clipped = clipped or item_clipped
        return out, clipped
    if isinstance(value, (list, tuple)):
        clipped = False
        items: list[Any] = []
        for item in value:
            new_item, item_clipped = _clip_strings(item, limit)
            items.append(new_item)
            clipped = clipped or item_clipped
        return items, clipped
    return value, False


def _message_container(payload: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
    """在 payload（含一层包装）里找承载消息数组的容器与字段名。"""
    candidates: list[dict[str, Any]] = [payload]
    for wrapper in _MESSAGE_WRAPPERS:
        nested = payload.get(wrapper)
        if isinstance(nested, dict):
            candidates.append(nested)
    for container in candidates:
        for key in _MESSAGE_KEYS:
            value = container.get(key)
            if isinstance(value, list) and value:
                return container, key
    return None


def _truncate_messages(payload: dict[str, Any], max_bytes: int) -> bool:
    """结构感知裁剪：裁单条超长字段 + 从最早的非 system 消息开始丢弃。

    原地修改 ``payload``，成功返回 True；payload 里没有消息数组或仍裁不下返回 False
    （由调用方退回头 / 尾摘要）。
    """
    found = _message_container(payload)
    if found is None:
        return False
    container, key = found
    original = list(container[key])

    clipped = False
    # Anthropic / Responses 的 system prompt 在消息数组之外；它太大时也要裁，
    # 否则整个结构会退化成头 / 尾摘要，反而丢掉所有消息。
    for head_key in ("system", "instructions"):
        if isinstance(container.get(head_key), (str, list)):
            container[head_key], head_clipped = _clip_strings(container[head_key])
            clipped = clipped or head_clipped

    prepared: list[Any] = []
    for message in original:
        item, item_clipped = _clip_strings(message)
        prepared.append(item)
        clipped = clipped or item_clipped

    # 开头的 system / developer 消息永不丢弃（它们是内核行为的前提）。
    head_count = 0
    while (
        head_count < len(prepared)
        and isinstance(prepared[head_count], dict)
        and prepared[head_count].get("role") in ("system", "developer")
    ):
        head_count += 1
    head = prepared[:head_count]
    body = prepared[head_count:]

    # 先算「不含消息数组」的骨架体积，再按单条消息体积从尾部往前装。
    container[key] = []
    base_size = _serialise(payload) + _STRUCTURAL_MARGIN
    head_size = sum(_serialise(message) + 1 for message in head)
    budget = max_bytes - base_size - head_size
    if budget <= 0:
        # system 自己就超标：把头也当成普通消息，从尾部保留即可（至少留最后一条）。
        head = []
        body = prepared
        budget = max(0, max_bytes - base_size)

    sizes = [_serialise(message) + 1 for message in body]
    kept = 0
    kept_size = 0
    for size in reversed(sizes):
        if kept and kept_size + size > budget:
            break
        kept += 1
        kept_size += size
    kept = max(kept, min(1, len(body)))  # 至少保留最后一条消息

    dropped = len(body) - kept
    container[key] = [*head, *body[len(body) - kept :]]
    if clipped or dropped:
        payload["truncated_messages"] = dropped
        payload["original_messages"] = len(original)
    return _serialise(payload) <= max_bytes


def _truncate_payload(
    payload: dict[str, Any], *, max_bytes: int | None = None
) -> dict[str, Any]:
    """超限 payload 的结构感知裁剪；裁不动时退回**合法 JSON** 的头 / 尾摘要。

    原则：宁可少几条消息，也不给出坏掉的 JSON。兜底摘要同样是合法 JSON，
    只是失去结构（``head`` / ``tail`` 是字符串），便于前端继续渲染与导出。
    """
    max_bytes = MAX_EVENT_BYTES if max_bytes is None else max_bytes
    original_bytes = _serialise(payload)
    if _truncate_messages(payload, max_bytes):
        payload["truncated"] = True
        return payload

    raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    # 兜底也要守住单事件上限：留 20% 余量给 JSON 转义与包装字段。
    budget = max(512, int(max_bytes * 0.8) - _STRUCTURAL_MARGIN)
    head_budget = min(_TRUNCATE_HEAD_BYTES, budget * 2 // 3)
    tail_budget = min(_TRUNCATE_TAIL_BYTES, max(0, budget - head_budget))
    head = raw[:head_budget].decode("utf-8", "ignore")
    tail = raw[-tail_budget:].decode("utf-8", "ignore") if tail_budget else ""
    return {
        "__truncated__": True,
        "head": head,
        "tail": tail,
        "original_bytes": original_bytes,
    }


class RawCollector:
    """旁路累积原始输出行，只保留头 / 尾两段，避免长输出撑爆内存。"""

    def __init__(self, head_bytes: int = _TRUNCATE_HEAD_BYTES, tail_bytes: int = _TRUNCATE_TAIL_BYTES):
        self._head_limit = head_bytes
        self._tail_limit = tail_bytes
        self._head: list[str] = []
        self._tail: list[str] = []
        self._head_bytes = 0
        self._tail_bytes = 0
        self.truncated = False
        self.count = 0

    def add(self, line: str) -> None:
        self.count += 1
        size = len(line.encode("utf-8")) + 1
        if not self.truncated and self._head_bytes + size <= self._head_limit:
            self._head.append(line)
            self._head_bytes += size
            return
        self.truncated = True
        self._tail.append(line)
        self._tail_bytes += size
        while self._tail and self._tail_bytes > self._tail_limit:
            old = self._tail.pop(0)
            self._tail_bytes -= len(old.encode("utf-8")) + 1

    def lines(self) -> list[str]:
        return [*self._head, *self._tail]


class TraceWriter:
    """独立短会话的批量写入器：写失败只告警，绝不向调用方抛异常。"""

    def __init__(self) -> None:
        self._pending: list[dict[str, Any]] = []
        self._timer: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    async def enqueue(self, record: dict[str, Any]) -> None:
        self._pending.append(record)
        if len(self._pending) >= _BATCH_SIZE:
            await self.flush()
        else:
            self._ensure_timer()

    async def write_now(self, record: dict[str, Any]) -> None:
        self._pending.append(record)
        await self.flush()

    def _ensure_timer(self) -> None:
        if self._timer is not None and not self._timer.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # 没有事件循环（理论上不会发生）时退化为调用方 flush
            return
        self._timer = loop.create_task(self._flush_after())

    async def _flush_after(self) -> None:
        try:
            await asyncio.sleep(_FLUSH_INTERVAL)
            await self.flush()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 旁路采集绝不能打断运行
            logger.warning("轨迹后台写入失败", exc_info=True)

    async def flush(self) -> None:
        current = asyncio.current_task()
        timer = self._timer
        if timer is not None and timer is not current:
            if not timer.done():
                timer.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await timer
            self._timer = None
        # 串行化并发 flush：定时器与运行收尾可能同时到达；取出的批次在失败时放回队列，
        # 绝不让一次取消/写失败把待落盘的事件悄悄弄丢。
        async with self._lock:
            await self._write_batch()

    async def _write_batch(self) -> None:
        if not self._pending:
            return
        batch = self._pending
        self._pending = []
        # 轨迹与消息落库是两条独立连接。SQLite 同一时刻只允许一个写者：若恰好撞上
        # 消息 commit，会短暂 "database is locked"。重试几次即可，绝不把整批轨迹丢掉。
        for attempt in range(5):
            try:
                async with _TraceSessionLocal() as session:
                    session.add_all([TraceEvent(**record) for record in batch])
                    await session.commit()
                    # 裁剪失败不影响这批数据已经落库；下一批再尝试即可（避免重试导致重复插入）。
                    try:
                        await self._prune(session, {record["conversation_id"] for record in batch})
                        await session.commit()
                    except Exception:  # noqa: BLE001 - 裁剪是尽力而为
                        await session.rollback()
                        logger.warning("轨迹裁剪失败", exc_info=True)
                return
            except OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 4:
                    self._pending = batch + self._pending
                    logger.warning("轨迹写入失败", exc_info=True)
                    return
                await asyncio.sleep(0.05 * (attempt + 1))
            except BaseException as exc:  # noqa: BLE001 - 被取消时把批次放回，交给下一次 flush
                self._pending = batch + self._pending
                if not isinstance(exc, Exception):
                    raise
                logger.warning("轨迹写入失败", exc_info=True)
                return

    @staticmethod
    async def _prune(session: Any, conversation_ids: Iterable[str]) -> None:
        """按 created_at 从旧到新删除，直到条数与体积都回到上限内。"""
        for conversation_id in conversation_ids:
            count = (
                await session.execute(
                    select(func.count())
                    .select_from(TraceEvent)
                    .where(TraceEvent.conversation_id == conversation_id)
                )
            ).scalar() or 0
            total = (
                await session.execute(
                    select(func.coalesce(func.sum(TraceEvent.bytes), 0)).where(
                        TraceEvent.conversation_id == conversation_id
                    )
                )
            ).scalar() or 0
            if count <= MAX_EVENTS_PER_CONV and total <= MAX_CONV_BYTES:
                continue
            rows = (
                await session.execute(
                    select(TraceEvent.id, TraceEvent.bytes)
                    .where(TraceEvent.conversation_id == conversation_id)
                    .order_by(TraceEvent.created_at, TraceEvent.seq)
                )
            ).all()
            doomed: list[str] = []
            remaining_count = count
            remaining_bytes = int(total)
            for row_id, size in rows:
                if remaining_count <= MAX_EVENTS_PER_CONV and remaining_bytes <= MAX_CONV_BYTES:
                    break
                # 至少保留最新一条，避免把正在看的那一轮裁空。
                if remaining_count <= 1:
                    break
                doomed.append(row_id)
                remaining_count -= 1
                remaining_bytes -= int(size or 0)
            # 分批删除：SQLite 对单条语句的绑定变量数有上限，积压很多时不能一次 IN 上千个 id。
            for start in range(0, len(doomed), 500):
                chunk = doomed[start : start + 500]
                await session.execute(delete(TraceEvent).where(TraceEvent.id.in_(chunk)))


def _sha256_prefix(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _history_snapshot(history: list[dict[str, str]]) -> tuple[list[dict[str, Any]], bool]:
    """历史存元数据 + 截断正文：单条 ≤16 KiB、总量 ≤64 KiB。"""
    entries: list[dict[str, Any]] = []
    budget = _HISTORY_TOTAL_BYTES
    truncated = False
    for turn in history:
        content = str(turn.get("content") or "")
        raw = content.encode("utf-8")
        piece = raw[:_HISTORY_ENTRY_BYTES]
        if len(piece) < len(raw):
            truncated = True
        if len(piece) > budget:
            piece = piece[:budget]
            truncated = True
        budget -= len(piece)
        entry: dict[str, Any] = {"role": turn.get("role"), "chars": len(content)}
        if piece:
            entry["content"] = piece.decode("utf-8", "ignore")
        entries.append(entry)
    return entries, truncated


def build_context_snapshot(
    ctx: Any,
    user_message_id: str | None,
    *,
    assistant_message_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """组装 ``context_snapshot``：系统提示词保留长度、哈希与限长正文（入库前统一脱敏）。"""
    system_prompt = ctx.system_prompt or None
    history, truncated = _history_snapshot(list(ctx.history or []))
    system_prompt_obj: dict[str, Any] | None = None
    if system_prompt:
        sp_content, sp_clipped = _clip_text(system_prompt, _SYSTEM_PROMPT_SNAPSHOT_BYTES)
        system_prompt_obj = {
            "chars": len(system_prompt),
            "sha256_prefix": _sha256_prefix(system_prompt),
            "content": sp_content,
        }
        if sp_clipped:
            system_prompt_obj["truncated"] = True
    payload: dict[str, Any] = {
        "system_prompt": system_prompt_obj,
        "prompt": ctx.prompt,
        "history": history,
        "history_count": len(history),
        "model": ctx.model,
        "workspace_dir": ctx.workspace_dir,
        "kernel_session_id": ctx.session_id,
        "agent_profile_id": ctx.agent_id,
        "agent_name": getattr(ctx, "agent_name", None),
        "options": dict(getattr(ctx, "options", None) or {}),
        "use_kernel_login": bool(getattr(ctx, "use_kernel_login", False)),
        "task_card_mcp": bool(getattr(ctx, "task_card_mcp", False)),
        "network": {
            "mode": getattr(ctx, "network_mode", None),
            "proxy": getattr(ctx, "network_proxy", None),
        },
        "skills": [getattr(skill, "name", None) or getattr(skill, "slug", "") for skill in ctx.skills or []],
        "mcp_servers": [getattr(server, "name", "") for server in ctx.mcp_servers or []],
        "user_message_id": user_message_id,
        "assistant_message_id": assistant_message_id,
    }
    if metadata:
        for key, value in metadata.items():
            payload[key] = value
    if truncated:
        payload["truncated"] = True
    return payload


def _secrets_from_ctx(ctx: Any, extra_secrets: Sequence[str] = ()) -> list[str]:
    values: list[str] = []
    values.extend((getattr(ctx, "credentials", None) or {}).values())
    if getattr(ctx, "api_key", None):
        values.append(ctx.api_key)
    for server in getattr(ctx, "mcp_servers", None) or []:
        values.extend(
            mcp_secret_values(
                getattr(server, "env", None),
                getattr(server, "headers", None),
                getattr(server, "url", None),
            )
        )
    values.extend(extra_secrets)
    return list(dict.fromkeys(str(value) for value in values if value))


class TraceRecorder:
    """一次运行的轨迹采集器；``enabled`` 为假时所有方法都是空操作。"""

    def __init__(
        self,
        *,
        conversation_id: str,
        owner_id: str | None = None,
        run_id: str | None = None,
        turn_index: int = 0,
        start_seq: int = 0,
        secrets: Sequence[str] = (),
    ) -> None:
        self.conversation_id = conversation_id
        self.owner_id = owner_id
        self.run_id = run_id
        self.turn_index = turn_index
        self.enabled = True
        self._seq = int(start_seq or 0)
        self._secrets = tuple(secrets)
        self._writer = TraceWriter()
        # 运行内轻量聚合状态（仅内存，不落表）
        self._started_monotonic: float = time.monotonic()
        self._tool_starts: dict[str, tuple[str | None, float]] = {}
        self._thinking_buf: list[str] = []
        self._text_buf: list[str] = []
        self._segment_index: int = 0
        self._total_thinking_chars: int = 0
        self._total_text_chars: int = 0
        self._tool_call_count: int = 0
        self._current_step: int | None = None
        self._finished_emitted: bool = False

    @classmethod
    async def create(
        cls,
        session: Any,
        *,
        conversation_id: str,
        owner_id: str | None,
        run_id: str | None,
        turn_index: int,
        ctx: Any,
        user_message_id: str | None,
        assistant_message_id: str | None = None,
        snapshot_metadata: dict[str, Any] | None = None,
        extra_secrets: Sequence[str] = (),
    ) -> "TraceRecorder":
        """建采集器并**同步**写下本轮 ``context_snapshot``。"""
        max_seq = (
            await session.execute(
                select(func.max(TraceEvent.seq)).where(
                    TraceEvent.conversation_id == conversation_id
                )
            )
        ).scalar()
        recorder = cls(
            conversation_id=conversation_id,
            owner_id=owner_id,
            run_id=run_id,
            turn_index=turn_index,
            start_seq=max_seq or 0,
            secrets=_secrets_from_ctx(ctx, extra_secrets),
        )
        await recorder.context(
            build_context_snapshot(
                ctx,
                user_message_id,
                assistant_message_id=assistant_message_id,
                metadata=snapshot_metadata,
            )
        )
        return recorder

    async def context(self, payload: dict[str, Any]) -> None:
        await self._emit("context_snapshot", payload, immediate=True)

    async def request(
        self,
        payload: dict[str, Any],
        *,
        duration_ms: int | None = None,
        error: str | None = None,
        truncated: bool = False,
        immediate: bool = False,
    ) -> None:
        step = payload.get("step") if isinstance(payload, dict) else None
        if isinstance(step, int) and not isinstance(step, bool):
            self._current_step = step
        await self._emit(
            "request", payload, duration_ms=duration_ms, error=error, truncated=truncated, immediate=immediate
        )

    async def response(
        self,
        payload: dict[str, Any],
        *,
        duration_ms: int | None = None,
        error: str | None = None,
        truncated: bool = False,
        immediate: bool = False,
    ) -> None:
        await self._emit(
            "response", payload, duration_ms=duration_ms, error=error, truncated=truncated, immediate=immediate
        )

    @property
    def finished_emitted(self) -> bool:
        """是否已写入过 ``run_lifecycle(phase="finished")``。"""
        return self._finished_emitted

    def reset_finished(self) -> None:
        """账号池切号重试前重置终态标记，确保最终尝试中断时仍能补写兜底。"""
        self._finished_emitted = False

    async def emit_finish_fallback(
        self, status: str, detail: str | None = None
    ) -> None:
        """若本轮未收到 ``RUN_FINISHED``，补写带耗时与统计的兜底终态事件。"""
        if not self.enabled or self._finished_emitted:
            return
        await self.flush_model_output()
        total_ms = max(0, int((time.monotonic() - self._started_monotonic) * 1000))
        await self.lifecycle(
            {
                "phase": "finished",
                "status": status,
                "detail": detail,
                "fallback": True,
                "summary": {
                    "text_chars": self._total_text_chars,
                    "thinking_chars": self._total_thinking_chars,
                    "tool_call_count": self._tool_call_count,
                },
            },
            duration_ms=total_ms,
            error=detail if status == "error" and detail else None,
            immediate=False,
        )

    async def lifecycle(
        self,
        payload: dict[str, Any],
        *,
        duration_ms: int | None = None,
        error: str | None = None,
        immediate: bool = True,
    ) -> None:
        """记录运行生命周期事件（``started`` / ``finished``）。"""
        if payload.get("phase") == "finished":
            self._finished_emitted = True
        await self._emit(
            "run_lifecycle",
            payload,
            duration_ms=duration_ms,
            error=error,
            immediate=immediate,
        )

    async def usage_metric(self, kind: str, payload: dict[str, Any]) -> None:
        """记录用量与上下文窗口相关指标事件。"""
        await self._emit("usage_metrics", {"kind": kind, **payload})

    async def runtime_event(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        error: str | None = None,
    ) -> None:
        """记录运行期日志、错误、会话变更、任务卡更新与准备期告警。"""
        await self._emit("runtime_event", {"kind": kind, **payload}, error=error)

    async def flush_model_output(self) -> None:
        """把当前缓冲中的连续思考/正文增量合并成 1 条 ``model_output`` 事件。"""
        if not self.enabled or (not self._thinking_buf and not self._text_buf):
            return
        raw_thinking = "".join(self._thinking_buf)
        raw_text = "".join(self._text_buf)
        self._thinking_buf.clear()
        self._text_buf.clear()
        thinking, thinking_clipped = _clip_text(raw_thinking, _MESSAGE_ITEM_BYTES)
        text, text_clipped = _clip_text(raw_text, _MESSAGE_ITEM_BYTES)
        payload: dict[str, Any] = {
            "segment_index": self._segment_index,
            "thinking": thinking,
            "text": text,
            "thinking_chars": len(raw_thinking),
            "text_chars": len(raw_text),
        }
        self._segment_index += 1
        await self._emit(
            "model_output",
            payload,
            truncated=(thinking_clipped or text_clipped),
        )

    async def on_event(self, event: Any) -> None:
        """把规范化事件落入轨迹：流式 delta 分段聚合，工具自动追踪耗时与名称。"""
        if not self.enabled:
            return
        event_type = getattr(event, "type", None)
        payload = getattr(event, "payload", None) or {}
        if event_type is EventType.RUN_STARTED:
            await self.lifecycle(
                {"phase": "started", "run_id": payload.get("run_id") or self.run_id},
                immediate=False,
            )
        elif event_type is EventType.THINKING_DELTA:
            delta = getattr(event, "text", None) or payload.get("text") or ""
            if delta:
                self._thinking_buf.append(delta)
                self._total_thinking_chars += len(delta)
        elif event_type is EventType.MESSAGE_DELTA:
            delta = getattr(event, "text", None) or payload.get("text") or ""
            if delta:
                self._text_buf.append(delta)
                self._total_text_chars += len(delta)
        elif event_type is EventType.TOOL_CALL:
            await self.flush_model_output()
            name = getattr(event, "name", None)
            call_id = getattr(event, "call_id", None)
            self._tool_call_count += 1
            if call_id is not None:
                self._tool_starts[str(call_id)] = (name, time.monotonic())
            step = payload.get("step") if payload.get("step") is not None else self._current_step
            await self._emit(
                "tool_call",
                {
                    "name": name,
                    "call_id": call_id,
                    "input": payload.get("input") or {},
                    "step": step,
                },
            )
        elif event_type is EventType.TOOL_RESULT:
            call_id = getattr(event, "call_id", None)
            tool_name: str | None = None
            duration_ms: int | None = None
            if call_id is not None:
                started = self._tool_starts.pop(str(call_id), None)
                if started is not None:
                    tool_name, started_at = started
                    duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
            await self._emit(
                "tool_result",
                {
                    "call_id": call_id,
                    "name": tool_name,
                    "output": payload.get("output"),
                    "is_error": payload.get("is_error", False),
                },
                duration_ms=duration_ms,
            )
        elif event_type is EventType.USAGE:
            await self.usage_metric("usage", dict(payload))
        elif event_type is EventType.USAGE_RAW:
            await self.usage_metric("usage_raw", dict(payload))
        elif event_type is EventType.CONTEXT_USAGE:
            await self.usage_metric("context_usage", dict(payload))
        elif event_type is EventType.CONTEXT_WINDOW:
            await self.usage_metric("context_window", dict(payload))
        elif event_type is EventType.CONTEXT_COMPACTED:
            await self.usage_metric("context_compacted", dict(payload))
        elif event_type is EventType.SESSION:
            await self.runtime_event("session", dict(payload))
        elif event_type is EventType.LOG:
            await self.runtime_event(
                "log",
                {
                    "level": payload.get("level") or "info",
                    "message": getattr(event, "text", None) or payload.get("message") or "",
                },
            )
        elif event_type is EventType.ERROR:
            msg = getattr(event, "text", None) or payload.get("message") or "智能体返回了错误"
            await self.runtime_event(
                "error",
                {"message": msg, **{k: v for k, v in payload.items() if k != "message"}},
                error=msg,
            )
        elif event_type is EventType.RUN_FINISHED:
            await self.flush_model_output()
            total_ms = max(0, int((time.monotonic() - self._started_monotonic) * 1000))
            status = payload.get("status")
            detail = payload.get("detail")
            await self.lifecycle(
                {
                    "phase": "finished",
                    "status": status,
                    "exit_code": payload.get("exit_code"),
                    "detail": detail,
                    "summary": {
                        "text_chars": self._total_text_chars,
                        "thinking_chars": self._total_thinking_chars,
                        "tool_call_count": self._tool_call_count,
                    },
                },
                duration_ms=total_ms,
                error=str(detail) if status == "error" and detail else None,
            )

    async def flush(self) -> None:
        if not self.enabled:
            return
        await self.flush_model_output()
        await self._writer.flush()

    async def _emit(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        duration_ms: int | None = None,
        error: str | None = None,
        truncated: bool = False,
        immediate: bool = False,
    ) -> None:
        if not self.enabled:
            return
        try:
            safe_payload, redacted = sanitize(payload, secrets=self._secrets)
            if not isinstance(safe_payload, dict):
                safe_payload = {"value": safe_payload}
            if redacted:
                safe_payload["redacted_fields"] = redacted
            # ``error`` 不进 payload、单独成列，所以脱敏要在这里补一道：
            # 异常文本可能带完整 URL / 凭据，和正文一样不能原样落库。
            safe_error = scrub(error, self._secrets) if error else error
            size = _serialise(safe_payload)
            event_truncated = bool(truncated)
            if size > MAX_EVENT_BYTES:
                safe_payload = _truncate_payload(safe_payload)
                event_truncated = True
            self._seq += 1
            record = {
                "conversation_id": self.conversation_id,
                "owner_id": self.owner_id,
                "run_id": self.run_id,
                "turn_index": self.turn_index,
                "seq": self._seq,
                "type": event_type,
                "payload": safe_payload,
                "duration_ms": duration_ms,
                "error": safe_error,
                "truncated": event_truncated,
                "bytes": size,
                "created_at": utcnow(),
            }
            if immediate:
                await self._writer.write_now(record)
            else:
                await self._writer.enqueue(record)
        except Exception:  # noqa: BLE001 - 采集失败不能影响正常回复
            logger.warning("轨迹采集失败", exc_info=True)


__all__ = [
    "MAX_CONV_BYTES",
    "MAX_EVENTS_PER_CONV",
    "MAX_EVENT_BYTES",
    "MAX_PAGE_LIMIT",
    "TRACE_EVENT_TYPES",
    "RawCollector",
    "TraceRecorder",
    "TraceWriter",
    "build_context_snapshot",
    "sanitize",
]
