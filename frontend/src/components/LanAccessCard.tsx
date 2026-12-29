import { useCallback, useEffect, useState } from 'react'
import { desktopLan } from '../lib/desktop'
import type { DesktopLanInfo } from '../lib/types'

/**
 * 「允许局域网访问」开关 + 本机地址。
 *
 * 桌面后端默认只监听 127.0.0.1：别的机器连不上。要让远端 Coda 把对话派发到本机
 * 执行（远端 → 本机这条链路），本机得先能被连上。
 *
 * 开启后的暴露面由**后端**收窄（``app/lan_guard.py``）：只对局域网开放设备域的少量
 * 接口（配对 / 执行 / 探活）与外部 MCP 端点（``/api/mcp``，需 ``cmcp_`` 令牌），
 * 登录、对话、凭据与令牌管理（``/api/mcp-tokens``）这些接口一律 403 —— 所以「开着」
 * 并不等于「把整个平台暴露出去」。
 *
 * 改动要重启应用才生效（监听地址在 spawn 后端时定死）。
 */
export function LanAccessCard() {
  const bridge = desktopLan()
  const [info, setInfo] = useState<DesktopLanInfo | null>(null)
  const [busy, setBusy] = useState(false)
  const [copied, setCopied] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const load = useCallback(async () => {
    if (!bridge) return
    try {
      const result = await bridge.get()
      if ('error' in result) {
        setError(result.error)
        return
      }
      setInfo(result)
      setError(null)
    } catch (e) {
      setError(describe(e))
    }
  }, [bridge])

  useEffect(() => {
    void load()
  }, [load])

  // 没有壳桥 = 不是桌面端（网页 / Docker 部署本来就对外可达），这块不渲染。
  if (!bridge) return null

  const toggle = async () => {
    if (!info) return
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const result = await bridge.set(!info.enabled)
      if (result.error) {
        setError(result.error)
        return
      }
      // 监听地址变了要重启后端 → 壳会重启应用，这里提示一下。
      setNotice('正在重启应用以应用这个改动…')
    } catch (e) {
      setError(describe(e))
    } finally {
      setBusy(false)
    }
  }

  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(text)
    } catch {
      setCopied(null)
    }
  }

  return (
    <section className="card stack">
      <div>
        <h2 className="card-section-title">允许局域网访问</h2>
        <p className="dim small" style={{ marginTop: 6 }}>
          关着时本机只允许本机访问，局域网连不上。开着后远端 Coda 才能把对话派发到
          这台机器执行；此时本机在局域网里开放设备配对与执行接口（<code>/api/devices/*</code>）
          及外部 MCP 端点（<code>/api/mcp</code>，需 <code>cmcp_</code> 令牌），
          登录 / 对话 / 凭据 / 令牌管理（<code>/api/mcp-tokens</code>）等其余接口一律不对外。
        </p>
      </div>

      <div className="row wrap" style={{ gap: 8, alignItems: 'center' }}>
        <button
          type="button"
          className={info?.enabled ? 'btn' : 'btn primary'}
          onClick={() => void toggle()}
          disabled={busy || !info}
        >
          {info?.enabled ? '关闭局域网访问' : '允许局域网访问'}
        </button>
        <span className="dim small">
          {info?.enabled ? '已开启。' : '已关闭。'}改动需要重启应用生效。
        </span>
      </div>
      <p className="dim small">
        首次开启时系统防火墙可能询问是否放行，需要允许「专用网络」。
      </p>

      {error && <div className="banner err">{error}</div>}
      {notice && <div className="banner ok">{notice}</div>}

      {info?.enabled && (
        <div className="stack" style={{ gap: 6 }}>
          <span className="dim small">
            本机地址（填到远端的「配对新设备」，或拼接 /api/mcp 供局域网客户端调用外部 MCP）
          </span>
          {info.addresses.length === 0 ? (
            <span className="dim small">没有找到局域网地址（可能没连网或网卡被禁用）。</span>
          ) : (
            <div className="row wrap" style={{ gap: 8 }}>
              {info.addresses.map((item) => (
                <button key={item} type="button" className="btn sm" onClick={() => void copy(item)}>
                  {copied === item ? '已复制 ✓' : item}
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </section>
  )
}

function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}
