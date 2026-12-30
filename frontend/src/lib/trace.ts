/**
 * 轨迹调试视图的取数与导出工具（只读旁路，不碰对话状态）。
 *
 * 与 `docs/功能文档/轨迹调试视图.md` 的「前端交互」对齐：
 * - 分页拉取：`GET /trace` 按 `seq` 升序，`next_after_seq` 为空即到底；
 * - 导出：后端暂未提供流式导出接口，先由前端拼 JSON Blob 下载；
 * - 脱敏：入库前后端已统一脱敏，这里在**展示 / 复制 / 导出**前再做一道
 *   「请求头、上下文快照正文」的可选擦除（导出默认开启）。
 *
 * 本文件不产生任何写请求：调用方拿到的全是 GET 与浏览器本地的 Blob 下载。
 */
import { api } from './api'
import type { Conversation, TraceEvent, TraceEventType } from './types'

/** 与后端 `MAX_PAGE_LIMIT` 无关的单页默认条数：首屏一页，展开大会话再往后翻。 */
export const TRACE_PAGE_SIZE = 100

/** 全部 9 类轨迹事件（顺序与界面筛选栏展示一致）。 */
export const ALL_TRACE_TYPES: TraceEventType[] = [
  'context_snapshot',
  'run_lifecycle',
  'request',
  'response',
  'model_output',
  'tool_call',
  'tool_result',
  'usage_metrics',
  'runtime_event',
]

/** 类型徽标文案：与后端 `TraceEvent.type` 一一对应。 */
const TYPE_LABELS: Record<TraceEventType, string> = {
  context_snapshot: '上下文快照',
  request: '模型请求',
  response: '模型响应',
  tool_call: '工具调用',
  tool_result: '工具结果',
  run_lifecycle: '运行周期',
  model_output: '模型输出',
  usage_metrics: '用量指标',
  runtime_event: '运行事件',
}

export function traceTypeLabel(type: string): string {
  return TYPE_LABELS[type as TraceEventType] ?? type
}

/**
 * 一条事件的「来源标注」：说清这条数据是从哪个环节采的。
 *
 * 这是方案 §10 偏差 1（CLI 内核拿不到真实 HTTP 报文）在界面上的落地一半：
 * 来源必须写明，不能让 CLI 的进程入参冒充「模型请求体」。
 */
export function traceSource(event: TraceEvent): string {
  const transport = event.payload?.['transport']
  const kind = event.payload?.['kind']
  if (transport === 'http') return '来源：API 内核 HTTP 调用（真实请求 / 响应）'
  if (transport === 'gateway') return '来源：记录网关转发（CLI 内核真实请求 / 响应，已脱敏）'
  if (transport === 'cli') return '来源：CLI 内核子进程（进程入参 / 原始输出，非模型报文）'
  if (event.type === 'tool_call' || event.type === 'tool_result') return '来源：运行层规范化工具事件'
  if (event.type === 'context_snapshot') return '来源：每轮组装完成后的上下文快照'
  if (event.type === 'run_lifecycle') {
    return `来源：运行生命周期（${String(event.payload?.['phase'] ?? '') || 'state'}）`
  }
  if (event.type === 'model_output') return '来源：模型流式输出分段聚合'
  if (event.type === 'usage_metrics') {
    return `来源：用量与上下文指标（${String(kind ?? 'metrics')}）`
  }
  if (event.type === 'runtime_event') {
    return `来源：运行期事件（${String(kind ?? 'event')}）`
  }
  return `来源：trace_events（type=${event.type}）`
}

/**
 * 判断某条 CLI 事件之后是否需要显示「不可见环节」提示。
 *
 * 若同轮（同 `run_id`）已采到 `transport === 'gateway'` 真实报文，则不再冗余警告；
 * 否则优先读取同轮 `context_snapshot.payload.gateway.recording_gateway` 展示精确原因。
 */
export function hasInvisibleSegment(
  event: TraceEvent,
  runHasGatewayEvents = false,
): boolean {
  const transport = event.payload?.['transport']
  return (
    !runHasGatewayEvents &&
    (event.type === 'request' || event.type === 'response') &&
    transport === 'cli'
  )
}

/** CLI 不可见环节的占位文案（含精确原因说明）。 */
export const INVISIBLE_SEGMENT_NOTE =
  '不可见环节：本条只记录 CLI 进程入参（invocation）与原始输出（raw_lines），不含模型报文。' +
  '若本轮经记录网关转发且已开启调试，真实请求 / 响应见同轮的「记录网关转发」事件。'

