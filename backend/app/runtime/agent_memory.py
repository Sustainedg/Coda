"""智能体知识库：把 Basic Memory 作为**平台内部 MCP** 按需挂到运行里。

与「任务进度卡」同一套路：不是用户在 MCP 页手工分配的服务器，而是运行层按
智能体的 ``memory_enabled`` / ``memory_mode`` 自动追加一条 MCP server（共享库用
常驻 HTTP，私有库用 stdio）。这样换内核、重建隔离目录都不会丢，用户也不需要
理解 MCP 配置。

模式（见 :mod:`app.knowledge_base`）：

* ``shared``：所有开启共享的智能体看同一个项目 ``agent-shared``；
* ``private``：每个智能体看自己的项目 ``agent-<id 前 8 位>``。

项目在保存智能体时确保存在；运行时再兜底一次（进程内缓存，正常只查一次）。
"""
from __future__ import annotations

import logging
import os

from sqlmodel import select

from .. import knowledge_base
from ..agents.mcp import McpServerSpec
from ..db import SessionLocal
from ..models import AgentProfile
from . import memory_http, memory_settings

logger = logging.getLogger(__name__)

#: 写进内核配置的服务器标识（小写，避免与历史手工条目 ``Basic-Memory`` 混淆）。
MEMORY_SERVER_SLUG = "basic-memory"
MEMORY_SERVER_NAME = "记忆知识库"


def _description(profile: AgentProfile, project_label: str) -> str:
    return (
        f"平台内置：{knowledge_base.mode_label(profile)}"
        f"（Basic Memory 项目 {project_label}），跨对话持久记忆"
    )


def is_memory_spec(spec: McpServerSpec) -> bool:
    """判断一条 MCP 规格是不是 Basic Memory。

    旧部署可能在 MCP 页手工建过 ``Basic Memory`` 条目；智能体开启平台知识库后，
    运行层会把这些旧条目滤掉，避免同一轮挂两套 bm（工具重名、约束互相打架）。
    """
    slug = (spec.slug or "").strip().lower()
    if slug in {"basic-memory", "basic-memory-shared"}:
        return True
    command = os.path.basename((spec.command or "").replace("\\", "/")).lower()
    return command in {"bm", "bm.exe"} and any(
        str(arg).strip().lower() == "mcp" for arg in spec.args
    )


def is_memory_row(row: object) -> bool:
    """判断一条库里的 MCP 服务器行是不是旧式手工 Basic Memory（不读取任何密钥）。

    只用于切到 Memora 时提示先移除冲突项；**只按真实进程特征判断**（stdio + ``bm mcp``），
    不靠 slug 猜陌生服务。旧平台知识库启用时的历史手工项去重仍走 :func:`is_memory_spec`。
    """
    transport = str(getattr(row, "transport", "stdio") or "stdio").strip().lower()
    if transport != "stdio":
        return False
    command = os.path.basename(
        str(getattr(row, "command", "") or "").replace("\\", "/")
    ).lower()
    if command not in {"bm", "bm.exe"}:
        return False
    return any(
        str(arg).strip().lower() == "mcp"
        for arg in (getattr(row, "args", ()) or ())
    )


