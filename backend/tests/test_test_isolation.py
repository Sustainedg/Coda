"""测试自身的数据隔离：继承正式库路径时也必须落到临时目录。

真实事故：容器里 ``CODA_DATA_DIR=/app/data`` 被 pytest 继承，旧引导用
``setdefault`` 没有覆盖它，测试夹具的 ``drop_all`` 直接清空了 Docker 正式库。
这里用子进程复现「从容器继承路径」的场景，确保引导层会强制改写且不碰哨兵文件。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent


def test_conftest_overrides_inherited_production_paths(tmp_path: Path) -> None:
    sentinel = tmp_path / "coda.db"
    sentinel.write_bytes(b"must-not-be-touched")
    env = os.environ.copy()
    env.update(
        {
            "CODA_DATA_DIR": str(tmp_path),
            "CODA_DATABASE_URL": f"sqlite+aiosqlite:///{sentinel}",
            "CODA_WORKSPACE_DIR": str(tmp_path / "workspaces"),
        }
    )
    code = """
import json
import conftest
from app.settings import get_settings

settings = get_settings()
print(json.dumps({
    "data_dir": str(settings.data_dir),
    "database_url": settings.sqlalchemy_url,
    "workspace_dir": str(settings.workspaces_root),
    "test_root": str(conftest._DATA_DIR),
}))
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=BACKEND,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    resolved = json.loads(result.stdout)

    assert sentinel.read_bytes() == b"must-not-be-touched"
    assert Path(resolved["data_dir"]) == Path(resolved["test_root"])
    assert resolved["data_dir"] != str(tmp_path)
    assert sentinel.as_posix() not in resolved["database_url"]
    assert resolved["test_root"] in resolved["database_url"]
    assert resolved["test_root"] in resolved["workspace_dir"]


def test_assert_isolated_rejects_non_temporary_database() -> None:
    """在子进程里复现：导入引导 conftest 会写环境变量，不能污染主测试进程。

    早期版本在主进程里 importlib 执行 ``backend/conftest.py``，模块级代码会把
    ``CODA_DATA_DIR`` / ``CODA_TEST_ROOT`` 改成另一套临时目录，后续用例的清库
    校验就会误判。这里改成子进程，进程内的断言也仍然覆盖「拒绝正式库」。
    """
    code = (
        "import importlib.util, os\n"
        "from pathlib import Path\n"
        "spec = importlib.util.spec_from_file_location('coda_root_conftest', Path('conftest.py'))\n"
        "assert spec and spec.loader\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        "os.environ['CODA_DATA_DIR'] = '/app/data'\n"
        "os.environ['CODA_DATABASE_URL'] = 'sqlite+aiosqlite:////app/data/coda.db'\n"
        "m._assert_isolated()\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=BACKEND,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "拒绝启动 pytest" in result.stderr


def test_setdefault_would_have_kept_production_path() -> None:
    """把事故机制钉住：``setdefault`` 在变量已存在时不会改写。"""
    inherited = {"CODA_DATA_DIR": "/app/data"}
    inherited.setdefault("CODA_DATA_DIR", "/tmp/isolated")
    assert inherited["CODA_DATA_DIR"] == "/app/data"


def test_reset_refuses_production_database(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """清库入口只认隔离根目录：正式库路径必须直接拒绝。"""
    import db_reset

    isolated = tmp_path / "isolated"
    isolated.mkdir()
    (isolated / db_reset.TEST_ROOT_MARKER).write_text("token", encoding="utf-8")
    monkeypatch.setenv("CODA_TEST_ROOT", str(isolated))
    monkeypatch.setenv("CODA_TEST_TOKEN", "token")
    with pytest.raises(db_reset.UnsafeTestDatabase, match="不在测试临时目录"):
        db_reset.assert_isolated_database("sqlite+aiosqlite:////app/data/coda.db")


def test_reset_requires_test_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """没有隔离标记就拒绝 —— 这是 conftest 没被加载时的最后一道闸。"""
    import db_reset

    monkeypatch.delenv("CODA_TEST_ROOT", raising=False)
    with pytest.raises(db_reset.UnsafeTestDatabase, match="缺少 CODA_TEST_ROOT"):
        db_reset.assert_isolated_database("sqlite+aiosqlite:////tmp/whatever.db")


def test_reset_rejects_wrong_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """只设路径没有用：令牌对不上同样拒绝（防止误把根目录指到正式目录）。"""
    import db_reset

    (tmp_path / db_reset.TEST_ROOT_MARKER).write_text("issued-by-conftest", encoding="utf-8")
    monkeypatch.setenv("CODA_TEST_ROOT", str(tmp_path))
    monkeypatch.setenv("CODA_TEST_TOKEN", "something-else")
    with pytest.raises(db_reset.UnsafeTestDatabase, match="隔离令牌"):
        db_reset.assert_isolated_database(f"sqlite+aiosqlite:///{tmp_path / 'coda.db'}")


def test_reset_rejects_missing_marker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """目录里没有标记文件（例如 /app/data）就不能清库。"""
    import db_reset

    monkeypatch.setenv("CODA_TEST_ROOT", str(tmp_path))
    monkeypatch.setenv("CODA_TEST_TOKEN", "any")
    with pytest.raises(db_reset.UnsafeTestDatabase, match="隔离令牌"):
        db_reset.assert_isolated_database(f"sqlite+aiosqlite:///{tmp_path / 'coda.db'}")


def test_drop_guard_blocks_run_without_root_conftest(tmp_path: Path) -> None:
    """复现「没加载 backend/conftest.py」的调用：清库必须失败，正式库字节不变。

    只看环境变量不够 —— 只要某次 pytest 调用换了 rootdir / confcutdir，引导
    conftest 就可能不执行。这里故意绕开它，验证 ``tests/db_reset.py`` 自己会拦。
    """
    prod_dir = tmp_path / "prod"
    prod_dir.mkdir()
    sentinel = prod_dir / "coda.db"
    sentinel.write_bytes(b"must-not-be-touched")

    probe_dir = tmp_path / "probe"
    probe_dir.mkdir()
    probe = probe_dir / "test_guard_probe.py"
    probe.write_text(
        "import asyncio\n"
        "from db_reset import reset_database\n"
        "\n"
        "def test_guard():\n"
        "    asyncio.run(reset_database())\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env.pop("CODA_TEST_ROOT", None)
    env.update(
        {
            "CODA_DATA_DIR": str(prod_dir),
            "CODA_DATABASE_URL": f"sqlite+aiosqlite:///{sentinel}",
            "CODA_WORKSPACE_DIR": str(prod_dir / "workspaces"),
            "PYTHONPATH": f"{BACKEND}{os.pathsep}{BACKEND / 'tests'}",
        }
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(probe),
            "-q",
            "-p",
            "no:cacheprovider",
            "--confcutdir",
            str(tmp_path),
        ],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert sentinel.read_bytes() == b"must-not-be-touched"
