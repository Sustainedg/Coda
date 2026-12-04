"""记忆系统设置：Basic Memory 的 `bm config` 外壳封装。

设计原则（见 docs/计划任务/basic-memory-layering-plan.md §P3）：

* **外壳模式，不碰 basic-memory 源码**：配置读写都通过 `bm config list/get/set/unset`
  子进程完成；项目注册在必要时直接修复 `config.json`（MCP 解析项目的权威来源）；
* **只认标准 key**：按前缀动态发现字段（`semantic_embedding_*` 等），上游新增
  字段自动出现，改名 / 删除的字段读不到就隐藏，不硬编码清单；
* **敏感字段脱敏**：`api_key` 一类只回掩码，明文永不下发；
* **改完要重启**：`bm` 的 MCP 进程只在启动时读配置，界面提供「保存并重启」提示。

为什么在 runtime 层而不是适配器：Basic Memory 是平台级共享的记忆基础设施，
不属于任何一个内核适配器的知识；智能体是否挂载由平台知识库字段统一决定。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sqlite3
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlmodel import select

from ..db import SessionLocal
from ..models import PlatformSetting
from ..settings import get_settings
from . import kernel_network

logger = logging.getLogger(__name__)

#: 平台设置键：知识库笔记根目录（只影响新建项目；已有项目保持原位）。
NOTES_ROOT_SETTING = "memory_notes_root"

#: 平台设置键：知识库本体目录（config.json / memory.db / 模型缓存所在处）。
#: 设置后所有 bm 子进程改用新目录；保存时把存量文件整体迁移过去。
STATE_ROOT_SETTING = "memory_state_root"

#: 平台设置同步缓存的 TTL（秒）：写入立刻失效，外部改动最多延迟这么久。
_SETTINGS_CACHE_TTL_SECONDS = 30.0

#: 同步读平台设置的进程内缓存（None = 还没读过；键 → 值）。
_settings_cache: dict[str, str | None] | None = None
_settings_cache_at: float = 0.0

#: 视为敏感的配置键（值只回掩码，明文永不出接口）。
_SECRET_MARKERS = ("api_key", "token", "secret", "password")

#: 子进程超时（秒）：bm config 是本地命令，正常秒回；卡住说明环境有问题。
_TIMEOUT_SECONDS = 30

#: `bm doctor` 的超时：它要做一次沙箱写入 + 索引 + 检索自检（embedding 很吃 CPU），
#: 实测能跑 25 秒；和秒回的配置命令共用 30 秒会偶发误判超时。
_DOCTOR_TIMEOUT_SECONDS = 120

#: 安装超时（秒）：uv 要下载包，比本地命令慢得多，给足网络时间。
_INSTALL_TIMEOUT_SECONDS = 600

#: 部署侧的安装期代理环境变量（与 docker/entrypoint.sh 同口径）。
_INSTALL_PROXY_ENV = "CODA_INSTALL_PROXY"

#: 向量模型在线探测超时（云端接口慢时也给足，但不要无限等）。
_EMBEDDING_TEST_TIMEOUT_SECONDS = 90

#: Basic Memory 官方支持的嵌入提供商（这是枚举值，不是中文描述）。
_EMBEDDING_PROVIDERS = ("fastembed", "openai", "litellm")

#: 在 bm 自己的 Python 解释器里跑：用 bm 的配置与 provider 工厂做一次真实向量化。
#: 只输出「是否成功 / 模型 / 维度 / 耗时」，不返回向量内容；异常只回一行可读信息。
_EMBEDDING_PROBE_SCRIPT = """
import asyncio, json, time
from urllib.parse import urlsplit, urlunsplit

def _safe_url(value):
    if not value:
        return None
    try:
        parts = urlsplit(str(value))
        host = parts.netloc.rsplit("@", 1)[-1]
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except Exception:
        return None

try:
    from basic_memory.config import ConfigManager
    from basic_memory.repository.embedding_provider_factory import (
        configured_embedding_provider_identity,
        create_embedding_provider,
    )
    config = ConfigManager().load_config()
    provider_name = (config.semantic_embedding_provider or "").strip().lower()
    api_base = config.semantic_embedding_api_base
    endpoint = None
    if provider_name == "openai":
        try:
            from basic_memory.repository.openai_provider import effective_openai_base_url
            api_base = effective_openai_base_url(api_base) or "https://api.openai.com/v1"
        except Exception:
            api_base = api_base or "https://api.openai.com/v1"
        endpoint = api_base.rstrip("/") + "/embeddings"
    elif provider_name == "litellm":
        endpoint = api_base
    provider = create_embedding_provider(config)
    started = time.time()

    async def _probe():
        vector = await provider.embed_query("coda embedding probe")
        return len(vector)

    dimensions = asyncio.run(_probe())
    print(json.dumps({
        "ok": True,
        "provider": provider_name,
        "model": getattr(provider, "model_name", config.semantic_embedding_model),
        "dimensions": dimensions,
        "identity": configured_embedding_provider_identity(config),
        "api_base": _safe_url(api_base),
        "endpoint": _safe_url(endpoint),
        "elapsed_ms": int((time.time() - started) * 1000),
    }, ensure_ascii=False))
except Exception as exc:
    text = f"{type(exc).__name__}: {exc}"
    data = {
        "ok": False,
        "provider": locals().get("provider_name"),
        "model": locals().get("config").semantic_embedding_model
        if locals().get("config") is not None else None,
        "api_base": _safe_url(locals().get("api_base")),
        "endpoint": _safe_url(locals().get("endpoint")),
        "error": text,
    }
    lowered = text.lower()
    if "404" in text or "notfound" in type(exc).__name__.lower():
        data["hint"] = (
            "404 通常是 API 地址不对：应填到 OpenAI 兼容前缀为止，不要带 /embeddings；"
            "常见前缀是 /v1，但部分厂商在 /compatible-mode/v1（如阿里云百炼 / 千问 MaaS）。"
            "也可能是模型名不存在，或服务商不支持 OpenAI embeddings 协议。"
        )
    elif "405" in text:
        data["hint"] = (
            "405 通常表示该地址不接收 embeddings POST 请求：检查 API 地址是否填到 /v1、"
            "是否误填了网页地址或完整 /embeddings 路径。"
        )
    elif "401" in text or "authentication" in lowered:
        data["hint"] = "401 表示 API 密钥无效或未带鉴权头，请检查密钥是否复制完整。"
    elif "403" in text or "permission" in lowered:
        data["hint"] = "403 表示密钥没有该模型的调用权限，或账号未开通对应服务。"
    elif "400" in text:
        data["hint"] = (
            "400 常见于模型名 / 维度 / 请求参数不被服务商接受；"
            "检查 model 名称，或清空「向量维度」使用服务商默认值。"
        )
    print(json.dumps(data, ensure_ascii=False))
