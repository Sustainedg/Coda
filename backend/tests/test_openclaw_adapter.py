"""OpenClaw 适配器：argv / 配置物化 / 事件解析 / 会话 / 隔离 / 安全默认值。"""
from __future__ import annotations

import json
from pathlib import Path

from app.agents import AgentContext, get_agent
from app.agents.base import AgentRun
from app.agents.events import EventType
from app.agents.mcp import McpServerSpec


def _home(tmp_path: Path) -> Path:
    """框架物化后的隔离家：workspace/skills 里放一个分配到的技能。"""
    home = tmp_path / "home"
    skills = home / "workspace" / "skills" / "demo"
    skills.mkdir(parents=True, exist_ok=True)
    (skills / "SKILL.md").write_text(
        "---\nname: demo\ndescription: demo skill\n---\nDo demo things.\n",
        encoding="utf-8",
    )
    return home


def ctx(tmp_path: Path, **overrides) -> AgentContext:
    base = dict(
        agent_id="a1",
        agent_name="小助手",
        gateway_url="https://gateway.example/v1",
        api_key="sk-secret",
        model="gpt-4o",
        system_prompt="你是测试人格。",
        workspace_dir=str(tmp_path / "ws"),
        home_dir=str(_home(tmp_path)),
        prompt="hello world",
    )
    base.update(overrides)
    return AgentContext(**base)


def invocation(tmp_path: Path, **overrides):
    definition = get_agent("openclaw")
    return definition.build_invocation(ctx(tmp_path, **overrides))


# -- 启动命令 ---------------------------------------------------------------


def test_invocation_shape_and_message_file(tmp_path):
    result = invocation(tmp_path)
    argv = result.argv
    assert argv[:5] == ["openclaw", "agent", "--local", "--agent", "coda"]
    assert "--json" in argv
    # 铁律 10：CLI 不做双重超时，取消 / 超时归运行层。
    assert argv[argv.index("--timeout") + 1] == "0"
    # 提示词走文件，不走 argv。
    index = argv.index("--message-file")
    prompt_file = Path(argv[index + 1])
    assert prompt_file.read_text(encoding="utf-8") == "hello world"


def test_env_isolation(tmp_path):
    result = invocation(tmp_path)
    home = tmp_path / "home"
    assert result.env["OPENCLAW_HOME"] == str(home)
    assert result.env["OPENCLAW_STATE_DIR"] == str(home / ".openclaw")
    assert result.env["OPENCLAW_CONFIG_PATH"] == str(home / "openclaw.json")
    assert result.env["HOME"] == str(home)
    assert result.env["USERPROFILE"] == str(home)
    assert result.env["OPENCLAW_SKIP_CHANNELS"] == "1"
    assert result.env["OPENCLAW_OFFLINE"] == "1"
    assert result.env["CODA_OPENCLAW_API_KEY"] == "sk-secret"
    assert result.cwd == str(tmp_path / "ws")


# -- 配置合成 ---------------------------------------------------------------


def _load_config(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "home" / "openclaw.json").read_text(encoding="utf-8"))


def test_config_provider_and_agent(tmp_path):
    invocation(tmp_path)
    _config = _load_config(tmp_path)
    provider = _config["models"]["providers"]["coda"]
    assert provider["baseUrl"] == "https://gateway.example/v1"
    # 密钥只引用环境变量（官方 ${VAR} 插值语法），明文不落盘。
    assert provider["apiKey"] == "${CODA_OPENCLAW_API_KEY}"
    assert provider["api"] == "openai-completions"
    assert provider["models"][0]["id"] == "gpt-4o"

    entry = _config["agents"]["entries"]["coda"]
    home = tmp_path / "home"
    assert entry["workspace"] == str(home / "workspace")
    assert entry["cwd"] == str(tmp_path / "ws")
    assert entry["model"]["primary"] == "coda/gpt-4o"
    assert entry["tools"]["exec"] == {"mode": "deny", "host": "gateway", "ask": "off"}


def test_config_skills_strict_allowlist(tmp_path):
    invocation(tmp_path)
    _config = _load_config(tmp_path)
    # 白名单只含分配到的技能；自带技能与额外面全部关闭。
    assert _config["agents"]["entries"]["coda"]["skills"] == ["demo"]
    assert _config["agents"]["defaults"]["skills"] == ["demo"]
    assert _config["skills"] == {
        "allowBundled": [],
        "load": {"extraDirs": [], "watch": False},
    }


