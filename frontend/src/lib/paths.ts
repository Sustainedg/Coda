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
