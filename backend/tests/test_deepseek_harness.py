"""DeepSeek Harness（``dsh``）适配器：纯 SDK 模式（双向 JSON-RPC）协议与隔离。"""
from __future__ import annotations

import json

import pytest
import yaml

from app.agents import AgentContext, get_agent
from app.agents.builtin import deepseek_harness as dsh
from app.agents.mcp import McpServerSpec

HOME_NAME = "dsh-home"
OVERLAY_FILE = "coda.patch.yml"
MCP_FILE = "coda-mcp.patch.yml"


def make_ctx(tmp_path, **overrides) -> AgentContext:
    base = dict(
        agent_id="a1",
        agent_name="dsh",
        gateway_url="https://gw.example/anthropic",
        api_key="sk-secret",
        model="deepseek-v4-pro",
        system_prompt="你是一名严谨的工程师。",
        workspace_dir=str(tmp_path / "ws"),
        home_dir=str(tmp_path / HOME_NAME),
        prompt="hello dsh",
    )
    base.update(overrides)
    return AgentContext(**base)


def feed(run, payload: dict) -> list:
    return list(run.feed(json.dumps(payload, ensure_ascii=False)))


def overlay_text(tmp_path, **overrides) -> str:
    definition = get_agent("deepseek-harness")
    definition.build_invocation(make_ctx(tmp_path, **overrides))
    return (tmp_path / HOME_NAME / OVERLAY_FILE).read_text(encoding="utf-8")


def _entries(text: str) -> list[dict]:
    data = yaml.safe_load(text)
    assert isinstance(data, list)
    return data


def _entry(text: str, entry_id: str) -> dict | None:
    for item in _entries(text):
        if isinstance(item, dict) and item.get("id") == entry_id:
            return item
    return None


def _disabled_ids(text: str) -> set[str]:
    return {
        str(item.get("id"))
        for item in _entries(text)
        if isinstance(item, dict) and item.get("disabled") is True
    }


def _session_event(run, sid: str, event: dict, *, surface_op="append") -> list:
    frame = {"type": event["type"]}
    if "data" in event:
        frame["data"] = event["data"]
    if surface_op is not None:
        frame["surfaceOp"] = surface_op
    return feed(
        run,
        {
            "jsonrpc": "2.0",
            "method": "session.event",
            "params": {"sessionId": sid, "event": frame},
        },
    )


def _start_new_session(definition, ctx) -> tuple:
    """建一次新会话运行并完成 initialize 握手，返回 (run, sid)。"""
    run = definition.create_run(ctx)
    events = feed(run, {"jsonrpc": "2.0", "id": 1, "result": {}})
    assert [event.type.value for event in events] == ["session"]
    sid = run.session_id
    run.take_outbound()
    return run, sid


def _outbound(run) -> list[dict]:
    return [json.loads(item) for item in run.take_outbound()]


def _write_skill(root, slug: str, description: str) -> None:
    skill_dir = root / slug
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {slug}\ndescription: {description}\n---\n\n# {slug}\n",
        encoding="utf-8",
    )


def _make_fake_package(tmp_path, *, nested: bool = True) -> tuple:
    """构造模拟的 ``@deepseek-ai/dsh`` 安装目录（含内置技能）。

    返回 ``(pkg_dir, which_path)``。
    """
    pkg = tmp_path / "global" / "node_modules" / "@deepseek-ai" / "dsh"
    (pkg / "lib").mkdir(parents=True)
    (pkg / "package.json").write_text('{"name": "@deepseek-ai/dsh"}', encoding="utf-8")
    which_path = tmp_path / "global" / ("dsh.cmd" if nested else "dsh")
    which_path.write_text("@echo off\n", encoding="utf-8")
    if nested:
        office = pkg / "node_modules" / "@deepseek-ai" / "dsh-skill-office" / "assets"
        preset = pkg / "node_modules" / "@deepseek-ai" / "dsh-agent-preset" / "skills"
    else:
        office = pkg.parent / "dsh-skill-office" / "assets"
        preset = pkg.parent / "dsh-agent-preset" / "skills"
    _write_skill(office, "office", "处理 Office 文档")
    _write_skill(preset, "dsh-doc", "DSH 文档")
    _write_skill(preset, "dsh-upgrade-plugin", "升级 DSH 插件")
    return pkg, which_path


# --- 1. 启动与首帧 -------------------------------------------------------


def test_invocation_uses_sdk_mode_and_first_frame_is_initialize(tmp_path):
    definition = get_agent("deepseek-harness")
    invocation = definition.build_invocation(
        make_ctx(tmp_path, session_id="session-1", options={"reasoning_effort": "high"})
    )

    assert invocation.argv[:2] == ["dsh", "sdk"]
    assert invocation.stdin_hold is True
    assert "--patch" in invocation.argv
    patches = [invocation.argv[i + 1] for i, a in enumerate(invocation.argv) if a == "--patch"]
    assert patches == [str(tmp_path / HOME_NAME / OVERLAY_FILE)]
    assert MCP_FILE not in " ".join(invocation.argv)

    frame = json.loads(invocation.stdin)
    assert frame["jsonrpc"] == "2.0"
    assert frame["id"] == 1
    assert frame["method"] == "initialize"
    params = frame["params"]
    assert params["cwd"] == str(tmp_path / "ws")
    assert params["provider"] == "deepseek-official"
    assert params["model"] == "deepseek-v4-pro"
    assert params["reasoningEffort"] == "high"
    assert params["approvalRequests"] is False
    assert params["capabilities"] == {"userQuestions": False}

    env = invocation.env
    assert env["DEEPSEEK_API_KEY"] == "sk-secret"
    assert env["DEEPSEEK_BASE_URL"] == "https://gw.example/anthropic"
    assert env["DSH_HOME"] == str(tmp_path / HOME_NAME)
    assert env["DSH_AGENTS_HOME"] == str(tmp_path / HOME_NAME / "agents")
    assert env["DSH_PERMISSION_MODE"] == "workspace-write"

    # 人格走 dsh 自己的用户级指令文件，不再拼进用户消息
    assert (tmp_path / HOME_NAME / "AGENTS.md").read_text(encoding="utf-8") == "你是一名严谨的工程师。"


def test_invocation_mounts_existing_mcp_patch_before_overlay(tmp_path):
    home = tmp_path / HOME_NAME
    home.mkdir(parents=True)
    (home / MCP_FILE).write_text("[]\n", encoding="utf-8")
    definition = get_agent("deepseek-harness")
    invocation = definition.build_invocation(make_ctx(tmp_path))
    patches = [invocation.argv[i + 1] for i, a in enumerate(invocation.argv) if a == "--patch"]
    assert len(patches) == 2
    assert patches[0].endswith(MCP_FILE)
    assert patches[1].endswith(OVERLAY_FILE)


