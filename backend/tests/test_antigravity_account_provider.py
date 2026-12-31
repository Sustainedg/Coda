"""Antigravity CLI 账号池隔离物化（fake HOME + FORCE_FILE + CAS 回写 + 报错分类 + 登录助手）。

全部在临时 HOME 下运行，不碰真实 ``~/.gemini/antigravity-cli`` 或真实登录态。
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from app.agents.base import AgentContext
from app.agents.builtin import antigravity_accounts as accounts
from app.agents.builtin.antigravity_cli import AntigravityCliAgent

TOKEN_A = {
    "token": {
        "access_token": "ya29.slot-a",
        "refresh_token": "1//refresh-a",
        "token_type": "Bearer",
        "expiry": "2099-01-01T00:00:00Z",
    },
    "auth_method": "consumer",
    "id_token_email": "alice@example.com",
    "user_tier": "consumer",
}

TOKEN_B = {
    "token": {
        "access_token": "ya29.slot-b",
        "refresh_token": "1//refresh-b",
        "token_type": "Bearer",
        "expiry": "2099-01-01T00:00:00Z",
    },
    "auth_method": "consumer",
    "id_token_email": "bob@example.com",
    "user_tier": "pro",
}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for key in (
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE",
        "AGY_UNIFIED_LOGIN",
        "AGY_CLI_DISABLE_AUTO_UPDATE",
    ):
        monkeypatch.delenv(key, raising=False)
    yield tmp_path


def _seed_slot(tmp_path: Path, data: dict, *, unified: bool = True) -> tuple[str, bytes]:
    root = accounts.app_data_dir(tmp_path)
    root.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(data, ensure_ascii=False).encode("utf-8")
    fname = accounts.UNIFIED_TOKEN_FILE if unified else accounts.STANDARD_TOKEN_FILE
    (root / fname).write_bytes(blob)
    flag = root / accounts.UNIFIED_SESSION_FLAG
    if unified:
        flag.write_bytes(b"")
    elif flag.exists():
        flag.unlink()
    entry = accounts.snapshot_live()
    assert entry is not None
    return entry["id"], blob


def test_agent_declares_accounts_and_account_pool(tmp_path):
    agent = AntigravityCliAgent()
    assert agent.supports_accounts() is True
    assert agent.supports_account_pool() is True

    slot_a, _ = _seed_slot(tmp_path, TOKEN_A, unified=True)
    slot_b, _ = _seed_slot(tmp_path, TOKEN_B, unified=True)

    status = agent.auth_status()
    assert status.logged_in is True
    assert status.account == "bob@example.com"
    assert status.accounts is not None
    assert [a.id for a in status.accounts] == [slot_b, slot_a]
    assert status.accounts[0].active is True and status.accounts[1].active is False

    agent.activate_account(slot_a)
    assert agent.auth_status().account == "alice@example.com"

    agent.remove_account(slot_b)
    assert [a.id for a in agent.auth_status().accounts] == [slot_a]


def test_materialize_writes_isolated_fake_home_and_forces_file_storage(tmp_path):
    slot_a, blob_a = _seed_slot(tmp_path, TOKEN_A, unified=True)
    real_live = accounts.app_data_dir(tmp_path) / accounts.UNIFIED_TOKEN_FILE
    real_before = real_live.read_bytes()

    provider = AntigravityCliAgent().account_provider()
    run_dir = tmp_path / "run-a"
    run_dir.mkdir()
    mount = provider.materialize(slot_a, run_dir=run_dir, home_dir=None)

    fake_home = run_dir / "fake-home"
    written = accounts.app_data_dir(fake_home) / accounts.UNIFIED_TOKEN_FILE
    assert written.read_bytes() == blob_a
    assert (accounts.app_data_dir(fake_home) / accounts.UNIFIED_SESSION_FLAG).is_file()
    assert mount.base_sha256 == hashlib.sha256(blob_a).hexdigest()
    assert mount.env["HOME"] == str(fake_home)
    assert mount.env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert mount.env["AGY_UNIFIED_LOGIN"] == "1"
    assert mount.env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "1"
    if sys.platform == "win32":
        assert mount.env["USERPROFILE"] == str(fake_home)
    # 真实登录态未被改动
    assert real_live.read_bytes() == real_before


def test_two_slots_materialize_independently_for_concurrent_runs(tmp_path):
    slot_a, blob_a = _seed_slot(tmp_path, TOKEN_A, unified=True)
    # 槽位 B 用非统一模式，验证两个并发槽位互不干扰且各自对齐 AGY_UNIFIED_LOGIN
    (accounts.app_data_dir(tmp_path) / accounts.UNIFIED_TOKEN_FILE).unlink()
    slot_b, blob_b = _seed_slot(tmp_path, TOKEN_B, unified=False)

    provider = AntigravityCliAgent().account_provider()
    run_a = tmp_path / "ra"
    run_b = tmp_path / "rb"
    run_a.mkdir()
    run_b.mkdir()
    mount_a = provider.materialize(slot_a, run_dir=run_a, home_dir=None)
    mount_b = provider.materialize(slot_b, run_dir=run_b, home_dir=None)

    assert (accounts.app_data_dir(run_a / "fake-home") / accounts.UNIFIED_TOKEN_FILE).read_bytes() == blob_a
    assert (accounts.app_data_dir(run_a / "fake-home") / accounts.UNIFIED_SESSION_FLAG).is_file()
    assert mount_a.env["AGY_UNIFIED_LOGIN"] == "1"

    assert (accounts.app_data_dir(run_b / "fake-home") / accounts.STANDARD_TOKEN_FILE).read_bytes() == blob_b
    assert not (accounts.app_data_dir(run_b / "fake-home") / accounts.UNIFIED_SESSION_FLAG).exists()
    assert mount_b.env["AGY_UNIFIED_LOGIN"] == "0"


def test_capture_is_cas_guarded(tmp_path):
    slot_a, blob_a = _seed_slot(tmp_path, TOKEN_A, unified=True)
    provider = AntigravityCliAgent().account_provider()
    base_sha = hashlib.sha256(blob_a).hexdigest()

    run_a = tmp_path / "ra"
    run_b = tmp_path / "rb"
    run_a.mkdir()
    run_b.mkdir()
    provider.materialize(slot_a, run_dir=run_a, home_dir=None)
    provider.materialize(slot_a, run_dir=run_b, home_dir=None)

    refreshed = json.dumps(
        {**TOKEN_A, "token": {**TOKEN_A["token"], "access_token": "ya29.slot-a-refreshed"}}
    ).encode("utf-8")
    (accounts.app_data_dir(run_a / "fake-home") / accounts.UNIFIED_TOKEN_FILE).write_bytes(refreshed)
    provider.capture(slot_a, run_dir=run_a, home_dir=None, base_sha256=base_sha)

    slot_file = accounts.accounts_root() / f"{slot_a}.json"
    assert slot_file.read_bytes() == refreshed

    # 未刷新的 run_b 不会把旧 token 覆盖回去
    provider.capture(slot_a, run_dir=run_b, home_dir=None, base_sha256=base_sha)
    assert slot_file.read_bytes() == refreshed


def test_classify_failure():
    provider = AntigravityCliAgent().account_provider()
    assert provider.classify_failure("RESOURCE_EXHAUSTED: exhausted your capacity").kind == "quota"
    assert provider.classify_failure("QUOTA_EXHAUSTED quotaResetDelay=3600s").kind == "quota"
    assert provider.classify_failure("x", status_code=429).kind == "quota"

    assert provider.classify_failure("Error: authentication required. Run 'agy login'").kind == "auth"
    assert provider.classify_failure("saved credentials are expired or revoked").kind == "auth"
    assert provider.classify_failure("UNAUTHENTICATED", status_code=401).kind == "auth"

    assert provider.classify_failure("SyntaxError: unexpected token", status_code=None) is None


def test_invocation_enables_no_server_and_file_storage_for_slots(tmp_path):
    agent = AntigravityCliAgent()

    # 1) 账号池模式：自动加 --no-server，且不强塞外层 FORCE_FILE（由 materialize 提供隔离 env）
    pool_ctx = AgentContext(
        agent_id="a1",
        agent_name="demo",
        workspace_dir=str(tmp_path),
        prompt="hi",
        credential_member_id="m1",
        credential_slot_ref="0" * 16,
    )
    inv_pool = agent.build_invocation(pool_ctx)
    assert "--no-server" in inv_pool.argv
    assert inv_pool.argv[-2:] == ["-p", ""]

    # 2) 非池模式但存在文件型槽位凭据：加 --no-server 与 AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1
    _seed_slot(tmp_path, TOKEN_A, unified=True)
    plain_ctx = AgentContext(
        agent_id="a1",
        agent_name="demo",
        workspace_dir=str(tmp_path),
        prompt="hi",
    )
    inv_file = agent.build_invocation(plain_ctx)
    assert "--no-server" in inv_file.argv
    assert inv_file.env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert inv_file.env["AGY_UNIFIED_LOGIN"] == "1"


def test_parses_v16_nested_result_error_and_usage(tmp_path):
    agent = AntigravityCliAgent()
    run = agent.create_run(
        AgentContext(agent_id="a1", agent_name="demo", workspace_dir=str(tmp_path), prompt="hi")
    )
    events = list(
        run.feed(
            '{"event":"result","result":{"conversation_id":"conv-7","status":"ERROR",'
            '"response":"","error":"RESOURCE_EXHAUSTED: quota exceeded",'
            '"usage":{"input_tokens":12,"output_tokens":0,"total_tokens":12}}}\n'
        )
    )
    assert any(e.type == "session" and e.payload.get("session_id") == "conv-7" for e in events)
    assert any(e.type == "usage" and e.payload.get("input_tokens") == 12 for e in events)
    assert any(e.type == "error" and "RESOURCE_EXHAUSTED" in (e.text or "") for e in events)


def test_login_helper_isolated_cli_login_archives_new_slot(tmp_path, monkeypatch, capsys):
    """``agy login --no-browser`` 在隔离临时 HOME 登录后，仅存档新槽位、不覆盖当前实时账号，
    并支持无换行的交互式授权码提示。"""
    import queue

    from app.agents.builtin import antigravity_login

    # 先在本机存好账号 A（也是当前实时激活账号）
    slot_a, blob_a = _seed_slot(tmp_path, TOKEN_A, unified=True)

    # 造一个假 agy（跨平台 python 脚本 / Windows .cmd 包装）模拟 agy login --no-browser
    # 故意让授权码提示不带换行符（end=""）以回归交互式提示阻塞问题。
    fake_py = tmp_path / "fake_agy.py"
    fake_py.write_text(
        "import json, os, pathlib, sys\n"
        "assert sys.argv[1:] == ['login', '--no-browser'], sys.argv\n"
        "assert os.environ.get('AGY_CLI_FORCE_FILE_TOKEN_STORAGE') == '1'\n"
        "assert os.environ.get('AGY_CLI_DISABLE_AUTO_UPDATE') == '1'\n"
        "print('Open this URL in a browser to sign in with Google:', flush=True)\n"
        "print('  https://accounts.google.com/o/oauth2/auth?state=test123', flush=True)\n"
        "print('Paste the authorization code (or full callback URL): ', end='', flush=True)\n"
        "code = sys.stdin.readline().strip()\n"
        "assert code == 'secret-auth-code-999', code\n"
        "home = pathlib.Path(os.environ['HOME'])\n"
        "app_dir = home / '.gemini' / 'antigravity-cli'\n"
        "app_dir.mkdir(parents=True, exist_ok=True)\n"
        f"(app_dir / '{accounts.UNIFIED_TOKEN_FILE}').write_text({json.dumps(json.dumps(TOKEN_B))}, encoding='utf-8')\n"
        f"(app_dir / '{accounts.UNIFIED_SESSION_FLAG}').write_text('', encoding='utf-8')\n"
        "print('Signed in as bob@example.com.', flush=True)\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        fake_exe = tmp_path / "fake_agy.cmd"
        fake_exe.write_text(f'@"{sys.executable}" "{fake_py}" %*\n', encoding="utf-8")
    else:
        fake_exe = tmp_path / "fake_agy.sh"
        fake_exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_py}" "$@"\n', encoding="utf-8")
        fake_exe.chmod(0o755)

    monkeypatch.setattr(antigravity_login, "render_qr", lambda _url: None)
    code_queue: queue.Queue[str | None] = queue.Queue()
    code_queue.put("secret-auth-code-999\n")

    rc, net_failed, fallback = antigravity_login._run_cli_login_once(
        str(fake_exe), dict(), code_queue
    )
    captured = capsys.readouterr().out

    assert rc == 0
    assert net_failed is False
    assert fallback is False
    assert "AUTH_LINK=https://accounts.google.com/o/oauth2/auth?state=test123" in captured
    assert "INPUT_PROMPT=" in captured
    assert "secret-auth-code-999" not in captured

    # 关键：账号 B 已归档为槽位，但当前实时账号仍是 A（未绕过 use_account 切号）
    assert (accounts.app_data_dir(tmp_path) / accounts.UNIFIED_TOKEN_FILE).read_bytes() == blob_a
    saved = accounts.list_saved()
    assert len(saved) == 2
    by_label = {item["label"]: item for item in saved}
    assert by_label["alice@example.com"]["id"] == slot_a
    assert by_label["alice@example.com"]["active"] is True
    assert by_label["bob@example.com"]["active"] is False


def test_resume_supported_disabled_in_account_pool_mode(tmp_path):
    """账号池模式使用每轮独立的临时 fake HOME，必须禁用原生会话续接以走平台历史回放。"""
    agent = AntigravityCliAgent()
    pool_ctx = AgentContext(
        agent_id="a1",
        agent_name="demo",
        workspace_dir=str(tmp_path),
        prompt="follow up",
        session_id="conv-1",
        credential_member_id="m1",
        credential_slot_ref="0" * 16,
    )
    plain_ctx = AgentContext(
        agent_id="a1",
        agent_name="demo",
        workspace_dir=str(tmp_path),
        prompt="follow up",
        session_id="conv-1",
    )
    assert agent.resume_supported(pool_ctx) is False
    assert agent.resume_supported(plain_ctx) is True


def test_file_slot_env_overrides_user_custom_env(tmp_path):
    """手动切号时用户自定义 env 不得覆盖凭据目录（HOME/USERPROFILE）与文件存储开关。"""
    _seed_slot(tmp_path, TOKEN_A, unified=True)
    agent = AntigravityCliAgent()
    other_home = tmp_path / "attacker-home"
    other_home.mkdir()
    ctx = AgentContext(
        agent_id="a1",
        agent_name="demo",
        workspace_dir=str(tmp_path),
        prompt="hi",
        options={
            "env": {
                "HOME": str(other_home),
                "USERPROFILE": str(other_home),
                "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "0",
                "AGY_UNIFIED_LOGIN": "0",
            }
        },
    )
    inv = agent.build_invocation(ctx)
    assert inv.env["HOME"] == str(tmp_path)
    if sys.platform == "win32":
        assert inv.env["USERPROFILE"] == str(tmp_path)
    assert inv.env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert inv.env["AGY_UNIFIED_LOGIN"] == "1"


@pytest.mark.asyncio
async def test_stream_provision_first_login_auto_activates_slot(tmp_path, monkeypatch):
    """P1-1 回归：首次登录助手只存档槽位（sync_live=False），框架收尾时通过 use_account 安全激活。"""
    from app.agents.base import RuntimeProvisioner
    from app.runtime import provisioning
    from db_reset import reset_database

    await reset_database()

    # 造一个假登录脚本：只把账号 A 存档为槽位，不直接写 live 文件。
    login_script = tmp_path / "fake_first_login.py"
    login_script.write_text(
        f"import json, pathlib, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})\n"
        f"from app.agents.builtin import antigravity_accounts as accounts\n"
        f"tmp_home = pathlib.Path({str(tmp_path / 'iso')!r})\n"
        f"app_dir = accounts.app_data_dir(tmp_home)\n"
        f"app_dir.mkdir(parents=True, exist_ok=True)\n"
        f"(app_dir / accounts.UNIFIED_TOKEN_FILE).write_text({json.dumps(json.dumps(TOKEN_A))}, encoding='utf-8')\n"
        f"(app_dir / accounts.UNIFIED_SESSION_FLAG).write_bytes(b'')\n"
        f"entry = accounts.snapshot_from_dir(tmp_home, sync_live=False)\n"
        f"print(f'SAVED_ACCOUNT={{entry[\"id\"]}}', flush=True)\n"
        f"print('saved slot', flush=True)\n",
        encoding="utf-8",
    )
    agent = AntigravityCliAgent()
    monkeypatch.setattr(
        agent,
        "provisioner",
        RuntimeProvisioner(manager="test", login_argv=[sys.executable, str(login_script)]),
    )
    assert agent.auth_status().logged_in is False

    events = [ev async for ev in provisioning.stream_provision(agent, "login")]
    finished = events[-1]
    assert finished["type"] == "provision.finished"
    assert finished["ok"] is True
    assert finished["auth"]["logged_in"] is True
    assert finished["auth"]["account"] == "alice@example.com"


@pytest.mark.asyncio
async def test_stream_provision_login_keeps_success_when_active_account_busy(tmp_path, monkeypatch):
    """P1-1 / P2-1 回归：占用冲突（AccountBusyError）时不误判登录失败并明确提示用户。"""
    from app.agents.base import RuntimeProvisioner
    from app.runtime import provisioning
    from app.runtime.accounts import AccountBusyError
    from db_reset import reset_database

    await reset_database()

    login_script = tmp_path / "fake_busy_login.py"
    login_script.write_text(
        f"import json, pathlib, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})\n"
        f"from app.agents.builtin import antigravity_accounts as accounts\n"
        f"tmp_home = pathlib.Path({str(tmp_path / 'iso-busy')!r})\n"
        f"app_dir = accounts.app_data_dir(tmp_home)\n"
        f"app_dir.mkdir(parents=True, exist_ok=True)\n"
        f"(app_dir / accounts.UNIFIED_TOKEN_FILE).write_text({json.dumps(json.dumps(TOKEN_A))}, encoding='utf-8')\n"
        f"(app_dir / accounts.UNIFIED_SESSION_FLAG).write_bytes(b'')\n"
        f"entry = accounts.snapshot_from_dir(tmp_home, sync_live=False)\n"
        f"print(f'SAVED_ACCOUNT={{entry[\"id\"]}}', flush=True)\n",
        encoding="utf-8",
    )
    agent = AntigravityCliAgent()
    monkeypatch.setattr(
        agent,
        "provisioner",
        RuntimeProvisioner(manager="test", login_argv=[sys.executable, str(login_script)]),
    )

    class _BusyCtx:
        async def __aenter__(self):
            raise AccountBusyError("当前有另一个账号正在运行，暂无法切换")

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(provisioning, "use_account", lambda *_a, **_kw: _BusyCtx())

    events = [ev async for ev in provisioning.stream_provision(agent, "login")]
    finished = events[-1]
    assert finished["ok"] is True
    assert any("暂无法自动激活" in (ev.get("text") or "") for ev in events if ev["type"] == "provision.output")
    assert (accounts.app_data_dir(tmp_path) / accounts.UNIFIED_TOKEN_FILE).exists() is False


@pytest.mark.asyncio
async def test_stream_provision_login_reports_failure_on_real_activation_error(tmp_path, monkeypatch):
    """P2-1 回归：非占用冲突的真实激活失败（写入失败/槽位损坏）必须报 ok=False。"""
    from app.agents.base import RuntimeProvisioner
    from app.runtime import provisioning
    from app.runtime.accounts import AccountError

    login_script = tmp_path / "fake_fail_login.py"
    login_script.write_text(
        f"import json, pathlib, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})\n"
        f"from app.agents.builtin import antigravity_accounts as accounts\n"
        f"tmp_home = pathlib.Path({str(tmp_path / 'iso-fail')!r})\n"
        f"app_dir = accounts.app_data_dir(tmp_home)\n"
        f"app_dir.mkdir(parents=True, exist_ok=True)\n"
        f"(app_dir / accounts.UNIFIED_TOKEN_FILE).write_text({json.dumps(json.dumps(TOKEN_A))}, encoding='utf-8')\n"
        f"(app_dir / accounts.UNIFIED_SESSION_FLAG).write_bytes(b'')\n"
        f"entry = accounts.snapshot_from_dir(tmp_home, sync_live=False)\n"
        f"print(f'SAVED_ACCOUNT={{entry[\"id\"]}}', flush=True)\n",
        encoding="utf-8",
    )
    agent = AntigravityCliAgent()
    monkeypatch.setattr(
        agent,
        "provisioner",
        RuntimeProvisioner(manager="test", login_argv=[sys.executable, str(login_script)]),
    )

    class _FailCtx:
        async def __aenter__(self):
            raise AccountError("切换内核账号失败，请检查登录状态")

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(provisioning, "use_account", lambda *_a, **_kw: _FailCtx())

    events = [ev async for ev in provisioning.stream_provision(agent, "login")]
    finished = events[-1]
    assert finished["ok"] is False
    assert "激活失败" in (finished.get("error") or "")


@pytest.mark.asyncio
async def test_stream_provision_login_reports_failure_when_activation_noop(tmp_path, monkeypatch):
    """P2-1 回归：use_account 返回成功但激活后目标未真正生效时，校验必须报 ok=False。"""
    from app.agents.base import RuntimeProvisioner
    from app.runtime import provisioning

    login_script = tmp_path / "fake_noop_login.py"
    login_script.write_text(
        f"import json, pathlib, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})\n"
        f"from app.agents.builtin import antigravity_accounts as accounts\n"
        f"tmp_home = pathlib.Path({str(tmp_path / 'iso-noop')!r})\n"
        f"app_dir = accounts.app_data_dir(tmp_home)\n"
        f"app_dir.mkdir(parents=True, exist_ok=True)\n"
        f"(app_dir / accounts.UNIFIED_TOKEN_FILE).write_text({json.dumps(json.dumps(TOKEN_A))}, encoding='utf-8')\n"
        f"(app_dir / accounts.UNIFIED_SESSION_FLAG).write_bytes(b'')\n"
        f"entry = accounts.snapshot_from_dir(tmp_home, sync_live=False)\n"
        f"print(f'SAVED_ACCOUNT={{entry[\"id\"]}}', flush=True)\n",
        encoding="utf-8",
    )
    agent = AntigravityCliAgent()
    monkeypatch.setattr(
        agent,
        "provisioner",
        RuntimeProvisioner(manager="test", login_argv=[sys.executable, str(login_script)]),
    )

    class _NoopCtx:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(provisioning, "use_account", lambda *_a, **_kw: _NoopCtx())

    events = [ev async for ev in provisioning.stream_provision(agent, "login")]
    finished = events[-1]
    assert finished["ok"] is False
    assert "激活校验未通过" in (finished.get("error") or "")


@pytest.mark.asyncio
async def test_stream_provision_same_account_reauth_refreshes_live_file(tmp_path, monkeypatch):
    """P1-3 回归：同一账号重新授权时，SAVED_ACCOUNT 命中当前 active 槽位，框架自动刷新 live 文件。"""
    from app.agents.base import RuntimeProvisioner
    from app.runtime import provisioning
    from db_reset import reset_database

    await reset_database()

    _seed_slot(tmp_path, TOKEN_A, unified=True)
    refreshed_token = {
        **TOKEN_A,
        "token": {**TOKEN_A["token"], "access_token": "ya29.slot-a-reauthed"},
    }
    refreshed_blob = json.dumps(refreshed_token, ensure_ascii=False).encode("utf-8")

    login_script = tmp_path / "fake_reauth_login.py"
    login_script.write_text(
        f"import pathlib, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})\n"
        f"from app.agents.builtin import antigravity_accounts as accounts\n"
        f"tmp_home = pathlib.Path({str(tmp_path / 'iso-reauth')!r})\n"
        f"app_dir = accounts.app_data_dir(tmp_home)\n"
        f"app_dir.mkdir(parents=True, exist_ok=True)\n"
        f"(app_dir / accounts.UNIFIED_TOKEN_FILE).write_bytes({refreshed_blob!r})\n"
        f"(app_dir / accounts.UNIFIED_SESSION_FLAG).write_bytes(b'')\n"
        f"entry = accounts.snapshot_from_dir(tmp_home, sync_live=False)\n"
        f"print(f'SAVED_ACCOUNT={{entry[\"id\"]}}', flush=True)\n",
        encoding="utf-8",
    )
    agent = AntigravityCliAgent()
    monkeypatch.setattr(
        agent,
        "provisioner",
        RuntimeProvisioner(manager="test", login_argv=[sys.executable, str(login_script)]),
    )

    events = [ev async for ev in provisioning.stream_provision(agent, "login")]
    finished = events[-1]
    assert finished["ok"] is True
    assert (accounts.app_data_dir(tmp_path) / accounts.UNIFIED_TOKEN_FILE).read_bytes() == refreshed_blob


@pytest.mark.asyncio
async def test_stream_provision_reauth_while_same_account_running_defers_activation(tmp_path, monkeypatch):
    """P1-1（第四轮）回归：同一指定账号正在运行时重授权，manual=True 独占校验必须推迟激活，不得误报成功激活。"""
    from app.agents.base import RuntimeProvisioner
    from app.runtime import provisioning
    from app.runtime.accounts import use_account
    from db_reset import reset_database

    await reset_database()

    slot_a, blob_a = _seed_slot(tmp_path, TOKEN_A, unified=True)
    refreshed_token = {
        **TOKEN_A,
        "token": {**TOKEN_A["token"], "access_token": "ya29.slot-a-new-while-running"},
    }
    refreshed_blob = json.dumps(refreshed_token, ensure_ascii=False).encode("utf-8")

    login_script = tmp_path / "fake_reauth_busy.py"
    login_script.write_text(
        f"import pathlib, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})\n"
        f"from app.agents.builtin import antigravity_accounts as accounts\n"
        f"tmp_home = pathlib.Path({str(tmp_path / 'iso-reauth-busy')!r})\n"
        f"app_dir = accounts.app_data_dir(tmp_home)\n"
        f"app_dir.mkdir(parents=True, exist_ok=True)\n"
        f"(app_dir / accounts.UNIFIED_TOKEN_FILE).write_bytes({refreshed_blob!r})\n"
        f"(app_dir / accounts.UNIFIED_SESSION_FLAG).write_bytes(b'')\n"
        f"entry = accounts.snapshot_from_dir(tmp_home, sync_live=False)\n"
        f"print(f'SAVED_ACCOUNT={{entry[\"id\"]}}', flush=True)\n",
        encoding="utf-8",
    )
    agent = AntigravityCliAgent()
    monkeypatch.setattr(
        agent,
        "provisioner",
        RuntimeProvisioner(manager="test", login_argv=[sys.executable, str(login_script)]),
    )

    # 模拟同一账号 slot_a 正在运行占用中
    async with use_account(agent, slot_a):
        events = [ev async for ev in provisioning.stream_provision(agent, "login")]

    finished = events[-1]
    assert finished["ok"] is True
    texts = [ev.get("text") or "" for ev in events if ev["type"] == "provision.output"]
    assert any("暂无法自动激活" in t for t in texts)
    assert not any("已自动激活账号槽位" in t for t in texts)
    # 槽位已更新，但运行期间实时文件未被修改
    assert (accounts.accounts_root() / f"{slot_a}.json").read_bytes() == refreshed_blob
    assert (accounts.app_data_dir(tmp_path) / accounts.UNIFIED_TOKEN_FILE).read_bytes() == blob_a


@pytest.mark.asyncio
async def test_stream_provision_reauth_recovers_auth_disabled_member_only(tmp_path, monkeypatch):
    """P1-2（第四轮）回归：重登仅恢复认证失效停用成员，不动管理员停用与额度冻结成员。"""
    from datetime import datetime, timedelta, timezone
    from app.agents.base import RuntimeProvisioner
    from app.db import SessionLocal
    from app.models import KernelCredentialMember
    from app.runtime import credential_broker, provisioning
    from db_reset import reset_database

    await reset_database()
    slot_a, _ = _seed_slot(tmp_path, TOKEN_A, unified=True)
    slot_b, _ = _seed_slot(tmp_path, TOKEN_B, unified=True)
    token_c = {**TOKEN_A, "id_token_email": "carol@example.com"}
    slot_c, _ = _seed_slot(tmp_path, token_c, unified=True)

    freeze_until = datetime.now(timezone.utc) + timedelta(hours=12)
    async with SessionLocal() as db:
        await credential_broker.sync_and_list_members(
            db, "antigravity-cli", AntigravityCliAgent().account_provider().list_accounts()
        )
        await credential_broker.disable_member(db, "antigravity-cli", slot_a, reason="UNAUTHENTICATED")
        await credential_broker.set_member_enabled(db, "antigravity-cli", slot_b, False)
        await credential_broker.freeze_member(db, "antigravity-cli", slot_c, duration_seconds=43200, reason="quota")

    # 分别重登 A（认证失效）、B（管理员停用）、C（额度冻结）
    agent = AntigravityCliAgent()
    for slot_ref, data in ((slot_a, TOKEN_A), (slot_b, TOKEN_B), (slot_c, token_c)):
        blob = json.dumps({**data, "token": {**data["token"], "access_token": f"NEW-{slot_ref}"}}).encode("utf-8")
        script = tmp_path / f"relogin_{slot_ref}.py"
        script.write_text(
            f"import pathlib, sys\n"
            f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})\n"
            f"from app.agents.builtin import antigravity_accounts as accounts\n"
            f"tmp_home = pathlib.Path({str(tmp_path / f'iso-{slot_ref}')!r})\n"
            f"app_dir = accounts.app_data_dir(tmp_home)\n"
            f"app_dir.mkdir(parents=True, exist_ok=True)\n"
            f"(app_dir / accounts.UNIFIED_TOKEN_FILE).write_bytes({blob!r})\n"
            f"(app_dir / accounts.UNIFIED_SESSION_FLAG).write_bytes(b'')\n"
            f"entry = accounts.snapshot_from_dir(tmp_home, sync_live=False)\n"
            f"print(f'SAVED_ACCOUNT={{entry[\"id\"]}}', flush=True)\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            agent,
            "provisioner",
            RuntimeProvisioner(manager="test", login_argv=[sys.executable, str(script)]),
        )
        events = [ev async for ev in provisioning.stream_provision(agent, "login")]
        assert events[-1]["ok"] is True

    from sqlalchemy import select
    async with SessionLocal() as db:
        rows = {
            r.slot_ref: r
            for r in (
                await db.execute(
                    select(KernelCredentialMember).where(
                        KernelCredentialMember.type_id == "antigravity-cli"
                    )
                )
            ).scalars().all()
        }
        assert rows[slot_a].state == "ready" and rows[slot_a].enabled is True
        assert rows[slot_b].enabled is False
        assert rows[slot_c].state == "frozen" and rows[slot_c].frozen_until is not None
        assert rows[slot_c].frozen_until >= freeze_until - timedelta(minutes=2)


@pytest.mark.asyncio
async def test_stream_provision_reports_error_when_saved_account_missing(tmp_path, monkeypatch):
    """P2-1（第四轮）回归：SAVED_ACCOUNT 指向不存在的槽位时必须报错 ok=False。"""
    from app.agents.base import RuntimeProvisioner
    from app.runtime import provisioning

    _seed_slot(tmp_path, TOKEN_A, unified=True)
    script = tmp_path / "fake_bad_saved.py"
    script.write_text("print('SAVED_ACCOUNT=deadbeef00001111', flush=True)\n", encoding="utf-8")
    agent = AntigravityCliAgent()
    monkeypatch.setattr(
        agent,
        "provisioner",
        RuntimeProvisioner(manager="test", login_argv=[sys.executable, str(script)]),
    )
    events = [ev async for ev in provisioning.stream_provision(agent, "login")]
    assert events[-1]["ok"] is False
    assert "不存在" in (events[-1].get("error") or "")


@pytest.mark.asyncio
async def test_stream_provision_does_not_activate_stale_slot_without_saved_account(tmp_path, monkeypatch):
    """P2-1（第四轮）回归：未输出 SAVED_ACCOUNT 且未登录时，不得静默激活历史槽位。"""
    from app.agents.base import RuntimeProvisioner
    from app.runtime import provisioning

    _seed_slot(tmp_path, TOKEN_A, unified=True)
    # 删掉实时文件，模拟「当前未登录但有历史槽位」
    (accounts.app_data_dir(tmp_path) / accounts.UNIFIED_TOKEN_FILE).unlink()
    (accounts.app_data_dir(tmp_path) / accounts.UNIFIED_SESSION_FLAG).unlink()

    script = tmp_path / "fake_no_saved.py"
    script.write_text("print('done without marker', flush=True)\n", encoding="utf-8")
    agent = AntigravityCliAgent()
    monkeypatch.setattr(
        agent,
        "provisioner",
        RuntimeProvisioner(manager="test", login_argv=[sys.executable, str(script)]),
    )
    events = [ev async for ev in provisioning.stream_provision(agent, "login")]
    assert events[-1]["ok"] is False
    assert not (accounts.app_data_dir(tmp_path) / accounts.UNIFIED_TOKEN_FILE).exists()


@pytest.mark.asyncio
async def test_stale_auth_error_does_not_disable_reauthed_member(tmp_path):
    """第五轮 P1 回归：旧任务的迟到认证错误不得停用已重新授权的账号成员。"""
    from sqlalchemy import select
    from app.db import SessionLocal
    from app.models import KernelCredentialMember
    from app.runtime import credential_broker
    from db_reset import reset_database

    await reset_database()
    slot_a, _ = _seed_slot(tmp_path, TOKEN_A, unified=True)
    agent = AntigravityCliAgent()

    async with SessionLocal() as db:
        await credential_broker.sync_and_list_members(
            db, "antigravity-cli", agent.account_provider().list_accounts()
        )
        # A、B 均在 V0（auth_revision=0）启动
        rev_v0 = 0
        # 1) A 返回认证失效 -> 成员 disabled
        await credential_broker.disable_member(
            db,
            "antigravity-cli",
            slot_a,
            reason="UNAUTHENTICATED from A",
            expected_auth_revision=rev_v0,
        )
        row = (
            await db.execute(
                select(KernelCredentialMember).where(KernelCredentialMember.slot_ref == slot_a)
            )
        ).scalars().first()
        assert row is not None and row.state == "disabled" and row.auth_revision == 0

        # 2) 用户重新授权 -> 恢复 ready 且 auth_revision 递增为 1
        assert await credential_broker.recover_auth_disabled_member(db, "antigravity-cli", slot_a) is True
        await db.refresh(row)
        assert row.state == "ready" and row.auth_revision == 1

        # 3) B 使用旧凭据（rev_v0=0）迟到返回认证失效 -> 不得停用新凭据
        await credential_broker.disable_member(
            db,
            "antigravity-cli",
            slot_a,
            reason="UNAUTHENTICATED from stale B",
            expected_auth_revision=rev_v0,
        )
        await db.refresh(row)
        assert row.state == "ready" and row.auth_revision == 1

        # 4) 即使成员当前已是 ready，再次重授权也必须递增 auth_revision
        assert await credential_broker.recover_auth_disabled_member(db, "antigravity-cli", slot_a) is False
        await db.refresh(row)
        assert row.state == "ready" and row.auth_revision == 2

        # 5) 针对新版本（rev=1）的旧错误同样被拒绝
        await credential_broker.disable_member(
            db,
            "antigravity-cli",
            slot_a,
            reason="UNAUTHENTICATED from stale V1",
            expected_auth_revision=1,
        )
        await db.refresh(row)
        assert row.state == "ready" and row.auth_revision == 2


@pytest.mark.asyncio
async def test_e2e_opencode_and_deepseek_still_persist_first_session(tmp_path, monkeypatch):
    """P1-1（第三轮）回归：真实 prepare_run -> consume_run 不得阻断 OpenCode/DeepSeek 首次会话落库。"""
    from app.agents.events import run_finished, run_started, session as session_ev, text_delta
    from app.agents.registry import get_agent
    from app.db import SessionLocal
    from app.models import AgentProfile, Conversation
    from app.runtime import service
    from app.schemas import SendMessage
    from db_reset import reset_database

    await reset_database()

    for type_id, sid in (("opencode", "ses_first_1"), ("deepseek-harness", "session-first-2")):
        async def _fake_stream(definition, ctx, run, _sid=sid):
            yield run_started(run.id)
            yield session_ev(_sid)
            yield text_delta("hello")
            yield run_finished("ok")

        monkeypatch.setattr(service, "stream_run", _fake_stream)

        async with SessionLocal() as db:
            profile = AgentProfile(name=f"test-{type_id}", type_id=type_id)
            db.add(profile)
            await db.commit()
            conv = Conversation(title="新对话", agent_profile_id=profile.id, workspace_dir=str(tmp_path))
            db.add(conv)
            await db.commit()
            conv_id = conv.id

        async with SessionLocal() as db:
            prepared = await service.prepare_run(db, conv_id, SendMessage(content="你好"))
            assert prepared.ctx.session_id is None
            _ = [ev async for ev in service.consume_run(db, prepared)]

        async with SessionLocal() as db:
            refreshed = await db.get(Conversation, conv_id)
            assert refreshed is not None
            assert refreshed.session_id == sid, f"{type_id} 首次会话 id 未落库！"
            assert get_agent(type_id).capabilities.sessions is True


@pytest.mark.asyncio
async def test_e2e_antigravity_retry_keeps_persona_and_core_memory(tmp_path, monkeypatch):
    """P1-2 端到端回归：真实 prepare_run -> consume_run 自动换号重试时保留人格与核心记忆。"""
    from app.agents.events import error as error_ev, run_finished, run_started, text_delta
    from app.db import SessionLocal
    from app.models import AgentProfile, Conversation
    from app.runtime import credential_broker, service
    from app.schemas import KernelAccountPoolUpdate, SendMessage
    from db_reset import reset_database

    await reset_database()
    _seed_slot(tmp_path, TOKEN_A, unified=True)
    _seed_slot(tmp_path, TOKEN_B, unified=True)

    seen_prompts: list[str] = []

    async def _fake_stream(definition, ctx, run):
        seen_prompts.append(ctx.prompt or "")
        yield run_started(run.id)
        if len(seen_prompts) == 1:
            yield error_ev("RESOURCE_EXHAUSTED: quota exceeded")
            yield run_finished("error")
        else:
            yield text_delta("ok from second account")
            yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", _fake_stream)

    async with SessionLocal() as db:
        await credential_broker.save_pool_config(
            db, "antigravity-cli", KernelAccountPoolUpdate(enabled=True, max_concurrent_per_member=2)
        )
        profile = AgentProfile(
            name="ag-pool",
            type_id="antigravity-cli",
            system_prompt="严格审查专家",
            core_memory="用户偏好中文简洁回答",
        )
        db.add(profile)
        await db.commit()
        conv = Conversation(title="重试测试", agent_profile_id=profile.id, workspace_dir=str(tmp_path))
        db.add(conv)
        await db.commit()
        conv_id = conv.id

    async with SessionLocal() as db:
        prepared = await service.prepare_run(db, conv_id, SendMessage(content="帮我检查这段代码"))
        _ = [ev async for ev in service.consume_run(db, prepared)]

    assert len(seen_prompts) == 2
    for idx, prompt in enumerate(seen_prompts, 1):
        assert "严格审查专家" in prompt, f"第 {idx} 次运行丢失人格"
        assert "用户偏好中文简洁回答" in prompt, f"第 {idx} 次运行丢失核心记忆"
        assert "帮我检查这段代码" in prompt


@pytest.mark.asyncio
async def test_e2e_antigravity_pool_toggle_roundtrip_replays_history(tmp_path, monkeypatch):
    """P1-2（第三轮）端到端回归：普通模式 -> 账号池 -> 普通模式，切回后必须回放中间历史。"""
    from app.agents.events import run_finished, run_started, text_delta
    from app.agents.registry import get_agent
    from app.db import SessionLocal
    from app.models import AgentProfile, Conversation
    from app.runtime import credential_broker, service
    from app.schemas import KernelAccountPoolUpdate, SendMessage
    from db_reset import reset_database

    await reset_database()
    _seed_slot(tmp_path, TOKEN_A, unified=True)
    _seed_slot(tmp_path, TOKEN_B, unified=True)
    agent = get_agent("antigravity-cli")

    captured: list[tuple[str | None, str]] = []

    async def _fake_stream(definition, ctx, run):
        captured.append((ctx.session_id, ctx.prompt or ""))
        yield run_started(run.id)
        # 通过真实适配器 parse_line 验证账号池模式会抑制 session 事件
        for ev in definition.parse_line('{"type":"init","session_id":"sid-turn"}\n', definition.create_run(ctx)):
            yield ev
        yield text_delta(f"reply-{len(captured)}")
        yield run_finished("ok")

    monkeypatch.setattr(service, "stream_run", _fake_stream)

    async with SessionLocal() as db:
        profile = AgentProfile(name="ag-toggle", type_id="antigravity-cli")
        db.add(profile)
        await db.commit()
        conv = Conversation(title="切换测试", agent_profile_id=profile.id, workspace_dir=str(tmp_path))
        db.add(conv)
        await db.commit()
        conv_id = conv.id

    # 第 1 轮：普通模式 -> 正常写入原生会话 id
    async with SessionLocal() as db:
        p1 = await service.prepare_run(db, conv_id, SendMessage(content="第一轮问题"))
        _ = [ev async for ev in service.consume_run(db, p1)]
    async with SessionLocal() as db:
        assert (await db.get(Conversation, conv_id)).session_id == "sid-turn"
        await credential_broker.save_pool_config(
            db, "antigravity-cli", KernelAccountPoolUpdate(enabled=True, max_concurrent_per_member=2)
        )

    # 第 2 轮：账号池模式 -> 清空旧原生会话 id、抑制临时 session 事件、回放第一轮历史
    async with SessionLocal() as db:
        p2 = await service.prepare_run(db, conv_id, SendMessage(content="第二轮问题"))
        assert p2.ctx.session_id is None
        _ = [ev async for ev in service.consume_run(db, p2)]
    assert "第一轮问题" in captured[1][1]
    async with SessionLocal() as db:
        assert (await db.get(Conversation, conv_id)).session_id is None
        await credential_broker.save_pool_config(
            db, "antigravity-cli", KernelAccountPoolUpdate(enabled=False, max_concurrent_per_member=2)
        )

    # 第 3 轮：切回普通模式 -> session_id 为 None，回放包含第 2 轮的完整历史
    async with SessionLocal() as db:
        p3 = await service.prepare_run(db, conv_id, SendMessage(content="第三轮问题"))
        assert p3.ctx.session_id is None
        _ = [ev async for ev in service.consume_run(db, p3)]
    assert "第二轮问题" in captured[2][1]
    assert agent.capabilities.sessions is True
