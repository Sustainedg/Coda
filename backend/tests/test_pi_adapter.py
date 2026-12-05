"""Pi Coding Agent 适配器：argv / 配置物化 / 事件解析 / 用量 / 安全默认值。"""
from __future__ import annotations

import json
from pathlib import Path

from app.agents import AgentContext, get_agent
from app.agents.base import AgentRun
from app.agents.events import EventType
from app.agents.mcp import McpServerSpec


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    skills = home / "skills" / "demo"
    skills.mkdir(parents=True, exist_ok=True)
    (skills / "SKILL.md").write_text(
        "---\nname: demo\ndescription: demo skill\n---\nDo demo things.\n",
        encoding="utf-8",
    )
    return home


def ctx(tmp_path: Path, **overrides) -> AgentContext:
    base = dict(
        agent_id="a1",
        agent_name="demo",
        gateway_url="https://gateway.example/v1",
        api_key="sk-secret",
        model="test-model",
        system_prompt="You are a tester.",
        workspace_dir=str(tmp_path / "ws"),
        home_dir=str(_home(tmp_path)),
        prompt="hello world",
        context_limit_tokens=200_000,
        context_trigger_tokens=160_000,
    )
    base.update(overrides)
    return AgentContext(**base)


def _events(definition, run: AgentRun, payload: dict) -> list:
    return list(definition.parse_line(json.dumps(payload), run))


def test_invocation_uses_json_mode_and_stdin(tmp_path):
    definition = get_agent("pi")
    invocation = definition.build_invocation(ctx(tmp_path))

    assert invocation.argv[:3] == ["pi", "--mode", "json"]
    assert "--model" not in invocation.argv
    assert invocation.stdin == "hello world"
    assert "--no-approve" in invocation.argv
    assert invocation.argv[invocation.argv.index("--no-extensions") + 1 :][:2] == [
        "-e",
        "builtin:mcp",
    ]
    assert "--no-prompt-templates" in invocation.argv

    home = Path(invocation.env["PI_CODING_AGENT_DIR"])
    assert home == tmp_path / "home"
    assert invocation.env["PI_CODING_AGENT_SESSION_DIR"] == str(home / "sessions")

    models = json.loads((home / "models.json").read_text(encoding="utf-8"))
    provider = models["providers"]["coda"]
    assert provider["baseUrl"] == "https://gateway.example/v1"
    assert provider["api"] == "openai-completions"
    assert provider["apiKey"] == "$PI_CODA_API_KEY"
    assert provider["authHeader"] is True
    model = provider["models"][0]
    assert model["id"] == model["name"] == "test-model"
    assert model["contextWindow"] == 200_000
    assert model["maxTokens"] == 16384

    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert settings["defaultProvider"] == "coda"
    assert settings["defaultModel"] == "test-model"
    assert settings["compaction"] == {
        "enabled": True,
        "reserveTokens": 40_000,
        "keepRecentTokens": 20_000,
    }
    assert "You are a tester." in (home / "APPEND_SYSTEM.md").read_text(
        encoding="utf-8"
    )
    assert not (home / "SYSTEM.md").exists()


def test_x_api_key_uses_explicit_header(tmp_path):
    definition = get_agent("pi")
    invocation = definition.build_invocation(ctx(tmp_path, auth_style="x-api-key"))
    provider = json.loads(
        (Path(invocation.env["PI_CODING_AGENT_DIR"]) / "models.json").read_text(
            encoding="utf-8"
        )
    )["providers"]["coda"]
    assert provider["authHeader"] is False
    assert provider["headers"] == {"x-api-key": "$PI_CODA_API_KEY"}


def test_no_gateway_clears_previous_defaults(tmp_path):
    definition = get_agent("pi")
    home = _home(tmp_path)
    (home / "models.json").write_text('{"providers": {"old": {}}}', encoding="utf-8")
    (home / "settings.json").write_text(
        '{"defaultProvider": "old", "defaultModel": "old-model"}', encoding="utf-8"
    )

    definition.build_invocation(ctx(tmp_path, gateway_url=None, api_key=None))

    assert not (home / "models.json").exists()
    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert "defaultProvider" not in settings
    assert "defaultModel" not in settings
    assert settings["compaction"]["enabled"] is True


