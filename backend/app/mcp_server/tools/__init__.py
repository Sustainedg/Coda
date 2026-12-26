"""对外 MCP 的工具与资源模块：新增能力只需新增模块并在此登记。"""
from __future__ import annotations


def load_all() -> None:
    """导入全部内置工具 / 资源模块，触发装饰器注册。"""
    from . import agents, collab, conversations, observe, resources  # noqa: F401


__all__ = ["load_all"]
