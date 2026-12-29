/**
 * 路径展示的小工具（两端共用）。
 *
 * 只留最后一段：输入框上方那排开关很窄，塞不进 `/home/username/projects/…/my-app` 这么长的路径，
 * 完整路径仍然挂在按钮的 `title` 上（桌面悬停 / 手机长按都能看到）。
 */
export function shortPath(value: string | null | undefined, fallback = '默认目录'): string {
  if (!value) return fallback
  const trimmed = value.replace(/[\\/]+$/, '')
  const parts = trimmed.split(/[\\/]+/)
  const last = parts[parts.length - 1]
  if (last) return last
  // 只有根路径（如 `/`、`E:\`）时没有可用的最后一段，回退到原值
  return trimmed || value
}

/**
 * 「默认」项目文件夹的哨兵键。
 *
 * 未指定工作目录（`workspace_dir` 为空）的普通对话统一归入这个文件夹；
 * 键里带 NUL 字符，与任何真实文件路径都不冲突（参考 `agentGroups.ts` 的 `UNGROUPED_KEY`）。
 */
export const DEFAULT_PROJECT_KEY = '\u0000default'

/**
 * 把工作目录原始值规范成稳定的比较键（同时用于项目文件夹的分组键）。
 *
 * 规则按序执行：
 * 1. 空 / 纯空白 → 默认文件夹哨兵键；
 * 2. 若传入 `conversationId`，识别历史数据里显式写进库的默认沙箱目录
 *    `<workspaces_root>/<conversationId>` 并回退到默认文件夹，避免拆出一个 hex 孤夹；
 * 3. Windows 盘符路径：统一反斜杠、折叠连续反斜杠、去尾部反斜杠（盘符根保留 `\`），整体小写；
 * 4. Windows UNC 路径：保留前导 `\\`，其余同盘符路径规则，整体小写；
 * 5. POSIX 路径：折叠连续 `/`、非根路径去尾部 `/`，保留原始大小写。
 */
export function normalizeWorkspaceKey(
  raw: string | null | undefined,
  conversationId?: string,
): string {
  const trimmed = (raw ?? '').trim()
  if (!trimmed) return DEFAULT_PROJECT_KEY

  // 2) 默认沙箱目录兜底：<任意目录>/workspaces/<conversationId>
  if (conversationId) {
    const parts = trimmed.split(/[\\/]+/)
    while (parts.length > 0 && parts[parts.length - 1] === '') parts.pop()
    if (
      parts.length >= 2 &&
      parts[parts.length - 1] === conversationId &&
      parts[parts.length - 2].toLowerCase() === 'workspaces'
    ) {
      return DEFAULT_PROJECT_KEY
    }
  }

  // 3) Windows 盘符路径
  if (/^[A-Za-z]:([\\/]|$)/.test(trimmed)) {
    let value = trimmed.replace(/\//g, '\\').replace(/\\+/g, '\\')
    if (value.length > 3) {
      value = value.replace(/\\+$/, '')
    } else if (/^[A-Za-z]:$/.test(value)) {
      value = `${value}\\`
    }
    return value.toLowerCase()
  }

  // 4) Windows UNC 路径：保留前导两个反斜杠
  if (trimmed.startsWith('\\\\')) {
    const rest = trimmed
      .replace(/\//g, '\\')
      .replace(/\\+/g, '\\')
      .replace(/^\\+/, '')
      .replace(/\\+$/, '')
    return `\\\\${rest}`.toLowerCase()
  }

  // 5) POSIX 路径：保留大小写
  let value = trimmed.replace(/\/+/g, '/')
  if (value.length > 1) value = value.replace(/\/+$/, '')
  return value
}

/** 两个工作目录是否指同一个项目（按规范化后的比较键判断）。 */
export function sameWorkspace(
  left: string | null | undefined,
  right: string | null | undefined,
): boolean {
  return normalizeWorkspaceKey(left) === normalizeWorkspaceKey(right)
}
