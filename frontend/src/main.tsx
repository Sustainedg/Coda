import React from 'react'
import ReactDOM from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import App from './App'
import { AuthGate } from './components/AuthGate'
import { ConnectPage } from './pages/ConnectPage'
import { warmKernelLogoCache } from './lib/kernelIcons'
import { initTheme } from './lib/theme'
import './index.css'

// 先把外观（深色 / 浅色 / 跟随系统）落到 <html> 上，再渲染，避免首屏闪一下。
initTheme()

/**
 * `/connect` 是桌面壳的独立连接管理器：不进 App 主壳，也不进 AuthGate。
 * 远程模式下主窗口正在显示远端 UI，管理器由本机后端单独提供；本机会话令牌由
 * preload 注入，页面自己不需要登录态。
 */
const standaloneConnect = window.location.pathname.replace(/\/+$/, '') === '/connect'

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <BrowserRouter>
      {standaloneConnect ? (
        <ConnectPage />
      ) : (
        <AuthGate>
          <App />
        </AuthGate>
      )}
    </BrowserRouter>
  </React.StrictMode>,
)

// 内核图标提前解好码：用户点进「设置 → 内核管理」时直接命中缓存，图标即点即现。
warmKernelLogoCache()