def test_invocation_without_home_still_initializes(tmp_path):
    definition = get_agent("deepseek-harness")
    ctx = make_ctx(tmp_path, session_id=None, home_dir=None, system_prompt="人格")
    invocation = definition.build_invocation(ctx)
    assert "--patch" not in invocation.argv
    assert invocation.stdin_hold is True
    frame = json.loads(invocation.stdin)
    assert frame["method"] == "initialize"
    assert frame["params"]["cwd"] == str(tmp_path / "ws")

    # 没有隔离目录时人格拼进之后发出的 session/prompt 文本
    run = definition.create_run(ctx)
    list(run.feed(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}})))
    outbound = [json.loads(item) for item in run.take_outbound()]
    assert outbound[-1]["method"] == "session/prompt"
    prompt_text = outbound[-1]["params"]["contentBlocks"][0]["text"]
    assert prompt_text == "人格\n\n---\n\nhello dsh"


def test_empty_persona_removes_stale_instructions(tmp_path):
    home = tmp_path / HOME_NAME
    home.mkdir(parents=True)
    (home / "AGENTS.md").write_text("上一轮的人格", encoding="utf-8")
    definition = get_agent("deepseek-harness")
    definition.build_invocation(make_ctx(tmp_path, system_prompt=""))
    assert not (home / "AGENTS.md").exists()


def test_extra_args_are_appended_after_patches(tmp_path):
    definition = get_agent("deepseek-harness")
    invocation = definition.build_invocation(
        make_ctx(
            tmp_path,
            options={
                "extra_args": ["--patch", "/tmp/extra.yml"],
                "permission_mode": "danger-full-access",
            },
        )
    )
    assert invocation.argv[-2:] == ["--patch", "/tmp/extra.yml"]
    assert invocation.env["DSH_PERMISSION_MODE"] == "danger-full-access"


# --- 2. 三层插件治理与 coda.patch.yml -------------------------------------------


def test_overlay_disables_hard_plugins_and_keeps_utility_tools(tmp_path):
    text = overlay_text(tmp_path)
    disabled = _disabled_ids(text)
    for plugin in dsh._HARD_DISABLED_PLUGINS:
        assert plugin in disabled, f"{plugin} 必须始终禁用"
    # 默认停用 cordis
    assert "cordis-host-runner" in disabled
    assert "tool-cordis" in disabled
    # 实用工具默认启用
    for plugin in ("office-kit", "tool-document", "tool-web", "tool-todo"):
        assert plugin not in disabled


def test_user_disabled_tools_expand_groups_and_enable_cordis_switch(tmp_path):
    text = overlay_text(tmp_path, options={"disabled_tools": ["document", "web"]})
    disabled = _disabled_ids(text)
    assert {"office-kit", "tool-document", "tool-web"} <= disabled
    # cordis 默认关闭，与用户填写的 disabled_tools 无关
    assert "cordis-host-runner" in disabled
    assert "tool-cordis" in disabled

    # 布尔开关 enable_cordis=True 才开启 cordis
    enabled = overlay_text(tmp_path, options={"enable_cordis": True})
    disabled_enabled = _disabled_ids(enabled)
    assert "cordis-host-runner" not in disabled_enabled
    assert "tool-cordis" not in disabled_enabled

    # 显式把 cordis 写进 disabled_tools 时仍以显式停用为准
    explicit = overlay_text(
        tmp_path, options={"enable_cordis": True, "disabled_tools": ["cordis"]}
    )
    assert "cordis-host-runner" in _disabled_ids(explicit)
    assert "tool-cordis" in _disabled_ids(explicit)


def test_enable_cordis_survives_framework_coerce_options(tmp_path):
    """框架 coerce_options() 的端到端路径：enable_cordis 布尔项稳定穿透到运行期。"""
    definition = get_agent("deepseek-harness")

    # 默认（空 options）：enable_cordis 以 False 落进 options；disabled_tools 无默认值
    default_options = definition.coerce_options({})
    assert default_options.get("enable_cordis") is False
    assert "disabled_tools" not in default_options
    assert "cordis-host-runner" in _disabled_ids(overlay_text(tmp_path, options=default_options))

    # 用户清空 disabled_tools 并打开开关：空列表经未知键兜底原样保留，但不再承担开关职责
    enabled_options = definition.coerce_options({"disabled_tools": [], "enable_cordis": True})
    assert enabled_options.get("enable_cordis") is True
    assert enabled_options.get("disabled_tools") == []
    assert "cordis-host-runner" not in _disabled_ids(
        overlay_text(tmp_path, options=enabled_options)
    )

    # 用户显式填写的 disabled_tools 列表照常生效
    stored = definition.coerce_options({"disabled_tools": ["web"], "enable_cordis": False})
    assert stored["disabled_tools"] == ["web"]
    disabled = _disabled_ids(overlay_text(tmp_path, options=stored))
    assert "tool-web" in disabled
    assert "cordis-host-runner" in disabled


def test_disabled_tools_accepts_plugin_ids_and_ignores_invalid_tokens(tmp_path):
    text = overlay_text(
        tmp_path, options={"disabled_tools": ["tool-web", "bad token!", "office-kit"]}
    )
    disabled = _disabled_ids(text)
    assert "tool-web" in disabled
    assert "office-kit" in disabled
    assert "bad token!" not in disabled
    # 非法 token 不会被写进 YAML
    assert "bad token!" not in text


def test_overlay_model_and_effort_blocks(tmp_path):
    text = overlay_text(tmp_path)
    model = _entry(text, "agent-default-model")["config"]
    assert model["provider"] == "deepseek-official"
    assert model["model"] == "deepseek-v4-pro"
    assert "reasoningEffort" not in model

    with_effort = overlay_text(tmp_path, options={"reasoning_effort": "low"})
    assert _entry(with_effort, "agent-default-model")["config"]["reasoningEffort"] == "low"

    # 没有 model 也没有 reasoning_effort：不写模型块
    no_model = overlay_text(tmp_path, model=None, options={})
    assert _entry(no_model, "agent-default-model") is None
    # SDK 服务器块始终存在
    sdk = _entry(no_model, "sdk-jsonrpc-server")["config"]
    assert sdk == {"maxTokensAsSuccess": False, "startupWaitMs": 0}


