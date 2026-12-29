/**
 * 对话列表「项目文件夹」视图的共享纯逻辑（桌面端与移动端共用）。
 *
 * 这个模块只放数据与持久化口径：路径规范化（从 `paths.ts` 转出）、
 * 分桶分组、重名目录消歧、活跃度排序与手动拖拽顺序合并、展开/折叠判定，
 * 以及 3 个 `localStorage` 键的容错读写。界面绑定留在两端组件里。
 */
import { sortConversationsByRecent } from './conversations'
import { DEFAULT_PROJECT_KEY, normalizeWorkspaceKey, shortPath, sameWorkspace } from './paths'
import type { Conversation } from './types'

export { DEFAULT_PROJECT_KEY, normalizeWorkspaceKey, sameWorkspace }

export type ConversationViewMode = 'project' | 'flat'

export type FolderDropPosition = 'before' | 'after'

export interface ConversationFolderGroup {
  /** 规范化后的稳定唯一键（默认夹为 DEFAULT_PROJECT_KEY，项目夹为规范化完整路径） */
  key: string
  /** 展示名：默认夹固定为「默认」，项目夹为目录名（同名时自动带父级消歧） */
  label: string
  /** 真实项目路径（用于悬停 title 提示与项目内新建对话传参）；默认夹为 null */
  fullPath: string | null
  /** 是否为「默认」文件夹 */
  isDefault: boolean
  /** 组内对话（已按「正在回复优先 + 最近活动倒序」排好） */
  items: Conversation[]
  /** 组内是否存在正在回复的对话（用于排序与折叠态指示） */
  hasRunning: boolean
  /** 组内是否存在未读回复（已排除正在回复与当前正在看的 activeId） */
  hasUnread: boolean
  /** 组内最近活动时间戳（毫秒），用于默认活跃度排序 */
  latestActivityMs: number
}

/** 列表视图偏好：默认「项目文件夹」，可切「时间平铺」。 */
export const CONVERSATION_VIEW_STORAGE_KEY = 'coda.conversationView'
/** 用户手动展开 / 折叠覆盖表。 */
export const FOLDER_EXPANDED_STORAGE_KEY = 'coda.conversationFolderExpanded'
/** 用户手动拖拽后的文件夹 key 顺序。 */
export const FOLDER_ORDER_STORAGE_KEY = 'coda.conversationFolderOrder'

/** 容错地读一个 localStorage 字符串（无痕模式 / 异常存储一律按不存在处理）。 */
function safeGetItem(key: string): string | null {
  try {
    return window.localStorage.getItem(key)
  } catch {
    return null
  }
}

/** 容错地写一个 localStorage 字符串（写失败不影响界面交互）。 */
function safeSetItem(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value)
  } catch {
    // 无痕模式或配额满：偏好只在本页生效，不打断操作。
  }
}

/** 容错地移除一个 localStorage 键。 */
function safeRemoveItem(key: string): void {
  try {
    window.localStorage.removeItem(key)
  } catch {
    // 同 safeSetItem：清理失败不抛错。
  }
}

/** 读取列表视图偏好（默认 `project`）。 */
export function readConversationViewMode(): ConversationViewMode {
  return safeGetItem(CONVERSATION_VIEW_STORAGE_KEY) === 'flat' ? 'flat' : 'project'
}

/** 写入列表视图偏好。 */
export function writeConversationViewMode(mode: ConversationViewMode): void {
  safeSetItem(CONVERSATION_VIEW_STORAGE_KEY, mode)
}

/** 读取文件夹展开 / 折叠覆盖表：只接受布尔值，损坏 JSON 回退空表。 */
export function readFolderExpandedOverrides(): Record<string, boolean> {
  const raw = safeGetItem(FOLDER_EXPANDED_STORAGE_KEY)
  if (!raw) return {}
  try {
    const parsed: unknown = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    const result: Record<string, boolean> = {}
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof value === 'boolean') result[key] = value
    }
    return result
  } catch {
    return {}
  }
}

/** 写入文件夹展开 / 折叠覆盖表。 */
export function writeFolderExpandedOverrides(map: Record<string, boolean>): void {
  safeSetItem(FOLDER_EXPANDED_STORAGE_KEY, JSON.stringify(map))
}

