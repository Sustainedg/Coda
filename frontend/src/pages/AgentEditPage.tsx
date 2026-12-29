import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { CredentialEditor } from '../components/CredentialEditor'
import { DynamicForm } from '../components/DynamicForm'
import { MemoryField } from '../components/MemoryFields'
import { ModelPicker } from '../components/ModelPicker'
import { AgentAccountField } from '../components/AgentAccountField'
import { AgentAvatar } from '../components/AgentAvatar'
import { AgentAvatarPicker } from '../components/AgentAvatarPicker'
import { AgentImSettings } from '../components/AgentImSettings'
import { AgentUsagePanel } from '../components/AgentUsagePanel'
import { AgentSettingsSection } from '../components/AgentSettingsSection'
import { McpBindingEditor, McpBindingPills } from '../components/McpBindingEditor'
import { McpRoutePreviewNotice } from '../components/McpPicker'
import { SkillPicker } from '../components/SkillPicker'
import { SkillImportForm } from '../components/SkillImportForm'
import { SkillsMarket } from '../components/SkillsMarket'
import { Modal } from '../components/Modal'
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
} from '../components/Icons'
import { api, ApiError } from '../lib/api'
import { gatewaysFor } from '../lib/agentGateways'
import {
  useAgentDraft,
  validateCredentialDrafts,
  type AgentDraftApi,
  type AgentDraftScope,
} from '../lib/agentDraft'
import { useAgentMcpAssignment } from '../lib/mcpBindings'
import { isCrossKernelSkill } from '../lib/skills'
import { PROMPT_TEMPLATES } from '../lib/promptTemplates'
import type {
  AgentProfile,
  AgentType,
  Credential,
  Gateway,
  Skill,
  SkillTransferResult,
} from '../lib/types'

/**
 * 页内标签：**一块信息一个标签**，各标签自己保存自己的那部分设定。
 *
 * 基础信息（身份与提示词）· 模型与网关（内核 / 路由 / 适配器选项）· 记忆（核心记忆 /
 * 用户偏好）· 环境变量（凭据 + 内核附加变量）· 技能 · MCP · IM · 统计。
 *
 * 分开的理由：这几组设定的**保存口径不同** —— 记忆是每轮都注入的长期内容，
 * 环境变量是运行时才用的密钥与变量，技能 / MCP 是「分配关系」而不是表单字段。
 * 混在一张长表单里既看不清归属，也容易误改。
 */
const EDIT_TABS = [
  { id: 'basic', label: '基础信息', icon: ProfileIcon, group: '配置' },
  { id: 'model', label: '模型与网关', icon: ModelIcon, group: '配置' },
  { id: 'memory', label: '记忆', icon: MemoryIcon, group: '配置' },
  { id: 'env', label: '环境变量', icon: TerminalIcon, group: '配置' },
  { id: 'skills', label: '技能', icon: SkillsIcon, group: '集成' },
  { id: 'mcp', label: 'MCP', icon: McpIcon, group: '集成' },
  { id: 'im', label: 'IM', icon: ChatIcon, group: '集成' },
  { id: 'usage', label: '统计', icon: UsageIcon, group: '数据' },
] as const

type EditTab = (typeof EDIT_TABS)[number]['id']

/** 哪几个标签的数据归草稿的哪个分区（用来在侧栏点一颗「还有没保存的改动」的小圆点）。 */
const TAB_SCOPE: Partial<Record<EditTab, AgentDraftScope>> = {
  basic: 'profile',
  model: 'model',
  memory: 'memory',
  env: 'env',
}

