"""T06：执行层账号隔离接线（跳过全局切号、credential_env 优先、PATH 保护、先 capture 后删目录）。

用内联 fake CLI 脚本验证，全程使用临时运行目录，不触碰真实内核与账号。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from app.agents.base import (
    AccountMount,
    AgentContext,
    AgentDefinition,
    Invocation,
    Runtime,
    RuntimeAccount,
)
from app.agents.events import text_delta
from app.runtime import runner
from app.runtime.manager import ActiveRun

_FAKE_CLI = r"""
import json, os, pathlib, sys
run_dir = pathlib.Path(sys.argv[1])
home = run_dir / "fake-home"
home.mkdir(parents=True, exist_ok=True)
(home / "auth.txt").write_text("refreshed", encoding="utf-8")
def emit(obj):
    print(json.dumps(obj), flush=True)
emit({"type": "message", "delta": "ACCT=" + os.environ.get("FAKE_ACCOUNT_HOME", "")})
emit({"type": "message", "delta": "PATH=" + os.environ.get("PATH", "")})
"""


class _FakeProvider:
    def __init__(self) -> None:
        self.captured: list[tuple[str, bool, str]] = []

    def list_accounts(self) -> list[RuntimeAccount]:
        return []

    def materialize(self, account_id: str, *, run_dir: Path, home_dir: Path | None) -> AccountMount:
        home = Path(run_dir) / "fake-home"
        home.mkdir(parents=True, exist_ok=True)
        (home / "auth.txt").write_text("base", encoding="utf-8")
        return AccountMount(env={"FAKE_ACCOUNT_HOME": f"acct-{account_id}"}, base_sha256="base-sha")

    def capture(
        self,
        account_id: str,
        *,
        run_dir: Path,
        home_dir: Path | None,
        base_sha256: str | None,
    ) -> None:
        target = Path(run_dir) / "fake-home" / "auth.txt"
        self.captured.append((account_id, target.is_file(), base_sha256 or ""))

    def classify_failure(self, text, *, status_code=None):
        return None


class _FakeAgent(AgentDefinition):
    id = "fake-runner-agent"
    name = "假执行层内核"
    runtime = Runtime.CLI

    def __init__(self) -> None:
        self.provider = _FakeProvider()
        self.activate_calls: list[str] = []

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        return Invocation(argv=[sys.executable, "-c", _FAKE_CLI, "{{RUN_DIR}}"])

    def parse_line(self, line: str, run):
        try:
            data = json.loads(line)
        except ValueError:
            return
        if data.get("type") == "message":
            yield text_delta(data.get("delta", ""))

    def activate_account(self, account_id: str) -> None:
        self.activate_calls.append(account_id)

    def account_provider(self):
        return self.provider


async def _collect(definition: _FakeAgent, ctx: AgentContext, run_id: str) -> list[str]:
    run = ActiveRun(id=run_id, conversation_id="conv-1", agent_name="测试")
    texts: list[str] = []
    async for event in runner.stream_run(definition, ctx, run):
        if event.type.value == "message.delta" and event.text:
            texts.append(event.text)
        if event.type.value == "error":
            raise AssertionError(f"unexpected error event: {event.text}")
    return texts


def test_pool_mode_skips_global_switch_and_runs_concurrently():
    definition = _FakeAgent()

    async def run_both():
        ctx_a = AgentContext(
            agent_id="a", agent_name="a", use_kernel_login=True,
            credential_member_id="m1", credential_slot_ref="slot-a",
        )
        ctx_b = AgentContext(
            agent_id="a", agent_name="a", use_kernel_login=True,
            credential_member_id="m2", credential_slot_ref="slot-b",
        )
        return await asyncio.gather(
            _collect(definition, ctx_a, "run-a"),
            _collect(definition, ctx_b, "run-b"),
        )

    texts_a, texts_b = asyncio.run(run_both())
    assert definition.activate_calls == [], "池模式不得调用全局 activate_account"
    joined_a = "".join(texts_a)
    joined_b = "".join(texts_b)
    assert "ACCT=acct-slot-a" in joined_a
    assert "ACCT=acct-slot-b" in joined_b


def test_path_keeps_real_home_local_bin(monkeypatch):
    definition = _FakeAgent()
    ctx = AgentContext(
        agent_id="a", agent_name="a",
        credential_member_id="m1", credential_slot_ref="slot-a",
    )

    async def go():
        return await _collect(definition, ctx, "run-path")

    texts = asyncio.run(go())
    joined = "".join(texts)
    real_home = os.environ.get("HOME") or os.environ.get("USERPROFILE", "")
    assert real_home
    expected = os.path.join(real_home, ".local", "bin")
    assert expected in joined, "credential_env 覆盖 HOME 前后，真实 ~/.local/bin 仍应在 PATH 中"


def test_capture_runs_before_run_dir_removed():
    definition = _FakeAgent()
    ctx = AgentContext(
        agent_id="a", agent_name="a",
        credential_member_id="m1", credential_slot_ref="slot-a",
    )

    asyncio.run(_collect(definition, ctx, "run-cap"))
    assert len(definition.provider.captured) == 1
    account_id, existed, base = definition.provider.captured[0]
    assert account_id == "slot-a"
    assert existed is True, "capture 必须在 run_dir 被删除之前执行"
    assert base == "base-sha"


def test_non_pool_mode_still_uses_global_account_switch():
    definition = _FakeAgent()
    ctx = AgentContext(
        agent_id="a", agent_name="a", use_kernel_login=True, account_id="a1",
    )

    async def go():
        return await _collect(definition, ctx, "run-legacy")

    asyncio.run(go())
    assert definition.activate_calls == ["a1"], "非池模式仍应走 use_account 全局切号"
