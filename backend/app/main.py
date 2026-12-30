"""FastAPI 应用入口。"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__, collab
from .collab import migration as collab_migration
from . import backup as backup_service
from .agents import all_agents
from .im import im_manager
from .api import api_router
from .bootstrap import (
    active_admin,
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
from .runtime import availability as availability_service
from .runtime import credential_broker
from .runtime import custom_kernels
from .runtime import mcp as mcp_service
from .runtime import skill_usage as skill_usage_service
from .runtime import skills as skill_service
from .runtime import usage_ledger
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
    try:
        migrated_graphs = await collab_migration.migrate_legacy_skill_ids(session)
        if migrated_graphs:
            logger.info("协作图旧技能标识迁移完成：%s 张图已收口", migrated_graphs)
    except Exception:  # noqa: BLE001 - 迁移失败不阻塞启动，下次启动会重试
        logger.warning("协作图旧技能标识迁移失败", exc_info=True)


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
    """P1 后台预热串行队列：技能扫描 / 内置 MCP / 协作恢复 / 技能调用索引回填。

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

    async def backfill_skill_usage() -> None:
        result = await skill_usage_service.backfill_skill_usage()
        if not result.get("skipped"):
            logger.info(
                "技能调用索引回填完成：扫描 %s 条消息，写入 %s 条记录",
                result["scanned"],
                result["inserted"],
            )

    await _run_warmup_step("skills", scan_skills)
    await _run_warmup_step("builtin-mcp", seed_builtin_mcp)
    await _run_warmup_step("collab-recover", recover_collab)
    await _run_warmup_step("skill-usage-backfill", backfill_skill_usage)
    warmup_state.done = True
    warmup_state.current = None


#: 非关键后台任务的启动让行时间：先让 Uvicorn 完成端口监听与首包 /api/health，
#: 再拉起预热 / 可用性 / 模型目录 / IM / 备份 / 设备探活等后台任务。
DEFERRED_TASKS_DELAY_SECONDS = 0.5


async def _start_deferred_tasks(tasks: dict[str, asyncio.Task[Any]]) -> None:
    """延迟拉起非关键后台任务，并把任务句柄登记进 ``tasks`` 供退出时统一清理。"""
    await asyncio.sleep(DEFERRED_TASKS_DELAY_SECONDS)
    tasks.update(
        {
            "warmup": asyncio.create_task(_background_warmup()),
            "availability": asyncio.create_task(availability_service.scheduler()),
            "model_catalog": asyncio.create_task(model_catalog.refresh_from_network()),
            "im": asyncio.create_task(_start_im()),
            "backup": asyncio.create_task(backup_service.scheduler()),
            "device": asyncio.create_task(
                device_service.scheduler(
                    lambda: sorted(definition.id for definition in all_agents())
                )
            ),
        }
    )