/** 读取手动拖拽后的文件夹顺序：严格过滤非空字符串并去重。 */
export function readFolderOrder(): string[] {
  const raw = safeGetItem(FOLDER_ORDER_STORAGE_KEY)
  if (!raw) return []
  try {
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    const seen = new Set<string>()
    const result: string[] = []
    for (const item of parsed) {
      if (typeof item !== 'string' || item.length === 0) continue
      if (seen.has(item)) continue
      seen.add(item)
      result.push(item)
    }
    return result
  } catch {
    return []
  }
}

/** 写入手动拖拽后的文件夹顺序。 */
export function writeFolderOrder(keys: string[]): void {
  safeSetItem(FOLDER_ORDER_STORAGE_KEY, JSON.stringify(keys))
}

/** 清掉手动拖拽顺序，回到「按活跃度自动排序」。 */
export function clearFolderOrder(): void {
  safeRemoveItem(FOLDER_ORDER_STORAGE_KEY)
}

/** 一条对话所属的项目文件夹键（默认夹或规范化后的完整路径）。 */
export function conversationFolderKey(
  conversation: Pick<Conversation, 'id' | 'workspace_dir'>,
): string {
  return normalizeWorkspaceKey(conversation.workspace_dir, conversation.id)
}

/**
 * 同名项目目录消歧：初始标签取末级目录名；同一标签出现多次时，
 * 从保留末尾 2 段路径开始逐步加长，若到最大段数仍冲突则回退展示完整路径。
 */
function disambiguateLabels(groups: ConversationFolderGroup[]): void {
  const counts = new Map<string, number>()
  for (const group of groups) {
    if (group.isDefault) continue
    counts.set(group.label, (counts.get(group.label) ?? 0) + 1)
  }

  const conflicts = new Map<string, ConversationFolderGroup[]>()
  for (const group of groups) {
    if (group.isDefault) continue
    if ((counts.get(group.label) ?? 0) <= 1) continue
    const members = conflicts.get(group.label) ?? []
    members.push(group)
    conflicts.set(group.label, members)
  }

  for (const [initialLabel, members] of conflicts) {
    const segmented = members.map((group) => {
      const path = (group.fullPath ?? '').trim().replace(/[\\/]+$/, '')
      const segments = path.split(/[\\/]+/).filter((segment) => segment.length > 0)
      return { group, segments }
    })
    const maxDepth = segmented.reduce((max, item) => Math.max(max, item.segments.length), 0)
    let resolved = false
    for (let depth = 2; depth <= maxDepth; depth += 1) {
      const labels = segmented.map(({ segments }) => segments.slice(-depth).join('/'))
      if (new Set(labels).size === labels.length) {
        segmented.forEach((item, index) => {
          item.group.label = labels[index]
        })
        resolved = true
        break
      }
    }
    if (!resolved) {
      for (const { group } of segmented) {
        group.label = group.fullPath ?? initialLabel
      }
    }
  }
}

/** 自动排序：正在回复优先 → 最近活动倒序 → 标签字典序兜底。 */
function compareByActivity(a: ConversationFolderGroup, b: ConversationFolderGroup): number {
  if (a.hasRunning !== b.hasRunning) return a.hasRunning ? -1 : 1
  if (a.latestActivityMs !== b.latestActivityMs) {
    return b.latestActivityMs - a.latestActivityMs
  }
  return a.label.localeCompare(b.label, 'zh-Hans-CN')
}

/**
 * 把对话按工作目录分项目文件夹。
 *
 * - 空白 `workspace_dir`（含历史数据里显式写成的默认沙箱目录）归入「默认」文件夹；
 * - 组内按「正在回复优先 + 最近活动倒序」排序；
 * - 未手动拖拽过顺序时全部按活跃度排；手动拖过序后，已排好的严格按手动顺序，
 *   新出现的项目文件夹按活跃度排在最前方。
 */
