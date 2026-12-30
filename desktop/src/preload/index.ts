/**
 * preload：桌面版对渲染层暴露的极小 API 面。
 *
 * 渲染层（Coda 前端本身）不需要任何 Node 能力；这里只给五类白名单能力：
 *   1. 「自绘标题栏」的三个窗口动作（最小化 / 最大化切换 / 关闭）；
 *   2. 桌面壳自身的更新（与托盘菜单同一套 electron-updater 状态机）；
 *   3. 桌面版标记；
 *   4. 「设置 → 桌面」的数据目录读写（读取 / 打开 / 选择并迁移后重启）；
 *   5. 「连接远程设备」的连接管理器（配置列表 / 配对 / 切换 / 切回本机）；
 *   6. 「允许局域网访问」开关（让远端 Coda 把对话派发到本机执行）；
 *   7. 「开机自动启动（后台静默驻留托盘）」开关。
 *
 * 另外按 origin 把令牌写进 localStorage：本机页面拿一次性会话令牌，当前激活的
 * 远程页面拿配对换来的设备令牌，供 AuthGate 免登录 / 免配对直接进入主界面。
 * splash 与其他 origin 不写。关闭走 win.close()，主进程的 close 事件会隐藏到托盘。
 */
import { contextBridge, ipcRenderer } from 'electron';

type WindowAction = 'minimize' | 'toggle-maximize' | 'close';

/** 与前端 `lib/auth.ts` 的键名保持一致；只在本机页面写入，网页端不经过这里。 */
const AUTH_TOKEN_KEY = 'coda.auth.token';

function isLocalAppOrigin(): boolean {
  try {
    return (
      location.protocol === 'http:' &&
      (location.hostname === '127.0.0.1' || location.hostname === 'localhost')
    );
  } catch {
    return false;
  }
}

/**
 * 免登录 / 免配对登录：页面脚本执行前把当前 origin 的令牌写进 localStorage。
 *
 * - 本机页面 → 本次启动的一次性会话令牌；
 * - 当前激活的远程页面 → 配对换来的设备令牌；
 * - 其他页面（splash / 非激活 origin）→ 主进程返回 null。
 *
 * 主进程按 `senderFrame.url` 严格比对 origin，不信任渲染层自报的身份。
 */
const localPage = isLocalAppOrigin();
const token = ipcRenderer.sendSync('desktop-session:token') as string | null;
if (token) {
  try {
    localStorage.setItem(AUTH_TOKEN_KEY, token);
  } catch {
    // 隐私模式 / 存储被禁用：AuthGate 会显示「本机会话未就绪」，而不是登录页。
  }
}

/** 与 `main/updater.ts` 的 DesktopUpdateState 保持一致（preload 不能 import 主进程模块）。 */
interface DesktopUpdateState {
  supported: boolean;
  current_version: string;
  phase: 'idle' | 'checking' | 'downloading' | 'downloaded' | 'up-to-date' | 'error' | 'unsupported';
  available_version: string | null;
  percent: number;
  error: string | null;
}

/** 与 `main/updater.ts` 的 DesktopUpdateConfig 保持一致（preload 不能 import 主进程模块）。 */
interface DesktopUpdateConfig {
  update_base_url: string | null;
  source: 'settings' | 'env' | 'builtin' | 'none';
  env_override: boolean;
}

/** 与 `main/connections.ts` 的公开类型保持一致（preload 不能 import 主进程模块）。 */
interface ConnectionProfile {
  id: string;
  name: string;
  endpoint: string;
  platform: string;
  version: string;
  device_id: string;
  created_at: string;
  last_connected_at: string | null;
}

interface ConnectionState {
  mode: 'local' | 'remote';
  profile: ConnectionProfile | null;
  profiles: ConnectionProfile[];
  encryption: 'safe' | 'plain';
}

/** 与 `main/network.ts` 的返回保持一致（preload 不能 import 主进程模块）。 */
interface DesktopLanInfo {
  /** 是否已允许局域网访问。 */
  enabled: boolean;
  /** 本机在局域网里可被访问的地址（`http://<ip>:<port>`）。 */
  addresses: string[];
}

interface RemoteDeviceInfo {
  app: string;
  version: string;
  auth_enabled: boolean;
  pairing_supported: boolean;
  remote_ui_supported?: boolean;
  device?: { id?: string; name?: string; platform?: string };
}

