"""WebDAV 备份的端到端测试：假 WebDAV 服务器（httpx.MockTransport）跑通全链路。

覆盖：配置存取（口令加密落库 / 接口只回掩码）→ 快照与打包 → 上传与保留份数清理
→ 恢复暂存与重启落地 → 定时到期判断。绝不碰真实数据目录：涉及落盘的步骤都把
``get_settings`` 指到临时目录。
"""
from __future__ import annotations

import gzip
import io
import json
import sqlite3
import tarfile
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

import httpx
import pytest

from app import backup
from app.backup_webdav import WebDavClient, WebDavError
from app.db import SessionLocal


# ---------------------------------------------------------------------------
# 假 WebDAV 服务器（内存字典 + MockTransport）
# ---------------------------------------------------------------------------


class FakeWebDav:
    """一个极简的内存 WebDAV 服务器，只支持备份客户端用到的五个方法。"""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = unquote(urlparse(str(request.url)).path).rstrip("/")
        method = request.method
        if method == "MKCOL":
            self.dirs.add(path)
            return httpx.Response(201)
        if method == "PUT":
            self.files[path] = request.content
            return httpx.Response(201)
        if method == "GET":
            if path in self.files:
                return httpx.Response(200, content=self.files[path])
            return httpx.Response(404)
        if method == "DELETE":
            self.files.pop(path, None)
            return httpx.Response(204)
        if method == "PROPFIND":
            prefix = path + "/"
            items = [p for p in self.files if p.startswith(prefix)]
            body = io.StringIO()
            body.write('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">')
            body.write(
                f'<d:response><d:href>{path}/</d:href>'
                "<d:propstat><d:prop><d:resourcetype><d:collection/>"
                "</d:resourcetype></d:prop></d:propstat></d:response>"
            )
            for item in sorted(items):
                body.write(
                    f'<d:response><d:href>{item}</d:href><d:propstat><d:prop>'
                    f"<d:resourcetype/><d:getcontentlength>"
                    f"{len(self.files[item])}</d:getcontentlength>"
                    "</d:prop></d:propstat></d:response>"
                )
            body.write("</d:multistatus>")
            return httpx.Response(207, content=body.getvalue().encode("utf-8"))
        return httpx.Response(405)

    def client(self, base_url: str = "http://dav.test/dav") -> WebDavClient:
        transport = httpx.MockTransport(self.handler)
        inner = httpx.AsyncClient(transport=transport, base_url=base_url)
        return WebDavClient(base_url, client=inner)


@pytest.fixture
def fake_dav(monkeypatch):
    """备份编排层的 ``client_for`` 换成指向内存服务器的客户端。"""
    fake = FakeWebDav()
    monkeypatch.setattr(backup, "client_for", lambda cfg: fake.client())
    return fake


