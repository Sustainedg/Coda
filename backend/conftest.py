"""pytest 引导：在导入应用之前，强制把数据与数据库指向临时目录。

容器里会继承 ``CODA_DATA_DIR=/app/data``（见 ``docker/Dockerfile``）。若这里只
用 ``setdefault``，测试就会把 Docker 的正式库当成测试库；测试夹具的 ``drop_all``
会直接清掉用户数据。因此这些路径变量必须**无条件覆盖**，并在导入应用前断言
数据库确实落在临时目录内。
"""
import os
import pathlib
import re
import secrets
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlparse

BACKEND = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND))

#: 所有测试共用的隔离根目录；每次 pytest 会话一个，绝不沿用外部环境变量。
_DATA_DIR = Path(tempfile.mkdtemp(prefix="coda-tests-")).resolve()
_DATABASE_PATH = _DATA_DIR / "coda.db"
#: 清库令牌：只有本文件写过标记文件，``tests/db_reset.py`` 才允许 ``drop_all``。
#: 只设 ``CODA_TEST_ROOT`` 不够 —— 误把它指到正式目录时，正式目录里没有这个标记。
TEST_ROOT_MARKER = ".coda-test-root"
_TEST_TOKEN = secrets.token_hex(16)


def _sqlite_path(url: str) -> Path | None:
    """从 SQLite URL 里取出文件路径；非文件型 SQLite 或其它数据库返回 None。"""
    parsed = urlparse(url)
    if not parsed.scheme.startswith("sqlite"):
        return None
    raw = parsed.path or parsed.netloc
    if not raw or raw == ":memory:" or raw.startswith("file::memory:"):
        return None
    raw = unquote(raw)
    # Windows 盘符路径拼成 URL 后 path 会多一个前导斜杠（``/C:/...``），
    # Path 会把它当成「当前盘的相对路径」，必须去掉，否则隔离断言永远不成立。
    if re.match(r"^/[A-Za-z]:[\\/]", raw):
        raw = raw[1:]
    return Path(raw).resolve()


def _assert_isolated() -> None:
    """在应用导入前检查路径；不满足就立即失败，绝不冒险跑 ``drop_all``。"""
    data_dir = Path(os.environ["CODA_DATA_DIR"]).resolve()
    database_url = os.environ["CODA_DATABASE_URL"]
    test_root = Path(os.environ["CODA_TEST_ROOT"]).resolve()
    db_path = _sqlite_path(database_url)
    if data_dir != _DATA_DIR or db_path != _DATABASE_PATH:
        raise RuntimeError(
            "测试数据库没有落在临时目录："
            f"CODA_DATA_DIR={data_dir}、CODA_DATABASE_URL={database_url}；"
            "拒绝启动 pytest，以免清空正式库"
        )
    if test_root != _DATA_DIR:
        raise RuntimeError(f"测试隔离标记 CODA_TEST_ROOT 异常：{test_root}")
    marker = _DATA_DIR / TEST_ROOT_MARKER
    if not marker.is_file() or marker.read_text(encoding="utf-8").strip() != _TEST_TOKEN:
        raise RuntimeError("测试隔离令牌没有写进临时目录，拒绝启动 pytest")
    if not db_path.is_relative_to(_DATA_DIR):
        raise RuntimeError(f"测试数据库不在隔离目录内：{db_path}")


#: 路径类变量必须覆盖：外部（尤其 Docker）的值会指向正式库。
os.environ["CODA_DATA_DIR"] = str(_DATA_DIR)
os.environ["CODA_DATABASE_URL"] = f"sqlite+aiosqlite:///{_DATABASE_PATH}"
os.environ["CODA_WORKSPACE_DIR"] = str(_DATA_DIR / "workspaces")
os.environ["CODA_SECRET_KEY"] = "test-secret-key"
#: 把用户家目录也指向隔离临时目录：POSIX 的 ``Path.home()`` 读 ``HOME``，
#: Windows 读 ``USERPROFILE`` —— 两者都要覆盖，否则只设 ``HOME`` 的用例在
#: Windows 上会落到真实用户目录（把内核登录态 / 配置写坏）。
_ISOLATED_HOME = _DATA_DIR / "home"
_ISOLATED_HOME.mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_ISOLATED_HOME)
os.environ["USERPROFILE"] = str(_ISOLATED_HOME)
#: Windows 的 ``Path.home()`` 默认只认 ``USERPROFILE``，而既有用例按 POSIX 约定用
#: ``monkeypatch.setenv("HOME", tmp_path)`` 隔离家目录。测试进程内统一让 ``HOME`` 优先，
#: 既对齐 POSIX 语义，也避免用例误写到真实用户目录。
if not getattr(pathlib.Path, "_coda_home_patched", False):
    _original_path_home = pathlib.Path.home

    @classmethod
    def _home(cls):  # type: ignore[no-untyped-def]
        value = os.environ.get("HOME") or os.environ.get("USERPROFILE")
        return pathlib.Path(value) if value else _original_path_home()

    pathlib.Path.home = _home  # type: ignore[method-assign]
    pathlib.Path._coda_home_patched = True
#: 给测试夹具的「清库」动作留一个可信标记：``tests/db_reset.py`` 只认这个根目录。
#: 没有它（例如某次调用没加载本文件）就拒绝 ``drop_all``，绝不让测试碰正式库。
os.environ["CODA_TEST_ROOT"] = str(_DATA_DIR)
os.environ["CODA_TEST_TOKEN"] = _TEST_TOKEN
(_DATA_DIR / TEST_ROOT_MARKER).write_text(_TEST_TOKEN, encoding="utf-8")
_assert_isolated()

#: 既有业务测试在「鉴权关闭」形态下跑：它们验的是归属无关的 CRUD / 流式 / 协作逻辑，
#: 鉴权与归属过滤由专门的 ``test_auth.py`` / ``test_ownership.py`` 在开启鉴权时验证。
os.environ["CODA_AUTH_ENABLED"] = "false"

#: 注册入口在测试里**默认开放**：归属与多用户用例要自己注册成员账号
#: （``test_ownership.py`` 还直接断言公开配置里 ``registration_open`` 为真）。
#: 宿主机可能带着 ``CODA_REGISTRATION_OPEN=false``（例如桌面壳的环境变量），
#: 那样会让这些用例莫名其妙地 403 —— 测试不该依赖外部环境，统一在这里钉死。
#: 需要验证「注册已关闭」的用例自己 monkeypatch（见 ``test_auth.py``）。
os.environ["CODA_REGISTRATION_OPEN"] = "true"
