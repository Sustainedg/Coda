/**
 * 工单看板的**纯视图模型**：把一次运行的「工单 + 步骤」折成三栏看板需要的一切。
 *
 * 桌面端（`components/TicketBoard`）与移动端（`mobile/pages/MobileTicketBoardPage`）共用这份计算，
 * 于是「谁把什么交给了谁」「什么算越权」「徽章取哪种色」只有一处定义，两端只各写自己的布局与交互。
 * 本模块不碰 DOM、不发请求、不读全局状态。
 *
 * 数据来源与后端一致：工单来自 `collab_tickets`，流转来自 `collab_steps`（一步一行）；
 * 越权提示直接读 `step.audit` —— 就是后端 `collab/execution.py:audit_diff()` 的返回。
 */
import { ACTIONS, ticketStateMeta } from './collabDraft'
import { stepHasOutput, stepStatusHint } from './collabProgress'
import { type LiveStep } from './collabStream'
import { summarizeUsage } from './usage'
import type {
  CollabDuty,
  CollabGraph,
  CollabStep,
  CollabTicket,
  CollabTicketAction,
  CollabWorkspaceScope,
  AgentProfile,
  MessagePart,
} from './types'

/* ------------------------------------------------------------------ *
 * 徽章语义：动作 / 工单状态 / 审计结论
 * ------------------------------------------------------------------ */

/** 时间线上一条动作的徽章取值；`error` 是运行态、`note` 是没有动作的普通记录、`user` 是用户自己。 */
export type BoardEntryTone = CollabTicketAction | 'error' | 'note' | 'user'

/** 图例（右栏「动作徽章」那排）与徽章配色都用这个顺序，改这里就两端一起改。 */
export const BOARD_TONES: BoardEntryTone[] = [
  'delegate', 'submit', 'review', 'done', 'ask_user', 'escalate', 'reject', 'error', 'note', 'user',
]

/** 动作短语来自 `collabDraft.ACTIONS`（形如 `delegate 派发`），这里只取中文那半截。 */
function shortActionLabel(action: CollabTicketAction): string {
  const found = ACTIONS.find((item) => item.value === action)
  if (!found) return action
  return found.label.split(' ').pop() || found.label
}

/** 徽章上的字：短、能一眼分辨。 */
export const BOARD_TONE_LABEL: Record<BoardEntryTone, string> = {
  delegate: shortActionLabel('delegate'),
  submit: shortActionLabel('submit'),
  review: shortActionLabel('review'),
  done: shortActionLabel('done'),
  ask_user: shortActionLabel('ask_user'),
  escalate: shortActionLabel('escalate'),
  reject: shortActionLabel('reject'),
  error: '出错',
  note: '记录',
  user: '你',
}

/** 工单状态徽章（显示词汇的单一来源在 `collabDraft.TICKET_STATES`）。 */
export function boardStateMeta(state: string): { label: string; pill: string } {
  return ticketStateMeta(state)
}

/** 审计结论的档位：`ok` 没动、`info` 正常改动、`violation` 越权、`none` 没有工作目录。 */
export type BoardAuditTone = 'ok' | 'info' | 'violation' | 'none'

export interface BoardAudit {
  checked: boolean
  unchanged: boolean
  count: number
  added: string[]
  modified: string[]
  removed: string[]
}

export interface BoardAuditView {
  tone: BoardAuditTone
  text: string
  files: string[]
}

/* ------------------------------------------------------------------ *
 * 视图模型
 * ------------------------------------------------------------------ */

/** 岗位头像的完整字段（与 `AgentAvatar` 一致：自定义图 > 头像包 > 按 id 兜底）。 */
export interface BoardFace {
  /** 老的 emoji 字段（已下线，仅作兜底挑头像包的种子） */
  avatar: string
  /** 内置头像包编号；有值渲染 /avatars/<它>.webp */
  avatarPreset?: string | null
  /** 自定义头像文件名；有值取 /api/agents/{id}/avatar */
  avatarFile?: string | null
  /** 智能体 id：取自定义图要用 */
  agentId?: string | null
}

