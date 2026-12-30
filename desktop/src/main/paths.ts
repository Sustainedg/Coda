/**
 * 路径与目录布局约定（桌面版唯一权威来源，其他模块只准 import 这里）。
 *
 * 目录布局（userData 即系统标准应用数据目录）：
 *
 *   userData/
 *   ├── data/          ← CODA_DATA_DIR：SQLite、工作区、secret.key、内核 HOME
 *   │                     （对话数据全在这，卸载应用不清空，升级原样保留）
 *   ├── python/        ← embedded 解释器 + venv（首启联网装依赖，可随时删掉重建）
 *   ├── node/          ← npm 全局安装前缀 + 缓存（内核 CLI 装在这里，不碰系统 Node）
 *   └── releases/      ← 仅回滚开关打开时的旧布局（打包态默认直跑只读 app-backend）
 */
import { app } from 'electron';
import * as os from 'node:os';
import path from 'node:path';
import fs from 'node:fs';

/** userData 根目录。 */
export function userDataRoot(): string {
  return app.getPath('userData');
}

/** 壳自己的本机设置文件（目前只存「数据目录」；与后端配置无关，不进 data/）。 */
function shellSettingsPath(): string {
  return path.join(userDataRoot(), 'desktop-settings.json');
}

interface ShellSettings {
  /** 用户自选的数据目录；为空表示使用默认位置。 */
  dataDir?: string;
  /** 是否允许局域网访问本机后端（远端把对话派发到本机执行）。 */
  lanAccess?: boolean;
  /** 用户自定义的 Cloudflare R2 / 静态备用更新源基址（留空使用内置默认）。 */
  updateBaseUrl?: string;
}

/**
 * 读壳设置：文件损坏 / 不存在都按空设置处理，绝不拦住启动。
 *
 * 编码要兼容两种来源：
 * - 应用自己的 `saveDataDir()` 写 UTF-8；
 * - Windows 安装器（NSIS）写 UTF-16LE + BOM（中文路径在安装器里最稳的写法）。
 */
function readShellSettings(): ShellSettings {
  try {
    const raw = fs.readFileSync(shellSettingsPath());
    let text: string;
    if (raw.length >= 2 && raw[0] === 0xff && raw[1] === 0xfe) {
      text = raw.subarray(2).toString('utf16le');
    } else if (raw.length >= 3 && raw[0] === 0xef && raw[1] === 0xbb && raw[2] === 0xbf) {
      text = raw.subarray(3).toString('utf8');
    } else {
      text = raw.toString('utf8');
    }
    const parsed = JSON.parse(text) as unknown;
    if (!parsed || typeof parsed !== 'object') return {};
    // 文件是用户可改的：字段类型不对就当没配，别让一个手滑的 JSON 拦住启动。
    const value = parsed as { dataDir?: unknown; lanAccess?: unknown; updateBaseUrl?: unknown };
    const result: ShellSettings = {};
    if (typeof value.dataDir === 'string') result.dataDir = value.dataDir;
    if (value.lanAccess === true) result.lanAccess = true;
    if (typeof value.updateBaseUrl === 'string' && value.updateBaseUrl.trim()) {
      result.updateBaseUrl = value.updateBaseUrl.trim();
    }
    return result;
  } catch {
    return {};
  }
}

/**
 * 是否允许局域网访问本机后端。
 *
 * 关（默认）：后端只监听 127.0.0.1，别的机器连不上。
 * 开：后端额外监听 0.0.0.0，对局域网放行设备域接口（配对 / 执行 / 探活）与
 * 对外 MCP 端点 ``/api/mcp``（均需各自令牌鉴权；``/api/mcp-tokens`` 与其余接口
 * 一律 403）—— 见后端 ``app/lan_guard.py``。
 */
export function lanAccessEnabled(): boolean {
  return readShellSettings().lanAccess === true;
}

