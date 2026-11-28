/**
 * 工单看板的**共享展示件**：工单卡、动作徽章、流转卡片、规则手风琴。
 *
 * 桌面端三栏与移动端单栏用的是同一批零件，所以「哪个动作配哪种颜色」「越权怎么高亮」
 * 只在 `lib/ticketBoard.ts` 与这里定义；两端差的是**外壳与交互**（桌面三栏、移动端分段切换），
 * 不是同一条信息的两套说法。
 *
 * 样式类名 `board-*` 两端各写一份（移动端不加载 index.css）：
 * `frontend/src/index.css` 与 `frontend/src/mobile/mobile.css` 里那段「工单看板」必须逐字一致，
 * 由 `backend/tests/test_mobile_web.py` 守着。
 */
import { useState } from 'react'
import type {
  BoardEntry,
  BoardLiveActivity,
  BoardStageView,
  BoardTicket,
  BoardEntryTone,
  BoardFace,
} from '../lib/ticketBoard'
import {
  BOARD_STAGES,
  BOARD_TONES,
  BOARD_TONE_LABEL,
  ticketProgressPercent,
} from '../lib/ticketBoard'
import { AgentAvatar } from './AgentAvatar'

/** 动作徽章：看板上唯一的高饱和色块。 */
export function BoardActionTag({ tone, label }: { tone: BoardEntryTone; label?: string }) {
  return <span className={`board-tag tone-${tone}`}>{label ?? BOARD_TONE_LABEL[tone]}</span>
}

/** 工单状态徽章（沿用既有 `.pill` 的配色档位）。 */
export function BoardStatePill({ ticket }: { ticket: BoardTicket }) {
  return <span className={`pill ${ticket.statePill}`}>{ticket.stateLabel}</span>
}

/**
 * 状态通道条：把「走到哪了」画成一条水平通道——走过的实心、当前的呼吸、未到的空心，
 * 返工 / 上报 / 等你决定挂成侧支。这是中栏的视觉锚点：扫一眼就知道这张工单卡在生命
 * 周期的哪一站，比读一枚状态 pill 快得多。
 */
export function BoardStageTrack({ view, tone }: { view: BoardStageView; tone: string }) {
  return (
    <div className="board-stage" role="img" aria-label={`工单状态通道：当前 ${view.marks[view.currentIndex]?.stage.label ?? ''}`}>
      {/* 侧支徽标（等你决定 / 已上报 / 返工）：只挂一条，最高优先级的那个 */}
      {view.side && (
        <div className={`board-stage-side tone-${view.side.kind}`}>
          <span className="board-stage-side-label">
            {view.side.kind === 'rework' ? '↩ ' : view.side.kind === 'blocked' ? '⏸ ' : '⚠ '}
            {view.side.label}
          </span>
        </div>
      )}
      <div className={`board-stage-track tone-${tone}`}>
        {BOARD_STAGES.map((stage, index) => {
          const mark = view.marks[index].mark
          return (
            <div key={stage.state} className="board-stage-node">
              <span className={`board-stage-dot ${mark}`} aria-hidden>
                {mark === 'past' && '✓'}
              </span>
              <span className={`board-stage-label ${mark}`}>{stage.label}</span>
              {index < BOARD_STAGES.length - 1 && <span className="board-stage-link" aria-hidden />}
            </div>
          )
        })}
      </div>
    </div>
  )
}

/**
 * 工单迷你进度条：状态底数 + 步数微调的估算值（口径见 `ticketProgressPercent`）。
 * 正在跑（live 存在）时加 shimmer 呼吸；数字只是「有依据的说法」，不装精确。
 */
export function BoardMiniProgress({ ticket, live }: { ticket: BoardTicket; live?: BoardLiveActivity | null }) {
  const percent = ticketProgressPercent(ticket)
  return (
    <div className={`board-mini-progress${live ? ' live' : ''}`} role="progressbar" aria-valuenow={percent}>
      <div className="board-mini-progress-fill" style={{ width: `${percent}%` }} />
      <span className="board-mini-progress-text mono">{percent}%</span>
    </div>
  )
}

/**
 * 实时活动卡：正在跑的步骤「此刻在干什么」。
 *
 * 数据来自 SSE 的 `turn.live`（工具调用 / 思考 / 输出都已经在管道里），这里只是把它
 * 画出来：呼吸头像 + 「正在调用 Read」+ 参数摘要 + 统计行。步骤结束时 `turn.live`
 * 里它自然消失，这张卡也跟着卸下，不需要任何过期逻辑。
 */
