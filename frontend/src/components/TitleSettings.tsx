import { useEffect, useState } from 'react'
import { api, ApiError } from '../lib/api'
import { formatListTime } from '../lib/datetime'
import type { Gateway, TitleSettings } from '../lib/types'

/**
 * 「设置 → 对话标题」：新对话的标题用哪个网关、哪个模型自动生成。
 *
 * 桌面端与移动端共用这一份（数据走 `api.getTitleSettings` / `setTitleSettings`）：
 * 不指定网关就跟随「默认网关」（默认智能体绑定的网关），模型留空就用该网关白名单里的
 * 第一个模型 —— 也就是「默认网关 + 默认模型」这条默认姿势。
 *
 * 起标题直接向网关发一次补全请求，不启动任何智能体，也不会碰技能 / MCP / 会话。
 * 生成是尽力而为的：跑不出来时保留首行的兜底标题，所以这个开关坏了也不会影响对话。
 */
export function TitleSettingsSection() {
  const [settings, setSettings] = useState<TitleSettings | null>(null)
  const [gateways, setGateways] = useState<Gateway[]>([])
  const [enabled, setEnabled] = useState(true)
  const [gatewayId, setGatewayId] = useState('')
  const [model, setModel] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [saved, setSaved] = useState(false)

  const reload = async () => {
    try {
      const [title, gatewayList] = await Promise.all([
        api.getTitleSettings(),
        api.listGateways(),
      ])
      const activeGateways = gatewayList.items.filter((item) => item.enabled)
      setSettings(title)
      setGateways(activeGateways)
      setEnabled(title.enabled)
      // 存的网关可能已被停用 / 删除：下拉里没有就不回填，避免下次保存又送一个非法 id。
      setGatewayId(
        activeGateways.some((item) => item.id === title.gateway_id) ? title.gateway_id ?? '' : '',
      )
      setModel(title.model ?? '')
      setError(null)
    } catch (e) {
      setError(describe(e))
    }
  }

  useEffect(() => {
    void reload()
  }, [])

  // 选了但已被停用 / 删除的网关不留在下拉里，按「默认网关」显示（后端也有同样的回落）。
  const selectedGateway = gateways.find((item) => item.id === gatewayId) ?? null
  // 实际生效的网关：选了就用选的，没选就用「默认网关」（后端已经解析好 id 与名字）。
  const effectiveId = selectedGateway?.id || settings?.default_gateway_id || ''
  const effective = gateways.find((item) => item.id === effectiveId) ?? null
  const modelChoices = effective?.selected_models ?? []
  // 默认模型的含义随选择变化：跟随默认网关时用后端解析的结果，指定网关时用它的白名单第一个。
  const fallbackModel = selectedGateway
    ? modelChoices[0] ?? ''
    : settings?.default_model ?? modelChoices[0] ?? ''
  const dirty =
    settings !== null &&
    (enabled !== settings.enabled ||
      (gatewayId || null) !== (settings.gateway_id ?? null) ||
      (model.trim() || null) !== (settings.model ?? null))

  const save = async () => {
    setSaving(true)
    setError(null)
    setSaved(false)
    try {
      const next = await api.setTitleSettings({
        enabled,
        gateway_id: gatewayId || null,
        model: model.trim() || null,
      })
      setSettings(next)
      setEnabled(next.enabled)
      setGatewayId(next.gateway_id ?? '')
      setModel(next.model ?? '')
      setSaved(true)
    } catch (e) {
      setError(describe(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="stack">
      <h2 className="card-section-title">对话标题</h2>
      <div className="card">
        <p className="dim small">
          新对话在第一句话之后会自动起一个简短标题，替代默认的首行摘要。起标题直接使用
          「网关 + 模型」发一次请求，不启动智能体。不指定网关就跟随「默认网关」，模型留空就用
          该网关的默认模型。起标题失败时会保留首行标题，不影响对话。
        </p>
        {error && <div className="banner err">{error}</div>}
        {saved && <div className="banner ok">已保存</div>}
        {/* 起标题是后台增强：失败只在日志里用户看不到，这里给一个自查出口（成功一次就自动消失）。 */}
        {settings?.last_error && (
          <div className="banner warn">
            上次自动起标题失败：{settings.last_error}
            {settings.last_error_at ? `（${formatListTime(settings.last_error_at)}）` : ''}
            。对话会保留首行的兜底标题，不影响使用；换一个网关 / 模型通常就能好。
          </div>
        )}

        <label className="switch">
          <input
            type="checkbox"
            checked={enabled}
            onChange={(event) => setEnabled(event.target.checked)}
          />
          <span>自动生成对话标题</span>
        </label>

        <div className="row wrap" style={{ gap: 10, alignItems: 'flex-end' }}>
          <div style={{ flex: 1, minWidth: 180 }}>
            <label className="field-label">用哪个网关</label>
            <select
              className="select"
              value={selectedGateway?.id ?? ''}
              onChange={(event) => {
                setGatewayId(event.target.value)
                setModel('')
                setSaved(false)
              }}
              disabled={!enabled}
            >
              <option value="">
                默认网关
                {settings?.default_gateway_name ? `（${settings.default_gateway_name}）` : '（暂无）'}
              </option>
              {gateways.map((gateway) => (
                <option key={gateway.id} value={gateway.id}>
                  {gateway.name}
                  {gateway.kind === 'official' ? ' · 官方链路' : ''}
                </option>
              ))}
            </select>
          </div>

          <div style={{ flex: 1, minWidth: 180 }}>
            <label className="field-label">用哪个模型</label>
            {modelChoices.length > 0 ? (
              <select
                className="select"
                value={model}
                onChange={(event) => {
                  setModel(event.target.value)
                  setSaved(false)
                }}
                disabled={!enabled}
              >
                <option value="">
                  默认（{fallbackModel || '网关的默认模型'}）
                </option>
                {modelChoices.map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
              </select>
            ) : (
              <input
                className="input mono"
                value={model}
                onChange={(event) => {
                  setModel(event.target.value)
                  setSaved(false)
                }}
                placeholder="留空 = 网关白名单的第一个模型"
                disabled={!enabled}
              />
            )}
          </div>

          <button className="btn primary" onClick={() => void save()} disabled={saving || !dirty}>
            {saving ? '保存中…' : '保存'}
          </button>
        </div>

        <p className="dim small">
          {settings?.effective_gateway_name
            ? `当前生效：${settings.effective_gateway_name}${
                settings.effective_model ? ` · ${settings.effective_model}` : ''
              }`
            : '还没有可用的网关：先到「网关」页新建一个，或给默认智能体绑定一个网关。'}
        </p>
      </div>
    </section>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
