/**
 * MCP 分配编辑器（桌面端与移动端共用）。
 *
 * 勾选服务由 `McpPicker` 负责；勾中独立身份服务后，下方就出现该服务的身份下拉，
 * 身份列表只在服务被选中后按需加载。保存前由 `validateDraft` 统一校验，
 * 这里只负责展示原因与收集草稿，不发保存请求。
 */
import { useId } from 'react'
import type { AgentMcpBrief, McpIdentity, McpServer } from '../lib/types'
import {
  bindingsEqual,
  identityChoiceReason,
  identityOptionLabel,
  mcpRouteStatus,
  removeBinding,
  setBinding,
  type McpBindingConflictState,
  type McpBindingDraft,
  type McpBindingIssue,
  type McpBindingMergePreference,
  type McpBindingValidation,
  type McpServerRoutePreviewState,
} from '../lib/mcpBindings'
import { identityStateLabel, identityStatePill } from '../lib/mcp'
import { CloseIcon, McpIcon } from './Icons'
import { McpPicker, McpRoutePill } from './McpPicker'

interface EditorProps {
  /** 完整目录：用于解析已分配项的元数据 */
  servers: McpServer[]
  /** 可勾选的候选目录 */
  pickerServers: McpServer[]
  draft: McpBindingDraft[]
  baseline: McpBindingDraft[]
  onChange: (next: McpBindingDraft[]) => void
  validation: McpBindingValidation
  identitiesByServer: Record<string, McpIdentity[]>
  identityLoadingByServer: Record<string, boolean>
  identityErrorsByServer: Record<string, string | null>
  onRetryIdentities: (serverId: string) => void
  briefs?: AgentMcpBrief[]
  agentId?: string | null
  agentIdentitySupport?: string | null
  agentIdentityReason?: string | null
  /** 目标内核的静态路由预览（按服务 ID 索引） */
  routePreview?: McpServerRoutePreviewState
  disabled?: boolean
}

/** 已挂载 MCP 的标签列表：保留失效项的解除入口，不隐藏任何已分配服务。 */
export function McpBindingPills({
  draft,
  servers,
  briefs,
  identitiesByServer,
  validation,
  onChange,
  routePreview,
  disabled = false,
}: {
  draft: McpBindingDraft[]
  servers: McpServer[]
  briefs?: AgentMcpBrief[]
  identitiesByServer: Record<string, McpIdentity[]>
  validation: McpBindingValidation
  onChange: (next: McpBindingDraft[]) => void
  routePreview?: McpServerRoutePreviewState
  disabled?: boolean
}) {
  return (
    <>
      {draft.map((binding, index) => {
        const server = servers.find((entry) => entry.id === binding.mcpServerId)
        const brief = briefs?.find((entry) => entry.id === binding.mcpServerId)
        const name = server?.name ?? brief?.name ?? binding.mcpServerId
        const isIdentity = server
          ? server.auth_mode === 'identity'
          : Boolean(brief?.identity_id)
        const identity = binding.identityId
          ? identitiesByServer[binding.mcpServerId]?.find((entry) => entry.id === binding.identityId)
          : null
        const briefMatch = brief && brief.identity_id === binding.identityId ? brief : null
        const identityName = identity?.name ?? briefMatch?.identity_name ?? null
        const identityState = identity?.state ?? briefMatch?.identity_state ?? null
        const issues = validation.byServer[binding.mcpServerId] ?? []
        const hasBlocking = issues.some((issue) => issue.blocking)
        const hasWarning = issues.some((issue) => !issue.blocking)
        const routeItem = routePreview?.items?.[binding.mcpServerId] ?? null
        const routeStatus = mcpRouteStatus(routeItem)
        const routeUnresolved = Boolean(routePreview) && !routeItem
        const pillClass =
          hasBlocking || (routeStatus && !routeStatus.canAdd)
            ? ' err'
            : hasWarning || routeStatus?.unverified || routeUnresolved
              ? ' warn'
              : ''
        const routeText = routeStatus
          ? routeStatus.label !== '预计直连'
            ? ` · ${routeStatus.label}`
            : ''
          : routeUnresolved
            ? routePreview?.loading
              ? ' · 正在检查'
              : routePreview?.error
                ? ' · 未能检查'
                : ' · 无法判断'
            : ''
        const routeTitle = routeStatus?.reason
          ? `\n路由：${routeStatus.reason}`
          : routeUnresolved && routePreview?.error
            ? `\n路由预览未能检查：${routePreview.error}`
            : ''
        const identityText = isIdentity
          ? ` · ${identityName ?? '未选择身份'}${
              identityState && identityState !== 'ready' ? `（${identityStateLabel(identityState)}）` : ''
            }`
          : ''
        return (
          <span
            className={`pill${pillClass}`}
            key={`${binding.mcpServerId}:${binding.identityId ?? ''}:${index}`}
            title={
              `${issues.map((issue) => issue.message).join('\n')}${routeTitle}`.trim() ||
              undefined
            }
          >
            <McpIcon size={12} /> {name}
            {identityText}
            {routeText}
            <button
              type="button"
              className="btn ghost sm"
              onClick={() => onChange(removeBinding(draft, binding.mcpServerId, binding.identityId))}
              disabled={disabled}
              aria-label={`移除 MCP「${name}」`}
            >
              <CloseIcon size={11} />
            </button>
          </span>
        )
      })}
    </>
  )
}

