import { useEffect, useRef, useState } from 'react'
import { ClipboardIcon } from './Icons'
import { copyText } from '../lib/clipboard'
import {
  formatDuration,
  formatTraceTime,
  summarizeTraceEvent,
  traceSource,
  traceTypeLabel,
} from '../lib/trace'
import type { TraceEvent, TraceEventType } from '../lib/types'

/** 展开后 `<pre>` 默认只渲染前 200 行：大会话的超长 payload 不该把浏览器拖死。 */
const JSON_PREVIEW_LINES = 200

const BADGE_CLASS: Record<TraceEventType, string> = {
  context_snapshot: 'trace-badge ctx',
  request: 'trace-badge req',
  response: 'trace-badge res',
  tool_call: 'trace-badge call',
  tool_result: 'trace-badge result',
  run_lifecycle: 'trace-badge lifecycle',
  model_output: 'trace-badge output',
  usage_metrics: 'trace-badge usage',
  runtime_event: 'trace-badge runtime',
}

export interface TracePairInfo {
  label: string
  isError?: boolean
  onJump: () => void
}

/**
 * 时间线上的一条轨迹事件：默认折叠，展开支持「结构化视图 / 原始 JSON」双视图切换。
 *
 * 只读：组件内绝不发起任何网络请求。
 */
export function TraceEntry({
  event,
  highlighted = false,
  pairInfo,
}: {
  event: TraceEvent
  highlighted?: boolean
  pairInfo?: TracePairInfo
}) {
  const [copied, setCopied] = useState(false)
  const [showAll, setShowAll] = useState(false)
  const [viewMode, setViewMode] = useState<'structured' | 'json'>('structured')
  const timerRef = useRef<number | null>(null)
  useEffect(() => () => {
    if (timerRef.current != null) window.clearTimeout(timerRef.current)
  }, [])

  const json = JSON.stringify(event.payload, null, 2)
  const lines = json.length > 0 ? json.split('\n') : ['(空)']
  const clipped = !showAll && lines.length > JSON_PREVIEW_LINES
  const shown = clipped ? [...lines.slice(0, JSON_PREVIEW_LINES), '…'] : lines

  const copy = async () => {
    const ok = await copyText(JSON.stringify(event, null, 2))
    setCopied(ok)
    if (timerRef.current != null) window.clearTimeout(timerRef.current)
    timerRef.current = window.setTimeout(() => setCopied(false), 1600)
  }

  return (
    <details
      className={`trace-entry${highlighted ? ' highlighted' : ''}`}
      data-trace-event-id={event.id}
    >
      <summary>
        <span className={BADGE_CLASS[event.type] ?? 'trace-badge'}>
          {traceTypeLabel(event.type)}
        </span>
        <span className="trace-entry-time mono-sm">{formatTraceTime(event.timestamp)}</span>
        {event.duration_ms != null && (
          <span className="trace-entry-dur mono-sm">{formatDuration(event.duration_ms)}</span>
        )}
        {event.error && <span className="pill err">出错</span>}
        {event.truncated && <span className="pill warn">已截断</span>}
        <span className="trace-entry-summary">{summarizeTraceEvent(event)}</span>
        {pairInfo && (
          <button
            type="button"
            className={`trace-pair-btn${pairInfo.isError ? ' err' : ''}`}
            onClick={(cause) => {
              cause.preventDefault()
              cause.stopPropagation()
              pairInfo.onJump()
            }}
          >
            {pairInfo.label}
          </button>
        )}
        <button
          type="button"
          className="btn ghost sm trace-copy"
          onClick={(cause) => {
            cause.preventDefault()
            cause.stopPropagation()
            void copy()
          }}
          aria-label={`复制这条${traceTypeLabel(event.type)}的原始 JSON`}
        >
          <ClipboardIcon size={13} />
          {copied ? '已复制' : '复制'}
        </button>
      </summary>
      <div className="trace-entry-body">
        <div className="trace-entry-toolbar">
          <div className="trace-tabs">
            <button
              type="button"
              className={`trace-tab${viewMode === 'structured' ? ' active' : ''}`}
              onClick={() => setViewMode('structured')}
            >
              结构化视图
            </button>
            <button
              type="button"
              className={`trace-tab${viewMode === 'json' ? ' active' : ''}`}
              onClick={() => setViewMode('json')}
            >
              原始 JSON
            </button>
          </div>
          <span className="dim small">
            {traceSource(event)} · seq={event.seq}
          </span>
        </div>

        {event.error && <div className="banner err">采集说明：{event.error}</div>}

        {viewMode === 'structured' ? (
          <StructuredPayload event={event} />
        ) : (
          <>
            <pre className="trace-json">{shown.join('\n')}</pre>
            {clipped && (
              <button type="button" className="btn ghost sm" onClick={() => setShowAll(true)}>
                显示全部（共 {lines.length} 行）
              </button>
            )}
          </>
        )}
      </div>
    </details>
  )
}

