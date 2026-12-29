"""异步 SQLite 引擎与会话工具。"""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateIndex
from sqlmodel import SQLModel

from .settings import get_settings

logger = logging.getLogger("coda")

#: SQLite 同一时刻只允许一个写者。轨迹采集 / 标题生成 / 运行落库与接口写入各用各的连接，
#: 撞上瞬时写锁很常见：给一个明确的等待窗口，比默认 5 秒后抛 "database is locked" 稳得多。
_SQLITE_BUSY_TIMEOUT_SECONDS = 30

_settings = get_settings()
engine = create_async_engine(
    _settings.sqlalchemy_url,
    echo=False,
    future=True,
    connect_args=(
        {"check_same_thread": False, "timeout": _SQLITE_BUSY_TIMEOUT_SECONDS}
        if _settings.sqlalchemy_url.startswith("sqlite")
        else {}
    ),
)
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@event.listens_for(engine.sync_engine, "connect")
def _sqlite_pragmas(dbapi_connection, _record) -> None:
    """SQLite 连接级配置：外键生效、WAL、提交成本与撞锁时的等待窗口。"""
    if _settings.sqlalchemy_url.startswith("sqlite"):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")  # 不开它，ON DELETE CASCADE 不生效
        cursor.execute("PRAGMA journal_mode=WAL")
        # WAL 下 NORMAL 已经足够：提交写进 WAL 就返回，崩溃只会丢最后几条已提交事务，
        # 库本身不会坏。默认的 FULL 每次提交都 fsync 主库，磁盘一慢（同步盘 / 容器 / 高 I/O）
        # 单次提交能拖到秒级，而 SQLite 只有一个写者 —— 这段时间里所有写入都在排队，
        # 排队超时就报 "database is locked"（实测高 I/O 下 10 个用例要 200 秒且必失败，
        # 换成 NORMAL 后 14 秒全绿）。
        cursor.execute("PRAGMA synchronous=NORMAL")
        # 毫秒单位；显式设置是为了让「等锁」的语义不受驱动默认值影响。
        cursor.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_SECONDS * 1000}")
        cursor.close()


def _add_missing_columns(connection, columns_by_table: dict[str, dict[str, str]]) -> None:
    """给**已存在**的表补齐后加的可选列（幂等）。

    ``create_all`` 只会建缺失的表，不会 ``ALTER`` 旧表；而本地库含真实数据、禁止重建，
    因此"后加的可选列"登记在 ``models.ADDITIVE_COLUMNS``（对话域）与
    ``collab.tables.ADDITIVE_COLUMNS``（协作域），由这里安全地补上：
    带默认值、旧行留空，既不丢数据也不改约束。
    """
    for table, columns in columns_by_table.items():
        existing = {
            row[1] for row in connection.exec_driver_sql(f"PRAGMA table_info({table})").all()
        }
        if not existing:  # 表还不存在：create_all 已经按最新结构建好
            continue
        for name, ddl in columns.items():
            if name not in existing:
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


async def init_db() -> None:
    from . import models  # 注册表结构，并取用对话域的后加列声明
    from .collab import tables as collab_tables  # 协作域的表结构与后加列声明
    from .devices import tables as device_tables  # 设备域的表结构与后加列声明
    from .im import tables as im_tables  # IM 域的表结构与后加列声明
    from .mcp_server import tables as mcp_server_tables  # 对外 MCP Server 的旁路表

    additive_columns = {
        **models.ADDITIVE_COLUMNS,
        **collab_tables.ADDITIVE_COLUMNS,
        **device_tables.ADDITIVE_COLUMNS,
        **im_tables.ADDITIVE_COLUMNS,
        **mcp_server_tables.ADDITIVE_COLUMNS,
    }
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
        if _settings.sqlalchemy_url.startswith("sqlite"):
            await conn.run_sync(_add_missing_columns, additive_columns)
            # 老库补索引：create_all 只给**新表**建索引，已经存在的表不会补上模型里
            # 新声明的索引。checkfirst=True 对新表是 no-op，对老表才是真正的补建。
            # 这些索引不是可有可无的性能优化 —— 缺了它们，对话列表会退化成全表扫
            # （见 models.Message 的 ix_messages_conv_created 注释）。
            await conn.run_sync(_create_missing_indexes)