/**
 * 保存操作条（桌面端与移动端共用）。
 *
 * 即使草稿为空（移除 / 解绑最后一项）或目标内核不支持 MCP，保存入口也必须保留：
 * 是否允许保存只看 `canSave`，不能按非空列表条件隐藏。
 */
export function McpBindingSaveBar({
  draftLength,
  supportsMcp = true,
  saving,
  canSave,
  onSave,
  block = false,
  className,
}: {
  draftLength: number
  /** 目标内核是否支持 MCP：只用于无障碍/悬停说明，不参与显示或隐藏 */
  supportsMcp?: boolean
  saving: boolean
  canSave: boolean
  onSave: () => void
  /** 移动端使用整宽按钮 */
  block?: boolean
  /** 桌面端外层容器类名（默认 agent-save-row） */
  className?: string
}) {
  const button = (
    <button
      type="button"
      className={block ? 'btn primary block' : 'btn primary'}
      onClick={onSave}
      disabled={!canSave}
      title={
        supportsMcp === false
          ? '当前内核不支持 MCP；仍可保存清空已有分配'
          : undefined
      }
    >
      {saving ? '保存中…' : `保存 MCP 分配（已挂 ${draftLength}）`}
    </button>
  )
  if (block) return button
  return <div className={className ?? 'agent-save-row'}>{button}</div>
}

/** 409 版本冲突的三方合并差异提示与确认入口（桌面端与移动端共用）。 */
export function McpBindingConflictNotice({
  conflict,
  onResolve,
  disabled = false,
}: {
  conflict: McpBindingConflictState | null
  onResolve: (preference: McpBindingMergePreference) => void
  disabled?: boolean
}) {
  if (!conflict) return null
  return (
    <div className="banner warn">
      <div className="stack" style={{ gap: 4 }}>
        <strong>保存冲突：以下服务在本地与服务端被不同修改，确认前禁止全量保存。</strong>
        {conflict.conflicts.map((item) => (
          <span key={item.mcpServerId} className="mcp-bind-issue err">
            {item.mcpServerId}：{item.reason}
          </span>
        ))}
        <div className="row wrap" style={{ gap: 8 }}>
          <button
            type="button"
            className="btn sm"
            disabled={disabled}
            onClick={() => onResolve('local')}
          >
            采用本地（{conflict.local.length} 项）
          </button>
          <button
            type="button"
            className="btn sm"
            disabled={disabled}
            onClick={() => onResolve('latest')}
          >
            采用最新（{conflict.latest.length} 项）
          </button>
        </div>
      </div>
    </div>
  )
}

