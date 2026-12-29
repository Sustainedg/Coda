"""备份编排：配置存取 · 数据库快照 · 打包上传 · 定时调度 · 恢复暂存。

备份分两类：

* ``config`` —— 数据库快照（配置与对话都在同一张 ``coda.db`` 里，按表拆开恢复
  风险大，「配置备份」就是整库一致性快照，天然向后兼容）；
* ``full`` —— 数据库快照 + 数据目录里的用户文件（工作目录 / 技能库 / 头像），打成
  ``tar.gz``。内核隔离目录（``agent-homes``）不进备份：那是会话缓存，体积大且
  换机器无用。

WebDAV 口令只经 :mod:`app.security` 加密落库、接口只回掩码（铁律 6）；
上传出口走 :mod:`app.egress` 过滤。快照用 SQLite 在线备份 API，不锁库、不停车。
"""
from __future__ import annotations

import asyncio
import copy
import gzip
import json
import logging
import sqlite3
import tarfile
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlmodel.ext.asyncio.session import AsyncSession

from . import egress
from .backup_webdav import WebDavClient, WebDavError
from .models import BackupRun, PlatformSetting
from .security import decrypt, encrypt, mask
from .settings import get_settings

logger = logging.getLogger("coda")

#: 备份配置在 ``platform_settings`` 键值表里的键
CONFIG_KEY = "webdav_backup"
#: 定时调度器的检查间隔（秒）
SCHEDULER_TICK_SECONDS = 60
#: 恢复暂存目录（重启时生效，见 ``apply_pending_restore``）
RESTORE_PENDING_DIRNAME = "restore-pending"


@dataclass(slots=True)
class BackupConfig:
    """WebDAV 备份配置（落库时 ``password`` 字段单独加密）。"""

    base_url: str = ""
    username: str = ""
    password: str = ""  # 落库前经 security.encrypt 加密
    remote_dir: str = "coda-backup"
    keep_count: int = 10
    backup_config_enabled: bool = True
    backup_full_enabled: bool = False
    #: 定时模式：``interval``（每 N 小时）/ ``daily``（每天 HH:MM）
    schedule_mode: str = "interval"
    interval_hours: int = 24
    daily_time: str = "03:00"


def _normalize_remote_dir(value: str) -> str:
    """规整远端目录：去掉首尾斜杠与空白；空值回退默认。"""
    cleaned = "/".join(p for p in value.replace("\\", "/").split("/") if p not in ("", ".", ".."))
    return cleaned or "coda-backup"


async def load_config(session: AsyncSession) -> BackupConfig:
    """读配置（口令解密）；没配置过时返回默认值。"""
    row = await session.get(PlatformSetting, CONFIG_KEY)
    if row is None or not row.value:
        return BackupConfig()
    data = json.loads(row.value)
    cfg = BackupConfig(**{k: v for k, v in data.items() if k in BackupConfig.__dataclass_fields__})
    # 口令在落库时是 Fernet 密文（save_config 只 encrypt 不解密）：读出来必须解密，
    # 否则发给 WebDAV 的 Basic / Digest 认证会一直带着密文，怎么配都 401。
    cfg.password = decrypt(data.get("password")) or ""
    cfg.remote_dir = _normalize_remote_dir(cfg.remote_dir)
    return cfg


async def save_config(session: AsyncSession, cfg: BackupConfig) -> None:
    """保存配置（口令加密落库）。"""
    cfg.remote_dir = _normalize_remote_dir(cfg.remote_dir)
    data = asdict(cfg)
    data["password"] = encrypt(cfg.password) or ""
    row = await session.get(PlatformSetting, CONFIG_KEY)
    if row is None:
        row = PlatformSetting(key=CONFIG_KEY)
        session.add(row)
    row.value = json.dumps(data, ensure_ascii=False)
    row.updated_at = datetime.now(timezone.utc)
    await session.commit()


