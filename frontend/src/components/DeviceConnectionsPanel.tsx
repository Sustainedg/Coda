import { useCallback, useEffect, useState } from 'react'
import { desktopConnections } from '../lib/desktop'
import type { DesktopConnectionProfile, DesktopConnectionState } from '../lib/types'

/**
 * 桌面壳的「连接远程设备」管理面板。
 *
 * 与「设备 = 执行端」的弹层不是同一条链路：这里配对成功后，桌面窗口会**整体加载
 * 远端 Coda 的 Web UI**；执行端配对只是把某一轮对话转发过去。
 * 浏览器 / 移动端没有壳桥，这里显示一段说明，不展示假的按钮。
 */
export function DeviceConnectionsPanel() {
  const bridge = desktopConnections()
  const [state, setState] = useState<DesktopConnectionState | null>(null)
  const [endpoint, setEndpoint] = useState('')
  const [code, setCode] = useState('')
  const [name, setName] = useState('')
  /** 高级兜底：直接粘贴设备令牌（配对码拿不到时用）。 */
  const [advanced, setAdvanced] = useState(false)
  const [manualToken, setManualToken] = useState('')
  const [busy, setBusy] = useState<'test' | 'pair' | 'manual' | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    if (!bridge) return
    try {
      setState(await bridge.state())
      setError(null)
    } catch (e) {
      setError(describe(e))
    }
  }, [bridge])

  useEffect(() => {
    void load()
    if (!bridge) return
    return bridge.onState(setState)
  }, [bridge, load])

  if (!bridge) {
    return (
      <section className="card">
        <div className="card-title">连接远程设备只在桌面端可用</div>
        <p className="dim small">
          网页 / Docker / 移动端没有桌面壳，不能把窗口整体切到另一台 Coda。
          如果只是想让对话在别的机器上跑，用「新建对话 → 配对新设备」登记执行端即可。
        </p>
      </section>
    )
  }

  // 定义在远程分支之前：那一分支也是同一份渲染作用域，晚定义的 const 会留在 TDZ。
  const switchLocal = async () => {
    setError(null)
    setNotice(null)
    try {
      const result = await bridge.switchLocal()
      if (!result.ok) setError(result.error ?? '切回本机失败')
      else setNotice('已切回本机')
    } catch (e) {
      setError(describe(e))
    }
  }

  // 远程页面只显示「当前窗口是谁」与两个壳级动作：配置列表与配对属于本机页面。
  if (bridge.isRemote) {
    return (
      <section className="card">
        <div className="card-title">当前窗口</div>
        <p className="dim small">
          远程 · {state?.profile?.name ?? '远程设备'}
          {state?.profile?.endpoint ? `（${state.profile.endpoint}）` : ''}
          。连接配置的增删改在本机窗口里做；这里可以切回本机或重新打开连接管理器。
        </p>
        <div className="row">
          <button className="btn sm" onClick={() => bridge.openManager()}>
            打开连接管理器
          </button>
          <button className="btn sm" onClick={() => void switchLocal()}>
            切回本机
          </button>
        </div>
        {error && <div className="banner err">{error}</div>}
        {notice && <div className="banner ok">{notice}</div>}
      </section>
    )
  }

  const test = async () => {
    setBusy('test')
    setError(null)
    setNotice(null)
    try {
      const result = await bridge.test(endpoint)
      if (result.ok) {
        setNotice(
          `连上了：Coda ${result.info.version || '（版本未知）'}` +
            `（${result.info.auth_enabled ? '需要配对' : '未开启鉴权'}）`,
        )
      } else {
        setError(result.error)
      }
    } catch (e) {
      setError(describe(e))
    } finally {
      setBusy(null)
    }
  }

  const pair = async () => {
    setBusy('pair')
    setError(null)
    setNotice(null)
    try {
      const result = await bridge.pair({ endpoint, code, name })
      if (!result.ok) {
        setError(result.error)
        return
      }
      // 配对成功直接进入远端：用户填地址 + 码的意图就是「连过去」。
      const connected = await bridge.connect(result.profile.id)
      if (!connected.ok) {
        setError(connected.error ?? '配对成功，但连接失败')
        return
      }
      setNotice(`已连接到「${result.profile.name}」`)
      setEndpoint('')
      setCode('')
      setName('')
    } catch (e) {
      setError(describe(e))
    } finally {
      setBusy(null)
    }
  }

  const connectManual = async () => {
    setBusy('manual')
    setError(null)
    setNotice(null)
    try {
      const result = await bridge.manual({ endpoint, token: manualToken, name })
      if (!result.ok) {
        setError(result.error)
        return
      }
      const connected = await bridge.connect(result.profile.id)
      if (!connected.ok) {
        setError(connected.error ?? '令牌有效，但连接失败')
        return
      }
      setNotice(`已连接到「${result.profile.name}」`)
      setEndpoint('')
      setManualToken('')
      setName('')
    } catch (e) {
      setError(describe(e))
    } finally {
      setBusy(null)
    }
  }

  const connect = async (profile: DesktopConnectionProfile) => {
    setError(null)
    setNotice(null)
    try {
      const result = await bridge.connect(profile.id)
      if (!result.ok) setError(result.error ?? '连接失败')
      else setNotice(`已连接到「${profile.name}」`)
    } catch (e) {
      setError(describe(e))
    }
  }

  const remove = async (profile: DesktopConnectionProfile) => {
    const active = state?.mode === 'remote' && state.profile?.id === profile.id
    if (!window.confirm(`删除「${profile.name}」？${active ? '这会同时切回本机。' : ''}`)) {
      return
    }
    setError(null)
    setNotice(null)
    try {
      const result = await bridge.remove(profile.id)
      if (!result.ok) setError(result.error ?? '删除失败')
      else {
        setNotice('已删除连接配置')
        await load()
      }
    } catch (e) {
      setError(describe(e))
    }
  }

  const activeId = state?.profile?.id ?? null

  return (
    <section className="stack">
      <div className="card">
        <div className="card-head">
          <div>
            <div className="card-title">当前窗口</div>
            <div className="card-sub">
              {state?.mode === 'remote'
                ? `远程 · ${state.profile?.name ?? '未知设备'}（${state.profile?.endpoint ?? ''}）`
                : '本机'}
            </div>
          </div>
          {state?.mode === 'remote' && (
            <button className="btn sm" onClick={() => void switchLocal()}>
              切回本机
            </button>
          )}
        </div>
        {state?.encryption === 'plain' && (
          <p className="banner warn">
            系统没有可用的密钥环，设备令牌以明文保存在 0600 权限的配置文件中。
            建议安装系统密钥环（如 gnome-keyring / KWallet）后重新配对。
          </p>
        )}
        {error && <div className="banner err">{error}</div>}
        {notice && <div className="banner ok">{notice}</div>}
      </div>

      <div className="card">
        <div className="card-title">添加远程设备</div>
        <p className="dim small">
          在远端 Coda 的「设置 → 设备」里生成配对码，然后填它的地址与码。配对成功后，
          这个窗口会直接加载远端的完整界面（数据、模型、智能体都在远端那台机器上）。
        </p>
        <div className="stack">
          <label className="field">
            <span className="field-label">设备地址</span>
            <input
              className="input"
              value={endpoint}
              onChange={(e) => setEndpoint(e.target.value)}
              placeholder="http://192.168.1.10:8010"
              autoComplete="off"
              spellCheck={false}
            />
          </label>
          {advanced ? (
            <label className="field">
              <span className="field-label">设备令牌</span>
              <input
                className="input"
                type="password"
                value={manualToken}
                onChange={(e) => setManualToken(e.target.value)}
                placeholder="dev_…"
                autoComplete="off"
                spellCheck={false}
              />
              <span className="field-help">
                配对码不可用时的兜底。令牌只在远端配对响应里出现一次。
              </span>
            </label>
          ) : (
            <label className="field">
              <span className="field-label">配对码</span>
              <input
                className="input"
                value={code}
                onChange={(e) => setCode(e.target.value)}
                placeholder="6 位数字"
                inputMode="numeric"
                autoComplete="off"
              />
            </label>
          )}
          <label className="field">
            <span className="field-label">显示名（可选）</span>
            <input
              className="input"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="默认用这台电脑的计算机名"
              maxLength={120}
            />
          </label>
          <div className="row">
            <button
              className="btn"
              onClick={() => void test()}
              disabled={busy !== null || !endpoint.trim()}
            >
              {busy === 'test' ? '测试中…' : '测试连接'}
            </button>
            {advanced ? (
              <button
                className="btn primary"
                onClick={() => void connectManual()}
                disabled={busy !== null || !endpoint.trim() || !manualToken.trim()}
              >
                {busy === 'manual' ? '验证中…' : '令牌连接'}
              </button>
            ) : (
              <button
                className="btn primary"
                onClick={() => void pair()}
                disabled={busy !== null || !endpoint.trim() || !code.trim()}
              >
                {busy === 'pair' ? '配对中…' : '配对并连接'}
              </button>
            )}
            <button
              className="btn ghost sm"
              onClick={() => {
                setAdvanced((value) => !value)
                setError(null)
                setNotice(null)
              }}
            >
              {advanced ? '改用配对码' : '高级：粘贴设备令牌'}
            </button>
          </div>
          <p className="dim small">
            公网地址请用 HTTPS；局域网 HTTP 会明文传输，建议配合 Tailscale / WireGuard。
          </p>
        </div>
      </div>

      <div className="card">
        <div className="card-title">已保存的连接</div>
        {!state || state.profiles.length === 0 ? (
          <p className="dim small">还没有保存过远程设备。</p>
        ) : (
          <div className="device-conn-list">
            {state.profiles.map((profile) => (
              <div
                key={profile.id}
                className={`device-conn-item${profile.id === activeId ? ' active' : ''}`}
              >
                <div className="device-conn-main">
                  <div className="device-conn-name">
                    <b>{profile.name}</b>
                    {profile.id === activeId && <span className="pill brand">当前</span>}
                  </div>
                  <div className="dim small">
                    {profile.endpoint} · {profile.platform}
                    {profile.version ? ` · Coda ${profile.version}` : ''}
                    {profile.last_connected_at
                      ? ` · 上次连接 ${new Date(profile.last_connected_at).toLocaleString()}`
                      : ''}
                  </div>
                </div>
                <div className="device-conn-actions">
                  {profile.id !== activeId && (
                    <button className="btn sm" onClick={() => void connect(profile)}>
                      连接
                    </button>
                  )}
                  <button className="btn ghost sm" onClick={() => void remove(profile)}>
                    删除
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </section>
  )
}

function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}
