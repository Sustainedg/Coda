/**
 * 桌面壳（Electron）注入的桥。浏览器里访问时 `window.codaDesktop` 不存在，
 * 调用方据此走网页逻辑。
 *
 * 这里只声明「壳更新」这一块：桌面端的更新只有一种形态 —— 下载完整安装包。
 * 「设置 → 关于」不再走后端的 `coda.tar.gz` 一键更新（那是 Docker / 网页部署的通道），
 * 而是与托盘「检查桌面端更新…」共用同一个 electron-updater 状态机。
 */
import type { DesktopDataDirBridge, DesktopUpdateBridge } from './types'

declare global {
  interface Window {
    codaDesktop?: {
      isDesktop?: boolean
      updates?: DesktopUpdateBridge
      dataDir?: DesktopDataDirBridge
      window?: {
        run?: (action: string) => void
        onMaximized?: (callback: (maximized: boolean) => void) => void
      }
    }
  }
}

/** 桌面壳更新桥；浏览器里返回 undefined（据此切到网页版更新面板）。 */
export function desktopUpdates(): DesktopUpdateBridge | undefined {
  return window.codaDesktop?.updates
}

/** 桌面壳数据目录桥；浏览器 / 移动端返回 undefined。 */
export function desktopDataDir(): DesktopDataDirBridge | undefined {
  return window.codaDesktop?.dataDir
}

/**
 * 当前页面是否跑在桌面壳里。
 *
 * 与后端的 `AuthConfig.desktop_local` 是两件事，判断「免登录」必须**两者同时成立**：
 * - `desktop_local`：这个后端是桌面本机模式（有本机 owner，壳会注入令牌）；
 * - 本函数：这段页面正被 Electron 壳加载（preload 才会注入令牌）。
 * 只用后端开关判断的话，用普通浏览器打开桌面模式的后端会卡在「本机会话未就绪」——
 * 那里没有 preload，永远拿不到令牌，也就永远登录不了。
 */
export function isDesktopShell(): boolean {
  return window.codaDesktop?.isDesktop === true
}
