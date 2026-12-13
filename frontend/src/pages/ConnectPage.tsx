import { DeviceConnectionsPanel } from '../components/DeviceConnectionsPanel'
import { RemoteAccessPanel } from '../components/RemoteAccessPanel'
import { BrandMark } from '../components/BrandMark'
import { desktopConnections } from '../lib/desktop'

/**
 * 桌面壳的独立连接管理器（`/connect`）。
 *
 * 刻意**不进**主壳与 AuthGate：远程模式下主窗口正在显示远端 UI，连接管理器必须
 * 由本机后端提供，不能依赖当前页面的登录态。本机页面由 preload 注入本机会话令牌，
 * 所以这里照样能调用本机的配对码接口。
 *
 * 页面管两个方向：「连接远程设备」（本机 → 远端）与「让远程设备连我」
 * （远端 → 本机，远端把对话派发到本机执行）。后者必须住在这里 —— 主窗口在远程
 * 模式下显示的是**远端**的界面，本机的设置页那时根本打不开。
 */
export function ConnectPage() {
  const isDesktop = Boolean(desktopConnections())

  return (
    <div className="connect-page">
      <header className="connect-head">
        <div className="connect-brand">
          <BrandMark />
          <div>
            <h1>连接远程设备</h1>
            <p className="dim small">
              把这扇窗口整体切到另一台 Coda；也可以随时切回本机。
            </p>
          </div>
        </div>
        <button
          className="btn ghost sm"
          onClick={() => window.close()}
          title="关闭连接管理器"
        >
          关闭
        </button>
      </header>

      {isDesktop ? (
        <>
          <DeviceConnectionsPanel />
          <RemoteAccessPanel />
        </>
      ) : (
        <section className="card">
          <div className="card-title">请从 Coda 桌面端打开</div>
          <p className="dim small">
            连接远程设备需要桌面壳的预加载桥；浏览器里只能使用网页版本身。
          </p>
        </section>
      )}
    </div>
  )
}