def test_overlay_writes_sandbox_add_dirs_and_never_approval_presets(tmp_path):
    text = overlay_text(
        tmp_path,
        options={
            "permission_mode": "danger-full-access",
            "add_dirs": ["/opt/shared", "/data/git"],
        },
    )
    sandbox = _entry(text, "sandbox-policy")["config"]
    assert sandbox["mode"] == "danger-full-access"
    assert sandbox["workspaceRoot"] == str(tmp_path / "ws")
    assert sandbox["additionalWritableRoots"] == ["/opt/shared", "/data/git"]

    approval = _entry(text, "approval")["config"]
    assert approval["policy"] == "never"

    presets = _entry(text, "permission")["config"]["presets"]
    assert set(presets) == {"read-only", "workspace-write", "danger-full-access"}
    for name, preset in presets.items():
        assert preset["sandbox"] == name
        assert preset["approval"] == "never"

    # 没有 add_dirs 时不写该键
    plain = overlay_text(tmp_path)
    assert "additionalWritableRoots" not in _entry(plain, "sandbox-policy")["config"]


def test_overlay_locks_skills_to_isolated_home(tmp_path):
    text = overlay_text(tmp_path)
    skill = _entry(text, "skill-filesystem")
    assert skill["config"]["includeDefaultRoots"] is False
    assert skill["config"]["watch"] is False
    assert skill["config"]["customSkillDirs"] == [str(tmp_path / HOME_NAME / "skills")]


def test_auxiliary_disables_all_tools_and_skips_mcp_identity(tmp_path):
    definition = get_agent("deepseek-harness")
    spec = McpServerSpec(
        name="Memora",
        slug="memora",
        transport="http",
        url="https://mcp.example/mcp",
        headers={"Authorization": "Bearer secret"},
        required=True,
    )
    home = tmp_path / HOME_NAME
    home.mkdir(parents=True)
    (home / MCP_FILE).write_text("[]\n", encoding="utf-8")

    ctx = make_ctx(tmp_path, auxiliary=True, mcp_servers=[spec])
    invocation = definition.build_invocation(ctx)
    assert MCP_FILE not in " ".join(invocation.argv)
    # 不注入独立身份环境变量
    assert not any(key.startswith("CODA_MCP_") for key in invocation.env)

    text = (home / OVERLAY_FILE).read_text(encoding="utf-8")
    disabled = _disabled_ids(text)
    for plugin in dsh._AUXILIARY_DISABLED_PLUGINS:
        assert plugin in disabled, f"辅助运行必须禁用 {plugin}"
    # skill-filesystem 整条被禁用，不再写技能根配置（只剩 disabled 行）
    skill_rows = [item for item in _entries(text) if item.get("id") == "skill-filesystem"]
    assert skill_rows == [{"id": "skill-filesystem", "disabled": True}]


# --- 3. 内置技能编目 ---------------------------------------------------------------------


def test_dsh_package_dir_locates_windows_shim_and_posix_wrapper(tmp_path, monkeypatch):
    win_prefix = tmp_path / "win-global"
    win_prefix.mkdir()
    (win_prefix / "dsh.cmd").write_text("@echo off\n", encoding="utf-8")
    win_pkg = win_prefix / "node_modules" / "@deepseek-ai" / "dsh"
    win_pkg.mkdir(parents=True)
    (win_pkg / "package.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(dsh.shutil, "which", lambda name: str(win_prefix / "dsh.cmd"))
    assert dsh._dsh_package_dir() == win_pkg

    posix_prefix = tmp_path / "posix"
    (posix_prefix / "bin").mkdir(parents=True)
    (posix_prefix / "bin" / "dsh").write_text("#!/bin/sh\n", encoding="utf-8")
    posix_pkg = posix_prefix / "lib" / "node_modules" / "@deepseek-ai" / "dsh"
    posix_pkg.mkdir(parents=True)
    (posix_pkg / "package.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(dsh.shutil, "which", lambda name: str(posix_prefix / "bin" / "dsh"))
    assert dsh._dsh_package_dir() == posix_pkg

    # POSIX 软链解析后的入口：<prefix>/bin/dsh -> .../dsh/lib/bin.js（resolve 后 parent.parent）
    link_pkg = tmp_path / "symlink" / "node_modules" / "@deepseek-ai" / "dsh"
    (link_pkg / "lib").mkdir(parents=True)
    (link_pkg / "package.json").write_text("{}", encoding="utf-8")
    bin_js = link_pkg / "lib" / "bin.js"
    bin_js.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    monkeypatch.setattr(dsh.shutil, "which", lambda name: str(bin_js))
    assert dsh._dsh_package_dir() == link_pkg

    monkeypatch.setattr(dsh.shutil, "which", lambda name: None)
    assert dsh._dsh_package_dir() is None


@pytest.mark.parametrize("nested", [True, False])
def test_bundled_skills_are_catalogued_as_system_roots(tmp_path, monkeypatch, nested):
    pkg, which_path = _make_fake_package(tmp_path, nested=nested)
    monkeypatch.setattr(
        dsh.shutil, "which", lambda name: str(which_path) if name == "dsh" else None
    )
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "host-dsh"))

    definition = get_agent("deepseek-harness")
    roots = definition.skill_roots()
    assert roots[0].path == str(tmp_path / "host-dsh" / "skills")
    assert roots[0].source_kind == "user"
    assert roots[0].installable is True
    assert roots[0].max_depth == 1

    system_roots = roots[1:]
    assert len(system_roots) == 2
    for root in system_roots:
        assert root.source_kind == "system"
        assert root.installable is False
        assert root.max_depth == 1

    specs = {spec.slug: spec for spec in definition.discover_skills()}
    assert {"office", "dsh-doc", "dsh-upgrade-plugin"} <= set(specs)
    for slug in ("office", "dsh-doc", "dsh-upgrade-plugin"):
        assert specs[slug].source_kind == "system"


def test_bundled_skill_roots_prefer_nested_dependencies(tmp_path):
    pkg, _ = _make_fake_package(tmp_path, nested=True)
    # 同时在提升依赖目录放一份，嵌套依赖优先。
    hoisted = pkg.parent / "dsh-skill-office" / "assets"
    _write_skill(hoisted, "office", "提升依赖副本")
    roots = dsh._bundled_skill_roots(pkg)
    assert len(roots) == 2
    assert roots[0] == pkg / "node_modules" / "@deepseek-ai" / "dsh-skill-office" / "assets"
    # 去重：重复调用返回同样的根
    assert dsh._bundled_skill_roots(pkg) == roots


