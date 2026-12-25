import { useEffect, useMemo, useRef, useState } from 'react'
import { api, ApiError } from '../lib/api'
import {
  assignmentConsistent,
  bindingsEqual,
  existingIdentityWarning,
  fromAgent,
  identityChoiceReason,
  identityOptionLabel,
  memorySwitchConfirmation,
  removeBinding,
  setBinding,
  toAgentBindingsPayload,
  useMcpIdentityLists,
  validateDraft,
} from '../lib/mcpBindings'
import { identityStateLabel, identityStatePill } from '../lib/mcp'
import type {
  AgentProfile,
  McpIdentity,
  McpIdentityBinding,
  McpServer,
} from '../lib/types'
import { AgentAvatar } from './AgentAvatar'

/**
 * 「把这个 MCP 服务器分配给哪些智能体」的面板（两端共用）。
 *
 * * 共享服务：勾选即生效，但保存走新的 bindings 整表接口并带上分配版本，
 *   从服务器读取智能体**完整**分配再只改当前服务 —— 不会清掉别的服务或独立身份；
 * * 独立身份服务：先选智能体与身份，再读取该人的完整分配、校验草稿基准版本并提交；
 *   已分配的可以改绑（原位置更新）或解除分配；
 * * 已删除智能体的历史占用只在这里/身份详情里显式解除（T09 专用 DELETE），
 *   活跃智能体解绑一律走完整 PUT；
 * * 不拿本页过滤后的智能体集合拼全量请求，409 只提示刷新后确认，不自动重放。
 */
