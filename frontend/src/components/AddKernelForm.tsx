import { useState } from 'react'
import type { ReactNode } from 'react'
import { api, ApiError } from '../lib/api'
import type { AgentRuntime } from '../lib/types'

/**
 * 「添加内核」表单：目前只开放 OpenAI 兼容内核（直连 OpenAI 兼容网关）。
 *
 * 两端共用这一份（桌面端放进 `Modal`，移动端放进 `MobileSheet`）：只有一种可选类型，
 * 因此不做类型下拉 —— 直接把「可选类型」亮成一张说明卡，其余字段就是网关地址 /
 * 密钥 / 模型，保存时后端会同时创建内核与随行网关。
 *
 * 表单只负责收集与提交，成功与否由调用方决定（`onSaved` 里关弹层、刷新列表）。
 */
export function AddKernelForm({
  onSaved,
  footer,
}: {
  onSaved: (runtime: AgentRuntime) => void | Promise<void>
  /** 提交按钮区：两端容器的脚部样式不同，由调用方给 */
  footer: (state: { saving: boolean; submit: () => void }) => ReactNode
}) {
  const [name, setName] = useState('')
  const [baseUrl, setBaseUrl] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [catalog, setCatalog] = useState<string[]>([])
  const [selected, setSelected] = useState<string[]>([])
  const [manual, setManual] = useState('')
  const [bypass, setBypass] = useState(false)
  const [probing, setProbing] = useState(false)
  const [probeMessage, setProbeMessage] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const probe = async () => {
    if (!baseUrl.trim()) return setError('请先填写网关地址')
    setProbing(true)
    setError(null)
    setProbeMessage(null)
    try {
      const result = await api.probeGateway({
        base_url: baseUrl.trim(),
        protocol: 'openai',
        auth_style: 'bearer',
        api_key: apiKey.trim() || null,
      })
      setProbeMessage(result.message)
      if (result.ok) {
        setCatalog(result.models)
        setSelected(result.models)
        setBypass(false)
      } else {
        setBypass(true)
      }
    } catch (e) {
      setProbeMessage(describe(e))
      setBypass(true)
    } finally {
      setProbing(false)
    }
  }

  const toggle = (model: string) =>
    setSelected((prev) =>
      prev.includes(model) ? prev.filter((item) => item !== model) : [...prev, model],
    )

  const addManual = () => {
    const items = manual
      .split(/[\n,，、]/)
      .map((item) => item.trim())
      .filter(Boolean)
    if (items.length === 0) return
    setCatalog((prev) => Array.from(new Set([...prev, ...items])))
    setSelected((prev) => Array.from(new Set([...prev, ...items])))
    setManual('')
  }

  const save = async () => {
    if (!name.trim()) return setError('请填写内核名称')
    if (!baseUrl.trim()) return setError('请填写网关地址')
    if (selected.length === 0) return setError('请先「获取模型」并至少勾选一个模型（或手动录入）')
    setSaving(true)
    setError(null)
    try {
      const runtime = await api.createCustomKernel({
        name: name.trim(),
        base_url: baseUrl.trim(),
        api_key: apiKey.trim() || null,
        selected_models: selected,
        default_model: selected[0],
      })
      await onSaved(runtime)
    } catch (e) {
      setError(describe(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      {error && <div className="banner err">{error}</div>}

      <div className="card stack" style={{ marginBottom: 12 }}>
        <div className="card-title">OpenAI 兼容内核</div>
        <div className="card-sub">
          直连任意兼容 <code>/chat/completions</code> 的网关（OpenAI、OpenRouter、vLLM、Ollama、
          Kimi、GLM…）。这是当前唯一可添加的内核类型。
        </div>
      </div>

      <div className="form-grid">
        <div className="field">
          <label className="field-label">内核名称</label>
          <input
            className="input"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="例如 Kimi / 公司中转网关"
          />
        </div>
        <div className="field">
          <label className="field-label">协议</label>
          <input className="input" value="OpenAI 兼容（/chat/completions）" disabled />
        </div>
        <div className="field span-2">
          <label className="field-label">网关地址</label>
          <input
            className="input mono"
            value={baseUrl}
            onChange={(e) => setBaseUrl(e.target.value)}
            placeholder="https://api.example.com/v1"
          />
        </div>
        <div className="field span-2">
          <label className="field-label">API 密钥</label>
          <input
            className="input mono"
            type="password"
            autoComplete="new-password"
            value={apiKey}
            onChange={(e) => setApiKey(e.target.value)}
            placeholder="sk-...（可留空，稍后在「网关」页补充）"
          />
          <span className="field-help">
            密钥只写入随内核创建的自定义网关，不会出现在内核卡片或接口响应里。
          </span>
        </div>
      </div>

      <div className="stack">
        <div className="row" style={{ gap: 10 }}>
          <div className="card-section-title" style={{ margin: 0 }}>
            模型
          </div>
          <div className="spacer" style={{ flex: 1 }} />
          <button className="btn sm" onClick={() => void probe()} disabled={probing}>
            {probing ? <span className="spin">◌</span> : '⬇'} 获取模型
          </button>
          <button className="btn sm ghost" onClick={() => setBypass((prev) => !prev)}>
            {bypass ? '收起旁路' : '手动旁路'}
          </button>
        </div>

        {probeMessage && (
          <div className={`banner ${selected.length > 0 ? 'info' : 'warn'}`}>{probeMessage}</div>
        )}

        {bypass && (
          <div className="field">
            <label className="field-label">手动录入模型名</label>
            <div className="row" style={{ gap: 8 }}>
              <input
                className="input mono"
                value={manual}
                onChange={(e) => setManual(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && (e.preventDefault(), addManual())}
                placeholder="用逗号 / 换行分隔，例如 gpt-4o, kimi-k2"
              />
              <button className="btn sm" onClick={addManual}>
                添加
              </button>
            </div>
          </div>
        )}

        {catalog.length > 0 ? (
          <>
            <div className="row" style={{ gap: 8 }}>
              <button className="btn sm ghost" onClick={() => setSelected(catalog)}>
                全选（{catalog.length}）
              </button>
              <button className="btn sm ghost" onClick={() => setSelected([])}>
                清空
              </button>
              <span className="dim small">已勾选 {selected.length} 个 · 第一个为默认模型</span>
            </div>
            <div className="skill-picker">
              {catalog.map((model) => (
                <label key={model} className="skill-option">
                  <input
                    type="checkbox"
                    checked={selected.includes(model)}
                    onChange={() => toggle(model)}
                  />
                  <span className="skill-option-body">
                    <span className="skill-option-name mono-sm">{model}</span>
                  </span>
                </label>
              ))}
            </div>
          </>
        ) : (
          <p className="dim small">点「获取模型」拉取清单；拉不到就用「手动旁路」录入。</p>
        )}
      </div>

      {footer({ saving, submit: () => void save() })}
    </>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
