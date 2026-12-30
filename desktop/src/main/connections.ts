/**
 * 「连接远程设备」的连接管理器（方案见 `docs/计划任务/desktop-remote-device.md`）。
 *
 * 跟「设备 = 执行端」那条链路不同：这里不做 API 代理，配对成功后主窗口**直接加载
 * 远端 Web UI**，SSE / 附件 / 图片 / 下载全部同源。桌面壳只负责三件事：
 *
 *   1. 保存连接配置（地址 + 设备令牌，令牌用 `safeStorage` 加密）；
 *   2. 把令牌按 origin 交给 preload（本机页面给本机会话令牌，远端页面给设备令牌）；
 *   3. 在「本机 / 多台远程设备」之间切换加载目标。
 *
 * 文件：`userData/desktop-connections.json`（0600）。令牌明文绝不进日志与接口响应。
 */
import { app, ipcMain, safeStorage } from 'electron';
import { randomUUID } from 'node:crypto';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';

/** 远端 `/api/devices/info` 的响应（桌面用来确认「这确实是个 Coda」）。 */
export interface RemoteDeviceInfo {
  app: string;
  version: string;
  auth_enabled: boolean;
  pairing_supported: boolean;
  /** 远端支持把设备令牌当登录态（桌面直接加载远端 UI 的前提）。 */
  remote_ui_supported?: boolean;
  device?: {
    id?: string;
    name?: string;
    platform?: string;
  };
}

/** 对界面暴露的连接配置（不含令牌）。 */
export interface ConnectionProfile {
  id: string;
  name: string;
  endpoint: string;
  platform: string;
  version: string;
  /** 远端 `devices` 表里这条客户端授权的 id（吊销时用）。 */
  device_id: string;
  created_at: string;
  last_connected_at: string | null;
}

/** 连接管理器当前状态。 */
export interface ConnectionState {
  mode: 'local' | 'remote';
  profile: ConnectionProfile | null;
  profiles: ConnectionProfile[];
  /** 令牌保存方式：safe = 系统密钥环加密；plain = 无密钥环时降级明文（0600）。 */
  encryption: 'safe' | 'plain';
}

/** 磁盘上的连接配置（含令牌，绝不直接返回给渲染层）。 */
interface StoredProfile extends ConnectionProfile {
  /** safeStorage 加密后的 base64；明文降级时就是令牌本体。 */
  token: string;
  token_encrypted: boolean;
}

interface ConnectionFile {
  version: 1;
  active_id: string | null;
  profiles: StoredProfile[];
}

/** 配对结果：成功给配置，失败给可直接展示的中文原因。 */
export type PairResult =
  | { ok: true; profile: ConnectionProfile }
  | { ok: false; error: string };

/** 测试连接结果。 */
export type TestResult =
  | { ok: true; info: RemoteDeviceInfo }
  | { ok: false; error: string };

/** 单次 HTTP 超时（毫秒）：对面不回应就别让界面干等。 */
const REQUEST_TIMEOUT_MS = 15_000;
/** 探活超时更短：只是问一句「在吗」。 */
const PROBE_TIMEOUT_MS = 6_000;

function connectionsPath(): string {
  return path.join(app.getPath('userData'), 'desktop-connections.json');
}

/** 读配置文件：不存在 / 损坏按空处理，绝不拦住启动。 */
function readFile(): ConnectionFile {
  try {
    const raw = fs.readFileSync(connectionsPath(), 'utf8');
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== 'object') return { version: 1, active_id: null, profiles: [] };
    const value = parsed as Partial<ConnectionFile>;
    return {
      version: 1,
      active_id: typeof value.active_id === 'string' ? value.active_id : null,
      profiles: Array.isArray(value.profiles)
        ? value.profiles.filter(
            (item): item is StoredProfile =>
              Boolean(item) &&
              typeof item === 'object' &&
              typeof (item as StoredProfile).id === 'string' &&
              typeof (item as StoredProfile).endpoint === 'string' &&
              typeof (item as StoredProfile).token === 'string',
          )
        : [],
    };
  } catch {
    return { version: 1, active_id: null, profiles: [] };
  }
}

/** 写配置文件：0600（Linux 没有密钥环时明文降级，权限是最后一道门）。 */
function writeFile(data: ConnectionFile): void {
  const file = connectionsPath();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, JSON.stringify(data, null, 2), { mode: 0o600 });
  try {
    fs.chmodSync(file, 0o600);
  } catch {
    // Windows / 某些文件系统不支持 chmod：忽略，不影响功能。
  }
}