export function McpAssignPanel({
  server,
  agents,
  onChanged,
}: {
  server: McpServer
  agents: AgentProfile[]
  onChanged: () => Promise<void>
}) {
  const isIdentity = server.auth_mode === 'identity'
  const identityLists = useMcpIdentityLists(isIdentity ? [server.id] : [])
  const identities = identityLists.identitiesByServer[server.id] ?? []
  const identitiesLoaded = identityLists.identitiesByServer[server.id] !== undefined
  const identitiesLoading = Boolean(identityLists.loadingByServer[server.id])
  const identitiesError = identityLists.errorsByServer[server.id] ?? null
  const [overrides, setOverrides] = useState<Record<string, AgentProfile>>({})
  const [pending, setPending] = useState<Record<string, string | null>>({})
  const [busy, setBusy] = useState<string | null>(null)
  const busyRef = useRef<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [releaseTarget, setReleaseTarget] = useState<{
    identity: McpIdentity
    binding: McpIdentityBinding
  } | null>(null)
  const [releasing, setReleasing] = useState(false)

  // 切换到另一个服务时清掉上一个服务的草稿、提示与历史占用确认。
  useEffect(() => {
    setOverrides({})
    setPending({})
    setReleaseTarget(null)
    setError(null)
    setNotice(null)
    busyRef.current = null
    setBusy(null)
  }, [server.id])

  const beginBusy = (agentId: string): boolean => {
    if (busyRef.current) return false
    busyRef.current = agentId
    setBusy(agentId)
    return true
  }
  const endBusy = () => {
    busyRef.current = null
    setBusy(null)
  }

  const effectiveAgents = useMemo(
    () =>
      agents.map((agent) => {
        const override = overrides[agent.id]
        if (!override) return agent
        return (override.mcp_revision ?? 0) >= (agent.mcp_revision ?? 0) ? override : agent
      }),
    [agents, overrides],
  )
  const candidates = effectiveAgents.filter(
    (agent) => !server.type_id || agent.type_id === server.type_id,
  )
  const others = agents.length - candidates.length

  const briefFor = (agent: AgentProfile) =>
    agent.mcp_servers?.find((item) => item.id === server.id)
  const isAssigned = (agent: AgentProfile) =>
    Boolean(briefFor(agent)) || (agent.mcp_ids ?? []).includes(server.id)

  const syncFreshAgent = async (agentId: string): Promise<AgentProfile | null> => {
    try {
      const fresh = await api.getAgent(agentId)
      setOverrides((prev) => ({ ...prev, [agentId]: fresh }))
      return fresh
    } catch {
      return null
    }
  }

  const clearPending = (agentId: string) =>
    setPending((prev) => {
      const next = { ...prev }
      delete next[agentId]
      return next
    })

  /** 共享服务：勾选即写。先读完整分配再只改当前服务，保留其他分配与顺序。 */
  const toggleShared = async (agent: AgentProfile) => {
    if (!beginBusy(agent.id)) return
    setError(null)
    setNotice(null)
    try {
      // 页面当前展示的分配版本是这次勾选的草稿基准：提交前读取最新分配，
      // 版本不一致就中止 —— 不能拿刚读到的最新版本当 expected_revision 绕过并发保护，
      // 否则旧页面会覆盖其他入口（另一端 / 另一标签）刚提交的修改。
      const viewing = effectiveAgents.find((item) => item.id === agent.id) ?? agent
      const viewingRevision = viewing.mcp_revision ?? 0
      const fresh = await api.getAgent(agent.id)
      if (!assignmentConsistent(fresh)) {
        setOverrides((prev) => ({ ...prev, [agent.id]: fresh }))
        setError('这个智能体的 MCP 分配数据不一致，已刷新，请确认后重试')
        await onChanged()
        return
      }
      if ((fresh.mcp_revision ?? 0) !== viewingRevision) {
        setOverrides((prev) => ({ ...prev, [agent.id]: fresh }))
        await onChanged()
        setError('这个智能体的 MCP 分配已在其他入口被修改，已刷新到最新状态，请重新操作')
        return
      }
      const base = fromAgent(fresh)
      const wasAssigned = base.some((item) => item.mcpServerId === server.id)
      const next = wasAssigned
        ? removeBinding(base, server.id)
        : setBinding(base, server.id, null)
      const result = await api.setAgentMcpBindings(
        agent.id,
        toAgentBindingsPayload(next),
        fresh.mcp_revision ?? 0,
      )
      if (!assignmentConsistent(result)) {
        await syncFreshAgent(agent.id)
        await onChanged()
        setError('保存后的 MCP 分配数据不一致，已刷新最新状态，请确认后再操作')
        return
      }
      setOverrides((prev) => ({ ...prev, [agent.id]: result }))
      setNotice(
        wasAssigned
          ? `已解除「${agent.name}」对「${server.name}」的分配`
          : `已把「${server.name}」分配给「${agent.name}」`,
      )
      await onChanged()
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        await syncFreshAgent(agent.id)
        await onChanged()
        setError(`${describe(e)} · 分配已被修改，已刷新，请确认后重试（未自动重试）`)
      } else {
        setError(describe(e))
      }
    } finally {
      endBusy()
    }
  }

  /** 独立身份服务：按选定身份提交（已分配时原地改绑，未分配时追加）。 */
  const submitIdentity = async (agent: AgentProfile, chosen: string | null) => {
    if (!chosen) {
      setError('请先为这个智能体选择独立身份')
      return
    }
    if (!beginBusy(agent.id)) return
    setError(null)
    setNotice(null)
    try {
      // 同上：身份选择基于页面展示的版本做出，版本已变就中止提交并回显最新分配。
      const viewing = effectiveAgents.find((item) => item.id === agent.id) ?? agent
      const viewingRevision = viewing.mcp_revision ?? 0
      const fresh = await api.getAgent(agent.id)
      if (!assignmentConsistent(fresh)) {
        setOverrides((prev) => ({ ...prev, [agent.id]: fresh }))
        setError('这个智能体的 MCP 分配数据不一致，已刷新，请确认后重试')
        await onChanged()
        return
      }
      if ((fresh.mcp_revision ?? 0) !== viewingRevision) {
        setOverrides((prev) => ({ ...prev, [agent.id]: fresh }))
        setPending((prev) => ({
          ...prev,
          [agent.id]:
            fresh.mcp_servers?.find((item) => item.id === server.id)?.identity_id ?? null,
        }))
        await identityLists.reload(server.id)
        await onChanged()
        setError('这个智能体的 MCP 分配已在其他入口被修改，已刷新到最新状态，请重新选择身份后再提交')
        return
      }
      const base = fromAgent(fresh)
      const next = setBinding(base, server.id, chosen)
      const validation = validateDraft(next, {
        servers: [server],
        identitiesByServer: { [server.id]: identities },
        identityLoadingByServer: { [server.id]: identitiesLoading },
        identityErrorsByServer: { [server.id]: identitiesError },
        agentId: agent.id,
        baseline: base,
        agentIdentitySupport: fresh.mcp_identity_support,
        agentIdentityReason: fresh.mcp_identity_reason,
        completeCatalog: false,
      })
      if (!validation.ok) {
        const first = validation.issues.find((issue) => issue.blocking)
        setError(first?.message ?? '身份选择校验未通过，请先处理提示的问题')
        return
      }
      if (bindingsEqual(next, base)) {
        // 已经是目标状态：只刷新最新数据，不伪造一次写入。
        setOverrides((prev) => ({ ...prev, [agent.id]: fresh }))
        clearPending(agent.id)
        await identityLists.reload(server.id)
        await onChanged()
        return
      }
      const confirmation = memorySwitchConfirmation(fresh, base, next, [server])
      if (confirmation && !window.confirm(confirmation)) return
      const result = await api.setAgentMcpBindings(
        agent.id,
        toAgentBindingsPayload(next),
        fresh.mcp_revision ?? 0,
        Boolean(confirmation),
      )
      if (!assignmentConsistent(result)) {
        const synced = await syncFreshAgent(agent.id)
        setPending((prev) => ({
          ...prev,
          [agent.id]:
            synced?.mcp_servers?.find((item) => item.id === server.id)?.identity_id ?? null,
        }))
        await identityLists.reload(server.id)
        await onChanged()
        setError('保存后的 MCP 分配数据不一致，已刷新最新状态，请重新确认后再提交')
        return
      }
      setOverrides((prev) => ({ ...prev, [agent.id]: result }))
      clearPending(agent.id)
      setNotice(`已把「${server.name}」分配给「${agent.name}」`)
      await identityLists.reload(server.id)
      await onChanged()
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        const fresh = await syncFreshAgent(agent.id)
        const current = fresh
          ? fresh.mcp_servers?.find((item) => item.id === server.id)?.identity_id ?? null
          : null
        setPending((prev) => ({ ...prev, [agent.id]: current }))
        await identityLists.reload(server.id)
        await onChanged()
        setError(`${describe(e)} · 分配或身份版本已变更，已刷新，请重新确认后再提交（未自动重试）`)
      } else {
        setError(describe(e))
      }
    } finally {
      endBusy()
    }
  }

  /** 独立身份服务：活跃智能体解绑走完整 PUT，只移除当前服务这一条绑定。 */
  const unassignIdentity = async (agent: AgentProfile) => {
    if (!beginBusy(agent.id)) return
    setError(null)
    setNotice(null)
    try {
      // 同上：解除动作也基于页面展示的版本，版本已变就中止并回显最新分配。
      const viewing = effectiveAgents.find((item) => item.id === agent.id) ?? agent
      const viewingRevision = viewing.mcp_revision ?? 0
      const fresh = await api.getAgent(agent.id)
      if (!assignmentConsistent(fresh)) {
        setOverrides((prev) => ({ ...prev, [agent.id]: fresh }))
        setError('这个智能体的 MCP 分配数据不一致，已刷新，请确认后重试')
        await onChanged()
        return
      }
      if ((fresh.mcp_revision ?? 0) !== viewingRevision) {
        setOverrides((prev) => ({ ...prev, [agent.id]: fresh }))
        setPending((prev) => ({
          ...prev,
          [agent.id]:
            fresh.mcp_servers?.find((item) => item.id === server.id)?.identity_id ?? null,
        }))
        await identityLists.reload(server.id)
        await onChanged()
        setError('这个智能体的 MCP 分配已在其他入口被修改，已刷新到最新状态，请重新确认后再操作')
        return
      }
      const base = fromAgent(fresh)
      const wasAssigned = base.some((item) => item.mcpServerId === server.id)
      if (!wasAssigned) {
        setOverrides((prev) => ({ ...prev, [agent.id]: fresh }))
        clearPending(agent.id)
        setNotice('当前分配已不含这个服务，已刷新')
        await identityLists.reload(server.id)
        await onChanged()
        return
      }
      const next = removeBinding(base, server.id)
      const confirmation = memorySwitchConfirmation(fresh, base, next, [server])
      if (confirmation && !window.confirm(confirmation)) return
      const result = await api.setAgentMcpBindings(
        agent.id,
        toAgentBindingsPayload(next),
        fresh.mcp_revision ?? 0,
        Boolean(confirmation),
      )
      if (!assignmentConsistent(result)) {
        const synced = await syncFreshAgent(agent.id)
        setPending((prev) => ({
          ...prev,
          [agent.id]:
            synced?.mcp_servers?.find((item) => item.id === server.id)?.identity_id ?? null,
        }))
        await identityLists.reload(server.id)
        await onChanged()
        setError('保存后的 MCP 分配数据不一致，已刷新最新状态，请重新确认后再操作')
        return
      }
      setOverrides((prev) => ({ ...prev, [agent.id]: result }))
      clearPending(agent.id)
      setNotice(`已解除「${agent.name}」对「${server.name}」的分配`)
      await identityLists.reload(server.id)
      await onChanged()
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        const fresh = await syncFreshAgent(agent.id)
        const current = fresh
          ? fresh.mcp_servers?.find((item) => item.id === server.id)?.identity_id ?? null
          : null
        setPending((prev) => ({ ...prev, [agent.id]: current }))
        await identityLists.reload(server.id)
        await onChanged()
        setError(`${describe(e)} · 分配已被修改，已刷新，请重新确认后再操作（未自动重试）`)
      } else {
        setError(describe(e))
      }
    } finally {
      endBusy()
    }
  }

  const confirmRelease = async () => {
    if (!releaseTarget || releasing) return
    const { identity, binding } = releaseTarget
    setReleasing(true)
    setError(null)
    setNotice(null)
    try {
      await api.releaseMcpIdentityBinding(
        server.id,
        identity.id,
        binding.profile_id,
        identity.version,
        binding.mcp_revision,
      )
      setNotice(`已解除已删除智能体「${binding.name}」对身份「${identity.name}」的历史占用`)
      setReleaseTarget(null)
      await identityLists.reload(server.id)
      await onChanged()
    } catch (e) {
      setReleaseTarget(null)
      await identityLists.reload(server.id)
      await onChanged()
      if (e instanceof ApiError && (e.status === 409 || e.status === 404)) {
        setError(`${describe(e)} · 已刷新身份与占用，请重新确认后再解除（未自动重试）`)
      } else {
        setError(describe(e))
      }
    } finally {
      setReleasing(false)
    }
  }

  const deletedBindings = identities.flatMap((identity) =>
    identity.bindings
      .filter((binding) => binding.deleted)
      .map((binding) => ({ identity, binding })),
  )

  return (
    <div className="stack" style={{ gap: 10 }}>
      {error && <div className="banner err">{error}</div>}
      {notice && <div className="banner ok">{notice}</div>}
      {isIdentity ? (
        <>
          <p className="dim small">
            独立身份服务按身份分配：先选智能体与身份，再提交。保存会读取该智能体的完整分配，
            只改动当前服务这一条，保留其它服务、顺序与身份。
          </p>
          {!server.enabled && (
            <div className="banner warn">
              这个服务已停用：不能新增分配或改绑；已分配的仍可解除。
            </div>
          )}
          {identitiesLoading && (
            <span className="field-help">正在读取「{server.name}」的身份列表…</span>
          )}
          {identitiesError && (
            <div className="banner err">
              身份列表读取失败：{identitiesError}{' '}
              <button
                type="button"
                className="btn sm"
                onClick={() => void identityLists.reload(server.id)}
                disabled={identitiesLoading || busy !== null}
              >
                重试
              </button>
            </div>
          )}
          {identitiesLoaded && !identitiesLoading && !identitiesError && identities.length === 0 && (
            <span className="field-help">
              这个服务还没有独立身份：请先到服务详情添加身份并录入凭据，再来分配。
            </span>
          )}
        </>
      ) : (
        <p className="dim small">
          勾选即生效：分配后这些智能体下一次运行就会连上这个 MCP 服务器。
          保存会保留该智能体其它的 MCP 分配与顺序。
        </p>
      )}
      {server.type_id && (
        <div className="banner info">
          这个服务器来自 {server.type_name ?? server.type_id} 的内核配置，只能分配给该内核的智能体。
        </div>
      )}

      {candidates.length === 0 ? (
        <p className="dim small">还没有可以分配的智能体。</p>
      ) : isIdentity ? (
        <div className="stack" style={{ gap: 8 }}>
          {candidates.map((agent) => {
            const brief = briefFor(agent)
            const assigned = isAssigned(agent)
            const currentId = brief?.identity_id ?? null
            const pendingEntry = pending[agent.id]
            const selectedValue =
              pendingEntry !== undefined ? pendingEntry ?? '' : currentId ?? ''
            const currentIdentity = currentId
              ? identities.find((identity) => identity.id === currentId) ?? null
              : null
            const chosenIdentity = selectedValue
              ? identities.find((identity) => identity.id === selectedValue) ?? null
              : null
            const compatible = agent.mcp_identity_support === 'supported'
            const supportReason =
              agent.mcp_identity_reason ||
              (agent.mcp_identity_support === 'unsupported'
                ? '当前内核不支持独立身份'
                : '当前内核尚未验证支持独立身份')
            const chosenReason =
              chosenIdentity && compatible
                ? identityChoiceReason(chosenIdentity, {
                    server,
                    agentId: agent.id,
                    agentIdentitySupport: agent.mcp_identity_support,
                    agentIdentityReason: agent.mcp_identity_reason,
                    allowExisting: chosenIdentity.id === currentId,
                  })
                : null
            const existingWarning =
              assigned && currentIdentity ? existingIdentityWarning(currentIdentity) : null
            const currentState = currentIdentity?.state ?? brief?.identity_state ?? null
            const currentName =
              currentIdentity?.name ?? brief?.identity_name ?? currentId ?? '未知身份'
            const listReady = identitiesLoaded && !identitiesLoading && !identitiesError
            const canSubmit =
              compatible &&
              listReady &&
              Boolean(selectedValue) &&
              Boolean(chosenIdentity) &&
              !chosenReason
            const canRebind = assigned && Boolean(currentId) && selectedValue !== currentId && canSubmit
            const canAssign = !assigned && canSubmit
            return (
              <div className="mcp-assign-row" key={agent.id}>
                <div className="mcp-assign-row-head">
                  <AgentAvatar
                    avatar={agent.avatar}
                    avatarPreset={agent.avatar_preset}
                    avatarFile={agent.avatar_file}
                    agentId={agent.id}
                    size={18}
                    className="agent-avatar-inline"
                  />
                  <span className="mcp-assign-row-name">{agent.name}</span>
                  <span className="pill mono-sm">{agent.type_name ?? agent.type_id}</span>
                  {assigned ? (
                    <span className="pill ok">已分配 · {currentName}</span>
                  ) : (
                    <span className="pill">未分配</span>
                  )}
                  {assigned && currentState && currentState !== 'ready' && (
                    <span className={`pill ${identityStatePill(currentState)}`}>
                      {identityStateLabel(currentState)}
                    </span>
                  )}
                  {busy === agent.id && <span className="pill">处理中…</span>}
                </div>
                <span className="dim small">{agent.tagline || '（无备注）'}</span>
                {!compatible && (
                  <span className="field-help">这个内核不能用独立身份：{supportReason}</span>
                )}
                <div className="mcp-assign-row-controls">
                  <label className="field-label" htmlFor={`mcp-assign-identity-${agent.id}`}>
                    身份
                  </label>
                  <select
                    id={`mcp-assign-identity-${agent.id}`}
                    className="select"
                    value={selectedValue}
                    disabled={
                      busy !== null ||
                      !compatible ||
                      identitiesLoading ||
                      Boolean(identitiesError)
                    }
                    onChange={(event) =>
                      setPending((prev) => ({
                        ...prev,
                        [agent.id]: event.target.value || null,
                      }))
                    }
                  >
                    <option value="">请选择身份</option>
                    {identities.map((identity) => {
                      const reason = identityChoiceReason(identity, {
                        server,
                        agentId: agent.id,
                        agentIdentitySupport: agent.mcp_identity_support,
                        agentIdentityReason: agent.mcp_identity_reason,
                        allowExisting: identity.id === currentId,
                      })
                      const optionDisabled = Boolean(reason) && identity.id !== selectedValue
                      return (
                        <option key={identity.id} value={identity.id} disabled={optionDisabled}>
                          {identityOptionLabel(identity, { agentId: agent.id, server })}
                          {reason ? `（${reason}）` : ''}
                        </option>
                      )
                    })}
                    {selectedValue &&
                      !identities.some((identity) => identity.id === selectedValue) && (
                        <option value={selectedValue}>
                          {brief?.identity_name ?? '当前选中的身份'}
                          {brief?.identity_state
                            ? ` · ${identityStateLabel(brief.identity_state)}`
                            : ''}
                          （未在当前身份列表中找到）
                        </option>
                      )}
                  </select>
                  {assigned && currentId ? (
                    <>
                      <button
                        type="button"
                        className="btn sm primary"
                        disabled={busy !== null || !canRebind}
                        onClick={() => void submitIdentity(agent, selectedValue)}
                      >
                        {busy === agent.id ? '处理中…' : '改绑'}
                      </button>
                      <button
                        type="button"
                        className="btn sm"
                        disabled={busy !== null}
                        onClick={() => void unassignIdentity(agent)}
                      >
                        解除分配
                      </button>
                    </>
                  ) : (
                    <>
                      <button
                        type="button"
                        className="btn sm primary"
                        disabled={busy !== null || !canAssign}
                        onClick={() => void submitIdentity(agent, selectedValue)}
                      >
                        {busy === agent.id ? '处理中…' : '分配'}
                      </button>
                      {assigned && (
                        <button
                          type="button"
                          className="btn sm"
                          disabled={busy !== null}
                          onClick={() => void unassignIdentity(agent)}
                        >
                          解除分配
                        </button>
                      )}
                    </>
                  )}
                </div>
                {assigned && currentId && selectedValue === currentId && (
                  <span className="field-help">当前身份已绑定；选择其它身份后点「改绑」。</span>
                )}
                {chosenReason && <span className="mcp-bind-issue err">{chosenReason}</span>}
                {existingWarning && (
                  <span className="mcp-bind-issue warn">{existingWarning}</span>
                )}
              </div>
            )
          })}
        </div>
      ) : (
        <div className="skill-picker">
          {candidates.map((agent) => {
            const assigned = isAssigned(agent)
            return (
              <label key={agent.id} className="skill-option">
                <input
                  type="checkbox"
                  checked={assigned}
                  disabled={busy !== null}
                  onChange={() => void toggleShared(agent)}
                />
                <span className="skill-option-body">
                  <span className="skill-option-name">
                    <AgentAvatar
                      avatar={agent.avatar}
                      avatarPreset={agent.avatar_preset}
                      avatarFile={agent.avatar_file}
                      agentId={agent.id}
                      size={16}
                      className="agent-avatar-inline"
                    />{' '}
                    {agent.name}
                    <span className="pill mono-sm">{agent.type_name ?? agent.type_id}</span>
                    {busy === agent.id && <span className="pill">处理中…</span>}
                  </span>
                  <span className="dim small">{agent.tagline || '（无备注）'}</span>
                </span>
              </label>
            )
          })}
        </div>
      )}

      {isIdentity && deletedBindings.length > 0 && (
        <div className="mcp-bind-history">
          <span className="field-help">
            历史占用（已删除的智能体仍占用这些身份，必须显式解除后才能重新分配或删除身份）：
          </span>
          {deletedBindings.map(({ identity, binding }) => (
            <div
              className="row wrap"
              key={`${identity.id}:${binding.profile_id}`}
              style={{ gap: 6, alignItems: 'center' }}
            >
              <span className="pill">
                {binding.name}（已删除） · 身份「{identity.name}」
              </span>
              <button
                type="button"
                className="btn sm"
                disabled={busy !== null || releasing}
                onClick={() => {
                  setError(null)
                  setNotice(null)
                  setReleaseTarget({ identity, binding })
                }}
              >
                解除历史占用
              </button>
            </div>
          ))}
          {releaseTarget && (
            <div className="banner warn" role="alert">
              <div>
                确认解除已删除智能体「{releaseTarget.binding.name}」对身份「
                {releaseTarget.identity.name}」的历史占用？只解除这一条占用，不影响其他绑定。
              </div>
              <div className="row wrap" style={{ gap: 6 }}>
                <button
                  type="button"
                  className="btn sm danger"
                  disabled={releasing}
                  onClick={() => void confirmRelease()}
                >
                  {releasing ? '处理中…' : '确认解除'}
                </button>
                <button
                  type="button"
                  className="btn sm ghost"
                  disabled={releasing}
                  onClick={() => setReleaseTarget(null)}
                >
                  取消
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      {others > 0 && (
        <span className="field-help">另有 {others} 个智能体的内核与它不匹配，无法分配。</span>
      )}
    </div>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
