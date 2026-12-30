/**
 * 构建期预编译后端字节码 —— electron-builder 的 afterPack 钩子。
 *
 * 为什么放在 afterPack：
 *   electron-builder.yml 对 `../backend` 排除了 `__pycache__` 目录与 `*.py[cod]` 文件，
 *   所以不能在仓库源码树里预编译（既污染工作区又会被打包过滤掉）。必须等
 *   extraResources 把 app-backend 铺进产物目录后，再对那份副本执行 compileall。
 *
 * 为什么用 checked-hash：
 *   NSIS 安装解压会重写文件 mtime；默认 timestamp 模式下 Python 会认为 .pyc 过期而
 *   全部重编。checked-hash 校验源码哈希而非时间戳，既免疫解压改时间，又能在源码被改时失效。
 *
 * 顺序约束：本钩子必须串在 trimRuntimes 之后、signRuntimes 之前
 * （macOS 签名前文件内容必须定型）。
 */
'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

/** 找到产物里的 resources 目录（macOS 在 .app/Contents/Resources，其余在 appOutDir/resources）。 */
function resourcesDirOf(context) {
  if (context.electronPlatformName === 'darwin') {
    const appName = context.packager.appInfo.productFilename;
    return path.join(context.appOutDir, `${appName}.app`, 'Contents', 'Resources');
  }
  return path.join(context.appOutDir, 'resources');
}

/** 试跑候选解释器，确认它可执行且是 CPython 3.11（.pyc magic 必须与运行时一致）。 */
function canRunPython311(candidate) {
  try {
    const out = execFileSync(
      candidate,
      ['-c', 'import sys; print("%d.%d" % sys.version_info[:2])'],
      { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], windowsHide: true },
    );
    return out.trim() === '3.11';
  } catch {
    return false;
  }
}

/**
 * 定位用于编译的 Python 3.11 解释器：
 *   - Windows：resources/python-runtime/python/python.exe；
 *   - macOS / Linux：优先 resources/python-runtime/python/bin/python3.11；
 *     跨架构打包（macOS arm64 runner 同时打 x64 包）时产物里的 x64 解释器在构建机上
 *     可能无法执行，回退到构建机同架构的 build/python-runtime/<arch>/python/bin/python3.11
 *     （CPython 3.11 的 .pyc 字节码与 CPU 架构无关，同为 3.11 即可通用）。
 */
function findPython(context, resourcesDir) {
  const candidates = [];
  if (context.electronPlatformName === 'win32') {
    candidates.push(path.join(resourcesDir, 'python-runtime', 'python', 'python.exe'));
  } else {
    candidates.push(path.join(resourcesDir, 'python-runtime', 'python', 'bin', 'python3.11'));
    const archDir = process.platform === 'darwin' && process.arch === 'arm64' ? 'arm64' : 'x64';
    candidates.push(
      path.join(
        __dirname,
        '..',
        'build',
        'python-runtime',
        archDir,
        'python',
        'bin',
        'python3.11',
      ),
    );
  }
  for (const candidate of candidates) {
    if (fs.existsSync(candidate) && canRunPython311(candidate)) return candidate;
  }
  throw new Error(
    `[precompile-backend] 找不到可执行的 CPython 3.11 解释器（候选：${candidates.join('、')}）`,
  );
}

/** 递归统计已生成的 .pyc 文件数（仅用于日志）。 */
function countPycFiles(root) {
  let count = 0;
  const walk = (dir) => {
    let entries;
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.isFile() && entry.name.endsWith('.pyc')) count += 1;
    }
  };
  walk(root);
  return count;
}

module.exports = async function precompileBackend(context) {
  const resourcesDir = resourcesDirOf(context);
  const appBackendRoot = path.join(resourcesDir, 'app-backend');
  const backendRoot = path.join(appBackendRoot, 'backend');
  const mcpScripts = path.join(appBackendRoot, 'scripts', 'mcp');
  const targets = [backendRoot, mcpScripts].filter((dir) => fs.existsSync(dir));
  if (targets.length === 0) {
    throw new Error(`[precompile-backend] 找不到后端源码目录：${backendRoot}`);
  }
  const python = findPython(context, resourcesDir);
  console.log(`[precompile-backend] 使用 ${python} 预编译 ${targets.length} 个目录…`);
  try {
    execFileSync(
      python,
      ['-m', 'compileall', '-q', '--invalidation-mode', 'checked-hash', ...targets],
      { stdio: 'inherit', windowsHide: true },
    );
  } catch (err) {
    throw new Error(`[precompile-backend] 预编译失败：${err.message}`);
  }
  const appCache = path.join(backendRoot, 'app', '__pycache__');
  if (!fs.existsSync(appCache)) {
    throw new Error(`[precompile-backend] 预编译未生成 ${appCache}，打包中止`);
  }
  const total = targets.reduce((sum, dir) => sum + countPycFiles(dir), 0);
  console.log(`[precompile-backend] 预编译完成：共 ${total} 个 .pyc（checked-hash）`);
};
