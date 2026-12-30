import { Fragment, useMemo, useState } from 'react'
import { TraceEntry } from './TraceEntry'
import {
  formatDuration,
  groupTraceTurns,
  hasInvisibleSegment,
  invisibleSegmentReason,
  pairToolEvents,
} from '../lib/trace'
import type { TraceEvent } from '../lib/types'

/**
 * 只读轨迹时间线：按 `turn_index` → `run_id` 双层分组（重生成独立成块），
 * 支持工具调用/结果配对高亮、记录网关状态徽标与跳回原消息。
 */
export function TraceTimeline({
  events,
  allEvents,
  onJumpToMessage,
}: {
  events: TraceEvent[]
  /** 全量事件（未筛选）：运行头部元信息、快照缺失判定、网关可见性与工具配对一律基于全量计算。 */
  allEvents?: TraceEvent[]
  onJumpToMessage?: (messageId: string) => void
}) {
  const [highlightedId, setHighlightedId] = useState<string | null>(null)

  const sortEvents = (list: TraceEvent[]) =>
    [...list].sort(
      (left, right) =>
        left.timestamp.localeCompare(right.timestamp) || left.seq - right.seq,
    )

  const ordered = useMemo(() => sortEvents(events), [events])
  const fullOrdered = useMemo(() => sortEvents(allEvents ?? events), [allEvents, events])

  const turns = useMemo(() => groupTraceTurns(ordered), [ordered])
  const fullRunMap = useMemo(() => {
    const map = new Map<string, ReturnType<typeof groupTraceTurns>[number]['runs'][number]>()
    for (const turn of groupTraceTurns(fullOrdered)) {
      for (const run of turn.runs) {
        map.set(run.runKey, run)
      }
    }
    return map
  }, [fullOrdered])
  const toolPairs = useMemo(() => pairToolEvents(fullOrdered), [fullOrdered])

  const jumpToEvent = (eventId: string) => {
    setHighlightedId(eventId)
    const node = document.querySelector<HTMLElement>(
      `[data-trace-event-id="${CSS.escape(eventId)}"]`,
    )
    if (node) {
      node.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }
    window.setTimeout(() => {
      setHighlightedId((prev) => (prev === eventId ? null : prev))
    }, 1800)
  }

  return (
    <div className="trace-timeline">
      {turns.map((turn) => (
        <section className="trace-turn" key={turn.turnIndex}>
          <div className="trace-turn-head">
            <span className="trace-turn-title">第 {turn.turnIndex + 1} 轮</span>
            <span className="dim small">
              {turn.runs.length > 1 ? `${turn.runs.length} 次运行 · ` : ''}
              {turn.runs.reduce((sum, run) => sum + run.events.length, 0)} 条
            </span>
          </div>

          {turn.runs.map((run, runIdx) => {
            const fullRun = fullRunMap.get(run.runKey) ?? run
            const snapPayload = fullRun.snapshot?.payload ?? {}
            const userMsgId =
              typeof snapPayload['user_message_id'] === 'string'
                ? snapPayload['user_message_id']
                : null
            const assistantMsgId =
              typeof snapPayload['assistant_message_id'] === 'string'
                ? snapPayload['assistant_message_id']
                : null
            const model =
              typeof snapPayload['model'] === 'string' ? snapPayload['model'] : ''
            const finishPayload = fullRun.lifecycleFinish?.payload ?? {}
            const finishStatus =
              typeof finishPayload['status'] === 'string' ? finishPayload['status'] : null
            const totalDuration = fullRun.lifecycleFinish?.duration_ms
            const rgMeta = (
              (snapPayload['gateway'] as Record<string, unknown> | undefined)?.[
                'recording_gateway'
              ] as Record<string, unknown> | undefined
            )
            const rgStatus =
              typeof rgMeta?.['status'] === 'string' ? rgMeta['status'] : null

            return (
              <div className="trace-run-group" key={run.runKey}>
                <div className="trace-run-head">
                  <span className="trace-run-label">
                    {turn.runs.length > 1
                      ? runIdx === 0
                        ? '#1'
                        : `#${runIdx + 1}（重生成）`
                      : '运行'}
                  </span>
                  {run.runId && (
                    <span className="dim small mono-sm">{run.runId.slice(0, 8)}</span>
                  )}
                  {model && <span className="pill">{model}</span>}
                  {finishStatus && (
                    <span
                      className={`pill ${
                        finishStatus === 'error'
                          ? 'err'
                          : finishStatus === 'cancelled'
                            ? 'warn'
                            : 'ok'
                      }`}
                    >
                      {finishStatus}
                    </span>
                  )}
                  {totalDuration != null && (
                    <span className="dim small mono-sm">
                      {formatDuration(totalDuration)}
                    </span>
                  )}
                  {rgStatus && (
                    <span
                      className="pill"
                      title={
                        typeof rgMeta?.['reason'] === 'string' ? rgMeta['reason'] : rgStatus
                      }
                    >
                      网关:{rgStatus}
                    </span>
                  )}
                  <span className="trace-run-spacer" />
                  {onJumpToMessage && userMsgId && (
                    <button
                      type="button"
                      className="btn ghost sm trace-jump-btn"
                      onClick={() => onJumpToMessage(userMsgId)}
                    >
                      定位用户消息
                    </button>
                  )}
                  {onJumpToMessage && assistantMsgId && (
                    <button
                      type="button"
                      className="btn ghost sm trace-jump-btn"
                      onClick={() => onJumpToMessage(assistantMsgId)}
                    >
                      定位助手回复
                    </button>
                  )}
                </div>

                {!fullRun.snapshot && (
                  <div className="trace-gap">
                    <span className="pill warn">缺失</span>
                    本轮未采集到 context_snapshot（上下文快照）。
                    <span className="trace-gap-source">
                      来源：trace_events 按运行核对，无该类型记录
                    </span>
                  </div>
                )}

                {run.events.map((event) => {
                  const callId =
                    event.payload?.['call_id'] != null
                      ? String(event.payload['call_id'])
                      : null
                  const pair = callId ? toolPairs.get(callId) : undefined
                  const partner =
                    event.type === 'tool_call'
                      ? pair?.result
                      : event.type === 'tool_result'
                        ? pair?.call
                        : undefined

                  return (
                    <Fragment key={event.id}>
                      <TraceEntry
                        event={event}
                        highlighted={highlightedId === event.id}
                        pairInfo={
                          partner
                            ? {
                                label:
                                  event.type === 'tool_call'
                                    ? partner.payload?.['is_error']
                                      ? '结果出错'
                                      : `完成${partner.duration_ms != null ? ` ${formatDuration(partner.duration_ms)}` : ''}`
                                    : '跳到调用',
                                isError: Boolean(partner.payload?.['is_error']),
                                onJump: () => jumpToEvent(partner.id),
                              }
                            : undefined
                        }
                      />
                      {hasInvisibleSegment(event, fullRun.hasGatewayEvents) && (
                        <div className="trace-gap">
                          <span className="pill warn">不可见</span>
                          {invisibleSegmentReason(fullRun.snapshot)}
                        </div>
                      )}
                    </Fragment>
                  )
                })}
              </div>
            )
          })}
        </section>
      ))}
    </div>
  )
}
