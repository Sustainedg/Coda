import { useState } from 'react'
import { api, ApiError } from '../lib/api'
import { LanAccessCard } from './LanAccessCard'

/**
 * 「让远程设备连我」—— 反向链路：远端 Coda 把对话派发到**本机**执行。
 *
 * 与「连接远程设备」正好相反（那条是本机去连远端）：
 * - 本机当**执行端**：在这台机器上生成一次性配对码；
 * - 远端当**发起方**：在「新建对话 → 选设备 → ＋配对新设备」里填「本机地址 + 配对码」；
 * - 之后远端新建的对话就能选这台机器执行（跑的是本机的内核与凭据）。
 *
 * 前提是本机得能被远端连上，所以上面有「允许局域网访问」开关。
 *
 * 这个面板住在**连接管理器窗口**（/connect）而不是设置页：桌面连上远端之后，主窗口
 * 显示的是**远端**的界面，本机的设置页那时根本打不开；连接管理器永远由本机后端提供。
 */
export function RemoteAccessPanel() {
  const [code, setCode] = useState<{ code: string; expires_at: string } | null>(null)
  const [busy, setBusy] = useState(false)
  const [copied, setCopied] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const generate = async () => {
    setBusy(true)
    setError(null)
    try {
      const result = await api.createDevicePairingCode()
      setCode({ code: result.code, expires_at: result.expires_at })
    } catch (e) {
      setError(describe(e))
    } finally {
      setBusy(false)
    }
  }

  const copy = async (text: string, tag: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(tag)
    } catch {
      setCopied(null)
    }
  }

  return (
    <div className="stack">
      <LanAccessCard />

      <section className="card stack">
        <div>
          <h2 className="card-section-title">让远程设备连我</h2>
          <p className="dim small" style={{ marginTop: 6 }}>
            远端 Coda 把对话派发到这台机器执行（跑本机的内核、凭据与工作目录）。
            在远端「新建对话 → 选设备 → ＋配对新设备」，填上面的本机地址与下面的配对码；
            配对码 5 分钟有效、只能用一次。
          </p>
        </div>

        <div className="row wrap" style={{ gap: 8, alignItems: 'center' }}>
          <button type="button" className="btn" onClick={() => void generate()} disabled={busy}>
            {busy ? '生成中…' : code ? '重新生成配对码' : '生成配对码'}
          </button>
          {code && (
            <>
              <code className="mono-sm device-pairing-value">{code.code}</code>
              <button type="button" className="btn sm" onClick={() => void copy(code.code, 'code')}>
                {copied === 'code' ? '已复制 ✓' : '复制配对码'}
              </button>
            </>
          )}
        </div>
        {code && (
          <p className="dim small">有效到 {new Date(code.expires_at).toLocaleString()}。</p>
        )}
        {error && <div className="banner err">{error}</div>}
      </section>
    </div>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
