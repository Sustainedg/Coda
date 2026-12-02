"""智能体知识库：模式命名、提示词声明与 Basic Memory MCP 物化。"""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app import knowledge_base
from app.agents.mcp import McpServerSpec
from app.bootstrap import _legacy_memory_mode, _looks_like_basic_memory
from app.models import AgentProfile, McpServer
from app.persona import compose_system_prompt
from app.runtime import agent_memory, memory_http
from app.runtime import memory_settings as memory_service
from app.security import encrypt


def _profile(**overrides) -> AgentProfile:
    base = {
        "id": "8cafe430d04643c18f58ed36940f8575",
        "name": "测试智能体",
        "type_id": "claude-code",
        "system_prompt": "你是测试员。",
        "memory_enabled": True,
        "memory_mode": "shared",
    }
    base.update(overrides)
    return AgentProfile(**base)


@pytest.fixture(autouse=True)
def _isolated_bm_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """把知识库本体指向每个用例独立的沙盒目录。

    开发机上 bm 装在 /app/data/home，``bm_config_dir()`` 会解析到**真实的**
    ``.basic-memory``（config.json 里登记着用户的真实记忆库路径）。存储位置
    API 一旦触发迁移，就会把真实笔记 move 进测试临时目录——所以本文件所有
    用例都必须在沙盒里读 config / 建项目。CI 干净 runner 上没有 bm，沙盒
    同样成立（目录不存在 = 空项目清单）。
    """
    sandbox = tmp_path / "bm-state"
    monkeypatch.setattr(memory_service, "bm_config_dir", lambda: sandbox)
    yield sandbox


# --- 模式与提示词 ------------------------------------------------------------


def test_shared_and_private_project_names():
    assert knowledge_base.project_name(_profile(memory_mode="shared")) == "agent-shared"
    # 独立模式按智能体 id 前 8 位生成稳定、可写进 bm 的项目名
    assert knowledge_base.project_name(_profile(memory_mode="private")) == "agent-8cafe430"


def test_notice_only_when_enabled():
    assert knowledge_base.notice(_profile(memory_enabled=False)) is None
    shared = knowledge_base.notice(_profile())
    assert shared is not None
    assert "【知识库】" in shared
    assert "共享知识库" in shared and "团队共享知识库" in shared
    private = knowledge_base.notice(_profile(memory_mode="private"))
    assert private is not None
    assert "本智能体独立知识库" in private and "agent-8cafe430" in private


def test_persona_injects_knowledge_base_before_persona():
    prompt = compose_system_prompt(
        _profile(core_memory="记事", user_preferences="偏好"), None
    )
    assert prompt is not None
    assert prompt.index("记事") < prompt.index("【知识库】") < prompt.index("你是测试员。")


def test_persona_unchanged_when_disabled():
    prompt = compose_system_prompt(_profile(memory_enabled=False), None)
    assert prompt is not None
    assert "【知识库】" not in prompt


# --- Basic Memory MCP 物化 ----------------------------------------------------


def test_is_memory_spec_matches_legacy_manual_rows():
    assert agent_memory.is_memory_spec(
        McpServerSpec(name="Basic Memory", slug="Basic-Memory", command="/x/bm", args=["mcp"])
    )
    assert agent_memory.is_memory_spec(
        McpServerSpec(
            name="任意名字",
            slug="whatever",
            command="/app/data/home/.local/bin/bm",
            args=["mcp"],
        )
    )
    assert not agent_memory.is_memory_spec(
        McpServerSpec(name="github", slug="github", command="npx", args=["server"])
    )


async def _spec(profile: AgentProfile):
    spec = await agent_memory.memory_spec(profile)
    assert spec.command == "/fake/bm"
    assert spec.args == ["mcp"]
    assert spec.slug == "basic-memory"
    assert spec.env["BASIC_MEMORY_CONFIG_DIR"] == "/fake/.basic-memory"
    assert spec.env["HOME"] == "/fake/home"
    return spec


