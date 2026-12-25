import { useEffect, useId, useMemo, useState } from 'react'
import { api, ApiError } from '../lib/api'
import {
  existingIdentityWarning,
  identityChoiceReason,
  identityOptionLabel,
  useMcpIdentityLists,
} from '../lib/mcpBindings'
import type {
  KnowledgeBaseMode,
  KnowledgeBaseProvider,
  McpIdentity,
  McpServer,
} from '../lib/types'

export type { KnowledgeBaseMode } from '../lib/types'
export type { KnowledgeBaseProvider } from '../lib/types'

/**
 * 记忆字段编辑框：核心记忆 + 用户偏好（两端共用这一份）。
 *
 * 这两段文本由后端 `app.persona` 拼进该智能体所有对话 system prompt 的最前方
 * （协作与 IM 同样生效）。字段有软上限（后端 `MAX_MEMORY_CHARS`）：这里只做
 * 纯前端的字符计数提示（超限变色），不叫 tokens——真实占用以「上下文用量」面板的
 * 后端口径为准，不在前端另起一套估算。
 *
 * 知识库（Basic Memory）开关另立一块：它管的是「挂不挂那个 MCP」，与「记住什么」
 * 是两件事，拆开后各自说得清。
 */
const MEMORY_HINT =
  '这段记忆会注入该智能体所有对话的最前方（协作与 IM 同样生效）。建议记长期有效的事实，临时内容放对话里说。'

/** 与后端 persona.MAX_MEMORY_CHARS 一致的软上限（字符数）。 */
export const MAX_MEMORY_CHARS = 4000

type MemoryFieldProps = {
  label: string
  value: string
  placeholder: string
  onChange: (value: string) => void
  /** 移动端表单不用 form-grid 栅格：传 true 时不加 span-2（宽度交给外层） */
  flat?: boolean
  /**
   * 字段下方的说明。两个记忆字段的说明本来是同一句，整段贴两遍反而啰嗦 ——
   * 分区里已经讲过一次，这里可以只留第一条（`null` = 不显示）。
   */
  hint?: string | null
}

/** 单个记忆字段：多行输入 + 字符数（超过软上限变色提醒，不拦截输入）。 */
export function MemoryField({
  label,
  value,
  placeholder,
  onChange,
  flat = false,
  hint = MEMORY_HINT,
}: MemoryFieldProps) {
  const inputId = useId()
  const over = value.length > MAX_MEMORY_CHARS
  return (
    <div className={`field${flat ? '' : ' span-2'} memory-field`}>
      <label className="field-label" htmlFor={inputId}>
        {label}
        <span className={`memory-count${over ? ' over' : ''}`}>
          {value.length} / {MAX_MEMORY_CHARS} 字
        </span>
      </label>
      <textarea
        id={inputId}
        className="textarea"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
      />
      {hint ? <span className="field-help">{hint}</span> : null}
    </div>
  )
}

type KnowledgeBaseFieldsProps = {
  enabled: boolean
  mode: KnowledgeBaseMode
  /** 知识库提供方：basic_memory（旧库）/ memora */
  provider?: KnowledgeBaseProvider
  onProviderChange?: (value: KnowledgeBaseProvider) => void
  onEnabledChange: (value: boolean) => void
  onModeChange: (value: KnowledgeBaseMode) => void
  /** 草稿里选中的 Memora 绑定（服务 + 身份）；只存选择，不含任何秘密 */
  memoryBinding?: { mcpServerId: string; identityId: string | null } | null
  onMemoryBindingChange?: (
    value: { mcpServerId: string; identityId: string | null } | null,
  ) => void
  /** 智能体 id 与独立身份能力（用于复用 T11 的身份选择和阻断原因） */
  agentId?: string
  agentIdentitySupport?: string
  agentIdentityReason?: string | null
  /** 已保存的 Memora 身份：原样保留的失效身份也允许保存（可改绑或关闭） */
  savedIdentityId?: string | null
  /** 切换 / 身份变更 / 关闭知识库时的前端影响说明 */
  switchNotice?: string | null
  /** 当前内核是否声明了 MCP 能力；false 时不能启用 */
  mcpSupported: boolean
  /** 移动端表单：不占 span-2 */
  flat?: boolean
  /**
   * 字段标题。放在「知识库」分区里时传 `null` —— 标题已经写过分区名，
   * 再重复一遍「知识库（Basic Memory）」只是噪音。
   */
  label?: string | null
}