def test_runtime_patch_still_enforces_allocated_skills_only(tmp_path):
    text = overlay_text(tmp_path)
    assert "skill-office" in _disabled_ids(text)
    assert _entry(text, "skill-filesystem")["config"]["customSkillDirs"] == [
        str(tmp_path / HOME_NAME / "skills")
    ]


# --- 4. 会话续接 --------------------------------------------------------------------------------


def test_resume_session_id_sends_resume_then_prompt(tmp_path):
    definition = get_agent("deepseek-harness")
    ctx = make_ctx(tmp_path, session_id="session-abc")
    assert definition.resume_supported(ctx) is True
    run = definition.create_run(ctx)

    assert feed(run, {"jsonrpc": "2.0", "id": 1, "result": {}}) == []
    out = _outbound(run)
    assert len(out) == 1
    assert out[0]["id"] == 2
    assert out[0]["method"] == "session/resume"
    assert out[0]["params"] == {
        "sessionId": "session-abc",
        "permissionMode": "workspace-write",
    }

    # session/resume 成功后发 session/prompt；run.session_id 本来就是该会话，不重复发 session 事件
    events = feed(run, {"jsonrpc": "2.0", "id": 2, "result": {}})
    assert events == []
    out = _outbound(run)
    assert len(out) == 1
    assert out[0]["id"] == 3
    assert out[0]["method"] == "session/prompt"
    assert out[0]["params"]["sessionId"] == "session-abc"


def test_foreign_or_missing_session_id_starts_a_fresh_session(tmp_path):
    definition = get_agent("deepseek-harness")
    for sid in ("sess-42", None):
        ctx = make_ctx(tmp_path, session_id=sid)
        assert definition.resume_supported(ctx) is False
        run = definition.create_run(ctx)
        events = feed(run, {"jsonrpc": "2.0", "id": 1, "result": {}})
        assert [event.type.value for event in events] == ["session"]
        new_sid = events[0].payload["session_id"]
        assert new_sid.startswith("session-")
        assert run.session_id == new_sid
        out = _outbound(run)
        assert len(out) == 1
        assert out[0]["id"] == 3
        assert out[0]["method"] == "session/prompt"
        assert out[0]["params"]["sessionId"] == new_sid


# --- 5. 完整 SDK JSON-RPC 事件流 -------------------------------------------------------


def test_full_sdk_jsonrpc_event_flow(tmp_path):
    definition = get_agent("deepseek-harness")
    run = definition.create_run(make_ctx(tmp_path))

    # 1) initialize 应答 → 新会话 + session/prompt
    events = feed(
        run,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"serverInfo": {"name": "deepseek-harness-sdk-runtime"}},
        },
    )
    assert [event.type.value for event in events] == ["session"]
    sid = run.session_id
    assert sid and sid.startswith("session-")
    out = _outbound(run)
    assert out == [
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {"sessionId": sid, "contentBlocks": [{"type": "text", "text": "hello dsh"}]},
        }
    ]

    # 2) session/prompt 应答 → 发 session/wait
    assert feed(run, {"jsonrpc": "2.0", "id": 3, "result": {}}) == []
    out = _outbound(run)
    assert out == [
        {"jsonrpc": "2.0", "id": 4, "method": "session/wait", "params": {"sessionId": sid}}
    ]

    all_events: list = []

    def sdk_event(event_type, data=None, *, surface_op="append", session_id=None):
        payload = {"type": event_type}
        if data is not None:
            payload["data"] = data
        all_events.extend(
            _session_event(run, session_id or sid, payload, surface_op=surface_op)
        )

    # request/context → context.window（重复上报去重）
    sdk_event("request/context", {"contextWindow": 1_048_576})
    sdk_event("request/context", {"contextWindow": 1_048_576})
    # 两次 attempt 的 usage 累加（真实 AssistantStreamRecord：usage 嵌在 chunk 里）
    sdk_event(
        "assistant/attempt",
        {
            "stream": [
                {
                    "type": "chunk",
                    "time": 1_700_000_000_000,
                    "chunk": {"type": "text-delta", "text": "x"},
                },
                {
                    "type": "chunk",
                    "time": 1_700_000_000_001,
                    "chunk": {
                        "type": "usage",
                        "usage": {
                            "inputTokens": 100,
                            "outputTokens": 20,
                            "totalTokens": 120,
                            "cacheReadTokens": 30,
                        },
                    },
                },
            ]
        },
    )
    sdk_event(
        "assistant/attempt",
        {
            "stream": [
                {
                    "type": "chunk",
                    "time": 1_700_000_000_002,
                    "chunk": {
                        "type": "usage",
                        "usage": {
                            "inputTokens": 50,
                            "outputTokens": 10,
                            "totalTokens": 60,
                            "cacheReadTokens": 5,
                        },
                    },
                }
            ]
        },
    )
    # assistant/message：reasoning 与 text 块
    sdk_event(
        "assistant/message",
        {
            "usage": {
                "inputTokens": 10,
                "outputTokens": 5,
                "totalTokens": 15,
                "cacheReadTokens": 2,
            },
            "message": {
                "content": [
                    {"type": "reasoning", "text": "先想一下"},
                    {"type": "text", "text": "你好"},
                ]
            }
        },
    )
    # tool/call（arguments 是 JSON 字符串）
    sdk_event("tool/call", {"name": "bash", "callId": "c1", "arguments": '{"command": "ls"}'})
    # tool/result（append 模式，正常落到平台事件）
    sdk_event(
        "tool/result",
        {
            "message": {
                "toolCallId": "c1",
                "isError": False,
                "content": [{"type": "text", "text": "ok"}],
            }
        },
    )
    # tool/result 非 append（压缩回放）被过滤，不产生重复 callId
    sdk_event(
        "tool/result",
        {
            "message": {
                "toolCallId": "c1",
                "isError": False,
                "content": [{"type": "text", "text": "replay"}],
            }
        },
        surface_op={"op": "replace", "ref": "old"},
    )
    # todo/write（≥2 项建卡）
    sdk_event(
        "todo/write",
        {
            "todos": [
                {"content": "第一项", "status": "completed"},
                {"content": "第二项", "status": "in_progress"},
            ]
        },
    )
    # step/end：产出 usage.raw + context.usage
    sdk_event("step/end", {})
    # 自动压缩事件
    sdk_event("compaction/start", {"sourceCommandId": None})
    sdk_event(
        "compaction/summary",
        {
            "shadowedTokenCount": 4000,
            "shadowedSeqs": [1, 2, 3],
            "usage": {"inputTokens": 7, "outputTokens": 3},
        },
    )
    sdk_event("compaction/end", {})
    # turn/end：completed 正常收尾
    sdk_event("turn/end", {"reason": {"kind": "completed"}})
    # 子代理会话的事件不污染主会话
    _session_event(
        run,
        "session-child",
        {
            "type": "assistant/message",
            "data": {"message": {"content": [{"type": "text", "text": "子代理正文"}]}},
        },
    )
    all_events.extend(
        feed(
            run,
            {
                "jsonrpc": "2.0",
                "method": "subagent.started",
                "params": {"childSessionId": "session-child"},
            },
        )
    )
    all_events.extend(
        feed(
            run,
            {
                "jsonrpc": "2.0",
                "method": "subagent.finished",
                "params": {"agentId": "a2", "status": "ok"},
            },
        )
    )

    kinds = [event.type.value for event in all_events]
    window_events = [event for event in all_events if event.type.value == "context.window"]
    assert len(window_events) == 1
    assert window_events[0].payload["tokens"] == 1_048_576
    assert [event.text for event in all_events if event.type.value == "thinking.delta"] == ["先想一下"]
    assert [event.text for event in all_events if event.type.value == "message.delta"] == ["你好"]
    assert run.emitted_text == "你好"

    tool_calls = [event for event in all_events if event.type.value == "tool.call"]
    assert len(tool_calls) == 1
    assert tool_calls[0].name == "bash"
    assert tool_calls[0].call_id == "c1"
    assert tool_calls[0].payload == {"input": {"command": "ls"}}

    tool_results = [event for event in all_events if event.type.value == "tool.result"]
    assert len(tool_results) == 1
    assert tool_results[0].call_id == "c1"
    assert tool_results[0].payload == {"output": "ok", "is_error": False}

    usage_events = [event for event in all_events if event.type.value == "usage.raw"]
    assert len(usage_events) == 2
    # 跨 attempt（+ message 自带用量）累加
    step_usage = next(e for e in usage_events if e.payload.get("inputTokens") == 160)
    assert step_usage.payload == {
        "inputTokens": 160,
        "outputTokens": 35,
        "totalTokens": 195,
        "cacheReadTokens": 37,
    }
    compaction_usage = next(e for e in usage_events if e.payload.get("inputTokens") == 7)
    assert compaction_usage.payload == {"inputTokens": 7, "outputTokens": 3}

    context_usages = [event for event in all_events if event.type.value == "context.usage"]
    assert len(context_usages) == 1
    # 窗口占用取已提交 assistant/message 的单次请求用量（10 + 2），不是跨 attempt 的累计值
    assert context_usages[0].payload["tokens"] == 12

    compacted = [event for event in all_events if event.type.value == "context.compacted"]
    assert len(compacted) == 1
    assert compacted[0].payload == {
        "trigger": "auto",
        "pre_tokens": 4000,
        "messages_summarized": 3,
    }

    assert run.task_card_block == {
        "action": "create",
        "title": "第一项",
        "items": [
            {"id": "todo-1", "text": "第一项", "status": "completed", "done": True},
            {"id": "todo-2", "text": "第二项", "status": "in_progress", "done": False},
        ],
    }

    logs = [event for event in all_events if event.type.value == "log"]
    assert any("session-child" in (event.text or "") for event in logs)
    assert any("a2" in (event.text or "") and "ok" in (event.text or "") for event in logs)

    # 3) session/wait 应答 → 发 shutdown，但还不能收工（等 shutdown 响应刷盘）
    assert feed(run, {"jsonrpc": "2.0", "id": 4, "result": {}}) == []
    assert run.done is False
    out = _outbound(run)
    assert out == [{"jsonrpc": "2.0", "id": 5, "method": "shutdown"}]

    # 4) shutdown 应答 → 收工；finish 不补错误事件
    assert feed(run, {"jsonrpc": "2.0", "id": 5, "result": {}}) == []
    assert run.done is True
    assert _outbound(run) == []
    assert list(run.finish()) == []


