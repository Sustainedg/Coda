"""人格拼装：核心记忆 + 用户偏好 + 知识库说明 + 人格 + 凭据说明，全平台只此一份。

对话域（``runtime/service.py``）、协作域（``collab/execution.py``）与上下文估算
（``api/conversations.py`` / ``api/system.py``）都调这里的 :func:`compose_system_prompt`，
免得六处各拼一套后悄悄漂移——「网页有记忆、协作没记忆」或「面板 token 是假数」
都是拼装点分叉的结果（见 docs/说明/agent-core-memory.md）。

为什么在框架层而不是适配器：记忆拼进 ``AgentContext.system_prompt`` 后，走现有能力
声明机制即可——原生 system prompt 内核随每轮重传，非原生的由 ``transcript_prompt``
折进正文，任何适配器零改动。
"""
from __future__ import annotations

from .credentials import with_notice
from .knowledge_base import notice as knowledge_base_notice
from .models import AgentProfile

#: 记忆字段的软上限（每字段）：超限**不拦截保存**，只在保存接口打一条警告
#: （本模块保持纯函数、静默——估算点被前端定时轮询，在这里打日志会刷屏）。
#: 记忆每轮都占上下文且不参与压缩折叠，写得越长、历史可用的窗口越小，故设个提醒线。
MAX_MEMORY_CHARS = 4000

#: 注入块的开头：与压缩摘要的 ``SUMMARY_HEADER``（runtime/context.py）同一风格，
#: 模型好分辨「这是记忆」与「这是被折叠的早期对话」。
_MEMORY_HEADER = "【核心记忆】"
_PREFERENCES_HEADER = "【用户偏好】"

#: 知识库提示的「未提供」哨兵：区分「按默认计算（只沿用旧库提示）」与
#: 「显式不追加（本轮排除 / 辅助调用 / 新提供方未选择）」。
_KB_DEFAULT = object()


def compose_system_prompt(
    profile: AgentProfile | None,
    credentials: dict[str, str] | None,
    *,
    knowledge_notice: str | None | object = _KB_DEFAULT,
) -> str | None:
    """按「核心记忆 → 用户偏好 → 知识库 → 人格 → 凭据说明」的顺序拼出完整 system prompt。

    * 空字段整块省略；全空且无凭据时返回 ``None``（与旧 ``with_notice`` 的空语义一致，
      保证无记忆智能体的产物与替换前逐字节相同）；
    * ``profile=None`` 直接返回 ``None``：估算点的对话可能已换绑智能体，调用方现状
      就是 ``profile.system_prompt if profile else None`` 的容忍写法，这里同款；
    * ``credentials=None`` 时跳过凭据块（两个估算点现状就不带凭据块，保持原精度）；
    * ``knowledge_notice`` 缺省（哨兵）时按旧口径只取 Basic Memory 提示；显式传入
      ``None`` 表示本轮明确不追加知识库提示，传入字符串则原样使用（由
      :mod:`app.knowledge_base` 按本轮已确认的选择生成）；
    * 凭据块复用 :func:`credentials.with_notice`，不重写凭据逻辑。
    """
    if profile is None:
        return None
    blocks: list[str] = []
    core = (profile.core_memory or "").strip()
    preferences = (profile.user_preferences or "").strip()
    if core:
        blocks.append(f"{_MEMORY_HEADER}\n{core}")
    if preferences:
        blocks.append(f"{_PREFERENCES_HEADER}\n{preferences}")
    # 知识库启用时明确告诉模型「有这个系统、该用工具读写」；未启用时整块省略。
    if knowledge_notice is _KB_DEFAULT:
        knowledge_base = knowledge_base_notice(profile)
    else:
        knowledge_base = (
            knowledge_notice if isinstance(knowledge_notice, str) else None
        )
    if knowledge_base:
        blocks.append(knowledge_base)
    persona = with_notice(profile.system_prompt or None, credentials)
    if persona:
        blocks.append(persona)
    return "\n\n".join(blocks) if blocks else None


__all__ = ["MAX_MEMORY_CHARS", "compose_system_prompt"]