export function BoardLiveCard({ activity }: { activity: BoardLiveActivity }) {
  return (
    <div className="board-live" role="status" aria-label={`实时活动：${activity.agentLabel} ${activity.doing}`}>
      <span className="board-live-dot" aria-hidden />
      <div className="board-live-main">
        <div className="board-live-doing">
          <span className="board-live-actor">{activity.agentLabel}</span>
          <span className={`board-live-action kind-${activity.kind}`}>{activity.doing}</span>
        </div>
        {activity.detail && <div className="board-live-detail mono">{activity.detail}</div>}
        <div className="board-live-stats dim small">
          {activity.toolCount > 0 && <span>已调用 {activity.toolCount} 次工具</span>}
          {activity.thinkingCount > 0 && <span>思考 {activity.thinkingCount} 段</span>}
          {!activity.toolCount && !activity.thinkingCount && <span>刚开始这一步</span>}
        </div>
      </div>
    </div>
  )
}

/** 岗位头像：与智能体设定同一套渲染（自定义图 > 头像包 > 按 id 兜底）+ 岗位提示。 */
export function BoardAvatar({
  avatar, avatarPreset, avatarFile, agentId, label, duty, size = 'md',
}: BoardFace & {
  label: string
  duty?: string
  size?: 'sm' | 'md'
}) {
  return (
    <span
      className={`board-avatar${size === 'sm' ? ' sm' : ''}`}
      title={duty ? `${label} · ${duty}` : label}
      aria-hidden
    >
      <AgentAvatar avatar={avatar} avatarPreset={avatarPreset} avatarFile={avatarFile} agentId={agentId} />
    </span>
  )
}

/**
 * 左栏（移动端是选择器）里的一张工单：标题是视觉重心（两行加粗），状态退化为
 * 彩色圆点 + 短语，正在跑时挂实时工具 chip 与呼吸进度条——扫一眼三件事都有：
 * 这单是啥、走到哪、此刻在干嘛。
 */
export function BoardTicketCard({
  ticket, active, live, onSelect,
}: {
  ticket: BoardTicket
  active: boolean
  /** 正在跑的实时活动（SSE 推导）；没有就传 null */
  live?: BoardLiveActivity | null
  onSelect: () => void
}) {
  return (
    <button
      type="button"
      className={`board-ticket${active ? ' active' : ''}${live ? ' running' : ''}`}
      style={ticket.depth > 0 ? { marginLeft: Math.min(ticket.depth, 3) * 12 } : undefined}
      aria-current={active}
      onClick={onSelect}
    >
      <div className="board-ticket-head">
        <span className={`board-ticket-dot tone-${ticket.state}`} aria-hidden title={ticket.stateLabel} />
        <span className="board-ticket-title">{ticket.title}</span>
        <span className="board-ticket-state">{ticket.stateLabel}</span>
      </div>
      <div className="board-ticket-foot">
        <BoardAvatar
          avatar={ticket.holderFace.avatar}
          avatarPreset={ticket.holderFace.avatarPreset}
          avatarFile={ticket.holderFace.avatarFile}
          agentId={ticket.holderFace.agentId}
          label={ticket.holderLabel}
          duty={ticket.holderDuty}
          size="sm"
        />
        <span className="board-ticket-holder">{ticket.holderLabel}</span>
        {live
          ? <span className="board-ticket-live mono" title={live.doing}>⚡ {live.kind === 'tool' ? live.doing.replace('正在调用 ', '') : live.doing}</span>
          : ticket.round > 1 && <span className="board-ticket-child">第 {ticket.round} 轮</span>}
        {ticket.parentTicketId && <span className="board-ticket-child">子工单</span>}
      </div>
      <BoardMiniProgress ticket={ticket} live={live} />
    </button>
  )
}

/** 动作图例：把徽章配色摊开给第一次看的人。 */
export function BoardLegend() {
  return (
    <div className="board-legend">
      {BOARD_TONES.map((tone) => (
        <BoardActionTag key={tone} tone={tone} />
      ))}
    </div>
  )
}

