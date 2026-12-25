/**
 * 新建智能体弹窗（桌面端与移动端共用这一份）。
 *
 * 只收「起手需要的东西」：头像、名称、分组、内核、网关、模型、身份介绍（系统提示词）。
 * 适配器参数、记忆、环境变量、技能 / MCP / IM 都不在这里问 —— 创建完直接进设定页，
 * 按标签慢慢完善。网关和分组还是要有的：它们决定「这颗智能体属于谁、走哪条链路」，
 * 建完再改容易漏（尤其是自建内核自带网关的情况）。
 *
 * 移动端复用同一个组件：`Modal` 在 `mobile.css` 里是底部弹层形态（见那里的注释）。
 */
import { useEffect, useMemo, useState } from 'react'
import { api, ApiError } from '../lib/api'
import { gatewaysFor } from '../lib/agentGateways'
import { randomAvatarPreset } from '../lib/agentAvatar'
import { PROMPT_TEMPLATES } from '../lib/promptTemplates'
import type { AgentProfile, AgentType, Gateway } from '../lib/types'
import { AgentAccountField } from './AgentAccountField'
import { AgentAvatarPicker } from './AgentAvatarPicker'
import { ModelPicker } from './ModelPicker'
import { Modal } from './Modal'

function describe(e: unknown): string {
  return e instanceof ApiError ? e.message : String(e)
}

