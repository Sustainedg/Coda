"""Codex 的多账号槽位（平台侧的「登录快照」）。

Codex 一次只保留一份登录态：``<codex_home()>/auth.json``，再登录另一个账号会直接覆盖它。
平台支持「登录几个账号、随意切换」的做法很直接：

1. 每次登录成功后，把 Codex 写出的 ``auth.json`` 字节**原样复制**到槽位目录；
2. 切换时把选定槽位的字节**原样写回**真实的 ``auth.json``；
3. ``auth.json`` 是 Codex 的登录凭据本体，平台只做「原始字节复制」，不解析其中的 token。

槽位目录放在真实 Codex 家目录下（``CODEX_HOME`` 优先，否则 ``~/.codex``）：
``<codex_home()>/platform-accounts/`` —— ``index.json`` 记账号元数据，``<槽位 id>.json`` 存字节。

已知边界：

* **正在跑的对话不会中途换号**：一次运行启动时读一次隔离家里的 ``auth.json``，切换只影响之后
  启动的运行（``skill_mount`` 每轮复制一次 ``auth.json``）；
* 索引只存元数据，不含任何 token；槽位文件仍受本机磁盘权限保护（0600），但它是可复制的登录
  凭据，别外传。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

#: 平台自己的槽位目录名（放在 Codex 家目录下）。
_ACCOUNTS_DIRNAME = "platform-accounts"
_INDEX_FILE = "index.json"
_INDEX_VERSION = 1

#: 槽位 id 只允许 16 位小写十六进（防路径穿越）。
_ACCOUNT_ID_RE = re.compile(r"^[0-9a-f]{16}$")

#: 槽位级进程锁：并发运行的多个会话回写同一槽位时串行化，避免旧值覆盖新值。
_slot_locks_guard = threading.Lock()
_slot_locks: dict[str, threading.Lock] = {}


def _slot_lock(account_id: str) -> threading.Lock:
    with _slot_locks_guard:
        return _slot_locks.setdefault(account_id, threading.Lock())


# --------------------------------------------------------------------------- 路径


def codex_home() -> Path:
    """Codex 家目录：``CODEX_HOME`` 优先，否则 ``~/.codex``（与 ``codex.py`` 同源）。"""
    override = os.environ.get("CODEX_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".codex"


def accounts_root() -> Path:
    """保存账号槽位的目录（真实 Codex 家目录，绝不放临时目录）。"""
    return codex_home() / _ACCOUNTS_DIRNAME


def _index_path() -> Path:
    return accounts_root() / _INDEX_FILE


def _live_auth_path() -> Path:
    return codex_home() / "auth.json"


def _prepare_accounts_root() -> Path:
    root = accounts_root()
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def _sha_bytes(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def _valid_account_id(account_id: Any) -> bool:
    return isinstance(account_id, str) and bool(_ACCOUNT_ID_RE.match(account_id))


# --------------------------------------------------------------------------- 索引


def _empty_index() -> dict[str, Any]:
    return {"version": _INDEX_VERSION, "live": None, "accounts": []}


def load_index() -> dict[str, Any]:
    """读槽位索引；缺失 / 损坏 / 结构异常都当空索引（不能让坏文件挡住展示）。"""
    try:
        data = json.loads(_index_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return _empty_index()
    if not isinstance(data, dict):
        return _empty_index()
    accounts = data.get("accounts")
    if not isinstance(accounts, list):
        accounts = []
    live = data.get("live")
    return {
        "version": _INDEX_VERSION,
        "live": live if isinstance(live, dict) else None,
        "accounts": [
            entry
            for entry in accounts
            if isinstance(entry, dict) and _valid_account_id(entry.get("id"))
        ],
    }


def _write_bytes_atomic(target: Path, blob: bytes) -> None:
    """原子写字节（0600）：临时文件放同目录，写完设权限再替换。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_bytes(blob)
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        os.replace(temp, target)
    except OSError:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
        raise


def save_index(index: dict[str, Any]) -> None:
    """原子写索引（0600）：中途失败也不会留下半截 JSON。"""
    try:
        _prepare_accounts_root()
    except OSError as exc:
        raise RuntimeError(f"无法创建账号槽位目录（{exc}），请检查 Codex 家目录权限") from exc
    payload = json.dumps(index, ensure_ascii=False, indent=2) + "\n"
    try:
        _write_bytes_atomic(_index_path(), payload.encode("utf-8"))
    except OSError as exc:
        raise RuntimeError(f"无法写入账号槽位索引（{exc}），请检查目录权限") from exc


# --------------------------------------------------------------------------- 读取