async def memory_spec(profile: AgentProfile) -> McpServerSpec:
    """构造该智能体的 Basic Memory MCP 规格（未安装 bm 时抛「未安装」错误）。

    共享库优先用常驻 HTTP MCP：bm 启动一次后每轮连接都是毫秒级，避免 stdio 模式
    每轮重启 bm 的 4~6 秒冷启动。HTTP 起不来再安全回落到 stdio。
    """
    project = knowledge_base.project_name(profile)
    project_label = project
    if knowledge_base.memory_mode(profile) == "shared":
        try:
            url = await memory_http.shared_url()
        except Exception:  # noqa: BLE001 - 常驻服务异常不能阻断本轮对话
            logger.warning("记忆知识库常驻服务启动异常，回落到 stdio", exc_info=True)
            url = None
        if url:
            return McpServerSpec(
                name=MEMORY_SERVER_NAME,
                slug=MEMORY_SERVER_SLUG,
                description=_description(profile, project_label),
                transport="http",
                url=url,
            )

    bm = memory_settings.find_bm()
    env = {
        "BASIC_MEMORY_CONFIG_DIR": str(memory_settings.bm_config_dir()),
        # 服务环境里可能残留旧的 MCP 项目约束；显式置空，再按本智能体设置。
        "BASIC_MEMORY_MCP_PROJECT": "",
        "BASIC_MEMORY_MCP_PROJECTS": "",
    }
    if knowledge_base.memory_mode(profile) == "private":
        # 独立库只约束自己那一个项目。
        env["BASIC_MEMORY_MCP_PROJECT"] = project
    elif await memory_settings.supports_plural_project_constraint():
        # 共享 = 默认库 main + 智能体共享库；复数约束没有私有项目，不会串库。
        shared = ",".join(knowledge_base.SHARED_PROJECTS)
        env["BASIC_MEMORY_MCP_PROJECTS"] = shared
        project_label = " / ".join(knowledge_base.SHARED_PROJECTS)
    else:
        # 补丁不在：安全回落到单项目共享库（至少不会被无约束放行到所有项目）。
        env["BASIC_MEMORY_MCP_PROJECT"] = knowledge_base.SHARED_PROJECT
    home = memory_settings.bm_home()
    if home is not None:
        env["HOME"] = str(home)
    # 模型下载镜像等部署级变量若已配置，原样带过去。
    for key in ("HF_ENDPOINT", "HF_HOME"):
        value = (os.environ.get(key) or "").strip()
        if value:
            env[key] = value
    return McpServerSpec(
        name=MEMORY_SERVER_NAME,
        slug=MEMORY_SERVER_SLUG,
        description=_description(profile, project_label),
        transport="stdio",
        command=bm,
        args=["mcp"],
        env=env,
    )


async def ensure_project(profile: AgentProfile) -> str:
    """确保该智能体的知识库项目存在，返回项目名。"""
    project = knowledge_base.project_name(profile)
    # 只有旧提供方（Basic Memory）才触发旧项目准备；Memora 不碰本地 bm。
    if not knowledge_base.uses_basic_memory(profile):
        return project
    await memory_settings.ensure_project(project)
    return project


async def ensure_enabled_projects() -> None:
    """把「启用了知识库」的智能体项目补登记到 config.json / 索引层。

    覆盖两种情况：启用早期版本漏登记；项目只在 config、数据库没有行。
    启动时后台跑一次，不阻塞服务；单个项目失败只记日志，不影响其它项目。
    """
    async with SessionLocal() as session:
        profiles = (
            await session.execute(
                select(AgentProfile).where(
                    AgentProfile.memory_enabled == True,  # noqa: E712
                    AgentProfile.deleted_at.is_(None),
                )
            )
        ).scalars().all()
    for profile in profiles:
        if not knowledge_base.uses_basic_memory(profile):
            continue
        try:
            await ensure_project(profile)
        except Exception:  # noqa: BLE001 - 补登记失败不阻断其它项目 / 启动
            logger.warning(
                "知识库项目补登记失败：agent=%s mode=%s",
                profile.id,
                knowledge_base.memory_mode(profile),
                exc_info=True,
            )


async def warm_shared() -> None:
    """服务启动后在后台预热共享库 HTTP MCP，让第一轮对话也不用等冷启动。"""
    try:
        await memory_http.shared_url()
    except Exception:  # noqa: BLE001 - 预热失败不影响服务
        logger.warning("记忆知识库 HTTP MCP 预热失败", exc_info=True)


async def shutdown() -> None:
    """服务停止时收掉常驻 HTTP MCP。"""
    await memory_http.shutdown()


__all__ = [
    "MEMORY_SERVER_NAME",
    "MEMORY_SERVER_SLUG",
    "ensure_enabled_projects",
    "ensure_project",
    "is_memory_spec",
    "memory_spec",
    "shutdown",
    "warm_shared",
]
