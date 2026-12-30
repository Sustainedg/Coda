"""T05：CodeBuddy 账号池隔离物化（fake HOME + auth 子树 + CAS 回写 + 报错分类）。

全部在临时 HOME 下运行，不碰真实 ``~/.codebuddy`` 或真实登录态。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.agents.builtin import codebuddy_accounts as accounts
from app.agents.builtin.codebuddy_cli import CodeBuddyCliAgent

LIVE_NAME = "Tencent-Cloud.coding-copilot.info"
ACCOUNT_A = {"userId": "u-a", "userName": "Alice", "enterpriseId": "e-1", "enterpriseName": "Tencent"}
ACCOUNT_B = {"userId": "u-b", "userName": "Bob", "enterpriseId": "e-2", "enterpriseName": "Acme"}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for key in (
        "CODEBUDDY_CONFIG_DIR",
        "CODEBUDDY_API_KEY",
        "CODEBUDDY_AUTH_TOKEN",
        "CODEBUDDY_CREDENTIALS_IN_MEMORY",
    ):
        monkeypatch.delenv(key, raising=False)
    yield tmp_path


def _write_live(blob: bytes) -> None:
    root = accounts.auth_store_dir()
    root.mkdir(parents=True, exist_ok=True)
    (root / LIVE_NAME).write_bytes(blob)


def _make_slot(blob: bytes, account: dict) -> str:
    _write_live(blob)
    slot = accounts.snapshot_live(account)
    assert slot
    return slot


def test_materialize_writes_isolated_auth(tmp_path):
    slot = _make_slot(b"session-A", ACCOUNT_A)
    real_auth = accounts.auth_store_dir() / LIVE_NAME
    real_before = real_auth.read_bytes()

    provider = CodeBuddyCliAgent().account_provider()
    blob, _, auth_file = accounts.read_slot_bytes(slot)

    run_dir = tmp_path / "run1"
    run_dir.mkdir()
    mount = provider.materialize(slot, run_dir=run_dir, home_dir=None)

    fake_home = run_dir / "fake-home"
    written = accounts.auth_store_dir(fake_home) / auth_file
    assert written.read_bytes() == blob
    assert mount.base_sha256 == hashlib.sha256(blob).hexdigest()
    assert mount.env["HOME"] == str(fake_home)
    # 真实登录态未被改动
    assert real_auth.read_bytes() == real_before


def test_two_slots_materialize_independently(tmp_path):
    slot_a = _make_slot(b"session-A", ACCOUNT_A)
    slot_b = _make_slot(b"session-B", ACCOUNT_B)
    provider = CodeBuddyCliAgent().account_provider()

    run_a = tmp_path / "ra"
    run_b = tmp_path / "rb"
    run_a.mkdir()
    run_b.mkdir()
    provider.materialize(slot_a, run_dir=run_a, home_dir=None)
    provider.materialize(slot_b, run_dir=run_b, home_dir=None)

    _, _, fname = accounts.read_slot_bytes(slot_a)
    assert (accounts.auth_store_dir(run_a / "fake-home") / fname).read_bytes() == b"session-A"
    assert (accounts.auth_store_dir(run_b / "fake-home") / fname).read_bytes() == b"session-B"


def test_capture_is_cas_guarded(tmp_path):
    slot = _make_slot(b"session-A", ACCOUNT_A)
    provider = CodeBuddyCliAgent().account_provider()
    blob, base_sha, auth_file = accounts.read_slot_bytes(slot)

    run_a = tmp_path / "ra"
    run_b = tmp_path / "rb"
    run_a.mkdir()
    run_b.mkdir()
    provider.materialize(slot, run_dir=run_a, home_dir=None)
    provider.materialize(slot, run_dir=run_b, home_dir=None)

    fname = auth_file
    refreshed = b"session-A-refreshed"
    (accounts.auth_store_dir(run_a / "fake-home") / fname).write_bytes(refreshed)
    assert accounts.capture_slot_bytes(slot, accounts.auth_store_dir(run_a / "fake-home") / fname, base_sha) is True
    slot_file = accounts.accounts_root() / f"{slot}.info"
    assert slot_file.read_bytes() == refreshed

    # 未刷新的 run_b 不覆盖
    assert accounts.capture_slot_bytes(slot, accounts.auth_store_dir(run_b / "fake-home") / fname, base_sha) is False
    assert slot_file.read_bytes() == refreshed


def test_classify_failure():
    provider = CodeBuddyCliAgent().account_provider()
    assert provider.classify_failure("积分不足，请充值").kind == "quota"
    assert provider.classify_failure("x", status_code=429).kind == "quota"
    assert provider.classify_failure("Authentication required. Please use /login command to sign in to your account").kind == "auth"
    assert provider.classify_failure("SyntaxError: unexpected token", status_code=None) is None
