import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react'
import { api, ApiError } from '../lib/api'
import { clearSession, getAccessToken, getStoredUser, UNAUTHORIZED_EVENT } from '../lib/auth'
import { desktopConnections } from '../lib/desktop'
import type { AuthConfig, AuthSession, AuthUser } from '../lib/types'
import { clearUsageOverviewCache } from '../lib/useUsageOverview'
import { LoginScreen } from './LoginScreen'

interface AuthState {
  /** 当前用户；未登录时为 null */
  user: AuthUser | null
  /** 后端是否开启鉴权：关闭时 user 是虚拟管理员，界面不显示账号入口 */
  authEnabled: boolean
  /** 桌面本机模式：后端是桌面形态**且**页面在壳里（有 preload 注入令牌），界面隐藏登录 / 账号入口 */
  desktopLocal: boolean
  isAdmin: boolean
  logout: () => void
  /** 用户资料更新后同步侧边栏 / 抽屉里的名字 */
  refreshUser: (user: AuthUser) => void
}

const AuthContext = createContext<AuthState | null>(null)

/** 页面里读当前登录用户（侧边栏、设置页的账号入口）。必须包在 AuthGate 里。 */
export function useAuth(): AuthState {
  const value = useContext(AuthContext)
  if (!value) throw new Error('useAuth 必须在 AuthGate 内使用')
  return value
}

/**
 * 登录门：首屏先问后端「我是谁」，未登录就显示登录 / 注册页。
 *
 * 鉴权关闭的部署（`CODA_AUTH_ENABLED=false`）也能正常进入：后端会把每个请求
 * 当虚拟管理员，这里拿到的 `user.id === '__system__'`，只是不显示账号相关入口。
 *
 * 桌面本机模式（`desktop_local=true`）走另一条路：后端对回环地址的免令牌请求
 * 直接按本机 owner 放行（壳内页面仍带 preload 注入的令牌，两条路都通），
 * 这里照常请求 `/me`，浏览器直接打开桌面模式的后端也能免登录使用。
 */
export function AuthGate({ children, mobile }: { children: ReactNode; mobile?: boolean }) {
  const [status, setStatus] = useState<'loading' | 'anon' | 'ready' | 'error'>('loading')
  const [config, setConfig] = useState<AuthConfig | null>(null)
  const [user, setUser] = useState<AuthUser | null>(getStoredUser())
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    setStatus('loading')
    setError(null)
    try {
      const cfg = await api.authConfig()
      setConfig(cfg)
      if (!getAccessToken()) {
        // 鉴权关闭时 /me 不要求令牌；桌面本机模式对回环的免令牌请求也放行（后端
        // 按本机 owner 处理）。先试一次，免得这两种部署被拦在登录页。
        if (!cfg.auth_enabled || cfg.desktop_local) {
          const me = await api.me()
          setUser(me)
          setStatus('ready')
          return
        }
        setUser(null)
        setStatus('anon')
        return
      }
      const me = await api.me()
      setUser(me)
      setStatus('ready')
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) {
        clearSession()
        clearUsageOverviewCache()
        setUser(null)
        setStatus('anon')
      } else {
        setError(e instanceof Error ? e.message : '无法连接服务端')
        setStatus('error')
      }
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    const onUnauthorized = () => {
      clearSession()
      clearUsageOverviewCache()
      setUser(null)
      setStatus('anon')
    }
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized)
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized)
  }, [])

  const onAuthed = (session: AuthSession) => {
    setUser(session.user)
    // 刚注册完（或首次登录）库里就有用户了：退出后登录页应默认显示「登录」而不是「注册」。
    setConfig((prev) => (prev ? { ...prev, has_users: true } : prev))
    setStatus('ready')
  }

  const logout = useCallback(() => {
    clearSession()
    clearUsageOverviewCache()
    setUser(null)
    setStatus('anon')
  }, [])

  const refreshUser = useCallback((next: AuthUser) => setUser(next), [])

  /** 后端是桌面本机模式：登录页 / 账号入口都隐藏（回环免令牌请求由后端放行）。 */
  const desktopLocal = config?.desktop_local ?? false

  const value = useMemo<AuthState>(
    () => ({
      user,
      authEnabled: config?.auth_enabled ?? true,
      desktopLocal,
      isAdmin: user?.role === 'admin',
      logout,
      refreshUser,
    }),
    [user, config, desktopLocal, logout, refreshUser],
  )

  if (status === 'loading') {
    return (
      <div className={`auth-screen${mobile ? ' auth-mobile' : ''}`}>
        <div className="auth-loading">正在连接 Coda…</div>
      </div>
    )
  }

  // 远程模式（桌面壳加载远端 UI）：401 / 连不上都不该出现登录页 —— 用户没有远端
  // 账号密码，只能重新配对或切回本机。这是方案里「设备连接已失效」的落点。
  const connection = desktopConnections()
  if (connection?.isRemote && (status === 'error' || status === 'anon')) {
    return (
      <div className={`auth-screen${mobile ? ' auth-mobile' : ''}`}>
        <div className="auth-card">
          <div className="auth-heading">
            <h1>设备连接已失效</h1>
            <p className="dim small">
              {status === 'error'
                ? `连不上这台远程设备：${error ?? '网络不可达'}`
                : '远端已经吊销了这个设备的令牌，或配对已经过期。重新配对后即可继续。'}
            </p>
          </div>
          <div className="row">
            <button className="btn primary" onClick={() => connection.openManager()}>
              重新配对
            </button>
            <button className="btn" onClick={() => void connection.switchLocal()}>
              切回本机
            </button>
          </div>
        </div>
      </div>
    )
  }

  if (status === 'error') {
    return (
      <div className={`auth-screen${mobile ? ' auth-mobile' : ''}`}>
        <div className="auth-card">
          <div className="auth-heading">
            <h1>无法连接服务端</h1>
            <p className="dim small">{error}</p>
          </div>
          <button className="btn primary" onClick={() => void load()}>
            重试
          </button>
        </div>
      </div>
    )
  }

  if (status === 'anon' || !user) {
    // 桌面本机模式：正常不会再落到这里（回环免令牌请求由后端放行）；万一 /me
    // 失败（后端异常重启中途），明确提示重试，而不是回退到登录页。
    if (desktopLocal) {
      return (
        <div className={`auth-screen${mobile ? ' auth-mobile' : ''}`}>
          <div className="auth-card">
            <div className="auth-heading">
              <h1>本机会话未就绪</h1>
              <p className="dim small">
                桌面端已启用免登录模式，但会话请求没有成功。
                请点击重试；仍然失败时退出并重新打开应用。
              </p>
            </div>
            <button className="btn primary" onClick={() => void load()}>
              重试
            </button>
          </div>
        </div>
      )
    }
    return (
      <LoginScreen
        config={
          config ?? {
            auth_enabled: true,
            registration_open: true,
            has_users: false,
            desktop_local: false,
          }
        }
        onAuthed={onAuthed}
        mobile={mobile}
      />
    )
  }

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}
