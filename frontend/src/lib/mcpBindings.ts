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
import { getAccessToken } from './auth'
import { identityStateLabel, isCredentialExpired, isIdentityUnconfigured } from './mcp'
import type {
  AgentMcpBinding,
  AgentMcpBrief,
  AgentProfile,
  AgentType,
  McpIdentity,
  McpRoutePair,
  McpRoutePreviewItem,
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
  /**
   * 目标内核的静态路由预览（按服务 ID 索引）。
   *
   * 传入（哪怕是空对象）表示本次校验接入了预览：新增项在预览尚未成功时不能伪造通过；
   * 不传表示调用方没有接入预览（兼容旧调用）。
   */
  routePreviewByServer?: Record<string, McpRoutePreviewItem | null | undefined>
  routePreviewLoading?: boolean
  routePreviewError?: string | null
  agentId?: string | null
  baseline?: McpBindingDraft[]
  agentIdentitySupport?: string | null
  agentIdentityReason?: string | null
  briefs?: AgentMcpBrief[]
  /** 目录是否完整：服务页只拿得到当前目标服务时传 false，未变更的旧项留给后端核对 */
  completeCatalog?: boolean
  /** 本次校验面对的目标内核（草稿里的内核；缺省沿用智能体当前内核） */
  targetTypeId?: string | null
  /** 当前已保存的智能体内核：与 targetTypeId 不同表示草稿换核尚未保存 */
  savedTypeId?: string | null
}

/** 批量路由预览单批上限（与后端契约一致）。 */
export const MCP_ROUTE_PREVIEW_BATCH_LIMIT = 200

/** 「内核 ID + 服务 ID」的成对索引键。 */
export function mcpRoutePairKey(typeId: string, mcpServerId: string): string {
  return `${typeId}\u0001${mcpServerId}`
}

/** 静态路由预览的统一展示文案与 pill class。 */
export interface McpRouteStatus {
  label: string
  pillClass: '' | 'ok' | 'warn' | 'err' | 'brand'
  reason: string | null
  /** 是否明确不可用（blocked 或 can_add=false） */
  blocked: boolean
  /** 是否允许作为新候选加入（unknown reason_code 一律视为不可信任） */
  canAdd: boolean
  /** 未验证但允许兼容尝试 */
  unverified: boolean
  /** 未知 reason_code（界面只能显示「无法判断」） */
  unknown: boolean
}

/**
 * 把后端静态路由预览映射成统一文案 / class。
 *
 * 「未验证」只能是黄色提示，不能显示成绿色已验证；未知原因码回退「无法判断」。
 */
export function mcpRouteStatus(
  item: McpRoutePreviewItem | null | undefined,
): McpRouteStatus | null {
  if (!item) return null
  const rawReason = (item.reason ?? '').trim()
  const reason = rawReason || null
  const routeBlocked = item.route === 'blocked' || item.can_add === false
  const canAdd = item.can_add === true && item.route !== 'blocked'
  switch (item.reason_code) {
    case 'native_supported':
      return {
        label: '预计直连',
        pillClass: routeBlocked ? 'err' : 'ok',
        reason,
        blocked: routeBlocked,
        canAdd: canAdd && !routeBlocked,
        unverified: false,
        unknown: false,
      }
    case 'native_unverified':
      return {
        label: '未验证',
        pillClass: 'warn',
        reason: reason ?? '尚未验证这个组合，将按原配置兼容尝试。',
        blocked: routeBlocked,
        canAdd: canAdd && !routeBlocked,
        unverified: true,
        unknown: false,
      }
    case 'bridge_ready':
      return {
        label: '预计经本机桥接',
        pillClass: routeBlocked ? 'err' : 'brand',
        reason: reason ?? '预计经本机桥接，仅转发工具，连接时复核。',
        blocked: routeBlocked,
        canAdd: canAdd && !routeBlocked,
        unverified: false,
        unknown: false,
      }
    case 'no_mcp':
    case 'transport_unsupported':
    case 'identity_unverified':
    case 'source_mismatch':
    case 'unavailable':
    case 'internal_only':
      return {
        label: '不可用',
        pillClass: 'err',
        reason: reason ?? '当前内核无法直接使用这个组合。',
        blocked: true,
        canAdd: false,
        unverified: false,
        unknown: false,
      }
    default:
      return {
        label: '无法判断',
        pillClass: '',
        reason: reason ?? '无法判断（未知的预览结果）。',
        blocked: routeBlocked,
        canAdd: false,
        unverified: false,
        unknown: true,
      }
  }
}

/** 组件使用的「按服务 ID 索引」的预览状态。 */
export interface McpServerRoutePreviewState {
  items: Record<string, McpRoutePreviewItem | null | undefined>
  loading: boolean
  error: string | null
  retry?: () => void
}

