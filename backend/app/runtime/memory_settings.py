"""记忆系统设置：Basic Memory 的 `bm config` 外壳封装。

设计原则（见 docs/计划任务/basic-memory-layering-plan.md §P3）：

* **外壳模式，不碰 basic-memory 源码**：所有读写都通过 `bm config list/get/set/unset`
  子进程完成，`uv tool upgrade basic-memory` 之后依然零痛；
* **只认标准 key**：按前缀动态发现字段（`semantic_embedding_*` 等），上游新增
  字段自动出现，改名 / 删除的字段读不到就隐藏，不硬编码清单；
* **敏感字段脱敏**：`api_key` 一类只回掩码，明文永不下发；
* **改完要重启**：`bm` 的 MCP 进程只在启动时读配置，界面提供「保存并重启」提示。

为什么在 runtime 层而不是适配器：Basic Memory 是平台级共享的记忆基础设施
（MCP 服务器条目在「MCP」页统一编目），不属于任何一个内核适配器的知识。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

#: 视为敏感的配置键（值只回掩码，明文永不出接口）。
_SECRET_MARKERS = ("api_key", "token", "secret", "password")

#: 子进程超时（秒）：bm config 是本地命令，正常秒回；卡住说明环境有问题。
_TIMEOUT_SECONDS = 30

#: 安装超时（秒）：uv 要下载包，比本地命令慢得多，给足网络时间。
_INSTALL_TIMEOUT_SECONDS = 600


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


async def install_basic_memory() -> AsyncIterator[str]:
    """用受控子进程执行 `uv tool install basic-memory`，逐行产出安装输出。

    结束时再探测一次 bm：安装成功（能找到 bm）即返回 ``installed: true``，
    调用方据此刷新面板。子进程合并 stderr 到 stdout、超时受限（铁律 10），
    命令与参数都是常量，不存在注入面。
    """
    uv = _find_uv()
    try:
        process = await asyncio.create_subprocess_exec(
            uv,
            "tool",
            "install",
            "basic-memory",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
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
    yield "installed: true"


async def _run(args: list[str]) -> str:
    """跑一条 `bm` 子命令并返回 stdout；未安装/失败时抛中文错误。"""
    bm = find_bm()
    try:
        process = await asyncio.create_subprocess_exec(
            bm,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise MemorySettingsError(f"无法启动 bm 命令：{exc}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise MemorySettingsError(f"bm {' '.join(args)} 超时（>{_TIMEOUT_SECONDS}s）") from None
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


async def list_config() -> list[MemoryConfigItem]:
    """`bm config list --json` 的解析结果（值已归一、敏感项已脱敏）。"""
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


async def get_config(key: str) -> MemoryConfigItem:
    """读单个配置；敏感键只回掩码。

    `bm config get` 的输出是人类可读格式（不适合程序解析）；list 已经带了全量值，
    这里直接在 list 结果里查，不重复起子进程。
    """
    for item in await list_config():
        if item.key == key:
            return item
    return MemoryConfigItem(key=key, value=None, source="file")


async def set_config(key: str, value: str) -> MemoryConfigItem:
    """写单个配置（走 Pydantic 校验，非法值会被 bm 拒绝并抛中文错误）。"""
    # 敏感键只在「真的换了新值」时才写：界面回显的是掩码，原样写回去会污染配置。
    current = await get_config(key)
    if _is_secret(key) and value and set(value) <= {"•"}:
        return current
    await _run(["config", "set", key, value])
    logger.info(f"bm config set {key}（记忆系统设置已更新）")
    return await get_config(key)


async def unset_config(key: str) -> MemoryConfigItem:
    """恢复单个配置为默认值。"""
    await _run(["config", "unset", key])
    logger.info(f"bm config unset {key}（记忆系统设置已恢复默认）")
    return await get_config(key)


async def doctor() -> dict:
    """`bm doctor` 的健康检查（返回原始输出，界面直接展示）。"""
    raw = await _run(["doctor"])
    return {"output": raw.strip()}


async def storage_stats() -> dict:
    """记忆库存储概览：项目数 / 数据库路径 / 大小。"""
    config_dir = Path("/app/data/home/.basic-memory")
    db_path = config_dir / "memory.db"
    stats: dict = {
        "database_path": str(db_path) if db_path.exists() else None,
        "database_size": db_path.stat().st_size if db_path.exists() else 0,
    }
    try:
        raw = await _run(["project", "list", "--json"])
        projects = json.loads(raw) or []
        stats["project_count"] = len(projects)
    except (MemorySettingsError, json.JSONDecodeError):
        stats["project_count"] = None
    return stats


def items_view(items: list[MemoryConfigItem]) -> list[dict]:
    """给接口的只读视图。"""
    return [
        {"key": item.key, "value": item.value, "source": item.source} for item in items
    ]


__all__ = [
    "MemoryConfigItem",
    "MemorySettingsError",
    "doctor",
    "find_bm",
    "get_config",
    "install_basic_memory",
    "items_view",
    "list_config",
    "set_config",
    "storage_stats",
    "unset_config",
]
