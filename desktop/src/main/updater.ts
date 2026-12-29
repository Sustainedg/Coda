/**
 * 壳自身的版本更新（electron-updater）。
 *
 * 为什么壳更新要单开一条通道、不能复用后端自更新：
 *   - 壳与后端是**两条独立版本线**（package.json 的版本 vs 后端 `__version__`）；
 *   - 同一个 GitHub 仓库里，后端发的是 `coda.tar.gz`，壳发的是 NSIS / DMG / zip
 *     + `latest*.yml`。electron-updater 的 GitHub Provider 认的是仓库「最新 Release」——
 *     后端一发版，它就会去那个 Release 里找 `latest.yml`，然后一头撞上 404。
 *
 * 因此壳这边改用 **Generic Provider 指向一个滚动 Release**（tag `desktop-latest`，
 * 每次桌面构建覆盖上传）。关键约定：这个 Release 必须发布为 **prerelease**，
 * 否则 GitHub 的 `/releases/latest` 会指到它，把后端「设置 → 关于 → 检测更新」带沟里。
 *
 * 多源策略（GitHub 优先测速 + Cloudflare R2 自适应切换，设计见
 * `docs/计划任务/自更新多源架构与R2分发方案.md` §6）：
 *   - GitHub 网络快速稳定 → 走 GitHub，不请求 R2（省 R2 流量）；
 *   - GitHub 慢 / 超时 / 失败 → 记入 10 分钟不稳冷却，优先走备用静态源（R2）；
 *   - 任一源失败且还有下一候选时自动回退，绝不死循环；下载龟速也会记冷却。
 *
 * 更新形态只有一种：**下载完整的桌面安装包**（Windows NSIS / macOS zip）。Windows
 * 开了差分（`.blockmap`，只下变化的块），但拼出来的仍是完整安装包；不存在「只换
 * 后端源码」的轻量通道。托盘菜单与「设置 → 关于」的更新入口共用本模块的同一套状态机。
 *
 * macOS 的自动更新由 Squirrel.Mac 执行，**要求 App 已签名**；未签名构建里
 * 自动更新不可用，这里降级为「提示用户去发布页手动下载」，绝不让检查更新把应用搞崩。
 */
import { app, BrowserWindow, dialog, ipcMain } from 'electron';
import { spawnSync } from 'node:child_process';
import { autoUpdater } from 'electron-updater';
import { desktopUpdateBaseUrl, saveDesktopUpdateBaseUrl } from './paths';
import { isTrustedLocalSender } from './session';

/** 默认主源：GitHub 滚动发布地址（每次桌面构建把安装包与 latest*.yml 覆盖上传到这个 tag）。 */
export const DEFAULT_GITHUB_UPDATE_URL =
  'https://github.com/Sustainedg/Coda/releases/download/desktop-latest';

/**
 * 内置备用源：Cloudflare R2 / 静态对象存储的桌面端滚动目录。
 *
 * 公开自定义域名（匿名只读），用户无需在界面配置；GitHub 快就走 GitHub，
 * 慢 / 不稳时自动切换到这里（与后端 `DEFAULT_R2_BASE_URL` 同源，仅路径多 `/desktop-latest`）。
 */
export const DEFAULT_R2_UPDATE_URL: string | null = 'https://git.nihilo.date/coda/desktop-latest';

/** GitHub 快速探针的总超时（毫秒）：超过直接判不稳并切备用源，不让用户干等。 */
export const GITHUB_PROBE_TIMEOUT_MS = 3_000;
/** GitHub 视为「快速且稳定」的延迟阈值（毫秒）。 */
export const GITHUB_FAST_LATENCY_MS = 1_500;
/** GitHub 判定不稳后的冷却时长（毫秒）：冷却期内直接优先备用源，不重复探测。 */
export const GITHUB_UNHEALTHY_COOLDOWN_MS = 10 * 60 * 1000;
/** GitHub 下载阶段的最低速度守卫（字节/秒）：持续低于该值则记冷却。 */
export const MIN_GITHUB_DOWNLOAD_BPS = 128 * 1024;
/** 下载启动后先观察多久再做低速判定（毫秒）。 */
const GITHUB_DOWNLOAD_SLOW_GRACE_MS = 8_000;
/** 低速需持续的时长（毫秒），避免单个抖动采样就误判。 */
const GITHUB_DOWNLOAD_LOW_SUSTAIN_MS = 1_000;

/** 手动下载的兜底发布页（未签名 macOS 构建、自动更新失败时引导用户去这里）。 */
export const RELEASE_PAGE = 'https://github.com/Sustainedg/Coda/releases';

/** 自动检查的延迟与周期：启动 20 秒后一次，之后每 6 小时一次。 */
const FIRST_CHECK_DELAY_MS = 20_000;
const CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000;

