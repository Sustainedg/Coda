#!/usr/bin/env python3
"""多内核 MCP 传输互通验证脚本（T07）。

默认模式**不需要模型账号**：启动项目内回环模拟服务（stdio / Streamable HTTP
JSON 响应 / Streamable HTTP SSE 响应 / 旧 SSE），用进程内最小客户端真实完成
握手、枚举与工具调用，并核对模拟端实际收到的请求与参数回显。

显式传入 ``--kernel <id>`` 时，只在隔离的 HOME / XDG / 工作目录与虚构环境里
调用本机 CLI（不读取个人配置、凭据或插件）。缺少 CLI、无法观察工具调用或没有
测试模型端点时一律记为未执行，绝不把 ``mcp list`` 当成工具调用通过。

用法::

    backend/.venv/bin/python scripts/verify_mcp_transports.py --json
    backend/.venv/bin/python scripts/verify_mcp_transports.py --kernel codex
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import queue
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
ECHO_SCRIPT = REPO_ROOT / "scripts" / "mcp" / "verify_echo_mcp_server.py"
PROTOCOL_VERSION = "2024-11-05"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


@dataclass(slots=True)
class MockCall:
    server: str
    transport: str
    method: str
    tool: str = ""
    arguments: dict[str, Any] | None = None
    response_mode: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "transport": self.transport,
            "method": self.method,
            "tool": self.tool,
            "arguments": self.arguments,
            "response_mode": self.response_mode,
        }


@dataclass(slots=True)
class MockState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    calls: list[MockCall] = field(default_factory=list)
    rejected_direct_post: int = 0
    sse_sessions: dict[str, "queue.Queue[dict[str, Any]]"] = field(default_factory=dict)
    stop: threading.Event = field(default_factory=threading.Event)

    def record(self, call: MockCall) -> None:
        with self.lock:
            self.calls.append(call)

    def snapshot(self) -> list[MockCall]:
        with self.lock:
            return list(self.calls)

    def count_for(self, server: str) -> int:
        return sum(1 for item in self.snapshot() if item.server == server)


def _jsonrpc_result(payload: dict[str, Any]) -> dict[str, Any] | None:
    method = str(payload.get("method") or "")
    request_id = payload.get("id")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "coda-verify-mock", "version": "1.0"},
            },
        }
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "tools": [
                    {
                        "name": "echo",
                        "description": "只读回显文本",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"],
                        },
                    }
                ]
            },
        }
    if method == "tools/call":
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if params.get("name") != "echo":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "unknown tool"},
            }
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "content": [{"type": "text", "text": f"echo:{arguments.get('text', '')}"}]
            },
        }
    if method == "notifications/initialized":
        return None
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": "Method not found"},
    }


def _handler_class(state: MockState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _read_json(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                loaded = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return None
            return loaded if isinstance(loaded, dict) else None

        def _send_empty(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_json(self, status: int, payload: dict[str, Any] | None) -> None:
            if payload is None:
                self._send_empty(202 if status == 202 else status)
                return
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_sse(self, status: int, payload: dict[str, Any]) -> None:
            text = (
                "event: message\ndata: "
                + json.dumps(payload, ensure_ascii=False)
                + "\n\n"
            )
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _record_payload(
            self, server: str, transport: str, payload: dict[str, Any], response_mode: str
        ) -> None:
            method = str(payload.get("method") or "")
            params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
            state.record(
                MockCall(
                    server=server,
                    transport=transport,
                    method=method,
                    tool=str(params.get("name") or "") if method == "tools/call" else "",
                    arguments=(
                        params.get("arguments")
                        if method == "tools/call" and isinstance(params.get("arguments"), dict)
                        else None
                    ),
                    response_mode=response_mode,
                )
            )

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path != "/sse":
                self._send_empty(405)
                return
            session_id = secrets.token_hex(6)
            channel: queue.Queue[dict[str, Any]] = queue.Queue()
            with state.lock:
                state.sse_sessions[session_id] = channel
            # 事件流是长连接；处理完这一条后关闭连接，避免客户端断开时
            # 再次读取请求行产生 ConnectionResetError 噪声。
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            def write_chunk(text: str) -> None:
                data = text.encode("utf-8")
                self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
                self.wfile.flush()

            try:
                write_chunk(
                    f"event: endpoint\ndata: /sse/messages?session={session_id}\n\n"
                )
                while not state.stop.is_set():
                    try:
                        payload = channel.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    write_chunk(
                        "event: message\ndata: "
                        + json.dumps(payload, ensure_ascii=False)
                        + "\n\n"
                    )
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            finally:
                with state.lock:
                    state.sse_sessions.pop(session_id, None)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path
            if path == "/sse":
                # 旧 SSE 端点拒绝直接 POST：只能先 GET 事件流拿消息地址。
                with state.lock:
                    state.rejected_direct_post += 1
                self._send_json(
                    405,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "直接 POST 旧 SSE 端点被拒绝"},
                    },
                )
                return
            payload = self._read_json()
            if payload is None:
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "invalid json"},
                    },
                )
                return
            if path == "/sse/messages":
                session_id = (parse_qs(parsed.query).get("session") or [""])[0]
                with state.lock:
                    channel = state.sse_sessions.get(session_id)
                if channel is None:
                    self._send_json(
                        404,
                        {
                            "jsonrpc": "2.0",
                            "id": payload.get("id"),
                            "error": {"code": -32001, "message": "会话不存在"},
                        },
                    )
                    return
                self._record_payload("sse", "sse", payload, "old-sse")
                response = _jsonrpc_result(payload)
                if response is not None:
                    channel.put(response)
                self._send_empty(202)
                return
            if path in ("/mcp/json", "/mcp/sse", "/decoy"):
                if path == "/mcp/json":
                    server, transport, mode = "http-json", "http", "json"
                elif path == "/mcp/sse":
                    server, transport, mode = "http-sse", "http", "sse-response"
                else:
                    server, transport, mode = "decoy", "http", "json"
                self._record_payload(server, transport, payload, mode)
                response = _jsonrpc_result(payload)
                if response is None:
                    self._send_empty(202)
                elif mode == "sse-response":
                    self._send_sse(200, response)
                else:
                    self._send_json(200, response)
                return
            self._send_empty(404)

    return Handler


class MockServers:
    """启动/停止回环模拟服务。"""

    def __init__(self) -> None:
        self.state = MockState()
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self) -> "MockServers":
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), _handler_class(self.state)
        )
        self.httpd.daemon_threads = True
        host, port = self.httpd.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.state.stop.set()
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.thread is not None:
            self.thread.join(timeout=3)


def _coda_commit() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return (out.stdout or "").strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _runtime_facts() -> dict[str, str]:
    return {
        "os": platform.platform(),
        "system": platform.system(),
        "python": platform.python_version(),
        "coda_commit": _coda_commit(),
    }


def _stdio_log_entries(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


async def _run_local_checks(
    servers: MockServers, workdir: Path, timeout: float
) -> list[dict[str, Any]]:
    from app.agents import AgentContext, get_agent
    from app.agents.builtin.harness_mcp import (
        HttpConnection,
        SseConnection,
        StdioConnection,
    )
    from app.agents.mcp import McpServerSpec

    stdio_log = workdir / "stdio-calls.jsonl"
    specs: list[tuple[str, str, McpServerSpec, type]] = [
        (
            "stdio",
            "stdio",
            McpServerSpec(
                name="stdio echo",
                slug="stdio-echo",
                transport="stdio",
                command=sys.executable,
                args=[str(ECHO_SCRIPT), "--log", str(stdio_log)],
            ),
            StdioConnection,
        ),
        (
            "http-json",
            "http",
            McpServerSpec(
                name="http json echo",
                slug="http-json",
                transport="http",
                url=f"{servers.base_url}/mcp/json",
            ),
            HttpConnection,
        ),
        (
            "http-sse",
            "http",
            McpServerSpec(
                name="http sse echo",
                slug="http-sse",
                transport="http",
                url=f"{servers.base_url}/mcp/sse",
            ),
            HttpConnection,
        ),
        (
            "sse",
            "sse",
            McpServerSpec(
                name="old sse echo",
                slug="old-sse",
                transport="sse",
                url=f"{servers.base_url}/sse",
            ),
            SseConnection,
        ),
    ]
    checks: list[dict[str, Any]] = []
    manifest_definition = get_agent("openai-harness")
    for label, transport, spec, connection_class in specs:
        echo_text = f"verify-{label}-{secrets.token_hex(4)}"
        home = workdir / f"home-{label}"
        workspace = workdir / f"workspace-{label}"
        home.mkdir(parents=True, exist_ok=True)
        workspace.mkdir(parents=True, exist_ok=True)
        ctx = AgentContext(
            agent_id=f"verify-{label}",
            agent_name="传输验证",
            workspace_dir=str(workspace),
            home_dir=str(home),
            mcp_servers=[spec],
        )
        mount = manifest_definition.mcp_mount(ctx)
        config_names = sorted((mount.mounted_names or {}).keys()) if mount else []
        connection = connection_class(spec, ctx)
        result: dict[str, Any] = {
            "mode": "local-client",
            "service": label,
            "transport": transport,
            "protocol": PROTOCOL_VERSION,
            "auth": "none",
            "config": {"mounted_names": config_names, "ok": spec.slug in config_names},
            "cli_version": None,
            "handshake": False,
            "tools_count": 0,
            "call_echo": None,
            "residual": None,
            "server_methods": [],
            "passed": False,
            "unexecuted_reason": None,
        }
        try:
            await connection.connect(timeout)
            result["handshake"] = True
            tools = await connection.list_tools(timeout)
            result["tools_count"] = len(tools)
            call = await connection.call_tool("echo", {"text": echo_text}, timeout)
            result["call_echo"] = call.text
        except Exception as exc:  # noqa: BLE001 - 结果里记录失败原因
            result["error"] = str(exc)
        finally:
            await connection.close()
        if label == "stdio":
            proc = getattr(connection, "proc", None)
            residual = 0 if proc is None or proc.returncode is not None else 1
            methods = [
                {
                    "method": entry.get("method"),
                    "tool": entry.get("tool") or "",
                    "arguments": entry.get("arguments"),
                }
                for entry in _stdio_log_entries(stdio_log)
                if entry.get("server") == "stdio"
            ]
        else:
            client = getattr(connection, "_client", None)
            residual = 0 if client is None or getattr(client, "is_closed", True) else 1
            methods = [
                {
                    "method": entry.method,
                    "tool": entry.tool,
                    "arguments": entry.arguments,
                }
                for entry in servers.state.snapshot()
                if entry.server == label
            ]
        result["residual"] = residual
        result["server_methods"] = [item["method"] for item in methods]
        method_set = set(result["server_methods"])
        expected_methods = {
            "initialize",
            "notifications/initialized",
            "tools/list",
            "tools/call",
        }
        call_params = [
            item["arguments"]
            for item in methods
            if item["method"] == "tools/call" and item.get("tool") == "echo"
        ]
        result["passed"] = bool(
            result["handshake"]
            and result["tools_count"] == 1
            and result["call_echo"] == f"echo:{echo_text}"
            and result["residual"] == 0
            and result["config"]["ok"]
            and expected_methods.issubset(method_set)
            and {"text": echo_text} in call_params
        )
        checks.append(result)
    return checks


def _isolated_env(root: Path) -> dict[str, str]:
    home = root / "home"
    for path in (
        home,
        root / "xdg-config",
        root / "xdg-data",
        root / "xdg-cache",
        root / "codex",
        root / "claude",
        root / "codebuddy",
        root / "dsh",
        root / "qwen",
        root / "hermes",
        root / "openclaw",
        root / "pi",
    ):
        path.mkdir(parents=True, exist_ok=True)
    keep = {
        "PATH",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "SYSTEMROOT",
        "COMSPEC",
        "PATHEXT",
        "USERPROFILE",
    }
    env = {key: value for key, value in os.environ.items() if key in keep}
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(root / "xdg-config"),
            "XDG_DATA_HOME": str(root / "xdg-data"),
            "XDG_CACHE_HOME": str(root / "xdg-cache"),
            "CODEX_HOME": str(root / "codex"),
            "CLAUDE_CONFIG_DIR": str(root / "claude"),
            "CODEBUDDY_CONFIG_DIR": str(root / "codebuddy"),
            "DSH_HOME": str(root / "dsh"),
            "QWEN_HOME": str(root / "qwen"),
            "HERMES_HOME": str(root / "hermes"),
            "OPENCLAW_HOME": str(root / "openclaw"),
            "PI_CODING_AGENT_DIR": str(root / "pi"),
        }
    )
    return env


def _run_kernel_checks(
    servers: MockServers,
    workdir: Path,
    kernels: list[str],
    *,
    timeout: float,
    kernel_bin: str = "",
) -> list[dict[str, Any]]:
    from app.agents import AgentContext, get_agent
    from app.agents.mcp import McpServerSpec

    checks: list[dict[str, Any]] = []
    for kernel_id in kernels:
        result: dict[str, Any] = {
            "mode": "kernel",
            "kernel": kernel_id,
            "service": "stdio/http/http-sse/sse",
            "transport": "mixed",
            "protocol": PROTOCOL_VERSION,
            "auth": "none",
            "config": None,
            "cli_version": None,
            "handshake": None,
            "tools_count": None,
            "call_echo": None,
            "residual": None,
            "server_methods": [],
            "passed": False,
            "executed": False,
            "unexecuted_reason": None,
        }
        try:
            definition = get_agent(kernel_id)
        except KeyError:
            result["unexecuted_reason"] = "未知内核 id"
            checks.append(result)
            continue
        if not definition.capabilities.mcp:
            result["unexecuted_reason"] = "该内核未声明 MCP 能力"
            checks.append(result)
            continue
        executable = kernel_bin or getattr(definition, "executable", None) or kernel_id
        resolved = (
            executable
            if Path(executable).is_file()
            else shutil.which(str(executable))
        )
        if not resolved:
            result["unexecuted_reason"] = f"未找到 CLI 可执行文件：{executable}"
            checks.append(result)
            continue
        root = workdir / f"kernel-{kernel_id}-{secrets.token_hex(4)}"
        env = _isolated_env(root)
        workspace = root / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        try:
            version = subprocess.run(
                [resolved, "--version"],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                cwd=workspace,
                check=False,
            )
            result["cli_version"] = (
                (version.stdout or version.stderr or "").strip().splitlines()[:1] or [""]
            )[0]
        except (OSError, subprocess.SubprocessError) as exc:
            result["unexecuted_reason"] = f"无法执行 CLI --version：{exc}"
            checks.append(result)
            continue
        if version.returncode != 0:
            result["unexecuted_reason"] = f"CLI --version 返回 {version.returncode}"
            checks.append(result)
            continue
        result["executed"] = True
        # 在隔离 HOME / XDG 下生成三种传输的配置（不读取个人配置）。
        saved = {key: os.environ.get(key) for key in env}
        try:
            for key, value in env.items():
                os.environ[key] = value
            specs = [
                McpServerSpec(
                    name="stdio echo",
                    slug="stdio-echo",
                    transport="stdio",
                    command=sys.executable,
                    args=[str(ECHO_SCRIPT)],
                ),
                McpServerSpec(
                    name="http json echo",
                    slug="http-json",
                    transport="http",
                    url=f"{servers.base_url}/mcp/json",
                ),
                McpServerSpec(
                    name="old sse echo",
                    slug="old-sse",
                    transport="sse",
                    url=f"{servers.base_url}/sse",
                ),
            ]
            home = root / "agent-home"
            ctx = AgentContext(
                agent_id=kernel_id,
                agent_name=kernel_id,
                workspace_dir=str(workspace),
                home_dir=str(home),
                mcp_servers=specs,
            )
            mount = definition.mcp_mount(ctx)
            result["config"] = {
                "mounted_names": sorted((mount.mounted_names or {}).keys()) if mount else [],
                "files": list(mount.files) if mount else [],
            }
        finally:
            for key, previous in saved.items():
                if previous is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous
        # 真实 CLI 工具调用需要模型端点；仅观测配置与命令可用性，不冒称已验证。
        result["unexecuted_reason"] = (
            "已在隔离环境生成配置并执行 CLI --version；未配置测试模型端点，"
            "未触发真实对话的 tools/call，工具调用阶段未验证"
        )
        checks.append(result)
    return checks


def run_suite(
    *,
    kernels: list[str] | None = None,
    timeout: float = 10.0,
    kernel_bin: str = "",
) -> dict[str, Any]:
    workdir = Path(tempfile.mkdtemp(prefix="coda-verify-mcp-"))
    try:
        with MockServers() as servers:
            import httpx

            direct = httpx.post(
                f"{servers.base_url}/sse",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}},
                },
                timeout=timeout,
            )
            direct_status = direct.status_code
            local = asyncio.run(_run_local_checks(servers, workdir, timeout))
            kernel_checks = _run_kernel_checks(
                servers,
                workdir,
                list(kernels or []),
                timeout=timeout,
                kernel_bin=kernel_bin,
            )
            decoy_count = servers.state.count_for("decoy")
            rejected_direct = servers.state.rejected_direct_post
        report = {
            "runtime": _runtime_facts(),
            **_runtime_facts(),
            "mode": "local+kernel" if kernels else "local",
            "services": {
                "stdio": "python " + str(ECHO_SCRIPT.name),
                "http_json": f"{servers.base_url}/mcp/json",
                "http_sse": f"{servers.base_url}/mcp/sse",
                "sse": f"{servers.base_url}/sse",
                "decoy": f"{servers.base_url}/decoy",
            },
            "checks": [*local, *kernel_checks],
            "decoy_count": decoy_count,
            "old_sse_direct_post_rejected": rejected_direct,
            "old_sse_direct_post_status": direct_status,
            "all_passed": bool(
                all(item["passed"] for item in [*local, *kernel_checks])
                and decoy_count == 0
                and rejected_direct > 0
                and direct_status == 405
            ),
            "workdir": str(workdir),
        }
        return report
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _print_human(report: dict[str, Any]) -> None:
    print(f"操作系统: {report.get('os')}  Coda 提交: {report.get('coda_commit')}")
    for item in report["checks"]:
        name = item.get("kernel") or item.get("service")
        print(
            f"- [{ '通过' if item['passed'] else '未验证' }] {name} "
            f"{item.get('transport')} 握手={item.get('handshake')} "
            f"工具数={item.get('tools_count')} 回显={item.get('call_echo')} "
            f"残留={item.get('residual')} 未执行原因={item.get('unexecuted_reason')}"
        )
    print(f"诱饵连接数={report['decoy_count']}  全部通过={report['all_passed']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    parser.add_argument(
        "--kernel",
        action="append",
        default=[],
        help="额外验证的本机 CLI 内核 id（可重复）",
    )
    parser.add_argument("--kernel-bin", default="", help="显式指定本机 CLI 路径")
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--keep-dir", action="store_true", help="保留临时目录便于排错")
    args = parser.parse_args()
    report = run_suite(
        kernels=args.kernel, timeout=args.timeout, kernel_bin=args.kernel_bin
    )
    if not args.keep_dir:
        shutil.rmtree(report.get("workdir", ""), ignore_errors=True)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
