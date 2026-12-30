import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { TraceTimeline } from './TraceTimeline'
import { ApiError, api } from '../lib/api'
import {
  ALL_TRACE_TYPES,
  TRACE_PAGE_SIZE,
  exportTraceFile,
  fetchAllTrace,
  formatTraceTime,
  summarizeTraceEvent,
  traceTypeLabel,
} from '../lib/trace'
import type { Conversation, TraceEvent, TraceEventType } from '../lib/types'

const POLL_INTERVAL_MS = 1500

const PRESETS: { id: string; label: string; types: TraceEventType[] }[] = [
  { id: 'all', label: '全部', types: ALL_TRACE_TYPES },
  {
    id: 'core',
    label: '核心报文',
    types: ['context_snapshot', 'request', 'response', 'model_output'],
  },
  { id: 'tools', label: '仅工具', types: ['tool_call', 'tool_result'] },
  { id: 'errors', label: '仅报错', types: ALL_TRACE_TYPES },
]

/**
 * 轨迹调试抽屉：挂在当前对话页右侧的只读旁路工作台。
 *
 * 只读约束：
 * - 全程只有 `GET /trace`（首屏、增量轮询、加载更多、导出前拉全量）；
 * - 不碰 `ChatPage` 的消息 / 运行状态，打开它不会重放、不会写消息表。
 */