/** 桌面端更新状态机的阶段。渲染层（关于页）与托盘共用。 */
export type DesktopUpdatePhase =
  | 'idle' // 还没检查过
  | 'checking' // 正在检查
  | 'downloading' // 发现新版本，后台下载中
  | 'downloaded' // 下载完成，等待重启安装
  | 'up-to-date' // 远端没有更新
  | 'error' // 检查 / 下载失败
  | 'unsupported'; // 当前构建不具备自动更新能力（开发模式 / macOS 未签名 / 平台不支持）

/** 渲染层「关于」页需要的完整更新状态（IPC 直接返回，字段保持 snake_case 与前端一致）。 */
export interface DesktopUpdateState {
  /** 当前构建是否具备自动更新能力。 */
  supported: boolean;
  /** 壳自身的版本号（desktop/package.json 的 version，形如 0.1.3）。 */
  current_version: string;
  phase: DesktopUpdatePhase;
  /** 远端可用的新版本号；没发现 / 已是最新时为 null。 */
  available_version: string | null;
  /** 下载进度（0-100）；不在下载阶段时为 0。 */
  percent: number;
  /** 失败原因（phase === 'error' / 'unsupported' 时给出）。 */
  error: string | null;
}

/** 更新源配置的来源：本机设置 / 环境变量 / 内置默认 / 未配置。 */
export type DesktopUpdateConfigSource = 'settings' | 'env' | 'builtin' | 'none';

/** 更新源配置（IPC 直接返回，字段保持 snake_case 与前端一致）。 */
export interface DesktopUpdateConfig {
  /** 当前生效的备用更新源 feed 地址；未配置时为 null。 */
  update_base_url: string | null;
  /** 该地址来自哪里。 */
  source: DesktopUpdateConfigSource;
  /** 是否被环境变量 CODA_DESKTOP_UPDATE_URL 整体接管。 */
  env_override: boolean;
}

/** `desktop-update:set-config` 的返回值。 */
export type SetDesktopUpdateConfigResult =
  | { ok: true; config: DesktopUpdateConfig }
  | { ok: false; error: string };

/** 单个候选更新源（electron-updater generic provider 的 feed 地址）。 */
export interface DesktopFeedCandidate {
  url: string;
  /** github = 默认 GitHub 源；r2 = 备用静态源；custom = 环境变量指定的其它地址。 */
  source: 'github' | 'r2' | 'custom';
}

let started = false;
let busy = false;
/** 本次检查是用户主动触发的（决定「已是最新」要不要弹窗）。 */
let manualRequest = false;
/** 本次检查来自「关于」页（结果由页面自己渲染，不再弹系统对话框）。 */
let uiRequest = false;
/** 已经弹过「重启安装」的版本号，避免同一版本反复打扰。 */
let promptedVersion: string | null = null;
let interval: NodeJS.Timeout | null = null;
let firstTimer: NodeJS.Timeout | null = null;
/** updateFeed 已成功配置（setupAutoUpdate 里 setFeedURL 成功后才置 true）。 */
let updaterReady = false;

/** 当前一轮检查的候选源（按优先级排好；失败时依次回退）。 */
let candidates: DesktopFeedCandidate[] = [];
/** 当前正在使用 / 刚失败的候选下标。 */
let candidateIndex = 0;
/** 检查轮次号：每次新一轮检查 +1，用于丢弃上一轮迟到的异步回调。 */
let roundSeq = 0;
/** 尝试序号：每次向某个候选发起 checkForUpdates 前 +1，用于 error 事件与 Promise reject 去重。 */
let attemptSeq = 0;
/** 当前活跃尝试的序号（0 = 尚未发起过任何尝试）。 */
let activeAttempt = 0;
/** 已处理过失败（回退或终态）的尝试序号，防止同一失败被处理两次。 */
let handledAttempt = -1;
/** 当前是否正有 checkForUpdates() Promise 在途（决定 error 事件是等待 Promise 还是直接处理）。 */
let attemptInFlight = false;
/** check Promise 在途时收到的 error 事件暂存，等 Promise settle 后统一处理。 */
let pendingFailure: { attemptId: number; error: unknown } | null = null;
/** GitHub 不稳冷却截止时间戳（毫秒）；0 / 过去时间表示当前未冷却。 */
let githubUnhealthyUntil = 0;
/** 当前下载开始时间（毫秒），用于判断下载是否已启动满 8 秒。 */
let downloadStartedAt: number | null = null;
/** 低速持续时间起点（毫秒），速率恢复后清零。 */
let lowSpeedSince: number | null = null;

/** 共享状态：托盘与关于页读同一份，事件里只做增量更新。 */
let state: DesktopUpdateState = {
  supported: false,
  current_version: '',
  phase: 'idle',
  available_version: null,
  percent: 0,
  error: null,
};

function log(message: string): void {
  process.stdout.write(`[updater] ${message}\n`);
}