/** 知识库启用 + 共享 / 独立模式（新建 / 编辑两处表单共用）。 */
export function KnowledgeBaseFields({
  enabled,
  mode,
  provider = 'basic_memory',
  onProviderChange,
  onEnabledChange,
  onModeChange,
  memoryBinding = null,
  onMemoryBindingChange,
  agentId,
  agentIdentitySupport,
  agentIdentityReason,
  savedIdentityId,
  switchNotice,
  mcpSupported,
  flat = false,
  label = '知识库',
}: KnowledgeBaseFieldsProps) {
  const providerGroup = useId()
  const modeGroup = useId()
  const [servers, setServers] = useState<McpServer[]>([])
  const [catalogLoading, setCatalogLoading] = useState(false)
  const [catalogError, setCatalogError] = useState<string | null>(null)
  useEffect(() => {
    let alive = true
    setCatalogLoading(true)
    void api
      .listMcpServers()
      .then((items) => {
        if (!alive) return
        setServers(items)
        setCatalogError(null)
      })
      .catch((error) => {
        if (!alive) return
        setCatalogError(error instanceof ApiError ? error.message : String(error))
      })
      .finally(() => {
        if (alive) setCatalogLoading(false)
      })
    return () => {
      alive = false
    }
  }, [])
  const memoraServer = useMemo(
    () => servers.find((server) => server.memory_provider === 'memora') ?? null,
    [servers],
  )
  const identityLists = useMcpIdentityLists(memoraServer ? [memoraServer.id] : [])
  const identities = memoraServer
    ? identityLists.identitiesByServer[memoraServer.id] ?? []
    : []
  const identitiesLoading = memoraServer
    ? Boolean(identityLists.loadingByServer[memoraServer.id])
    : false
  const identityError = memoraServer
    ? identityLists.errorsByServer[memoraServer.id] ?? null
    : null
  const selectedIdentity = identities.find(
    (identity) => identity.id === memoryBinding?.identityId,
  )
  const selectedReason =
    selectedIdentity && memoraServer
      ? identityChoiceReason(selectedIdentity, {
          server: memoraServer,
          agentId,
          agentIdentitySupport,
          agentIdentityReason,
          allowExisting: selectedIdentity.id === savedIdentityId,
        })
      : null
  const selectedWarning =
    selectedIdentity && selectedIdentity.id === savedIdentityId
      ? existingIdentityWarning(selectedIdentity)
      : null
  const memoraSupported =
    mcpSupported && agentIdentitySupport === 'supported'
  const memoraReason =
    agentIdentitySupport === 'unsupported'
      ? agentIdentityReason || '当前内核不支持独立身份'
      : agentIdentitySupport === 'supported'
        ? null
        : agentIdentityReason || '当前内核尚未验证支持独立身份'
  const canEnable =
    mcpSupported && (provider === 'basic_memory' || memoraSupported)

  const chooseIdentity = (value: string) => {
    if (!onMemoryBindingChange || !memoraServer) return
    onMemoryBindingChange(
      value ? { mcpServerId: memoraServer.id, identityId: value } : null,
    )
  }

  return (
    <div className={`field${flat ? '' : ' span-2'}`}>
      {label ? (
        <label className="field-label">
          {label}
          {!mcpSupported && <span className="pill" style={{ marginLeft: 6 }}>当前内核不支持 MCP</span>}
        </label>
      ) : (
        !mcpSupported && (
          <span className="field-label">
            <span className="pill">当前内核不支持 MCP</span>
          </span>
        )
      )}
      <div className="stack" style={{ gap: 6, marginBottom: 8 }}>
        <span className="field-label" style={{ margin: 0 }}>
          知识库来源
        </span>
        <label className="row" style={{ gap: 8, alignItems: 'flex-start' }}>
          <input
            type="radio"
            name={providerGroup}
            checked={provider === 'basic_memory'}
            disabled={!mcpSupported}
            onChange={() => onProviderChange?.('basic_memory')}
          />
          <span>
            Basic Memory（平台内置）
            <span className="dim small" style={{ display: 'block' }}>
              沿用平台原有知识库；切走会保留旧设置与模式。
            </span>
          </span>
        </label>
        <label className="row" style={{ gap: 8, alignItems: 'flex-start' }}>
          <input
            type="radio"
            name={providerGroup}
            checked={provider === 'memora'}
            disabled={!memoraSupported}
            onChange={() => onProviderChange?.('memora')}
          />
          <span>
            Memora（外部知识库）
            <span className="dim small" style={{ display: 'block' }}>
              通过已绑定的 Memora 身份访问外部项目；切换提供方不会迁移已有笔记。
            </span>
            {!memoraSupported && (
              <span className="dim small" style={{ display: 'block' }}>
                {mcpSupported ? memoraReason : '当前内核不支持 MCP'}
              </span>
            )}
          </span>
        </label>
      </div>
      <label className="row" style={{ gap: 8, alignItems: 'center' }}>
        <input
          type="checkbox"
          checked={enabled}
          disabled={!canEnable && !enabled}
          onChange={(e) => onEnabledChange(e.target.checked)}
        />
        <span>
          {provider === 'memora' ? '启用 Memora 知识库' : '启用平台知识库'}
        </span>
      </label>
      <span className="field-help">
        {provider === 'memora' ? (
          '开启后平台会按所选身份挂载 Memora 的 MCP 工具（同一轮只挂这一个知识库，不会迁移 Basic Memory 已有笔记）。关闭会解除绑定但保留身份与远端数据。'
        ) : (
          <>
            开启后平台会自动把 Basic Memory 的 MCP 工具挂到该智能体（无需再去 MCP 页手动添加）：
            跨对话保存事实、偏好与资料，回答历史问题前先检索。关闭则完全不挂载。
          </>
        )}
      </span>
      {provider === 'memora' && (
        <div className="stack" style={{ gap: 6, marginTop: 8 }}>
          {catalogLoading && (
            <span className="field-help">正在读取 MCP 目录与 Memora 配置…</span>
          )}
          {catalogError && (
            <span className="field-help">读取 MCP 目录失败：{catalogError}</span>
          )}
          {!catalogLoading && !catalogError && !memoraServer && (
            <span className="field-help">
              还没有 Memora 服务：请先到「MCP」页填写 Memora 地址并启用服务。
            </span>
          )}
          {memoraServer && (!memoraServer.available || !memoraServer.enabled) && (
            <span className="field-help">
              Memora 服务当前{memoraServer.available ? '已停用' : '待配置'}：
              请先到「MCP」页填写地址并启用后再选择身份。
            </span>
          )}
          {memoraServer && (
            <div className="field" style={{ margin: 0 }}>
              <label className="field-label">
                Memora 身份
                {identitiesLoading && (
                  <span className="dim small" style={{ marginLeft: 8 }}>
                    正在读取…
                  </span>
                )}
              </label>
              <select
                className="select"
                value={memoryBinding?.identityId ?? ''}
                disabled={
                  !enabled ||
                  !memoraServer.enabled ||
                  !memoraServer.available ||
                  identitiesLoading
                }
                onChange={(e) => chooseIdentity(e.target.value)}
              >
                <option value="">
                  {identitiesLoading ? '正在读取身份…' : '请选择要使用的身份'}
                </option>
                {memoryBinding?.identityId && !selectedIdentity && (
                  <option
                    value={memoryBinding.identityId}
                    disabled={!identitiesLoading}
                  >
                    {identitiesLoading
                      ? '当前保存的身份（读取中…）'
                      : '当前保存的身份（已失效或不在列表中）'}
                  </option>
                )}
                {identities.map((identity: McpIdentity) => {
                  const reason = identityChoiceReason(identity, {
                    server: memoraServer,
                    agentId,
                    agentIdentitySupport,
                    agentIdentityReason,
                    allowExisting: identity.id === savedIdentityId,
                  })
                  return (
                    <option
                      key={identity.id}
                      value={identity.id}
                      disabled={reason !== null}
                    >
                      {identityOptionLabel(identity, {
                        agentId,
                        server: memoraServer,
                      })}
                      {reason ? `（${reason}）` : ''}
                    </option>
                  )
                })}
              </select>
              {!enabled && (
                <span className="field-help">
                  先勾选启用知识库，再选择要使用的 Memora 身份。
                </span>
              )}
              {identityError && (
                <span className="field-help">
                  身份列表读取失败：{identityError}
                  <button
                    type="button"
                    className="btn ghost sm"
                    onClick={() => void identityLists.reload(memoraServer.id)}
                  >
                    重试
                  </button>
                </span>
              )}
              {selectedReason && (
                <span className="field-help">
                  当前身份不可用：{selectedReason}；可以改绑其他身份，或关闭知识库。
                </span>
              )}
              {selectedWarning && (
                <span className="field-help">{selectedWarning}</span>
              )}
              {!identitiesLoading &&
                !identityError &&
                identities.length === 0 && (
                  <span className="field-help">
                    这个 Memora 服务还没有身份；请先到「MCP」页的 Memora 详情里新建并核验身份。
                  </span>
                )}
              <span className="field-help">
                身份无效时可以改绑其他身份或关闭知识库；切换 / 关闭不会迁移已有笔记。
              </span>
            </div>
          )}
        </div>
      )}
      {provider === 'basic_memory' && enabled && (
        <div className="stack" style={{ gap: 6, marginTop: 8 }}>
          <label className="row" style={{ gap: 8, alignItems: 'flex-start' }}>
            <input
              type="radio"
              name={modeGroup}
              checked={mode === 'shared'}
              onChange={() => onModeChange('shared')}
            />
            <span>
              共享记忆
              <span className="dim small" style={{ display: 'block' }}>
                所有开启共享的智能体读写同一个知识库（agent-shared），适合团队约定与共享资料。
              </span>
            </span>
          </label>
          <label className="row" style={{ gap: 8, alignItems: 'flex-start' }}>
            <input
              type="radio"
              name={modeGroup}
              checked={mode === 'private'}
              onChange={() => onModeChange('private')}
            />
            <span>
              独立记忆
              <span className="dim small" style={{ display: 'block' }}>
                该智能体单独一个知识库，别的智能体看不到，适合分工隔离与私有上下文。
              </span>
            </span>
          </label>
        </div>
      )}
      {switchNotice && (
        <div className="banner warn" style={{ marginTop: 8 }}>
          {switchNotice}
        </div>
      )}
    </div>
  )
}
