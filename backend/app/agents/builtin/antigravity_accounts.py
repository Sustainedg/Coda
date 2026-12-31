"""Antigravity CLI（``agy``）的多账号槽位（平台侧的「登录快照」）。

Antigravity CLI 在默认模式下优先读写系统密钥环（Keychain / Credential Manager /
Secret Service），无法跨账号隔离并发；但内核原生支持环境变量
``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1``，开启后完全绕开系统密钥环，只读写用户
主目录下的文件型凭据：

* 统一登录模式（``AGY_UNIFIED_LOGIN=1``，v1.6+ 默认）：
  ``~/.gemini/antigravity-cli/antigravity-oauth-token-unified``
  与会话标记文件 ``antigravity-oauth-token-unified-session``；
* 非统一模式（``AGY_UNIFIED_LOGIN=0``）：
  ``~/.gemini/antigravity-cli/antigravity-oauth-token``。

平台支持「多账号存档 / 手动切换 / 账号池隔离并发」的做法与 Codex / CodeBuddy 同源：

1. 每次通过平台登录成功后，把临时隔离 HOME 里落盘的凭据文件字节**原样复制**到槽位目录
   ``~/.gemini/antigravity-cli/platform-accounts/``；
2. 手动切换时，把选定槽位的字节**原样写回**真实数据目录，并同步统一会话标记文件；
3. 账号池并发运行时，把目标槽位物化进 per-run fake HOME，并配合
   ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`` 与 ``--no-server``，做到跨账号真并发不串号；
4. 运行结束后若内核刷新了 token，按 CAS（Compare-And-Swap）规则回写槽位。

索引 ``index.json`` 只存元数据（邮箱 / 登录方式 / 摘要 / 文件名），绝不落盘任何 token 明文。
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Iterator

logger = logging.getLogger("coda")

#: 内核数据目录（相对用户主目录）：``~/.gemini/antigravity-cli``。
APP_DIRNAME = Path(".gemini") / "antigravity-cli"

#: 内核文件型凭据文件名（实测 agy v1.6.6 确认，无 ``.json`` 后缀）。
UNIFIED_TOKEN_FILE = "antigravity-oauth-token-unified"
UNIFIED_SESSION_FLAG = "antigravity-oauth-token-unified-session"
STANDARD_TOKEN_FILE = "antigravity-oauth-token"

#: 平台槽位目录名（位于真实 ``~/.gemini/antigravity-cli/platform-accounts/``）。
_ACCOUNTS_DIRNAME = "platform-accounts"
_INDEX_FILE = "index.json"
_INDEX_VERSION = 1

#: 槽位 id 只允许 16 位小写十六进制（防路径穿越）。
_ACCOUNT_ID_RE = re.compile(r"^[0-9a-f]{16}$")

#: 兜底扫描旧式 ``*.json`` 凭据时跳过的无关目录（含平台槽位目录本身，防自扫成 live）。
_SKIP_DIRS = {
    "log",
    "crashes",
    "conversations",
    "brain",
    "cache",
    "updater",
    "builtin",
    "implicit",
    "media_cas",
    _ACCOUNTS_DIRNAME,
}

#: 单个凭据文件的大小上限；OAuth token 文件远小于这个值。
_MAX_CRED_BYTES = 512 * 1024

#: 槽位级进程锁：并发运行的多个会话回写同一槽位时串行化，避免旧值覆盖新值。
_slot_locks_guard = threading.Lock()
_slot_locks: dict[str, threading.Lock] = {}

#: 共享索引进程内线程锁（与跨进程文件锁 `.index.lock` 配合使用）。
_index_thread_lock = threading.Lock()
_INDEX_LOCK_FILE = ".index.lock"
_LOCK_RETRY_TIMEOUT = 10.0
_LOCK_RETRY_INTERVAL = 0.02


def _slot_lock(account_id: str) -> threading.Lock:
    with _slot_locks_guard:
        return _slot_locks.setdefault(account_id, threading.Lock())


@contextlib.contextmanager
def _index_lock() -> Iterator[None]:
    """跨线程 + 跨进程保护共享 ``index.json`` 的读改写。

    POSIX 使用 ``fcntl.flock``，Windows 使用 ``msvcrt.locking``；
    锁文件以 0600 权限创建，避免不同进程同时更新索引造成账号条目丢失。
    """
    with _index_thread_lock:
        root = _prepare_accounts_root()
        lock_path = root / _INDEX_LOCK_FILE
        flags = os.O_CREAT | os.O_RDWR
        fd = os.open(str(lock_path), flags, 0o600)
        locked = False
        try:
            if os.name == "nt":
                import msvcrt

                deadline = time.monotonic() + _LOCK_RETRY_TIMEOUT
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise RuntimeError("获取 Antigravity 账号索引锁超时，请稍后重试")
                        time.sleep(_LOCK_RETRY_INTERVAL)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            yield
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError as exc:
                    logger.warning("释放 Antigravity 账号索引锁失败：%s", exc)
            try:
                os.close(fd)
            except OSError:
                pass


# --------------------------------------------------------------------------- 路径


def resolve_home(home: str | Path | None = None) -> Path:
    """解析用户主目录。

    测试在 Windows 上可能只 patch ``HOME`` 而不 patch ``USERPROFILE``，
    若 ``HOME`` 显式存在且与当前环境不同则优先采用，确保跨平台一致。
    """
    if home is not None:
        return Path(home).expanduser()
    env_home = os.environ.get("HOME")
    if env_home:
        return Path(env_home).expanduser()
    return Path.home()


def app_data_dir(home: str | Path | None = None) -> Path:
    """Antigravity CLI 的数据目录（``<home>/.gemini/antigravity-cli``）。"""
    return resolve_home(home) / APP_DIRNAME


def accounts_root(home: str | Path | None = None) -> Path:
    """平台保存账号槽位的目录（真实数据目录下，绝不放临时目录）。"""
    return app_data_dir(home) / _ACCOUNTS_DIRNAME


def _index_path() -> Path:
    return accounts_root() / _INDEX_FILE


def _prepare_accounts_root() -> Path:
    root = accounts_root()
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError as exc:
        logger.warning("无法收紧 Antigravity 账号槽位目录权限：%s", exc)
    return root


def _sha_bytes(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def _valid_account_id(account_id: Any) -> bool:
    return isinstance(account_id, str) and bool(_ACCOUNT_ID_RE.match(account_id))


def _write_bytes_atomic(target: Path, blob: bytes) -> None:
    """原子写字节（创建即 0600）：避免先写入再 chmod 的短暂暴露窗口。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(str(temp), flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(blob)
        except Exception:
            raise
        try:
            os.chmod(temp, 0o600)
        except OSError as exc:
            logger.warning("无法收紧临时凭据文件权限：%s", exc)
        os.replace(temp, target)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- 解析


def _find_token(value: Any, depth: int = 0) -> dict[str, Any] | None:
    """在嵌套 JSON 结构里找含 ``access_token`` 或 ``refresh_token`` 的那一层。"""
    if depth > 4:
        return None
    if isinstance(value, dict):
        if value.get("access_token") or value.get("refresh_token"):
            return value
        for item in value.values():
            found = _find_token(item, depth + 1)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_token(item, depth + 1)
            if found is not None:
                return found
    return None


def _jwt_claims(token: Any) -> dict[str, Any] | None:
    """尽力从 OIDC ``id_token``（JWT）解码 payload；失败返回 ``None``。"""
    if not isinstance(token, str) or token.count(".") < 2:
        return None
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def parse_token_bytes(blob: bytes) -> dict[str, Any] | None:
    """解析凭据文件原始字节；必须是含有效 token 对象的 JSON，否则返回 ``None``。"""
    if not blob or len(blob) > _MAX_CRED_BYTES:
        return None
    try:
        data = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    token = _find_token(data)
    if token is None:
        return None
    return data


def account_of(data: dict[str, Any] | None) -> str | None:
    """从凭据 JSON 里提取账号标识（优先 ``id_token_email`` / ``email``）。"""
    if not isinstance(data, dict):
        return None
    for key in ("id_token_email", "email", "account", "user_email"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    token_layer = _find_token(data)
    if isinstance(token_layer, dict):
        for key in ("email", "account", "user_email"):
            value = token_layer.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    for candidate in (
        data.get("id_token"),
        token_layer.get("id_token") if isinstance(token_layer, dict) else None,
    ):
        claims = _jwt_claims(candidate)
        if claims:
            email = claims.get("email")
            if isinstance(email, str) and email.strip():
                return email.strip()
    return None


def _uid_from_data(blob: bytes, data: dict[str, Any]) -> str:
    """为凭据计算稳定账号标识（同一账号重复登录命中同一槽位）。"""
    email = account_of(data)
    if email:
        return email.lower()
    token_layer = _find_token(data)
    for candidate in (
        data.get("id_token"),
        token_layer.get("id_token") if isinstance(token_layer, dict) else None,
    ):
        claims = _jwt_claims(candidate)
        if claims:
            sub = claims.get("sub")
            if isinstance(sub, str) and sub.strip():
                return sub.strip()
    return _sha_bytes(blob)[:16]


def _detail_from_data(data: dict[str, Any]) -> str | None:
    parts: list[str] = []
    auth_method = data.get("auth_method")
    if isinstance(auth_method, str) and auth_method.strip():
        parts.append(f"方式：{auth_method.strip()}")
    user_tier = data.get("user_tier")
    if isinstance(user_tier, str) and user_tier.strip():
        parts.append(user_tier.strip())
    hosted_domain = data.get("id_token_hd")
    if isinstance(hosted_domain, str) and hosted_domain.strip():
        parts.append(hosted_domain.strip())
    return " · ".join(parts) if parts else None


def _meta_from_token(
    blob: bytes, data: dict[str, Any], *, token_file: str, unified: bool
) -> dict[str, Any]:
    """从凭据字节与解析结果生成槽位元数据（绝不含任何 token）。"""
    uid = _uid_from_data(blob, data)
    account_id = _sha_bytes(uid.encode("utf-8"))[:16]
    email = account_of(data)
    label = email or f"Antigravity 账号 {uid[:8]}"
    return {
        "id": account_id,
        "uid": uid,
        "label": label,
        "detail": _detail_from_data(data),
        "saved_at": int(time.time()),
        "file": f"{account_id}.json",
        "token_file": token_file,
        "unified": bool(unified),
        "sha256": _sha_bytes(blob),
    }


# --------------------------------------------------------------------------- 实时凭据发现


def _iter_legacy_json_files(root: Path) -> Iterable[Path]:
    """遍历数据目录里的小 JSON 文件（跳过日志 / 会话库 / 平台槽位目录）。"""
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in sorted(files):
            if not name.endswith(".json"):
                continue
            path = Path(current) / name
            try:
                if path.stat().st_size > _MAX_CRED_BYTES:
                    continue
            except OSError:
                continue
            yield path


def find_live_token_file(
    home: str | Path | None = None, *, include_legacy_json: bool = True
) -> tuple[Path, bool] | None:
    """定位数据目录里当前的实时文件凭据，返回 ``(文件路径, 是否统一模式)``。

    优先级（与 ``agy`` v1.6.6 实测行为一致）：
    1. 若存在 ``antigravity-oauth-token-unified-session`` 标记且统一凭据文件有效 → 统一模式；
    2. 否则若 ``antigravity-oauth-token-unified`` 有效 → 统一模式；
    3. 否则若 ``antigravity-oauth-token`` 有效 → 非统一模式；
    4. 兜底兼容：扫描小 ``*.json`` 文件（仅当 ``include_legacy_json=True``）。
    """
    root = app_data_dir(home)
    if not root.is_dir():
        return None

    unified_flag = root / UNIFIED_SESSION_FLAG
    unified_path = root / UNIFIED_TOKEN_FILE
    standard_path = root / STANDARD_TOKEN_FILE

    ordered: list[tuple[Path, bool]] = []
    if unified_flag.is_file():
        ordered.append((unified_path, True))
        ordered.append((standard_path, False))
    else:
        ordered.append((standard_path, False))
        ordered.append((unified_path, True))

    for candidate, is_unified in ordered:
        try:
            if not candidate.is_file() or candidate.stat().st_size > _MAX_CRED_BYTES:
                continue
            blob = candidate.read_bytes()
        except OSError:
            continue
        if parse_token_bytes(blob) is not None:
            return candidate, is_unified

    if not include_legacy_json:
        return None

    for path in _iter_legacy_json_files(root):
        try:
            blob = path.read_bytes()
        except OSError:
            continue
        if parse_token_bytes(blob) is not None:
            return path, False
    return None


def read_live_token(
    home: str | Path | None = None, *, include_legacy_json: bool = True
) -> tuple[bytes, dict[str, Any], str, bool] | None:
    """读取当前实时文件凭据：返回 ``(原始字节, 解析对象, 文件名, 是否统一模式)``。"""
    found = find_live_token_file(home, include_legacy_json=include_legacy_json)
    if found is None:
        return None
    path, is_unified = found
    try:
        blob = path.read_bytes()
    except OSError:
        return None
    data = parse_token_bytes(blob)
    if data is None:
        return None
    # 归档到槽位时统一收敛到内核认得的标准文件名（旧式 *.json 默认按非统一文件名写回）。
    canonical_name = (
        UNIFIED_TOKEN_FILE
        if is_unified
        else (path.name if path.name in (UNIFIED_TOKEN_FILE, STANDARD_TOKEN_FILE) else STANDARD_TOKEN_FILE)
    )
    return blob, data, canonical_name, is_unified


def read_credentials(home: str | Path | None = None) -> dict[str, Any] | None:
    """尽力而为地读出一份已登录凭据（兼容旧调用方）；缺失或无效返回 ``None``。"""
    live = read_live_token(home, include_legacy_json=True)
    if live is None:
        return None
    _, data, _, _ = live
    token = _find_token(data)
    if token is None:
        return None
    merged = dict(token)
    for key in ("id_token_email", "email", "account", "user_email", "id_token", "auth_method", "user_tier"):
        if data.get(key) and not merged.get(key):
            merged[key] = data[key]
    return merged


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


def save_index(index: dict[str, Any]) -> None:
    """原子写索引（0600）：中途失败也不会留下半截 JSON。"""
    try:
        _prepare_accounts_root()
    except OSError as exc:
        raise RuntimeError(
            f"无法创建 Antigravity 账号槽位目录（{exc}），请检查目录权限"
        ) from exc
    payload = json.dumps(index, ensure_ascii=False, indent=2) + "\n"
    try:
        _write_bytes_atomic(_index_path(), payload.encode("utf-8"))
    except OSError as exc:
        raise RuntimeError(
            f"无法写入 Antigravity 账号槽位索引（{exc}），请检查目录权限"
        ) from exc


# --------------------------------------------------------------------------- 写入实时凭据


def write_live_token_files(
    target_app_dir: Path, blob: bytes, *, token_file: str, unified: bool
) -> Path:
    """把槽位凭据字节原子写入目标 ``antigravity-cli`` 目录并同步统一会话标记。"""
    target_app_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_app_dir / token_file
    _write_bytes_atomic(target_file, blob)

    flag_path = target_app_dir / UNIFIED_SESSION_FLAG
    if unified:
        _write_bytes_atomic(flag_path, b"")
    else:
        try:
            flag_path.unlink()
        except FileNotFoundError:
            pass
    return target_file


# --------------------------------------------------------------------------- 槽位操作


def snapshot_from_dir(
    source_home: str | Path | None = None, *, sync_live: bool = False
) -> dict[str, Any] | None:
    """从指定主目录（默认真实主目录）读取凭据并存档为槽位。

    * 同一账号重复登录会覆盖同一槽位（槽位 id 由账号 uid 决定），不会越攒越多；
    * ``sync_live=True`` 用于隔离临时 HOME 登录完成后，把新凭据同步设为本机当前实时文件凭据；
    * 写盘失败抛 ``RuntimeError``，不静默吞错。
    """
    live = read_live_token(source_home, include_legacy_json=True)
    if live is None:
        return None
    blob, data, token_file, is_unified = live
    meta = _meta_from_token(blob, data, token_file=token_file, unified=is_unified)

    # 统一加锁顺序（先 _slot_lock，再 _index_lock），将槽位文件写入与索引更新
    # 合并到同一临界区，防止登录重授权与后台 CAS 回写交叉覆盖。
    with _slot_lock(meta["id"]):
        with _index_lock():
            try:
                root = _prepare_accounts_root()
            except OSError as exc:
                raise RuntimeError(
                    f"无法创建 Antigravity 账号槽位目录（{exc}），请检查目录权限"
                ) from exc
            try:
                _write_bytes_atomic(root / meta["file"], blob)
            except OSError as exc:
                raise RuntimeError(
                    f"无法写入 Antigravity 账号槽位文件（{exc}），请检查目录权限"
                ) from exc

            if sync_live:
                try:
                    write_live_token_files(
                        app_data_dir(), blob, token_file=token_file, unified=is_unified
                    )
                except OSError as exc:
                    raise RuntimeError(
                        f"账号槽位已存档，但无法同步到当前登录态（{exc}），请检查目录权限"
                    ) from exc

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


def snapshot_live() -> dict[str, Any] | None:
    """把当前真实主目录里的登录凭据存档为槽位；无有效登录态返回 ``None``。"""
    return snapshot_from_dir(None, sync_live=False)


def list_saved() -> list[dict[str, Any]]:
    """列出已保存账号（带 ``active``）；槽位文件丢失 / 空 / 不可读的条目会被忽略。"""
    index = load_index()
    live = read_live_token(None, include_legacy_json=True)
    live_uid = ""
    live_sha = ""
    if live is not None:
        live_blob, live_data, _, _ = live
        live_uid = _uid_from_data(live_blob, live_data)
        live_sha = _sha_bytes(live_blob)

    saved: list[dict[str, Any]] = []
    for entry in index["accounts"]:
        account_id = entry["id"]
        slot = accounts_root() / f"{account_id}.json"
        try:
            if not slot.is_file():
                continue
            blob = slot.read_bytes()
        except OSError:  # noqa: PERF203 - 单个槽位不可读不影响其它槽位
            continue
        if not blob:
            continue
        active = bool(live_uid and entry.get("uid") == live_uid)
        if not active and live_sha:
            active = _sha_bytes(blob) == live_sha
        saved.append(
            {
                "id": account_id,
                "label": str(entry.get("label") or f"Antigravity 账号 {account_id[:8]}"),
                "detail": entry.get("detail") if isinstance(entry.get("detail"), str) else None,
                "active": active,
                "saved_at": float(entry.get("saved_at") or 0),
            }
        )
    saved.sort(key=lambda item: (not item["active"], -item["saved_at"]))
    return saved


def active_account() -> str | None:
    """当前实时登录态对应的槽位展示名；无匹配槽位返回 ``None``。"""
    for entry in list_saved():
        if entry["active"]:
            return str(entry["label"])
    return None


def activate(account_id: str) -> None:
    """把指定槽位的凭据字节原子写回当前 Antigravity 登录态。

    标识非法 / 不存在 / 槽位损坏抛 ``KeyError``；写盘失败抛 ``RuntimeError``。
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
        blob = slot.read_bytes()
    except OSError as exc:
        raise KeyError("账号槽位文件不存在或无法读取") from exc
    if parse_token_bytes(blob) is None:
        raise KeyError("账号槽位文件为空或内容不合规，无法切换")

    unified = bool(entry.get("unified", True))
    token_file = str(
        entry.get("token_file") or (UNIFIED_TOKEN_FILE if unified else STANDARD_TOKEN_FILE)
    )
    if token_file not in (UNIFIED_TOKEN_FILE, STANDARD_TOKEN_FILE):
        token_file = UNIFIED_TOKEN_FILE if unified else STANDARD_TOKEN_FILE

    try:
        write_live_token_files(app_data_dir(), blob, token_file=token_file, unified=unified)
    except OSError as exc:
        raise RuntimeError(
            f"无法写入 Antigravity 登录凭据（{exc}），账号切换未生效，请检查目录权限"
        ) from exc


def remove(account_id: str) -> None:
    """删除一个槽位；标识非法 / 不存在抛 ``KeyError``，删不掉抛 ``RuntimeError``。

    **不动当前实时凭据文件**：正在使用的登录态不受影响，只是不再归档为槽位。
    """
    if not _valid_account_id(account_id):
        raise KeyError("账号槽位标识不合规")
    with _index_lock():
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
            pass  # 文件已不在：删除保持幂等
        except OSError as exc:
            raise RuntimeError(f"无法删除账号槽位（{exc}），请检查文件权限") from exc
        index["accounts"] = [
            item for item in index["accounts"] if item.get("id") != account_id
        ]
        save_index(index)


# --------------------------------------------------------------------------- 隔离物化 / CAS 回写（账号池用）


def read_slot_bytes(account_id: str) -> tuple[bytes, str, str, bool]:
    """读槽位凭据原始字节、sha256、目标文件名与是否统一模式；缺失 / 损坏抛 ``KeyError``。"""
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
        blob = slot.read_bytes()
    except OSError as exc:
        raise KeyError("账号槽位文件不存在或无法读取") from exc
    if parse_token_bytes(blob) is None:
        raise KeyError("账号槽位内容不合规")
    unified = bool(entry.get("unified", True))
    token_file = str(
        entry.get("token_file") or (UNIFIED_TOKEN_FILE if unified else STANDARD_TOKEN_FILE)
    )
    if token_file not in (UNIFIED_TOKEN_FILE, STANDARD_TOKEN_FILE):
        token_file = UNIFIED_TOKEN_FILE if unified else STANDARD_TOKEN_FILE
    return blob, _sha_bytes(blob), token_file, unified


def capture_slot_bytes(account_id: str, candidate_path: Path, base_sha256: str | None) -> bool:
    """把本次运行目录里刷新过的凭据按真 CAS + 身份校验规则回写槽位；返回是否真的写回。

    规则：
    1. 候选文件不存在 / 为空 / 不合规，或与 ``base_sha256`` 相同（未刷新）时跳过；
    2. 锁内重新读取磁盘上当前槽位的摘要：若提供了 ``base_sha256`` 且与当前摘要不一致，
       说明槽位已被另一路并发运行刷新过，放弃回写以防新凭据被旧凭据覆盖；
    3. 校验候选凭据的账号 ``uid`` 与目标槽位一致，避免跨账号串写；
    4. 通过后原子写入槽位并在跨进程索引锁内更新 ``index.json``。
    """
    if not _valid_account_id(account_id):
        return False
    try:
        blob = Path(candidate_path).read_bytes()
    except OSError as exc:
        logger.warning("读取 Antigravity 候选凭据失败（槽位 %s）：%s", account_id[:8], exc)
        return False
    candidate_data = parse_token_bytes(blob)
    if candidate_data is None:
        return False
    new_sha = _sha_bytes(blob)
    if base_sha256 and new_sha == base_sha256:
        return False

    with _slot_lock(account_id):
        with _index_lock():
            slot = accounts_root() / f"{account_id}.json"
            if not slot.is_file():
                return False
            try:
                current_blob = slot.read_bytes()
            except OSError as exc:
                logger.warning("读取 Antigravity 当前槽位失败（%s）：%s", account_id[:8], exc)
                return False
            current_sha = _sha_bytes(current_blob)
            if base_sha256 and current_sha != base_sha256:
                logger.warning(
                    "跳过 Antigravity 槽位 %s 回写：检测到并发修改（当前摘要与启动基准不一致）",
                    account_id[:8],
                )
                return False

            index = load_index()
            entry = next(
                (item for item in index["accounts"] if item.get("id") == account_id), None
            )
            if entry is None:
                return False

            # 身份校验：优先与索引 uid 比对，兜底与当前槽位内容 uid 比对
            expected_uid = str(entry.get("uid") or "").strip().lower()
            if not expected_uid:
                current_data = parse_token_bytes(current_blob)
                if current_data is not None:
                    expected_uid = _uid_from_data(current_blob, current_data).lower()
            candidate_uid = _uid_from_data(blob, candidate_data).lower()
            if expected_uid and candidate_uid != expected_uid:
                logger.warning(
                    "拒绝 Antigravity 槽位 %s 回写：候选凭据账号身份与目标槽位不一致",
                    account_id[:8],
                )
                return False

            try:
                _write_bytes_atomic(slot, blob)
            except OSError as exc:
                logger.warning("回写 Antigravity 槽位 %s 失败：%s", account_id[:8], exc)
                return False
            try:
                entry["sha256"] = new_sha
                entry["saved_at"] = int(time.time())
                save_index(index)
            except (RuntimeError, OSError) as exc:
                logger.warning("更新 Antigravity 账号索引失败（槽位 %s）：%s", account_id[:8], exc)
            return True