def config_view(cfg: BackupConfig) -> dict:
    """给接口的只读视图：口令只回掩码与「是否已设置」。"""
    return {
        "base_url": cfg.base_url,
        "username": cfg.username,
        "password_set": bool(cfg.password),
        "password_preview": mask(cfg.password),
        "remote_dir": cfg.remote_dir,
        "keep_count": cfg.keep_count,
        "backup_config_enabled": cfg.backup_config_enabled,
        "backup_full_enabled": cfg.backup_full_enabled,
        "schedule_mode": cfg.schedule_mode,
        "interval_hours": cfg.interval_hours,
        "daily_time": cfg.daily_time,
    }


def client_for(cfg: BackupConfig) -> WebDavClient:
    """按配置建一个套了出口过滤的 WebDAV 客户端。

    备份包可能几百 MB：读 / 写超时都放宽到 10 分钟（默认 60 秒的写超时会在
    内网上传大文件时中途掐断连接，表现为报错正文为空的传输层异常）。
    """
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(60.0, read=600.0, write=600.0), follow_redirects=True
    )
    client = egress.wrap_client(client)
    return WebDavClient(cfg.base_url, cfg.username, cfg.password, client)


async def test_connection(cfg: BackupConfig) -> dict:
    """探测连通性：对远端目录做一次列目录（不存在则建）。"""
    client = client_for(cfg)
    try:
        await client.ensure_dir(cfg.remote_dir)
        entries = await client.list_dir(cfg.remote_dir)
        return {"ok": True, "message": f"连接成功，远端目录现有 {len(entries)} 个条目"}
    except WebDavError as exc:
        return {"ok": False, "message": str(exc)}
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# 快照与打包（纯本地操作，放线程里跑，不冻事件循环）
# ---------------------------------------------------------------------------


def _database_path() -> Path:
    """当前数据库文件在磁盘上的真实路径（尊重 ``CODA_DATABASE_URL`` 自定义）。

    备份 / 恢复直接操作 sqlite 文件，所以只支持落盘的 SQLite；路径从 settings
    的数据库地址解析，不再假设它一定是 ``data_dir/coda.db``。
    """
    url = make_url(get_settings().sqlalchemy_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        raise RuntimeError("备份只支持落盘的 SQLite 数据库（当前数据库地址不是 sqlite 文件）")
    return Path(url.database)


def snapshot_database(dest: Path) -> Path:
    """用 SQLite 在线备份 API 生成数据库的一致性快照。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    source_path = _database_path()
    source = sqlite3.connect(str(source_path))
    try:
        target = sqlite3.connect(str(dest))
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    return dest


def _archive_roots() -> list[tuple[str, Path]]:
    """完整备份要打包的用户目录，返回 ``(归档内逻辑名, 真实路径)``。

    路径全部取自 settings（工作目录 / 技能库都支持环境变量改到别处）。归档内用
    稳定的逻辑名，恢复时再按**当前** settings 映射回真实目录 —— 换机器也能落对位置。
    """
    settings = get_settings()
    return [
        ("workspaces", settings.workspaces_root),
        ("skill-libraries", settings.skill_libraries_root),
        ("avatars", settings.data_dir / "avatars"),
    ]


def build_full_archive(dest: Path, db_snapshot: Path) -> Path:
    """把数据库快照与用户目录打成 ``tar.gz``（归档内根为 ``coda.db`` + 各逻辑目录）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w:gz") as tar:
        tar.add(db_snapshot, arcname="coda.db")
        for arcname, root in _archive_roots():
            if root.is_dir():
                tar.add(root, arcname=arcname)
    return dest


def _remote_name(kind: str, started_at: datetime) -> str:
    """远端文件名：``config-20261203-030000-ab12cd34.db.gz`` / ``full-….tar.gz``。

    秒级时间戳之外再拼一段短随机串：同一秒内跑两次也不会互相覆盖，
    保留份数的滚动清理也依赖文件名唯一。
    """
    stamp = started_at.strftime("%Y%m%d-%H%M%S")
    suffix = "db.gz" if kind == "config" else "tar.gz"
    return f"{kind}-{stamp}-{uuid.uuid4().hex[:8]}.{suffix}"


def _pack_for_upload(kind: str, workdir: Path) -> tuple[Path, str]:
    """生成要上传的压缩文件，返回（文件路径，远端文件名）。"""
    workdir.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc)
    name = _remote_name(kind, started)
    db_snapshot = snapshot_database(workdir / "coda.db.snapshot")
    try:
        if kind == "config":
            gz_path = workdir / name
            with open(db_snapshot, "rb") as src, gzip.open(gz_path, "wb") as dst:
                while chunk := src.read(1024 * 1024):
                    dst.write(chunk)
            return gz_path, name
        archive = build_full_archive(workdir / name, db_snapshot)
        return archive, name
    finally:
        db_snapshot.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 执行与调度