/** 校验 hostname 是否合法（IPv4 / IPv6 / 域名，允许 localhost）。 */
function isValidFeedHostname(hostname: string): boolean {
  if (!hostname) return false;
  if (hostname.startsWith('[') && hostname.endsWith(']')) {
    // IPv6 字面量（URL 规范化后带方括号，如 [::1]）
    return /^\[[0-9a-f:.]+\]$/i.test(hostname);
  }
  if (/^\d+(\.\d+){3}$/.test(hostname)) {
    return hostname.split('.').every((part) => Number(part) <= 255);
  }
  if (hostname.length > 253) return false;
  return hostname
    .split('.')
    .every(
      (label) =>
        label.length >= 1 &&
        label.length <= 63 &&
        /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/i.test(label),
    );
}

/**
 * 规范化并校验桌面端更新源地址。
 *
 * 规则：
 *   - 只允许 http / https，必须带合法 hostname，禁止空白与控制字符；
 *   - 填统一根路径（如 https://dl.example.com/coda）时自动补 `/desktop-latest`；
 *   - 已以 `/desktop-latest` 结尾、或已以 `/releases/download/` 结尾时原样使用；
 *   - 其它情况在去掉末尾多余斜杠后拼上 `/desktop-latest`。
 */
export function normalizeDesktopFeedUrl(raw: string): string {
  const input = (raw ?? '').trim();
  if (!input) throw new Error('更新源地址不能为空');
  if (/[\s\u0000-\u001f\u007f]/.test(input)) {
    throw new Error('更新源地址不能包含空白或控制字符');
  }
  let parsed: URL;
  try {
    parsed = new URL(input);
  } catch {
    throw new Error('更新源地址格式不正确，请填写完整的 http(s) 地址');
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    throw new Error('更新源地址只支持 http:// 或 https://');
  }
  if (!parsed.hostname) {
    throw new Error('更新源地址缺少主机名');
  }
  if (!isValidFeedHostname(parsed.hostname)) {
    throw new Error('更新源地址的主机名不合法');
  }
  const pathname = parsed.pathname || '/';
  const withoutTrailing = pathname.replace(/\/+$/, '');
  let finalPath: string;
  if (withoutTrailing.endsWith('/desktop-latest')) {
    finalPath = withoutTrailing;
  } else if (pathname.endsWith('/releases/download/')) {
    // GitHub 的 `/releases/download/` 形态原样保留（不追加，避免拼出错误路径）
    finalPath = pathname;
  } else {
    finalPath = `${withoutTrailing}/desktop-latest`;
  }
  if (!finalPath.startsWith('/')) finalPath = `/${finalPath}`;
  return `${parsed.origin}${finalPath}`;
}

/** 判断地址是否指向 GitHub 官方主机（用于失败时记冷却）。 */
function isGithubUrl(url: string): boolean {
  try {
    return new URL(url).hostname.toLowerCase() === 'github.com';
  } catch {
    return false;
  }
}

/** 当前候选是否属于 GitHub 源（GitHub 源或环境变量里填的 github.com 地址）。 */
function isGithubCandidate(candidate: DesktopFeedCandidate | undefined): boolean {
  if (!candidate) return false;
  return candidate.source === 'github' || isGithubUrl(candidate.url);
}

/**
 * 解析环境变量 CODA_DESKTOP_UPDATE_URL：非空时按逗号分割作为全部候选并跳过测速。
 * 非法条目跳过，不抛错（保持容错）。
 */
function parseEnvOverrideUrls(raw: string): DesktopFeedCandidate[] {
  const list: DesktopFeedCandidate[] = [];
  const seen = new Set<string>();
  for (const piece of raw.split(',')) {
    const item = piece.trim();
    if (!item) continue;
    try {
      const url = normalizeDesktopFeedUrl(item);
      if (seen.has(url)) continue;
      seen.add(url);
      list.push({ url, source: isGithubUrl(url) ? 'github' : 'custom' });
    } catch {
      // 非法条目直接忽略，交由调用方按整体是否为空兜底
    }
  }
  return list;
}

/** 解析当前生效的备用静态源（优先级：本机设置 > 环境变量 CODA_DESKTOP_UPDATE_R2_URL > 内置默认）。 */
function resolveR2FeedUrl(): { url: string; source: 'settings' | 'env' | 'builtin' } | null {
  const saved = desktopUpdateBaseUrl();
  if (saved) {
    try {
      return { url: normalizeDesktopFeedUrl(saved), source: 'settings' };
    } catch (err) {
      log(`本机设置中的备用更新源无效，已忽略：${(err as Error).message}`);
    }
  }
  const envUrl = (process.env.CODA_DESKTOP_UPDATE_R2_URL ?? '').trim();
  if (envUrl) {
    try {
      return { url: normalizeDesktopFeedUrl(envUrl), source: 'env' };
    } catch (err) {
      log(`环境变量 CODA_DESKTOP_UPDATE_R2_URL 无效，已忽略：${(err as Error).message}`);
    }
  }
  if (DEFAULT_R2_UPDATE_URL) {
    try {
      return { url: normalizeDesktopFeedUrl(DEFAULT_R2_UPDATE_URL), source: 'builtin' };
    } catch (err) {
      log(`内置备用更新源配置无效，已忽略：${(err as Error).message}`);
    }
  }
  return null;
}