def test_stream_usage_reads_nested_assistant_stream_chunks(tmp_path):
    """真实 dsh 0.4 的 stream 记录是 {type:"chunk", chunk:{type:"usage", usage}}。"""
    nested = [
        {"type": "chunk", "time": 1, "chunk": {"type": "text-delta", "text": "x"}},
        {
            "type": "chunk",
            "time": 2,
            "chunk": {"type": "usage", "usage": {"inputTokens": 11, "outputTokens": 3}},
        },
        {
            "type": "chunk",
            "time": 3,
            "chunk": {"type": "usage", "usage": {"inputTokens": 22, "outputTokens": 6}},
        },
    ]
    # 取最后一个 usage 记录
    assert dsh._stream_usage(nested) == {"inputTokens": 22, "outputTokens": 6}
    # 扁平形状兜底
    flat = [{"type": "usage", "usage": {"inputTokens": 5, "outputTokens": 1}}]
    assert dsh._stream_usage(flat) == {"inputTokens": 5, "outputTokens": 1}
    # 没有 usage 记录
    assert (
        dsh._stream_usage([{"type": "chunk", "chunk": {"type": "text-delta", "text": "x"}}])
        is None
    )
    assert dsh._stream_usage(None) is None


def test_assistant_message_nested_stream_usage_and_retry_window_snapshot(tmp_path):
    """重试场景：step 用量跨 attempt 累加，context.usage 用已提交消息的单次请求用量。"""
    definition = get_agent("deepseek-harness")
    run, sid = _start_new_session(definition, make_ctx(tmp_path))
    # 失败重试的 attempt：usage 只在嵌套 stream 里
    _session_event(
        run,
        sid,
        {
            "type": "assistant/attempt",
            "data": {
                "stream": [
                    {
                        "type": "chunk",
                        "time": 10,
                        "chunk": {
                            "type": "usage",
                            "usage": {
                                "inputTokens": 100,
                                "outputTokens": 20,
                                "cacheReadTokens": 30,
                            },
                        },
                    }
                ]
            },
        },
    )
    # 成功提交的 assistant/message：usage 嵌套在 stream 里（data.usage 缺失）
    events = _session_event(
        run,
        sid,
        {
            "type": "assistant/message",
            "data": {
                "message": {"content": [{"type": "text", "text": "重试后的回答"}]},
                "stream": [
                    {
                        "type": "chunk",
                        "time": 20,
                        "chunk": {
                            "type": "usage",
                            "usage": {
                                "inputTokens": 50,
                                "outputTokens": 9,
                                "cacheReadTokens": 5,
                            },
                        },
                    }
                ],
            },
        },
    )
    assert [e.type.value for e in events] == ["message.delta"]

    events = _session_event(run, sid, {"type": "step/end", "data": {}})
    usage_raw_events = [e for e in events if e.type.value == "usage.raw"]
    assert len(usage_raw_events) == 1
    # 计费口径：跨 attempt 累加（100+50, 20+9, 缓存 30+5）
    assert usage_raw_events[0].payload == {
        "inputTokens": 150,
        "outputTokens": 29,
        "cacheReadTokens": 35,
    }
    context_events = [e for e in events if e.type.value == "context.usage"]
    assert len(context_events) == 1
    # 窗口快照：只用成功消息那一次请求的占用（50 + 5），不是 150 + 35
    assert context_events[0].payload["tokens"] == 55


