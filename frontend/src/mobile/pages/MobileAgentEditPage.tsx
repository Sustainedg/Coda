import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { CredentialEditor } from '../../components/CredentialEditor'
import { DynamicForm } from '../../components/DynamicForm'
import { MemoryField } from '../../components/MemoryFields'
import { ModelPicker } from '../../components/ModelPicker'
import { AgentAccountField } from '../../components/AgentAccountField'
import { AgentAvatar } from '../../components/AgentAvatar'
import { AVATAR_PRESET_GROUPS, avatarPresetUrl, randomAvatarPreset } from '../../lib/agentAvatar'
import { AgentImSettings } from '../../components/AgentImSettings'
import { AgentUsagePanel } from '../../components/AgentUsagePanel'
import { AgentSettingsSection } from '../../components/AgentSettingsSection'
import { McpBindingEditor, McpBindingPills } from '../../components/McpBindingEditor'
import { McpRoutePreviewNotice } from '../../components/McpPicker'
import { SkillPicker } from '../../components/SkillPicker'
import { SkillImportForm } from '../../components/SkillImportForm'
import { SkillsMarket } from '../../components/SkillsMarket'
import { MobileSheet } from '../components/MobileSheet'
import {
  ChatIcon,
  KeyIcon,
  McpIcon,
  MemoryIcon,
  ModelIcon,
  ProfileIcon,
  SkillsIcon,
  TerminalIcon,
  UsageIcon,
} from '../../components/Icons'
import { api } from '../../lib/api'
import { gatewaysFor } from '../../lib/agentGateways'
import {
  useAgentDraft,
  validateCredentialDrafts,
  type AgentDraftApi,
  type AgentDraftScope,
} from '../../lib/agentDraft'
import { useAgentMcpAssignment } from '../../lib/mcpBindings'
import { isCrossKernelSkill } from '../../lib/skills'
import type {
  AgentProfile,
  AgentType,
  Credential,
  Gateway,
  Skill,
  SkillTransferResult,
} from '../../lib/types'
import { MobileTopBar } from '../components/MobileTopBar'
import { describeError } from '../util'

/**
 * 页内标签：**一块信息一个标签**（与桌面端 `pages/AgentEditPage` 同一组）。
 *
 * 基础信息（身份 / 人格）· 模型与网关（内核 / 路由 / 适配器选项）· 记忆（核心记忆 /
 * 用户偏好）· 环境变量（凭据 + 内核附加变量）· 技能 · MCP · IM · 统计。
 */
const EDIT_TABS = [
  { id: 'basic', label: '基础信息', icon: ProfileIcon },
  { id: 'model', label: '模型与网关', icon: ModelIcon },
  { id: 'memory', label: '记忆', icon: MemoryIcon },
  { id: 'env', label: '环境变量', icon: TerminalIcon },
  { id: 'skills', label: '技能', icon: SkillsIcon },
  { id: 'mcp', label: 'MCP', icon: McpIcon },
  { id: 'im', label: 'IM', icon: ChatIcon },
  { id: 'usage', label: '统计', icon: UsageIcon },
] as const

type EditTab = (typeof EDIT_TABS)[number]['id']

/** 哪几个标签的数据归草稿的哪个分区（用来在标签上点一颗「还有没保存的改动」的小圆点）。 */
const TAB_SCOPE: Partial<Record<EditTab, AgentDraftScope>> = {
  basic: 'profile',
  model: 'model',
  memory: 'memory',
  env: 'env',
}

/**
 * 智能体设定页（移动端）：整页 + 页内标签，与桌面端 `pages/AgentEditPage` 功能对齐、
 * 交互按触屏重排。原「编辑弹层」改为独立路由页 —— 技能 / MCP / IM / 统计都是
 * 独立的一块设定，弹层塞不下。「新建」不在这一页：列表页的底部弹层
 * （`AgentCreateDialog`）只填基础信息，建完跳到这里继续完善。
 */
