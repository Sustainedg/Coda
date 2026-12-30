"""OpenCode V2 适配器单元测试。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agents import AgentContext, AgentRun, get_agent
from app.agents.builtin import opencode as mod
from app.agents.events import EventType
from app.agents.mcp import McpServerSpec
from app.agents.skills import SkillSpec

FIXTURE_EVENTS = (
    Path(__file__).parent / "fixtures" / "kernels" / "opencode" / "run_events.jsonl"
)


def _agent():
    return get_agent("opencode")


def _ctx(**overrides) -> AgentContext:
    base = dict(
        agent_id="agent-1",
        agent_name="测试 OpenCode",
        gateway_url="https://gw.example.com/v1/",
        api_key="sk-test-secret",
        model="auto/deepseek-v4.1-flash",
        prompt="你好",
    )
    base.update(overrides)
    return AgentContext(**base)


def _run(ctx: AgentContext | None = None) -> AgentRun:
    return AgentRun(definition=_agent(), ctx=ctx or _ctx())


# -- 元数据与版本门禁 --------------------------------------------------------


def test_metadata_and_contract():
    agent = _agent()
    assert agent.id == "opencode"
    assert agent.usage_protocol == "opencode"
    assert agent.auto_provision is False
    assert agent.skill_invocation_tool_names == ("skill",)
    assert agent.capabilities.skills is True
    assert agent.capabilities.mcp is True
    assert agent.capabilities.recording_gateway is True
    assert agent.provisioner is not None
    assert "--ignore-scripts" not in " ".join(agent.provisioner.install_argv)
    # 默认安全红线：auto_approve 必须默认关闭。
    auto_field = next(f for f in agent.config_fields if f.key == "auto_approve")
    assert auto_field.default is False
    env_field = next(f for f in agent.config_fields if f.key == "env")
    assert env_field.group == "env"


async def test_availability_and_probe_version_gates(monkeypatch):
    agent = _agent()

    monkeypatch.setattr(mod.shutil, "which", lambda _name: None)
    monkeypatch.setattr(mod.os.path, "isfile", lambda _p: False)
    avail = agent.availability()
    assert avail.installed is False

    monkeypatch.setattr(mod.shutil, "which", lambda _name: "/usr/bin/opencode")
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="opencode v1.2.15\n", stderr=""),
    )
    avail = agent.availability()
    assert avail.installed is True
    assert "V1" in (avail.detail or "")
    ok, msg = await agent.probe(_ctx())
    assert ok is False
    assert "V1" in msg

    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=135, stdout="", stderr="Bus error"),
    )
    avail = agent.availability()
    assert avail.installed is True
    assert "AVX2" in (avail.detail or "")

    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="opencode v2.4.4\n", stderr=""),
    )
    avail = agent.availability()
    assert avail.installed is True
    assert avail.version == "2.4.4"
    assert avail.detail == "/usr/bin/opencode"

    # probe 在未绑定网关/模型/密钥或直通时直接返回 False。
    ok, msg = await agent.probe(_ctx(gateway_url=None))
    assert ok is False and "兼容网关" in msg
    ok, msg = await agent.probe(_ctx(gateway_passthrough=True))
    assert ok is False and "直通" in msg

    ok, msg = await agent.probe(_ctx())
    assert ok is True
    assert "2.4.4" in msg


# -- 配置合成、启动命令与跨平台路径 ------------------------------------------


def test_build_invocation_requires_gateway_model_and_key():
    agent = _agent()
    with pytest.raises(ValueError, match="兼容网关"):
        agent.build_invocation(_ctx(gateway_url=None))
    with pytest.raises(ValueError, match="兼容网关"):
        agent.build_invocation(_ctx(model=None))
    with pytest.raises(ValueError, match="兼容网关"):
        agent.build_invocation(_ctx(api_key=None))
    with pytest.raises(ValueError, match="直通"):
        agent.build_invocation(_ctx(gateway_passthrough=True))
    # auth_style=none 允许无 api_key。
    inv = agent.build_invocation(_ctx(api_key=None, auth_style="none"))
    cfg = json.loads(inv.env["OPENCODE_CONFIG_CONTENT"])
    assert cfg["providers"]["coda"]["env"] == []


def test_build_invocation_argv_env_and_windows_safe_persona(tmp_path):
    agent = _agent()
    home = tmp_path / "opencode-home"
    ctx = _ctx(
        home_dir=str(home),
        workspace_dir=str(tmp_path / "ws"),
        session_id="ses_abc_123",
        system_prompt="你是代码助手。\n请保持简洁。",
        prompt="第一行\r\n第二行\t第三行",
        context_limit_tokens=100_000,
        context_trigger_tokens=80_000,
        options={
            "gateway_api": "anthropic-compatible",
            "file_access_scope": "workspace_only",
            "variant": "high",
            "show_thinking": True,
            "auto_approve": True,
        },
        skills=[SkillSpec(name="demo", slug="demo-skill", description="d", path=str(tmp_path))],
        mcp_servers=[
            McpServerSpec(
                name="My Server!",
                slug="my.server!",
                transport="http",
                url="https://mcp.example.com",
                headers={"Authorization": "Bearer secret-tok"},
                required=True,
            )
        ],
    )
    inv = agent.build_invocation(ctx)

    assert inv.argv[:5] == ["opencode", "run", "--standalone", "--format", "json"]
    assert "--archived" in inv.argv
    assert "--session" in inv.argv and "ses_abc_123" in inv.argv
    assert "--model" in inv.argv and "coda/auto/deepseek-v4.1-flash#high" in inv.argv
    assert "--variant" not in inv.argv
    assert "--thinking" in inv.argv
    assert "--auto" in inv.argv
    title_idx = inv.argv.index("--title")
    assert "\n" not in inv.argv[title_idx + 1]
    assert "\r" not in inv.argv[title_idx + 1]
    assert inv.stdin == ctx.prompt

    # 零明文：OPENCODE_CONFIG_CONTENT 不得含密钥或 {{RUN_DIR}}。
    raw_cfg = inv.env["OPENCODE_CONFIG_CONTENT"]
    assert "sk-test-secret" not in raw_cfg
    assert "secret-tok" not in raw_cfg
    assert "{{RUN_DIR}}" not in raw_cfg
    assert inv.env["CODA_MCP_BEARER_0"] == "secret-tok"

    cfg = json.loads(raw_cfg)
    assert cfg["providers"]["coda"]["package"] == "@opencode/ai/providers/anthropic-compatible"
    assert cfg["providers"]["coda"]["settings"]["baseURL"] == "https://gw.example.com/v1"
    assert cfg["providers"]["coda"]["headers"] == {
        "Authorization": "Bearer {env:CODA_GATEWAY_API_KEY}"
    }
    assert cfg["compaction"] == {"auto": True, "keep": {"tokens": 20000}, "buffer": "20%"}

    # 人格文件写入隔离家并用正斜杠引用。
    persona_path = home / "persona.md"
    assert persona_path.read_text(encoding="utf-8") == ctx.system_prompt
    assert cfg["agents"]["coda"]["system"] == f"{{file:{persona_path.as_posix()}}}"

    # workspace_only 追加 external_directory: deny。
    assert {"action": "external_directory", "resource": "*", "effect": "deny"} in cfg["permissions"]

    # policies.mcp.use 与 mounted_names 同源一致。
    mount = agent.mcp_mount(ctx)
    expected_key = mount.mounted_names["my.server!"]
    assert {"action": "mcp.use", "resource": expected_key, "effect": "allow"} in cfg["policies"]
    assert {"action": "skill.use", "resource": "demo-skill", "effect": "allow"} in cfg["policies"]


def test_build_invocation_auxiliary_is_isolated(tmp_path):
    agent = _agent()
    home = tmp_path / "opencode-home"
    ctx = _ctx(
        home_dir=str(home),
        session_id="ses_should_not_use",
        auxiliary=True,
        mcp_servers=[
            McpServerSpec(
                name="memora",
                slug="memora",
                transport="http",
                url="https://mcp.example.com",
                headers={"Authorization": "Bearer secret-tok"},
                required=True,
            )
        ],
    )
    inv = agent.build_invocation(ctx)
    assert "--session" not in inv.argv
    assert "--thinking" not in inv.argv
    assert "--auto" not in inv.argv
    assert inv.env["XDG_CONFIG_HOME"] == "{{RUN_DIR}}/aux-xdg/config"
    assert inv.env["XDG_DATA_HOME"] == "{{RUN_DIR}}/aux-xdg/data"
    assert inv.env["OPENCODE_CONFIG_DIR"] == "{{RUN_DIR}}/aux-xdg/config/opencode"
    assert "CODA_MCP_BEARER_0" not in inv.env
    assert not (home / "persona.md").exists()

    cfg = json.loads(inv.env["OPENCODE_CONFIG_CONTENT"])
    assert {"action": "tool.use", "resource": "*", "effect": "deny"} in cfg["policies"]
    assert cfg["compaction"] == {"auto": False}
    assert "system" not in cfg["agents"]["coda"]


def test_build_invocation_auxiliary_system_prompt_goes_to_stdin():
    agent = _agent()
    inv = agent.build_invocation(
        _ctx(
            auxiliary=True,
            system_prompt="不要展开 {env:SECRET} 或 {file:/etc/passwd}",
            prompt="起标题",
        )
    )
    assert "{env:SECRET}" in inv.stdin
    cfg = json.loads(inv.env["OPENCODE_CONFIG_CONTENT"])
    assert "system" not in cfg["agents"]["coda"]


def test_build_invocation_sets_opencode_config_dir_with_and_without_home(tmp_path):
    agent = _agent()
    home = tmp_path / "opencode-home"
    inv_home = agent.build_invocation(_ctx(home_dir=str(home)))
    assert inv_home.env["OPENCODE_CONFIG_DIR"] == str(home / "config" / "opencode")

    inv_no_home = agent.build_invocation(_ctx(home_dir=None))
    assert inv_no_home.env["XDG_CONFIG_HOME"] == "{{RUN_DIR}}/xdg/config"
    assert inv_no_home.env["OPENCODE_CONFIG_DIR"] == "{{RUN_DIR}}/xdg/config/opencode"


def test_build_invocation_without_home_prepends_system_prompt():
    agent = _agent()
    inv = agent.build_invocation(_ctx(home_dir=None, system_prompt="系统规则", prompt="提问"))
    assert inv.stdin.startswith("系统规则")
    cfg = json.loads(inv.env["OPENCODE_CONFIG_CONTENT"])
    assert "system" not in cfg["agents"]["coda"]


def test_resume_supported_validates_prefix():
    agent = _agent()
    assert agent.resume_supported(_ctx(session_id="ses_01ABC_xyz-9")) is True
    assert agent.resume_supported(_ctx(session_id="other_123")) is False
    assert agent.resume_supported(_ctx(session_id="")) is False


# -- 技能与 MCP --------------------------------------------------------------


def test_skill_roots_and_invocation(tmp_path, monkeypatch):
    agent = _agent()
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(tmp_path / "oc"))
    roots = agent.skill_roots()
    assert len(roots) == 1
    assert roots[0].path.endswith("skills")
    assert ".claude" not in roots[0].path

    assert agent.skill_invocation("skill", {"id": "git-helper"}) == "git-helper"
    assert agent.skill_invocation("skill", {"name": "doc-writer"}) == "doc-writer"
    assert agent.skill_invocation("read", {"id": "git-helper"}) is None


def test_mcp_mount_secret_free_and_empty_clears_residue(tmp_path):
    agent = _agent()
    empty_mount = agent.mcp_mount(_ctx(mcp_servers=[]))
    assert empty_mount.home_name == "opencode-home"
    assert empty_mount.mounted_names == {}
    empty_data = json.loads(empty_mount.files["config/opencode/opencode.json"])
    assert empty_data["mcp"]["servers"] == {}

    ctx = _ctx(
        mcp_servers=[
            McpServerSpec(
                name="local-tool",
                slug="local-tool",
                transport="stdio",
                command="node",
                args=["server.js"],
                env={"FOO": "bar"},
            ),
            McpServerSpec(
                name="old-sse",
                slug="old-sse",
                transport="sse",
                url="https://sse.example.com",
            ),
            McpServerSpec(
                name="memora",
                slug="memora",
                transport="http",
                url="https://memora.example.com/mcp",
                headers={
                    "Authorization": "Bearer super-secret-token",
                    "X-Tenant": "tenant-secret",
                },
                required=True,
            ),
        ]
    )
    mount = agent.mcp_mount(ctx)
    assert mount.secret_free_files is True
    raw_json = mount.files["config/opencode/opencode.json"]
    assert "super-secret-token" not in raw_json
    assert "tenant-secret" not in raw_json
    assert any("SSE" in note for note in mount.notes)

    data = json.loads(raw_json)
    servers = data["mcp"]["servers"]
    assert servers["local-tool"]["type"] == "local"
    assert servers["local-tool"]["command"] == ["node", "server.js"]
    assert servers["local-tool"]["codemode"] is False
    assert "old-sse" not in servers
    memora = servers["memora"]
    assert memora["type"] == "remote"
    assert memora["oauth"] is False
    assert memora["codemode"] is False
    assert memora["headers"]["Authorization"] == "Bearer {env:CODA_MCP_BEARER_0}"
    assert memora["headers"]["X-Tenant"] == "{env:CODA_MCP_HEADER_0_0}"


def test_mcp_mount_required_missing_url_raises():
    agent = _agent()
    ctx = _ctx(
        mcp_servers=[
            McpServerSpec(name="bad", slug="bad", transport="http", url="", required=True)
        ]
    )
    with pytest.raises(ValueError, match="必需的 MCP 服务"):
        agent.mcp_mount(ctx)


def test_mcp_compatibility_declaration():
    agent = _agent()
    assert agent.mcp_compatibility("stdio", "shared").status == "supported"
    assert agent.mcp_compatibility("http", "shared").status == "supported"
    assert agent.mcp_compatibility("sse", "shared").status == "unsupported"
    # 已于 opencode v2.7.0 真机验通 {env:CODA_MCP_BEARER_0} 零明文独立身份。
    assert agent.mcp_compatibility("http", "identity").status == "supported"
    assert agent.mcp_compatibility("stdio", "identity").status == "unknown"


def test_mcp_mount_required_without_headers_still_marks_secret_free():
    agent = _agent()
    ctx = _ctx(
        mcp_servers=[
            McpServerSpec(
                name="no-hdr",
                slug="no-hdr",
                transport="http",
                url="https://mcp.example.com/mcp",
                required=True,
            )
        ]
    )
    mount = agent.mcp_mount(ctx)
    assert mount.secret_free_files is True


def test_discover_mcp_servers_reads_jsonc(tmp_path, monkeypatch):
    oc_dir = tmp_path / "opencode"
    oc_dir.mkdir()
    (oc_dir / "opencode.jsonc").write_text(
        """
        {
          // 注释测试
          "include": ["src/**/*.ts"],
          "mcp": {
            "servers": {
              "local one!": {
                "type": "local",
                "command": ["npx", "-y", "demo"],
                "environment": {"A": "1"},
              },
              "remote-one": {
                "type": "remote",
                "url": "https://example.com/mcp",
                "headers": {"X-Test": "yes"},
              },
              "off-one": {
                "type": "remote",
                "url": "https://off.example.com",
                "disabled": true,
              },
            }
          }
        }
        """,
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(oc_dir))
    found = _agent().discover_mcp_servers()
    slugs = [s.slug for s in found]
    assert slugs == ["local-one", "remote-one"]
    assert found[0].name == "local one!"
    assert found[0].command == "npx"
    assert found[0].args == ["-y", "demo"]
    assert found[1].transport == "http"


# -- 事件解析与多步用量累计 --------------------------------------------------


def test_parse_fixture_events_accumulates_usage_and_keeps_step_context():
    agent = _agent()
    run = _run()
    events = []
    for line in FIXTURE_EVENTS.read_text(encoding="utf-8").splitlines():
        events.extend(agent.parse_line(line, run))

    sessions = [e for e in events if e.type is EventType.SESSION]
    assert len(sessions) == 1
    assert sessions[0].payload["session_id"] == "ses_demo_001"

    thinkings = "".join(
        e.text or "" for e in events if e.type is EventType.THINKING_DELTA
    )
    assert thinkings == "先读文件再总结"

    texts = "".join(
        e.text or "" for e in events if e.type is EventType.MESSAGE_DELTA
    )
    assert texts == "总结：已完成。"

    calls = [e for e in events if e.type is EventType.TOOL_CALL]
    results = [e for e in events if e.type is EventType.TOOL_RESULT]
    assert [c.name for c in calls] == ["read", "shell"]
    assert results[0].payload["is_error"] is False
    assert results[1].payload["is_error"] is True

    # usage.raw 为跨 step 累计快照（60+80=140, 3+10=13, 7+5=12, read=60, write=4）。
    raw_usages = [e.payload for e in events if e.type is EventType.USAGE_RAW]
    assert len(raw_usages) == 2
    assert raw_usages[-1] == {
        "input": 140,
        "output": 13,
        "reasoning": 12,
        "cache": {"read": 60, "write": 4},
    }

    # context.usage 始终为当前单步窗口（step1: 60+40=100; step2: 80+20+4=104）。
    ctx_usages = [e.payload["tokens"] for e in events if e.type is EventType.CONTEXT_USAGE]
    assert ctx_usages == [100, 104]
    assert run.result["cost_usd"] == pytest.approx(0.0035)


def test_parse_line_handles_retry_error_and_non_json():
    agent = _agent()
    run = _run()
    e1 = list(agent.parse_line("not json", run))
    assert e1[0].type is EventType.LOG
    e2 = list(agent.parse_line(json.dumps({"type": "retry", "attempt": 2, "error": {"message": "429"}}), run))
    assert e2[0].type is EventType.LOG and e2[0].payload["level"] == "warn"
    e3 = list(agent.parse_line(json.dumps({"type": "error", "error": {"message": "boom", "status": 500}}), run))
    assert e3[0].type is EventType.ERROR and "boom" in (e3[0].text or "")
    e4 = list(
        agent.parse_line(
            json.dumps(
                {
                    "type": "error",
                    "error": {
                        "name": "APIError",
                        "data": {"message": "401 Unauthorized", "statusCode": 401},
                    },
                }
            ),
            run,
        )
    )
    assert e4[0].type is EventType.ERROR and "401 Unauthorized" in (e4[0].text or "")
    assert "APIError" in (e4[0].text or "") and "401" in (e4[0].text or "")
    e5 = list(agent.parse_line(json.dumps({"type": "error", "error": "Invalid API key"}), run))
    assert e5[0].type is EventType.ERROR and e5[0].text == "Invalid API key"


def test_parse_line_tool_use_intermediate_then_completed_and_as_int_finite():
    agent = _agent()
    run = _run()
    pending = json.dumps(
        {
            "type": "tool_use",
            "part": {"id": "p1", "tool": "read", "state": {"status": "running", "input": {"path": "a.py"}}},
        }
    )
    done = json.dumps(
        {
            "type": "tool_use",
            "part": {
                "id": "p1",
                "tool": "read",
                "state": {"status": "completed", "input": {"path": "a.py"}, "output": "ok"},
            },
        }
    )
    ev1 = list(agent.parse_line(pending, run))
    assert [e.type for e in ev1] == [EventType.TOOL_CALL]
    ev2 = list(agent.parse_line(done, run))
    assert [e.type for e in ev2] == [EventType.TOOL_RESULT]
    assert ev2[0].payload["output"] == "ok"
    assert mod._as_int(float("nan")) == 0
    assert mod._as_int(float("inf")) == 0