def test_config_mcp_servers(tmp_path):
    specs = [
        McpServerSpec(
            name="memory",
            slug="memory",
            transport="stdio",
            command="python3",
            args=["-m", "server"],
            env={"TOKEN": "t"},
        ),
        McpServerSpec(name="web", slug="web", transport="http", url="http://x"),
        McpServerSpec(name="old", slug="old", transport="sse", url="http://y"),
    ]
    definition = get_agent("openclaw")
    invocation(tmp_path, mcp_servers=specs)
    mount = definition.mcp_mount(ctx(tmp_path, mcp_servers=specs))
    servers = json.loads(mount.files["mcp.json"])["servers"]
    assert servers["memory"]["type"] == "stdio"
    assert servers["memory"]["cwd"] == str(tmp_path / "ws")
    assert servers["web"]["transport"] == "streamable-http"
    assert servers["old"]["transport"] == "sse"
    # 同一份映射也进 openclaw.json（真正的连接配置）。
    assert _load_config(tmp_path)["mcp"]["servers"].keys() >= {"memory", "web", "old"}


def test_config_exec_mode_option(tmp_path):
    invocation(tmp_path)
    entry = _load_config(tmp_path)["agents"]["entries"]["coda"]
    assert entry["tools"]["exec"]["mode"] == "deny"
    invocation(tmp_path, options={"exec_mode": "full"})
    entry = _load_config(tmp_path)["agents"]["entries"]["coda"]
    assert entry["tools"]["exec"]["mode"] == "full"
    # 非法值回落 deny。
    invocation(tmp_path, options={"exec_mode": "whatever"})
    entry = _load_config(tmp_path)["agents"]["entries"]["coda"]
    assert entry["tools"]["exec"]["mode"] == "deny"


def test_no_gateway_clears_provider(tmp_path):
    _home(tmp_path)
    (tmp_path / "home" / "openclaw.json").write_text(
        json.dumps({"models": {"providers": {"coda": {}}}}), encoding="utf-8"
    )
    invocation(tmp_path, gateway_url=None, api_key=None)
    _config = _load_config(tmp_path)
    assert _config["models"]["providers"] == {}
    assert "model" not in _config["agents"]["entries"]["coda"]


# -- bootstrap 与人格 --------------------------------------------------------


