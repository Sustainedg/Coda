import { useCallback, useEffect, useRef, useState } from 'react'
import { McpAssignPanel } from '../../components/McpAssignPanel'
import { McpDetailBody } from '../../components/McpDetailBody'
import { McpServerForm } from '../../components/McpServerForm'
import { transportLabel } from '../../components/McpPicker'
import { api } from '../../lib/api'
import { authModeLabel, hasMissingBuiltinParams, isIdentityUnconfigured } from '../../lib/mcp'
import type { AgentProfile, McpServer, McpServerDetail } from '../../lib/types'
import { MobileSheet } from '../components/MobileSheet'
import { MobileTopBar } from '../components/MobileTopBar'
import { describeError } from '../util'

/** MCP：统一编目 + 通过智能体分配生效（桌面端 MCP 页的移动版）。 */
export function MobileMcpPage() {
  const [servers, setServers] = useState<McpServer[]>([])
  const [agents, setAgents] = useState<AgentProfile[]>([])
  const [query, setQuery] = useState('')
  const [sourceKind, setSourceKind] = useState('')
  const [detailId, setDetailId] = useState<string | null>(null)
  const [detail, setDetail] = useState<McpServerDetail | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [assigning, setAssigning] = useState(false)
  // undefined＝关闭；null＝新建；对象＝编辑
  const [editing, setEditing] = useState<McpServerDetail | null | undefined>(undefined)
  const [editingToken, setEditingToken] = useState(0)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [scanning, setScanning] = useState(false)
  const [loading, setLoading] = useState(true)
  const detailSeq = useRef(0)
  const detailIdRef = useRef<string | null>(null)
  const editingSeq = useRef(0)
  const modalOpenerRef = useRef<HTMLElement | null>(null)

  const reload = useCallback(
    async (params?: { source_kind?: string; q?: string }) => {
      try {
        const [list, agentList] = await Promise.all([
          api.listMcpServers(params),
          api.listAgents(),
        ])
        setServers(list)
        setAgents(agentList)
        setError(null)
      } catch (e) {
        setError(describeError(e))
      } finally {
        setLoading(false)
      }
    },
    [],
  )

  useEffect(() => {
    void reload()
  }, [reload])

  const refresh = () => reload({ source_kind: sourceKind || undefined, q: query || undefined })

  const rememberOpener = () => {
    modalOpenerRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null
  }

  const restoreOpener = () => {
    const opener = modalOpenerRef.current
    modalOpenerRef.current = null
    if (opener) window.setTimeout(() => opener.focus(), 0)
  }

  /** 打开详情：用请求序号丢弃切换 / 关闭后的旧响应。 */
  const openDetail = async (server: McpServer) => {
    const seq = ++detailSeq.current
    detailIdRef.current = server.id
    setDetailId(server.id)
    setDetail(null)
    setDetailError(null)
    try {
      const data = await api.getMcpServer(server.id)
      if (seq === detailSeq.current && detailIdRef.current === server.id) setDetail(data)
    } catch (e) {
      if (seq === detailSeq.current && detailIdRef.current === server.id) {
        setError(describeError(e))
      }
    }
  }

  const reloadDetail = async (id: string) => {
    const seq = ++detailSeq.current
    await refresh()
    if (seq !== detailSeq.current) return
    try {
      const data = await api.getMcpServer(id)
      if (seq === detailSeq.current && detailIdRef.current === id) setDetail(data)
    } catch (e) {
      // 详情读不到时显式报错（不静默吞掉），并保留列表可继续操作。
      if (seq === detailSeq.current && detailIdRef.current === id) {
        setDetail(null)
        setError(describeError(e))
      }
    }
  }

  const closeDetail = () => {
    detailSeq.current += 1
    detailIdRef.current = null
    editingSeq.current += 1
    setDetailId(null)
    setDetail(null)
    setDetailError(null)
    setAssigning(false)
    setEditing(undefined)
    restoreOpener()
  }

  const openEditing = (row: McpServerDetail | null) => {
    const token = ++editingSeq.current
    setEditingToken(token)
    setEditing(row)
  }

  const closeEditing = () => {
    // 关闭窗口即令该窗口所属的保存回调失效。
    editingSeq.current += 1
    setEditing(undefined)
    restoreOpener()
  }

  const closeAssigning = () => {
    setAssigning(false)
    restoreOpener()
  }

  /** 写操作开始时记录当前详情及请求序号，完成后只在仍是该服务时更新详情。 */
  const beginDetailWrite = (serverId: string) => ({
    serverId,
    wasOpen: detailIdRef.current === serverId,
    seq: detailSeq.current,
  })

  const detailWriteStillCurrent = (guard: {
    serverId: string
    wasOpen: boolean
    seq: number
  }) =>
    guard.wasOpen &&
    detailIdRef.current === guard.serverId &&
    detailSeq.current === guard.seq

  const rescan = async () => {
    setScanning(true)
    try {
      const result = await api.rescanMcpServers()
      setNotice(
        `扫描完成：新增 ${result.added} · 更新 ${result.updated} · 配置里已消失 ${result.missing}`,
      )
      await refresh()
    } catch (e) {
      setError(describeError(e))
    } finally {
      setScanning(false)
    }
  }

  const toggleEnabled = async (server: McpServerDetail) => {
    const guard = beginDetailWrite(server.id)
    setDetailError(null)
    try {
      await api.updateMcpServer(server.id, { enabled: !server.enabled })
      if (detailWriteStillCurrent(guard)) await reloadDetail(server.id)
      else await refresh()
    } catch (e) {
      const message = describeError(e)
      if (detailIdRef.current === server.id) setDetailError(message)
      else setError(message)
    }
  }

  const remove = async (server: McpServerDetail) => {
    if (!confirm(`删除 MCP 服务器「${server.name}」？已分配它的智能体需要先解除分配。`)) return
    const guard = beginDetailWrite(server.id)
    setDetailError(null)
    try {
      await api.deleteMcpServer(server.id)
      if (guard.wasOpen && detailIdRef.current === server.id) {
        detailSeq.current += 1
        detailIdRef.current = null
        editingSeq.current += 1
        setDetailId(null)
        setDetail(null)
        setDetailError(null)
        setAssigning(false)
        setEditing(undefined)
        restoreOpener()
      }
      setNotice(`已删除「${server.name}」`)
      await refresh()
    } catch (e) {
      const message = describeError(e)
      if (detailIdRef.current === server.id) setDetailError(message)
      else setError(message)
    }
  }

  const grouped = groupBySource(servers)

  return (
    <div className="m-page">
      <MobileTopBar
        title="MCP"
        subtitle="统一编目 · 通过智能体分配生效 · 分配时按目标内核做静态路由预览"
        actions={
          <button
            className="btn sm primary"
            onClick={() => {
              rememberOpener()
              openEditing(null)
            }}
          >
            新建
          </button>
        }
      />
      <div className="m-page-body">
        <div className="stack">
          <div className="row" style={{ gap: 8 }}>
            <span className="dim small" style={{ flex: 1 }}>
              共 {servers.length} 个服务器
            </span>
            <button className="btn" onClick={() => void rescan()} disabled={scanning}>
              {scanning ? '扫描中…' : '重新扫描'}
            </button>
          </div>
          <span className="field-help">
            分配前按目标内核显示静态路由预览：预计直连 / 未验证 / 不可用 / 预计经本机桥接；
            预览失败只提示「未能检查」，不会清空已有绑定。
          </span>
          <input
            className="input"
            value={query}
            placeholder="搜索名称、标识或说明"
            onChange={(event) => {
              setQuery(event.target.value)
              void reload({ q: event.target.value, source_kind: sourceKind || undefined })
            }}
          />
          <select
            className="select"
            value={sourceKind}
            onChange={(event) => {
              setSourceKind(event.target.value)
              void reload({ source_kind: event.target.value || undefined, q: query || undefined })
            }}
          >
            <option value="">全部来源</option>
            <option value="manual">平台新建</option>
            <option value="user">内核配置</option>
          </select>

          {error && <div className="banner err">{error}</div>}
          {notice && <div className="banner info">{notice}</div>}

          {loading ? (
            <p className="dim small">正在加载…</p>
          ) : servers.length === 0 ? (
            <div className="m-empty">
              <div className="m-empty-icon">🔌</div>
              <p>目录里还没有 MCP 服务器</p>
              <p className="dim small">点右上角「新建」添加，或「重新扫描」收录本机已有的配置。</p>
            </div>
          ) : (
            grouped.map((group) => (
              <div className="stack" key={group.key} style={{ gap: 8 }}>
                <div className="card-section-title">
                  {group.label}（{group.items.length}）
                </div>
                {group.items.map((server) => (
                  <button
                    key={server.id}
                    className="m-item"
                    onClick={() => {
                      rememberOpener()
                      void openDetail(server)
                    }}
                  >
                    <span className="m-item-main">
                      <span className="m-item-title">
                        {server.name}
                        {server.auth_mode === 'identity' && (
                          <span className="pill brand">{authModeLabel(server.auth_mode)}</span>
                        )}
                        {!server.enabled && <span className="pill">已停用</span>}
                      </span>
                      <span className="m-item-sub">
                        {transportLabel(server.transport)} ·{' '}
                        {server.description || server.url || server.command || '（无描述）'}
                      </span>
                    </span>
                    <span
                      className={`pill${
                        server.available && !isIdentityUnconfigured(server) ? '' : ' err'
                      }`}
                    >
                      {isIdentityUnconfigured(server)
                        ? '待配置'
                        : server.available
                          ? hasMissingBuiltinParams(server)
                            ? '待填参数'
                            : server.used_by_agents > 0
                              ? `${server.used_by_agents} 个智能体`
                              : server.source_label
                          : '来源已消失'}
                    </span>
                    <span className="m-item-chevron">›</span>
                  </button>
                ))}
              </div>
            ))
          )}
        </div>
      </div>

      {detailId && detail && (
        <MobileSheet
          full
          title={`MCP · ${detail.name}`}
          onClose={closeDetail}
          escapeDisabled={Boolean(assigning || editing !== undefined)}
        >
          {detailError && <div className="banner err">{detailError}</div>}
          <McpDetailBody
            server={detail}
            showName={false}
            onAssign={() => {
              rememberOpener()
              setAssigning(true)
            }}
            onEdit={() => {
              rememberOpener()
              openEditing(detail)
            }}
            onToggle={() => void toggleEnabled(detail)}
            onDelete={() => void remove(detail)}
            onRefreshServer={async () => {
              if (detailIdRef.current === detail.id) await reloadDetail(detail.id)
            }}
          />
        </MobileSheet>
      )}

      {assigning && detail && (
        <MobileSheet full title={`分配「${detail.name}」`} onClose={closeAssigning}>
          <McpAssignPanel
            server={detail}
            agents={agents}
            onChanged={async () => {
              const guard = beginDetailWrite(detail.id)
              if (detailWriteStillCurrent(guard)) await reloadDetail(detail.id)
              else await refresh()
            }}
          />
        </MobileSheet>
      )}

      {editing !== undefined && (
        <MobileSheet
          full
          title={editing ? `编辑 MCP · ${editing.name}` : '新建 MCP 服务器'}
          onClose={closeEditing}
        >
          <McpServerForm
            server={editing}
            onCancel={closeEditing}
            onSaved={async (row) => {
              // 所属编辑窗口已关闭或被新窗口替换：过期回调只刷新列表，
              // 不关闭新窗口、不切换选择、不重新打开详情。
              if (editingToken !== editingSeq.current) {
                await refresh()
                return
              }
              const wasEditing = editing !== null
              const detailBefore = detailIdRef.current
              closeEditing()
              const closedToken = editingSeq.current
              setNotice(`已保存「${row.name}」`)
              await refresh()
              if (editingSeq.current !== closedToken) return
              // 保存期间若已经打开了别的服务详情，或关闭了原详情，不覆盖当前页面。
              if (detailIdRef.current !== detailBefore) return
              if (wasEditing && detailBefore !== row.id) return
              await openDetail(row)
            }}
          />
        </MobileSheet>
      )}
    </div>
  )
}

function groupBySource(
  servers: McpServer[],
): { key: string; label: string; items: McpServer[] }[] {
  const groups = new Map<string, { key: string; label: string; items: McpServer[] }>()
  for (const server of servers) {
    const key = server.type_id ?? '__platform__'
    const group = groups.get(key) ?? {
      key,
      label: server.type_id ? server.type_name ?? server.type_id : '平台通用（可分配给任意内核）',
      items: [],
    }
    group.items.push(server)
    groups.set(key, group)
  }
  return [...groups.values()]
}
