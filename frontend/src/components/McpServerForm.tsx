import { useMemo, useState } from 'react'
import { DynamicForm } from './DynamicForm'
import { api, ApiError } from '../lib/api'
import {
  authModeLabel,
  endpointHost,
  identityUrlChanged,
  normalizeAuthMode,
  validateIdentityUrl,
} from '../lib/mcp'
import type {
  ConfigField,
  McpAuthMode,
  McpServer,
  McpServerDetail,
  McpServerPayload,
} from '../lib/types'

/**
 * 编辑器里那一组「高级」字段：启动参数 / 环境变量 / 请求头。
 *
 * env / headers 的值不下发到浏览器（接口只回键名 + 掩码），所以把**掩码当占位符**填进
 * 每一行的「值」框：编辑时才分得清「这里空着」还是「已经填好，留空＝保持原值」。
 */
function advancedFields(server: McpServerDetail | null): ConfigField[] {
  return [
    {
      key: 'args',
      label: '启动参数',
      type: 'string_list',
      required: false,
      default: null,
      placeholder: '每行一个参数，例如 -y',
      help: 'stdio：传给启动命令的参数。',
      advanced: false,
      options: null,
    },
    {
      key: 'env',
      label: '环境变量',
      type: 'keyvalue',
      required: false,
      default: null,
      placeholder: null,
      help: 'stdio：启动这个服务器时注入的环境变量（值加密保存，只回掩码）。'
        + '编辑时留空＝保持原值（灰字就是已保存值的掩码），删掉整行＝删除该变量。',
      advanced: false,
      options: null,
      entryPlaceholders: server?.env_preview ?? null,
    },
    {
      key: 'headers',
      label: '请求头',
      type: 'keyvalue',
      required: false,
      default: null,
      placeholder: null,
      help: 'http / sse：请求时带的头（例如 Authorization）。同样只回掩码，'
        + '灰字即已保存值；留空＝保持原值，删掉整行＝删除。',
      advanced: false,
      options: null,
      entryPlaceholders: server?.header_preview ?? null,
    },
  ]
}

/**
 * 「表单 / JSON」双视图共用的表单状态：两个视图改的是同一份数据，
 * 切换时互相同步，保存时只有一条提交路径（「留空＝保持原值」的语义不会长出两份）。
 */
interface FormState {
  name: string
  slug: string
  description: string
  authMode: McpAuthMode
  transport: string
  command: string
  url: string
  args: string[]
  env: Record<string, string>
  headers: Record<string, string>
  enabled: boolean
}

/** 从服务器记录（或空默认）初始化表单状态。已有密钥只回键名，值以空串占位＝保持原值。 */
function initialState(server: McpServerDetail | null): FormState {
  const authMode = normalizeAuthMode(server?.auth_mode)
  return {
    name: server?.name ?? '',
    slug: server?.slug ?? '',
    description: server?.description ?? '',
    authMode,
    transport: authMode === 'identity' ? 'http' : server?.transport ?? 'stdio',
    command: authMode === 'identity' ? '' : server?.command ?? '',
    url: server?.url ?? '',
    args: authMode === 'identity' ? [] : (server?.args as string[] | null) ?? [],
    env:
      authMode === 'identity'
        ? {}
        : Object.fromEntries((server?.env_keys ?? []).map((key) => [key, ''])),
    headers:
      authMode === 'identity'
        ? {}
        : Object.fromEntries((server?.header_keys ?? []).map((key) => [key, ''])),
    enabled: server?.enabled ?? true,
  }
}

/**
 * 表单状态 → 提交载荷（空串归一成 null / 删除）。
 *
 * 内置服务器（``builtin``）只提交允许修改的字段：连接方式、认证方式与标识由平台维护，
 * 不能靠请求把它们替换掉；``endpointEditable`` 才允许带地址（Memora）。
 */