/**
 * 智能体设定页：点「编辑」跳进来的**整页**（不再是弹窗）。
 *
 * 一个智能体的全部设定按标签分组：基础信息（身份 / 人格）、模型与网关（内核 / 路由 /
 * 适配器选项）、记忆（核心记忆 / 用户偏好）、环境变量（凭据 / 内核附加变量）、
 * 技能、MCP、IM（绑定聊天软件）、统计（这个智能体的 token 用量）。
 * IM 与统计都只作用于**这一个**智能体，所以入口收在这里，而不是平台设置页。
 * 「新建智能体」走列表页的弹窗（`components/AgentCreateDialog`），不在这页：
 * 弹窗只收基础信息，建完跳到这里继续完善。
 */
export function AgentEditPage() {
  const routeParams = useParams<{ agentId: string }>()
  const agentId = routeParams.agentId ?? null
  const navigate = useNavigate()
  const { tab, setParams } = useSearchParamsOfTab()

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
      // 没有 id（正常走不到这里：新建已经迁到列表页的弹窗）：把 loading 落下来，
      // 否则这个组件会永远停在「正在加载智能体…」。
      setLoading(false)
      return
    }
    setLoading(true)
    try {
      setAgent(await api.getAgent(agentId))
      setError(null)
    } catch (e) {
      setError(describe(e))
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
      <>
        <header className="page-header">
          <div className="row">
            <span className="spin">◌</span> 正在加载智能体…
          </div>
        </header>
      </>
    )
  }

  if (error && !agent) {
    return (
      <>
        <header className="page-header">
          <div>
            <h1 className="page-title">智能体设定</h1>
          </div>
        </header>
        <div className="page-body stack">
          <div className="banner err">
            <div className="row" style={{ gap: 8 }}>
              <span style={{ flex: 1 }}>{error}</span>
              <button className="btn sm" onClick={() => void load()}>
                重试
              </button>
            </div>
          </div>
          <button className="btn" onClick={() => navigate('/agents')}>
            ← 返回智能体列表
          </button>
        </div>
      </>
    )
  }

  if (!agent) return null

  // 页头不放简介：那一行搬进了「基础信息」里编辑，顶部位置留给这些一眼要看的「事实」。
  const meta = [
    { label: '分组', value: agent.group_name || '未分组' },
    { label: '内核', value: agent.type_name ?? agent.type_id },
    { label: '网关', value: agent.gateway_name ?? '官方默认' },
    { label: '模型', value: agent.model ?? '内核默认' },
    {
      label: '记忆',
      value:
        agent.core_memory?.trim() || agent.user_preferences?.trim() ? '已设置' : '未设置',
    },
    { label: '技能', value: `${agent.skills.length} 项` },
    { label: 'MCP', value: `${agent.mcp_servers.length} 个` },
    { label: '凭据', value: `${agent.credentials.length} 条` },
  ]

  return (
    <>
      <header className="page-header settings-head agent-setup-head">
        <button className="btn ghost" onClick={() => navigate('/agents')} title="返回智能体列表">
          ←
        </button>
        <AgentAvatar
          avatar={agent.avatar}
          avatarPreset={agent.avatar_preset}
          avatarFile={agent.avatar_file}
          agentId={agent.id}
          size={56}
        />
        <div className="agent-setup-id">
          <div className="agent-setup-name">
            <h1 className="page-title">{agent.name}</h1>
            <span className={`pill ${agent.enabled ? 'ok' : 'warn'}`}>
              {agent.enabled ? '已启用' : '已停用'}
            </span>
            {agent.is_default && <span className="pill brand">默认智能体</span>}
          </div>
          <div className="agent-setup-meta">
            {meta.map((item) => (
              <span className="agent-meta" key={item.label}>
                <b>{item.label}</b>
                {item.value}
              </span>
            ))}
          </div>
        </div>
      </header>

      {/* 标签竖排在左：顶部那条横栏腾出来了，页头就能把「这个智能体是什么」一次列全
          （分组 / 内核 / 网关 / 模型 / 记忆 / 技能 / MCP / 凭据）；8 个标签也放得下，
          不用再靠横向滚动找。窄屏时侧栏收窄，内容区仍然先保证可读。 */}
      <div className="agent-setup-layout">
        <nav className="agent-setup-nav" aria-label="智能体设定分类">
          {EDIT_TABS.map((item, index) => {
            const Icon = item.icon
            // 每换一组插一条小标题，把 8 个标签分成「配置 / 集成 / 数据」三段来扫。
            const groupStart = index === 0 || EDIT_TABS[index - 1].group !== item.group
            const scope = TAB_SCOPE[item.id]
            const dirty = scope ? draftApi.dirty[scope] : false
            return (
              <Fragment key={item.id}>
                {groupStart && <p className="agent-nav-title">{item.group}</p>}
                <button
                  type="button"
                  className={`agent-nav-item${tab === item.id ? ' active' : ''}`}
                  aria-current={tab === item.id ? 'page' : undefined}
                  onClick={() => setTab(item.id)}
                >
                  <span className="tab-icon">
                    <Icon size={14} />
                  </span>
                  {item.label}
                  {dirty && <span className="tab-dot" title="有未保存的改动" />}
                </button>
              </Fragment>
            )
          })}
        </nav>

        <div className="page-body stack agent-setup-main">
          {error && <div className="banner err">{error}</div>}
          {tab === 'basic' && (
            <AgentProfilePanel
              agent={agent}
              draft={draftApi}
              onAvatarChanged={(avatarFile) =>
                setAgent((prev) => (prev ? { ...prev, avatar_file: avatarFile } : prev))
              }
            />
          )}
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
    </>
  )
}

