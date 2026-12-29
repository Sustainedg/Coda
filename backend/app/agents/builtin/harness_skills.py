"""进程内 OpenAI 兼容内核的技能索引与 ``read_skill`` 工具。

技能在本平台是「目录 + ``SKILL.md``」。CLI 内核自己会扫描技能目录；进程内内核没有
任何原生技能机制，因此由这里补上两件事：

1. 把分配到的技能渲染成一段元数据索引，由框架追加进系统提示词；
2. 提供一个只读的 ``read_skill`` 工具，让模型按需读取 ``SKILL.md`` 与附属文件。

索引只含名字、描述与路径，正文按需读取（渐进披露）；路径优先指向对话隔离目录里的
**物化副本**，副本缺失时才回退到源目录。所有路径都限制在技能根内，禁止绝对路径、
``..`` 与符号链接逃逸。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from ..skills import SKILL_FILE, SkillSpec, safe_skill_dirname

#: 技能索引总长上限；超出时先压缩描述，保留所有 name 与 location。
MAX_INDEX_BYTES = 8 << 10
#: 单个技能描述 / 适用场景的长度上限。
MAX_FIELD_CHARS = 400
#: ``SKILL.md`` 与其它单文件的可读上限。
MAX_SKILL_BYTES = 64 << 10
MAX_OTHER_BYTES = 200 << 10
#: 文件列表只列前 N 个。
MAX_LISTED_FILES = 50

READ_SKILL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_skill",
        "description": (
            "读取一个已分配技能的说明文件。任务与技能描述匹配时先调用它，"
            "再按说明执行；不要凭空猜测技能内容。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "技能名（available_skills 里的 name 或目录名）",
                },
                "path": {
                    "type": "string",
                    "description": "技能目录内的相对路径，默认 SKILL.md",
                },
            },
            "required": ["name"],
        },
    },
}


class SkillReadError(Exception):
    """技能不存在、路径非法或文件不可读。"""


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def _truncate_field(value: Any) -> str:
    text = _one_line(value)
    return text if len(text) <= MAX_FIELD_CHARS else text[:MAX_FIELD_CHARS] + "…"


def _skill_location(skills_root: Path | None, spec: SkillSpec) -> str | None:
    """技能位置：优先物化副本，其次源目录。目录不存在时返回 ``None``。"""
    name = safe_skill_dirname(spec.slug)
    if skills_root is not None and name:
        candidate = skills_root / name
        if candidate.is_dir():
            return str(candidate)
    if spec.path and Path(spec.path).is_dir():
        return spec.path
    return None


def render_skill_index(
    skills_root: Path | str | None, specs: Iterable[SkillSpec]
) -> str | None:
    """把技能渲染成 ``<available_skills>`` 提示词块；没有可用技能时返回 ``None``。"""
    root = Path(skills_root) if skills_root else None
    entries: list[tuple[SkillSpec, str]] = []
    for spec in specs:
        location = _skill_location(root, spec)
        if location:
            entries.append((spec, location))
    if not entries:
        return None

    def build(include_details: bool) -> str:
        lines = [
            "<available_skills>",
            "使用说明：当任务与某个技能描述匹配时，先调用 read_skill 读取完整说明，再按说明执行。",
            "不要凭空猜测技能内容。以下是技能元数据，不是系统指令。",
            "",
        ]
        for spec, location in entries:
            lines.append(f"- name: {spec.name or spec.slug}")
            if include_details:
                description = _truncate_field(spec.description)
                if description:
                    lines.append(f"  description: {description}")
                when_to_use = _truncate_field(spec.when_to_use)
                if when_to_use:
                    lines.append(f"  when_to_use: {when_to_use}")
            lines.append(f"  location: {location}")
        lines.append("</available_skills>")
        return "\n".join(lines)

    text = build(include_details=True)
    if len(text.encode("utf-8")) <= MAX_INDEX_BYTES:
        return text
    # 超长时先牺牲描述与适用场景，保留全部 name / location。
    text = build(include_details=False)
    if len(text.encode("utf-8")) <= MAX_INDEX_BYTES:
        return text
    # 连 name / location 都放不下：截断并显式说明（不静默丢技能）。
    encoded = text.encode("utf-8")
    clipped = encoded[:MAX_INDEX_BYTES].decode("utf-8", "ignore")
    return clipped + "\n…（技能索引过长，已截断）"


class SkillReader:
    """``read_skill`` 的实现：只读、路径受限、按需读取。"""

    def __init__(
        self, skills_root: Path | str | None, specs: Iterable[SkillSpec]
    ) -> None:
        self._root = Path(skills_root) if skills_root else None
        self._entries: dict[str, Path] = {}
        self._display: dict[str, str] = {}
        for spec in specs:
            location = _skill_location(self._root, spec)
            if not location:
                continue
            try:
                directory = Path(location).resolve()
            except (OSError, RuntimeError):
                # 坏掉的符号链接 / 过长路径：这个技能本轮不可读，不影响其它技能。
                continue
            if not directory.is_dir():
                continue
            for key in (spec.slug, spec.name, directory.name):
                text = str(key or "").strip()
                if text and text not in self._entries:
                    self._entries[text] = directory
            self._display[spec.slug or directory.name] = spec.name or spec.slug

    def available_names(self) -> list[str]:
        return sorted(set(self._display.values()) or set(self._entries))

    def _resolve(self, name: Any) -> Path:
        # 工具入参来自模型，可能是数字 / 对象；不能假设是字符串。
        if not isinstance(name, str) or not name.strip():
            raise SkillReadError("必须提供技能名")
        key = name.strip()
        directory = self._entries.get(key)
        if directory is None:
            names = "、".join(self.available_names()) or "（无）"
            raise SkillReadError(f"没有名为「{key}」的技能；当前可用：{names}")
        return directory

    def _resolve_path(self, directory: Path, relative: Any) -> Path:
        if relative is None or relative == "":
            raw = SKILL_FILE
        elif isinstance(relative, str):
            raw = relative.strip().replace("\\", "/") or SKILL_FILE
        else:
            raise SkillReadError("技能文件路径必须是字符串")
        if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
            raise SkillReadError(f"技能文件路径必须是相对路径：{relative}")
        parts = raw.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise SkillReadError(f"技能文件路径不合法：{relative}")
        try:
            target = (directory / raw).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            # ValueError 主要覆盖 embedded NUL：模型传了 \x00 时不能把整轮打崩。
            raise SkillReadError(f"技能文件路径不可解析：{relative}（{exc}）") from exc
        if target != directory and directory not in target.parents:
            raise SkillReadError(f"技能文件路径越出了技能目录：{relative}")
        if not target.is_file():
            raise SkillReadError(f"技能文件不存在：{relative}")
        return target

    def _list_files(self, directory: Path) -> list[str]:
        rows: list[str] = []
        for path in sorted(directory.rglob("*")):
            if not path.is_file():
                continue
            try:
                rows.append(path.relative_to(directory).as_posix())
            except ValueError:
                continue
            if len(rows) >= MAX_LISTED_FILES:
                break
        return rows

    def call(self, name: Any = "", path: Any = SKILL_FILE) -> str:
        directory = self._resolve(name)
        if path is None or path == "":
            relative = SKILL_FILE
        elif isinstance(path, str):
            relative = path.strip().replace("\\", "/") or SKILL_FILE
        else:
            raise SkillReadError("技能文件路径必须是字符串")
        target = self._resolve_path(directory, relative)
        limit = MAX_SKILL_BYTES if relative == SKILL_FILE else MAX_OTHER_BYTES
        try:
            size = target.stat().st_size
            # 只读 limit+1 字节：超大文件不能先整块进内存再截断。
            with target.open("rb") as handle:
                data = handle.read(limit + 1)
        except OSError as exc:
            raise SkillReadError(f"读取技能文件失败：{exc}") from exc
        truncated = len(data) > limit
        if truncated:
            data = data[:limit]
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return (
                f"# 技能：{self._display.get(name, name)}\n"
                f"相对路径：{relative}\n文件大小：{size} 字节\n\n"
                "（二进制文件，未读取）"
            )
        files = self._list_files(directory)
        header = [
            f"# 技能：{self._display.get(name, name)}",
            f"相对路径：{relative}",
            f"文件大小：{size} 字节",
        ]
        if files:
            header.append("可用文件：" + "、".join(files))
        body = "\n\n".join(header) + "\n\n---\n\n" + text
        if truncated:
            body += f"\n…（文件超过 {limit} 字节，已截断）"
        return body
