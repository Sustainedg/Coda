import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { FormEvent, KeyboardEvent } from 'react'
import { api, ApiError } from '../lib/api'
import { formatListTime } from '../lib/datetime'
import {
  bindingPolicyLabel,
  credentialStatusLabel,
  credentialStatusPill,
  identityStateLabel,
  identityStatePill,
  isCredentialExpired,
  localDateTimeToIso,
  projectAccessLabel,
  projectVisibilityLabel,
} from '../lib/mcp'
import type {
  McpCredentialList,
  McpIdentity,
  McpIdentityCredential,
  McpIdentityBinding,
  McpIdentityProject,
  McpServer,
} from '../lib/types'
import { KeyIcon, RefreshIcon } from './Icons'

/** 确认动作：影响面说明先展示，用户确认后才提交。 */
type ConfirmAction =
  | { kind: 'disable' }
  | { kind: 'delete' }
  | { kind: 'activate'; credentialId: string }
  | { kind: 'retire'; credentialId: string }
  | { kind: 'release'; binding: McpIdentityBinding }

/**
 * MCP 独立身份管理面板（桌面端与移动端共用）。
 *
 * 只调用 T09 的身份 / 凭据接口：
 * * 读模型（列表 / 凭据）与含 token 的单次写请求分开；
 * * 秘密（令牌）只存在于本次输入框里，提交、失败、关闭、切换、成功都会立即清空，
 *   不写 localStorage、不拼接 URL、不打日志、不回填掩码；
 * * 所有写操作带身份版本；409 只刷新最新状态并要求重新确认，绝不自动重放；
 * * 切换身份 / 关闭页面后的旧响应按请求序号丢弃，不渲染到新服务 / 新身份上。
 */