export function invisibleSegmentReason(snapshot?: TraceEvent | null): string {
  const gateway = snapshot?.payload?.['gateway']
  if (gateway && typeof gateway === 'object') {
    const rg = (gateway as Record<string, unknown>)['recording_gateway']
    if (rg && typeof rg === 'object') {
      const reason = (rg as Record<string, unknown>)['reason']
      if (typeof reason === 'string' && reason.trim()) {
        return `不可见环节：${reason}。本条仅记录 CLI 进程入参 / 原始输出。`
      }
    }
  }
  return INVISIBLE_SEGMENT_NOTE
}

/** 按轮次 + `run_id` 拆分后的分组结构（避免重生成混在同一运行块内）。 */
export interface TraceRunGroup {
  runKey: string
  runId: string | null
  events: TraceEvent[]
  hasGatewayEvents: boolean
  snapshot: TraceEvent | null
  lifecycleFinish: TraceEvent | null
}

export interface TraceTurnGroup {
  turnIndex: number
  runs: TraceRunGroup[]
}

export function groupTraceTurns(events: TraceEvent[]): TraceTurnGroup[] {
  const turnMap = new Map<number, TraceRunGroup[]>()
  const runLookup = new Map<string, TraceRunGroup>()

  for (const ev of events) {
    let runs = turnMap.get(ev.turn_index)
    if (!runs) {
      runs = []
      turnMap.set(ev.turn_index, runs)
    }
    const runKey = `${ev.turn_index}::${ev.run_id ?? '__none__'}`
    let runGroup = runLookup.get(runKey)
    if (!runGroup) {
      runGroup = {
        runKey,
        runId: ev.run_id ?? null,
        events: [],
        hasGatewayEvents: false,
        snapshot: null,
        lifecycleFinish: null,
      }
      runLookup.set(runKey, runGroup)
      runs.push(runGroup)
    }
    runGroup.events.push(ev)
    if (ev.payload?.['transport'] === 'gateway') {
      runGroup.hasGatewayEvents = true
    }
    if (ev.type === 'context_snapshot' && !runGroup.snapshot) {
      runGroup.snapshot = ev
    }
    if (ev.type === 'run_lifecycle' && ev.payload?.['phase'] === 'finished') {
      runGroup.lifecycleFinish = ev
    }
  }

  return Array.from(turnMap.entries())
    .sort(([a], [b]) => a - b)
    .map(([turnIndex, runs]) => ({ turnIndex, runs }))
}

export interface ToolPair {
  call?: TraceEvent
  result?: TraceEvent
}

export function pairToolEvents(events: TraceEvent[]): Map<string, ToolPair> {
  const map = new Map<string, ToolPair>()
  for (const ev of events) {
    if (ev.type !== 'tool_call' && ev.type !== 'tool_result') continue
    const callId = ev.payload?.['call_id']
    if (callId == null || callId === '') continue
    const key = String(callId)
    const entry = map.get(key) ?? {}
    if (ev.type === 'tool_call') entry.call = ev
    if (ev.type === 'tool_result') entry.result = ev
    map.set(key, entry)
  }
  return map
}

function previewText(value: unknown, maxLen = 72): string {
  if (typeof value !== 'string') return ''
  const single = value.replace(/\s+/g, ' ').trim()
  if (single.length <= maxLen) return single
  return `${single.slice(0, maxLen)}…`
}