/** 保存「允许局域网访问」开关；下次启动后端时生效（要重启应用）。 */
export function saveLanAccess(enabled: boolean): void {
  const settings = readShellSettings();
  if (enabled) settings.lanAccess = true;
  else delete settings.lanAccess;
  const file = shellSettingsPath();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, `${JSON.stringify(settings, null, 2)}\n`, {
    encoding: 'utf-8',
    mode: 0o600,
  });
}

/** 本机保存的备用更新源地址；未配置或为空串时返回 null。 */
export function desktopUpdateBaseUrl(): string | null {
  const saved = (readShellSettings().updateBaseUrl ?? '').trim();
  return saved || null;
}

/** 保存备用更新源地址；传 null / 空串表示清除自定义项、回退到默认策略。 */
export function saveDesktopUpdateBaseUrl(url: string | null): void {
  const settings = readShellSettings();
  const value = (url ?? '').trim();
  if (value) settings.updateBaseUrl = value;
  else delete settings.updateBaseUrl;
  const file = shellSettingsPath();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, `${JSON.stringify(settings, null, 2)}\n`, {
    encoding: 'utf-8',
    mode: 0o600,
  });
}

/** 数据目录来源：默认位置 / 用户在设置里选的 / 环境变量 / 默认位置不可写后的回退。 */
export type DataDirSource = 'default' | 'custom' | 'env' | 'fallback';

/** 默认数据目录（userData/data）。 */
export function defaultDataDir(): string {
  return path.join(userDataRoot(), 'data');
}

/** 当前数据目录是谁定的：设置页据此提示「这里改了会生效 / 环境变量优先」。 */
export function dataDirSource(): DataDirSource {
  if (fallbackDataDir) return 'fallback';
  if ((process.env.CODA_DATA_DIR ?? '').trim()) return 'env';
  const saved = (readShellSettings().dataDir ?? '').trim();
  if (saved) {
    // 安装器可能把「默认路径」也写进配置：解析后仍等于默认目录就不算自定义。
    return path.resolve(expandHome(saved)) === path.resolve(defaultDataDir())
      ? 'default'
      : 'custom';
  }
  return 'default';
}

/** 保存用户选择的数据目录；传 null 恢复默认（下次启动生效）。 */
export function saveDataDir(dir: string | null): void {
  const settings = readShellSettings();
  const value = (dir ?? '').trim();
  if (value) settings.dataDir = path.resolve(expandHome(value));
  else delete settings.dataDir;
  const file = shellSettingsPath();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, `${JSON.stringify(settings, null, 2)}\n`, {
    encoding: 'utf-8',
    mode: 0o600,
  });
}

/** 校验目标目录可写（会建目录并写一个探测文件）；供设置页切换目录前调用。 */
export function prepareDataDir(dir: string): void {
  ensureWritableDir(dir, '应用数据目录');
}

/**
 * 默认数据目录不可用时由 :func:`ensureLayout` 设定的回退目录。
 *
 * 只在内存里记：下次启动仍先尝试标准位置，能建回来就继续用标准位置。
 */
let fallbackDataDir: string | null = null;

/** 展开开头的 `~`：Node 不像 shell 那样自动展开，用户手写 CODA_DATA_DIR 时常带。 */
function expandHome(input: string): string {
  if (input === '~') return os.homedir();
  if (input.startsWith('~/') || input.startsWith('~\\')) {
    return path.join(os.homedir(), input.slice(2));
  }
  return input;
}

/**
 * 数据目录（CODA_DATA_DIR）：对话、密钥、工作区都在这。
 *
 * 默认由 Electron 的 ``app.getPath('userData')`` 按当前系统用户动态推导
 * （Windows 即 ``%APPDATA%\\Coda``），**不写死用户名**；也允许用 ``CODA_DATA_DIR``
 * 指定自定义位置（支持 ``~``）。回退目录由 ``ensureLayout`` 在默认位置不可写时设定。
 */
