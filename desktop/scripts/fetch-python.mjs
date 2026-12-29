/**
 * 下载 python-build-standalone 解释器（打包时用，产物进 build/python-runtime/<arch>/）。
 *
 * 版本与主项目 Dockerfile 对齐：CPython 3.11。双平台各自在对应 OS 的 CI 上下载，
 * 不在本机跨平台下载（macOS 包不塞 Windows 解释器）。
 *
 * 目录按**目标架构**分：electron-builder 的 extraResources 用 `${arch}` 取对应那份，
 * 所以 mac 一次构建 arm64 + x64 时两份解释器可以并存、各进各的安装包。
 *
 * 用法：node scripts/fetch-python.mjs            # 按当前平台
 *       node scripts/fetch-python.mjs win-x64    # 显式指定（CI matrix 用）
 */
import { createWriteStream } from 'node:fs';
import fs from 'node:fs';
import path from 'node:path';
import { pipeline } from 'node:stream/promises';
import { execFileSync } from 'node:child_process';

const TAG = '20250409'; // python-build-standalone 发布 tag
const VERSION = '3.11.12';

const PLATFORMS = {
  'win-x64': {
    url: `https://github.com/astral-sh/python-build-standalone/releases/download/${TAG}/cpython-${VERSION}+${TAG}-x86_64-pc-windows-msvc-install_only.tar.gz`,
    marker: 'python/python.exe',
    arch: 'x64',
  },
  'mac-arm64': {
    url: `https://github.com/astral-sh/python-build-standalone/releases/download/${TAG}/cpython-${VERSION}+${TAG}-aarch64-apple-darwin-install_only.tar.gz`,
    marker: 'python/bin/python3.11',
    arch: 'arm64',
  },
  'mac-x64': {
    url: `https://github.com/astral-sh/python-build-standalone/releases/download/${TAG}/cpython-${VERSION}+${TAG}-x86_64-apple-darwin-install_only.tar.gz`,
    marker: 'python/bin/python3.11',
    arch: 'x64',
  },
  // Linux 只用于本地验证与 AppImage 顺带构建，桌面版不作支持承诺
  'linux-x64': {
    url: `https://github.com/astral-sh/python-build-standalone/releases/download/${TAG}/cpython-${VERSION}+${TAG}-x86_64-unknown-linux-gnu-install_only.tar.gz`,
    marker: 'python/bin/python3.11',
    arch: 'x64',
  },
};

// 优先级：显式参数 > 当前平台。?? 的优先级高于三目，必须加括号，否则显式参数会被吞掉
const platformDefault =
  process.platform === 'win32'
    ? 'win-x64'
    : process.platform === 'darwin'
      ? process.arch === 'arm64'
        ? 'mac-arm64'
        : 'mac-x64'
      : null;
const target = process.argv[2] ?? platformDefault;
if (!target || !(target in PLATFORMS)) {
  console.error('✗ 不支持的平台（桌面版只承诺 Windows / macOS）');
  process.exit(1);
}
const spec = PLATFORMS[target];
const outDir = path.resolve(import.meta.dirname, '..', 'build', 'python-runtime', spec.arch);
fs.rmSync(outDir, { recursive: true, force: true });
fs.mkdirSync(outDir, { recursive: true });

console.log(`→ 下载 ${spec.url}`);
const resp = await fetch(spec.url);
if (!resp.ok) {
  console.error(`✗ 下载失败 HTTP ${resp.status}`);
  process.exit(1);
}
const tarPath = path.join(outDir, 'runtime.tar.gz');
await pipeline(resp.body, createWriteStream(tarPath));
console.log('→ 解压');
fs.mkdirSync(path.join(outDir, 'extract'), { recursive: true });
// 用相对路径 + cwd：Windows 的 GNU tar 会把 `D:\...` 当成远程主机（Cannot connect to D:）
execFileSync('tar', ['-xzf', 'runtime.tar.gz', '-C', 'extract'], { cwd: outDir });
fs.rmSync(tarPath);
// install_only 包解开就是 python/ 目录；把它挪到 build/python-runtime/<arch>/python
const extracted = path.join(outDir, 'extract', 'python');
if (!fs.existsSync(path.join(extracted, ...spec.marker.split('/').slice(1)))) {
  console.error(`✗ 解压结果不符合预期（找不到 ${spec.marker}）`);
  process.exit(1);
}
fs.renameSync(extracted, path.join(outDir, 'python'));
fs.rmSync(path.join(outDir, 'extract'), { recursive: true, force: true });