@pytest.mark.asyncio
async def test_memory_spec_pins_project_and_config_dir(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(agent_memory.memory_settings, "find_bm", lambda: "/fake/bm")
    monkeypatch.setattr(
        agent_memory.memory_settings, "bm_config_dir", lambda: Path("/fake/.basic-memory")
    )
    monkeypatch.setattr(agent_memory.memory_settings, "bm_home", lambda: Path("/fake/home"))

    async def no_http() -> None:
        return None

    # 共享库默认优先常驻 HTTP；这里测 stdio 兜底，先把 HTTP 关掉。
    monkeypatch.setattr(agent_memory.memory_http, "shared_url", no_http)

    async def plural() -> bool:
        return True

    async def no_plural() -> bool:
        return False

    monkeypatch.setattr(
        agent_memory.memory_settings, "supports_plural_project_constraint", plural
    )
    private = await _spec(_profile(memory_mode="private"))
    assert private.env["BASIC_MEMORY_MCP_PROJECT"] == "agent-8cafe430"
    shared = await _spec(_profile(memory_mode="shared"))
    assert shared.env["BASIC_MEMORY_MCP_PROJECTS"] == "main,agent-shared"

    # 补丁缺失：安全回落到单项目，不能被无约束放行到所有项目
    monkeypatch.setattr(
        agent_memory.memory_settings, "supports_plural_project_constraint", no_plural
    )
    fallback = await _spec(_profile(memory_mode="shared"))
    assert fallback.env["BASIC_MEMORY_MCP_PROJECT"] == "agent-shared"
    # 另一个变量显式置空，覆盖服务环境里可能残留的约束
    assert fallback.env.get("BASIC_MEMORY_MCP_PROJECTS") in (None, "")


@pytest.mark.asyncio
async def test_memory_spec_prefers_warm_http_server(monkeypatch: pytest.MonkeyPatch):
    """共享库常驻 HTTP 就绪时，MCP 规格用 http，免掉每轮 bm 冷启动。"""

    async def ready_url() -> str:
        return "http://127.0.0.1:18999/mcp"

    monkeypatch.setattr(agent_memory.memory_http, "shared_url", ready_url)
    spec = await agent_memory.memory_spec(_profile(memory_mode="shared"))
    assert spec.transport == "http"
    assert spec.url == "http://127.0.0.1:18999/mcp"
    assert spec.command is None
    assert spec.slug == "basic-memory"


def test_http_mcp_toggle(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CODA_MEMORY_HTTP_MCP", "0")
    assert memory_http.enabled() is False
    monkeypatch.setenv("CODA_MEMORY_HTTP_MCP", "1")
    assert memory_http.enabled() is True


@pytest.mark.asyncio
async def test_http_mcp_skipped_when_egress_filter_on(monkeypatch: pytest.MonkeyPatch):
    """出口过滤开启时不用 HTTP（blackhole 代理可能误伤回环），交给 stdio。"""
    monkeypatch.setenv("CODA_MEMORY_HTTP_MCP", "1")
    monkeypatch.setattr(memory_http, "egress_mode", lambda: "block")
    assert await memory_http.shared_url() is None


# --- 接口读写 ------------------------------------------------------------------


async def test_api_roundtrip_memory_fields(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """创建带知识库 → Read 回传 → PATCH 换模式 → 不改时原样保留。"""

    async def fake_ensure(profile: AgentProfile) -> str:
        return knowledge_base.project_name(profile)

    async def fake_warm() -> None:
        return None

    monkeypatch.setattr(agent_memory, "ensure_project", fake_ensure)
    # 保存共享知识库会后台预热 HTTP MCP；测试里不要真的起 bm 进程。
    monkeypatch.setattr(agent_memory, "warm_shared", fake_warm)
    created = await client.post(
        "/api/agents",
        json={
            "name": "记忆测试",
            "type_id": "claude-code",
            "memory_enabled": True,
            "memory_mode": "private",
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["memory_enabled"] is True
    assert body["memory_mode"] == "private"

    # 不带字段的 PATCH 不改开关 / 模式
    renamed = await client.patch(f"/api/agents/{body['id']}", json={"name": "改名"})
    assert renamed.json()["memory_enabled"] is True
    assert renamed.json()["memory_mode"] == "private"

    switched = await client.patch(
        f"/api/agents/{body['id']}", json={"memory_mode": "shared"}
    )
    assert switched.json()["memory_mode"] == "shared"


def _bm_installed() -> bool:
    """本机是否装了 bm（CI 干净 runner 上没有；见 test_memory_settings.py 同名说明）。"""
    try:
        memory_service.find_bm()
        return True
    except memory_service.MemoryNotInstalledError:
        return False


async def test_health_endpoint_is_light_by_default(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """首屏健康检查不得自动跑 bm doctor（20 秒+，会 503）。

    断言的主干是「轻量检查不跑 doctor」；``installed`` 跟随本机是否装了 bm
    （装了 → true + 存储概览；没装 → false + 安装引导），两种环境都算对。
    """

    async def doctor() -> dict:
        raise AssertionError("默认健康检查不应跑 bm doctor")

    monkeypatch.setattr(memory_service, "doctor", doctor)
    response = await client.get("/api/system/memory/health")
    assert response.status_code == 200, response.text
    body = response.json()
    installed = _bm_installed()
    assert body["installed"] is installed, "installed 应如实反映本机 bm 安装状态"
    if not installed:
        # 未安装分支是「待安装」引导（_not_installed_response），没有 deep / doctor 字段
        assert body["install_command"], "未安装时应给出安装命令"
        assert "doctor" not in body
        return
    assert body["deep"] is False
    assert "doctor" not in body


async def test_embedding_endpoints(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """向量配置 / 项目索引状态 + 真实探测接口（探测本身用假实现）。"""

    async def status(*, force: bool = False) -> dict:
        return {
            "config": {"provider": "openai", "model": "text-embedding-3-small"},
            "projects": [{"name": "main", "reindex_recommended": False}],
        }

    async def probe() -> dict:
        return {"ok": True, "model": "text-embedding-3-small", "dimensions": 1536}

    monkeypatch.setattr(memory_service, "embedding_status", status)
    monkeypatch.setattr(memory_service, "test_embedding_model", probe)
    got = await client.get("/api/system/memory/embedding")
    assert got.status_code == 200
    assert got.json()["config"]["provider"] == "openai"
    tested = await client.post("/api/system/memory/embedding/test")
    assert tested.status_code == 200
    assert tested.json()["dimensions"] == 1536


async def test_reindex_endpoint_streams(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """重建索引用 SSE 逐行回显，最后 finished。"""

    async def stream(project: str):
        yield f"indexing {project}"
        yield "done"

    monkeypatch.setattr(memory_service, "stream_reindex", stream)
    response = await client.post("/api/system/memory/reindex", json={"project": "main"})
    assert response.status_code == 200
    assert "indexing main" in response.text
    assert '"ok": true' in response.text


async def test_storage_api_roundtrip(client: httpx.AsyncClient, tmp_path: Path):
    """笔记根目录：读取默认 → 保存自定义 → 非法值 422 → 恢复默认。

    ``projects`` 来自 bm 的 ``config.json`` —— 本机装了 bm 才有「main」项目，
    CI 干净 runner 上是空清单（同样是合法状态），只断言它是个列表。
    """
    got = await client.get("/api/system/memory/storage")
    assert got.status_code == 200
    assert isinstance(got.json()["projects"], list)

    root = tmp_path / "notes"
    saved = await client.put("/api/system/memory/storage", json={"notes_root": str(root)})
    assert saved.status_code == 200, saved.text
    assert saved.json()["notes_root"] == str(root.resolve())
    assert saved.json()["customized"] is True

    bad = await client.put("/api/system/memory/storage", json={"notes_root": "relative/path"})
    assert bad.status_code == 422
    assert "绝对路径" in bad.json()["detail"]

    reset = await client.put("/api/system/memory/storage", json={"notes_root": None})
    assert reset.status_code == 200
    assert reset.json()["customized"] is False


async def test_storage_api_state_root_roundtrip(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """本体目录：视图带 state_root 字段；独立保存不影响笔记根设置。

    字段语义：出现 = 保存它；缺省 = 不动（只改本体目录时笔记根设置原样保留）。
    """
    notes = tmp_path / "notes"
    saved_notes = await client.put(
        "/api/system/memory/storage", json={"notes_root": str(notes)}
    )
    assert saved_notes.status_code == 200, saved_notes.text
    assert saved_notes.json()["customized"] is True

    state = tmp_path / "state"
    saved_state = await client.put(
        "/api/system/memory/storage", json={"state_root": str(state)}
    )
    assert saved_state.status_code == 200, saved_state.text
    body = saved_state.json()
    assert body["state_root"] == str(state.resolve())
    assert body["state_customized"] is True
    # 只保存本体目录：笔记根设置不受影响（字段缺省 = 不动）。
    assert body["notes_root"] == str(notes.resolve())
    assert body["customized"] is True

    bad = await client.put("/api/system/memory/storage", json={"state_root": "relative"})
    assert bad.status_code == 422
    assert "绝对路径" in bad.json()["detail"]

    reset = await client.put("/api/system/memory/storage", json={"state_root": None})
    assert reset.status_code == 200
    assert reset.json()["state_customized"] is False


async def test_enabling_memory_requires_mcp_capability(client: httpx.AsyncClient):
    """不支持 MCP 的内核不能启用知识库（custom-cli 就没有 mcp 能力）。"""
    response = await client.post(
        "/api/agents",
        json={
            "name": "不支持 MCP",
            "type_id": "custom-cli",
            "memory_enabled": True,
        },
    )
    assert response.status_code == 422
    assert "不支持 MCP" in response.json()["detail"]


# --- 老库迁移识别 --------------------------------------------------------------


def test_legacy_memory_row_detection_and_mode():
    row = McpServer(
        id="m1",
        name="Basic Memory",
        slug="Basic-Memory",
        command="/app/data/home/.local/bin/bm",
        args=["mcp"],
    )
    assert _looks_like_basic_memory(row)
    assert _legacy_memory_mode(row) == "shared"

    shared = McpServer(
        id="m2",
        name="Basic Memory（共享库）",
        slug="Basic-Memory-shared",
        command="bm",
        args=["mcp"],
    )
    shared.env_encrypted = {
        "BASIC_MEMORY_MCP_PROJECTS": encrypt("main,agent-shared") or ""
    }
    assert _legacy_memory_mode(shared) == "shared"

    private = McpServer(
        id="m3",
        name="Basic Memory（独立）",
        slug="Basic-Memory-private",
        command="bm",
        args=["mcp"],
    )
    private.env_encrypted = {"BASIC_MEMORY_MCP_PROJECT": encrypt("agent-abc12345") or ""}
    assert _legacy_memory_mode(private) == "private"


async def test_backfill_agent_memory_migrates_manual_rows(client: httpx.AsyncClient):
    """升级迁移：手工分配的 Basic Memory → 智能体开关，且标记后只跑一次。"""
    from sqlmodel import select

    from app.bootstrap import backfill_agent_memory
    from app.db import SessionLocal
    from app.models import AgentMcpServer
    from app.settings import get_settings

    marker = get_settings().data_dir / ".agent_memory_backfilled"
    if marker.exists():
        marker.unlink()
    try:
        async with SessionLocal() as session:
            profile = AgentProfile(name="老部署智能体", type_id="claude-code")
            shared = McpServer(
                id="mcp-legacy-shared",
                name="Basic Memory",
                slug="Basic-Memory",
                command="/app/data/home/.local/bin/bm",
                args=["mcp"],
            )
            private = McpServer(
                id="mcp-legacy-private",
                name="Basic Memory（独立）",
                slug="Basic-Memory-private",
                command="/app/data/home/.local/bin/bm",
                args=["mcp"],
                env_encrypted={"BASIC_MEMORY_MCP_PROJECT": encrypt("agent-8cafe430") or ""},
            )
            session.add(profile)
            session.add(shared)
            session.add(private)
            await session.commit()
            await session.refresh(profile)
            profile_id = profile.id
            session.add(
                AgentMcpServer(agent_profile_id=profile_id, mcp_server_id=shared.id)
            )
            session.add(
                AgentMcpServer(agent_profile_id=profile_id, mcp_server_id=private.id)
            )
            await session.commit()

        async with SessionLocal() as session:
            assert await backfill_agent_memory(session) == 1

        async with SessionLocal() as session:
            migrated = await session.get(AgentProfile, profile_id)
            assert migrated is not None
            assert migrated.memory_enabled is True
            # 有一条私有项目约束 → 迁移成 private
            assert migrated.memory_mode == "private"
            links = (
                await session.execute(
                    select(AgentMcpServer).where(
                        AgentMcpServer.agent_profile_id == profile_id
                    )
                )
            ).scalars().all()
            assert links == []

        # 标记后幂等：再跑一次不迁移（用户后来手工加的条目不会被搬走）
        async with SessionLocal() as session:
            assert await backfill_agent_memory(session) == 0
    finally:
        if marker.exists():
            marker.unlink()