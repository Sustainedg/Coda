/**
 * 设备码登录卡片：授权链接 + 配对码，桌面端与移动端共用这一份。
 *
 * 登录进程通过 `provision.link` / `provision.code` 把短期凭据交给页面；这里只做展示与复制，
 * 不发请求、不拼接或改写链接 / 配对码。任务结束由父组件清空与隐藏。
 */
import { useEffect, useState } from 'react'
import { copyText } from '../lib/clipboard'

/** 前端兜底校验：只放行 `https:` 或本机回环 `http:`，拒绝 `javascript:` 等其它协议。 */
function _safeLink(raw: string | null | undefined): string | null {
  const link = (raw ?? '').trim()
  if (!link || link.length > 4096) return null
  for (let index = 0; index < link.length; index += 1) {
    const code = link.charCodeAt(index)
    if (code <= 0x20 || code === 0x7f) return null
  }
  let rest = ''
  if (link.startsWith('https://')) {
    rest = link.slice(8)
  } else if (link.startsWith('http://')) {
    rest = link.slice(7)
    const authPart = rest.split('/')[0].split('?')[0].split('#')[0]
    if (!authPart || authPart.includes('@')) return null
    const host = authPart.startsWith('[')
      ? authPart.slice(1).split(']')[0]
      : authPart.split(':')[0]
    if (!['127.0.0.1', 'localhost', '::1'].includes(host.toLowerCase())) return null
  } else {
    return null
  }
  const authPart = rest.split('/')[0].split('?')[0].split('#')[0]
  if (!authPart || authPart.includes('@')) return null
  return link
}

export function LoginDeviceCode({
  link,
  code,
}: {
  link?: string | null
  code?: string | null
}) {
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'failed'>('idle')
  const safeLink = _safeLink(link)
  const shownCode = (code ?? '').trim()

  useEffect(() => {
    if (copyState === 'idle') return
    const timer = window.setTimeout(() => setCopyState('idle'), 1600)
    return () => window.clearTimeout(timer)
  }, [copyState])

  const copy = async () => {
    if (!shownCode) return
    setCopyState((await copyText(shownCode)) ? 'copied' : 'failed')
  }

  if (!safeLink && !shownCode) return null

  return (
    <div className="login-device">
      <div className="banner info" style={{ whiteSpace: 'pre-line' }}>
        打开授权页面并输入配对码完成登录。配对码 15 分钟内有效；若页面提示应从自己发起的登录继续，请确认后操作。
      </div>
      {safeLink && (
        <div className="row" style={{ gap: 8 }}>
          <a
            className="btn sm primary"
            href={safeLink}
            target="_blank"
            rel="noreferrer noopener"
          >
            打开授权页面
          </a>
        </div>
      )}
      {shownCode && (
        <div className="row" style={{ gap: 8, alignItems: 'center' }}>
          <code className="login-device-code">{shownCode}</code>
          <button
            type="button"
            className="btn sm ghost"
            onClick={() => void copy()}
            aria-label="复制配对码"
          >
            {copyState === 'copied' ? '已复制' : copyState === 'failed' ? '复制失败' : '复制'}
          </button>
        </div>
      )}
    </div>
  )
}
