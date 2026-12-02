/**
 * 「工作目录」面板里被手动删除的最近路径。
 *
 * 「最近用过」不是后端的一张表，而是从全部对话的 `workspace_dir` 现汇总出来的。
 * 所以删除只能记在本机：记下被删掉的路径，下次汇总时跳过 —— 否则重开面板
 * 又会从对话里翻出来，看起来像没删掉。
 *
 * 与侧栏折叠、主题一样属于本机偏好：换一台设备仍会看到（各设备互不影响）。
 */

/** 存储键：被删除路径的 JSON 数组。 */
const HIDDEN_KEY = 'coda.hiddenRecentWorkspaces'

/** 「最近用过」最多列几条：多了横向铺满，反而不好点。 */
const RECENT_LIMIT = 5

/** 读出本机记下的「已删除」路径集合。 */
export function readHiddenRecentWorkspaces(): Set<string> {
  try {
    const raw = localStorage.getItem(HIDDEN_KEY)
    if (!raw) return new Set()
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return new Set()
    return new Set(parsed.filter((item): item is string => typeof item === 'string'))
  } catch {
    /* 隐私模式下 localStorage 不可用、或旧值损坏：按「没有删除过」处理 */
    return new Set()
  }
}

/**
 * 记住一条被删除的路径。
 *
 * 存不进去也不影响本次会话：调用方本地已经把这条从列表里摘掉了。
 */
export function hideRecentWorkspace(path: string): void {
  const hidden = readHiddenRecentWorkspaces()
  hidden.add(path)
  try {
    localStorage.setItem(HIDDEN_KEY, JSON.stringify([...hidden]))
  } catch {
    /* 存不进去也不影响本次会话 */
  }
}

/**
 * 从全部对话的 `workspace_dir` 汇总出「最近用过」的快捷路径（桌面端与移动端共用这一份口径）。
 *
 * 依次做：去重 → 跳过空路径 / 当前对话正在用的路径（输入框里已经有了）/ 本机删过的路径
 * → 最多留 `RECENT_LIMIT` 条。
 */
export function pickRecentWorkspaces(
  workspaceDirs: ReadonlyArray<string | null | undefined>,
  current: string | null | undefined,
): string[] {
  const hidden = readHiddenRecentWorkspaces()
  const unique = [...new Set(workspaceDirs.filter((item): item is string => Boolean(item)))]
  return unique.filter((path) => path !== current && !hidden.has(path)).slice(0, RECENT_LIMIT)
}