export interface BoardEntry extends BoardFace {
  id: string
  /** 发起这一轮的节点 key；用户自己的发言是 `user` */
  roleKey: string
  agentLabel: string
  duty: string
  tone: BoardEntryTone
  /** 动作徽章上的字（来自 `BOARD_TONE_LABEL`，这里摊平，方便模板直接用） */
  toneLabel: string
  /** 交接的接收方（只有 delegate 有） */
  targetKey: string
  targetLabel: string
  title: string
  detail: string
  at: string
  tokens: number
  durationMs: number
  /** 该节点在本次协作里的工作目录作用域 */
  scope: CollabWorkspaceScope | null
  audit: BoardAudit | null
  auditView: BoardAuditView | null
  /** 只读节点却改了工作目录 */
  violation: boolean
  artifacts: string[]
  error: string
  /** 返工第几轮（工单当前轮次，用于卡片角标） */
  round: number
  /**
   * 这一步 split 拆出的子工单（点卡片跳到对应子工单看明细）。
   * 只在「这一步把当前工单拆成了子工单」时有值：子工单的 `parent_ticket_id`
   * 指向当前工单、且创建时间紧跟着这一步（同一轮派发在秒级内完成）。
   */
  splitChildren: BoardSplitChild[]
}

/** split 步骤挂的子工单缩略卡：标题 + 持有者 + 状态，点击跳转到它。 */
export interface BoardSplitChild {
  id: string
  title: string
  holderLabel: string
  holderFace: BoardFace
  state: string
  stateLabel: string
  statePill: string
}

export interface BoardBriefSection {
  key: string
  label: string
  items: string[]
}

export interface BoardTicket {
  id: string
  title: string
  state: string
  stateLabel: string
  statePill: string
  /** 子工单在列表里的缩进层级（0 = 根工单） */
  depth: number
  parentTicketId: string | null
  holderKey: string
  holderLabel: string
  /** 当前处理人的完整头像（同 `BoardFace`，与智能体设定同步） */
  holderFace: BoardFace
  holderDuty: string
  ownerLabel: string
  round: number
  maxRounds: number
  entries: BoardEntry[]
  brief: BoardBriefSection[]
  reviewComment: string
  verdict: string
  escalation: { from: string; reason: string; need: string; hops: string[] } | null
  summary: string
  artifacts: { key: string; label: string }[]
  stats: { steps: number; handoffs: number; violations: number; tokens: number }
}

export interface BoardTotals {
  tickets: number
  steps: number
  handoffs: number
  violations: number
  tokens: number
}

export interface BoardModel {
  tickets: BoardTicket[]
  totals: BoardTotals
  /** 默认选中：最需要人介入的那张（卡住的 → 返工中 → 待审查 → 根工单 → 第一张） */
  focusedId: string | null
}

export interface BuildBoardArgs {
  tickets: CollabTicket[]
  steps: CollabStep[]
  /** 本次运行的协作图（取节点的作用域 / 岗位） */
  graph?: CollabGraph | null
  agents: AgentProfile[]
  /** 把节点 key 翻成人看的智能体名（各端文案不同：桌面用节点标签，移动端也一样传） */
  nodeLabel: (key: string) => string
}

/** 岗位的默认工作目录作用域（与后端 `NodeSpec.workspace_scope` 的默认值一致）。 */
const DEFAULT_SCOPE_BY_DUTY: Record<string, CollabWorkspaceScope> = {
  coordinator: 'none',
  engineer: 'write',
  reviewer: 'read',
}

/** 节点的生效作用域：显式配置优先，否则按岗位取默认；都没有就返回 null（不显示这一栏）。 */
export function boardScopeOf(
  node: { duty?: CollabDuty | string; workspace_scope?: CollabWorkspaceScope | null } | undefined,
  duty: string,
): CollabWorkspaceScope | null {
  if (node?.workspace_scope) return node.workspace_scope
  return DEFAULT_SCOPE_BY_DUTY[node?.duty ?? duty] ?? null
}

/**
 * 把一步的审计结论翻成界面上一句话。
 *
 * 判定顺序：没作用域 → 不显示；没采集到指纹 → 中性；**只读节点改了东西 → 越权（红）**；
 * 可写节点的改动 → 中性提示。只读判定只看作用域，不看岗位，避免「审查者配了 write」被误标。
 */
export function auditViewOf(
  scope: CollabWorkspaceScope | null,
  audit: BoardAudit | null,
): BoardAuditView | null {
  if (!scope) return null
  // 协调者这类节点拿不到共享工作目录，但会分到一个一次性空目录 —— 它同样有指纹审计，
  // 只是写进去不算越权，所以这里只作中性说明，不吓人。
  if (scope === 'none') {
    if (!audit || !audit.checked) return { tone: 'none', text: '未分配共享工作目录', files: [] }
    if (audit.unchanged) return { tone: 'ok', text: '未分配共享工作目录 · 一次性目录未被改动', files: [] }
    return {
      tone: 'info',
      text: `一次性目录 ${audit.count} 个文件变更（不算越权）`,
      files: [...audit.added, ...audit.modified, ...audit.removed],
    }
  }

  const scopeLabel = scope === 'read' ? '只读节点' : '可写节点'
  if (!audit || !audit.checked) return { tone: 'none', text: `${scopeLabel} · 未采集工作目录指纹`, files: [] }
  if (audit.unchanged) return { tone: 'ok', text: `${scopeLabel} · 工作目录未被改动`, files: [] }

  const files = [...audit.added, ...audit.modified, ...audit.removed]
  if (scope === 'read') return { tone: 'violation', text: `越权：只读节点改动了 ${audit.count} 个文件`, files }
  return { tone: 'info', text: `工作目录 ${audit.count} 个文件变更`, files }
}

