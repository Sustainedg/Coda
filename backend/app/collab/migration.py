"""协作域数据迁移：把协作图里的旧版技能标识归一化为统一技能中心标识。

升级前用户技能按内核展开，协作节点 ``skill_ids`` 里可能存着
``<来源内核>:lib:<owner>:<slug>``；统一技能中心后标识是内核无关的
``lib:<owner>:<slug>``。本模块只做数据收口，幂等、可重复执行。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified
from sqlmodel import select

from .tables import CollabRun, CollabTeam

#: 旧版每内核展开标识里的固定片段（与技能契约保持一致，但协作域不反向依赖契约模块）。
_LEGACY_LIBRARY_MARK = ":lib:"
_LIBRARY_PREFIX = "lib:"


def _canonical_skill_id(skill_id: str) -> str:
    """把旧格式库技能 ID 归一化为新格式；其余标识原样返回。"""
    if _LEGACY_LIBRARY_MARK not in (skill_id or ""):
        return skill_id
    _, _, rest = skill_id.partition(_LEGACY_LIBRARY_MARK)
    return f"{_LIBRARY_PREFIX}{rest}" if rest else skill_id


def _migrate_graph_skill_ids(graph: Any) -> bool:
    """原地迁移一张图里的节点技能标识；有变化返回 True。"""
    if not isinstance(graph, dict):
        return False
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return False
    changed = False
    for node in nodes:
        if not isinstance(node, dict):
            continue
        skill_ids = node.get("skill_ids")
        if not isinstance(skill_ids, list):
            continue
        migrated: list[str] = []
        seen: set[str] = set()
        for item in skill_ids:
            if not isinstance(item, str):
                continue
            converted = _canonical_skill_id(item)
            if converted not in seen:
                seen.add(converted)
                migrated.append(converted)
        if migrated != skill_ids:
            node["skill_ids"] = migrated
            changed = True
    return changed


async def migrate_legacy_skill_ids(session: AsyncSession) -> int:
    """迁移协作组与运行快照里的旧技能标识，返回更新的图数量（幂等）。

    同时处理 ``collab_teams.graph`` 与 ``collab_runs.graph``：老运行已经冻结的
    编排图里也可能保留旧标识，不迁移会让节点级技能覆盖静默失效。
    """
    changed = 0
    for model in (CollabTeam, CollabRun):
        rows = (await session.execute(select(model))).scalars().all()
        for row in rows:
            if _migrate_graph_skill_ids(row.graph):
                flag_modified(row, "graph")
                session.add(row)
                changed += 1
    if changed:
        await session.commit()
    return changed
