/**
 * 更新设置的共享校验与文案（网页端 / Electron 桌面端 / 移动端 PWA 共用）。
 *
 * 校验口径与后端 `validate_update_base_url` 保持一致：前端先拦一遍明显错误，
 * 后端仍会再校验一次并返回 422（最终以服务端为准）。
 */
import type { UpdateConfigSource } from './types'

/** 去掉首尾空白后是否为一个合法的主机名（IPv4 / IPv6 / 域名，允许 localhost）。 */
function isValidHostname(hostname: string): boolean {
  if (hostname.startsWith('[') && hostname.endsWith(']')) {
    // IPv6 字面量（URL 规范化后带方括号，如 [::1]）
    return /^\[[0-9a-f:.]+\]$/i.test(hostname)
  }
  if (/^\d+(\.\d+){3}$/.test(hostname)) {
    return hostname.split('.').every((part) => Number(part) <= 255)
  }
  if (hostname.length > 253) return false
  return hostname
    .split('.')
    .every(
      (label) =>
        label.length >= 1 &&
        label.length <= 63 &&
        /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/i.test(label),
    )
}

/**
 * 校验「备用高速更新源」地址。
 *
 * 规则与后端一致：
 * - 去首尾空白后为空串视为合法（清除自定义配置，回退默认 / 仅走 GitHub）；
 * - 必须为 `http://` 或 `https://`，且包含合法 hostname；
 * - 拒绝空白、换行、控制字符与非法协议（`javascript:` / `file:` / `ftp:` 等）；
 * - 禁止填 `api.github.com`。
 *
 * 通过返回 `null`；不通过返回可直接展示的中文错误提示。
 */
export function validateUpdateBaseUrlClient(raw: string): string | null {
  const value = raw.trim()
  if (value === '') return null
  if (/[\s\u0000-\u001f\u007f]/.test(value)) {
    return '更新源地址不能包含空格、换行或控制字符'
  }
  const lower = value.toLowerCase()
  if (!lower.startsWith('http://') && !lower.startsWith('https://')) {
    const scheme = /^([a-z][a-z0-9+.-]*):/i.exec(value)
    if (scheme) {
      return `仅支持 http:// 或 https:// 地址，不支持 ${scheme[1].toLowerCase()}: 协议`
    }
    return '更新源地址必须以 http:// 或 https:// 开头'
  }
  let parsed: URL
  try {
    parsed = new URL(value)
  } catch {
    return '更新源地址格式不正确，请填写完整的网址'
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return '仅支持 http:// 或 https:// 地址'
  }
  const hostname = parsed.hostname.toLowerCase()
  if (!hostname) return '更新源地址缺少主机名'
  if (!isValidHostname(hostname)) return '更新源地址的主机名不合法'
  if (hostname.replace(/\.$/, '') === 'api.github.com') {
    return '更新源地址不能填写 api.github.com，请填写静态更新源地址'
  }
  return null
}

/** 把配置来源枚举转成界面可读的中文说明。 */
export function formatUpdateSourceLabel(source: UpdateConfigSource): string {
  switch (source) {
    case 'settings':
      return '自定义设置'
    case 'env':
      return '环境变量'
    case 'builtin':
      return '官方默认'
    case 'none':
    default:
      return '未配置'
  }
}
