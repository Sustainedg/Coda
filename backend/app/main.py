"""FastAPI 应用入口。"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlmodel import select
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__, collab
from . import backup as backup_service
from .agents import all_agents
from .im import im_manager
from .api import api_router
from .models import AgentProfile
from .bootstrap import (
    active_admin,
    backfill_agent_memory,
    backfill_ownership,
    ensure_default_agent,
    ensure_desktop_owner,
    ensure_local_device,
    migrate_legacy_runtime_ids,
    seed_if_empty,
    seed_initial_admin,
)
from . import model_catalog
from .db import SessionLocal, init_db
from .devices import service as device_service
from .lan_guard import LanGuardMiddleware
from .runtime import agent_memory
from .runtime import availability as availability_service
from .runtime import custom_kernels
from .runtime import mcp as mcp_service
from .runtime import memory_settings
from .runtime import skills as skill_service
from .settings import get_settings
from .transport.gzip import SSEExemptGZipMiddleware
from .warmup import warmup_state

logger = logging.getLogger("coda")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
# httpx 在 INFO 级别会把**完整请求 URL** 打进日志。Telegram 的 bot token 在路径里
# （``/bot<id>:<token>/``）、钉钉 / 飞书的凭据曾以 query 形式出现，因此把它的日志压到
# WARNING：正常请求不再回显 URL，真正的错误仍会由适配器产出可读的 error 状态。
logging.getLogger("httpx").setLevel(logging.WARNING)

FRONTEND_DIST = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"

#: 少数静态资源的 MIME 需要显式指定：宿主机不一定装了完整的 mime 表（Python 3.11 的
#: ``mimetypes`` 在部分发行版上查不到 WebP），否则会按 ``text/plain`` 下发，浏览器开了
#: ``nosniff`` 就画不出图。内置头像包全是 WebP。
STATIC_MEDIA_TYPES = {".webp": "image/webp"}


async def _start_im() -> None:
    """启动时把已启用的 IM 连接接上；单条连不上只记状态，不拦服务启动。"""
    try:
        await im_manager.start_all()
    except Exception:  # noqa: BLE001 - IM 是旁路，不能因为连不上就起不来服务
        logger.warning("IM 连接启动失败，可在对应智能体设定页的「IM」标签里重试", exc_info=True)


async def _scan_skills(session) -> None:
    """启动时把各内核的技能同步进统一目录；失败不影响服务启动。

    先让各内核把自己的**内置技能**落盘（:meth:`AgentDefinition.seed_skills`），
    再统一编目 —— 否则内核刚装好、还没人跑过它时，「技能」页只有市场技能，
    看不到内核自带的那批。播种走线程（会起子进程），绝不阻塞事件循环。
    """
    for definition in all_agents():
        try:
            actions = await asyncio.to_thread(definition.seed_skills)
            if actions:
                logger.info("内核 %s 播种内置技能：%s", definition.id, "；".join(actions))
        except Exception:  # noqa: BLE001 - 播种是尽力而为，失败只少几个技能
            logger.warning("内核 %s 播种内置技能失败", definition.id, exc_info=True)
    try:
        result = await skill_service.rescan(session)
        summary = (
            f"技能编目完成：新增 {result['added']}、更新 {result['updated']}、"
            f"清理已消失 {result['removed']}、解除分配 {result['unassigned']}、"
            f"保留失效 {result['missing']}、共 {result['total']}"
        )
        logger.info("%s", summary)
    except Exception:  # noqa: BLE001 - 界面里还有「重新扫描」按钮可以重试
        logger.warning("技能编目失败，可在「技能」页点击重新扫描重试", exc_info=True)


# ---- P1 启动预热（warmup）：重活后台化，health 秒级可用 -------------------
# 状态单例在 `warmup.py`（叶子模块）：`api/system.py` 读它不能反向 import 本文件。


async def _run_warmup_step(
    name: str,
    coro_factory: Callable[[], Awaitable[None]],
) -> None:
    """执行一个预热步骤：更新状态 → 记耗时 → 异常只记录不上抛（预热永不拦启动）。"""
    warmup_state.current = name
    started = time.monotonic()
    try:
        await coro_factory()
        logger.info("预热完成 %s（%.2fs）", name, time.monotonic() - started)
    except Exception:  # noqa: BLE001 - 每一步都失败可重试（页面手动刷新兜底），不能拖垮服务
        logger.warning(
            "预热失败 %s（%.2fs），可稍后手动重试",
            name,
            time.monotonic() - started,
            exc_info=True,
        )
    finally:
        if warmup_state.current == name:
            warmup_state.current = None


async def _background_warmup() -> None:
    """P1 后台预热串行队列：技能扫描 / 内置 MCP / 协作恢复。

    每一步都**自建 SessionLocal**——lifespan 里那个 session 随 `async with` 退出
    已关闭，捕获复用必现 InvalidRequestError（方案 §6.3 的必踩坑）。
    步骤间串行：它们都要写库 / 起内核子进程，并行会抢 SQLite 写锁与 CPU。
    """
    warmup_state.done = False
    warmup_state.started_at = datetime.now(timezone.utc).isoformat()

    async def scan_skills() -> None:
        async with SessionLocal() as session:
            await _scan_skills(session)

    async def seed_builtin_mcp() -> None:
        async with SessionLocal() as session:
            added = await mcp_service.ensure_builtin_servers_for_all(session)
        if added:
            logger.info("内置 MCP 播种完成：新增 %s 个", added)

    async def recover_collab() -> None:
        async with SessionLocal() as session:
            pinned = await collab.backfill_run_graphs(session)
            if pinned:
                logger.info("协作：%s 次老运行补上了编排图快照", pinned)
            recovered = await collab.recover_interrupted(session)
            if recovered:
                logger.info("协作：%s 次运行因重启被标记为 interrupted", recovered)

    await _run_warmup_step("skills", scan_skills)
    await _run_warmup_step("builtin-mcp", seed_builtin_mcp)
    await _run_warmup_step("collab-recover", recover_collab)
    warmup_state.done = True
    warmup_state.current = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    # 启动步骤计时（P0 可观测的延伸）：health 慢时 backend.log 里能直接看出卡在哪一步，
    # 不用再猜。步骤名与方案 §2.3 的表对齐。
    step_anchor = time.monotonic()
    last = step_anchor

    def mark(name: str) -> None:
        nonlocal last
        now = time.monotonic()
        logger.info("启动步骤 %s（%.2fs）", name, now - last)
        last = now

    # 模型目录：先读磁盘旧快照（同步、很快），新版本放到后台下载，绝不阻塞启动。
    model_catalog.load_from_disk()
    mark("model_catalog.load_from_disk")
    # 恢复暂存（设置页「恢复备份」下载到 restore-pending/）：必须在 init_db 之前落地，
    # 否则新库刚被建好又要被覆盖。旧库自动保留为 coda.db.pre-restore.bak。
    try:
        restore_note = backup_service.apply_pending_restore()
        if restore_note:
            mark("restore-pending-applied")
    except Exception:  # noqa: BLE001 - 恢复失败不拦启动，暂存包保留下次再试
        logger.warning("应用恢复暂存失败，暂存包保留（可在重启重试）", exc_info=True)
    await init_db()
    mark("init_db")
    async with SessionLocal() as session:
        # 桌面本机模式：先定好数据归属用户，再播种 / 回填。默认取最早创建的管理员，
        # 这样老桌面库里原本属于第一个注册用户的对话、智能体、网关仍对他可见。
        desktop_owner = await ensure_desktop_owner(session)
        app.state.desktop_owner_id = desktop_owner.id if desktop_owner else None
        mark("ensure_desktop_owner")
        # 用户自建的内核先登记进注册表：后面的迁移 / 播种 / 技能编目都要能解析到它们。
        loaded = await custom_kernels.load_all(session)
        if loaded:
            logger.info("用户自建内核装载完成：%s 个", loaded)
        mark("custom_kernels.load_all")
        # 先迁掉已下线内核的存量智能体，免得下面的播种 / 默认智能体拿到不存在的 type_id。
        # 旧 id 由适配器声明（legacy_ids），框架不硬编码具体内核。
        await migrate_legacy_runtime_ids(session, all_agents())
        mark("migrate_legacy_runtime_ids")
        await seed_if_empty(session, all_agents())
        mark("seed_if_empty")
        # 老库升级上来时可能一颗星都没有：补一次，保证「新建对话」直接可用
        await ensure_default_agent(session)
        mark("ensure_default_agent")
        # 多用户系统：首启按环境变量建首任管理员，并把老库无归属的存量数据回填给它。
        # 已有用户 / 已有管理员时也要检查一次：鉴权关闭期间创建的行可能是无归属的。
        admin = desktop_owner or await seed_initial_admin(session) or await active_admin(session)
        if admin is not None:
            await backfill_ownership(session, admin)
        mark("backfill_ownership")
        # 老部署把「知识库」藏在手工 MCP 分配里：升级后迁到智能体字段，只跑一次。
        await backfill_agent_memory(session)
        mark("backfill_agent_memory")
        # 本机设备（执行端）：对话默认绑在它上面，界面上「本机」那一行永远在。
        await ensure_local_device(session, [definition.id for definition in all_agents()])
        mark("ensure_local_device")
        # 共享知识库用常驻 HTTP MCP：有智能体启用就先在后台预热，第一轮也不用等冷启动。
        shared_memory_enabled = (
            await session.execute(
                select(AgentProfile.id)
                .where(
                    AgentProfile.memory_enabled == True,  # noqa: E712
                    AgentProfile.memory_mode == "shared",
                    AgentProfile.memory_provider == "basic_memory",
                    AgentProfile.deleted_at.is_(None),
                )
                .limit(1)
            )
        ).first() is not None
        mark("shared_memory_probe")
    logger.info(
        "%s %s 已就绪 — 数据目录 %s（yield 前初始化合计 %.2fs）",
        settings.app_name, __version__, settings.data_dir, time.monotonic() - step_anchor,
    )
    # P1：技能扫描（起内核子进程，最长 120/300 秒）/ 内置 MCP 播种 / 协作恢复
    # 全部后移到 yield 之后的后台队列——health 秒级可用，页面各自有「刷新」兜底。
    # 详见 _background_warmup；进度经 warmup_state 暴露在 /api/health。
    warmup_task = asyncio.create_task(_background_warmup())
    # 运行时可用性（内核装没装、什么版本）是缓存 + 定时检测的，绝不放在请求路径上：
    # 探测要起一次 `内核 --version` 子进程，同步跑会冻住整个事件循环。
    detector = asyncio.create_task(availability_service.scheduler())
    # 模型目录（参考价）：后台拉一次；失败保留磁盘快照，不影响任何请求。
    catalog_task = asyncio.create_task(model_catalog.refresh_from_network())
    # 记忆系统配置缓存预热：`bm config list` 要起一次 Python 解释器（~1.5s），
    # 启动时先跑一遍，第一次打开设置面板也能秒开。
    memory_config_task = asyncio.create_task(memory_settings.warm_config_cache())
    # IM 连接：只连「启用了、凭据齐全」的那些；连不上不影响服务启动（状态显示在设置页）。
    im_task = asyncio.create_task(_start_im())
    # WebDAV 定时备份：每分钟醒一次查到期，到点在后台执行；没配置时只是空转检查。
    backup_task = asyncio.create_task(backup_service.scheduler())
    # 共享知识库 HTTP MCP 预热：不阻塞启动，失败静默（用到时会重试 / 回落 stdio）。
    memory_task = (
        asyncio.create_task(agent_memory.warm_shared()) if shared_memory_enabled else None
    )
    # 启用知识库的智能体项目补登记：修早期漏登记 / config 有但索引层没有的项目。
    memory_projects_task = asyncio.create_task(agent_memory.ensure_enabled_projects())
    # 设备探活：定期探远程设备（在线 / 离线是探出来的），并刷新本机能力清单。
    device_task = asyncio.create_task(
        device_service.scheduler(lambda: sorted(definition.id for definition in all_agents()))
    )
    try:
        yield
    finally:
        detector.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await detector
        if not device_task.done():
            device_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await device_task
        if not catalog_task.done():
            catalog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await catalog_task
        if memory_config_task is not None and not memory_config_task.done():
            memory_config_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await memory_config_task
        if memory_projects_task is not None and not memory_projects_task.done():
            memory_projects_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await memory_projects_task
        if memory_task is not None and not memory_task.done():
            memory_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await memory_task
        with contextlib.suppress(Exception):
            await agent_memory.shutdown()
        with contextlib.suppress(Exception):
            from .runtime import mcp_bridge

            await mcp_bridge.shutdown()
        await im_manager.stop_all()
        if not im_task.done():
            im_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await im_task
        # 定时备份：退出时停表；已经派生的单次备份任务不随调度器取消，跑完为止（历史按现状保留）。
        if not backup_task.done():
            backup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await backup_task
        # P1 预热队列：退出时取消未完成的步骤（协作恢复中断也无妨，重启会再恢复）。
        if not warmup_task.done():
            warmup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await warmup_task


def _is_mcp_request(path: str) -> bool:
    """服务管理与智能体分配均可能收到含密请求。"""
    path = path.rstrip("/")
    return (
        path == "/api/mcp-servers"
        or path.startswith("/api/mcp-servers/")
        or (path.startswith("/api/agents/") and path.endswith("/mcp-servers"))
    )


class McpErrorMiddleware:
    """在服务器记录异常堆栈前截断 MCP 请求中的未知错误，避免 SQL 参数进入日志。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _is_mcp_request(scope["path"]):
            await self.app(scope, receive, send)
            return
        started = False

        async def track(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, track)
        except Exception as exc:
            route = getattr(scope.get("route"), "path", "MCP")
            logger.error("MCP 请求处理失败（%s %s）：%s", scope["method"], route, type(exc).__name__)
            if started:
                raise RuntimeError("MCP 响应发送失败") from None
            response = JSONResponse(status_code=500, content={"detail": "服务器内部错误，请稍后重试"})
            await response(scope, receive, send)


