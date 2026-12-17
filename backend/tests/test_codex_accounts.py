"""Codex 多账号槽位：存档 / 切换 / 删除 / 索引容错。

这里不启动真正的 Codex 内核：直接创建假的 ``auth.json``，验证平台侧的槽位逻辑。
槽位只做「原始字节复制」，不解析其中的 token。
"""
from __future__ import annotations

import json
import sys

import pytest

from app.agents.builtin import codex_accounts as accounts

AUTH_A = {
    "auth_mode": "chatgpt",
    "tokens": {
        "account_id": "accont-aaaa-1111",
        "login_owner_id": "owner-aaaa",
        "id_token": "SECRET_ID_TOKEN_A",
        "access_token": "SECRET_ACCESS_TOKEN_A",
        "refresh_token": "SECRET_REFRESH_TOKEN_A",
    },
}
AUTH_B = {
    "auth_mode": "chatgpt",
    "tokens": {
        "account_id": "accont-bbbb-2222",
        "login_owner_id": "owner-bbbb",
        "id_token": "SECRET_ID_TOKEN_B",
        "access_token": "SECRET_ACCESS_TOKEN_B",
        "refresh_token": "SECRET_REFRESH_TOKEN_B",
    },
}
SECRETS = (
    "id_token",
    "access_token",
    "refresh_token",
    "SECRET_ID_TOKEN_A",
    "SECRET_ACCESS_TOKEN_A",
    "SECRET_REFRESH_TOKEN_A",
    "SECRET_ID_TOKEN_B",
    "SECRET_ACCESS_TOKEN_B",
    "SECRET_REFRESH_TOKEN_B",
)


def _isolate(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))


def _live_path(tmp_path):
    return tmp_path / ".codex" / "auth.json"


