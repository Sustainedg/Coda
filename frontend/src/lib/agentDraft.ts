import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, ApiError } from './api'
import type {
  AgentProfile,
  AgentType,
  Credential,
  CredentialDraft,
  KnowledgeBaseMode,
  KnowledgeBaseProvider,
} from './types'

/**
 * 智能体设定页的**草稿状态**（桌面端与移动端共用这一份）。
 *
 * 为什么要有它：设定页按标签分成「基础信息 / 模型与网关 / 记忆 / 环境变量」几块，
 * 每块自己保存自己那几个字段。但**适配器选项（`options`）被两块共享** ——
 * 「模型与网关」改内核参数，「环境变量」改内核声明的环境变量，它们落在同一个
 * `options` 字典里。两块各存一份的话，后保存的那块会把另一块刚改的东西覆盖掉。
 * 所以草稿必须是**一份**，两块都改它。
 *
 * 保存时按**分区**切：`options` 整块提交（后端 `coerce_options()` 会把没交的字段
 * 重置成默认值，所以不能只提交一半），但每个分区只把自己那半边的改动盖上去 ——
 * 另一半沿用服务端当前的值。这样「保存环境变量」不会顺手把「模型与网关」里
 * 还没保存的改动也一起提交，「保存模型与网关」也不会把刚填的环境变量丢掉。
 */

/** 草稿里的一份可编辑设定（字段名与后端 `AgentProfileUpdate` 对齐）。 */
export interface AgentDraft {
  /** 名称 */
  name: string
  /** 分组名（空串 = 未分组） */
  groupName: string
  /** 一句话简介 */
  tagline: string
  /** 备注（只给自己看） */
  description: string
  /** 系统提示词：身份、风格与工作方式 */
  systemPrompt: string
  /** 头像包编号（`null` = 不指定） */
  avatarPreset: string | null
  /** 内核 id */
  typeId: string
  /** 网关 id（空串 = 官方默认） */
  gatewayId: string
  /** 内核账号槽位（空串 = 跟随当前登录） */
  accountId: string
  /** 默认模型（空串 = 内核默认） */
  model: string
  /** 适配器选项（含内核声明的环境变量） */
  options: Record<string, unknown>
  /** 核心记忆 */
  coreMemory: string
  /** 用户偏好 */
  userPreferences: string
  /** 是否挂载平台知识库 */
  memoryEnabled: boolean
  /** 知识库归属：共享 / 独立 */
  memoryMode: KnowledgeBaseMode
  /** 知识库提供方：Basic Memory（旧库）/ Memora */
  memoryProvider: KnowledgeBaseProvider
  /** Memora 身份选择（保存时作为 memory_binding 提交；只存选择，不存任何秘密） */
  memoryBinding: MemoryBindingDraft | null
  /** 草稿基于的 MCP / 知识库分配版本（并发检测与版本过期提示） */
  memoryRevision: number
  /** 凭据草稿行 */
  credentialDrafts: CredentialDraft[]
}

/** 草稿里选中的 Memora 绑定（服务 + 身份）。 */
export interface MemoryBindingDraft {
  mcpServerId: string
  identityId: string | null
}

/** 设定页的四个可保存分区。 */
export type AgentDraftScope = 'profile' | 'model' | 'memory' | 'env'