export interface McpRoutePreviewOptions {
  /** 是否启用（例如没有目标内核或目录为空时关闭） */
  enabled?: boolean
  /**
   * 刷新签名：切换用户、修改服务、重扫、换内核、更新版本后由调用方改变它；
   * 变化即作废旧响应并重新请求。
   */
  refreshKey?: string | number | null
}

export interface McpRoutePreviewResult {
  /** 按 `type_id + mcp_server_id` 成对索引（见 `mcpRoutePairKey`） */
  items: Record<string, McpRoutePreviewItem>
  loading: boolean
  error: string | null
  /** 本次依赖下是否已拿到一份完整有效的预览 */
  ready: boolean
  retry: () => void
  get: (
    typeId: string | null | undefined,
    mcpServerId: string | null | undefined,
  ) => McpRoutePreviewItem | null
}

const EMPTY_ROUTE_PREVIEW_ITEMS: Record<string, McpRoutePreviewItem> = {}

/** 去重并固定顺序：同一组（内核, 服务）只请求一次，重排不触发重复请求。 */
function normalizeRoutePairs(pairs: readonly McpRoutePair[]): McpRoutePair[] {
  const unique = new Map<string, McpRoutePair>()
  for (const pair of pairs) {
    const typeId = pair?.type_id ?? ''
    const serverId = pair?.mcp_server_id ?? ''
    if (!typeId.trim() || !serverId.trim()) continue
    const key = mcpRoutePairKey(typeId, serverId)
    if (!unique.has(key)) unique.set(key, { type_id: typeId, mcp_server_id: serverId })
  }
  return [...unique.entries()]
    .sort(([left], [right]) => (left < right ? -1 : left > right ? 1 : 0))
    .map(([, pair]) => pair)
}

/**
 * 共享 MCP 路由预览 hook（桌面端 / 移动端 / 协作节点共用）。
 *
 * * 只缓存当前页面这一次有效请求：同一组（内核, 服务）+ 同一刷新签名不会重复请求；
 * * 请求按 200 对分批发出；任何一批失败都整体视为「未能检查」，不保留半份结果；
 * * 用请求序号丢弃迟到响应（切内核 / 改服务 / 重扫 / 换用户 / 卸载后旧响应不写回）。
 */
export function useMcpRoutePreview(
  pairs: readonly McpRoutePair[],
  options: McpRoutePreviewOptions = {},
): McpRoutePreviewResult {
  const enabled = options.enabled ?? true
  const normalizedPairs = normalizeRoutePairs(pairs)
  const pairsKey = normalizedPairs
    .map((pair) => mcpRoutePairKey(pair.type_id, pair.mcp_server_id))
    .join('\u0002')
  const pairsRef = useRef(normalizedPairs)
  pairsRef.current = normalizedPairs
  // 登录令牌变化（切换用户）也作为刷新签名的一部分；不展示、不落日志。
  const authKey = getAccessToken() ?? ''
  const externalKey =
    options.refreshKey === undefined || options.refreshKey === null
      ? ''
      : String(options.refreshKey)
  const requestSignature = `${authKey}\u0003${externalKey}\u0003${pairsKey}`
  const [attempt, setAttempt] = useState(0)
  const [state, setState] = useState<{
    signature: string
    items: Record<string, McpRoutePreviewItem>
    loading: boolean
    error: string | null
  }>({ signature: '\u0000', items: EMPTY_ROUTE_PREVIEW_ITEMS, loading: false, error: null })
  const sequenceRef = useRef(0)

  useEffect(() => {
    const seq = (sequenceRef.current += 1)
    const currentPairs = pairsRef.current
    if (!enabled || currentPairs.length === 0) {
      setState({
        signature: requestSignature,
        items: EMPTY_ROUTE_PREVIEW_ITEMS,
        loading: false,
        error: null,
      })
      return () => {
        if (sequenceRef.current === seq) sequenceRef.current += 1
      }
    }
    setState({
      signature: requestSignature,
      items: EMPTY_ROUTE_PREVIEW_ITEMS,
      loading: true,
      error: null,
    })
    void (async () => {
      try {
        const batches: McpRoutePair[][] = []
        for (let offset = 0; offset < currentPairs.length; offset += MCP_ROUTE_PREVIEW_BATCH_LIMIT) {
          batches.push(currentPairs.slice(offset, offset + MCP_ROUTE_PREVIEW_BATCH_LIMIT))
        }
        const results = await Promise.all(
          batches.map((batch) => api.previewMcpRoutes(batch)),
        )
        if (sequenceRef.current !== seq) return
        const indexed: Record<string, McpRoutePreviewItem> = {}
        for (const list of results) {
          for (const item of list) {
            if (!item?.type_id || !item.mcp_server_id) continue
            indexed[mcpRoutePairKey(item.type_id, item.mcp_server_id)] = item
          }
        }
        const incomplete = currentPairs.some(
          (pair) => !indexed[mcpRoutePairKey(pair.type_id, pair.mcp_server_id)],
        )
        if (incomplete) {
          setState({
            signature: requestSignature,
            items: EMPTY_ROUTE_PREVIEW_ITEMS,
            loading: false,
            error: '预览返回的结果不完整，请重试',
          })
          return
        }
        setState({
          signature: requestSignature,
          items: indexed,
          loading: false,
          error: null,
        })
      } catch (error) {
        if (sequenceRef.current !== seq) return
        setState({
          signature: requestSignature,
          items: EMPTY_ROUTE_PREVIEW_ITEMS,
          loading: false,
          error: describeError(error),
        })
      }
    })()
    return () => {
      // 依赖变化或卸载：递增序号使在途响应全部作废。
      if (sequenceRef.current === seq) sequenceRef.current += 1
    }
  }, [attempt, enabled, requestSignature])

  const current = state.signature === requestSignature
  const hasPairs = normalizedPairs.length > 0
  const active = enabled && hasPairs
  const items = active && current ? state.items : EMPTY_ROUTE_PREVIEW_ITEMS
  const loading = active ? (current ? state.loading : true) : false
  const error = active && current ? state.error : null
  const ready = active && current && !state.loading && !state.error
  const retry = useCallback(() => setAttempt((value) => value + 1), [])
  const get = useCallback(
    (typeId: string | null | undefined, mcpServerId: string | null | undefined) => {
      if (!typeId || !mcpServerId) return null
      return items[mcpRoutePairKey(typeId, mcpServerId)] ?? null
    },
    [items],
  )
  return { items, loading, error, ready, retry, get }
}