def test_session_id_only_when_valid(tmp_path):
    definition = get_agent("pi")
    valid = definition.build_invocation(ctx(tmp_path, session_id="conv-1.x_y"))
    assert valid.argv[valid.argv.index("--session-id") + 1] == "conv-1.x_y"

    for bad in ("bad/id", "-leading", "trailing-", "with space", ""):
        invocation = definition.build_invocation(ctx(tmp_path, session_id=bad))
        assert "--session-id" not in invocation.argv, bad


def test_skills_strictly_mounted(tmp_path):
    definition = get_agent("pi")
    invocation = definition.build_invocation(ctx(tmp_path))
    home = Path(invocation.env["PI_CODING_AGENT_DIR"])

    assert "--no-skills" in invocation.argv
    index = invocation.argv.index("--skill")
    assert invocation.argv[index + 1] == str(home / "skills")


def test_auxiliary_disables_tools_mcp_and_session(tmp_path):
    definition = get_agent("pi")
    invocation = definition.build_invocation(ctx(tmp_path, auxiliary=True))

    assert "--no-tools" in invocation.argv
    assert "--no-mcp" in invocation.argv
    assert "--no-session" in invocation.argv
    assert "--skill" not in invocation.argv
    assert "--session-id" not in invocation.argv
    # 辅助运行仍需要模型配置，否则 Pi 没有可用 provider。
    home = Path(invocation.env["PI_CODING_AGENT_DIR"])
    assert (home / "models.json").is_file()


def test_mcp_mount_direct_and_sanitized(tmp_path):
    definition = get_agent("pi")
    specs = [
        McpServerSpec(
            name="bad.name",
            slug="bad.name",
            transport="stdio",
            command="python3",
            args=["-I", "/tmp/server.py"],
        ),
        McpServerSpec(
            name="bad_name",
            slug="bad_name",
            transport="stdio",
            command="python3",
        ),
        McpServerSpec(name="legacy", slug="legacy", transport="sse", url="http://x"),
    ]
    mount = definition.mcp_mount(ctx(tmp_path, mcp_servers=specs))
    data = json.loads(mount.files["mcp.json"])
    servers = data["mcpServers"]

    assert "bad-name" in servers
    assert servers["bad-name"]["exposure"] == "direct"
    # ``-`` 与 ``_`` 视为同名，第二个必须拿到确定性后缀。
    assert "bad_name-2" in servers
    assert "legacy" not in servers
    assert any("SSE" in note for note in mount.notes)


def test_mounts_work_with_bare_context():
    """架构守卫用只有 id/name 的 AgentContext 直接调用 mount。"""
    definition = get_agent("pi")
    bare = AgentContext(agent_id="probe", agent_name="probe")
    assert definition.skill_mount(bare) is not None
    assert definition.mcp_mount(bare) is not None


def test_parse_session_text_and_usage(tmp_path):
    definition = get_agent("pi")
    run = AgentRun(definition, ctx(tmp_path))
    frames = [
        {"type": "session", "id": "conv-123"},
        {
            "type": "message_start",
            "message": {"role": "assistant", "content": []},
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "Hel"},
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "lo"},
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Hello"}],
                "stopReason": "stop",
                "usage": {
                    "input": 10,
                    "output": 2,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                    "reasoning": 0,
                    "totalTokens": 12,
                },
            },
        },
    ]
    events = []
    for frame in frames:
        events += _events(definition, run, frame)

    sessions = [event for event in events if event.type is EventType.SESSION]
    assert len(sessions) == 1
    assert sessions[0].payload["session_id"] == "conv-123"

    assert "".join(e.text or "" for e in events if e.type is EventType.MESSAGE_DELTA) == "Hello"

    usage = [event for event in events if event.type is EventType.USAGE_RAW]
    assert len(usage) == 1
    assert usage[0].payload["input"] == 10

    context = [event for event in events if event.type is EventType.CONTEXT_USAGE]
    assert context[0].payload["tokens"] == 10


def test_message_end_falls_back_to_full_text_when_no_delta(tmp_path):
    definition = get_agent("pi")
    run = AgentRun(definition, ctx(tmp_path))
    events = _events(
        definition,
        run,
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "whole answer"}],
                "stopReason": "stop",
            },
        },
    )
    assert [e.text for e in events if e.type is EventType.MESSAGE_DELTA] == [
        "whole answer"
    ]


