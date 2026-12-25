"""T01 · MCP 旧行为的基线快照。

这一份用例只描述**当前**（接入多身份之前）的既有行为，作为后续 T02–T16 的对照。
它不验证新功能，只把「不能被破坏的东西」钉死：

* 旧服务的**分配顺序**与去重语义（``mcp_ids`` 仍是完整有序列表）；
* 旧服务的**密文语义**（留空＝保持原值、掩码回显、库里存的是密文）；
* **物化后的配置解析树**（内核配置里 MCP 服务器的顺序与内容）；
* **HTTP MCP 工具链**（握手 → 列工具 → 读一篇笔记 → 关闭）能真实跑通一条；
* **可选服务故障只告警**（不影响其余服务器）；
* 当前四个内置项（image-gen / coda-admin / task-card / memora）、任务卡不可分配、
  辅助调用不挂载、Basic Memory 的默认路径。

按手册 §0.5：失败断言一律用**独立数据库会话**复查；秘密只以标签出现，
断言失败时不打印原字符串。
"""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

import httpx
import pytest
from sqlmodel import select

from app import knowledge_base
from app.agents import get_agent
from app.agents.base import AgentContext
from app.agents.builtin.harness_mcp import HttpConnection, McpPool
from app.agents.mcp import McpServerSpec
from app.db import SessionLocal
from app.models import AgentProfile, McpServer
from app.runtime import mcp as mcp_service
from app.security import decrypt
from mcp_fixtures import (
    FakeMcpUpstream,
    assign_mcp,
    auth_headers,
    create_agent,
    create_legacy_server,
    default_tools,
    register_user,
    stored_env_cipher,
)
#: pytest 只自动发现 conftest 与本模块里的夹具：把共用夹具显式引进来。
from mcp_fixtures import auth_client  # noqa: F401  # pytest 夹具导入

#: 旧服务里用的合成密钥：只出现在测试夹具与临时库里，不进任何日志或响应。
LEGACY_TOKEN = "synthetic-legacy-token-value"


async def test_legacy_order_and_headers(auth_client: httpx.AsyncClient):
    """旧 ``mcp_ids`` 接口的顺序、去重、密文与清空语义。"""
    user = await register_user(auth_client, "legacy-order-user")
    token = user["access_token"]

    first = await create_legacy_server(
        auth_client, token, "旧服务一", slug="legacy-s1", env={"FS_TOKEN": LEGACY_TOKEN}
    )
    second = await create_legacy_server(
        auth_client, token, "旧服务二", slug="legacy-s2"
    )
    agent = await create_agent(auth_client, token, "旧分配智能体")

    # 1) 顺序即请求顺序。
    assigned = await assign_mcp(auth_client, token, agent["id"], [first["id"], second["id"]])
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    assert body["mcp_ids"] == [first["id"], second["id"]]
    assert [brief["id"] for brief in body["mcp_servers"]] == [first["id"], second["id"]]

    # 2) 重复 id 只保留一条（去重后仍保持首次出现的顺序）。
    again = await assign_mcp(auth_client, token, agent["id"], [first["id"], first["id"]])
    assert again.status_code == 200, again.text
    assert again.json()["mcp_ids"] == [first["id"]]

    # 3) 交换顺序：接口照旧按请求顺序落库。
    swapped = await assign_mcp(auth_client, token, agent["id"], [second["id"], first["id"]])
    assert swapped.status_code == 200, swapped.text
    assert swapped.json()["mcp_ids"] == [second["id"], first["id"]]

    # 4) 编辑时留空 = 保持原值：解出来的值不变，接口只回掩码。
    before = await stored_env_cipher(first["id"], "FS_TOKEN")
    assert before and before != LEGACY_TOKEN, "库里存的必须是密文"
    patched = await auth_client.patch(
        f"/api/mcp-servers/{first['id']}",
        json={"env": {"FS_TOKEN": ""}},
        headers=auth_headers(token),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["env_keys"] == ["FS_TOKEN"]
    preview = patched.json()["env_preview"]["FS_TOKEN"]
    assert preview and preview != LEGACY_TOKEN, "接口只回掩码"
    assert LEGACY_TOKEN not in patched.text
    after = await stored_env_cipher(first["id"], "FS_TOKEN")
    assert after and after != LEGACY_TOKEN
    assert decrypt(after) == LEGACY_TOKEN, "留空＝保持原值，不能把值清掉"

    # 5) 清空：旧接口传空数组就是明确的「都不分配」。
    cleared = await assign_mcp(auth_client, token, agent["id"], [])
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["mcp_ids"] == []
    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(mcp_service.AgentMcpServer).where(
                    mcp_service.AgentMcpServer.agent_profile_id == agent["id"]
                )
            )
        ).scalars().all()
    assert rows == []


