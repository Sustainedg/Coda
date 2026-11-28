import { useEffect, useId, useState } from 'react'
import type { ReactNode } from 'react'
import { api, ApiError } from '../lib/api'

interface Props {
  /** 字段标题（桌面端「默认模型」/ 移动端「模型」） */
  label: string
  value: string
  onChange: (value: string) => void
  /** 自定义网关名；为空表示官方默认链路 */
  gatewayName?: string | null
  /** 自定义网关的模型白名单 */
  models: string[]
  /** 下拉里「跟随默认」那一项的文案 */
  defaultOptionLabel: string
  /** 官方默认链路下向哪个内核查询模型（`/api/agent-types/{id}/models`） */
  typeId?: string | null
  /** 内核是否支持自动发现（来自 `/api/agent-types` 的 `supports_model_discovery`） */
  supportsDiscovery?: boolean
  /** 内核声明的预置模型：不支持自动发现时也至少给几个候选 */
  fallbackModels?: string[]
  placeholder?: string
  /** 输入框自动聚焦（对话里的模型弹窗用） */
  autoFocus?: boolean
  /** 字段说明；官方默认链路的「获取模型」结果会追加在它后面 */
  help?: ReactNode
}

/**
 * 模型选择器：自定义网关走白名单下拉；官方默认链路是自由文本 + 「获取模型」。
 *
 * 官方链路的模型清单属于内核自己的账号 / 站点配置，平台不硬编码：点按钮时向
 * `GET /api/agent-types/{id}/models` 现取（可能起子进程），结果填进 `<datalist>`，
 * 用户仍可手填清单以外的合法别名（例如 CodeBuddy 的 `default-model`）。
 */
export function ModelPicker({
  label,
  value,
  onChange,
  gatewayName,
  models,
  defaultOptionLabel,
  typeId,
  supportsDiscovery,
  fallbackModels,
  placeholder,
  autoFocus,
  help,
}: Props) {
  const listId = useId()
  const [discovered, setDiscovered] = useState<string[]>([])
  const [discovering, setDiscovering] = useState(false)
  const [discoveryMessage, setDiscoveryMessage] = useState<string | null>(null)

  const canDiscover = !gatewayName && !!typeId && !!supportsDiscovery
  const showWhitelist = !!gatewayName && models.length > 0
  // 能自动发现但还没点按钮时，不拿静态清单充数（例如 CodeBuddy 的 default-model
  // 只是 Auto 别名）；不支持发现的内核则把声明的预置模型当候选。
  const suggestions =
    discovered.length > 0
      ? discovered
      : !gatewayName && !supportsDiscovery
        ? fallbackModels ?? []
        : []

  // 换内核后上一次的清单就不属于当前内核了，别让它继续出现在下拉里。
  useEffect(() => {
    setDiscovered([])
    setDiscoveryMessage(null)
  }, [typeId])

  const discover = async () => {
    if (!typeId) return
    setDiscovering(true)
    setDiscoveryMessage(null)
    try {
      const result = await api.discoverAgentModels(typeId)
      setDiscovered(result.models)
      setDiscoveryMessage(result.message)
    } catch (error) {
      setDiscoveryMessage(describe(error))
    } finally {
      setDiscovering(false)
    }
  }

  return (
    <div className="field">
      <label className="field-label">{label}</label>
      {showWhitelist ? (
        <select className="select" value={value} onChange={(event) => onChange(event.target.value)}>
          <option value="">{defaultOptionLabel}</option>
          {models.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
          {value && !models.includes(value) && <option value={value}>{value}（不在白名单）</option>}
        </select>
      ) : (
        <div className="stack" style={{ gap: 6 }}>
          <div className="row" style={{ gap: 8 }}>
            <input
              className="input mono"
              value={value}
              onChange={(event) => onChange(event.target.value)}
              placeholder={placeholder}
              list={canDiscover ? listId : undefined}
              autoFocus={autoFocus}
            />
            {canDiscover && (
              <button
                type="button"
                className="btn sm"
                onClick={() => void discover()}
                disabled={discovering}
              >
                {discovering ? <span className="spin">◌</span> : '⬇'} 获取模型
              </button>
            )}
          </div>
          {suggestions.length > 0 && (
            <div className="chips">
              {suggestions.map((item) => (
                <button
                  key={item}
                  type="button"
                  className={`btn sm ${value === item ? 'primary' : 'ghost'}`}
                  onClick={() => onChange(item)}
                >
                  {item}
                </button>
              ))}
            </div>
          )}
          {canDiscover && (
            <datalist id={listId}>
              {discovered.map((item) => (
                <option key={item} value={item} />
              ))}
            </datalist>
          )}
        </div>
      )}
      <span className="field-help">
        {help}
        {discoveryMessage ? ` ${discoveryMessage}` : ''}
      </span>
    </div>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