/** 更新源地址（未配置多源时用于初始化；fork / 私有部署可用环境变量覆盖）。 */
export function updateFeedUrl(): string {
  const raw = (process.env.CODA_DESKTOP_UPDATE_URL ?? '').trim();
  if (raw) {
    const list = parseEnvOverrideUrls(raw);
    if (list.length > 0) return list[0].url;
  }
  return DEFAULT_GITHUB_UPDATE_URL;
}

/** 记录 GitHub 源进入不稳冷却（冷却期内优先走备用源）。 */
function markGithubUnhealthy(reason: string): void {
  const now = Date.now();
  if (now < githubUnhealthyUntil) return;
  githubUnhealthyUntil = now + GITHUB_UNHEALTHY_COOLDOWN_MS;
  log(
    `GitHub 更新源标记为不稳定（${reason}），` +
      `${Math.round(GITHUB_UNHEALTHY_COOLDOWN_MS / 60_000)} 分钟内优先使用备用源`,
  );
}

/**
 * GitHub 快速探针：对滚动目录下的清单文件发轻量 HEAD 请求。
 *
 * 使用 Node 原生 fetch + AbortController（零新增依赖）；总超时 3 秒，
 * 只有 2xx 且耗时不超过 1500ms 才算健康；否则记入 10 分钟不稳冷却。
 */
export async function probeGithubHealth(): Promise<{
  healthy: boolean;
  latencyMs: number | null;
}> {
  const manifest = process.platform === 'darwin' ? 'latest-mac.yml' : 'latest.yml';
  const target = `${DEFAULT_GITHUB_UPDATE_URL}/${manifest}`;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), GITHUB_PROBE_TIMEOUT_MS);
  timer.unref?.();
  const startedAt = Date.now();
  try {
    const response = await fetch(target, {
      method: 'HEAD',
      signal: controller.signal,
      redirect: 'follow',
      headers: { 'Cache-Control': 'no-cache', 'User-Agent': 'Coda-Desktop' },
    });
    const latencyMs = Date.now() - startedAt;
    const healthy = response.ok && latencyMs <= GITHUB_FAST_LATENCY_MS;
    if (!healthy) {
      markGithubUnhealthy(
        response.ok ? `探测耗时 ${latencyMs}ms 超过阈值` : `探测返回 HTTP ${response.status}`,
      );
    }
    return { healthy, latencyMs };
  } catch (err) {
    markGithubUnhealthy(`探测失败：${(err as Error)?.message ?? String(err)}`);
    return { healthy: false, latencyMs: null };
  } finally {
    clearTimeout(timer);
  }
}

/**
 * 解析本轮检查的候选源顺序：
 *   1. CODA_DESKTOP_UPDATE_URL 非空 → 按逗号分割作为全部候选，跳过测速；
 *   2. 未配置任何备用源 → 仅 `[GitHub]`；
 *   3. 有备用源：GitHub 冷却期内直接 `[R2, GitHub]`，否则探测 GitHub：
 *      健康 → `[GitHub, R2]`（省 R2 流量）；不健康 → `[R2, GitHub]`。
 */
export async function resolveDesktopFeedCandidates(): Promise<DesktopFeedCandidate[]> {
  const overrideRaw = (process.env.CODA_DESKTOP_UPDATE_URL ?? '').trim();
  if (overrideRaw) {
    const list = parseEnvOverrideUrls(overrideRaw);
    if (list.length > 0) return list;
    log('环境变量 CODA_DESKTOP_UPDATE_URL 中没有合法地址，回退到默认 GitHub 源');
    return [{ url: DEFAULT_GITHUB_UPDATE_URL, source: 'github' }];
  }

  const github: DesktopFeedCandidate = { url: DEFAULT_GITHUB_UPDATE_URL, source: 'github' };
  const r2 = resolveR2FeedUrl();
  if (!r2) return [github];
  // 用户把备用源填成了 GitHub 本身：去重，避免同一源重复尝试
  if (r2.url === github.url) return [github];
  const r2Candidate: DesktopFeedCandidate = { url: r2.url, source: 'r2' };

  if (Date.now() < githubUnhealthyUntil) {
    log('GitHub 更新源处于不稳冷却期，本轮直接优先使用备用源');
    return [r2Candidate, github];
  }
  const probe = await probeGithubHealth();
  return probe.healthy ? [github, r2Candidate] : [r2Candidate, github];
}

/** 读取当前更新源配置（IPC get-config 与测试共用）。 */
export function getUpdateConfig(): DesktopUpdateConfig {
  const overrideRaw = (process.env.CODA_DESKTOP_UPDATE_URL ?? '').trim();
  if (overrideRaw) {
    const list = parseEnvOverrideUrls(overrideRaw);
    return {
      update_base_url: list[0]?.url ?? overrideRaw,
      source: 'env',
      env_override: true,
    };
  }
  const r2 = resolveR2FeedUrl();
  return {
    update_base_url: r2?.url ?? null,
    source: r2?.source ?? 'none',
    env_override: false,
  };
}

