"""测试库重置的唯一入口：非隔离库一律拒绝，绝不执行 ``drop_all``。

真实事故：容器里继承了 ``CODA_DATA_DIR=/app/data``，测试夹具的 ``drop_all``
把正式库清空。只靠 ``backend/conftest.py`` 改写环境变量并不够 —— 只要某次
调用没加载到那个 conftest（自定义 rootdir / confcutdir / 直接跑夹具等），
破坏性动作仍然会落到正式库上。

因此把「清库」收敛成 :func:`reset_database`：执行前先校验当前引擎确实指向
``backend/conftest.py`` 声明的临时根目录（``CODA_TEST_ROOT``），并且目录里的
随机令牌（``CODA_TEST_TOKEN``）与本进程一致；否则直接抛
:class:`UnsafeTestDatabase`，让测试失败而不是让用户丢数据。
"""
from __future__ import annotations

import hmac
import os
import re
from pathlib import Path
from urllib.parse import unquote, urlparse

from app.db import engine, init_db
from app.models import SQLModel

#: 与 ``backend/conftest.py`` 保持一致：引导 conftest 把随机令牌写进临时根目录，
#: 这里读回并比对。少了标记文件（例如误把 CODA_TEST_ROOT 指到正式目录）就拒绝。
TEST_ROOT_MARKER = ".coda-test-root"


class UnsafeTestDatabase(RuntimeError):
    """当前数据库不是测试临时库：拒绝执行任何破坏性操作。"""


def sqlite_path(url: str) -> Path | None:
    """从 SQLite URL 取出文件路径；非文件型 SQLite（如内存库）返回 ``None``。"""
    parsed = urlparse(url)
    if not parsed.scheme.startswith("sqlite"):
        return None
    raw = parsed.path or parsed.netloc
    if not raw or raw == ":memory:" or raw.startswith("file::memory:"):
        return None
    raw = unquote(raw)
    # 与 ``backend/conftest.py`` 保持一致：Windows 盘符路径在 URL 里会带前导
    # 斜杠（``/C:/...``），Path 会解析成当前盘的相对路径，必须先去掉。
    if re.match(r"^/[A-Za-z]:[\\/]", raw):
        raw = raw[1:]
    return Path(raw).resolve()


def assert_isolated_database(url: str | None = None) -> None:
    """确认目标库落在 ``CODA_TEST_ROOT`` 内；不满足就抛错。

    ``CODA_TEST_ROOT`` 只由 ``backend/conftest.py`` 在导入应用前设置。它缺失
    说明本次运行**没有**走隔离引导 —— 这时宁可让测试报错，也不能碰正式库。
    """
    root = os.environ.get("CODA_TEST_ROOT")
    token = os.environ.get("CODA_TEST_TOKEN")
    if not root or not token:
        raise UnsafeTestDatabase(
            "拒绝清空数据库：缺少 CODA_TEST_ROOT / CODA_TEST_TOKEN，说明测试隔离引导没有生效。"
            "请用 bash scripts/test.sh 或在 backend/ 下运行 pytest。"
        )
    resolved_root = Path(root).resolve()
    try:
        stored = (resolved_root / TEST_ROOT_MARKER).read_text(encoding="utf-8").strip()
    except OSError:
        stored = ""
    if not stored or not hmac.compare_digest(stored, token):
        raise UnsafeTestDatabase(
            f"拒绝清空数据库：{resolved_root} 不是本次测试会话的临时目录（缺少或错的隔离令牌）。"
        )
    db_path = sqlite_path(url or str(engine.url))
    if db_path is None or not db_path.is_relative_to(resolved_root):
        raise UnsafeTestDatabase(
            f"拒绝清空数据库：{db_path or url or engine.url} 不在测试临时目录 "
            f"{resolved_root} 内。测试绝不允许碰正式库。"
        )


async def reset_database(url: str | None = None) -> None:
    """清空并重建测试库。调用方无需再自己 ``drop_all``。"""
    assert_isolated_database(url)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.drop_all)
    await init_db()
