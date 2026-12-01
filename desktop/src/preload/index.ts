/**
 * preload：桌面版对渲染层暴露的极小 API 面。
 *
 * 渲染层（Coda 前端本身）不需要任何 Node 能力；这里只给四类白名单能力：
 *   1. 「自绘标题栏」的三个窗口动作（最小化 / 最大化切换 / 关闭）；
 *   2. 桌面壳自身的更新（与托盘菜单同一套 electron-updater 状态机）；
 *   3. 桌面版标记；
 *   4. 「设置 → 桌面」的数据目录读写（读取 / 打开 / 选择并迁移后重启）。
 *
 * 另外在本机 origin 下把一次性会话令牌写进 localStorage，供 AuthGate 免登录；
 * 远程页面 / splash 不写。关闭走 win.close()，主进程的 close 事件会隐藏到托盘。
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
 * 本机免登录：页面脚本执行前把本次启动的会话令牌写进 localStorage。
 * AuthGate 首屏就会带 Bearer 请求 `/api/auth/me`，不会闪登录页。
 */
if (isLocalAppOrigin()) {
  const token = ipcRenderer.sendSync('desktop-session:token') as string | null;
  if (token) {
    try {
      localStorage.setItem(AUTH_TOKEN_KEY, token);
    } catch {
      // 隐私模式 / 存储被禁用：AuthGate 会显示「本机会话未就绪」，而不是登录页。
    }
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

contextBridge.exposeInMainWorld('codaDesktop', {
  /** 桌面版标记（前端可据此切到桌面专属的更新面板）。 */
  isDesktop: true,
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
  updates: {
    /** 当前更新状态快照（首屏用；之后靠 onState 推送）。 */
    status: (): Promise<DesktopUpdateState> => ipcRenderer.invoke('desktop-update:status'),
    /** 检查更新：与托盘「检查桌面端更新…」同一个 electron-updater 通道。 */
    check: (): Promise<DesktopUpdateState> => ipcRenderer.invoke('desktop-update:check'),
    /** 下载完成后重启安装（等价于托盘弹窗里的「立即重启安装」）。 */
    install: (): Promise<void> => ipcRenderer.invoke('desktop-update:install'),
    /** 订阅状态变化；返回取消订阅函数。 */
    onState: (callback: (state: DesktopUpdateState) => void): (() => void) => {
      const listener = (_event: Electron.IpcRendererEvent, state: DesktopUpdateState): void => {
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
});