/**
 * 保存更新源配置（IPC set-config 与测试共用）。
 *
 * 校验失败返回中文错误且不落盘；成功后清除 GitHub 不稳冷却并立即生效（无需重启）。
 */
export function setUpdateConfig(input: unknown): SetDesktopUpdateConfigResult {
  if (!input || typeof input !== 'object') {
    return { ok: false, error: '参数格式不正确' };
  }
  const raw = (input as { update_base_url?: unknown }).update_base_url;
  if (raw !== null && raw !== undefined && typeof raw !== 'string') {
    return { ok: false, error: '更新源地址必须是字符串或 null' };
  }
  const trimmed = (raw ?? '').trim();
  let normalized: string | null = null;
  if (trimmed) {
    try {
      normalized = normalizeDesktopFeedUrl(trimmed);
    } catch (err) {
      return { ok: false, error: (err as Error).message };
    }
  }
  try {
    saveDesktopUpdateBaseUrl(normalized);
  } catch (err) {
    return { ok: false, error: `保存更新源设置失败：${(err as Error).message}` };
  }
  // 配置变更：清除冷却；空闲时丢弃旧候选并立刻刷新 feed 地址（下次检查即生效）
  githubUnhealthyUntil = 0;
  if (!busy) {
    candidates = [];
    candidateIndex = 0;
  }
  log(normalized ? `更新源已切换为：${normalized}` : '已清空自定义更新源，回退到默认选源策略');
  return { ok: true, config: getUpdateConfig() };
}

/**
 * macOS 上当前这份 App 是否带有效签名。
 * Squirrel.Mac 只接受已签名应用；未签名时自动更新必然失败，必须提前识别。
 */
function macSigned(): boolean {
  // 新版本 Electron 提供了官方 API（Electron 33 还没有，不能硬依赖）
  type SigningInfo = { existence?: boolean; status?: string };
  const probe = (app as unknown as { getCodeSigningInfo?: () => SigningInfo | null })
    .getCodeSigningInfo;
  if (typeof probe === 'function') {
    try {
      const info = probe.call(app);
      if (info && typeof info.existence === 'boolean') {
        return info.existence && info.status !== 'invalid';
      }
    } catch {
      /* 落到命令行探测 */
    }
  }
  // 兜底：问 codesign 自己。`-dv` 的详情输出在 stderr，两个流一起看。
  // 只认 Developer ID Application —— ad-hoc 签名过不了 Squirrel.Mac 的校验。
  try {
    const result = spawnSync('codesign', ['-dv', '--verbose=2', process.execPath], {
      encoding: 'utf8',
    });
    const text = `${result.stdout ?? ''}${result.stderr ?? ''}`;
    return result.status === 0 && text.includes('Authority=Developer ID Application');
  } catch {
    return false;
  }
}

/** 当前构建是否具备自动更新能力（打包版 + 平台支持 + macOS 已签名）。 */
export function autoUpdateSupported(): boolean {
  if (!app.isPackaged) return false;
  if (process.platform === 'win32') return true; // NSIS 未签名也能更新（只是 SmartScreen 会提示）
  if (process.platform === 'darwin') return macSigned();
  return false; // 桌面版只承诺 Windows / macOS
}

/** 把最新状态推给所有窗口（关于页据此实时渲染进度）。 */
function broadcastState(): void {
  for (const win of BrowserWindow.getAllWindows()) {
    if (!win.isDestroyed()) {
      win.webContents.send('desktop-update-state', state);
    }
  }
}

/** 合并一次状态变更并广播。 */
function setState(patch: Partial<DesktopUpdateState>): void {
  state = { ...state, ...patch };
  broadcastState();
}

/** 当前状态快照（IPC 用；渲染层首屏拿一次，之后靠事件推送）。 */
export function getUpdateState(): DesktopUpdateState {
  return state;
}

/** 用户手点「检查更新」时，把结论以弹窗告诉他（自动检查只写日志）。 */
async function notify(message: string, detail?: string): Promise<void> {
  await dialog.showMessageBox({
    type: 'info',
    title: '桌面端更新',
    message,
    detail,
    buttons: ['知道了'],
    noLink: true,
  });
}

async function promptInstall(version: string): Promise<void> {
  if (promptedVersion === version) return;
  promptedVersion = version;
  const { response } = await dialog.showMessageBox({
    type: 'info',
    title: '发现新版本',
    message: `Coda 桌面端 ${version} 已下载完成`,
    detail: '重启应用即可完成更新。选择「稍后」也没关系：退出应用时同样会自动安装。',
    buttons: ['立即重启安装', '稍后'],
    defaultId: 0,
    cancelId: 1,
    noLink: true,
  });
  if (response === 0) {
    log('用户选择立即重启安装');
    autoUpdater.quitAndInstall();
  }
}

