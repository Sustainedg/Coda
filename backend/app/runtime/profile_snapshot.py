"""智能体路由写时快照。人格、授权和凭据始终从当前配置读取。"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AgentProfile, Conversation
from ..security import decrypt, encrypt


async def freeze_before_edit(
    session: AsyncSession, profile: AgentProfile, changes: dict[str, Any]
) -> None:
    """首次修改路由前保留旧值，与配置编辑同事务。兼容升级前尚无快照的对话。"""
    route = {key: getattr(profile, key) for key in ("type_id", "gateway_id", "model")}
    if not any(key in changes and changes[key] != value for key, value in route.items()):
        return
    # 内核切换后不能把新内核的选项交给旧内核。仅保留原选项密文，不复制凭据关联。
    route["options_encrypted"] = encrypt(json.dumps(profile.options or {}, ensure_ascii=False))
    await session.execute(
        update(Conversation)
        .where(Conversation.agent_profile_id == profile.id, Conversation.route_snapshot.is_(None))
        .values(route_snapshot=route)
    )


def conversation_profile(
    conversation: Conversation, profile: AgentProfile | None, *, for_run: bool = False
) -> AgentProfile | None:
    """构造脱离数据库会话的运行视图，避免快照值反写到当前智能体。"""
    route = conversation.route_snapshot
    if not route or profile is None:
        return profile
    values = profile.model_dump()
    for key in ("type_id", "gateway_id", "model"):
        values[key] = route[key]
    if for_run and route["type_id"] != profile.type_id:
        options = decrypt(route.get("options_encrypted"))
        if not options:
            raise ValueError("原内核配置无法读取，请重新选择智能体")
        values["options"] = json.loads(options)
        values["account_id"] = None
    return AgentProfile(**values)