export function dataDir(): string {
  if (fallbackDataDir) return fallbackDataDir;
  // 优先级：环境变量（运维强制）> 设置页里保存的自定义目录 > 默认 userData/data。
  const override = (process.env.CODA_DATA_DIR ?? '').trim();
  if (override) return path.resolve(expandHome(override));
  const saved = (readShellSettings().dataDir ?? '').trim();
  return saved ? path.resolve(expandHome(saved)) : defaultDataDir();
}

/** Python 运行时目录（embedded 解释器 + venv）。 */
export function pythonRuntimeDir(): string {
  return path.join(userDataRoot(), 'python');
}

/** venv 的 python 可执行文件路径（Windows 是 python.exe，unix 是 bin/python）。 */
export function venvPython(): string {
  const dir = path.join(pythonRuntimeDir(), 'venv');
  return process.platform === 'win32'
    ? path.join(dir, 'Scripts', 'python.exe')
    : path.join(dir, 'bin', 'python');
}

/** 后端 releases 目录（旧物化布局；默认打包态不再使用，仅回滚开关与清理旧副本时读写）。 */
export function releasesDir(): string {
  return path.join(userDataRoot(), 'releases');
}

/**
 * 是否回滚到旧的「把 app-backend 物化到 userData/releases/」布局。
 *
 * 桌面端统一走 electron-updater 整包更新，打包态默认直接从安装目录的
 * resources/app-backend 只读运行；设 CODA_LEGACY_RELEASES_BOOTSTRAP=1 可回退。
 */
export function legacyReleasesBootstrapEnabled(): boolean {
  return process.env.CODA_LEGACY_RELEASES_BOOTSTRAP === '1';
}

/**
 * 安装期日志（venv / pip 的完整输出）。
 *
 * 放在 userData 根目录而不是 `python/` 里：弹窗会引导用户删运行时目录重建，
 * 日志放里面会跟着一起没掉，用户想反馈时反而找不到。
 */
export function installLogPath(): string {
  return path.join(userDataRoot(), 'install.log');
}

/**
 * 启动耗时埋点日志（每次启动覆盖写）。
 *
 * 记录各阶段时间戳与耗时，失败排查时一眼看出卡在哪一步；上一轮内容
 * 启动时轮转到 `startup.last.log`（见 `startupLastLogPath`），供反馈对比。
 */
export function startupLogPath(): string {
  return path.join(userDataRoot(), 'startup.log');
}

/** 上一轮的启动埋点（启动时由 `startup.log` 轮转而来，只保留最近一次）。 */
export function startupLastLogPath(): string {
  return path.join(userDataRoot(), 'startup.last.log');
}

/** 后端 stdout / stderr 落盘日志（追加写 + 按大小轮转，见 backend.ts）。 */
export function backendLogPath(): string {
  return path.join(userDataRoot(), 'backend.log');
}

/** 安装期预热（`--prewarm`）的日志：每次安装覆盖写，失败不影响安装结果。 */
export function prewarmLogPath(): string {
  return path.join(userDataRoot(), 'prewarm.log');
}

/**
 * npm 的全局安装前缀（桌面版自己的一份，绝不写进系统 Node 的目录）。
 *
 * 为什么必须隔离：打包版的 Node 运行时在 `resources/` 里（macOS 上位于 .app 内部，
 * 签名后只读），`npm install -g` 想写全局目录会直接 EACCES；Windows 上默认写到
 * `%APPDATA%\npm`，又会和用户自己的 Node 抢同名垫片。把前缀钉在 userData，
 * 既解决了权限问题，也让「内核装在哪」可预期、可随数据目录一起备份 / 迁移。
 */
export function nodeGlobalDir(): string {
  return path.join(userDataRoot(), 'node', 'global');
}

/** npm 缓存目录（同样放 userData，卸载 / 重建不影响系统缓存）。 */
export function nodeCacheDir(): string {
  return path.join(userDataRoot(), 'node', 'cache');
}

