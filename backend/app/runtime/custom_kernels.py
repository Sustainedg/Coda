"""用户自建内核（OpenAI 兼容直连）的注册表装载。

内核与适配器的关系是「一个模块 = 一种内核」，而用户在「内核管理」里添加的
OpenAI 兼容内核没有对应模块：它们的存在性在数据库里（``CustomKernel`` +
随行的 ``Gateway``）。启动时把行读出来、构造适配器实例并登记进注册表，
之后 ``all_agents()`` / ``get_agent()`` 才像对待内置内核一样对待它们。

这里**只做装载与登记**，不做 CRUD：写库与权限在 ``api/runtimes.py``，
密钥的加解密仍然只经 ``app.security`` 与网关表（见 AGENTS.md 铁律 6）。
"""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..agents import AgentDefinition, all_agents, register_instance, unregister
from ..agents.builtin.openai_harness import CUSTOM_KERNEL_LOGO, build_custom_definition
from ..models import CustomKernel, Gateway

logger = logging.getLogger("coda")

#: 用户没填说明 / 厂商时的默认文案（描述必须含中文，见架构守卫测试）。
DEFAULT_VENDOR = "自定义"
DEFAULT_DESCRIPTION = "直连任意兼容 /chat/completions 的 OpenAI 兼容网关。"


def build_definition(row: CustomKernel, gateway: Gateway) -> AgentDefinition:
    """把一行内核 + 它绑定的网关翻译成适配器实例（不登记）。"""
    return build_custom_definition(
        kernel_id=row.id,
        name=row.name,
        vendor=row.vendor or DEFAULT_VENDOR,
        description=row.description or DEFAULT_DESCRIPTION,
        base_url=gateway.base_url,
        models=list(gateway.selected_models or []),
        default_model=row.default_model,
        gateway_id=gateway.id,
        logo=row.logo or CUSTOM_KERNEL_LOGO,
    )


async def load_all(session: AsyncSession) -> int:
    """启动时装载全部自建内核；返回登记成功的数量。

    必须在 ``all_agents()`` 的其它消费者（播种、技能编目、可用性检测）之前调用，
    否则存量智能体会在启动那一刻短暂「查不到内核」。
    """
    rows = (
        await session.execute(
            select(CustomKernel).where(
                CustomKernel.deleted_at.is_(None),
                CustomKernel.enabled == True,  # noqa: E712 - SQLModel bool 比较
            )
        )
    ).scalars().all()
    if not rows:
        return 0
    gateways = {
        row.id: row
        for row in (
            await session.execute(
                select(Gateway).where(
                    Gateway.id.in_([item.gateway_id for item in rows]),
                    Gateway.deleted_at.is_(None),
                )
            )
        ).scalars().all()
    }
    registered = 0
    for item in rows:
        gateway = gateways.get(item.gateway_id)
        if gateway is None:
            # 网关被单独删掉内核就不可用了：跳过而不是让启动失败，但要留下可排查的告警。
            logger.warning("自建内核 %s 的网关 %s 不存在或已删除，跳过装载", item.id, item.gateway_id)
            continue
        register_instance(build_definition(item, gateway))
        registered += 1
    return registered


async def sync_one(session: AsyncSession, kernel_id: str) -> AgentDefinition | None:
    """重新读取一个自建内核并更新注册表；已删除 / 停用时从注册表移除。"""
    row = await session.get(CustomKernel, kernel_id)
    if row is None or row.deleted_at is not None or not row.enabled:
        unregister(kernel_id)
        return None
    gateway = await session.get(Gateway, row.gateway_id)
    if gateway is None or gateway.deleted_at is not None:
        unregister(kernel_id)
        return None
    definition = build_definition(row, gateway)
    register_instance(definition)
    return definition


async def sync_by_gateway(session: AsyncSession, gateway_id: str) -> int:
    """网关被编辑后，把引用它的自建内核刷成新地址 / 新模型。"""
    gateway = await session.get(Gateway, gateway_id)
    if gateway is None:
        return 0
    rows = (
        await session.execute(
            select(CustomKernel).where(
                CustomKernel.gateway_id == gateway_id,
                CustomKernel.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    changed = 0
    models = list(gateway.selected_models or [])
    for row in rows:
        # 自建内核没有独立的编辑入口：用户在「网关」页改名 / 改地址 / 改白名单，
        # 这里把内核名字与默认模型一起对齐（网关是该内核的唯一真相源）。
        if gateway.name and row.name != gateway.name:
            row.name = gateway.name
            session.add(row)
        # 白名单被改掉后，默认模型可能已经不在清单里：回落到第一个，免得运行期
        # 送出一个网关不接受的 model。
        if models and row.default_model not in models:
            row.default_model = models[0]
            session.add(row)
        if await sync_one(session, row.id) is not None:
            changed += 1
    await session.commit()
    return changed


def drop(kernel_id: str) -> None:
    """删除内核后立刻从注册表移除（历史智能体解析时会得到「已下线」）。"""
    unregister(kernel_id)


def registered_kernel_ids() -> set[str]:
    """当前注册表里的自建内核 id（测试与清理用）。"""
    return {definition.id for definition in all_agents() if definition.custom}


__all__ = [
    "build_definition",
    "drop",
    "load_all",
    "registered_kernel_ids",
    "sync_by_gateway",
    "sync_one",
]