contextBridge.exposeInMainWorld('codaDesktop', {
  /** 桌面版标记（前端可据此切到桌面专属的更新面板）。 */
  isDesktop: true,
  /**
   * 「连接远程设备」桥。
   *
   * 远程页面也能看到这个对象：只暴露 `isRemote / state / openManager / switchLocal`
   * 这类非敏感能力；读配置、配对、切换远程一律由主进程按 **本机页面** 校验。
   * 令牌本身不经过这里 —— preload 内部通过同步 IPC 直接写 localStorage。
   */
  connection: {
    /** 当前页面是不是远端 UI（AuthGate 据此把 401 显示成「设备连接已失效」）。 */
    isRemote: !localPage,
    state: (): Promise<ConnectionState> => ipcRenderer.invoke('desktop-connection:state'),
    test: (
      endpoint: string,
    ): Promise<{ ok: true; info: RemoteDeviceInfo } | { ok: false; error: string }> =>
      ipcRenderer.invoke('desktop-connection:test', endpoint),
    pair: (input: {
      endpoint: string;
      code: string;
      name?: string;
    }): Promise<
      { ok: true; profile: ConnectionProfile } | { ok: false; error: string }
    > => ipcRenderer.invoke('desktop-connection:pair', input),
    manual: (input: {
      endpoint: string;
      token: string;
      name?: string;
    }): Promise<
      { ok: true; profile: ConnectionProfile } | { ok: false; error: string }
    > => ipcRenderer.invoke('desktop-connection:manual', input),
    connect: (id: string): Promise<{ ok: boolean; error?: string }> =>
      ipcRenderer.invoke('desktop-connection:connect', id),
    switchLocal: (): Promise<{ ok: boolean; error?: string }> =>
      ipcRenderer.invoke('desktop-connection:switch-local'),
    remove: (id: string): Promise<{ ok: boolean; error?: string }> =>
      ipcRenderer.invoke('desktop-connection:remove', id),
    /** 打开连接管理器（远程页面也能用：主进程只认当前激活的远程 origin）。 */
    openManager: (): void => ipcRenderer.send('desktop-connection:open-manager'),
    /** 订阅连接状态变化（模式切换后 AuthGate / 设置页即时刷新）。 */
    onState: (callback: (state: ConnectionState) => void): (() => void) => {
      const listener = (_event: Electron.IpcRendererEvent, state: ConnectionState): void => {
        callback(state);
      };
      ipcRenderer.on('desktop-connection-state', listener);
      return () => ipcRenderer.removeListener('desktop-connection-state', listener);
    },
  },
  window: {
    run: (action: WindowAction) => {
      // 白名单：渲染层只能触发这三个动作，不接受任意 IPC 通道
      if (action === 'minimize' || action === 'toggle-maximize' || action === 'close') {
        ipcRenderer.send('desktop-window', action);
      }
    },
    onMaximized: (callback: (maximized: boolean) => void) => {
      ipcRenderer.on('desktop-window-state', (_event, maximized: boolean) => {
        callback(Boolean(maximized));
      });
    },
  },
  // 壳更新与数据目录只在本机页面暴露：远端的任意页面不该能触发安装 / 改本机数据目录。
  // 即使暴露，IPC 处理器也校验来源；这里再从桥层面收紧一道。
  ...(localPage
    ? {
        updates: {
          /** 当前更新状态快照（首屏用；之后靠 onState 推送）。 */
          status: (): Promise<DesktopUpdateState> => ipcRenderer.invoke('desktop-update:status'),
          /** 检查更新：与托盘「检查桌面端更新…」同一个 electron-updater 通道。 */
          check: (): Promise<DesktopUpdateState> => ipcRenderer.invoke('desktop-update:check'),
          /** 下载完成后重启安装（等价于托盘弹窗里的「立即重启安装」）。 */
          install: (): Promise<void> => ipcRenderer.invoke('desktop-update:install'),
          /** 读取当前更新源配置（本机页面专用；被拒时返回 { error }）。 */
          getConfig: (): Promise<DesktopUpdateConfig | { error: string }> =>
            ipcRenderer.invoke('desktop-update:get-config'),
          /** 保存更新源配置；成功返回最新配置，校验失败返回中文错误。 */
          setConfig: (input: {
            update_base_url: string | null;
          }): Promise<
            { ok: true; config: DesktopUpdateConfig } | { ok: false; error: string }
          > => ipcRenderer.invoke('desktop-update:set-config', input),
          /** 订阅状态变化；返回取消订阅函数。 */
          onState: (callback: (state: DesktopUpdateState) => void): (() => void) => {
            const listener = (
              _event: Electron.IpcRendererEvent,
              state: DesktopUpdateState,
            ): void => {
              callback(state);
            };
            ipcRenderer.on('desktop-update-state', listener);
            return () => ipcRenderer.removeListener('desktop-update-state', listener);
          },
        },
        dataDir: {
          /** 当前数据目录 / 默认目录 / 来源（默认 / 自定义 / 环境变量 / 回退）。 */
          get: () => ipcRenderer.invoke('desktop-data-dir:get'),
          /** 在系统文件管理器里打开当前数据目录。 */
          open: () => ipcRenderer.invoke('desktop-data-dir:open'),
          /** 选择新目录；主进程会询问是否迁移并自动重启应用。 */
          change: () => ipcRenderer.invoke('desktop-data-dir:change'),
        },
        /**
         * 「允许局域网访问」：让远端 Coda 把对话派发到本机执行。
         *
         * 只在本机页面暴露：窗口里若是远端的界面，远端不该拿到本机的网络开关。
         */
        lan: {
          /** 是否已开启 + 本机在局域网里可被访问的地址。 */
          get: (): Promise<DesktopLanInfo | { error: string }> =>
            ipcRenderer.invoke('desktop-lan:get'),
          /** 开关；改动要重启应用才生效（监听地址在 spawn 时定死）。 */
          set: (enabled: boolean): Promise<{ ok?: boolean; error?: string }> =>
            ipcRenderer.invoke('desktop-lan:set', enabled),
        },
        /**
         * 开机自动启动（后台静默驻留托盘）。
         * 只在本机页面暴露：远端页面不该改本机系统自启项。
         */
        autoStart: {
          /** 读取支持状态与当前开关；不支持时 supported=false。 */
          get: (): Promise<{ supported: boolean; enabled: boolean } | { error: string }> =>
            ipcRenderer.invoke('desktop-autostart:get'),
          /** 开启 / 关闭开机自启；仅安装版支持。 */
          set: (
            enabled: boolean,
          ): Promise<{ ok?: boolean; enabled?: boolean; error?: string }> =>
            ipcRenderer.invoke('desktop-autostart:set', Boolean(enabled)),
        },
      }
    : {}),
});
