from __future__ import annotations

import asyncio
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from ..agents import AgentDefinition, all_agents, get_agent
from ..agents.base import Availability
from ..models import User
from ..runtime import availability as availability_service
from ..schemas import GatewayProbeResult
from ..security import mask
from .auth import current_user

logger = logging.getLogger("coda")

router = APIRouter(tags=["agent-types"])


def _describe(definition: AgentDefinition, availability: Availability) -> dict:
    """在适配器描述之上补一份「本机真实配置」，供界面展示，密钥只给掩码。

    ``availability`` 是框架缓存的检测结果（见 ``runtime/availability.py``）；这里传进去
    而不是让 ``descriptor()`` 现探，请求路径才不会去起 ``内核 --version`` 子进程。
    """
    data = definition.descriptor(availability)
    defaults = definition.system_defaults()
    api_key = defaults.get("api_key")
    data["system_defaults"] = {
        "gateway_url": defaults.get("gateway_url"),
        "model": defaults.get("model"),
        "api_key_set": bool(api_key),
        "api_key_preview": mask(api_key),
        "options": defaults.get("options") or {},
    }
    return data


@router.get("/agent-types")
async def list_agent_types(
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    definitions = all_agents()
    statuses = await availability_service.statuses(definitions)
    return {"items": [_describe(definition, statuses[definition.id]) for definition in definitions]}


@router.get("/agent-types/{type_id}")
async def get_agent_type(
    type_id: str, user: Annotated[User, Depends(current_user)] = None
) -> dict:
    try:
        definition = get_agent(type_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    statuses = await availability_service.for_types([definition.id])
    return _describe(definition, statuses[definition.id])


@router.get("/agent-types/{type_id}/models")
async def discover_agent_models(
    type_id: str,
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    """向内核询问当前账号可用的模型清单（只探测，不落库）。

    这是用户点「获取模型」时的显式动作：部分内核（如 CodeBuddy）要起一个
    ``--help`` 子进程，因此 ``to_thread`` 放到线程里，避免阻塞事件循环。
    不支持自动发现、或探测失败时返回 ``ok=False``，界面继续允许手填模型名。
    """
    try:
        definition = get_agent(type_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    try:
        models = await asyncio.to_thread(definition.discover_models)
    except Exception as exc:  # noqa: BLE001 - 探测失败要降级成可操作的中文提示，不能 500
        logger.warning("内核 %s 获取模型清单失败：%s", type_id, exc)
        return GatewayProbeResult(ok=False, message=f"获取模型失败：{exc}").model_dump()
    if models is None:
        message = (
            "未能从内核获取模型清单，请直接填写模型名"
            if definition.supports_model_discovery()
            else "该内核不支持自动获取模型，请直接填写模型名"
        )
        return GatewayProbeResult(ok=False, message=message).model_dump()
    return GatewayProbeResult(
        ok=True, message=f"获取到 {len(models)} 个模型", models=models
    ).model_dump()
