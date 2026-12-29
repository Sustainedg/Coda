"""对外 MCP 的 SSE 实时推送、MCP Resources、工作目录沙箱与轨迹诊断。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from app.agents.events import log, run_finished, text_delta, tool_call, tool_result
from app.db import SessionLocal
from app.models import AgentProfile, Conversation, Gateway
from app.runtime import service
from app.runtime.service import resolve_workspace
from helpers import cli_options, make_agent
from mcp_helpers import (
    auth_header,
    call_tool,
    create_token,
    initialize,
    register,
    rpc,
    wait_until,
)


async def _disable_titles(client: httpx.AsyncClient) -> None:
    response = await client.put("/api/system/title", json={"enabled": False})
    assert response.status_code == 200, response.text


def _parse_sse(text: str) -> list[dict]:
    messages: list[dict] = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        data_lines = [
            line[len("data:") :].lstrip()
            for line in block.split("\n")
            if line.startswith("data:")
        ]
        if not data_lines:
            continue
        payload = "\n".join(data_lines).strip()
        if payload:
            messages.append(json.loads(payload))
    return messages


async def test_sse_progress_and_logging_level_filtering(
    client: httpx.AsyncClient, monkeypatch
):
    await _disable_titles(client)
    agent = await make_agent(client)
    gate = asyncio.Event()

    async def scripted_stream(definition, ctx, run):
        yield log("info 消息", "info")
        yield log("warn 消息", "warn")
        yield tool_call("run_shell", "tc_sse", command="ls")
        yield tool_result("tc_sse", "a.txt", False)
        await gate.wait()
        yield text_delta("完成")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", scripted_stream)
    session_id, _ = await initialize(client)
    assert session_id
    level = await rpc(
        client,
        "logging/setLevel",
        {"level": "warning"},
        session_id=session_id,
        request_id=2,
    )
    assert level.status_code == 200 and level.json()["result"] == {}

    async def release():
        await asyncio.sleep(0.15)
        gate.set()

    release_task = asyncio.create_task(release())
    try:
        response = await client.post(
            "/api/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 42,
                "method": "tools/call",
                "params": {
                    "name": "coda_chat",
                    "arguments": {
                        "agent": agent["id"],
                        "prompt": "SSE 测试",
                        "wait_seconds": 10,
                    },
                    "_meta": {"progressToken": "p-1"},
                },
            },
            headers={
                "Accept": "application/json, text/event-stream",
                "Mcp-Session-Id": session_id or "",
            },
        )
    finally:
        await release_task
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    messages = _parse_sse(response.text)
    progress = [
        item
        for item in messages
        if item.get("method") == "notifications/progress"
    ]
    assert progress
    assert all(item["params"]["progressToken"] == "p-1" for item in progress)
    assert any("工具" in item["params"]["message"] for item in progress)

    logs = [item for item in messages if item.get("method") == "notifications/message"]
    assert logs
    assert all(item["params"]["level"] == "warning" for item in logs)
    assert any(item["params"]["data"] == "warn 消息" for item in logs)
    assert not any(item["params"]["data"] == "info 消息" for item in logs)

    final = [item for item in messages if item.get("id") == 42]
    assert len(final) == 1
    result = final[0]["result"]
    assert result["isError"] is False
    body = json.loads(result["content"][0]["text"])
    assert body["status"] == "complete"
    assert "完成" in body["reply"]


async def test_notifications_cancelled_interrupts_wait_not_run(
    client: httpx.AsyncClient, monkeypatch
):
    await _disable_titles(client)
    agent = await make_agent(client)
    gate = asyncio.Event()

    async def scripted_stream(definition, ctx, run):
        yield text_delta("开始")
        await gate.wait()
        yield text_delta("结束")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", scripted_stream)
    call_task = asyncio.create_task(
        rpc(
            client,
            "tools/call",
            {
                "name": "coda_chat",
                "arguments": {
                    "agent": agent["id"],
                    "prompt": "取消等待",
                    "wait_seconds": 30,
                },
            },
            request_id=77,
        )
    )
    await asyncio.sleep(0.2)
    cancelled = await client.post(
        "/api/mcp",
        json={
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 77, "reason": "test"},
        },
        headers={"Content-Type": "application/json"},
    )
    assert cancelled.status_code == 202
    response = await asyncio.wait_for(call_task, timeout=5)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is False
    body = json.loads(result["content"][0]["text"])
    assert body["status"] == "running"
    run_id = body["run_id"]
    is_error, summary, _ = await call_tool(
        client, "coda_get_run_summary", {"run_id": run_id}
    )
    assert is_error is False and summary["status"] == "running"

    gate.set()
    async def done():
        is_err, data, _ = await call_tool(
            client, "coda_get_run_summary", {"run_id": run_id}
        )
        return not is_err and data["status"] == "complete"

    await wait_until(done)


async def test_run_resources_and_conversation_workspace_sandbox(
    client: httpx.AsyncClient, monkeypatch, tmp_path: Path
):
    await _disable_titles(client)
    agent = await make_agent(client)

    async def scripted_stream(definition, ctx, run):
        yield text_delta("hello")
        yield tool_call("run_shell", "tc_r1", command="ls")
        yield tool_result("tc_r1", "a.txt", False)
        yield log("warn 日志", "warn")
        yield text_delta(" world")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", scripted_stream)
    is_error, start, _ = await call_tool(
        client,
        "coda_chat",
        {"agent": agent["id"], "prompt": "资源测试", "wait_seconds": 10},
    )
    assert is_error is False
    assert start["status"] == "complete"
    run_id = start["run_id"]
    conversation_id = start["conversation_id"]

    async def read_resource(uri: str):
        response = await rpc(
            client, "resources/read", {"uri": uri}, request_id=uri
        )
        data = response.json()
        assert "result" in data, data
        return data["result"]["contents"][0]

    summary = json.loads((await read_resource(f"coda://runs/{run_id}/summary"))["text"])
    assert summary["status"] == "complete"
    output = await read_resource(f"coda://runs/{run_id}/output")
    assert output["mimeType"] == "text/plain"
    assert "hello world" in output["text"]
    tools = json.loads((await read_resource(f"coda://runs/{run_id}/tools"))["text"])
    assert tools["items"][0]["call_id"] == "tc_r1"
    tool_detail = json.loads(
        (await read_resource(f"coda://runs/{run_id}/tools/tc_r1"))["text"]
    )
    assert tool_detail["output_chunk"] == "a.txt"
    logs = json.loads((await read_resource(f"coda://runs/{run_id}/logs"))["text"])
    assert any(entry["kind"] == "log" for entry in logs["entries"])

    async with SessionLocal() as session:
        conversation = await session.get(Conversation, conversation_id)
        workspace = Path(resolve_workspace(conversation))
    (workspace / "note.txt").write_text("hello file", encoding="utf-8")
    (workspace / "image.bin").write_bytes(b"\x00\x01\x02binary")
    hidden = workspace / ".git"
    hidden.mkdir(exist_ok=True)
    (hidden / "config").write_text("secret", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret", encoding="utf-8")
    # Windows 非提权环境可能没有创建符号链接的权限（WinError 1314）：该环境下跳过逃逸链接断言
    symlink_created = True
    try:
        (workspace / "escape.txt").symlink_to(outside)
    except OSError:
        symlink_created = False

    is_error, listed, _ = await call_tool(
        client,
        "coda_list_workspace_files",
        {"conversation_id": conversation_id},
    )
    assert is_error is False
    paths = {item["path"] for item in listed["items"]}
    assert "note.txt" in paths
    assert ".git" not in paths
    assert not any(path.startswith(".git") for path in paths)
    assert "escape.txt" not in paths

    is_error, file_data, _ = await call_tool(
        client,
        "coda_read_workspace_file",
        {"conversation_id": conversation_id, "path": "note.txt"},
    )
    assert is_error is False
    assert file_data["content"] == "hello file"
    assert file_data["binary"] is False

    is_error, binary, _ = await call_tool(
        client,
        "coda_read_workspace_file",
        {"conversation_id": conversation_id, "path": "image.bin"},
    )
    assert is_error is False
    assert binary["binary"] is True
    assert binary["content"] is None

    bad_paths = ["../../etc/passwd", ".git/config"]
    if symlink_created:
        bad_paths.insert(1, "escape.txt")
    for bad_path in bad_paths:
        is_error, payload, _ = await call_tool(
            client,
            "coda_read_workspace_file",
            {"conversation_id": conversation_id, "path": bad_path},
        )
        assert is_error is True, (bad_path, payload)

    messages = json.loads(
        (await read_resource(f"coda://conversations/{conversation_id}/messages"))["text"]
    )
    assert messages["conversation"]["id"] == conversation_id
    assert len(messages["messages"]) >= 2
    card = json.loads(
        (await read_resource(f"coda://conversations/{conversation_id}/task-card"))["text"]
    )
    assert card["conversation_id"] == conversation_id
    file_resource = await read_resource(
        f"coda://conversations/{conversation_id}/files/note.txt"
    )
    assert file_resource["text"] == "hello file"
    binary_resource = json.loads(
        (
            await read_resource(
                f"coda://conversations/{conversation_id}/files/image.bin"
            )
        )["text"]
    )
    assert binary_resource["binary"] is True

    # 大二进制文件只读头部判定，不把整文件读进内存
    big_bin = workspace / "big.bin"
    with big_bin.open("wb") as handle:
        handle.seek(64 * 1024 * 1024 - 1)
        handle.write(b"\x00")
    is_error, big, _ = await call_tool(
        client,
        "coda_read_workspace_file",
        {"conversation_id": conversation_id, "path": "big.bin"},
    )
    assert is_error is False
    assert big["binary"] is True
    assert big["bytes"] == 64 * 1024 * 1024
    assert big["content"] is None

    # 大文本文件按块流式读取，offset / total_chars 仍然准确
    large_text = "a" * 1_000_000 + "END"
    (workspace / "large.txt").write_text(large_text, encoding="utf-8")
    is_error, tail, _ = await call_tool(
        client,
        "coda_read_workspace_file",
        {
            "conversation_id": conversation_id,
            "path": "large.txt",
            "offset": 999_990,
            "limit": 100,
        },
    )
    assert is_error is False
    assert tail["content"] == "aaaaaaaaaaEND"
    assert tail["total_chars"] == len(large_text)
    assert tail["has_more"] is False


async def test_trace_requires_scope_and_paginates(
    mcp_auth_client: httpx.AsyncClient, monkeypatch
):
    alice = await register(mcp_auth_client, "alice")
    headers = auth_header(alice["access_token"])
    async with SessionLocal() as session:
        gateway = Gateway(
            name="轨迹网关",
            kind="custom",
            base_url="https://gw.example/v1",
            protocol="openai",
            auth_style="bearer",
            owner_id=alice["user"]["id"],
            selected_models=["fake-model"],
        )
        session.add(gateway)
        await session.commit()
        await session.refresh(gateway)
        profile = AgentProfile(
            name="轨迹智能体",
            type_id="custom-cli",
            gateway_id=gateway.id,
            model="fake-model",
            options=cli_options("sess-trace"),
            owner_id=alice["user"]["id"],
        )
        session.add(profile)
        await session.commit()
        await session.refresh(profile)
        agent_id = profile.id

    async def scripted_stream(definition, ctx, run):
        yield text_delta("带轨迹的回复")
        yield tool_call("run_shell", "tc_trace", command="ls")
        yield tool_result("tc_trace", "a.txt", False)
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", scripted_stream)
    agents_token = (
        await create_token(
            mcp_auth_client,
            headers=headers,
            scopes=["agents"],
            allowed_agent_ids=[agent_id],
        )
    )["token"]
    trace_token = (
        await create_token(
            mcp_auth_client,
            headers=headers,
            scopes=["agents", "trace_ro"],
            allowed_agent_ids=[agent_id],
        )
    )["token"]

    is_error, payload, _ = await call_tool(
        mcp_auth_client,
        "coda_chat",
        {
            "agent": agent_id,
            "prompt": "开启轨迹",
            "wait_seconds": 10,
            "enable_trace": True,
        },
        token=agents_token,
    )
    assert is_error is True
    assert "trace_ro" in str(payload)

    is_error, started, _ = await call_tool(
        mcp_auth_client,
        "coda_chat",
        {
            "agent": agent_id,
            "prompt": "开启轨迹",
            "wait_seconds": 10,
            "enable_trace": True,
        },
        token=trace_token,
    )
    assert is_error is False
    assert started["status"] == "complete"
    run_id = started["run_id"]

    denied = await rpc(
        mcp_auth_client,
        "tools/call",
        {"name": "coda_get_run_trace", "arguments": {"run_id": run_id}},
        token=agents_token,
        request_id=5,
    )
    assert denied.json()["error"]["code"] == -32601

    is_error, trace, _ = await call_tool(
        mcp_auth_client,
        "coda_get_run_trace",
        {"run_id": run_id, "after_seq": 0, "limit": 1},
        token=trace_token,
    )
    assert is_error is False
    assert len(trace["items"]) == 1
    first = trace["items"][0]
    assert first["type"] == "context_snapshot"
    assert trace["has_more"] is True
    assert trace["next_after_seq"] == first["seq"]

    is_error, second, _ = await call_tool(
        mcp_auth_client,
        "coda_get_run_trace",
        {
            "run_id": run_id,
            "after_seq": trace["next_after_seq"],
            "types": ["tool_call", "tool_result"],
            "limit": 20,
        },
        token=trace_token,
    )
    assert is_error is False
    assert [item["type"] for item in second["items"]] == ["tool_call", "tool_result"]


async def test_trace_without_collection_returns_clear_hint(
    client: httpx.AsyncClient, monkeypatch
):
    await _disable_titles(client)
    agent = await make_agent(client)

    async def scripted_stream(definition, ctx, run):
        yield text_delta("无轨迹")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", scripted_stream)
    is_error, start, _ = await call_tool(
        client,
        "coda_chat",
        {"agent": agent["id"], "prompt": "普通运行", "wait_seconds": 10},
    )
    assert is_error is False
    # 默认 auth 关闭时全作用域可见，可调用轨迹工具，但本轮未开启采集
    is_error, trace, _ = await call_tool(
        client, "coda_get_run_trace", {"run_id": start["run_id"]}
    )
    assert is_error is False
    assert trace["items"] == []
    assert "enable_trace=true" in trace["note"]