async def test_legacy_config_parse_tree_keeps_order(
    auth_client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """物化进内核配置后的**解析树**：顺序与内容都要对得上。"""
    user = await register_user(auth_client, "legacy-tree-user")
    token = user["access_token"]

    first = await create_legacy_server(
        auth_client,
        token,
        "树服务一",
        slug="tree-s1",
        env={"FS_TOKEN": LEGACY_TOKEN},
    )
    second = await create_legacy_server(
        auth_client, token, "树服务二", slug="tree-s2", command="npx"
    )
    agent = await create_agent(auth_client, token, "树解析智能体")
    assert (
        await assign_mcp(auth_client, token, agent["id"], [first["id"], second["id"]])
    ).status_code == 200

    # Codex 把分配到的服务器写进隔离配置目录的 config.toml（TOML 形状）。
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    (tmp_path / "codex").mkdir()
    async with SessionLocal() as session:
        profile = await session.get(AgentProfile, agent["id"])
        assert profile is not None
        specs = await mcp_service.mcp_servers_for_agent(session, profile)
    assert [spec.slug for spec in specs] == ["tree-s1", "tree-s2"]
    assert specs[0].env == {"FS_TOKEN": LEGACY_TOKEN}

    ctx = AgentContext(
        agent_id=agent["id"], agent_name="树解析智能体", home_dir=str(tmp_path / "home"), mcp_servers=specs
    )
    mount = get_agent("codex").mcp_mount(ctx)
    assert mount is not None
    parsed = tomllib.loads(mount.files["config.toml"])
    assert list(parsed["mcp_servers"]) == ["tree-s1", "tree-s2"]
    assert parsed["mcp_servers"]["tree-s1"]["env"]["FS_TOKEN"] == LEGACY_TOKEN
    assert parsed["mcp_servers"]["tree-s2"]["command"] == "npx"


async def test_http_tools_baseline(tmp_path: Path):
    """真实 ``HttpConnection`` + 本地模拟传输：握手 → 列工具 → 读笔记 → 关闭。"""
    upstream = FakeMcpUpstream(tools=default_tools(), tool_text="合成笔记正文")
    spec = McpServerSpec(
        name="HTTP 基线服务器",
        slug="http-baseline",
        transport="http",
        url="https://mcp.example.test/messages",
    )
    ctx = AgentContext(agent_id="a1", agent_name="基线", workspace_dir=str(tmp_path))
    client = httpx.AsyncClient(transport=upstream.transport())
    connection = HttpConnection(spec, ctx, client=client)
    await connection.connect(2)
    try:
        tools = await connection.list_tools(2)
        assert [item["name"] for item in tools] == ["read_note"]
        result = await connection.call_tool("read_note", {"path": "笔记.md"}, 2)
        assert result.is_error is False
        assert result.text == "合成笔记正文"
    finally:
        await connection.close()

    # 握手顺序：initialize → notifications/initialized → tools/list → tools/call。
    assert [call.rpc for call in upstream.calls] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]
    # 没有鉴权头的请求记成「匿名」，原始头一律不留。
    assert {call.label for call in upstream.calls} == {"匿名"}
    assert all("auth" not in call.flags for call in upstream.calls)
    # 协商出的协议版本要带回后续请求。
    assert "proto" in upstream.calls[-1].flags


async def test_optional_service_failure_only_warns(tmp_path: Path):
    """可选服务连不上时只告警：其余服务器的工具照常可用。"""
    upstream = FakeMcpUpstream(tools=default_tools(), tool_text="合成笔记正文")
    upstream.fail_paths = ("/broken",)
    good = McpServerSpec(
        name="可用服务器",
        slug="good",
        transport="http",
        url="https://mcp.example.test/messages",
    )
    broken = McpServerSpec(
        name="坏掉的服务器",
        slug="broken",
        transport="http",
        url="https://mcp.example.test/broken",
    )
    ctx = AgentContext(
        agent_id="a1",
        agent_name="基线",
        workspace_dir=str(tmp_path),
        mcp_servers=[good, broken],
    )
    pool = McpPool(
        ctx,
        connect_timeout=5,
        call_timeout=5,
        client_factory=lambda: httpx.AsyncClient(transport=upstream.transport()),
    )
    warnings = await pool.connect_all()
    try:
        assert warnings and "连接失败" in warnings[0]
        names = {item["function"]["name"] for item in pool.tool_specs()}
        assert names == {"mcp__good__read_note"}
        result = await pool.call("mcp__good__read_note", {"path": "笔记.md"})
        assert result.text == "合成笔记正文"
    finally:
        await pool.close()


