import { useCallback, useEffect, useState } from 'react'
import { api, ApiError } from '../lib/api'
import { desktopConnections } from '../lib/desktop'
import { describeDevice, platformLabel } from '../lib/devices'
import type { Device, DevicePairingCode } from '../lib/types'
import { DeviceConnectionsPanel } from './DeviceConnectionsPanel'
import { LanAccessCard } from './LanAccessCard'

/**
 * 「设置 → 设备」。
 *
 * 分两块，正好对应设备域的两条链路：
 * - **这台 Coda（被连接方）**：生成一次性配对码、查看 / 吊销已授权客户端；
 * - **当前窗口（桌面壳）**：连接远程设备、在多台 Coda 之间切换。
 *
 * 网页 / Docker / 移动端也能看到第一块（它们同样可以被配对成执行端）；
 * 第二块没有壳桥时只显示说明。
 */
export function DeviceSettingsPanel() {
  const [devices, setDevices] = useState<Device[]>([])
  const [loading, setLoading] = useState(true)
  const [code, setCode] = useState<DevicePairingCode | null>(null)
  const [busy, setBusy] = useState(false)
  const [copied, setCopied] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const snapshot = await api.listDevices()
      setDevices(snapshot.devices)
      setError(null)
    } catch (e) {
      setError(describe(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const generate = async () => {
    setBusy(true)
    setError(null)
    setNotice(null)
    setCopied(false)
    try {
      setCode(await api.createDevicePairingCode())
    } catch (e) {
      setError(describe(e))
    } finally {
      setBusy(false)
    }
  }

  const copy = async () => {
    if (!code) return
    try {
      await navigator.clipboard.writeText(code.code)
      setCopied(true)
    } catch {
      setCopied(false)
    }
  }

  /** 改显示名：配对时填的名字之外，这里还能随时改（认机器全靠它）。 */
  const rename = async (device: Device) => {
    const input = window.prompt(`给「${device.name}」起个名字`, device.name)
    const name = input?.trim()
    if (!name) return
    setError(null)
    try {
      await api.updateDevice(device.id, { name })
      await load()
    } catch (e) {
      setError(describe(e))
    }
  }

  const revoke = async (device: Device) => {
    if (!window.confirm(`吊销「${device.name}」？它的设备令牌会立刻失效。`)) return
    setError(null)
    setNotice(null)
    try {
      await api.revokeDevice(device.id)
      setNotice(`已吊销「${device.name}」`)
      await load()
    } catch (e) {
      setError(describe(e))
    }
  }

  /** 已授权客户端：执行方这一侧的来客记录（与「执行端」的 remote 区分）。 */
  const clients = devices.filter((device) => device.kind === 'client' && !device.revoked)
  const remotes = devices.filter((device) => device.kind === 'remote' && !device.revoked)
  /** 当前页面是不是远端 UI（桌面壳用设备令牌加载远端时）：发凭据的操作会被后端拒绝。 */
  const remotePage = desktopConnections()?.isRemote ?? false

  return (
    <div className="stack">
      {/* 桌面端：本机要被远端连上，先得允许局域网访问（默认只听 127.0.0.1）。 */}
      <LanAccessCard />

      {remotePage && (
        <div className="banner info">
          当前窗口通过设备令牌访问远端。生成配对码 / 吊销设备 / 修改凭据等操作，
          需要在远端用自己的账号登录后再做；这里只做只读展示与远程窗口切换。
        </div>
      )}

      {!remotePage && (
      <section className="card">
        <div className="card-title">让别人连接这台 Coda</div>
        <p className="dim small">
          生成一个一次性配对码（5 分钟有效），在另一台机器上填入本机地址 + 这个码。
          对面会用你的账号身份执行任务；令牌只在配对时出现一次，平台只存哈希。
          网页 / Docker 部署本来就能被局域网访问；桌面端要先在上面打开「允许局域网访问」。
        </p>
        <div className="row">
          <button className="btn primary" onClick={() => void generate()} disabled={busy}>
            {busy ? '生成中…' : code ? '重新生成配对码' : '生成配对码'}
          </button>
        </div>
        {code && (
          <div className="stack device-pairing-code">
            <div className="row">
              <code className="mono-sm device-pairing-value">{code.code}</code>
              <button className="btn sm" onClick={() => void copy()}>
                {copied ? '已复制 ✓' : '复制'}
              </button>
            </div>
            <p className="dim small">
              有效到 {new Date(code.expires_at).toLocaleString()}。{code.hint}。
            </p>
          </div>
        )}
      </section>
      )}

      <section className="card">
        <div className="card-head">
          <div>
            <div className="card-title">已授权客户端</div>
            <div className="card-sub">谁可以向我发起执行 / 打开我的界面。</div>
          </div>
          <button className="btn sm" onClick={() => void load()} disabled={loading}>
            刷新
          </button>
        </div>
        {error && <div className="banner err">{error}</div>}
        {notice && <div className="banner ok">{notice}</div>}
        {loading ? (
          <p className="dim small">正在读设备…</p>
        ) : clients.length === 0 ? (
          <p className="dim small">还没有客户端配对过这台 Coda。</p>
        ) : (
          <div className="device-conn-list">
            {clients.map((device) => (
              <div key={device.id} className="device-conn-item">
                <div className="device-conn-main">
                  <div className="device-conn-name">
                    <b>{device.name}</b>
                    <span className={`status-dot ${device.status}`} />
                  </div>
                  <div className="dim small">
                    {platformLabel(device.platform)}
                    {device.endpoint ? ` · ${device.endpoint}` : ''}
                    {device.last_seen_at
                      ? ` · 最近 ${new Date(device.last_seen_at).toLocaleString()}`
                      : ''}
                  </div>
                </div>
                {!remotePage && (
                  <div className="device-conn-actions">
                    <button className="btn ghost sm" onClick={() => void revoke(device)}>
                      吊销
                    </button>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
      </section>

      {remotes.length > 0 && (
        <section className="card">
          <div className="card-title">已登记的远程执行端</div>
          <p className="dim small">
            这些是「对话跑在别的机器上」用的设备，在新建对话时选择它们即可。
          </p>
          <div className="device-conn-list">
            {remotes.map((device) => (
              <div key={device.id} className="device-conn-item">
                <div className="device-conn-main">
                  <div className="device-conn-name">
                    <b>{device.name}</b>
                    <span className={`status-dot ${device.status}`} />
                    {device.pinned && <span className="pill">默认</span>}
                  </div>
                  <div className="dim small">
                    {describeDevice(device)}
                    {device.endpoint ? ` · ${device.endpoint}` : ''}
                  </div>
                </div>
                {!remotePage && (
                  <div className="device-conn-actions">
                    <button className="btn ghost sm" onClick={() => void rename(device)}>
                      改名
                    </button>
                    <button className="btn ghost sm" onClick={() => void revoke(device)}>
                      移除
                    </button>
                  </div>
                )}
              </div>
            ))}
          </div>
        </section>
      )}

      <DeviceConnectionsPanel />
    </div>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
