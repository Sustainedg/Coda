"""智能体知识库（Basic Memory）的启用状态与项目命名。

这是**平台级智能体语义**，不是某个内核的适配器选项：换内核时记忆归属不变，
所以放在叶子层，由 `app.persona`（拼提示词）与 `runtime/agent_memory.py`
（运行时挂 MCP）共用，避免两处各推一套项目名。

两种提供方：

* ``basic_memory``（默认）：平台内置的 Basic Memory；
* ``memora``：外部 Memora 知识库，身份从 ``agent_mcp_servers`` 读取。

Basic Memory 的两种模式：

* ``shared``：所有开启共享的智能体看默认库 ``main`` + 共享库 ``agent-shared``；
* ``private``：每个智能体一个独立项目 ``agent-<id 前 8 位>``，互相看不到。

``memory_mode`` 只表示 Basic Memory 的 shared/private；切到 Memora 时保留旧值，
方便再切回来。``memory_enabled=False`` 时整个知识库不挂载，行为与升级前一致。
"""
from __future__ import annotations

from dataclasses import dataclass

from .models import AgentProfile

#: 可选模式（顺序即界面顺序）。
MEMORY_MODES = ("shared", "private")

#: 可选的知识库提供方（缺失/脏值一律按默认的 basic_memory 处理）。
MEMORY_PROVIDERS = ("basic_memory", "memora")
DEFAULT_PROVIDER = "basic_memory"

#: 界面 / 日志用的中文提供方名称。
PROVIDER_LABELS = {
    "basic_memory": "Basic Memory",
    "memora": "Memora",
}

#: 共享知识库的主项目（与既有部署里的 ``agent-shared`` 一致，升级不搬库）。
SHARED_PROJECT = "agent-shared"

#: 共享模式实际可见的项目：默认库 ``main``（现有笔记都在这里）+ 智能体共享库。
#: 复数约束依赖本部署的 basic-memory 补丁；补丁缺失时运行层会安全回落到
#: 单项目 ``agent-shared``（见 runtime/agent_memory.py）。
SHARED_PROJECTS = ("main", SHARED_PROJECT)

#: 提示词里的知识库块标题（与核心记忆 / 用户偏好同一风格）。
_NOTICE_HEADER = "【知识库】"


def memory_mode(profile: AgentProfile) -> str:
    """归一化记忆模式；脏值一律按默认的 ``shared`` 处理。"""
    value = str(getattr(profile, "memory_mode", "") or "").strip().lower()
    return value if value in MEMORY_MODES else "shared"


def memory_provider(profile: AgentProfile) -> str:
    """归一化知识库提供方；缺失或脏值一律按 ``basic_memory`` 处理。"""
    value = str(getattr(profile, "memory_provider", "") or "").strip().lower()
    return value if value in MEMORY_PROVIDERS else DEFAULT_PROVIDER


def memory_enabled(profile: AgentProfile) -> bool:
    """该智能体是否启用了平台知识库。"""
    return bool(getattr(profile, "memory_enabled", False))


def uses_basic_memory(profile: AgentProfile) -> bool:
    """是否「启用且使用 Basic Memory」（旧提供方）。

    旧项目准备、共享预热、旧回填与 ``bm_*`` 提示词都只认这一条；新提供方
    一律不触发这些旧链路。
    """
    return memory_enabled(profile) and memory_provider(profile) == "basic_memory"


def uses_memora(profile: AgentProfile) -> bool:
    """是否「启用且使用 Memora」。"""
    return memory_enabled(profile) and memory_provider(profile) == "memora"


def project_name(profile: AgentProfile) -> str:
    """该智能体可见的 Basic Memory 项目名。"""
    if memory_mode(profile) == "private":
        profile_id = str(getattr(profile, "id", "") or "").strip()
        suffix = profile_id[:8] if profile_id else "unknown"
        return f"agent-{suffix}"
    return SHARED_PROJECT


def mode_label(profile: AgentProfile) -> str:
    """给界面 / 提示词用的中文模式名。"""
    return "本智能体独立知识库" if memory_mode(profile) == "private" else "共享知识库"


