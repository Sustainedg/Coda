"""T04：Codex 账号池隔离物化（CODEX_HOME + CAS 回写 + 报错分类）。

覆盖手册 T04 的必写测试，全部用临时 CODEX_HOME，绝不碰真实 ``~/.codex``。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.agents.builtin import codex_accounts
from app.agents.builtin.codex import CodexAgent


def _seed_slot(home: Path, uid: str) -> tuple[str, bytes]:
    """在临时 CODEX_HOME 下建一个槽位，返回 (account_id, blob)。"""
    root = home / "platform-accounts"
    root.mkdir(parents=True, exist_ok=True)
    blob = json.dumps({"tokens": {"account_id": uid}, "auth_mode": "api"}).encode("utf-8")
    account_id = hashlib.sha256(uid.encode("utf-8")).hexdigest()[:16]
    (root / f"{account_id}.json").write_bytes(blob)
    index = {
        "version": 1,
        "live": None,
        "accounts": [
            {
                "id": account_id,
                "uid": uid,
                "label": f"Codex 账号 {uid}",
                "detail": None,
                "saved_at": 1,
                "file": f"{account_id}.json",
                "sha256": hashlib.sha256(blob).hexdigest(),
            }
        ],
    }
    (root / "index.json").write_text(json.dumps(index), encoding="utf-8")
    return account_id, blob


@pytest.fixture(autouse=True)
def _temp_codex_home(monkeypatch, tmp_path):
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    yield home


def test_materialize_with_and_without_home_dir(tmp_path):
    home = Path(__import__("os").environ["CODEX_HOME"])
    account_id, blob = _seed_slot(home, "uid-1")
    # 真实登录态放一份旧的，确认不被改动
    live = home / "auth.json"
    live.write_bytes(b'{"tokens":{"account_id":"REAL"}}')
    real_before = live.read_bytes()

    provider = CodexAgent().account_provider()

    # 1) 提供 home_dir：写到 home_dir/auth.json
    home_dir = tmp_path / "iso-home"
    home_dir.mkdir()
    mount = provider.materialize(account_id, run_dir=tmp_path / "run1", home_dir=home_dir)
    assert (home_dir / "auth.json").read_bytes() == blob
    assert mount.base_sha256 == hashlib.sha256(blob).hexdigest()
    assert mount.env["CODEX_HOME"] == str(home_dir)

    # 2) 不提供 home_dir：写到 run_dir/codex-home/auth.json
    run_dir = tmp_path / "run2"
    run_dir.mkdir()
    mount2 = provider.materialize(account_id, run_dir=run_dir, home_dir=None)
    assert (run_dir / "codex-home" / "auth.json").read_bytes() == blob
    assert mount2.env["CODEX_HOME"] == str(run_dir / "codex-home")

    # 真实登录态始终未被改动
    assert live.read_bytes() == real_before


def test_capture_is_cas_guarded(tmp_path):
    home = Path(__import__("os").environ["CODEX_HOME"])
    account_id, blob = _seed_slot(home, "uid-1")
    provider = CodexAgent().account_provider()
    base_sha = hashlib.sha256(blob).hexdigest()

    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    home_a.mkdir()
    home_b.mkdir()
    provider.materialize(account_id, run_dir=tmp_path / "ra", home_dir=home_a)
    provider.materialize(account_id, run_dir=tmp_path / "rb", home_dir=home_b)

    # A 运行中刷新了 token
    refreshed = json.dumps({"tokens": {"account_id": "uid-1", "refresh": "new"}}).encode("utf-8")
    (home_a / "auth.json").write_bytes(refreshed)
    assert codex_accounts.capture_slot_bytes(account_id, home_a / "auth.json", base_sha) is True
    slot = home / "platform-accounts" / f"{account_id}.json"
    assert slot.read_bytes() == refreshed

    # B 未刷新，capture 必须跳过、不覆盖 A 的新 token
    assert codex_accounts.capture_slot_bytes(account_id, home_b / "auth.json", base_sha) is False
    assert slot.read_bytes() == refreshed


def test_classify_failure():
    provider = CodexAgent().account_provider()
    assert provider.classify_failure("anything", status_code=429).kind == "quota"
    assert provider.classify_failure("usage_limit_reached").kind == "quota"
    assert provider.classify_failure("whatever", status_code=401).kind == "auth"
    assert provider.classify_failure("refresh_token_reused").kind == "auth"
    assert provider.classify_failure("network timeout", status_code=None) is None
