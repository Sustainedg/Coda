"""T02 · MCP 多身份的数据结构、增量迁移与唯一性。

覆盖四组：

1. **空库**：新建的表与索引齐全；
2. **旧结构**（不含新列的原表 + 一条旧密文 + 两条有序绑定）：补列后旧数据逐字节不变、
   顺序不变；
3. **重复初始化**：幂等，中途失败后重跑仍能收敛；
4. **无鉴权切换**：老库的行是 SQL NULL，归属回填按**父服务**对齐。

约束负例一律「独立事务 → 预期 IntegrityError → 回滚 → 独立会话复查」，
不假定 SQLite 的 DDL 会随事务回滚。
"""
from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.db as db
from app.models import McpIdentity, McpIdentityCredential
from sqlalchemy import text as sa_text

# --- 旧结构（原样照抄升级前的建表语句）---------------------------------------


OLD_AGENT_PROFILES = """
-- 照抄升级前的 agent_profiles 建表语句，只**省掉与本项无关的 gateways 外键**
-- （那个外键要求 gateways 表先存在，会让「先造旧结构、再插旧数据」的顺序变复杂；
--  本项只关心 MCP 三张表的结构与新列）。
CREATE TABLE agent_profiles (
    id VARCHAR NOT NULL,
    name VARCHAR(120) NOT NULL,
    avatar VARCHAR(16) NOT NULL,
    avatar_preset VARCHAR(32),
    avatar_file VARCHAR(120),
    tagline VARCHAR(200),
    description TEXT,
    system_prompt TEXT NOT NULL,
    user_preferences TEXT NOT NULL,
    core_memory TEXT NOT NULL,
    memory_enabled BOOLEAN NOT NULL,
    memory_mode VARCHAR(16) NOT NULL,
    type_id VARCHAR(64) NOT NULL,
    gateway_id VARCHAR(64),
    model VARCHAR(160),
    account_id VARCHAR(64),
    options JSON NOT NULL,
    enabled BOOLEAN NOT NULL,
    is_default BOOLEAN NOT NULL,
    group_name VARCHAR(60) NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    deleted_at DATETIME,
    owner_id VARCHAR(64),
    PRIMARY KEY (id)
)
"""

OLD_MCP_SERVERS = """
CREATE TABLE mcp_servers (
    id VARCHAR(200) NOT NULL,
    name VARCHAR(160) NOT NULL,
    slug VARCHAR(120) NOT NULL,
    description TEXT NOT NULL,
    type_id VARCHAR(64),
    source_kind VARCHAR(32) NOT NULL,
    transport VARCHAR(16) NOT NULL,
    command VARCHAR(500),
    args JSON NOT NULL,
    url VARCHAR(1000),
    env_encrypted JSON NOT NULL,
    headers_encrypted JSON NOT NULL,
    enabled BOOLEAN NOT NULL,
    available BOOLEAN NOT NULL,
    builtin_key VARCHAR(64),
    note VARCHAR(400),
    discovered_at DATETIME,
    updated_at DATETIME,
    deleted_at DATETIME,
    owner_id VARCHAR(64),
    PRIMARY KEY (id)
)
"""

OLD_AGENT_MCP_SERVERS = """
CREATE TABLE agent_mcp_servers (
    agent_profile_id VARCHAR(64) NOT NULL,
    mcp_server_id VARCHAR(200) NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (agent_profile_id, mcp_server_id),
    FOREIGN KEY(agent_profile_id) REFERENCES agent_profiles (id) ON DELETE CASCADE,
    FOREIGN KEY(mcp_server_id) REFERENCES mcp_servers (id) ON DELETE RESTRICT
)
"""

#: 旧库里那条服务里存的**密文**（合成值）：迁移后必须逐字节不变。
OLD_CIPHERTEXT = "gAAAA-synthetic-old-ciphertext-value"


async def _columns(conn, table: str) -> list[str]:
    rows = (await conn.exec_driver_sql(f"PRAGMA table_info({table})")).all()
    return [row[1] for row in rows]


async def _index_names(conn, table: str) -> set[str]:
    rows = (await conn.exec_driver_sql(f"PRAGMA index_list({table})")).all()
    return {row[1] for row in rows}


async def _foreign_keys(conn, table: str) -> list[tuple]:
    rows = (await conn.exec_driver_sql(f"PRAGMA foreign_key_list({table})")).all()
    return [tuple(row) for row in rows]


