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
  removeBinding,
  setBinding,
  type McpBindingDraft,
  type McpBindingIssue,
  type McpBindingValidation,
} from '../lib/mcpBindings'
import { identityStateLabel, identityStatePill } from '../lib/mcp'
import { CloseIcon, McpIcon } from './Icons'
import { McpPicker } from './McpPicker'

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
  disabled = false,
}: {
  draft: McpBindingDraft[]
  servers: McpServer[]
  briefs?: AgentMcpBrief[]
  identitiesByServer: Record<string, McpIdentity[]>
  validation: McpBindingValidation
  onChange: (next: McpBindingDraft[]) => void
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
        const pillClass = hasBlocking ? ' err' : hasWarning ? ' warn' : ''
        const identityText = isIdentity
          ? ` · ${identityName ?? '未选择身份'}${
              identityState && identityState !== 'ready' ? `（${identityStateLabel(identityState)}）` : ''
            }`
          : ''
        return (
          <span
            className={`pill${pillClass}`}
            key={`${binding.mcpServerId}:${binding.identityId ?? ''}:${index}`}
            title={issues.map((issue) => issue.message).join('\n') || undefined}
          >
            <McpIcon size={12} /> {name}
            {identityText}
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
            return (
              <div className="mcp-bind-identity-row" key={`${serverId}:${index}`}>
                <div className="mcp-bind-identity-head">
                  <span className="mcp-bind-identity-name">{server.name}</span>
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
                      const reason = identityChoiceReason(identity, {
                        server,
                        agentId,
                        agentIdentitySupport,
                        agentIdentityReason,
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