# ---------------------------------------------------------------------------

#: 同一时刻每类备份只允许一个在跑（kind → 当前任务的 done Future）
_inflight: dict[str, asyncio.Future] = {}


def is_running(kind: str) -> bool:
    return kind in _inflight and not _inflight[kind].done()


async def run_backup(kind: str, trigger: str = "manual") -> BackupRun:
    """执行一次备份：快照 / 打包（线程）→ 上传（异步）→ 按保留份数清理旧备份。"""
    if is_running(kind):
        raise RuntimeError(f"{kind} 备份正在执行中，请稍后再试")
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()
    _inflight[kind] = future
    try:
        return await _run_backup_inner(kind, trigger)
    finally:
        future.set_result(None)
        _inflight.pop(kind, None)


async def _run_backup_inner(kind: str, trigger: str) -> BackupRun:
    run = BackupRun(kind=kind, status="running", trigger=trigger)
    async with _session() as session:
        session.add(run)
        await session.commit()
    try:
        async with _session() as session:
            cfg = await load_config(session)
        if not cfg.base_url:
            raise WebDavError("还没有配置 WebDAV 地址，请先在设置页填写")
        workdir = get_settings().data_dir / "backups" / "work"
        local_file, remote_name = await asyncio.to_thread(_pack_for_upload, kind, workdir)
        try:
            client = client_for(cfg)
            try:
                await client.put_file(local_file, f"{cfg.remote_dir}/{remote_name}")
                await _apply_retention(client, cfg, kind)
            finally:
                await client.aclose()
        finally:
            run.size = local_file.stat().st_size
            local_file.unlink(missing_ok=True)
        run.status = "success"
        run.remote_name = remote_name
    except Exception as exc:  # noqa: BLE001 - 失败原因显式落库（铁律 11），不静默
        run.status = "failed"
        run.error = str(exc)[:2000]
        logger.warning("备份失败（%s）：%s", kind, run.error)
    run.finished_at = datetime.now(timezone.utc)
    async with _session() as session:
        merged = await session.merge(run)
        await session.commit()
        await session.refresh(merged)
        return merged


async def _apply_retention(client: WebDavClient, cfg: BackupConfig, kind: str) -> None:
    """按保留份数滚动删除同类型的旧备份（按文件名里的时间戳排序，旧的删掉）。"""
    keep = max(1, cfg.keep_count)
    prefix = f"{kind}-"
    entries = [e for e in await client.list_dir(cfg.remote_dir)
               if not e.is_dir and e.path.startswith(f"{cfg.remote_dir}/{prefix}")]
    if len(entries) <= keep:
        return
    entries.sort(key=lambda e: e.path)
    for entry in entries[:-keep]:
        await client.delete(entry.path)
        logger.info("备份清理：已删除远端旧备份 %s", entry.path)


def _session():
    """备份后台任务自建会话（lifespan 的 session 早已关闭，见 main.py 的必踩坑注释）。"""
    from .db import SessionLocal

    return SessionLocal()


async def last_success_time(kind: str) -> datetime | None:
    async with _session() as session:
        row = (
            await session.execute(
                select(BackupRun.started_at)
                .where(BackupRun.kind == kind, BackupRun.status == "success")
                .order_by(BackupRun.started_at.desc())
                .limit(1)
            )
        ).first()
        return row[0] if row else None