/** 令牌加密；系统没有密钥环时降级明文存储并让界面明确提示。 */
function seal(token: string): { token: string; token_encrypted: boolean } {
  if (safeStorage.isEncryptionAvailable()) {
    return {
      token: safeStorage.encryptString(token).toString('base64'),
      token_encrypted: true,
    };
  }
  return { token, token_encrypted: false };
}

/** 解出令牌；解密失败返回 null（配置损坏时让用户重新配对）。 */
function unseal(profile: StoredProfile): string | null {
  try {
    if (!profile.token_encrypted) return profile.token;
    return safeStorage.decryptString(Buffer.from(profile.token, 'base64'));
  } catch {
    return null;
  }
}

/** 对外视图：剔除令牌字段。 */
function publicView(profile: StoredProfile): ConnectionProfile {
  return {
    id: profile.id,
    name: profile.name,
    endpoint: profile.endpoint,
    platform: profile.platform,
    version: profile.version,
    device_id: profile.device_id,
    created_at: profile.created_at,
    last_connected_at: profile.last_connected_at,
  };
}

/** 地址归一：必须有协议、去掉末尾斜杠（后面拼 `/api/...` 与加载页面都靠它）。 */
export function normalizeEndpoint(raw: string): string {
  const trimmed = raw.trim().replace(/\/+$/, '');
  if (!/^https?:\/\//i.test(trimmed)) {
    throw new Error('设备地址要以 http:// 或 https:// 开头');
  }
  // 先构造一次 URL：畸形地址在这里就报错，而不是等到发请求。
  // eslint-disable-next-line no-new
  new URL(trimmed);
  return trimmed;
}

/** 取 origin（导航守卫 / 令牌注入按它比对）。 */
export function originOf(url: string): string | null {
  try {
    return new URL(url).origin;
  } catch {
    return null;
  }
}

/**
 * 局域网 / 回环 / 加密隧道地址允许 HTTP；公网地址强制 HTTPS。
 *
 * 配对换来的设备令牌等价于远端账号登录态，明文 HTTP 传到公网等于把凭据交出去。
 * 这里按主机名粗判：宁可让用户换成 HTTPS，也不静默放行。
 */
function allowsPlainHttp(hostname: string): boolean {
  const host = hostname.toLowerCase().replace(/^\[|\]$/g, '');
  if (
    host === 'localhost' ||
    host === '::1' ||
    host.endsWith('.local') ||
    host.endsWith('.lan') ||
    host.endsWith('.ts.net') ||
    !host.includes('.')
  ) {
    return true;
  }
  const match = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (!match) {
    // 域名（非 .local / .ts.net）：无法证明是内网，按公网处理。
    return false;
  }
  const [a, b] = [Number(match[1]), Number(match[2])];
  const parts = match.slice(1).map(Number);
  if (parts.some((part) => part < 0 || part > 255)) return false;
  return (
    a === 10 ||
    a === 127 ||
    (a === 192 && b === 168) ||
    (a === 172 && b >= 16 && b <= 31) ||
    (a === 169 && b === 254) ||
    // Tailscale 的 CGNAT 段（100.64.0.0/10）：隧道本身已加密。
    (a === 100 && b >= 64 && b <= 127)
  );
}

/** 本机平台标识（与后端 `devices.service.detect_platform` 同一口径）。 */
function detectPlatform(): string {
  if (process.platform === 'win32') return 'windows';
  if (process.platform === 'darwin') return 'macos';
  if (process.platform === 'linux') return 'linux';
  return 'unknown';
}

