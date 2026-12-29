"""对外 MCP 令牌管理面 REST 接口（``/api/mcp-tokens``）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth_deps import current_user, owner_id_for, require_owned, require_user_token
from ..db import get_session
from ..models import AgentProfile, User, utcnow
from ..settings import get_settings
from .auth import KNOWN_SCOPES, issue_mcp_token, normalize_scopes
from .tables import McpAccessToken

router = APIRouter(
    prefix="/mcp-tokens",
    tags=["mcp-tokens"],
    dependencies=[Depends(require_user_token)],
)

#: 仓库 / 版本目录根：与 ``builtin_mcp.py`` 的 ``_ROOT`` 同一口径（开发态是仓库根，
#: 桌面 / Docker 打包后是版本目录根）。代理脚本必须输出绝对路径，客户端工作目录不可假设。
_REPO_ROOT = Path(__file__).resolve().parents[3]
_PROXY_SCRIPT = _REPO_ROOT / "scripts" / "mcp" / "coda_mcp_proxy.py"


class McpTokenCreate(BaseModel):
    name: str = Field(default="", max_length=120)
    scopes: list[str] = Field(default_factory=lambda: ["agents"])
    allowed_agent_ids: list[str] | None = None
    allowed_team_ids: list[str] | None = None
    max_concurrent_runs: int = Field(default=3, ge=1, le=50)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class McpTokenUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    enabled: bool | None = None
    scopes: list[str] | None = None
    allowed_agent_ids: list[str] | None = None
    allowed_team_ids: list[str] | None = None
    max_concurrent_runs: int | None = Field(default=None, ge=1, le=50)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


def _endpoint_url(request: Request) -> str:
    settings = get_settings()
    base = (settings.public_base_url or "").strip().rstrip("/")
    if not base:
        base = str(request.base_url).rstrip("/")
    return f"{base}/api/mcp"


def _client_config(endpoint: str, raw_token: str) -> dict[str, str]:
    claude = (
        f'claude mcp add --transport http coda {endpoint} '
        f'--header "Authorization: Bearer {raw_token}"'
    )
    mcp_json = json.dumps(
        {
            "mcpServers": {
                "coda": {
                    "url": endpoint,
                    "headers": {"Authorization": f"Bearer {raw_token}"},
                }
            }
        },
        ensure_ascii=False,
        indent=2,
    )
    stdio_proxy = json.dumps(
        {
            "mcpServers": {
                "coda": {
                    "command": "python3",
                    "args": [str(_PROXY_SCRIPT)],
                    "env": {
                        "CODA_MCP_URL": endpoint,
                        "CODA_MCP_TOKEN": raw_token,
                    },
                }
            }
        },
        ensure_ascii=False,
        indent=2,
    )
    return {
        "claude_code": claude,
        "mcp_json": mcp_json,
        "stdio_proxy": stdio_proxy,
    }


def _token_view(row: McpAccessToken) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "id": row.id,
        "owner_id": row.owner_id,
        "name": row.name,
        "key_mask": row.key_mask,
        "scopes": list(row.scopes or []),
        "allowed_agent_ids": row.allowed_agent_ids,
        "allowed_team_ids": row.allowed_team_ids,
        "max_concurrent_runs": row.max_concurrent_runs,
        "enabled": bool(row.enabled),
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "expired": bool(row.expires_at and row.expires_at <= now),
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
        "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _normalized_scopes(raw: Any) -> list[str]:
    try:
        return normalize_scopes(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


async def _validate_whitelists(
    session: AsyncSession,
    target_owner_id: str | None,
    agent_ids: list[str] | None,
    team_ids: list[str] | None,
) -> tuple[list[str] | None, list[str] | None]:
    owner = target_owner_id
    agents: list[str] | None = None
    teams: list[str] | None = None
    if agent_ids:
        unique_agents = list(dict.fromkeys(agent_ids))
        rows = {
            row.id: row
            for row in (
                await session.execute(
                    select(AgentProfile).where(AgentProfile.id.in_(unique_agents))
                )
            ).scalars().all()
        }
        for agent_id in unique_agents:
            row = rows.get(agent_id)
            if (
                row is None
                or row.deleted_at is not None
                or (owner is not None and row.owner_id != owner)
            ):
                raise HTTPException(
                    status_code=422,
                    detail=f"智能体不存在或不属于令牌归属用户：{agent_id}",
                )
        agents = unique_agents
    if team_ids:
        unique_teams = list(dict.fromkeys(team_ids))
        stmt = text("SELECT id, owner_id FROM collab_teams WHERE id IN :ids").bindparams(
            bindparam("ids", expanding=True)
        )
        rows = {
            row[0]: row[1]
            for row in (await session.execute(stmt, {"ids": unique_teams})).all()
        }
        for team_id in unique_teams:
            team_owner = rows.get(team_id)
            if team_id not in rows or (owner is not None and team_owner != owner):
                raise HTTPException(
                    status_code=422,
                    detail=f"协作组不存在或不属于令牌归属用户：{team_id}",
                )
        teams = unique_teams
    return agents, teams


async def _load_owned_token(
    session: AsyncSession,
    token_id: str,
    user: User,
) -> McpAccessToken:
    row = await session.get(McpAccessToken, token_id)
    if row is None:
        raise HTTPException(status_code=404, detail="MCP 令牌不存在")
    require_owned(row, user)
    return row


@router.get("")
async def list_mcp_tokens(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    stmt = select(McpAccessToken)
    if user.role != "admin":
        stmt = stmt.where(McpAccessToken.owner_id == owner_id_for(user))
    rows = (
        await session.execute(stmt.order_by(McpAccessToken.created_at.desc()))
    ).scalars().all()
    settings = get_settings()
    lan_mcp_accessible = bool(
        settings.mcp_server_enabled
        and (
            not settings.desktop_local
            or (settings.desktop_lan and settings.desktop_lan_mcp_enabled)
        )
    )
    return {
        "tokens": [_token_view(row) for row in rows],
        "endpoint_url": _endpoint_url(request),
        "available_scopes": [
            {
                "id": scope,
                "label": meta["label"],
                "description": meta["description"],
                "default": bool(meta["default"]),
            }
            for scope, meta in KNOWN_SCOPES.items()
        ],
        "server_enabled": bool(settings.mcp_server_enabled),
        "desktop_local": bool(settings.desktop_local),
        "desktop_lan_enabled": bool(settings.desktop_lan),
        "desktop_lan_mcp_enabled": bool(settings.desktop_lan_mcp_enabled),
        "lan_mcp_accessible": lan_mcp_accessible,
    }


@router.post("")
async def create_mcp_token(
    body: McpTokenCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    scopes = _normalized_scopes(body.scopes)
    allowed_agents, allowed_teams = await _validate_whitelists(
        session, owner_id_for(user), body.allowed_agent_ids, body.allowed_team_ids
    )
    raw, key_hash, key_mask = issue_mcp_token()
    now = utcnow()
    expires_at = (
        now + timedelta(days=body.expires_in_days)
        if body.expires_in_days is not None
        else None
    )
    row = McpAccessToken(
        owner_id=owner_id_for(user),
        name=(body.name or "").strip() or "外部 MCP",
        key_hash=key_hash,
        key_mask=key_mask,
        scopes=scopes,
        allowed_agent_ids=allowed_agents,
        allowed_team_ids=allowed_teams,
        max_concurrent_runs=body.max_concurrent_runs,
        expires_at=expires_at,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    endpoint = _endpoint_url(request)
    return {
        **_token_view(row),
        "token": raw,
        "key_warning": "明文只显示这一次，请立即保存",
        "endpoint_url": endpoint,
        "client_config": _client_config(endpoint, raw),
    }


@router.patch("/{token_id}")
async def update_mcp_token(
    token_id: str,
    body: McpTokenUpdate,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    row = await _load_owned_token(session, token_id, user)
    if row.revoked_at is not None:
        raise HTTPException(status_code=409, detail="已吊销的 MCP 令牌不能再修改")
    provided = body.model_fields_set
    if "scopes" in provided:
        if body.scopes is None:
            raise HTTPException(status_code=422, detail="scopes 不能为空")
        row.scopes = _normalized_scopes(body.scopes)
    if "allowed_agent_ids" in provided or "allowed_team_ids" in provided:
        agents = body.allowed_agent_ids if "allowed_agent_ids" in provided else row.allowed_agent_ids
        teams = body.allowed_team_ids if "allowed_team_ids" in provided else row.allowed_team_ids
        allowed_agents, allowed_teams = await _validate_whitelists(
            session, row.owner_id, agents, teams
        )
        if "allowed_agent_ids" in provided:
            row.allowed_agent_ids = allowed_agents
        if "allowed_team_ids" in provided:
            row.allowed_team_ids = allowed_teams
    if "name" in provided and body.name is not None:
        row.name = body.name.strip() or row.name
    if "enabled" in provided and body.enabled is not None:
        row.enabled = body.enabled
    if "max_concurrent_runs" in provided and body.max_concurrent_runs is not None:
        row.max_concurrent_runs = body.max_concurrent_runs
    if "expires_in_days" in provided:
        row.expires_at = (
            utcnow() + timedelta(days=body.expires_in_days)
            if body.expires_in_days is not None
            else None
        )
    row.updated_at = utcnow()
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return _token_view(row)


@router.post("/{token_id}/revoke")
async def revoke_mcp_token(
    token_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    row = await _load_owned_token(session, token_id, user)
    now = utcnow()
    row.revoked_at = now
    row.enabled = False
    row.updated_at = now
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return _token_view(row)


@router.delete("/{token_id}")
async def delete_mcp_token(
    token_id: str,
    session: AsyncSession = Depends(get_session),
    user: Annotated[User, Depends(current_user)] = None,
) -> dict:
    row = await _load_owned_token(session, token_id, user)
    await session.delete(row)
    await session.commit()
    return {"ok": True, "id": token_id}


__all__ = ["router"]