/* ---------- 基础信息（身份 + 人格） ---------- */

function AgentProfilePanel({
  agent,
  draft: draftApi,
  onAvatarChanged,
}: {
  agent: AgentProfile
  draft: AgentDraftApi
  /** 头像上传 / 移除后回调：页头的头像也要跟着换（它不在表单的保存范围内）。 */
  onAvatarChanged: (avatarFile: string | null) => void
}) {
  const { draft, patch, save, busy, error, savedScope, dirty } = draftApi
  const [groups, setGroups] = useState<string[]>([])
  const [groupSuggestOpen, setGroupSuggestOpen] = useState(false)
  // 自定义头像是**上传即生效**的（走独立接口，不经表单保存），所以单独记一份：
  // 上传完立刻能看到新头像，不必等整页重新加载。
  const [avatarFileId, setAvatarFileId] = useState<string | null>(agent.avatar_file ?? null)

  useEffect(() => {
    void (async () => {
      try {
        setGroups(await api.listAgentGroups())
      } catch {
        // 分组建议只是锦上添花：拉不到就不显示下拉，不影响保存。
      }
    })()
  }, [])

  return (
    <section className="stack">
      {error && <div className="banner err">{error}</div>}

      <AgentSettingsSection
        title="身份"
        hint="头像、名字与分组 —— 别人在列表、对话与 IM 里认出它的依据。"
        icon={<ProfileIcon size={15} />}
      >
        <AgentAvatarPicker
          agentId={agent.id}
          preset={draft.avatarPreset}
          onPresetChange={(value) => patch({ avatarPreset: value })}
          avatarFileId={avatarFileId}
          onUploaded={(next) => {
            setAvatarFileId(next.avatar_file ?? null)
            onAvatarChanged(next.avatar_file ?? null)
          }}
        />
        <div className="form-grid">
          <div className="field">
            <label className="field-label">名称</label>
            <input
              className="input"
              value={draft.name}
              onChange={(e) => patch({ name: e.target.value })}
              placeholder="例如 代码审查员"
            />
          </div>

          <div className="field group-suggest-wrap">
            <label className="field-label">分组</label>
            <input
              className="input"
              value={draft.groupName}
              onChange={(e) => patch({ groupName: e.target.value })}
              onFocus={() => setGroupSuggestOpen(true)}
              onBlur={() => setGroupSuggestOpen(false)}
              placeholder="例如 开发 / 写作（留空就归入「未分组」）"
            />
            {groupSuggestOpen && groups.length > 0 && (
              <div className="group-suggest" role="listbox" aria-label="已有分组">
                {groups.map((item) => (
                  <button
                    key={item}
                    type="button"
                    className="group-suggest-item"
                    role="option"
                    aria-selected={item === draft.groupName}
                    onMouseDown={(e) => {
                      e.preventDefault()
                      patch({ groupName: item })
                      setGroupSuggestOpen(false)
                    }}
                  >
                    {item}
                  </button>
                ))}
              </div>
            )}
            <span className="field-help">智能体页按它折叠分组展示；留空表示未分组，永远排在最后。</span>
          </div>

          <div className="field span-2">
            <label className="field-label">一句话简介</label>
            <input
              className="input"
              value={draft.tagline}
              onChange={(e) => patch({ tagline: e.target.value })}
              placeholder="显示在对话列表里"
            />
          </div>

          <div className="field span-2">
            <label className="field-label">备注</label>
            <input
              className="input"
              value={draft.description}
              onChange={(e) => patch({ description: e.target.value })}
              placeholder="给自己看的备注（不对外展示）"
            />
          </div>
        </div>
      </AgentSettingsSection>

      <AgentSettingsSection
        title="人格"
        hint="系统提示词：这个智能体的身份、风格与工作方式，每次对话都会带上。"
        icon={<ChatIcon size={15} />}
      >
        <div className="field span-2">
          <label className="field-label">
            系统提示词
            <span className="dim small" style={{ marginLeft: 'auto' }}>
              <button
                className="btn ghost sm"
                type="button"
                onClick={() => patch({ systemPrompt: '' })}
              >
                清空
              </button>
            </span>
          </label>
          <textarea
            className="textarea"
            style={{ minHeight: 130 }}
            value={draft.systemPrompt}
            onChange={(e) => patch({ systemPrompt: e.target.value })}
            placeholder="描述这个智能体的身份、风格与工作方式…"
          />
          <div className="chips">
            {PROMPT_TEMPLATES.map((template) => (
              <button
                key={template.label}
                type="button"
                className="btn sm"
                onClick={() => patch({ systemPrompt: template.body })}
              >
                {template.label}
              </button>
            ))}
          </div>
        </div>
      </AgentSettingsSection>

      <SaveRow
        scope="profile"
        label="保存基础信息"
        busy={busy}
        saved={savedScope === 'profile'}
        dirty={dirty.profile}
        onSave={() => void save('profile')}
      />
    </section>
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
        setLoadError(describe(e))
      }
    })()
  }, [])

  const selected = types.find((type) => type.id === draft.typeId) ?? null

  /**
   * 可选项 = 新建时能选的内核；存量智能体用的「逃生舱」型内核（`selectable=false`）
   * 不在推荐列表里，但要把它自己放进选项，否则下拉框显示不出当前值。
   */
  const typeChoices = useMemo(() => {
    const selectable = types.filter((type) => type.selectable !== false)
    const current = types.find((type) => type.id === agent.type_id)
    if (current && !selectable.some((type) => type.id === current.id)) {
      return [current, ...selectable]
    }
    return selectable
  }, [types, agent.type_id])

  const gatewayChoices = useMemo(() => gatewaysFor(selected, gateways), [selected, gateways])
  const gateway = gateways.find((g) => g.id === draft.gatewayId) ?? null
  const modelChoices = gateway?.selected_models ?? []
  const protocolMismatch = !!(gateway && selected?.protocol && gateway.protocol !== selected.protocol)
  const hasIdentityBinding = (agent.mcp_servers ?? []).some((item) => Boolean(item.identity_id))

  return (
    <section className="stack">
      {loadError && <div className="banner err">{loadError}</div>}
      {error && <div className="banner err">{error}</div>}

      <AgentSettingsSection
        title="内核"
        hint="用哪个内核跑这个智能体。换内核会重置网关与模型，不属于新内核的技能 / MCP 分配会被丢弃。"
        icon={<ModelIcon size={15} />}
      >
        <div className="field span-2">
          <label className="field-label">内核类型</label>
          <select
            className="select"
            value={draft.typeId}
            onChange={(e) => {
              const next = types.find((type) => type.id === e.target.value)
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
            {/* 内核清单还没拉回来、或这个智能体用的是已下线的内核时，至少把当前值显示出来 */}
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
              ? ' ⚠️ 该内核的运行时还没安装，可到「设置 → 内核管理」安装。'
              : ''}
          </span>
        </div>
      </AgentSettingsSection>

      <AgentSettingsSection
        title="网关与模型"
        hint="走哪条链路、用哪个模型 —— 决定这个智能体能不能跑起来。"
        icon={<ModelIcon size={15} />}
      >
        <div className="form-grid">
          <div className="field span-2">
            <label className="field-label">网关</label>
            <select
              className="select"
              value={draft.gatewayId}
              onChange={(e) => {
                const next = e.target.value
                // 自定义网关不看内核登录态：账号槽位只属于官方链路。
                patch({ gatewayId: next, ...(next ? { accountId: '' } : {}) })
              }}
            >
              <option value="">官方默认（平台不接管路由 · 沿用内核自带的网关与凭据）</option>
              {gatewayChoices.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name} · {item.base_url}
                  {protocolLabels[item.protocol] ? ` · ${protocolLabels[item.protocol]}` : ''}
                </option>
              ))}
            </select>
            <span className="field-help">
              选「官方默认」= 平台不接管路由，沿用内核自带的网关与凭据；自定义网关在
              「设置 → 自定义网关」里维护，选中后平台会把它的地址、密钥与模型白名单注入这次运行。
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
            label="默认模型"
            value={draft.model}
            onChange={(value) => patch({ model: value })}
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

      <SaveRow
        scope="model"
        label="保存模型与网关"
        busy={busy}
        saved={savedScope === 'model'}
        dirty={dirty.model}
        onSave={() => void save('model')}
      />
    </section>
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
    <section className="stack">
      {error && <div className="banner err">{error}</div>}

      <AgentSettingsSection
        title="长期记忆"
        hint="跨对话还认得的东西：注入到该智能体所有对话的最前方（协作与 IM 同样生效）。"
        icon={<MemoryIcon size={15} />}
        tone="accent"
      >
        <div className="form-grid">
          <MemoryField
            label="核心记忆"
            value={draft.coreMemory}
            placeholder="这个智能体要长期记住的重要事实：比如项目背景、约定、术语…"
            onChange={(value) => patch({ coreMemory: value })}
          />
          <MemoryField
            label="用户偏好"
            value={draft.userPreferences}
            placeholder="跨对话记住的用户习惯与喜好：比如称呼、语言偏好、输出风格…"
            onChange={(value) => patch({ userPreferences: value })}
            hint={null}
          />
        </div>
      </AgentSettingsSection>

      <SaveRow
        scope="memory"
        label="保存记忆"
        busy={busy}
        saved={savedScope === 'memory'}
        dirty={dirty.memory}
        onSave={() => void save('memory')}
      />
    </section>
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
        setError(describe(e))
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
    <section className="stack">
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

      <SaveRow
        scope="env"
        label="保存环境变量"
        busy={busy}
        saved={savedScope === 'env'}
        dirty={dirty.env}
        onSave={() => void onSave()}
      />
    </section>
  )
}

