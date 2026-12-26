"""桌面安装器的结构性守卫：数据目录页不能被顺手删掉。

这里只钉「契约」而不是逐行文案：NSIS 脚本 / 壳的读取逻辑都跨在 desktop/ 里，
后端测试不启动 Electron，也不要求本机装 NSIS，只用文本断言防止关键入口漂移。
真正的安装包冒烟仍由 `.github/workflows/desktop.yml` 的 Windows 构建负责。
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
NSH = REPO / "desktop" / "build" / "installer-branding.nsh"
PATHS = REPO / "desktop" / "src" / "main" / "paths.ts"
BUILDER = REPO / "desktop" / "electron-builder.yml"
MCP_SCRIPTS = REPO / "scripts" / "mcp"


def test_installer_has_a_data_directory_page() -> None:
    """安装向导要在「选择安装位置」后插入数据目录页，并把选择写进 desktop-settings.json。"""
    text = NSH.read_text(encoding="utf-8")
    for marker in (
        "customPageAfterChangeDir",
        "CodaDataDirPageCreate",
        "CodaDataDirPageLeave",
        "CodaDataDirBrowse",
        "desktop-settings.json",
        "FileWriteUTF16LE",
        "customInstall",
    ):
        assert marker in text, f"安装器缺少数据目录入口：{marker}"


def test_installer_does_not_overwrite_existing_data_dir() -> None:
    """自动更新 / 静默安装 / 已有配置都必须跳过，不能把用户的数据路径改回默认。"""
    text = NSH.read_text(encoding="utf-8")
    for marker in ("--updated", "${Silent}", "IfFileExists"):
        assert marker in text, f"安装器缺少跳过条件：{marker}"


def test_desktop_packages_builtin_mcp_scripts() -> None:
    """桌面安装包必须带 scripts/mcp，否则内置 MCP 全部起不来。

    ``builtin_mcp.py`` 用 ``<版本目录根>/scripts/mcp/<server>.py`` 推导脚本路径；
    桌面端首启只把 ``resources/app-backend`` 原样物化到 ``userData/releases/<版本>``。
    打包清单漏掉这一层时，界面仍显示「可用」，真正 spawn 才报 ENOENT —— 0.1.9 的
    图片生成 / 系统管理 / 任务进度卡就是这样集体失联的。
    """
    text = BUILDER.read_text(encoding="utf-8")
    assert "from: ../scripts/mcp" in text, "electron-builder 未打包内置 MCP 脚本"
    assert "to: app-backend/scripts/mcp" in text, "内置 MCP 脚本落地路径不对"
    for name in (
        "image_mcp_server.py",
        "coda_admin_mcp_server.py",
        "task_card_mcp_server.py",
    ):
        assert (MCP_SCRIPTS / name).is_file(), f"内置 MCP 脚本不存在：{name}"


def test_desktop_prepare_backend_checks_mcp_proxy_script() -> None:
    """prepare-backend 的脚本存在性校验要覆盖对外 MCP 的 stdio 代理脚本。"""
    text = (REPO / "desktop" / "scripts" / "prepare-backend.mjs").read_text(
        encoding="utf-8"
    )
    assert "coda_mcp_proxy.py" in text
    assert (MCP_SCRIPTS / "coda_mcp_proxy.py").is_file()


def test_shell_reads_installer_utf16_settings() -> None:
    """安装器用 UTF-16LE + BOM 写配置（中文路径），壳必须同时兼容 UTF-8 与 UTF-16LE。"""
    text = PATHS.read_text(encoding="utf-8")
    assert "toString('utf16le')" in text, "壳没有读取安装器写出的 UTF-16LE 配置"
    assert "0xff" in text and "0xfe" in text, "壳没有识别 UTF-16LE BOM"
    assert "defaultDataDir" in text, "壳缺少默认数据目录函数"
