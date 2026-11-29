"""记忆系统设置：`bm config` 外壳封装的接口测试。

只测不落库的部分（list / health 走真实 bm 子进程，set / unset 用往返验证）。
敏感键脱敏是安全边界，必须有断言。
"""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from app.runtime import memory_settings as ms


@pytest.mark.asyncio
async def test_list_config_returns_items_with_source():
    items = await ms.list_config()
    assert items, "bm config list 应返回非空列表"
    # 每项都有 key / source；source 只能是已知值
    for item in items:
        assert item.key
        assert item.source in ("file", "env", "default")


@pytest.mark.asyncio
async def test_secret_keys_are_masked():
    """敏感键（api_key 等）只回掩码 —— 明文永不下发到接口。"""
    items = await ms.list_config()
    for item in items:
        if "api_key" in item.key.lower() and item.value:
            assert set(item.value) <= {"•"}, f"{item.key} 的值未脱敏: {item.value!r}"


@pytest.mark.asyncio
async def test_get_config_finds_known_key():
    item = await ms.get_config("semantic_embedding_model")
    assert item.key == "semantic_embedding_model"
    # 本机装的是 fastembed 的英文模型；值可能升级后变化，只断言非空
    assert item.value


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


@pytest.mark.asyncio
async def test_set_secret_with_mask_keeps_original():
    """给敏感键传掩码字符串＝保持原值（不把掩码写进配置）。"""
    item = await ms.set_config("semantic_embedding_api_key", "••••••••••")
    # 未设置过的键保持 None；设置过的应保持原掩码形态（不会被掩码覆盖成明文）
    assert item.value is None or set(item.value) <= {"•"}


@pytest.mark.asyncio
async def test_doctor_returns_output():
    result = await ms.doctor()
    assert "output" in result
    assert result["output"].strip()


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


# --- 一键安装 ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_install_stream_yields_lines_then_installed(monkeypatch: pytest.MonkeyPatch):
    """安装流：逐行产出输出，最后以 installed: true 收尾（uv 正常成功的路径）。"""
    import asyncio as _asyncio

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
