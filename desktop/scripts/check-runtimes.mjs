/**
 * 打包前自检：本次要打进安装包的内嵌运行时（Python / Node）是否齐全。
 *
 * 为什么需要它：`electron-builder.yml` 的 `extraResources` 用的是
 * `build/<runtime>/${arch}`，源目录不存在时 electron-builder 只打一条
 * `file source doesn't exist` 的 **警告** 就继续打包 —— 产出一个能装、能开、
 * 但一装内核就报「未找到命令 node」的包。CI 里会先跑 fetch 脚本，所以问题
 * 只在「本地手动打包」时出现，而这时最容易被当成代码 bug 排查半天。
 *
 * 用法：node scripts/check-runtimes.mjs            # 按当前平台（mac 默认双架构）
 *       node scripts/check-runtimes.mjs mac-arm64  # 只查指定目标（与 fetch 脚本同一套名字）
 *
 * 目标名与 `fetch-node.mjs` / `fetch-python.mjs` 的 PLATFORMS 保持一致；只读不写，
 * 缺失就列出补跑哪条命令并退出 1（铁律 11：错误显式暴露）。
 */
import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';

const BUILD = path.resolve(import.meta.dirname, '..', 'build');

/** 目标名（与 fetch 脚本一致）→ 产物目录名（electron-builder 的 `${arch}`）。 */
const ARCH = {
  'win-x64': 'x64',
  'mac-arm64': 'arm64',
  'mac-x64': 'x64',
  'linux-x64': 'x64',
};

/**
 * 各平台运行时里「可执行文件」的相对路径（与两个 fetch 脚本校验的 marker 同源）。
 * Python 用 `bin/python3` 而不是 `python3.11`：升级解释器小版本时这里不必跟着改。
 */
function layoutOf(target) {
  return target.startsWith('win-')
    ? { python: ['python', 'python.exe'], node: ['node.exe'] }
    : { python: ['python', 'bin', 'python3'], node: ['bin', 'node'] };
}

/**
 * 默认目标：mac 的 electron-builder 配置是 `arch: [arm64, x64]`，一次打包出两个架构，
 * 所以必须两份运行时都在；其余平台只有当前架构。
 */
function defaultTargets() {
  if (process.platform === 'win32') return ['win-x64'];
  if (process.platform === 'darwin') return ['mac-arm64', 'mac-x64'];
  return process.arch === 'x64' ? ['linux-x64'] : [];
}

/** 当前构建机对应的目标名：仅它与目标一致时才能直接执行目标解释器做真实 import 校验。 */
function nativeTarget() {
  if (process.platform === 'win32') return 'win-x64';
  if (process.platform === 'darwin') return process.arch === 'arm64' ? 'mac-arm64' : 'mac-x64';
  return process.arch === 'x64' ? 'linux-x64' : null;
}

const targets = process.argv.slice(2);
const requested = targets.length ? targets : defaultTargets();
const hostTarget = nativeTarget();
let failed = false;

if (requested.length === 0) {
  console.error(`✗ 无法推断当前平台的打包目标（${process.platform}/${process.arch}）`);
  process.exit(1);
}