def test_todo_write_with_single_item_clears_task_card(tmp_path):
    definition = get_agent("deepseek-harness")
    run, sid = _start_new_session(definition, make_ctx(tmp_path))
    events = _session_event(
        run,
        sid,
        {
            "type": "todo/write",
            "data": {"todos": [{"content": "只有一项", "status": "pending"}]},
        },
    )
    assert events == []
    assert run.task_card_block is None


def test_step_usage_is_skipped_when_an_attempt_lacks_usage(tmp_path):
    definition = get_agent("deepseek-harness")
    run, sid = _start_new_session(definition, make_ctx(tmp_path))
    _session_event(
        run,
        sid,
        {
            "type": "assistant/attempt",
            "data": {
                "stream": [
                    {"type": "chunk", "time": 1, "chunk": {"type": "text-delta", "text": "x"}}
                ]
            },
        },
    )
    events = _session_event(run, sid, {"type": "step/end", "data": {}})
    assert events == []
    assert run.state["sdk"]["step_usage"] is None
    assert run.state["sdk"]["step_usage_complete"] is True


# --- 6. 原生 /compact 流程 --------------------------------------------------------------


def test_native_compact_command_uses_session_query(tmp_path):
    definition = get_agent("deepseek-harness")
    run = definition.create_run(make_ctx(tmp_path, prompt="/compact"))
    feed(run, {"jsonrpc": "2.0", "id": 1, "result": {}})
    sid = run.session_id
    out = _outbound(run)
    assert len(out) == 1
    assert out[0]["id"] == 3
    assert out[0]["method"] == "session/query"
    assert out[0]["params"] == {
        "sessionId": sid,
        "contentBlocks": [{"type": "text", "text": "/compact"}],
    }

    events = feed(
        run,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "result": {
                "kind": "command",
                "execution": {
                    "commandId": "cmd-9",
                    "result": {
                        "kind": "success",
                        "text": "Compacted 2 history items (~1200 tokens).",
                    },
                },
            },
        },
    )
    assert events == []
    out = _outbound(run)
    assert out == [
        {"jsonrpc": "2.0", "id": 4, "method": "session/wait", "params": {"sessionId": sid}}
    ]

    events = []
    events += _session_event(
        run, sid, {"type": "compaction/start", "data": {"sourceCommandId": "cmd-9"}}
    )
    events += _session_event(
        run,
        sid,
        {
            "type": "compaction/summary",
            "data": {"shadowedTokenCount": 1200, "shadowedSeqs": [1, 2]},
        },
    )
    events += _session_event(run, sid, {"type": "compaction/end", "data": {}})
    events += feed(
        run,
        {
            "jsonrpc": "2.0",
            "method": "session.query.completed",
            "params": {
                "sessionId": sid,
                "commandId": "cmd-9",
                "finishReason": "completed",
                "finalResponse": "Compacted 2 history items (~1200 tokens).",
            },
        },
    )
    events += _session_event(
        run, sid, {"type": "turn/end", "data": {"reason": {"kind": "completed"}}}
    )

    compacted = next(e for e in events if e.type.value == "context.compacted")
    assert compacted.payload == {
        "trigger": "manual",
        "pre_tokens": 1200,
        "messages_summarized": 2,
    }

    # session/wait 应答 → 没有流式正文时补发 command_response，然后发 shutdown
    events = feed(run, {"jsonrpc": "2.0", "id": 4, "result": {}})
    assert [e.type.value for e in events] == ["message.delta"]
    assert events[0].text == "Compacted 2 history items (~1200 tokens)."
    assert run.state.get("is_error") is not True
    out = _outbound(run)
    assert out == [{"jsonrpc": "2.0", "id": 5, "method": "shutdown"}]

    assert feed(run, {"jsonrpc": "2.0", "id": 5, "result": {}}) == []
    assert run.done is True


def test_compact_without_command_response_still_replies(tmp_path):
    definition = get_agent("deepseek-harness")
    run = definition.create_run(make_ctx(tmp_path, prompt="/compact"))
    feed(run, {"jsonrpc": "2.0", "id": 1, "result": {}})
    sid = run.session_id
    out = _outbound(run)
    assert out[0]["method"] == "session/query"
    feed(
        run,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "result": {"kind": "command", "execution": {"commandId": "cmd-1"}},
        },
    )
    _outbound(run)
    events = feed(run, {"jsonrpc": "2.0", "id": 4, "result": {}})
    assert [e.type.value for e in events] == ["message.delta"]
    assert events[0].text == "已完成内核上下文压缩。"


def test_compact_error_finish_reason_is_reported_as_error(tmp_path):
    """命令失败（busy / summary / persistence 等）：finishReason=error 要报错，不能当正常回复。"""
    definition = get_agent("deepseek-harness")
    run = definition.create_run(make_ctx(tmp_path, prompt="/compact"))
    feed(run, {"jsonrpc": "2.0", "id": 1, "result": {}})
    sid = run.session_id
    out = _outbound(run)
    assert out[0]["method"] == "session/query"
    assert out[0]["params"]["contentBlocks"][0]["text"] == "/compact"

    feed(
        run,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "result": {
                "kind": "command",
                "execution": {
                    "commandId": "cmd-1",
                    "result": {
                        "kind": "error",
                        "text": "Compaction could not produce a useful summary.",
                    },
                },
            },
        },
    )
    _outbound(run)
    feed(
        run,
        {
            "jsonrpc": "2.0",
            "method": "session.query.completed",
            "params": {
                "sessionId": sid,
                "commandId": "cmd-1",
                "finishReason": "error",
                "finalResponse": "Compaction could not produce a useful summary.",
            },
        },
    )
    events = feed(run, {"jsonrpc": "2.0", "id": 4, "result": {}})
    assert [e.type.value for e in events] == ["error"]
    assert "Compaction could not produce a useful summary." in (events[0].text or "")
    assert run.state["is_error"] is True
    assert run.emitted_text == ""
    out = _outbound(run)
    assert out == [{"jsonrpc": "2.0", "id": 5, "method": "shutdown"}]


