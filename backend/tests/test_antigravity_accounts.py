"""Antigravity CLI 多账号槽位：存档 / 切换 / 删除 / 统一标记同步 / 索引容错。

全部在临时 HOME 下运行，不碰真实 ``~/.gemini/antigravity-cli`` 或真实登录态。
槽位只做「原始字节复制」，索引绝不落盘任何 token 明文。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.agents.builtin import antigravity_accounts as accounts

TOKEN_A = {
    "token": {
        "access_token": "SECRET_ACCESS_TOKEN_A",
        "refresh_token": "SECRET_REFRESH_TOKEN_A",
        "token_type": "Bearer",
        "expiry": "2099-01-01T00:00:00Z",
    },
    "auth_method": "consumer",
    "id_token_email": "alice@example.com",
    "user_tier": "consumer",
}

TOKEN_B = {
    "token": {
        "access_token": "SECRET_ACCESS_TOKEN_B",
        "refresh_token": "SECRET_REFRESH_TOKEN_B",
        "token_type": "Bearer",
        "expiry": "2099-01-01T00:00:00Z",
    },
    "auth_method": "consumer",
    "id_token_email": "bob@example.com",
    "user_tier": "pro",
    "id_token_hd": "example.com",
}

SECRETS = (
    "access_token",
    "refresh_token",
    "SECRET_ACCESS_TOKEN_A",
    "SECRET_REFRESH_TOKEN_A",
    "SECRET_ACCESS_TOKEN_B",
    "SECRET_REFRESH_TOKEN_B",
)


def _isolate(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


def _write_live(
    tmp_path: Path, data: dict, *, unified: bool = True, home: Path | None = None
) -> bytes:
    root = accounts.app_data_dir(home or tmp_path)
    root.mkdir(parents=True, exist_ok=True)
    blob = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fname = accounts.UNIFIED_TOKEN_FILE if unified else accounts.STANDARD_TOKEN_FILE
    (root / fname).write_bytes(blob)
    flag = root / accounts.UNIFIED_SESSION_FLAG
    if unified:
        flag.write_bytes(b"")
    elif flag.exists():
        flag.unlink()
    return blob


def _slot_path(account_id: str) -> Path:
    return accounts.accounts_root() / f"{account_id}.json"


def _is_posix() -> bool:
    return sys.platform != "win32"


def test_snapshot_creates_private_slot_and_index_without_tokens(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    blob = _write_live(tmp_path, TOKEN_A, unified=True)
    entry = accounts.snapshot_live()
    assert entry is not None

    slot_id = entry["id"]
    assert len(slot_id) == 16
    assert accounts.accounts_root() == tmp_path / ".gemini" / "antigravity-cli" / "platform-accounts"
    assert entry["label"] == "alice@example.com"
    assert entry["detail"] == "方式：consumer · consumer"
    assert entry["unified"] is True
    assert entry["token_file"] == accounts.UNIFIED_TOKEN_FILE

    index_path = accounts.accounts_root() / "index.json"
    slot_path = _slot_path(slot_id)
    assert index_path.is_file() and slot_path.is_file()
    assert slot_path.read_bytes() == blob

    index_text = index_path.read_text(encoding="utf-8")
    index = json.loads(index_text)
    assert index["version"] == 1
    assert index["accounts"][0]["id"] == slot_id
    for secret in SECRETS:
        assert secret not in index_text

    if _is_posix():
        assert index_path.stat().st_mode & 0o777 == 0o600
        assert slot_path.stat().st_mode & 0o777 == 0o600
        assert accounts.accounts_root().stat().st_mode & 0o777 == 0o700


def test_snapshot_from_isolated_temp_home_archives_and_syncs_live(monkeypatch, tmp_path):
    real_home = tmp_path / "real"
    temp_home = tmp_path / "login-tmp"
    real_home.mkdir()
    temp_home.mkdir()
    _isolate(monkeypatch, real_home)

    # 先存一个账号 A
    _write_live(real_home, TOKEN_A, unified=True)
    slot_a = accounts.snapshot_live()["id"]

    # 在隔离临时 HOME 登录账号 B，存档并同步回真实 live
    blob_b = _write_live(temp_home, TOKEN_B, unified=True, home=temp_home)
    entry_b = accounts.snapshot_from_dir(temp_home, sync_live=True)
    assert entry_b is not None
    assert entry_b["id"] != slot_a
    assert entry_b["label"] == "bob@example.com"

    live_path = accounts.app_data_dir(real_home) / accounts.UNIFIED_TOKEN_FILE
    assert live_path.read_bytes() == blob_b
    assert (accounts.app_data_dir(real_home) / accounts.UNIFIED_SESSION_FLAG).is_file()
    saved = accounts.list_saved()
    assert [item["id"] for item in saved] == [entry_b["id"], slot_a]
    assert saved[0]["active"] is True and saved[1]["active"] is False


def test_relogin_same_account_overwrites_slot_instead_of_duplicating(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, TOKEN_A, unified=True)
    slot_id = accounts.snapshot_live()["id"]

    refreshed = {
        **TOKEN_A,
        "token": {**TOKEN_A["token"], "access_token": "SECRET_ACCESS_TOKEN_A_V2"},
    }
    blob = _write_live(tmp_path, refreshed, unified=True)
    assert accounts.snapshot_live()["id"] == slot_id
    assert len(accounts.list_saved()) == 1
    assert _slot_path(slot_id).read_bytes() == blob


def test_snapshot_skips_invalid_live_auth_and_never_scans_platform_accounts(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    assert accounts.snapshot_live() is None

    root = accounts.app_data_dir(tmp_path)
    root.mkdir(parents=True, exist_ok=True)
    (root / accounts.STANDARD_TOKEN_FILE).write_text("{not json", encoding="utf-8")
    assert accounts.snapshot_live() is None
    (root / accounts.STANDARD_TOKEN_FILE).unlink()

    # 仅存在槽位目录里的文件，删掉 live 后不应把槽位文件自扫成 live。
    _write_live(tmp_path, TOKEN_A, unified=True)
    accounts.snapshot_live()
    (root / accounts.UNIFIED_TOKEN_FILE).unlink()
    (root / accounts.UNIFIED_SESSION_FLAG).unlink()
    assert accounts.read_live_token() is None
    assert accounts.read_credentials() is None


def test_activate_switches_bytes_and_syncs_unified_session_flag(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    blob_unified = _write_live(tmp_path, TOKEN_A, unified=True)
    slot_a = accounts.snapshot_live()["id"]

    # 账号 B 以非统一模式落盘
    root = accounts.app_data_dir(tmp_path)
    (root / accounts.UNIFIED_TOKEN_FILE).unlink()
    blob_std = _write_live(tmp_path, TOKEN_B, unified=False)
    slot_b = accounts.snapshot_live()["id"]

    assert accounts.active_account() == "bob@example.com"
    assert not (root / accounts.UNIFIED_SESSION_FLAG).exists()

    # 切回统一模式账号 A：写 unified 文件并补回 unified-session 标记
    accounts.activate(slot_a)
    assert (root / accounts.UNIFIED_TOKEN_FILE).read_bytes() == blob_unified
    assert (root / accounts.UNIFIED_SESSION_FLAG).is_file()
    assert accounts.active_account() == "alice@example.com"

    # 切回非统一模式账号 B：写 standard 文件并移除 unified-session 标记
    accounts.activate(slot_b)
    assert (root / accounts.STANDARD_TOKEN_FILE).read_bytes() == blob_std
    assert not (root / accounts.UNIFIED_SESSION_FLAG).exists()
    assert accounts.active_account() == "bob@example.com"


def test_activate_rejects_bad_ids_and_broken_slots(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, TOKEN_A, unified=True)
    slot_id = accounts.snapshot_live()["id"]

    for bad in ("../../etc/passwd", "", "../" + slot_id, slot_id.upper(), "x" * 16):
        with pytest.raises(KeyError):
            accounts.activate(bad)
    with pytest.raises(KeyError):
        accounts.activate("a" * 16)

    _slot_path(slot_id).write_text("{not json", encoding="utf-8")
    with pytest.raises(KeyError):
        accounts.activate(slot_id)


def test_remove_deletes_slot_keeps_live_and_is_idempotent(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, TOKEN_A, unified=True)
    slot_a = accounts.snapshot_live()["id"]
    blob_b = _write_live(tmp_path, TOKEN_B, unified=True)
    slot_b = accounts.snapshot_live()["id"]

    accounts.remove(slot_b)
    assert [item["id"] for item in accounts.list_saved()] == [slot_a]
    assert not _slot_path(slot_b).is_file()
    # 当前 live 凭据不被删除操作影响
    assert (accounts.app_data_dir(tmp_path) / accounts.UNIFIED_TOKEN_FILE).read_bytes() == blob_b

    with pytest.raises(KeyError):
        accounts.remove(slot_b)
    for bad in ("../../etc/passwd", "", slot_a.upper()):
        with pytest.raises(KeyError):
            accounts.remove(bad)

    # 槽位文件已丢失时删除仍保持幂等
    _slot_path(slot_a).unlink()
    accounts.remove(slot_a)
    assert accounts.load_index()["accounts"] == []


def test_corrupt_index_returns_empty_list_and_recovers(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _write_live(tmp_path, TOKEN_A, unified=True)
    accounts.snapshot_live()
    index_path = accounts.accounts_root() / "index.json"

    for bad_json in ("{not json", "[]", '{"accounts": "oops"}', '{"accounts": [1, {"id": "bad"}]}'):
        index_path.write_text(bad_json, encoding="utf-8")
        assert accounts.load_index()["accounts"] == []
        assert accounts.list_saved() == []
        assert accounts.active_account() is None

    _write_live(tmp_path, TOKEN_B, unified=True)
    entry = accounts.snapshot_live()
    assert entry is not None
    assert len(accounts.list_saved()) == 1


def test_capture_rejects_stale_refresh_when_slot_already_updated(monkeypatch, tmp_path):
    """真 CAS 回归：A、B 同时以 v0 启动，A 先刷成 fresh，B 后带 stale 必须被拒绝。"""
    _isolate(monkeypatch, tmp_path)
    blob_v0 = _write_live(tmp_path, TOKEN_A, unified=True)
    slot_a = accounts.snapshot_live()["id"]
    base_sha = accounts._sha_bytes(blob_v0)

    cand_fresh = tmp_path / "cand-fresh.json"
    cand_stale = tmp_path / "cand-stale.json"
    fresh_blob = json.dumps(
        {**TOKEN_A, "token": {**TOKEN_A["token"], "access_token": "FRESH_TOKEN"}}
    ).encode("utf-8")
    stale_blob = json.dumps(
        {**TOKEN_A, "token": {**TOKEN_A["token"], "access_token": "STALE_TOKEN"}}
    ).encode("utf-8")
    cand_fresh.write_bytes(fresh_blob)
    cand_stale.write_bytes(stale_blob)

    assert accounts.capture_slot_bytes(slot_a, cand_fresh, base_sha) is True
    assert _slot_path(slot_a).read_bytes() == fresh_blob

    # B 持有的是基于 v0 的另一份刷新结果，此时磁盘已是 fresh，必须拒绝覆盖
    assert accounts.capture_slot_bytes(slot_a, cand_stale, base_sha) is False
    assert _slot_path(slot_a).read_bytes() == fresh_blob


def test_capture_rejects_mismatched_account_identity(monkeypatch, tmp_path):
    """身份校验回归：候选凭据是账号 B，不允许回写进账号 A 的槽位。"""
    _isolate(monkeypatch, tmp_path)
    blob_a = _write_live(tmp_path, TOKEN_A, unified=True)
    slot_a = accounts.snapshot_live()["id"]
    base_sha = accounts._sha_bytes(blob_a)

    wrong_cand = tmp_path / "cand-bob.json"
    wrong_cand.write_bytes(json.dumps(TOKEN_B).encode("utf-8"))

    assert accounts.capture_slot_bytes(slot_a, wrong_cand, base_sha) is False
    assert _slot_path(slot_a).read_bytes() == blob_a


def test_concurrent_snapshot_preserves_all_accounts_in_index(monkeypatch, tmp_path):
    """索引锁回归：多个线程同时归档不同账号，index.json 不得丢失任何条目。"""
    import concurrent.futures

    _isolate(monkeypatch, tmp_path)
    homes: list[Path] = []
    for i in range(6):
        h = tmp_path / f"login-{i}"
        token = {
            **TOKEN_A,
            "id_token_email": f"user{i}@example.com",
            "token": {**TOKEN_A["token"], "access_token": f"TOK_{i}"},
        }
        _write_live(h, token, unified=True, home=h)
        homes.append(h)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda h: accounts.snapshot_from_dir(h, sync_live=False), homes))

    assert all(r is not None for r in results)
    saved = accounts.list_saved()
    labels = {item["label"] for item in saved}
    assert labels == {f"user{i}@example.com" for i in range(6)}


def test_relogin_and_capture_keep_slot_and_index_sha_consistent(monkeypatch, tmp_path):
    """P1-3 回归：同槽位重新登录归档与后台 CAS 回写共用同一锁顺序，索引摘要与文件始终一致。"""
    import concurrent.futures

    _isolate(monkeypatch, tmp_path)
    blob_v0 = _write_live(tmp_path, TOKEN_A, unified=True)
    slot_id = accounts.snapshot_live()["id"]
    base_sha = accounts._sha_bytes(blob_v0)

    # 准备重登的新凭据和旧运行候选凭据
    relogin_home = tmp_path / "relogin-home"
    relogin_token = {**TOKEN_A, "token": {**TOKEN_A["token"], "access_token": "RELOGIN_FRESH"}}
    _write_live(relogin_home, relogin_token, unified=True, home=relogin_home)

    cand_path = tmp_path / "cand-old-refresh.json"
    cand_token = {**TOKEN_A, "token": {**TOKEN_A["token"], "access_token": "OLD_REFRESH"}}
    cand_path.write_bytes(json.dumps(cand_token).encode("utf-8"))

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(accounts.snapshot_from_dir, relogin_home, sync_live=False)
        f2 = pool.submit(accounts.capture_slot_bytes, slot_id, cand_path, base_sha)
        f1.result()
        f2.result()

    disk_sha = accounts._sha_bytes(_slot_path(slot_id).read_bytes())
    index_entry = next(item for item in accounts.load_index()["accounts"] if item["id"] == slot_id)
    assert index_entry["sha256"] == disk_sha