// ---- 瘦身：剔除桌面端用不到的模块（构建期处理一次，三平台通用）----
// 原则：只删「确定无人 import」的独立模块，犹豫的不删（宁可包大一点，不能起不来）。
//   - tcl/tk 全家桶（lib/tcl8.6 等 + lib/python3.11/tkinter，约 7MB）：GUI 工具包，
//     后端是 FastAPI 服务进程，永不 import tkinter；
//   - terminfo（share/terminfo，约 12MB）：curses 终端库的数据库，后端不用 curses；
//   - idlelib / turtledemo / pydoc_data / lib2to3（约 3MB）：IDLE 编辑器、turtle 演示、
//     pydoc 数据、2to3 迁移工具 —— 全是开发工具，与运行时无关；
//   - distutils（约 0.7MB）：Python 3.11 已弃用（3.12 移除），后端与其依赖均未使用。
// 注意：**不能删** ensurepip / pip / setuptools —— 兜底路径（pythonRuntime.ts 的方案 C）
// 靠 `python -m venv` 建环境，venv 默认经 ensurepip 装 pip，这条链不能断。
const isWin = target.startsWith('win-');
trimPythonRuntime(path.join(outDir, 'python'), isWin);

console.log(`✓ Python ${VERSION}（${target} → ${spec.arch}）就绪 → build/python-runtime/${spec.arch}/python`);

/** 桌面端运行必需的路径（相对 pythonRoot）：瘦身目标不得命中它们，也不得删除它们内部的内容。 */
function protectedPaths(pythonRoot, isWin) {
  const rels = isWin
    ? [
        'Lib/ensurepip',
        'Lib/venv',
        'Lib/site-packages',
        'Scripts',
        'python.exe',
        'python311.dll',
        'vcruntime140.dll',
        'vcruntime140_1.dll',
      ]
    : [
        'lib/python3.11/ensurepip',
        'lib/python3.11/venv',
        'lib/python3.11/site-packages',
        'bin/python3.11',
      ];
  return rels.map((rel) => path.resolve(pythonRoot, ...rel.split('/')));
}

/**
 * 硬校验：目标不得等于、包含或位于任一受保护路径之内。
 * 瘦身清单一旦写错，这里会在构建期立刻报错，而不是等到客户机起不来。
 */
function assertSafeTarget(target, protectedList, isWin) {
  // Windows 文件系统不区分大小写：统一转小写后比较，防止大小写变体绕过保护。
  const normalize = (value) => (isWin ? value.toLowerCase() : value);
  const resolved = normalize(path.resolve(target));
  for (const guarded of protectedList) {
    const guardedPath = normalize(guarded);
    if (
      resolved === guardedPath ||
      guardedPath.startsWith(`${resolved}${path.sep}`) ||
      resolved.startsWith(`${guardedPath}${path.sep}`)
    ) {
      throw new Error(
        `瘦身目标会触及运行必需路径，已中止：${target}（受保护：${guarded}）`,
      );
    }
  }
}

/** 递归统计并删除指定扩展名的文件，返回 { count, bytes }。 */
function removeFilesWithExtension(root, extension) {
  let count = 0;
  let bytes = 0;
  const walk = (dir) => {
    let entries;
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      // 目录已被清理或不可读：跳过它，继续处理其余文件
      return;
    }
    for (const entry of entries) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        walk(full);
      } else if (entry.isFile() && entry.name.toLowerCase().endsWith(extension)) {
        try {
          bytes += fs.statSync(full).size;
          fs.rmSync(full, { force: true });
          count += 1;
        } catch {
          // 单个文件删不掉不致命，继续清理其余文件
        }
      }
    }
  };
  walk(root);
  return { count, bytes };
}