/** 探活：`GET /api/devices/info`，确认对面是 Coda 并拿到版本 / 鉴权形态。 */
export async function probeDevice(
  endpoint: string,
  timeoutMs: number = PROBE_TIMEOUT_MS,
): Promise<TestResult> {
  let base: string;
  try {
    base = normalizeEndpoint(endpoint);
  } catch (err) {
    return { ok: false, error: (err as Error).message };
  }
  try {
    const parsed = new URL(base);
    if (parsed.protocol === 'http:' && !allowsPlainHttp(parsed.hostname)) {
      return {
        ok: false,
        error: '公网地址必须用 HTTPS（明文 HTTP 会暴露设备令牌）；局域网 / Tailscale 可用 HTTP',
      };
    }
    const response = await fetch(`${base}/api/devices/info`, {
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (!response.ok) {
      return { ok: false, error: `设备返回 HTTP ${response.status}` };
    }
    const payload = (await response.json()) as Partial<RemoteDeviceInfo>;
    if (payload.app !== 'coda') {
      return { ok: false, error: '这个地址不是 Coda（/api/devices/info 不认识）' };
    }
    if (!payload.pairing_supported) {
      return { ok: false, error: '对面版本过旧，不支持配对，请先升级它' };
    }
    return {
      ok: true,
      info: {
        app: 'coda',
        version: String(payload.version ?? ''),
        auth_enabled: Boolean(payload.auth_enabled),
        pairing_supported: true,
        remote_ui_supported: Boolean(payload.remote_ui_supported),
        device: payload.device,
      },
    };
  } catch (err) {
    return { ok: false, error: `连不上设备（${(err as Error).message}）` };
  }
}

/** 把对面的错误响应读成人能看懂的一句话。 */
async function responseError(response: Response): Promise<string> {
  try {
    const payload = (await response.json()) as { detail?: unknown };
    if (payload && typeof payload.detail === 'string' && payload.detail) return payload.detail;
  } catch {
    // 不是 JSON：退回状态码。
  }
  return `HTTP ${response.status}`;
}

/**
 * 配对：地址 + 一次性配对码 → 设备令牌。
 *
 * 成功只落配置，不自动切换（由调用方决定「配完就进」还是「先存着」）。
 */
export async function pairDevice(input: {
  endpoint: string;
  code: string;
  name?: string;
}): Promise<PairResult> {
  const probe = await probeDevice(input.endpoint);
  if (!probe.ok) return probe;
  if (!probe.info.remote_ui_supported) {
    return {
      ok: false,
      error: '对面版本过旧：还不支持把设备令牌当登录态，请先升级远端 Coda',
    };
  }
  const endpoint = normalizeEndpoint(input.endpoint);
  const code = input.code.trim();
  if (!code) return { ok: false, error: '请填写配对码' };
  const name = (input.name ?? '').trim() || os.hostname() || '桌面客户端';
  try {
    const response = await fetch(`${endpoint}/api/devices/pair`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
      body: JSON.stringify({
        code,
        name,
        platform: detectPlatform(),
        capabilities: { ui: 'desktop', shell: true },
      }),
    });
    if (!response.ok) {
      return { ok: false, error: `配对失败：${await responseError(response)}` };
    }
    const payload = (await response.json()) as {
      token?: unknown;
      device?: { id?: string; name?: string; platform?: string };
    };
    if (typeof payload.token !== 'string' || !payload.token.startsWith('dev_')) {
      return { ok: false, error: '对面没有返回设备令牌' };
    }
    const store = readFile();
    const now = new Date().toISOString();
    const existing = store.profiles.find((item) => item.endpoint === endpoint);
    const sealed = seal(payload.token);
    const row: StoredProfile = {
      id: existing?.id ?? randomUUID(),
      name: payload.device?.name || name,
      endpoint,
      platform: payload.device?.platform || detectPlatform(),
      version: probe.info.version,
      device_id: payload.device?.id || '',
      created_at: existing?.created_at || now,
      last_connected_at: existing?.last_connected_at ?? null,
      token: sealed.token,
      token_encrypted: sealed.token_encrypted,
    };
    const profiles = existing
      ? store.profiles.map((item) => (item.id === existing.id ? row : item))
      : [...store.profiles, row];
    writeFile({ version: 1, active_id: store.active_id, profiles });
    return { ok: true, profile: publicView(row) };
  } catch (err) {
    return { ok: false, error: `配对失败：${(err as Error).message}` };
  }
}

/**
 * 手动粘贴设备令牌（配对码不可用时的兜底）。
 *
 * 先确认「这确实是个 Coda」，再用 `/api/auth/me` 验一次令牌 —— 错令牌当场报错，
 * 不让用户切过去之后才看到「连接已失效」。
 */
export async function addManualProfile(input: {
  endpoint: string;
  token: string;
  name?: string;
}): Promise<PairResult> {
  const probe = await probeDevice(input.endpoint);
  if (!probe.ok) return probe;
  const endpoint = normalizeEndpoint(input.endpoint);
  const token = input.token.trim();
  if (!token.startsWith('dev_')) {
    return { ok: false, error: '设备令牌要以 dev_ 开头（在远端配对后才会生成）' };
  }
  try {
    const me = await fetch(`${endpoint}/api/auth/me`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
    });
    if (!me.ok) {
      return { ok: false, error: `令牌无效（HTTP ${me.status}），请重新配对` };
    }
  } catch (err) {
    return { ok: false, error: `验证令牌失败：${(err as Error).message}` };
  }
  const store = readFile();
  const existing = store.profiles.find((item) => item.endpoint === endpoint);
  const sealed = seal(token);
  const row: StoredProfile = {
    id: existing?.id ?? randomUUID(),
    name: (input.name ?? '').trim() || existing?.name || new URL(endpoint).hostname,
    endpoint,
    platform: probe.info.device?.platform || detectPlatform(),
    version: probe.info.version,
    // 手动令牌没有「签发时的设备 id」：删除配置时无法远程吊销，只能本地删除。
    device_id: existing?.device_id || '',
    created_at: existing?.created_at || new Date().toISOString(),
    last_connected_at: existing?.last_connected_at ?? null,
    token: sealed.token,
    token_encrypted: sealed.token_encrypted,
  };
  const profiles = existing
    ? store.profiles.map((item) => (item.id === existing.id ? row : item))
    : [...store.profiles, row];
  writeFile({ version: 1, active_id: store.active_id, profiles });
  return { ok: true, profile: publicView(row) };
}

