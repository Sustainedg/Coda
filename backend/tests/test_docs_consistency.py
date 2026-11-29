"""文档一致性守卫：把文档里手写的事件清单钉在代码上。

`test_architecture.py` 只校验 `EventType` 与测试内登记的集合一致；它不读 Markdown，
所以文档里的三处事件清单（architecture / ai-coding-standard / AGENTS.md）漂移时不会变红。
这里补上这段：解析三处清单，与 `agents/events.py` 的枚举逐项比对。

原则：只校验**结构稳定**的清单（事件名），不尝试解析自由文本；文档措辞仍然靠人。
"""
from __future__ import annotations

import re
from pathlib import Path

from app.agents.events import EventType

ROOT = Path(__file__).resolve().parents[2]
ARCHITECTURE = ROOT / "docs" / "架构" / "architecture.md"
CODING_STANDARD = ROOT / "docs" / "架构" / "ai-coding-standard.md"
AGENTS = ROOT / "AGENTS.md"

#: 事件名形如 `run.started` / `message.delta` / `usage.raw` / `context.compacted`；
#: 也有裸名 `usage` / `session` / `log` / `error`，所以点号部分是可选的。
_EVENT_ROW = re.compile(r"^\|\s*`([a-z_]+(?:\.[a-z_.]+)?)`\s*\|", re.MULTILINE)


def _slice(text: str, start: str, end: str) -> str:
    """截取 `start` 标题到下一个 `end` 标题之间的内容。"""
    begin = text.index(start)
    finish = text.index(end, begin + len(start))
    return text[begin:finish]


def _table_events(text: str, start: str, end: str) -> set[str]:
    return set(_EVENT_ROW.findall(_slice(text, start, end)))


def _expected() -> set[str]:
    return {member.value for member in EventType}


def _assert_events(label: str, actual: set[str]) -> None:
    expected = _expected()
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    assert actual == expected, (
        f"{label} 的事件清单与 agents/events.py 不一致："
        f"缺少 {missing or '无'}，多出 {extra or '无'}。"
        "请同步 docs/架构/architecture.md、docs/架构/ai-coding-standard.md 与 AGENTS.md。"
    )


def test_architecture_event_table_matches_code() -> None:
    """architecture.md §3 的事件表必须与 EventType 一致。"""
    events = _table_events(ARCHITECTURE.read_text(encoding="utf-8"), "## 3. 规范化事件协议", "## 4. 适配器的契约")
    assert len(events) == len(_expected()), f"architecture.md 事件表有重复行或漏行：{len(events)} 个"
    _assert_events("architecture.md §3", events)


def test_coding_standard_event_table_matches_code() -> None:
    """ai-coding-standard.md §4.1 的事件表必须与 EventType 一致。"""
    events = _table_events(
        CODING_STANDARD.read_text(encoding="utf-8"),
        "### 4.1 事件协议（唯一方言）",
        "### 4.2 ",
    )
    assert len(events) == len(_expected()), f"ai-coding-standard.md 事件表有重复行或漏行：{len(events)} 个"
    _assert_events("ai-coding-standard.md §4.1", events)


def test_agents_event_list_matches_code() -> None:
    """AGENTS.md §3.1 的枚举必须与 EventType 一致（含 `usage.raw`）。"""
    text = AGENTS.read_text(encoding="utf-8")
    start = text.index("### 3.1 规范化事件协议")
    line = next(
        row for row in text[start:].splitlines() if row.startswith("`run.started")
    )
    events = {part.strip().strip("`") for part in line.split("·") if part.strip()}
    assert len(events) == len(_expected()), f"AGENTS.md §3.1 事件清单有重复项或漏项：{len(events)} 个"
    _assert_events("AGENTS.md §3.1", events)