/** `useAgentDraft` 的返回值：页面持有它，再分发给各个标签页。 */
export interface AgentDraftApi {
  /** 当前草稿（各标签页读它、改它） */
  draft: AgentDraft
  /** 改草稿的若干字段 */
  patch: (partial: Partial<AgentDraft>) => void
  /** 换内核：适配器选项换成新内核的，网关与模型回落到默认 */
  changeType: (next: AgentType) => void
  /** 保存某个分区（只提交这一块的字段） */
  save: (scope: AgentDraftScope) => Promise<boolean>
  /** 正在保存的分区（null = 没在保存） */
  busy: AgentDraftScope | null
  /** 最近的错误（各标签页展示） */
  error: string | null
  setError: (message: string | null) => void
  /** 刚保存成功的分区（用来闪一下「已保存 ✓」） */
  savedScope: AgentDraftScope | null
  /** 每个分区相对已保存值有没有改动 */
  dirty: Record<AgentDraftScope, boolean>
  /** 外部更新让某个分区的草稿版本过期（草稿被保留，保存时服务端会拒绝并要求刷新） */
  stale: Record<AgentDraftScope, boolean>
  /** 丢弃记忆区草稿并加载服务端最新配置（版本过期 / 保存冲突后的显式出口） */
  reloadMemory: () => Promise<void>
}

/** 从智能体的读模型里取出当前生效的 Memora 绑定（只认内置声明，不猜名字）。 */
export function memoryBindingFromAgent(agent: AgentProfile | null): MemoryBindingDraft | null {
  const brief = (agent?.mcp_servers ?? []).find(
    (item) => item.memory_provider === 'memora' && item.identity_id,
  )
  if (!brief || !brief.identity_id) return null
  return { mcpServerId: brief.id, identityId: brief.identity_id }
}

function memoryBindingKey(binding: MemoryBindingDraft | null): string {
  return binding ? `${binding.mcpServerId}:${binding.identityId ?? ''}` : ''
}

/** 由已保存的智能体造一份草稿（还没有数据时给一份空草稿）。 */
export function draftFromAgent(agent: AgentProfile | null): AgentDraft {
  return {
    name: agent?.name ?? '',
    groupName: agent?.group_name ?? '',
    tagline: agent?.tagline ?? '',
    description: agent?.description ?? '',
    systemPrompt: agent?.system_prompt ?? '',
    avatarPreset: agent?.avatar_preset ?? null,
    typeId: agent?.type_id ?? '',
    gatewayId: agent && agent.gateway_kind !== 'official' ? agent.gateway_id ?? '' : '',
    accountId: agent?.account_id ?? '',
    model: agent?.model ?? '',
    options: agent?.options ?? {},
    coreMemory: agent?.core_memory ?? '',
    userPreferences: agent?.user_preferences ?? '',
    memoryEnabled: Boolean(agent?.memory_enabled),
    memoryMode: agent?.memory_mode ?? 'shared',
    memoryProvider: agent?.memory_provider === 'memora' ? 'memora' : 'basic_memory',
    memoryBinding: memoryBindingFromAgent(agent),
    memoryRevision: agent?.mcp_revision ?? 0,
    credentialDrafts: (agent?.credentials ?? []).map((item) => ({
      id: item.id,
      name: item.name,
      value: '',
    })),
  }
}

/**
 * 切换知识库提供方 / 身份 / 关闭时的前端影响说明。
 *
 * 选择前就展示「会停用哪个旧库」并明确「不会迁移已有笔记」；真正跨提供方或换
 * 身份保存时，还会弹一次确认，确认后才带 ``confirm_memory_switch=true``。
 */
export function memorySwitchNotice(draft: AgentDraft, agent: AgentProfile | null): string | null {
  if (!agent) return null
  const oldProvider: KnowledgeBaseProvider =
    agent.memory_provider === 'memora' ? 'memora' : 'basic_memory'
  const oldEnabled = Boolean(agent.memory_enabled)
  const oldBinding = memoryBindingFromAgent(agent)
  const switchingProvider = draft.memoryProvider !== oldProvider
  const identityChanged =
    oldProvider === 'memora' &&
    draft.memoryProvider === 'memora' &&
    oldEnabled &&
    draft.memoryEnabled &&
    memoryBindingKey(oldBinding) !== memoryBindingKey(draft.memoryBinding)
  const disabling = oldEnabled && !draft.memoryEnabled
  if (!switchingProvider && !identityChanged && !disabling) return null
  const parts: string[] = []
  if (switchingProvider) {
    if (oldEnabled && oldProvider === 'basic_memory') {
      parts.push('保存后会停用当前的 Basic Memory 知识库并切换到 Memora。')
    } else if (oldEnabled && oldProvider === 'memora') {
      parts.push('保存后会停用当前的 Memora 知识库并切换到 Basic Memory。')
    } else if (draft.memoryProvider === 'memora') {
      parts.push('将启用 Memora 知识库。')
    } else {
      parts.push('将切换到 Basic Memory 知识库。')
    }
  }
  if (identityChanged) parts.push('保存后会更换当前使用的 Memora 身份。')
  if (disabling) parts.push('保存后会暂时停用当前知识库并解除知识库绑定。')
  parts.push('不会迁移已有笔记，原知识库中的内容保持不动。')
  return parts.join('')
}