app = FastAPI(
    title="Coda 多智能体控制台",
    version=__version__,
    description="多智能体对话控制台：把 Claude Code、Codex、Antigravity CLI 等 "
                "内核配成智能体，给它们挑选网关、模型与人格后进行对话。",
    lifespan=lifespan,
)

_settings = get_settings()
# gzip 放在 CORS 内侧：先压缩再补 CORS 头，浏览器才能正确解压跨域响应。
# 压缩只对普通响应生效：大 JSON（协作详情等）从几十 MB 裸传降到约 1/3。
# SSE（text/event-stream）由 SSEExemptGZipMiddleware 显式豁免：starlette 的
# GZipResponder 用 zlib 的 Z_NO_FLUSH 写流，中间分块取不到数据，事件、心跳与
# 打字机 delta 会被攒到响应收尾才下发；豁免后消息原样逐块透传，实时到达。
# 局域网闸门放在压缩与跨域处理的内侧（Starlette 里先加的中间件更内层）：它只拦「非回环来源 +
# 不在设备域白名单」的请求，拦到的 403 仍会经过 CORS 与 gzip，浏览器看到的是
# 一个带 CORS 头的正常 JSON 错误，而不是跨域失败。仅在 settings.desktop_lan 为真时
# 生效（见 app/lan_guard.py）。
app.add_middleware(McpErrorMiddleware)
app.add_middleware(LanGuardMiddleware)
app.add_middleware(SSEExemptGZipMiddleware, minimum_size=1024, compresslevel=6)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: BaseException):  # pragma: no cover - 兜底保护
    logger.exception("未捕获的异常：%s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": str(exc)})


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    """请求体不合法时的响应。

    FastAPI 默认会把**出错的那一段输入**原样回给客户端 —— 对「提交令牌」的接口
    来说那等于把令牌回显一遍。因此这类路径只回通用提示；
    其它路径沿用默认处理，不改变既有行为。
    """
    if _is_mcp_request(request.url.path):
        # extra_forbidden 的 loc 也可能是用户提交的秘密，不能直接回显字段名。
        return JSONResponse(status_code=422, content={"detail": "MCP 请求参数不合法，请检查字段和值"})
    return await request_validation_exception_handler(request, exc)


