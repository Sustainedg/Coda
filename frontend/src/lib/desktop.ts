/**
 * 桌面壳（Electron）注入的桥。浏览器里访问时 `window.codaDesktop` 不存在，
 * 调用方据此走网页逻辑。
 *
 * 这里只声明「壳更新」这一块：桌面端的更新只有一种形态 —— 下载完整安装包。
 * 「设置 → 关于」不再走后端的 `coda.tar.gz` 一键更新（那是 Docker / 网页部署的通道），
 * 而是与托盘「检查桌面端更新…」共用同一个 electron-updater 状态机。
 */
import type {
  DesktopAutoStartBridge,
  DesktopConnectionBridge,
  DesktopDataDirBridge,
  DesktopLanBridge,
  DesktopUpdateBridge,
} from './types'

declare global {
  interface Window {
    codaDesktop?: {
      isDesktop?: boolean
      updates?: DesktopUpdateBridge
      dataDir?: DesktopDataDirBridge
      connection?: DesktopConnectionBridge
      lan?: DesktopLanBridge
      autoStart?: DesktopAutoStartBridge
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

/** 桌面壳「连接远程设备」桥；浏览器 / 移动端返回 undefined。 */
export function desktopConnections(): DesktopConnectionBridge | undefined {
  return window.codaDesktop?.connection
}

/** 桌面壳「允许局域网访问」桥；只有桌面本机页面才有（远端页面不暴露）。 */
export function desktopLan(): DesktopLanBridge | undefined {
  return window.codaDesktop?.lan
}

/** 桌面壳「开机自动启动」桥；只有桌面本机页面才有（远端页面不暴露）。 */
export function desktopAutoStart(): DesktopAutoStartBridge | undefined {
  return window.codaDesktop?.autoStart
}
