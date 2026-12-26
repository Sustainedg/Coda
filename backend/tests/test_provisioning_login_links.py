"""通用登录协议（授权链接 + 配对码）的框架能力测试。

覆盖：

1. 登录命令打印 ``AUTH_LINK=`` / ``DEVICE_CODE=`` 时，框架产出 ``provision.link`` /
   ``provision.code`` 事件，普通日志里不出现原文；
2. 非法链接 / 配对码只产出中文告警，不产出事件、不回显原值；
3. 仅登录动作识别协议行：安装动作里同样文本按普通输出处理；
4. 运行中重连会重放授权链接 / 配对码，收尾后不再重放；
5. ``snapshot()`` 不含这些短期凭据；登录失败 / 超时按既有规则收尾。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Iterable

import pytest

from app.agents import AgentContext, AgentDefinition, AgentRun, Runtime
from app.agents.base import AuthStatus, RuntimeProvisioner
from app.runtime import provisioning

LINK = "https://auth.openai.com/codex/device"
CODE = "A1B2-C3D4E"


class _FakeLinkRuntime(AgentDefinition):
    """仅用于测试的登录内核：``auth_status`` 恒为已登录，命令由测试临时挂上。"""

    id = "fake-login-link"
    name = "假链接登录内核"
    description = "测试用"
    runtime = Runtime.CLI
    executable = None

    def build_invocation(self, ctx: AgentContext):  # pragma: no cover - 契约占位
        raise NotImplementedError

    def parse_line(self, line: str, run: AgentRun) -> Iterable:  # pragma: no cover
        return ()

    def auth_status(self) -> AuthStatus:
        return AuthStatus(required=True, logged_in=True, detail="已登录")


def _login_definition(script: Path) -> AgentDefinition:
    definition = _FakeLinkRuntime()
    definition.provisioner = RuntimeProvisioner(
        manager="test",
        login_argv=[sys.executable or "python3", str(script)],
    )
    return definition


@pytest.mark.asyncio
async def test_login_link_and_code_become_events_without_log(tmp_path):
    """协议行翻成事件并 ``continue``：日志里没有链接 / 配对码原文。"""
    script = tmp_path / "login.py"
    script.write_text(
        "print('starting codex login', flush=True)\n"
        f"print('AUTH_LINK={LINK}', flush=True)\n"
        f"print('DEVICE_CODE={CODE}', flush=True)\n",
        encoding="utf-8",
    )
    events = [
        event
        async for event in provisioning.stream_provision(_login_definition(script), "login")
    ]

    links = [event for event in events if event["type"] == "provision.link"]
    codes = [event for event in events if event["type"] == "provision.code"]
    assert [event["url"] for event in links] == [LINK]
    assert [event["code"] for event in codes] == [CODE]
    assert links[0]["runtime_id"] == "fake-login-link"
    assert codes[0]["runtime_id"] == "fake-login-link"

    outputs = [event.get("text", "") for event in events if event["type"] == "provision.output"]
    assert "starting codex login" in "".join(outputs)
    assert all(LINK not in text and CODE not in text for text in outputs)

    final = events[-1]
    assert final["type"] == "provision.finished"
    assert final["ok"] is True and final["status"] == "ok"
    assert final["auth"]["supported"] is True and final["auth"]["logged_in"] is True


@pytest.mark.asyncio
async def test_invalid_link_and_code_warn_without_echo(tmp_path):
    """非法值不产出事件、不回显原值，只给出中文告警。"""
    bad_link = "javascript:alert(1)"
    bad_file = "file:///etc/paswd"
    long_link = "https://auth.openai.com/" + "a" * 5000
    bad_code = "bad code"
    bad_ctrl = "A1B2-C3D\x07E"
    script = tmp_path / "login.py"
    lines = [
        f"AUTH_LINK={bad_link}",
        f"AUTH_LINK={bad_file}",
        f"AUTH_LINK={long_link}",
        "AUTH_LINK=https://auth.openai.com/a\rb",
        f"DEVICE_CODE={bad_code}",
        f"DEVICE_CODE={bad_ctrl}",
        f"DEVICE_CODE={'A' * 65}",
    ]
    script.write_text(
        "".join(f"print({line!r}, flush=True)\n" for line in lines), encoding="utf-8"
    )
    events = [
        event
        async for event in provisioning.stream_provision(_login_definition(script), "login")
    ]

    assert not any(event["type"] in ("provision.link", "provision.code") for event in events)
    warns = [
        event
        for event in events
        if event["type"] == "provision.output" and event.get("level") == "warn"
    ]
    assert len(warns) == len(lines)
    warn_text = "".join(event.get("text", "") for event in warns)
    assert "不合规的授权链接" in warn_text
    assert "不合规的配对码" in warn_text
    for secret in (bad_link, bad_file, "alert(1)", "paswd", "A" * 65, bad_code):
        assert secret not in warn_text


@pytest.mark.asyncio
async def test_install_action_treats_protocol_lines_as_plain_output(tmp_path):
    """非登录动作不识别协议行：安装日志里出现同形文本按普通输出回显。"""
    script = tmp_path / "install.py"
    script.write_text(
        f"print('AUTH_LINK={LINK}', flush=True)\n"
        f"print('DEVICE_CODE={CODE}', flush=True)\n",
        encoding="utf-8",
    )
    definition = _FakeLinkRuntime()
    definition.provisioner = RuntimeProvisioner(
        manager="test",
        install_argv=[sys.executable or "python3", str(script)],
    )
    events = [
        event async for event in provisioning.stream_provision(definition, "install")
    ]

    assert not any(
        event["type"] in ("provision.link", "provision.code") for event in events
    )
    output = "".join(
        event.get("text", "") for event in events if event["type"] == "provision.output"
    )
    assert f"AUTH_LINK={LINK}" in output
    assert f"DEVICE_CODE={CODE}" in output


@pytest.mark.asyncio
async def test_reconnect_replays_links_and_finish_clears_them(tmp_path):
    """运行中重连重放链接 / 配对码；收尾后重连只拿到日志与 finished。"""
    script = tmp_path / "login.py"
    script.write_text(
        "import time\n"
        "print('等待授权', flush=True)\n"
        f"print('AUTH_LINK={LINK}', flush=True)\n"
        f"print('DEVICE_CODE={CODE}', flush=True)\n"
        "time.sleep(1.0)\n",
        encoding="utf-8",
    )
    job = await provisioning.run_provision_background(_login_definition(script), "login")

    # 第一次订阅拿到事件后模拟客户端断线。
    first: list[dict] = []
    async for event in provisioning.stream_job(job):
        first.append(event)
        if event["type"] == "provision.code":
            break
    assert any(event["type"] == "provision.link" for event in first)
    assert any(event["type"] == "provision.code" for event in first)

    # 运行中重连：先重放已有项，再收到 finished。
    second = [event async for event in provisioning.stream_job(job)]
    assert any(
        event["type"] == "provision.link" and event.get("url") == LINK for event in second
    )
    assert any(
        event["type"] == "provision.code" and event.get("code") == CODE for event in second
    )
    final = second[-1]
    assert final["type"] == "provision.finished"
    assert final["ok"] is True
    assert final["auth"]["supported"] is True

    # 收尾后重连：不再重放短期凭据。
    third = [event async for event in provisioning.stream_job(job)]
    assert not any(
        event["type"] in ("provision.link", "provision.code") for event in third
    )
    assert LINK not in json.dumps(third) and CODE not in json.dumps(third)
    assert third[-1]["type"] == "provision.finished"
    # 任务快照只有元信息，不含链接 / 配对码。
    snap = json.dumps(provisioning.job_registry.list())
    assert LINK not in snap and CODE not in snap


@pytest.mark.asyncio
async def test_snapshot_has_no_short_lived_credentials():
    job = provisioning.ProvisionJob("fake", "假内核", "login")
    job.add_link(LINK)
    job.add_code(CODE)
    snapshot = json.dumps(job.snapshot())
    assert LINK not in snapshot and CODE not in snapshot
    assert "link" not in job.snapshot() and "code" not in job.snapshot()


@pytest.mark.asyncio
async def test_login_nonzero_exit_reports_error(tmp_path):
    script = tmp_path / "login.py"
    script.write_text("import sys\nprint('登录失败', flush=True)\nsys.exit(3)\n", encoding="utf-8")
    events = [
        event
        async for event in provisioning.stream_provision(_login_definition(script), "login")
    ]
    final = events[-1]
    assert final["type"] == "provision.finished"
    assert final["ok"] is False and final["status"] == "error"
    assert final["exit_code"] == 3


@pytest.mark.asyncio
async def test_login_timeout_reports_error(monkeypatch: pytest.MonkeyPatch, tmp_path):
    script = tmp_path / "login.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    monkeypatch.setattr(
        provisioning,
        "get_settings",
        lambda: SimpleNamespace(provision_timeout_seconds=1),
    )
    events = [
        event
        async for event in provisioning.stream_provision(_login_definition(script), "login")
    ]
    final = events[-1]
    assert final["type"] == "provision.finished"
    assert final["ok"] is False
    assert any("上限" in (event.get("text") or "") for event in events)


def test_link_and_code_validators():
    assert provisioning._valid_auth_link(f"  {LINK}  ") == LINK
    assert provisioning._valid_auth_link("http://127.0.0.1:8080/login") == "http://127.0.0.1:8080/login"
    assert provisioning._valid_auth_link("http://localhost:3000/x") == "http://localhost:3000/x"
    assert provisioning._valid_auth_link("http://[::1]:3000/x") == "http://[::1]:3000/x"
    assert provisioning._valid_auth_link("http://example.com/x") is None
    assert provisioning._valid_auth_link("file:///etc/paswd") is None
    assert provisioning._valid_auth_link("javascript:alert(1)") is None
    assert provisioning._valid_auth_link("https://auth.openai.com/a b") is None
    assert provisioning._valid_auth_link("https://") is None
    assert provisioning._valid_auth_link("https://auth.openai.com/" + "a" * 5000) is None

    assert provisioning._valid_devise_code(f"  {CODE}  ") == CODE
    assert provisioning._valid_devise_code("bad code") is None
    assert provisioning._valid_devise_code("A1B2\nC3D4") is None
    assert provisioning._valid_devise_code("A" * 65) is None
    assert provisioning._valid_devise_code("") is None