"""


class MemorySettingsError(RuntimeError):
    """记忆设置读写失败：消息面向用户（中文、可操作）。"""


class MemoryNotInstalledError(MemorySettingsError):
    """bm 命令不存在：记忆系统（Basic Memory）尚未安装。

    与其它错误分开：接口层据此返回「未安装」状态而不是 503，
    前端展示安装引导而不是报错横幅。
    """


@dataclass(slots=True)
class MemoryConfigItem:
    """一条 bm 配置：key / 值 / 来源（file / env / default）。"""

    key: str
    value: str | None
    source: str


#: `bm config list` 的进程内缓存：起一次 Python 解释器要 1.5 秒左右，面板每次打开
#: 都重跑太慢；平台自己的写操作会立刻失效，外部 CLI 改动最多延迟这个 TTL。
_CONFIG_CACHE_TTL_SECONDS = 300.0
_config_cache: tuple[float, list[MemoryConfigItem]] | None = None
#: stale-while-revalidate 的后台刷新单飞标记：避免并发请求起多个 bm 子进程。
_config_refreshing = False
#: 后台刷新任务的强引用：asyncio 只持弱引用，不存的话任务可能被 GC 掉，
#: 进而让 ``_config_refreshing`` 永远停在 True、后台刷新彻底停摆。
_config_refresh_tasks: set[asyncio.Task[None]] = set()

#: 向量状态缓存：`bm project info` 每个项目要起一次 Python（约 6 秒），面板自动刷新
#: 不能每次都跑；写配置 / 重建索引后主动失效。
_EMBEDDING_STATUS_CACHE_TTL_SECONDS = 60.0
_embedding_status_cache: tuple[float, dict] | None = None

#: 重建索引的超时（大库可能要几分钟）。
_REINDEX_TIMEOUT_SECONDS = 1800


def invalidate_config_cache() -> None:
    """清空配置缓存（写配置 / 安装 / 手动刷新时调用）。"""
    global _config_cache, _embedding_status_cache
    _config_cache = None
    _embedding_status_cache = None


def invalidate_embedding_status_cache() -> None:
    """清空向量状态缓存（写配置 / 重建索引后调用）。"""
    global _embedding_status_cache
    _embedding_status_cache = None


def bm_candidates() -> list[str]:
    """bm 可执行文件的候选位置（按优先级）。

    * `CODA_BM_PATH` 环境变量：部署侧显式指定（比如 bm 装在非常规位置）；
    * 固定路径 `/app/data/home/.local/bin/bm`：本容器部署的标准位置；
    * `$HOME/.local/bin/bm`：uv 默认安装位置（跟随当前用户的家目录）；
    * `$HOME/.local/share/uv/tools/basic-memory/bin/bm`：uv tools 的实际落点
      （符号链接失效时仍能找到）；
    * PATH 里搜。
    """
    candidates: list[str] = []
    explicit = (os.environ.get("CODA_BM_PATH") or "").strip()
    if explicit:
        candidates.append(explicit)
    candidates.append("/app/data/home/.local/bin/bm")
    home = Path(os.environ.get("HOME") or "~").expanduser()
    candidates.append(str(home / ".local" / "bin" / "bm"))
    candidates.append(str(home / ".local" / "share" / "uv" / "tools" / "basic-memory" / "bin" / "bm"))  # noqa: E501
    found = shutil.which("bm")
    if found:
        candidates.append(found)
    # 去重保序
    seen: set[str] = set()
    unique: list[str] = []
    for item in candidates:
        if item and item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def find_bm() -> str:
    """定位 bm 可执行文件；找不到时抛「未安装」错误（由接口层转成安装引导）。"""
    for candidate in bm_candidates():
        path = Path(candidate)
        try:
            if path.is_file() and path.stat().st_mode & 0o111:
                return candidate
        except OSError:
            continue
    raise MemoryNotInstalledError(
        "记忆系统（Basic Memory）尚未安装：找不到 bm 命令。"
        "安装：uv tool install basic-memory"
    )


def bm_home() -> Path | None:
    """bm 的「用户主目录」：从可执行文件位置反推，保证它用对 ``~/.basic-memory``。

    服务可能被不同进程管理器拉起（例如面板启动时 ``HOME`` 变成 ``/root``），而
    bm 早就装在 ``/app/data/home/.local`` 下。此时若沿用服务的 HOME，bm 会打开
    一个空库 —— ``bm doctor`` 首次初始化时还要准备 embedding 模型，网络不通就
    长时间卡住（面板一直停在「正在读取」）。从 bm 所在路径反推 HOME 就能保持一致。
    """
    try:
        bm: str | None = find_bm()
    except MemoryNotInstalledError:
        bm = None
    if bm:
        parts = Path(bm).parts
        if ".local" in parts:
            index = parts.index(".local")
            if index > 0:
                return Path(*parts[:index])
    # 还没装 bm（或装在非常规位置）：容器部署统一落在数据卷的 HOME 下。
    standard = Path("/app/data/home")
    return standard if standard.is_dir() else None


def default_state_root() -> Path:
    """默认本体目录：bm HOME 下的 ``.basic-memory``（basic-memory 的原生落点）。"""
    base = bm_home() or Path(get_settings().data_dir)
    return base / ".basic-memory"


def bm_config_dir() -> Path:
    """bm 的配置目录（config.json / memory.db / 模型缓存的落点）。

    优先级：平台「本体目录」设置（面板里改，保存时迁移）→ 显式
    ``BASIC_MEMORY_CONFIG_DIR`` 环境变量（部署侧换库开关）→ bm HOME 下的
    ``.basic-memory``（basic-memory 的原生落点）。平台值优先于环境变量，
    是为了让「面板里改完立刻生效」不被部署期的旧环境变量压住。
    """
    stored = read_state_root_sync()
    if stored:
        return Path(stored).expanduser()
    explicit = (os.environ.get("BASIC_MEMORY_CONFIG_DIR") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    base = bm_home() or Path(os.environ.get("HOME") or "~").expanduser()
    return base / ".basic-memory"


def default_notes_root() -> Path:
    """默认笔记根目录：bm HOME 下 ``memory/notes``（容器里是数据卷，不随部署丢）。"""
    base = bm_home() or Path(get_settings().data_dir)
    return base / "memory" / "notes"


def notes_path(root: Path, name: str) -> Path:
    """项目名 → 笔记目录（共享 / 独立分开放，避免平铺到 HOME 根）。"""
    if name == "agent-shared":
        return root / "shared"
    if name.startswith("agent-"):
        return root / "agents" / name
    return root / "projects" / name


def project_directory(name: str) -> Path:
    """默认根目录下的项目路径（同步便捷版；实际运行走配置过的根）。"""
    return notes_path(default_notes_root(), name)


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def validate_notes_root(path: Path) -> Path:
    """校验「笔记根目录」：绝对路径、可写、不与本体目录重叠。

    已有项目**不再要求避让**——保存时它们会整体迁移进新根目录（见
    :func:`set_notes_root`）；与本体目录的互斥保留：两者必须互为兄弟
    文件夹，谁也不许套住谁。
    """
    path = path.expanduser()
    if not path.is_absolute():
        raise MemorySettingsError("笔记根目录必须是绝对路径")
    resolved = path.resolve()
    state = bm_config_dir().resolve()
    if _overlaps(resolved, state):
        raise MemorySettingsError(
            "笔记根目录不能与知识库本体目录（config.json / memory.db 所在处）重叠"
        )
    try:
        resolved.mkdir(parents=True, exist_ok=True)
        probe = resolved / ".coda-write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        raise MemorySettingsError(f"笔记根目录不可写：{exc}") from None
    return resolved


async def read_notes_root() -> str | None:
    """读平台设置里的笔记根目录；没设 / 读不到时返回 None（走默认）。"""
    try:
        async with SessionLocal() as session:
            row = (
                await session.execute(
                    select(PlatformSetting).where(
                        PlatformSetting.key == NOTES_ROOT_SETTING
                    )
                )
            ).scalar_one_or_none()
            return (row.value or None) if row else None
    except Exception:  # noqa: BLE001 - 测试 / 数据库未就绪时按默认目录处理
        logger.debug("读取知识库笔记根目录失败，使用默认值", exc_info=True)
        return None


async def effective_notes_root() -> Path:
    """当前生效的笔记根目录（设置值优先，空 = 默认）。"""
    raw = await read_notes_root()
    if raw:
        return Path(raw).expanduser()
    return default_notes_root()


async def _migrate_notes_projects(new_root: Path) -> None:
    """把已有项目搬进新根目录（move 文件 + 改 config.json / memory.db 记录）。

    basic-memory 的官方 ``bm project move`` **只改记录不搬文件**（官方提示
    "your files remain in their original location"），所以这里采用
    「平台搬文件 → bm 改记录」的分工：

    * 每个项目按 :func:`notes_path` 的布局落位（``shared/`` / ``agents/<名>/`` /
      ``projects/<名>/``）；
    * ``entity.file_path`` 存的是相对路径，笔记搬家后**索引无需重建**——
      只有 ``config.json`` 与 ``memory.db`` 的 ``project.path`` 是绝对路径，
      由 ``bm project move`` 统一改掉；
    * **接管分支**：目标位置已有一份目录（典型场景是重装系统后把备份的旧笔记
      还原到新根目录）时，不搬文件、只把记录指过去——旧笔记的索引照旧可用。
      交叉预检仍会先挡住「目标位置其实是另一个项目旧路径」的情况，所以接管
      不会误指；原位置若还有旧文件会留在原地（视图里按不在根目录内标注）；
    * 任一步失败就**回滚全部已处理的项目**（搬过的文件与记录都放回去），维持
      「要么全搬好、要么等于没搬」——半途状态会让 MCP 指向不存在的目录。

    会先收掉常驻 HTTP MCP：它的文件监视器盯着旧目录，搬家会被当成
    「笔记批量删除」写进索引。
    """
    plans: list[tuple[str, Path, Path]] = []
    for name, raw in sorted(_config_projects().items()):
        if not raw:
            continue
        old_path = Path(raw).expanduser()
        new_path = notes_path(new_root, name)
        if old_path.resolve() == new_path.resolve():
            continue
        plans.append((name, old_path, new_path))
    if not plans:
        return

    # bm 不在就没法改记录（config.json / memory.db）：在动任何文件之前失败。
    bm = find_bm()

    # 交叉预检：某项目的新位置落在另一项目的旧路径上时，顺序搬迁会把刚搬好的
    # 项目再搬走（A→B 的同时 B→A）。这种状态只能来自手工改 config，直接拒绝。
    for name, _old, new in plans:
        for other_name, other_old, _ in plans:
            if other_name != name and _overlaps(new, other_old):
                raise MemorySettingsError(
                    f"项目「{name}」的新位置与项目「{other_name}」的现有路径交叉，"
                    "无法自动迁移；请先在 Basic Memory 里整理项目路径"
                )

    # 常驻 HTTP MCP 的监视器盯着旧目录：先收掉（下次使用会按新配置自动重启）。
    from . import memory_http

    await memory_http.shutdown()
    logger.info("知识库项目迁移开始：%d 个项目 → %s（bm=%s）", len(plans), new_root, bm)

    completed: list[tuple[str, Path, Path, bool]] = []  # moved = 文件是否真的搬过
    pending: tuple[str, Path, Path] | None = None  # 文件已搬、记录还没改的当前项目
    try:
        for name, old_path, new_path in plans:
            moved = False
            if old_path.is_dir() and not new_path.exists():
                new_path.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(shutil.move, str(old_path), str(new_path))
                pending = (name, old_path, new_path)
                moved = True
            elif new_path.exists():
                # 接管分支：目标位置已有一份目录（还原的旧备份），不搬文件，
                # 只把记录指过去。被同名文件占用仍然拒绝——那不是笔记目录。
                if not new_path.is_dir():
                    raise MemorySettingsError(
                        f"项目「{name}」的目标位置被同名文件占用：{new_path}；"
                        "请先处理后再迁移"
                    )
                if old_path.is_dir() and any(old_path.iterdir()):
                    logger.warning(
                        "知识库项目「%s」接管已有目录 %s；原位置 %s 的旧文件保留未动",
                        name,
                        new_path,
                        old_path,
                    )
            # config 记录了路径但目录不存在（被手动删过）：只改记录，bm 会自建目录。
            await _run(["project", "move", name, str(new_path)], timeout=120)
            pending = None
            completed.append((name, old_path, new_path, moved))
            if moved:
                # bm 的 sync 机制发现旧路径消失时会顺手重建一个空壳目录；里面没有
                # 任何文件，但留着会让人误以为「没搬干净」。确认是空目录后清掉。
                if old_path.is_dir() and not any(old_path.iterdir()):
                    with contextlib.suppress(OSError):
                        old_path.rmdir()
                logger.info("知识库项目已迁移：%s %s → %s", name, old_path, new_path)
    except (MemorySettingsError, OSError) as exc:
        # 回滚范围 = 已完成的项目 + 文件已搬走但记录没改成的当前项目：
        # 后者的文件必须先搬回去，否则它悬在新位置、config 却指着旧路径。
        # 接管的项目没动过文件，只把记录改回旧路径即可。
        to_undo: list[tuple[str, Path, Path, bool]] = list(completed)
        if pending is not None:
            to_undo.append((*pending, True))
        logger.warning("知识库项目迁移失败，开始回滚（%d 个项目）：%s", len(to_undo), exc)
        for name, old_path, new_path, moved in reversed(to_undo):
            with contextlib.suppress(OSError, MemorySettingsError):
                if moved and new_path.is_dir():
                    await asyncio.to_thread(shutil.move, str(new_path), str(old_path))
                await _run(["project", "move", name, str(old_path)], timeout=120)
        if isinstance(exc, MemorySettingsError):
            raise
        raise MemorySettingsError(f"迁移笔记文件失败：{exc}") from exc


async def set_notes_root(value: str | None) -> dict:
    """保存 / 清除笔记根目录；已有项目随之迁移到新布局。空值 = 恢复默认。

    与「本体目录」不同，笔记目录改了之后**已有项目必须跟着走**——否则
    ``main`` 永远留在老位置，「改了根目录」就只是改了个默认值。迁移语义见
    :func:`_migrate_notes_projects`（文件真实搬移 + 记录同步 + 失败回滚）。
    恢复默认（空值）**不迁移**：它只决定之后新建项目的落点，已有项目留在
    当前位置（视图里会标注哪些项目不在根目录内）。
    """
    text = (value or "").strip()
    stored: str | None = None
    if text:
        stored = str(validate_notes_root(Path(text)))
        await _migrate_notes_projects(Path(stored).expanduser())
    await _store_setting(NOTES_ROOT_SETTING, stored)
    logger.info("知识库笔记根目录已更新为 %s", stored or default_notes_root())
    return await storage_view()


# --- 本体目录（config.json / memory.db / 模型缓存的落点）-------------------------


def validate_state_root(path: Path) -> Path:
    """校验「本体目录」：绝对路径、可写、不与笔记根目录 / 已有项目目录重叠。

    本体目录放 config.json、memory.db 与模型缓存（fastembed_cache）。db 是索引
    层的东西，**移动它不影响笔记内容**——重建索引即可对上；但和笔记放同一个父目录
    下时必须互为兄弟文件夹，谁也不许套住谁，否则换根时清理会把对方误删。
    """
    path = path.expanduser()
    if not path.is_absolute():
        raise MemorySettingsError("本体目录必须是绝对路径")
    resolved = path.resolve()
    notes = _effective_notes_root_sync()
    if _overlaps(resolved, notes):
        raise MemorySettingsError(
            "本体目录不能与笔记根目录重叠：两者应互为兄弟文件夹（例如 "
            "「知识库/notes」与「知识库/state」），不允许一方包含另一方"
        )
    for name, raw in _config_projects().items():
        if not raw:
            continue
        if _overlaps(resolved, Path(raw).expanduser().resolve()):
            raise MemorySettingsError(
                f"本体目录与已有项目「{name}」的路径重叠；请换一个目录"
            )
    current = bm_config_dir().resolve()
    if resolved != current:
        # 只有真的要搬家时才做写探测；目录可以为空（bm 首次启动会自己建）。
        try:
            resolved.mkdir(parents=True, exist_ok=True)
            probe = resolved / ".coda-write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            raise MemorySettingsError(f"本体目录不可写：{exc}") from None
    return resolved


async def _migrate_state_files(source: Path, target: Path) -> None:
    """把旧本体目录里的内容搬到新目录（await 兼容位：文件操作本身是同步的）。

    迁移的语义：**搬文件，不搬语义**。config.json / memory.db / 模型缓存 /
    日志 / 锁文件全部按原名搬过去——它们的内容（包括 config.json 里的项目
    路径）不需要改：项目路径指向的是笔记目录，与本体的位置无关。
    """
    if not source.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        return

    def _copy_tree() -> None:
        source.mkdir(parents=True, exist_ok=True)
        target.mkdir(parents=True, exist_ok=True)
        for item in source.iterdir():
            dest = target / item.name
            if dest.exists():
                continue  # 目标已有同名项：以目标为准（幂等重放）
            if item.is_dir():
                shutil.copytree(item, dest)
            else:
                shutil.copy2(item, dest)

    await asyncio.to_thread(_copy_tree)


def _state_migration_safety_check(target: Path) -> None:
    """迁移前的安全检查：目标目录必须为空或不存在，避免覆盖未知数据。"""
    if target.exists():
        non_hidden = [p for p in target.iterdir() if not p.name.startswith(".")]
        if non_hidden:
            raise MemorySettingsError(
                f"目标目录 {target} 不是空目录，无法安全迁移；"
                "请换一个空目录或先备份清理"
            )


def _state_target_is_existing_home(target: Path) -> bool:
    """目标目录是否已经是一份完整的旧知识库本体。

    判据：``config.json`` 存在且能解析成 JSON 对象（它是 MCP 解析项目的权威
    来源）。满足时走「接管」而不是迁移：旧库内容比当前库全（重装系统后还原
    的备份），搬当前空库过去反而会盖掉它——直接把本体目录指过去，bm 打开的
    就是旧 config.json / memory.db，笔记按里面的绝对路径立即可读。
    """
    config = target / "config.json"
    if not config.is_file():
        return False
    try:
        data = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict)


async def set_state_root(value: str | None) -> dict:
    """保存 / 清除本体目录；保存时迁移存量文件。空值 = 恢复默认。

    目标目录里如果已经是一份完整的旧知识库本体（有可解析的 ``config.json``），
    走**接管**：不迁移文件、直接指过去，bm 立即读旧库（典型场景：重装系统
    后把备份还原到某个目录）。看起来只是杂物的目录仍然拒绝，避免覆盖未知数据。
    """
    text = (value or "").strip()
    stored: str | None = None
    if text:
        stored = str(validate_state_root(Path(text)))
    old_dir = bm_config_dir()
    old_dir_resolved = old_dir.resolve()
    new_dir = Path(stored).expanduser().resolve() if stored else default_state_root()
    if stored and new_dir != old_dir_resolved:
        if _state_target_is_existing_home(new_dir):
            # 接管分支：目标就是一份旧知识库本体，指过去即可，当前库原样保留。
            await _store_setting(STATE_ROOT_SETTING, stored)
            # 常驻 HTTP MCP 的进程环境还指向旧目录，收掉重启。
            from . import memory_http

            await memory_http.shutdown()
            if not (new_dir / "memory.db").exists():
                logger.info("接管的知识库本体没有 memory.db，bm 会按笔记重建索引")
            logger.info(
                "知识库本体目录已接管旧库：%s（原库保留在 %s）",
                new_dir,
                old_dir_resolved,
            )
        else:
            _state_migration_safety_check(new_dir)
            await _migrate_state_files(old_dir_resolved, new_dir)
            # 搬完立刻把设置写进库里：之后所有 bm_config_dir() 调用都指向新位置。
            await _store_setting(STATE_ROOT_SETTING, stored)
            # 常驻 HTTP MCP 的日志也写在旧目录下；进程环境已经指向旧值，收掉重启。
            from . import memory_http

            await memory_http.shutdown()
            logger.info(
                "知识库本体目录已迁移：%s → %s（数据库 / 索引 / 模型缓存随行）",
                old_dir_resolved,
                new_dir,
            )
    elif not stored:
        # 恢复默认：只清设置，不搬文件（默认位置若已有旧本体，保持原位）。
        await _store_setting(STATE_ROOT_SETTING, None)
        if old_dir_resolved != default_state_root():
            logger.info(
                "知识库本体目录设置已清除；文件保留在 %s（不再自动迁移）",
                old_dir_resolved,
            )
    invalidate_config_cache()
    return await storage_view()


async def _store_setting(key: str, value: str | None) -> None:
    """写一条平台设置（upsert），并立刻失效同步缓存。"""
    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(PlatformSetting).where(PlatformSetting.key == key)
            )
        ).scalar_one_or_none()
        if row is None:
            session.add(PlatformSetting(key=key, value=value))
        else:
            row.value = value
            row.updated_at = datetime.now(timezone.utc)
        await session.commit()
    _invalidate_settings_cache()


def _effective_notes_root_sync() -> Path:
    """同步取当前生效的笔记根目录（校验用，读不到设置时走默认）。"""
    raw = _read_setting_sync(NOTES_ROOT_SETTING)
    if raw:
        return Path(raw).expanduser()
    return default_notes_root()


def _read_setting_sync(key: str) -> str | None:
    """同步读一条平台设置（只读 sqlite；读不到按 None 处理）。

    带 30 秒进程内缓存：``bm_config_dir()`` 在高频路径上（每次构造 bm 子进程
    环境、每次读 config.json 都要解析一次本体目录），不缓存的话每条请求都要
    开一次 sqlite 连接。平台自己的写入（``_store_setting``）会立刻失效缓存，
    外部改动（例如手工改库）最多延迟这个 TTL——与配置缓存同风格。
    """
    global _settings_cache, _settings_cache_at
    now = time.monotonic()
    if (
        _settings_cache is not None
        and now - _settings_cache_at <= _SETTINGS_CACHE_TTL_SECONDS
    ):
        return _settings_cache.get(key)
    db_path = get_settings().data_dir / "coda.db"
    values: dict[str, str | None] = {}
    try:
        if db_path.exists():
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                rows = con.execute(
                    "SELECT key, value FROM platform_settings "
                    "WHERE key IN (?, ?)",
                    (NOTES_ROOT_SETTING, STATE_ROOT_SETTING),
                ).fetchall()
                values = {k: (v or None) for k, v in rows}
            finally:
                con.close()
    except sqlite3.Error:
        return None
    _settings_cache = values
    _settings_cache_at = now
    return values.get(key)


def _invalidate_settings_cache() -> None:
    """平台设置写入后立刻失效同步缓存（同进程内马上能看到新值）。"""
    global _settings_cache
    _settings_cache = None


def read_state_root_sync() -> str | None:
    """同步读平台设置里的本体目录；没设 / 读不到时返回 None（走默认）。

    ``bm_config_dir()`` 会被同步调用（构造 env、读 config.json），读路径不能
    依赖事件循环，所以直接开只读 sqlite 连接查 ``platform_settings``。
    读不到（表未建 / 测试隔离库 / 数据目录还没准备好）一律按「没设」处理。
    """
    return _read_setting_sync(STATE_ROOT_SETTING)


async def storage_view() -> dict:
    """记忆系统存储视图：笔记根目录 + 本体目录 + 项目路径与落位状态（只读）。"""
    raw = await read_notes_root()
    effective = Path(raw).expanduser() if raw else default_notes_root()
    state_raw = read_state_root_sync()
    state_effective = (
        Path(state_raw).expanduser() if state_raw else default_state_root()
    )
    projects = []
    outside = 0
    for name, path in sorted(_config_projects().items()):
        inside = bool(path) and _overlaps(
            Path(path).expanduser().resolve(), effective.resolve()
        )
        if not inside:
            outside += 1
        projects.append({"name": name, "path": path, "inside_root": inside})
    return {
        "notes_root": str(effective),
        "default_notes_root": str(default_notes_root()),
        "customized": bool(raw),
        "state_root": str(state_effective),
        "default_state_root": str(default_state_root()),
        "state_customized": bool(state_raw),
        "projects": projects,
        "outside_root_count": outside,
    }


def _config_file() -> Path:
    return bm_config_dir() / "config.json"


def _config_projects() -> dict[str, str]:
    """读 `config.json` 的 ``projects``（MCP 解析项目的真正来源）。

    注意：`bm project list` 只能证明「索引 / 数据库层」见过项目；MCP 启动时读的是
    ``config.json``。两者可能失配（config 写入失败、并发覆盖、手工删条目），
    所以项目是否可用必须以这个文件为准，不能只看 `bm project list`。
    """
    try:
        data = json.loads(_config_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        return {}
    out: dict[str, str] = {}
    for name, entry in projects.items():
        if isinstance(entry, dict):
            out[str(name)] = str(entry.get("path") or "")
        elif isinstance(entry, str):  # 兼容极老版本的 name → path 写法
            out[str(name)] = entry
    return out


@contextlib.contextmanager
def _config_lock(path: Path):
    """跨进程串行化 config.json 的读改写（避免并发启用智能体时互相覆盖）。"""
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as handle:
        locked = False
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            locked = True
        except (ImportError, OSError) as exc:
            # Windows 没有 fcntl / 文件系统不支持锁：退化为无锁更新（平台单实例足够）。
            logger.debug("config.json 文件锁不可用，继续无锁更新：%s", exc)
        try:
            yield
        finally:
            if locked:
                with contextlib.suppress(OSError):
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _database_backend() -> str:
    try:
        data = json.loads(_config_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "sqlite"
    return str(data.get("database_backend") or "sqlite") if isinstance(data, dict) else "sqlite"


def _project_path_from_db(name: str) -> str | None:
    """从 memory.db 只读地捞一个项目的历史路径（config 缺失时抢救用）。

    不要在 `bm` 命令之后做这件事：它的启动会以 config.json 为准对账数据库，
    把「数据库有、config 没有」的半截项目行直接删掉，原路径就再也找不回来了。
    """
    if _database_backend() != "sqlite":
        return None
    db_path = bm_config_dir() / "memory.db"
    if not db_path.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT path FROM project WHERE name = ?", (name,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return str(row[0]) if row and row[0] else None


def _project_in_db(name: str) -> bool:
    """config 有该项目时，索引层（memory.db）是否也有对应行。

    非 SQLite 后端无法只读判断，返回 True，避免误触发对账。
    """
    if _database_backend() != "sqlite":
        return True
    db_path = bm_config_dir() / "memory.db"
    if not db_path.exists():
        return False
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT 1 FROM project WHERE name = ?", (name,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return True
    return row is not None


def _repair_config_project(name: str, path: Path) -> bool:
    """把项目补写进 config.json（保留其它项目），返回是否成功。

    用于「数据库里已有项目、config.json 没写进来」的状态：`bm project add` 在旧版本会
    以“已存在”拒绝，导致 MCP 永远解析不到项目。这里以原子替换方式补齐条目。
    """
    config_file = _config_file()
    if not config_file.exists():
        return False
    try:
        with _config_lock(config_file):
            if name in _config_projects():
                return True
            data = json.loads(config_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False
            projects = data.get("projects")
            if not isinstance(projects, dict):
                projects = {}
                data["projects"] = projects
            projects[name] = {
                "path": str(path),
                "mode": "local",
                "workspace_id": None,
                "local_sync_path": None,
                "bisync_initialized": False,
                "last_sync": None,
            }
            tmp = config_file.with_name(config_file.name + ".tmp")
            tmp.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            with contextlib.suppress(OSError):
                os.chmod(tmp, 0o600)
            os.replace(tmp, config_file)
            return True
    except (OSError, ValueError):
        logger.warning("写入 Basic Memory config.json 失败（项目 %s）", name, exc_info=True)
        return False


@contextlib.asynccontextmanager
async def _project_guard():
    """项目创建期的跨进程锁：把「查 config → bm project add → 补 config」串起来。

    多个智能体同时启用 / 多个实例共用同一个 bm HOME 时，并发 add 会各写各的
    config 快照（后写覆盖先写），留下「数据库里有、config 没有」的半截项目。
    """
    config_dir = bm_config_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    lock_path = config_dir / "projects.lock"

    def _acquire():
        handle = open(lock_path, "a+", encoding="utf-8")
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except (ImportError, OSError) as exc:
            logger.debug("项目文件锁不可用，继续无锁创建：%s", exc)
        return handle

    handle = await asyncio.to_thread(_acquire)
    try:
        yield
    finally:
        def _release():
            try:
                with contextlib.suppress(ImportError, OSError):
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

        await asyncio.to_thread(_release)


#: 本部署的 basic-memory 是否带 ``--projects`` 复数约束补丁（进程内只探测一次）。
_plural_constraint: bool | None = None


async def supports_plural_project_constraint() -> bool:
    """探测当前 bm 是否支持 ``--projects``（本部署的 P2 补丁）。

    补丁缺失时不能把复数约束写进 MCP 环境变量 —— 上游会忽略它，agent 就会看到
    所有项目（包括别的智能体的私有库）。探测到不支持时由调用方回落到单项目约束。
    """
    global _plural_constraint
    if _plural_constraint is None:
        try:
            raw = await _run(["mcp", "--help"], timeout=15)
        except MemorySettingsError:
            _plural_constraint = False
        else:
            _plural_constraint = "--projects" in raw
    return _plural_constraint


async def list_projects() -> list[dict]:
    """`bm project list --json` 的项目列表。"""
    raw = await _run(["project", "list", "--json"], timeout=60)
    data = json.loads(raw)
    if isinstance(data, dict):
        items = data.get("projects")
    else:
        items = data
    return [item for item in (items or []) if isinstance(item, dict)]


async def ensure_project(name: str) -> Path:
    """确保项目写进 config.json（MCP 解析项目的权威来源）。

    先查 config；没有再按「数据库里的历史路径 → 平台固定目录」顺序选路径并**直接补
    config.json**。不先跑 `bm project list` / `bm project add`：它们启动时会以 config
    为准对账数据库，把「数据库有、config 没有」的半截项目行删掉，原路径就找不回来了。
    补完 config 后，bm 下次启动会按 config 重建数据库行并索引目录。
    """
    async with _project_guard():
        existing = _config_projects()
        if name in existing:
            if not _project_in_db(name):
                # config 里有、索引层没有：用 bm 自己的对账命令补建 project 行。
                # config 是权威源，这一步只会把配置里的项目补进数据库。
                try:
                    await list_projects()
                    logger.info("记忆知识库：项目 %s 已补登记到索引层", name)
                except MemorySettingsError as exc:
                    logger.warning("记忆知识库：项目 %s 补登记失败：%s", name, exc)
            return Path(existing[name] or project_directory(name)).expanduser()

        # 抢救数据库里记录的原路径（只读 DB，不触发 bm 的对账/删除）。
        db_path = _project_path_from_db(name)
        path = (
            Path(db_path).expanduser()
            if db_path
            else notes_path(await effective_notes_root(), name)
        )
        path.mkdir(parents=True, exist_ok=True)

        if _repair_config_project(name, path):
            if db_path:
                logger.warning(
                    "记忆知识库：项目 %s 只在数据库里有记录，已按原路径补写 config.json", name
                )
            else:
                logger.info("记忆知识库：已创建项目 %s（%s）", name, path)
            return path

        # config 写不进去（例如只读挂载）：最后再尝试 bm 自己的命令。
        try:
            await _run(["project", "add", name, str(path)], timeout=120)
        except MemorySettingsError as exc:
            raise MemorySettingsError(
                f"无法把项目「{name}」写入 Basic Memory 的 config.json：{exc}；"
                "请检查 config.json 的读写权限后重试"
            ) from exc
        projects = _config_projects()
        if name in projects:
            return Path(projects[name] or path).expanduser()
        raise MemorySettingsError(
            f"项目「{name}」在 bm 命令执行后仍不在 config.json 里，知识库无法挂载"
        )


def _bm_env() -> dict[str, str]:
    """bm 子进程环境：显式带上本体目录，把 HOME 对齐到 bm 的安装位置。

    ``BASIC_MEMORY_CONFIG_DIR`` 是 basic-memory 官方的「换库」开关；
    ``bm_config_dir()`` 已经解析了「平台设置 → 环境变量 → bm HOME」的优先级，
    这里把它显式传给子进程 —— 否则设置了本体目录之后，bm 仍会去默认位置
    开库（平台与 bm 两个进程各自看一个库，写进哪个取决于谁先起）。
    HOME 对齐保持不变：bm 的安装位置（可执行文件 / venv）与库的位置无关。
    """
    env = {**os.environ}
    # 管理命令（config / project / doctor）不是 MCP 服务：MCP 的项目约束
    # 不应该影响它们，否则 `bm project info <其它项目>` 会被误判成 Project not found。
    env.pop("BASIC_MEMORY_MCP_PROJECT", None)
    env.pop("BASIC_MEMORY_MCP_PROJECTS", None)
    env["BASIC_MEMORY_CONFIG_DIR"] = str(bm_config_dir())
    if (os.environ.get("BASIC_MEMORY_CONFIG_DIR") or "").strip():
        # 部署已显式指定换库位置：尊重它，不再改 HOME。
        return env
    home = bm_home()
    if home is not None:
        env["HOME"] = str(home)
    return env


# --- 一键安装 ---------------------------------------------------------------------


def _find_uv() -> str:
    """定位 uv 可执行文件（bm 由它安装）；找不到时报中文错误。"""
    home = Path(os.environ.get("HOME") or "~").expanduser()
    for candidate in (
        shutil.which("uv"),
        "/app/data/home/.local/bin/uv",
        str(home / ".local" / "bin" / "uv"),
    ):
        if not candidate:
            continue
        path = Path(candidate)
        try:
            if path.is_file() and path.stat().st_mode & 0o111:
                return candidate
        except OSError:
            continue
    raise MemorySettingsError(
        "找不到 uv 命令：无法代为安装 Basic Memory。"
        "请先安装 uv（curl -LsSf https://astral.sh/uv/install.sh | sh），"
        "或手动执行：uv tool install basic-memory"
    )


async def _proxy_for_install() -> str | None:
    """一键安装要走的代理地址（没有则 None）。

    安装是平台级动作（不属于任何内核），所以只认「设置 · 网络代理」里的全局代理。
    优先级与容器启动脚本一致：全局代理 > 显式 HTTP(S)_PROXY（已在服务环境里，直接继承）
    > 部署侧的 ``CODA_INSTALL_PROXY``。读设置失败按无代理处理：一次安装不该因为
    代理设置读不到而中止。
    """
    proxy: str | None = None
    try:
        async with SessionLocal() as session:
            proxy = await kernel_network.global_proxy_url(session)
    except Exception:  # noqa: BLE001 - 测试 / 数据库未就绪时按无代理处理
        logger.debug("读取记忆系统安装代理失败，按无代理处理", exc_info=True)
    if proxy:
        return proxy
    # 服务环境里已经有标准代理变量时，让继承来的值生效，不再叠加 CODA_INSTALL_PROXY。
    if any(os.environ.get(key) for key in kernel_network.PROXY_ENV_KEYS):
        return None
    return (os.environ.get(_INSTALL_PROXY_ENV) or "").strip() or None


async def _install_env() -> dict[str, str]:
    """一键安装子进程的环境：继承服务环境、对齐 HOME，并按需注入网络代理。"""
    env = {**os.environ}
    # 装到 bm 的 HOME（容器里是 /app/data/home）而不是进程管理器给的服务 HOME，
    # 否则 uv 会把 bm 装到 /root/.local，容器重建或换启动方式就找不到了。
    home = bm_home()
    if home is not None:
        env["HOME"] = str(home)
    proxy = await _proxy_for_install()
    if proxy:
        # 安装类命令连 git 配置一起写：uv 解析依赖时可能走 git。
        kernel_network.set_proxy_env(env, proxy)
        logger.info("记忆系统一键安装使用网络代理")
    return env


async def install_basic_memory() -> AsyncIterator[str]:
    """用受控子进程执行 `uv tool install basic-memory`，逐行产出安装输出。

    结束时再探测一次 bm：安装成功（能找到 bm）即返回 ``installed: true``，
    调用方据此刷新面板。子进程合并 stderr 到 stdout、超时受限（铁律 10），
    命令与参数都是常量，不存在注入面。设了网络代理时安装命令也走代理。
    """
    uv = _find_uv()
    env = await _install_env()
    try:
        process = await asyncio.create_subprocess_exec(
            uv,
            "tool",
            "install",
            "basic-memory",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
    except OSError as exc:
        raise MemorySettingsError(f"无法启动 uv 命令：{exc}") from exc

    deadline = asyncio.get_event_loop().time() + _INSTALL_TIMEOUT_SECONDS
    timed_out = False
    try:
        assert process.stdout is not None
        reader = process.stdout
        while True:
            if asyncio.get_event_loop().time() > deadline:
                timed_out = True
                break
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            if not raw:
                break
            text = raw.decode("utf-8", "replace").rstrip()
            if text:
                yield text
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if timed_out:
        raise MemorySettingsError(
            f"安装超时（>{_INSTALL_TIMEOUT_SECONDS}s）：uv 下载受阻或网络太慢；"
            "可设置代理后重试，或手动执行：uv tool install basic-memory"
        )
    if process.returncode != 0:
        raise MemorySettingsError(f"安装失败（退出码 {process.returncode}）：请查看上方输出定位原因")
    # 安装命令成功了也要实证：bm 真能被找到才算装上（PATH 可能不含 uv 的 bin 目录）。
    try:
        find_bm()
    except MemoryNotInstalledError as exc:
        raise MemorySettingsError(
            "uv 已装完，但平台进程仍找不到 bm —— 可能 PATH 不含 uv 的安装目录。"
            f"可给服务设 CODA_BM_PATH 显式指定（{exc}）"
        ) from exc
    invalidate_config_cache()
    yield "installed: true"


async def _run(args: list[str], *, timeout: int = _TIMEOUT_SECONDS) -> str:
    """跑一条 `bm` 子命令并返回 stdout；未安装/失败时抛中文错误。"""
    bm = find_bm()
    try:
        process = await asyncio.create_subprocess_exec(
            bm,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_bm_env(),
        )
    except OSError as exc:
        raise MemorySettingsError(f"无法启动 bm 命令：{exc}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise MemorySettingsError(f"bm {' '.join(args)} 超时（>{timeout}s）") from None
    if process.returncode != 0:
        detail = (
            stderr.decode("utf-8", "replace").strip()
            or stdout.decode("utf-8", "replace").strip()
        )
        raise MemorySettingsError(f"bm {' '.join(args)} 失败：{detail}")
    return stdout.decode("utf-8", "replace")


def _is_secret(key: str) -> bool:
    lower = key.lower()
    return any(marker in lower for marker in _SECRET_MARKERS)


def _mask(value: str | None) -> str | None:
    if not value:
        return value
    if len(value) <= 6:
        return "•" * len(value)
    return f"{value[:3]}{'•' * 6}{value[-3:]}"


def _normalize(value: str) -> str | None:
    """把 bm 输出里的「(not set)」归一成 None；其余原样。"""
    if value is None or value == "(not set)" or value == "":
        return None
    return value


async def _load_config_items() -> list[MemoryConfigItem]:
    """跑一次 `bm config list --json` 并解析（值已归一、敏感项已脱敏）。"""
    raw = await _run(["config", "list", "--json"])
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MemorySettingsError(f"bm config list 输出无法解析：{exc}") from exc
    result: list[MemoryConfigItem] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "")
        if not key:
            continue
        value = _normalize(str(item.get("value") or "") or None)
        source = str(item.get("source") or "file")
        if _is_secret(key):
            value = _mask(value)
        result.append(MemoryConfigItem(key=key, value=value, source=source))
    return result


async def _refresh_config_background() -> None:
    """后台重跑一次 bm config list 刷新缓存（stale-while-revalidate 的后台半边）。

    失败只记日志：调用方已经拿到了旧值，后台刷新失败不能打扰用户。
    """
    global _config_refreshing, _config_cache
    try:
        items = await _load_config_items()
        _config_cache = (asyncio.get_running_loop().time(), items)
    except MemorySettingsError:
        logger.debug("记忆系统配置后台刷新跳过", exc_info=True)
    except Exception:  # noqa: BLE001 - 后台刷新失败不能影响任何请求
        logger.warning("记忆系统配置后台刷新异常", exc_info=True)
    finally:
        _config_refreshing = False


async def list_config_with_refreshing(
    *, force: bool = False
) -> tuple[list[MemoryConfigItem], bool]:
    """读全量配置，并告知调用方是否触发了后台刷新。

    返回 ``(items, refreshing)``：缓存新鲜时 ``refreshing=False``；缓存过期
    （stale-while-revalidate）时立即返回旧值并起后台任务重跑 bm，``refreshing=True``
    供前端在后台刷新完成后静默补拉；``force=True`` 同步重跑。
    """
    global _config_cache, _config_refreshing
    now = asyncio.get_running_loop().time()
    if not force and _config_cache is not None:
        cached_at, cached_items = _config_cache
        if now - cached_at <= _CONFIG_CACHE_TTL_SECONDS:
            return list(cached_items), False
        # 缓存过期：先把旧值给出去（面板秒开），后台再刷新缓存。
        if not _config_refreshing:
            _config_refreshing = True
            task = asyncio.get_running_loop().create_task(_refresh_config_background())
            _config_refresh_tasks.add(task)
            task.add_done_callback(_config_refresh_tasks.discard)
        return list(cached_items), True
    items = await _load_config_items()
    _config_cache = (asyncio.get_running_loop().time(), items)
    return list(items), False


async def list_config(*, force: bool = False) -> list[MemoryConfigItem]:
    """`bm config list --json` 的解析结果（值已归一、敏感项已脱敏）。

    ``force=False`` 时命中 5 分钟进程内缓存，过期时先回旧值、后台刷新
    （stale-while-revalidate）；``force=True``（写操作 / 手动刷新）一定会重新起子进程。
    """
    items, _ = await list_config_with_refreshing(force=force)
    return items


async def get_config(key: str, *, force: bool = False) -> MemoryConfigItem:
    """读单个配置；敏感键只回掩码。

    `bm config get` 的输出是人类可读格式（不适合程序解析）；list 已经带了全量值，
    这里直接在 list 结果里查，不重复起子进程。
    """
    for item in await list_config(force=force):
        if item.key == key:
            return item
    return MemoryConfigItem(key=key, value=None, source="file")


async def set_config(key: str, value: str) -> MemoryConfigItem:
    """写单个配置（走 Pydantic 校验，非法值会被 bm 拒绝并抛中文错误）。"""
    if key == "semantic_embedding_provider":
        value = value.strip().lower()
        if value not in _EMBEDDING_PROVIDERS:
            raise MemorySettingsError(
                "嵌入提供商必须是 fastembed / openai / litellm 三者之一；"
                "云端 API 请填 openai 或 litellm，不要填「云端 api」这类中文描述"
            )
    # 敏感键只在「真的换了新值」时才写：界面回显的是掩码，原样写回去会污染配置。
    if _is_secret(key):
        current = await get_config(key, force=True)
        if value and set(value) <= {"•"}:
            return current
    await _run(["config", "set", key, value])
    invalidate_config_cache()
    logger.info("bm config set %s（记忆系统设置已更新）", key)
    return await get_config(key, force=True)


async def unset_config(key: str) -> MemoryConfigItem:
    """恢复单个配置为默认值。"""
    await _run(["config", "unset", key])
    invalidate_config_cache()
    logger.info("bm config unset %s（记忆系统设置已恢复默认）", key)
    return await get_config(key, force=True)


async def warm_config_cache() -> None:
    """服务启动后在后台预热配置缓存，第一次打开面板也能秒开。"""
    try:
        await list_config(force=True)
    except MemorySettingsError:
        # 未安装 / bm 环境异常：面板会走安装引导，预热失败不影响服务。
        logger.debug("记忆系统配置缓存预热跳过", exc_info=True)
    except Exception:  # noqa: BLE001 - 预热失败不能影响服务启动
        logger.warning("记忆系统配置缓存预热异常", exc_info=True)


async def doctor(*, self_test: bool = True) -> dict:
    """`bm doctor` 的健康检查（返回原始输出，界面直接展示）。

    ``self_test=False`` 走 ``--skip-self-test``：跳过 embedding 索引 / 检索自检，
    实测从 20~25 秒降到 5~6 秒，界面按需检查时默认用它，避免 120 秒超时。
    """
    args = ["doctor"]
    if not self_test:
        args.append("--skip-self-test")
    raw = await _run(args, timeout=_DOCTOR_TIMEOUT_SECONDS)
    return {"output": raw.strip()}


async def storage_stats() -> dict:
    """记忆库存储概览：项目数 / 数据库路径 / 大小（不跑 bm 子进程，毫秒级）。"""
    db_path = bm_config_dir() / "memory.db"
    size = 0
    if db_path.exists():
        with contextlib.suppress(OSError):
            size = db_path.stat().st_size
    return {
        "database_path": str(db_path) if db_path.exists() else None,
        "database_size": size,
        # 以 config.json 的项目注册为准，避免 `bm project list` 的 1~2 秒启动成本。
        "project_count": len(_config_projects()),
    }


async def quick_health() -> dict:
    """面板首屏用的轻量健康检查：只做文件系统 / config.json 读取。"""
    find_bm()  # 未安装时抛 MemoryNotInstalledError，由接口层转成安装引导
    return await storage_stats()


def bm_python() -> str:
    """bm 所在 venv 的 Python 解释器（用来跑 bm 自己的 embedding provider）。"""
    bm = Path(find_bm()).resolve()
    name = "python.exe" if os.name == "nt" else "python"
    candidate = bm.parent / name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    try:
        first = bm.read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError):
        first = ""
    if first.startswith("#!"):
        parts = first[2:].strip().split()
        if parts:
            found = (
                shutil.which(parts[1])
                if os.path.basename(parts[0]) == "env" and len(parts) > 1
                else parts[0]
            )
            if found and Path(found).is_file():
                return found
    raise MemorySettingsError("找不到 Basic Memory 的 Python 解释器，无法测试向量模型")


def _last_json_line(raw: str) -> dict | None:
    """从子进程输出里取最后一行 JSON（bm 可能把日志写到 stdout/stderr）。"""
    for line in reversed(raw.splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return None


async def test_embedding_model() -> dict:
    """用 bm 自己的配置做一次真实向量化，验证云端模型 / 密钥 / 地址是否可用。

    返回 ``{ok, provider, model, dimensions, identity, elapsed_ms}`` 或
    ``{ok: false, error}``；只返回维度与耗时，绝不返回向量内容或密钥。
    """
    python = bm_python()
    env = _bm_env()
    env.setdefault("NO_COLOR", "1")
    proxy = await _proxy_for_install()
    if proxy:
        # 云端向量接口同样走「设置 · 网络代理」。
        kernel_network.set_proxy_env(env, proxy)
    try:
        process = await asyncio.create_subprocess_exec(
            python,
            "-c",
            _EMBEDDING_PROBE_SCRIPT,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except OSError as exc:
        raise MemorySettingsError(f"无法启动 Basic Memory 的 Python：{exc}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=_EMBEDDING_TEST_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise MemorySettingsError(
            f"向量模型测试超时（>{_EMBEDDING_TEST_TIMEOUT_SECONDS}s）："
            "检查 API 地址、网络代理与密钥是否正确"
        ) from None
    if process.returncode != 0:
        detail = (
            stderr.decode("utf-8", "replace").strip()
            or stdout.decode("utf-8", "replace").strip()
        )
        last = detail.splitlines()[-1] if detail else f"退出码 {process.returncode}"
        raise MemorySettingsError(f"向量模型测试失败：{last}")
    data = _last_json_line(stdout.decode("utf-8", "replace"))
    if data is None:
        raise MemorySettingsError("向量模型测试没有返回可解析的结果")
    error = str(data.get("error") or "")
    if "Unsupported semantic embedding provider" in error:
        data["error"] = (
            "嵌入提供商不支持：必须是 fastembed / openai / litellm 三者之一；"
            "云端 API 请填 openai 或 litellm，不要填「云端 api」这类中文描述"
        )
    return data


async def stream_reindex(project: str) -> AsyncIterator[str]:
    """重建一个项目的向量索引（`bm reindex --embeddings --project <name>`）。

    逐行产出输出，供接口用 SSE 回显；完成后清掉向量状态缓存。
    命令与参数均来自受控列表，项目名会先对照 config.json，不存在直接拒绝。
    """
    name = (project or "").strip()
    if not name or name not in _config_projects():
        raise MemorySettingsError(f"项目不存在：{project}")
    await ensure_project(name)
    bm = find_bm()
    try:
        process = await asyncio.create_subprocess_exec(
            bm,
            "reindex",
            "--embeddings",
            "--project",
            name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=_bm_env(),
        )
    except OSError as exc:
        raise MemorySettingsError(f"无法启动 bm reindex：{exc}") from exc
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _REINDEX_TIMEOUT_SECONDS
    timed_out = False
    try:
        assert process.stdout is not None
        while True:
            if loop.time() > deadline:
                timed_out = True
                break
            try:
                raw = await asyncio.wait_for(process.stdout.readline(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            if not raw:
                break
            text = raw.decode("utf-8", "replace").rstrip()
            if text:
                yield text
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if timed_out:
        raise MemorySettingsError(
            f"重建索引超时（>{_REINDEX_TIMEOUT_SECONDS}s）："
            "可稍后重试，或在服务器手动执行 bm reindex --embeddings"
        )
    if process.returncode != 0:
        raise MemorySettingsError(f"重建索引失败（退出码 {process.returncode}）：请查看上方输出")
    invalidate_embedding_status_cache()
    yield "索引重建完成"


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None


async def embedding_status(*, force: bool = False) -> dict:
    """当前向量配置 + 各项目索引状态（是否已按当前模型重建索引）。"""
    global _embedding_status_cache
    now = asyncio.get_running_loop().time()
    if not force and _embedding_status_cache is not None:
        cached_at, cached = _embedding_status_cache
        if now - cached_at <= _EMBEDDING_STATUS_CACHE_TTL_SECONDS:
            return cached
    items = {item.key: item for item in await list_config()}

    def value(key: str) -> str | None:
        item = items.get(key)
        return item.value if item is not None else None

    provider_raw = value("semantic_embedding_provider")
    provider = (provider_raw or "").strip().lower()
    config_error = None
    if provider and provider not in _EMBEDDING_PROVIDERS:
        config_error = (
            f"嵌入提供商「{provider_raw}」不支持；必须是 fastembed / openai / litellm。"
            "云端 API 请填 openai 或 litellm，不要填中文描述。"
        )
    config = {
        "provider": provider_raw,
        "model": value("semantic_embedding_model"),
        "error": config_error,
        "api_base": value("semantic_embedding_api_base"),
        "api_key_preview": value("semantic_embedding_api_key"),
        "api_key_set": bool(value("semantic_embedding_api_key")),
        "dimensions": _int_or_none(value("semantic_embedding_dimensions")),
        "document_prefix_set": bool(value("semantic_embedding_document_prefix")),
        "query_prefix_set": bool(value("semantic_embedding_query_prefix")),
        "batch_size": _int_or_none(value("semantic_embedding_batch_size")),
        "request_concurrency": _int_or_none(
            value("semantic_embedding_request_concurrency")
        ),
    }
    if config_error:
        # 提供商本身不合法时，project info 必然失败；直接返回配置错误。
        result = {"config": config, "projects": []}
        _embedding_status_cache = (now, result)
        return result

    names = list(_config_projects())
    if any(not _project_in_db(name) for name in names):
        # 配置里有、数据库没有：先跑一次 bm 的项目对账，再查 project info。
        try:
            await list_projects()
        except MemorySettingsError as exc:
            logger.warning("知识库项目对账失败：%s", exc)

    async def inspect_project(name: str) -> dict:
        try:
            raw = await _run(["project", "info", name, "--json"], timeout=60)
            data = json.loads(raw)
        except (MemorySettingsError, json.JSONDecodeError) as exc:
            message = str(exc)
            if "Project not found" in message:
                message = (
                    f"项目「{name}」未在 Basic Memory 中登记（可能在 config.json 里，"
                    "但索引层还没有；也可能是项目已删除）"
                )
            return {"name": name, "error": message}
        status = data.get("embedding_status") if isinstance(data, dict) else None
        if not isinstance(status, dict):
            status = {}
        return {
            "name": name,
            "provider": status.get("embedding_provider"),
            "model": status.get("embedding_model"),
            "dimensions": status.get("embedding_dimensions"),
            "total_embeddings": status.get("total_embeddings"),
            "total_chunks": status.get("total_chunks"),
            "reindex_recommended": bool(status.get("reindex_recommended")),
            "reindex_reason": status.get("reindex_reason"),
            "semantic_search_enabled": bool(status.get("semantic_search_enabled")),
            "vector_runtime_available": bool(status.get("vector_runtime_available")),
        }

    projects = await asyncio.gather(*(inspect_project(name) for name in names))
    result = {"config": config, "projects": list(projects)}
    _embedding_status_cache = (now, result)
    return result


def items_view(items: list[MemoryConfigItem]) -> list[dict]:
    """给接口的只读视图。"""
    return [
        {"key": item.key, "value": item.value, "source": item.source} for item in items
    ]


__all__ = [
    "MemoryConfigItem",
    "MemorySettingsError",
    "NOTES_ROOT_SETTING",
    "STATE_ROOT_SETTING",
    "bm_config_dir",
    "bm_home",
    "bm_python",
    "default_notes_root",
    "default_state_root",
    "doctor",
    "effective_notes_root",
    "embedding_status",
    "ensure_project",
    "find_bm",
    "get_config",
    "install_basic_memory",
    "invalidate_config_cache",
    "invalidate_embedding_status_cache",
    "items_view",
    "list_config",
    "list_config_with_refreshing",
    "list_projects",
    "notes_path",
    "project_directory",
    "quick_health",
    "read_notes_root",
    "read_state_root_sync",
    "set_config",
    "set_notes_root",
    "set_state_root",
    "storage_stats",
    "storage_view",
    "stream_reindex",
    "supports_plural_project_constraint",
    "test_embedding_model",
    "unset_config",
    "validate_notes_root",
    "validate_state_root",
    "warm_config_cache",
]