export function MobileAgentEditPage() {
  const agentId = useParams<{ agentId: string }>().agentId ?? null
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const rawTab = params.get('tab')
  const tab: EditTab = EDIT_TABS.some((item) => item.id === rawTab) ? (rawTab as EditTab) : 'basic'

  const [agent, setAgent] = useState<AgentProfile | null>(null)
  const [types, setTypes] = useState<AgentType[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  // 内核清单：各标签页都要它（配置字段、是否支持 MCP、哪些字段属环境变量分组）。
  // 页面里取一次就行，别让每个标签页各拉一遍。
  useEffect(() => {
    void (async () => {
      try {
        setTypes(await api.agentTypes())
      } catch {
        // 拉不到内核清单：内核选项与能力判断会退回到「未知」，其余设置照常可用。
      }
    })()
  }, [])

  const load = useCallback(async () => {
    if (!agentId) {
      // 没有 id（正常走不到这里：新建已经迁到列表页的弹层）：把 loading 落下来，别停在「加载中…」。
      setLoading(false)
      return
    }
    setLoading(true)
    try {
      setAgent(await api.getAgent(agentId))
      setError(null)
    } catch (e) {
      setError(describeError(e))
    } finally {
      setLoading(false)
    }
  }, [agentId])

  useEffect(() => {
    void load()
  }, [load])

  const setTab = (next: EditTab) => {
    setParams(next === 'basic' ? {} : { tab: next }, { replace: true })
  }

  // 整页一份草稿：各标签页改的是同一份 `options`（模型参数与环境变量共用它）。
  const draftApi = useAgentDraft(agent, types, (saved) => setAgent(saved))

  if (loading && !agent) {
    return (
      <div className="m-page">
        <MobileTopBar title="智能体设定" onBack={() => navigate('/agents')} />
        <div className="m-page-body">
          <p className="dim small">正在加载…</p>
        </div>
      </div>
    )
  }

  if (error && !agent) {
    return (
      <div className="m-page">
        <MobileTopBar title="智能体设定" onBack={() => navigate('/agents')} />
        <div className="m-page-body stack">
          <div className="banner err">{error}</div>
          <button className="btn" onClick={() => navigate('/agents')}>
            ← 返回智能体列表
          </button>
        </div>
      </div>
    )
  }

  if (!agent) return null

  return (
    <div className="m-page">
      <MobileTopBar
        title={agent.name}
        subtitle={agent.type_name ?? agent.type_id}
        onBack={() => navigate('/agents')}
        leading={<AgentAvatar avatar={agent.avatar} avatarPreset={agent.avatar_preset} avatarFile={agent.avatar_file} agentId={agent.id} size={26} />}
      />
      <div className="m-page-body stack">
        {/* 八个标签一行放不下：让它横着滑，而不是折成三行把内容挤到屏幕外。 */}
        <div className="tabs tabs-scroll">
          {EDIT_TABS.map((item) => {
            const Icon = item.icon
            const scope = TAB_SCOPE[item.id]
            const dirty = scope ? draftApi.dirty[scope] : false
            return (
              <button
                key={item.id}
                className={`tab${tab === item.id ? ' active' : ''}`}
                onClick={() => setTab(item.id)}
              >
                <span className="tab-icon">
                  <Icon size={13} />
                </span>
                {item.label}
                {dirty && <span className="tab-dot" title="有未保存的改动" />}
              </button>
            )
          })}
        </div>

        {error && <div className="banner err">{error}</div>}
        {tab === 'basic' && <AgentProfilePanel agent={agent} draft={draftApi} />}
        {tab === 'model' && <AgentModelPanel agent={agent} types={types} draft={draftApi} />}
        {tab === 'memory' && (
          <AgentMemoryPanel draft={draftApi} />
        )}
        {tab === 'env' && <AgentEnvPanel types={types} draft={draftApi} />}
        {tab === 'skills' && <AgentSkillsPanel agent={agent} onSaved={load} />}
        {tab === 'mcp' && (
          <AgentMcpPanel
            agent={agent}
            draftTypeId={draftApi.draft.typeId}
            onSaved={load}
          />
        )}
        {tab === 'im' && <AgentImSettings agent={agent} onChanged={load} />}
        {tab === 'usage' && <AgentUsagePanel agent={agent} />}
      </div>
    </div>
  )
}

/* ---------- 基础信息（身份 + 人格） ---------- */
function AgentProfilePanel({
  agent,
  draft: draftApi,
}: {
  agent: AgentProfile
  draft: AgentDraftApi
}) {
  const { draft, patch, save, busy, error, savedScope, dirty } = draftApi
  const [galleryOpen, setGalleryOpen] = useState(false)

  return (
    <div className="stack">
      {error && <div className="banner err">{error}</div>}

      <AgentSettingsSection
        title="身份"
        hint="头像、名字与分组 —— 别人在列表、对话与 IM 里认出它的依据。"
        icon={<ProfileIcon size={15} />}
      >
        {/* 头像：头像包画廊（emoji 已下线；随机生成 / 自定义上传在桌面端设定页里也有） */}
        <div className="field">
          <label className="field-label">头像</label>
          <div className="row" style={{ gap: 12, alignItems: 'center' }}>
            <AgentAvatar
              avatar={agent.avatar}
              avatarPreset={draft.avatarPreset}
              avatarFile={agent.avatar_file}
              agentId={agent.id}
              size={56}
              className="agent-avatar-preview"
            />
            <button
              type="button"
              className="btn sm"
              onClick={() => patch({ avatarPreset: randomAvatarPreset(draft.avatarPreset) })}
            >
              🎲 随机生成
            </button>
            <button type="button" className="btn sm ghost" onClick={() => setGalleryOpen((open) => !open)}>
              {galleryOpen ? '收起画廊' : '从头像包挑选'}
            </button>
          </div>
          {galleryOpen && (
            <div className="agent-avatar-gallery">
              {AVATAR_PRESET_GROUPS.map((group) => (
                <div key={group.key}>
                  <span className="agent-avatar-group-label">{group.label}</span>
                  <div className="agent-avatar-group-grid">
                    {group.presets.map((item) => (
                      <button
                        key={item}
                        type="button"
                        className={`agent-avatar-emoji-btn${item === draft.avatarPreset ? ' picked' : ''}`}
                        onClick={() => patch({ avatarPreset: item })}
                        aria-label={`${group.label}头像 ${item}`}
                      >
                        <img src={avatarPresetUrl(item)} alt="" loading="lazy" />
                      </button>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="field">
          <label className="field-label">名称</label>
          <input
            className="input"
            value={draft.name}
            onChange={(event) => patch({ name: event.target.value })}
          />
        </div>

        <div className="field">
          <label className="field-label">分组</label>
          <input
            className="input"
            value={draft.groupName}
            onChange={(event) => patch({ groupName: event.target.value })}
            placeholder="例如 开发 / 写作（留空就归入「未分组」）"
          />
        </div>

        <div className="field">
          <label className="field-label">一句话简介</label>
          <input
            className="input"
            value={draft.tagline}
            onChange={(event) => patch({ tagline: event.target.value })}
            placeholder="显示在对话列表里"
          />
        </div>

        <div className="field">
          <label className="field-label">备注</label>
          <input
            className="input"
            value={draft.description}
            onChange={(event) => patch({ description: event.target.value })}
          />
        </div>
      </AgentSettingsSection>

      <AgentSettingsSection
        title="人格"
        hint="系统提示词：这个智能体的身份、风格与工作方式，每次对话都会带上。"
        icon={<ChatIcon size={15} />}
      >
        <div className="field">
          <label className="field-label">系统提示词</label>
          <textarea
            className="textarea"
            value={draft.systemPrompt}
            onChange={(event) => patch({ systemPrompt: event.target.value })}
            placeholder="描述这个智能体的人格、工作方式与输出要求"
          />
        </div>
      </AgentSettingsSection>

      <div className="agent-save-row">
        <button className="btn primary" onClick={() => void save('profile')} disabled={busy === 'profile'}>
          {busy === 'profile' ? '保存中…' : '保存基础信息'}
        </button>
        {savedScope === 'profile' ? (
          <span className="pill ok">已保存 ✓</span>
        ) : dirty.profile ? (
          <span className="pill warn">有未保存的改动</span>
        ) : null}
      </div>
    </div>
  )
}

/* ---------- 模型与网关（内核 / 路由 / 适配器选项） ---------- */

function AgentModelPanel({
  agent,
  types,
  draft: draftApi,
}: {
  agent: AgentProfile
  types: AgentType[]
  draft: AgentDraftApi
}) {
  const { draft, patch, changeType, save, busy, error, savedScope, dirty } = draftApi
  const [gateways, setGateways] = useState<Gateway[]>([])
  const [protocolLabels, setProtocolLabels] = useState<Record<string, string>>({})
  const [loadError, setLoadError] = useState<string | null>(null)

  useEffect(() => {
    void (async () => {
      try {
        const gatewayList = await api.listGateways()
        setGateways(gatewayList.items)
        setProtocolLabels(
          Object.fromEntries(gatewayList.protocols.map((item) => [item.value, item.label])),
        )
        setLoadError(null)
      } catch (e) {
        setLoadError(describeError(e))
      }
    })()
  }, [])

  const selected = types.find((type) => type.id === draft.typeId) ?? null

  const typeChoices = useMemo(() => {
    const selectable = types.filter((type) => type.selectable !== false)
    const current = types.find((type) => type.id === agent.type_id)
    if (current && !selectable.some((type) => type.id === current.id)) {
      return [current, ...selectable]
    }
    return selectable
  }, [types, agent.type_id])

  const gatewayChoices = useMemo(() => gatewaysFor(selected, gateways), [selected, gateways])
  const gateway = gateways.find((item) => item.id === draft.gatewayId) ?? null
  const modelChoices = gateway?.selected_models ?? []
  const protocolMismatch = !!(gateway && selected?.protocol && gateway.protocol !== selected.protocol)
  const hasIdentityBinding = (agent.mcp_servers ?? []).some((item) => Boolean(item.identity_id))

  return (
    <div className="stack">
      {loadError && <div className="banner err">{loadError}</div>}
      {error && <div className="banner err">{error}</div>}

      <AgentSettingsSection
        title="内核"
        hint="用哪个内核跑这个智能体。换内核会重置网关与模型，不属于新内核的技能 / MCP 分配会被丢弃。"
        icon={<ModelIcon size={15} />}
      >
        <div className="field">
          <label className="field-label">内核类型</label>
          <select
            className="select"
            value={draft.typeId}
            onChange={(event) => {
              const next = types.find((type) => type.id === event.target.value)
              if (!next) return
              if (
                !confirm(
                  `换成「${next.name}」内核？网关与模型会回到默认，不属于新内核的技能 / MCP 分配会被丢弃。` +
                    (hasIdentityBinding
                      ? '该智能体绑定了独立身份服务：换内核前请先在「MCP」标签页解除身份绑定，否则无法保存。'
                      : ''),
                )
              )
                return
              changeType(next)
            }}
          >
            {!typeChoices.some((type) => type.id === draft.typeId) && (
              <option value={draft.typeId}>{agent.type_name ?? draft.typeId}</option>
            )}
            {typeChoices.map((type) => (
              <option key={type.id} value={type.id}>
                {type.name} · {type.vendor}
                {type.availability.installed ? '' : '（未安装）'}
              </option>
            ))}
          </select>
          <span className="field-help">
            {selected?.description}
            {selected && !selected.availability.installed
              ? ' ⚠️ 该内核的运行时还没安装，可到「内核管理」页安装。'
              : ''}
          </span>
        </div>
      </AgentSettingsSection>

      <AgentSettingsSection
        title="网关与模型"
        hint="走哪条链路、用哪个模型 —— 决定这个智能体能不能跑起来。"
        icon={<ModelIcon size={15} />}
      >
        <div className="field">
          <label className="field-label">网关</label>
          <select
            className="select"
            value={draft.gatewayId}
            onChange={(event) => {
              const next = event.target.value
              patch({ gatewayId: next, ...(next ? { accountId: '' } : {}) })
            }}
          >
            <option value="">官方默认（平台不接管路由）</option>
            {gatewayChoices.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name} · {item.base_url}
                {protocolLabels[item.protocol] ? ` · ${protocolLabels[item.protocol]}` : ''}
              </option>
            ))}
          </select>
          <span className="field-help">
            选「官方默认」= 平台不接管路由，沿用内核自带的网关与凭据；自定义网关在「自定义网关」页维护。
            {gateway && !gateway.api_key_set ? ' ⚠️ 该网关还没配置密钥。' : ''}
            {protocolMismatch && gateway && selected
              ? ` ⚠️ 该网关协议是 ${protocolLabels[gateway.protocol] ?? gateway.protocol}，与内核期望的 ${
                  protocolLabels[selected.protocol ?? ''] ?? selected.protocol
                } 不一致，运行可能失败。`
              : ''}
          </span>
        </div>

        {!draft.gatewayId && selected && (
          <AgentAccountField
            typeId={selected.id}
            supportsAccounts={selected.supports_accounts}
            value={draft.accountId}
            onChange={(value) => patch({ accountId: value })}
          />
        )}

        <ModelPicker
          label="模型"
          value={draft.model}
          onChange={(value) => patch({ model: value })}
          gatewayName={gateway?.name ?? null}
          models={modelChoices}
          defaultOptionLabel={`默认（${selected?.default_model ?? '内核默认'}）`}
          typeId={selected?.id ?? null}
          supportsDiscovery={selected?.supports_model_discovery}
          fallbackModels={selected?.default_models}
          placeholder={selected?.default_model ?? '例如 sonnet / gpt-5-codex'}
          help={
            gateway
              ? '只允许选择该网关白名单里的模型。'
              : '官方默认时可直接填写模型名，留空则用内核默认。'
          }
        />
      </AgentSettingsSection>

      {selected && (
        <AgentSettingsSection
          title="适配器设置"
          hint={`${selected.name} 自己的启动参数（由内核声明，新增内核不用改这里）。`}
          icon={<ModelIcon size={15} />}
        >
          <DynamicForm
            fields={selected.config_fields.filter((field) => field.group !== 'env')}
            value={draft.options}
            onChange={(next) => patch({ options: next })}
          />
        </AgentSettingsSection>
      )}

      <div className="agent-save-row">
        <button className="btn primary" onClick={() => void save('model')} disabled={busy === 'model'}>
          {busy === 'model' ? '保存中…' : '保存模型与网关'}
        </button>
        {savedScope === 'model' ? (
          <span className="pill ok">已保存 ✓</span>
        ) : dirty.model ? (
          <span className="pill warn">有未保存的改动</span>
        ) : null}
      </div>
    </div>
  )
}

/* ---------- 记忆（核心记忆 + 用户偏好） ---------- */

function AgentMemoryPanel({
  draft: draftApi,
}: {
  draft: AgentDraftApi
}) {
  const { draft, patch, save, busy, error, savedScope, dirty } = draftApi

  return (
    <div className="stack">
      {error && <div className="banner err">{error}</div>}

      <AgentSettingsSection
        title="长期记忆"
        hint="跨对话还认得的东西：注入到该智能体所有对话的最前方（协作与 IM 同样生效）。"
        icon={<MemoryIcon size={15} />}
        tone="accent"
      >
        <MemoryField
          label="核心记忆"
          value={draft.coreMemory}
          placeholder="这个智能体要长期记住的重要事实：比如项目背景、约定、术语…"
          onChange={(value) => patch({ coreMemory: value })}
          flat
        />
        <MemoryField
          label="用户偏好"
          value={draft.userPreferences}
          placeholder="跨对话记住的用户习惯与喜好：比如称呼、语言偏好、输出风格…"
          onChange={(value) => patch({ userPreferences: value })}
          hint={null}
          flat
        />
      </AgentSettingsSection>

      <div className="agent-save-row">
        <button className="btn primary" onClick={() => void save('memory')} disabled={busy === 'memory'}>
          {busy === 'memory' ? '保存中…' : '保存记忆'}
        </button>
        {savedScope === 'memory' ? (
          <span className="pill ok">已保存 ✓</span>
        ) : dirty.memory ? (
          <span className="pill warn">有未保存的改动</span>
        ) : null}
      </div>
    </div>
  )
}

/* ---------- 环境变量（凭据 + 内核附加变量） ---------- */

function AgentEnvPanel({
  types,
  draft: draftApi,
}: {
  types: AgentType[]
  draft: AgentDraftApi
}) {
  const { draft, patch, save, busy, error, setError, savedScope, dirty } = draftApi
  const [credentials, setCredentials] = useState<Credential[]>([])

  useEffect(() => {
    void (async () => {
      try {
        setCredentials((await api.listCredentials()).items)
      } catch (e) {
        setError(describeError(e))
      }
    })()
  }, [setError])

  const selected = types.find((type) => type.id === draft.typeId) ?? null
  // 内核声明的环境变量字段（`group="env"`）也归这一页：它们和凭据一样是「运行时才用的变量」。
  const envFields = (selected?.config_fields ?? []).filter((field) => field.group === 'env')

  const onSave = async () => {
    const credentialError = validateCredentialDrafts(draft.credentialDrafts, credentials)
    if (credentialError) {
      setError(credentialError)
      return
    }
    await save('env')
  }

  return (
    <div className="stack">
      {error && <div className="banner err">{error}</div>}

      <AgentSettingsSection
        title="凭据"
        hint="以环境变量的形式注入运行时：值加密保存，不会出现在提示词、对话记录与接口响应里。"
        icon={<KeyIcon size={15} />}
        tone="accent"
        action={<span className="pill">{draft.credentialDrafts.length} 条</span>}
      >
        <CredentialEditor
          drafts={draft.credentialDrafts}
          library={credentials}
          onChange={(next) => patch({ credentialDrafts: next })}
        />
        <span className="field-help">
          点名字输入框会列出凭据库里已有的数据：挑一条就引用它，也可以输入新名字 + 值顺手新建
          （保存后进入凭据库）。完整清单在「设置 → 凭据库」里维护。
          与「网关」无关 —— 网关密钥只属于模型提供方。
        </span>
      </AgentSettingsSection>

      {envFields.length > 0 && (
        <AgentSettingsSection
          title="内核附加变量"
          hint={`${selected?.name ?? '这个内核'} 自己声明的环境变量（由内核定义，改动对它生效）。`}
          icon={<TerminalIcon size={15} />}
        >
          <DynamicForm
            fields={envFields}
            value={draft.options}
            onChange={(next) => patch({ options: next })}
            expandAdvanced
          />
        </AgentSettingsSection>
      )}

      <div className="agent-save-row">
        <button className="btn primary" onClick={() => void onSave()} disabled={busy === 'env'}>
          {busy === 'env' ? '保存中…' : '保存环境变量'}
        </button>
        {savedScope === 'env' ? (
          <span className="pill ok">已保存 ✓</span>
        ) : dirty.env ? (
          <span className="pill warn">有未保存的改动</span>
        ) : null}
      </div>
    </div>
  )
}

/* ---------- 技能 ---------- */

function AgentSkillsPanel({ agent, onSaved }: { agent: AgentProfile; onSaved: () => Promise<void> }) {
  const [skills, setSkills] = useState<Skill[]>([])
  const [types, setTypes] = useState<AgentType[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [skillIds, setSkillIds] = useState<string[]>(agent.skill_ids ?? [])
  const [pickerOpen, setPickerOpen] = useState(false)
  const [importOpen, setImportOpen] = useState(false)
  const [marketOpen, setMarketOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const savedIdsRef = useRef<string[]>(agent.skill_ids ?? [])
  const agentIdRef = useRef(agent.id)
  const draftIdsRef = useRef(skillIds)
  draftIdsRef.current = skillIds

  const reload = useCallback(async () => {
    setLoading(true)
    try {
      const [skillList, typeList] = await Promise.all([api.listSkills(), api.agentTypes()])
      setSkills(skillList)
      setTypes(typeList)
      setError(null)
    } catch (e) {
      setError(describeError(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void reload()
  }, [reload])

  useEffect(() => {
    const incoming = agent.skill_ids ?? []
    const sameIds = (left: string[], right: string[]) =>
      left.length === right.length && left.every((id, index) => id === right[index])
    if (agentIdRef.current !== agent.id) {
      agentIdRef.current = agent.id
      savedIdsRef.current = incoming
      setSkillIds(incoming)
      setNotice(null)
      setError(null)
      return
    }
    if (sameIds(incoming, savedIdsRef.current)) return
    const draftDirty = !sameIds(draftIdsRef.current, savedIdsRef.current)
    savedIdsRef.current = incoming
    if (!draftDirty) setSkillIds(incoming)
  }, [agent.id, agent.skill_ids])

  const selected = types.find((type) => type.id === agent.type_id) ?? null
  const supportsSkills = !!selected?.capabilities.skills
  const pickedSkills = useMemo(
    () => skills.filter((skill) => skillIds.includes(skill.id)),
    [skills, skillIds],
  )

  const toggleSkill = (skillId: string) =>
    setSkillIds((current) =>
      current.includes(skillId) ? current.filter((id) => id !== skillId) : [...current, skillId],
    )

  const syncAfterDirectInstall = async () => {
    const [freshSkills, freshAgent] = await Promise.all([
      api.listSkills(),
      api.getAgent(agent.id),
    ])
    const freshSaved = freshAgent.skill_ids ?? []
    const added = freshSaved.filter((id) => !savedIdsRef.current.includes(id))
    savedIdsRef.current = freshSaved
    setSkills(freshSkills)
    setSkillIds((prev) => [...new Set([...prev, ...added])])
    await onSaved()
  }

  const handleImported = async (result: SkillTransferResult) => {
    const warning = result.assign_warnings?.find((item) => item.agent_id === agent.id)
    const assigned = result.assigned_agent_ids?.includes(agent.id) ?? false
    setImportOpen(false)
    try {
      await syncAfterDirectInstall()
    } catch (e) {
      setError(describeError(e))
      return
    }
    setError(null)
    setNotice(
      assigned
        ? `已导入「${result.name}」并分配给「${agent.name}」`
        : warning
          ? `已导入「${result.name}」，但未分配给「${agent.name}」：${warning.reason}`
          : `已导入「${result.name}」到技能中心，可再勾选后保存分配`,
    )
  }

  const save = async () => {
    setSaving(true)
    try {
      await api.setAgentSkills(agent.id, skillIds)
      savedIdsRef.current = [...skillIds]
      await onSaved()
    } catch (e) {
      setError(describeError(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="stack">
      {error && <div className="banner err">{error}</div>}
      {notice && <div className="banner ok">{notice}</div>}
      {!supportsSkills ? (
        <div className="banner info">该内核不支持技能，这个智能体不会加载任何技能。</div>
      ) : (
        <>
          {loading && <p className="dim small">正在加载技能目录…</p>}
          <AgentSettingsSection
            title="已分配技能"
            hint="智能体能用的技能只能来自这里的分配：未勾选的技能不会被加载。"
            icon={<SkillsIcon size={15} />}
          >
            <div className="row wrap" style={{ gap: 8 }}>
              <button
                type="button"
                className="btn sm"
                onClick={() => setPickerOpen(true)}
                disabled={skills.length === 0}
              >
                {skillIds.length > 0 ? '管理技能' : '选择技能'}（可选 {skills.length} 个）
              </button>
              <button
                type="button"
                className="btn sm"
                onClick={() => setImportOpen(true)}
                title="导入一个技能压缩包并直接分配给当前智能体"
              >
                导入技能
              </button>
              <button
                type="button"
                className="btn sm"
                onClick={() => setMarketOpen(true)}
                title="从技能市场安装并直接分配给当前智能体"
              >
                从市场安装
              </button>
              {pickedSkills.map((skill) => (
                <span className="pill" key={skill.id}>
                  {skill.name}
                  {skill.origin_label && (
                    <span className="dim small"> · {skill.origin_label}</span>
                  )}
                  {isCrossKernelSkill(skill, agent.type_id) && (
                    <span
                      className="dim small"
                      title={`来自「${skill.type_name ?? skill.type_id}」，跨内核请留意专有工具依赖`}
                    >
                      {' '}
                      · 跨内核
                    </span>
                  )}
                  <button
                    type="button"
                    className="btn ghost sm"
                    onClick={() => toggleSkill(skill.id)}
                    aria-label={`移除技能「${skill.name}」`}
                  >
                    ✕
                  </button>
                </span>
              ))}
            </div>
            {skills.length === 0 && !loading && (
              <span className="field-help">
                技能中心还没有可用的技能，请先到「技能」页重新扫描或导入。
              </span>
            )}
          </AgentSettingsSection>

          <button className="btn primary block" onClick={() => void save()} disabled={saving}>
            {saving ? '保存中…' : `保存技能分配（已选 ${skillIds.length}）`}
          </button>
        </>
      )}
      {pickerOpen && (
        <div className="card" style={{ gap: 10 }}>
          <div className="row" style={{ gap: 8 }}>
            <div className="card-section-title" style={{ margin: 0, flex: 1 }}>
              选择技能 · {selected?.name}
            </div>
            <button className="btn sm" onClick={() => setPickerOpen(false)}>
              收起
            </button>
          </div>
          <SkillPicker
            skills={skills}
            selected={skillIds}
            onChange={setSkillIds}
            agentTypeId={agent.type_id}
          />
        </div>
      )}
      {importOpen && (
        <MobileSheet title={`导入技能 · ${agent.name}`} onClose={() => setImportOpen(false)}>
          <SkillImportForm
            targetAgent={{ id: agent.id, name: agent.name }}
            onCancel={() => setImportOpen(false)}
            onImported={(result) => void handleImported(result)}
          />
        </MobileSheet>
      )}
      {marketOpen && (
        <MobileSheet
          full
          title={`从技能市场安装 · ${agent.name}`}
          onClose={() => setMarketOpen(false)}
        >
          <SkillsMarket
            variant="mobile"
            targetAgent={{ id: agent.id, name: agent.name }}
            assignedSkillIds={agent.skill_ids ?? []}
            onInstalled={(message) => setNotice(message)}
            onAssigned={async () => {
              try {
                await syncAfterDirectInstall()
              } catch (e) {
                setError(describeError(e))
              }
            }}
          />
        </MobileSheet>
      )}
    </div>
  )
}

/* ---------- MCP ---------- */

function AgentMcpPanel({
  agent,
  draftTypeId,
  onSaved,
}: {
  agent: AgentProfile
  /** 草稿里的目标内核：MCP 预览与候选必须按它计算，不能只看旧智能体字段 */
  draftTypeId: string
  onSaved: () => Promise<void>
}) {
  const {
    servers,
    loading,
    error,
    notice,
    staleNotice,
    baseline,
    draft,
    setDraft,
    consistent,
    pickerOpen,
    setPickerOpen,
    saving,
    validation,
    canSave,
    selected,
    supportsMcp,
    assignable,
    pickerServers,
    otherMcp,
    targetTypeId,
    routePreview,
    routePreviewByServer,
    routeNotices,
    identityLists,
    mergeConflict,
    resolveMergeConflict,
    save,
    retryConsistent,
  } = useAgentMcpAssignment(agent, onSaved, { targetTypeId: draftTypeId })
  const blocking = validation.issues.filter((issue) => issue.blocking)
  const routePreviewState = {
    items: routePreviewByServer,
    loading: routePreview.loading,
    error: routePreview.error,
    retry: routePreview.retry,
  }
  const targetChanged = targetTypeId !== agent.type_id

  return (
    <div className="stack">
      {error && <div className="banner err">{error}</div>}
      {notice && <div className="banner ok">{notice}</div>}
      {staleNotice && (
        <div className="banner warn">
          {staleNotice}
          <button
            type="button"
            className="btn sm"
            disabled={saving}
            onClick={() => void retryConsistent()}
          >
            重新读取
          </button>
        </div>
      )}
      <McpBindingPills.ConflictNotice
        conflict={mergeConflict}
        onResolve={resolveMergeConflict}
        disabled={saving}
      />
      {targetChanged && (
        <div className="banner info">
          当前草稿内核已改为「{selected?.name ?? targetTypeId}」：下面的 MCP 路由预览与候选按目标内核计算。
          请先保存内核切换，再新增或更换身份；当前可预览与解绑已有项，已有绑定不会自动改写。
        </div>
      )}
      {!pickerOpen && (
        <McpRoutePreviewNotice
          loading={routePreview.loading}
          error={routePreview.error}
          retry={routePreview.retry}
        />
      )}
      {!supportsMcp ? (
        <>
          <div className="banner info">该内核不支持 MCP，这个智能体不会连任何 MCP 服务器。</div>
          {routeNotices.length > 0 && (
            <div className="stack" style={{ gap: 4 }}>
              {routeNotices.map((item) => (
                <span
                  key={`${item.mcpServerId}:${item.kind}`}
                  className={`mcp-bind-issue ${item.blocking ? 'err' : 'warn'}`}
                >
                  {item.message}
                </span>
              ))}
            </div>
          )}
          <div className="row wrap" style={{ gap: 8 }}>
            <McpBindingPills
              draft={draft}
              servers={servers}
              briefs={agent.mcp_servers}
              identitiesByServer={identityLists.identitiesByServer}
              validation={validation}
              onChange={setDraft}
              routePreview={routePreviewState}
              disabled={saving || !consistent}
            />
          </div>
          {!validation.ok && blocking.length > 0 && (
            <div className="banner err">
              {blocking[0]?.message}
              {blocking.length > 1 ? `（另有 ${blocking.length - 1} 项问题）` : ''}
            </div>
          )}
        </>
      ) : (
        <>
          {loading && <p className="dim small">正在加载 MCP 目录…</p>}
          {!consistent && (
            <div className="banner warn">
              MCP 分配数据不一致，已禁止覆盖。
              <button
                type="button"
                className="btn sm"
                onClick={() => void retryConsistent()}
              >
                重新读取
              </button>
            </div>
          )}
          <AgentSettingsSection
            title="已挂载 MCP"
            hint="智能体能连的 MCP 服务器只能来自这里的分配：没挂上的不会被加载。"
            icon={<McpIcon size={15} />}
          >
            <div className="row wrap" style={{ gap: 8 }}>
              <button
                type="button"
                className="btn sm"
                onClick={() => setPickerOpen(true)}
                disabled={pickerServers.length === 0 || !consistent}
              >
                {draft.length > 0 ? '管理 MCP' : '选择 MCP'}（可选 {assignable.length} 个）
              </button>
              <McpBindingPills
                draft={draft}
                servers={servers}
                briefs={agent.mcp_servers}
                identitiesByServer={identityLists.identitiesByServer}
                validation={validation}
                onChange={setDraft}
                routePreview={routePreviewState}
                disabled={saving || !consistent}
              />
            </div>
            {routeNotices.length > 0 && (
              <div className="stack" style={{ gap: 4 }}>
                {routeNotices.map((item) => (
                  <span
                    key={`${item.mcpServerId}:${item.kind}`}
                    className={`mcp-bind-issue ${item.blocking ? 'err' : 'warn'}`}
                  >
                    {item.message}
                  </span>
                ))}
              </div>
            )}
            {assignable.length === 0 && !loading && (
              <span className="field-help">目录里还没有可分配的服务器，请先到「MCP」页新建或重新扫描。</span>
            )}
            {otherMcp > 0 && (
              <span className="field-help">另有 {otherMcp} 个服务器来自其它内核，无法选择。</span>
            )}
          </AgentSettingsSection>

          {!validation.ok && blocking.length > 0 && (
            <div className="banner err">
              {blocking[0]?.message}
              {blocking.length > 1 ? `（另有 ${blocking.length - 1} 项问题）` : ''}
            </div>
          )}
        </>
      )}
      <McpBindingPills.SaveBar
        draftLength={draft.length}
        supportsMcp={supportsMcp}
        saving={saving}
        canSave={canSave}
        onSave={() => void save()}
        block
      />
      {pickerOpen && supportsMcp && (
        <div className="card" style={{ gap: 10 }}>
          <div className="row" style={{ gap: 8 }}>
            <div className="card-section-title" style={{ margin: 0, flex: 1 }}>
              选择 MCP 服务器 · {selected?.name ?? targetTypeId}
            </div>
            <button className="btn sm" onClick={() => setPickerOpen(false)}>
              收起
            </button>
          </div>
          <McpBindingEditor
            servers={servers}
            pickerServers={pickerServers}
            draft={draft}
            baseline={baseline}
            onChange={setDraft}
            validation={validation}
            identitiesByServer={identityLists.identitiesByServer}
            identityLoadingByServer={identityLists.loadingByServer}
            identityErrorsByServer={identityLists.errorsByServer}
            onRetryIdentities={(serverId) => void identityLists.reload(serverId)}
            briefs={agent.mcp_servers}
            agentId={agent.id}
            agentIdentitySupport={agent.mcp_identity_support}
            agentIdentityReason={agent.mcp_identity_reason}
            routePreview={routePreviewState}
            disabled={saving || !consistent}
          />
        </div>
      )}
    </div>
  )
}

/**
 * 可以选择的自定义网关（与桌面端同一规则：官方链路不在下拉里，自定义网关全列出）。
 */