def _due(cfg: BackupConfig, kind: str, last: datetime | None, now: datetime) -> bool:
    """判断某类备份是否到期。``last`` 是上次成功时间（可能为 None = 从没成功过）。

    ``now`` 由调用方传入（UTC aware）；``daily`` 模式的 HH:MM 是**服务器本地时间**
    —— 用户在界面配「每天 03:00」指的就是本地凌晨三点，不是 UTC 03:00（东八区
    会在中午 11 点跑，完全违背直觉）。interval 模式只看时间差，与时区无关。
    """
    enabled = cfg.backup_config_enabled if kind == "config" else cfg.backup_full_enabled
    if not enabled:
        return False
    if cfg.schedule_mode == "daily":
        local_now = now.astimezone()
        if last is not None and last.astimezone().date() == local_now.date():
            return False
        try:
            hour, minute = (int(p) for p in cfg.daily_time.split(":"))
        except ValueError:
            return False
        return (local_now.hour, local_now.minute) >= (hour, minute)
    interval = max(1, cfg.interval_hours)
    if last is None:
        return True
    return now - last >= timedelta(hours=interval)


async def scheduler() -> None:
    """定时备份调度器：每分钟醒一次，到点就跑（模式照 ``availability_service.scheduler``）。"""
    logger.info("备份调度器已启动（每 %s 秒检查一次）", SCHEDULER_TICK_SECONDS)
    # 触发的备份任务持引用防 GC（asyncio 只持弱引用，不存可能被回收）；
    # 退出时在 main.py 由外层 cancel 整个调度器收尾。
    inflight: set[asyncio.Task] = set()
    while True:
        try:
            async with _session() as session:
                cfg = await load_config(session)
            # 未填写 WebDAV 地址时不存在可执行的备份：直接等下一轮，避免每分钟触发一次
            # 「必然失败」的备份、持续往 backend.log 与 BackupRun 里刷失败记录。
            # 注意不要改 `_due()` 的判断条件（单测按既有语义断言它）。
            if not (cfg.base_url or "").strip():
                await asyncio.sleep(SCHEDULER_TICK_SECONDS)
                continue
            now = datetime.now(timezone.utc)
            for kind in ("config", "full"):
                if is_running(kind):
                    continue
                last = await last_success_time(kind)
                if _due(cfg, kind, last, now):
                    logger.info("定时备份触发（%s）", kind)
                    task = asyncio.create_task(_scheduled_backup(kind))
                    inflight.add(task)
                    task.add_done_callback(inflight.discard)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 调度循环永不退出，失败记日志下轮再试
            logger.warning("备份调度器本轮检查失败", exc_info=True)
        await asyncio.sleep(SCHEDULER_TICK_SECONDS)


async def _scheduled_backup(kind: str) -> None:
    try:
        await run_backup(kind, trigger="scheduled")
    except Exception:  # noqa: BLE001 - 失败已落 BackupRun，这里只防任务异常逃逸
        logger.warning("定时备份执行失败（%s）", kind, exc_info=True)


# ---------------------------------------------------------------------------
# 恢复
# ---------------------------------------------------------------------------


def restore_pending_dir() -> Path:
    return get_settings().data_dir / RESTORE_PENDING_DIRNAME


