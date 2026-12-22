/**
 * MCP 目录项的展示辅助（桌面端与移动端共用）。
 *
 * 只放与界面无关的纯函数：同一条服务器在两端必须显示同一种状态，
 * 否则「待填参数」在桌面端看得见、手机上却看不见。
 */
import type { McpAuthMode, McpIdentityCredential, McpServer } from './types'

/**
 * 内置服务器还有必填参数没填（平台托管的不算），界面应显示「待填参数」。
 *
 * 「有值」的判定与表单一致：已保存的值只回掩码，留空提交表示保持原值。
 */
export function hasMissingBuiltinParams(server: McpServer): boolean {
  return (server.builtin_params ?? []).some(
    (param) =>
      param.required &&
      !param.managed &&
      !(server.env_preview[param.key] ?? param.masked),
  )
}

/** 认证模式的中文说法。 */
export function authModeLabel(mode: string | null | undefined): string {
  if (mode === 'shared') return '共享鉴权'
  if (mode === 'none') return '无鉴权'
  if (mode === 'identity') return '独立身份'
  return mode || '共享鉴权'
}

/** 把后端返回的认证模式收敛成三种已知取值（未知按共享处理）。 */
export function normalizeAuthMode(mode: string | null | undefined): McpAuthMode {
  return mode === 'none' || mode === 'identity' ? mode : 'shared'
}

/** 独立身份状态的统一中文文案（与后端 identity_state 一一对应）。 */
export function identityStateLabel(state: string | null | undefined): string {
  switch (state) {
    case 'endpoint_changed':
      return '端点已变更'
    case 'disabled':
      return '已停用'
    case 'needs_key':
      return '待换钥'
    case 'unverified':
      return '外部身份未核实'
    case 'ready':
      return '已就绪'
    default:
      return state || '未知状态'
  }
}

export function identityStatePill(state: string | null | undefined): '' | 'ok' | 'warn' | 'err' {
  switch (state) {
    case 'ready':
      return 'ok'
    case 'endpoint_changed':
      return 'err'
    case 'disabled':
    case 'needs_key':
    case 'unverified':
      return 'warn'
    default:
      return ''
  }
}

/** 凭据状态的中文说法（active / standby / retired）。 */
export function credentialStatusLabel(status: string | null | undefined): string {
  switch (status) {
    case 'active':
      return '当前生效'
    case 'standby':
      return '待用'
    case 'retired':
      return '已停用'
    default:
      return status || '未知状态'
  }
}

export function credentialStatusPill(status: string | null | undefined): '' | 'ok' | 'warn' | 'err' {
  if (status === 'active') return 'ok'
  if (status === 'standby') return 'warn'
  if (status === 'retired') return ''
  return ''
}

/** 凭据是否已过期（只做展示判断，不在前端改任何数据）。 */
export function isCredentialExpired(
  credential: McpIdentityCredential,
  now: number = Date.now(),
): boolean {
  if (!credential.expires_at) return false
  const value = new Date(credential.expires_at).getTime()
  return !Number.isNaN(value) && value <= now
}

/** 绑定策略的中文说法。 */
export function bindingPolicyLabel(policy: string | null | undefined): string {
  if (policy === 'exclusive') return '独占身份'
  if (policy === 'reusable') return '可复用'
  return policy || '可复用'
}

/** 一次核验里看到的项目可见性（只读展示）。 */
export function projectVisibilityLabel(visibility: string | null | undefined): string {
  if (visibility === 'agent_private') return '私有项目'
  if (visibility === 'workspace_shared') return '团队共享'
  return visibility || '未知可见性'
}

/** 一次核验里看到的项目权限（只读展示）。 */
export function projectAccessLabel(access: string | null | undefined): string {
  if (access === 'read') return '只读'
  if (access === 'write') return '可写'
  if (access === 'delete') return '可删除'
  return access || '未知权限'
}

