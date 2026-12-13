"""设备域的架构守卫：把「设备域是叶子层」固化下来。

设备域（``app/devices/``）与 ``app.egress`` / ``app.credentials`` 同级：
``api`` 层与 ``runtime`` 层都可以依赖它，它**不**依赖它们。
一旦设备域反向依赖了运行层或接口层，设备就会变成「什么都知道」的黑洞，
分层也就名存实亡了。

这些断言失败通常意味着有人（很可能是 AI）图省事把转发逻辑写进了运行层，
或者让设备域直接去调接口层。遇到失败请先读 AGENTS.md §1/§2。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent.parent / "app"
DEVICES_DIR = APP_DIR / "devices"

#: 设备域允许依赖的框架模块（其余一律禁止）。
#: ``agents.events`` 是事件协议本身（转发回来的事件要还原成它），
#: ``models`` / ``db`` / ``security`` / ``settings`` 是叶子层公用件。
DEVICES_ALLOWED_FRAMEWORK = {"agents.events", "models", "db", "security", "settings"}

#: 设备域**禁止**触碰的上层前缀。
DEVICES_FORBIDDEN_ROOTS = ("api", "runtime", "collab", "im")


def _refs(path: Path) -> list[str]:
    """把文件里的 import 解析成 app 包内的点分模块路径。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package = list(path.resolve().relative_to(APP_DIR).parts[:-1])
    refs: list[str] = []

    def resolve(level: int, module: str) -> str:
        if level == 0:
            return module[4:] if module.startswith("app.") else module
        base = package[: len(package) - (level - 1)]
        return ".".join([*base, *([module] if module else [])])

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            refs.extend(resolve(0, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            refs.append(resolve(node.level, node.module or ""))
    return refs


def _device_files() -> list[Path]:
    return sorted(DEVICES_DIR.glob("*.py"))


@pytest.mark.parametrize("path", _device_files(), ids=lambda p: p.name)
def test_devices_modules_stay_inside_their_layer(path: Path):
    """设备域不得依赖 api / runtime 等上层，也不得碰协作域与 IM 域。"""
    offenders = []
    for ref in _refs(path):
        head = ref.split(".")[0]
        if head in DEVICES_FORBIDDEN_ROOTS:
            offenders.append(ref)
        elif head == "agents" and ref not in DEVICES_ALLOWED_FRAMEWORK:
            offenders.append(ref)
    assert offenders == [], (
        f"{path.name} 越层依赖了：{offenders}。设备域是叶子层，只依赖 "
        "agents.events（事件协议）、models/db/security/settings 与自身模块；"
        "转发用的运行层接口请留在 runtime / api 层。"
    )


def test_devices_domain_is_registered_in_the_database_bootstrap():
    """设备表要在 ``db.init_db`` 里注册，否则新库不会建这些表。"""
    source = (APP_DIR / "db.py").read_text(encoding="utf-8")
    assert "from .devices import tables as device_tables" in source
    assert "**device_tables.ADDITIVE_COLUMNS" in source


def test_devices_tables_declare_their_additive_columns():
    """设备表加列必须登记 ``ADDITIVE_COLUMNS``（老库不会被 ``create_all`` 补列）。"""
    from app.devices.tables import ADDITIVE_COLUMNS

    assert "devices" in ADDITIVE_COLUMNS
    assert "pinned" in ADDITIVE_COLUMNS["devices"]


def test_conversation_device_columns_are_registered():
    """对话的设备绑定列也要登记（老库启动后不能报「no such column」）。"""
    from app.models import ADDITIVE_COLUMNS

    assert "device_id" in ADDITIVE_COLUMNS["conversations"]
    assert "device_session_id" in ADDITIVE_COLUMNS["conversations"]
