"""内核隔离配置目录：技能与 MCP 共用同一个「家」。

「严格仅分配」的前提是把内核指向一个平台自己维护的配置目录：里面只放分配到的技能与
MCP 服务器声明，内核读不到本机个人配置里的那一份。目录按「对话」切分，放在数据目录里
（``<data>/agent-homes/<对话 id>/<home_name>``）—— 内核自己的会话记录也写在这里，
每次运行都换目录会让多轮对话断掉。

本模块只做「目录怎么算、怎么建、怎么提示」这三件事；「哪个内核的家叫什么名字」仍然是
适配器的知识（``SkillMount.home_name`` / ``McpMount.home_name``）。
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path

from ..agents.base import AgentContext
from ..settings import get_settings

logger = logging.getLogger(__name__)

#: 隔离目录重建导致旧会话物理失效时的持久标记。放在作用域目录（对话 / 协作运行）下，
#: 独立于内核家目录名：即使本轮数据库清除被取消或失败，下次准备也能识别并重试。
SESSION_INVALIDATION_FILE = ".coda-session-invalidated.json"


def scope_home_root(scope_id: str) -> Path:
    """某个作用域（对话 id 或协作运行 id）的隔离目录根。"""
    return get_settings().agent_homes_root / scope_id


def home_for(scope_id: str, home_name: str) -> Path:
    """某个作用域（对话 id 或协作运行 id）下一次运行的内核隔离目录。"""
    return scope_home_root(scope_id) / home_name


def _invalidation_marker(directory: Path) -> Path:
    return directory / SESSION_INVALIDATION_FILE


def _read_invalidated_ids(directory: Path) -> set[str]:
    path = _invalidation_marker(directory)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, TypeError):
        logger.warning("读取会话失效标记失败，按无标记继续：%s", path)
        return set()
    values = raw.get("session_ids") if isinstance(raw, dict) else None
    if not isinstance(values, list):
        return set()
    return {item for item in values if isinstance(item, str) and item}


def _write_invalidated_ids(directory: Path, values: set[str]) -> None:
    path = _invalidation_marker(directory)
    if not values:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("清除会话失效标记失败：%s", path, exc_info=True)
        return
    try:
        directory.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
        tmp.write_text(
            json.dumps({"session_ids": sorted(values)}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError:
        logger.warning("写入会话失效标记失败：%s", path, exc_info=True)


def pending_invalidated_sessions(directory: Path) -> set[str]:
    """作用域目录里尚未完成数据库清除的旧会话 id 集合。"""
    return _read_invalidated_ids(directory)


def record_session_invalidation(directory: Path, session_id: str) -> None:
    """记录「该旧会话已因隔离目录新建/重建而物理失效」。"""
    if not session_id:
        return
    values = _read_invalidated_ids(directory)
    if session_id in values:
        return
    values.add(session_id)
    _write_invalidated_ids(directory, values)


def forget_session_invalidation(directory: Path, session_id: str) -> None:
    """数据库里的旧会话值已经清除后，移除对应持久标记（幂等）。"""
    if not session_id:
        return
    values = _read_invalidated_ids(directory)
    if session_id not in values:
        return
    values.discard(session_id)
    _write_invalidated_ids(directory, values)


def ensure_home(home: Path) -> list[str]:
    """建出隔离目录并收紧权限；返回面向用户的告警（失败不抛错）。"""
    try:
        home.mkdir(parents=True, exist_ok=True)
        os.chmod(home, 0o700)
    except OSError as exc:
        return [f"无法创建内核隔离目录 {home}：{exc}"]
    return []


def note_fresh_home(ctx: AgentContext, *, first_run: bool) -> list[str]:
    """隔离目录是刚建的时候，续接旧会话必然失败：改成本轮新会话并明确告知用户。

    同时把「这次是隔离目录重建导致的失效」明确记在 ``ctx.session_invalidated``，
    由对话编排层持久化处理（R4c / R4d）；判断依据是「准备前持久化的主场会话 ID」
    （``ctx.persisted_session_id``），而不是本轮 ``ctx.session_id`` 是否为空：
    重生成 / 重置可能已主动要求新会话，但新建隔离目录仍会让旧持久化会话物理失效，
    不能因为本轮已主动置空就漏记。一次性召唤 / 协作运行不填该字段，不会外溢。

    失效标记先同步落盘到作用域目录：即使随后数据库清除被取消或失败，下次准备
    仍能识别出旧会话已失效并重试清除。
    """
    previous = ctx.persisted_session_id
    if not first_run or not previous:
        return []
    ctx.session_id = None
    ctx.session_invalidated = True
    if ctx.home_dir:
        record_session_invalidation(Path(ctx.home_dir).parent, previous)
    return [
        "内核隔离目录里还没有这条对话的历史会话，本轮已改为新会话"
        "（旧会话记录仍在原配置目录中，如需保留请到「对话」页操作）"
    ]


def safe_relative(relative: str) -> Path | None:
    """把「相对路径」限制成不会越出目录的安全路径；不合法时返回 ``None``。"""
    candidate = Path(relative)
    if candidate.is_absolute() or not candidate.parts:
        return None
    if any(part in {"", ".", ".."} for part in candidate.parts):
        return None
    return candidate
