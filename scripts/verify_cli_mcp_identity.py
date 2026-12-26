#!/usr/bin/env python3
"""CLI 内核 MCP 独立身份（Memora）跨平台真机冒烟验证脚本。

用法（完整参数见 ``--help``）::

    backend/.venv/bin/python scripts/verify_cli_mcp_identity.py --help

**安全与隔离边界**：

* 只**读**宿主已有的内核配置（用于走内核本机默认模型 / 登录态），
  所有数据目录、工作目录与内核隔离目录都创建在 ``tempfile`` 临时目录里，
  默认结束时自动清理（``--keep-dir`` 保留便于排错），绝不修改
  ``backend/data/`` 或用户已有真实配置；
* 任何日志、stdout、stderr 与最终报告里的令牌一律脱敏；
* 模式 B 的令牌只从指定环境变量读取，**禁止**命令行明文令牌参数
  （避免进入 shell 历史与进程列表）。

**两种验证模式**：

* **模式 A（默认）**：脚本内置本地回环 Streamable HTTP MCP 桩
  ``http://127.0.0.1:<随机端口>/mcp/agent``，生成本轮一次性随机令牌，
  实现 ``initialize`` / ``notifications/initialized`` / ``tools/list`` /
  ``tools/call``（提供 ``smoke_ping`` 工具），逐请求校验 ``Authorization``
  头并记录脱敏诊断状态（OK / UNEXPANDED_PLACEHOLDER / DOUBLE_BEARER /
  MISSING_AUTH / MISMATCH）。经真实 ``prepare_skill_home`` → ``prepare_mcp_home``
  （受限准备路径）物化、``stream_cli_run`` 启动真实 CLI 二进制，要求模型调用
  ``smoke_ping``；
* **模式 B（``--memora-url`` + ``--memora-token-env``）**：对接真实 Memora，
  令牌只从指定环境变量读取，跑一轮要求调用只读 ``list_projects`` 的提示词，
  验证事件流里出现真实的 Memora 工具调用与成功返回。

每个内核都验证：绑定物化零明文 → 真实 CLI 进程启动 → MCP 鉴权头精确匹配且
工具调用成功 → 运行结束后扫描整个临时目录 0 命中明文令牌 → 老对话残留文件
覆盖不报 409 → 取消分配后复测不挂 Memora；结束时打印结构化 Markdown 汇总表。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"

#: 默认验证的四个已开放 CLI 内核。
DEFAULT_KERNELS = ("claude-code", "codex", "deepseek-harness", "codebuddy-cli")

#: 本地桩 MCP 路径与冒烟工具约定。
MCP_PATH = "/mcp/agent"
SMOKE_PING_TOOL = "smoke_ping"
SMOKE_PING_TEXT = "CODA_SMOKE_PING_OK"

#: 鉴权头脱敏诊断状态的中文说明（只用于报告，不打印任何头原值）。
_AUTH_HINTS = {
    "OK": "精确匹配 Bearer 令牌",
    "UNEXPANDED_PLACEHOLDER": "CLI 未展开环境变量占位符（含 ${ 或 process.env）",
    "DOUBLE_BEARER": "出现重复的 Bearer 前缀（Bearer Bearer …）",
    "MISSING_AUTH": "请求缺少 Authorization 头",
    "MISMATCH": "Authorization 值与预期令牌不一致",
}


# --- 脱敏 ---------------------------------------------------------------------------------------


def _scrub(text: str | None, secrets: list[str]) -> str:
    """把文本里出现的任何敏感值（含 ``Bearer <token>`` 写法）替换成 ``***``。"""
    out = str(text or "")
    for secret in secrets:
        if not secret:
            continue
        for variant in (f"Bearer {secret}", secret):
            if variant:
                out = out.replace(variant, "***")
    return out


def _sensitive_values(args: argparse.Namespace, token: str) -> list[str]:
    """本轮需要脱敏的全部值：MCP 令牌 + 可选的模型网关 API 密钥。"""
    values = [token]
    if args.api_key_env:
        api_key = (os.environ.get(args.api_key_env) or "").strip()
        if api_key:
            values.append(api_key)
    return [item for item in values if item]


# --- 本地回环 MCP 桩（Streamable HTTP，标准库实现） -------------------------------------------


def _classify_auth(header: str | None, token: str) -> str:
    """把请求头归到五种脱敏诊断状态之一（绝不记录 / 打印原值）。"""
    if not header:
        return "MISSING_AUTH"
    if header == f"Bearer {token}":
        return "OK"
    if "${" in header or "process.env" in header:
        return "UNEXPANDED_PLACEHOLDER"
    if header.startswith("Bearer Bearer"):
        return "DOUBLE_BEARER"
    return "MISMATCH"


@dataclass
class _StubRequest:
    """一条到达本地桩的请求（只存脱敏诊断，不存头原值）。"""

    http_method: str
    rpc_method: str = ""
    auth_status: str = "MISSING_AUTH"
    tool: str = ""
    success: bool = False


class _StubState:
    """本地桩的线程安全记录器。"""

    def __init__(self, token: str) -> None:
        self.token = token
        self.lock = threading.Lock()
        self.requests: list[_StubRequest] = []

    def record(self, item: _StubRequest) -> None:
        with self.lock:
            self.requests.append(item)

    def snapshot(self) -> list[_StubRequest]:
        with self.lock:
            return list(self.requests)

    def count_tool_calls(self, tool: str) -> int:
        return sum(
            1
            for item in self.snapshot()
            if item.rpc_method == "tools/call" and item.tool == tool and item.success
        )


class _StubHandler(BaseHTTPRequestHandler):
    """最小 Streamable HTTP MCP 服务端：只做 initialize / tools/list / tools/call。"""

    protocol_version = "HTTP/1.1"
    state: _StubState

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 基类签名
        # 静默默认访问日志，避免把任何头 / 路径写进输出。
        return

    def _read_payload(self) -> dict[str, Any] | None:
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

    def _auth_status(self) -> str:
        return _classify_auth(self.headers.get("Authorization"), self.state.token)

    def _send_json(self, status: int, payload: dict[str, Any] | None) -> None:
        body = b""
        content_type = ""
        if payload is not None:
            accept = self.headers.get("Accept") or ""
            wants_sse = (
                "text/event-stream" in accept
                and "application/json" not in accept
                and "*/*" not in accept
            )
            if wants_sse:
                content_type = "text/event-stream; charset=utf-8"
                body = (
                    "event: message\ndata: "
                    + json.dumps(payload, ensure_ascii=False)
                    + "\n\n"
                ).encode("utf-8")
            else:
                content_type = "application/json; charset=utf-8"
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        auth_status = self._auth_status()
        payload = self._read_payload()
        if payload is None:
            self.state.record(_StubRequest("POST", auth_status=auth_status))
            self._send_json(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "invalid json"},
                },
            )
            return
        rpc_method = str(payload.get("method") or "")
        request_id = payload.get("id")
        if self.path.rstrip("/") != MCP_PATH:
            self.state.record(
                _StubRequest("POST", rpc_method=rpc_method, auth_status=auth_status)
            )
            self._send_json(
                404,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": "not found"},
                },
            )
            return
        if auth_status != "OK":
            self.state.record(
                _StubRequest("POST", rpc_method=rpc_method, auth_status=auth_status)
            )
            self._send_json(
                401,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32001, "message": "unauthorized"},
                },
            )
            return

        if "id" not in payload:
            # MCP Streamable HTTP：**所有**没有 id 的 JSON-RPC 通知都回 202 空响应体
            # （不只 notifications/initialized，还有 cancelled / progress 等）。
            self.state.record(
                _StubRequest("POST", rpc_method=rpc_method, auth_status=auth_status, success=True)
            )
            self._send_json(202, None)
            return
        if rpc_method == "initialize":
            params = payload.get("params") or {}
            protocol = (
                str(params.get("protocolVersion") or "2024-11-05")
                if isinstance(params, dict)
                else "2024-11-05"
            )
            self.state.record(
                _StubRequest("POST", rpc_method=rpc_method, auth_status=auth_status, success=True)
            )
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": protocol,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "coda-smoke-stub", "version": "0.1.0"},
                    },
                },
            )
            return
        if rpc_method == "ping":
            self.state.record(
                _StubRequest("POST", rpc_method=rpc_method, auth_status=auth_status, success=True)
            )
            self._send_json(200, {"jsonrpc": "2.0", "id": request_id, "result": {}})
            return
        if rpc_method == "tools/list":
            self.state.record(
                _StubRequest("POST", rpc_method=rpc_method, auth_status=auth_status, success=True)
            )
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "tools": [
                            {
                                "name": SMOKE_PING_TOOL,
                                "description": "本地冒烟测试工具：返回固定确认文本",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {},
                                },
                            }
                        ]
                    },
                },
            )
            return
        if rpc_method == "tools/call":
            params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
            tool_name = str(params.get("name") or "")
            ok = tool_name == SMOKE_PING_TOOL
            self.state.record(
                _StubRequest(
                    "POST",
                    rpc_method=rpc_method,
                    auth_status=auth_status,
                    tool=tool_name,
                    success=ok,
                )
            )
            if ok:
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "content": [{"type": "text", "text": SMOKE_PING_TEXT}],
                            "isError": False,
                        },
                    },
                )
            else:
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "content": [{"type": "text", "text": f"未知工具：{tool_name}"}],
                            "isError": True,
                        },
                    },
                )
            return
        self.state.record(
            _StubRequest("POST", rpc_method=rpc_method, auth_status=auth_status)
        )
        self._send_json(
            200,
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"unsupported method: {rpc_method}"},
            },
        )

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        if self.path.rstrip("/") != MCP_PATH:
            # 路径探测（例如 /.well-known/*）不属于 MCP 调用：直接 404 且**不记录**，
            # 避免污染鉴权头诊断结果。
            self._send_json(404, {"error": {"message": "not found"}})
            return
        auth_status = self._auth_status()
        self.state.record(_StubRequest("GET", auth_status=auth_status))
        if auth_status != "OK":
            self._send_json(401, {"error": {"message": "unauthorized"}})
            return
        # 无状态服务不提供 GET SSE 流。
        self.send_response(405)
        self.send_header("Allow", "POST")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_DELETE(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        if self.path.rstrip("/") != MCP_PATH:
            # 同 do_GET：非 MCP 路径的探测不记录、不参与鉴权诊断。
            self._send_json(404, {"error": {"message": "not found"}})
            return
        auth_status = self._auth_status()
        self.state.record(_StubRequest("DELETE", auth_status=auth_status))
        if auth_status != "OK":
            self._send_json(401, {"error": {"message": "unauthorized"}})
            return
        self.send_response(405)
        self.send_header("Allow", "POST")
        self.send_header("Content-Length", "0")
        self.end_headers()


class McpStubServer:
    """本地回环 Streamable HTTP MCP 桩（随机端口，后台线程）。"""

    def __init__(self, token: str) -> None:
        self.state = _StubState(token)
        handler = type(
            "_BoundStubHandler",
            (_StubHandler,),
            {"state": self.state},
        )
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="coda-smoke-mcp", daemon=True
        )

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}{MCP_PATH}"

    def start(self) -> None:
        self._thread.start()

    def snapshot(self) -> list[_StubRequest]:
        return self.state.snapshot()

    def count_tool_calls(self, tool: str) -> int:
        return self.state.count_tool_calls(tool)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


# --- 结果与工具函数 ----------------------------------------------------------------------------


@dataclass
class KernelResult:
    """单个内核的冒烟结果（汇总表的一行）。"""

    kernel: str
    version: str = "-"
    materialize_ok: str = "-"
    auth_ok: str = "-"
    tool_ok: str = "-"
    residual_ok: str = "-"
    plaintext_ok: str = "-"
    unbind_ok: str = "-"
    status: str = "跳过"
    reason: str = ""


def _fail(result: KernelResult, reason: str, sensitive: list[str]) -> KernelResult:
    """记录失败：诊断原因一律先脱敏再落盘 / 打印。"""
    result.status = "失败"
    result.reason = _scrub(reason, sensitive)
    print(f"[{result.kernel}] 失败：{result.reason}")
    return result


def _probe_version(binary: str, sensitive: list[str]) -> str:
    """探测真实 CLI 版本号（复用运行层的跨平台启动形态）。"""
    from app.runtime.runner import _spawn_argv

    try:
        proc = subprocess.run(
            _spawn_argv([binary, "--version"]),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return "-"
    raw = (proc.stdout or proc.stderr or "").strip()
    line = raw.splitlines()[0].strip() if raw else "-"
    return _scrub(line[:120], sensitive) or "-"


def _config_rel(definition: Any, ctx: Any) -> str:
    """取该内核物化的 MCP 配置相对路径（由适配器自己声明，不硬编码文件名）。"""
    from app.agents.base import AgentContext

    probe = AgentContext(
        agent_id=ctx.agent_id,
        agent_name=ctx.agent_name,
        workspace_dir=ctx.workspace_dir,
    )
    mount = definition.mcp_mount(probe)
    if mount is None or not mount.files:
        raise RuntimeError("内核没有可物化的 MCP 配置文件")
    return next(iter(mount.files))


def _write_residual(ctx: Any, config_rel: str) -> None:
    """模拟老对话残留：在隔离目录写一份旧版本落盘的 MCP 配置。"""
    home = Path(ctx.home_dir or "")
    if not home:
        raise RuntimeError("隔离目录尚未建立，无法写入老对话残留")
    target = home / config_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        '旧版本残留：{"mcpServers": {"stale": {"command": "echo"}}}\n',
        encoding="utf-8",
    )


def _config_has_server(kernel: str, content: str, slug: str) -> bool:
    """按内核自己的配置形状判断是否还挂着指定 slug 的服务器。"""
    if not content:
        return False
    if kernel in ("claude-code", "codebuddy-cli"):
        try:
            data = json.loads(content)
        except ValueError:
            return slug in content
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        return isinstance(servers, dict) and slug in servers
    if kernel == "codex":
        try:
            import tomllib
        except ImportError:
            # 旧版 Python（<3.11）跑 --help 或排查时退化到行级检查。
            return f'[mcp_servers."{slug}"]' in content
        try:
            data = tomllib.loads(content)
        except ValueError:
            return slug in content
        servers = data.get("mcp_servers") if isinstance(data, dict) else None
        return isinstance(servers, dict) and slug in servers
    # DeepSeek Harness：带 ``!!js`` 标签的 YAML 只做行级检查，不裸跑 safe_load。
    return f'serverName: "{slug}"' in content


def _find_plaintext(root: Path, token: str) -> list[str]:
    """扫描整个临时目录，返回含明文令牌的文件路径（绝不返回令牌本身）。"""
    if not token:
        return []
    needle = token.encode("utf-8")
    hits: list[str] = []
    for path in root.rglob("*"):
        try:
            if path.is_file() and needle in path.read_bytes():
                hits.append(str(path))
        except OSError:
            continue
    return hits


def _event_type(event: Any) -> str:
    value = getattr(event, "type", "")
    return str(getattr(value, "value", value))


def _finished_status(events: list[Any]) -> str:
    for event in events:
        if _event_type(event) == "run.finished":
            return str((event.payload or {}).get("status") or "")
    return ""


def _error_texts(events: list[Any]) -> list[str]:
    return [str(event.text or "") for event in events if _event_type(event) == "error"]


def _tool_call_names(events: list[Any]) -> list[str]:
    return [
        str(event.name or "")
        for event in events
        if _event_type(event) == "tool.call"
    ]


def _tool_results(events: list[Any]) -> list[tuple[str, bool]]:
    results: list[tuple[str, bool]] = []
    for event in events:
        if _event_type(event) != "tool.result":
            continue
        payload = event.payload or {}
        results.append((str(payload.get("output") or ""), bool(payload.get("is_error"))))
    return results


def _auth_summary(statuses: list[str]) -> str:
    return "、".join(f"{status}（{_AUTH_HINTS.get(status, '未知状态')}）" for status in statuses)


def _bound_prompt(mode: str) -> str:
    if mode == "A":
        return (
            f"请调用 MCP 服务器 memora 提供的 {SMOKE_PING_TOOL} 工具"
            f"（工具名通常形如 mcp__memora__{SMOKE_PING_TOOL}），"
            f"并把工具返回的确认文本原样回复。不要调用其它工具。"
        )
    return (
        "请调用 MCP 服务器 memora 提供的 list_projects 工具（只读列出我的项目），"
        "并把结果原样回复；不要创建、修改或删除任何内容。"
    )


def _unbound_prompt() -> str:
    return "请只回复：CODA_UNBOUND_OK，不要调用任何工具。"


def _build_ctx(
    definition: Any,
    profile_id: str,
    workspace: Path,
    prompt: str,
    args: argparse.Namespace,
) -> Any:
    """构造一次运行上下文（模型网关可选；默认走内核本机配置）。"""
    from app.agents.base import AgentContext

    options: dict[str, Any] = {}
    if args.permission_mode:
        options["permission_mode"] = args.permission_mode
    elif definition.id == "claude-code":
        # Claude Code 非交互调用工具需要跳过权限检查；--permission-mode 可覆盖。
        options["permission_mode"] = "bypassPermissions"
    api_key = None
    if args.api_key_env:
        api_key = (os.environ.get(args.api_key_env) or "").strip() or None
    return AgentContext(
        agent_id=profile_id,
        agent_name=f"冒烟 {definition.id}",
        options=options,
        gateway_url=args.gateway_url,
        api_key=api_key,
        auth_style=args.auth_style,
        model=args.model,
        prompt=prompt,
        workspace_dir=str(workspace),
    )


async def _run_cli(definition: Any, ctx: Any, run_id: str, timeout: int) -> list[Any]:
    """用真实运行层启动 CLI 子进程并收集规范化事件。"""
    from app.runtime.manager import ActiveRun
    from app.runtime.runner import stream_cli_run

    run = ActiveRun(id=run_id, conversation_id=run_id, agent_name=ctx.agent_name)
    events: list[Any] = []
    async for event in stream_cli_run(definition, ctx, run, timeout_seconds=timeout):
        events.append(event)
    return events


# --- 隔离环境与数据库准备 ---------------------------------------------------------------


def _bootstrap_environment(root: Path) -> None:
    """把后端数据目录 / 数据库 / 工作目录全部指向临时目录（在导入 app 之前调用）。"""
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (root / "workspaces").mkdir(parents=True, exist_ok=True)
    os.environ["CODA_DATA_DIR"] = str(data_dir)
    os.environ["CODA_DATABASE_URL"] = (
        f"sqlite+aiosqlite:///{(data_dir / 'coda.db').as_posix()}"
    )
    os.environ["CODA_WORKSPACE_DIR"] = str(root / "workspaces")
    os.environ["CODA_AUTH_ENABLED"] = "false"


def _assert_temp_isolation(root: Path) -> None:
    """兜底断言：解析出的全部运行目录都在临时目录内，绝不碰真实数据。"""
    from app.settings import get_settings

    settings = get_settings()
    base = root.resolve()
    for label, path in (
        ("数据目录", settings.data_dir),
        ("工作目录根", settings.workspaces_root),
        ("内核隔离目录根", settings.agent_homes_root),
    ):
        resolved = Path(path).resolve()
        if resolved != base and base not in resolved.parents:
            raise RuntimeError(
                f"隔离校验失败：{label} 不在临时目录内，拒绝继续以避免改动真实数据"
            )


async def _create_service_and_identity(
    service_url: str,
    token: str,
    mode: str,
) -> tuple[str, str]:
    """在临时库里建**一次**「独立身份服务 + 身份」，返回 ``(服务 id, 身份 id)``。

    同一轮冒烟里所有内核共用这一份服务与身份：数据库的
    ``uq_mcp_verified_subject`` 要求「同一服务实例上同一主体只能有一个身份」，
    逐内核各建一次会在第二个内核上被 409 拒绝。模式 A 用固定的合成主体
    （本地桩不校验主体归属），模式 B 走真实 Memora 核验器。
    """
    from datetime import datetime, timezone

    from app.db import SessionLocal
    from app.models import McpServer
    from app.runtime import mcp_identities as identities_mod
    from app.runtime.mcp_identities import IdentityProject, IdentityProof

    service_id = f"smoke-mcp-{os.urandom(4).hex()}"
    schema: dict[str, Any] = {"kind": "http_bearer"}
    if mode == "B":
        schema["verification"] = "memora_projects"

    async with SessionLocal() as session:
        session.add(
            McpServer(
                id=service_id,
                name="Memora 冒烟",
                slug="memora",
                description="verify_cli_mcp_identity 临时服务（仅存在于临时目录）",
                source_kind="manual",
                transport="http",
                url=service_url,
                auth_mode="identity",
                auth_schema=schema,
                binding_policy="reusable",
                endpoint_revision=1,
                enabled=True,
                available=True,
                owner_id=None,
            )
        )
        await session.commit()

        if mode == "B":
            server_row = await session.get(McpServer, service_id)
            verifier = identities_mod.verifier_for(server_row)
        else:
            # 模式 A：本地桩不关心主体，固定一台合成主体即可（只建一次，不撞唯一索引）。
            smoke_subject = "smoke-subject"
            smoke_project = "smoke-project"

            async def verifier(
                *,
                endpoint: str,
                secret: str,
                instance_key: str,
                endpoint_revision: int,
            ) -> IdentityProof:
                return IdentityProof(
                    instance_key=instance_key,
                    subject_key=smoke_subject,
                    endpoint_revision=endpoint_revision,
                    verified_at=datetime.now(timezone.utc),
                    projects=(
                        IdentityProject(
                            id=smoke_project,
                            name="冒烟项目",
                            visibility="agent_private",
                            access="read",
                        ),
                    ),
                )

        identity = await identities_mod.create_identity(
            session,
            owner_id=None,
            server_id=service_id,
            expected_endpoint_revision=1,
            name="冒烟身份",
            label="冒烟令牌",
            token=token,
            verifier=verifier,
        )
        await session.commit()
        identity_id = identity.id
    return service_id, identity_id


async def _create_profile_binding(
    type_id: str, service_id: str, identity_id: str
) -> str:
    """为单个内核建临时智能体并绑定那份**共用**身份，返回智能体 id。

    只创建这一个内核自己的行：某个内核失败（例如 CLI 未安装）不影响其它内核。
    """
    from app.db import SessionLocal
    from app.models import AgentMcpServer, AgentProfile

    profile_id = f"smoke-profile-{type_id}-{os.urandom(4).hex()}"
    async with SessionLocal() as session:
        session.add(
            AgentProfile(
                id=profile_id,
                name=f"冒烟智能体（{type_id}）",
                type_id=type_id,
                owner_id=None,
            )
        )
        await session.commit()
    async with SessionLocal() as session:
        session.add(
            AgentMcpServer(
                agent_profile_id=profile_id,
                mcp_server_id=service_id,
                position=0,
                identity_id=identity_id,
                exclusive=False,
            )
        )
        await session.commit()
    return profile_id


# --- 单内核验证主流程 -------------------------------------------------------------------------


async def _verify_kernel(
    kernel: str,
    *,
    args: argparse.Namespace,
    root: Path,
    mode: str,
    token: str,
    service_id: str,
    identity_id: str,
    stub: McpStubServer | None,
) -> KernelResult:
    """对单个内核跑完整链路并返回结构化结果。"""
    from app.agents import get_agent
    from app.db import SessionLocal
    from app.models import AgentMcpServer, AgentProfile
    from app.runtime import mcp as mcp_service
    from app.runtime import mcp_execution, mcp_secrets
    from app.runtime import skills as skills_service
    from app.runtime.mcp_common import McpError
    from sqlmodel import select

    sensitive = _sensitive_values(args, token)
    result = KernelResult(kernel=kernel)
    try:
        definition = get_agent(kernel)
    except KeyError:
        return _fail(result, "未知的内核标识", sensitive)

    binary = shutil.which(definition.executable or kernel)
    if not binary:
        result.status = "跳过"
        result.reason = "未安装（PATH 中找不到可执行文件）"
        print(f"[{kernel}] 跳过：未安装（PATH 中找不到 {definition.executable or kernel}）")
        return result
    result.version = _probe_version(binary, sensitive)
    print(f"[{kernel}] 已检测到 CLI，版本 {result.version}")

    try:
        profile_id = await _create_profile_binding(kernel, service_id, identity_id)
    except Exception as exc:  # noqa: BLE001 - 单内核失败不影响其它内核
        return _fail(result, f"创建身份绑定失败：{type(exc).__name__}: {exc}", sensitive)

    # --- 运行 1：受限准备 + 老对话残留覆盖 + 物化零明文 ---
    workspace1 = root / "workspaces" / f"{kernel}-run1"
    workspace1.mkdir(parents=True, exist_ok=True)
    scope1 = mcp_execution.build_scope(
        owner_id=None,
        profile_id=profile_id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    scope_id1 = f"smoke-{kernel}-1-{os.urandom(4).hex()}"
    ctx1 = _build_ctx(definition, profile_id, workspace1, _bound_prompt(mode), args)
    try:
        config_rel = _config_rel(definition, ctx1)
    except Exception as exc:  # noqa: BLE001
        return _fail(result, f"读取内核 MCP 配置形状失败：{type(exc).__name__}: {exc}", sensitive)

    try:
        async with SessionLocal() as session:
            profile_row = await session.get(AgentProfile, profile_id)
            if profile_row is None:
                raise RuntimeError("临时库里的智能体行丢失")
            selections = await mcp_execution.resolve_bindings(session, scope1, profile_row)
            if not selections:
                raise RuntimeError("真实选择路径没有解析出独立身份连接")
            # 生产顺序：先物化技能 / 携带本机配置，再物化 MCP。
            await skills_service.prepare_skill_home(
                session, definition, profile_row, None, ctx1, scope_id=scope_id1
            )
            _write_residual(ctx1, config_rel)
            await mcp_service.prepare_mcp_home(
                session,
                definition,
                profile_row,
                None,
                ctx1,
                scope_id=scope_id1,
                scope=scope1,
                selections=selections,
                cleanup=mcp_secrets.CleanupRecord(execution_id=scope1.execution_id),
            )
    except McpError as exc:
        result.residual_ok = "✗"
        result.materialize_ok = "✗"
        return _fail(
            result,
            f"物化 / 老对话残留覆盖失败（HTTP {exc.status_code}）：{exc}",
            sensitive,
        )
    except Exception as exc:  # noqa: BLE001
        result.residual_ok = "✗"
        result.materialize_ok = "✗"
        return _fail(result, f"物化失败：{type(exc).__name__}: {exc}", sensitive)

    result.residual_ok = "✓"
    home1 = Path(ctx1.home_dir or "")
    config_path1 = home1 / config_rel
    materialized = config_path1.read_text(encoding="utf-8") if config_path1.is_file() else ""
    if token in materialized or _find_plaintext(home1, token):
        result.materialize_ok = "✗"
        return _fail(result, "绑定物化产物里出现了明文令牌", sensitive)
    result.materialize_ok = "✓"
    print(f"[{kernel}] 物化完成：落盘零明文 ✓；老对话残留已覆盖 ✓")

    # --- 启动真实 CLI，要求调用 MCP 工具 ---
    stub_before_run1 = len(stub.snapshot()) if stub is not None else 0
    try:
        events1 = await _run_cli(definition, ctx1, f"smoke-{kernel}-1", args.timeout)
    except Exception as exc:  # noqa: BLE001
        return _fail(result, f"启动真实 CLI 失败：{type(exc).__name__}: {exc}", sensitive)

    if mode == "A" and stub is not None:
        # 只统计本内核这一轮的请求（本地桩可能被前面内核用过）。
        requests = stub.snapshot()[stub_before_run1:]
        statuses = sorted({item.auth_status for item in requests})
        if not requests:
            result.auth_ok = "✗"
            return _fail(
                result,
                "本地 MCP 桩没有收到任何请求（CLI 未连接到 MCP 服务器）",
                sensitive,
            )
        if statuses != ["OK"]:
            result.auth_ok = "✗"
            return _fail(
                result,
                "MCP 鉴权头诊断异常：" + _auth_summary(statuses),
                sensitive,
            )
        result.auth_ok = "OK"

    finished1 = _finished_status(events1)
    errors1 = _error_texts(events1)
    if finished1 != "ok" or errors1:
        reason = errors1[0] if errors1 else f"运行结束状态 {finished1}"
        return _fail(result, f"第 1 轮运行失败：{reason[:300]}", sensitive)

    if mode == "A" and stub is not None:
        calls = sum(
            1
            for item in stub.snapshot()[stub_before_run1:]
            if item.rpc_method == "tools/call"
            and item.tool == SMOKE_PING_TOOL
            and item.success
        )
        event_calls = [name for name in _tool_call_names(events1) if SMOKE_PING_TOOL in name]
        ok_results = [
            output
            for output, is_error in _tool_results(events1)
            if not is_error and SMOKE_PING_TEXT in output
        ]
        if calls < 1 or not event_calls or not ok_results:
            result.tool_ok = "✗"
            return _fail(
                result,
                f"未完成 {SMOKE_PING_TOOL} 调用（桩成功次数 {calls}，事件调用 {len(event_calls)}）",
                sensitive,
            )
        result.tool_ok = "✓"
    else:
        event_calls = [name for name in _tool_call_names(events1) if "list_projects" in name]
        ok_results = [
            output
            for output, is_error in _tool_results(events1)
            if not is_error and output.strip()
        ]
        if not event_calls or not ok_results:
            result.tool_ok = "✗"
            return _fail(
                result,
                "事件流里没有看到 list_projects 工具调用与成功返回",
                sensitive,
            )
        result.auth_ok = "✓（真实 Memora）"
        result.tool_ok = "✓"

    hits = _find_plaintext(root, token)
    if hits:
        result.plaintext_ok = "✗"
        names = "、".join(str(Path(item).relative_to(root)) for item in hits[:3])
        return _fail(result, f"运行结束后临时目录命中明文令牌：{names}", sensitive)
    result.plaintext_ok = "✓"

    # --- 取消分配后复测：不再挂载 Memora ---
    try:
        async with SessionLocal() as session:
            link = (
                await session.execute(
                    select(AgentMcpServer).where(
                        AgentMcpServer.agent_profile_id == profile_id
                    )
                )
            ).scalars().first()
            if link is not None:
                await session.delete(link)
                await session.commit()
    except Exception as exc:  # noqa: BLE001
        result.unbind_ok = "✗"
        return _fail(result, f"解除绑定失败：{type(exc).__name__}: {exc}", sensitive)

    workspace2 = root / "workspaces" / f"{kernel}-run2"
    workspace2.mkdir(parents=True, exist_ok=True)
    scope2 = mcp_execution.build_scope(
        owner_id=None,
        profile_id=profile_id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    ctx2 = _build_ctx(definition, profile_id, workspace2, _unbound_prompt(), args)
    try:
        async with SessionLocal() as session:
            profile_row = await session.get(AgentProfile, profile_id)
            if profile_row is None:
                raise RuntimeError("临时库里的智能体行丢失")
            selections2 = await mcp_execution.resolve_bindings(session, scope2, profile_row)
            if selections2:
                raise RuntimeError("解除绑定后仍解析出 MCP 选择")
            await skills_service.prepare_skill_home(
                session, definition, profile_row, None, ctx2, scope_id=scope_id1
            )
            await mcp_service.prepare_mcp_home(
                session,
                definition,
                profile_row,
                None,
                ctx2,
                scope_id=scope_id1,
                scope=scope2,
                selections=[],
                cleanup=mcp_secrets.CleanupRecord(execution_id=scope2.execution_id),
            )
    except Exception as exc:  # noqa: BLE001
        result.unbind_ok = "✗"
        return _fail(result, f"解绑后重新物化失败：{type(exc).__name__}: {exc}", sensitive)

    home2 = Path(ctx2.home_dir or ctx1.home_dir or "")
    config_path2 = home2 / config_rel
    config_after = config_path2.read_text(encoding="utf-8") if config_path2.is_file() else ""
    if _config_has_server(kernel, config_after, "memora"):
        result.unbind_ok = "✗"
        return _fail(result, "解除绑定后物化配置里仍有 memora 服务器", sensitive)

    stub_count_before = len(stub.snapshot()) if stub is not None else 0
    try:
        events2 = await _run_cli(definition, ctx2, f"smoke-{kernel}-2", args.timeout)
    except Exception as exc:  # noqa: BLE001
        result.unbind_ok = "✗"
        return _fail(result, f"解绑后复测启动失败：{type(exc).__name__}: {exc}", sensitive)

    finished2 = _finished_status(events2)
    errors2 = _error_texts(events2)
    if finished2 != "ok" or errors2:
        result.unbind_ok = "✗"
        reason = errors2[0] if errors2 else f"运行结束状态 {finished2}"
        return _fail(result, f"解绑后复测运行失败：{reason[:300]}", sensitive)
    bad_calls = [
        name
        for name in _tool_call_names(events2)
        if "memora" in name.lower() or SMOKE_PING_TOOL in name or "list_projects" in name
    ]
    if bad_calls:
        result.unbind_ok = "✗"
        return _fail(
            result,
            "解绑后仍出现 Memora 工具调用：" + "、".join(bad_calls[:3]),
            sensitive,
        )
    if stub is not None and len(stub.snapshot()) != stub_count_before:
        result.unbind_ok = "✗"
        return _fail(result, "解绑后 CLI 仍向本地 MCP 桩发出了请求", sensitive)
    result.unbind_ok = "✓"

    hits2 = _find_plaintext(root, token)
    if hits2:
        result.plaintext_ok = "✗"
        names = "、".join(str(Path(item).relative_to(root)) for item in hits2[:3])
        return _fail(result, f"解绑复测后临时目录命中明文令牌：{names}", sensitive)
    result.plaintext_ok = "✓"

    result.status = "通过"
    if mode == "A" and stub is not None:
        kernel_requests = len(stub.snapshot()) - stub_before_run1
        result.reason = (
            f"模式 A：本地桩鉴权 OK，{SMOKE_PING_TOOL} 调用成功"
            f"（本轮 {kernel_requests} 次请求）"
        )
    else:
        result.reason = "模式 B：真实 Memora 的 list_projects 调用成功"
    print(f"[{kernel}] 全部断言通过 ✓")
    return result


# --- 汇总输出 -------------------------------------------------------------------------------------


def _print_summary(
    results: list[KernelResult],
    *,
    mode: str,
    root: Path,
    keep_dir: bool,
    sensitive: list[str],
) -> None:
    """打印可直接复制到实施手册的 Markdown 汇总表（所有原因已脱敏）。"""
    print("\n## 真机冒烟结果汇总\n")
    print(f"- 验证模式：{'A（本地回环 MCP 桩）' if mode == 'A' else 'B（真实 Memora）'}")
    print(f"- 主机环境：{platform.system()} {platform.machine()} / Python {platform.python_version()}")
    print(f"- 临时隔离目录：{root}（{'已保留，请自行清理' if keep_dir else '已自动清理'}）")
    print()
    print(
        "| 内核 | CLI 版本 | 物化零明文 | 鉴权头 | 工具调用 | 残留覆盖 | "
        "全盘零明文 | 解绑复测 | 状态 | 诊断/说明 |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for item in results:
        cells = [
            item.kernel,
            item.version or "-",
            item.materialize_ok,
            item.auth_ok,
            item.tool_ok,
            item.residual_ok,
            item.plaintext_ok,
            item.unbind_ok,
            item.status,
            (_scrub(item.reason, sensitive) or "-").replace("|", "\\|").replace("\n", " ")[:300],
        ]
        print("| " + " | ".join(cells) + " |")
    if keep_dir:
        print(
            "\n> 临时目录已保留供排错；其中可能含加密凭据与内核会话记录，"
            "排查完成后请手动删除。"
        )


# --- 参数解析与入口 -------------------------------------------------------------------------


def _reject_plaintext_token_args(argv: list[str]) -> None:
    """在 argparse 之前拦截明文令牌参数，避免参数错误回显把令牌写进终端。"""
    for item in argv:
        if item == "--memora-token" or item.startswith("--memora-token="):
            print(
                "错误：禁止通过命令行明文传入令牌；请改用 --memora-token-env 指定环境变量名。",
                file=sys.stderr,
            )
            raise SystemExit(2)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="verify_cli_mcp_identity.py",
        description=(
            "CLI 内核 MCP 独立身份（Memora）跨平台真机冒烟验证。\n"
            "模式 A（默认）：内置本地回环 MCP 桩，验证环境变量交付、鉴权头精确匹配与工具调用；\n"
            "模式 B：--memora-url + --memora-token-env 对接真实 Memora（令牌只从环境变量读取）。\n"
            "所有数据与隔离目录都在临时目录内，默认结束自动清理。"
        ),
        epilog=(
            "示例（macOS / Linux）：\n"
            "  backend/.venv/bin/python scripts/verify_cli_mcp_identity.py\n"
            "  backend/.venv/bin/python scripts/verify_cli_mcp_identity.py \\\n"
            "    --kernels claude-code,codex \\\n"
            "    --gateway-url https://<模型网关>/v1 --api-key-env CODA_SMOKE_API_KEY --model <模型>\n"
            "示例（模式 B，令牌只从环境变量读取）：\n"
            "  export MEMORA_SMOKE_TOKEN='<令牌>'\n"
            "  backend/.venv/bin/python scripts/verify_cli_mcp_identity.py \\\n"
            "    --memora-url https://<主机>/mcp/agent --memora-token-env MEMORA_SMOKE_TOKEN"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--kernels",
        default=",".join(DEFAULT_KERNELS),
        help=f"要验证的内核（逗号分隔，默认全部：{','.join(DEFAULT_KERNELS)}）",
    )
    parser.add_argument(
        "--gateway-url",
        default=None,
        help="模型网关地址（可选；不传则走内核本机默认配置）",
    )
    parser.add_argument(
        "--api-key-env",
        default=None,
        metavar="ENV_NAME",
        help="模型网关 API 密钥所在的环境变量名（不要把密钥写在命令行里）",
    )
    parser.add_argument(
        "--auth-style",
        default=None,
        choices=("bearer", "x-api-key"),
        help="模型网关鉴权方式（可选，仅配合 --gateway-url 使用）",
    )
    parser.add_argument("--model", default=None, help="模型名（可选）")
    parser.add_argument(
        "--permission-mode",
        default=None,
        help="覆盖内核权限模式（Claude Code 默认 bypassPermissions）",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=240,
        help="单轮运行超时秒数（默认 240）",
    )
    parser.add_argument(
        "--memora-url",
        default=None,
        help="模式 B：真实 Memora 的 MCP 地址（形如 https://<主机>/mcp/agent）",
    )
    parser.add_argument(
        "--memora-token-env",
        default=None,
        metavar="ENV_NAME",
        help="模式 B：Memora 令牌所在的环境变量名（禁止命令行明文令牌参数）",
    )
    parser.add_argument(
        "--keep-dir",
        action="store_true",
        help="保留临时隔离目录便于排错（默认结束自动清理）",
    )
    return parser.parse_args(argv)


def _resolve_kernels(raw: str) -> list[str]:
    items = [item.strip() for item in (raw or "").split(",") if item.strip()]
    return list(dict.fromkeys(items))


async def _run_all(
    args: argparse.Namespace,
    root: Path,
    mode: str,
    token: str,
    service_url: str,
) -> int:
    _bootstrap_environment(root)
    try:
        from app.db import init_db
        from app.runtime.mcp_common import normalize_endpoint
    except ImportError as exc:
        print(
            f"错误：无法导入后端依赖（{exc}；当前解释器 {sys.executable}）。"
            "请使用仓库虚拟环境的 Python 运行，例如："
            f"{REPO_ROOT / 'backend' / '.venv' / 'bin' / 'python'} "
            "scripts/verify_cli_mcp_identity.py --help",
            file=sys.stderr,
        )
        return 2

    sensitive = _sensitive_values(args, token)
    _assert_temp_isolation(root)

    stub: McpStubServer | None = None
    if mode == "A":
        stub = McpStubServer(token)
        stub.start()
        service_url = stub.url
    try:
        try:
            normalized, _ = normalize_endpoint(service_url)
        except Exception as exc:  # noqa: BLE001
            print(f"错误：MCP 服务地址不合法：{_scrub(str(exc), sensitive)}", file=sys.stderr)
            return 2
        if mode == "B" and urlsplit(normalized).path != MCP_PATH:
            print(
                "错误：Memora 的 MCP 地址路径必须是 /mcp/agent"
                "（形如 https://<主机>/mcp/agent）。",
                file=sys.stderr,
            )
            return 2
        await init_db()

        print(f"验证模式：{'A（本地回环 MCP 桩）' if mode == 'A' else 'B（真实 Memora）'}")
        print(
            f"主机环境：{platform.system()} {platform.machine()} / "
            f"Python {platform.python_version()}"
        )
        print(f"服务地址：{service_url}")
        print(f"临时隔离目录：{root}（{'保留' if args.keep_dir else '结束自动清理'}）")
        print()

        # 服务与身份只建一次（所有内核共用，避免同实例同主体撞 uq_mcp_verified_subject）；
        # 每个内核随后只创建自己的智能体与绑定。
        try:
            service_id, identity_id = await _create_service_and_identity(
                service_url, token, mode
            )
        except Exception as exc:  # noqa: BLE001 - 共享准备失败时不逐个挑内核
            detail = _scrub(f"{type(exc).__name__}: {exc}", sensitive)
            print(f"错误：创建冒烟服务 / 身份失败：{detail}", file=sys.stderr)
            results = [
                KernelResult(
                    kernel=kernel,
                    status="失败",
                    reason=f"创建冒烟服务 / 身份失败：{detail}",
                )
                for kernel in args.kernel_list
            ]
            _print_summary(
                results,
                mode=mode,
                root=root,
                keep_dir=args.keep_dir,
                sensitive=sensitive,
            )
            return 1

        results: list[KernelResult] = []
        for kernel in args.kernel_list:
            results.append(
                await _verify_kernel(
                    kernel,
                    args=args,
                    root=root,
                    mode=mode,
                    token=token,
                    service_id=service_id,
                    identity_id=identity_id,
                    stub=stub,
                )
            )
        _print_summary(
            results,
            mode=mode,
            root=root,
            keep_dir=args.keep_dir,
            sensitive=sensitive,
        )
        return 1 if any(item.status == "失败" for item in results) else 0
    finally:
        if stub is not None:
            stub.close()
        # 关闭数据库连接，保证 Windows 上临时目录能正常清理。
        try:
            from app.db import engine

            await engine.dispose()
        except Exception as exc:  # noqa: BLE001 - 收尾失败不影响冒烟结论
            print(
                f"提示：释放临时数据库连接失败（{type(exc).__name__}）",
                file=sys.stderr,
            )


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    _reject_plaintext_token_args(raw_argv)
    args = _parse_args(raw_argv)
    args.kernel_list = _resolve_kernels(args.kernels)
    if not args.kernel_list:
        print("错误：--kernels 至少要指定一个内核。", file=sys.stderr)
        return 2
    if bool(args.memora_url) != bool(args.memora_token_env):
        print(
            "错误：模式 B 需要同时提供 --memora-url 与 --memora-token-env。",
            file=sys.stderr,
        )
        return 2
    if args.api_key_env and not (os.environ.get(args.api_key_env) or "").strip():
        print(
            f"错误：环境变量 {args.api_key_env} 未设置或为空（--api-key-env 只接受环境变量名）。",
            file=sys.stderr,
        )
        return 2

    mode = "B" if args.memora_url else "A"
    if mode == "B":
        token = (os.environ.get(args.memora_token_env or "") or "").strip()
        if not token:
            print(
                f"错误：环境变量 {args.memora_token_env} 未设置或为空。",
                file=sys.stderr,
            )
            return 2
        service_url = str(args.memora_url).strip()
    else:
        token = secrets.token_urlsafe(24)
        service_url = ""

    if args.keep_dir:
        root = Path(tempfile.mkdtemp(prefix="coda-cli-mcp-smoke-"))
        try:
            return asyncio.run(_run_all(args, root, mode, token, service_url))
        except KeyboardInterrupt:
            print("\n已中断。", file=sys.stderr)
            return 130
    with tempfile.TemporaryDirectory(
        prefix="coda-cli-mcp-smoke-", ignore_cleanup_errors=True
    ) as tmp:
        return asyncio.run(_run_all(args, Path(tmp), mode, token, service_url))


if __name__ == "__main__":
    raise SystemExit(main())