/* ------------------------------------------------------------------ *
 * 原始字段的宽容解析（后端契约是宽松的，界面不能因此崩）
 * ------------------------------------------------------------------ */

function asStringList(value: unknown): string[] {
  if (Array.isArray(value)) return value.map((item) => String(item)).filter(Boolean)
  if (typeof value === 'string' && value.trim()) return [value]
  return []
}

function asAudit(value: unknown): BoardAudit | null {
  if (!value || typeof value !== 'object') return null
  const record = value as Record<string, unknown>
  if (record.checked !== true) return null
  const added = asStringList(record.added)
  const modified = asStringList(record.modified)
  const removed = asStringList(record.removed)
  const count = typeof record.count === 'number' ? record.count : added.length + modified.length + removed.length
  return {
    checked: true,
    unchanged: record.unchanged === true || count === 0,
    count,
    added,
    modified,
    removed,
  }
}

/**
 * 产出物：协议允许写字符串，后端会把它规整成 `{kind: 'file', path}`；
 * 两种都要认，不能让界面出现 `[object Object]`。
 */
function asArtifacts(value: unknown): { key: string; label: string }[] {
  if (!Array.isArray(value)) return []
  const items: { key: string; label: string }[] = []
  value.forEach((item, index) => {
    if (typeof item === 'string' && item.trim()) {
      items.push({ key: `${index}-${item}`, label: item })
      return
    }
    if (item && typeof item === 'object') {
      const record = item as Record<string, unknown>
      const path = record.path ?? record.name ?? record.url
      if (typeof path === 'string' && path.trim()) {
        const kind = typeof record.kind === 'string' ? record.kind : ''
        items.push({ key: `${index}-${path}`, label: kind && kind !== 'file' ? `${path}（${kind}）` : path })
      }
    }
  })
  return items
}

/** 一步里调用过的工具名（后端已从 parts 提取好、去重限量——看板不展示完整工具流水）。 */
function toolNamesOf(step: CollabStep): string[] {
  return step.tool_names ?? []
}

/* ------------------------------------------------------------------ *
 * 格式化（时间线右上/底部的次要信息）
 * ------------------------------------------------------------------ */

/**
 * 一步的 token 用量：交给 `lib/usage.ts` 归一化（各内核字段名不同，直接加起来会重复计数）。
 * 口径与顶栏、进度卡一致，看板不另立一套。
 */
export function usageTotal(usage: Record<string, unknown> | null | undefined): number {
  return summarizeUsage([usage]).total
}

/** `13,411 tok`；没有用量时返回空串，让调用方决定显示什么。 */
export function formatTokens(tokens: number): string {
  return tokens > 0 ? `${tokens.toLocaleString('en-US')} tok` : ''
}

/** `1.6 min` / `12.4 s`；没跑出时长就返回空串。 */
export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return ''
  return ms >= 60000 ? `${(ms / 60000).toFixed(1)} min` : `${(ms / 1000).toFixed(1)} s`
}

/** ISO 时间 → `14:02`（只给时间线上的一眼定位，完整时间在别处）。 */
export function clockTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
}

function stepDurationMs(step: CollabStep): number {
  const start = step.started_at ? new Date(step.started_at).getTime() : NaN
  const end = step.finished_at ? new Date(step.finished_at).getTime() : NaN
  if (Number.isNaN(start) || Number.isNaN(end)) return 0
  return Math.max(0, end - start)
}

function snippet(text: string | null | undefined, limit: number): string {
  const oneLine = (text ?? '').replace(/\s+/g, ' ').trim()
  return oneLine.length > limit ? `${oneLine.slice(0, limit)}…` : oneLine
}

/* ------------------------------------------------------------------ *
 * 组装
 * ------------------------------------------------------------------ */

