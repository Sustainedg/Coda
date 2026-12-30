"""T01：内核账号池三张新表与两处增量列的建表 / 默认值 / 唯一约束 / 旧库补列。

覆盖《统一凭据池与轮询层实施手册》T01 的必写测试：
1. 空库建表后能读写三张新表，默认值准确；
2. ``(type_id, slot_ref)`` 重复插入触发 ``IntegrityError``；
3. 缺少 ``credential_member_id`` 列的旧库跑补列后两张表都自动补齐、旧行可读。
"""
from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

import app.db as db
from app.db import SessionLocal
from app.models import (
    ADDITIVE_COLUMNS,
    KernelCredentialLease,
    KernelCredentialMember,
    KernelCredentialPool,
)
from db_reset import reset_database


@pytest_asyncio.fixture(autouse=True)
async def _fresh_db():
    """每个用例从干净的空库开始（隔离临时库，绝不碰正式库）。"""
    await reset_database()


async def test_new_tables_defaults_and_roundtrip():
    """三张新表都能读写，轮询策略默认值与手册完全一致。"""
    async with SessionLocal() as session:
        pool = KernelCredentialPool(type_id="demo-kernel")
        session.add(pool)
        member = KernelCredentialMember(type_id="demo-kernel", slot_ref="slot-a", label="主账号")
        session.add(member)
        await session.commit()
        await session.refresh(pool)
        await session.refresh(member)

        assert pool.enabled is False
        assert pool.strategy == "sequential_sticky"
        assert pool.sticky is True
        assert pool.max_concurrent_per_member == 3
        assert pool.freeze_seconds == 86400
        assert pool.auto_retry_on_quota is True
        assert pool.max_retries == 2

        assert member.sort_order == 0
        assert member.weight == 1
        assert member.enabled is True
        assert member.state == "ready"
        assert member.frozen_until is None

        lease = KernelCredentialLease(
            run_id="run-1",
            type_id="demo-kernel",
            member_id=member.id,
            expires_at=member.created_at,
        )
        session.add(lease)
        await session.commit()

        got = await session.get(KernelCredentialLease, "run-1")
        assert got is not None and got.member_id == member.id


async def test_member_slot_is_unique_per_type():
    """同一内核下同一个槽位不能重复入池（唯一约束）。"""
    async with SessionLocal() as session:
        session.add(KernelCredentialMember(type_id="demo-kernel", slot_ref="slot-a"))
        await session.commit()

    async with SessionLocal() as session:
        session.add(KernelCredentialMember(type_id="demo-kernel", slot_ref="slot-a"))
        with pytest.raises(IntegrityError):
            await session.commit()


def test_additive_columns_register_credential_member_id():
    """两处增量列都已登记进 ADDITIVE_COLUMNS（否则老库永远补不上）。"""
    assert ADDITIVE_COLUMNS["conversations"]["credential_member_id"] == "VARCHAR(64)"
    assert ADDITIVE_COLUMNS["usage_records"]["credential_member_id"] == "VARCHAR(64)"


async def test_missing_columns_are_added_to_old_database(monkeypatch, tmp_path):
    """模拟缺列的旧 conversations / usage_records 表：补列后列存在、旧行可读。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(
                "CREATE TABLE conversations (id VARCHAR NOT NULL PRIMARY KEY, title VARCHAR NOT NULL)"
            )
            await conn.exec_driver_sql(
                "CREATE TABLE usage_records (id VARCHAR NOT NULL PRIMARY KEY, run_id VARCHAR NOT NULL)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO conversations (id, title) VALUES ('c1', '老对话')"
            )
            await conn.exec_driver_sql(
                "INSERT INTO usage_records (id, run_id) VALUES ('u1', 'run-老')"
            )
            await conn.run_sync(
                db._add_missing_columns,
                {
                    "conversations": ADDITIVE_COLUMNS["conversations"],
                    "usage_records": ADDITIVE_COLUMNS["usage_records"],
                },
            )
            conv_cols = {
                row[1]
                for row in (await conn.exec_driver_sql("PRAGMA table_info(conversations)")).all()
            }
            usage_cols = {
                row[1]
                for row in (await conn.exec_driver_sql("PRAGMA table_info(usage_records)")).all()
            }
            conv_row = (
                await conn.exec_driver_sql(
                    "SELECT title, credential_member_id FROM conversations WHERE id = 'c1'"
                )
            ).one()
            usage_row = (
                await conn.exec_driver_sql(
                    "SELECT run_id, credential_member_id FROM usage_records WHERE id = 'u1'"
                )
            ).one()
    finally:
        await engine.dispose()

    assert "credential_member_id" in conv_cols
    assert "credential_member_id" in usage_cols
    assert tuple(conv_row) == ("老对话", None), "补列不能改动旧行"
    assert tuple(usage_row) == ("run-老", None), "补列不能改动旧行"