def test_compact_error_result_kind_is_fallback_without_notification(tmp_path):
    """即使 session.query.completed 缺失，execution.result.kind=error 也按错误处理。"""
    definition = get_agent("deepseek-harness")
    run = definition.create_run(make_ctx(tmp_path, prompt="/compact"))
    feed(run, {"jsonrpc": "2.0", "id": 1, "result": {}})
    _outbound(run)
    feed(
        run,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "result": {
                "kind": "command",
                "execution": {
                    "commandId": "cmd-2",
                    "result": {"kind": "error", "text": "Compaction is unavailable"},
                },
            },
        },
    )
    _outbound(run)
    events = feed(run, {"jsonrpc": "2.0", "id": 4, "result": {}})
    assert [e.type.value for e in events] == ["error"]
    assert "Compaction is unavailable" in (events[0].text or "")
    assert run.state["is_error"] is True


def test_compact_with_arguments_falls_back_to_prompt_like_real_dsh(tmp_path):
    """真实 dsh：带参数的 /compact 会被 queryCommand() 回落为普通 prompt（kind=prompt）。"""
    definition = get_agent("deepseek-harness")
    run = definition.create_run(make_ctx(tmp_path, prompt="/compact now"))
    feed(run, {"jsonrpc": "2.0", "id": 1, "result": {}})
    sid = run.session_id
    out = _outbound(run)
    assert out[0]["method"] == "session/query"

    events = feed(
        run,
        {"jsonrpc": "2.0", "id": 3, "result": {"kind": "prompt", "messageId": "m1"}},
    )
    assert events == []
    out = _outbound(run)
    assert out == [
        {"jsonrpc": "2.0", "id": 4, "method": "session/wait", "params": {"sessionId": sid}}
    ]

    events = _session_event(
        run,
        sid,
        {
            "type": "assistant/message",
            "data": {"message": {"content": [{"type": "text", "text": "按普通提问回答"}]}},
        },
    )
    assert [e.type.value for e in events] == ["message.delta"]
    # 普通 prompt 回合：wait 应答不再补发正文，直接发 shutdown
    assert feed(run, {"jsonrpc": "2.0", "id": 4, "result": {}}) == []
    assert run.emitted_text == "按普通提问回答"
    out = _outbound(run)
    assert out == [{"jsonrpc": "2.0", "id": 5, "method": "shutdown"}]


def test_query_completed_notification_before_response_is_still_used(tmp_path):
    """真实 dsh 的 session.query.completed 可能先于 id=3 响应到达，状态机顺序无关。"""
    definition = get_agent("deepseek-harness")
    run = definition.create_run(make_ctx(tmp_path, prompt="/compact"))
    feed(run, {"jsonrpc": "2.0", "id": 1, "result": {}})
    sid = run.session_id
    _outbound(run)
    feed(
        run,
        {
            "jsonrpc": "2.0",
            "method": "session.query.completed",
            "params": {
                "sessionId": sid,
                "commandId": "cmd-1",
                "finishReason": "completed",
                "finalResponse": "No compactable history yet.",
            },
        },
    )
    feed(
        run,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "result": {
                "kind": "command",
                "execution": {
                    "commandId": "cmd-1",
                    "result": {"kind": "success", "text": "No compactable history yet."},
                },
            },
        },
    )
    _outbound(run)
    events = feed(run, {"jsonrpc": "2.0", "id": 4, "result": {}})
    assert [e.type.value for e in events] == ["message.delta"]
    assert events[0].text == "No compactable history yet."
    assert run.state.get("is_error") is not True


# --- 7. 错误处理与边界场景 --------------------------------------------------------------


def test_turn_end_error_is_reported(tmp_path):
    definition = get_agent("deepseek-harness")
    run, sid = _start_new_session(definition, make_ctx(tmp_path))
    events = _session_event(
        run,
        sid,
        {
            "type": "turn/end",
            "data": {
                "reason": {
                    "kind": "error",
                    "error": {"code": "RATE_LIMIT", "message": "too many requests"},
                }
            },
        },
    )
    err = next(e for e in events if e.type.value == "error")
    assert "RATE_LIMIT" in (err.text or "")
    assert "too many requests" in (err.text or "")
    assert run.state["is_error"] is True


@pytest.mark.parametrize(
    ("reason", "needle"),
    [
        ({"kind": "max-tokens"}, "max-tokens"),
        ({"kind": "aborted"}, "aborted"),
        ({"kind": "blocked"}, "blocked"),
    ],
)
def test_turn_end_non_completed_kinds_are_errors(tmp_path, reason, needle):
    definition = get_agent("deepseek-harness")
    run, sid = _start_new_session(definition, make_ctx(tmp_path))
    events = _session_event(run, sid, {"type": "turn/end", "data": {"reason": reason}})
    err = next(e for e in events if e.type.value == "error")
    assert needle in (err.text or "")
    assert run.state["is_error"] is True


def test_tool_result_falls_back_to_error_payload_when_text_is_empty(tmp_path):
    definition = get_agent("deepseek-harness")
    run, sid = _start_new_session(definition, make_ctx(tmp_path))
    events = _session_event(
        run,
        sid,
        {
            "type": "tool/result",
            "data": {
                "message": {"toolCallId": "c2", "isError": True, "content": []},
                "error": {"name": "fs", "code": "EACCES", "reason": "permission denied"},
            },
        },
    )
    result_event = next(e for e in events if e.type.value == "tool.result")
    assert result_event.payload["is_error"] is True
    output = result_event.payload["output"]
    assert "EACCES" in output
    assert "permission denied" in output


def test_jsonrpc_error_frame_emits_error_and_starts_shutdown(tmp_path):
    definition = get_agent("deepseek-harness")
    run = definition.create_run(make_ctx(tmp_path))
    events = feed(run, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "初始化失败"}})
    err = next(e for e in events if e.type.value == "error")
    assert "初始化失败" in (err.text or "")
    assert run.state["is_error"] is True
    out = _outbound(run)
    assert out == [{"jsonrpc": "2.0", "id": 5, "method": "shutdown"}]

    # shutdown 自身再报错：直接收工，不覆盖前面的错误，也不新增 error 事件
    assert (
        feed(
            run,
            {"jsonrpc": "2.0", "id": 5, "error": {"code": -32603, "message": "shutdown failed"}},
        )
        == []
    )
    assert run.done is True