def restore_pending() -> dict:
    """当前暂存的恢复内容（给界面展示「重启后生效」）。"""
    pending = restore_pending_dir()
    items = []
    if pending.is_dir():
        for path in sorted(pending.iterdir()):
            if path.is_file():
                kind = "full" if path.name.endswith(".tar.gz") else "config"
                items.append(
                    {"kind": kind, "file": path.name, "size": path.stat().st_size,
                     "staged_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()}
                )
    return {"pending": items}


async def stage_restore(run_id: str) -> dict:
    """从 WebDAV 下载某次备份到本地暂存目录，重启后生效。"""
    async with _session() as session:
        run = await session.get(BackupRun, run_id)
        cfg = await load_config(session)
    if run is None or not run.remote_name:
        raise LookupError("找不到这次备份记录或它没有成功上传过")
    if not cfg.base_url:
        raise WebDavError("还没有配置 WebDAV 地址")
    pending = restore_pending_dir()
    pending.mkdir(parents=True, exist_ok=True)
    local = pending / run.remote_name
    client = client_for(cfg)
    try:
        await client.get_file(f"{cfg.remote_dir}/{run.remote_name}", local)
    finally:
        await client.aclose()
    run.status = "staged"
    run.error = None
    async with _session() as session:
        await session.merge(run)
        await session.commit()
    return restore_pending()


def _decompress_gzip(src: Path, dest: Path) -> None:
    with gzip.open(src, "rb") as fin, open(dest, "wb") as fout:
        while chunk := fin.read(1024 * 1024):
            fout.write(chunk)


def apply_pending_restore() -> str | None:
    """启动时检查暂存的恢复包并落地（在 ``init_db`` 之前调用）。

    * ``config-*.db.gz``：解压替换数据库文件（当前库先挪到 ``<库名>.pre-restore.bak``）；
    * ``full-*.tar.gz``：解包数据库与用户目录（目录按**当前** settings 的路径还原，
      数据库同样走「旧库挪 .bak 再替换」的同一条路）。

    返回给日志 / 关于页的说明文字；没有暂存内容时返回 ``None``。
    """
    pending = restore_pending_dir()
    if not pending.is_dir():
        return None
    db_path = _database_path()
    applied: list[str] = []
    for path in sorted(pending.iterdir()):
        if not path.is_file():
            continue
        if path.name.startswith("config-") and path.name.endswith(".db.gz"):
            _restore_db(path, db_path)
            applied.append("数据库快照")
        elif path.name.startswith("full-") and path.name.endswith(".tar.gz"):
            _restore_archive(path, db_path)
            applied.append("完整备份（数据库 + 数据目录文件）")
        else:
            logger.warning("恢复暂存目录里有不认识的文件，跳过：%s", path.name)
        path.unlink(missing_ok=True)
    if not applied:
        return None
    try:
        pending.rmdir()
    except OSError:
        pass
    message = (
        f"已从暂存目录恢复备份：{'、'.join(applied)}"
        f"（旧库保留在 {db_path.name}.pre-restore.bak）"
    )
    logger.warning(message)
    return message


def _restore_archive(path: Path, db_path: Path) -> None:
    """解包完整备份：数据库替换当前库，用户目录按 settings 的当前路径还原。"""
    roots = dict(_archive_roots())
    with tarfile.open(path, "r:gz") as tar:
        members = [m for m in tar.getmembers() if not m.name.startswith(("/", ".."))]
        db_member = next((m for m in members if m.name == "coda.db"), None)
        for member in members:
            if member is db_member:
                continue
            top = member.name.split("/", 1)[0]
            dest = roots.get(top)
            if dest is None:
                logger.warning("完整备份里有不认识的条目，跳过：%s", member.name)
                continue
            _extract_member(tar, member, dest, top)
        if db_member is not None:
            tmp = _restore_tmp_path(db_path)
            with tar.extractfile(db_member) as src, open(tmp, "wb") as dst:
                while chunk := src.read(1024 * 1024):
                    dst.write(chunk)
            _swap_db(tmp, db_path)


def _extract_member(tar: tarfile.TarFile, member: tarfile.TarInfo, dest_root: Path, top: str) -> None:
    """把一个归档成员解到 ``dest_root``（去掉归档内的逻辑顶层目录名）。"""
    relative = member.name[len(top):].lstrip("/")
    if not relative:
        dest_root.mkdir(parents=True, exist_ok=True)
        return
    clone = copy.copy(member)
    clone.name = relative
    # data 过滤器：拒绝绝对路径、.. 与指向目标之外的链接
    tar.extract(clone, path=dest_root, filter="data")


def _restore_tmp_path(db_path: Path) -> Path:
    """恢复用的临时库文件：放在目标库同目录，避免跨盘 rename 失败。"""
    return db_path.with_name(db_path.name + ".restore-tmp")


def _restore_db(gz_path: Path, db_path: Path) -> None:
    """解压数据库快照并替换当前库。"""
    tmp = _restore_tmp_path(db_path)
    _decompress_gzip(gz_path, tmp)
    _swap_db(tmp, db_path)


def _swap_db(new_db: Path, db_path: Path) -> None:
    """把新库文件换到目标位置（旧库挪到 ``.pre-restore.bak``，清掉 WAL 残留）。"""
    backup_old = db_path.with_name(db_path.name + ".pre-restore.bak")
    if db_path.exists():
        if backup_old.exists():
            backup_old.unlink()
        db_path.rename(backup_old)
    new_db.rename(db_path)
    # WAL / SHM 是旧库的残留，删掉避免读到不匹配的页
    for suffix in ("-wal", "-shm"):
        db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