function memorySwitchNeedsConfirm(draft: AgentDraft, agent: AgentProfile | null): boolean {
  if (!agent || !agent.memory_enabled) return false
  const oldProvider: KnowledgeBaseProvider =
    agent.memory_provider === 'memora' ? 'memora' : 'basic_memory'
  if (draft.memoryProvider !== oldProvider) return true
  return (
    oldProvider === 'memora' &&
    draft.memoryEnabled &&
    memoryBindingKey(memoryBindingFromAgent(agent)) !== memoryBindingKey(draft.memoryBinding)
  )
}

/** 服务端当前的值（路由与选项）：保存别分区时照抄它，免得顺手改掉别的分区。 */
interface ServerTruth {
  gatewayId: string
  accountId: string
  model: string
  options: Record<string, unknown>
}

function serverTruthOf(agent: AgentProfile | null): ServerTruth {
  return {
    gatewayId: agent && agent.gateway_kind !== 'official' ? agent.gateway_id ?? '' : '',
    accountId: agent?.account_id ?? '',
    model: agent?.model ?? '',
    options: agent?.options ?? {},
  }
}

/** 取出 `options` 里属于环境变量分组的那几个键（其余归「模型与网关」）。 */
function envKeysOf(types: AgentType[], typeId: string): string[] {
  const type = types.find((item) => item.id === typeId)
  return (type?.config_fields ?? [])
    .filter((field) => field.group === 'env')
    .map((field) => field.key)
}

/** 只留 `keys` 里的那些键。 */
function pick(source: Record<string, unknown>, keys: string[]): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const key of keys) {
    if (key in source) out[key] = source[key]
  }
  return out
}

/** 去掉 `keys` 里的那些键（其余保留）。 */
function omit(source: Record<string, unknown>, keys: string[]): Record<string, unknown> {
  const drop = new Set(keys)
  const out: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(source)) {
    if (!drop.has(key)) out[key] = value
  }
  return out
}

