"""对外 MCP Server 的架构守卫：分层、单一边界与禁止反向依赖。"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sqlmodel import SQLModel

APP_DIR = Path(__file__).resolve().parent.parent / "app"
MCP_DIR = APP_DIR / "mcp_server"


def _refs(path: Path) -> list[str]:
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


def _is_app_ref(ref: str) -> bool:
    return bool(ref) and ref.split(".")[0] not in {
        "asyncio",
        "contextlib",
        "__future__",
        "dataclasses",
        "datetime",
        "hashlib",
        "json",
        "logging",
        "mimetypes",
        "pathlib",
        "re",
        "secrets",
        "time",
        "typing",
        "urllib",
        "uuid",
    } and not ref.startswith(("fastapi", "pydantic", "sqlalchemy", "sqlmodel", "starlette"))


def test_protocol_is_a_pure_leaf():
    refs = _refs(MCP_DIR / "protocol.py")
    assert [ref for ref in refs if ref.startswith("app") or ref in (
        "api", "runtime", "models", "db", "settings", "collab", "im", "agents"
    )] == []
    for ref in refs:
        root = ref.split(".")[0]
        assert root in {"dataclasses", "typing", "pydantic", "json", "__future__"}, ref


@pytest.mark.parametrize(
    ("filename", "allowed"),
    [
        ("tables.py", {"models"}),
        ("auth.py", {"db", "models", "settings", "mcp_server"}),
        ("registry.py", {"mcp_server"}),
        ("observer.py", {"credentials", "mcp_server"}),
        ("transport.py", {"mcp_server"}),
        ("api.py", {"auth_deps", "db", "models", "settings", "mcp_server"}),
    ],
)
def test_module_import_whitelist(filename: str, allowed: set[str]):
    refs = _refs(MCP_DIR / filename)
    offenders = []
    for ref in refs:
        if not _is_app_ref(ref):
            continue
        root = ref.split(".")[0]
        if root == "mcp_server" or root in allowed:
            continue
        offenders.append(ref)
    assert offenders == [], f"{filename} 越层依赖：{offenders}"
    # 严禁 tools / transport / observer 绕过 bridge 直接碰运行层 / 协作域 / API
    if filename in {"observer.py", "transport.py", "registry.py", "auth.py", "api.py"}:
        assert not any(
            ref.startswith(("runtime", "collab", "api", "im")) for ref in refs
        ), f"{filename} 不应直接依赖 runtime/collab/api/im：{refs}"


def test_tools_only_use_the_allowed_facade():
    allowed_roots = {"mcp_server", "attachments"}
    for path in sorted((MCP_DIR / "tools").glob("*.py")):
        refs = _refs(path)
        offenders = []
        for ref in refs:
            if not _is_app_ref(ref):
                continue
            root = ref.split(".")[0]
            if root in allowed_roots:
                continue
            offenders.append(ref)
        assert offenders == [], f"{path.name} 越层依赖：{offenders}"
        assert not any(
            ref.startswith(("runtime", "collab", "api", "im", "db", "models"))
            for ref in refs
        ), f"{path.name} 不得直接操作内部表 / 运行层：{refs}"


def test_bridge_is_the_only_runtime_and_collab_edge():
    bridge_refs = _refs(MCP_DIR / "bridge.py")
    forbidden = [
        ref for ref in bridge_refs if ref == "api" or ref.startswith("api.") or ref == "im" or ref.startswith("im.")
    ]
    assert forbidden == [], f"bridge.py 不得依赖 api / im：{forbidden}"
    assert any(ref.startswith("runtime") for ref in bridge_refs)
    assert any(ref.startswith("collab") for ref in bridge_refs)
    for path in sorted(MCP_DIR.rglob("*.py")):
        if path.name == "bridge.py":
            continue
        refs = _refs(path)
        assert not any(
            ref == "runtime" or ref.startswith("runtime.") or ref == "collab" or ref.startswith("collab.")
            for ref in refs
        ), f"{path.relative_to(APP_DIR)} 绕过 bridge 直接访问运行层 / 协作域：{refs}"


def test_framework_layers_do_not_reverse_depend_on_mcp_server():
    offenders: list[str] = []
    targets = [
        *(APP_DIR / "agents").rglob("*.py"),
        *(APP_DIR / "runtime").rglob("*.py"),
        *(APP_DIR / "collab").rglob("*.py"),
        *(APP_DIR / "im").rglob("*.py"),
    ]
    for path in sorted(targets):
        for ref in _refs(path):
            if ref == "mcp_server" or ref.startswith("mcp_server."):
                offenders.append(f"{path.relative_to(APP_DIR)} → {ref}")
    assert offenders == [], "框架层反向依赖了对外 MCP 域：" + "；".join(offenders)


def test_mcp_server_has_no_kernel_specific_branches():
    source = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(MCP_DIR.rglob("*.py"))
    )
    assert "type_id ==" not in source
    for kernel_id in (
        "claude-code",
        "codex",
        "antigravity-cli",
        "openai-harness",
        "custom-cli",
        "hermes-agent",
        "deepseek-harness",
        "codebuddy-cli",
        "doubao-cli",
        "qwen-cli",
        "pi",
    ):
        assert f'"{kernel_id}"' not in source
        assert f"'{kernel_id}'" not in source


def test_mcp_tables_are_registered_for_create_all():
    import app.mcp_server.tables  # noqa: F401 - 触发注册

    assert "mcp_access_tokens" in SQLModel.metadata.tables


def test_event_protocol_was_not_extended():
    from app.agents.events import EventType

    assert len(EventType) == 14


def test_frontend_conversation_export_filters_observability_parts():
    """对话导出不得把外部 MCP 观测落库的 log / error 块混进正文。"""
    text = (
        APP_DIR.parent.parent / "frontend" / "src" / "lib" / "conversationExport.ts"
    ).read_text(encoding="utf-8")
    assert "part.kind !== 'log'" in text
    assert "part.kind !== 'error'" in text
