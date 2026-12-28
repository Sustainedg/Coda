"""T09–T11 · 本机受管 MCP 桥返工 R6 / R7 / R8 正式回归测试。

覆盖：

* R6：上下游独立协商协议版本、格式校验、独立存储上游版本、真实 Codex CLI 枚举；
* R7：握手中途释放租约（连接 / initialize / initialized / 发布前）、直接取消、
  多租约隔离、close_all 与 BridgeManager.release_leases；
* R8：旧 SSE 建连超时覆盖 TCP / 响应头 / endpoint、长连接空闲不被误杀、
  initialize/initialized 共享预算、多页 tools/list 共用枚举预算、中途取消清理。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.agents.builtin.mcp_wire import RawSseSession, RawWireError
from app.runtime import mcp_bridge_protocol as protocol
from app.runtime.mcp_bridge import BridgeManager

from test_mcp_bridge_protocol import (
    _FakeLease,
    _FakeRaw,
    _Resolver,
    _auth,
    _client,
    _initialize,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_SCRIPT = REPO_ROOT / "docs" / "计划任务" / "mcp-recheck" / "run.py"


# ---------------------------------------------------------------------------
# R6：上下游独立协商协议版本
# ---------------------------------------------------------------------------


class _VersionRaw(_FakeRaw):
    """记录 initialize 请求版本并按配置回上游版本。"""

    def __init__(self, upstream_version: str = "2024-11-05") -> None:
        super().__init__()
        self.upstream_version = upstream_version
        self.initialize_versions: list[Any] = []

    async def request(
        self, method: str, params: dict, *, timeout: float
    ) -> dict:
        if method == "initialize":
            self.initialize_versions.append((params or {}).get("protocolVersion"))
        result = await super().request(method, params, timeout=timeout)
        if method == "initialize":
            result = dict(result)
            result["protocolVersion"] = self.upstream_version
        return result


async def _post_for_session(
    client: httpx.AsyncClient,
    ticket: str,
    session_id: str,
    payload: dict[str, Any],
    *,
    protocol_version: str | None = None,
) -> httpx.Response:
    headers = {**_auth(ticket), "Mcp-Session-Id": session_id}
    if protocol_version is not None:
        headers["MCP-Protocol-Version"] = protocol_version
    return await client.post("/mcp", json=payload, headers=headers)


async def test_r6_unknown_wellformed_downstream_version_negotiates_latest() -> None:
    """下游请求格式正确但未支持的 2025-06-18 应协商回最新支持版本并正常初始化。"""
    raw = _VersionRaw("2024-11-05")
    lease = _FakeLease("brg_r6_new", raw, lease_id="lease-r6-new")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    try:
        async with _client(app) as client:
            init = await _initialize(client, lease.ticket, version="2025-06-18")
            assert init.status_code == 200, init.text
            result = init.json()["result"]
            assert result["protocolVersion"] == "2025-03-26"
            # 向上游发送的是协商后的受支持版本，不照搬未知版本，也不照搬上游结果。
            assert raw.initialize_versions == ["2025-03-26"]
            session_id = init.headers["mcp-session-id"]
            session = state.sessions[session_id]
            assert session.protocol_version == "2025-03-26"
            assert session.upstream_version == "2024-11-05"

            raw.tools_pages = [{"tools": [{"name": "echo"}]}]
            listed = await _post_for_session(
                client,
                lease.ticket,
                session_id,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                protocol_version="2025-03-26",
            )
            assert listed.status_code == 200, listed.text
            assert [t["name"] for t in listed.json()["result"]["tools"]] == ["echo"]
            # 后续协议头必须与下游协商版本一致。
            for wrong in ("2025-06-18", "2024-11-05"):
                bad = await _post_for_session(
                    client,
                    lease.ticket,
                    session_id,
                    {"jsonrpc": "2.0", "id": 3, "method": "ping"},
                    protocol_version=wrong,
                )
                assert bad.status_code == 400
    finally:
        await state.close_all()


@pytest.mark.parametrize(
    ("downstream", "upstream", "expected"),
    [
        ("2024-11-05", "2025-03-26", "2024-11-05"),
        ("2025-03-26", "2024-11-05", "2025-03-26"),
    ],
)
async def test_r6_supported_versions_echo_and_store_upstream_separately(
    downstream: str, upstream: str, expected: str
) -> None:
    raw = _VersionRaw(upstream)
    lease = _FakeLease(f"brg_r6_{downstream}", raw, lease_id=f"lease-r6-{downstream}")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    try:
        async with _client(app) as client:
            init = await _initialize(client, lease.ticket, version=downstream)
            assert init.status_code == 200, init.text
            assert init.json()["result"]["protocolVersion"] == expected
            assert raw.initialize_versions == [downstream]
            session = state.sessions[init.headers["mcp-session-id"]]
            assert session.protocol_version == expected
            assert session.upstream_version == upstream
    finally:
        await state.close_all()


@pytest.mark.parametrize(
    "version",
    [
        None,
        123,
        "",
        "2025-6-18",
        "not-a-date",
        "2025-13-01",
        "2025-02-30",
        "20250326",
        "2025-03-26T00:00:00Z",
    ],
)
async def test_r6_malformed_downstream_version_is_rejected(version: Any) -> None:
    raw = _VersionRaw()
    lease = _FakeLease("brg_r6_bad", raw, lease_id="lease-r6-bad")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    try:
        async with _client(app) as client:
            response = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": version,
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
                headers=_auth(lease.ticket),
            )
            assert response.status_code == 200
            assert response.json()["error"]["code"] == -32602
            assert lease.opened == 0
            assert state.sessions == {}
            assert state.inflight_count() == 0
    finally:
        await state.close_all()


async def test_r6_unsupported_upstream_version_still_rejected() -> None:
    raw = _VersionRaw("2025-06-18")
    lease = _FakeLease("brg_r6_up_bad", raw, lease_id="lease-r6-up-bad")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    try:
        async with _client(app) as client:
            init = await _initialize(client, lease.ticket, version="2025-06-18")
            assert init.status_code == 502
            assert init.json()["error"]["code"] == -32000
            assert init.json()["error"]["message"] == "上游 MCP 协议版本不受支持"
            assert raw.closed is True
            assert state.sessions == {}
            assert state.inflight_count() == 0
    finally:
        await state.close_all()


class _NoToolsCapabilityRaw(_VersionRaw):
    async def request(
        self, method: str, params: dict, *, timeout: float
    ) -> dict:
        result = await super().request(method, params, timeout=timeout)
        if method == "initialize":
            result = dict(result)
            result["capabilities"] = {}
        return result


async def test_r6_upstream_missing_tools_capability_is_rejected() -> None:
    raw = _NoToolsCapabilityRaw()
    lease = _FakeLease("brg_r6_no_tools", raw, lease_id="lease-r6-no-tools")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    try:
        async with _client(app) as client:
            init = await _initialize(client, lease.ticket, version="2025-03-26")
            assert init.status_code == 502
            assert init.json()["error"]["message"] == "上游 MCP 未声明 tools 能力"
            assert raw.closed is True
            assert state.sessions == {}
    finally:
        await state.close_all()


def _find_real_codex() -> str | None:
    """在 PATH 中寻找真实 codex CLI；跳过测试夹具的 0.0.0-stub 测试桩。"""
    seen: set[str] = set()
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        candidate = Path(entry) / "codex"
        try:
            resolved = str(candidate.resolve())
        except OSError:
            continue
        if resolved in seen or not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        seen.add(resolved)
        try:
            probe = subprocess.run(
                [resolved, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        output = (probe.stdout + probe.stderr).strip()
        if probe.returncode == 0 and "0.0.0-stub" not in output and "codex" in output.lower():
            return str(candidate)
    return None


async def test_r6_real_codex_cli_enumerates_bridge_tool() -> None:
    """真实 Codex CLI 经桥协议入口枚举到 echo；缺少 CLI 时跳过并说明原因。"""
    codex = _find_real_codex()
    if codex is None:
        pytest.skip("本机未安装可用的 codex CLI（或仅检测到测试桩），跳过真实 CLI 枚举验证")
    env = dict(os.environ)
    env["PATH"] = str(Path(codex).parent) + os.pathsep + env.get("PATH", "")
    proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, str(RUN_SCRIPT), "--codex"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "('bridge', ['echo'])" in proc.stdout, proc.stdout
    assert "mock upstream calls: ['initialize', 'tools/list']" in proc.stdout, proc.stdout


# ---------------------------------------------------------------------------
# R7：握手过程中释放租约 / 取消 / 发布互斥
# ---------------------------------------------------------------------------


class _GatedRaw(_FakeRaw):
    """可指定在 connect / initialize / initialized 阶段暂停的假上游。"""

    def __init__(self, stage: str) -> None:
        super().__init__()
        self.stage = stage
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.tools_pages = [{"tools": [{"name": "echo"}]}]

    async def _pause(self) -> None:
        self.entered.set()
        await self.release.wait()

    async def connect(self, timeout: float) -> None:
        if self.stage == "connect":
            await self._pause()

    async def request(
        self, method: str, params: dict, *, timeout: float
    ) -> dict:
        if self.stage == "initialize" and method == "initialize":
            await self._pause()
        return await super().request(method, params, timeout=timeout)

    async def notify(
        self, method: str, params: dict | None = None, *, timeout: float
    ) -> None:
        if self.stage == "initialized":
            await self._pause()
        await super().notify(method, params, timeout=timeout)


@pytest.mark.parametrize("stage", ["connect", "initialize", "initialized"])
async def test_r7_release_during_handshake_cancels_and_closes_upstream(
    stage: str,
) -> None:
    raw = _GatedRaw(stage)
    lease = _FakeLease(f"brg_r7_{stage}", raw, lease_id=f"lease-r7-{stage}")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    try:
        async with _client(app) as client:
            init_task = asyncio.create_task(_initialize(client, lease.ticket))
            await asyncio.wait_for(raw.entered.wait(), 2)
            assert state.inflight_count(lease.lease_id) == 1
            closed = await state.close_lease(lease.lease_id)
            assert closed == 0
            raw.release.set()
            response = await asyncio.wait_for(init_task, 2)
            assert response.status_code != 200
            assert response.status_code in (401, 403)
            assert raw.closed is True
            assert state.sessions == {}
            assert state.inflight_count() == 0
            assert state.is_lease_closed(lease.lease_id)
    finally:
        await state.close_all()


class _PublishGateLease(_FakeLease):
    """第二次 validate（发布前复核）暂停，模拟初始化完成但尚未发布。"""

    def __init__(self, ticket: str, raw: _FakeRaw, *, lease_id: str) -> None:
        super().__init__(ticket, raw, lease_id=lease_id)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.validate_calls = 0

    async def validate(self) -> None:
        self.validate_calls += 1
        if self.validate_calls == 2:
            self.entered.set()
            await self.release.wait()
        await super().validate()


async def test_r7_release_before_publish_does_not_publish_or_deadlock() -> None:
    raw = _GatedRaw("none")
    lease = _PublishGateLease("brg_r7_publish", raw, lease_id="lease-r7-publish")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    try:
        async with _client(app) as client:
            init_task = asyncio.create_task(_initialize(client, lease.ticket))
            await asyncio.wait_for(lease.entered.wait(), 2)
            # 发布前复核被阻塞时关闭租约不能死锁。
            closed = await asyncio.wait_for(state.close_lease(lease.lease_id), 1)
            assert closed == 0
            lease.release.set()
            response = await asyncio.wait_for(init_task, 2)
            assert response.status_code in (401, 403)
            assert raw.closed is True
            assert state.sessions == {}
            assert state.inflight_count() == 0
    finally:
        await state.close_all()


async def test_r7_manager_release_leases_cancels_inflight_and_clears_lease() -> None:
    manager = BridgeManager()
    raw = _GatedRaw("connect")
    lease = _FakeLease("brg_r7_mgr", raw, lease_id="lease-r7-mgr")
    manager._leases_by_ticket[lease.ticket] = lease
    manager._leases_by_id[lease.lease_id] = lease
    app = protocol.create_bridge_app(manager, manager.state)
    try:
        async with _client(app) as client:
            init_task = asyncio.create_task(_initialize(client, lease.ticket))
            await asyncio.wait_for(raw.entered.wait(), 2)
            await manager.release_leases([lease.lease_id])
            raw.release.set()
            response = await asyncio.wait_for(init_task, 2)
            assert response.status_code in (401, 403)
            assert raw.closed is True
            assert manager.state.sessions == {}
            assert manager.state.inflight_count() == 0
            assert manager.active_lease_count == 0
            assert lease.ticket not in manager._leases_by_ticket
            assert lease.lease_id not in manager._leases_by_id
    finally:
        await manager.shutdown()


class _MultiResolver:
    def __init__(self, *leases: _FakeLease) -> None:
        self._by_ticket = {lease.ticket: lease for lease in leases}

    async def resolve_ticket(self, ticket: str):
        return self._by_ticket.get(ticket)


async def test_r7_release_one_lease_keeps_another_session_working() -> None:
    raw_a = _GatedRaw("connect")
    raw_b = _GatedRaw("none")
    lease_a = _FakeLease("brg_r7_a", raw_a, lease_id="lease-r7-a")
    lease_b = _FakeLease("brg_r7_b", raw_b, lease_id="lease-r7-b")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_MultiResolver(lease_a, lease_b), state)
    try:
        async with _client(app) as client:
            init_a = asyncio.create_task(_initialize(client, lease_a.ticket))
            await asyncio.wait_for(raw_a.entered.wait(), 2)
            init_b = await _initialize(client, lease_b.ticket)
            assert init_b.status_code == 200
            sid_b = init_b.headers["mcp-session-id"]
            assert await state.count_for_lease(lease_b.lease_id) == 1
            await state.close_lease(lease_a.lease_id)
            raw_a.release.set()
            response_a = await asyncio.wait_for(init_a, 2)
            assert response_a.status_code in (401, 403)
            assert raw_a.closed is True
            assert raw_b.closed is False
            assert state.sessions.keys() == {sid_b}
            listed = await _post_for_session(
                client,
                lease_b.ticket,
                sid_b,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert listed.status_code == 200
            assert [t["name"] for t in listed.json()["result"]["tools"]] == ["echo"]
    finally:
        await state.close_all()
    assert raw_b.closed is True


async def test_r7_close_all_cancels_inflight_and_closes_existing_sessions() -> None:
    raw_a = _GatedRaw("connect")
    raw_b = _GatedRaw("none")
    lease_a = _FakeLease("brg_r7_all_a", raw_a, lease_id="lease-r7-all-a")
    lease_b = _FakeLease("brg_r7_all_b", raw_b, lease_id="lease-r7-all-b")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_MultiResolver(lease_a, lease_b), state)
    async with _client(app) as client:
        init_b = await _initialize(client, lease_b.ticket)
        assert init_b.status_code == 200
        init_a = asyncio.create_task(_initialize(client, lease_a.ticket))
        await asyncio.wait_for(raw_a.entered.wait(), 2)
        await state.close_all()
        raw_a.release.set()
        response_a = await asyncio.wait_for(init_a, 2)
        assert response_a.status_code in (401, 403)
    assert raw_a.closed is True
    assert raw_b.closed is True
    assert state.sessions == {}
    assert state.inflight_count() == 0


async def test_r7_direct_task_cancellation_propagates_and_cleans_up() -> None:
    raw = _GatedRaw("connect")
    lease = _FakeLease("brg_r7_cancel", raw, lease_id="lease-r7-cancel")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    try:
        async with _client(app) as client:
            init_task = asyncio.create_task(_initialize(client, lease.ticket))
            await asyncio.wait_for(raw.entered.wait(), 2)
            init_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await init_task
            for _ in range(50):
                if state.inflight_count() == 0:
                    break
                await asyncio.sleep(0.01)
            assert raw.closed is True
            assert state.sessions == {}
            assert state.inflight_count() == 0
            assert state.is_lease_closed(lease.lease_id) is False
    finally:
        await state.close_all()


async def test_r7_close_lease_returns_closed_session_count() -> None:
    raw = _GatedRaw("none")
    lease = _FakeLease("brg_r7_count", raw, lease_id="lease-r7-count")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        first = await _initialize(client, lease.ticket)
        second = await _initialize(client, lease.ticket)
        assert first.status_code == second.status_code == 200
        assert len(state.sessions) == 2
        closed = await state.close_lease(lease.lease_id)
        assert closed == 2
        assert raw.closed is True
        assert state.sessions == {}
        assert state.inflight_count() == 0


async def test_r7_closed_lease_rejects_new_initialize_without_touching_upstream() -> None:
    raw = _GatedRaw("none")
    lease = _FakeLease("brg_r7_closed_new", raw, lease_id="lease-r7-closed-new")
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    async with _client(app) as client:
        assert await state.close_lease(lease.lease_id) == 0
        init = await _initialize(client, lease.ticket)
        assert init.status_code in (401, 403)
        assert lease.opened == 0
        assert raw.calls == []
        assert state.sessions == {}
        assert state.inflight_count() == 0


# ---------------------------------------------------------------------------
# R8：建连 / 握手 / 枚举预算与连接回收
# ---------------------------------------------------------------------------


async def test_r8_sse_connect_timeout_covers_response_headers() -> None:
    accepted = asyncio.Event()
    eof = asyncio.Event()

    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            accepted.set()
            await reader.read()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            eof.set()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async with await asyncio.start_server(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = httpx.AsyncClient(trust_env=False)
        session = RawSseSession(
            f"http://127.0.0.1:{port}/sse", client=client, owns_client=True
        )
        started = time.monotonic()
        with pytest.raises(RawWireError, match="响应头"):
            await session.connect(0.1)
        elapsed = time.monotonic() - started
        assert elapsed < 0.45
        assert accepted.is_set()
        await asyncio.wait_for(eof.wait(), 1.0)
        assert session._closing is True
        assert session._stream_cm is None
        assert session._reader_task is None
        assert client.is_closed is True


async def test_r8_sse_connect_timeout_covers_endpoint_wait() -> None:
    accepted = asyncio.Event()
    eof = asyncio.Event()

    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            accepted.set()
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            await reader.read()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            eof.set()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async with await asyncio.start_server(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with httpx.AsyncClient(trust_env=False) as client:
            session = RawSseSession(f"http://127.0.0.1:{port}/sse", client=client)
            started = time.monotonic()
            with pytest.raises(RawWireError, match="消息端点"):
                await session.connect(0.1)
            elapsed = time.monotonic() - started
            assert elapsed < 0.45
            assert accepted.is_set()
            await asyncio.wait_for(eof.wait(), 1.0)
            assert session._closing is True
            assert session._stream_cm is None
            assert session._reader_task is None
            assert client.is_closed is False


async def test_r8_sse_connect_cancellation_cancels_reader_and_closes_client() -> None:
    accepted = asyncio.Event()
    eof = asyncio.Event()

    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            accepted.set()
            await reader.read()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            eof.set()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async with await asyncio.start_server(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = httpx.AsyncClient(trust_env=False)
        session = RawSseSession(
            f"http://127.0.0.1:{port}/sse", client=client, owns_client=True
        )
        task = asyncio.create_task(session.connect(5.0))
        await asyncio.wait_for(accepted.wait(), 1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(eof.wait(), 1.0)
        assert session._closing is True
        assert session._stream_cm is None
        assert session._reader_task is None
        assert client.is_closed is True


async def test_r8_sse_long_lived_idle_connection_not_killed_by_connect_timeout() -> None:
    sse_writers: dict[str, asyncio.StreamWriter] = {}

    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return
        lines = raw_head.decode("latin1").split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        if method == "GET" and target.startswith("/sse"):
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Connection: close\r\n\r\n"
                b"event: endpoint\ndata: /messages\n\n"
            )
            await writer.drain()
            sse_writers["default"] = writer
            try:
                await reader.read()
            except ConnectionError:
                pass
            finally:
                sse_writers.pop("default", None)
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
            return
        if method == "POST" and target.startswith("/messages"):
            length = int(headers.get("content-length") or 0)
            body = await reader.readexactly(length) if length else b""
            payload = json.loads(body or b"{}")
            writer.write(
                b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            if "id" in payload:
                result = (
                    {"tools": [{"name": "echo"}]}
                    if payload.get("method") == "tools/list"
                    else {}
                )
                frame = (
                    "event: message\ndata: "
                    + json.dumps(
                        {"jsonrpc": "2.0", "id": payload["id"], "result": result}
                    )
                    + "\n\n"
                ).encode("utf-8")
                sse = sse_writers.get("default")
                if sse is not None:
                    sse.write(frame)
                    await sse.drain()
            return
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()

    async with await asyncio.start_server(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with httpx.AsyncClient(trust_env=False) as client:
            session = RawSseSession(f"http://127.0.0.1:{port}/sse", client=client)
            await session.connect(0.2)
            assert session._endpoint == f"http://127.0.0.1:{port}/messages"
            # 超过建连超时时间的空闲期不能中断已建立的长连接。
            await asyncio.sleep(0.45)
            result = await session.request("tools/list", {}, timeout=1.0)
            assert [tool["name"] for tool in result["tools"]] == ["echo"]
            await session.close()


class _ConnectBudgetLease(_FakeLease):
    def __init__(
        self, ticket: str, raw: _FakeRaw, *, lease_id: str, connect_timeout: float = 0.12
    ) -> None:
        super().__init__(ticket, raw, lease_id=lease_id)
        self.connect_timeout = connect_timeout

    def timeout_for(self, operation: str) -> float:
        if operation == "connect":
            return self.connect_timeout
        return 1.0


class _SlowHandshakeRaw(_FakeRaw):
    def __init__(self, *, slow_stage: str, delay: float = 0.2) -> None:
        super().__init__()
        self.slow_stage = slow_stage
        self.delay = delay
        self.timeouts: list[tuple[str, float]] = []

    async def connect(self, timeout: float) -> None:
        self.timeouts.append(("connect", timeout))
        if self.slow_stage == "connect":
            await asyncio.sleep(self.delay)

    async def request(
        self, method: str, params: dict, *, timeout: float
    ) -> dict:
        self.timeouts.append((method, timeout))
        if self.slow_stage == "initialize" and method == "initialize":
            await asyncio.sleep(self.delay)
            return {}
        return await super().request(method, params, timeout=timeout)

    async def notify(
        self, method: str, params: dict | None = None, *, timeout: float
    ) -> None:
        self.timeouts.append((method, timeout))
        if self.slow_stage == "initialized" and method == "notifications/initialized":
            await asyncio.sleep(self.delay)
        await super().notify(method, params, timeout=timeout)


@pytest.mark.parametrize("slow_stage", ["connect", "initialize", "initialized"])
async def test_r8_bridge_handshake_uses_one_connect_budget_across_stages(
    slow_stage: str,
) -> None:
    raw = _SlowHandshakeRaw(slow_stage=slow_stage)
    lease = _ConnectBudgetLease(
        f"brg_r8_handshake_{slow_stage}",
        raw,
        lease_id=f"lease-r8-{slow_stage}",
        connect_timeout=0.15,
    )
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    try:
        async with _client(app) as client:
            started = time.monotonic()
            init = await _initialize(client, lease.ticket, version="2025-03-26")
            elapsed = time.monotonic() - started
            assert init.status_code == 502
            assert init.json()["error"]["code"] == -32000
            assert "上游" in init.json()["error"]["message"]
            assert elapsed < 0.6
            assert raw.closed is True
            assert state.sessions == {}
            assert state.inflight_count() == 0
            assert raw.timeouts
            assert all(item[1] <= 0.15 for item in raw.timeouts)
    finally:
        await state.close_all()


class _SlowPagesRaw(_FakeRaw):
    def __init__(self, delay: float) -> None:
        super().__init__()
        self.delay = delay
        self.tools_timeouts: list[float] = []
        self.pages = 0

    async def request(
        self, method: str, params: dict, *, timeout: float
    ) -> dict:
        if method == "tools/list":
            self.tools_timeouts.append(timeout)
            await asyncio.sleep(self.delay)
            self.pages += 1
            return {
                "tools": [{"name": f"tool{self.pages}"}],
                "nextCursor": f"cursor-{self.pages}",
            }
        return await super().request(method, params, timeout=timeout)


@pytest.mark.parametrize(
    ("delay", "list_budget", "expected_pages"),
    [
        # 每页延迟都超过总预算：第一页就应超时，不能继续翻页。
        (0.3, 0.12, 0),
        # 每页都小于预算但两页累计超过：共享同一枚举预算。
        (0.09, 0.15, 1),
    ],
)
async def test_r8_paginated_tools_list_shares_enumeration_budget(
    delay: float, list_budget: float, expected_pages: int
) -> None:
    class _Lease(_FakeLease):
        def timeout_for(self, operation: str) -> float:
            if operation == "list":
                return list_budget
            return 1.0

    raw = _SlowPagesRaw(delay)
    lease = _Lease(
        f"brg_r8_pages_{delay}", raw, lease_id=f"lease-r8-pages-{delay}"
    )
    state = protocol.BridgeProtocolState()
    app = protocol.create_bridge_app(_Resolver(lease), state)
    try:
        async with _client(app) as client:
            init = await _initialize(client, lease.ticket, version="2025-03-26")
            assert init.status_code == 200
            session_id = init.headers["mcp-session-id"]
            started = time.monotonic()
            listed = await _post_for_session(
                client,
                lease.ticket,
                session_id,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                protocol_version="2025-03-26",
            )
            elapsed = time.monotonic() - started
            assert listed.status_code == 502
            error = listed.json()["error"]
            assert error["code"] == -32000
            assert "上游工具枚举" in error["message"]
            assert "http://" not in error["message"]
            assert elapsed < 0.8
            assert raw.pages == expected_pages
            if len(raw.tools_timeouts) >= 2:
                assert raw.tools_timeouts[1] < raw.tools_timeouts[0]
            session = state.sessions.get(session_id)
            assert session is None or session.pending == {}
    finally:
        await state.close_all()
