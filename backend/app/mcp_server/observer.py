"""统一多视图观测投影层：Live（ActiveRun）⇄ Persisted（Message.parts）透明对齐。

所有观测工具、MCP Resources 与 SSE 推送都复用本模块，绝不各写一套投影逻辑。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from ..credentials import scrub
from . import bridge
from .bridge import RunSource

#: 允许外部 AI 筛选的 6 个观测通道。
OBSERVE_CHANNELS = ("output", "thinking", "tools", "logs", "errors", "task_card")


@dataclass(slots=True)
class ObservedEntry:
    """时间线上的一条统一观测记录（内存态与落库态投影结果一致）。"""

    cursor: int = 0
    channel: str = "output"
    kind: str = "text"
    ts: str | None = None
    summary: str = ""
    text: str | None = None
    level: str | None = None
    call_id: str | None = None
    tool_name: str | None = None
    tool_input: Any = None
    tool_output: str | None = None
    is_error: bool = False
    duration_ms: int | None = None
    in_progress: bool = False


@dataclass(slots=True)
class ToolCallView:
    """按 call_id 配对后的结构化工具执行记录。"""

    index: int
    call_id: str
    name: str
    status: str
    started_at: str | None
    finished_at: str | None
    duration_ms: int | None
    input_data: Any
    output_text: str | None
    output_bytes: int
    is_error: bool


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _short(value: Any, limit: int = 200) -> str:
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            text = str(value)
    flat = " ".join(text.split())
    if len(flat) > limit:
        return flat[: limit - 1] + "…"
    return flat


def _duration_ms(started: str | None, finished: str | None) -> int | None:
    start = _parse_iso(started)
    end = _parse_iso(finished)
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds() * 1000))


def _scrub_text(text: str | None, secrets: Iterable[str]) -> str:
    return scrub(text or "", secrets) or ""


def _entries_from_parts(
    parts: Sequence[dict[str, Any]] | None,
    *,
    fallback_content: str | None = None,
    fallback_error: str | None = None,
    secrets: Iterable[str] = (),
) -> list[ObservedEntry]:
    entries: list[ObservedEntry] = []
    call_names: dict[str, str] = {}
    for part in parts or []:
        if not isinstance(part, dict):
            continue
        kind = str(part.get("kind") or "")
        ts = part.get("ts")
        if kind == "text":
            text = _scrub_text(part.get("text"), secrets)
            if not text:
                continue
            entries.append(
                ObservedEntry(
                    channel="output",
                    kind="text",
                    ts=ts,
                    text=text,
                    summary=_short(text),
                )
            )
        elif kind == "thinking":
            text = _scrub_text(part.get("text"), secrets)
            if not text:
                continue
            entries.append(
                ObservedEntry(
                    channel="thinking",
                    kind="thinking",
                    ts=ts,
                    text=text,
                    summary=_short(text),
                )
            )
        elif kind == "tool_call":
            call_id = part.get("id") or part.get("call_id")
            name = str(part.get("name") or "工具")
            if call_id:
                call_names[str(call_id)] = name
            tool_input = part.get("input")
            if tool_input is None:
                tool_input = {
                    key: value
                    for key, value in part.items()
                    if key not in ("kind", "id", "name", "ts")
                }
            entries.append(
                ObservedEntry(
                    channel="tools",
                    kind="tool_call",
                    ts=ts,
                    call_id=str(call_id) if call_id else None,
                    tool_name=name,
                    tool_input=tool_input,
                    summary=_short(f"{name}({_short(tool_input, 120)})"),
                )
            )
        elif kind == "tool_result":
            call_id = part.get("id") or part.get("call_id")
            output = part.get("output")
            is_error = bool(part.get("is_error"))
            duration_ms = part.get("duration_ms")
            name = call_names.get(str(call_id)) if call_id else None
            output_text = _scrub_text(
                output if isinstance(output, str) else ("" if output is None else str(output)),
                secrets,
            )
            entries.append(
                ObservedEntry(
                    channel="tools",
                    kind="tool_result",
                    ts=ts,
                    call_id=str(call_id) if call_id else None,
                    tool_name=name,
                    tool_output=output_text,
                    is_error=is_error,
                    duration_ms=int(duration_ms) if isinstance(duration_ms, (int, float)) else None,
                    summary=_short(
                        f"工具 {name or call_id or ''} {'失败' if is_error else '返回'}"
                        f"：{output_text}"
                    ),
                )
            )
        elif kind == "log":
            text = _scrub_text(part.get("text"), secrets)
            level = str(part.get("level") or "info")
            if level.lower() in ("command", "debug"):
                continue
            entries.append(
                ObservedEntry(
                    channel="logs",
                    kind="log",
                    ts=ts,
                    level=level,
                    text=text,
                    summary=_short(text),
                )
            )
        elif kind == "error":
            text = _scrub_text(part.get("text"), secrets)
            entries.append(
                ObservedEntry(
                    channel="errors",
                    kind="error",
                    ts=ts,
                    text=text,
                    is_error=True,
                    summary=_short(text),
                )
            )
    if not entries and fallback_content:
        text = _scrub_text(fallback_content, secrets)
        entries.append(
            ObservedEntry(channel="output", kind="text", text=text, summary=_short(text))
        )
    if fallback_error and not any(entry.kind == "error" for entry in entries):
        text = _scrub_text(fallback_error, secrets)
        entries.append(
            ObservedEntry(
                channel="errors",
                kind="error",
                text=text,
                is_error=True,
                summary=_short(text),
            )
        )
    for index, entry in enumerate(entries, start=1):
        entry.cursor = index
    return entries


def _card_title(card: Any) -> str:
    if isinstance(card, dict):
        title = card.get("title") or "未命名"
        items = card.get("items") or []
        if isinstance(items, list):
            done = sum(
                1
                for item in items
                if isinstance(item, dict)
                and (item.get("status") == "completed" or item.get("done"))
            )
            return f"{title}（{done}/{len(items)}）"
        return str(title)
    return "未命名"


def _entries_from_live(source: RunSource) -> list[ObservedEntry]:
    run = source.active_run
    if run is None:
        return []
    events = list(getattr(run, "events", []) or [])
    times = list(getattr(run, "event_times", []) or [])
    secrets = getattr(run, "secrets", []) or []
    entries: list[ObservedEntry] = []
    call_names: dict[str, str] = {}
    call_started: dict[str, str] = {}

    def ts_at(index: int) -> str | None:
        if index < len(times):
            return _iso(times[index])
        return None

    for index, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        ts = ts_at(index)
        if event_type == "message.delta" and event.get("text"):
            text = _scrub_text(str(event["text"]), secrets)
            if entries and entries[-1].kind == "text":
                entries[-1].text = (entries[-1].text or "") + text
                entries[-1].summary = _short(entries[-1].text)
            else:
                entries.append(
                    ObservedEntry(
                        channel="output",
                        kind="text",
                        ts=ts,
                        text=text,
                        summary=_short(text),
                    )
                )
        elif event_type == "thinking.delta" and event.get("text"):
            text = _scrub_text(str(event["text"]), secrets)
            if entries and entries[-1].kind == "thinking":
                entries[-1].text = (entries[-1].text or "") + text
                entries[-1].summary = _short(entries[-1].text)
            else:
                entries.append(
                    ObservedEntry(
                        channel="thinking",
                        kind="thinking",
                        ts=ts,
                        text=text,
                        summary=_short(text),
                    )
                )
        elif event_type == "tool.call":
            call_id = event.get("call_id")
            name = str(event.get("name") or "工具")
            if call_id:
                call_names[str(call_id)] = name
                if ts:
                    call_started[str(call_id)] = ts
            tool_input = (event.get("payload") or {}).get("input")
            entries.append(
                ObservedEntry(
                    channel="tools",
                    kind="tool_call",
                    ts=ts,
                    call_id=str(call_id) if call_id else None,
                    tool_name=name,
                    tool_input=tool_input,
                    summary=_short(f"{name}({_short(tool_input, 120)})"),
                )
            )
        elif event_type == "tool.result":
            call_id = event.get("call_id")
            payload = event.get("payload") or {}
            output = payload.get("output")
            is_error = bool(payload.get("is_error"))
            output_text = _scrub_text(
                output if isinstance(output, str) else ("" if output is None else str(output)),
                secrets,
            )
            name = call_names.get(str(call_id)) if call_id else None
            started = call_started.get(str(call_id)) if call_id else None
            duration = _duration_ms(started, ts)
            entries.append(
                ObservedEntry(
                    channel="tools",
                    kind="tool_result",
                    ts=ts,
                    call_id=str(call_id) if call_id else None,
                    tool_name=name,
                    tool_output=output_text,
                    is_error=is_error,
                    duration_ms=duration,
                    summary=_short(
                        f"工具 {name or call_id or ''} {'失败' if is_error else '返回'}"
                        f"：{output_text}"
                    ),
                )
            )
        elif event_type == "log":
            payload = event.get("payload") or {}
            level = str(payload.get("level") or "info")
            if level.lower() in ("command", "debug"):
                continue
            text = _scrub_text(str(event.get("text") or ""), secrets)
            entries.append(
                ObservedEntry(
                    channel="logs",
                    kind="log",
                    ts=ts,
                    level=level,
                    text=text,
                    summary=_short(text),
                )
            )
        elif event_type == "error":
            payload = event.get("payload") or {}
            text = _scrub_text(
                str(event.get("text") or payload.get("message") or "智能体返回了错误"),
                secrets,
            )
            entries.append(
                ObservedEntry(
                    channel="errors",
                    kind="error",
                    ts=ts,
                    text=text,
                    is_error=True,
                    summary=_short(text),
                )
            )
    cleaned: list[ObservedEntry] = []
    for entry in entries:
        if entry.kind == "text" and entry.text:
            entry.text = bridge.strip_task_card_text(entry.text)
            if not entry.text:
                continue
            entry.summary = _short(entry.text)
        cleaned.append(entry)
    entries = cleaned
    if not getattr(run, "ended", False) and entries and entries[-1].kind in ("text", "thinking"):
        entries[-1].in_progress = True
    for index, entry in enumerate(entries, start=1):
        entry.cursor = index
    return entries


def project_entries(source: RunSource) -> list[ObservedEntry]:
    """把一次运行投影成统一观测条目（内存态 / 落库态共用同一套结构）。"""
    if source.mode == "live" and source.active_run is not None:
        return _entries_from_live(source)
    message = source.message
    parts = message.parts if message is not None else []
    return _entries_from_parts(
        parts,
        fallback_content=message.content if message is not None else None,
        fallback_error=message.error if message is not None else None,
        secrets=(source.active_run.secrets if source.active_run is not None else ()),
    )


def project_parts(
    parts: Sequence[dict[str, Any]] | None,
    fallback_content: str | None = None,
    fallback_error: str | None = None,
) -> list[ObservedEntry]:
    """协作步骤复用同一份 parts 投影与配对逻辑。"""
    return _entries_from_parts(
        parts,
        fallback_content=fallback_content,
        fallback_error=fallback_error,
    )


def entry_matches_channels(entry: ObservedEntry, channels: Iterable[str]) -> bool:
    wanted = set(channels)
    if entry.channel in wanted:
        return True
    if entry.is_error and "errors" in wanted:
        return True
    if entry.channel == "logs" and entry.level in ("error", "err") and "errors" in wanted:
        return True
    return False


def filter_entries(
    entries: Sequence[ObservedEntry],
    *,
    channels: Iterable[str] | None = None,
    only_errors: bool = False,
) -> list[ObservedEntry]:
    out: list[ObservedEntry] = []
    for entry in entries:
        if channels is not None and not entry_matches_channels(entry, channels):
            continue
        if only_errors and not (
            entry.is_error
            or entry.channel == "errors"
            or (entry.channel == "logs" and entry.level in ("error", "err"))
        ):
            continue
        out.append(entry)
    return out


def run_status(source: RunSource) -> str:
    if source.mode == "live" and source.active_run is not None:
        run = source.active_run
        if getattr(run, "finished", False) or getattr(run, "ended", False):
            raw = str(getattr(run, "status", "") or "").lower()
            if raw in ("error",):
                return "error"
            if raw in ("cancelled", "canceled", "interrupted"):
                return "cancelled"
            return "complete"
        return "running"
    message = source.message
    if message is None:
        return "running"
    status = str(message.status or "").lower()
    if status in ("streaming", "running"):
        return "running"
    if status == "error":
        return "error"
    if status in ("interrupted", "cancelled", "canceled"):
        return "cancelled"
    return "complete"


def _usage_view(message: Any) -> dict[str, Any]:
    if message is None or not getattr(message, "usage", None):
        return {}
    raw = message.usage or {}
    view: dict[str, Any] = {}
    for key, aliases in (
        ("input_tokens", ("input_tokens", "input", "prompt_tokens")),
        ("output_tokens", ("output_tokens", "output", "completion_tokens")),
    ):
        for alias in aliases:
            value = raw.get(alias)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                view[key] = int(value)
                break
    return view or raw


def _elapsed_seconds(source: RunSource, entries: Sequence[ObservedEntry]) -> float:
    if source.mode == "live" and source.active_run is not None:
        return round(max(0.0, time.time() - float(source.active_run.started_at)), 1)
    stamps = [entry.ts for entry in entries if entry.ts]
    if len(stamps) >= 2:
        first = _parse_iso(stamps[0])
        last = _parse_iso(stamps[-1])
        if first is not None and last is not None:
            return round(max(0.0, (last - first).total_seconds()), 1)
    return 0.0


def project_tool_calls(
    entries: Sequence[ObservedEntry],
    status: str,
) -> list[ToolCallView]:
    """按顺序扫描条目，把 tool_call 与 tool_result 配对成结构化审计记录。"""
    views: list[ToolCallView] = []
    by_id: dict[str, ToolCallView] = {}
    for entry in entries:
        if entry.kind == "tool_call":
            call_id = entry.call_id or f"auto-{entry.cursor}"
            view = ToolCallView(
                index=len(views) + 1,
                call_id=call_id,
                name=entry.tool_name or "工具",
                status="running",
                started_at=entry.ts,
                finished_at=None,
                duration_ms=None,
                input_data=entry.tool_input,
                output_text=None,
                output_bytes=0,
                is_error=False,
            )
            views.append(view)
            by_id[call_id] = view
        elif entry.kind == "tool_result":
            call_id = entry.call_id or f"auto-{entry.cursor}"
            view = by_id.get(call_id)
            if view is None:
                view = ToolCallView(
                    index=len(views) + 1,
                    call_id=call_id,
                    name=entry.tool_name or "工具",
                    status="running",
                    started_at=None,
                    finished_at=None,
                    duration_ms=None,
                    input_data=None,
                    output_text=None,
                    output_bytes=0,
                    is_error=False,
                )
                views.append(view)
                by_id[call_id] = view
            output = entry.tool_output or ""
            view.output_text = output
            view.output_bytes = len(output.encode("utf-8"))
            view.is_error = bool(entry.is_error)
            view.status = "error" if view.is_error else "ok"
            view.finished_at = entry.ts
            view.duration_ms = entry.duration_ms or _duration_ms(
                view.started_at, view.finished_at
            )
            if not view.name and entry.tool_name:
                view.name = entry.tool_name
    if status not in ("running", "cancelling"):
        for view in views:
            if view.status == "running":
                view.status = "error"
                view.is_error = True
                view.output_text = "（运行中断，未收到工具返回）"
                view.output_bytes = len(view.output_text.encode("utf-8"))
    return views


def _summary_task_card(card: dict[str, Any] | None) -> dict[str, Any] | None:
    if not card:
        return None
    items = card.get("items") or []
    if not isinstance(items, list):
        items = []
    completed = sum(
        1
        for item in items
        if isinstance(item, dict)
        and (item.get("status") == "completed" or item.get("done"))
    )
    return {
        "title": card.get("title") or "",
        "version": card.get("version"),
        "completed": completed,
        "total": len(items),
        "items": items,
    }


def build_summary(source: RunSource) -> dict[str, Any]:
    """视图 1：轻量仪表盘摘要。"""
    entries = project_entries(source)
    status = run_status(source)
    tools = project_tool_calls(entries, status)
    profile = source.profile
    now = time.time()
    active_view = next((view for view in reversed(tools) if view.status == "running"), None)
    active_tool = None
    if active_view is not None:
        started = _parse_iso(active_view.started_at)
        elapsed_tool = (
            round(max(0.0, now - started.timestamp()), 1) if started is not None else 0.0
        )
        active_tool = {
            "call_id": active_view.call_id,
            "name": active_view.name,
            "elapsed_seconds": elapsed_tool,
        }
    output_chars = sum(
        len(entry.text or "") for entry in entries if entry.channel == "output"
    )
    thinking_chars = sum(
        len(entry.text or "") for entry in entries if entry.channel == "thinking"
    )
    warnings_count = sum(
        1
        for entry in entries
        if entry.channel == "logs" and entry.level in ("warn", "warning")
    )
    errors_count = sum(
        1
        for entry in entries
        if entry.channel == "errors"
        or (entry.kind == "tool_result" and entry.is_error)
        or (entry.channel == "logs" and entry.level in ("error", "err"))
    )
    last_error = None
    for entry in reversed(entries):
        if (
            entry.channel == "errors"
            or (entry.kind == "tool_result" and entry.is_error)
            or (entry.channel == "logs" and entry.level in ("error", "err"))
        ):
            last_error = entry.text or entry.tool_output or entry.summary
            break
    reply_tail = ""
    for entry in reversed(entries):
        if entry.channel == "output" and entry.kind == "text":
            reply_tail = (entry.text or "")[-800:]
            break
    if not reply_tail and source.message is not None:
        reply_tail = (source.message.content or "")[-800:]
    elapsed = _elapsed_seconds(source, entries)
    if status == "running":
        if source.active_run is not None and source.active_run.cancel_event.is_set():
            phase = "正在取消"
        elif active_tool is not None:
            phase = (
                f"正在执行工具 {active_tool['name']}"
                f"（已耗时 {active_tool['elapsed_seconds']}s）"
            )
        elif entries and entries[-1].kind == "thinking":
            phase = "正在思考"
        elif entries and entries[-1].kind == "text":
            phase = "正在生成回复"
        else:
            phase = "正在运行"
    else:
        phase = {
            "complete": "已完成",
            "error": "运行出错",
            "cancelled": "已取消",
        }.get(status, status)
    return {
        "run_id": source.run_id,
        "conversation_id": source.conversation.id,
        "agent": (
            {
                "id": profile.id,
                "name": profile.name,
                "type_id": profile.type_id,
            }
            if profile is not None
            else None
        ),
        "source_mode": source.mode,
        "status": status,
        "elapsed_seconds": elapsed,
        "current_phase": phase,
        "active_tool": active_tool,
        "stats": {
            "entries_total": len(entries),
            "output_chars": output_chars,
            "thinking_chars": thinking_chars,
            "tool_calls_total": len(tools),
            "tool_calls_failed": sum(
                1 for view in tools if view.is_error or view.status == "error"
            ),
            "warnings_count": warnings_count,
            "errors_count": errors_count,
        },
        "task_card": _summary_task_card(source.task_card),
        "recent_activity": [
            {
                "cursor": entry.cursor,
                "channel": entry.channel,
                "summary": entry.summary,
            }
            for entry in entries[-5:]
        ],
        "last_error": last_error,
        "reply_tail": reply_tail,
        "usage": _usage_view(source.message),
    }


def _entry_public(entry: ObservedEntry, detail: str, limit: int) -> dict[str, Any]:
    text_limit = 4000 if detail == "full" else 300
    item: dict[str, Any] = {
        "cursor": entry.cursor,
        "channel": entry.channel,
        "kind": entry.kind,
        "ts": entry.ts,
        "summary": entry.summary,
    }
    if entry.level is not None:
        item["level"] = entry.level
    if entry.call_id is not None:
        item["call_id"] = entry.call_id
    if entry.tool_name is not None:
        item["tool_name"] = entry.tool_name
    if entry.is_error:
        item["is_error"] = True
    if entry.duration_ms is not None:
        item["duration_ms"] = entry.duration_ms
    if entry.in_progress:
        item["in_progress"] = True
    if entry.text is not None:
        text = entry.text
        if len(text) > text_limit:
            item["text"] = text[:text_limit]
            item["truncated"] = True
        else:
            item["text"] = text
    if entry.kind in ("tool_call", "tool_result"):
        if entry.tool_input is not None and detail == "full":
            raw_input = json.dumps(entry.tool_input, ensure_ascii=False, default=str)
            item["tool_input"] = (
                entry.tool_input
                if len(raw_input) <= text_limit
                else {"truncated": True, "preview": raw_input[:text_limit]}
            )
        if entry.tool_output is not None:
            output = entry.tool_output
            if len(output) > text_limit:
                item["tool_output"] = output[:text_limit]
                item["truncated"] = True
            else:
                item["tool_output"] = output
    return item


def entry_public(entry: ObservedEntry, detail: str = "full") -> dict[str, Any]:
    """把单条观测记录转成对外 JSON 结构（协作步骤明细等复用）。"""
    return _entry_public(entry, detail, 0)


def read_log_page(
    source: RunSource,
    *,
    channels: Sequence[str],
    after_cursor: int = 0,
    limit: int = 30,
    detail: str = "compact",
) -> dict[str, Any]:
    """视图 2：通道化增量日志流（游标与运行态 / 落库态对齐）。"""
    entries = project_entries(source)
    status = run_status(source)
    live_tail_entry: ObservedEntry | None = None
    if (
        source.mode == "live"
        and entries
        and entries[-1].in_progress
        and entries[-1].cursor > after_cursor
        and entry_matches_channels(entries[-1], channels)
    ):
        live_tail_entry = entries[-1]
    candidates = [
        entry
        for entry in entries
        if entry.cursor > after_cursor
        and entry_matches_channels(entry, channels)
        and entry is not live_tail_entry
    ]
    has_more = len(candidates) > limit
    page = candidates[:limit]
    next_cursor = page[-1].cursor if page else after_cursor
    live_tail = None
    if live_tail_entry is not None:
        text = live_tail_entry.text or ""
        live_tail = {
            "channel": live_tail_entry.channel,
            "chars": len(text),
            "preview": text[-500:],
        }
    return {
        "run_id": source.run_id,
        "source_mode": source.mode,
        "run_status": status,
        "entries": [_entry_public(entry, detail, 0) for entry in page],
        "next_cursor": next_cursor,
        "has_more": has_more,
        "live_tail": live_tail,
    }


def list_tool_calls(
    source: RunSource,
    *,
    only_errors: bool = False,
    tool_name: str | None = None,
    status_filter: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    entries = project_entries(source)
    status = run_status(source)
    views = project_tool_calls(entries, status)
    failed_total = sum(1 for view in views if view.is_error or view.status == "error")
    filtered = views
    if only_errors:
        filtered = [view for view in filtered if view.is_error or view.status == "error"]
    if tool_name:
        needle = tool_name.lower()
        filtered = [
            view
            for view in filtered
            if view.name.lower() == needle or needle in view.name.lower()
        ]
    if status_filter:
        filtered = [view for view in filtered if view.status == status_filter]
    page = filtered[offset : offset + limit]
    return {
        "run_id": source.run_id,
        "total": len(filtered),
        "failed_total": failed_total,
        "items": [
            {
                "index": view.index,
                "call_id": view.call_id,
                "name": view.name,
                "status": view.status,
                "started_at": view.started_at,
                "duration_ms": view.duration_ms,
                "is_error": view.is_error,
                "input_preview": _short(view.input_data, 200),
                "output_preview": _short(view.output_text or "", 200),
                "output_bytes": view.output_bytes,
            }
            for view in page
        ],
    }


def get_tool_call_chunk(
    source: RunSource,
    *,
    call_id: str,
    offset: int = 0,
    limit: int = 8000,
    include_input: bool = True,
) -> dict[str, Any] | None:
    entries = project_entries(source)
    status = run_status(source)
    views = project_tool_calls(entries, status)
    view = next((item for item in views if item.call_id == call_id), None)
    if view is None:
        return None
    output = view.output_text or ""
    start = max(0, offset)
    chunk = output[start : start + max(1, limit)]
    result: dict[str, Any] = {
        "run_id": source.run_id,
        "call_id": view.call_id,
        "name": view.name,
        "status": view.status,
        "is_error": view.is_error,
        "started_at": view.started_at,
        "finished_at": view.finished_at,
        "duration_ms": view.duration_ms,
        "output_chunk": chunk,
        "offset": start,
        "returned_chars": len(chunk),
        "total_chars": len(output),
        "has_more": start + len(chunk) < len(output),
    }
    if include_input:
        result["input"] = view.input_data
    return result


def reply_text(source: RunSource) -> str:
    """取本轮最终正文（优先投影出的输出段，避免运行态消息正文尚未回填）。"""
    entries = project_entries(source)
    output = "".join(
        entry.text or ""
        for entry in entries
        if entry.channel == "output" and entry.kind == "text"
    )
    if output:
        return output
    if source.message is not None:
        return source.message.content or ""
    return ""


__all__ = [
    "OBSERVE_CHANNELS",
    "ObservedEntry",
    "ToolCallView",
    "build_summary",
    "entry_public",
    "entry_matches_channels",
    "filter_entries",
    "get_tool_call_chunk",
    "list_tool_calls",
    "project_entries",
    "project_parts",
    "project_tool_calls",
    "read_log_page",
    "reply_text",
    "run_status",
]