function toPayload(
  state: FormState,
  options?: {
    builtin?: boolean
    endpointEditable?: boolean
    allowedEnvKeys?: Set<string>
  },
): McpServerPayload {
  if (options?.builtin) {
    const payload: McpServerPayload = {
      name: state.name.trim(),
      description: state.description.trim() || null,
      enabled: state.enabled,
    }
    if (state.authMode === 'identity') {
      if (options.endpointEditable) payload.url = state.url.trim() || null
    } else {
      // 内置项只提交声明过的参数键（旧数据里可能残留未声明的环境变量）。
      const env = state.env ?? {}
      payload.env = options.allowedEnvKeys
        ? Object.fromEntries(
            Object.entries(env).filter(([key]) => options.allowedEnvKeys?.has(key)),
          )
        : env
    }
    return payload
  }
  const common = {
    name: state.name.trim(),
    slug: state.slug.trim() || null,
    description: state.description.trim() || null,
    enabled: state.enabled,
    auth_mode: state.authMode,
  }
  if (state.authMode === 'identity') {
    // 独立身份服务只留地址：服务行本身不携带 env / headers / 命令 / 参数。
    return {
      ...common,
      transport: 'http',
      command: null,
      url: state.url.trim() || null,
      args: [],
      env: {},
      headers: {},
    }
  }
  if (state.authMode === 'none') {
    // 无鉴权服务不配置任何鉴权材料。
    return {
      ...common,
      transport: state.transport,
      command: state.transport === 'stdio' ? state.command.trim() || null : null,
      url: state.transport === 'stdio' ? null : state.url.trim() || null,
      args: state.args ?? [],
      env: {},
      headers: {},
    }
  }
  return {
    ...common,
    transport: state.transport,
    command: state.transport === 'stdio' ? state.command.trim() || null : null,
    url: state.transport === 'stdio' ? null : state.url.trim() || null,
    args: state.args ?? [],
    env: state.env ?? {},
    headers: state.headers ?? {},
  }
}

/**
 * 内置服务器的平台维护字段校验：表单里它们是只读的，但 JSON 视图仍可编辑。
 * 这里明确报错，避免「用户改了字段却保存成功、改动被静默丢弃」。
 */
function builtinEditError(
  state: FormState,
  baseline: McpServerDetail,
  builtinKeys: Set<string>,
): string | null {
  if (state.slug.trim() !== (baseline.slug ?? '').trim()) {
    return '内置服务器的标识由平台维护，不能修改；请把它改回原值。'
  }
  if (state.transport !== baseline.transport) {
    return '内置服务器的传输方式由平台维护，不能修改；请把它改回原值。'
  }
  if (state.command.trim() !== (baseline.command ?? '').trim()) {
    return '内置服务器的启动命令由平台维护，不能修改；请把它改回原值。'
  }
  const baselineArgs = (baseline.args ?? []).map((item) => String(item))
  if (
    state.args.length !== baselineArgs.length ||
    state.args.some((item, index) => String(item) !== baselineArgs[index])
  ) {
    return '内置服务器的启动参数由平台维护，不能修改；请把它们改回原值。'
  }
  if (Object.keys(state.headers ?? {}).length > 0) {
    return '内置服务器不接受自定义请求头；请删除请求头里的内容。'
  }
  if (
    !baseline.endpoint_editable &&
    state.url.trim() !== (baseline.url ?? '').trim()
  ) {
    return '内置服务器的服务器地址由平台维护，不能修改。'
  }
  if (state.authMode !== 'identity') {
    const extra = Object.keys(state.env ?? {}).filter((key) => !builtinKeys.has(key))
    if (extra.length) {
      return `内置服务器只能填写声明的参数，不能自定义环境变量：${extra.join('、')}`
    }
  }
  return null
}

/** 表单状态 → JSON 视图里编辑的那份文本（字段齐全、顺序固定，密钥值留空＝保持原值）。 */
function toJsonText(state: FormState): string {
  const identity = state.authMode === 'identity'
  const none = state.authMode === 'none'
  const payload: Record<string, unknown> = {
    name: state.name || '',
    slug: state.slug || '',
    description: state.description || '',
    auth_mode: state.authMode,
    transport: identity ? 'http' : state.transport,
    ...(state.transport === 'stdio'
      ? { command: state.command || '', args: state.args ?? [] }
      : { url: state.url || '' }),
    enabled: state.enabled,
  }
  // 无鉴权 / 独立身份不提供 env 与 headers：JSON 视图里也不出现这两个键。
  if (!none && !identity) {
    payload.env = state.env ?? {}
    payload.headers = state.headers ?? {}
  }
  return JSON.stringify(payload, null, 2)
}

