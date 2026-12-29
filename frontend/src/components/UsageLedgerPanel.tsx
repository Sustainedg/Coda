import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError, fetchUsageCsv } from '../lib/api'
import type { UsageRecordRow } from '../lib/types'
import type { UsageRangeQuery } from '../lib/usage'

/** 权威源的中文标签（与后端 usage_records.source 对应）。 */
const SOURCE_LABELS: Record<string, string> = {
  gateway: '一手网关',
  native: '原生上报',
  harness: '平台内核',
  legacy: '历史回填',
}

const SOURCE_OPTIONS: { value: string; label: string }[] = [
  { value: '', label: '全部来源' },
  { value: 'gateway', label: '一手网关' },
  { value: 'native', label: '原生上报' },
  { value: 'harness', label: '平台内核' },
  { value: 'legacy', label: '历史回填' },
]

/** 每页条数（「加载更多」按偏移追加）。 */
const PAGE = 50

/**
 * 用量页「账本明细」视图：分页浏览统一账本（与「总览」同一口径），支持来源 / 时间筛选与 CSV 导出。
 *
 * 时间范围来自用量页页头（`usageRangeQuery` 的 `start` / `end`），因此明细与总览永远对得上。
 * 默认只看含真实计费 token 的行（与总览一致）；排障需要看仅窗口快照行时可另行调用接口。
 */
export function UsageLedgerPanel({
  query,
  refreshKey,
}: {
  query: UsageRangeQuery
  /** 页头「刷新」计数器：自增即触发重新加载。 */
  refreshKey: number
}) {
  const [records, setRecords] = useState<UsageRecordRow[]>([])
  const [hasMore, setHasMore] = useState(false)
  const [loading, setLoading] = useState(true)
  const [loadingMore, setLoadingMore] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [source, setSource] = useState('')
  /** 请求序号：切时间范围 / 来源时自增，丢弃过期响应（避免慢请求覆盖新列表或串页）。 */
  const seqRef = useRef(0)

  const buildParams = useCallback(
    (offset: number) => {
      const params: {
        start?: string
        end?: string
        source?: string
        limit?: number
        offset?: number
      } = { limit: PAGE, offset }
      if (query.start) params.start = query.start
      if (query.end) params.end = query.end
      if (source) params.source = source
      return params
    },
    [query.start, query.end, source],
  )

  const load = useCallback(async () => {
    const seq = ++seqRef.current
    setLoading(true)
    setLoadingMore(false)
    try {
      const page = await api.listUsageRecords(buildParams(0))
      if (seq !== seqRef.current) return
      setRecords(page.records)
      setHasMore(page.has_more)
      setError(null)
    } catch (e) {
      if (seq !== seqRef.current) return
      setError(describe(e))
    } finally {
      if (seq === seqRef.current) setLoading(false)
    }
  }, [buildParams])

  useEffect(() => {
    void load()
  }, [load, refreshKey])

  const loadMore = async () => {
    const seq = seqRef.current
    setLoadingMore(true)
    try {
      const page = await api.listUsageRecords(buildParams(records.length))
      if (seq !== seqRef.current) return
      setRecords((prev) => [...prev, ...page.records])
      setHasMore(page.has_more)
      setError(null)
    } catch (e) {
      if (seq !== seqRef.current) return
      setError(describe(e))
    } finally {
      if (seq === seqRef.current) setLoadingMore(false)
    }
  }

  const exportCsv = async () => {
    setExporting(true)
    try {
      const params: Record<string, string> = {}
      if (query.start) params.start = query.start
      if (query.end) params.end = query.end
      if (source) params.source = source
      const blob = await fetchUsageCsv(params)
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = 'usage-records.csv'
      document.body.appendChild(link)
      link.click()
      link.remove()
      URL.revokeObjectURL(url)
      setError(null)
    } catch (e) {
      setError(describe(e))
    } finally {
      setExporting(false)
    }
  }

  return (
    <section className="stack">
      <div className="row" style={{ gap: 10, flexWrap: 'wrap', alignItems: 'center' }}>
        <span className="dim small">
          账本明细与「总览」同一口径（默认只看含真实计费 token 的行）。
        </span>
        <div className="spacer" style={{ flex: 1 }} />
        <select
          className="select"
          value={source}
          onChange={(e) => setSource(e.target.value)}
          style={{ maxWidth: 160 }}
          aria-label="来源筛选"
        >
          {SOURCE_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
        <button className="btn sm" onClick={() => void exportCsv()} disabled={exporting}>
          {exporting ? <span className="spin">◌</span> : '⬇'} 导出 CSV
        </button>
      </div>

      {error && <div className="banner err">{error}</div>}

      {loading ? (
        <p className="dim small">加载中…</p>
      ) : records.length === 0 ? (
        <p className="dim small">所选范围内没有账本记录。</p>
      ) : (
        <div className="audit-table-wrap">
          <table className="audit-table">
            <thead>
              <tr>
                <th>时间</th>
                <th>来源</th>
                <th>模型</th>
                <th title="普通输入，不含缓存；缓存另见右侧两列">输入</th>
                <th>缓存读</th>
                <th>缓存写</th>
                <th>输出</th>
                <th title="该请求当时的上下文窗口占用，不是累计消耗">窗口</th>
                <th>成本</th>
              </tr>
            </thead>
            <tbody>
              {records.map((row) => (
                <tr key={row.id}>
                  <td className="mono-sm">{fmtTime(row.created_at)}</td>
                  <td>
                    <span
                      className="pill"
                      title={
                        [
                          row.telemetry_source ? `采集：${row.telemetry_source}` : '',
                          row.response_shape ? `形状：${row.response_shape}` : '',
                          row.usage_protocol ? `协议：${row.usage_protocol}` : '',
                          row.upstream_request_id ? `上游 ID：${row.upstream_request_id}` : '',
                        ]
                          .filter(Boolean)
                          .join(' · ') || undefined
                      }
                    >
                      {SOURCE_LABELS[row.source] ?? row.source}
                    </span>
                  </td>
                  <td className="mono-sm">{row.model || '—'}</td>
                  <td className="mono-sm">{fmtTokens(row.input_tokens)}</td>
                  <td className="mono-sm">{fmtTokens(row.cache_read_tokens)}</td>
                  <td className="mono-sm">{fmtTokens(row.cache_creation_tokens)}</td>
                  <td className="mono-sm">{fmtTokens(row.output_tokens)}</td>
                  <td className="mono-sm">{fmtTokens(row.context_tokens)}</td>
                  <td className="mono-sm">{fmtCost(row.cost_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {hasMore && !loading && (
        <div className="row" style={{ justifyContent: 'center' }}>
          <button className="btn sm" onClick={() => void loadMore()} disabled={loadingMore}>
            {loadingMore ? <span className="spin">◌</span> : '↓'} 加载更多
          </button>
        </div>
      )}
    </section>
  )
}

function fmtTime(value?: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

function fmtTokens(value?: number | null): string {
  return value == null ? '—' : value.toLocaleString()
}

function fmtCost(value?: number | null): string {
  return value == null ? '—' : `$${value.toFixed(6)}`
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