/** 为每条轨迹事件生成 1 行紧凑摘要，方便不点开就看懂发生了什么。 */
export function summarizeTraceEvent(event: TraceEvent): string {
  const p = event.payload ?? {}
  switch (event.type) {
    case 'context_snapshot': {
      const model = typeof p['model'] === 'string' ? p['model'] : ''
      const mode = typeof p['run_mode'] === 'string' ? p['run_mode'] : ''
      const historyCount = typeof p['history_count'] === 'number' ? p['history_count'] : null
      const pieces = [model, mode, historyCount != null ? `历史 ${historyCount} 条` : ''].filter(Boolean)
      return pieces.join(' · ') || '上下文快照'
    }
    case 'request': {
      if (p['transport'] === 'cli') {
        if (Array.isArray(p['outbound'])) {
          return `JSON-RPC 写回 #${String(p['outbound_seq'] ?? '')}`
        }
        const inv = p['invocation'] as Record<string, unknown> | undefined
        const argv = Array.isArray(inv?.['argv']) ? (inv['argv'] as unknown[]).join(' ') : ''
        return previewText(argv || 'CLI 启动', 80)
      }
      const method = typeof p['method'] === 'string' ? p['method'] : 'POST'
      const target = typeof p['path'] === 'string' ? p['path'] : (typeof p['url'] === 'string' ? p['url'] : '')
      const model = typeof p['model'] === 'string' ? p['model'] : ''
      return previewText([method, target, model].filter(Boolean).join(' '), 88)
    }
    case 'response': {
      if (p['transport'] === 'cli') {
        const code = p['exit_code']
        const count = p['raw_line_count']
        return `exit=${code ?? '—'}${typeof count === 'number' ? ` · ${count} 行` : ''}`
      }
      const status = p['status_code']
      const finish = typeof p['finish_reason'] === 'string' ? p['finish_reason'] : ''
      const assembled = p['assembled'] as Record<string, unknown> | undefined
      const text = typeof assembled?.['text'] === 'string'
        ? assembled['text']
        : (typeof assembled?.['content'] === 'string' ? assembled['content'] : '')
      const head = [`HTTP ${status ?? '—'}`, finish].filter(Boolean).join(' · ')
      return text ? `${head} · ${previewText(text, 56)}` : head
    }
    case 'tool_call': {
      const name = typeof p['name'] === 'string' ? p['name'] : 'tool'
      const inputStr = p['input'] ? previewText(JSON.stringify(p['input']), 60) : ''
      return inputStr ? `${name}(${inputStr})` : name
    }
    case 'tool_result': {
      const name = typeof p['name'] === 'string' ? `${p['name']} ` : ''
      const errTag = p['is_error'] ? '[错误] ' : ''
      const out = previewText(typeof p['output'] === 'string' ? p['output'] : JSON.stringify(p['output'] ?? ''), 64)
      return `${errTag}${name}${out}`.trim() || '工具返回'
    }
    case 'model_output': {
      const seg = typeof p['segment_index'] === 'number' ? `#${p['segment_index'] + 1} ` : ''
      const text = previewText(typeof p['text'] === 'string' && p['text'] ? p['text'] : p['thinking'], 68)
      return `${seg}${text || '（空输出）'}`
    }
    case 'usage_metrics': {
      const kind = typeof p['kind'] === 'string' ? p['kind'] : 'usage'
      const input = p['input_tokens'] ?? p['prompt_tokens']
      const output = p['output_tokens'] ?? p['completion_tokens']
      if (input != null || output != null) {
        return `${kind} · in=${String(input ?? '—')} / out=${String(output ?? '—')}`
      }
      if (p['used'] != null || p['tokens'] != null) {
        return `${kind} · ${String(p['used'] ?? p['tokens'])}`
      }
      return kind
    }
    case 'run_lifecycle': {
      const phase = p['phase'] === 'started' ? '开始' : (p['phase'] === 'finished' ? '结束' : String(p['phase'] ?? ''))
      const status = typeof p['status'] === 'string' ? ` · ${p['status']}` : ''
      return `${phase}${status}`
    }
    case 'runtime_event': {
      const kind = typeof p['kind'] === 'string' ? p['kind'] : 'event'
      const msg = previewText(p['message'] ?? event.error ?? '', 68)
      return msg ? `[${kind}] ${msg}` : `[${kind}]`
    }
    default:
      return traceTypeLabel(event.type)
  }
}

/** 单条时间的展示文案：今天只显示时分秒，其余显示日期 + 时分（与列表同口径，多了秒）。 */
export function formatTraceTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (value: number) => String(value).padStart(2, '0')
  const time = `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  if (
    date.getFullYear() === new Date().getFullYear() &&
    date.getMonth() === new Date().getMonth() &&
    date.getDate() === new Date().getDate()
  ) {
    return time
  }
  const day = `${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
  return `${day} ${time}`
}

/** 耗时文案：`duration_ms` 只在 request / response / tool 上存在。 */
export function formatDuration(ms: number | null | undefined): string {
  if (ms == null || Number.isNaN(ms) || ms < 0) return ''
  if (ms < 1000) return `${Math.round(ms)} ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`
  const minutes = Math.floor(ms / 60_000)
  return `${minutes} min ${Math.round((ms - minutes * 60_000) / 1000)} s`
}

