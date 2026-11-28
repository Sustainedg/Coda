"""智能体插件注册表。

内置适配器放在 ``app/agents/builtin``，首次使用时自动导入，
因此「新增一个文件」就是全部的接入步骤。
"""
from __future__ import annotations

import importlib
import pkgutil
from typing import Iterable

from .base import AgentDefinition

_REGISTRY: dict[str, AgentDefinition] = {}
_loaded = False


def register_agent(cls: type[AgentDefinition]) -> type[AgentDefinition]:
    """每个适配器模块都会用到的类装饰器。"""
    if not getattr(cls, "id", None):
        raise ValueError(f"{cls.__name__} 必须声明 `id`")
    _REGISTRY[cls.id] = cls()
    return cls


def _autoload() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    from . import builtin

    for module in pkgutil.iter_modules(builtin.__path__):
        importlib.import_module(f"{builtin.__name__}.{module.name}")


def register_instance(definition: AgentDefinition) -> None:
    """把一个**运行期构造**的适配器实例放进注册表（用户添加的内核用）。

    内置适配器走 :func:`register_agent`；用户在内核管理页添加的 OpenAI 兼容内核
    没有对应模块，由框架层从数据库读出配置后构造实例，再用这里登记。
    """
    if not getattr(definition, "id", None):
        raise ValueError("动态内核必须声明 `id`")
    _REGISTRY[definition.id] = definition


def unregister(agent_id: str) -> None:
    """移除运行期登记的内核（删除自定义内核时调用）；内置内核不受影响。"""
    _REGISTRY.pop(agent_id, None)


def all_agents() -> list[AgentDefinition]:
    _autoload()
    return sorted(_REGISTRY.values(), key=lambda a: (a.vendor, a.name))


def get_agent(agent_type_id: str) -> AgentDefinition:
    _autoload()
    try:
        return _REGISTRY[agent_type_id]
    except KeyError as exc:
        known = "、".join(sorted(_REGISTRY)) or "（无）"
        raise KeyError(f"未知的智能体类型「{agent_type_id}」（已注册：{known}）") from exc


def known_ids() -> Iterable[str]:
    _autoload()
    return sorted(_REGISTRY)