/** JSON 文本 → 表单状态；解析或结构不合法时抛中文错误（消息直接展示给用户）。 */
function fromJsonText(text: string): FormState {
  let parsed: unknown
  try {
    parsed = JSON.parse(text)
  } catch (e) {
    throw new Error(`JSON 语法不对：${e instanceof Error ? e.message : String(e)}`)
  }
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new Error('JSON 的顶层必须是一个对象 { … }')
  }
  const row = parsed as Record<string, unknown>
  const asString = (value: unknown): string => (typeof value === 'string' ? value : '')
  const asPairs = (value: unknown): Record<string, string> => {
    if (value === undefined || value === null) return {}
    if (typeof value !== 'object' || Array.isArray(value)) {
      throw new Error('「环境变量 / 请求头」必须是「"名字": "值"」的对象')
    }
    const pairs: Record<string, string> = {}
    for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
      if (item === null || item === undefined) continue
      if (typeof item !== 'string' && typeof item !== 'number' && typeof item !== 'boolean') {
        throw new Error(`环境变量 / 请求头的「${key}」值必须是字符串`)
      }
      pairs[key] = String(item)
    }
    return pairs
  }
  const asList = (value: unknown): string[] => {
    if (value === undefined || value === null) return []
    if (typeof value === 'string') return value.split('\n').map((part) => part.trim()).filter(Boolean)
    if (!Array.isArray(value)) throw new Error('「启动参数 args」必须是字符串数组 ["…", "…"]')
    return value.map((item) => String(item))
  }
  const rawMode = row.auth_mode
  const authMode = rawMode === undefined || rawMode === null || rawMode === ''
    ? 'shared'
    : String(rawMode)
  if (!['shared', 'none', 'identity'].includes(authMode)) {
    throw new Error(`auth_mode 只能是 shared / none / identity，收到「${authMode}」`)
  }
  const rawTransport = asString(row.transport) || (authMode === 'identity' ? 'http' : 'stdio')
  const transport = authMode === 'identity' ? 'http' : rawTransport
  if (!['stdio', 'http', 'sse'].includes(transport)) {
    throw new Error(`transport 只能是 stdio / http / sse，收到「${transport}」`)
  }
  const env = asPairs(row.env)
  const headers = asPairs(row.headers)
  const command = asString(row.command)
  const args = asList(row.args)
  if (authMode === 'identity') {
    if (Object.keys(env).length || Object.keys(headers).length) {
      throw new Error('独立身份服务不接受环境变量或请求头；凭据请按身份单独录入')
    }
    if (command || args.length) {
      throw new Error('独立身份服务不接受启动命令或启动参数')
    }
  }
  if (authMode === 'none' && (Object.keys(env).length || Object.keys(headers).length)) {
    throw new Error('无鉴权服务不能配置环境变量或请求头')
  }
  return {
    name: asString(row.name).trim(),
    slug: asString(row.slug).trim(),
    description: asString(row.description).trim(),
    authMode: authMode as McpAuthMode,
    transport,
    command: authMode === 'identity' ? '' : command,
    url: asString(row.url),
    args: authMode === 'identity' ? [] : args,
    env: authMode === 'identity' || authMode === 'none' ? {} : env,
    headers: authMode === 'identity' || authMode === 'none' ? {} : headers,
    enabled: row.enabled === undefined ? true : Boolean(row.enabled),
  }
}

/**
 * JSON 视图的初始文本：编辑时回显当前配置；新建时给一份**带中文说明的完整示例**
 * （平台自带的「系统管理」服务器：分配给某个智能体后，就能在对话里让它管理
 * 平台的智能体 / 协作组 / 技能 / MCP；令牌在「设置 → 账号」生成）。
 */
function initialJsonText(state: FormState, server: McpServerDetail | null): string {
  if (server) return toJsonText(state)
  return JSON.stringify(
    {
      _说明: [
        '把下面这些字段改成你的服务器信息，多余的键会被忽略；',
        'auth_mode 可选 shared（共享鉴权）/ none（无鉴权）/ identity（独立身份，只允许 HTTP 且不配置 env / headers）；',
        'transport 是 stdio（本地进程）时填 command + args + env，是 http / sse 时填 url + headers；',
        'env / headers 的值会加密保存，编辑已有服务器时值留空＝保持原值、删掉整行＝删除；',
        '「系统管理」服务器把平台的智能体 / 协作组 / 技能 / MCP 管理接口包成对话工具；',
        '个人访问令牌在「设置 → 账号」生成；CODA_MODE 填 ro 可限制为只读。',
      ].join('\n'),
      name: '系统管理',
      slug: '',
      description:
        '让智能体在对话里管理本平台：查看 / 创建 / 编辑智能体与协作组，增删技能与 MCP 服务器',
      auth_mode: 'shared',
      transport: 'stdio',
      command: 'python3',
      args: ['/path/to/scripts/mcp/coda_admin_mcp_server.py'],
      env: {
        CODA_BASE_URL: 'http://127.0.0.1:8010（平台地址，带不带 /api 都可以）',
        CODA_TOKEN: 'pat_…（个人访问令牌，在「设置 → 账号」生成）',
        CODA_MODE: 'ro（只读，推荐）/ rw（可读写），可不填（默认 ro）',
      },
      headers: {},
      enabled: true,
    },
    null,
    2,
  )
}

/**
 * MCP 服务器的编辑表单（两端共用）。
 *
 * 只负责「填 + 存」，弹层外壳交给两端各自实现（桌面端 `Modal`、移动端 `MobileSheet`）：
 * 「留空＝保持原值」这类语义必须只有一份，否则两端很容易长出不一样的实现。
 * 「表单 / JSON」是同一份数据的两个视图：JSON 里「应用到表单」后仍走同一条提交路径。
 *
 * 认证模式：新建时可选「共享鉴权 / 无鉴权 / 独立身份」；已保存的服务模式锁定，
 * 独立身份只保留地址，不提供 JSON、env、headers、命令与启动参数编辑。
 */
export function McpServerForm({
  server,
  onSaved,
  onCancel,
}: {
  server: McpServerDetail | null
  onSaved: (row: McpServer) => void
  onCancel: () => void
}) {
  // 服务端的最新基线：409 刷新后更新端点版本与受影响智能体，但不自动重放请求。
  const [baseline, setBaseline] = useState<McpServerDetail | null>(server)
  const [view, setView] = useState<'form' | 'json'>('form')
  const [state, setState] = useState<FormState>(() => initialState(server))
  const [jsonText, setJsonText] = useState<string>(() => initialJsonText(state, server))
  const [jsonError, setJsonError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [modeNotice, setModeNotice] = useState<string | null>(null)
  const [confirmingEndpoint, setConfirmingEndpoint] = useState(false)

  const isIdentity = state.authMode === 'identity'
  const modeLocked = baseline !== null
  const isBuiltin = Boolean(baseline?.builtin_key)
  const affectedAgents = baseline?.agents ?? []

  /** 高级字段（启动参数 / 环境变量 / 请求头）；已有服务器要用它的掩码当占位提示。
   *  内置服务器的连接方式（启动命令 / 参数）由平台维护：这里不渲染「启动参数」，
   *  免得界面能改、保存时却被服务端以 403 拒绝。
   *  独立身份关闭全部高级字段；无鉴权不提供环境变量与请求头。 */
  const fields = useMemo(() => {
    if (isIdentity) return []
    return advancedFields(baseline).filter((field) => {
      // 内置项的参数单独成组（或没有参数）：启动参数 / 环境变量 / 请求头都不走自由编辑。
      if (
        baseline?.builtin_key &&
        (field.key === 'args' || field.key === 'env' || field.key === 'headers')
      ) {
        return false
      }
      if (state.authMode === 'none' && (field.key === 'env' || field.key === 'headers')) {
        return false
      }
      return true
    })
  }, [baseline, isIdentity, state.authMode])

  /** 内置服务器：参数单独成组，不和「环境变量」键值编辑器重复展示。 */
  const builtinParams = useMemo(() => baseline?.builtin_params ?? [], [baseline])
  const builtinKeys = useMemo(
    () => new Set(builtinParams.map((param) => param.key)),
    [builtinParams],
  )
  const extraEnv = useMemo(
    () => Object.fromEntries(Object.entries(state.env).filter(([key]) => !builtinKeys.has(key))),
    [state.env, builtinKeys],
  )

  /** 切换认证模式（仅新建时）：明确提示并清掉不兼容字段，不把请求头搬进身份。 */
  const changeAuthMode = (next: McpAuthMode) => {
    if (modeLocked || next === state.authMode) return
    const cleared: string[] = []
    let nextState: FormState = { ...state, authMode: next }
    if (next === 'identity') {
      if (state.command.trim()) cleared.push('启动命令')
      if (state.args.length) cleared.push('启动参数')
      if (Object.keys(state.env).length) cleared.push('环境变量')
      if (Object.keys(state.headers).length) cleared.push('请求头')
      nextState = {
        ...nextState,
        transport: 'http',
        command: '',
        args: [],
        env: {},
        headers: {},
      }
    } else if (next === 'none') {
      if (Object.keys(state.env).length) cleared.push('环境变量')
      if (Object.keys(state.headers).length) cleared.push('请求头')
      nextState = { ...nextState, env: {}, headers: {} }
    }
    setState(nextState)
    setJsonText(toJsonText(nextState))
    setJsonError(null)
    setError(null)
    setConfirmingEndpoint(false)
    setModeNotice(
      cleared.length
        ? `已切换为「${authModeLabel(next)}」，并清空不兼容的 ${cleared.join('、')}；之前填写的请求头不会自动搬进身份凭据。`
        : `已切换为「${authModeLabel(next)}」。`,
    )
  }

  /** JSON → 表单（切换或保存前调用）；不通过时回 null 并把原因展示出来。 */
  const syncFromJson = (): FormState | null => {
    try {
      const next = fromJsonText(jsonText)
      if (baseline && next.authMode !== normalizeAuthMode(baseline.auth_mode)) {
        const message = '已保存的服务不能切换认证方式；请新建一个服务并重新绑定'
        setJsonError(message)
        return null
      }
      setJsonError(null)
      setState(next)
      return next
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e)
      setJsonError(message)
      return null
    }
  }

  /** 切到 JSON 视图前，把表单里最新的值导出过去（编辑过程中来回切换不丢数据）。 */
  const switchView = (target: 'form' | 'json') => {
    if (isIdentity || target === view) return
    if (target === 'json') {
      setJsonText(toJsonText(state))
      setJsonError(null)
    } else {
      if (!syncFromJson()) return
    }
    setView(target)
  }

  const save = async () => {
    const current = view === 'json' && !isIdentity ? syncFromJson() : state
    if (!current) return
    if (!current.name.trim()) return setError('请填写名称')
    if (baseline && current.authMode !== normalizeAuthMode(baseline.auth_mode)) {
      return setError('已保存的服务不能切换认证方式；请新建一个服务并重新绑定')
    }
    if (baseline?.builtin_key) {
      const builtinError = builtinEditError(current, baseline, builtinKeys)
      if (builtinError) return setError(builtinError)
    }
    if (current.authMode === 'identity') {
      const urlError = validateIdentityUrl(current.url)
      if (urlError) return setError(urlError)
    }
    // 内置服务器的必填参数：已经存过值（有掩码）时留空＝保持原值，不算缺。
    const missing = builtinParams.filter(
      (param) =>
        param.required &&
        !param.managed &&
        !(current.env[param.key] ?? '').trim() &&
        !param.masked,
    )
    if (current.authMode === 'shared' && missing.length) {
      return setError(`请填写${missing.map((param) => `「${param.label}」`).join('、')}`)
    }
    const urlChanged =
      Boolean(baseline) &&
      Boolean((baseline?.url ?? '').trim()) &&
      current.authMode === 'identity' &&
      identityUrlChanged(baseline?.url, current.url)
    const hasExistingUrl = Boolean((baseline?.url ?? '').trim())
    // 用户把地址改回原值（或只改了别的字段）：撤销上一次的换址确认，回到普通保存。
    if (!urlChanged && confirmingEndpoint) setConfirmingEndpoint(false)
    // 换址是破坏性操作：先展示新主机、受影响智能体与恢复方式，用户确认后才提交。
    if (urlChanged && !confirmingEndpoint) {
      setConfirmingEndpoint(true)
      setError(null)
      return
    }
    setSaving(true)
    setError(null)
    try {
      const payload = toPayload(current, {
        builtin: isBuiltin,
        endpointEditable: Boolean(baseline?.endpoint_editable),
        allowedEnvKeys: isBuiltin ? builtinKeys : undefined,
      })
      if (baseline && current.authMode === 'identity') {
        if (urlChanged) {
          payload.expected_endpoint_revision = baseline.endpoint_revision
          payload.confirm_endpoint_change = true
        } else if (hasExistingUrl) {
          // 规范化后等价的地址（例如只是末尾斜杠不同）不提交 url，
          // 避免后端按原始字符串判定成换址而反复 409。
          // 首次配置（还没有旧地址）必须提交 url，不能删掉。
          delete payload.url
        }
      }
      const saved = baseline
        ? await api.updateMcpServer(baseline.id, payload)
        : await api.createMcpServer(payload)
      setConfirmingEndpoint(false)
      onSaved(saved)
    } catch (e) {
      const status = e instanceof ApiError ? e.status : null
      if (status === 409 && baseline) {
        // 409 只刷新服务端基线并要求重新确认，绝不自动重放提交。
        try {
          const fresh = await api.getMcpServer(baseline.id)
          setBaseline(fresh)
          setConfirmingEndpoint(false)
          setError(`${describe(e)} · 已刷新服务信息，请重新确认后再提交`)
        } catch (refreshError) {
          setError(`${describe(e)} · 刷新服务信息失败：${describe(refreshError)}`)
        }
      } else {
        setError(describe(e))
      }
    } finally {
      setSaving(false)
    }
  }

  const transportField = useMemo(
    () =>
      state.transport === 'stdio' ? (
        <div className="field">
          <label className="field-label" htmlFor="mcp-form-command">
            启动命令
          </label>
          <input
            id="mcp-form-command"
            className="input mono"
            value={state.command}
            placeholder="例如 npx"
            onChange={(e) => setState({ ...state, command: e.target.value })}
          />
        </div>
      ) : (
        <div className="field">
          <label className="field-label" htmlFor="mcp-form-url">
            服务器地址
          </label>
          <input
            id="mcp-form-url"
            className="input mono"
            value={state.url}
            placeholder="https://…"
            onChange={(e) => {
              setState({ ...state, url: e.target.value })
              setConfirmingEndpoint(false)
            }}
          />
        </div>
      ),
    [state],
  )

  /** 地址输入框：独立身份与「允许换址的内置 HTTP 服务」共用一份（同一时刻只渲染一个，id 不重复）。 */
  const urlField = (
    <div className="field span-2">
      <label className="field-label" htmlFor="mcp-form-url">
        服务器地址
      </label>
      <input
        id="mcp-form-url"
        className="input mono"
        value={state.url}
        placeholder="https://…"
        disabled={isBuiltin && !baseline?.endpoint_editable}
        aria-describedby="mcp-form-url-help"
        onChange={(e) => {
          setState({ ...state, url: e.target.value })
          setConfirmingEndpoint(false)
          setError(null)
        }}
      />
      <span className="field-help" id="mcp-form-url-help">
        {isBuiltin && !baseline?.endpoint_editable
          ? '这个内置服务的地址由平台维护，不能修改。'
          : (baseline?.endpoint_hint
              || '完整 MCP 地址，只允许 HTTP(S)；不要带用户名、口令、查询参数或片段。')
            + (baseline && baseline.endpoint_editable && (baseline.url ?? '').trim()
              ? ' 更换地址会让旧验证全部失效，保存前会再次确认。'
              : '')}
      </span>
    </div>
  )

  return (
    <form
      className="stack"
      onSubmit={(event) => {
        event.preventDefault()
        void save()
      }}
    >
      {error && <div className="banner err">{error}</div>}
      {modeNotice && <div className="banner info">{modeNotice}</div>}

      {!isIdentity && (
        <div className="tabs" style={{ alignSelf: 'flex-start' }}>
          <button
            type="button"
            className={`tab${view === 'form' ? ' active' : ''}`}
            onClick={() => switchView('form')}
          >
            表单
          </button>
          <button
            type="button"
            className={`tab${view === 'json' ? ' active' : ''}`}
            onClick={() => switchView('json')}
          >
            JSON
          </button>
        </div>
      )}

      {view === 'form' || isIdentity ? (
        <>
          <div className="form-grid">
            <div className="field">
              <label className="field-label" htmlFor="mcp-form-name">
                名称
              </label>
              <input
                id="mcp-form-name"
                className="input"
                value={state.name}
                onChange={(e) => setState({ ...state, name: e.target.value })}
              />
            </div>
            <div className="field">
              <label className="field-label" htmlFor="mcp-form-slug">
                标识
              </label>
              <input
                id="mcp-form-slug"
                className="input mono"
                value={state.slug}
                placeholder={isBuiltin ? '由平台维护' : '写进内核配置的键名，留空按名称生成'}
                disabled={isBuiltin}
                onChange={(e) => setState({ ...state, slug: e.target.value })}
              />
              <span className="field-help">
                {isBuiltin
                  ? '内置服务器的标识由平台维护，修改名称不会改变它。'
                  : '同一个智能体挂载的两个服务器不能重名（重名会互相覆盖）。'}
              </span>
            </div>
            <div className="field span-2">
              <label className="field-label" htmlFor="mcp-form-description">
                说明
              </label>
              <input
                id="mcp-form-description"
                className="input"
                value={state.description}
                onChange={(e) => setState({ ...state, description: e.target.value })}
              />
            </div>

            {modeLocked ? (
              <div className="field span-2">
                <span className="field-label">认证方式</span>
                <div className="row wrap" style={{ gap: 8 }}>
                  <span className="pill brand">{authModeLabel(state.authMode)}</span>
                  <span className="field-help">
                    已保存的服务不能切换认证方式；需要更换请新建服务并重新绑定。
                  </span>
                </div>
              </div>
            ) : (
              <div className="field span-2">
                <label className="field-label" htmlFor="mcp-form-auth-mode">
                  认证方式
                </label>
                <select
                  id="mcp-form-auth-mode"
                  className="select"
                  value={state.authMode}
                  onChange={(e) => changeAuthMode(normalizeAuthMode(e.target.value))}
                >
                  <option value="shared">共享鉴权（在服务里配置 env / headers）</option>
                  <option value="none">无鉴权（不配置任何鉴权材料）</option>
                  <option value="identity">独立身份（只留 HTTP 地址，凭据按身份录入）</option>
                </select>
                <span className="field-help">
                  {state.authMode === 'shared'
                    ? '沿用原有方式：启动命令、环境变量、请求头都写在这个服务里。'
                    : state.authMode === 'none'
                      ? '不配置任何鉴权材料，因此不提供环境变量与请求头。'
                      : '服务本身只保留 HTTP 地址；每个智能体可绑定一个独立身份，切换模式会清空不兼容字段，且不会把请求头搬进身份。'}
                </span>
              </div>
            )}

            {isBuiltin ? (
              <>
                <div className="field span-2">
                  <span className="field-help">
                    {builtinParams.length > 0
                      ? '内置服务器：连接方式（传输方式 / 启动命令 / 启动参数）由平台维护，名称、说明与下面的参数可以修改。'
                      : '内置服务器：连接方式与认证方式由平台维护；这里只需要填写地址并决定是否启用。'}
                  </span>
                </div>
                {state.transport !== 'stdio' && urlField}
              </>
            ) : isIdentity ? (
              <>
                <div className="field span-2">
                  <span className="field-help">
                    独立身份只支持 HTTP 传输；服务行不保存环境变量、请求头、启动命令或启动参数。
                  </span>
                </div>
                {urlField}
              </>
            ) : (
              <>
                <div className="field">
                  <label className="field-label" htmlFor="mcp-form-transport">
                    传输方式
                  </label>
                  <select
                    id="mcp-form-transport"
                    className="select"
                    value={state.transport}
                    onChange={(e) => setState({ ...state, transport: e.target.value })}
                  >
                    <option value="stdio">本地进程（stdio）</option>
                    <option value="http">HTTP</option>
                    <option value="sse">SSE</option>
                  </select>
                </div>
                {transportField}
              </>
            )}

            <div className="field span-2">
              <label className="field-label" htmlFor="mcp-form-enabled">
                启用
              </label>
              <label className="switch">
                <input
                  id="mcp-form-enabled"
                  type="checkbox"
                  checked={state.enabled}
                  onChange={(e) => setState({ ...state, enabled: e.target.checked })}
                />
                <span>{state.enabled ? '启用（分配它的智能体可以加载）' : '停用（保留配置但不加载）'}</span>
              </label>
            </div>
          </div>

          {!isIdentity && builtinParams.length > 0 && (
            <div className="form-grid">
              {builtinParams.map((param) =>
                param.managed ? (
                  <div className="field" key={param.key}>
                    <label className="field-label" htmlFor={`mcp-form-param-${param.key}`}>
                      {param.label}
                      <span className="pill">平台托管</span>
                    </label>
                    <input
                      id={`mcp-form-param-${param.key}`}
                      className="input mono"
                      value={param.masked ?? '由平台自动填写'}
                      readOnly
                      disabled
                    />
                    {param.help && <span className="field-help">{param.help}</span>}
                  </div>
                ) : (
                  <div className="field" key={param.key}>
                    <label className="field-label" htmlFor={`mcp-form-param-${param.key}`}>
                      {param.label}
                      {param.required && <span className="pill err">必填</span>}
                    </label>
                    <input
                      id={`mcp-form-param-${param.key}`}
                      className="input mono"
                      type={param.secret ? 'password' : 'text'}
                      value={state.env[param.key] ?? ''}
                      placeholder={param.masked ?? param.placeholder}
                      onChange={(e) =>
                        setState({ ...state, env: { ...state.env, [param.key]: e.target.value } })
                      }
                    />
                    {param.help && <span className="field-help">{param.help}</span>}
                  </div>
                ),
              )}
            </div>
          )}

          {!isIdentity && fields.length > 0 && (
            <DynamicForm
              fields={fields}
              value={{ args: state.args, env: extraEnv, headers: state.headers }}
              onChange={(next) => {
                const nextEnv = (next.env as Record<string, string>) ?? {}
                const kept = Object.fromEntries(
                  Object.entries(state.env).filter(([key]) => builtinKeys.has(key)),
                )
                setState({
                  ...state,
                  args: (next.args as string[]) ?? [],
                  env: { ...kept, ...nextEnv },
                  headers: (next.headers as Record<string, string>) ?? {},
                })
              }}
            />
          )}

          {confirmingEndpoint && baseline && (
            <div className="banner warn mcp-endpoint-confirm" role="alert">
              <strong>确认更换服务器地址</strong>
              <div className="mcp-endpoint-change">
                <span>
                  旧地址：<span className="mono-sm">{baseline.url || '未配置'}</span>
                </span>
                <span>
                  新地址：<span className="mono-sm">{state.url.trim() || '未配置'}</span>
                </span>
                <span>
                  新主机：<span className="mono-sm">{endpointHost(state.url)}</span>
                </span>
              </div>
              <div>
                受影响的本人智能体：
                {affectedAgents.length
                  ? affectedAgents.map((agent) => agent.name).join('、')
                  : '暂无'}
              </div>
              <ul className="mcp-endpoint-notes">
                <li>换址后旧地址上的验证结果全部失效：相关身份会显示「端点已变更」，旧凭据不能用于新地址。</li>
                <li>恢复方式：先在智能体页解除受影响智能体的旧绑定，再用新地址新建身份并重新录入凭据；旧身份解除占用后可删除。</li>
                <li>平台不会到旧服务撤销令牌；远端撤销请在原服务另行操作。</li>
              </ul>
              <div className="row" style={{ gap: 8 }}>
                <button
                  className="btn sm primary"
                  type="submit"
                  disabled={saving}
                >
                  {saving ? '保存中…' : '确认换址并保存'}
                </button>
                <button
                  type="button"
                  className="btn sm ghost"
                  onClick={() => setConfirmingEndpoint(false)}
                  disabled={saving}
                >
                  返回修改
                </button>
              </div>
            </div>
          )}
        </>
      ) : (
        <div className="field">
          <label className="field-label" htmlFor="mcp-form-json">
            服务器配置（JSON）
            {baseline && (
              <span className="field-help" style={{ display: 'block' }}>
                已有的密钥只回键名：值留空＝保持原值，删掉整行＝删除。
                {isBuiltin && ' 内置服务器的传输方式 / 启动命令 / 启动参数 / 请求头由平台维护，环境变量只能填声明的参数；改这些会被拒绝，请保持原值。'}
              </span>
            )}
          </label>
          <textarea
            id="mcp-form-json"
            className="textarea mono"
            spellCheck={false}
            rows={Math.max(14, Math.min(32, jsonText.split('\n').length + 2))}
            value={jsonText}
            onChange={(e) => {
              setJsonText(e.target.value)
              setJsonError(null)
            }}
          />
          {jsonError && <div className="banner err">{jsonError}</div>}
          {view === 'json' && (
            <span className="field-help">
              改完直接点「保存」即可（会先校验 JSON）；也可以切回「表单」视图继续编辑。
            </span>
          )}
        </div>
      )}

      <div className="row" style={{ gap: 8, justifyContent: 'flex-end' }}>
        <button type="button" className="btn ghost" onClick={onCancel} disabled={saving}>
          取消
        </button>
        <button
          type="submit"
          className="btn primary"
          disabled={saving || confirmingEndpoint}
        >
          {saving ? '保存中…' : confirmingEndpoint ? '等待确认换址' : '保存'}
        </button>
      </div>
    </form>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