/** 已安装内核命令所在目录：POSIX 是 `<prefix>/bin`，Windows 是 `<prefix>` 本身。 */
export function nodeGlobalBinDir(): string {
  const prefix = nodeGlobalDir();
  return process.platform === 'win32' ? prefix : path.join(prefix, 'bin');
}

/** 统一的目录失败信息：报出路径、系统错误码与可照做的处理方式。 */
function dirError(dir: string, label: string, err: unknown): Error {
  const code = (err as NodeJS.ErrnoException).code;
  const message = (err as Error).message ?? String(err);
  return new Error(
    `无法创建或写入${label} ${dir}：${message}${code ? `（${code}）` : ''}。` +
      '请检查该路径是否被同名文件占用、当前用户是否有写入权限（或安全软件拦截），' +
      '也可设置环境变量 CODA_DATA_DIR 指向可写目录。',
  );
}

/** 确保目录存在（递归创建，幂等）。 */
export function ensureDir(dir: string, label = '目录'): void {
  try {
    fs.mkdirSync(dir, { recursive: true });
  } catch (err) {
    throw dirError(dir, label, err);
  }
}

/**
 * 确保目录存在且**可写**（递归创建 + 写一个探测文件）。
 *
 * 为什么数据目录不能只 mkdir：Windows 上「目录建得出来、文件写不进去」很常见
 * （受控文件夹访问 / 杀毒软件 / 漫游配置被重定向）。只建目录会把问题推迟到写
 * SQLite 时才炸，那时错误信息已经和「数据目录」对不上了。这里当场验证并清掉探测文件。
 */
function ensureWritableDir(dir: string, label: string): void {
  const probe = path.join(dir, `.write-probe-${process.pid}`);
  try {
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(probe, '');
  } catch (err) {
    throw dirError(dir, label, err);
  } finally {
    try {
      fs.unlinkSync(probe);
    } catch {
      /* 探测文件没建出来 / 已被清理：无需处理 */
    }
  }
}

/**
 * 初始化全部目录布局（app.ready 之后、起后端之前调用一次）。
 *
 * 数据目录先建：默认位置不可用时回退到用户家目录下 ``~/.coda/data``（持久、可备份），
 * 并打印实际落点；显式配置了 ``CODA_DATA_DIR`` 就不回退，直接把原因抛给用户。
 */
export function ensureLayout(): void {
  ensureDataDir();
  // 工作区根目录跟数据目录一起建好（后端 settings.ensure_dirs 也会建，这里先建让
  // 「删掉 data 目录再启动」时布局完整，且不用等后端起得来）。
  ensureWritableDir(path.join(dataDir(), 'workspaces'), '工作目录根');
  ensureDir(pythonRuntimeDir(), 'Python 运行时目录');
  // 默认打包态直跑只读 app-backend，不再需要 userData/releases；仅回滚开关打开时创建。
  if (legacyReleasesBootstrapEnabled()) {
    ensureDir(releasesDir(), '后端版本目录');
  }
  ensureDir(nodeGlobalBinDir(), '内核安装目录');
  ensureDir(nodeCacheDir(), 'npm 缓存目录');
}

/** 建数据目录；默认位置不可写时回退到家目录（见 :func:`ensureLayout`）。 */
function ensureDataDir(): void {
  const primary = dataDir();
  try {
    ensureWritableDir(primary, '应用数据目录');
    return;
  } catch (err) {
    if ((process.env.CODA_DATA_DIR ?? '').trim()) throw err;
    const fallback = path.join(os.homedir(), '.coda', 'data');
    process.stdout.write(
      `[paths] 默认数据目录不可用，回退到 ${fallback}：${(err as Error).message}\n`,
    );
    ensureWritableDir(fallback, '回退数据目录');
    fallbackDataDir = fallback;
  }
}
