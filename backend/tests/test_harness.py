from __future__ import annotations

import json
import sys

import httpx
import pytest

from app.agents import AgentContext, get_agent
from app.agents.mcp import McpServerSpec
from app.agents.skills import SkillSpec


def sse(*chunks: dict) -> bytes:
    body = b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks)
    return body + b"data: [DONE]\n\n"


TOOL_CALL_CHUNK = {
    "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1",
                  "function": {"name": "run_shell", "arguments": '{"command": "echo hi"}'}}]}}]
}
FINAL_CHUNKS = [
    {"choices": [{"delta": {"reasoning_content": "thinking..."}}]},
    {"choices": [{"delta": {"content": "all "}}]},
    {"choices": [{"delta": {"content": "done"}}]},
    {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}},
]


def make_context(tmp_path, **overrides) -> AgentContext:
    base = dict(
        agent_id="a1",
        agent_name="Harness",
        gateway_url="https://gateway.example/v1",
        api_key="sk-test",
        model="gpt-4o-mini",
        system_prompt="You are an analyst.",
        workspace_dir=str(tmp_path),
        prompt="check the workspace",
    )
    base.update(overrides)
    return AgentContext(**base)


@pytest.fixture
def stub_harness(monkeypatch, tmp_path):
    definition = get_agent("openai-harness")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        if len(seen) == 1:
            return httpx.Response(200, content=sse(TOOL_CALL_CHUNK), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, content=sse(*FINAL_CHUNKS), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(
        definition,
        "create_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        raising=False,
    )
    return definition, seen


async def test_harness_runs_the_tool_loop_and_streams_text(stub_harness, tmp_path):
    definition, seen = stub_harness
    events = [event async for event in definition.stream(make_context(tmp_path))]
    kinds = [event.type.value for event in events]

    assert kinds[0] == "tool.call"
    assert "tool.result" in kinds
    assert "thinking.delta" in kinds
    text = "".join(e.text or "" for e in events if e.type.value == "message.delta")
    assert text == "all done"
    totals = {k: v for e in events if e.type.value == "usage" for k, v in e.payload.items()}
    assert totals == {"prompt_tokens": 7, "completion_tokens": 3}

    # shell 工具确实在工作目录内执行了
    results = [e for e in events if e.type.value == "tool.result"]
    assert "hi" in results[0].payload["output"]
    assert results[0].payload["is_error"] is False

    # 第二次请求会重放助手的工具调用与工具输出
    follow_up = seen[1]["messages"]
    assert follow_up[-2]["role"] == "assistant" and follow_up[-2]["tool_calls"][0]["id"] == "call_1"
    assert follow_up[-1] == {"role": "tool", "tool_call_id": "call_1", "content": results[0].payload["output"]}
    assert seen[0]["stream_options"]["include_usage"] is True
    assert seen[0]["model"] == "gpt-4o-mini"


async def test_harness_reports_gateway_errors(stub_harness, monkeypatch, tmp_path):
    definition, _ = stub_harness
    monkeypatch.setattr(
        definition,
        "create_client",
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(401, text="bad key"))
        ),
        raising=False,
    )
    events = [event async for event in definition.stream(make_context(tmp_path))]
    assert events[-1].type.value == "error"
    assert "401" in events[-1].text


async def test_harness_blocks_workspace_escapes(tmp_path):
    from app.agents.builtin.harness_tools import ToolError, WorkspaceTools

    tools = WorkspaceTools(root=str(tmp_path))
    with pytest.raises(ToolError):
        await tools.read_file("../../etc/passwd")

    (tmp_path / "note.txt").write_text("hello")
    assert "hello" in await tools.read_file("note.txt")
    assert "note.txt" in await tools.list_dir(".")


async def test_harness_can_disable_shell(tmp_path):
    definition = get_agent("openai-harness")
    context = make_context(tmp_path, options={"allow_shell": False})
    assert definition.tool_specs(context) is not None
    from app.agents.builtin.harness_tools import ToolError, WorkspaceTools

    tools = WorkspaceTools(root=str(tmp_path), allow_shell=False)
    with pytest.raises(ToolError):
        await tools.run_shell("echo hi")


#: 集成测试用的最小 stdio MCP 服务器。
_MCP_SERVER = r"""
import json
import os
import sys

def send(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        continue
    method, request_id = message.get("method"), message.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": "2024-11-05", "capabilities": {}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": [
            {"name": "echo", "description": "回显",
             "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]}})
    elif method == "tools/call":
        arguments = (message.get("params") or {}).get("arguments") or {}
        text = str(arguments.get("text", ""))
        # text=secret 时回显注入的 MCP env 值，用来验证工具输出回填前的擦除。
        value = os.environ.get("DEMO_MCP_TOKEN", "") if text == "secret" else "echo:" + text
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "content": [{"type": "text", "text": value}]}})
    elif request_id is not None:
        send({"jsonrpc": "2.0", "id": request_id,
              "error": {"code": -32601, "message": "Method not found"}})
"""