def test_tool_events_dedupe_message_end_tool_result(tmp_path):
    definition = get_agent("pi")
    run = AgentRun(definition, ctx(tmp_path))
    events = []
    events += _events(
        definition,
        run,
        {
            "type": "tool_execution_start",
            "toolCallId": "call_1",
            "toolName": "bash",
            "args": {"command": "ls"},
        },
    )
    # 同一调用重复 start 不应重复上报（Pi 正常不会发，前端按幂等处理）。
    events += _events(
        definition,
        run,
        {
            "type": "tool_execution_start",
            "toolCallId": "call_1",
            "toolName": "bash",
            "args": {"command": "ls"},
        },
    )
    events += _events(
        definition,
        run,
        {
            "type": "tool_execution_end",
            "toolCallId": "call_1",
            "toolName": "bash",
            "result": {"content": [{"type": "text", "text": "a.txt"}]},
            "isError": False,
        },
    )
    events += _events(
        definition,
        run,
        {
            "type": "message_end",
            "message": {
                "role": "toolResult",
                "toolCallId": "call_1",
                "content": [{"type": "text", "text": "a.txt"}],
            },
        },
    )

    calls = [e for e in events if e.type is EventType.TOOL_CALL]
    results = [e for e in events if e.type is EventType.TOOL_RESULT]
    assert len(calls) == 1
    assert calls[0].name == "bash"
    assert calls[0].payload["input"] == {"command": "ls"}
    assert len(results) == 1
    assert results[0].call_id == "call_1"
    assert "a.txt" in results[0].payload["output"]


def test_error_and_aborted_stop_reasons(tmp_path):
    definition = get_agent("pi")
    run = AgentRun(definition, ctx(tmp_path))

    failed = _events(
        definition,
        run,
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [],
                "stopReason": "error",
                "errorMessage": "boom",
            },
        },
    )
    errors = [e for e in failed if e.type is EventType.ERROR]
    assert len(errors) == 1
    assert "boom" in (errors[0].text or "")

    aborted = _events(
        definition,
        run,
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [],
                "stopReason": "aborted",
            },
        },
    )
    assert not [e for e in aborted if e.type is EventType.ERROR]
    assert [e for e in aborted if e.type is EventType.LOG]


def test_compaction_end_maps_to_context_compacted(tmp_path):
    definition = get_agent("pi")
    run = AgentRun(definition, ctx(tmp_path))
    events = _events(
        definition,
        run,
        {
            "type": "compaction_end",
            "reason": "threshold",
            "result": {"tokensBefore": 150000, "estimatedTokensAfter": 32000},
        },
    )
    compacted = [e for e in events if e.type is EventType.CONTEXT_COMPACTED]
    assert len(compacted) == 1
    assert compacted[0].payload == {
        "trigger": "threshold",
        "pre_tokens": 150000,
        "post_tokens": 32000,
    }


def test_system_prompt_modes_clean_up_previous_file(tmp_path):
    definition = get_agent("pi")
    home = _home(tmp_path)
    (home / "SYSTEM.md").write_text("old replace", encoding="utf-8")

    definition.build_invocation(
        ctx(tmp_path, options={"system_prompt_mode": "append"})
    )
    assert (home / "APPEND_SYSTEM.md").is_file()
    assert not (home / "SYSTEM.md").exists()

    definition.build_invocation(
        ctx(tmp_path, options={"system_prompt_mode": "replace"})
    )
    assert (home / "SYSTEM.md").is_file()
    assert not (home / "APPEND_SYSTEM.md").exists()

    definition.build_invocation(ctx(tmp_path, system_prompt=None))
    assert not (home / "SYSTEM.md").exists()
    assert not (home / "APPEND_SYSTEM.md").exists()


def test_usage_protocol_is_pi_camel():
    from app.agents.metering import PROTOCOL_PI

    assert get_agent("pi").usage_protocol == PROTOCOL_PI


def test_provisioner_installs_with_ignore_scripts():
    """官方 README 要求 --ignore-scripts；它必须真的进 npm 安装脚本。"""
    provisioner = get_agent("pi").provisioner
    assert provisioner is not None
    assert "--ignore-scripts" in provisioner.install_argv[2]
    assert "--ignore-scripts" in provisioner.update_argv[2]
    assert provisioner.uninstall_argv
    assert provisioner.latest_argv
    assert provisioner.prepare_argv