function KVGrid({ rows }: { rows: Array<[string, string | number | boolean | null | undefined]> }) {
  const visible = rows.filter(([, val]) => val !== undefined && val !== null && val !== '')
  if (visible.length === 0) return null
  return (
    <div className="trace-kv-grid">
      {visible.map(([key, val]) => (
        <div className="trace-kv" key={key}>
          <span className="trace-kv-key">{key}</span>
          <span className="trace-kv-val mono-sm">{String(val)}</span>
        </div>
      ))}
    </div>
  )
}

function CollapsibleBlock({
  title,
  content,
  defaultOpen = false,
}: {
  title: string
  content: unknown
  defaultOpen?: boolean
}) {
  if (content === undefined || content === null || content === '') return null
  const text = typeof content === 'string' ? content : JSON.stringify(content, null, 2)
  return (
    <details className="trace-subblock" open={defaultOpen}>
      <summary>{title}</summary>
      <pre className="trace-json">{text}</pre>
    </details>
  )
}

function StructuredPayload({ event }: { event: TraceEvent }) {
  const p = event.payload ?? {}

  if (event.type === 'context_snapshot') {
    const sp = p['system_prompt'] as Record<string, unknown> | null | undefined
    const gw = p['gateway'] as Record<string, unknown> | null | undefined
    const rg = gw?.['recording_gateway'] as Record<string, unknown> | undefined
    const sessionPlan = p['session_plan'] as Record<string, unknown> | undefined
    const skills = Array.isArray(p['skills']) ? (p['skills'] as string[]) : []
    const mcpServers = Array.isArray(p['mcp_servers']) ? (p['mcp_servers'] as string[]) : []
    const notices = [
      ...((p['skill_warnings'] as string[]) ?? []),
      ...((p['mcp_warnings'] as string[]) ?? []),
      ...((p['context_notices'] as string[]) ?? []),
    ]
    return (
      <div className="trace-structured">
        <KVGrid
          rows={[
            ['模型', String(p['model'] ?? '')],
            ['内核', String(p['agent_type_id'] ?? '')],
            ['运行时', String(p['runtime'] ?? '')],
            ['运行模式', String(p['run_mode'] ?? '')],
            ['网关', gw?.['name'] ? `${String(gw['name'])} (${String(gw['protocol'] ?? '')})` : ''],
            ['记录网关', rg?.['status'] ? `${String(rg['status'])}${rg['reason'] ? ` · ${String(rg['reason'])}` : ''}` : ''],
            ['会话续接', sessionPlan?.['resumed_id'] ? String(sessionPlan['resumed_id']) : '新会话'],
            ['历史条数', typeof p['history_count'] === 'number' ? p['history_count'] : null],
            ['技能', skills.length > 0 ? skills.join(', ') : '无'],
            ['MCP', mcpServers.length > 0 ? mcpServers.join(', ') : '无'],
          ]}
        />
        {sp?.['content'] != null && (
          <CollapsibleBlock
            title={`系统提示词（${String(sp['chars'] ?? '')} 字符 · hash ${String(sp['sha256_prefix'] ?? '')}）`}
            content={sp['content']}
          />
        )}
        <CollapsibleBlock title="本轮 Prompt" content={p['prompt']} defaultOpen />
        {notices.length > 0 && (
          <CollapsibleBlock title={`准备期告警 / 说明（${notices.length}）`} content={notices.join('\n')} />
        )}
      </div>
    )
  }

  if (event.type === 'request') {
    if (p['transport'] === 'cli') {
      const inv = p['invocation'] as Record<string, unknown> | undefined
      if (Array.isArray(p['outbound'])) {
        return (
          <div className="trace-structured">
            <KVGrid rows={[['写回序号', String(p['outbound_seq'] ?? '')]]} />
            <CollapsibleBlock title="JSON-RPC outbound 帧" content={p['outbound']} defaultOpen />
          </div>
        )
      }
      const filesContent = inv?.['files_content'] as Record<string, string> | undefined
      return (
        <div className="trace-structured">
          <KVGrid
            rows={[
              ['工作目录', String(inv?.['cwd'] ?? '')],
              ['环境变量键', Array.isArray(inv?.['env_keys']) ? (inv['env_keys'] as string[]).length : null],
            ]}
          />
          <CollapsibleBlock title="启动命令 argv" content={inv?.['argv']} defaultOpen />
          {inv?.['stdin'] != null && <CollapsibleBlock title="stdin" content={inv['stdin']} />}
          {inv?.['env_safe'] != null && (
            <CollapsibleBlock title="适配器环境变量（已脱敏）" content={inv['env_safe']} />
          )}
          {filesContent && Object.keys(filesContent).length > 0 && (
            <div className="trace-file-list">
              {Object.entries(filesContent).map(([fileName, content]) => (
                <CollapsibleBlock key={fileName} title={`临时文件：${fileName}`} content={content} />
              ))}
            </div>
          )}
        </div>
      )
    }

    const body = (p['body'] as Record<string, unknown> | undefined) ?? {}
    const messages = Array.isArray(body['messages']) ? (body['messages'] as Array<Record<string, unknown>>) : null
    const tools = Array.isArray(body['tools']) ? body['tools'] : null
    return (
      <div className="trace-structured">
        <KVGrid
          rows={[
            ['方法', String(p['method'] ?? 'POST')],
            ['地址', String(p['url'] ?? p['path'] ?? '')],
            ['模型', String(p['model'] ?? body['model'] ?? '')],
            ['步骤', p['step'] != null ? String(p['step']) : null],
            ['工具定义数', tools ? tools.length : null],
          ]}
        />
        {p['headers'] != null && <CollapsibleBlock title="请求头（已脱敏）" content={p['headers']} />}
        {messages && messages.length > 0 ? (
          <div className="trace-msg-list">
            {messages.map((msg, idx) => (
              <CollapsibleBlock
                key={idx}
                title={`[${idx + 1}] role=${String(msg['role'] ?? 'unknown')}`}
                content={msg['content'] ?? msg}
                defaultOpen={idx === messages.length - 1}
              />
            ))}
          </div>
        ) : (
          <CollapsibleBlock title="请求体" content={body} defaultOpen />
        )}
      </div>
    )
  }

  if (event.type === 'response') {
    if (p['transport'] === 'cli') {
      return (
        <div className="trace-structured">
          <KVGrid
            rows={[
              ['退出码', p['exit_code'] != null ? String(p['exit_code']) : null],
              ['耗时', formatDuration(event.duration_ms)],
              ['原始行数', typeof p['raw_line_count'] === 'number' ? p['raw_line_count'] : null],
            ]}
          />
          {p['stderr_tail'] != null && (
            <CollapsibleBlock title="stderr 尾部" content={p['stderr_tail']} defaultOpen />
          )}
          <CollapsibleBlock title="原始输出行 raw_lines" content={p['raw_lines']} />
        </div>
      )
    }
    const assembled = p['assembled'] as Record<string, unknown> | undefined
    const body = p['body'] as Record<string, unknown> | string | undefined
    return (
      <div className="trace-structured">
        <KVGrid
          rows={[
            ['HTTP 状态', p['status_code'] != null ? String(p['status_code']) : null],
            ['finish_reason', String(p['finish_reason'] ?? assembled?.['finish_reason'] ?? '')],
            ['耗时', formatDuration(event.duration_ms)],
            ['字节数', typeof p['bytes'] === 'number' ? p['bytes'] : null],
          ]}
        />
        {p['headers'] != null && <CollapsibleBlock title="响应头（白名单）" content={p['headers']} />}
        {assembled && (
          <>
            {(assembled['thinking'] || assembled['reasoning']) != null &&
              String(assembled['thinking'] ?? assembled['reasoning'] ?? '').length > 0 && (
                <CollapsibleBlock
                  title="拼装思考"
                  content={assembled['thinking'] ?? assembled['reasoning']}
                />
              )}
            {(assembled['text'] || assembled['content']) != null &&
              String(assembled['text'] ?? assembled['content'] ?? '').length > 0 && (
                <CollapsibleBlock
                  title="拼装正文"
                  content={assembled['text'] ?? assembled['content']}
                  defaultOpen
                />
              )}
            {Array.isArray(assembled['tool_calls']) && assembled['tool_calls'].length > 0 && (
              <CollapsibleBlock title="拼装工具调用" content={assembled['tool_calls']} defaultOpen />
            )}
          </>
        )}
        {typeof body === 'string' && body.length > 0 && (
          <CollapsibleBlock title="错误 / 响应正文" content={body} defaultOpen />
        )}
        {p['raw_sse'] != null && <CollapsibleBlock title="原始 SSE 帧" content={p['raw_sse']} />}
        {body && typeof body === 'object' && 'sse_events' in body && (
          <CollapsibleBlock title="原始 SSE 事件列表" content={body['sse_events']} />
        )}
      </div>
    )
  }

  if (event.type === 'tool_call' || event.type === 'tool_result') {
    return (
      <div className="trace-structured">
        <KVGrid
          rows={[
            ['工具名', String(p['name'] ?? '')],
            ['call_id', String(p['call_id'] ?? '')],
            ['步骤', p['step'] != null ? String(p['step']) : null],
            ['耗时', formatDuration(event.duration_ms)],
            ['是否出错', event.type === 'tool_result' ? (p['is_error'] ? '是' : '否') : null],
          ]}
        />
        {event.type === 'tool_call' ? (
          <CollapsibleBlock title="调用入参" content={p['input']} defaultOpen />
        ) : (
          <CollapsibleBlock title="返回输出" content={p['output']} defaultOpen />
        )}
      </div>
    )
  }

  if (event.type === 'model_output') {
    return (
      <div className="trace-structured">
        <KVGrid
          rows={[
            ['分段', typeof p['segment_index'] === 'number' ? `#${p['segment_index'] + 1}` : null],
            ['思考字符数', typeof p['thinking_chars'] === 'number' ? p['thinking_chars'] : null],
            ['正文字符数', typeof p['text_chars'] === 'number' ? p['text_chars'] : null],
          ]}
        />
        {Boolean(p['thinking']) && <CollapsibleBlock title="思考过程" content={p['thinking']} />}
        {Boolean(p['text']) && <CollapsibleBlock title="输出正文" content={p['text']} defaultOpen />}
      </div>
    )
  }

  if (event.type === 'usage_metrics') {
    const entries = Object.entries(p).filter(([k]) => k !== 'kind')
    return (
      <div className="trace-structured">
        <KVGrid
          rows={[
            ['指标类型', String(p['kind'] ?? '')],
            ...entries.map(([k, v]) => [
              k,
              typeof v === 'object' ? JSON.stringify(v) : (v as string | number | boolean),
            ] as [string, string | number | boolean]),
          ]}
        />
      </div>
    )
  }

  // run_lifecycle / runtime_event
  return (
    <div className="trace-structured">
      <KVGrid
        rows={[
          ['阶段 / 种类', String(p['phase'] ?? p['kind'] ?? '')],
          ['状态', String(p['status'] ?? '')],
          ['退出码', p['exit_code'] != null ? String(p['exit_code']) : null],
          ['耗时', formatDuration(event.duration_ms)],
          ['来源', String(p['source'] ?? '')],
        ]}
      />
      {(p['detail'] != null || p['message'] != null) && (
        <CollapsibleBlock
          title="详情"
          content={p['detail'] ?? p['message']}
          defaultOpen
        />
      )}
      {p['summary'] != null && (
        <CollapsibleBlock title="整轮统计" content={p['summary']} defaultOpen />
      )}
    </div>
  )
}