/** 重置下载速度观察状态（新一轮检查 / 下载开始 / 结束 / 失败时调用）。 */
function resetDownloadSpeedWatch(): void {
  downloadStartedAt = null;
  lowSpeedSince = null;
}

/**
 * 监测 GitHub 源的下载速度：下载启动满 8 秒后，若速率持续低于 128 KB/s，
 * 记录 GitHub 冷却，后续检查 / 重试自动改走备用源。
 */
function monitorGithubDownloadSpeed(bytesPerSecond: number): void {
  const current = candidates[candidateIndex];
  if (!isGithubCandidate(current)) return;
  const now = Date.now();
  if (downloadStartedAt == null) downloadStartedAt = now;
  if (Number.isFinite(bytesPerSecond) && bytesPerSecond < MIN_GITHUB_DOWNLOAD_BPS) {
    if (lowSpeedSince == null) lowSpeedSince = now;
    if (
      now - downloadStartedAt >= GITHUB_DOWNLOAD_SLOW_GRACE_MS &&
      now - lowSpeedSince >= GITHUB_DOWNLOAD_LOW_SUSTAIN_MS
    ) {
      markGithubUnhealthy(
        `下载速度持续低于 ${Math.round(MIN_GITHUB_DOWNLOAD_BPS / 1024)} KB/s`,
      );
    }
  } else {
    lowSpeedSince = null;
  }
}

/**
 * 单次尝试失败后的统一处理：还有下一候选就自动回退，否则广播终态 error。
 *
 * 用 attemptId 去重（error 事件与 checkForUpdates() Promise reject 是同一失败的两条通知），
 * 用 candidateIndex 保证每轮最多遍历候选数次，绝不死循环。
 */
async function handleUpdaterFailure(
  err: unknown,
  attemptId: number,
  round: number,
): Promise<void> {
  if (attemptId !== activeAttempt) return; // 迟到的旧尝试通知，忽略
  if (attemptId === handledAttempt) return; // 同一失败的重复通知，忽略
  handledAttempt = attemptId;
  const reason = (err as Error)?.message ?? String(err);
  const failed = candidates[candidateIndex];
  if (round === roundSeq && failed && candidateIndex + 1 < candidates.length) {
    // 还有下一候选：不广播终态 error、不弹失败窗，静默切换重试
    if (isGithubCandidate(failed)) markGithubUnhealthy(`检查或下载失败：${reason}`);
    candidateIndex += 1;
    const next = candidates[candidateIndex];
    log(
      `更新源（${failed.source}）失败：${reason}；` +
        `自动切换到备用源（${next.source}）：${next.url}`,
    );
    resetDownloadSpeedWatch();
    await attemptCurrentCandidate(round);
    return;
  }
  // 候选耗尽：终态失败
  log(`更新失败：${reason}`);
  resetDownloadSpeedWatch();
  setState({ phase: 'error', error: reason });
  if (manualRequest && !uiRequest) {
    void notify('检查更新失败', `${reason}\n\n也可以到发布页手动下载：${RELEASE_PAGE}`);
  }
  manualRequest = false;
  uiRequest = false;
}

/** 向当前候选发起一次 checkForUpdates（失败会由 handleUpdaterFailure 决定回退或终态）。 */
async function attemptCurrentCandidate(round: number): Promise<void> {
  if (round !== roundSeq) return;
  const candidate = candidates[candidateIndex];
  if (!candidate) return;
  const attemptId = ++attemptSeq;
  activeAttempt = attemptId;
  pendingFailure = null;
  try {
    autoUpdater.setFeedURL({ provider: 'generic', url: candidate.url });
  } catch (err) {
    await handleUpdaterFailure(err, attemptId, round);
    return;
  }
  log(`检查更新（${candidate.source}）：${candidate.url}`);
  attemptInFlight = true;
  let failure: unknown = null;
  let failed = false;
  try {
    await autoUpdater.checkForUpdates();
  } catch (err) {
    failure = err;
    failed = true;
  } finally {
    attemptInFlight = false;
  }
  if (!failed) {
    const pending = consumePendingFailure(attemptId);
    if (pending.failed) {
      failure = pending.error;
      failed = true;
    }
  }
  if (failed) {
    pendingFailure = null;
    await handleUpdaterFailure(failure, attemptId, round);
  }
}

/** 取出（并消费）属于指定尝试的暂存错误（error 事件在 check Promise 在途时暂存）。 */
function consumePendingFailure(attemptId: number): { failed: boolean; error: unknown } {
  const pending = pendingFailure;
  if (!pending || pending.attemptId !== attemptId) return { failed: false, error: null };
  pendingFailure = null;
  return { failed: true, error: pending.error };
}

