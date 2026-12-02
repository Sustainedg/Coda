/**
 * 列表里的时间文案：今天只显示时间，其余显示「日期 + 时间」。
 *
 * 对话列表（桌面端 `pages/ChatPage` 与移动端对话列表弹层）共用这一份，
 * 保证两端口径一致：今天 → `14:23`；今年 → `11-09 14:23`；跨年 → `2024-11-09 14:23`。
 */
export function formatListTime(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  const time = `${pad(date.getHours())}:${pad(date.getMinutes())}`
  if (isSameDay(date, now)) return time
  const day = `${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
  return date.getFullYear() === now.getFullYear() ? `${day} ${time}` : `${date.getFullYear()}-${day} ${time}`
}

/**
 * 消息气泡底部的发送时间：与对话列表同一口径（今天只显示时间，其余带日期），
 * 单独成函数是为了让调用点表达「这是消息时间」而不是「列表时间」。
 */
export function formatMessageTime(iso: string | null | undefined, now: Date = new Date()): string {
  return formatListTime(iso, now)
}

/**
 * 运行计时文案：不足一分钟 `12s`，超过一分钟 `1:05`。
 * 思考动画旁的小字用它，避免把「秒」写死在组件里。
 */
export function formatElapsedSeconds(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds))
  if (total < 60) return `${total}s`
  return `${Math.floor(total / 60)}:${pad(total % 60)}`
}

function pad(value: number): string {
  return String(value).padStart(2, '0')
}

function isSameDay(left: Date, right: Date): boolean {
  return (
    left.getFullYear() === right.getFullYear() &&
    left.getMonth() === right.getMonth() &&
    left.getDate() === right.getDate()
  )
}