def test_bootstrap_files(tmp_path):
    invocation(tmp_path)
    workspace = tmp_path / "home" / "workspace"
    assert "你是测试人格。" in (workspace / "SOUL.md").read_text(encoding="utf-8")
    assert "SOUL.md" in (workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert "小助手" in (workspace / "IDENTITY.md").read_text(encoding="utf-8")


def test_soul_truncated_by_paragraph(tmp_path):
    long_prompt = "\n\n".join("段落" + "字" * 2000 for _ in range(30))
    invocation(tmp_path, system_prompt=long_prompt, options={"soul_max_chars": 5000})
    content = (tmp_path / "home" / "workspace" / "SOUL.md").read_text(encoding="utf-8")
    assert len(content) < 6000
    assert "截断" in content


def test_no_system_prompt_removes_soul(tmp_path):
    home = _home(tmp_path)
    (home / "workspace" / "SOUL.md").write_text("旧人格", encoding="utf-8")
    invocation(tmp_path, system_prompt=None)
    assert not (home / "workspace" / "SOUL.md").exists()


# -- 会话 -------------------------------------------------------------------


def test_session_reuse_then_new(tmp_path):
    definition = get_agent("openclaw")
    # 首轮：从隔离家路径派生稳定会话 id。
    first = definition.build_invocation(ctx(tmp_path))
    derived = first.argv[first.argv.index("--session-id") + 1]
    assert derived.startswith("coda-")
    # 同一对话再跑（无 session_id 时）派生值不变。
    again = definition.build_invocation(ctx(tmp_path))
    assert again.argv[again.argv.index("--session-id") + 1] == derived
    # 有会话 id 时直接续接。
    resumed = definition.build_invocation(ctx(tmp_path, session_id="conv-9"))
    assert resumed.argv[resumed.argv.index("--session-id") + 1] == "conv-9"


def test_auxiliary_uses_random_session_and_no_skills_mcp(tmp_path):
    definition = get_agent("openclaw")
    first = definition.build_invocation(ctx(tmp_path, auxiliary=True))
    second = definition.build_invocation(ctx(tmp_path, auxiliary=True))
    id1 = first.argv[first.argv.index("--session-id") + 1]
    id2 = second.argv[second.argv.index("--session-id") + 1]
    assert id1 != id2  # 一次性辅助运行互不共用会话
    config1 = json.loads(
        (tmp_path / "home" / "openclaw.json").read_text(encoding="utf-8")
    )
    # 第二次运行会覆盖配置：断言辅助配置里技能白名单与 MCP 都为空。
    _ = config1
    definition.build_invocation(ctx(tmp_path, auxiliary=True))
    config = json.loads(
        (tmp_path / "home" / "openclaw.json").read_text(encoding="utf-8")
    )
    assert config["agents"]["entries"]["coda"]["skills"] == []
    assert config["mcp"]["servers"] == {}


# -- 解析 --json -------------------------------------------------------------


def _finish_events(definition, run: AgentRun, stdout: str) -> list:
    for line in stdout.splitlines():
        list(definition.parse_line(line, run))
    return list(run.finish())


def _run(definition, tmp_path: Path, **overrides) -> AgentRun:
    """运行实例必须走 create_run（收尾钩子绑在 _OpenClawRun 上）。"""
    return definition.create_run(ctx(tmp_path, **overrides))


def test_parse_payloads_shape(tmp_path):
    definition = get_agent("openclaw")
    run = _run(definition, tmp_path)
    stdout = json.dumps(
        {
            "ok": True,
            "runId": "run_1",
            "result": {
                "payloads": [{"text": "最终回复"}],
                "meta": {"agentMeta": {"provider": "coda", "model": "gpt-4o"}},
            },
        }
    )
    events = _finish_events(definition, run, stdout)
    assert "".join(e.text or "" for e in events if e.type is EventType.MESSAGE_DELTA) == "最终回复"
    assert not [e for e in events if e.type is EventType.ERROR]


def test_parse_flat_shape_with_session_and_usage(tmp_path):
    definition = get_agent("openclaw")
    run = _run(definition, tmp_path, session_id="coda-old")
    stdout = (
        "some log line\n"
        + json.dumps(
            {
                "text": "你好",
                "media": ["x.png"],
                "sessionId": "oc-123",
                "agentId": "coda",
                "usage": {"input": 10, "output": 2},
            }
        )
    )
    events = _finish_events(definition, run, stdout)
    sessions = [e for e in events if e.type is EventType.SESSION]
    assert len(sessions) == 1
    assert sessions[0].payload["session_id"] == "oc-123"
    assert run.session_id == "oc-123"
    usage = [e for e in events if e.type is EventType.USAGE_RAW]
    assert usage and usage[0].payload["input"] == 10
    assert [e for e in events if e.type is EventType.LOG and "媒体" in (e.text or "")]


def test_parse_ok_false_is_error(tmp_path):
    definition = get_agent("openclaw")
    run = _run(definition, tmp_path)
    stdout = json.dumps({"ok": False, "error": "provider boom"})
    events = _finish_events(definition, run, stdout)
    errors = [e for e in events if e.type is EventType.ERROR]
    assert len(errors) == 1
    assert "provider boom" in (errors[0].text or "")
    assert not [e for e in events if e.type is EventType.MESSAGE_DELTA]


def test_parse_unparseable_output_is_error_with_tail(tmp_path):
    definition = get_agent("openclaw")
    run = _run(definition, tmp_path)
    events = _finish_events(definition, run, "Segmentation fault (core dumped)")
    errors = [e for e in events if e.type is EventType.ERROR]
    assert len(errors) == 1
    assert "无法解析" in (errors[0].text or "")


def test_parse_multiline_pretty_json(tmp_path):
    definition = get_agent("openclaw")
    run = _run(definition, tmp_path)
    payload = {"ok": True, "result": {"payloads": [{"text": "美化输出"}]}}
    pretty = json.dumps(payload, indent=2, ensure_ascii=False)
    events = _finish_events(definition, run, "loading...\n" + pretty)
    assert "".join(e.text or "" for e in events if e.type is EventType.MESSAGE_DELTA) == "美化输出"


def test_mounts_work_with_bare_context():
    """架构守卫用只有 id/name 的 AgentContext 直接调用 mount。"""
    definition = get_agent("openclaw")
    bare = AgentContext(agent_id="probe", agent_name="probe")
    assert definition.skill_mount(bare) is not None
    assert definition.mcp_mount(bare) is not None


def test_logo_declared():
    definition = get_agent("openclaw")
    assert definition.logo == "/icons/kernels/openclaw.svg"
    assert definition.logo_style == "image"


def test_provisioner_uses_npm():
    provisioner = get_agent("openclaw").provisioner
    assert provisioner is not None
    assert provisioner.package == "openclaw"
    assert provisioner.install_argv
    assert provisioner.prepare_argv


def test_usage_protocol_unknown():
    assert get_agent("openclaw").usage_protocol is None
