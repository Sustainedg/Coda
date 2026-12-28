"""MCP 含密配置的私有写入、目录占用与按轮清理。

先登记本轮临时文件的身份，再写入秘密并原子替换。目录占用由本轮清理记录
持有到内核退出。清理失败保留清单，下一轮必须先安全清理才能复用。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Iterator, Mapping

from .isolation import safe_relative
from .mcp_common import McpError

MANIFEST_NAME = ".coda-mcp-managed.json"
LOCK_NAME = ".coda-mcp-lock"
DIR_MODE = 0o700
FILE_MODE = 0o600


def fingerprint(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ManagedFile:
    """原子替换前后文件标识保持不变，内容相同的不同轮次仍可区分。"""

    relative: str
    fingerprint: str
    temporary: str
    device: int
    inode: int


@dataclass(slots=True)
class CleanupRecord:
    """仅记录文件与桥接租约归属，无配置正文。"""

    execution_id: str
    home: str = ""
    files: list[ManagedFile] = field(default_factory=list)
    #: 本轮创建的受管桥租约 id（独立于含密文件：没有文件也要回收）。
    bridge_lease_ids: list[str] = field(default_factory=list)
    _guard: contextlib.ExitStack | None = field(default=None, repr=False, init=False)

    def relatives(self) -> list[str]:
        return [item.relative for item in self.files]

    def is_empty(self) -> bool:
        return not self.files and not self.bridge_lease_ids


@contextlib.contextmanager
def _directory_lock(home: Path) -> Iterator[None]:
    """POSIX 直接锁目录描述符，进程退出自动释放。绝不按时间抢占或删除其他锁。"""
    busy = "这个隔离目录正在被另一轮运行使用，请稍后再试"
    with contextlib.ExitStack() as stack:
        try:
            home.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
            if home.is_symlink():
                raise McpError("隔离目录不能是软链接，请检查运行配置", status_code=409)
            if os.name == "posix":
                import fcntl

                fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # 兼容旧进程的占用标记，新进程只持有系统锁。
                if os.path.lexists(home / LOCK_NAME):
                    raise McpError(busy, status_code=409)
            else:
                # 非 POSIX 只允许普通配置，保留短期写入互斥。
                lock = home / LOCK_NAME
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, FILE_MODE)
                stack.callback(lock.unlink, missing_ok=True)
                os.close(fd)
        except (BlockingIOError, FileExistsError):
            raise McpError(busy, status_code=409) from None
        except OSError:
            raise McpError("无法独占隔离目录，请检查目录权限", status_code=409) from None
        yield


@contextlib.asynccontextmanager
async def home_guard(
    home: Path, *, record: CleanupRecord | None = None
) -> AsyncIterator[None]:
    """普通配置只在写入时上锁，含密配置成功发布后将锁转交本轮清理记录。"""
    with contextlib.ExitStack() as stack:
        stack.enter_context(_directory_lock(home))
        if record is not None and (record._guard is not None or record.files):
            raise McpError("含密配置清理记录已被占用，请重新准备", status_code=409)
        yield
        if record is not None and record.files:
            record._guard = stack.pop_all()


def _target(base: Path, relative: str) -> Path:
    """仅接受规范的相对路径，排除软链接和清单本身。"""
    candidate = safe_relative(relative)
    if (
        candidate is None or str(candidate) != relative or "\x00" in relative
        or candidate.parts[0] in (MANIFEST_NAME, LOCK_NAME) or base.is_symlink()
    ):
        raise McpError("含密配置的写入路径不安全，请检查内核配置", status_code=409)
    current = base
    for part in candidate.parts:
        current = current / part
        if current.is_symlink():
            raise McpError("含密配置的写入路径不安全，请检查软链接", status_code=409)
    return current


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    os.chmod(path, DIR_MODE)
    if stat.S_IMODE(path.stat().st_mode) & ~DIR_MODE:
        raise McpError("含密配置目录权限校验失败", status_code=500)


def write_manifest(base: Path, record: CleanupRecord) -> None:
    """先发布无密清单。清单无法保存时，禁止写入任何秘密。"""
    payload = {"execution_id": record.execution_id, "files": [asdict(f) for f in record.files]}
    fd, name = tempfile.mkstemp(dir=base, prefix=MANIFEST_NAME + ".coda-tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, base / MANIFEST_NAME)
    finally:
        Path(name).unlink(missing_ok=True)


def load_manifest(base: Path) -> dict[str, Any] | None:
    path = base / MANIFEST_NAME
    if not os.path.lexists(path):
        return None
    try:
        if stat.S_ISREG(path.lstat().st_mode):
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("execution_id"), str):
                if data["execution_id"] and isinstance(data.get("files"), list) and data["files"]:
                    return data
    except (OSError, ValueError):
        raise McpError("含密配置清单无法读取，请检查隔离目录", status_code=409) from None
    raise McpError("含密配置清单无效，请检查隔离目录", status_code=409)


def _remove_files(base: Path, files: list[ManagedFile]) -> list[str]:
    """只清理由本轮创建的文件。无法确认时保留文件和清单，阻止复用。"""
    warnings: list[str] = []
    for item in files:
        for relative in (item.temporary, item.relative):
            try:
                path = _target(base, relative)
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (
                    item.device, item.inode
                ):
                    warnings.append("含密配置文件归属已变，拒绝自动清理")
                    continue
                # 临时文件可能尚未写完，只用文件身份核对。正式文件还须匹配内容。
                if relative == item.relative and hashlib.sha256(path.read_bytes()).hexdigest() != item.fingerprint:
                    warnings.append("含密配置已被改动，未自动删除，请检查隔离目录")
                    continue
                path.unlink()
            except FileNotFoundError:
                continue
            except (OSError, McpError):
                warnings.append("含密配置无法安全清理，请检查隔离目录")
    if not warnings:
        try:
            (base / MANIFEST_NAME).unlink(missing_ok=True)
        except OSError:
            warnings.append("含密配置清单无法清理，请检查目录权限")
    return warnings


def write_managed_files(
    base: Path, files: Mapping[str, str], *, record: CleanupRecord
) -> list[str]:
    """同目录私有临时文件经过校验后再发布。任意一步失败均回收整批并阻止启动。"""
    if not files:
        return []
    if os.name != "posix":
        raise McpError("当前平台无法保证含密配置的私有权限，这个组合暂不开放")
    if not record.execution_id or record.files or os.path.lexists(base / MANIFEST_NAME):
        raise McpError("含密配置缺少独立的本轮清理记录", status_code=409)
    record.home = str(base)
    try:
        with contextlib.ExitStack() as stack:
            handles = []
            for relative, content in files.items():
                target = _target(base, relative)
                if target.exists():
                    raise McpError("含密配置文件已存在且无法确认归属，拒绝覆盖", status_code=409)
                _ensure_private_dir(base)
                _ensure_private_dir(target.parent)
                fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.coda-tmp-")
                handle = stack.enter_context(os.fdopen(fd, "wb"))
                info = os.fstat(fd)
                temporary = Path(name).relative_to(base.absolute())
                record.files.append(ManagedFile(
                    relative, fingerprint(content), str(temporary), info.st_dev, info.st_ino
                ))
                if stat.S_IMODE(info.st_mode) & ~FILE_MODE:
                    raise McpError("含密配置文件权限校验失败", status_code=500)
                handles.append((handle, content, Path(name), target))

            write_manifest(base, record)
            for handle, content, tmp, target in handles:
                handle.write(content.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
                handle.close()
                if os.path.lexists(target):
                    raise McpError("含密配置目标已被占用，拒绝覆盖", status_code=409)
                os.replace(tmp, target)
    except BaseException as exc:
        if record.files:
            warnings = _remove_files(base, record.files)
            if not warnings:
                record.files.clear()
            elif isinstance(exc, Exception):
                raise McpError(warnings[0], status_code=409) from None
        if isinstance(exc, (OSError, UnicodeError)):
            raise McpError("写入含密配置失败，请检查隔离目录权限和可用空间", status_code=500) from None
        raise
    return []


def cleanup_managed_files(base: Path, record: CleanupRecord) -> list[str]:
    """在释放本轮占用前核对执行 ID，再次调用或旧执行延迟清理均不能影响下一轮。"""
    with contextlib.ExitStack() as stack:
        if record._guard is not None:
            stack.callback(record._guard.close)
            record._guard = None
        elif record.files:
            stack.enter_context(_directory_lock(base))
        if not record.files:
            return []
        data = load_manifest(base)
        if data is None or data["execution_id"] != record.execution_id:
            return []
        if data["files"] != [asdict(item) for item in record.files]:
            return ["含密配置清单已被改动，拒绝自动清理"]
        warnings = _remove_files(base, record.files)
        if not warnings:
            record.files.clear()
        return warnings


def clear_leftovers(base: Path) -> list[str]:
    """持有目录锁时恢复上次未完成的清理。无法安全收尾则禁止复用。"""
    data = load_manifest(base)
    if data is None:
        return []
    try:
        files = [ManagedFile(**entry) for entry in data["files"]]
        for item in files:
            if (
                not isinstance(item.relative, str) or not isinstance(item.temporary, str)
                or not isinstance(item.fingerprint, str) or len(item.fingerprint) != 64
                or not isinstance(item.device, int) or not isinstance(item.inode, int)
            ):
                raise ValueError
            target = _target(base, item.relative)
            tmp = _target(base, item.temporary)
            if tmp.parent != target.parent or not tmp.name.startswith(f".{target.name}.coda-tmp-"):
                raise ValueError
    except (ValueError, TypeError):
        raise McpError("含密配置清单不完整，无法安全清理，请检查隔离目录", status_code=409) from None
    warnings = _remove_files(base, files)
    if warnings:
        raise McpError(warnings[0], status_code=409)
    return []