/** 从成对索引里取出某个目标内核下、按服务 ID 索引的预览状态。 */
export function routePreviewServerState(
  preview: Pick<McpRoutePreviewResult, 'items' | 'loading' | 'error' | 'retry'>,
  typeId: string | null | undefined,
  serverIds: Iterable<string>,
): McpServerRoutePreviewState {
  const items: Record<string, McpRoutePreviewItem> = {}
  if (typeId) {
    for (const serverId of serverIds) {
      const item = preview.items[mcpRoutePairKey(typeId, serverId)]
      if (item) items[serverId] = item
    }
  }
  return { items, loading: preview.loading, error: preview.error, retry: preview.retry }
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

/** 冲突消解策略：未指定时保留冲突并禁止全量保存。 */
export type McpBindingMergePreference = 'local' | 'latest'

/** 一次三方合并里检测到的冲突项。 */
export interface McpBindingMergeConflict {
  mcpServerId: string
  /** identity_conflict = 两边改成不同身份；delete_modify = 一边删除一边修改；add_conflict = 两边各自新增但身份不同 */
  kind: 'identity_conflict' | 'delete_modify' | 'add_conflict'
  /** 面向用户的差异说明（包含原基线 / 本地 / 最新值） */
  reason: string
  baseline: McpBindingDraft | null
  local: McpBindingDraft | null
  latest: McpBindingDraft | null
}

/** 三方合并结果：未确认冲突时 ok=false，不能直接提交全量保存。 */
export interface McpBindingMergeResult {
  /** 合并后的草稿；unresolved 为 true 时仅用于展示，不可直接作为全量提交 */
  merged: McpBindingDraft[]
  /** 检测到的冲突项（即使通过 prefer 消解也保留，便于展示差异） */
  conflicts: McpBindingMergeConflict[]
  /** 是否仍有未确认的冲突 */
  unresolved: boolean
  /** 是否可直接提交（!unresolved） */
  ok: boolean
  preference: McpBindingMergePreference | null
}

/** 保存冲突时保留的三份快照，供用户确认「采用本地」或「采用最新」。 */
export interface McpBindingConflictState {
  baseline: McpBindingDraft[]
  local: McpBindingDraft[]
  latest: McpBindingDraft[]
  revision: number
  conflicts: McpBindingMergeConflict[]
  /** 无冲突项已合并、冲突项暂按本地展示的草稿；确认前禁止全量保存 */
  merged: McpBindingDraft[]
}

function cloneBindingDraft(item: McpBindingDraft | null): McpBindingDraft | null {
  return item ? { mcpServerId: item.mcpServerId, identityId: item.identityId ?? null } : null
}

function bindingIdentity(item: McpBindingDraft | null): string | null {
  return item ? item.identityId ?? null : null
}

function formatBindingValue(item: McpBindingDraft | null): string {
  if (!item) return '已删除'
  return item.identityId ? `身份 ${item.identityId}` : '不指定身份'
}

function bindingsToMap(items: readonly McpBindingDraft[]): Map<string, McpBindingDraft> {
  const map = new Map<string, McpBindingDraft>()
  for (const item of items) {
    if (!item?.mcpServerId) continue
    map.set(item.mcpServerId, cloneBindingDraft(item) as McpBindingDraft)
  }
  return map
}

/**
 * 服务端版本更新（409 且版本号不同）后的三方合并。
 *
 * * 他人新增且本端未改的服务保留（不能因为本端全量提交就删掉）；
 * * 本地删除的服务若服务端未改，则保持删除；本地新增的服务若服务端未改，则保留；
 * * 同一服务两边改成不同身份、或一边删一边改、或两边各自新增为不同身份，列为冲突；
 * * 未传 prefer 时冲突未消解，`ok=false`，调用方必须禁止全量保存并让用户确认；
 * * 传入 prefer 后按策略处理冲突项，无冲突的合并结果仍保留。
 */
export function threeWayMergeBindings(
  baseline: readonly McpBindingDraft[],
  local: readonly McpBindingDraft[],
  latest: readonly McpBindingDraft[],
  options: { prefer?: McpBindingMergePreference | null } = {},
): McpBindingMergeResult {
  const preference = options.prefer ?? null
  const baselineMap = bindingsToMap(baseline)
  const localMap = bindingsToMap(local)
  const latestMap = bindingsToMap(latest)
  const order: string[] = []
  const seen = new Set<string>()
  for (const list of [baseline, local, latest]) {
    for (const item of list) {
      const id = item?.mcpServerId
      if (!id || seen.has(id)) continue
      seen.add(id)
      order.push(id)
    }
  }

  const resolved = new Map<string, McpBindingDraft | null>()
  const conflicts: McpBindingMergeConflict[] = []
  const sameIdentity = (left: McpBindingDraft | null, right: McpBindingDraft | null) =>
    bindingIdentity(left) === bindingIdentity(right)
  const recordConflict = (
    mcpServerId: string,
    kind: McpBindingMergeConflict['kind'],
    base: McpBindingDraft | null,
    loc: McpBindingDraft | null,
    lat: McpBindingDraft | null,
  ) => {
    const reason =
      kind === 'identity_conflict'
        ? `本地与最新版本把同一项改成了不同身份（原基线：${formatBindingValue(base)}；本地：${formatBindingValue(loc)}；最新：${formatBindingValue(lat)}）`
        : kind === 'delete_modify'
          ? `本地与最新版本对同一项做了删除/修改的冲突（原基线：${formatBindingValue(base)}；本地：${formatBindingValue(loc)}；最新：${formatBindingValue(lat)}）`
          : `本地与最新版本同时新增了同一服务但身份不同（本地：${formatBindingValue(loc)}；最新：${formatBindingValue(lat)}）`
    conflicts.push({
      mcpServerId,
      kind,
      reason,
      baseline: cloneBindingDraft(base),
      local: cloneBindingDraft(loc),
      latest: cloneBindingDraft(lat),
    })
    if (preference === 'local') resolved.set(mcpServerId, cloneBindingDraft(loc))
    else if (preference === 'latest') resolved.set(mcpServerId, cloneBindingDraft(lat))
    else resolved.set(mcpServerId, cloneBindingDraft(loc))
  }

  for (const id of order) {
    const base = baselineMap.get(id) ?? null
    const loc = localMap.get(id) ?? null
    const lat = latestMap.get(id) ?? null
    if (base) {
      if (loc && lat) {
        if (sameIdentity(loc, lat)) resolved.set(id, cloneBindingDraft(loc))
        else if (sameIdentity(loc, base)) resolved.set(id, cloneBindingDraft(lat))
        else if (sameIdentity(lat, base)) resolved.set(id, cloneBindingDraft(loc))
        else recordConflict(id, 'identity_conflict', base, loc, lat)
      } else if (loc && !lat) {
        if (sameIdentity(loc, base)) resolved.set(id, null)
        else recordConflict(id, 'delete_modify', base, loc, lat)
      } else if (!loc && lat) {
        if (sameIdentity(lat, base)) resolved.set(id, null)
        else recordConflict(id, 'delete_modify', base, loc, lat)
      } else {
        resolved.set(id, null)
      }
    } else if (loc && lat) {
      if (sameIdentity(loc, lat)) resolved.set(id, cloneBindingDraft(loc))
      else recordConflict(id, 'add_conflict', base, loc, lat)
    } else if (loc) {
      resolved.set(id, cloneBindingDraft(loc))
    } else if (lat) {
      resolved.set(id, cloneBindingDraft(lat))
    } else {
      resolved.set(id, null)
    }
  }

  const merged: McpBindingDraft[] = []
  for (const id of order) {
    const item = resolved.get(id) ?? null
    if (item) merged.push(item)
  }
  const unresolved = conflicts.length > 0 && preference === null
  return { merged, conflicts, unresolved, ok: !unresolved, preference }
}

/** 语义化别名：冲突刷新后合并草稿。 */
export function mergeBindingDraftOnConflict(
  baseline: readonly McpBindingDraft[],
  local: readonly McpBindingDraft[],
  latest: readonly McpBindingDraft[],
  options: { prefer?: McpBindingMergePreference | null } = {},
): McpBindingMergeResult {
  return threeWayMergeBindings(baseline, local, latest, options)
}

/** 保存 MCP 分配时提交给接口的完整参数（含期望内核标识）。 */
export interface AgentMcpBindingsSaveRequest {
  agentId: string
  bindings: AgentMcpBinding[]
  expectedRevision: number
  confirmMemorySwitch: boolean
  /** 当前已保存的内核标识：后端事务中核对，避免换核草稿按旧内核落库 */
  expectedTypeId: string
}

/** 组装保存参数（纯函数，便于测试期望内核标识与载荷）。 */
export function buildAgentMcpBindingsSaveRequest(params: {
  agentId: string
  draft: McpBindingDraft[]
  expectedRevision: number
  expectedTypeId: string
  confirmMemorySwitch?: boolean
}): AgentMcpBindingsSaveRequest {
  return {
    agentId: params.agentId,
    bindings: toAgentBindingsPayload(params.draft),
    expectedRevision: params.expectedRevision,
    confirmMemorySwitch: Boolean(params.confirmMemorySwitch),
    expectedTypeId: params.expectedTypeId,
  }
}

/**
 * 区分 409 的类型：版本号变化才算版本冲突（需要三方合并），
 * 版本未变属于普通业务 409（例如期望内核已变化 / 需要二次确认），不做变基合并。
 */
export function classifyMcpSaveConflict(
  baseRevision: number,
  freshRevision: number,
): 'version' | 'business' {
  return (freshRevision ?? 0) !== (baseRevision ?? 0) ? 'version' : 'business'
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
  const previewChecked = context.routePreviewByServer !== undefined
  const targetChanged = Boolean(
    context.targetTypeId &&
      context.savedTypeId &&
      context.targetTypeId !== context.savedTypeId,
  )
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

    if (targetChanged && !unchanged) {
      // 草稿切到另一个内核但内核切换尚未保存：MCP 预览按目标内核算，落库仍会按已保存内核。
      // 此时只允许预览与解绑/移除已有项，新增或改身份必须等内核切换保存成功后再做。
      push({
        mcpServerId: serverId,
        identityId,
        message: baselineMap.has(serverId)
          ? '当前草稿内核已切换但尚未保存：请先保存内核切换，再更换身份；当前可预览与解绑已有项'
          : '当前草稿内核已切换但尚未保存：请先保存内核切换，再新增 MCP 服务；当前可预览与解绑已有项',
        blocking: true,
      })
      continue
    }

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

    const preview = context.routePreviewByServer?.[serverId] ?? null
    const previewStatus = mcpRouteStatus(preview)
    const previewAllowsAdd = Boolean(previewStatus?.canAdd)
    const isScannedMismatch = Boolean(
      preview?.reason_code === 'source_mismatch' ||
        (server.type_id &&
          context.targetTypeId &&
          server.type_id !== context.targetTypeId),
    )
    const previewMissingMessage = (() => {
      if (!previewChecked || preview) return null
      if (context.routePreviewLoading) {
        return `正在检查「${server.name}」的路由预览，请稍候…`
      }
      if (context.routePreviewError) {
        return `未能检查「${server.name}」的路由预览（${context.routePreviewError}），请重试后再新增`
      }
      return `未能检查「${server.name}」的路由预览，请重试后再新增`
    })()

    if (server.auth_mode !== 'identity') {
      if (identityId) {
        push({
          mcpServerId: serverId,
          identityId,
          message: `「${server.name}」不是独立身份服务，不能指定身份`,
          blocking: true,
        })
      }
      if (previewMissingMessage && !unchanged) {
        push({
          mcpServerId: serverId,
          identityId,
          message: previewMissingMessage,
          blocking: true,
        })
        continue
      }
      if (previewStatus) {
        if (!previewAllowsAdd) {
          if (unchanged) {
            push({
              mcpServerId: serverId,
              identityId,
              message: isScannedMismatch
                ? `「${server.name}」切换后移除扫描项：${previewStatus.reason}`
                : `「${server.name}」保留但本轮不可用：${previewStatus.reason}`,
              blocking: false,
            })
          } else {
            push({
              mcpServerId: serverId,
              identityId,
              message: `「${server.name}」无法新增：${previewStatus.reason}`,
              blocking: true,
            })
          }
        } else if (previewStatus.unverified) {
          push({
            mcpServerId: serverId,
            identityId,
            message: `「${server.name}」未验证：${previewStatus.reason}`,
            blocking: false,
          })
        }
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

    if (previewMissingMessage && !unchanged) {
      push({
        mcpServerId: serverId,
        identityId,
        message: previewMissingMessage,
        blocking: true,
      })
      continue
    }

    let effectiveSupport = context.agentIdentitySupport
    let effectiveReason = context.agentIdentityReason
    if (preview && previewStatus) {
      const identityCapabilityBlocked =
        !previewAllowsAdd &&
        (preview.reason_code === 'identity_unverified' || preview.reason_code === 'no_mcp')
      if (!previewAllowsAdd) {
        if (identityCapabilityBlocked) {
          push({
            mcpServerId: serverId,
            identityId,
            message: unchanged
              ? `「${server.name}」需先解绑身份：${previewStatus.reason}`
              : `「${server.name}」无法新增：${previewStatus.reason}`,
            blocking: true,
          })
          continue
        }
        if (unchanged) {
          push({
            mcpServerId: serverId,
            identityId,
            message: isScannedMismatch
              ? `「${server.name}」切换后移除扫描项：${previewStatus.reason}`
              : `「${server.name}」保留但本轮不可用：${previewStatus.reason}`,
            blocking: false,
          })
        } else {
          push({
            mcpServerId: serverId,
            identityId,
            message: `「${server.name}」无法新增：${previewStatus.reason}`,
            blocking: true,
          })
          continue
        }
      } else if (preview.route === 'direct') {
        // 后端对独立身份只会给 direct（已支持）；以最新预览为准，避免拿旧内核字段误判。
        effectiveSupport = 'supported'
        effectiveReason = null
      }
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
      agentIdentitySupport: effectiveSupport,
      agentIdentityReason: effectiveReason,
      allowExisting: unchanged,
    })
    if (reason) {
      push({ mcpServerId: serverId, identityId, message: `「${server.name}」${reason}`, blocking: true })
      continue
    }
    if (previewStatus?.unverified) {
      push({
        mcpServerId: serverId,
        identityId,
        message: `「${server.name}」未验证：${previewStatus.reason}`,
        blocking: false,
      })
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
export interface McpRouteBindingNotice {
  mcpServerId: string
  kind: 'keep_unavailable' | 'remove_scanned' | 'unbind_identity'
  message: string
  blocking: boolean
}

export function useAgentMcpAssignment(
  agent: AgentProfile,
  onSaved: () => Promise<void>,
  options: {
    /** 草稿里的目标内核（可能尚未保存）；缺省沿用智能体当前内核 */
    targetTypeId?: string | null
    /** 额外刷新签名（例如目录重扫 / 服务变更 / 页面刷新） */
    previewRefreshKey?: string | number | null
  } = {},
) {
  const [servers, setServers] = useState<McpServer[]>([])
  const [types, setTypes] = useState<AgentType[]>([])
  const [catalogRevision, setCatalogRevision] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [staleNotice, setStaleNotice] = useState<string | null>(null)
  const [baseline, setBaseline] = useState<McpBindingDraft[]>(() => fromAgent(agent))
  const [draft, setDraft] = useState<McpBindingDraft[]>(() => fromAgent(agent))
  const [baseRevision, setBaseRevision] = useState<number>(agent.mcp_revision ?? 0)
  const [consistent, setConsistent] = useState<boolean>(() => assignmentConsistent(agent))
  const [mergeConflict, setMergeConflict] = useState<McpBindingConflictState | null>(null)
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
      setCatalogRevision((value) => value + 1)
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
      setMergeConflict(null)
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
    setMergeConflict(null)
    agentIdRef.current = agent.id
    setStaleNotice(null)
  }, [agent.id, agent.mcp_revision, agent.mcp_servers, agent.mcp_ids, agent, onSaved])

  const targetTypeId =
    (options.targetTypeId ?? agent.type_id ?? '').trim() || agent.type_id
  const sameAsSavedType = targetTypeId === agent.type_id
  const selected = types.find((type) => type.id === targetTypeId) ?? null
  const supportsMcp = !!selected?.capabilities.mcp
  const assignable = useMemo(
    () =>
      servers.filter(
        (server) =>
          server.assignable !== false &&
          (!server.type_id || server.type_id === targetTypeId),
      ),
    [servers, targetTypeId],
  )
  const otherMcp = useMemo(
    () =>
      servers.filter(
        (server) =>
          server.assignable !== false &&
          Boolean(server.type_id) &&
          server.type_id !== targetTypeId,
      ).length,
    [servers, targetTypeId],
  )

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

  const previewPairs = useMemo(() => {
    const ids = new Set<string>()
    const known = new Set(servers.map((server) => server.id))
    for (const server of assignable) ids.add(server.id)
    for (const item of draft) {
      // 目录里已删除 / 不可见的旧 ID 不送进预览（后端会整批 404），
      // 留给 validateDraft 报「已不在 MCP 目录中」。
      if (known.has(item.mcpServerId)) ids.add(item.mcpServerId)
    }
    if (!targetTypeId) return []
    return [...ids].map((id) => ({ type_id: targetTypeId, mcp_server_id: id }))
  }, [assignable, draft, servers, targetTypeId])
  const serversFingerprint = useMemo(
    () =>
      servers
        .map(
          (server) =>
            `${server.id}:${server.enabled ? 1 : 0}:${server.available ? 1 : 0}:` +
            `${server.transport}:${server.auth_mode}:${server.endpoint_revision}:` +
            `${server.type_id ?? ''}:${server.assignable === false ? 0 : 1}:` +
            `${server.builtin_key ?? ''}`,
        )
        .join('|'),
    [servers],
  )
  const routePreview = useMcpRoutePreview(previewPairs, {
    enabled: Boolean(targetTypeId) && servers.length > 0,
    refreshKey:
      `${targetTypeId}|${agent.mcp_revision ?? 0}|${catalogRevision}|` +
      `${serversFingerprint}|${String(options.previewRefreshKey ?? '')}`,
  })
  const routePreviewByServer = useMemo(() => {
    const map: Record<string, McpRoutePreviewItem> = {}
    if (targetTypeId) {
      for (const server of servers) {
        const item = routePreview.items[mcpRoutePairKey(targetTypeId, server.id)]
        if (item) map[server.id] = item
      }
    }
    return map
  }, [routePreview.items, servers, targetTypeId])
  // 选择器除了目标内核候选，还要保留草稿里已绑定的旧项（例如切换内核前的只读扫描项），
  // 让用户能在同一处取消勾选；不要因为过滤候选就隐藏已绑定项。
  const pickerServers = useMemo(() => {
    const merged = new Map(assignable.map((server) => [server.id, server]))
    const known = new Map(servers.map((server) => [server.id, server]))
    for (const item of draft) {
      if (merged.has(item.mcpServerId)) continue
      const server = known.get(item.mcpServerId)
      if (server) merged.set(server.id, server)
    }
    return [...merged.values()]
  }, [assignable, draft, servers])

  const validation = useMemo(
    () =>
      validateDraft(draft, {
        servers,
        identitiesByServer: identityLists.identitiesByServer,
        identityLoadingByServer: identityLists.loadingByServer,
        identityErrorsByServer: identityLists.errorsByServer,
        routePreviewByServer,
        routePreviewLoading: routePreview.loading,
        routePreviewError: routePreview.error,
        targetTypeId,
        savedTypeId: agent.type_id,
        agentId: agent.id,
        baseline,
        // 目标内核与已保存内核不同时，旧智能体的身份支持字段不再可信；
        // 由目标内核的路由预览决定，预览未完成时按「未知」保守处理。
        agentIdentitySupport: sameAsSavedType ? agent.mcp_identity_support : undefined,
        agentIdentityReason: sameAsSavedType ? agent.mcp_identity_reason : null,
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
      routePreview.error,
      routePreview.loading,
      routePreviewByServer,
      sameAsSavedType,
      servers,
      targetTypeId,
      agent.type_id,
    ],
  )
  const routeNotices = useMemo<McpRouteBindingNotice[]>(() => {
    const notices: McpRouteBindingNotice[] = []
    if (!routePreviewByServer) return notices
    for (const item of draft) {
      const preview = routePreviewByServer[item.mcpServerId]
      if (!preview) continue
      const status = mcpRouteStatus(preview)
      if (!status || status.canAdd) continue
      const isExisting = baseline.some(
        (base) =>
          base.mcpServerId === item.mcpServerId &&
          (base.identityId ?? null) === (item.identityId ?? null),
      )
      if (!isExisting) continue
      const server = servers.find((entry) => entry.id === item.mcpServerId)
      const name = server?.name ?? item.mcpServerId
      const scannedMismatch = Boolean(
        preview.reason_code === 'source_mismatch' ||
          (server?.type_id && server.type_id !== targetTypeId),
      )
      if (scannedMismatch) {
        notices.push({
          mcpServerId: item.mcpServerId,
          kind: 'remove_scanned',
          message: `「${name}」切换后移除扫描项：${status.reason}`,
          blocking: false,
        })
      } else if (
        (server?.auth_mode === 'identity' || Boolean(item.identityId)) &&
        (preview.reason_code === 'identity_unverified' || preview.reason_code === 'no_mcp')
      ) {
        notices.push({
          mcpServerId: item.mcpServerId,
          kind: 'unbind_identity',
          message: `「${name}」需先解绑身份：${status.reason}`,
          blocking: true,
        })
      } else {
        notices.push({
          mcpServerId: item.mcpServerId,
          kind: 'keep_unavailable',
          message: `「${name}」保留但本轮不可用：${status.reason}`,
          blocking: false,
        })
      }
    }
    return notices
  }, [baseline, draft, routePreviewByServer, servers, targetTypeId])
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
        setMergeConflict(null)
        setStaleNotice(null)
      } else {
        wasConsistentRef.current = false
        setMergeConflict(null)
        setError('MCP 分配数据仍不一致，已禁止覆盖，请刷新页面后重试')
      }
      await onSaved()
    } catch (e) {
      setError(describeError(e))
    }
  }, [agent.id, onSaved])

  const resolveMergeConflict = useCallback(
    (preference: McpBindingMergePreference) => {
      if (!mergeConflict) return
      const result = threeWayMergeBindings(
        mergeConflict.baseline,
        mergeConflict.local,
        mergeConflict.latest,
        { prefer: preference },
      )
      setDraft(result.merged)
      setBaseline(mergeConflict.latest)
      setBaseRevision(mergeConflict.revision)
      setMergeConflict(null)
      setError(null)
      setStaleNotice(
        preference === 'local'
          ? '已按「采用本地」处理冲突项，无冲突的他人新增项仍保留；请核对后再次保存。'
          : '已按「采用最新」处理冲突项，无冲突的本地修改仍保留；请核对后再次保存。',
      )
    },
    [mergeConflict],
  )

  const save = useCallback(async () => {
    if (savingRef.current) return
    if (mergeConflict) {
      setError('存在未确认的合并冲突，请先选择「采用本地」或「采用最新」后再保存')
      return
    }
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
      const request = buildAgentMcpBindingsSaveRequest({
        agentId: agent.id,
        draft,
        expectedRevision: baseRevision,
        expectedTypeId: agent.type_id,
        confirmMemorySwitch: confirmMemory,
      })
      const result = await api.setAgentMcpBindings(
        request.agentId,
        request.bindings,
        request.expectedRevision,
        request.confirmMemorySwitch,
        request.expectedTypeId,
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
      setMergeConflict(null)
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
          const latest = fromAgent(fresh)
          const freshRevision = fresh.mcp_revision ?? 0
          appliedKeyRef.current = `${fresh.id}:${freshRevision}`
          agentIdRef.current = fresh.id
          wasConsistentRef.current = true
          setConsistent(true)
          if (classifyMcpSaveConflict(baseRevision, freshRevision) === 'version') {
            // 版本冲突：保留原基线、最新服务端值与本地草稿做三方合并，
            // 不自动用最新数据覆盖本地，也不自动重放保存。
            const originalBaseline = baselineRef.current.map((item) => ({ ...item }))
            const localDraft = draftRef.current.map((item) => ({ ...item }))
            const merge = threeWayMergeBindings(originalBaseline, localDraft, latest)
            setBaseline(latest)
            setBaseRevision(freshRevision)
            setDraft(merge.merged)
            if (merge.unresolved) {
              setMergeConflict({
                baseline: originalBaseline,
                local: localDraft,
                latest,
                revision: freshRevision,
                conflicts: merge.conflicts,
                merged: merge.merged,
              })
              setStaleNotice(
                '保存冲突：服务端 MCP 分配版本已更新且存在冲突项；已保留原基线、最新服务端值与本地草稿，请先选择「采用本地」或「采用最新」确认后再保存（未自动重试）。',
              )
              setError(
                `${describeError(e)} · 存在需确认的合并冲突，确认前不会提交全量保存（未自动重试）`,
              )
            } else {
              setMergeConflict(null)
              setStaleNotice(
                '保存冲突：服务端 MCP 分配版本已更新，已按无冲突三方合并保留他人新增项与本地增删；当前草稿为合并结果，请核对后再次保存（未自动重试）。',
              )
              setError(
                `${describeError(e)} · 已合并无冲突修改并保留最新版本，请核对后再次保存（未自动重试）`,
              )
            }
          } else {
            // 版本未变的普通业务 409（例如期望内核已变化 / 需要二次确认）：
            // 不做变基合并，刷新最新读模型并保留本地草稿，不自动覆盖新版本。
            setBaseline(latest)
            setBaseRevision(freshRevision)
            setMergeConflict(null)
            const typeChanged = fresh.type_id !== agent.type_id
            setStaleNotice(
              '保存被拒绝（普通业务冲突，非版本过期）：当前本地草稿已保留，未做变基合并、未自动覆盖服务端最新值' +
                (typeChanged
                  ? `；服务端内核已变为「${fresh.type_name ?? fresh.type_id}」，请核对后再保存`
                  : '') +
                '。',
            )
            setError(
              `${describeError(e)} · 当前草稿已保留，未自动重试；请核对最新状态后再保存，或点「重新读取」放弃草稿`,
            )
          }
          await identityLists.reloadMany(identityServerIds)
          void onSaved().catch(() => undefined)
        } else if (fresh) {
          // 读回的最新分配自身不一致：不能拿它当可编辑基准，禁止继续覆盖。
          appliedKeyRef.current = ''
          wasConsistentRef.current = false
          setConsistent(false)
          setError(
            `${describeError(e)} · 最新 MCP 分配数据不一致，已禁止继续写入；当前本地草稿已保留，请点「重新读取」恢复`,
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
    mergeConflict,
    onSaved,
    servers,
    validation,
  ])

  const canSave =
    consistent && dirty && !saving && !loading && validation.ok && !mergeConflict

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
    pickerServers,
    otherMcp,
    targetTypeId,
    routePreview,
    routePreviewByServer,
    routeNotices,
    identityLists,
    mergeConflict,
    resolveMergeConflict,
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
