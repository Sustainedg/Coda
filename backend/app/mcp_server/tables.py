"""对外 MCP Server 的旁路数据表。"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, Column, Integer, String
from sqlmodel import Field, SQLModel, select

from ..models import UTCDateTime, new_id, utcnow

#: 对外 MCP 域后来新增的可选列（当前没有；保留统一登记入口）。
ADDITIVE_COLUMNS: dict[str, dict[str, str]] = {}


class McpAccessToken(SQLModel, table=True):
    """对外 MCP Server 的长期访问令牌（明文 ``cmcp_...`` 仅签发时返回一次）。"""

    __tablename__ = "mcp_access_tokens"

    id: str = Field(default_factory=new_id, primary_key=True)
    #: 归属用户 id；鉴权关闭时为 None（与 owner_id_for 口径一致）。
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 用户自定义名称（如「本地 Cursor」「公司 Claude Code」）。
    name: str = Field(default="", sa_column=Column(String(120), nullable=False))
    #: sha256(raw_token)，256 位随机熵，唯一索引直接按哈希查库。
    key_hash: str = Field(sa_column=Column(String(64), nullable=False, unique=True, index=True))
    #: 展示用掩码：cmcp_xxxx…yyyy。
    key_mask: str = Field(sa_column=Column(String(40), nullable=False))
    #: 权限作用域列表，默认 ["agents"]。
    scopes: list[str] = Field(
        default_factory=lambda: ["agents"], sa_column=Column(JSON, nullable=False)
    )
    #: 智能体白名单：None 或空列表 = 允许归属用户全部已启用智能体。
    allowed_agent_ids: list[str] | None = Field(default=None, sa_column=Column(JSON))
    #: 协作组白名单：None 或空列表 = 允许归属用户全部协作组。
    allowed_team_ids: list[str] | None = Field(default=None, sa_column=Column(JSON))
    #: 单令牌最大并发运行数（默认 3，防止外部循环打爆宿主机）。
    max_concurrent_runs: int = Field(default=3, sa_column=Column(Integer, nullable=False, default=3))
    enabled: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, default=True))
    expires_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    last_used_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    revoked_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))


async def revoke_tokens_for_owner(session, owner_id: str) -> int:
    """吊销某个用户的全部有效 MCP 令牌（改口令 / 管理员重置口令时调用，不提交事务）。"""
    if not owner_id:
        return 0
    now = utcnow()
    rows = (
        await session.execute(
            select(McpAccessToken).where(
                McpAccessToken.owner_id == owner_id,
                McpAccessToken.revoked_at.is_(None),
            )
        )
    ).scalars().all()
    for row in rows:
        row.revoked_at = now
        row.enabled = False
        row.updated_at = now
        session.add(row)
    return len(rows)


__all__ = ["ADDITIVE_COLUMNS", "McpAccessToken", "revoke_tokens_for_owner"]