/**
 * 分区底部的保存条：保存按钮 + 状态提示。
 *
 * 「有未保存的改动」是在提醒「这一块改了东西但还没存」—— 分区保存后只提交这一块的字段，
 * 别的分区不受影响，所以这里必须让人一眼看出自己那块存没存。
 */
function SaveRow({
  scope,
  label,
  busy,
  saved,
  dirty,
  onSave,
}: {
  scope: AgentDraftScope
  label: string
  busy: AgentDraftScope | null
  saved: boolean
  dirty: boolean
  onSave: () => void
}) {
  const active = busy === scope
  return (
    <div className="agent-save-row">
      <button className="btn primary" onClick={onSave} disabled={active}>
        {active ? '保存中…' : label}
      </button>
      {saved ? (
        <span className="pill ok">已保存 ✓</span>
      ) : dirty ? (
        <span className="pill warn">有未保存的改动</span>
      ) : (
        <span className="dim small">这一块单独保存，不影响其它分区。</span>
      )}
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
      setError(describe(e))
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

  const toggleSkill = (id: string) =>
    setSkillIds((prev) => (prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]))

  /** 直装 / 直接分配后同步：合并后端新增绑定并保留本地尚未保存的草稿。 */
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
      setError(describe(e))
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
      // 技能分配整表替换：未勾选的技能对这次运行不生效。
      await api.setAgentSkills(agent.id, skillIds)
      savedIdsRef.current = [...skillIds]
      await onSaved()
    } catch (e) {
      setError(describe(e))
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="stack">
      {error && <div className="banner err">{error}</div>}
      {notice && <div className="banner ok">{notice}</div>}
      {!supportsSkills ? (
        <div className="banner info">该内核不支持技能，这个智能体不会加载任何技能。</div>
      ) : (
        <>
          {loading && <div className="banner info">正在加载技能目录…</div>}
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

          <div className="agent-save-row">
            <button className="btn primary" onClick={() => void save()} disabled={saving}>
              {saving ? '保存中…' : `保存技能分配（已选 ${skillIds.length}）`}
            </button>
          </div>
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
        <Modal title={`导入技能 · ${agent.name}`} onClose={() => setImportOpen(false)}>
          <SkillImportForm
            targetAgent={{ id: agent.id, name: agent.name }}
            onCancel={() => setImportOpen(false)}
            onImported={(result) => void handleImported(result)}
          />
        </Modal>
      )}
      {marketOpen && (
        <Modal
          wide
          title={`从技能市场安装 · ${agent.name}`}
          onClose={() => setMarketOpen(false)}
        >
          <SkillsMarket
            variant="desktop"
            targetAgent={{ id: agent.id, name: agent.name }}
            // 以服务端已保存的分配为底判断「已分配」，本地未保存草稿不参与直装判断。
            assignedSkillIds={agent.skill_ids ?? []}
            onInstalled={(message) => setNotice(message)}
            onAssigned={async () => {
              try {
                await syncAfterDirectInstall()
              } catch (e) {
                setError(describe(e))
              }
            }}
          />
        </Modal>
      )}
    </section>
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
    <section className="stack">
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
          {loading && <div className="banner info">正在加载 MCP 目录…</div>}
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
              <span className="field-help">
                目录里还没有可分配的服务器，请先到「MCP」页新建或重新扫描。
              </span>
            )}
            {otherMcp > 0 && (
              <span className="field-help">
                另有 {otherMcp} 个服务器来自其它内核的配置，与当前内核不匹配，无法选择。
              </span>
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
    </section>
  )
}

/**
 * 可以选择的自定义网关。
 *
 * 官方链路不在这里选：选「官方默认」就等于平台不接管路由、沿用内核自带的网关与凭据。
 * 自定义网关全部列出（协议与内核不一致的排到后面并标注），由用户自己判断能不能用。
 */

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}

/* ---------- 小工具：页内 ?tab= 的受控封装 ---------- */

function useSearchParamsOfTab() {
  const [params, setParams] = useSearchParams()
  const raw = params.get('tab')
  const tab: EditTab = EDIT_TABS.some((item) => item.id === raw) ? (raw as EditTab) : 'basic'
  return { tab, setParams }
}