/** 键序无关的深比较（`options` / 凭据草稿的键顺序不定，直接 JSON 比会误报）。 */
function stable(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(stable).join(',')}]`
  if (value && typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>).sort(([a], [b]) =>
      a.localeCompare(b),
    )
    return `{${entries.map(([k, v]) => `${JSON.stringify(k)}:${stable(v)}`).join(',')}}`
  }
  return JSON.stringify(value) ?? 'null'
}

/**
 * 草稿状态 + 分区保存（两端共用这一份 hook）。
 *
 * **整个设定页只调一次这个 hook**（在页面组件里），再把结果分发给各个标签页 ——
 * 每次调用都是一份独立草稿，`options` 就会被两个标签页各写一份、互相覆盖。
 */
export function useAgentDraft(
  agent: AgentProfile | null,
  types: AgentType[],
  onSaved?: (saved: AgentProfile) => void,
): AgentDraftApi {
  const [draft, setDraft] = useState<AgentDraft>(() => draftFromAgent(agent))
  const [busy, setBusy] = useState<AgentDraftScope | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [savedScope, setSavedScope] = useState<AgentDraftScope | null>(null)
  const [stale, setStale] = useState<Record<AgentDraftScope, boolean>>({
    profile: false,
    model: false,
    memory: false,
    env: false,
  })
  // 每个内核各自的适配器选项：来回切内核不丢上一次那套。
  const optionCache = useRef<Record<string, Record<string, unknown>>>({})
  // 服务端当前的值：保存某个分区时，别分区的字段照抄它（后端把没交的字段当「不改」，
  // 但网关这类字段有「留空即回落默认」的语义，照抄最保险）。
  const server = useRef<ServerTruth>(serverTruthOf(agent))
  // 草稿对应的是**哪个**智能体：换智能体（`agent.id` 变了）就重新起一份草稿。
  // 少了这一步，页面先渲染「加载中」、后端数据才回来 —— 草稿会停在空值上，
  // 于是保存时把名字、凭据一并写成空。
  const draftAgentId = useRef<string | null>(agent?.id ?? null)
  const draftRef = useRef(draft)
  draftRef.current = draft
  const agentRef = useRef<AgentProfile | null>(agent)
  useEffect(() => {
    // 服务端真值随 `agent` 一起刷新（保存后页面会把最新 profile 传回来；
    // IM 之类的旁路改动也会触发重新加载）。
    const previous = agentRef.current
    server.current = serverTruthOf(agent)
    const nextId = agent?.id ?? null
    if (nextId === draftAgentId.current) {
      if (agent && previous && previous.id === agent.id) {
        const revisionChanged = (previous.mcp_revision ?? 0) !== (agent.mcp_revision ?? 0)
        const previousBinding = memoryBindingKey(memoryBindingFromAgent(previous))
        const nextBinding = memoryBindingKey(memoryBindingFromAgent(agent))
        const memoryChanged =
          Boolean(previous.memory_enabled) !== Boolean(agent.memory_enabled) ||
          (previous.memory_provider ?? 'basic_memory') !==
            (agent.memory_provider ?? 'basic_memory') ||
          (previous.memory_mode ?? 'shared') !== (agent.memory_mode ?? 'shared') ||
          (previous.core_memory ?? '') !== (agent.core_memory ?? '') ||
          (previous.user_preferences ?? '') !== (agent.user_preferences ?? '') ||
          previousBinding !== nextBinding
        if (revisionChanged || memoryChanged) {
          const memoryDirty = isMemoryDirty(draftRef.current, previous)
          if (!memoryDirty) {
            const fresh = draftFromAgent(agent)
            const synced: AgentDraft = {
              ...draftRef.current,
              coreMemory: fresh.coreMemory,
              userPreferences: fresh.userPreferences,
              memoryEnabled: fresh.memoryEnabled,
              memoryMode: fresh.memoryMode,
              memoryProvider: fresh.memoryProvider,
              memoryBinding: fresh.memoryBinding,
              memoryRevision: fresh.memoryRevision,
            }
            draftRef.current = synced
            setDraft(synced)
            setStale((current) =>
              current.memory ? { ...current, memory: false } : current,
            )
          } else {
            setStale((current) =>
              current.memory ? current : { ...current, memory: true },
            )
          }
        }
      }
      agentRef.current = agent
      return
    }
    draftAgentId.current = nextId
    optionCache.current = {}
    agentRef.current = agent
    const fresh = draftFromAgent(agent)
    draftRef.current = fresh
    setDraft(fresh)
    setStale({ profile: false, model: false, memory: false, env: false })
  }, [agent])

  const envKeys = useMemo(() => envKeysOf(types, draft.typeId), [types, draft.typeId])

  const patch = useCallback((partial: Partial<AgentDraft>) => {
    setDraft((prev) => ({ ...prev, ...partial }))
  }, [])

  /** 换内核：适配器选项换成新内核的（优先取缓存），网关与模型回落到默认。 */
  const changeType = useCallback(
    (next: AgentType) => {
      if (next.id === draft.typeId) return
      const cached = optionCache.current[next.id]
      optionCache.current = { ...optionCache.current, [draft.typeId]: draft.options }
      patch({
        typeId: next.id,
        options:
          cached ??
          Object.fromEntries(next.config_fields.map((field) => [field.key, field.default])),
        // 自建内核自带网关（地址 + 密钥绑在一起）：默认帮用户选上。
        gatewayId: next.preferred_gateway_id ?? '',
        accountId: '',
        model: '',
      })
    },
    [draft.typeId, draft.options, patch],
  )

  const syncMemoryFromAgent = useCallback(
    (freshAgent: AgentProfile) => {
      server.current = serverTruthOf(freshAgent)
      const aligned = alignScope(draftRef.current, freshAgent, 'memory', envKeys)
      draftRef.current = aligned
      agentRef.current = freshAgent
      setDraft(aligned)
      setStale((current) =>
        current.memory ? { ...current, memory: false } : current,
      )
      onSaved?.(freshAgent)
    },
    [envKeys, onSaved],
  )

  const reloadMemory = useCallback(async () => {
    if (!agent) return
    setBusy('memory')
    setError(null)
    try {
      const freshAgent = await api.getAgent(agent.id)
      syncMemoryFromAgent(freshAgent)
    } catch (e) {
      setError(e instanceof ApiError ? `${e.status} · ${e.message}` : String(e))
    } finally {
      setBusy(null)
    }
  }, [agent, syncMemoryFromAgent])

  const save = useCallback(
    async (scope: AgentDraftScope) => {
      if (!agent) return false
      setBusy(scope)
      setError(null)
      try {
        const body: Record<string, unknown> = {}
        // 不属于本分区的路由字段照抄服务端当前值：后端对「网关留空」有「回落默认」
        // 的语义，顺手带上才不会在改别的分区时把路由也改了。
        const keepRouting = () => {
          body.gateway_id = server.current.gatewayId || null
          body.account_id = server.current.gatewayId ? null : server.current.accountId || null
        }
        if (scope === 'profile') {
          body.name = draft.name.trim()
          body.group_name = draft.groupName.trim()
          body.tagline = draft.tagline.trim() || null
          body.description = draft.description.trim() || null
          body.system_prompt = draft.systemPrompt
          body.avatar_preset = draft.avatarPreset
          keepRouting()
        } else if (scope === 'model') {
          body.type_id = draft.typeId
          body.gateway_id = draft.gatewayId || null
          body.account_id = draft.gatewayId ? null : draft.accountId || null
          body.model = draft.model.trim() || null
          // `options` 整块提交（后端会把没交的字段重置成默认值），但环境变量那半边
          // 沿用服务端当前的值 —— 保存模型参数不该把刚填的环境变量冲掉。
          body.options = {
            ...pick(server.current.options, envKeys),
            ...omit(draft.options, envKeys),
          }
        } else if (scope === 'memory') {
          // 身份摘要可能对管理员隐藏（读模型不返回他人身份 id）：如果当前已启用
          // Memora 且用户没有改绑定选择，允许不提交 memory_binding，由后端复用原绑定。
          const reuseHiddenBinding =
            !draft.memoryBinding &&
            !memoryBindingFromAgent(agent) &&
            draft.memoryProvider === 'memora' &&
            draft.memoryEnabled &&
            agent.memory_provider === 'memora' &&
            Boolean(agent.memory_enabled)
          if (
            draft.memoryProvider === 'memora' &&
            draft.memoryEnabled &&
            !draft.memoryBinding?.identityId &&
            !reuseHiddenBinding
          ) {
            setError('请先选择 Memora 身份，再启用知识库')
            return false
          }
          body.core_memory = draft.coreMemory
          body.user_preferences = draft.userPreferences
          body.memory_enabled = draft.memoryEnabled
          body.memory_provider = draft.memoryProvider
          body.memory_mode = draft.memoryMode
          body.expected_revision = draft.memoryRevision
          if (
            draft.memoryProvider === 'memora' &&
            draft.memoryEnabled &&
            draft.memoryBinding
          ) {
            body.memory_binding = {
              mcp_server_id: draft.memoryBinding.mcpServerId,
              identity_id: draft.memoryBinding.identityId,
            }
          }
          if (memorySwitchNeedsConfirm(draft, agent)) {
            const notice =
              memorySwitchNotice(draft, agent) ?? '切换知识库会影响当前知识库。'
            if (!window.confirm(`确认切换知识库？\n${notice}`)) return false
            body.confirm_memory_switch = true
          }
          keepRouting()
        } else {
          body.credentials = credentialPayload(draft.credentialDrafts)
          // 反过来：保存环境变量时，模型参数那半边沿用服务端当前的值。
          body.options = {
            ...omit(server.current.options, envKeys),
            ...pick(draft.options, envKeys),
          }
        }
        const saved = await api.updateAgent(agent.id, body)
        server.current = serverTruthOf(saved)
        // 服务端可能规整过值（如去掉空选项），把该分区对齐回服务端的样子。
        const aligned = alignScope(draftRef.current, saved, scope, envKeys)
        draftRef.current = aligned
        agentRef.current = saved
        setDraft(aligned)
        setStale((current) =>
          current[scope] ? { ...current, [scope]: false } : current,
        )
        setSavedScope(scope)
        window.setTimeout(() => setSavedScope((current) => (current === scope ? null : current)), 2000)
        onSaved?.(saved)
        return true
      } catch (e) {
        if (e instanceof ApiError && e.status === 409 && scope === 'memory') {
          try {
            const freshAgent = await api.getAgent(agent.id)
            syncMemoryFromAgent(freshAgent)
            setError(`${e.status} · ${e.message} · 已加载最新配置，请重新核对后再保存`)
          } catch (reloadError) {
            const detail =
              reloadError instanceof ApiError
                ? reloadError.message
                : String(reloadError)
            setError(`${e.status} · ${e.message} · 刷新最新配置失败：${detail}`)
          }
          return false
        }
        setError(e instanceof ApiError ? `${e.status} · ${e.message}` : String(e))
        return false
      } finally {
        setBusy(null)
      }
    },
    [agent, draft, envKeys, onSaved, syncMemoryFromAgent],
  )

  const dirty = useMemo(
    () => ({
      profile: isProfileDirty(draft, agent),
      model: isModelDirty(draft, agent, envKeys),
      memory: isMemoryDirty(draft, agent),
      env: isEnvDirty(draft, agent, envKeys),
    }),
    [draft, agent, envKeys],
  )

  return {
    draft,
    patch,
    changeType,
    save,
    reloadMemory,
    busy,
    error,
    setError,
    savedScope,
    dirty,
    stale,
  }
}

/* ---------- 各分区的「有没有改动」判定 ---------- */

function isProfileDirty(draft: AgentDraft, agent: AgentProfile | null): boolean {
  if (!agent) return false
  return (
    draft.name !== agent.name ||
    draft.groupName !== (agent.group_name ?? '') ||
    draft.tagline !== (agent.tagline ?? '') ||
    draft.description !== (agent.description ?? '') ||
    draft.systemPrompt !== (agent.system_prompt ?? '') ||
    draft.avatarPreset !== (agent.avatar_preset ?? null)
  )
}

function isModelDirty(
  draft: AgentDraft,
  agent: AgentProfile | null,
  envKeys: string[],
): boolean {
  if (!agent) return false
  const saved = draftFromAgent(agent)
  return (
    draft.typeId !== saved.typeId ||
    draft.gatewayId !== saved.gatewayId ||
    draft.accountId !== saved.accountId ||
    draft.model !== saved.model ||
    stable(omit(draft.options, envKeys)) !== stable(omit(saved.options, envKeys))
  )
}

function isMemoryDirty(draft: AgentDraft, agent: AgentProfile | null): boolean {
  if (!agent) return false
  const savedBinding = memoryBindingKey(memoryBindingFromAgent(agent))
  return (
    draft.coreMemory !== (agent.core_memory ?? '') ||
    draft.userPreferences !== (agent.user_preferences ?? '') ||
    draft.memoryEnabled !== Boolean(agent.memory_enabled) ||
    draft.memoryMode !== (agent.memory_mode ?? 'shared') ||
    draft.memoryProvider !== (agent.memory_provider === 'memora' ? 'memora' : 'basic_memory') ||
    memoryBindingKey(draft.memoryBinding) !== savedBinding
  )
}

function isEnvDirty(
  draft: AgentDraft,
  agent: AgentProfile | null,
  envKeys: string[],
): boolean {
  if (!agent) return false
  const saved = draftFromAgent(agent)
  return (
    stable(draft.credentialDrafts) !== stable(saved.credentialDrafts) ||
    stable(pick(draft.options, envKeys)) !== stable(pick(saved.options, envKeys))
  )
}

/** 保存成功后：把该分区的字段对齐到服务端返回的值（别分区的草稿原样留着）。 */
function alignScope(
  prev: AgentDraft,
  saved: AgentProfile,
  scope: AgentDraftScope,
  envKeys: string[],
): AgentDraft {
  const fresh = draftFromAgent(saved)
  switch (scope) {
    case 'profile':
      return {
        ...prev,
        name: fresh.name,
        groupName: fresh.groupName,
        tagline: fresh.tagline,
        description: fresh.description,
        systemPrompt: fresh.systemPrompt,
        avatarPreset: fresh.avatarPreset,
      }
    case 'model':
      return {
        ...prev,
        typeId: fresh.typeId,
        gatewayId: fresh.gatewayId,
        accountId: fresh.accountId,
        model: fresh.model,
        options: { ...prev.options, ...omit(fresh.options, envKeys) },
      }
    case 'memory':
      return {
        ...prev,
        coreMemory: fresh.coreMemory,
        userPreferences: fresh.userPreferences,
        memoryEnabled: fresh.memoryEnabled,
        memoryMode: fresh.memoryMode,
        memoryProvider: fresh.memoryProvider,
        memoryBinding: fresh.memoryBinding,
        memoryRevision: fresh.memoryRevision,
      }
    case 'env':
      return {
        ...prev,
        credentialDrafts: fresh.credentialDrafts,
        options: { ...prev.options, ...pick(fresh.options, envKeys) },
      }
  }
}

/** 凭据草稿 → 接口载荷（引用库里已有的不带值；新建的带上值）。 */
export function credentialPayload(drafts: CredentialDraft[]) {
  return drafts.map((item) => ({
    id: item.id ?? null,
    name: item.name.trim(),
    ...(item.value ? { value: item.value } : {}),
  }))
}

/** 凭据草稿的合法性（名字得能当环境变量名、新凭据得有值）。 */
export function validateCredentialDrafts(
  drafts: CredentialDraft[],
  library: Credential[],
): string | null {
  const seen = new Set<string>()
  for (const [index, draft] of drafts.entries()) {
    const name = draft.name.trim()
    if (!name) return `第 ${index + 1} 条凭据还没选名字`
    if (!/^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(name)) {
      return `凭据名「${name}」不能用作环境变量名：请以字母或下划线开头，只使用字母、数字与下划线`
    }
    if (seen.has(name)) return `凭据名「${name}」重复了，请改成不同的名字`
    seen.add(name)
    const known = draft.id || library.some((item) => item.name === name)
    if (!known && !draft.value.trim()) return `凭据「${name}」是新的，请填上它的值`
  }
  return null
}
