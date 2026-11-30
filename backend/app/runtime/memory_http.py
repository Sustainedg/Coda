"""Basic Memory 的常驻 HTTP MCP 服务（共享库专用）。

为什么需要它：stdio 模式下每次智能体运行都要重新拉起 ``bm mcp``，而 bm 启动时
要初始化数据库、项目、embedding 模型，实测约 4~6 秒；对话每一轮都重启一次就表现为
「等知识库连上」很久。streamable-http 模式可以把 bm 进程常驻，启动一次之后每轮连接
都是毫秒级。

只给**共享库**用：一个进程约 230MB，私有库按智能体各起一个不值得；私有模式继续走
stdio（隔离性最好，且启用私有库的智能体通常不多）。

安全边界：只监听回环地址；不同项目通过环境约束在进程级隔离。
"""
from __future__ import annotations

import atexit
import asyncio
import contextlib
import logging
import os
import socket
from dataclasses import dataclass

import httpx

from .. import knowledge_base
from ..egress import egress_mode
from . import memory_settings

logger = logging.getLogger(__name__)

#: 首次启动要等 bm 初始化完（实测 4~7 秒），给足余量。
_READY_TIMEOUT_SECONDS = 45

#: 关掉常驻模式（排障用）：CODA_MEMORY_HTTP_MCP=0。
_DISABLE_ENV = "CODA_MEMORY_HTTP_MCP"


@dataclass(slots=True)
class _Server:
    process: asyncio.subprocess.Process
    url: str


_server: _Server | None = None
_start_lock: asyncio.Lock | None = None


def enabled() -> bool:
    value = (os.environ.get(_DISABLE_ENV) or "1").strip().lower()
    return value not in {"0", "false", "off", "no"}


def _lock() -> asyncio.Lock:
    """延迟创建锁：避免模块导入时绑定事件循环（测试会换 loop）。"""
    global _start_lock
    if _start_lock is None:
        _start_lock = asyncio.Lock()
    return _start_lock


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _env() -> dict[str, str]:
    env = {**os.environ}
    # 约束由本进程按共享库重新设置，先清掉服务环境可能残留的旧值。
    env.pop("BASIC_MEMORY_MCP_PROJECT", None)
    env.pop("BASIC_MEMORY_MCP_PROJECTS", None)
    env["BASIC_MEMORY_CONFIG_DIR"] = str(memory_settings.bm_config_dir())
    home = memory_settings.bm_home()
    if home is not None:
        env["HOME"] = str(home)
    for key in ("HF_ENDPOINT", "HF_HOME"):
        value = (os.environ.get(key) or "").strip()
        if value:
            env[key] = value
    return env


async def _ready(url: str, process: asyncio.subprocess.Process) -> bool:
    """等 HTTP 服务真正能响应 initialize（端口打开不等于 lifespan 初始化完）。"""
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "coda-readiness", "version": "0"},
        },
    }
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _READY_TIMEOUT_SECONDS
    async with httpx.AsyncClient(timeout=3.0) as client:
        while loop.time() < deadline:
            if process.returncode is not None:
                return False
            try:
                response = await client.post(url, headers=headers, json=payload)
                # 端口可能被别的进程抢到；确认返回的确实是 Basic Memory。
                if response.status_code < 500 and "Basic Memory" in response.text:
                    return True
            except (httpx.HTTPError, OSError):
                # 服务还没起来，继续轮询。
                continue
            await asyncio.sleep(0.2)
    return False


async def _stop(server: _Server) -> None:
    if server.process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        server.process.terminate()
    try:
        await asyncio.wait_for(server.process.wait(), timeout=5)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            server.process.kill()
        with contextlib.suppress(Exception):
            await server.process.wait()


async def shared_url() -> str | None:
    """返回共享库的 HTTP MCP 地址；启动失败返回 None（调用方回落到 stdio）。"""
    if not enabled():
        return None
    if egress_mode() != "off":
        # 出口过滤会注入 blackhole 代理，HTTP MCP 的本地回环连接可能被误伤；
        # 这种情况用 stdio 更稳（不需要网络）。
        return None
    async with _lock():
        global _server
        if _server is not None and _server.process.returncode is None:
            return _server.url
        if _server is not None:
            await _stop(_server)
            _server = None
        try:
            bm = memory_settings.find_bm()
        except memory_settings.MemoryNotInstalledError:
            return None
        port = _free_port()
        env = _env()
        # 与 stdio 模式同一套约束：补丁在就用复数（main + agent-shared），否则单项目兜底。
        if await memory_settings.supports_plural_project_constraint():
            env["BASIC_MEMORY_MCP_PROJECTS"] = ",".join(knowledge_base.SHARED_PROJECTS)
        else:
            env["BASIC_MEMORY_MCP_PROJECT"] = knowledge_base.SHARED_PROJECT
        log_path = memory_settings.bm_config_dir() / "http-mcp.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            # 简单轮转：超过 5MB 就留一份上一轮日志，避免长期运行把磁盘写满。
            if log_path.exists() and log_path.stat().st_size > 5 * 1024 * 1024:
                with contextlib.suppress(OSError):
                    log_path.replace(log_path.with_suffix(".log.1"))
            log_file = open(log_path, "ab")
        except OSError:
            log_file = None
        try:
            process = await asyncio.create_subprocess_exec(
                bm,
                "mcp",
                "--transport",
                "streamable-http",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                stdout=log_file if log_file is not None else asyncio.subprocess.DEVNULL,
                stderr=log_file if log_file is not None else asyncio.subprocess.DEVNULL,
                env=env,
            )
        except OSError as exc:
            logger.warning("记忆知识库 HTTP MCP 启动失败，回落到 stdio：%s", exc)
            return None
        finally:
            if log_file is not None:
                log_file.close()
        url = f"http://127.0.0.1:{port}/mcp"
        server = _Server(process=process, url=url)
        _server = server
        try:
            ready = await _ready(url, process)
        except BaseException:
            # 预热任务被取消 / 轮询异常：别留下孤儿进程。
            await _stop(server)
            _server = None
            raise
        if not ready:
            logger.warning("记忆知识库 HTTP MCP 未在 %ss 内就绪，回落到 stdio", _READY_TIMEOUT_SECONDS)
            await _stop(server)
            _server = None
            return None
        logger.info("记忆知识库 HTTP MCP 已就绪：%s（pid=%s）", url, process.pid)
        return url


async def shutdown() -> None:
    """服务停止时收掉常驻进程。"""
    global _server
    async with _lock():
        server, _server = _server, None
        if server is not None:
            await _stop(server)


def _atexit_stop() -> None:  # pragma: no cover - 进程异常退出时的兜底
    server = _server
    if server is not None and server.process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            server.process.terminate()


atexit.register(_atexit_stop)

__all__ = ["enabled", "shared_url", "shutdown"]