def read_live_auth() -> bytes | None:
    """读当前 ``codex_home()/auth.json`` 的原始字节；缺失或空返回 ``None``。

    读权限等 IO 错误不静默吞掉：抛 ``RuntimeError`` 让调用方显式处理。
    """
    target = _live_auth_path()
    try:
        if not target.is_file():
            return None
        blos = target.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"无法读取 Codex 登录凭据（{exc}），请检查文件权限") from exc
    if not blos:
        return None
    return blos


def _parse_auth(blob: bytes) -> dict[str, Any] | None:
    """解析 ``auth.json`` 字节；不是合法 JSON 对象返回 ``None``。"""
    try:
        text = blob.decode("utf-8")
        data = json.loads(text)
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _uid_from_data(data: dict[str, Any]) -> str:
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        return ""
    for name in ("account_id", "login_owner_id"):
        value = tokens.get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _meta_from_auth(blob: bytes, data: dict[str, Any]) -> dict[str, Any]:
    """从 ``auth.json`` 字节与解析结果算槽位元数据（不含 token）。"""
    uid = _uid_from_data(data)
    if not uid:
        uid = _sha_bytes(blob)[:16]
    account_id = _sha_bytes(uid.encode("utf-8"))[:16]
    auth_mode = data.get("auth_mode")
    detail = (
        f"登录方式：{str(auth_mode).strip()}"
        if isinstance(auth_mode, str) and auth_mode.strip()
        else None
    )
    return {
        "id": account_id,
        "uid": uid,
        "label": f"Codex 账号 {uid[:8]}",
        "detail": detail,
        "saved_at": int(time.time()),
        "file": f"{account_id}.json",
        "sha256": _sha_bytes(blob),
    }


# --------------------------------------------------------------------------- 槽位操作


def snapshot_live() -> dict[str, Any] | None:
    """把当前 ``auth.json`` 存成槽位并返回条目；无有效登录态返回 ``None``。

    同一账号重复登录会覆盖同一槽位（槽位 id 由 uid 决定），不会越攒越多。
    写盘失败抛 ``RuntimeError``，不静默丢。
    """
    blos = read_live_auth()
    if blos is None:
        return None
    data = _parse_auth(blos)
    if data is None:
        return None
    if not isinstance(data.get("tokens"), dict):
        return None

    meta = _meta_from_auth(blos, data)
    try:
        root = _prepare_accounts_root()
    except OSError as exc:
        raise RuntimeError(f"无法创建账号槽位目录（{exc}），请检查 Codex 家目录权限") from exc
    try:
        _write_bytes_atomic(root / meta["file"], blos)
    except OSError as exc:
        raise RuntimeError(f"无法写入账号槽位文件（{exc}），请检查目录权限") from exc

    index = load_index()
    others = [item for item in index["accounts"] if item.get("id") != meta["id"]]
    index["accounts"] = [meta, *others]
    index["live"] = {
        "uid": meta["uid"],
        "saved_at": meta["saved_at"],
        "sha256": meta["sha256"],
    }
    save_index(index)
    return meta


def list_saved() -> list[dict[str, Any]]:
    """已保存的账号（带 ``active``）；槽位文件丢失 / 空 / 不可读的条目会被忽略。"""
    index = load_index()
    live = None
    try:
        live = read_live_auth()
    except RuntimeError:
        live = None
    live_uid = ""
    live_sha = ""
    if live is not None:
        live_data = _parse_auth(live)
        if live_data is not None:
            live_uid = _uid_from_data(live_data)
        live_sha = _sha_bytes(live)

    saved: list[dict[str, Any]] = []
    for entry in index["accounts"]:
        account_id = entry["id"]
        slot = accounts_root() / f"{account_id}.json"
        try:
            if not slot.is_file():
                continue
            blos = slot.read_bytes()
        except OSError:  # noqa: PERF203 - 单个槽位不可读不影响其它槽位
            continue
        if not blos:
            continue
        active = bool(live_uid and entry.get("uid") == live_uid)
        if not active and live_sha:
            active = _sha_bytes(blos) == live_sha
        saved.append(
            {
                "id": account_id,
                "label": str(entry.get("label") or f"Codex 账号 {account_id[:8]}"),
                "detail": entry.get("detail") if isinstance(entry.get("detail"), str) else None,
                "active": active,
                "saved_at": float(entry.get("saved_at") or 0),
            }
        )
    saved.sort(key=lambda item: (not item["active"], -item["saved_at"]))
    return saved


def active_account() -> str | None:
    """当前实时登录态对应的槽位 label；没有匹配槽位时返回 ``None``。"""
    for entry in list_saved():
        if entry["active"]:
            return str(entry["label"])
    return None