for (const target of requested) {
  const arch = ARCH[target];
  if (!arch) {
    console.error(`✗ 不认识的目标平台：${target}`);
    failed = true;
    continue;
  }
  const layout = layoutOf(target);
  const checks = [
    {
      label: 'Python',
      file: path.join(BUILD, 'python-runtime', arch, ...layout.python),
      fetch: `node scripts/fetch-python.mjs ${target}`,
      prep: 'node scripts/prepare-python-deps.mjs',
    },
    {
      label: 'Node',
      file: path.join(BUILD, 'node-runtime', arch, ...layout.node),
      fetch: `node scripts/fetch-node.mjs ${target}`,
      prep: null,
    },
  ];
  for (const check of checks) {
    if (fs.existsSync(check.file)) {
      console.log(`✓ ${target} / 内置 ${check.label}：${path.relative(BUILD, check.file)}`);
      continue;
    }
    console.error(
      `✗ ${target} / 内置 ${check.label} 缺失：${path.relative(BUILD, check.file)}\n` +
        `  打包前先跑：${check.fetch}` +
        (check.prep ? `\n  后端依赖还没预装时再跑：${check.prep}` : ''),
    );
    failed = true;
  }

  // ---- P3/M4 深度校验：方案 A 的三要素（关键包 / 指纹 / wheelhouse）----
  // 只在 Python 运行时已 fetch 的目标上执行；任何一项不满足都让构建红——
  // 坏包能装能开、首启才炸（或静默联网），那时已经到客户机了。
  const pyRoot = path.join(BUILD, 'python-runtime', arch, 'python');
  if (fs.existsSync(pyRoot)) {
    const sitePackages = target.startsWith('win-')
      ? path.join(pyRoot, 'Lib', 'site-packages')
      : path.join(pyRoot, 'lib', 'python3.11', 'site-packages');
    const pythonExe = path.join(BUILD, 'python-runtime', arch, ...layout.python);
    if (target === hostTarget && fs.existsSync(pythonExe)) {
      // 原生平台直接真实 import：同时验证 python311.zip、_coda_deps.zip 的 zipimport 链路
      try {
        execFileSync(
          pythonExe,
          [
            '-c',
            'import fastapi, uvicorn, starlette, sqlalchemy, aiosqlite, pydantic, ' +
              'pydantic_core, httpx, cryptography, yaml, websockets, segno',
          ],
          {
            stdio: 'pipe',
            env: {
              ...process.env,
              PYTHONNOUSERSITE: '1',
              PYTHONHOME: '',
              PYTHONPATH: '',
            },
          },
        );
        console.log(`✓ ${target} / 真实 import 校验通过（散文件或 Zip 布局均覆盖）`);
      } catch (err) {
        const stderr = err && err.stderr ? String(err.stderr) : String(err);
        console.error(
          `✗ ${target} / 真实 import 校验失败：${stderr.trim()}\n` +
            `  重跑：node scripts/prepare-python-deps.mjs ${target}`,
        );
        failed = true;
      }
    } else {
      // 跨架构（如 arm64 runner 检查 mac-x64）不执行目标解释器：按磁盘目录 / Zip 存在性检查
      const REQUIRED_PKGS = [
        'fastapi', 'uvicorn', 'starlette', 'sqlalchemy',
        'aiosqlite', 'pydantic', 'pydantic_core', 'httpx',
      ];
      const hasDepsZip = fs.existsSync(path.join(sitePackages, '_coda_deps.zip'));
      const missingPkgs = REQUIRED_PKGS.filter((name) => {
        if (fs.existsSync(path.join(sitePackages, name))) return false;
        // 原生扩展包（pydantic_core）必须留在磁盘；纯 Python 包可被打进 _coda_deps.zip
        return !(hasDepsZip && name !== 'pydantic_core');
      });
      if (missingPkgs.length > 0) {
        console.error(
          `✗ ${target} / site-packages 缺关键包：${missingPkgs.join('、')}\n` +
            `  重跑：node scripts/prepare-python-deps.mjs ${target}`,
        );
        failed = true;
      } else {
        console.log(`✓ ${target} / site-packages 关键包齐全（${REQUIRED_PKGS.length} 个）`);
      }
    }

    // 指纹：.requirements-stamp 必须等于 backend/requirements.txt 的 sha256
    const requirements = path.resolve(BUILD, '..', '..', 'backend', 'requirements.txt');
    let wanted = '';
    try {
      const { createHash } = await import('node:crypto');
      wanted = createHash('sha256').update(fs.readFileSync(requirements)).digest('hex');
    } catch {
      /* requirements 不可读时跳过指纹校验（fetch 脚本会兜） */
    }
    const stampFile = path.join(pyRoot, '.requirements-stamp');
    const actual = fs.existsSync(stampFile) ? fs.readFileSync(stampFile, 'utf8').trim() : '';
    if (wanted && actual !== wanted) {
      console.error(
        `✗ ${target} / .requirements-stamp 指纹不匹配：stamp=${actual.slice(0, 12) || '缺失'} ` +
          `expected=${wanted.slice(0, 12)}\n  重跑：node scripts/prepare-python-deps.mjs ${target}`,
      );
      failed = true;
    } else if (wanted) {
      console.log(`✓ ${target} / 依赖指纹一致（${wanted.slice(0, 12)}…）`);
    }

    // wheelhouse：离线兜底不可为空（除非显式声明降级）
    const wheelhouse = path.join(BUILD, 'python-runtime', arch, 'wheelhouse');
    const wheelCount = fs.existsSync(wheelhouse)
      ? fs.readdirSync(wheelhouse).filter((f) => f.endsWith('.whl')).length
      : 0;
    if (wheelCount === 0 && process.env.CODA_ALLOW_NO_WHEELHOUSE !== '1') {
      console.error(
        `✗ ${target} / wheelhouse 为空：离线兜底不可用（方案 C 失效，A 不命中时只能联网）\n` +
          `  重跑：node scripts/prepare-python-deps.mjs ${target}\n` +
          `  显式接受降级（日志会声明「离线兜底不可用」）：CODA_ALLOW_NO_WHEELHOUSE=1`,
      );
      failed = true;
    } else if (wheelCount > 0) {
      console.log(`✓ ${target} / wheelhouse ${wheelCount} 个 wheel`);
    }
  }
}

if (failed) {
  console.error(
    '\n内嵌运行时缺失时打包不会失败，只会产出一个「装内核必报未找到命令」的坏包，故在此拦下。',
  );
  process.exit(1);
}