/** 读当前状态（给界面 / 托盘）。 */
export function connectionState(): ConnectionState {
  const store = readFile();
  const active = store.profiles.find((item) => item.id === store.active_id) ?? null;
  return {
    mode: active ? 'remote' : 'local',
    profile: active ? publicView(active) : null,
    profiles: store.profiles.map(publicView),
    encryption: safeStorage.isEncryptionAvailable() ? 'safe' : 'plain',
  };
}

/** 当前激活的远程配置（内部用，含令牌字段但不要外泄）。 */
export function activeStoredProfile(): StoredProfile | null {
  const store = readFile();
  return store.profiles.find((item) => item.id === store.active_id) ?? null;
}

/** 当前激活的远程 origin；本机模式为 null。 */
export function activeRemoteOrigin(): string | null {
  const profile = activeStoredProfile();
  return profile ? originOf(profile.endpoint) : null;
}

/**
 * 按 origin 取要注入页面的令牌：
 * 只有该 origin 正好是当前激活的远程设备时才给，其他 origin 一律 null。
 */
export function tokenForOrigin(origin: string): string | null {
  const profile = activeStoredProfile();
  if (!profile) return null;
  if (originOf(profile.endpoint) !== origin) return null;
  return unseal(profile);
}

/** 切换前先探活：连不上就别把窗口丢到错误页。 */
export async function activateProfile(id: string): Promise<{ ok: boolean; error?: string }> {
  const store = readFile();
  const profile = store.profiles.find((item) => item.id === id);
  if (!profile) return { ok: false, error: '找不到这条连接配置' };
  const probe = await probeDevice(profile.endpoint);
  if (!probe.ok) return { ok: false, error: probe.error };
  profile.version = probe.info.version;
  profile.last_connected_at = new Date().toISOString();
  writeFile({ ...store, active_id: id });
  return { ok: true };
}

/** 切回本机。 */
export function deactivateProfile(): void {
  const store = readFile();
  writeFile({ ...store, active_id: null });
}

/**
 * 启动恢复：上次是远程且可达就继续远程；不可达回本机（R5，避免断网卡启动页）。
 * 返回要加载的配置；null 表示加载本机。
 */
export async function restoreActiveProfile(
  timeoutMs: number = PROBE_TIMEOUT_MS,
): Promise<ConnectionProfile | null> {
  const store = readFile();
  if (!store.active_id) return null;
  const profile = store.profiles.find((item) => item.id === store.active_id);
  if (!profile) {
    writeFile({ ...store, active_id: null });
    return null;
  }
  const probe = await probeDevice(profile.endpoint, timeoutMs);
  if (!probe.ok) {
    writeFile({ ...store, active_id: null });
    return null;
  }
  return publicView(profile);
}

/** 连接管理 IPC 的校验回调（由主进程入口提供，避免本模块直接依赖窗口状态）。 */
export interface ConnectionIpcOptions {
  /** 只接受本机页面（配对、改配置、切远程）。 */
  isLocalSender: (event: Electron.IpcMainEvent | Electron.IpcMainInvokeEvent) => boolean;
  /** 本机页面或当前远程页面（打开管理器 / 切回本机 / 读状态）。 */
  isAppSender: (event: Electron.IpcMainEvent | Electron.IpcMainInvokeEvent) => boolean;
  openManager: () => void | Promise<void>;
  onConnect: (id: string) => Promise<{ ok: boolean; error?: string }>;
  onSwitchLocal: () => Promise<{ ok: boolean; error?: string }>;
}

