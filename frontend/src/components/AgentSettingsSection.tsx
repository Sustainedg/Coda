import type { ReactNode } from 'react'

/**
 * 设定页的分区卡片（**两端共用这一份**）：一个标题 + 一句说明 + 一组表单字段。
 *
 * 为什么要它：设定页以前是一条长长的表单，字段之间没有层次，读的人得自己猜
 * 「这堆框是干什么的」。分区卡片给每一组字段一个名字与一句解释，扫一眼就知道
 * 每块属于哪件事 —— 改内核参数、填记忆、配环境变量，各归各的。
 *
 * 样式见两端样式表的 `.as-*` 段（桌面端 `index.css` / 移动端 `mobile.css` 各一份）。
 */
export function AgentSettingsSection({
  title,
  hint,
  icon,
  children,
  action,
  tone = 'default',
}: {
  /** 分区标题：这块在管什么事 */
  title: string
  /** 一句说明：这个分区是干什么的、填了会怎样 */
  hint?: string
  /** 标题左侧的小图标（`components/Icons.tsx` 的线条图标） */
  icon?: ReactNode
  /** 标题行右侧的操作（计数、保存按钮等） */
  action?: ReactNode
  /** `accent` = 强调分区（记忆 / 环境变量这类「值得单独一屏」的内容） */
  tone?: 'default' | 'accent'
  children: ReactNode
}) {
  return (
    <section className={`as-section${tone === 'accent' ? ' as-section-accent' : ''}`}>
      <header className="as-section-head">
        {icon ? <span className="as-section-icon">{icon}</span> : null}
        <div className="as-section-titles">
          <h3 className="as-section-title">{title}</h3>
          {hint ? <p className="as-section-hint">{hint}</p> : null}
        </div>
        {action ? <div className="as-section-action">{action}</div> : null}
      </header>
      <div className="as-section-body">{children}</div>
    </section>
  )
}