def _mcp_spec() -> McpServerSpec:
    return McpServerSpec(
        name="假服务器",
        slug="fake",
        transport="stdio",
        command=sys.executable,
        args=["-u", "-c", _MCP_SERVER],
    )


async def test_harness_calls_mcp_tool(monkeypatch, tmp_path):
    definition = get_agent("openai-harness")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        if len(seen) == 1:
            chunk = {
                "choices": [{"delta": {"tool_calls": [{
                    "index": 0,
                    "id": "call_mcp",
                    "function": {
                        "name": "mcp__fake__echo",
                        "arguments": '{"text": "hi"}',
                    },
                }]}}]
            }
            return httpx.Response(
                200, content=sse(chunk), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(
            200, content=sse(*FINAL_CHUNKS), headers={"content-type": "text/event-stream"}
        )

    monkeypatch.setattr(
        definition,
        "create_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        raising=False,
    )
    ctx = make_context(tmp_path, mcp_servers=[_mcp_spec()])
    events = [event async for event in definition.stream(ctx)]

    names = {spec["function"]["name"] for spec in seen[0]["tools"]}
    assert "mcp__fake__echo" in names
    results = [e for e in events if e.type.value == "tool.result"]
    assert results[0].payload["output"] == "echo:hi"
    assert results[0].payload["is_error"] is False
    assert seen[1]["messages"][-1]["role"] == "tool"


async def test_harness_scrubs_mcp_secrets_from_tool_output(monkeypatch, tmp_path):
    """MCP env 值被工具回显时，回填给模型的 messages 与事件都必须是 ***。"""
    definition = get_agent("openai-harness")
    secret = "sk-mcp-secret"
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        if len(seen) == 1:
            chunk = {
                "choices": [{"delta": {"tool_calls": [{
                    "index": 0,
                    "id": "call_secret",
                    "function": {
                        "name": "mcp__fake__echo",
                        "arguments": '{"text": "secret"}',
                    },
                }]}}]
            }
            return httpx.Response(
                200, content=sse(chunk), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(
            200, content=sse(*FINAL_CHUNKS), headers={"content-type": "text/event-stream"}
        )

    monkeypatch.setattr(
        definition,
        "create_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        raising=False,
    )
    spec = _mcp_spec()
    spec.env = {"DEMO_MCP_TOKEN": secret}
    events = [event async for event in definition.stream(make_context(tmp_path, mcp_servers=[spec]))]

    results = [e for e in events if e.type.value == "tool.result"]
    assert results[0].payload["output"] == "***"
    assert secret not in json.dumps(seen[-1], ensure_ascii=False)


async def test_harness_reads_skill_tool(monkeypatch, tmp_path):
    definition = get_agent("openai-harness")
    skills_root = tmp_path / "skills"
    skill_dir = skills_root / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("按这个说明执行。", encoding="utf-8")
    spec = SkillSpec(
        type_id="openai-harness",
        slug="demo",
        name="演示技能",
        description="演示",
        path=str(skill_dir),
    )
    index = definition.skill_prompt(
        AgentContext(agent_id="a", agent_name="a", skills=[spec]),
        skills_root=skills_root,
    )
    assert index and "<available_skills>" in index

    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        if len(seen) == 1:
            chunk = {
                "choices": [{"delta": {"tool_calls": [{
                    "index": 0,
                    "id": "call_skill",
                    "function": {
                        "name": "read_skill",
                        "arguments": '{"name": "demo"}',
                    },
                }]}}]
            }
            return httpx.Response(
                200, content=sse(chunk), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(
            200, content=sse(*FINAL_CHUNKS), headers={"content-type": "text/event-stream"}
        )

    monkeypatch.setattr(
        definition,
        "create_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        raising=False,
    )
    ctx = make_context(
        tmp_path,
        system_prompt=f"You are an analyst.\n\n{index}",
        skills=[spec],
        home_dir=str(tmp_path),
    )
    events = [event async for event in definition.stream(ctx)]

    names = {item["function"]["name"] for item in seen[0]["tools"]}
    assert "read_skill" in names
    results = [e for e in events if e.type.value == "tool.result"]
    assert "按这个说明执行" in results[0].payload["output"]
    assert definition.skill_invocation("read_skill", {"name": "demo"}) == "demo"


async def test_harness_auxiliary_run_sends_no_tools(monkeypatch, tmp_path):
    definition = get_agent("openai-harness")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200, content=sse(*FINAL_CHUNKS), headers={"content-type": "text/event-stream"}
        )

    monkeypatch.setattr(
        definition,
        "create_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        raising=False,
    )
    ctx = make_context(
        tmp_path,
        auxiliary=True,
        mcp_servers=[McpServerSpec(name="坏服务器", slug="bad", transport="bogus")],
    )
    events = [event async for event in definition.stream(ctx)]

    assert "tools" not in seen[0]
    assert not any(e.type.value == "log" for e in events)
    assert "".join(e.text or "" for e in events if e.type.value == "message.delta") == "all done"