export function McpIdentityPanel({
  server,
  onRefreshServer,
  agentsSignature,
}: {
  server: McpServer
  /** 端点 / 服务信息可能已在别处更新：通知外层重读详情（例如换址后的 409 刷新） */
  onRefreshServer?: () => void | Promise<void>
  /** 占用该服务的智能体变化标记：分配变化后据此重读身份与占用摘要 */
  agentsSignature?: string
}) {
  const [identities, setIdentities] = useState<McpIdentity[]>([])
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [listLoading, setListLoading] = useState(true)
  const [listError, setListError] = useState<string | null>(null)
  const [credentials, setCredentials] = useState<McpCredentialList | null>(null)
  const [credLoading, setCredLoading] = useState(false)
  const [credError, setCredError] = useState<string | null>(null)
  const [projects, setProjects] = useState<McpIdentityProject[] | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [confirming, setConfirming] = useState<ConfirmAction | null>(null)

  // 新建身份（首枚凭据）表单
  const [adding, setAdding] = useState(false)
  const [newName, setNewName] = useState('')
  const [newLabel, setNewLabel] = useState('')
  const [newToken, setNewToken] = useState('')
  const [newExpires, setNewExpires] = useState('')
  const [addError, setAddError] = useState<string | null>(null)

  // 改名表单
  const [renaming, setRenaming] = useState(false)
  const [renameValue, setRenameValue] = useState('')
  const [renameError, setRenameError] = useState<string | null>(null)

  // 补录凭据（待用）表单
  const [addingCred, setAddingCred] = useState(false)
  const [credLabel, setCredLabel] = useState('')
  const [credToken, setCredToken] = useState('')
  const [credExpires, setCredExpires] = useState('')
  const [credFormError, setCredFormError] = useState<string | null>(null)

  const listSeq = useRef(0)
  const credSeq = useRef(0)
  const selectedIdRef = useRef<string | null>(null)
  const busyRef = useRef<string | null>(null)
  const addButtonRef = useRef<HTMLButtonElement | null>(null)
  const addCredButtonRef = useRef<HTMLButtonElement | null>(null)
  const renameButtonRef = useRef<HTMLButtonElement | null>(null)
  const endpointKeyRef = useRef(`${server.id}:${server.endpoint_revision}`)

  const selectedIdentity = useMemo(
    () => identities.find((item) => item.id === selectedId) ?? null,
    [identities, selectedId],
  )
  const supportsVerification = Boolean(server.supports_verification)
  const serviceConfigured = Boolean((server.url ?? '').trim())
  const canAddIdentity = serviceConfigured && server.enabled
  const credentialItems = credentials?.items ?? []

  /** 选中的身份切换时同步更新 ref，避免旧响应按旧选中值回写。 */
  const applySelected = useCallback((id: string | null) => {
    if (selectedIdRef.current === id) return
    selectedIdRef.current = id
    setSelectedId(id)
    // 切换身份后先清掉上一个身份的凭据 / 验证摘要 / 确认框，等新请求回来再渲染。
    setCredentials(null)
    setCredLoading(false)
    setCredError(null)
    setProjects(null)
    setConfirming(null)
  }, [])

  const resetAddIdentity = () => {
    setAdding(false)
    setNewName('')
    setNewLabel('')
    setNewToken('')
    setNewExpires('')
    setAddError(null)
  }

  const resetAddCredential = () => {
    setAddingCred(false)
    setCredLabel('')
    setCredToken('')
    setCredExpires('')
    setCredFormError(null)
  }

  const resetRename = () => {
    setRenaming(false)
    setRenameValue('')
    setRenameError(null)
  }

  // 端点版本变化（换址 / 重读服务信息）时重置全部含密表单，旧页面录入的令牌立即作废。
  useEffect(() => {
    const key = `${server.id}:${server.endpoint_revision}`
    if (endpointKeyRef.current === key) return
    endpointKeyRef.current = key
    resetAddIdentity()
    resetAddCredential()
    resetRename()
    setConfirming(null)
    setProjects(null)
    setError(null)
    setNotice('服务器地址已变更，未提交的凭据已清空，请确认新地址后重新填写')
  }, [server.id, server.endpoint_revision])

  const loadIdentities = useCallback(
    async (preferId?: string | null): Promise<McpIdentity[]> => {
      const seq = ++listSeq.current
      setListLoading(true)
      setListError(null)
      try {
        const items = await api.listMcpIdentities(server.id)
        if (seq !== listSeq.current) return []
        setIdentities(items)
        const previous = selectedIdRef.current
        const wanted = preferId !== undefined ? preferId : previous
        const chosen =
          wanted && items.some((item) => item.id === wanted)
            ? wanted
            : items.length
              ? items[0].id
              : null
        applySelected(chosen)
        return items
      } catch (e) {
        if (seq === listSeq.current) setListError(describe(e))
        return []
      } finally {
        if (seq === listSeq.current) setListLoading(false)
      }
    },
    [applySelected, server.id],
  )

  const reloadCredentials = useCallback(
    async (identityId: string): Promise<void> => {
      const seq = ++credSeq.current
      setCredLoading(true)
      setCredError(null)
      try {
        const data = await api.listMcpCredentials(server.id, identityId)
        if (seq !== credSeq.current) return
        setCredentials(data)
      } catch (e) {
        if (seq !== credSeq.current) return
        setCredError(describe(e))
      } finally {
        if (seq === credSeq.current) setCredLoading(false)
      }
    },
    [server.id],
  )

  const refreshAll = useCallback(
    async (preferId?: string | null): Promise<string | null> => {
      await loadIdentities(preferId)
      const chosen = selectedIdRef.current
      if (chosen) await reloadCredentials(chosen)
      else {
        credSeq.current += 1
        setCredentials(null)
        setCredLoading(false)
        setCredError(null)
      }
      return chosen
    },
    [loadIdentities, reloadCredentials],
  )

  // 服务信息（地址 / 启用 / 端点版本 / 是否可核验）变化时重读身份；卸载时作废在途请求。
  useEffect(() => {
    void loadIdentities()
  }, [
    loadIdentities,
    server.url,
    server.enabled,
    server.endpoint_revision,
    server.supports_verification,
    agentsSignature,
    // 详情在分配 / 换址后会被重新读取成新对象：占用与绑定影响要一起刷新。
    server,
  ])

  useEffect(() => {
    return () => {
      listSeq.current += 1
      credSeq.current += 1
    }
  }, [])

  // 选中的身份变化时读取凭据；切换 / 卸载后旧响应按序号丢弃。
  useEffect(() => {
    if (!selectedId) {
      credSeq.current += 1
      setCredentials(null)
      setCredLoading(false)
      setCredError(null)
      return
    }
    void reloadCredentials(selectedId)
    return () => {
      credSeq.current += 1
    }
  }, [reloadCredentials, selectedId, server.endpoint_revision])

  // 无论从哪条路径换了选中身份，都清空未提交的秘密与旧身份的临时状态。
  useEffect(() => {
    resetAddIdentity()
    resetAddCredential()
    resetRename()
  }, [selectedId])

  const beginBusy = (key: string): boolean => {
    if (busyRef.current) return false
    busyRef.current = key
    setBusy(key)
    return true
  }

  const endBusy = () => {
    busyRef.current = null
    setBusy(null)
  }

  const handleEscape = (event: KeyboardEvent<HTMLElement>, onCancel: () => void) => {
    if (event.key !== 'Escape') return
    // 本地表单先吞掉 Esc：不让它冒泡到外层 Modal / MobileSheet 关闭整个详情。
    event.stopPropagation()
    if (busyRef.current) return
    onCancel()
  }

  /** 切换身份：清空秘密输入与未提交表单，作废旧身份的在途响应。 */
  const selectIdentity = (id: string) => {
    if (id === selectedIdRef.current) return
    credSeq.current += 1
    resetAddIdentity()
    resetAddCredential()
    resetRename()
    setConfirming(null)
    setProjects(null)
    setCredentials(null)
    setCredLoading(false)
    setCredError(null)
    setError(null)
    setNotice(null)
    applySelected(id)
  }

  const openAddIdentity = () => {
    resetAddIdentity()
    setError(null)
    setNotice(null)
    setAdding(true)
  }

  const closeAddIdentity = () => {
    resetAddIdentity()
    window.setTimeout(() => addButtonRef.current?.focus(), 0)
  }

  const closeAddCredential = () => {
    resetAddCredential()
    window.setTimeout(() => addCredButtonRef.current?.focus(), 0)
  }

  const closeRename = () => {
    resetRename()
    window.setTimeout(() => renameButtonRef.current?.focus(), 0)
  }

  const submitCreateIdentity = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (busyRef.current) return
    // 秘密只提交一次：任何一次提交尝试后都立即清空输入框；失败 / 校验失败也不回填。
    const token = newToken
    setNewToken('')
    if (!serviceConfigured) {
      return setAddError('请先给这个 MCP 服务保存服务器地址，再添加身份')
    }
    if (!server.enabled) {
      return setAddError('这个 MCP 服务已停用，请先启用再添加身份')
    }
    const name = newName.trim()
    const label = newLabel.trim()
    if (!name) return setAddError('请填写身份名称')
    if (name.length > 120) return setAddError('身份名称最多 120 个字符')
    if (!label) return setAddError('请填写凭据标签')
    if (label.length > 80) return setAddError('凭据标签最多 80 个字符')
    if (!newToken.trim()) return setAddError('请填写令牌')
    const expiryText = newExpires.trim()
    const expiresAt = expiryText ? localDateTimeToIso(newExpires) : null
    if (expiryText && !expiresAt) return setAddError('过期时间格式不正确')
    if (expiresAt && new Date(expiresAt).getTime() <= Date.now()) {
      return setAddError('过期时间必须晚于当前时间')
    }
    if (!beginBusy('create-identity')) return
    setAddError(null)
    setError(null)
    setNotice(null)
    try {
      const created = await api.createMcpIdentity(server.id, {
        expected_endpoint_revision: server.endpoint_revision,
        name,
        label,
        token,
        expires_at: expiresAt,
      })
      resetAddIdentity()
      setNotice(`已添加身份「${created.name}」`)
      setProjects(null)
      await refreshAll(created.id)
      window.setTimeout(() => addButtonRef.current?.focus(), 0)
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        await onRefreshServer?.()
        await refreshAll()
        setAddError(`${describe(e)} · 已刷新最新状态，请重新填写令牌后再提交`)
      } else {
        setAddError(describe(e))
      }
    } finally {
      endBusy()
    }
  }

  const submitRename = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!selectedIdentity || busyRef.current) return
    const value = renameValue.trim()
    if (!value) return setRenameError('请填写身份名称')
    if (value.length > 120) return setRenameError('身份名称最多 120 个字符')
    if (value === selectedIdentity.name) {
      closeRename()
      return
    }
    if (!beginBusy('rename-identity')) return
    setRenameError(null)
    setError(null)
    setNotice(null)
    try {
      await api.updateMcpIdentity(server.id, selectedIdentity.id, {
        version: selectedIdentity.version,
        name: value,
      })
      resetRename()
      setNotice('已更新身份名称')
      await refreshAll(selectedIdentity.id)
      window.setTimeout(() => renameButtonRef.current?.focus(), 0)
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        await refreshAll(selectedIdentity.id)
        setRenameError(`${describe(e)} · 已刷新最新状态，请确认后重新提交`)
      } else {
        setRenameError(describe(e))
      }
    } finally {
      endBusy()
    }
  }

  const enableIdentity = async () => {
    if (!selectedIdentity || busyRef.current) return
    if (!beginBusy('enable-identity')) return
    setError(null)
    setNotice(null)
    try {
      await api.updateMcpIdentity(server.id, selectedIdentity.id, {
        version: selectedIdentity.version,
        enabled: true,
      })
      setNotice('已启用身份')
      await refreshAll(selectedIdentity.id)
    } catch (e) {
      await handleActionError(e, selectedIdentity.id)
    } finally {
      endBusy()
    }
  }

  const confirmDisableIdentity = async () => {
    if (!selectedIdentity || busyRef.current) return
    if (!beginBusy('disable-identity')) return
    setError(null)
    setNotice(null)
    try {
      await api.updateMcpIdentity(server.id, selectedIdentity.id, {
        version: selectedIdentity.version,
        enabled: false,
      })
      setConfirming(null)
      setProjects(null)
      setNotice('已停用身份')
      await refreshAll(selectedIdentity.id)
    } catch (e) {
      await handleActionError(e, selectedIdentity.id)
    } finally {
      endBusy()
    }
  }

  const confirmDeleteIdentity = async () => {
    if (!selectedIdentity || busyRef.current) return
    if (selectedIdentity.bindings.length > 0) {
      setError('这个身份仍被智能体占用，请先到智能体页解除分配后再删除')
      return
    }
    if (!beginBusy('delete-identity')) return
    setError(null)
    setNotice(null)
    const name = selectedIdentity.name
    try {
      await api.deleteMcpIdentity(server.id, selectedIdentity.id, selectedIdentity.version)
      setConfirming(null)
      setProjects(null)
      setNotice(`已删除身份「${name}」`)
      await refreshAll()
    } catch (e) {
      await handleActionError(e, selectedIdentity.id)
    } finally {
      endBusy()
    }
  }

  /** 只允许解除「已删除智能体」的历史占用；活跃智能体一律走完整分配接口。 */
  const confirmReleaseBinding = async (binding: McpIdentityBinding) => {
    if (!selectedIdentity || busyRef.current) return
    if (!binding.deleted) {
      setError('这个智能体还在使用中，请到智能体页解除分配')
      return
    }
    if (!beginBusy('release-binding')) return
    setError(null)
    setNotice(null)
    try {
      await api.releaseMcpIdentityBinding(
        server.id,
        selectedIdentity.id,
        binding.profile_id,
        selectedIdentity.version,
        binding.mcp_revision,
      )
      setConfirming(null)
      setNotice(`已解除已删除智能体「${binding.name}」对身份「${selectedIdentity.name}」的历史占用`)
      await refreshAll(selectedIdentity.id)
      await onRefreshServer?.()
    } catch (e) {
      await handleActionError(e, selectedIdentity.id)
    } finally {
      endBusy()
    }
  }

  const openAddCredential = () => {
    if (!selectedIdentity) return
    resetAddCredential()
    setError(null)
    setNotice(null)
    setAddingCred(true)
  }

  const submitAddCredential = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!selectedIdentity || busyRef.current) return
    // 秘密只提交一次：任何一次提交尝试后都立即清空输入框；失败 / 校验失败也不回填。
    const token = credToken
    setCredToken('')
    if (!supportsVerification) return
    if (!server.enabled) return setCredFormError('这个 MCP 服务已停用，请先启用再补录凭据')
    if (!selectedIdentity.enabled) return setCredFormError('这个身份已停用，请先启用再补录凭据')
    const label = credLabel.trim()
    if (!label) return setCredFormError('请填写凭据标签')
    if (label.length > 80) return setCredFormError('凭据标签最多 80 个字符')
    if (!credToken.trim()) return setCredFormError('请填写令牌')
    const expiryText = credExpires.trim()
    const expiresAt = expiryText ? localDateTimeToIso(credExpires) : null
    if (expiryText && !expiresAt) return setCredFormError('过期时间格式不正确')
    if (expiresAt && new Date(expiresAt).getTime() <= Date.now()) {
      return setCredFormError('过期时间必须晚于当前时间')
    }
    if (!beginBusy('add-credential')) return
    setCredFormError(null)
    setError(null)
    setNotice(null)
    const identityId = selectedIdentity.id
    const version = selectedIdentity.version
    try {
      await api.addMcpCredential(server.id, identityId, {
        version,
        label,
        token,
        expires_at: expiresAt,
      })
      resetAddCredential()
      setProjects(null)
      setNotice(`已补录凭据「${label}」，当前为待用；需要显式设为当前凭据`)
      await refreshAll(identityId)
      window.setTimeout(() => addCredButtonRef.current?.focus(), 0)
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        await onRefreshServer?.()
        await refreshAll(identityId)
        setCredFormError(`${describe(e)} · 已刷新最新状态，请重新填写令牌后再提交`)
      } else {
        setCredFormError(describe(e))
      }
    } finally {
      endBusy()
    }
  }

  const confirmActivateCredential = async (credentialId: string) => {
    if (!selectedIdentity || busyRef.current) return
    if (!beginBusy(`activate-${credentialId}`)) return
    setError(null)
    setNotice(null)
    try {
      await api.activateMcpCredential(
        server.id,
        selectedIdentity.id,
        credentialId,
        selectedIdentity.version,
      )
      setConfirming(null)
      setProjects(null)
      setNotice('已切换当前凭据')
      await refreshAll(selectedIdentity.id)
    } catch (e) {
      await handleActionError(e, selectedIdentity.id)
    } finally {
      endBusy()
    }
  }

  const confirmRetireCredential = async (credentialId: string) => {
    if (!selectedIdentity || busyRef.current) return
    const active = credentialItems.find((item) => item.id === credentialId)?.status === 'active'
    if (!beginBusy(`retire-${credentialId}`)) return
    setError(null)
    setNotice(null)
    try {
      await api.retireMcpCredential(
        server.id,
        selectedIdentity.id,
        credentialId,
        selectedIdentity.version,
      )
      setConfirming(null)
      setProjects(null)
      setNotice(active ? '已停用当前凭据，身份进入「待换钥」' : '已停用凭据')
      await refreshAll(selectedIdentity.id)
    } catch (e) {
      await handleActionError(e, selectedIdentity.id)
    } finally {
      endBusy()
    }
  }

  const verifyIdentity = async () => {
    if (!selectedIdentity || busyRef.current) return
    if (!beginBusy('verify-identity')) return
    setError(null)
    setNotice(null)
    try {
      const result = await api.verifyMcpIdentity(
        server.id,
        selectedIdentity.id,
        selectedIdentity.version,
      )
      setProjects(result.projects)
      setNotice('验证成功，已更新验证时间')
      await refreshAll(selectedIdentity.id)
    } catch (e) {
      const message = describe(e)
      if (e instanceof ApiError && (e.status === 409 || e.status === 404)) {
        setProjects(null)
        await refreshAll(selectedIdentity.id)
        setError(`${message} · 已刷新最新状态，请核对后重试`)
      } else {
        setError(message)
      }
    } finally {
      endBusy()
    }
  }

  /** 普通动作失败：409 / 404 刷新最新状态并要求重新确认，不自动重放。 */
  const handleActionError = async (e: unknown, identityId: string | null) => {
    const message = describe(e)
    if (e instanceof ApiError && (e.status === 409 || e.status === 404)) {
      setConfirming(null)
      if (identityId) await refreshAll(identityId)
      else await refreshAll()
      setError(`${message} · 已刷新最新状态，请重新确认后再操作`)
    } else {
      setError(message)
    }
  }

  const canAddCredential = Boolean(
    supportsVerification &&
      selectedIdentity &&
      server.enabled &&
      selectedIdentity.enabled &&
      selectedIdentity.state !== 'endpoint_changed' &&
      selectedIdentity.state !== 'unverified',
  )
  const canVerify = Boolean(
    canAddCredential &&
      selectedIdentity?.active_credential &&
      !isCredentialExpired(selectedIdentity.active_credential),
  )

  const canActivateCredential = (credential: McpIdentityCredential): boolean =>
    Boolean(
      supportsVerification &&
        canAddCredential &&
        credential.status === 'standby' &&
        credential.retired_at === null &&
        !isCredentialExpired(credential),
    )

  const serviceStateText = !serviceConfigured
    ? '待配置地址'
    : server.enabled
      ? '服务已配置'
      : '服务已停用'

  const describingConfirm = (): { title: string; body: string; label: string } | null => {
    if (!confirming || !selectedIdentity) return null
    if (confirming.kind === 'disable') {
      return {
        title: `确认停用身份「${selectedIdentity.name}」？`,
        body: '停用后这个身份下的凭据不会被自动删除，但占用它的智能体无法继续使用；需要时可再启用。',
        label: '确认停用身份',
      }
    }
    if (confirming.kind === 'delete') {
      return {
        title: `确认删除身份「${selectedIdentity.name}」？`,
        body: '删除会清空该身份的凭据密文并退役凭据；没有智能体占用时才能删除。',
        label: '确认删除身份',
      }
    }
    if (confirming.kind === 'release') {
      return {
        title: `确认解除已删除智能体「${confirming.binding.name}」的历史占用？`,
        body: '只解除这条已删除智能体对该身份的占用，不影响其他绑定；需要重新分配才能恢复。',
        label: '确认解除历史占用',
      }
    }
    const credential = credentialItems.find((item) => item.id === confirming.credentialId)
    if (confirming.kind === 'activate') {
      return {
        title: `确认把「${credential?.label ?? '这枚凭据'}」设为当前凭据？`,
        body: '切换后原当前凭据会转为待用；占用这个身份的智能体将改用新的当前凭据。',
        label: '确认设为当前',
      }
    }
    return {
      title:
        credential?.status === 'active'
          ? `确认停用当前凭据「${credential.label}」？`
          : `确认停用凭据「${credential?.label ?? '这枚凭据'}」？`,
      body:
        credential?.status === 'active'
          ? '停用当前凭据后，这个身份将没有可用凭据（状态变为「待换钥」），占用它的智能体会失败。'
          : '停用待用凭据不会改变当前凭据。',
      label: credential?.status === 'active' ? '确认停用当前凭据' : '确认停用凭据',
    }
  }

  const confirmView = describingConfirm()

  return (
    <section className="mcp-section mcp-identity-section" aria-label="独立身份管理">
      <div className="mcp-section-head">
        <KeyIcon size={14} />
        <span className="mcp-section-title">独立身份</span>
        <span className="spacer" style={{ flex: 1 }} />
        <button
          ref={addButtonRef}
          type="button"
          className="btn sm primary"
          onClick={openAddIdentity}
          disabled={!canAddIdentity || busy !== null}
        >
          添加身份
        </button>
        <button
          type="button"
          className="btn sm ghost"
          onClick={() => void refreshAll()}
          disabled={busy !== null || listLoading}
          aria-label="刷新身份列表"
        >
          <RefreshIcon size={12} /> 刷新
        </button>
      </div>

      <div className="mcp-identity-service">
        <div className="row wrap" style={{ gap: 6 }}>
          <span className={`pill ${serviceConfigured ? (server.enabled ? 'ok' : 'warn') : 'warn'}`}>
            {serviceStateText}
          </span>
          {!supportsVerification && <span className="pill warn">外部身份未核实</span>}
          <span className="pill">绑定策略：{bindingPolicyLabel(server.binding_policy)}</span>
          <span className="field-help">端点版本 v{server.endpoint_revision}</span>
        </div>
        {!serviceConfigured && (
          <p className="field-help">
            这个服务还没有配置服务器地址：请先点上方「编辑」保存地址，再添加身份。
          </p>
        )}
        {serviceConfigured && !server.enabled && (
          <p className="field-help">
            这个服务已停用：请先启用服务，再添加身份或处理凭据。
          </p>
        )}
        {serviceConfigured && server.enabled && !supportsVerification && (
          <p className="field-help">
            当前服务没有外部主体核验：每个身份只接受首次录入的一枚凭据，界面显示「外部身份未核实」；
            需要换钥时请新建身份并改绑，不提供补录、重验与激活。
          </p>
        )}
      </div>

      {error && <div className="banner err">{error}</div>}
      {notice && <div className="banner ok">{notice}</div>}

      {adding && (
        <form
          className="mcp-identity-form"
          onSubmit={(event) => void submitCreateIdentity(event)}
          onKeyDown={(event) => handleEscape(event, closeAddIdentity)}
        >
          <div className="mcp-identity-form-head row wrap" style={{ gap: 8 }}>
            <strong>添加身份并录入首枚凭据</strong>
            <span className="field-help">
              令牌只用于这一次提交，不会回显、不会保存到浏览器，也不会写进日志。
            </span>
          </div>
          <div className="form-grid">
            <div className="field">
              <label className="field-label" htmlFor="mcp-identity-new-name">
                身份名称
              </label>
              <input
                id="mcp-identity-new-name"
                className="input"
                value={newName}
                autoFocus
                placeholder="例如 研究助手"
                disabled={busy !== null}
                onChange={(event) => setNewName(event.target.value)}
              />
            </div>
            <div className="field">
              <label className="field-label" htmlFor="mcp-identity-new-label">
                凭据标签
              </label>
              <input
                id="mcp-identity-new-label"
                className="input"
                value={newLabel}
                placeholder="例如 首枚测试凭据"
                disabled={busy !== null}
                onChange={(event) => setNewLabel(event.target.value)}
              />
            </div>
            <div className="field span-2">
              <label className="field-label" htmlFor="mcp-identity-new-token">
                令牌
              </label>
              <input
                id="mcp-identity-new-token"
                className="input mono"
                type="password"
                value={newToken}
                autoComplete="off"
                spellCheck={false}
                placeholder="粘贴原始令牌（只提交一次，不回显）"
                disabled={busy !== null}
                onChange={(event) => setNewToken(event.target.value)}
              />
            </div>
            <div className="field">
              <label className="field-label" htmlFor="mcp-identity-new-expires">
                过期时间（可选）
              </label>
              <input
                id="mcp-identity-new-expires"
                className="input"
                type="datetime-local"
                value={newExpires}
                disabled={busy !== null}
                onChange={(event) => setNewExpires(event.target.value)}
                onInvalid={() => {
                  // 浏览器原生校验会拦住提交、不触发 onSubmit：这里同样清空秘密。
                  setNewToken('')
                  setAddError('过期时间格式不正确：请填写完整日期或留空（令牌已清空，请重新填写）')
                }}
              />
              <span className="field-help">留空表示不过期；按本机时区选择，提交时换算成带时区的时刻。</span>
            </div>
          </div>
          {addError && <div className="banner err">{addError}</div>}
          <div className="row wrap" style={{ gap: 8 }}>
            <button type="submit" className="btn sm primary" disabled={busy !== null}>
              {busy === 'create-identity' ? '提交中…' : '创建身份'}
            </button>
            <button
              type="button"
              className="btn sm ghost"
              onClick={closeAddIdentity}
              disabled={busy !== null}
            >
              取消
            </button>
          </div>
        </form>
      )}

      <div className="mcp-identity-layout">
        <div className="mcp-identity-list" role="group" aria-label="身份列表">
          {listError && (
            <div className="banner err">
              {listError}{' '}
              <button
                type="button"
                className="btn sm"
                onClick={() => void refreshAll()}
                disabled={busy !== null || listLoading}
              >
                重试
              </button>
            </div>
          )}
          {listLoading && identities.length === 0 ? (
            <span className="field-help">正在读取身份列表…</span>
          ) : identities.length === 0 && !listError ? (
            <span className="field-help">
              还没有独立身份。{canAddIdentity ? '点上方「添加身份」录入首枚凭据后，才能分配给智能体。' : '请先配置并启用服务。'}
            </span>
          ) : (
            identities.map((identity) => (
              <button
                type="button"
                key={identity.id}
                className={`mcp-identity-item${identity.id === selectedId ? ' active' : ''}`}
                aria-pressed={identity.id === selectedId}
                onClick={() => selectIdentity(identity.id)}
                disabled={busy !== null}
              >
                <span className="mcp-identity-item-head">
                  <span className="mcp-identity-item-name">{identity.name}</span>
                  <span className={`pill ${identityStatePill(identity.state)}`}>
                    {identityStateLabel(identity.state)}
                  </span>
                </span>
                <span className="mcp-identity-item-meta">
                  {identity.active_credential
                    ? `当前凭据 ${identity.active_credential.label} · ${identity.active_credential.mask}`
                    : '当前凭据：待换钥'}
                </span>
                <span className="mcp-identity-item-meta">
                  {identity.bindings.length > 0
                    ? `被 ${identity.bindings.length} 个智能体占用`
                    : '未被占用'}
                  {!identity.enabled ? ' · 身份已停用' : ''}
                </span>
              </button>
            ))
          )}
        </div>

        <div className="mcp-identity-detail">
          {!selectedIdentity ? (
            <span className="field-help">
              {identities.length === 0
                ? '创建身份后，这里会显示凭据、绑定影响与验证信息。'
                : '从左侧（移动端为上方）选择一个身份查看详情。'}
            </span>
          ) : (
            <>
              <div className="mcp-identity-detail-head">
                <div className="mcp-identity-detail-main">
                  <div className="mcp-identity-detail-name">{selectedIdentity.name}</div>
                  <div className="row wrap mcp-identity-detail-meta">
                    <span className={`pill ${identityStatePill(selectedIdentity.state)}`}>
                      {identityStateLabel(selectedIdentity.state)}
                    </span>
                    {!selectedIdentity.enabled && <span className="pill">已停用</span>}
                    <span className="field-help">版本 v{selectedIdentity.version}</span>
                    <span className="field-help">
                      验证时间：
                      {selectedIdentity.verified_at
                        ? formatListTime(selectedIdentity.verified_at)
                        : '尚未验证'}
                    </span>
                  </div>
                </div>
                <div className="row wrap mcp-identity-detail-actions" style={{ gap: 6 }}>
                  {!renaming && (
                    <button
                      ref={renameButtonRef}
                      type="button"
                      className="btn sm"
                      onClick={() => {
                        setRenameValue(selectedIdentity.name)
                        setRenameError(null)
                        setRenaming(true)
                      }}
                      disabled={busy !== null}
                    >
                      改名
                    </button>
                  )}
                  {selectedIdentity.enabled ? (
                    <button
                      type="button"
                      className="btn sm"
                      onClick={() => {
                        setError(null)
                        setConfirming({ kind: 'disable' })
                      }}
                      disabled={busy !== null}
                    >
                      停用身份
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="btn sm"
                      onClick={() => void enableIdentity()}
                      disabled={busy !== null}
                    >
                      启用身份
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn sm danger"
                    onClick={() => {
                      setError(null)
                      setConfirming({ kind: 'delete' })
                    }}
                    disabled={busy !== null}
                  >
                    删除身份
                  </button>
                </div>
              </div>

              {!supportsVerification && (
                <div className="banner warn">
                  外部身份未核实：这个服务没有外部主体核验，只接受首次录入的一枚凭据；补录、重验与激活入口已隐藏，需要换钥时请新建身份并改绑。
                </div>
              )}

              {renaming && (
                <form
                  className="mcp-identity-form"
                  onSubmit={(event) => void submitRename(event)}
                  onKeyDown={(event) => handleEscape(event, closeRename)}
                >
                  <div className="field">
                    <label className="field-label" htmlFor="mcp-identity-rename">
                      身份名称
                    </label>
                    <input
                      id="mcp-identity-rename"
                      className="input"
                      value={renameValue}
                      autoFocus
                      disabled={busy !== null}
                      onChange={(event) => setRenameValue(event.target.value)}
                    />
                  </div>
                  {renameError && <div className="banner err">{renameError}</div>}
                  <div className="row wrap" style={{ gap: 8 }}>
                    <button type="submit" className="btn sm primary" disabled={busy !== null}>
                      {busy === 'rename-identity' ? '保存中…' : '保存名称'}
                    </button>
                    <button
                      type="button"
                      className="btn sm ghost"
                      onClick={closeRename}
                      disabled={busy !== null}
                    >
                      取消
                    </button>
                  </div>
                </form>
              )}

              {confirming && confirmView && (
                <div className="mcp-identity-confirm" role="alert">
                  <strong>{confirmView.title}</strong>
                  <div>{confirmView.body}</div>
                  <div className="mcp-bind-impact">
                    <span className="field-help">受影响的本人智能体：</span>
                    {selectedIdentity.bindings.length > 0 ? (
                      <div className="row wrap" style={{ gap: 6 }}>
                        {selectedIdentity.bindings.map((binding) => (
                          <span className="pill" key={binding.profile_id}>
                            {binding.name}
                            {binding.deleted ? '（已删除）' : ''}
                          </span>
                        ))}
                      </div>
                    ) : (
                      <span className="field-help">暂无（没有本人智能体占用这个身份）</span>
                    )}
                  </div>
                  <div className="field-help">
                    平台只会停止本地使用或删除本地配置；远端服务上的令牌不会自动撤销，请自行到对应服务撤销或停用。
                  </div>
                  {confirming.kind === 'delete' && selectedIdentity.bindings.length > 0 && (
                    <div className="banner warn">
                      仍有智能体占用这个身份：请先到智能体页解除分配（或删除占用它的智能体），或解除已删除智能体的历史占用后再删除身份。
                    </div>
                  )}
                  <div className="row wrap" style={{ gap: 8 }}>
                    <button
                      type="button"
                      className="btn sm danger"
                      onClick={() => {
                        if (!confirming) return
                        if (confirming.kind === 'disable') void confirmDisableIdentity()
                        else if (confirming.kind === 'delete') void confirmDeleteIdentity()
                        else if (confirming.kind === 'activate') {
                          void confirmActivateCredential(confirming.credentialId)
                        } else if (confirming.kind === 'release') {
                          void confirmReleaseBinding(confirming.binding)
                        } else void confirmRetireCredential(confirming.credentialId)
                      }}
                      disabled={
                        busy !== null ||
                        (confirming.kind === 'delete' && selectedIdentity.bindings.length > 0)
                      }
                    >
                      {busy !== null ? '处理中…' : confirmView.label}
                    </button>
                    <button
                      type="button"
                      className="btn sm ghost"
                      onClick={() => setConfirming(null)}
                      disabled={busy !== null}
                    >
                      取消
                    </button>
                  </div>
                </div>
              )}

              <div className="mcp-identity-subsection">
                <div className="mcp-section-title">绑定影响</div>
                {selectedIdentity.bindings.length > 0 ? (
                  <>
                    <div className="row wrap" style={{ gap: 6 }}>
                      {selectedIdentity.bindings.map((binding) => (
                        <span
                          key={binding.profile_id}
                          className="row"
                          style={{ gap: 4, alignItems: 'center' }}
                        >
                          <span className="pill">
                            {binding.name}
                            {binding.deleted ? '（已删除）' : ''}
                          </span>
                          {binding.deleted && (
                            <button
                              type="button"
                              className="btn sm ghost"
                              disabled={busy !== null}
                              onClick={() => {
                                setError(null)
                                setNotice(null)
                                setConfirming({ kind: 'release', binding })
                              }}
                            >
                              解除历史占用
                            </button>
                          )}
                        </span>
                      ))}
                    </div>
                    <span className="field-help">
                      以上本人智能体绑定了这个身份；标「已删除」的是历史占用，仍需先解除才能删除身份。
                      活跃智能体的解绑请到智能体页或服务分配面板操作。
                    </span>
                  </>
                ) : (
                  <span className="field-help">没有本人智能体占用这个身份。</span>
                )}
              </div>

              <div className="mcp-identity-subsection">
                <div className="row wrap" style={{ gap: 8 }}>
                  <span className="mcp-section-title">凭据</span>
                  <span className="field-help">
                    {credLoading
                      ? '正在读取凭据…'
                      : credentials
                        ? `共 ${credentialItems.length} 枚 · 版本 v${credentials.version}`
                        : ''}
                  </span>
                  <span className="spacer" style={{ flex: 1 }} />
                  {supportsVerification && !addingCred && (
                    <button
                      ref={addCredButtonRef}
                      type="button"
                      className="btn sm"
                      onClick={openAddCredential}
                      disabled={!canAddCredential || busy !== null || credLoading}
                    >
                      补录凭据
                    </button>
                  )}
                </div>

                {!supportsVerification && (
                  <span className="field-help">
                    外部身份未核实：不提供补录、重验与激活；当前凭据仍可停用，或新建身份并改绑。
                  </span>
                )}

                {supportsVerification && addingCred && (
                  <form
                    className="mcp-identity-form"
                    onSubmit={(event) => void submitAddCredential(event)}
                    onKeyDown={(event) => handleEscape(event, closeAddCredential)}
                  >
                    <div className="mcp-identity-form-head row wrap" style={{ gap: 8 }}>
                      <strong>补录凭据</strong>
                      <span className="field-help">
                        补录后为「待用」，需要再显式设为当前；令牌只提交一次，失败 / 关闭 / 成功都会清空。
                      </span>
                    </div>
                    <div className="form-grid">
                      <div className="field">
                        <label className="field-label" htmlFor="mcp-credential-label">
                          凭据标签
                        </label>
                        <input
                          id="mcp-credential-label"
                          className="input"
                          value={credLabel}
                          autoFocus
                          disabled={busy !== null}
                          onChange={(event) => setCredLabel(event.target.value)}
                        />
                      </div>
                      <div className="field">
                        <label className="field-label" htmlFor="mcp-credential-token">
                          令牌
                        </label>
                        <input
                          id="mcp-credential-token"
                          className="input mono"
                          type="password"
                          value={credToken}
                          autoComplete="off"
                          spellCheck={false}
                          placeholder="粘贴原始令牌（只提交一次，不回显）"
                          disabled={busy !== null}
                          onChange={(event) => setCredToken(event.target.value)}
                        />
                      </div>
                      <div className="field">
                        <label className="field-label" htmlFor="mcp-credential-expires">
                          过期时间（可选）
                        </label>
                        <input
                          id="mcp-credential-expires"
                          className="input"
                          type="datetime-local"
                          value={credExpires}
                          disabled={busy !== null}
                          onChange={(event) => setCredExpires(event.target.value)}
                          onInvalid={() => {
                            // 浏览器原生校验会拦住提交、不触发 onSubmit：这里同样清空秘密。
                            setCredToken('')
                            setCredFormError('过期时间格式不正确：请填写完整日期或留空（令牌已清空，请重新填写）')
                          }}
                        />
                      </div>
                    </div>
                    {credFormError && <div className="banner err">{credFormError}</div>}
                    <div className="row wrap" style={{ gap: 8 }}>
                      <button type="submit" className="btn sm primary" disabled={busy !== null}>
                        {busy === 'add-credential' ? '提交中…' : '补录凭据'}
                      </button>
                      <button
                        type="button"
                        className="btn sm ghost"
                        onClick={closeAddCredential}
                        disabled={busy !== null}
                      >
                        取消
                      </button>
                    </div>
                  </form>
                )}

                {credError && (
                  <div className="banner err">
                    {credError}{' '}
                    <button
                      type="button"
                      className="btn sm"
                      onClick={() => selectedIdentity && void reloadCredentials(selectedIdentity.id)}
                      disabled={busy !== null || credLoading}
                    >
                      重试
                    </button>
                  </div>
                )}

                {credLoading && !credentials ? (
                  <span className="field-help">正在读取凭据…</span>
                ) : credentials && credentialItems.length === 0 ? (
                  <span className="field-help">这个身份还没有凭据记录。</span>
                ) : (
                  credentialItems.map((credential) => {
                    const expired = isCredentialExpired(credential)
                    return (
                      <div
                        className={`mcp-credential-row${credential.status === 'retired' ? ' retired' : ''}`}
                        key={credential.id}
                      >
                        <div className="mcp-credential-head">
                          <span className="mcp-credential-label">{credential.label}</span>
                          <span className={`pill ${credentialStatusPill(credential.status)}`}>
                            {credentialStatusLabel(credential.status)}
                          </span>
                          {expired && credential.status !== 'retired' && (
                            <span className="pill err">已过期</span>
                          )}
                        </div>
                        <div className="mcp-credential-meta">
                          <span>
                            掩码：<span className="mcp-masked">{credential.mask}</span>
                          </span>
                          <span>
                            有效期：
                            {credential.expires_at
                              ? `${formatListTime(credential.expires_at)}${expired ? '（已过期）' : ''}`
                              : '未设置'}
                          </span>
                          <span>
                            验证时间：
                            {credential.verified_at
                              ? formatListTime(credential.verified_at)
                              : '未验证'}
                          </span>
                          <span>录入时间：{formatListTime(credential.created_at)}</span>
                          {credential.retired_at && (
                            <span>停用时间：{formatListTime(credential.retired_at)}</span>
                          )}
                        </div>
                        {(credential.status !== 'retired' ||
                          canActivateCredential(credential)) && (
                          <div className="row wrap mcp-credential-actions" style={{ gap: 6 }}>
                            {canActivateCredential(credential) && (
                              <button
                                type="button"
                                className="btn sm"
                                onClick={() => {
                                  setError(null)
                                  setConfirming({ kind: 'activate', credentialId: credential.id })
                                }}
                                disabled={busy !== null}
                              >
                                设为当前
                              </button>
                            )}
                            {credential.status !== 'retired' && (
                              <button
                                type="button"
                                className="btn sm"
                                onClick={() => {
                                  setError(null)
                                  setConfirming({ kind: 'retire', credentialId: credential.id })
                                }}
                                disabled={busy !== null}
                              >
                                {credential.status === 'active' ? '停用当前凭据' : '停用凭据'}
                              </button>
                            )}
                          </div>
                        )}
                      </div>
                    )
                  })
                )}

                {supportsVerification && (
                  <div className="mcp-identity-verify">
                    <div className="row wrap" style={{ gap: 8 }}>
                      <button
                        type="button"
                        className="btn sm"
                        onClick={() => void verifyIdentity()}
                        disabled={!canVerify || busy !== null}
                      >
                        {busy === 'verify-identity' ? '验证中…' : '重新验证'}
                      </button>
                      <span className="field-help">
                        {canVerify
                          ? '重新核对当前凭据是否仍属于同一外部主体，成功会更新验证时间与项目摘要。'
                          : '需要有效的当前凭据、已启用且地址未变更的服务才能重验。'}
                      </span>
                    </div>
                    {projects !== null ? (
                      <div className="mcp-project-result">
                        <div className="row wrap" style={{ gap: 6 }}>
                          <span className="pill">上次验证</span>
                          <span className="field-help">
                            只读展示上次显式验证读到的项目权限，不代表实际工具调用已通过。
                          </span>
                        </div>
                        {projects.length > 0 ? (
                          projects.map((project) => (
                            <div className="mcp-project-row" key={project.id}>
                              <span className="mcp-row-label">项目</span>
                              <span className="mcp-row-value">
                                {project.name}{' '}
                                <span className="mono-sm">{project.id}</span> ·{' '}
                                {projectVisibilityLabel(project.visibility)} ·{' '}
                                {projectAccessLabel(project.access)}
                              </span>
                            </div>
                          ))
                        ) : (
                          <span className="field-help">上次验证没有返回项目摘要。</span>
                        )}
                      </div>
                    ) : (
                      <span className="field-help">
                        项目权限只在显式重验后于本次会话只读展示，不落库。
                      </span>
                    )}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      </div>
    </section>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