#: 需要在老库上补建的索引：(表, 索引名)。与模型里的定义一一对应，
#: 改模型时同步改这里 —— 少一条就等于那个索引在老库上永远建不出来。
_REQUIRED_INDEXES: tuple[tuple[str, str], ...] = (
    # 对话列表取「每条对话的最后一条消息」：没有它就得回表读整行（含几 MB 的 parts）。
    ("messages", "ix_messages_conv_created"),
    # 外部 MCP 观测：运行结束后按 run_id 反查助手消息（老库补列后必须补索引）。
    ("messages", "ix_messages_run_id"),
    # 双轨去重键：老库补列后用模型的索引定义建一次（create_all 只对新表建索引）。
    # 多个 NULL 的唯一索引在 SQLite 合法。
    ("usage_records", "uq_usage_records_upstream_request_id"),
    # MCP 多身份：三个**条件唯一索引**。它们是约束，不是性能优化 ——
    # 「一个身份只能有一枚 active 凭据」「同一主体只能有一个身份」
    # 「独占身份只能被一个智能体占用」全靠数据库兜底，少建一条就等于约束失效。
    ("mcp_identity_credentials", "uq_mcp_active_credential"),
    ("mcp_identities", "uq_mcp_verified_subject"),
    ("agent_mcp_servers", "uq_agent_mcp_exclusive_identity"),
    # 绑定表 identity_id 上的普通查询索引：新库由 create_all 随模型建出来，
    # 老库补列时不建索引 —— 不登记就会让空库与升级后的旧库结构不一致。
    ("agent_mcp_servers", "ix_agent_mcp_servers_identity_id"),
    # 用量页旧消息段与技能回填按 (role, created_at) 范围扫描，避免全表扫。
    ("messages", "ix_messages_role_created"),
    # 账本范围汇总索引：兜底确保早期版本建表也具备这些查询索引。
    ("usage_records", "ix_usage_records_owner_created"),
    ("usage_records", "ix_usage_records_conversation_created"),
    ("usage_records", "ix_usage_records_profile_created"),
)


def _index_exists(connection, table_name: str, index_name: str) -> bool:
    """索引是否已存在。

    SQLite 上直接查 ``sqlite_master``：SQLAlchemy 的反射**不支持表达式索引**
    （例如 ``coalesce(owner_id, '__local__')`` 那个条件唯一索引），走
    ``has_index`` 会误判成「不存在」，然后重复建索引直接报错。
    """
    if connection.dialect.name == "sqlite":
        row = connection.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
            (index_name,),
        ).first()
        return row is not None
    return connection.dialect.has_index(connection, table_name, index_name)


def _create_missing_indexes(connection) -> None:
    """按模型定义补建缺失的索引（幂等：已存在就跳过）。

    大库上建索引要扫全表（几百 MB 的库可能几秒），期间持有写锁 —— 所以打条日志，
    别让人对着「服务启动卡住」猜。``checkfirst=True`` 让重复启动是 no-op。
    """
    for table_name, index_name in _REQUIRED_INDEXES:
        table = SQLModel.metadata.tables.get(table_name)
        if table is None:
            continue
        index = next((idx for idx in table.indexes if idx.name == index_name), None)
        if index is None:
            continue
        if _index_exists(connection, table_name, index_name):
            continue
        logger.info("补建索引：%s.%s（老库缺这个索引，大库上要几秒）", table_name, index_name)
        # 不用 ``index.create(checkfirst=True)``：它内部的反射同样认不出表达式索引，
        # 会重复建并报错。这里自己判断存在性，再直接发 DDL。
        connection.execute(CreateIndex(index))
        logger.info("索引补建完成：%s.%s", table_name, index_name)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