export function groupConversationsByProject(
  conversations: Conversation[],
  runningIds: ReadonlySet<string>,
  options?: {
    activeId?: string | null
    manualOrder?: ReadonlyArray<string>
  },
): ConversationFolderGroup[] {
  const activeId = options?.activeId ?? null
  const manualOrder = options?.manualOrder ?? []

  // 1) 按规范化后的工作目录键分桶
  const buckets = new Map<string, Conversation[]>()
  for (const conversation of conversations) {
    const key = normalizeWorkspaceKey(conversation.workspace_dir, conversation.id)
    const bucket = buckets.get(key)
    if (bucket) bucket.push(conversation)
    else buckets.set(key, [conversation])
  }

  // 2) 构组、组内排序、状态与活跃时间
  const groups: ConversationFolderGroup[] = []
  for (const [key, bucket] of buckets) {
    const items = sortConversationsByRecent(bucket, runningIds)
    const isDefault = key === DEFAULT_PROJECT_KEY
    const fullPath = isDefault ? null : ((items[0].workspace_dir ?? '').trim() || null)
    const hasRunning = items.some((item) => runningIds.has(item.id))
    const hasUnread = items.some(
      (item) => Boolean(item.unread) && !runningIds.has(item.id) && item.id !== activeId,
    )
    const latestActivityMs = items.reduce(
      (max, item) => Math.max(max, Date.parse(item.updated_at) || 0),
      0,
    )
    groups.push({
      key,
      label: isDefault ? '默认' : shortPath(fullPath),
      fullPath,
      isDefault,
      items,
      hasRunning,
      hasUnread,
      latestActivityMs,
    })
  }

  // 3) 同名项目目录消歧
  disambiguateLabels(groups)

  // 4) 组间排序
  if (manualOrder.length === 0) {
    return groups.sort(compareByActivity)
  }
  const orderIndex = new Map<string, number>()
  manualOrder.forEach((key, index) => {
    if (!orderIndex.has(key)) orderIndex.set(key, index)
  })
  const unpinned = groups
    .filter((group) => !orderIndex.has(group.key))
    .sort(compareByActivity)
  const pinned = groups
    .filter((group) => orderIndex.has(group.key))
    .sort((a, b) => orderIndex.get(a.key)! - orderIndex.get(b.key)!)
  return [...unpinned, ...pinned]
}

/**
 * 原生拖拽重排的纯函数：把 `dragKey` 插到 `targetKey` 之前或之后。
 *
 * 传入的 `visibleKeys` 是当前界面实际渲染出来的完整顺序，写回后会一并固化
 * 新出现的文件夹顺序并清理已删空的陈旧 key。
 */
export function reorderFolderKeys(
  visibleKeys: ReadonlyArray<string>,
  dragKey: string,
  targetKey: string,
  position: FolderDropPosition,
): string[] {
  if (
    dragKey === targetKey ||
    !visibleKeys.includes(dragKey) ||
    !visibleKeys.includes(targetKey)
  ) {
    return [...visibleKeys]
  }
  const next = visibleKeys.filter((key) => key !== dragKey)
  const targetIdx = next.indexOf(targetKey)
  const insertIdx = position === 'before' ? targetIdx : targetIdx + 1
  next.splice(insertIdx, 0, dragKey)
  return next
}

/**
 * 文件夹是否展开：用户手动覆盖优先；否则只展开「默认」与当前对话所在文件夹。
 */
export function isFolderExpanded(
  key: string,
  overrides: Readonly<Record<string, boolean>>,
  activeFolderKey: string | null,
): boolean {
  if (Object.prototype.hasOwnProperty.call(overrides, key)) {
    return overrides[key]
  }
  return key === DEFAULT_PROJECT_KEY || (activeFolderKey !== null && key === activeFolderKey)
}

/** 切换某个文件夹的展开状态，返回新的覆盖表（不改原对象）。 */
export function toggleFolderExpanded(
  overrides: Readonly<Record<string, boolean>>,
  key: string,
  expanded: boolean,
): Record<string, boolean> {
  return { ...overrides, [key]: !expanded }
}

/**
 * 路由切入另一条对话或修改当前对话的工作目录后，若目标文件夹此前被手动收起过，
 * 返回展开后的新覆盖表；无需改动时返回 `null`（组件据此决定是否持久化）。
 */
export function autoExpandActiveFolder(
  overrides: Readonly<Record<string, boolean>>,
  activeFolderKey: string | null,
): Record<string, boolean> | null {
  if (activeFolderKey === null) return null
  if (overrides[activeFolderKey] !== false) return null
  const next = { ...overrides }
  delete next[activeFolderKey]
  return next
}
