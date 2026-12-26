"""测试夹具：每个用例都从干净的数据库开始。"""
from __future__ import annotations

import os
import stat
import textwrap

import httpx
import pytest
import pytest_asyncio

from app.main import app
from db_reset import assert_isolated_database, reset_database

#: 导入夹具前先自证隔离：即使 ``backend/conftest.py`` 因为 rootdir / confcutdir
#: 等原因没被加载，这里也会立刻中止整个测试会话，而不是让 ``drop_all`` 落到正式库。
assert_isolated_database()

#: PATH 桩要模拟的 CLI 内核（``availability()`` 会 ``shutil.which`` 它们并探测
#: ``--version``）。测试套件不应该依赖宿主机装了哪些真实内核 —— CI 的干净
#: runner 上一个都没有，「官方网关播种」「类型清单 installed=True」这些断言
#: 就全挂了。桩输出首行要匹配 ``_VERSION_OUTPUT_RE``（``名字 x.y.z``）。
_STUB_KERNELS = ("claude", "codex")

_STUB_SCRIPT = textwrap.dedent(
    """\
    #!/bin/sh
    # 测试桩：模拟一个「已安装」的 CLI 内核。任何调用都只回版本号。
    echo "{name} 0.0.0-stub"
    """
)


@pytest.fixture(scope="session", autouse=True)
def _cli_kernel_stubs(tmp_path_factory):
    """往 PATH 前部塞假内核可执行文件，让「已安装」断言与官方网关播种成立。

    覆盖两类用例：``/api/agent-types`` 的 ``availability.installed`` 与
    ``seed_if_empty`` 的播种条件（``auto_provision`` 且 ``availability().installed``）。
    真正要跑内核的集成测试都用 ``fakes/`` 里的替身脚本（显式传路径），
    不会被这个桩劫持；桩只在 PATH 查找时生效。
    """
    stub_dir = tmp_path_factory.mktemp("kernel-stubs")
    for name in _STUB_KERNELS:
        script = stub_dir / name
        script.write_text(_STUB_SCRIPT.format(name=name), encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    old_path = os.environ["PATH"]
    os.environ["PATH"] = f"{stub_dir}{os.pathsep}{old_path}"
    yield
    os.environ["PATH"] = old_path


@pytest_asyncio.fixture
async def client():
    await reset_database()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest_asyncio.fixture
async def mcp_auth_client(monkeypatch):
    """鉴权开启的客户端（对外 MCP 的令牌 / 归属 / 作用域用例使用）。"""
    from app.settings import get_settings

    monkeypatch.setattr(get_settings(), "auth_enabled", True)
    await reset_database()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_mcp_runtime_state():
    """清空对外 MCP 的进程内会话 / 并发槽位，避免用例互相串扰。"""
    yield
    from app.mcp_server import auth as mcp_auth
    from app.mcp_server import transport as mcp_transport

    mcp_auth.reset_slots()
    mcp_transport.reset_transport_state()


@pytest.fixture(autouse=True)
def _isolated_skill_libraries(tmp_path, monkeypatch):
    """每个用例一份独立的用户技能库目录。

    技能库是平台数据目录里的真实文件，跨用例复用会让「导入的技能还在」干扰下一次
    扫描与同名判断。这里只替换 ``runtime.skills`` 看到的 ``skill_libraries_root``，
    其余配置（智能体隔离目录等）沿用真实设置。
    """
    from types import SimpleNamespace

    import app.runtime.skills as skill_service

    real = skill_service.get_settings()
    stub = SimpleNamespace(
        skill_libraries_root=(tmp_path / "skill-libraries").resolve(),
        agent_homes_root=real.agent_homes_root,
    )
    monkeypatch.setattr(skill_service, "get_settings", lambda: stub)


@pytest_asyncio.fixture(autouse=True)
async def _drain_title_tasks():
    """每个用例收尾时取消还在跑的「自动起标题」后台任务。

    发一条消息就会丢一个后台任务出去（见 `runtime/titles.py`）：它要起一次真实内核。
    任务跨用例存活会占着数据库与子进程，把下一个用例的建库 / 删表堵成 database is locked。
    """
    yield
    from app.runtime import titles

    await titles.cancel_pending()


@pytest_asyncio.fixture(autouse=True)
async def _drain_collab_handles():
    """每个用例收尾时清空协作域的进程级句柄表。

    工单步骤与入口对话各有一张「正在跑」的句柄表（`collab/execution.py` 的
    `registry` / `chat_registry`）。用例里手工 `register` 的句柄如果忘了 `finish`，
    会泄漏进后面的用例 —— 「正在运行的智能体」会把幽灵岗位也列出来，
    `test_collab_api.py` 的收尾断言（列表应为空）就挂了。
    """
    yield
    from app.collab import execution

    execution.registry.clear()
    execution.chat_registry.clear()
