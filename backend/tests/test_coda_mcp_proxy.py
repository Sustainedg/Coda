"""极薄 stdio 代理脚本：JSON / SSE 转发、会话头透传与诊断只走 stderr。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROXY = Path(__file__).resolve().parents[2] / "scripts" / "mcp" / "coda_mcp_proxy.py"


def test_proxy_forwards_json_sse_and_remembers_session():
    recorded: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002 - 覆盖父类方法
            return

        def do_POST(self):  # noqa: N802 - http.server 约定
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            recorded.append(
                {
                    "authorization": self.headers.get("Authorization"),
                    "session": self.headers.get("Mcp-Session-Id"),
                    "accept": self.headers.get("Accept"),
                    "method": body.get("method"),
                    "id": body.get("id"),
                    "body": body,
                }
            )
            method = body.get("method")
            request_id = body.get("id")
            if method == "initialize":
                payload = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"protocolVersion": "2025-03-26", "serverInfo": {"name": "coda"}},
                }
                data = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "sess-1")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            params = body.get("params") or {}
            name = params.get("name")
            if name == "auth_fail":
                data = json.dumps({"detail": "令牌无效"}).encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if name == "sse":
                frames = [
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/progress",
                        "params": {"progressToken": "p", "progress": 1, "message": "执行中"},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "content": [{"type": "text", "text": '{"status":"running"}'}],
                            "isError": False,
                        },
                    },
                ]
                body_text = "".join(
                    f"event: message\ndata: {json.dumps(frame, ensure_ascii=False)}\n\n"
                    for frame in frames
                ) + ": ping\n\n"
                data = body_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            payload = {"jsonrpc": "2.0", "id": request_id, "result": {"ok": True}}
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/api/mcp"
    env = {
        **os.environ,
        "CODA_MCP_URL": url,
        "CODA_MCP_TOKEN": "cmcp_test_token",
        "CODA_MCP_TIMEOUT": "5",
    }
    requests = "\n".join(
        [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "sse", "arguments": {}},
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "auth_fail", "arguments": {}},
                }
            ),
        ]
    ) + "\n"
    try:
        completed = subprocess.run(
            [sys.executable, str(PROXY)],
            input=requests,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)

    assert completed.returncode == 0, completed.stderr
    lines = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    ids = [line.get("id") for line in lines if "id" in line]
    assert ids == [1, 2, 3, 4]
    assert any(
        line.get("method") == "notifications/progress"
        and line["params"]["progressToken"] == "p"
        for line in lines
    )
    assert lines[-1]["error"]["code"] == -32000
    assert "令牌无效" in lines[-1]["error"]["message"]

    assert [item["method"] for item in recorded] == [
        "initialize",
        "ping",
        "tools/call",
        "tools/call",
    ]
    assert all(item["authorization"] == "Bearer cmcp_test_token" for item in recorded)
    assert recorded[0]["session"] is None
    assert recorded[1]["session"] == "sess-1"
    assert recorded[2]["session"] == "sess-1"
    assert all("text/event-stream" in (item["accept"] or "") for item in recorded)
    assert "cmcp_test_token" not in completed.stderr
    assert "HTTP 401" in completed.stderr


def test_proxy_clears_stale_session_and_retries_once():
    recorded: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            session = self.headers.get("Mcp-Session-Id")
            recorded.append({"method": body.get("method"), "session": session})
            if body.get("method") == "initialize":
                payload = {
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {"protocolVersion": "2025-03-26"},
                }
                data = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "stale-session")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if session == "stale-session":
                data = json.dumps({"detail": "MCP 会话不存在或已过期"}).encode("utf-8")
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            payload = {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {"ok": True},
            }
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/api/mcp"
    env = {
        **os.environ,
        "CODA_MCP_URL": url,
        "CODA_MCP_TOKEN": "cmcp_test_token",
        "CODA_MCP_TIMEOUT": "5",
    }
    requests = "\n".join(
        [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        ]
    ) + "\n"
    try:
        completed = subprocess.run(
            [sys.executable, str(PROXY)],
            input=requests,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)
    assert completed.returncode == 0, completed.stderr
    lines = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    assert [line.get("id") for line in lines] == [1, 2]
    assert lines[-1]["result"] == {"ok": True}
    assert [item["method"] for item in recorded] == ["initialize", "ping", "ping"]
    assert recorded[1]["session"] == "stale-session"
    assert recorded[2]["session"] is None
    assert "清空 Mcp-Session-Id" in completed.stderr