async def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    """取消并等待一个后台任务收尾（未创建或已结束时直接跳过）。"""
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001 - 退出清理不能因单个后台任务失败而中断
        logger.warning("后台任务退出清理时出错", exc_info=True)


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
    # 账号池：清扫上次进程崩溃残留的运行租约（幂等，失败不拦启动）。
    try:
        await credential_broker.purge_all_leases_on_startup()
    except Exception:  # noqa: BLE001 - 清扫失败不影响启动
        logger.warning("启动清理账号租约失败", exc_info=True)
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
        # 本机设备（执行端）：对话默认绑在它上面，界面上「本机」那一行永远在。
        await ensure_local_device(session, [definition.id for definition in all_agents()])
        mark("ensure_local_device")
        # 历史用量一次性回填进统一账本（单一真相源）：老库升级后，用量页只读账本即可覆盖
        # 全部历史；重复启动靠完成标记毫秒级短路。**鉴权关闭的单人本地模式（admin 为
        # None）也要执行**——它同样有历史 messages.usage 需要入账。
        backfill_stats = await usage_ledger.backfill_legacy_messages(session)
        if backfill_stats["written"] > 0:
            logger.info(
                "历史用量已一次性回填进统一账本：写入 %s 条（跳过 %s 条）",
                backfill_stats["written"],
                backfill_stats["skipped"],
            )
        await session.commit()
        mark("backfill_legacy_usage")
    logger.info(
        "%s %s 已就绪 — 数据目录 %s（yield 前初始化合计 %.2fs）",
        settings.app_name, __version__, settings.data_dir, time.monotonic() - step_anchor,
    )
    # 非关键后台任务不在 yield 前就创建：否则事件循环会在 Uvicorn 绑定端口前先推进它们，
    # 同步的证书加载 / import 会拖慢首包 /api/health 2~4 秒。统一延迟交给
    # _start_deferred_tasks：先让端口监听与首包完成，再拉起这批任务。
    # 任务语义保持不变：
    # - P1 预热队列（技能扫描 / 内置 MCP 播种 / 协作恢复，进度经 warmup_state 暴露）；
    # - 运行时可用性缓存 + 定时检测（探测在工作线程跑，绝不进请求路径）；
    # - 模型目录后台拉取（失败保留磁盘快照）；
    # - IM 连接与 WebDAV 定时备份、设备探活。
    deferred_tasks: dict[str, asyncio.Task[Any]] = {}
    deferred_start = asyncio.create_task(_start_deferred_tasks(deferred_tasks))
    try:
        yield
    finally:
        # 还停在让行期时先撤掉启动器，避免退出后又创建出一批后台任务。
        await _cancel_task(deferred_start)
        await _cancel_task(deferred_tasks.get("availability"))
        await _cancel_task(deferred_tasks.get("device"))
        await _cancel_task(deferred_tasks.get("model_catalog"))
        with contextlib.suppress(Exception):
            from .runtime import mcp_bridge

            await mcp_bridge.shutdown()
        await im_manager.stop_all()
        await _cancel_task(deferred_tasks.get("im"))
        # 定时备份：退出时停表；已经派生的单次备份任务不随调度器取消，跑完为止（历史按现状保留）。
        await _cancel_task(deferred_tasks.get("backup"))
        # P1 预热队列：退出时取消未完成的步骤（协作恢复中断也无妨，重启会再恢复）。
        await _cancel_task(deferred_tasks.get("warmup"))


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


_settings = get_settings()


def _openapi_disabled_for(settings) -> bool:
    """是否关闭 OpenAPI 文档端点：显式开关优先，否则桌面本机模式关闭。

    桌面模式减少无谓的路由注册与暴露面；网页 / Docker / 开发模式保持默认开启。
    """
    if settings.enable_openapi is not None:
        return not settings.enable_openapi
    return settings.desktop_local


_openapi_disabled = _openapi_disabled_for(_settings)
app = FastAPI(
    title="Coda 多智能体控制台",
    version=__version__,
    description="多智能体对话控制台：把 Claude Code、Codex、Antigravity CLI 等 "
                "内核配成智能体，给它们挑选网关、模型与人格后进行对话。",
    lifespan=lifespan,
    docs_url=None if _openapi_disabled else "/docs",
    redoc_url=None if _openapi_disabled else "/redoc",
    openapi_url=None if _openapi_disabled else "/openapi.json",
)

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
    expose_headers=["Mcp-Session-Id"],
)

app.include_router(api_router)


def _log_module_loaded_elapsed() -> None:
    """记录「spawn → 模块加载完成」耗时；桌面壳注入 CODA_SPAWN_TS_MS 时才有意义。"""
    raw = (os.environ.get("CODA_SPAWN_TS_MS") or "").strip()
    if not raw:
        return
    try:
        spawned_ms = float(raw)
    except ValueError:
        logger.warning("CODA_SPAWN_TS_MS 不是合法毫秒时间戳：%s", raw)
        return
    elapsed = max(0.0, time.time() - spawned_ms / 1000.0)
    logger.info("后端模块加载完成（距 spawn %.2fs）", elapsed)


_log_module_loaded_elapsed()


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
        # 桌面本机模式关闭 OpenAPI 文档后，前端 SPA 兜底路由不该把这些路径回成 index.html：
        # 明确返回 404，与「文档端点已关闭」的语义一致。
        if _openapi_disabled and full_path.rstrip("/") in {"docs", "redoc", "openapi.json"}:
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