def notice(profile: AgentProfile) -> str | None:
    """拼进 system prompt 的知识库说明；未启用时返回 ``None``。

    只有把「有这个知识库」明确写进提示词，智能体才会主动用 MCP 工具读写；
    光挂 MCP 服务器时，模型可能一轮都想不起来去调用。

    **只给旧提供方（Basic Memory）**：Memora 的提示词由
    :func:`turn_notice` 按本轮已确认的选择生成，避免把 ``bm_*`` 规则发给新库。
    """
    if not uses_basic_memory(profile):
        return None
    if memory_mode(profile) == "private":
        project = project_name(profile)
        detail = f"项目 `{project}`"
    else:
        # 共享模式的项目清单依赖部署补丁；提示词里只写主项目，避免补丁缺失时误导模型。
        project = SHARED_PROJECT
        detail = f"团队共享知识库，项目 `{project}`"
    return (
        f"{_NOTICE_HEADER}\n"
        f"你已启用平台记忆知识库（{mode_label(profile)}，{detail}）。\n"
        "- 只能通过 Basic Memory 的 MCP 工具访问；不要用 Glob / ls / find 在本机文件系统里找笔记。\n"
        f"- 调用工具时直接传 project=\"{project}\"，不要先调用 bm_project 查项目列表。\n"
        "- 回答涉及历史信息时先检索知识库；查资料优先 bm_search（不要一次倒出整库内容），"
        "读正文用 bm_read，浏览目录再用 bm_list，写笔记用 bm_write。\n"
        "- MCP 连接由平台在会话开始时自动完成（共享库是常驻服务）；"
        "不要主动调用 WaitForMcpServers 或先探测连接，直接调用工具。"
        "若内核自动等待，服务器名是 `basic-memory`，不是 `mcp__basic-memory__...` 工具名前缀。\n"
        "- 通常只需要 bm_search / bm_read / bm_write；需要加载 schema 时尽量一次搜齐这几个，"
        "不要逐个加载，也不必把所有工具都加载一遍。"
    )


@dataclass(frozen=True, slots=True)
class MemoryTurn:
    """本轮实际生效的知识库选择（**只有元数据，没有任何秘密**）。

    由运行层根据可信范围与已确认的分配算出；提示词生成是纯函数，不读数据库。
    """

    provider: str
    #: 服务展示名（仅用于跟踪 / 排障，不写进提示词）。
    server_name: str | None = None


def memora_notice() -> str:
    """Memora 知识库的本轮提示词（纯文本，不含身份 / 令牌 / 项目正文 / 自造工具名）。"""
    return (
        f"{_NOTICE_HEADER}\n"
        "你已启用平台知识库（Memora 外部知识库）。\n"
        "- 只能通过已挂载的 Memora MCP 工具访问；不要用 Glob / ls / find 在本机文件系统里找笔记。\n"
        "- 先调用 list_projects 获取当前身份可见的项目，再以返回的 project_id 调用 search_notes 检索、"
        "read_note 读正文、create_note 写新笔记。\n"
        "- 默认只在你的私有项目里读写；需要写入共享项目时，必须由用户明确指出目标项目，"
        "且该项目授予 write 或 delete 权限。\n"
        "- 更新笔记前先读取并保存它的 sha256，写入时使用 expected_sha256 做冲突校验；"
        "发生冲突时重新读取最新内容后再决定，不要直接覆盖。\n"
        "- 权限不足时如实报告，不要改走其他项目或其他途径；不要编造工具名或项目 ID，"
        "以工具返回的实际结果为准。"
    )


def turn_notice(profile: AgentProfile | None, turn: MemoryTurn | None) -> str | None:
    """按本轮已确认的知识库选择生成提示词（纯函数，不读数据库）。

    * 没选（``turn is None``）或未启用：返回 ``None``（显式不追加）；
    * ``basic_memory``：只沿用旧的 ``bm_*`` 提示词；
    * ``memora``：生成 Memora 专用提示词。
    """
    if profile is None or turn is None:
        return None
    if turn.provider == "memora":
        return memora_notice() if uses_memora(profile) else None
    if turn.provider == "basic_memory":
        return notice(profile)
    return None


__all__ = [
    "MEMORY_MODES",
    "MEMORY_PROVIDERS",
    "DEFAULT_PROVIDER",
    "PROVIDER_LABELS",
    "MemoryTurn",
    "SHARED_PROJECT",
    "SHARED_PROJECTS",
    "memora_notice",
    "memory_enabled",
    "memory_mode",
    "memory_provider",
    "mode_label",
    "notice",
    "project_name",
    "turn_notice",
    "uses_basic_memory",
    "uses_memora",
]