/** 服务勾选 + 独立身份选择。 */
export function McpBindingEditor({
  servers,
  pickerServers,
  draft,
  baseline,
  onChange,
  validation,
  identitiesByServer,
  identityLoadingByServer,
  identityErrorsByServer,
  onRetryIdentities,
  briefs,
  agentId,
  agentIdentitySupport,
  agentIdentityReason,
  routePreview,
  disabled = false,
}: EditorProps) {
  const rawId = useId()
  const idPrefix = rawId.replace(/[^a-zA-Z0-9_-]/g, '')

  const handleServerIds = (nextIds: string[]) => {
    const nextSet = new Set(nextIds)
    let next = draft
    for (const binding of draft) {
      if (!nextSet.has(binding.mcpServerId)) {
        next = removeBinding(next, binding.mcpServerId, binding.identityId)
      }
    }
    const existing = new Set(draft.map((binding) => binding.mcpServerId))
    for (const id of nextIds) {
      if (!existing.has(id)) next = setBinding(next, id, null)
    }
    if (!bindingsEqual(next, draft)) onChange(next)
  }

  const rows = draft
    .map((binding, index) => {
      const server = servers.find((entry) => entry.id === binding.mcpServerId)
      const brief = briefs?.find((entry) => entry.id === binding.mcpServerId)
      const isIdentity = server
        ? server.auth_mode === 'identity'
        : Boolean(brief?.identity_id)
      return { binding, index, server, brief, isIdentity }
    })
    .filter((row) => row.isIdentity)

  const identityRowIds = new Set(rows.map((row) => row.binding.mcpServerId))
  const otherIssues = validation.issues.filter(
    (issue) => !identityRowIds.has(issue.mcpServerId),
  )

  const renderIssues = (issues: McpBindingIssue[]) =>
    issues.map((issue, index) => (
      <span
        className={`mcp-bind-issue ${issue.blocking ? 'err' : 'warn'}`}
        key={`${issue.mcpServerId}:${index}`}
      >
        {issue.message}
      </span>
    ))

  return (
    <div className="mcp-bind-editor">
      <McpPicker
        servers={pickerServers}
        selected={draft.map((binding) => binding.mcpServerId)}
        onChange={handleServerIds}
        routePreview={routePreview}
      />

      {rows.length > 0 && (
        <div className="mcp-bind-identity-list">
          <div className="mcp-section-title">独立身份服务需要选择身份</div>
          {rows.map(({ binding, server, brief, index }) => {
            const serverId = binding.mcpServerId
            const issues = validation.byServer[serverId] ?? []
            const name = server?.name ?? brief?.name ?? serverId
            const fieldId = `${idPrefix}-identity-${index}`
            if (!server) {
              return (
                <div className="mcp-bind-identity-row" key={`${serverId}:${index}`}>
                  <div className="mcp-bind-identity-head">
                    <span className="mcp-bind-identity-name">{name}</span>
                    <span className="pill err">来源已失效</span>
                    <span className="spacer" style={{ flex: 1 }} />
                    <button
                      type="button"
                      className="btn ghost sm"
                      onClick={() => onChange(removeBinding(draft, serverId, binding.identityId))}
                      disabled={disabled}
                    >
                      移除
                    </button>
                  </div>
                  {renderIssues(issues)}
                </div>
              )
            }
            const list = identitiesByServer[serverId] ?? []
            const loading = Boolean(identityLoadingByServer[serverId])
            const listError = identityErrorsByServer[serverId] ?? null
            const value = binding.identityId ?? ''
            const currentIdentity = value
              ? list.find((identity) => identity.id === value) ?? null
              : null
            const baselineIdentityId =
              baseline.find((item) => item.mcpServerId === serverId)?.identityId ?? null
            const briefMatch = brief && brief.identity_id === binding.identityId ? brief : null
            const selectDisabled = disabled || loading || Boolean(listError)
            const routeItem = routePreview?.items?.[serverId] ?? null
            const routeStatus = mcpRouteStatus(routeItem)
            return (
              <div className="mcp-bind-identity-row" key={`${serverId}:${index}`}>
                <div className="mcp-bind-identity-head">
                  <span className="mcp-bind-identity-name">{server.name}</span>
                  {routePreview && (
                    <McpRoutePill
                      item={routeItem}
                      loading={routePreview.loading}
                      error={routePreview.error}
                    />
                  )}
                  {currentIdentity ? (
                    <span className={`pill ${identityStatePill(currentIdentity.state)}`}>
                      {identityStateLabel(currentIdentity.state)}
                    </span>
                  ) : briefMatch?.identity_state ? (
                    <span className={`pill ${identityStatePill(briefMatch.identity_state)}`}>
                      {identityStateLabel(briefMatch.identity_state)}
                    </span>
                  ) : null}
                  {server.binding_policy === 'exclusive' && <span className="pill">独占身份</span>}
                  <span className="spacer" style={{ flex: 1 }} />
                  <button
                    type="button"
                    className="btn ghost sm"
                    onClick={() => onChange(removeBinding(draft, serverId, binding.identityId))}
                    disabled={disabled}
                  >
                    移除
                  </button>
                </div>
                <div className="mcp-bind-identity-controls">
                  <label className="field-label" htmlFor={fieldId}>
                    身份
                  </label>
                  <select
                    id={fieldId}
                    className="select"
                    value={value}
                    disabled={selectDisabled}
                    onChange={(event) =>
                      onChange(setBinding(draft, serverId, event.target.value || null))
                    }
                  >
                    <option value="">请选择身份</option>
                    {list.map((identity) => {
                      const routeAllows =
                        Boolean(routeStatus?.canAdd) && routeItem?.route === 'direct'
                      const reason = identityChoiceReason(identity, {
                        server,
                        agentId,
                        agentIdentitySupport: routeAllows ? 'supported' : agentIdentitySupport,
                        agentIdentityReason: routeAllows ? null : agentIdentityReason,
                        allowExisting: identity.id === baselineIdentityId,
                      })
                      const optionDisabled = Boolean(reason) && identity.id !== value
                      return (
                        <option key={identity.id} value={identity.id} disabled={optionDisabled}>
                          {identityOptionLabel(identity, { agentId, server })}
                          {reason ? `（${reason}）` : ''}
                        </option>
                      )
                    })}
                    {value && !list.some((identity) => identity.id === value) && (
                      <option value={value}>
                        {briefMatch?.identity_name ?? '当前身份'}
                        {briefMatch?.identity_state
                          ? ` · ${identityStateLabel(briefMatch.identity_state)}`
                          : ''}
                        （未在当前身份列表中找到）
                      </option>
                    )}
                  </select>
                </div>
                {loading && list.length === 0 && (
                  <span className="field-help">正在读取「{server.name}」的身份列表…</span>
                )}
                {routeStatus && routeStatus.label !== '预计直连' && routeStatus.reason && (
                  <span
                    className={`mcp-bind-issue ${
                      !routeStatus.canAdd ? 'err' : routeStatus.unverified ? 'warn' : ''
                    }`}
                  >
                    {routeStatus.reason}
                  </span>
                )}
                {listError && (
                  <div className="banner err">
                    {listError}{' '}
                    <button
                      type="button"
                      className="btn sm"
                      onClick={() => onRetryIdentities(serverId)}
                      disabled={loading}
                    >
                      重试
                    </button>
                  </div>
                )}
                {!loading && !listError && list.length === 0 && (
                  <span className="field-help">
                    这个服务还没有独立身份；请先到 MCP 页的服务详情里添加身份。
                  </span>
                )}
                {renderIssues(issues)}
              </div>
            )
          })}
        </div>
      )}

      {otherIssues.length > 0 && (
        <div className="stack" style={{ gap: 4 }}>
          {renderIssues(otherIssues)}
        </div>
      )}
    </div>
  )
}

/** 共享子组件也挂在 McpBindingPills 上，两端页面通过同一入口引用。 */
export namespace McpBindingPills {
  export const SaveBar = McpBindingSaveBar
  export const ConflictNotice = McpBindingConflictNotice
}