@pytest_asyncio.fixture
async def old_engine(monkeypatch, tmp_path: Path):
    """一个只含**旧结构**三张表的临时库，并把 ``db.engine`` 指向它。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def _pragmas(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.exec_driver_sql(OLD_AGENT_PROFILES)
        await conn.exec_driver_sql(OLD_MCP_SERVERS)
        await conn.exec_driver_sql(OLD_AGENT_MCP_SERVERS)
        # 最小父记录：一条服务（带旧密文）+ 一个智能体 + 两条**有序**绑定。
        await conn.exec_driver_sql(
            "INSERT INTO mcp_servers (id, name, slug, description, source_kind, transport, "
            "command, args, url, env_encrypted, headers_encrypted, enabled, available, owner_id) "
            "VALUES ('old-mcp-1', '旧服务', 'old-mcp-1', '', 'manual', 'stdio', 'npx', "
            "'[\"y\", \"server\"]', NULL, ?, '{}', 1, 1, NULL)",
            (f'{{"FS_TOKEN":"{OLD_CIPHERTEXT}"}}',),
        )
        await conn.exec_driver_sql(
            "INSERT INTO mcp_servers (id, name, slug, description, source_kind, transport, "
            "command, args, url, env_encrypted, headers_encrypted, enabled, available, owner_id) "
            "VALUES ('old-mcp-2', '旧服务二', 'old-mcp-2', '', 'manual', 'stdio', 'npx', "
            "'[\"y\", \"server\"]', NULL, '{}', '{}', 1, 1, NULL)"
        )
        await conn.exec_driver_sql(
            "INSERT INTO agent_profiles (id, name, avatar, system_prompt, user_preferences, "
            "core_memory, memory_enabled, memory_mode, type_id, options, enabled, is_default, "
            "group_name, owner_id) VALUES ('old-agent-1', '旧智能体', '', '', '', '', 0, "
            "'shared', 'custom-cli', '{}', 1, 0, '', NULL)"
        )
        await conn.exec_driver_sql(
            "INSERT INTO agent_mcp_servers (agent_profile_id, mcp_server_id, position) "
            "VALUES ('old-agent-1', 'old-mcp-1', 0)"
        )
        await conn.exec_driver_sql(
            "INSERT INTO agent_mcp_servers (agent_profile_id, mcp_server_id, position) "
            "VALUES ('old-agent-1', 'old-mcp-2', 1)"
        )
    monkeypatch.setattr(db, "engine", engine)
    yield engine
    await engine.dispose()


# --- 1. 空库 -----------------------------------------------------------------


async def test_fresh_database_has_identity_tables_and_indexes(monkeypatch, tmp_path: Path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fresh.db'}")
    monkeypatch.setattr(db, "engine", engine)
    try:
        await db.init_db()
        async with engine.begin() as conn:
            tables = {
                row[0]
                for row in (
                    await conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                ).all()
            }
            assert {"mcp_identities", "mcp_identity_credentials"} <= tables
            identity_indexes = await _index_names(conn, "mcp_identities")
            credential_indexes = await _index_names(conn, "mcp_identity_credentials")
            binding_indexes = await _index_names(conn, "agent_mcp_servers")
            assert "uq_mcp_verified_subject" in identity_indexes
            assert "uq_mcp_active_credential" in credential_indexes
            assert "uq_agent_mcp_exclusive_identity" in binding_indexes
            # 外键齐全
            identity_fks = await _foreign_keys(conn, "mcp_identities")
            assert any(row[2] == "mcp_servers" for row in identity_fks)
            credential_fks = await _foreign_keys(conn, "mcp_identity_credentials")
            assert any(row[2] == "mcp_identities" for row in credential_fks)
            binding_fks = await _foreign_keys(conn, "agent_mcp_servers")
            assert any(row[2] == "mcp_identities" for row in binding_fks)
            # 外键自检必须为空
            violations = (await conn.exec_driver_sql("PRAGMA foreign_key_check")).all()
            assert violations == []
    finally:
        await engine.dispose()


# --- 2. 旧结构升级 ------------------------------------------------------------


async def test_old_schema_gains_new_columns_without_touching_old_data(old_engine):
    await db.init_db()
    async with old_engine.begin() as conn:
        server_columns = await _columns(conn, "mcp_servers")
        binding_columns = await _columns(conn, "agent_mcp_servers")
        profile_columns = await _columns(conn, "agent_profiles")
        assert {
            "auth_mode",
            "auth_schema",
            "binding_policy",
            "endpoint_revision",
        } <= set(server_columns)
        assert {"identity_id", "exclusive"} <= set(binding_columns)
        assert {"memory_provider", "mcp_revision"} <= set(profile_columns)

        # 旧密文逐字节不变，绑定顺序不变。
        row = (
            await conn.exec_driver_sql(
                "SELECT env_encrypted FROM mcp_servers WHERE id = 'old-mcp-1'"
            )
        ).one()
        assert OLD_CIPHERTEXT in row[0]
        positions = (
            await conn.exec_driver_sql(
                "SELECT mcp_server_id, position FROM agent_mcp_servers "
                "WHERE agent_profile_id = 'old-agent-1' ORDER BY position"
            )
        ).all()
        assert [tuple(item) for item in positions] == [
            ("old-mcp-1", 0),
            ("old-mcp-2", 1),
        ]

        # 旧行的默认值与「升级前一致」。
        server = (
            await conn.exec_driver_sql(
                "SELECT auth_mode, auth_schema, binding_policy, endpoint_revision "
                "FROM mcp_servers WHERE id = 'old-mcp-1'"
            )
        ).one()
        assert server[0] == "shared"
        assert server[1] == "{}"
        assert server[2] == "reusable"
        assert server[3] == 1
        binding = (
            await conn.exec_driver_sql(
                "SELECT identity_id, exclusive FROM agent_mcp_servers "
                "WHERE mcp_server_id = 'old-mcp-1'"
            )
        ).one()
        assert binding[0] is None
        assert binding[1] == 0
        profile = (
            await conn.exec_driver_sql(
                "SELECT memory_provider, mcp_revision FROM agent_profiles "
                "WHERE id = 'old-agent-1'"
            )
        ).one()
        assert profile[0] == "basic_memory"
        assert profile[1] == 0


async def test_old_schema_gets_new_tables_and_indexes(old_engine):
    await db.init_db()
    async with old_engine.begin() as conn:
        tables = {
            row[0]
            for row in (
                await conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            ).all()
        }
        assert {"mcp_identities", "mcp_identity_credentials"} <= tables
        assert "uq_mcp_verified_subject" in await _index_names(conn, "mcp_identities")
        assert "uq_mcp_active_credential" in await _index_names(
            conn, "mcp_identity_credentials"
        )
        assert "uq_agent_mcp_exclusive_identity" in await _index_names(
            conn, "agent_mcp_servers"
        )
        # 普通查询索引也要补出来，空库与升级后的旧库结构必须一致。
        assert "ix_agent_mcp_servers_identity_id" in await _index_names(
            conn, "agent_mcp_servers"
        )


# --- 3. 重复初始化与中途失败 --------------------------------------------------


async def test_init_db_twice_is_idempotent(old_engine):
    await db.init_db()
    await db.init_db()
    async with old_engine.begin() as conn:
        columns = await _columns(conn, "mcp_servers")
        assert columns.count("auth_mode") == 1
        assert OLD_CIPHERTEXT in (
            await conn.exec_driver_sql(
                "SELECT env_encrypted FROM mcp_servers WHERE id = 'old-mcp-1'"
            )
        ).one()[0]


async def test_init_db_recovers_after_a_midway_failure(old_engine):
    """模拟「建表建到一半就失败」：重跑必须能收敛，且旧数据不受影响。"""
    await db.init_db()
    async with old_engine.begin() as conn:
        await conn.exec_driver_sql("DROP TABLE mcp_identity_credentials")
    await db.init_db()
    async with old_engine.begin() as conn:
        tables = {
            row[0]
            for row in (
                await conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            ).all()
        }
        assert "mcp_identity_credentials" in tables
        assert "uq_mcp_active_credential" in await _index_names(
            conn, "mcp_identity_credentials"
        )
        assert OLD_CIPHERTEXT in (
            await conn.exec_driver_sql(
                "SELECT env_encrypted FROM mcp_servers WHERE id = 'old-mcp-1'"
            )
        ).one()[0]


# --- 4. 约束负例 -------------------------------------------------------------


def _sessions(engine) -> async_sessionmaker:
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _seed_identity(session: AsyncSession, *, identity_id: str, subject: str = "PA") -> None:
    session.add(
        McpIdentity(
            id=identity_id,
            owner_id=None,
            mcp_server_id="old-mcp-1",
            name="身份",
            instance_key="https://memora.example.test",
            subject_key=subject,
            enabled=True,
            version=1,
        )
    )
    await session.flush()


async def test_duplicate_active_credential_is_rejected(old_engine):
    await db.init_db()
    sessions = _sessions(old_engine)
    async with sessions() as session:
        await _seed_identity(session, identity_id="ident-a")
        await session.commit()

    async with sessions() as session:
        session.add(
            McpIdentityCredential(
                id="cred-a1",
                identity_id="ident-a",
                label="第一把",
                secret_encrypted="cipher-1",
                status="active",
                verified_revision=1,
            )
        )
        await session.commit()

    # 第二枚 active：数据库必须拒绝。
    async with sessions() as session:
        session.add(
            McpIdentityCredential(
                id="cred-a2",
                identity_id="ident-a",
                label="第二把",
                secret_encrypted="cipher-2",
                status="active",
                verified_revision=1,
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

    # 独立会话复查：只有一枚 active。
    async with sessions() as session:
        from sqlmodel import select

        rows = (
            await session.execute(
                select(McpIdentityCredential).where(
                    McpIdentityCredential.identity_id == "ident-a"
                )
            )
        ).scalars().all()
    assert [row.id for row in rows] == ["cred-a1"]
    assert rows[0].status == "active"


async def test_two_standby_credentials_can_coexist(old_engine):
    await db.init_db()
    sessions = _sessions(old_engine)
    async with sessions() as session:
        await _seed_identity(session, identity_id="ident-b")
        await session.commit()
    async with sessions() as session:
        for index in (1, 2):
            session.add(
                McpIdentityCredential(
                    id=f"cred-b{index}",
                    identity_id="ident-b",
                    label=f"待用{index}",
                    secret_encrypted=f"cipher-{index}",
                    status="standby",
                    verified_revision=1,
                )
            )
        await session.commit()
    async with sessions() as session:
        from sqlmodel import select

        rows = (
            await session.execute(
                select(McpIdentityCredential).where(
                    McpIdentityCredential.identity_id == "ident-b"
                )
            )
        ).scalars().all()
    assert {row.id for row in rows} == {"cred-b1", "cred-b2"}


async def test_duplicate_verified_subject_is_rejected(old_engine):
    await db.init_db()
    sessions = _sessions(old_engine)
    async with sessions() as session:
        await _seed_identity(session, identity_id="ident-c", subject="PA")
        await session.commit()
    async with sessions() as session:
        with pytest.raises(IntegrityError):
            await _seed_identity(session, identity_id="ident-d", subject="PA")
            await session.commit()
        await session.rollback()
    async with sessions() as session:
        from sqlmodel import select

        rows = (
            await session.execute(
                select(McpIdentity).where(McpIdentity.subject_key == "PA")
            )
        ).scalars().all()
    assert [row.id for row in rows] == ["ident-c"]


async def test_exclusive_binding_is_unique_but_reusable_is_not(old_engine):
    await db.init_db()
    sessions = _sessions(old_engine)
    async with sessions() as session:
        await _seed_identity(session, identity_id="ident-e", subject="PB")
        await session.commit()
    async with sessions() as session:
        await session.execute(
            sa_text(
                "INSERT INTO agent_profiles (id, name, avatar, system_prompt, "
                "user_preferences, core_memory, memory_enabled, memory_mode, type_id, "
                "options, enabled, is_default, group_name, owner_id) VALUES "
                "('agent-e1', '独占', '', '', '', '', 0, 'shared', 'custom-cli', '{}', "
                "1, 0, '', NULL), ('agent-e2', '独占二', '', '', '', '', 0, 'shared', "
                "'custom-cli', '{}', 1, 0, '', NULL)"
            )
        )
        # 独占：同一身份只能被一个智能体占用。
        await session.execute(
            sa_text(
                "INSERT INTO agent_mcp_servers (agent_profile_id, mcp_server_id, position, "
                "identity_id, exclusive) VALUES ('agent-e1', 'old-mcp-1', 0, 'ident-e', 1)"
            )
        )
        await session.commit()
    async with sessions() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                sa_text(
                    "INSERT INTO agent_mcp_servers (agent_profile_id, mcp_server_id, position, "
                    "identity_id, exclusive) VALUES ('agent-e2', 'old-mcp-1', 0, 'ident-e', 1)"
                )
            )
            await session.commit()
        await session.rollback()
    # 可复用：同一身份可以被多个智能体引用。
    async with sessions() as session:
        await session.execute(
            sa_text(
                "INSERT INTO agent_mcp_servers (agent_profile_id, mcp_server_id, position, "
                "identity_id, exclusive) VALUES ('agent-e2', 'old-mcp-1', 0, 'ident-e', 0)"
            )
        )
        await session.commit()
    async with sessions() as session:
        rows = (
            await session.execute(
                sa_text(
                    "SELECT agent_profile_id FROM agent_mcp_servers "
                    "WHERE identity_id = 'ident-e' ORDER BY agent_profile_id"
                )
            )
        ).all()
    assert [row[0] for row in rows] == ["agent-e1", "agent-e2"]


# --- 5. 无鉴权切换：归属按父服务对齐 -------------------------------------------


async def test_backfill_ownership_follows_the_parent_service(monkeypatch, tmp_path: Path):
    """老库的身份没有归属：回填时按**父服务**对齐，而不是一律给管理员。"""
    from app.bootstrap import backfill_ownership
    from app.db import SessionLocal
    from app.models import McpServer, User
    from app.settings import get_settings
    from db_reset import reset_database

    await reset_database()
    settings = get_settings()
    marker = settings.data_dir / ".ownership_backfilled"
    had_marker = marker.exists()
    if had_marker:
        marker.unlink()
    try:
        async with SessionLocal() as session:
            admin = User(username="backfill-admin", role="admin", password_hash="x-hash")
            session.add(admin)
            await session.commit()
            await session.refresh(admin)
            admin_id = admin.id

            server = McpServer(
                id="bf-server",
                name="父服务",
                slug="bf-server",
                source_kind="manual",
                transport="http",
                url="https://memora.example.test/mcp",
                owner_id=None,
            )
            session.add(server)
            await session.commit()
            session.add(
                McpIdentity(
                    id="bf-identity",
                    owner_id=None,
                    mcp_server_id="bf-server",
                    name="老身份",
                    instance_key="https://memora.example.test",
                    subject_key="PA",
                )
            )
            await session.commit()

            await backfill_ownership(session, admin)
            await session.refresh(server)

        async with SessionLocal() as session:
            identity = await session.get(McpIdentity, "bf-identity")
            server = await session.get(McpServer, "bf-server")
            assert identity is not None and server is not None
            # 父服务自己也没有归属 → 两者一起归管理员。
            assert server.owner_id == admin_id
            assert identity.owner_id == admin_id
        assert marker.exists(), "全部解析成功时应写入标记文件"
    finally:
        if not had_marker and marker.exists():
            marker.unlink()


async def test_backfill_ownership_refuses_unknown_subject(monkeypatch, tmp_path: Path):
    """服务归属与身份归属不一致时**不解析**：只报告，不把主体转给管理员。"""
    from app.bootstrap import backfill_ownership
    from app.db import SessionLocal
    from app.models import McpServer, User
    from app.settings import get_settings
    from db_reset import reset_database

    await reset_database()
    settings = get_settings()
    marker = settings.data_dir / ".ownership_backfilled"
    had_marker = marker.exists()
    if had_marker:
        marker.unlink()
    try:
        async with SessionLocal() as session:
            admin = User(username="backfill-admin2", role="admin", password_hash="x-hash")
            other = User(username="backfill-other", role="member", password_hash="y-hash")
            session.add(admin)
            session.add(other)
            await session.commit()
            await session.refresh(admin)
            await session.refresh(other)
            admin_id = admin.id
            other_id = other.id

            session.add(
                McpServer(
                    id="bf-server-2",
                    name="别人的服务",
                    slug="bf-server-2",
                    source_kind="manual",
                    transport="http",
                    url="https://memora.example.test/mcp",
                    owner_id=other_id,
                )
            )
            await session.commit()
            session.add(
                McpIdentity(
                    id="bf-identity-2",
                    owner_id=admin_id,
                    mcp_server_id="bf-server-2",
                    name="来路不明的身份",
                    instance_key="https://memora.example.test",
                    subject_key="PB",
                )
            )
            await session.commit()

            await backfill_ownership(session, admin)

        async with SessionLocal() as session:
            identity = await session.get(McpIdentity, "bf-identity-2")
            assert identity is not None
            # 未解析：归属保持原样，**没有**被转给父服务的归属、更没有被抹平。
            assert identity.owner_id == admin_id
        assert not marker.exists(), "有未解析的身份时不能写标记文件"
    finally:
        if not had_marker and marker.exists():
            marker.unlink()