async def test_builtin_baseline(auth_client: httpx.AsyncClient):
    """当前的内置项：四个、任务卡不可分配、Memora 默认「待配置」。"""
    user = await register_user(auth_client, "builtin-baseline-user")
    token = user["access_token"]
    async with SessionLocal() as session:
        # 注册时平台已经给这个用户播种过一轮；再播种是幂等的（不再新建）。
        assert await mcp_service.ensure_builtin_servers(session, user["user"]["id"]) == 0
        assert await mcp_service.ensure_builtin_servers(session, user["user"]["id"]) == 0
    items = (await auth_client.get("/api/mcp-servers", headers=auth_headers(token))).json()["items"]
    builtins = {item["builtin_key"]: item for item in items if item["builtin_key"]}
    assert set(builtins) == {"image-gen", "coda-admin", "task-card", "memora"}
    assert builtins["task-card"]["assignable"] is False
    assert builtins["task-card"]["editable"] is False
    assert builtins["image-gen"]["assignable"] is True
    assert builtins["coda-admin"]["assignable"] is True
    # Memora：HTTP 独立身份项，地址为空即「待配置」，不报「内置脚本缺失」。
    assert builtins["memora"]["auth_mode"] == "identity"
    assert builtins["memora"]["memory_provider"] == "memora"
    assert builtins["memora"]["available"] is False
    assert builtins["memora"]["endpoint_editable"] is True
    assert not builtins["memora"]["note"]


async def test_auxiliary_run_does_not_mount_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """辅助运行（起标题等）不查分配、不写配置、不起子进程。"""
    definition = get_agent("openai-harness")

    async def fake_servers(_session, _profile, **_kwargs):
        return [McpServerSpec(name="不该挂的", slug="nope", command="npx")]

    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", fake_servers)
    ctx = AgentContext(agent_id="a1", agent_name="辅助", workspace_dir=str(tmp_path), auxiliary=True)
    warnings = await mcp_service.prepare_mcp_home(None, definition, None, None, ctx)
    assert warnings == []
    assert ctx.mcp_servers == []
    assert ctx.home_dir is None


def test_basic_memory_default_path():
    """Basic Memory 的默认路径：共享模式的项目名与提示词块。"""
    profile = AgentProfile(
        id="8cafe430d04643c18f58ed36940f8575",
        name="基线智能体",
        type_id="claude-code",
        memory_enabled=True,
        memory_mode="shared",
    )
    assert knowledge_base.memory_enabled(profile) is True
    assert knowledge_base.project_name(profile) == "agent-shared"
    notice = knowledge_base.notice(profile)
    assert notice is not None
    assert "【知识库】" in notice
    assert "agent-shared" in notice
    assert "basic-memory" in notice

    off = AgentProfile(
        id="8cafe430d04643c18f58ed36940f8575",
        name="基线智能体",
        type_id="claude-code",
        memory_enabled=False,
    )
    assert knowledge_base.notice(off) is None
    assert knowledge_base.project_name(off) == "agent-shared"


async def test_legacy_server_rows_are_readable_after_reset(auth_client: httpx.AsyncClient):
    """库里的旧行在独立会话里读得回来（软删除 / 密文都不影响）。"""
    user = await register_user(auth_client, "legacy-row-user")
    token = user["access_token"]
    server = await create_legacy_server(
        auth_client, token, "行服务", slug="row-s1", env={"FS_TOKEN": LEGACY_TOKEN}
    )
    async with SessionLocal() as session:
        row = await session.get(McpServer, server["id"])
        assert row is not None
        assert row.transport == "stdio"
        assert row.owner_id == user["user"]["id"]
        assert row.env_encrypted["FS_TOKEN"] != LEGACY_TOKEN
        payload = json.loads(json.dumps(row.env_encrypted))
        assert LEGACY_TOKEN not in json.dumps(payload, ensure_ascii=False)