interface StepContext {
  nodeLabel: (key: string) => string
  faceOf: (key: string) => BoardFace
  dutyOf: (key: string) => string
  scopeOf: (key: string) => CollabWorkspaceScope | null
  round: number
  /** 当前工单的直接子工单（按创建时间排好）：split 步骤从中挑出「这一步拆出的」挂到卡片上 */
  childrenOf: CollabTicket[]
}

/**
 * 判断一张子工单是不是「这一步 split 拆出来的」。
 *
 * 引擎在步骤落库的同一个事务里创建子工单，两者的时间戳几乎相同；窗口放宽到
 * 10 秒足以覆盖波次并行的抖动。一行 split 也不会误吸别人的子工单：非 split
 * 步骤的 `action` 不是 `delegate`，根本不会走到这里。
 */
const SPLIT_PAIR_WINDOW_MS = 10_000

function splitChildrenOf(step: CollabStep, children: CollabTicket[], context: StepContext): BoardSplitChild[] {
  if (step.action !== 'delegate' || children.length === 0) return []
  const finishedAt = step.finished_at ? new Date(step.finished_at).getTime() : NaN
  const startedAt = step.started_at ? new Date(step.started_at).getTime() : NaN
  if (Number.isNaN(finishedAt) && Number.isNaN(startedAt)) return []
  const anchor = Number.isNaN(finishedAt) ? startedAt : finishedAt
  const paired = children.filter((child) => {
    const created = new Date(child.created_at).getTime()
    if (Number.isNaN(created) || Number.isNaN(anchor)) return false
    return created >= anchor - SPLIT_PAIR_WINDOW_MS && created <= anchor + SPLIT_PAIR_WINDOW_MS
  })
  return paired.map((child) => {
    const state = boardStateMeta(child.state)
    const holderKey = child.holder_key
    return {
      id: child.id,
      title: child.title,
      holderLabel: holderKey === 'user' ? '你' : context.nodeLabel(holderKey) || holderKey,
      holderFace: holderKey === 'user' ? { avatar: '🙋' } : context.faceOf(holderKey),
      state: child.state,
      stateLabel: state.label,
      statePill: state.pill,
    }
  })
}

function entryFromStep(step: CollabStep, context: StepContext): BoardEntry {
  const roleKey = step.role_key || 'unknown'
  const isUser = roleKey === 'user'
  const scope = isUser ? null : context.scopeOf(roleKey)
  const audit = asAudit(step.audit)
  const view = auditViewOf(scope, audit)

  // 动作判定：运行出错优先（用户要先看到失败），其次是用户自己的发言，最后才是工单动作。
  const known = ACTIONS.some((item) => item.value === step.action)
  const tone: BoardEntryTone = step.error || step.status === 'error'
    ? 'error'
    : isUser
      ? 'user'
      : known
        ? (step.action as CollabTicketAction)
        : 'note'

  const gist = snippet(step.gist, 160)
  const content = snippet(step.content, 240)
  // 有摘要就用摘要当标题、正文当补充；没有摘要（纯文本轮）就把正文提上来。
  const title = gist || content || stepStatusHint(step.status, stepHasOutput(step)) || '（这一步没有输出）'
  const detail = gist && content && !content.startsWith(gist.replace(/…$/, '')) ? content : ''

  const targetKey = step.target_key ?? ''
  const face = isUser ? { avatar: '🙋' } : context.faceOf(roleKey)
  return {
    id: step.id,
    roleKey,
    agentLabel: isUser ? '你' : context.nodeLabel(roleKey) || step.profile_name || roleKey,
    ...face,
    duty: context.dutyOf(roleKey),
    tone,
    toneLabel: BOARD_TONE_LABEL[tone],
    targetKey,
    targetLabel: targetKey ? context.nodeLabel(targetKey) || targetKey : '',
    title,
    detail,
    at: clockTime(step.started_at),
    tokens: usageTotal(step.usage),
    durationMs: stepDurationMs(step),
    scope,
    audit,
    auditView: view,
    violation: view?.tone === 'violation',
    artifacts: toolNamesOf(step),
    error: step.error ?? '',
    round: context.round,
    splitChildren: splitChildrenOf(step, context.childrenOf, context),
  }
}

const BRIEF_FIELDS: { key: string; label: string }[] = [
  { key: 'goal', label: '目标' },
  { key: 'requirements', label: '要求' },
  { key: 'acceptance', label: '验收标准' },
  { key: 'constraints', label: '约束' },
  { key: 'deliverables', label: '交付物' },
]

