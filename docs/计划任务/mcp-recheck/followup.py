"""追加复审。仅临时库，不启动模型。退出码 1 表示有验收条件未满足。"""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

if __name__ != "__main__":
    raise SystemExit("请单独运行本脚本")

backend = Path(__file__).resolve().parents[3] / "backend"
sys.path[:0] = [str(backend), str(backend / "tests")]
import conftest  # 先建立项目测试隔离环境，再加载应用
from db_reset import assert_isolated_database

assert_isolated_database()
import helpers
from app.agents.skills import SkillSpec
from app.db import SessionLocal, engine, init_db
from app.main import app
from app.models import AgentProfile, Conversation, McpServer, Message
from app.runtime import mcp, service, skills
from app.runtime.mcp_bridge_protocol import BridgeProtocolState


failed = set()


def check(label, ok, observed):
    print("通过" if ok else "未通过", label, observed)
    if not ok:
        failed.add(label)


async def prepare(client, kind):
    agent = await helpers.make_agent(client, type_id=kind, options={})
    root = Path(os.environ["CODA_TEST_ROOT"]) / kind
    root.mkdir()
    (root / "SKILL.md").write_text(
        "---\nname: audit-demo\ndescription: 复审技能\n---\n测试正文", encoding="utf-8"
    )
    response = await client.post(
        "/api/conversations", json={"agent_profile_id": agent["id"], "workspace_dir": str(root)}
    )
    assert response.status_code == 201, response.text
    cid = response.json()["id"]
    if kind == "claude-code":
        async with SessionLocal() as session:
            row = await session.get(Conversation, cid)
            row.session_id = "stale-session"
            await session.commit()

    async def assigned(*args, **kwargs):
        if kind == "claude-code":
            return []
        return [SkillSpec(type_id=kind, slug="audit-demo", name="audit-demo",
                          path=str(root), description="复审技能", fingerprint="demo")]

    payload = SimpleNamespace(content="你好", attachments=None, workspace_dir=None, reset_session=False)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(skills, "skills_for_agent", assigned)
        async with SessionLocal() as session:
            prepared = await service.prepare_run(session, cid, payload)
            ctx = prepared.ctx
            if kind == "openai-harness":
                prompt = ctx.system_prompt or ""
                count = prompt.count("<available_skills>")
                check("R4a 技能索引", count == 1 and "audit-demo" in prompt,
                      {"分配数": len(ctx.skills), "索引数": count})
            else:
                check("R4b 新家目录禁止续接旧会话", ctx.session_id is None,
                      (ctx.session_id, prepared.skill_warnings))
            mid = prepared.assistant_message.id
            await service.abort_prepared(prepared)
        async with SessionLocal() as verify:
            message = await verify.get(Message, mid)
            status = message.status if message else None
            check("R7a 启动前中止", not service.registry.active_for(cid) and status != "streaming",
                  (kind, status))


async def switch_kernel(client):
    agent = await helpers.make_agent(client, type_id="claude-code", options={})
    aid = agent["id"]
    profile_url = f"/api/agents/{aid}"
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, aid)
        session.add(McpServer(
            id="svc", owner_id=profile.owner_id, name="复审", slug="demo", source_kind="manual",
            transport="sse", url="http://localhost:12345/sse", auth_mode="none",
            env_encrypted={}, headers_encrypted={}, available=True, enabled=True,
        ))
        await session.commit()
    original = mcp._resolve_bindings

    async def pause_after_read(*args, **kwargs):
        # 在旧内核校验通过和条件写入之间，用独立 API 请求完成换核。
        with pytest.MonkeyPatch.context() as inner:
            inner.setattr(mcp, "_resolve_bindings", original)
            changed = await client.patch(profile_url, json={"type_id": "codex"})
            assert changed.status_code == 200, changed.text
        return await original(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(mcp, "_resolve_bindings", pause_after_read)
        result = await client.put(profile_url + "/mcp-servers", json={
            "expected_type_id": "claude-code", "expected_revision": agent["mcp_revision"],
            "bindings": [{"mcp_server_id": "svc"}],
        })
    saved = (await client.get(profile_url)).json()
    check("R2a 并发换核", result.status_code == 409 and saved["type_id"] == "codex"
          and not saved["mcp_ids"], (result.status_code, saved["type_id"], saved["mcp_ids"]))


async def main():
    try:
        await init_db()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as client:
            await prepare(client, "openai-harness")
            await prepare(client, "claude-code")
            await switch_kernel(client)
        state = BridgeProtocolState()
        for i in range(1000):
            await state.close_lease(str(i))
        await state.close_all()
        count = len(getattr(state, "_closed_leases", ()))
        check("R7b 已关闭租约标记", count == 0, count)
    finally:
        await engine.dispose()
    return int(bool(failed))


sys.exit(asyncio.run(main()))