/** 删掉后端运行用不到的模块；漏删不报错（发行包结构变化时最多多占点空间）。 */
function trimPythonRuntime(pythonRoot, isWin) {
  // Windows（Lib/ + DLLs/）与 POSIX（lib/pythonX.Y/ + bin/）目录布局完全不同，
  // 以前只写 POSIX 路径，在 win-x64 下几乎全落空（tcl/、Lib/idlelib、*.pdb 全在）。
  const relTargets = isWin
    ? [
        // tcl/tk：库 + 绑定 + 开发头文件
        'tcl',
        'include',
        'libs',
        'Lib/tkinter',
        // terminfo / curses 数据库：Windows 发行包里没有，忽略缺失
        'share/terminfo',
        // 开发工具类模块
        'Lib/idlelib',
        'Lib/turtledemo',
        'Lib/pydoc_data',
        'Lib/lib2to3',
        'Lib/distutils',
        // 各标准库自带的单测（运行期永远用不到）
        'Lib/test',
        'Lib/unittest/test',
        'Lib/ctypes/test',
        'Lib/sqlite3/test',
        'Lib/email/test',
        'Lib/json/test',
      ]
    : [
        // tcl/tk：库 + 绑定
        'lib/tcl8.6',
        'lib/tk8.6',
        'lib/Tix8.4.3',
        'lib/itcl4.2.4',
        'lib/tcl8',
        'lib/thread2.8.9',
        'lib/python3.11/tkinter',
        // terminfo：curses 数据库
        'share/terminfo',
        // 开发工具类模块
        'lib/python3.11/idlelib',
        'lib/python3.11/turtledemo',
        'lib/python3.11/pydoc_data',
        'lib/python3.11/lib2to3',
        'lib/python3.11/distutils',
        'lib/python3.11/test',
        'include',
        // bin 里的开发工具入口（idle / pydoc / 2to3）
        'bin/2to3',
        'bin/2to3-3.11',
        'bin/idle3',
        'bin/idle3.11',
        'bin/pydoc3',
        'bin/pydoc3.11',
      ];
  const targets = relTargets.map((rel) => path.join(pythonRoot, ...rel.split('/')));
  const protectedList = protectedPaths(pythonRoot, isWin);
  for (const target of targets) {
    assertSafeTarget(target, protectedList, isWin);
  }
  const removed = [];
  for (const target of targets) {
    if (fs.existsSync(target)) {
      fs.rmSync(target, { recursive: true, force: true });
      removed.push(path.relative(pythonRoot, target));
    }
  }
  if (isWin) {
    // 只删确定属于 Tk 的 DLL / 绑定模块：zlib1 / libcrypto / libssl / sqlite3 / libffi
    // 等运行期 DLL 一个都不能动。
    const dllsDir = path.join(pythonRoot, 'DLLs');
    if (fs.existsSync(dllsDir)) {
      for (const name of fs.readdirSync(dllsDir)) {
        const lower = name.toLowerCase();
        if (/^(tcl|tk).*\.dll$/.test(lower) || lower === '_tkinter.pyd') {
          const full = path.join(dllsDir, name);
          assertSafeTarget(full, protectedList, isWin);
          fs.rmSync(full, { recursive: true, force: true });
          removed.push(path.relative(pythonRoot, full));
        }
      }
    }
  }
  if (removed.length) {
    console.log(
      `→ 已剔除 ${removed.length} 项桌面端用不到的模块（tcl/tk、单测、开发工具等，详见脚本注释）`,
    );
  }
  const pdbs = removeFilesWithExtension(pythonRoot, '.pdb');
  if (pdbs.count > 0) {
    console.log(
      `→ 已清理 ${pdbs.count} 个 .pdb 调试符号文件（释放 ${(pdbs.bytes / 1024 / 1024).toFixed(1)} MB）`,
    );
  }
}