/** 独立身份服务还没配置地址：详情页应先引导用户保存地址。 */
export function isIdentityUnconfigured(server: McpServer): boolean {
  return server.auth_mode === 'identity' && !(server.url ?? '').trim()
}

/** 服务地址的展示主机（换址确认时突出显示新主机）。 */
export function endpointHost(raw: string | null | undefined): string {
  const text = (raw ?? '').trim()
  if (!text) return '未配置'
  try {
    return new URL(text).host || text
  } catch {
    return text
  }
}

/** 地址比较用的轻量规范化：与后端一样忽略默认端口与单个末尾斜杠。 */
function normalizeUrlForCompare(raw: string | null | undefined): string {
  const text = (raw ?? '').trim()
  if (!text) return ''
  try {
    const parsed = new URL(text)
    // 与后端 normalize_endpoint 的规则对齐：scheme / 主机小写、去掉默认端口（URL 已处理）、
    // 去掉单个末尾斜杠（根路径归一成空）。
    const scheme = parsed.protocol.replace(/:$/, '').toLowerCase()
    let path = parsed.pathname || ''
    if (path.endsWith('/') && path !== '/') path = path.slice(0, -1)
    if (path === '/') path = ''
    return `${scheme}://${parsed.host}${path}`
  } catch {
    return text
  }
}

/** 独立身份服务的地址是否真的变了（只有真的变了才需要确认换址）。 */
export function identityUrlChanged(
  oldUrl: string | null | undefined,
  newUrl: string | null | undefined,
): boolean {
  return normalizeUrlForCompare(oldUrl) !== normalizeUrlForCompare(newUrl)
}

/**
 * 校验独立身份服务的地址：只允许 HTTP(S)，且 URL 里不能夹带秘密。
 *
 * 返回 null 表示通过，否则返回可直接展示的中文错误；最终仍由服务端规范化复核。
 */
export function validateIdentityUrl(raw: string): string | null {
  const text = raw.trim()
  if (!text) return '请填写服务器地址'
  if (/[\x00-\x1f\x7f]/.test(text)) return '服务器地址里含有控制字符，请重新复制'
  const schemeMatch = text.match(/^([a-zA-Z][a-zA-Z0-9+.-]*):\/\//)
  if (!schemeMatch) return '服务器地址必须以 http:// 或 https:// 开头'
  const scheme = schemeMatch[1].toLowerCase()
  if (scheme !== 'http' && scheme !== 'https') {
    return '服务器地址必须以 http:// 或 https:// 开头'
  }
  const authority = text.slice(schemeMatch[0].length).split(/[/?#]/, 1)[0] ?? ''
  if (authority.includes('@')) return '服务器地址里不能带用户名或口令'
  let parsed: URL
  try {
    parsed = new URL(text)
  } catch {
    return '服务器地址格式不正确，请填写完整地址'
  }
  if (parsed.username || parsed.password) return '服务器地址里不能带用户名或口令'
  if (parsed.search) return '服务器地址里不能带查询参数'
  if (parsed.hash) return '服务器地址里不能带 # 片段'
  const host = parsed.hostname.toLowerCase()
  if (!host) return '服务器地址缺少主机名'
  if (scheme === 'http' && !['localhost', '127.0.0.1', '::1', '[::1]'].includes(host)) {
    return '服务器地址必须使用 https（只有本机回环地址可以用 http）'
  }
  const path = (parsed.pathname || '').toLowerCase()
  if (
    path.includes('%2f') ||
    path.includes('%5c') ||
    /(^|\/)(\.|\.\.)(\/|$)/.test(path)
  ) {
    return '服务器地址的路径不合法'
  }
  return null
}

/** 把 `<input type="datetime-local">` 的本地时间转成带时区的 ISO（无效返回 null）。 */
export function localDateTimeToIso(value: string): string | null {
  const text = value.trim()
  if (!text) return null
  const date = new Date(text)
  if (Number.isNaN(date.getTime())) return null
  return date.toISOString()
}