/**
 * 时间线上的一条流转：左边头像、右边一张**单行标题卡**。
 *
 * 只留「徽章 + 谁→谁 + 标题」：正文段落、工具 chip、token / 耗时 / 审计小字全部撤掉
 * ——时间线的职责是「扫一眼这单走到哪了」，细节看实时活动卡与产出区。
 * 例外仍是「只读节点却动了工作目录」：它翻红，必须显式暴露（铁律 11 不静默吞错）。
 *
 * split 步骤下面挂一排**可点击的子工单卡**：母工单拆了什么一眼清点，点卡片
 * 直接跳到那张子工单看它的流转（跳转回调由两端各自的壳提供）。
 */
export function BoardEntryCard({ entry, onOpenTicket }: {
  entry: BoardEntry
  /** 点子工单卡片跳转到它；两端壳各自实现（桌面切选中、移动端带 ?ticket= 回跳） */
  onOpenTicket?: (ticketId: string) => void
}) {
  return (
    <li className={`board-entry${entry.violation ? ' violation' : ''}`}>
      <BoardAvatar
        avatar={entry.avatar}
        avatarPreset={entry.avatarPreset}
        avatarFile={entry.avatarFile}
        agentId={entry.agentId}
        label={entry.agentLabel}
        duty={entry.duty}
      />
      <article className="board-entry-card">
        <div className="board-entry-head">
          <BoardActionTag tone={entry.tone} label={entry.toneLabel} />
          <span className="board-entry-actor">{entry.agentLabel}</span>
          {entry.targetLabel && (
            <>
              <span className="board-entry-arrow">→</span>
              <span className="board-entry-target">{entry.targetLabel}</span>
            </>
          )}
        </div>

        <p className="board-entry-title">{entry.title}</p>

        {entry.splitChildren.length > 0 && (
          <div className="board-entry-children">
            {entry.splitChildren.map((child) => (
              <button
                key={child.id}
                type="button"
                className={`board-entry-child${onOpenTicket ? ' clickable' : ''}`}
                title={`查看子工单：${child.title}`}
                onClick={onOpenTicket ? () => onOpenTicket(child.id) : undefined}
              >
                <span className={`board-entry-child-dot tone-${child.state}`} aria-hidden />
                <span className="board-entry-child-title">{child.title}</span>
                <span className="board-entry-child-meta">
                  {child.holderLabel} · {child.stateLabel}
                </span>
              </button>
            ))}
          </div>
        )}

        {entry.error && <p className="board-entry-error mono">{entry.error}</p>}

        {entry.violation && entry.auditView && (
          <div className="board-entry-violation">
            <div className="board-entry-violation-head">⚠ {entry.auditView.text}</div>
          </div>
        )}
      </article>
    </li>
  )
}

/** 右栏（移动端第二个分段）里的一节规则：标题 + 条数 + 折叠。 */
function BoardAccordion({
  label, items, open, onToggle,
}: {
  label: string
  items: string[]
  open: boolean
  onToggle: () => void
}) {
  return (
    <section className={`board-accordion${open ? ' open' : ''}`}>
      <button type="button" className="board-accordion-head" aria-expanded={open} onClick={onToggle}>
        <span className="board-accordion-label">{label}</span>
        <span className="board-accordion-count mono">{items.length}</span>
        <span className="board-accordion-chevron" aria-hidden>⌄</span>
      </button>
      <div className="board-accordion-body">
        <div className="board-accordion-clip">
          <ul className="board-accordion-list">
            {items.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
      </div>
    </section>
  )
}

/** 工单的静态规则（目标 / 要求 / 验收标准 / 约束 / 交付物）：派发时写死，运行中不改。 */
export function BoardBriefSections({ ticket }: { ticket: BoardTicket }) {
  const [openKey, setOpenKey] = useState<string | null>(ticket.brief[0]?.key ?? null)
  if (ticket.brief.length === 0) {
    return <p className="dim small">这张工单没有填规则。</p>
  }
  return (
    <div className="board-accordions">
      {ticket.brief.map((section) => (
        <BoardAccordion
          key={section.key}
          label={section.label}
          items={section.items}
          open={openKey === section.key}
          // 手风琴：点开一节就收起上一节，右栏永远只有一屏可读的内容
          onToggle={() => setOpenKey((current) => (current === section.key ? null : section.key))}
        />
      ))}
    </div>
  )
}