/** 子工单的缩进层级：跟着 `parent_ticket_id` 往下走（防环，最多 4 层）。 */
function depthOf(ticket: CollabTicket, byId: Map<string, CollabTicket>): number {
  let depth = 0
  let cursor = ticket.parent_ticket_id ?? null
  const seen = new Set<string>([ticket.id])
  while (cursor && byId.has(cursor) && !seen.has(cursor) && depth < 4) {
    seen.add(cursor)
    depth += 1
    cursor = byId.get(cursor)!.parent_ticket_id ?? null
  }
  return depth
}

/** 把运行详情折成看板模型；两端都调这一个函数。 */
export function buildBoardModel({ tickets, steps, graph, agents, nodeLabel }: BuildBoardArgs): BoardModel {
  const nodes = new Map((graph?.nodes ?? []).map((node) => [node.key, node]))
  const agentsById = new Map(agents.map((agent) => [agent.id, agent]))

  // 头像跟智能体设定走：自定义上传图 > 内置头像包 > 按 id 兜底（与 `AgentAvatar` 同一套优先级）。
  // 只传 emoji 的话，用户在智能体页换了头像，工单看板这边还是老 emoji —— 就是「没同步」。
  const faceOf = (key: string): BoardFace => {
    const agentId = nodes.get(key)?.agent_profile_id ?? null
    const agent = agentId ? agentsById.get(agentId) : undefined
    return {
      avatar: agent?.avatar ?? '',
      avatarPreset: agent?.avatar_preset ?? null,
      avatarFile: agent?.avatar_file ?? null,
      agentId,
    }
  }
  const dutyOf = (key: string): string => nodes.get(key)?.duty ?? ''
  const scopeOf = (key: string): CollabWorkspaceScope | null =>
    boardScopeOf(nodes.get(key), nodes.get(key)?.duty ?? 'engineer')

  const byId = new Map(tickets.map((ticket) => [ticket.id, ticket]))
  const ordered = [...tickets].sort((left, right) =>
    left.created_at < right.created_at ? -1 : left.created_at > right.created_at ? 1 : 0,
  )

  const boardTickets: BoardTicket[] = ordered.map((ticket) => {
    const own = steps
      .filter((step) => step.ticket_id === ticket.id)
      .sort((left, right) => left.sequence - right.sequence)
    // 直接子工单（按创建时间升序）：split 步骤把「这一步拆出的」挂成可点击卡片
    const childrenOf = tickets
      .filter((child) => child.parent_ticket_id === ticket.id)
      .sort((left, right) =>
        left.created_at < right.created_at ? -1 : left.created_at > right.created_at ? 1 : 0,
      )
    const context: StepContext = {
      nodeLabel, faceOf, dutyOf, scopeOf, round: ticket.round, childrenOf,
    }
    const entries = own.map((step) => entryFromStep(step, context))
    const state = boardStateMeta(ticket.state)
    const brief = ticket.brief ?? {}
    const escalation = ticket.escalation

    return {
      id: ticket.id,
      title: ticket.title,
      state: ticket.state,
      stateLabel: state.label,
      statePill: state.pill,
      depth: depthOf(ticket, byId),
      parentTicketId: ticket.parent_ticket_id ?? null,
      holderKey: ticket.holder_key,
      holderLabel: ticket.holder_key === 'user' ? '你' : nodeLabel(ticket.holder_key) || ticket.holder_key,
      holderFace: ticket.holder_key === 'user' ? { avatar: '🙋' } : faceOf(ticket.holder_key),
      holderDuty: dutyOf(ticket.holder_key),
      ownerLabel: nodeLabel(ticket.owner_key) || ticket.owner_key,
      round: ticket.round,
      maxRounds: ticket.max_rounds,
      entries,
      brief: BRIEF_FIELDS.map((field) => ({
        key: field.key,
        label: field.label,
        items: asStringList((brief as Record<string, unknown>)[field.key]),
      })).filter((section) => section.items.length > 0),
      reviewComment: ticket.review_comment ?? '',
      verdict: ticket.verdict ?? '',
      escalation: escalation
        ? {
            from: nodeLabel(String(escalation.from ?? '')) || String(escalation.from ?? ''),
            reason: escalation.reason ?? '',
            need: escalation.need ?? '',
            hops: (escalation.hops ?? []).map((hop) => nodeLabel(hop) || hop),
          }
        : null,
      summary: typeof ticket.result?.summary === 'string' ? ticket.result.summary : '',
      artifacts: asArtifacts(ticket.result?.artifacts),
      stats: {
        steps: entries.length,
        handoffs: entries.filter((entry) => entry.targetKey).length,
        violations: entries.filter((entry) => entry.violation).length,
        tokens: entries.reduce((sum, entry) => sum + entry.tokens, 0),
      },
    }
  })

  const totals: BoardTotals = {
    tickets: boardTickets.length,
    steps: boardTickets.reduce((sum, ticket) => sum + ticket.stats.steps, 0),
    handoffs: boardTickets.reduce((sum, ticket) => sum + ticket.stats.handoffs, 0),
    violations: boardTickets.reduce((sum, ticket) => sum + ticket.stats.violations, 0),
    tokens: boardTickets.reduce((sum, ticket) => sum + ticket.stats.tokens, 0),
  }

  // 默认落在最需要人介入的那张：卡住的 → 返工中 → 待审查 → 根工单 → 第一张。
  const byState = (state: string) => boardTickets.find((ticket) => ticket.state === state)
  const focused =
    byState('blocked') ?? byState('rework') ?? byState('review') ??
    boardTickets.find((ticket) => !ticket.parentTicketId) ?? boardTickets[0]

  return { tickets: boardTickets, totals, focusedId: focused?.id ?? null }
}

