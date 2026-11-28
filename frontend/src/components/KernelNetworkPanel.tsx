import { useEffect, useState } from 'react'
import { useAuth } from './AuthGate'
import { api } from '../lib/api'
import type { KernelNetwork } from '../lib/types'

/**
 * 内核级网络设置：跟随全局 / 使用代理 / 直连。
 *
 * 两端共用这一份（桌面端与移动端的「内核」页都放它）：只影响这个内核的
 * 安装 / 更新 / 查询版本与运行时出口，全局代理在「设置 → 网络」维护。
 * 出口过滤（`CODA_EGRESS_MODE`）开启时仍以安全策略为准，这里的「直连」不会绕过它。
 */
export function KernelNetworkPanel({ typeId }: { typeId: string }) {
  const { isAdmin } = useAuth()
  const [network, setNetwork] = useState<KernelNetwork | null>(null)
  const [mode, setMode] = useState<KernelNetwork['mode']>('inherit')
  const [proxyUrl, setProxyUrl] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const next = await api.getKernelNetwork(typeId)
        if (cancelled) return
        setNetwork(next)
        setError(null)
      } catch (e) {
        if (!cancelled) {
          setNetwork(null)
          setError(describe(e))
        }
      }
    })()
    return () => {
      cancelled = true
    }
  }, [typeId])

  // 后端保存后回填一次，保证「保存 → 页面显示」与库里的值一致。
  useEffect(() => {
    setMode(network?.mode ?? 'inherit')
    setProxyUrl(network?.proxy_url ?? '')
  }, [network])

  const globalProxy = network?.global_proxy_url ?? null

  const save = async () => {
    setSaving(true)
    setError(null)
    try {
      const next = await api.setKernelNetwork(typeId, {
        mode,
        proxy_url: mode === 'proxy' ? proxyUrl.trim() || null : null,
      })
      setNetwork(next)
    } catch (e) {
      setError(describe(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="card stack">
      <p className="dim small" style={{ margin: 0 }}>
        只影响这个内核的安装 / 更新 / 查询版本与运行时出口。「跟随全局」= 安装命令沿用
        「设置 → 网络」的代理，运行不做额外干预；「使用代理」= 两者都走这里（留空回落到全局）；
        「直连」= 清除代理变量。出口过滤开启时仍以安全策略为准。
      </p>
      {error && <div className="banner err">{error}</div>}
      <div className="row wrap" style={{ gap: 8, alignItems: 'flex-end' }}>
        <div className="field" style={{ minWidth: 180 }}>
          <label className="field-label">出口模式</label>
          <select
            className="select"
            value={mode}
            onChange={(e) => setMode(e.target.value as KernelNetwork['mode'])}
            disabled={!isAdmin || saving}
          >
            <option value="inherit">跟随全局设置</option>
            <option value="proxy">使用代理</option>
            <option value="direct">直连（不使用代理）</option>
          </select>
        </div>
        {mode === 'proxy' && (
          <div className="field" style={{ flex: 1, minWidth: 240 }}>
            <label className="field-label">代理地址</label>
            <input
              className="input mono"
              value={proxyUrl}
              onChange={(e) => setProxyUrl(e.target.value)}
              disabled={!isAdmin || saving}
              placeholder={globalProxy ?? 'http://127.0.0.1:7890'}
            />
            <span className="field-help">
              留空则使用全局代理
              {globalProxy ? `（${globalProxy}）` : '（当前未配置）'}。
            </span>
          </div>
        )}
        {isAdmin && (
          <button className="btn sm primary" onClick={() => void save()} disabled={saving}>
            {saving ? '保存中…' : '保存'}
          </button>
        )}
      </div>
      <p className="dim small" style={{ margin: 0 }}>
        全局代理：{globalProxy ?? '未配置'}
      </p>
    </div>
  )
}

function describe(error: unknown): string {
  if (error instanceof Error) return error.message
  return String(error)
}
