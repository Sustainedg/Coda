"""把 Windows 内嵌 Python 的纯 Python 模块打包进 ZIP，压低零散文件 I/O 与杀软扫描。

由 prepare-python-deps.mjs 在依赖装完后调用（仅 win-x64）：

    python zip-python-runtime.py <pythonRoot>

产出：

    <pythonRoot>/python311.zip                      标准库（sys.path 默认第 0 项）
    <pythonRoot>/Lib/site-packages/_coda_deps.zip   纯 Python 第三方依赖
    <pythonRoot>/Lib/site-packages/_coda_deps.pth   内容为单行 ``_coda_deps.zip``

规则（方案 T3.1 / T3.2）：

* 只用 ``ZIP_STORED``（运行期零解压 CPU；安装包由 NSIS 统一 LZMA 压缩）；
* 归档内路径使用规范模块路径（``os.pyc`` / ``json/__init__.pyc``），不是 ``__pycache__`` 布局；
* 字节码用 ``checked-hash``，条目时间戳固定 1980-01-01（可复现，利于差分包）；
* 含二进制或非 ``.py`` / ``.pyc`` / ``.pyi`` / ``py.typed`` 文件的顶层包整体留在磁盘，绝不拆包；
* ``site-packages`` 的 ``*.dist-info`` / ``*.egg-info`` 与 pip / setuptools 等显式保护项留在磁盘。
"""
from __future__ import annotations

import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

#: ZIP 格式最早时间，固定后相同输入产出相同字节流（差分包更稳）。
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
#: 允许入包的纯文本/字节码扩展名与标记文件；其它任意文件都让整个顶层包留在磁盘。
ALLOWED_SUFFIXES = {".py", ".pyc", ".pyi"}
ALLOWED_NAMES = {"py.typed"}
#: 标准库下必须留在磁盘的顶层目录（含二进制 / 兜底建 venv 需要）。
STDLIB_KEEP_ON_DISK = {"site-packages", "venv", "ensurepip"}
#: site-packages 下显式保护、绝不入包的顶层项。
DEPS_KEEP_ON_DISK = {
    "pip",
    "setuptools",
    "pkg_resources",
    "_distutils_hack",
    "wheel",
    "certifi",
    "distutils-precedence.pth",
    "__pycache__",
}
#: 仅打包工具链使用、运行期不导入的包：删掉它们的 __pycache__（源码仍保留）以压缩零散文件数。
TOOL_PACKAGES_WITHOUT_PYCACHE = ("pip", "setuptools", "pkg_resources", "wheel", "_distutils_hack")


def _is_allowed_file(path: Path) -> bool:
    """判断文件是否属于「纯 Python、可安全入包」的类别。"""
    return path.suffix.lower() in ALLOWED_SUFFIXES or path.name == "py.typed"


def _dir_is_packable(root: Path) -> bool:
    """目录下只要存在任意非白名单文件（二进制、数据、配置），整个顶层包留在磁盘。"""
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in filenames:
            if not _is_allowed_file(Path(dirpath) / filename):
                return False
    return True


def _collect_sources(root: Path) -> list[Path]:
    """收集目录下参与编译的 .py 源文件（跳过 __pycache__ 缓存目录）。"""
    sources: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name != "__pycache__"]
        for filename in filenames:
            if filename.endswith(".py"):
                sources.append(Path(dirpath) / filename)
    return sorted(sources)


def _compile_to_bytes(source: Path, tmp_dir: Path, index: int) -> bytes:
    """用当前解释器把单个源文件编译成 checked-hash .pyc 字节。"""
    cfile = tmp_dir / f"{index}.pyc"
    py_compile.compile(
        str(source),
        cfile=str(cfile),
        doraise=True,
        invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH,
    )
    data = cfile.read_bytes()
    cfile.unlink(missing_ok=True)
    return data


def _arcname_for(base: Path, source: Path) -> str:
    """把源文件映射成 zipimport 要求的规范模块路径（.pyc 后缀）。"""
    relative = source.relative_to(base).with_suffix(".pyc")
    return PurePosixPath(*relative.parts).as_posix()