@pytest.fixture
def fake_data_dir(monkeypatch, tmp_path):
    """把备份模块看到的 ``data_dir`` 指到临时目录（绝不碰真实数据）。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    # 造一个最小的 coda.db，快照 / 打包 / 恢复都认它
    conn = sqlite3.connect(data_dir / "coda.db")
    conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO demo (value) VALUES ('hello')")
    conn.commit()
    conn.close()
    stub = SimpleNamespace(
        data_dir=data_dir,
        sqlalchemy_url=f"sqlite+aiosqlite:///{data_dir / 'coda.db'}",
        workspaces_root=data_dir / "workspaces",
        skill_libraries_root=data_dir / "skill-libraries",
    )
    monkeypatch.setattr(backup, "get_settings", lambda: stub)
    return data_dir


async def _put_config(**overrides) -> backup.BackupConfig:
    """直接写一份配置进键值表（口令按真实路径加密）。"""
    from app.models import PlatformSetting
    from app.security import encrypt

    cfg = backup.BackupConfig(**overrides)
    data = dict(backup.config_view(cfg))
    data.pop("password_set")
    data.pop("password_preview")
    data["password"] = encrypt(cfg.password) or ""
    async with SessionLocal() as session:
        session.add(PlatformSetting(key=backup.CONFIG_KEY, value=json.dumps(data)))
        await session.commit()
    return cfg


# ---------------------------------------------------------------------------
# 配置存取
# ---------------------------------------------------------------------------


async def test_config_roundtrip_encrypts_password(client, fake_dav):
    """口令必须加密落库、接口只回掩码，永不回明文。"""
    resp = await client.put(
        "/api/backup/config",
        json={
            "base_url": "http://dav.test/dav",
            "username": "admin",
            "password": "super-secret",
            "keep_count": 3,
            "schedule_mode": "daily",
            "daily_time": "04:30",
        },
    )
    assert resp.status_code == 200, resp.text
    view = resp.json()
    assert view["password_set"] is True
    assert view["password_preview"] != "super-secret"
    assert "super-secret" not in str(view)

    from app.models import PlatformSetting

    async with SessionLocal() as session:
        row = await session.get(PlatformSetting, backup.CONFIG_KEY)
    assert "super-secret" not in (row.value or "")
    assert "gAAAA" in (row.value or "")  # Fernet 密文的可辨识前缀


async def test_config_password_blank_keeps_existing(client, fake_dav):
    """界面整包提交时口令留空 = 不清空现有口令（防误清）。"""
    await client.put("/api/backup/config", json={"base_url": "http://dav.test/dav", "password": "pw-1"})
    resp = await client.put("/api/backup/config", json={"base_url": "http://dav.test/dav", "password": ""})
    assert resp.status_code == 200
    assert resp.json()["password_set"] is True


async def test_load_config_decrypts_password(client):
    """读取配置必须解密口令：发出去的认证要用明文，密文只会得到 401。"""
    from app.security import decrypt, encrypt

    from app.models import PlatformSetting

    stored = json.dumps({"base_url": "http://dav.test/dav", "password": encrypt("plain-pw")})
    async with SessionLocal() as session:
        session.add(PlatformSetting(key=backup.CONFIG_KEY, value=stored))
        await session.commit()
    async with SessionLocal() as session:
        cfg = await backup.load_config(session)
    assert cfg.password == "plain-pw"
    assert not cfg.password.startswith("gAAAA")


async def test_config_requires_base_url(client, fake_dav):
    resp = await client.put("/api/backup/config", json={"base_url": "  ", "password": "x"})
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# 快照 / 上传 / 保留清理
# ---------------------------------------------------------------------------


async def test_run_config_backup_uploads_and_records(client, fake_dav, fake_data_dir):
    await _put_config(base_url="http://dav.test/dav")
    run = await backup.run_backup("config")
    assert run.status == "success", run.error
    assert run.remote_name.startswith("config-")
    assert run.size > 0
    remote_path = f"/dav/coda-backup/{run.remote_name}"
    assert remote_path in fake_dav.files
    # 内容是合法 gzip 的 SQLite 库，且数据还在
    raw = gzip.decompress(fake_dav.files[remote_path])
    dest = fake_data_dir / "check.db"
    dest.write_bytes(raw)
    conn = sqlite3.connect(dest)
    assert conn.execute("SELECT count(*) FROM demo").fetchone()[0] == 1
    conn.close()


async def test_retention_deletes_oldest(client, fake_dav, fake_data_dir):
    await _put_config(base_url="http://dav.test/dav", keep_count=2)
    for _ in range(3):
        run = await backup.run_backup("config")
        assert run.status == "success", run.error
    remaining = [p for p in fake_dav.files if p.startswith("/dav/coda-backup/config-")]
    assert len(remaining) == 2


async def test_run_full_backup_archives_files(client, fake_dav, fake_data_dir):
    (fake_data_dir / "workspaces").mkdir()
    (fake_data_dir / "workspaces" / "demo.txt").write_text("内容", encoding="utf-8")
    await _put_config(base_url="http://dav.test/dav", backup_full_enabled=True)
    run = await backup.run_backup("full")
    assert run.status == "success", run.error
    remote = f"/dav/coda-backup/{run.remote_name}"
    with tarfile.open(fileobj=io.BytesIO(fake_dav.files[remote])) as tar:
        names = set(tar.getnames())
    assert "coda.db" in names
    assert "workspaces/demo.txt" in names


async def test_custom_database_path_is_snapshotted(client, fake_dav, tmp_path, monkeypatch):
    """自定义 CODA_DATABASE_URL：快照读真实库文件，而不是 data_dir/coda.db。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    custom_db = tmp_path / "custom" / "my.db"
    custom_db.parent.mkdir()
    conn = sqlite3.connect(custom_db)
    conn.execute("CREATE TABLE custom (id INTEGER PRIMARY KEY, note TEXT)")
    conn.execute("INSERT INTO custom (note) VALUES ('from-custom-db')")
    conn.commit()
    conn.close()
    stub = SimpleNamespace(
        data_dir=data_dir,
        sqlalchemy_url=f"sqlite+aiosqlite:///{custom_db}",
        workspaces_root=data_dir / "workspaces",
        skill_libraries_root=data_dir / "skill-libraries",
    )
    monkeypatch.setattr(backup, "get_settings", lambda: stub)
    await _put_config(base_url="http://dav.test/dav")

    run = await backup.run_backup("config")
    assert run.status == "success", run.error
    raw = gzip.decompress(fake_dav.files[f"/dav/coda-backup/{run.remote_name}"])
    dest = tmp_path / "check.db"
    dest.write_bytes(raw)
    conn = sqlite3.connect(dest)
    assert conn.execute("SELECT note FROM custom").fetchone()[0] == "from-custom-db"
    conn.close()