/**
 * 从第一页开始把一条对话的轨迹全部拉完（导出前必须拉全：前端此刻可能只翻了一页）。
 *
 * 上限硬编码 30 页（3000 条）：比后端单会话 2000 条的裁剪线更宽，超出说明数据
 * 异常，宁可导出不完整也不无休止请求。
 */
export async function fetchAllTrace(
  conversationId: string,
  onPage?: (items: TraceEvent[], total: number) => void,
): Promise<TraceEvent[]> {
  const all: TraceEvent[] = []
  let afterSeq = 0
  for (let page = 0; page < 30; page += 1) {
    const next = await api.fetchTrace(conversationId, afterSeq, TRACE_PAGE_SIZE)
    all.push(...next.items)
    onPage?.(next.items, all.length)
    if (next.next_after_seq == null) return all
    afterSeq = next.next_after_seq
  }
  return all
}

/**
 * 脱敏一道事件：隐藏 `request.headers`、`invocation.files_content`、`invocation.env_safe`、
 * `response.headers`、以及上下文快照里的系统提示词正文与历史正文。
 */
export function redactEvent(event: TraceEvent): TraceEvent {
  const payload: Record<string, unknown> = { ...event.payload }
  if (event.type === 'request') {
    if ('headers' in payload) payload['headers'] = { redacted: true }
    const inv = payload['invocation']
    if (inv && typeof inv === 'object') {
      const safeInv: Record<string, unknown> = { ...(inv as Record<string, unknown>) }
      if ('files_content' in safeInv) safeInv['files_content'] = { redacted: true }
      if ('env_safe' in safeInv) safeInv['env_safe'] = { redacted: true }
      payload['invocation'] = safeInv
    }
  }
  if (event.type === 'response') {
    if ('headers' in payload) payload['headers'] = { redacted: true }
  }
  if (event.type === 'context_snapshot') {
    const systemPrompt = payload['system_prompt']
    if (typeof systemPrompt === 'string' && systemPrompt.length > 0) {
      payload['system_prompt'] = { redacted: true, chars: systemPrompt.length }
    } else if (systemPrompt && typeof systemPrompt === 'object') {
      const sp = systemPrompt as Record<string, unknown>
      if ('content' in sp) {
        payload['system_prompt'] = {
          chars: sp['chars'],
          sha256_prefix: sp['sha256_prefix'],
          redacted: true,
        }
      }
    }
    const history = payload['history']
    if (Array.isArray(history)) {
      payload['history'] = history.map((entry) =>
        entry && typeof entry === 'object' && 'content' in entry
          ? { ...entry, content: '（脱敏导出：历史正文已隐藏）' }
          : entry,
      )
    }
  }
  return { ...event, payload }
}

/** 导出文件的结构：元信息 + 全量事件，`redacted` 标记有没有做脱敏。 */
export interface TraceExportFile {
  version: 1
  exported_at: string
  conversation: { id: string; title: string; agent_profile_id: string }
  redacted: boolean
  events: TraceEvent[]
}

/** 生成导出文件名：`trace-<对话id>-<yyyyMMdd-HHmmss>.json`。 */
export function traceExportFileName(conversationId: string, at: Date = new Date()): string {
  const pad = (value: number) => String(value).padStart(2, '0')
  const stamp = `${at.getFullYear()}${pad(at.getMonth() + 1)}${pad(at.getDate())}` +
    `-${pad(at.getHours())}${pad(at.getMinutes())}${pad(at.getSeconds())}`
  return `trace-${conversationId}-${stamp}.json`
}

/** 下载一份轨迹导出：元信息 + 全量事件，可选脱敏（默认开）。 */
export function exportTraceFile(
  conversation: Pick<Conversation, 'id' | 'title' | 'agent_profile_id'>,
  events: TraceEvent[],
  redacted: boolean,
): { fileName: string; size: number } {
  const file: TraceExportFile = {
    version: 1,
    exported_at: new Date().toISOString(),
    conversation: {
      id: conversation.id,
      title: conversation.title,
      agent_profile_id: conversation.agent_profile_id,
    },
    redacted,
    events: redacted ? events.map(redactEvent) : events,
  }
  const text = JSON.stringify(file, null, 2)
  const blob = new Blob([text], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  try {
    const link = document.createElement('a')
    const fileName = traceExportFileName(conversation.id)
    link.href = url
    link.download = fileName
    document.body.appendChild(link)
    link.click()
    link.remove()
    return { fileName, size: blob.size }
  } finally {
    URL.revokeObjectURL(url)
  }
}
