"""WebDAV 备份 API：配置读写、连通性测试、立即备份、运行历史与恢复。

全部接口限管理员（备份是平台级运维操作）。本层保持薄：动作全在
:mod:`app.backup`，这里只做参数校验、状态码与返回形状。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import backup
from ..backup_webdav import WebDavError
from ..db import get_session
from ..models import BackupRun
from .auth import require_admin

#: 整个路由器都要求登录 + 管理员：备份与恢复动的是全平台数据。
router = APIRouter(prefix="/backup", tags=["backup"], dependencies=[Depends(require_admin)])


class BackupConfigIn(BaseModel):
    """备份配置的写入载荷。``password`` 留空表示不改动现有口令。"""

    base_url: str = Field(default="", max_length=500)
    username: str = Field(default="", max_length=200)
    password: str = Field(default="", max_length=500)
    remote_dir: str = Field(default="coda-backup", max_length=300)
    keep_count: int = Field(default=10, ge=1, le=100)
    backup_config_enabled: bool = True
    backup_full_enabled: bool = False
    schedule_mode: str = Field(default="interval", pattern="^(interval|daily)$")
    interval_hours: int = Field(default=24, ge=1, le=24 * 30)
    daily_time: str = Field(default="03:00", pattern=r"^([01]?\d|2[0-3]):[0-5]\d$")


class BackupRunIn(BaseModel):
    """立即备份的载荷：``kind`` 只认配置快照与完整备份两种。"""

    kind: str = Field(pattern="^(config|full)$")


@router.get("/config")
async def read_config(session: AsyncSession = Depends(get_session)) -> dict:
    """读备份配置（口令只回掩码与是否已设置）。"""
    return backup.config_view(await backup.load_config(session))


@router.put("/config")
async def write_config(payload: BackupConfigIn, session: AsyncSession = Depends(get_session)) -> dict:
    """保存备份配置；口令留空 = 保持现状（避免界面整包提交时误清空）。"""
    cfg = await backup.load_config(session)
    if payload.base_url.strip() == "":
        raise HTTPException(status_code=422, detail="WebDAV 地址不能为空，例如 https://dav.example.com/dav")
    for attr in (
        "base_url", "username", "remote_dir", "keep_count",
        "backup_config_enabled", "backup_full_enabled",
        "schedule_mode", "interval_hours", "daily_time",
    ):
        setattr(cfg, attr, getattr(payload, attr))
    # 粘贴进来的地址 / 用户名常带首尾空格：Basic 认证里这就是另一个用户名，必 401。
    cfg.base_url = cfg.base_url.strip()
    cfg.username = cfg.username.strip()
    cfg.remote_dir = cfg.remote_dir.strip()
    if payload.password:
        cfg.password = payload.password
    await backup.save_config(session, cfg)
    return backup.config_view(cfg)


@router.post("/test")
async def test_connection(session: AsyncSession = Depends(get_session)) -> dict:
    """用**已保存**的配置探测 WebDAV 连通性（要测新配置请先保存）。"""
    cfg = await backup.load_config(session)
    return await backup.test_connection(cfg)


@router.post("/run")
async def run_backup(payload: BackupRunIn, session: AsyncSession = Depends(get_session)) -> dict:
    """立即执行一次备份（``kind`` ∈ config | full）。"""
    try:
        run = await backup.run_backup(payload.kind)
    except RuntimeError as exc:
        # 同类备份已在跑：拒绝重入，不是上游故障。
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except WebDavError as exc:
        # WebDAV 服务器那头的问题统一按网关错误回，不与重入冲突混淆。
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return _run_view(run)


@router.get("/runs")
async def list_runs(session: AsyncSession = Depends(get_session)) -> list[dict]:
    """备份历史（最近 50 条，新的在前）。"""
    rows = (
        await session.execute(
            select(BackupRun).order_by(BackupRun.started_at.desc()).limit(50)
        )
    ).scalars().all()
    return [_run_view(r) for r in rows]


@router.post("/runs/{run_id}/restore")
async def restore_backup(run_id: str, session: AsyncSession = Depends(get_session)) -> dict:
    """把某次备份下载到恢复暂存目录；**重启服务后生效**（危险操作，覆盖现有数据）。"""
    try:
        return await backup.stage_restore(run_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except WebDavError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@router.get("/restore/pending")
async def restore_pending() -> dict:
    """当前暂存待生效的恢复内容（重启后应用）。"""
    return backup.restore_pending()


def _run_view(run: BackupRun) -> dict:
    """备份历史行的接口形状。"""
    return {
        "id": run.id,
        "kind": run.kind,
        "status": run.status,
        "remote_name": run.remote_name,
        "size": run.size,
        "error": run.error,
        "trigger": run.trigger,
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }
