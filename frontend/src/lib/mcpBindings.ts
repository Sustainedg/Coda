/**
 * MCP 绑定（服务 + 独立身份）的共享逻辑：草稿、差量、校验与身份列表读取。
 *
 * 设计要点：
 * * 顺序是分配事实的一部分：服务按绑定的先后顺序执行，换身份只改原位置、新增追加；
 * * 脏状态按「有序的服务 ID + 身份 ID」比较，搜索过滤或列表排序不能影响真实分配；
 * * 保存前必须能通过校验（能力、占用、凭据状态、端点版本），不能靠乐观更新伪造成功；
 * * 身份列表只对当前选中的独立身份服务加载，并按服务请求序号丢弃旧响应。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, ApiError } from './api'
import { identityStateLabel, isCredentialExpired, isIdentityUnconfigured } from './mcp'
import type {
  AgentMcpBinding,
  AgentMcpBrief,
  AgentProfile,
  AgentType,
  McpIdentity,
  McpServer,
} from './types'

/** 草稿里的一条绑定：服务 + 可选的独立身份（共享服务恒为 null）。 */
export interface McpBindingDraft {
  mcpServerId: string
  identityId: string | null
}

/** 一条校验问题：按服务归组，区分阻断保存与仅提示。 */
export interface McpBindingIssue {
  mcpServerId: string
  identityId?: string | null
  message: string
  blocking: boolean
}

/** 一次草稿校验的完整结果。 */
export interface McpBindingValidation {
  ok: boolean
  issues: McpBindingIssue[]
  byServer: Record<string, McpBindingIssue[]>
}

/** 校验所需的上下文（全部只读，不包含任何秘密）。 */
export interface BindingValidationContext {
  servers: McpServer[]
  identitiesByServer?: Record<string, McpIdentity[] | undefined>
  identityLoadingByServer?: Record<string, boolean | undefined>
  identityErrorsByServer?: Record<string, string | null | undefined>
  agentId?: string | null
  baseline?: McpBindingDraft[]
  agentIdentitySupport?: string | null
  agentIdentityReason?: string | null
  briefs?: AgentMcpBrief[]
  /** 目录是否完整：服务页只拿得到当前目标服务时传 false，未变更的旧项留给后端核对 */
  completeCatalog?: boolean
}

/** 从智能体读模型生成草稿；要求调用前已通过 assignmentConsistent 交叉核对。 */
export function fromAgent(agent: Pick<AgentProfile, 'mcp_servers' | 'mcp_ids'>): McpBindingDraft[] {
  return (agent.mcp_servers ?? []).map((brief) => ({
    mcpServerId: brief.id,
    identityId: brief.identity_id ?? null,
  }))
}

/**
 * 以完整 mcp_servers 与 mcp_ids 交叉核对顺序。
 *
 * 两者不一致时不能拿任何一方构造全量保存请求（会把别的分配顺序或身份覆盖掉），
 * 调用方应当重新读取并禁止覆盖。
 */
export function assignmentConsistent(
  agent: Pick<AgentProfile, 'mcp_servers' | 'mcp_ids'>,
): boolean {
  const briefs = agent.mcp_servers ?? []
  const ids = agent.mcp_ids ?? []
  if (briefs.length !== ids.length) return false
  const seen = new Set<string>()
  for (let index = 0; index < briefs.length; index += 1) {
    const id = briefs[index]?.id
    if (!id || id !== ids[index] || seen.has(id)) return false
    seen.add(id)
  }
  return new Set(ids).size === ids.length
}

/** 设置 / 更换某个服务的绑定：已存在时原位置更新，否则追加到末尾。 */
export function setBinding(
  draft: McpBindingDraft[],
  mcpServerId: string,
  identityId: string | null,
): McpBindingDraft[] {
  const index = draft.findIndex((item) => item.mcpServerId === mcpServerId)
  if (index < 0) return [...draft, { mcpServerId, identityId }]
  return draft.map((item, i) => (i === index ? { ...item, identityId } : item))
}

/** 移除目标绑定；给了 identityId 时只移除完全匹配的那一项，不影响同服务的其他项。 */
export function removeBinding(
  draft: McpBindingDraft[],
  mcpServerId: string,
  identityId?: string | null,
): McpBindingDraft[] {
  return draft.filter((item) => {
    if (item.mcpServerId !== mcpServerId) return true
    if (identityId !== undefined && (item.identityId ?? null) !== (identityId ?? null)) return true
    return false
  })
}

/** 有序比较两份草稿（服务顺序 + 身份）。 */
export function bindingsEqual(a: McpBindingDraft[], b: McpBindingDraft[]): boolean {
  if (a.length !== b.length) return false
  for (let index = 0; index < a.length; index += 1) {
    const left = a[index]
    const right = b[index]
    if (!left || !right) return false
    if (left.mcpServerId !== right.mcpServerId) return false
    if ((left.identityId ?? null) !== (right.identityId ?? null)) return false
  }
  return true
}

/** 转成 PUT /api/agents/{id}/mcp-servers 的 bindings 载荷。 */
export function toAgentBindingsPayload(draft: McpBindingDraft[]): AgentMcpBinding[] {
  return draft.map((item) => ({
    mcp_server_id: item.mcpServerId,
    identity_id: item.identityId ?? null,
  }))
}

/** 身份当前能否被「新分配 / 改绑」的阻断原因；返回 null 表示可以。 */
export function identityChoiceReason(
  identity: McpIdentity,
  options: {
    server: McpServer
    agentId?: string | null
    agentIdentitySupport?: string | null
    agentIdentityReason?: string | null
    /** 身份已经是这个智能体当前绑定的那个：后端允许原样保留，只放宽状态类限制 */
    allowExisting?: boolean
  },
): string | null {
  const { server, allowExisting = false } = options
  if (options.agentIdentitySupport !== 'supported') {
    return (
      options.agentIdentityReason ||
      (options.agentIdentitySupport === 'unsupported'
        ? '当前内核不支持独立身份'
        : '当前内核尚未验证支持独立身份')
    )
  }
  if (!allowExisting) {
    if (isIdentityUnconfigured(server)) return '服务地址尚未配置'
    if (!server.enabled) return '服务已停用，请先启用服务'
    if (!server.available) return '服务当前不可用'
  }
  if (!allowExisting) {
    if (!identity.enabled || identity.state === 'disabled') return '身份已停用，请先启用身份'
    if (identity.state === 'endpoint_changed') return '服务地址已变更，请重新验证身份后再分配'
    const active = identity.active_credential
    if (identity.state === 'needs_key' || !active) return '待换钥：当前没有可用凭据'
    if (isCredentialExpired(active)) return '当前凭据已过期（待换钥）'
    if (server.binding_policy === 'exclusive') {
      const others = identity.bindings.filter((binding) => binding.profile_id !== options.agentId)
      if (others.length > 0) {
        const names = others
          .map((binding) => (binding.deleted ? `${binding.name}（已删除，需先解除历史占用）` : binding.name))
          .join('、')
        return `这个身份已被「${names}」占用（独占服务）`
      }
    }
  }
  return null
}

/** 已分配项虽然失效但可以保留时，给界面的醒目提示（不影响保存）。 */
export function existingIdentityWarning(identity: McpIdentity): string | null {
  if (!identity.enabled || identity.state === 'disabled') {
    return `身份「${identity.name}」已停用；已保留原分配，可以解除或先到 MCP 页重新启用`
  }
  if (identity.state === 'endpoint_changed') {
    return `身份「${identity.name}」的服务地址已变更；已保留原分配，但运行前需要重新验证，也可以先解除`
  }
  const active = identity.active_credential
  if (identity.state === 'needs_key' || !active) {
    return `身份「${identity.name}」待换钥：当前没有可用凭据；已保留原分配，也可以先解除`
  }
  if (isCredentialExpired(active)) {
    return `身份「${identity.name}」的当前凭据已过期；已保留原分配，也可以先解除`
  }
  return null
}

/** 身份在分配页展示的补充说明：状态、过期与占用。 */
export function identityOptionLabel(
  identity: McpIdentity,
  options: { agentId?: string | null; server?: McpServer | null },
): string {
  const parts: string[] = [identity.name]
  const active = identity.active_credential
  if (active && isCredentialExpired(active)) {
    parts.push('凭据已过期')
  } else if (identity.state !== 'ready') {
    parts.push(identityStateLabel(identity.state))
  }
  if (options.server?.binding_policy === 'exclusive') {
    const others = identity.bindings.filter((binding) => binding.profile_id !== options.agentId)
    if (others.length > 0) {
      parts.push(
        `已被 ${others.length} 个智能体占用${others.some((item) => item.deleted) ? '（含已删除）' : ''}`,
      )
    }
  } else if (identity.bindings.length > 0) {
    parts.push(`绑定 ${identity.bindings.length} 个智能体`)
  }
  return parts.join(' · ')
}

/** 校验完整草稿；返回阻断项与提示项。 */
export function validateDraft(
  draft: McpBindingDraft[],
  context: BindingValidationContext,
): McpBindingValidation {
  const issues: McpBindingIssue[] = []
  const byServer: Record<string, McpBindingIssue[]> = {}
  const push = (issue: McpBindingIssue) => {
    issues.push(issue)
    const list = byServer[issue.mcpServerId] ?? []
    list.push(issue)
    byServer[issue.mcpServerId] = list
  }
  const serverMap = new Map(context.servers.map((server) => [server.id, server]))
  const baselineMap = new Map(
    (context.baseline ?? []).map((item) => [item.mcpServerId, item.identityId ?? null]),
  )
  const hasBaseline = Boolean(context.baseline)
  const completeCatalog = context.completeCatalog ?? true
  const seenServers = new Set<string>()

  for (const item of draft) {
    const serverId = item.mcpServerId
    const identityId = item.identityId ?? null
    if (seenServers.has(serverId)) {
      push({
        mcpServerId: serverId,
        identityId,
        message: '同一次分配里同一个 MCP 服务器只能出现一次，请移除重复项',
        blocking: true,
      })
      continue
    }
    seenServers.add(serverId)
    const unchanged =
      hasBaseline &&
      baselineMap.has(serverId) &&
      (baselineMap.get(serverId) ?? null) === identityId

    const server = serverMap.get(serverId)
    if (!server) {
      if (!completeCatalog && unchanged) continue
      const brief = context.briefs?.find((entry) => entry.id === serverId)
      const name = brief?.name ?? serverId
      push({
        mcpServerId: serverId,
        identityId,
        message: `「${name}」已不在 MCP 目录中（可能已删除或来源消失），请移除后再保存`,
        blocking: true,
      })
      continue
    }

    if (server.auth_mode !== 'identity') {
      if (identityId) {
        push({
          mcpServerId: serverId,
          identityId,
          message: `「${server.name}」不是独立身份服务，不能指定身份`,
          blocking: true,
        })
      }
      continue
    }

    if (!identityId) {
      push({
        mcpServerId: serverId,
        identityId,
        message: `请为独立身份服务「${server.name}」选择身份`,
        blocking: true,
      })
      continue
    }

    const loading = Boolean(context.identityLoadingByServer?.[serverId])
    const listError = context.identityErrorsByServer?.[serverId] ?? null
    if (loading) {
      push({
        mcpServerId: serverId,
        identityId,
        message: `正在读取「${server.name}」的身份列表…`,
        blocking: true,
      })
      continue
    }
    if (listError) {
      push({
        mcpServerId: serverId,
        identityId,
        message: `「${server.name}」的身份列表读取失败：${listError}`,
        blocking: true,
      })
      continue
    }
    const identities = context.identitiesByServer?.[serverId]
    if (identities === undefined) {
      // 目录刚加载完、身份列表请求还没启动的那一帧：按「正在读取」处理，
      // 不能误报成「身份不存在或已被删除」。
      push({
        mcpServerId: serverId,
        identityId,
        message: `正在读取「${server.name}」的身份列表…`,
        blocking: true,
      })
      continue
    }
    const identity = identities.find((entry) => entry.id === identityId)
    if (!identity) {
      push({
        mcpServerId: serverId,
        identityId,
        message: `「${server.name}」选的独立身份不存在或已被删除，请重新选择`,
        blocking: true,
      })
      continue
    }

    const reason = identityChoiceReason(identity, {
      server,
      agentId: context.agentId,
      agentIdentitySupport: context.agentIdentitySupport,
      agentIdentityReason: context.agentIdentityReason,
      allowExisting: unchanged,
    })
    if (reason) {
      push({ mcpServerId: serverId, identityId, message: `「${server.name}」${reason}`, blocking: true })
      continue
    }
    if (unchanged) {
      const warning = existingIdentityWarning(identity)
      if (warning) {
        push({
          mcpServerId: serverId,
          identityId,
          message: warning,
          blocking: false,
        })
      }
    }
  }

  return {
    ok: issues.every((issue) => !issue.blocking),
    issues,
    byServer,
  }
}

/**
 * 从 MCP 页改绑 / 解除 Memora 时的确认文案（空串表示无需确认）。
 *
 * 与智能体设定页共用同一判断：跨提供方、换身份、关闭 Memora 都会停用旧知识库并
 * 移除绑定，确认后才带 ``confirm_memory_switch=true``。
 */
export function memorySwitchConfirmation(
  agent: AgentProfile,
  baseline: McpBindingDraft[],
  draft: McpBindingDraft[],
  servers: McpServer[],
): string | null {
  const memoraIds = new Set<string>()
  for (const server of servers) {
    if (server.memory_provider === 'memora') memoraIds.add(server.id)
  }
  for (const brief of agent.mcp_servers ?? []) {
    if (brief.memory_provider === 'memora') memoraIds.add(brief.id)
  }
  const baselineMemora = baseline.find((item) => memoraIds.has(item.mcpServerId))
  const draftMemora = draft.find((item) => memoraIds.has(item.mcpServerId))
  const oldEnabled = Boolean(agent.memory_enabled)
  const oldProvider = agent.memory_provider === 'memora' ? 'memora' : 'basic_memory'
  const switchingProvider =
    Boolean(draftMemora) && oldEnabled && oldProvider !== 'memora'
  const closingMemora = oldEnabled && oldProvider === 'memora' && !draftMemora
  const identityChanged =
    oldEnabled &&
    oldProvider === 'memora' &&
    Boolean(draftMemora) &&
    (baselineMemora?.identityId ?? null) !== (draftMemora?.identityId ?? null)
  if (!switchingProvider && !closingMemora && !identityChanged) return null
  const parts: string[] = []
  if (switchingProvider) {
    parts.push('保存后会停用当前的 Basic Memory 知识库并切换到 Memora。')
  }
  if (closingMemora) {
    parts.push('保存后会停用当前的 Memora 知识库并移除绑定。')
  }
  if (identityChanged) parts.push('保存后会更换当前使用的 Memora 身份。')
  parts.push('不会迁移已有笔记，原知识库中的内容保持不动。确定继续吗？')
  return parts.join('')
}

function describeError(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}

/** 身份列表请求的返回：按服务缓存 + 每个服务独立的加载中 / 错误与重读入口。 */
export function useMcpIdentityLists(serverIds: string[]) {
  const [identitiesByServer, setIdentitiesByServer] = useState<Record<string, McpIdentity[]>>({})
  const [loadingByServer, setLoadingByServer] = useState<Record<string, boolean>>({})
  const [errorsByServer, setErrorsByServer] = useState<Record<string, string | null>>({})
  const sequences = useRef<Record<string, number>>({})
  const loadingRef = useRef<Set<string>>(new Set())
  const loadedRef = useRef<Set<string>>(new Set())
  const previousIdsRef = useRef<Set<string>>(new Set())
  const mountedRef = useRef(true)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      // 卸载时作废全部在途请求，旧响应不再写回状态。
      for (const id of Object.keys(sequences.current)) {
        sequences.current[id] = (sequences.current[id] ?? 0) + 1
      }
    }
  }, [])

  const reload = useCallback(async (serverId: string): Promise<void> => {
    if (!serverId) return
    const sequence = (sequences.current[serverId] ?? 0) + 1
    sequences.current[serverId] = sequence
    loadingRef.current.add(serverId)
    setLoadingByServer((prev) => ({ ...prev, [serverId]: true }))
    setErrorsByServer((prev) => ({ ...prev, [serverId]: null }))
    try {
      const items = await api.listMcpIdentities(serverId)
      if (!mountedRef.current || sequences.current[serverId] !== sequence) return
      loadedRef.current.add(serverId)
      setIdentitiesByServer((prev) => ({ ...prev, [serverId]: items }))
    } catch (error) {
      if (!mountedRef.current || sequences.current[serverId] !== sequence) return
      setErrorsByServer((prev) => ({ ...prev, [serverId]: describeError(error) }))
    } finally {
      // 只有仍是当前请求时才清在途标记，避免旧请求提前清掉新请求的 loading。
      if (sequences.current[serverId] === sequence) {
        loadingRef.current.delete(serverId)
      }
      if (mountedRef.current && sequences.current[serverId] === sequence) {
        setLoadingByServer((prev) => ({ ...prev, [serverId]: false }))
      }
    }
  }, [])

  const reloadMany = useCallback(
    async (ids: string[]): Promise<void> => {
      const unique = Array.from(new Set(ids.filter(Boolean)))
      await Promise.all(unique.map((id) => reload(id)))
    },
    [reload],
  )

  const key = serverIds.join('\u0001')
  useEffect(() => {
    const ids = key ? key.split('\u0001').filter(Boolean) : []
    const currentSet = new Set(ids)
    const removed: string[] = []
    for (const id of previousIdsRef.current) {
      if (!currentSet.has(id)) removed.push(id)
    }
    if (removed.length > 0) {
      // 取消勾选 / 切换服务后离开集合的服务：作废在途请求并清掉旧候选，
      // 避免在途响应写回或切回时先显示旧列表。
      for (const id of removed) {
        sequences.current[id] = (sequences.current[id] ?? 0) + 1
        loadedRef.current.delete(id)
        loadingRef.current.delete(id)
      }
      const dropKeys = <T,>(prev: Record<string, T>): Record<string, T> => {
        const next = { ...prev }
        for (const id of removed) delete next[id]
        return next
      }
      setIdentitiesByServer((prev) => dropKeys(prev))
      setLoadingByServer((prev) => dropKeys(prev))
      setErrorsByServer((prev) => dropKeys(prev))
    }
    for (const id of ids) {
      const isNew = !previousIdsRef.current.has(id)
      if (loadingRef.current.has(id)) continue
      if (!isNew && loadedRef.current.has(id)) continue
      void reload(id)
    }
    previousIdsRef.current = currentSet
  }, [key, reload])

  return {
    identitiesByServer,
    loadingByServer,
    errorsByServer,
    reload,
    reloadMany,
  }
}

/**
 * 智能体页 MCP 面板的共享逻辑（桌面端与移动端各用同一份，界面交互留在各自页面）。
 *
 * 读取时交叉核对 mcp_servers 与 mcp_ids；不一致时只重新读取并禁止覆盖。
 * 保存走新的 bindings 接口并携带 expected_revision：409 刷新最新版本、保留本地草稿让用户确认后再提交。
 */
export function useAgentMcpAssignment(
  agent: AgentProfile,
  onSaved: () => Promise<void>,
) {
  const [servers, setServers] = useState<McpServer[]>([])
  const [types, setTypes] = useState<AgentType[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [staleNotice, setStaleNotice] = useState<string | null>(null)
  const [baseline, setBaseline] = useState<McpBindingDraft[]>(() => fromAgent(agent))
  const [draft, setDraft] = useState<McpBindingDraft[]>(() => fromAgent(agent))
  const [baseRevision, setBaseRevision] = useState<number>(agent.mcp_revision ?? 0)
  const [consistent, setConsistent] = useState<boolean>(() => assignmentConsistent(agent))
  const [pickerOpen, setPickerOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const appliedKeyRef = useRef('')
  const inconsistentReloadRef = useRef('')
  const wasConsistentRef = useRef(assignmentConsistent(agent))
  const savingRef = useRef(false)
  const agentIdRef = useRef(agent.id)
  const draftRef = useRef(draft)
  draftRef.current = draft
  const baselineRef = useRef(baseline)
  baselineRef.current = baseline

  const reloadCatalog = useCallback(async () => {
    setLoading(true)
    try {
      const [serverList, typeList] = await Promise.all([api.listMcpServers(), api.agentTypes()])
      setServers(serverList)
      setTypes(typeList)
      setError(null)
    } catch (e) {
      setError(describeError(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void reloadCatalog()
  }, [reloadCatalog])

  // 智能体读模型变了（保存后、外部刷新、或版本变化）时同步基线与草稿。
  useEffect(() => {
    const key = `${agent.id}:${agent.mcp_revision ?? 0}`
    if (key === appliedKeyRef.current) return
    const ok = assignmentConsistent(agent)
    const sameAgent = agentIdRef.current === agent.id
    setConsistent(ok)
    if (!ok) {
      // 不记下这次键：重新读取拿回一致的读模型后还要能继续同步。
      appliedKeyRef.current = ''
      wasConsistentRef.current = false
      setError('MCP 分配数据不一致，已重新读取，当前禁止覆盖')
      if (inconsistentReloadRef.current !== key) {
        inconsistentReloadRef.current = key
        void onSaved().catch(() => undefined)
      }
      return
    }
    if (sameAgent && !bindingsEqual(draftRef.current, baselineRef.current)) {
      // 同一智能体在别处保存（例如知识库切换改了绑定与版本）：保留本地草稿与旧版本号，
      // 明确提示版本过期；保存时由服务端 409 拒绝，确认后再刷新最新分配。
      appliedKeyRef.current = key
      wasConsistentRef.current = true
      inconsistentReloadRef.current = ''
      agentIdRef.current = agent.id
      setConsistent(true)
      setStaleNotice(
        'MCP 分配已在别处更新（版本已过期），当前草稿已保留；保存会被拒绝并刷新最新分配，请先核对或重新读取。',
      )
      return
    }
    appliedKeyRef.current = key
    inconsistentReloadRef.current = ''
    if (!wasConsistentRef.current) setError(null)
    wasConsistentRef.current = true
    const next = fromAgent(agent)
    setBaseline(next)
    setDraft(next)
    setBaseRevision(agent.mcp_revision ?? 0)
    agentIdRef.current = agent.id
    setStaleNotice(null)
  }, [agent.id, agent.mcp_revision, agent.mcp_servers, agent.mcp_ids, agent, onSaved])

  const selected = types.find((type) => type.id === agent.type_id) ?? null
  const supportsMcp = !!selected?.capabilities.mcp
  const assignable = useMemo(
    () => servers.filter((server) => !server.type_id || server.type_id === agent.type_id),
    [servers, agent.type_id],
  )
  const otherMcp = servers.length - assignable.length

  const identityServerIds = useMemo(() => {
    const ids: string[] = []
    for (const item of draft) {
      const server = servers.find((entry) => entry.id === item.mcpServerId)
      const brief = agent.mcp_servers?.find((entry) => entry.id === item.mcpServerId)
      const isIdentity = server
        ? server.auth_mode === 'identity'
        : Boolean(brief?.identity_id)
      if (isIdentity && !ids.includes(item.mcpServerId)) ids.push(item.mcpServerId)
    }
    return ids
  }, [draft, servers, agent.mcp_servers])
  const identityLists = useMcpIdentityLists(identityServerIds)

  const validation = useMemo(
    () =>
      validateDraft(draft, {
        servers,
        identitiesByServer: identityLists.identitiesByServer,
        identityLoadingByServer: identityLists.loadingByServer,
        identityErrorsByServer: identityLists.errorsByServer,
        agentId: agent.id,
        baseline,
        agentIdentitySupport: agent.mcp_identity_support,
        agentIdentityReason: agent.mcp_identity_reason,
        briefs: agent.mcp_servers,
      }),
    [
      agent.id,
      agent.mcp_identity_reason,
      agent.mcp_identity_support,
      agent.mcp_servers,
      baseline,
      draft,
      identityLists.errorsByServer,
      identityLists.identitiesByServer,
      identityLists.loadingByServer,
      servers,
    ],
  )
  const dirty = useMemo(() => !bindingsEqual(draft, baseline), [draft, baseline])

  const retryConsistent = useCallback(async () => {
    setError(null)
    try {
      const fresh = await api.getAgent(agent.id)
      const ok = assignmentConsistent(fresh)
      appliedKeyRef.current = `${fresh.id}:${fresh.mcp_revision ?? 0}`
      agentIdRef.current = fresh.id
      setConsistent(ok)
      if (ok) {
        const next = fromAgent(fresh)
        wasConsistentRef.current = true
        setBaseline(next)
        setDraft(next)
        setBaseRevision(fresh.mcp_revision ?? 0)
        setStaleNotice(null)
      } else {
        wasConsistentRef.current = false
        setError('MCP 分配数据仍不一致，已禁止覆盖，请刷新页面后重试')
      }
      await onSaved()
    } catch (e) {
      setError(describeError(e))
    }
  }, [agent.id, onSaved])

  const save = useCallback(async () => {
    if (savingRef.current) return
    if (!consistent) {
      setError('MCP 分配数据不一致，已禁止覆盖；请先重新读取再保存')
      return
    }
    if (!validation.ok) {
      const first = validation.issues.find((issue) => issue.blocking)
      setError(first?.message ?? 'MCP 分配校验未通过，请先处理提示的问题')
      return
    }
    if (!dirty) return
    savingRef.current = true
    setSaving(true)
    setError(null)
    setNotice(null)
    try {
      let confirmMemory = false
      const confirmation = memorySwitchConfirmation(agent, baseline, draft, servers)
      if (confirmation) {
        if (!window.confirm(confirmation)) return
        confirmMemory = true
      }
      const result = await api.setAgentMcpBindings(
        agent.id,
        toAgentBindingsPayload(draft),
        baseRevision,
        confirmMemory,
      )
      if (!assignmentConsistent(result)) {
        // 保存响应的读模型自身不一致：不能拿它当「保存成功」的事实，
        // 禁止继续写入并重新读取，等拿到一致的最新分配后再允许编辑。
        appliedKeyRef.current = ''
        wasConsistentRef.current = false
        setConsistent(false)
        setError('保存后的 MCP 分配数据不一致，已禁止继续写入；请点「重新读取」恢复')
        try {
          await api.getAgent(agent.id)
        } catch {
          // 重读失败不掩盖上面的禁写状态；错误仍由本次的提示承载。
        }
        void onSaved().catch(() => undefined)
        return
      }
      appliedKeyRef.current = `${result.id}:${result.mcp_revision ?? 0}`
      agentIdRef.current = result.id
      wasConsistentRef.current = true
      setConsistent(true)
      const next = fromAgent(result)
      setBaseline(next)
      setDraft(next)
      setBaseRevision(result.mcp_revision ?? 0)
      setNotice('已保存 MCP 分配')
      setStaleNotice(null)
      await identityLists.reloadMany(identityServerIds)
      await onSaved()
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        let fresh: AgentProfile | null = null
        try {
          fresh = await api.getAgent(agent.id)
        } catch {
          fresh = null
        }
        if (fresh && assignmentConsistent(fresh)) {
          // 冲突说明本端草稿基于的版本已过期：放弃本地草稿，恢复为最新完整分配，
          // 让用户在最新状态上重新操作 —— 继续保留旧草稿会把其他端刚提交的修改覆盖掉。
          appliedKeyRef.current = `${fresh.id}:${fresh.mcp_revision ?? 0}`
          agentIdRef.current = fresh.id
          wasConsistentRef.current = true
          setConsistent(true)
          const latest = fromAgent(fresh)
          setBaseline(latest)
          setDraft(latest)
          setBaseRevision(fresh.mcp_revision ?? 0)
          setStaleNotice(null)
          await identityLists.reloadMany(identityServerIds)
          void onSaved().catch(() => undefined)
          setError(`${describeError(e)} · 已刷新最新版本，请确认当前分配后重新保存（未自动重试）`)
        } else if (fresh) {
          // 读回的最新分配自身不一致：不能拿它当可编辑基准，禁止继续覆盖。
          appliedKeyRef.current = ''
          wasConsistentRef.current = false
          setConsistent(false)
          setError(
            `${describeError(e)} · 最新 MCP 分配数据不一致，已禁止继续写入；请点「重新读取」恢复`,
          )
        } else {
          // 刷新最新版本失败：保留当前草稿，提示用户手动重新读取后再保存。
          setError(`${describeError(e)} · 刷新最新分配失败，当前草稿已保留；请点「重新读取」后再保存`)
        }
      } else {
        setError(describeError(e))
      }
    } finally {
      savingRef.current = false
      setSaving(false)
    }
  }, [
    agent,
    baseRevision,
    baseline,
    consistent,
    dirty,
    draft,
    identityLists,
    identityServerIds,
    onSaved,
    servers,
    validation,
  ])

  const canSave = consistent && dirty && !saving && !loading && validation.ok

  return {
    servers,
    types,
    loading,
    error,
    notice,
    staleNotice,
    baseline,
    draft,
    setDraft,
    baseRevision,
    consistent,
    pickerOpen,
    setPickerOpen,
    saving,
    validation,
    dirty,
    canSave,
    selected,
    supportsMcp,
    assignable,
    otherMcp,
    identityLists,
    save,
    reloadCatalog,
    retryConsistent,
    setError,
  }
}

/**
 * 协作节点「自定义 MCP」的可选项：共享服务按内核过滤；**独立身份服务只允许选
 * 该节点智能体已经绑定的那些**（身份来自本人绑定，不能借别人的 Token）。
 */
export function isCollabMcpAssignable(
  server: Pick<McpServer, 'id' | 'type_id' | 'auth_mode' | 'assignable'>,
  agent: Pick<AgentProfile, 'type_id' | 'mcp_ids'> | undefined,
): boolean {
  if (!agent) return false
  if (server.assignable === false) return false
  if (server.type_id && server.type_id !== agent.type_id) return false
  if (server.auth_mode === 'identity' && !(agent.mcp_ids ?? []).includes(server.id)) {
    return false
  }
  return true
}

/** 协作节点可选的 MCP 服务器（已按上面口径过滤）。 */
export function assignableCollabMcp(
  servers: McpServer[],
  agent: Pick<AgentProfile, 'type_id' | 'mcp_ids'> | undefined,
): McpServer[] {
  return servers.filter((server) => isCollabMcpAssignable(server, agent))
}

/**
 * 当前节点已选、但**不再可选**的 MCP（例如切换智能体后，原来选的身份服务不归新智能体）。
 * 返回后由界面提示用户移除，绝不自动指派别的身份。
 */
export function invalidCollabMcpIds(
  mcpIds: string[] | null | undefined,
  servers: McpServer[],
  agent: Pick<AgentProfile, 'type_id' | 'mcp_ids'> | undefined,
): string[] {
  if (!mcpIds || mcpIds.length === 0) return []
  // 目录还在加载（空数组）时无法判断是否失效，不要闪出误报。
  if (servers.length === 0) return []
  const byId = new Map(servers.map((server) => [server.id, server]))
  return mcpIds.filter((id) => {
    const server = byId.get(id)
    return !server || !isCollabMcpAssignable(server, agent)
  })
}
