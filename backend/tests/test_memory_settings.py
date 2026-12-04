"""记忆系统设置：`bm config` 外壳封装的接口测试。

只测不落库的部分（list / health 走真实 bm 子进程，set / unset 用往返验证）。
敏感键脱敏是安全边界，必须有断言。

真实 bm 调用的用例只在**装了 basic-memory 的机器**上跑（开发机 / 部署容器）；
CI 的干净 runner 上没有 bm —— basic-memory 要求 Python ≥3.12，项目锁 3.11，
没法作为 CI 依赖装出来，这些用例按环境探测跳过（与符号链接能力探测同风格）。
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from app.runtime import memory_settings as ms


def _bm_installed() -> bool:
    """本机是否装了 bm（找不到就是「未安装」环境，真实调用用例跳过）。"""
    try:
        ms.find_bm()
        return True
    except ms.MemoryNotInstalledError:
        return False


#: 真实 bm 子进程用例的环境门槛；与「未安装场景」组（mock find_bm）互补。
needs_bm = pytest.mark.skipif(not _bm_installed(), reason="本机未安装 basic-memory")


@needs_bm
@pytest.mark.asyncio
async def test_list_config_returns_items_with_source():
    items = await ms.list_config()
    assert items, "bm config list 应返回非空列表"
    # 每项都有 key / source；source 只能是已知值
    for item in items:
        assert item.key
        assert item.source in ("file", "env", "default")


@needs_bm
@pytest.mark.asyncio
async def test_secret_keys_are_masked():
    """敏感键（api_key 等）只回掩码 —— 明文永不下发到接口。"""
    items = await ms.list_config()
    for item in items:
        if "api_key" in item.key.lower() and item.value:
            assert set(item.value) <= {"•"}, f"{item.key} 的值未脱敏: {item.value!r}"


@needs_bm
@pytest.mark.asyncio
async def test_get_config_finds_known_key():
    item = await ms.get_config("semantic_embedding_model")
    assert item.key == "semantic_embedding_model"
    # 本机装的是 fastembed 的英文模型；值可能升级后变化，只断言非空
    assert item.value


@needs_bm
@pytest.mark.asyncio
async def test_set_and_unset_round_trip():
    """写 → 读 → 恢复默认 的往返（用无害的 batch_size 键）。"""
    original = await ms.get_config("semantic_embedding_batch_size")
    try:
        item = await ms.set_config("semantic_embedding_batch_size", "4")
        assert item.value == "4"
    finally:
        await ms.unset_config("semantic_embedding_batch_size")
    restored = await ms.get_config("semantic_embedding_batch_size")
    assert restored.value == original.value


@needs_bm
@pytest.mark.asyncio
async def test_set_secret_with_mask_keeps_original():
    """给敏感键传掩码字符串＝保持原值（不把掩码写进配置）。"""
    item = await ms.set_config("semantic_embedding_api_key", "••••••••••")
    # 未设置过的键保持 None；设置过的应保持原掩码形态（不会被掩码覆盖成明文）
    assert item.value is None or set(item.value) <= {"•"}


@needs_bm
@pytest.mark.asyncio
async def test_doctor_returns_output():
    result = await ms.doctor(self_test=False)
    assert "output" in result
    assert result["output"].strip()


@needs_bm
@pytest.mark.asyncio
async def test_storage_stats_shape():
    stats = await ms.storage_stats()
    assert set(stats) == {"database_path", "database_size", "project_count"}
    assert stats["database_size"] >= 0


# --- 未安装场景：接口应回「待安装」而不是 503 -----------------------------------


def test_find_bm_raises_not_installed_when_missing():
    """bm 不存在时抛 MemoryNotInstalledError（而非普通 MemorySettingsError）。"""
    env = {"HOME": "/nonexistent", "PATH": "/nonexistent", "CODA_BM_PATH": ""}
    with patch.dict(os.environ, env):
        with patch.object(ms.shutil, "which", return_value=None):
            with patch.object(Path, "is_file", return_value=False):
                with pytest.raises(ms.MemoryNotInstalledError):
                    ms.find_bm()


def test_not_installed_is_memory_settings_error():
    """子类关系保证既有 except 顺序兼容（先 except 子类再父类）。"""
    assert issubclass(ms.MemoryNotInstalledError, ms.MemorySettingsError)


def test_bm_candidates_honor_explicit_env():
    """CODA_BM_PATH 显式指定时排在候选首位。"""
    with patch.dict(os.environ, {"CODA_BM_PATH": "/custom/bm", "HOME": "/some/home"}):
        candidates = ms.bm_candidates()
        assert candidates[0] == "/custom/bm"
        # HOME 跟随：uv 标准两个位置都在候选里
        assert "/some/home/.local/bin/bm" in candidates
        assert "/some/home/.local/share/uv/tools/basic-memory/bin/bm" in candidates


# --- bm 的运行环境：HOME 必须对齐到 bm 的安装位置 --------------------------------


def test_bm_home_follows_installed_location(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """bm 装在 <home>/.local 下时，从路径反推 home（服务 HOME 不一致也能用对库）。"""
    bm = tmp_path / ".local" / "bin" / "bm"
    bm.parent.mkdir(parents=True)
    bm.write_text("#!/bin/sh\n")
    bm.chmod(0o755)
    monkeypatch.setattr(ms, "find_bm", lambda: str(bm))
    monkeypatch.delenv("BASIC_MEMORY_CONFIG_DIR", raising=False)

    assert ms.bm_home() == tmp_path
    assert ms.bm_config_dir() == tmp_path / ".basic-memory"


def test_bm_env_aligns_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """服务 HOME 是 /root 时，bm 子进程仍用 bm 所在 HOME，避免打开空库卡住。"""
    bm = tmp_path / ".local" / "bin" / "bm"
    monkeypatch.setattr(ms, "find_bm", lambda: str(bm))
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.delenv("BASIC_MEMORY_CONFIG_DIR", raising=False)

    assert ms._bm_env()["HOME"] == str(tmp_path)


def test_bm_env_strips_mcp_project_constraints(monkeypatch: pytest.MonkeyPatch):
    """管理命令（project info / doctor）不能被服务环境里的 MCP 项目约束影响。"""
    monkeypatch.setattr(ms, "find_bm", lambda: "/app/data/home/.local/bin/bm")
    monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "agent-shared")
    monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECTS", "main,agent-shared")
    env = ms._bm_env()
    assert "BASIC_MEMORY_MCP_PROJECT" not in env
    assert "BASIC_MEMORY_MCP_PROJECTS" not in env


def test_bm_env_respects_explicit_config_dir(monkeypatch: pytest.MonkeyPatch):
    """显式 BASIC_MEMORY_CONFIG_DIR 是换库开关：此时不抢 HOME。"""
    monkeypatch.setattr(ms, "find_bm", lambda: "/app/data/home/.local/bin/bm")
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.setenv("BASIC_MEMORY_CONFIG_DIR", "/custom/memory")

    assert ms._bm_env()["HOME"] == "/root"
    assert ms.bm_config_dir() == Path("/custom/memory")


@pytest.mark.asyncio
async def test_doctor_uses_long_timeout(monkeypatch: pytest.MonkeyPatch):
    """doctor 要做索引 / 检索自检（实测可到 25s），不能沿用配置命令的 30s 超时。"""
    calls: dict = {}

    async def fake_run(args, *, timeout=ms._TIMEOUT_SECONDS):
        calls["args"] = args
        calls["timeout"] = timeout
        return "ok"

    monkeypatch.setattr(ms, "_run", fake_run)
    assert (await ms.doctor())["output"] == "ok"
    assert calls["args"] == ["doctor"]
    assert calls["timeout"] == ms._DOCTOR_TIMEOUT_SECONDS
    assert calls["timeout"] > ms._TIMEOUT_SECONDS
    # 面板按需检查默认跳过 embedding 自检，避免 120 秒超时。
    assert (await ms.doctor(self_test=False))["output"] == "ok"
    assert calls["args"] == ["doctor", "--skip-self-test"]


@pytest.mark.asyncio
async def test_run_injects_bm_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """所有 bm 子命令（config / doctor / project）都带对齐后的 HOME。"""
    bm = tmp_path / ".local" / "bin" / "bm"
    monkeypatch.setattr(ms, "find_bm", lambda: str(bm))
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.delenv("BASIC_MEMORY_CONFIG_DIR", raising=False)
    captured: dict = {}

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return b"ok", b""

    async def fake_exec(*args, **kwargs):
        captured.update(kwargs)
        return FakeProcess()

    monkeypatch.setattr(ms.asyncio, "create_subprocess_exec", fake_exec)
    assert await ms._run(["doctor"]) == "ok"
    assert captured["env"]["HOME"] == str(tmp_path)


# --- 配置缓存 / 轻量健康检查 ------------------------------------------------------


@pytest.mark.asyncio
async def test_list_config_cache_avoids_repeated_subprocess(monkeypatch: pytest.MonkeyPatch):
    """TTL 内重复读配置命中缓存；force=True 才重新起 bm。"""
    ms.invalidate_config_cache()
    calls = 0
    payload = json.dumps([{"key": "auto_update", "value": "True", "source": "file"}])

    async def fake_run(args, *, timeout=ms._TIMEOUT_SECONDS):
        nonlocal calls
        calls += 1
        return payload

    monkeypatch.setattr(ms, "_run", fake_run)
    first = await ms.list_config()
    second = await ms.list_config()
    assert calls == 1
    assert first == second
    await ms.list_config(force=True)
    assert calls == 2
    ms.invalidate_config_cache()


@pytest.mark.asyncio
async def test_stale_cache_returns_old_items_and_refreshes_background(
    monkeypatch: pytest.MonkeyPatch,
):
    """stale-while-revalidate：缓存过期先回旧值，后台刷新后缓存变新。"""
    ms.invalidate_config_cache()
    calls = 0
    payloads = [
        json.dumps([{"key": "auto_update", "value": "old", "source": "file"}]),
        json.dumps([{"key": "auto_update", "value": "new", "source": "file"}]),
    ]

    async def fake_run(args, *, timeout=ms._TIMEOUT_SECONDS):
        nonlocal calls
        calls += 1
        return payloads[min(calls, len(payloads)) - 1]

    monkeypatch.setattr(ms, "_run", fake_run)
    await ms.list_config()  # 第一次：填充缓存
    # 把缓存时间戳拨回 TTL 之前，模拟「过期但还有旧值」
    cached_at, cached_items = ms._config_cache
    ms._config_cache = (cached_at - ms._CONFIG_CACHE_TTL_SECONDS - 1, cached_items)
    items, refreshing = await ms.list_config_with_refreshing()
    assert refreshing is True, "过期缓存应触发后台刷新标记"
    assert items[0].value == "old", "过期缓存应先返回旧值（面板秒开）"
    assert calls == 1, "返回旧值不应同步起子进程"
    # 等后台刷新任务跑完
    for _ in range(100):
        if not ms._config_refreshing:
            break
        await asyncio.sleep(0.01)
    assert ms._config_refreshing is False
    fresh, refreshing2 = await ms.list_config_with_refreshing()
    assert refreshing2 is False, "后台刷新完成后缓存应已变新"
    assert fresh[0].value == "new"
    assert calls == 2
    ms.invalidate_config_cache()


@pytest.mark.asyncio
async def test_quick_health_does_not_run_doctor(monkeypatch: pytest.MonkeyPatch):
    """首屏健康检查只读文件与 config.json，绝不触发 bm doctor。"""
    monkeypatch.setattr(ms, "find_bm", lambda: "/fake/bm")

    async def stats() -> dict:
        return {"database_path": "/tmp/memory.db", "database_size": 1, "project_count": 2}

    async def doctor() -> dict:
        raise AssertionError("首屏健康检查不应调用 bm doctor")

    monkeypatch.setattr(ms, "storage_stats", stats)
    monkeypatch.setattr(ms, "doctor", doctor)
    assert await ms.quick_health() == {
        "database_path": "/tmp/memory.db",
        "database_size": 1,
        "project_count": 2,
    }


@pytest.mark.asyncio
async def test_set_embedding_provider_rejects_chinese_description(
    monkeypatch: pytest.MonkeyPatch,
):
    """提供商是枚举值：填「云端 api」这种中文描述必须在保存时拒绝。"""

    async def boom(*args, **kwargs):
        raise AssertionError("非法提供商不该落到 bm 子进程")

    monkeypatch.setattr(ms, "_run", boom)
    with pytest.raises(ms.MemorySettingsError, match="fastembed / openai / litellm"):
        await ms.set_config("semantic_embedding_provider", "云端 api")


@pytest.mark.asyncio
async def test_embedding_status_reports_invalid_provider(monkeypatch: pytest.MonkeyPatch):
    """配置里已有非法提供商时，直接给可读错误，不必再跑 project info。"""
    items = [ms.MemoryConfigItem("semantic_embedding_provider", "云端 api", "file")]

    async def fake_list_config(*, force: bool = False):
        return items

    async def boom(*args, **kwargs):
        raise AssertionError("提供商非法时不该再跑 project info")

    monkeypatch.setattr(ms, "list_config", fake_list_config)
    monkeypatch.setattr(ms, "_run", boom)
    status = await ms.embedding_status(force=True)
    assert "不支持" in status["config"]["error"]
    assert status["projects"] == []


@pytest.mark.asyncio
async def test_embedding_status_parses_config_and_project(monkeypatch: pytest.MonkeyPatch):
    """向量状态：配置摘要来自 bm config，项目状态来自 project info 的 embedding_status。"""
    items = [
        ms.MemoryConfigItem("semantic_embedding_provider", "openai", "file"),
        ms.MemoryConfigItem("semantic_embedding_model", "text-embedding-3-small", "file"),
        ms.MemoryConfigItem("semantic_embedding_api_base", "https://api.example/v1", "file"),
        ms.MemoryConfigItem("semantic_embedding_api_key", "sk-…masked", "file"),
        ms.MemoryConfigItem("semantic_embedding_dimensions", "1536", "file"),
    ]

    async def fake_list_config(*, force: bool = False):
        return items

    async def fake_run(args, *, timeout=ms._TIMEOUT_SECONDS):
        return json.dumps(
            {
                "embedding_status": {
                    "embedding_provider": "openai",
                    "embedding_model": "text-embedding-3-small",
                    "embedding_dimensions": 1536,
                    "total_embeddings": 10,
                    "total_chunks": 12,
                    "reindex_recommended": True,
                    "reindex_reason": "model changed",
                    "semantic_search_enabled": True,
                    "vector_runtime_available": True,
                }
            }
        )

    monkeypatch.setattr(ms, "list_config", fake_list_config)
    monkeypatch.setattr(ms, "_config_projects", lambda: {"main": "/tmp/main"})
    monkeypatch.setattr(ms, "_project_in_db", lambda name: True)
    monkeypatch.setattr(ms, "_run", fake_run)
    status = await ms.embedding_status(force=True)
    assert status["config"]["provider"] == "openai"
    assert status["config"]["api_key_set"] is True
    assert status["config"]["dimensions"] == 1536
    project = status["projects"][0]
    assert project["name"] == "main"
    assert project["reindex_recommended"] is True
    assert project["reindex_reason"] == "model changed"


@pytest.mark.asyncio
async def test_embedding_probe_parses_last_json_line(monkeypatch: pytest.MonkeyPatch):
    """探测子进程即使先输出日志，也应取最后一行 JSON。"""
    monkeypatch.setattr(ms, "bm_python", lambda: "/fake/python")
    monkeypatch.setattr(ms, "_bm_env", lambda: {})

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return (
                b"log line\n{\"ok\": true, \"model\": \"m\", \"dimensions\": 3}\n",
                b"",
            )

        def kill(self):
            return None

        async def wait(self):
            return 0

    async def fake_exec(*args, **kwargs):
        return FakeProcess()

    monkeypatch.setattr(ms.asyncio, "create_subprocess_exec", fake_exec)
    result = await ms.test_embedding_model()
    assert result["ok"] is True
    assert result["dimensions"] == 3


# --- 项目注册：以 config.json 为准（MCP 解析项目的来源） --------------------------


def _write_config(tmp_path: Path, projects: dict) -> Path:
    config_dir = tmp_path / ".basic-memory"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps({"projects": projects}, ensure_ascii=False), encoding="utf-8"
    )
    return config_dir


@pytest.mark.asyncio
async def test_ensure_project_reads_config_not_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """项目已在 config.json：直接返回路径，不再起 bm 子进程。"""
    config_dir = _write_config(
        tmp_path, {"agent-shared": {"path": str(tmp_path / "shared-notes")}}
    )
    monkeypatch.setattr(ms, "bm_config_dir", lambda: config_dir)
    # 索引层已有该项目，避免触发对账子进程
    monkeypatch.setattr(ms, "_project_in_db", lambda name: True)

    async def boom(*args, **kwargs):
        raise AssertionError("config 已有项目，不该再跑 bm project add")

    monkeypatch.setattr(ms, "_run", boom)
    path = await ms.ensure_project("agent-shared")
    assert path == tmp_path / "shared-notes"


@pytest.mark.asyncio
async def test_ensure_project_repairs_db_only_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """数据库已有项目但 config.json 没写：按 DB 里的原路径补 config（不新建空目录）。"""
    config_dir = _write_config(tmp_path, {"main": {"path": str(tmp_path / "main")}})
    original = tmp_path / "original-agent-notes"
    con = sqlite3.connect(config_dir / "memory.db")
    con.execute("CREATE TABLE project (name TEXT, path TEXT)")
    con.execute("INSERT INTO project VALUES (?, ?)", ("agent-x", str(original)))
    con.commit()
    con.close()
    monkeypatch.setattr(ms, "bm_config_dir", lambda: config_dir)
    monkeypatch.setattr(
        ms, "project_directory", lambda name: tmp_path / "memory-projects" / name
    )

    path = await ms.ensure_project("agent-x")

    assert path == original, "必须复用数据库里的历史路径，不能指向新的空目录"
    data = json.loads((config_dir / "config.json").read_text(encoding="utf-8"))
    assert data["projects"]["agent-x"]["path"] == str(original)
    assert data["projects"]["main"]["path"] == str(tmp_path / "main"), "不能冲掉已有项目"


@pytest.mark.asyncio
async def test_ensure_project_writes_config_before_bm_add(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """新项目直接补 config.json（bm 下次启动会按它对账建库），不依赖 bm 子进程。"""
    config_dir = _write_config(tmp_path, {})
    monkeypatch.setattr(ms, "bm_config_dir", lambda: config_dir)
    monkeypatch.setattr(
        ms, "project_directory", lambda name: tmp_path / "memory-projects" / name
    )

    async def root() -> Path:
        return tmp_path / "notes"

    monkeypatch.setattr(ms, "effective_notes_root", root)

    async def boom(*args, **kwargs):
        raise AssertionError("直接写 config 成功时不该再跑 bm project add")

    monkeypatch.setattr(ms, "_run", boom)
    path = await ms.ensure_project("agent-new")

    data = json.loads((config_dir / "config.json").read_text(encoding="utf-8"))
    assert data["projects"]["agent-new"]["path"] == str(path)


def test_notes_path_layout_and_default_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """共享库 / 独立库分到 shared/ 与 agents/ 子目录；默认根在 bm HOME 下。"""
    root = tmp_path / "notes"
    assert ms.notes_path(root, "agent-shared") == root / "shared"
    assert ms.notes_path(root, "agent-8cafe430") == root / "agents" / "agent-8cafe430"
    assert ms.notes_path(root, "custom") == root / "projects" / "custom"

    monkeypatch.setattr(ms, "bm_home", lambda: tmp_path / "home")
    assert ms.default_notes_root() == tmp_path / "home" / "memory" / "notes"
    assert ms.default_state_root() == tmp_path / "home" / ".basic-memory"


def test_bm_config_dir_prefers_platform_state_root_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """平台设置里的本体目录优先于环境变量与 bm HOME（面板改完立刻生效）。"""
    monkeypatch.setattr(ms, "read_state_root_sync", lambda: str(tmp_path / "state"))
    monkeypatch.setenv("BASIC_MEMORY_CONFIG_DIR", "/explicit/dir")
    monkeypatch.setenv("HOME", "/root")
    assert ms.bm_config_dir() == tmp_path / "state"


def test_bm_config_dir_falls_back_to_explicit_env_then_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """没有平台设置时：显式 BASIC_MEMORY_CONFIG_DIR 优先，其次 bm HOME。"""
    monkeypatch.setattr(ms, "read_state_root_sync", lambda: None)
    monkeypatch.setenv("BASIC_MEMORY_CONFIG_DIR", "/explicit/dir")
    assert ms.bm_config_dir() == Path("/explicit/dir")
    monkeypatch.delenv("BASIC_MEMORY_CONFIG_DIR")
    monkeypatch.setattr(ms, "bm_home", lambda: tmp_path)
    assert ms.bm_config_dir() == tmp_path / ".basic-memory"


def test_validate_state_root_rejects_overlap_with_notes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """本体目录不能与笔记根目录 / 已有项目重叠（互为兄弟文件夹的约定）。"""
    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.setattr(ms, "_effective_notes_root_sync", lambda: notes)
    monkeypatch.setattr(ms, "_config_projects", lambda: {"main": str(tmp_path / "main")})
    monkeypatch.setattr(ms, "bm_config_dir", lambda: tmp_path / "old-state")

    for bad in (notes, notes / "inner", tmp_path / "main"):
        with pytest.raises(ms.MemorySettingsError, match="重叠"):
            ms.validate_state_root(Path(bad))
    # 兄弟文件夹合法：校验通过并返回绝对路径。
    ok = ms.validate_state_root(tmp_path / "state")
    assert ok == (tmp_path / "state").resolve()


def test_validate_state_root_rejects_relative_path():
    with pytest.raises(ms.MemorySettingsError, match="绝对路径"):
        ms.validate_state_root(Path("relative/state"))


def test_validate_state_root_rejects_unwritable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """目标目录写不进去时给出可操作的中文错误。"""
    monkeypatch.setattr(ms, "_effective_notes_root_sync", lambda: Path("/tmp/notes"))
    monkeypatch.setattr(ms, "_config_projects", lambda: {})

    def fake_mkdir(*args, **kwargs):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(ms.Path, "mkdir", fake_mkdir)
    with pytest.raises(ms.MemorySettingsError, match="不可写"):
        ms.validate_state_root(tmp_path / "state")


@pytest.mark.asyncio
async def test_set_state_root_migrates_files_and_updates_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """设置本体目录：旧目录的 config.json / memory.db 迁到新目录，设置落库。"""
    old = tmp_path / "old" / ".basic-memory"
    old.mkdir(parents=True)
    (old / "config.json").write_text(
        json.dumps({"projects": {"main": {"path": "/notes/main"}}}), encoding="utf-8"
    )
    (old / "memory.db").write_bytes(b"sqlite-bytes")
    (old / "fastembed_cache").mkdir()
    (old / "fastembed_cache" / "model.bin").write_bytes(b"model")
    new = tmp_path / "new" / "state"

    monkeypatch.setattr(ms, "bm_config_dir", lambda: old)
    monkeypatch.setattr(ms, "validate_state_root", lambda p: new)
    monkeypatch.setattr(ms, "default_state_root", lambda: old)

    stored: dict[str, str | None] = {}

    async def fake_store(key: str, value: str | None) -> None:
        stored[key] = value

    monkeypatch.setattr(ms, "_store_setting", fake_store)

    async def fake_shutdown() -> None:
        return None

    import app.runtime.memory_http as memory_http_module

    monkeypatch.setattr(memory_http_module, "shutdown", fake_shutdown)

    async def fake_view() -> dict:
        return {"state_root": str(new)}

    monkeypatch.setattr(ms, "storage_view", fake_view)
    monkeypatch.setattr(ms, "invalidate_config_cache", lambda: None)

    result = await ms.set_state_root(str(new))

    assert result == {"state_root": str(new)}
    assert stored == {"memory_state_root": str(new)}
    # 文件已复制到新目录（copy 语义，原目录保留）
    assert (new / "config.json").read_text(encoding="utf-8")
    assert (new / "memory.db").read_bytes() == b"sqlite-bytes"
    assert (new / "fastembed_cache" / "model.bin").read_bytes() == b"model"
    # 原目录保留不动
    assert (old / "config.json").exists()
    assert (old / "memory.db").exists()


@pytest.mark.asyncio
async def test_set_state_root_adopts_existing_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """目标目录已是一份旧知识库本体（config.json 可解析）：接管而非迁移。

    重装系统后把备份还原到某个目录、再在面板里指过去——bm 应立即读旧库，
    当前库不被复制过去盖掉旧数据。
    """
    old = tmp_path / "old" / ".basic-memory"
    old.mkdir(parents=True)
    (old / "config.json").write_text(
        json.dumps({"projects": {}}), encoding="utf-8"
    )
    new = tmp_path / "restored" / ".basic-memory"
    new.mkdir(parents=True)
    # 旧库特有内容：能分辨出「没有被当前库覆盖」
    (new / "config.json").write_text(
        json.dumps({"projects": {"main": {"path": "/notes/main"}}}), encoding="utf-8"
    )
    (new / "memory.db").write_bytes(b"old-sqlite-bytes")

    monkeypatch.setattr(ms, "bm_config_dir", lambda: old)
    monkeypatch.setattr(ms, "validate_state_root", lambda p: new)
    monkeypatch.setattr(ms, "default_state_root", lambda: old)
    monkeypatch.setattr(ms, "_store_setting", _noop_store(monkeypatch))

    shutdown_calls = 0

    async def fake_shutdown() -> None:
        nonlocal shutdown_calls
        shutdown_calls += 1

    import app.runtime.memory_http as memory_http_module

    monkeypatch.setattr(memory_http_module, "shutdown", fake_shutdown)
    monkeypatch.setattr(ms, "storage_view", _stub_view(new))
    monkeypatch.setattr(ms, "invalidate_config_cache", lambda: None)

    await ms.set_state_root(str(new))

    # 旧库内容原样保留，当前库没有搬过去
    assert json.loads((new / "config.json").read_text(encoding="utf-8")) == {
        "projects": {"main": {"path": "/notes/main"}}
    }
    assert (new / "memory.db").read_bytes() == b"old-sqlite-bytes"
    assert not (new / "fastembed_cache").exists()
    assert (old / "config.json").exists()
    assert shutdown_calls == 1


@pytest.mark.asyncio
async def test_set_state_root_still_rejects_junk_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """目标目录有杂物但没有 config.json：维持拒绝，不算旧知识库本体。"""
    old = tmp_path / "old" / ".basic-memory"
    old.mkdir(parents=True)
    new = tmp_path / "junk"
    new.mkdir()
    (new / "random.txt").write_text("不是知识库", encoding="utf-8")

    monkeypatch.setattr(ms, "bm_config_dir", lambda: old)
    monkeypatch.setattr(ms, "validate_state_root", lambda p: new)
    monkeypatch.setattr(ms, "default_state_root", lambda: old)

    with pytest.raises(ms.MemorySettingsError, match="不是空目录"):
        await ms.set_state_root(str(new))


def test_validate_notes_root_rejects_overlap_with_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    state = tmp_path / ".basic-memory"
    state.mkdir()
    monkeypatch.setattr(ms, "bm_config_dir", lambda: state)
    monkeypatch.setattr(ms, "_config_projects", lambda: {})

    for bad in (state, state / "notes", tmp_path):
        with pytest.raises(ms.MemorySettingsError, match="重叠"):
            ms.validate_notes_root(bad)


def test_validate_notes_root_rejects_relative_path(tmp_path: Path):
    with pytest.raises(ms.MemorySettingsError, match="绝对路径"):
        ms.validate_notes_root(Path("relative/notes"))


@pytest.mark.asyncio
async def test_ensure_project_uses_configured_notes_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """新项目落到配置的笔记根目录下；已有项目仍走 config 里的原路径。"""
    config_dir = _write_config(tmp_path, {})
    monkeypatch.setattr(ms, "bm_config_dir", lambda: config_dir)
    root = tmp_path / "custom-notes"

    async def effective() -> Path:
        return root

    monkeypatch.setattr(ms, "effective_notes_root", effective)

    async def boom(*args, **kwargs):
        raise AssertionError("写 config 成功时不该跑 bm project add")

    monkeypatch.setattr(ms, "_run", boom)
    path = await ms.ensure_project("agent-8cafe430")
    assert path == root / "agents" / "agent-8cafe430"
    data = json.loads((config_dir / "config.json").read_text(encoding="utf-8"))
    assert data["projects"]["agent-8cafe430"]["path"] == str(path)


# --- 笔记根目录迁移：文件搬移 + 记录同步 + 回滚 ------------------------------------


@pytest.mark.asyncio
async def test_set_notes_root_migrates_projects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """改笔记根目录：已有项目按布局搬移，bm project move 同步两层记录。"""
    old_root = tmp_path / "old"
    new_root = tmp_path / "kb" / "notes"
    for name, rel in (("main", "main"), ("agent-shared", "shared-lib")):
        proj = old_root / rel
        proj.mkdir(parents=True)
        (proj / "note.md").write_text(f"# {name}", encoding="utf-8")
    config_dir = _write_config(
        tmp_path,
        {
            "main": {"path": str(old_root / "main")},
            "agent-shared": {"path": str(old_root / "shared-lib")},
        },
    )
    monkeypatch.setattr(ms, "bm_config_dir", lambda: config_dir)
    monkeypatch.setattr(ms, "find_bm", lambda: "/fake/bm")

    moves: list[tuple[str, str]] = []

    async def fake_run(args, *, timeout=ms._TIMEOUT_SECONDS):
        if args[:2] == ["project", "move"]:
            moves.append((args[2], args[3]))

    async def fake_shutdown() -> None:
        return None

    import app.runtime.memory_http as memory_http_module

    monkeypatch.setattr(memory_http_module, "shutdown", fake_shutdown)
    monkeypatch.setattr(ms, "_run", fake_run)
    monkeypatch.setattr(ms, "_store_setting", _noop_store(monkeypatch))
    monkeypatch.setattr(ms, "validate_notes_root", lambda p: new_root)
    monkeypatch.setattr(ms, "storage_view", _stub_view(new_root))

    await ms.set_notes_root(str(new_root))

    # 文件按布局落位：main → projects/main（普通项目），agent-shared → shared/
    assert (new_root / "projects" / "main" / "note.md").read_text() == "# main"
    assert (new_root / "shared" / "note.md").read_text() == "# agent-shared"
    # 旧位置已空（move 语义）
    assert not (old_root / "main").exists()
    assert not (old_root / "shared-lib").exists()
    # 每个项目都跑了一次 bm project move，新路径按布局解析
    assert sorted(moves) == [
        ("agent-shared", str(new_root / "shared")),
        ("main", str(new_root / "projects" / "main")),
    ]


@pytest.mark.asyncio
async def test_set_notes_root_adopts_existing_projects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """目标位置已有一份还原的旧笔记：接管（只改记录不搬文件），索引照旧可用。"""
    old_root = tmp_path / "old"
    new_root = tmp_path / "kb" / "notes"
    # 新根目录 = 还原的旧备份：按布局摆好两份旧笔记
    for rel in ("projects/main", "shared"):
        proj = new_root / rel
        proj.mkdir(parents=True)
        (proj / "note.md").write_text("旧笔记", encoding="utf-8")
    # 当前位置也各有一份（新部署刚建出来的空壳/零星笔记）
    for rel in ("main", "shared-lib"):
        proj = old_root / rel
        proj.mkdir(parents=True)
        (proj / "note.md").write_text("新部署", encoding="utf-8")
    config_dir = _write_config(
        tmp_path,
        {
            "main": {"path": str(old_root / "main")},
            "agent-shared": {"path": str(old_root / "shared-lib")},
        },
    )
    monkeypatch.setattr(ms, "bm_config_dir", lambda: config_dir)
    monkeypatch.setattr(ms, "find_bm", lambda: "/fake/bm")

    moves: list[tuple[str, str]] = []

    async def fake_run(args, *, timeout=ms._TIMEOUT_SECONDS):
        if args[:2] == ["project", "move"]:
            moves.append((args[2], args[3]))

    import app.runtime.memory_http as memory_http_module

    async def fake_shutdown() -> None:
        return None

    monkeypatch.setattr(memory_http_module, "shutdown", fake_shutdown)
    monkeypatch.setattr(ms, "_run", fake_run)
    monkeypatch.setattr(ms, "_store_setting", _noop_store(monkeypatch))
    monkeypatch.setattr(ms, "validate_notes_root", lambda p: new_root)
    monkeypatch.setattr(ms, "storage_view", _stub_view(new_root))

    await ms.set_notes_root(str(new_root))

    # 接管：记录指到旧备份目录，两边的文件都没被搬动
    assert sorted(moves) == [
        ("agent-shared", str(new_root / "shared")),
        ("main", str(new_root / "projects" / "main")),
    ]
    assert (new_root / "projects" / "main" / "note.md").read_text() == "旧笔记"
    assert (new_root / "shared" / "note.md").read_text() == "旧笔记"
    assert (old_root / "main" / "note.md").read_text() == "新部署"
    assert (old_root / "shared-lib" / "note.md").read_text() == "新部署"


def _noop_store(monkeypatch: pytest.MonkeyPatch):
    """桩掉平台设置写入（避免依赖 SessionLocal 的事件循环环境）。"""

    async def store(key: str, value: str | None) -> None:
        return None

    return store


def _stub_view(root: Path):
    async def view() -> dict:
        return {"notes_root": str(root)}

    return view


@pytest.mark.asyncio
async def test_set_notes_root_rolls_back_on_move_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """第二个项目搬移失败：已搬的文件与记录全部回滚，回到没动过的状态。"""
    old_root = tmp_path / "old"
    proj_a = old_root / "main"
    proj_b = old_root / "shared-lib"
    for proj in (proj_a, proj_b):
        proj.mkdir(parents=True)
        (proj / "note.md").write_text("x", encoding="utf-8")
    config_dir = _write_config(
        tmp_path,
        {
            "main": {"path": str(proj_a)},
            "agent-shared": {"path": str(proj_b)},
        },
    )
    new_root = tmp_path / "kb" / "notes"
    monkeypatch.setattr(ms, "bm_config_dir", lambda: config_dir)
    monkeypatch.setattr(ms, "find_bm", lambda: "/fake/bm")

    calls = 0

    async def flaky_run(args, *, timeout=ms._TIMEOUT_SECONDS):
        nonlocal calls
        if args[:2] == ["project", "move"]:
            calls += 1
            if calls > 1:  # 第一个项目成功，第二个失败
                raise ms.MemorySettingsError("bm project move 失败：模拟错误")

    async def fake_shutdown() -> None:
        return None

    import app.runtime.memory_http as memory_http_module

    monkeypatch.setattr(memory_http_module, "shutdown", fake_shutdown)
    monkeypatch.setattr(ms, "_run", flaky_run)
    monkeypatch.setattr(ms, "validate_notes_root", lambda p: new_root)
    monkeypatch.setattr(ms, "_store_setting", _noop_store(monkeypatch))

    with pytest.raises(ms.MemorySettingsError):
        await ms.set_notes_root(str(new_root))

    # 回滚完成：文件回到旧位置、内容完好，记录也是旧路径
    assert (proj_a / "note.md").exists(), "第一个项目应当被搬回原位"
    assert (proj_b / "note.md").exists()
    data = json.loads((config_dir / "config.json").read_text(encoding="utf-8"))
    assert data["projects"]["main"]["path"] == str(proj_a)
    assert data["projects"]["agent-shared"]["path"] == str(proj_b)
    # 新目录里不该留下半成品
    assert not (new_root / "projects" / "main").exists()


@pytest.mark.asyncio
async def test_set_notes_root_rejects_crossing_projects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """两个项目的新旧路径交叉（A 要搬到 B 的旧位置上）：直接拒绝，不动文件。"""
    # main 现在在「将来 shared/ 的位置」，agent-shared 在别处 —— 搬迁顺序上冲突
    old_root = tmp_path / "old"
    proj_main = old_root / "shared"  # main 占着 shared 这个名字的位置
    proj_shared = old_root / "shared-lib"
    for proj in (proj_main, proj_shared):
        proj.mkdir(parents=True)
    config_dir = _write_config(
        tmp_path,
        {
            "main": {"path": str(proj_main)},
            "agent-shared": {"path": str(proj_shared)},
        },
    )
    new_root = old_root  # 新根 = 旧根：agent-shared 要搬进 shared/，撞上 main 的旧位
    monkeypatch.setattr(ms, "bm_config_dir", lambda: config_dir)
    monkeypatch.setattr(ms, "find_bm", lambda: "/fake/bm")
    monkeypatch.setattr(ms, "validate_notes_root", lambda p: new_root)

    async def boom(*args, **kwargs):
        raise AssertionError("交叉冲突应当在预检阶段拒绝，不该动任何文件")

    monkeypatch.setattr(ms, "_run", boom)

    with pytest.raises(ms.MemorySettingsError, match="交叉"):
        await ms.set_notes_root(str(new_root))
    # 文件原地未动
    assert proj_main.is_dir() and proj_shared.is_dir()


@pytest.mark.asyncio
async def test_set_notes_root_without_projects_is_noop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """没有任何项目（新部署 / CI）：不跑 bm、不搬文件，直接落设置。"""
    config_dir = _write_config(tmp_path, {})
    monkeypatch.setattr(ms, "bm_config_dir", lambda: config_dir)
    new_root = tmp_path / "kb" / "notes"

    async def boom(*args, **kwargs):
        raise AssertionError("没有项目时不应起 bm 子进程")

    monkeypatch.setattr(ms, "_run", boom)
    monkeypatch.setattr(ms, "validate_notes_root", lambda p: new_root)
    monkeypatch.setattr(ms, "_store_setting", _noop_store(monkeypatch))
    monkeypatch.setattr(ms, "storage_view", _stub_view(new_root))

    await ms.set_notes_root(str(new_root))  # 不应抛错


# --- 一键安装 ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_install_stream_yields_lines_then_installed(monkeypatch: pytest.MonkeyPatch):
    """安装流：逐行产出输出，最后以 installed: true 收尾（uv 正常成功的路径）。"""
    lines = [b"Resolved 1 package", b"Installed basic-memory", b""]

    class FakeProcess:
        returncode = 0
        stdout = None

        def __init__(self) -> None:
            self.stdout = _FakeReader(lines)

        def kill(self) -> None: ...
        async def wait(self) -> int:
            return 0

    class _FakeReader:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = list(chunks)

        async def readline(self) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

    async def fake_exec(*args, **kwargs):
        return FakeProcess()

    def fake_find_bm():
        return "/fake/bm"

    monkeypatch.setattr(ms.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(ms, "_find_uv", lambda: "/fake/uv")
    monkeypatch.setattr(ms, "find_bm", fake_find_bm)

    got: list[str] = []
    async for line in ms.install_basic_memory():
        got.append(line)
    assert got[:2] == ["Resolved 1 package", "Installed basic-memory"]
    assert got[-1] == "installed: true"


@pytest.mark.asyncio
async def test_install_uses_configured_proxy(monkeypatch: pytest.MonkeyPatch):
    """设置里配了网络代理：一键安装的子进程必须带上代理环境变量。"""
    captured: dict = {}

    class FakeProcess:
        returncode = 0
        stdout = None

        def __init__(self) -> None:
            self.stdout = _FakeReader()

        def kill(self) -> None: ...
        async def wait(self) -> int:
            return 0

    class _FakeReader:
        async def readline(self) -> bytes:
            return b""

    async def fake_exec(*args, **kwargs):
        captured.update(kwargs)
        return FakeProcess()

    async def fake_proxy() -> str:
        return "http://127.0.0.1:7890"

    monkeypatch.setattr(ms.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(ms, "_find_uv", lambda: "/fake/uv")
    monkeypatch.setattr(ms, "_proxy_for_install", fake_proxy)
    monkeypatch.setattr(ms, "find_bm", lambda: "/fake/bm")

    async for _ in ms.install_basic_memory():
        pass

    env = captured["env"]
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        assert env[key] == "http://127.0.0.1:7890"
    # 安装命令可能走 git，git 配置也要带上代理
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_VALUE_0"] == "http://127.0.0.1:7890"


@pytest.mark.asyncio
async def test_install_fails_on_nonzero_exit(monkeypatch: pytest.MonkeyPatch):
    """uv 退出码非零：抛中文错误（不产出 installed 标记）。"""

    class FakeProcess:
        returncode = 1
        stdout = None

        def __init__(self) -> None:
            self.stdout = _EmptyReader()

        def kill(self) -> None: ...
        async def wait(self) -> int:
            return 1

    class _EmptyReader:
        async def readline(self) -> bytes:
            return b""

    async def fake_exec(*args, **kwargs):
        return FakeProcess()

    monkeypatch.setattr(ms.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(ms, "_find_uv", lambda: "/fake/uv")
    with pytest.raises(ms.MemorySettingsError, match="安装失败"):
        async for _ in ms.install_basic_memory():
            pass