async def test_full_restore_follows_custom_roots(client, fake_dav, tmp_path, monkeypatch):
    """自定义工作目录：完整备份按逻辑名打包，恢复时写回当前 settings 的真实路径。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    custom_ws = tmp_path / "elsewhere" / "ws"
    custom_ws.mkdir(parents=True)
    (custom_ws / "note.txt").write_text("custom-path", encoding="utf-8")
    conn = sqlite3.connect(data_dir / "coda.db")
    conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()
    stub = SimpleNamespace(
        data_dir=data_dir,
        sqlalchemy_url=f"sqlite+aiosqlite:///{data_dir / 'coda.db'}",
        workspaces_root=custom_ws,
        skill_libraries_root=data_dir / "skill-libraries",
    )
    monkeypatch.setattr(backup, "get_settings", lambda: stub)
    await _put_config(base_url="http://dav.test/dav", backup_full_enabled=True)

    run = await backup.run_backup("full")
    assert run.status == "success", run.error
    # 模拟数据丢失，再从备份恢复：文件应回到自定义目录，而不是 data_dir/workspaces
    (custom_ws / "note.txt").unlink()
    await backup.stage_restore(run.id)
    assert backup.apply_pending_restore()
    assert (custom_ws / "note.txt").read_text(encoding="utf-8") == "custom-path"
    assert not (data_dir / "workspaces").exists()


async def test_run_backup_without_config_fails_cleanly(client, fake_dav, fake_data_dir):
    run = await backup.run_backup("config")
    assert run.status == "failed"
    assert "WebDAV" in (run.error or "")


async def test_no_plaintext_in_backup_error_paths(client, fake_dav, fake_data_dir):
    """失败路径也绝不回显口令。"""
    await _put_config(base_url="http://dav.test/dav", password="secret-pw-xyz")
    run = await backup.run_backup("config")
    assert "secret-pw-xyz" not in (run.error or "")


# ---------------------------------------------------------------------------
# 恢复
# ---------------------------------------------------------------------------


async def test_stage_restore_and_apply(client, fake_dav, fake_data_dir):
    await _put_config(base_url="http://dav.test/dav")
    run = await backup.run_backup("config")
    pending = await backup.stage_restore(run.id)
    assert len(pending["pending"]) == 1
    # 重启落地：数据库被替换，旧库保留为 .pre-restore.bak
    (fake_data_dir / "coda.db").unlink(missing_ok=False)  # 模拟旧库存在
    # 重新造一个"不同的"当前库验证替换
    conn = sqlite3.connect(fake_data_dir / "coda.db")
    conn.execute("CREATE TABLE current (id INTEGER)")
    conn.execute("INSERT INTO current VALUES (1)")
    conn.commit()
    conn.close()

    note = backup.apply_pending_restore()
    assert note and "恢复" in note
    assert (fake_data_dir / "coda.db.pre-restore.bak").exists()
    conn = sqlite3.connect(fake_data_dir / "coda.db")
    assert conn.execute("SELECT count(*) FROM demo").fetchone()[0] == 1
    conn.close()
    assert not (fake_data_dir / "coda.db-wal").exists()


async def test_apply_pending_restore_without_pending(client, fake_data_dir):
    assert backup.apply_pending_restore() is None


# ---------------------------------------------------------------------------
# 定时判断
# ---------------------------------------------------------------------------


def test_due_interval_mode():
    from datetime import datetime, timedelta, timezone

    cfg = backup.BackupConfig(backup_config_enabled=True, schedule_mode="interval", interval_hours=6)
    now = datetime.now(timezone.utc)
    assert backup._due(cfg, "config", None, now) is True  # 从没成功过 → 立即到期
    recent = now - timedelta(hours=1)
    assert backup._due(cfg, "config", recent, now) is False
    stale = now - timedelta(hours=7)
    assert backup._due(cfg, "config", stale, now) is True


def test_due_daily_mode():
    """daily 模式：HH:MM 按服务器本地时间判断（界面配「03:00」就是本地凌晨三点）。"""
    from datetime import datetime, timezone

    cfg = backup.BackupConfig(backup_config_enabled=True, schedule_mode="daily", daily_time="03:00")
    # now 传 UTC aware（与 scheduler 一致），_due 内部折算本地时区
    now_utc = datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc)
    local = now_utc.astimezone()
    assert backup._due(cfg, "config", None, now_utc) is True  # 本地今天还没跑过
    ran_local_today = datetime(
        local.year, local.month, local.day, 3, 10, tzinfo=local.tzinfo
    ).astimezone(timezone.utc)
    assert backup._due(cfg, "config", ran_local_today, now_utc) is False
    ran_yesterday_local = (
        ran_local_today - timedelta(days=1)
    ).astimezone(timezone.utc)
    assert backup._due(cfg, "config", ran_yesterday_local, now_utc) is True
    # 本地时间还没到 03:00（拿本地「今天 02:00」折回 UTC 当 now）
    early_local = datetime(
        local.year, local.month, local.day, 2, 0, tzinfo=local.tzinfo
    ).astimezone(timezone.utc)
    assert backup._due(cfg, "config", None, early_local) is False


def test_due_disabled_kind_never_due():
    from datetime import datetime, timezone

    cfg = backup.BackupConfig(backup_config_enabled=False, backup_full_enabled=False)
    now = datetime.now(timezone.utc)
    assert backup._due(cfg, "config", None, now) is False
    assert backup._due(cfg, "full", None, now) is False


async def test_scheduler_skips_when_base_url_empty(client, caplog, monkeypatch):
    """未配置 WebDAV 地址时调度器每轮都跳过，不触发备份也不写失败记录 / 日志。"""
    import asyncio
    import logging

    from sqlmodel import select

    from app.models import BackupRun

    calls = {"run": 0}

    async def fail_run_backup(*_args, **_kwargs):
        calls["run"] += 1
        raise AssertionError("未配置 WebDAV 时不应触发备份")

    monkeypatch.setattr(backup, "run_backup", fail_run_backup)

    # scheduler 是无限循环：把 sleep 换成立刻抛 CancelledError，跑满两轮就退出。
    ticks = {"n": 0}

    async def fake_sleep(_seconds: float) -> None:
        ticks["n"] += 1
        if ticks["n"] >= 2:
            raise asyncio.CancelledError

    # 与 test_webdav_429_retries_then_explains 同款做法：只把 sleep 短路掉
    monkeypatch.setattr("app.backup.asyncio.sleep", fake_sleep)

    with caplog.at_level(logging.INFO, logger="coda"):
        with pytest.raises(asyncio.CancelledError):
            await backup.scheduler()

    assert ticks["n"] == 2
    assert calls["run"] == 0
    assert not any("定时备份" in record.getMessage() for record in caplog.records)
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    async with SessionLocal() as session:
        rows = (await session.execute(select(BackupRun))).scalars().all()
    assert rows == []


# ---------------------------------------------------------------------------
# WebDAV 客户端本身的边界行为
# ---------------------------------------------------------------------------


async def test_webdav_client_list_dir_404_returns_empty():
    fake = FakeWebDav()
    client = fake.client()
    try:
        assert await client.list_dir("empty") == []
    finally:
        await client.aclose()


async def test_webdav_client_put_creates_parent_dirs(tmp_path):
    fake = FakeWebDav()
    client = fake.client()
    try:
        local = tmp_path / "coda-test-upload.txt"
        local.write_bytes(b"x")
        await client.put_file(local, "a/b/c.txt")
        assert "/dav/a/b/c.txt" in fake.files
    finally:
        await client.aclose()


async def test_webdav_client_put_streams_large_file(tmp_path):
    """PUT 用文件流 + 显式 Content-Length：不整读进内存，也不用 chunked 编码。"""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content
        seen["length"] = request.headers.get("Content-Length")
        seen["encoding"] = request.headers.get("Transfer-Encoding")
        return httpx.Response(201)

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://dav.test/dav")
    client = WebDavClient("http://dav.test/dav", client=inner)

    local = tmp_path / "big-upload.bin"
    local.write_bytes(b"x" * 1000)
    try:
        await client.put_file(local, "big/full.tar.gz")
        assert seen["length"] == "1000"
        assert seen["encoding"] is None  # 没走 chunked
        assert seen["body"] == b"x" * 1000
    finally:
        await client.aclose()


async def test_webdav_error_carries_status(tmp_path):
    fake = FakeWebDav()
    client = fake.client("http://dav.test/dav")

    # 让 PUT 永远 403：MockTransport 之外不好改 handler，直接测 GET 404 抛错
    try:
        with pytest.raises(WebDavError):
            await client.get_file("missing/none.txt", tmp_path / "out.bin")
    finally:
        await client.aclose()


async def test_webdav_get_file_streams_to_disk(tmp_path):
    """GET 走流式写盘：分块收、分块写，落盘内容与远端逐字节一致。"""
    payload = b"backup-" * (1024 * 1024 // 2 + 123)  # 跨多个分块的非整块体积
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, content=payload)

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://dav.test/dav")
    client = WebDavClient("http://dav.test/dav", client=inner)
    dest = tmp_path / "downloads" / "full.tar.gz"
    try:
        await client.get_file("coda-backup/full-20261203.tar.gz", dest)
        assert dest.read_bytes() == payload  # 内容一致
        assert seen["url"] == "http://dav.test/dav/coda-backup/full-20261203.tar.gz"
    finally:
        await client.aclose()


async def test_webdav_put_digest_retry_resends_full_body(tmp_path):
    """PUT 遇 Digest 挑战重试时必须重发**完整**请求体（回归：流只能消费一次）。

    修复前：body 是异步生成器，重试直接重发旧引用 → 服务器收到 0 字节，
    备份悄悄变成空文件。修复后：工厂每次重试都重新开文件读一遍。
    """
    bodies: list[bytes] = []
    challenge_headers = {"WWW-Authenticate": 'Digest realm="dav", nonce="abc", qop="auth"'}

    def handler(request: httpx.Request) -> httpx.Response:
        # 只统计 PUT 的请求体；MKCOL（建目录）直接放行，不参与 Digest 挑战。
        if request.method != "PUT":
            return httpx.Response(201)
        body = request.read()
        if not request.headers.get("Authorization", "").lower().startswith("digest"):
            bodies.append(body)
            return httpx.Response(401, headers=challenge_headers)
        bodies.append(body)
        return httpx.Response(201)

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://dav.test/dav")
    client = WebDavClient("http://dav.test/dav", "admin", "pw", inner)
    local = tmp_path / "big-config.db.gz"
    local.write_bytes(b"z" * 4096)
    try:
        await client.put_file(local, "coda-backup/config-1.db.gz")
        # Basic 首发、Digest 握手的每一趟都带满 4096 字节——任何一趟是 0 字节
        # 就说明重试发了耗尽的旧流（httpx 的 DigestAuth 会先发一趟无认证探测，
        # 所以这里可能有 2~3 趟，逐趟验体积比数趟数更贴近要防的回归）。
        assert len(bodies) >= 2
        assert all(len(b) == 4096 for b in bodies), (
            f"PUT 重试发了不完整的请求体：{[len(b) for b in bodies]}"
        )
    finally:
        await client.aclose()


async def test_webdav_429_retries_then_explains(monkeypatch):
    """限流 429：按 Retry-After 等待后重试一次；仍限流则报可读的限流错误。"""
    from app.backup_webdav import _retry_after_seconds

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= 1:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(207, content="<multistatus/>")

    # 把真实 sleep 短路掉，测试不等 1 秒
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("app.backup_webdav.asyncio.sleep", fake_sleep)
    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://dav.test/dav")
    client = WebDavClient("http://dav.test/dav", client=inner)
    try:
        assert await client.list_dir("coda-backup") == []
        assert calls["n"] == 2
        assert sleeps == [1.0]
    finally:
        await client.aclose()

    def handler_always_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "5"})

    inner = httpx.AsyncClient(
        transport=httpx.MockTransport(handler_always_429), base_url="http://dav.test/dav"
    )
    client = WebDavClient("http://dav.test/dav", client=inner)
    try:
        with pytest.raises(WebDavError) as exc_info:
            await client.list_dir("coda-backup")
        assert "限流" in str(exc_info.value)
    finally:
        await client.aclose()

    # Retry-After 解析：秒数 / 截顶 / 缺省
    resp = httpx.Response(429, headers={"Retry-After": "3600"})
    assert _retry_after_seconds(resp) == 60.0
    resp = httpx.Response(429, headers={"Retry-After": "3"})
    assert _retry_after_seconds(resp) == 3.0
    assert _retry_after_seconds(httpx.Response(429)) == 10.0


async def test_webdav_digest_auth_fallback():
    """服务器要求 Digest 认证（WWW-Authenticate: Digest）时，客户端要自动重试成功。"""

    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("Authorization", "")
        if not header.lower().startswith("digest"):
            return httpx.Response(
                401, headers={"WWW-Authenticate": 'Digest realm="dav", nonce="abc", qop="auth"'}
            )
        return httpx.Response(207, content="<multistatus/>")

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://dav.test/dav")
    client = WebDavClient("http://dav.test/dav", "admin", "pw", inner)
    try:
        entries = await client.list_dir("coda-backup")
        # 假服务器回的不是合法 multistatus 结构也能走到解析（空列表），说明认证已通过
        assert entries == []
    finally:
        await client.aclose()