def _write_live(tmp_path, data: dict) -> bytes:
    blos = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    target = _live_path(tmp_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(blos)
    return blos


def _slot_path(account_id: str):
    return accounts.accounts_root() / f"{account_id}.json"


def _asin_posix() -> bool:
    return sys.platform != "win32"


def test_snapshot_creates_private_slot_and_index_without_tokens(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    blos = _write_live(tmp_path, AUTH_A)
    entry = accounts.snapshot_live()
    assert entry is not None

    slot_id = entry["id"]
    assert len(slot_id) == 16
    assert accounts.codex_home() == tmp_path / ".codex"
    assert accounts.accounts_root() == tmp_path / ".codex" / "platform-accounts"

    index_path = accounts.accounts_root() / "index.json"
    slot_path = _slot_path(slot_id)
    assert index_path.is_file() and slot_path.is_file()
    assert slot_path.read_bytes() == blos
    assert entry["label"] == f"Codex 账号 {entry['uid'][:8]}"
    assert entry["detail"] == "登录方式：chatgpt"

    index_text = index_path.read_text(encoding="utf-8")
    index = json.loads(index_text)
    assert index["version"] == 1
    assert index["live"]["uid"] == entry["uid"]
    assert index["accounts"][0]["id"] == slot_id
    for secret in SECRETS:
        assert secret not in index_text

    if _asin_posix():
        assert index_path.stat().st_mode & 0o777 == 0o600
        assert slot_path.stat().st_mode & 0o777 == 0o600
        assert accounts.accounts_root().stat().st_mode & 0o777 == 0o700


def test_relogin_same_account_overwrites_slot_instead_of_duplicating(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, AUTH_A)
    slot_id = accounts.snapshot_live()["id"]

    updated = {**AUTH_A, "last_refresh": "2026-12-17T00:00:00Z"}
    blos = _write_live(tmp_path, updated)
    assert accounts.snapshot_live()["id"] == slot_id
    assert len(accounts.list_saved()) == 1
    assert len(accounts.load_index()["accounts"]) == 1
    assert _slot_path(slot_id).read_bytes() == blos


def test_snapshot_skips_invalid_live_auth(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    # 缺失
    assert accounts.snapshot_live() is None
    assert accounts.read_live_auth() is None
    # 空文件
    target = _live_path(tmp_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"")
    assert accounts.snapshot_live() is None
    # 非 JSON 对象
    target.write_text("{not json", encoding="utf-8")
    assert accounts.snapshot_live() is None
    # tokens 不是对象
    _write_live(tmp_path, {"auth_mode": "chatgpt", "tokens": "not-a-dict"})
    assert accounts.snapshot_live() is None
    assert not (accounts.accounts_root() / "index.json").is_file()


def test_list_saved_sorts_active_first_then_saved_at_desc(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, AUTH_A)
    slot_a = accounts.snapshot_live()["id"]
    _write_live(tmp_path, AUTH_B)
    slot_b = accounts.snapshot_live()["id"]
    assert slot_a != slot_b

    saved = accounts.list_saved()
    assert [item["id"] for item in saved] == [slot_b, slot_a]
    assert saved[0]["active"] is True and saved[1]["active"] is False
    assert set(saved[0]) == {"id", "label", "detail", "active", "saved_at"}
    assert accounts.active_account() == saved[0]["label"]

    # 两个都非 active 时按 saved_at 倒序
    _live_path(tmp_path).unlink()
    index = accounts.load_index()
    for item in index["accounts"]:
        item["saved_at"] = 100 if item["id"] == slot_a else 200
    accounts.save_index(index)
    saved = accounts.list_saved()
    assert [item["id"] for item in saved] == [slot_b, slot_a]
    assert all(item["active"] is False for item in saved)
    assert accounts.active_account() is None


def test_list_saved_falls_back_to_slot_sha_when_live_uid_differs(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, AUTH_A)
    slot_id = accounts.snapshot_live()["id"]

    index = accounts.load_index()
    index["accounts"][0]["uid"] = "some-other-uid"
    accounts.save_index(index)

    saved = accounts.list_saved()
    assert len(saved) == 1 and saved[0]["active"] is True


def test_list_saved_skips_missing_or_unredable_slot_files(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, AUTH_A)
    slot_a = accounts.snapshot_live()["id"]
    _write_live(tmp_path, AUTH_B)
    slot_b = accounts.snapshot_live()["id"]

    _slot_path(slot_a).unlink()
    assert [item["id"] for item in accounts.list_saved()] == [slot_b]
    _slot_path(slot_b).write_bytes(b"")
    assert accounts.list_saved() == []


def test_activate_writes_back_bytes_atomically_and_moves_active(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    blos_a = _write_live(tmp_path, AUTH_A)
    slot_a = accounts.snapshot_live()["id"]
    blos_b = _write_live(tmp_path, AUTH_B)
    slot_b = accounts.snapshot_live()["id"]
    assert accounts.active_account() == f"Codex 账号 {AUTH_B['tokens']['account_id'][:8]}"

    assert accounts.activate(slot_a) is None
    assert _live_path(tmp_path).read_bytes() == blos_a
    assert accounts.active_account() == f"Codex 账号 {AUTH_A['tokens']['account_id'][:8]}"
    if _asin_posix():
        assert _live_path(tmp_path).stat().st_mode & 0o777 == 0o600

    accounts.activate(slot_b)
    assert _live_path(tmp_path).read_bytes() == blos_b
    assert accounts.active_account() == f"Codex 账号 {AUTH_B['tokens']['account_id'][:8]}"


def test_activate_rejects_bad_ids_and_broken_slots(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, AUTH_A)
    slot_id = accounts.snapshot_live()["id"]

    for bad in ("../../etc/paswd", "", "../" + slot_id, slot_id.upper(), "x" * 16):
        with pytest.raises(KeyError):
            accounts.activate(bad)
    with pytest.raises(KeyError):
        accounts.activate("a" * 16)

    # 槽位内容损坏
    _slot_path(slot_id).write_text("{not json", encoding="utf-8")
    with pytest.raises(KeyError):
        accounts.activate(slot_id)
    # 槽位缺失
    _slot_path(slot_id).unlink()
    with pytest.raises(KeyError):
        accounts.activate(slot_id)


def test_activate_raises_runtime_error_when_live_auth_cannot_be_written(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, AUTH_A)
    slot_id = accounts.snapshot_live()["id"]

    # 用同名目录占住 auth.json，让替换写入失败
    live = _live_path(tmp_path)
    live.unlink()
    live.mkdir()
    with pytest.raises(RuntimeError):
        accounts.activate(slot_id)


def test_remove_deletes_slot_keeps_live_and_is_idempotent(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    blos_a = _write_live(tmp_path, AUTH_A)
    slot_a = accounts.snapshot_live()["id"]
    _write_live(tmp_path, AUTH_B)
    slot_b = accounts.snapshot_live()["id"]

    accounts.remove(slot_b)
    assert [item["id"] for item in accounts.list_saved()] == [slot_a]
    assert not _slot_path(slot_b).is_file()
    assert accounts.load_index()["accounts"][0]["id"] == slot_a
    # live 不用被删槽位动到
    assert _live_path(tmp_path).is_file()

    with pytest.raises(KeyError):
        accounts.remove(slot_b)
    for bad in ("../../etc/paswd", "", slot_a.upper()):
        with pytest.raises(KeyError):
            accounts.remove(bad)

    # 槽位文件已不在：删除仍是幂等的，索引照清
    _slot_path(slot_a).unlink()
    accounts.remove(slot_a)
    assert accounts.load_index()["accounts"] == []


def test_remove_keeps_live_auth_untouched(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    blos = _write_live(tmp_path, AUTH_A)
    slot_id = accounts.snapshot_live()["id"]
    accounts.remove(slot_id)
    assert _live_path(tmp_path).read_bytes() == blos


def test_remove_fails_loudly_when_slot_cannot_be_deleted(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, AUTH_A)
    slot_id = accounts.snapshot_live()["id"]

    slot = _slot_path(slot_id)
    slot.unlink()
    slot.mkdir()  # 同名目录让 unlink 抛 OSError

    with pytest.raises(RuntimeError):
        accounts.remove(slot_id)
    assert any(item["id"] == slot_id for item in accounts.load_index()["accounts"])


def test_corrupt_index_returns_empty_list_and_gets_rewritten(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, AUTH_A)
    accounts.snapshot_live()
    index_path = accounts.accounts_root() / "index.json"

    for bad_json in ("{not json", "[]", '{"accounts": "oops"}', '{"accounts": [1, {"id": "bad"}]}'):
        index_path.write_text(bad_json, encoding="utf-8")
        assert accounts.load_index()["accounts"] == []
        assert accounts.list_saved() == []
        assert accounts.active_account() is None

    _write_live(tmp_path, AUTH_B)
    entry = accounts.snapshot_live()
    assert entry is not None
    assert len(accounts.load_index()["accounts"]) == 1