def test_unexpected_server_request_is_answered_automatically(tmp_path):
    definition = get_agent("deepseek-harness")
    run = definition.create_run(make_ctx(tmp_path, options={"permission_mode": "workspace-write"}))

    assert (
        feed(
            run,
            {
                "jsonrpc": "2.0",
                "id": "srv-1",
                "method": "approval/request",
                "params": {"tool": "bash"},
            },
        )
        == []
    )
    assert _outbound(run) == [{"jsonrpc": "2.0", "id": "srv-1", "result": {"outcome": "rejected"}}]

    assert (
        feed(run, {"jsonrpc": "2.0", "id": "srv-2", "method": "user-question/ask", "params": {}})
        == []
    )
    assert _outbound(run) == [{"jsonrpc": "2.0", "id": "srv-2", "result": {"cancelled": True}}]

    assert feed(run, {"jsonrpc": "2.0", "id": "srv-3", "method": "mystery/method"}) == []
    out = _outbound(run)
    assert len(out) == 1
    assert out[0]["id"] == "srv-3"
    assert out[0]["error"]["code"] == -32601


def test_premature_eof_reports_an_error_in_finish(tmp_path):
    definition = get_agent("deepseek-harness")
    run = definition.create_run(make_ctx(tmp_path))
    events = list(run.finish())
    assert [e.type.value for e in events] == ["error"]
    assert "意外退出" in (events[0].text or "")
    assert run.state["is_error"] is True

    # 正常收尾（有正常结束的 turn/end）不补错误
    run2, sid = _start_new_session(definition, make_ctx(tmp_path))
    _session_event(
        run2,
        sid,
        {
            "type": "assistant/message",
            "data": {"message": {"content": [{"type": "text", "text": "hi"}]}},
        },
    )
    feed(run2, {"jsonrpc": "2.0", "id": 3, "result": {}})
    _outbound(run2)
    feed(run2, {"jsonrpc": "2.0", "id": 4, "result": {}})
    _outbound(run2)
    feed(run2, {"jsonrpc": "2.0", "id": 5, "result": {}})
    assert run2.done is True
    assert list(run2.finish()) == []


def test_node_requirement_note_only_shows_when_node_is_too_old(monkeypatch):
    """环境达标就别常驻「需要 Node.js 24.22」的警告。"""
    from app.agents.base import Availability

    definition = get_agent("deepseek-harness")
    availability = Availability(True, version="1.0.0", detail="/usr/bin/dsh")

    for version in ((24, 22), (25, 0), (26, 13), (24, 23), (27, 0)):
        monkeypatch.setattr(dsh, "_node_version", lambda version=version: version)
        assert definition.provisioning(availability)["note"] is None

    for version in ((24, 12), (22, 14), None):
        monkeypatch.setattr(dsh, "_node_version", lambda version=version: version)
        note = definition.provisioning(availability)["note"]
        assert note and "24.22" in note


# --- 8. 既有能力：MCP 挂载 / 扫描、技能挂载、元数据 ---------------------------------------------


def test_mcp_mount_renders_client_rows(tmp_path):
    definition = get_agent("deepseek-harness")
    context = make_ctx(
        tmp_path,
        mcp_servers=[
            McpServerSpec(
                name="GitHub",
                slug="GitHub",
                transport="stdio",
                command="npx",
                args=["-y", "server-github"],
                env={"GITHUB_TOKEN": "t"},
            ),
            McpServerSpec(
                name="Web",
                slug="web",
                transport="http",
                url="https://mcp.example/mcp",
                headers={"Authorization": "Bearer x"},
            ),
            McpServerSpec(name="旧式 SSE", slug="sse", transport="sse", url="https://sse.example"),
        ],
    )
    mount = definition.mcp_mount(context)
    content = mount.files[MCP_FILE]
    assert "- insert:" in content
    assert "@deepseek-ai/dsh-mcp-client" in content
    assert 'serverName: "GitHub"' in content
    assert "transport: stdio" in content
    assert 'command: "npx"' in content
    assert "transport: streamable-http" in content
    assert 'url: "https://mcp.example/mcp"' in content
    # SSE 不支持：跳过并给出说明，而不是写一条内核读不懂的配置
    assert "sse.example" not in content
    assert any("SSE" in note for note in mount.notes)
    assert mount.home_name == "dsh-home"


def test_mcp_mount_without_servers_writes_an_empty_patch(tmp_path):
    definition = get_agent("deepseek-harness")
    mount = definition.mcp_mount(make_ctx(tmp_path, mcp_servers=[]))
    # 必须覆盖旧文件，否则取消分配后上一轮的服务器会继续生效
    assert mount.files[MCP_FILE].strip() == "[]"


def test_discovers_host_mcp_servers(tmp_path, monkeypatch):
    """本机 dsh 的 profile patch 里的两种 MCP 写法都要能只读扫描出来。"""
    monkeypatch.setenv("DSH_HOME", str(tmp_path))
    profile = tmp_path / "profiles" / "headless"
    profile.mkdir(parents=True)
    (profile / "cordis.patch.yml").write_text(
        """
- id: mcp
  name: '@deepseek-ai/dsh-mcp-manager'
  config:
    servers:
      github:
        transport: stdio
        command: npx
        args: ['-y', 'server-github']
- name: '@deepseek-ai/dsh-mcp-client'
  config:
    serverName: web
    transport: streamable-http
    url: https://mcp.example/mcp
""",
        encoding="utf-8",
    )
    specs = get_agent("deepseek-harness").discover_mcp_servers()
    by_name = {spec.name: spec for spec in specs}
    assert by_name["github"].transport == "stdio"
    assert by_name["github"].args == ["-y", "server-github"]
    assert by_name["web"].transport == "http"
    assert by_name["web"].url == "https://mcp.example/mcp"


def test_skills_share_the_isolated_home(tmp_path):
    definition = get_agent("deepseek-harness")
    mount = definition.skill_mount(make_ctx(tmp_path))
    assert mount is not None
    assert mount.home_name == "dsh-home"
    assert mount.skills_subdir == "skills"


def test_escape_hatch_templates_are_hidden_from_new_agents():
    for type_id in ("custom-cli", "openai-harness"):
        assert get_agent(type_id).selectable is False, f"{type_id} 不应出现在新建智能体的内核下拉里"
    assert get_agent("deepseek-harness").selectable is True
    assert get_agent("claude-code").selectable is True


def test_descriptor_exposes_selectable(tmp_path):
    data = get_agent("custom-cli").descriptor()
    assert data["selectable"] is False
    assert get_agent("deepseek-harness").descriptor()["selectable"] is True