export function AgentCreateDialog({
  onClose,
  onCreated,
}: {
  onClose: () => void
  /** 创建成功：调用方负责关闭弹窗并跳到（或刷新）列表 */
  onCreated: (agent: AgentProfile) => void
}) {
  const [types, setTypes] = useState<AgentType[]>([])
  const [gateways, setGateways] = useState<Gateway[]>([])
  const [protocolLabels, setProtocolLabels] = useState<Record<string, string>>({})
  const [groups, setGroups] = useState<string[]>([])
  const [typeId, setTypeId] = useState('')
  const [name, setName] = useState('')
  const [groupName, setGroupName] = useState('')
  const [gatewayId, setGatewayId] = useState('')
  const [accountId, setAccountId] = useState('')
  const [model, setModel] = useState('')
  // emoji 头像已下线：先领一张随机头像包图片，想换在弹窗里直接挑。
  const [avatarPreset, setAvatarPreset] = useState<string | null>(() => randomAvatarPreset())
  const [systemPrompt, setSystemPrompt] = useState('')
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    void (async () => {
      try {
        const [typeList, gatewayList] = await Promise.all([api.agentTypes(), api.listGateways()])
        setTypes(typeList)
        setGateways(gatewayList.items)
        setProtocolLabels(
          Object.fromEntries(gatewayList.protocols.map((item) => [item.value, item.label])),
        )
        setError(null)
      } catch (e) {
        setError(describe(e))
      } finally {
        setLoading(false)
      }
    })()
    // 分组建议只是锦上添花：拉不到就不出下拉，不影响创建。
    void api
      .listAgentGroups()
      .then(setGroups)
      .catch(() => setGroups([]))
  }, [])

  // 逃生舱型内核（selectable=false）不放在推荐入口；和列表页一致。
  const selectableTypes = useMemo(
    () => types.filter((type) => type.selectable !== false),
    [types],
  )
  const selected = types.find((type) => type.id === typeId) ?? selectableTypes[0] ?? null

  // 首次拿到内核清单：默认选第一个，名称跟着带一个默认值（用户可以改）。
  // 换内核时：网关回到内核自带的那个（自建内核通常自带网关），账号槽位清空。
  useEffect(() => {
    if (!selected) return
    setTypeId((prev) => prev || selected.id)
    setName((prev) => prev || selected.name)
    setGatewayId(selected.preferred_gateway_id ?? '')
    setAccountId('')
  }, [selected])

  const pickType = (nextId: string) => {
    const next = types.find((type) => type.id === nextId)
    if (!next) return
    const previous = types.find((type) => type.id === typeId)
    setTypeId(next.id)
    // 换内核会换掉「默认模型」的语义：清空，让新内核的默认值接手。
    setModel('')
    // 名称还是空的、或者还是上一个内核的默认名 → 跟着换；用户自己起的名字不动。
    setName((prev) => (!prev.trim() || prev === previous?.name ? next.name : prev))
  }

  const gatewayChoices = useMemo(() => gatewaysFor(selected, gateways), [selected, gateways])
  const gateway = gateways.find((item) => item.id === gatewayId) ?? null
  const modelChoices = gateway?.selected_models ?? []
  const protocolMismatch = !!(gateway && selected?.protocol && gateway.protocol !== selected.protocol)

  const create = async () => {
    if (!selected) return setError('请选择内核类型')
    if (!name.trim()) return setError('请填写名称')
    setSaving(true)
    setError(null)
    try {
      const created = await api.createAgent({
        name: name.trim(),
        group_name: groupName.trim(),
        type_id: selected.id,
        // emoji 头像已下线：新智能体直接带头像包编号（老字段留空，仅作兜底种子）。
        avatar: '',
        avatar_preset: avatarPreset,
        tagline: null,
        description: null,
        system_prompt: systemPrompt,
        user_preferences: '',
        core_memory: '',
        memory_enabled: false,
        memory_mode: 'shared',
        // 新建时只保留 Basic Memory 默认值；Memora 需要在创建后到「记忆」页选择身份。
        memory_provider: 'basic_memory',
        // 空串 = 官方默认（平台不接管路由）；自建内核自带网关时默认选上它。
        gateway_id: gatewayId || null,
        // 账号槽位只属于官方链路；选了自建网关就不再带。
        account_id: gatewayId ? null : accountId || null,
        model: model.trim() || null,
        // 适配器参数先落默认值（创建后可在「模型与网关」里逐项调）。
        options: Object.fromEntries(selected.config_fields.map((field) => [field.key, field.default])),
        credentials: [],
      })
      onCreated(created)
    } catch (e) {
      setError(describe(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal
      title="新建智能体"
      onClose={onClose}
      extraClass="agent-create-dialog"
      footer={
        <>
          <button className="btn ghost" onClick={onClose} disabled={saving}>
            取消
          </button>
          <button className="btn primary" onClick={() => void create()} disabled={saving || loading || !selected}>
            {saving ? '创建中…' : '创建智能体'}
          </button>
        </>
      }
    >
      {error && <div className="banner err">{error}</div>}

      {/* 新建时还没有智能体 id，上传接口用不了：先按头像包挑，进去再上传。 */}
      <AgentAvatarPicker
        agentId={null}
        preset={avatarPreset}
        onPresetChange={setAvatarPreset}
        avatarFileId={null}
        onUploaded={() => undefined}
        allowUpload={false}
      />

      <div className="form-grid">
        <div className="field">
          <label className="field-label">名称</label>
          <input
            className="input"
            autoFocus
            value={name}
            onChange={(e) => setName(e.target.value)}
            onKeyDown={(e) => {
              // 中文输入法选词时的回车不算提交。
              if (e.key === 'Enter' && !e.nativeEvent.isComposing) void create()
            }}
            placeholder="例如 代码审查员"
          />
        </div>

        <div className="field">
          <label className="field-label">分组</label>
          <input
            className="input"
            list="agent-create-groups"
            value={groupName}
            onChange={(e) => setGroupName(e.target.value)}
            placeholder="例如 开发 / 写作（留空就归入「未分组」）"
          />
          <datalist id="agent-create-groups">
            {groups.map((group) => (
              <option key={group} value={group} />
            ))}
          </datalist>
          <span className="field-help">智能体页按它折叠分组展示；留空表示未分组。</span>
        </div>

        <div className="field">
          <label className="field-label">内核</label>
          <select
            className="select"
            value={selected?.id ?? ''}
            disabled={loading}
            onChange={(e) => pickType(e.target.value)}
          >
            {selectableTypes.map((type) => (
              <option key={type.id} value={type.id}>
                {type.name} · {type.vendor}
                {type.availability.installed ? '' : '（未安装）'}
              </option>
            ))}
          </select>
          <span className="field-help">
            {loading ? '正在加载内核清单…' : selected?.description}
            {selected && !selected.availability.installed
              ? ' ⚠️ 该内核的运行时还没安装，可到「设置 → 内核管理」安装。'
              : ''}
          </span>
        </div>

        <div className="field">
          <label className="field-label">网关</label>
          <select
            className="select"
            value={gatewayId}
            onChange={(e) => {
              setGatewayId(e.target.value)
              // 自定义网关不看内核登录态：账号槽位只属于官方链路。
              if (e.target.value) setAccountId('')
              // 换网关 = 换模型白名单：清空已填的模型，免得带一个选不到的进去。
              setModel('')
            }}
          >
            <option value="">官方默认（不接管路由）</option>
            {gatewayChoices.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name}
                {protocolLabels[item.protocol] ? ` · ${protocolLabels[item.protocol]}` : ''}
              </option>
            ))}
          </select>
          <span className="field-help">
            {gateway
              ? `地址 ${gateway.base_url}${gateway.api_key_set ? '' : '；⚠️ 该网关还没配置密钥'}`
              : '官方默认 = 沿用内核自带的网关与凭据；自定义网关在「设置 → 自定义网关」里维护。'}
            {protocolMismatch && gateway && selected
              ? ` ⚠️ 该网关协议是 ${protocolLabels[gateway.protocol] ?? gateway.protocol}，与内核期望的 ${
                  protocolLabels[selected.protocol ?? ''] ?? selected.protocol
                } 不一致，运行可能失败。`
              : ''}
          </span>
        </div>

        {!gatewayId && selected && (
          <AgentAccountField
            typeId={selected.id}
            supportsAccounts={selected.supports_accounts}
            value={accountId}
            onChange={setAccountId}
          />
        )}

        <div className="field span-2">
          <ModelPicker
            label="默认模型"
            value={model}
            onChange={setModel}
            gatewayName={gateway?.name ?? null}
            models={modelChoices}
            defaultOptionLabel={`内核默认（${selected?.default_model ?? '由内核决定'}）`}
            typeId={selected?.id ?? null}
            supportsDiscovery={selected?.supports_model_discovery}
            fallbackModels={selected?.default_models}
            placeholder={selected?.default_model ?? '例如 sonnet / gpt-5-codex'}
            help={`新对话默认使用的模型。${
              gateway ? '只允许选择该网关白名单里的模型。' : '官方默认时可直接填写模型名，留空则用内核默认。'
            }`}
          />
        </div>

        <div className="field span-2">
          <label className="field-label">
            身份介绍（系统提示词）
            <span className="dim small" style={{ marginLeft: 'auto' }}>
              <button className="btn ghost sm" type="button" onClick={() => setSystemPrompt('')}>
                清空
              </button>
            </span>
          </label>
          <textarea
            className="textarea"
            style={{ minHeight: 110 }}
            value={systemPrompt}
            onChange={(e) => setSystemPrompt(e.target.value)}
            placeholder="描述这个智能体的身份、风格与工作方式…"
          />
          <div className="chips">
            {PROMPT_TEMPLATES.map((template) => (
              <button
                key={template.label}
                type="button"
                className="btn sm"
                onClick={() => setSystemPrompt(template.body)}
              >
                {template.label}
              </button>
            ))}
          </div>
        </div>
      </div>

      <span className="field-help">
        创建后直接进入设定页：记忆、环境变量、技能、MCP 与 IM 在那里慢慢配。
      </span>
    </Modal>
  )
}
