import { useEffect, useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api, ApiError } from '../lib/api'
import { copyText } from '../lib/clipboard'
import { desktopLan } from '../lib/desktop'
import {
  buildMcpClientConfig,
  extractProxyScriptPath,
  isLoopbackEndpoint,
  normalizeMcpEndpoint,
} from '../lib/mcpClientConfig'
import { useAuth } from './AuthGate'
import type {
  AgentProfile,
  CollabTeam,
  DesktopLanInfo,
  McpAccessTokenRow,
  McpScopeMeta,
  McpTokenCreateResult,
} from '../lib/types'

/**
 * 外部 MCP：把 Coda 作为标准 MCP Server 暴露给 Cursor / Claude Code 等客户端。
 *
 * - 令牌明文只在签发时显示一次；列表永远只有掩码。
 * - 作用域按最小权限勾选；可选智能体 / 协作组白名单与并发上限。
 * - 签发后一键复制 Claude Code / Cursor / stdio 代理三种客户端配置。
 */
export function ExternalMcpPanel() {
  const { user } = useAuth()
  const navigate = useNavigate()
  const currentOwnerId = user && user.id !== '__system__' ? user.id : null
  const [tokens, setTokens] = useState<McpAccessTokenRow[]>([])
  const [scopesMeta, setScopesMeta] = useState<McpScopeMeta[]>([])
  const [endpoint, setEndpoint] = useState('')
  const [serverEnabled, setServerEnabled] = useState(true)
  const [desktopLocal, setDesktopLocal] = useState(false)
  const [desktopLanEnabled, setDesktopLanEnabled] = useState(false)
  const [desktopLanMcpEnabled, setDesktopLanMcpEnabled] = useState(true)
  const [lanMcpAccessible, setLanMcpAccessible] = useState(false)
  const [lanEndpoints, setLanEndpoints] = useState<string[]>([])
  const [agents, setAgents] = useState<AgentProfile[]>([])
  const [teams, setTeams] = useState<CollabTeam[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const [formOpen, setFormOpen] = useState(false)
  const [editingId, setEditingId] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [selectedScopes, setSelectedScopes] = useState<string[]>(['agents'])
  const [selectedAgents, setSelectedAgents] = useState<string[]>([])
  const [selectedTeams, setSelectedTeams] = useState<string[]>([])
  const [maxConcurrent, setMaxConcurrent] = useState('3')
  const [expiresDays, setExpiresDays] = useState('')
  const [saving, setSaving] = useState(false)

  const [newToken, setNewToken] = useState<McpTokenCreateResult | null>(null)
  const [configEndpoint, setConfigEndpoint] = useState('')
  const [configTab, setConfigTab] = useState<'claude' | 'cursor' | 'stdio'>('claude')
  const [copied, setCopied] = useState('')

  const scopeLabel = useMemo(() => {
    const map: Record<string, string> = {}
    for (const item of scopesMeta) map[item.id] = item.label
    return map
  }, [scopesMeta])
  const agentName = useMemo(() => {
    const map: Record<string, string> = {}
    for (const item of agents) map[item.id] = item.name
    return map
  }, [agents])
  const teamName = useMemo(() => {
    const map: Record<string, string> = {}
    for (const item of teams) map[item.id] = item.name
    return map
  }, [teams])
  const editingRow = editingId ? tokens.find((item) => item.id === editingId) : undefined
  const targetOwnerId = editingId ? (editingRow?.owner_id ?? null) : currentOwnerId
  // 管理员可管理他人令牌，但白名单只能选「令牌归属用户」的资产；鉴权关闭时 targetOwnerId 为空，
  // 此时不按归属过滤（与后端 owner_id 为空时跳过归属校验一致）。
  const selectableAgents = useMemo(
    () =>
      targetOwnerId
        ? agents.filter((item) => (item.owner_id ?? null) === targetOwnerId)
        : agents,
    [agents, targetOwnerId],
  )
  const selectableTeams = useMemo(
    () =>
      targetOwnerId
        ? teams.filter((item) => (item.owner_id ?? null) === targetOwnerId)
        : teams,
    [teams, targetOwnerId],
  )

  const reload = async () => {
    setLoading(true)
    try {
      const lanBridge = desktopLan()
      const [tokenData, agentList, teamList, lanInfo] = await Promise.all([
        api.listMcpTokens(),
        api.listAgents().catch(() => [] as AgentProfile[]),
        api.listCollabTeams().catch(() => [] as CollabTeam[]),
        lanBridge ? lanBridge.get().catch(() => null) : Promise.resolve(null),
      ])
      setTokens(tokenData.tokens)
      setScopesMeta(tokenData.available_scopes)
      setEndpoint(tokenData.endpoint_url)
      setServerEnabled(tokenData.server_enabled)
      setDesktopLocal(tokenData.desktop_local ?? false)
      setDesktopLanEnabled(tokenData.desktop_lan_enabled ?? false)
      setDesktopLanMcpEnabled(tokenData.desktop_lan_mcp_enabled ?? true)
      setLanMcpAccessible(tokenData.lan_mcp_accessible ?? false)
      const nextLanEndpoints: string[] = []
      if (lanInfo && 'enabled' in lanInfo && lanInfo.enabled) {
        const info = lanInfo as DesktopLanInfo
        if (Array.isArray(info.addresses)) {
          for (const address of info.addresses) {
            const trimmed = address.replace(/\/+$/, '')
            if (trimmed) nextLanEndpoints.push(`${trimmed}/api/mcp`)
          }
        }
      }
      setLanEndpoints(Array.from(new Set(nextLanEndpoints)))
      setAgents(agentList)
      setTeams(teamList)
      setError(null)
    } catch (e) {
      setError(describe(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void reload()
  }, [])

  const openCreate = () => {
    setEditingId(null)
    setName('')
    const defaults = scopesMeta.filter((item) => item.default).map((item) => item.id)
    setSelectedScopes(defaults.length > 0 ? defaults : ['agents'])
    setSelectedAgents([])
    setSelectedTeams([])
    setMaxConcurrent('3')
    setExpiresDays('')
    setFormOpen(true)
  }

  const openEdit = (row: McpAccessTokenRow) => {
    setEditingId(row.id)
    setName(row.name)
    setSelectedScopes([...row.scopes])
    setSelectedAgents([...(row.allowed_agent_ids ?? [])])
    setSelectedTeams([...(row.allowed_team_ids ?? [])])
    setMaxConcurrent(String(row.max_concurrent_runs))
    setExpiresDays('')
    setFormOpen(true)
  }

  const toggle = (list: string[], value: string, setter: (next: string[]) => void) => {
    setter(list.includes(value) ? list.filter((item) => item !== value) : [...list, value])
  }

  const submitForm = async () => {
    if (selectedScopes.length === 0) {
      setError('至少勾选一个作用域')
      return
    }
    const concurrency = Number(maxConcurrent)
    if (!Number.isFinite(concurrency) || concurrency < 1) {
      setError('并发上限必须是大于等于 1 的整数')
      return
    }
    setSaving(true)
    try {
      if (editingId) {
        await api.updateMcpToken(editingId, {
          name: name.trim() || '外部 MCP',
          scopes: selectedScopes,
          allowed_agent_ids: selectedAgents.length > 0 ? selectedAgents : null,
          allowed_team_ids: selectedTeams.length > 0 ? selectedTeams : null,
          max_concurrent_runs: Math.floor(concurrency),
        })
      } else {
        const days = expiresDays.trim() ? Number(expiresDays) : null
        const result = await api.createMcpToken({
          name: name.trim() || '外部 MCP',
          scopes: selectedScopes,
          allowed_agent_ids: selectedAgents.length > 0 ? selectedAgents : null,
          allowed_team_ids: selectedTeams.length > 0 ? selectedTeams : null,
          max_concurrent_runs: Math.floor(concurrency),
          expires_in_days: days && Number.isFinite(days) ? Math.floor(days) : null,
        })
        setNewToken(result)
        setConfigEndpoint(
          lanMcpAccessible && lanEndpoints.length > 0 ? lanEndpoints[0] : result.endpoint_url,
        )
        setConfigTab('claude')
        setCopied('')
      }
      setFormOpen(false)
      setEditingId(null)
      setError(null)
      await reload()
    } catch (e) {
      setError(describe(e))
    } finally {
      setSaving(false)
    }
  }

  const toggleEnabled = async (row: McpAccessTokenRow) => {
    try {
      await api.updateMcpToken(row.id, { enabled: !row.enabled })
      await reload()
    } catch (e) {
      setError(describe(e))
    }
  }

  const revoke = async (row: McpAccessTokenRow) => {
    if (!confirm(`吊销令牌「${row.name || row.key_mask}」？吊销后立即失效且无法恢复。`)) return
    try {
      await api.revokeMcpToken(row.id)
      await reload()
    } catch (e) {
      setError(describe(e))
    }
  }

  const remove = async (row: McpAccessTokenRow) => {
    if (!confirm(`删除令牌记录「${row.name || row.key_mask}」？`)) return
    try {
      await api.deleteMcpToken(row.id)
      await reload()
    } catch (e) {
      setError(describe(e))
    }
  }

  const copy = async (key: string, text: string) => {
    const ok = await copyText(text)
    setCopied(ok ? key : '')
    if (ok) window.setTimeout(() => setCopied(''), 1600)
  }

  const endpointCandidates = useMemo(() => {
    if (!newToken) return []
    const list = [...lanEndpoints, newToken.endpoint_url].filter((item) => Boolean(item))
    return Array.from(new Set(list))
  }, [lanEndpoints, newToken])

  const effectiveConfigEndpoint = useMemo(
    () => normalizeMcpEndpoint(configEndpoint, newToken?.endpoint_url ?? endpoint),
    [configEndpoint, newToken, endpoint],
  )

  const proxyScriptPath = useMemo(
    () => (newToken ? extractProxyScriptPath(newToken.client_config.stdio_proxy) : null),
    [newToken],
  )

  const configText = useMemo(() => {
    if (!newToken) return ''
    const config = buildMcpClientConfig(
      effectiveConfigEndpoint,
      newToken.token,
      proxyScriptPath,
    )
    if (configTab === 'claude') return config.claude_code
    if (configTab === 'cursor') return config.mcp_json
    return config.stdio_proxy
  }, [newToken, effectiveConfigEndpoint, proxyScriptPath, configTab])

  const desktopLanOff = desktopLocal && !desktopLanEnabled
  const lanMcpDisabledByEnv =
    desktopLocal && desktopLanEnabled && desktopLanMcpEnabled === false
  const desktopLanReady = desktopLocal && desktopLanEnabled && lanMcpAccessible

  return (
    <section className="stack">
      <div className="row" style={{ gap: 10 }}>
        <h2 className="card-section-title" style={{ margin: 0 }}>
          外部 MCP
        </h2>
        <div className="spacer" style={{ flex: 1 }} />
        <button className="btn sm" onClick={() => void reload()} disabled={loading}>
          {loading ? <span className="spin">◌</span> : '↻'} 刷新
        </button>
        <button className="btn sm primary" onClick={openCreate}>
          + 新建令牌
        </button>
      </div>

      {error && <div className="banner err">{error}</div>}
      {!serverEnabled && (
        <div className="banner warn">对外 MCP Server 当前已关闭（/api/mcp 会返回 404），可在环境变量中开启。</div>
      )}

      {desktopLanOff && (
        <div className="banner warn stack" style={{ gap: 8 }}>
          <span>
            当前桌面端仅允许本机（127.0.0.1）访问外部 MCP，局域网与外部设备无法连接。
            如需对外开放，请先开启「允许局域网访问」（重启生效）。
          </span>
          <div>
            <button
              type="button"
              className="btn sm"
              onClick={() => navigate('/settings?tab=devices')}
            >
              前往开启局域网访问
            </button>
          </div>
        </div>
      )}

      {lanMcpDisabledByEnv && (
        <div className="banner warn">
          局域网访问已开启，但当前环境变量 CODA_DESKTOP_LAN_MCP_ENABLED=false 禁止了局域网访问
          /api/mcp，外部设备会收到 403，仅本机可用。
        </div>
      )}

      {desktopLanReady && (
        <div className="banner info stack" style={{ gap: 8 }}>
          <div>
            外部客户端通过 <code className="mono-sm">Streamable HTTP</code> 调用以下端点，请求头带
            <code className="mono-sm"> Authorization: Bearer cmcp_…</code>。
            令牌只存 sha256 哈希，明文只在签发时显示一次；对话 / 运行日志严格按令牌归属校验。
          </div>
          <div className="row wrap" style={{ gap: 8, alignItems: 'center' }}>
            <span className="dim small">本机端点</span>
            <code className="mono-sm">{endpoint || '/api/mcp'}</code>
          </div>
          <div className="stack" style={{ gap: 6 }}>
            <span className="dim small">局域网端点</span>
            {lanEndpoints.length === 0 ? (
              <span className="dim small">未检测到可用局域网网卡地址，请检查网络连接</span>
            ) : (
              <div className="row wrap" style={{ gap: 8 }}>
                {lanEndpoints.map((item) => (
                  <button
                    key={item}
                    type="button"
                    className="btn sm"
                    onClick={() => void copy(`lan:${item}`, item)}
                  >
                    {copied === `lan:${item}` ? '已复制 ✓' : item}
                  </button>
                ))}
              </div>
            )}
          </div>
          <div className="dim small">
            首次对外开放时，请确保系统防火墙放行专用网络端口；管理接口 /api/mcp-tokens 仍仅限本机访问。
          </div>
        </div>
      )}

      {!desktopLocal && (
        <div className="banner info stack" style={{ gap: 8 }}>
          <div>
            外部客户端通过 <code className="mono-sm">Streamable HTTP</code> 调用
            <code className="mono-sm"> {endpoint || '/api/mcp'}</code>，请求头带
            <code className="mono-sm"> Authorization: Bearer cmcp_…</code>。
            令牌只存 sha256 哈希，明文只在签发时显示一次；对话 / 运行日志严格按令牌归属校验。
          </div>
          {isLoopbackEndpoint(endpoint) && (
            <div className="dim small">
              当前页面通过本机地址访问；跨机器调用请将下方配置中的地址替换为服务器局域网 IP / 域名（或设置环境变量
              CODA_PUBLIC_BASE_URL），并确认服务以 --host 0.0.0.0 启动。
            </div>
          )}
        </div>
      )}

      {desktopLocal && desktopLanEnabled && !lanMcpDisabledByEnv && !desktopLanReady && (
        <div className="banner info stack" style={{ gap: 8 }}>
          <div>
            外部客户端通过 <code className="mono-sm">Streamable HTTP</code> 调用
            <code className="mono-sm"> {endpoint || '/api/mcp'}</code>，请求头带
            <code className="mono-sm"> Authorization: Bearer cmcp_…</code>。
            令牌只存 sha256 哈希，明文只在签发时显示一次；对话 / 运行日志严格按令牌归属校验。
          </div>
        </div>
      )}

      {newToken && (
        <article className="card stack">
          <div className="row" style={{ gap: 8 }}>
            <strong>新令牌已生成（只显示这一次）</strong>
            <div className="spacer" style={{ flex: 1 }} />
            <button className="btn sm ghost" onClick={() => setNewToken(null)}>
              关闭
            </button>
          </div>
          <div className="row" style={{ gap: 8, flexWrap: 'wrap' }}>
            <code className="mono" style={{ wordBreak: 'break-all' }}>{newToken.token}</code>
            <button className="btn sm" onClick={() => void copy('token', newToken.token)}>
              {copied === 'token' ? '已复制' : '复制令牌'}
            </button>
          </div>
          <div className="field">
            <label className="field-label">目标端点地址</label>
            {endpointCandidates.length > 1 && (
              <div className="row wrap" style={{ gap: 6 }}>
                {endpointCandidates.map((candidate) => {
                  const label = lanEndpoints.includes(candidate)
                    ? '局域网'
                    : isLoopbackEndpoint(candidate)
                      ? '本机'
                      : '默认'
                  const active = effectiveConfigEndpoint === candidate
                  return (
                    <button
                      key={candidate}
                      type="button"
                      className={`btn sm${active ? ' primary' : ''}`}
                      onClick={() => setConfigEndpoint(candidate)}
                    >
                      {label} · {candidate}
                    </button>
                  )
                })}
              </div>
            )}
            <input
              className="input mono-sm"
              value={configEndpoint}
              onChange={(e) => setConfigEndpoint(e.target.value)}
              placeholder="例如 http://192.168.1.10:8010/api/mcp 或 https://coda.example.com/api/mcp"
            />
          </div>
          <div className="row" style={{ gap: 8 }}>
            <button
              className={`btn sm${configTab === 'claude' ? ' primary' : ''}`}
              onClick={() => setConfigTab('claude')}
            >
              Claude Code CLI
            </button>
            <button
              className={`btn sm${configTab === 'cursor' ? ' primary' : ''}`}
              onClick={() => setConfigTab('cursor')}
            >
              Cursor / 通用 mcp.json
            </button>
            <button
              className={`btn sm${configTab === 'stdio' ? ' primary' : ''}`}
              onClick={() => setConfigTab('stdio')}
            >
              纯 stdio 客户端代理
            </button>
            <div className="spacer" style={{ flex: 1 }} />
            <button className="btn sm" onClick={() => void copy('config', configText)}>
              {copied === 'config' ? '已复制' : '复制配置'}
            </button>
          </div>
          {configTab === 'stdio' && !isLoopbackEndpoint(effectiveConfigEndpoint) && (
            <div className="dim small">
              纯 stdio 代理依赖本机 Python 脚本路径；跨机器调用推荐直接使用上方的 Claude Code CLI 或
              Cursor / 通用 mcp.json（Streamable HTTP）。
            </div>
          )}
          <pre className="code-block" style={{ margin: 0, whiteSpace: 'pre-wrap', wordBreak: 'break-all' }}>
            {configText}
          </pre>
          <div className="dim small">{newToken.key_warning}</div>
        </article>
      )}

      {formOpen && (
        <article className="card stack">
          <div className="card-title">{editingId ? '编辑外部 MCP 令牌' : '新建外部 MCP 令牌'}</div>
          <div className="field">
            <label className="field-label">名称</label>
            <input
              className="input"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="例如 本地 Cursor / 公司 Claude Code"
            />
          </div>
          <div className="field">
            <label className="field-label">作用域（按最小权限勾选）</label>
            <div className="row" style={{ gap: 12, flexWrap: 'wrap' }}>
              {scopesMeta.map((scope) => (
                <label key={scope.id} style={{ display: 'flex', alignItems: 'center', gap: 6 }} title={scope.description}>
                  <input
                    type="checkbox"
                    checked={selectedScopes.includes(scope.id)}
                    onChange={() => toggle(selectedScopes, scope.id, setSelectedScopes)}
                  />
                  <span>{scope.label}</span>
                </label>
              ))}
            </div>
          </div>
          <div className="field">
            <label className="field-label">智能体白名单（不勾选 = 全部可见智能体）</label>
            <div className="row" style={{ gap: 12, flexWrap: 'wrap' }}>
              {selectableAgents.length === 0 && <span className="dim small">还没有可选的智能体</span>}
              {selectableAgents.map((agent) => (
                <label key={agent.id} style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                  <input
                    type="checkbox"
                    checked={selectedAgents.includes(agent.id)}
                    onChange={() => toggle(selectedAgents, agent.id, setSelectedAgents)}
                  />
                  <span>{agent.name}</span>
                </label>
              ))}
            </div>
          </div>
          <div className="field">
            <label className="field-label">协作组白名单（不勾选 = 全部协作组）</label>
            <div className="row" style={{ gap: 12, flexWrap: 'wrap' }}>
              {selectableTeams.length === 0 && <span className="dim small">还没有可选的协作组</span>}
              {selectableTeams.map((team) => (
                <label key={team.id} style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                  <input
                    type="checkbox"
                    checked={selectedTeams.includes(team.id)}
                    onChange={() => toggle(selectedTeams, team.id, setSelectedTeams)}
                  />
                  <span>{team.name}</span>
                </label>
              ))}
            </div>
          </div>
          <div className="row" style={{ gap: 10, flexWrap: 'wrap' }}>
            <div className="field" style={{ minWidth: 150 }}>
              <label className="field-label">单令牌并发运行上限</label>
              <input
                className="input"
                type="number"
                min={1}
                max={50}
                value={maxConcurrent}
                onChange={(e) => setMaxConcurrent(e.target.value)}
              />
            </div>
            {!editingId && (
              <div className="field" style={{ minWidth: 150 }}>
                <label className="field-label">有效期（天，留空 = 永久）</label>
                <input
                  className="input"
                  type="number"
                  min={1}
                  max={3650}
                  value={expiresDays}
                  onChange={(e) => setExpiresDays(e.target.value)}
                  placeholder="永久"
                />
              </div>
            )}
          </div>
          <div className="row" style={{ gap: 8 }}>
            <button className="btn sm primary" onClick={() => void submitForm()} disabled={saving}>
              {saving ? '保存中…' : editingId ? '保存修改' : '签发令牌'}
            </button>
            <button className="btn sm ghost" onClick={() => setFormOpen(false)} disabled={saving}>
              取消
            </button>
          </div>
        </article>
      )}

      <article className="card stack">
        <div className="card-title">已签发的令牌</div>
        {tokens.length === 0 ? (
          <p className="dim small">还没有对外 MCP 令牌。点击右上角「新建令牌」签发第一枚。</p>
        ) : (
          <div className="audit-table-wrap">
            <table className="audit-table">
              <thead>
                <tr>
                  <th>名称</th>
                  <th>令牌</th>
                  <th>作用域</th>
                  <th>白名单</th>
                  <th>并发</th>
                  <th>最近使用</th>
                  <th>状态</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {tokens.map((row) => {
                  const revoked = Boolean(row.revoked_at)
                  const status = revoked ? '已吊销' : row.expired ? '已过期' : row.enabled ? '启用' : '停用'
                  return (
                    <tr key={row.id}>
                      <td>{row.name || '—'}</td>
                      <td><code className="mono-sm">{row.key_mask}</code></td>
                      <td>{row.scopes.map((scope) => scopeLabel[scope] || scope).join('、')}</td>
                      <td>
                        {[
                          row.allowed_agent_ids && row.allowed_agent_ids.length > 0
                            ? `智能体：${row.allowed_agent_ids.map((id) => agentName[id] || id).join('、')}`
                            : '',
                          row.allowed_team_ids && row.allowed_team_ids.length > 0
                            ? `协作组：${row.allowed_team_ids.map((id) => teamName[id] || id).join('、')}`
                            : '',
                        ].filter(Boolean).join('；') || '全部'}
                      </td>
                      <td>{row.max_concurrent_runs}</td>
                      <td>{fmtTime(row.last_used_at)}</td>
                      <td>
                        <span className={`pill${revoked || row.expired ? ' err' : row.enabled ? ' ok' : ' warn'}`}>
                          {status}
                        </span>
                      </td>
                      <td>
                        <div className="row" style={{ gap: 6, flexWrap: 'wrap' }}>
                          {!revoked && (
                            <button className="btn sm ghost" onClick={() => void toggleEnabled(row)}>
                              {row.enabled ? '停用' : '启用'}
                            </button>
                          )}
                          {!revoked && (
                            <button className="btn sm ghost" onClick={() => openEdit(row)}>
                              编辑
                            </button>
                          )}
                          {!revoked && (
                            <button className="btn sm ghost" onClick={() => void revoke(row)}>
                              吊销
                            </button>
                          )}
                          <button className="btn sm ghost" onClick={() => void remove(row)}>
                            删除
                          </button>
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </article>
    </section>
  )
}

function fmtTime(value?: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