export function TraceDrawer({
  conversation,
  isRunning = false,
  onJumpToMessage,
  onClose,
}: {
  conversation: Conversation
  isRunning?: boolean
  onJumpToMessage?: (messageId: string) => boolean | void
  onClose: () => void
}) {
  const conversationId = conversation.id
  const [events, setEvents] = useState<TraceEvent[]>([])
  const [loading, setLoading] = useState(true)
  const [loadingMore, setLoadingMore] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [nextAfterSeq, setNextAfterSeq] = useState<number | null>(null)
  const [pruned, setPruned] = useState(false)
  const [minSeq, setMinSeq] = useState<number | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [exporting, setExporting] = useState(false)
  const [redactedExport, setRedactedExport] = useState(true)

  // 客户端筛选与搜索状态（不影响导出全量）
  const [selectedTypes, setSelectedTypes] = useState<TraceEventType[]>(ALL_TRACE_TYPES)
  const [onlyErrors, setOnlyErrors] = useState(false)
  const [selectedRunId, setSelectedRunId] = useState<string>('')
  const [query, setQuery] = useState('')

  const scrollRef = useRef<HTMLDivElement | null>(null)
  const lastSeqRef = useRef(0)
  const prevRunningRef = useRef(isRunning)
  const pollingRef = useRef(false)

  const mergeEvents = useCallback((prev: TraceEvent[], incoming: TraceEvent[]) => {
    if (incoming.length === 0) return prev
    const seen = new Set(prev.map((item) => item.id))
    const appended = incoming.filter((item) => !seen.has(item.id))
    if (appended.length === 0) return prev
    const next = [...prev, ...appended]
    lastSeqRef.current = next[next.length - 1]?.seq ?? lastSeqRef.current
    return next
  }, [])

  const isNearBottom = () => {
    const node = scrollRef.current
    if (!node) return true
    return node.scrollHeight - node.scrollTop - node.clientHeight < 96
  }

  /** 首屏一页（或刷新）：重置列表，从头读。 */
  const loadFirstPage = useCallback(async () => {
    setLoading(true)
    setError(null)
    setNotice(null)
    try {
      const page = await api.fetchTrace(conversationId, 0, TRACE_PAGE_SIZE)
      setEvents(page.items)
      setNextAfterSeq(page.next_after_seq)
      setPruned(Boolean(page.pruned))
      setMinSeq(page.min_seq ?? null)
      lastSeqRef.current = page.items[page.items.length - 1]?.seq ?? 0
    } catch (cause) {
      setEvents([])
      setNextAfterSeq(null)
      setPruned(false)
      setMinSeq(null)
      lastSeqRef.current = 0
      setError(describe(cause))
    } finally {
      setLoading(false)
    }
  }, [conversationId])

  /** 增量拉取末页新事件（仅当已读到末页时运行）。 */
  const pollLatest = useCallback(async () => {
    if (pollingRef.current || nextAfterSeq != null) return
    pollingRef.current = true
    const stickBottom = isNearBottom()
    try {
      const page = await api.fetchTrace(conversationId, lastSeqRef.current, TRACE_PAGE_SIZE)
      if (page.pruned != null) setPruned(Boolean(page.pruned))
      if (page.min_seq !== undefined) setMinSeq(page.min_seq)
      if (page.items.length > 0) {
        setEvents((prev) => mergeEvents(prev, page.items))
        if (page.next_after_seq != null) {
          setNextAfterSeq(page.next_after_seq)
        }
        if (stickBottom) {
          window.requestAnimationFrame(() => {
            const node = scrollRef.current
            if (node) node.scrollTop = node.scrollHeight
          })
        }
      }
    } catch (cause) {
      // 轮询失败不弹窗打断阅读，但保留诊断日志便于排查。
      console.warn('轨迹增量轮询失败，将在下次间隔重试', cause)
    } finally {
      pollingRef.current = false
    }
  }, [conversationId, mergeEvents, nextAfterSeq])

  useEffect(() => {
    void loadFirstPage()
  }, [loadFirstPage])

  // 运行中每 1500ms 增量拉取一次
  useEffect(() => {
    if (!isRunning || loading || nextAfterSeq != null) return
    const timer = window.setInterval(() => {
      void pollLatest()
    }, POLL_INTERVAL_MS)
    return () => window.clearInterval(timer)
  }, [isRunning, loading, nextAfterSeq, pollLatest])

  // 运行结束瞬间补拉一次，确保 run_lifecycle(finished) 与网关尾包立即可见
  useEffect(() => {
    const wasRunning = prevRunningRef.current
    prevRunningRef.current = isRunning
    if (wasRunning && !isRunning && !loading && nextAfterSeq == null) {
      void pollLatest()
      const delayed = window.setTimeout(() => void pollLatest(), 600)
      return () => window.clearTimeout(delayed)
    }
  }, [isRunning, loading, nextAfterSeq, pollLatest])

  // Esc 关闭
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  // 首屏数据落地后滚到最新
  useEffect(() => {
    if (loading) return
    const node = scrollRef.current
    if (node) node.scrollTop = node.scrollHeight
  }, [loading])

  const loadMore = async () => {
    if (nextAfterSeq == null || loadingMore) return
    setLoadingMore(true)
    setError(null)
    try {
      const page = await api.fetchTrace(conversationId, nextAfterSeq, TRACE_PAGE_SIZE)
      setEvents((prev) => mergeEvents(prev, page.items))
      setNextAfterSeq(page.next_after_seq)
      if (page.pruned != null) setPruned(Boolean(page.pruned))
      if (page.min_seq !== undefined) setMinSeq(page.min_seq)
    } catch (cause) {
      setError(describe(cause))
    } finally {
      setLoadingMore(false)
    }
  }

  const jumpToLatest = () => {
    const node = scrollRef.current
    if (node) node.scrollTop = node.scrollHeight
  }

  const runOptions = useMemo(() => {
    const ids: string[] = []
    const seen = new Set<string>()
    for (const ev of events) {
      const rid = ev.run_id
      if (rid && !seen.has(rid)) {
        seen.add(rid)
        ids.push(rid)
      }
    }
    return ids
  }, [events])

  const filteredEvents = useMemo(() => {
    const typeSet = new Set(selectedTypes)
    const needle = query.trim().toLowerCase()
    return events.filter((ev) => {
      if (!typeSet.has(ev.type)) return false
      if (selectedRunId && ev.run_id !== selectedRunId) return false
      if (onlyErrors) {
        const isToolErr = ev.type === 'tool_result' && Boolean(ev.payload?.['is_error'])
        const isRtErr = ev.type === 'runtime_event' && ev.payload?.['kind'] === 'error'
        const isLifecycleErr = ev.type === 'run_lifecycle' && ev.payload?.['status'] === 'error'
        const isHttpErr =
          ev.type === 'response' &&
          typeof ev.payload?.['status_code'] === 'number' &&
          (ev.payload['status_code'] as number) >= 400
        const isCliErr =
          ev.type === 'response' &&
          ev.payload?.['transport'] === 'cli' &&
          typeof ev.payload?.['exit_code'] === 'number' &&
          (ev.payload['exit_code'] as number) !== 0
        if (!ev.error && !isToolErr && !isRtErr && !isLifecycleErr && !isHttpErr && !isCliErr) {
          return false
        }
      }
      if (needle) {
        const haystack = [
          ev.type,
          traceTypeLabel(ev.type),
          summarizeTraceEvent(ev),
          String(ev.payload?.['name'] ?? ''),
          String(ev.payload?.['call_id'] ?? ''),
          ev.error ?? '',
          JSON.stringify(ev.payload ?? {}),
        ]
          .join(' ')
          .toLowerCase()
        if (!haystack.includes(needle)) return false
      }
      return true
    })
  }, [events, onlyErrors, query, selectedRunId, selectedTypes])

  const toggleType = (type: TraceEventType) => {
    setOnlyErrors(false)
    setSelectedTypes((prev) =>
      prev.includes(type) ? prev.filter((item) => item !== type) : [...prev, type],
    )
  }

  const applyPreset = (presetId: string, types: TraceEventType[]) => {
    if (presetId === 'errors') {
      setSelectedTypes(ALL_TRACE_TYPES)
      setOnlyErrors(true)
    } else {
      setOnlyErrors(false)
      setSelectedTypes(types)
    }
  }

  const doExport = async () => {
    if (exporting) return
    setExporting(true)
    setError(null)
    try {
      const all = nextAfterSeq == null ? events : await fetchAllTrace(conversationId)
      setEvents(all)
      setNextAfterSeq(null)
      lastSeqRef.current = all[all.length - 1]?.seq ?? lastSeqRef.current
      const { fileName, size } = exportTraceFile(conversation, all, redactedExport)
      setNotice(
        `已导出 ${all.length} 条到 ${fileName}（${formatBytes(size)}，${redactedExport ? '脱敏' : '原样'}）`,
      )
    } catch (cause) {
      setError(describe(cause))
    } finally {
      setExporting(false)
    }
  }

  const isFiltered =
    onlyErrors ||
    Boolean(selectedRunId) ||
    Boolean(query.trim()) ||
    selectedTypes.length !== ALL_TRACE_TYPES.length

  return (
    <div className="trace-drawer-backdrop" onClick={onClose}>
      <aside
        className="trace-drawer"
        role="dialog"
        aria-modal="true"
        aria-label="轨迹调试视图（只读）"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="trace-drawer-head">
          <div className="trace-drawer-title">
            <span className="trace-drawer-name">轨迹调试</span>
            <span className="dim small">
              {conversation.title || '当前对话'} · 只读 ·{' '}
              {isFiltered ? `${filteredEvents.length} / ${events.length}` : events.length}
              {nextAfterSeq != null ? '+' : ''} 条事件
              {isRunning ? ' · 实时更新中' : ''}
            </span>
          </div>
          <div className="trace-drawer-actions">
            <label
              className="switch trace-export-redact"
              title="隐藏请求头、响应头、临时文件内容、环境变量与上下文正文（默认开启）"
            >
              <input
                type="checkbox"
                checked={redactedExport}
                onChange={(event) => setRedactedExport(event.target.checked)}
              />
              <span>脱敏导出</span>
            </label>
            <button
              type="button"
              className="btn ghost sm"
              onClick={() => void loadFirstPage()}
              disabled={loading || exporting}
              title="重新读取当前对话的轨迹（只有 GET）"
            >
              刷新
            </button>
            <button
              type="button"
              className="btn ghost sm"
              onClick={() => void doExport()}
              disabled={loading || exporting || events.length === 0}
              title="把这条对话的轨迹导出成 JSON 文件"
            >
              {exporting ? '导出中…' : '导出'}
            </button>
            <button type="button" className="btn ghost sm" onClick={onClose} aria-label="关闭">
              ✕
            </button>
          </div>
        </div>

        <div className="trace-drawer-note">
          轨迹含系统提示词、临时文件与用户内容，请勿外传；默认「脱敏导出」会自动剥离正文与头信息。
        </div>

        {pruned && (
          <div className="banner warn trace-drawer-banner">
            早期轨迹事件已触发单对话保留上限并自动清理（当前从 seq={minSeq ?? '?'} 起）。
          </div>
        )}
        {error && <div className="banner err trace-drawer-banner">{error}</div>}
        {notice && <div className="banner ok trace-drawer-banner">{notice}</div>}

        {events.length > 0 && (
          <div className="trace-filter-bar">
            <div className="trace-filter-row">
              <div className="trace-presets">
                {PRESETS.map((preset) => {
                  const active =
                    preset.id === 'errors'
                      ? onlyErrors
                      : !onlyErrors &&
                        selectedTypes.length === preset.types.length &&
                        preset.types.every((t) => selectedTypes.includes(t))
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      className={`trace-pill${active ? ' active' : ''}`}
                      onClick={() => applyPreset(preset.id, preset.types)}
                    >
                      {preset.label}
                    </button>
                  )
                })}
              </div>
              {runOptions.length > 1 && (
                <select
                  className="trace-run-select"
                  value={selectedRunId}
                  onChange={(event) => setSelectedRunId(event.target.value)}
                  aria-label="按运行筛选"
                >
                  <option value="">全部运行 ({runOptions.length})</option>
                  {runOptions.map((rid, idx) => (
                    <option key={rid} value={rid}>
                      #{idx + 1} · {rid.slice(0, 8)}
                    </option>
                  ))}
                </select>
              )}
              <input
                type="search"
                className="trace-search"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="搜索工具名 / call_id / 错误 / 文本…"
              />
            </div>
            <div className="trace-type-pills">
              {ALL_TRACE_TYPES.map((type) => {
                const active = selectedTypes.includes(type)
                return (
                  <button
                    key={type}
                    type="button"
                    className={`trace-pill sm${active ? ' active' : ''}`}
                    onClick={() => toggleType(type)}
                  >
                    {traceTypeLabel(type)}
                  </button>
                )
              })}
            </div>
          </div>
        )}

        <div className="trace-drawer-body" ref={scrollRef}>
          {loading ? (
            <div className="row trace-drawer-loading">
              <span className="spin">◌</span> 正在读取轨迹…
            </div>
          ) : events.length === 0 ? (
            <div className="empty">
              <div className="empty-icon">🧭</div>
              <p>这条对话还没有轨迹事件</p>
              <p className="dim small" style={{ marginTop: 6 }}>
                调试模式默认关闭：开启后从下一轮开始采集。历史轮次不会补采，所以这里可能是空的。
              </p>
            </div>
          ) : filteredEvents.length === 0 ? (
            <div className="empty">
              <p>当前筛选条件下没有匹配的事件</p>
              <button
                type="button"
                className="btn ghost sm"
                style={{ marginTop: 8 }}
                onClick={() => {
                  setSelectedTypes(ALL_TRACE_TYPES)
                  setOnlyErrors(false)
                  setSelectedRunId('')
                  setQuery('')
                }}
              >
                清空筛选
              </button>
            </div>
          ) : (
            <>
              <TraceTimeline
                events={filteredEvents}
                allEvents={events}
                onJumpToMessage={
                  onJumpToMessage
                    ? (messageId) => {
                        const jumped = onJumpToMessage(messageId)
                        if (jumped === false) {
                          setNotice('未在当前对话视图中找到该消息（可能尚未加载或已被替换）')
                        }
                      }
                    : undefined
                }
              />
              {nextAfterSeq != null && (
                <button
                  type="button"
                  className="btn ghost sm trace-load-more"
                  onClick={() => void loadMore()}
                  disabled={loadingMore}
                >
                  {loadingMore ? '加载中…' : '加载后续事件'}
                </button>
              )}
            </>
          )}
        </div>

        <div className="trace-drawer-foot">
          <span className="dim small">
            {events.length > 0
              ? `最早 ${formatTraceTime(events[0].timestamp)} · 最新 ${formatTraceTime(events[events.length - 1].timestamp)}`
              : '只读：本面板不会发起任何写请求'}
          </span>
          {events.length > 0 && (
            <button type="button" className="btn ghost sm" onClick={jumpToLatest}>
              跳到最新
            </button>
          )}
        </div>
      </aside>
    </div>
  )
}

function formatBytes(size: number): string {
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / (1024 * 1024)).toFixed(1)} MB`
}

function describe(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403) return `后端拒绝了轨迹读取（403）：${error.message}`
    return `${error.status} · ${error.message}`
  }
  return error instanceof Error ? error.message : String(error)
}
