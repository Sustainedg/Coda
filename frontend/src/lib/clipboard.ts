/**
 * 浏览器剪贴板工具：项目里所有「复制一段文字」都走这一份。
 *
 * 优先 `navigator.clipboard`；非安全上下文 / 旧浏览器 / Webkit 全屏拿不到权限时，
 * 退回临时 textarea + `execCommand('copy')`。返回布尔值而不是抛错，调用方自己决定
 * 显示「已复制」还是「复制失败」。
 */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // 落到下面的兜底
  }
  try {
    const area = document.createElement('textarea')
    area.value = text
    area.setAttribute('readonly', '')
    area.style.position = 'fixed'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    const ok = document.execCommand('copy')
    area.remove()
    return ok
  } catch {
    return false
  }
}
