import { useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { RefreshIcon } from '../components/Icons'
import { UsageReport } from '../components/UsageReport'
import { UsageLedgerPanel } from '../components/UsageLedgerPanel'
import { UsagePricingPanel } from '../components/UsagePricingPanel'
import { usageRangeQuery, type UsageRangeKind } from '../lib/usage'
import { useUsageOverview } from '../lib/useUsageOverview'

const RANGES: { kind: UsageRangeKind; label: string }[] = [
  { kind: 'today', label: '今日' },
  { kind: 'week', label: '一周' },
  { kind: 'month', label: '一月' },
  { kind: 'custom', label: '自定义' },
  { kind: 'all', label: '全部' },
]

/** 用量页的三个二级视图（`?view=` 同步，刷新不丢状态）。 */
type UsageView = 'overview' | 'ledger' | 'pricing'

const VIEWS: { kind: UsageView; label: string }[] = [
  { kind: 'overview', label: '总览' },
  { kind: 'ledger', label: '账本明细' },
  { kind: 'pricing', label: '模型单价' },
]

function resolveView(value: string | null): UsageView {
  return value === 'ledger' || value === 'pricing' ? value : 'overview'
}

/**
 * 用量页：平台统一账本的三个视图 —— 总览 / 账本明细 / 模型单价。
 *
 * token 一律读自后端统一账本（`usage_records`，与对话页「本对话消耗」同源）；
 * 技能用量是**调用次数**，由后端读取技能调用轻量索引统计。仪表盘本体是
 * `components/UsageReport.tsx`（与智能体设定页「统计」标签共用唯一一份）；
 * 账本明细与单价分别由 `UsageLedgerPanel` / `UsagePricingPanel` 承载。这里只管
 * 二级视图切换、时间范围、加载与刷新。
 */
export function UsagePage() {
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const view = resolveView(params.get('view'))

  const {
    range,
    setRange,
    customStart,
    setCustomStart,
    customEnd,
    setCustomEnd,
    data,
    loading,
    error,
    refresh: refreshOverview,
  } = useUsageOverview({ enabled: view === 'overview' })
  /** 账本明细 / 模型单价视图的重新加载信号：页头「刷新」自增即触发。 */
  const [refreshKey, setRefreshKey] = useState(0)

  const setView = (next: UsageView) => {
    const nextParams = new URLSearchParams(params)
    if (next === 'overview') nextParams.delete('view')
    else nextParams.set('view', next)
    setParams(nextParams, { replace: true })
  }

  const query = usageRangeQuery(range, customStart, customEnd)

  const refresh = () => {
    if (view === 'overview') refreshOverview()
    else setRefreshKey((value) => value + 1)
  }

  return (
    <>
      <header className="page-header usage-page-head">
        <div>
          <h1 className="page-title">用量</h1>
          <p className="page-desc">
            统一用量账本：总览、账本明细与模型单价，全部读自同一份账本。
          </p>
        </div>
        <div className="spacer" />
        {view !== 'pricing' && (
          <div className="tabs">
            {RANGES.map((item) => (
              <button
                key={item.kind}
                className={`tab${range === item.kind ? ' active' : ''}`}
                onClick={() => setRange(item.kind)}
              >
                {item.label}
              </button>
            ))}
          </div>
        )}
        <button
          className={`icon-btn usage-refresh${loading && view === 'overview' ? ' spinning' : ''}`}
          onClick={refresh}
          disabled={loading && view === 'overview'}
          aria-label="刷新用量"
          title="刷新用量"
        >
          <RefreshIcon size={17} />
        </button>
      </header>

      <div className="page-body stack usage-page">
        <div className="tabs">
          {VIEWS.map((item) => (
            <button
              key={item.kind}
              className={`tab${view === item.kind ? ' active' : ''}`}
              onClick={() => setView(item.kind)}
            >
              {item.label}
            </button>
          ))}
        </div>

        {range === 'custom' && view !== 'pricing' && (
          <div className="usage-range">
            <span className="usage-range-label">自定义区间</span>
            <input
              className="input"
              type="date"
              style={{ maxWidth: 150 }}
              value={customStart}
              max={customEnd}
              onChange={(e) => setCustomStart(e.target.value)}
            />
            <span className="dim">→</span>
            <input
              className="input"
              type="date"
              style={{ maxWidth: 150 }}
              value={customEnd}
              min={customStart}
              onChange={(e) => setCustomEnd(e.target.value)}
            />
            <span className="usage-range-hint">含起止当天</span>
          </div>
        )}

        {view === 'overview' && (
          <>
            {error && <div className="banner err">{error}</div>}
            {loading && !data && <UsageSkeleton />}
            {data && (
              <UsageReport data={data} range={range} onSkillClick={() => navigate('/skills')} />
            )}
          </>
        )}

        {view === 'ledger' && <UsageLedgerPanel query={query} refreshKey={refreshKey} />}
        {view === 'pricing' && <UsagePricingPanel refreshKey={refreshKey} />}
      </div>
    </>
  )
}

/** 首屏骨架：只在还没有数据时出现，刷新时保留旧数据，避免页面闪一下。 */
function UsageSkeleton() {
  return (
    <div className="usage-skeleton" aria-hidden="true">
      <div className="usage-skeleton-hero" />
      <div className="usage-skeleton-panel" />
      <div className="usage-skeleton-grid">
        <div className="usage-skeleton-panel" />
        <div className="usage-skeleton-panel" />
      </div>
    </div>
  )
}