/** 开始新一轮检查：先解析候选源，再按顺序尝试（失败自动回退）。 */
async function startCheckRound(): Promise<void> {
  const round = ++roundSeq;
  handledAttempt = -1;
  pendingFailure = null;
  candidateIndex = 0;
  resetDownloadSpeedWatch();
  let list: DesktopFeedCandidate[];
  try {
    list = await resolveDesktopFeedCandidates();
  } catch (err) {
    log(`解析更新源候选失败，回退到默认 GitHub 源：${(err as Error)?.message ?? String(err)}`);
    list = [];
  }
  if (round !== roundSeq) return;
  if (list.length === 0) list = [{ url: DEFAULT_GITHUB_UPDATE_URL, source: 'github' }];
  candidates = list;
  candidateIndex = 0;
  await attemptCurrentCandidate(round);
}

/** 初始化自动更新（幂等；开发模式与不支持的平台只写一行日志）。 */
export function setupAutoUpdate(): void {
  if (started) return;
  started = true;

  state = {
    ...state,
    supported: autoUpdateSupported(),
    current_version: app.getVersion(),
  };

  if (!app.isPackaged) {
    log('开发模式：跳过壳更新检查');
    setState({ phase: 'unsupported', error: '开发模式不检查桌面端更新，打包后的版本才连接更新源' });
    return;
  }
  if (!autoUpdateSupported()) {
    const reason =
      process.platform === 'darwin'
        ? 'macOS 自动更新需要已签名的应用；请到发布页手动下载新版本'
        : '当前平台不支持自动更新';
    log(`当前构建不支持自动更新（${reason}），仅保留手动下载入口`);
    setState({ phase: 'unsupported', error: reason });
    return;
  }

  try {
    autoUpdater.setFeedURL({ provider: 'generic', url: updateFeedUrl() });
    updaterReady = true;
  } catch (err) {
    // 更新源配置坏掉也不该拖垮启动：壳照常用，只是没有自动更新
    log(`更新源配置失败，跳过自动更新：${String(err)}`);
    setState({ phase: 'error', error: `更新源配置失败：${String(err)}` });
    return;
  }
  // 后台自动下载，下载完再问用户何时重启 —— 不阻塞启动，也不打断正在跑的任务
  autoUpdater.autoDownload = true;
  autoUpdater.autoInstallOnAppQuit = true;

  autoUpdater.on('checking-for-update', () => {
    log('检查更新中…');
    setState({ phase: 'checking', error: null });
  });
  autoUpdater.on('update-available', (info) => {
    log(`发现新版本 ${info.version}，开始后台下载`);
    resetDownloadSpeedWatch();
    downloadStartedAt = Date.now();
    setState({ phase: 'downloading', available_version: info.version, percent: 0, error: null });
  });
  autoUpdater.on('update-not-available', () => {
    log('已是最新版本');
    resetDownloadSpeedWatch();
    setState({ phase: 'up-to-date', available_version: null, percent: 0 });
    if (manualRequest && !uiRequest) {
      manualRequest = false;
      void notify(`已是最新版本（${app.getVersion()}）`);
    }
    manualRequest = false;
    uiRequest = false;
  });
  let reportedPercent = -10;
  autoUpdater.on('download-progress', (progress) => {
    setState({ phase: 'downloading', percent: clampPercent(progress.percent) });
    monitorGithubDownloadSpeed(progress.bytesPerSecond);
    // 只按 10% 打点一次（progress 事件很密），避免刷屏
    const bucket = Math.floor(progress.percent / 10) * 10;
    if (bucket > reportedPercent) {
      reportedPercent = bucket;
      log(`下载进度 ${bucket}%（${Math.round(progress.bytesPerSecond / 1024)} KB/s）`);
    }
  });
  autoUpdater.on('update-downloaded', (info) => {
    log(`新版本 ${info.version} 下载完成`);
    resetDownloadSpeedWatch();
    setState({
      phase: 'downloaded',
      available_version: info.version,
      percent: 100,
      error: null,
    });
    // 关于页会自己显示「重启安装」按钮，不再叠一层系统弹窗；
    // 自动检查（后台）与托盘手动检查仍用弹窗提示。
    if (uiRequest) {
      uiRequest = false;
      manualRequest = false;
      return;
    }
    manualRequest = false;
    void promptInstall(info.version);
  });
  autoUpdater.on('error', (err) => {
    if (attemptInFlight) {
      // checkForUpdates() 还在途：等它的 Promise settle 后由 attemptCurrentCandidate 统一处理，
      // 避免 error 事件与 Promise reject 把同一次失败推进两次。
      pendingFailure = { attemptId: activeAttempt, error: err };
      return;
    }
    // 下载阶段等没有在途 check Promise 的错误：直接走回退 / 终态处理
    if (activeAttempt <= 0) {
      const reason = (err as Error)?.message ?? String(err);
      log(`更新失败：${reason}`);
      setState({ phase: 'error', error: reason });
      manualRequest = false;
      uiRequest = false;
      return;
    }
    const round = roundSeq;
    busy = true;
    void handleUpdaterFailure(err, activeAttempt, round).finally(() => {
      if (round === roundSeq) busy = false;
    });
  });

  /** 后台定时检查：正在下载 / 已下载时不重复触发（避免打断当前进度）。 */
  const autoCheck = (): void => {
    if (busy) return;
    if (state.phase === 'downloading' || state.phase === 'downloaded') return;
    busy = true;
    manualRequest = false;
    uiRequest = false;
    void startCheckRound()
      .catch((err: unknown) => log(`自动检查失败：${String(err)}`))
      .finally(() => {
        busy = false;
      });
  };

  firstTimer = setTimeout(autoCheck, FIRST_CHECK_DELAY_MS);
  firstTimer.unref?.();

  interval = setInterval(autoCheck, CHECK_INTERVAL_MS);
  interval.unref?.();
}

