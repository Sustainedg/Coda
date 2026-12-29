"""P1 启动预热（warmup）：后台队列与 health 暴露的契约。

注意：``httpx.ASGITransport`` **不执行 lifespan**，所以它不会触发真实预热。
用例要么直接驱动 ``_background_warmup`` / ``_run_warmup_step``，要么显式替换重活
步骤——这样既快又确定，也不依赖本机装了哪些内核。
"""
from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from app import main as app_main
from db_reset import reset_database


@pytest_asyncio.fixture
async def client():
    """隔离数据库 + 复位预热状态（ASGITransport 不跑 lifespan，状态由用例自己负责）。"""
    await reset_database()
    from httpx import ASGITransport, AsyncClient

    state = app_main.warmup_state
    saved = (state.done, state.current, state.started_at)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app_main.app),
            base_url="http://test",
        ) as c:
            yield c
    finally:
        state.done, state.current, state.started_at = saved


async def test_health_returns_warmup_and_status_ok(client):
    """health 必须带 warmup 字段；老字段保持原样。"""
    resp = await client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    # 老字段原样保留（壳的 watchBackendRestart 与 CI 冒烟都依赖）
    assert body["status"] == "ok"
    assert body["version"]
    # 新字段形状
    assert isinstance(body["warmup"], dict)
    assert set(body["warmup"]) == {"done", "current", "started_at"}
    assert isinstance(body["warmup"]["done"], bool)


async def test_warmup_step_failure_is_swallowed_and_later_steps_continue():
    """某一步炸了：异常被吞、current 复位，后续步骤照常执行。"""
    calls: list[str] = []

    async def boom() -> None:
        calls.append("boom")
        raise RuntimeError("技能扫描失败（测试注入）")

    async def after() -> None:
        calls.append("after")

    await app_main._run_warmup_step("skills", boom)
    assert app_main.warmup_state.current is None  # 异常后 current 复位
    await app_main._run_warmup_step("collab-recover", after)
    assert calls == ["boom", "after"]  # 后续步骤没被上一把炸掉


async def test_warmup_task_cancellable():
    """退出路径取消 warmup task：正在执行的步骤能被取消，状态不挂在「扫描中」。"""
    warmup_state = app_main.warmup_state
    saved_done = warmup_state.done
    warmup_state.done = False
    warmup_state.current = None
    try:

        async def slow() -> None:
            warmup_state.current = "skills"
            await asyncio.sleep(60)  # 模拟内核播种子进程长跑

        task = asyncio.create_task(app_main._run_warmup_step("skills", slow))
        # 等步骤真正开跑（current 被置位）
        for _ in range(50):
            if warmup_state.current == "skills":
                break
            await asyncio.sleep(0.02)
        assert warmup_state.current == "skills"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # finally 块复位了 current，状态不会挂在「扫描中」
        assert warmup_state.current is None
    finally:
        warmup_state.done = saved_done
        warmup_state.current = None


async def test_background_warmup_runs_steps_in_order_and_marks_done(monkeypatch):
    """真实队列逻辑：各步骤按序执行、过程中 done=False、结束后 done=True。"""
    await reset_database()
    calls: list[str] = []
    done_during_steps: list[bool] = []

    async def fake_scan(session) -> None:
        calls.append("skills")
        done_during_steps.append(app_main.warmup_state.done)

    async def fake_seed(session) -> int:
        calls.append("builtin-mcp")
        return 0

    async def fake_pin(session) -> int:
        calls.append("collab-graphs")
        return 0

    async def fake_recover(session) -> int:
        calls.append("collab-recover")
        return 0

    async def fake_backfill_skill_usage() -> dict[str, int]:
        calls.append("skill-usage-backfill")
        return {"skipped": 1, "scanned": 0, "inserted": 0}

    monkeypatch.setattr(app_main, "_scan_skills", fake_scan)
    monkeypatch.setattr(app_main.mcp_service, "ensure_builtin_servers_for_all", fake_seed)
    monkeypatch.setattr(app_main.collab, "backfill_run_graphs", fake_pin)
    monkeypatch.setattr(app_main.collab, "recover_interrupted", fake_recover)
    monkeypatch.setattr(
        app_main.skill_usage_service, "backfill_skill_usage", fake_backfill_skill_usage
    )

    warmup_state = app_main.warmup_state
    saved = (warmup_state.done, warmup_state.current, warmup_state.started_at)
    try:
        warmup_state.done = True  # 用一个错的初值证明队列会先把它翻成 False
        warmup_state.current = "stale"
        await app_main._background_warmup()

        assert calls == [
            "skills",
            "builtin-mcp",
            "collab-graphs",
            "collab-recover",
            "skill-usage-backfill",
        ]
        assert done_during_steps == [False]
        assert warmup_state.done is True
        assert warmup_state.current is None
        assert warmup_state.started_at  # 写入过 ISO 时间
    finally:
        warmup_state.done, warmup_state.current, warmup_state.started_at = saved