/** 左栏筛选：进行中 / 已完成 / 全部。 */
export type BoardFilter = 'all' | 'active' | 'done'

export function filterTickets(tickets: BoardTicket[], filter: BoardFilter, keyword: string): BoardTicket[] {
  const needle = keyword.trim().toLowerCase()
  return tickets.filter((ticket) => {
    if (filter === 'active' && (ticket.state === 'done' || ticket.state === 'rejected')) return false
    if (filter === 'done' && ticket.state !== 'done') return false
    if (!needle) return true
    return (
      ticket.title.toLowerCase().includes(needle) ||
      ticket.holderLabel.toLowerCase().includes(needle) ||
      ticket.stateLabel.toLowerCase().includes(needle)
    )
  })
}

/* ------------------------------------------------------------------ *
 * 状态通道：把工单状态画成一条「走到哪了」的水平通道
 * ------------------------------------------------------------------ */

/**
 * 工单生命周期的主通道（从左到右推进）。
 *
 * 后端 `TicketState` 有 9 个取值（`collab/schemas.py`），全铺开会有 9 个圆点，扫一眼
 * 根本分不清谁是谁。这里把「必经的主干」抽成 5 站，其余 4 个状态挂成「侧支」
 * （返工 / 上报 / 等你决定 / 被否决画进终点站）画在通道上方，不打乱主轴的推进感。
 */
export interface BoardStage {
  /** 状态取值（与后端 `TicketState` 对齐；`ended` 是终态的并集位） */
  state: string
  label: string
}

/** 主通道的 5 站；「已完成」与「被否决」共用最后一格（都到头了，只是颜色不同）。 */
export const BOARD_STAGES: BoardStage[] = [
  { state: 'open', label: '待领取' },
  { state: 'working', label: '处理中' },
  { state: 'waiting_children', label: '等子工单' },
  { state: 'review', label: '待审查' },
  { state: 'ended', label: '完成' },
]

/**
 * 通道上某一站的三种身份：走过（实心）、正在（呼吸）、未到（空心）。
 * `ended` 单列出来让终点格能按终态换色（done 全绿 / rejected 灰红）。
 */
export type BoardStageMark = 'past' | 'current' | 'pending' | 'ended'

export interface BoardStageSide {
  /** 侧支种类：返工 / 上报 / 等你决定；同帧最多展示一条，优先级见 `stageViewOf` */
  kind: 'rework' | 'escalated' | 'blocked'
  label: string
}

export interface BoardStageView {
  /** 通道每一站：位置 + 身份（past / current / pending / ended） */
  marks: { stage: BoardStage; mark: BoardStageMark }[]
  /** 当前走到第几站（0 起）；被否决的工单也停在终点站 */
  currentIndex: number
  /** 侧支：rework 回指处理中、escalated / blocked 提示需要人看一眼 */
  side: BoardStageSide | null
}

/** 状态 → 主通道下标；`done` / `rejected` 落在终点站。 */
const STAGE_INDEX: Record<string, number> = {
  open: 0,
  working: 1,
  waiting_children: 2,
  review: 3,
  done: 4,
  rejected: 4,
}

/**
 * 把工单状态折成通道视图。
 *
 * 主轴永远 5 站：走过的实心、当前的呼吸、未到的空心；终态按 `done`（全绿）与
 * `rejected`（灰红）区分染色。侧支只挂一条——`blocked`（等你决定）最需要人介入，
 * 压过 `escalated`（已上报），再压过 `rework`（返工中，常态动作）。
 */