/** 0-100 取整并夹紧（electron-updater 偶有浮点越界）。 */
function clampPercent(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(100, Math.round(value)));
}

/**
 * 托盘菜单「检查桌面端更新…」的入口：结果用系统弹窗告知（窗口可能是隐藏的）。
 */
export async function checkForUpdatesManually(): Promise<void> {
  if (!app.isPackaged) {
    await notify('开发模式不检查桌面端更新', '打包后的版本才会连接更新源。');
    return;
  }
  if (!autoUpdateSupported()) {
    await notify(
      '当前构建无法自动更新',
      (process.platform === 'darwin'
        ? 'macOS 自动更新需要已签名的应用。'
        : '当前平台不支持自动更新。') + `\n请到发布页手动下载新版本：${RELEASE_PAGE}`,
    );
    return;
  }
  if (busy) return; // 上一轮还没结束，重复点击直接忽略
  if (state.phase === 'downloading') return; // 正在下载：不重复触发
  if (state.phase === 'downloaded' && state.available_version) {
    // 已经下好了：直接把「重启安装」弹窗再给出来（promptInstall 会去重）
    void promptInstall(state.available_version);
    return;
  }
  busy = true;
  manualRequest = true;
  uiRequest = false;
  try {
    await startCheckRound();
  } catch (err) {
    manualRequest = false;
    const reason = (err as Error)?.message ?? String(err);
    log(`手动检查失败：${reason}`);
    setState({ phase: 'error', error: reason });
    await notify('检查更新失败', `${reason}\n\n手动下载：${RELEASE_PAGE}`);
  } finally {
    busy = false;
  }
}

/**
 * 「设置 → 关于」的检查入口：与托盘共用同一个 electron-updater 通道，
 * 区别只在结果展示 —— 页面读状态、不弹系统对话框。
 */
export async function checkForUpdatesFromUi(): Promise<DesktopUpdateState> {
  if (!app.isPackaged || !autoUpdateSupported()) {
    // setupAutoUpdate 已经把「为什么不支持」写进 state.error，这里原样返回。
    return state;
  }
  if (busy) return state; // 后台检查进行中：直接回报当前状态
  // 正在下载 / 已经下好：不再触发新检查，页面照常显示进度或「重启安装」
  if (state.phase === 'downloading' || state.phase === 'downloaded') return state;
  busy = true;
  manualRequest = true;
  uiRequest = true;
  try {
    await startCheckRound();
  } catch (err) {
    const reason = (err as Error)?.message ?? String(err);
    log(`关于页检查失败：${reason}`);
    setState({ phase: 'error', error: reason });
    manualRequest = false;
    uiRequest = false;
  } finally {
    busy = false;
  }
  return state;
}

/** 「关于」页点「重启安装」：与托盘弹窗里的「立即重启安装」是同一个动作。 */
export function installDownloadedUpdate(): void {
  if (state.phase !== 'downloaded') return;
  log('关于页请求重启安装');
  autoUpdater.quitAndInstall();
}

/**
 * 注册更新相关 IPC（渲染层只能调这些白名单通道）。
 *
 * `getBackendPort` 用于校验页面来源：只有本次启动的本机后端页面才能读写更新配置；
 * 远程页面 / splash 一律拒绝（与 main/index.ts 其它本机 IPC 同一套信任边界）。
 */
export function registerUpdateIpc(getBackendPort: () => number | null = () => null): void {
  state = { ...state, current_version: app.getVersion(), supported: autoUpdateSupported() };
  ipcMain.handle('desktop-update:status', () => getUpdateState());
  ipcMain.handle('desktop-update:check', () => checkForUpdatesFromUi());
  ipcMain.handle('desktop-update:install', () => {
    installDownloadedUpdate();
  });
  ipcMain.handle('desktop-update:get-config', (event) => {
    if (!isTrustedLocalSender(event, getBackendPort())) return { error: '不允许的页面' };
    return getUpdateConfig();
  });
  ipcMain.handle('desktop-update:set-config', (event, payload: unknown) => {
    if (!isTrustedLocalSender(event, getBackendPort())) {
      return { ok: false, error: '不允许的页面' };
    }
    return setUpdateConfig(payload);
  });
}

/** 退出时清掉定时器（避免句柄挂住进程）。 */
export function disposeAutoUpdate(): void {
  if (firstTimer) {
    clearTimeout(firstTimer);
    firstTimer = null;
  }
  if (interval) {
    clearInterval(interval);
    interval = null;
  }
}