def _write_entry(zf: zipfile.ZipFile, arcname: str, data: bytes) -> None:
    """写入一个不压缩、时间戳固定的确定性条目。"""
    info = zipfile.ZipInfo(arcname, date_time=FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_STORED
    info.create_system = 0
    info.external_attr = 0o644 << 16
    zf.writestr(info, data)


def _pack_stdlib(python_root: Path, tmp_dir: Path) -> int:
    """T3.1：把纯 Python 标准库打入 python311.zip，并删除已入包的原始文件。"""
    lib = python_root / "Lib"
    zip_path = python_root / "python311.zip"
    if zip_path.exists() and not (lib / "os.py").exists():
        print("→ python311.zip 已存在且标准库已入包，跳过标准库打包")
        return 0

    to_remove: list[Path] = []
    entries = 0
    tmp_zip = zip_path.with_name(zip_path.name + ".tmp")
    try:
        with zipfile.ZipFile(tmp_zip, "w") as zf:
            for entry in sorted(lib.iterdir(), key=lambda item: item.name.lower()):
                lower = entry.name.lower()
                if entry.is_dir():
                    if lower in STDLIB_KEEP_ON_DISK or lower == "__pycache__":
                        continue
                    if not _dir_is_packable(entry):
                        print(f"→ 标准库保留在磁盘（含非 .py 数据文件）：Lib/{entry.name}")
                        continue
                    if not (entry / "__init__.py").exists():
                        # zipimport 对无 __init__.py 的目录包支持不完整，保守留在磁盘
                        print(f"→ 标准库保留在磁盘（无 __init__.py）：Lib/{entry.name}")
                        continue
                    sources = _collect_sources(entry)
                    if not sources:
                        continue
                    for index, source in enumerate(sources):
                        _write_entry(
                            zf,
                            _arcname_for(lib, source),
                            _compile_to_bytes(source, tmp_dir, index),
                        )
                        entries += 1
                    to_remove.append(entry)
                elif entry.is_file() and entry.suffix.lower() == ".py":
                    _write_entry(
                        zf,
                        _arcname_for(lib, entry),
                        _compile_to_bytes(entry, tmp_dir, 0),
                    )
                    entries += 1
                    to_remove.append(entry)
        tmp_zip.replace(zip_path)
    except Exception:
        tmp_zip.unlink(missing_ok=True)
        raise

    # 全部条目安全落盘后再删除散文件，避免中途失败留下半成品运行时
    for path in to_remove:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    top_cache = lib / "__pycache__"
    if top_cache.is_dir():
        shutil.rmtree(top_cache)
    return entries


def _is_protected_dep(name: str) -> bool:
    """site-packages 顶层项是否必须留在磁盘。"""
    lower = name.lower()
    if lower in DEPS_KEEP_ON_DISK:
        return True
    return lower.endswith(".dist-info") or lower.endswith(".egg-info")


def _pack_deps(site_packages: Path, tmp_dir: Path) -> int:
    """T3.2：把纯 Python 第三方依赖打入 _coda_deps.zip 并写入 _coda_deps.pth。"""
    zip_path = site_packages / "_coda_deps.zip"
    pth_path = site_packages / "_coda_deps.pth"
    packable_dirs: list[Path] = []
    packable_files: list[Path] = []
    for entry in sorted(site_packages.iterdir(), key=lambda item: item.name.lower()):
        if _is_protected_dep(entry.name):
            continue
        if entry.is_dir():
            if _dir_is_packable(entry) and (entry / "__init__.py").exists():
                packable_dirs.append(entry)
        elif entry.is_file() and entry.suffix.lower() == ".py":
            # .pth 文件是 site 启动钩子，.py 单文件模块可入包
            packable_files.append(entry)

    if not packable_dirs and not packable_files:
        _prune_tool_caches(site_packages)
        if zip_path.exists() and pth_path.exists():
            print("→ _coda_deps.zip 已存在且无新增纯 Python 依赖，跳过依赖打包")
            return 0
        print("→ 未发现可打包的纯 Python 第三方依赖（跳过）")
        return 0

    # 若已有旧 zip（重复构建 / 升级依赖），按「本次重新打包的顶层包 / 顶层单文件模块」
    # 剔除旧条目后再合并：既不产生同名重复条目，也不残留新版本已删除的旧子模块。
    replaced_prefixes = tuple(f"{package.name}/" for package in packable_dirs)
    replaced_modules = {f"{source.stem}.pyc" for source in packable_files}
    merged: dict[str, bytes] = {}
    if zip_path.exists():
        with zipfile.ZipFile(zip_path, "r") as old:
            for name in old.namelist():
                if name in replaced_modules or name.startswith(replaced_prefixes):
                    continue
                merged[name] = old.read(name)

    tmp_zip = zip_path.with_name(zip_path.name + ".tmp")
    entries = 0
    try:
        with zipfile.ZipFile(tmp_zip, "w") as zf:
            for package in packable_dirs:
                for index, source in enumerate(_collect_sources(package)):
                    merged[_arcname_for(site_packages, source)] = _compile_to_bytes(
                        source, tmp_dir, index
                    )
                    entries += 1
            for index, source in enumerate(packable_files):
                merged[_arcname_for(site_packages, source)] = _compile_to_bytes(
                    source, tmp_dir, index
                )
                entries += 1
            for name, data in sorted(merged.items()):
                _write_entry(zf, name, data)
        tmp_zip.replace(zip_path)
    except Exception:
        tmp_zip.unlink(missing_ok=True)
        raise

    pth_path.write_text("_coda_deps.zip\n", encoding="utf-8")
    for package in packable_dirs:
        shutil.rmtree(package)
    for source in packable_files:
        source.unlink(missing_ok=True)
    _prune_tool_caches(site_packages)
    return entries


def _prune_tool_caches(site_packages: Path) -> None:
    """删除打包工具（pip / setuptools 等）与顶层残留的 __pycache__，压缩零散文件数。

    只删缓存字节码，不删任何源码 / 元数据；运行期后端不导入这些打包工具，
    Scheme C 建 venv 用的是 ensurepip 自带 wheel，与这里无关。
    """
    for name in TOOL_PACKAGES_WITHOUT_PYCACHE:
        root = site_packages / name
        if not root.is_dir():
            continue
        for cache in list(root.rglob("__pycache__")):
            if cache.is_dir():
                shutil.rmtree(cache)
    top_cache = site_packages / "__pycache__"
    if top_cache.is_dir():
        shutil.rmtree(top_cache)


def _self_check() -> None:
    """打包后立刻验证标准库与关键第三方依赖在 zipimport 下都能真实导入。"""
    stdlib_code = (
        "import encodings, asyncio, ssl, sqlite3, json, urllib.request, logging, zoneinfo"
    )
    deps_code = (
        "import fastapi, uvicorn, starlette, sqlalchemy, aiosqlite, pydantic, "
        "pydantic_core, httpx, cryptography, yaml, websockets, segno"
    )
    for label, code in (("标准库", stdlib_code), ("第三方依赖", deps_code)):
        result = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            raise SystemExit(f"✗ 打包后{label}自检失败（退出码 {result.returncode}）：\n{stderr}")
    print("→ 打包自检通过（标准库 + 第三方依赖均可导入）")


def main() -> int:
    # Windows 控制台默认 GBK：统一改 UTF-8，避免中文提示乱码或 ✓ 编码失败
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) != 2:
        print("用法：python zip-python-runtime.py <pythonRoot>", file=sys.stderr)
        return 2
    python_root = Path(sys.argv[1]).resolve()
    site_packages = python_root / "Lib" / "site-packages"
    if not site_packages.is_dir():
        print(f"✗ 找不到 site-packages：{site_packages}", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory(prefix="coda-zip-") as tmp:
        tmp_dir = Path(tmp)
        stdlib_count = _pack_stdlib(python_root, tmp_dir)
        deps_count = _pack_deps(site_packages, tmp_dir)
    _self_check()
    print(
        f"✓ 运行时 Zip 打包完成：标准库 {stdlib_count} 个模块、"
        f"第三方依赖 {deps_count} 个模块"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