export function stageViewOf(state: string, round: number): BoardStageView {
  const index = STAGE_INDEX[state] ?? 1
  const ended = state === 'done' || state === 'rejected'
  const marks: { stage: BoardStage; mark: BoardStageMark }[] = BOARD_STAGES.map((stage, i) => ({
    stage,
    mark: ended && i === 4
      ? 'ended'
      : i < index
        ? 'past'
        : i === index
          ? 'current'
          : 'pending',
  }))

  let side: BoardStageSide | null = null
  if (state === 'blocked') side = { kind: 'blocked', label: '等你决定' }
  else if (state === 'escalated') side = { kind: 'escalated', label: '已上报' }
  else if (state === 'rework') side = { kind: 'rework', label: round > 1 ? `第 ${round} 轮返工` : '返工中' }

  return { marks, currentIndex: index, side }
}

/** 通道当前站的颜色档（沿用 `.pill` 的配色词汇，不新造色板）。 */
export function stageToneOf(state: string): string {
  if (state === 'done') return 'ok'
  if (state === 'rejected') return 'err'
  if (state === 'rework' || state === 'escalated' || state === 'blocked') return 'warn'
  if (state === 'review') return 'ok'
  return 'brand'
}

/**
 * 工单的粗略进度：口径与岗位进度（`collabProgress.ts:agentProgressPercent`）一致——
 * 后端没有真实百分比，只给进度条一个「有依据的说法」：状态底数 + 已完成步数微调，
 * 封顶 96% 不装完。终态（完成 / 被否决）直接 100%，不参与封顶。
 */
export function ticketProgressPercent(ticket: BoardTicket): number {
  if (ticket.state === 'done' || ticket.state === 'rejected') return 100
  const base: Record<string, number> = {
    open: 6,
    working: 45,
    waiting_children: 60,
    review: 85,
    rework: 55,
    escalated: 55,
    blocked: 55,
  }
  return Math.min(96, (base[ticket.state] ?? 40) + ticket.stats.steps * 2)
}

/* ------------------------------------------------------------------ *
 * 实时活动：正在跑的步骤「此刻在干什么」
 * ------------------------------------------------------------------ */

/**
 * 实时活动视图（看板 LiveCard / 左栏卡片角标共用）。
 *
 * 数据源是 SSE 的 `turn.live`：`collab.step.event` 把 `tool.call` / `tool.result` /
 * `thinking` / `message.delta` 原样透传，`LiveStep.agent.parts` 就是真实的执行时间线
 * ——看板不需要新事件（铁律 5），只需要消费既有管道。
 * 移动端看板页没有 SSE 时退回落库步骤里的 `streaming` 状态推导。
 */
export interface BoardLiveActivity {
  /** 正在跑的步骤 id（与时间线 entry.id 对齐，结束后自然消失） */
  stepId: string
  nodeKey: string
  agentLabel: string
  /** 「此刻在干什么」的动词短语：正在调用 X / 正在思考 / 正在输出 */
  doing: string
  /** 动作归类：tool = 调工具、thinking = 思考、writing = 写正文、idle = 还没动静 */
  kind: 'tool' | 'thinking' | 'writing' | 'idle'
  /** 工具调用时最有信息量的参数摘要（file_path / command / pattern…，截断） */
  detail: string
  /** 到目前为止调过几次工具（含进行中的这次） */
  toolCount: number
  /** 到目前为止有几段思考 */
  thinkingCount: number
}

/**
 * 从 parts 时间线摘出「最有信息量」的一小段参数值。
 *
 * 不解析整个 JSON——只挑常见字段（file_path / command / pattern / url / query），
 * 第一个命中的取值截 60 字。找不到就空串，LiveCard 显示纯工具名。
 */
function summarizeToolInput(input: Record<string, unknown> | undefined): string {
  if (!input) return ''
  const prefer = ['file_path', 'path', 'command', 'pattern', 'url', 'query', 'name']
  for (const key of prefer) {
    const value = input[key]
    if (typeof value === 'string' && value.trim()) {
      const oneLine = value.replace(/\s+/g, ' ').trim()
      return oneLine.length > 60 ? `${oneLine.slice(0, 60)}…` : oneLine
    }
  }
  return ''
}

