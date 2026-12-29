import { useCallback, useEffect, useState } from 'react'
import { api, ApiError } from '../lib/api'
import type { UsagePricingRow } from '../lib/types'

/**
 * 用量页「模型单价」视图：手工单价（美元 / 每百万 token）的增删。
 *
 * 只对**添加之后**写入的账本行计价，不重算历史；优先级为
 * **手工单价 > models.dev 目录价 > 未记录**。没有单价时账本成本保持「未记录」，不假装是 0。
 */
export function UsagePricingPanel({ refreshKey }: { refreshKey: number }) {
  const [pricing, setPricing] = useState<UsagePricingRow[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const [pattern, setPattern] = useState('')
  const [inPrice, setInPrice] = useState('')
  const [outPrice, setOutPrice] = useState('')
  const [cacheRead, setCacheRead] = useState('')
  const [cacheWrite, setCacheWrite] = useState('')

  const load = useCallback(async () => {
    setLoading(true)
    try {
      setPricing((await api.listPricing()).pricing)
      setError(null)
    } catch (e) {
      setError(describe(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load, refreshKey])

  const addPricing = async () => {
    if (!pattern.trim()) {
      setError('请填写模型名匹配规则（精确或前缀，例如 claude-sonnet-4）')
      return
    }
    try {
      await api.createPricing({
        model_pattern: pattern.trim(),
        input_per_million: Number(inPrice) || 0,
        output_per_million: Number(outPrice) || 0,
        cache_read_per_million: Number(cacheRead) || 0,
        cache_creation_per_million: Number(cacheWrite) || 0,
      })
      setPattern('')
      setInPrice('')
      setOutPrice('')
      setCacheRead('')
      setCacheWrite('')
      setError(null)
      await load()
    } catch (e) {
      setError(describe(e))
    }
  }

  const removePricing = async (row: UsagePricingRow) => {
    if (!confirm(`删除「${row.model_pattern}」的单价？`)) return
    try {
      await api.deletePricing(row.id)
      await load()
    } catch (e) {
      setError(describe(e))
    }
  }

  return (
    <section className="stack">
      <div className="banner info">
        优先级：<b>手工单价 &gt; models.dev 目录价 &gt; 未记录</b>。手工单价仅对<b>添加之后</b>
        写入的账本行生效，不重算历史。
      </div>

      {error && <div className="banner err">{error}</div>}

      <article className="card stack">
        <div className="card-title">模型单价（美元 / 每百万 token）</div>
        <div className="row" style={{ gap: 8, flexWrap: 'wrap', alignItems: 'flex-end' }}>
          <div className="field" style={{ flex: 2, minWidth: 200 }}>
            <label className="field-label">模型名匹配（精确或前缀）</label>
            <input
              className="input mono"
              value={pattern}
              onChange={(e) => setPattern(e.target.value)}
              placeholder="claude-sonnet-4"
            />
          </div>
          <PriceField label="输入" value={inPrice} onChange={setInPrice} />
          <PriceField label="输出" value={outPrice} onChange={setOutPrice} />
          <PriceField label="缓存读" value={cacheRead} onChange={setCacheRead} />
          <PriceField label="缓存写" value={cacheWrite} onChange={setCacheWrite} />
          <button className="btn sm primary" onClick={() => void addPricing()}>
            + 添加
          </button>
        </div>
        <p className="dim small">更具体的模型名优先（最长前缀匹配）。</p>
      </article>

      <article className="card stack">
        <div className="card-title">已配置单价</div>
        {loading ? (
          <p className="dim small">加载中…</p>
        ) : pricing.length === 0 ? (
          <p className="dim small">还没有单价，账本成本保持「未记录」。</p>
        ) : (
          <div className="audit-table-wrap">
            <table className="audit-table">
              <thead>
                <tr>
                  <th>模型</th>
                  <th>输入</th>
                  <th>输出</th>
                  <th>缓存读</th>
                  <th>缓存写</th>
                  <th>范围</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {pricing.map((row) => (
                  <tr key={row.id}>
                    <td className="mono-sm">{row.model_pattern}</td>
                    <td>${row.input_per_million}</td>
                    <td>${row.output_per_million}</td>
                    <td>${row.cache_read_per_million}</td>
                    <td>${row.cache_creation_per_million}</td>
                    <td>
                      {row.owner_global ? (
                        <span className="pill">平台级</span>
                      ) : (
                        <span className="pill">个人</span>
                      )}
                    </td>
                    <td>
                      <button className="btn sm ghost" onClick={() => void removePricing(row)}>
                        删除
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </article>
    </section>
  )
}

function PriceField({
  label,
  value,
  onChange,
}: {
  label: string
  value: string
  onChange: (value: string) => void
}) {
  return (
    <div className="field" style={{ flex: 1, minWidth: 90 }}>
      <label className="field-label">{label} $/1M</label>
      <input
        className="input"
        type="number"
        min={0}
        step="0.01"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder="0"
      />
    </div>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