/**
 * 注册连接管理 IPC。
 *
 * 安全边界：读配置 / 配对 / 切换只认**本机页面**；远程页面只能打开连接管理器、
 * 切回本机、读非敏感状态。令牌本身从不经过 IPC 返回给渲染层（由 preload 内部同步取）。
 */
export function registerConnectionIpc(options: ConnectionIpcOptions): void {
  const denied = { ok: false, error: '不允许的页面' };
  const localOnly = <T>(event: Electron.IpcMainInvokeEvent, run: () => T): T | typeof denied =>
    options.isLocalSender(event) ? run() : denied;

  ipcMain.handle('desktop-connection:state', (event) => {
    if (!options.isAppSender(event)) return denied;
    const state = connectionState();
    // 远程页面只需要知道「当前是不是远程、是哪台」；本机保存的其它设备配置不外泄。
    return options.isLocalSender(event)
      ? state
      : { ...state, profiles: [] };
  });
  ipcMain.handle('desktop-connection:test', (event, endpoint: unknown) =>
    localOnly(event, async () =>
      typeof endpoint === 'string' ? probeDevice(endpoint) : { ok: false, error: '地址格式不对' },
    ),
  );
  ipcMain.handle(
    'desktop-connection:pair',
    (event, input: { endpoint?: unknown; code?: unknown; name?: unknown } | null) =>
      localOnly(event, async () => {
        if (!input || typeof input.endpoint !== 'string' || typeof input.code !== 'string') {
          return { ok: false, error: '请填写设备地址与配对码' };
        }
        return pairDevice({
          endpoint: input.endpoint,
          code: input.code,
          name: typeof input.name === 'string' ? input.name : undefined,
        });
      }),
  );
  ipcMain.handle(
    'desktop-connection:manual',
    (event, input: { endpoint?: unknown; token?: unknown; name?: unknown } | null) =>
      localOnly(event, async () => {
        if (!input || typeof input.endpoint !== 'string' || typeof input.token !== 'string') {
          return { ok: false, error: '请填写设备地址与令牌' };
        }
        return addManualProfile({
          endpoint: input.endpoint,
          token: input.token,
          name: typeof input.name === 'string' ? input.name : undefined,
        });
      }),
  );
  ipcMain.handle('desktop-connection:connect', (event, id: unknown) =>
    localOnly(event, async () =>
      typeof id === 'string' ? options.onConnect(id) : { ok: false, error: '配置 id 不对' },
    ),
  );
  ipcMain.handle('desktop-connection:switch-local', (event) =>
    options.isAppSender(event) ? options.onSwitchLocal() : denied,
  );
  ipcMain.handle('desktop-connection:remove', (event, id: unknown) =>
    localOnly(event, async () => {
      if (typeof id !== 'string') return { ok: false, error: '配置 id 不对' };
      const wasActive = connectionState().profile?.id === id;
      const result = await removeProfile(id);
      // 删掉的正是当前远程窗口：主窗口继续留在远端就说不通了，顺手切回本机。
      if (result.ok && wasActive) await options.onSwitchLocal();
      return result;
    }),
  );
  ipcMain.on('desktop-connection:open-manager', (event) => {
    if (!options.isAppSender(event)) return;
    void Promise.resolve(options.openManager()).catch((err) => {
      process.stdout.write(`[desktop] 打开连接管理器失败：${(err as Error).message}\n`);
    });
  });
}

/** 删除配置；远端还活着的话顺手吊销那条客户端授权（尽力而为）。 */
export async function removeProfile(id: string): Promise<{ ok: boolean; error?: string }> {
  const store = readFile();
  const profile = store.profiles.find((item) => item.id === id);
  if (!profile) return { ok: false, error: '找不到这条连接配置' };
  const token = unseal(profile);
  if (token && profile.device_id) {
    try {
      await fetch(`${profile.endpoint}/api/devices/${profile.device_id}`, {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
      });
    } catch (err) {
      // 远端不可达 / 已吊销：本地配置照样删，不能让网络问题挡住用户；但留一行诊断。
      process.stdout.write(
        `[desktop] 吊销远端设备失败（本地配置仍会删除）：${(err as Error).message}\n`,
      );
    }
  }
  writeFile({
    version: 1,
    active_id: store.active_id === id ? null : store.active_id,
    profiles: store.profiles.filter((item) => item.id !== id),
  });
  return { ok: true };
}