/** parts 尾部片段决定「此刻在干什么」：工具未配对 = 调用中，其余按尾部类型分派。 */
function activityFromParts(parts: MessagePart[]): Pick<BoardLiveActivity, 'doing' | 'kind' | 'detail'> {
  // 从尾往前找最后一个 tool_call：它后面没跟同 id 的 tool_result，就是「正在调用」。
  for (let i = parts.length - 1; i >= 0; i -= 1) {
    const part = parts[i]
    if (part.kind === 'tool_call') {
      const answered = parts.some((p) => p.kind === 'tool_result' && p.id === part.id)
      if (!answered) {
        return { doing: `正在调用 ${part.name ?? '工具'}`, kind: 'tool', detail: summarizeToolInput(part.input) }
      }
      break // 最后一个 tool_call 已配对：往下按尾部类型判定
    }
    if (part.kind === 'tool_result') break
  }
  const last = parts[parts.length - 1]
  if (last?.kind === 'thinking') return { doing: '正在思考', kind: 'thinking', detail: '' }
  if (last?.kind === 'text') {
    const tail = (last.text ?? '').replace(/\s+/g, ' ').trim()
    return {
      doing: '正在输出',
      kind: 'writing',
      detail: tail ? (tail.length > 60 ? `…${tail.slice(-60)}` : tail) : '',
    }
  }
  if (last?.kind === 'tool_result') return { doing: '工具返回，准备下一步', kind: 'tool', detail: '' }
  return { doing: '正在准备', kind: 'idle', detail: '' }
}

/**
 * 桌面端入口：把 `turn.live`（SSE 正在流式输出的步骤）折成「工单 id → 实时活动」。
 *
 * live 每秒可能变好几次，所以它**不进** `buildBoardModel`（那会让三栏 useMemo 高频
 * 全量重建），由调用方单独持有、只喂给 LiveCard 与左栏角标。
 */
export function liveActivityMap(
  live: LiveStep[],
  nodeLabel: (key: string) => string,
): Map<string, BoardLiveActivity> {
  const map = new Map<string, BoardLiveActivity>()
  for (const step of live) {
    if (!step.ticketId) continue
    map.set(step.ticketId, {
      stepId: step.stepId,
      nodeKey: step.nodeKey,
      agentLabel: nodeLabel(step.nodeKey) || step.agentName || step.nodeKey,
      ...activityFromParts(step.agent.parts),
      toolCount: step.agent.parts.filter((part) => part.kind === 'tool_call').length,
      thinkingCount: step.agent.parts.filter((part) => part.kind === 'thinking').length,
    })
  }
  return map
}

/**
 * 移动端看板页兜底：没有 SSE 订阅时，用落库步骤里 `status === 'streaming'` 的行推导。
 *
 * 口径与 `activityFromParts` 同源（同一份判定逻辑），只是数据源从实时 parts 换成
 * 落库步骤的片段——两边看到「正在调用 Read」的说法不会漂移。
 */
export function liveActivityFromSteps(
  steps: CollabStep[],
  nodeLabel: (key: string) => string,
): Map<string, BoardLiveActivity> {
  const map = new Map<string, BoardLiveActivity>()
  for (const step of steps) {
    if (step.status !== 'streaming' || !step.ticket_id) continue
    // 一张工单只留最新一行 streaming（并行波次里同一工单不该有两个执行者）
    if (map.has(step.ticket_id)) continue
    map.set(step.ticket_id, {
      stepId: step.id,
      nodeKey: step.role_key,
      agentLabel: nodeLabel(step.role_key) || step.profile_name || step.role_key,
      ...activityFromParts(step.parts),
      toolCount: step.tool_names?.length ?? step.parts.filter((part) => part.kind === 'tool_call').length,
      thinkingCount: step.parts.filter((part) => part.kind === 'thinking').length,
    })
  }
  return map
}

/**
 * 桌面端 SSE 期间的工单快照合并：同 id 以 SSE 里的最新工单为准。
 *
 * 本机推进期间详情轮询被暂停（`CollabRunsPanel` 的 `enabled: !busy`），看板只吃落库
 * 数据就会「哑巴」；SSE 的 `collab.ticket.updated` 事件实时维护着 `turn.tickets`，
 * 用它把看板喂饱。落库里多出来的工单（另一台设备新建）照常保留。
 */
export function mergeLiveTickets(
  detailTickets: CollabTicket[],
  liveTickets: Record<string, CollabTicket> | null | undefined,
): CollabTicket[] {
  if (!liveTickets) return detailTickets
  const merged = detailTickets.map((ticket) => liveTickets[ticket.id] ?? ticket)
  // SSE 本轮新建、尚未落库进详情的工单也要出现（否则左栏少一张卡）。
  const known = new Set(detailTickets.map((ticket) => ticket.id))
  const extras = Object.values(liveTickets).filter((ticket) => !known.has(ticket.id))
  return [...merged, ...extras]
}
