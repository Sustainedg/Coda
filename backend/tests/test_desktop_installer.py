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


def test_shell_reads_installer_utf16_settings() -> None:
    """安装器用 UTF-16LE + BOM 写配置（中文路径），壳必须同时兼容 UTF-8 与 UTF-16LE。"""
    text = PATHS.read_text(encoding="utf-8")
    assert "toString('utf16le')" in text, "壳没有读取安装器写出的 UTF-16LE 配置"
    assert "0xff" in text and "0xfe" in text, "壳没有识别 UTF-16LE BOM"
    assert "defaultDataDir" in text, "壳缺少默认数据目录函数"