def activate(account_id: str) -> None:
    """把指定槽位的 ``auth.json`` 字节原样写回当前 Codex 登录态。

    标识非法 / 不存在 / 槽位损坏抛 ``KeyError``；目录或文件写不了抛 ``RuntimeError``。
    """
    if not _valid_account_id(account_id):
        raise KeyError("账号槽位标识不合规")
    entry = next(
        (item for item in load_index()["accounts"] if item.get("id") == account_id), None
    )
    if entry is None:
        raise KeyError("找不到该账号槽位")
    slot = accounts_root() / f"{account_id}.json"
    try:
        blos = slot.read_bytes()
    except OSError as exc:
        raise KeyError("账号槽位文件不存在或无法读取") from exc
    if not blos or _parse_auth(blos) is None:
        raise KeyError("账号槽位文件为空或内容不合规，无法切换")

    target = _live_auth_path()
    try:
        codex_home().mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"无法创建 Codex 家目录（{exc}），请检查目录权限") from exc
    try:
        _write_bytes_atomic(target, blos)
    except OSError as exc:
        raise RuntimeError(
            f"无法写入 Codex 登录凭据（{exc}），账号切换未生效，请检查目录权限"
        ) from exc


def remove(account_id: str) -> None:
    """删除一个槽位；标识非法 / 不存在抛 ``KeyError``，删不掉抛 ``RuntimeError``。

    **不动 live ``auth.json``**：当前正在用的登录态不受影响，只是不再归档为槽位。
    槽位里是可复制的登录凭据，删不掉时必须报错，避免界面已删、磁盘还在。
    """
    if not _valid_account_id(account_id):
        raise KeyError("账号槽位标识不合规")
    index = load_index()
    entry = next(
        (item for item in index["accounts"] if item.get("id") == account_id), None
    )
    if entry is None:
        raise KeyError("找不到该账号槽位")
    slot = accounts_root() / f"{account_id}.json"
    try:
        slot.unlink()
    except FileNotFoundError:
        pass  # 文件已不在：删除本来就是幂等的
    except OSError as exc:
        raise RuntimeError(f"无法删除账号槽位（{exc}），请检查文件权限") from exc
    index["accounts"] = [
        item for item in index["accounts"] if item.get("id") != account_id
    ]
    save_index(index)


# --------------------------------------------------------------------------- 隔离物化 / CAS 回写（账号池用）


def read_slot_bytes(account_id: str) -> tuple[bytes, str]:
    """读槽位 ``auth.json`` 原始字节与 sha256；缺失 / 损坏 / 不合规抛 ``KeyError``。"""
    if not _valid_account_id(account_id):
        raise KeyError("账号槽位标识不合规")
    slot = accounts_root() / f"{account_id}.json"
    try:
        blob = slot.read_bytes()
    except OSError as exc:
        raise KeyError("账号槽位文件不存在或无法读取") from exc
    if not blob:
        raise KeyError("账号槽位文件为空")
    data = _parse_auth(blob)
    if data is None or not isinstance(data.get("tokens"), dict):
        raise KeyError("账号槽位内容不合规")
    return blob, _sha_bytes(blob)


def capture_slot_bytes(account_id: str, candidate_path: Path, base_sha256: str | None) -> bool:
    """把本次运行目录里刷新过的凭据按 CAS 规则回写槽位；返回是否真的写回。

    CAS 语义：候选文件不存在 / 为空 / 不合规、或与 ``base_sha256`` 相同（本次没刷新过）
    时一律跳过回写，避免未刷新的旧会话把别的新 token 覆盖回旧值。
    """
    if not _valid_account_id(account_id):
        return False
    try:
        blob = Path(candidate_path).read_bytes()
    except OSError:
        return False
    if not blob:
        return False
    data = _parse_auth(blob)
    if data is None or not isinstance(data.get("tokens"), dict):
        return False
    new_sha = _sha_bytes(blob)
    if base_sha256 and new_sha == base_sha256:
        return False

    with _slot_lock(account_id):
        slot = accounts_root() / f"{account_id}.json"
        if not slot.is_file():
            return False
        try:
            _write_bytes_atomic(slot, blob)
        except OSError:
            return False
        try:
            index = load_index()
            for entry in index["accounts"]:
                if entry.get("id") == account_id:
                    entry["sha256"] = new_sha
                    entry["saved_at"] = int(time.time())
            save_index(index)
        except (RuntimeError, OSError):
            # 索引更新失败不影响凭据本体已写回；下次登录会重建元数据。
            pass
        return True