def resolve_spa_target(dist: Path, full_path: str) -> Path:
    """把前端深链解析到真实存在的 HTML 入口。

    桌面端（`/`）与移动端（`/m/`）是两条物理独立的链接，各有自己的构建入口：
    静态文件（构建产物、manifest、Service Worker）优先原样返回，其余路径回落到
    对应入口的 index.html，交给前端路由接管。
    """
    if full_path:
        candidate = dist / full_path
        if candidate.is_file():
            return candidate
    if full_path == "m" or full_path.startswith("m/"):
        mobile_entry = dist / "m" / "index.html"
        if mobile_entry.is_file():
            return mobile_entry
    return dist / "index.html"


if FRONTEND_DIST.exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str) -> FileResponse:
        """前端深链交给入口 HTML；但 `/api/` 下的漏网请求必须显式报 404。

        否则「不存在的接口」会拿到 200 + index.html（HTML）：前端 `response.json()`
        解析失败，WebKit 抛出的还是一句和业务毫无关系的
        "The string did not match the expected pattern."，极难排查。
        明确回一个 JSON 404，客户端就能直接告诉你「接口不存在」。
        """
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail=f"接口不存在：/{full_path}")
        # 外壳（入口 HTML / sw.js / manifest）每次都回源校验：PWA 装到主屏后不会手动刷新，
        # 让浏览器或中间代理直接命中旧外壳，新构建就永远「看起来没生效」。
        # 带哈希的构建产物走 /assets 的静态挂载，不在这里，可以继续长缓存。
        target = resolve_spa_target(FRONTEND_DIST, full_path)
        return FileResponse(
            target,
            media_type=STATIC_MEDIA_TYPES.get(target.suffix.lower()),
            headers={"Cache-Control": "no-cache"},
        )
