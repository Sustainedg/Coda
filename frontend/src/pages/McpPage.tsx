import { useEffect, useMemo, useRef, useState } from 'react'
import { McpAssignPanel } from '../components/McpAssignPanel'
import { McpDetailBody } from '../components/McpDetailBody'
import { McpServerForm } from '../components/McpServerForm'
import { transportLabel } from '../components/McpPicker'
import { Modal } from '../components/Modal'
import { api, ApiError } from '../lib/api'
import { authModeLabel, hasMissingBuiltinParams, isIdentityUnconfigured } from '../lib/mcp'
import type { AgentProfile, McpServer, McpServerDetail } from '../lib/types'

/** 平台通用服务器与内核无关，列表里单独归到这一组。 */
const PLATFORM_GROUP = '__platform__'

/**
 * MCP 页：把平台新建的与各内核配置里的 MCP 服务器统一编目。
 *
 * 和技能一样，服务器只有被「智能体分配」后才会生效：这里负责编目与维护
 * （新建 / 编辑 / 停用 / 删除 + 扫描本机已有配置），分配在智能体配置里或本页的
 * 「分配给智能体」里做。
 */
export function McpPage() {
  const [servers, setServers] = useState<McpServer[]>([])
  const [agents, setAgents] = useState<AgentProfile[]>([])
  const [query, setQuery] = useState('')
  const [sourceKind, setSourceKind] = useState('')
  const [selected, setSelected] = useState<string | null>(null)
  const [detail, setDetail] = useState<McpServerDetail | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  // undefined＝关闭弹层；null＝新建；对象＝编辑
  const [editing, setEditing] = useState<McpServerDetail | null | undefined>(undefined)
  const [editingToken, setEditingToken] = useState(0)
  const [assigning, setAssigning] = useState<McpServerDetail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [scanning, setScanning] = useState(false)
  const [loading, setLoading] = useState(true)
  const detailSeq = useRef(0)
  const selectedRef = useRef<string | null>(null)
  const editingSeq = useRef(0)
  const editingOpenedRef = useRef<{ selected: string | null; seq: number } | null>(null)
  const modalOpenerRef = useRef<HTMLElement | null>(null)

  const reload = async (params?: { source_kind?: string; q?: string }) => {
    try {
      const [list, agentList] = await Promise.all([
        api.listMcpServers(params),
        api.listAgents(),
      ])
      setServers(list)
      setAgents(agentList)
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

  /** 读取详情：用请求序号丢弃「切换服务 / 关闭页面」后的旧响应。 */
  const loadDetail = async (
    id: string,
    clear = false,
  ): Promise<McpServerDetail | null> => {
    const seq = ++detailSeq.current
    if (clear) {
      setDetail(null)
      setDetailLoading(true)
    }
    try {
      const data = await api.getMcpServer(id)
      if (seq !== detailSeq.current) return null
      setDetail(data)
      return data
    } catch (e) {
      if (seq === detailSeq.current) {
        setError(describe(e))
        if (clear) setDetail(null)
      }
      return null
    } finally {
      if (seq === detailSeq.current) setDetailLoading(false)
    }
  }

  useEffect(() => {
    if (!selected) {
      detailSeq.current += 1
      setDetail(null)
      setDetailLoading(false)
      return
    }
    void loadDetail(selected, true)
    return () => {
      detailSeq.current += 1
    }
  }, [selected])

  /** 切换选中服务：同步更新 ref，写操作完成时才不会被旧选择误导。 */
  const selectServer = (id: string | null) => {
    selectedRef.current = id
    setSelected(id)
  }

  /** 写操作开始时记录当前选择与详情请求序号，完成后只更新仍属于当前服务的详情。 */
  const beginDetailWrite = (serverId: string) => ({
    serverId,
    wasSelected: selectedRef.current === serverId,
    seq: detailSeq.current,
  })

  const detailWriteStillCurrent = (guard: {
    serverId: string
    wasSelected: boolean
    seq: number
  }) =>
    guard.wasSelected &&
    selectedRef.current === guard.serverId &&
    detailSeq.current === guard.seq

  const rememberOpener = () => {
    modalOpenerRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null
  }

  const restoreOpener = () => {
    const opener = modalOpenerRef.current
    modalOpenerRef.current = null
    if (opener) window.setTimeout(() => opener.focus(), 0)
  }

  const openEditing = (row: McpServerDetail | null) => {
    rememberOpener()
    const token = ++editingSeq.current
    setEditingToken(token)
    editingOpenedRef.current = { selected: selectedRef.current, seq: detailSeq.current }
    setEditing(row)
  }

  const closeEditing = () => {
    // 关闭窗口即令该窗口所属的保存回调失效。
    editingSeq.current += 1
    editingOpenedRef.current = null
    setEditing(undefined)
    restoreOpener()
  }

  const refresh = () => reload({ source_kind: sourceKind || undefined, q: query || undefined })

  const rescan = async () => {
    setScanning(true)
    try {
      const result = await api.rescanMcpServers()
      setNotice(
        `扫描完成：新增 ${result.added} · 更新 ${result.updated} · ` +
          `配置里已消失 ${result.missing} · 共 ${result.total}`,
      )
      await refresh()
    } catch (e) {
      setError(describe(e))
    } finally {
      setScanning(false)
    }
  }

  const toggleEnabled = async (server: McpServer) => {
    const guard = beginDetailWrite(server.id)
    try {
      await api.updateMcpServer(server.id, { enabled: !server.enabled })
      await refresh()
      if (detailWriteStillCurrent(guard)) await loadDetail(server.id)
    } catch (e) {
      setError(describe(e))
    }
  }

  const remove = async (server: McpServer) => {
    if (!confirm(`删除 MCP 服务器「${server.name}」？已分配它的智能体需要先解除分配。`)) return
    const guard = beginDetailWrite(server.id)
    try {
      await api.deleteMcpServer(server.id)
      if (guard.wasSelected && selectedRef.current === server.id) {
        detailSeq.current += 1
        selectServer(null)
        setDetail(null)
        setDetailLoading(false)
      }
      setNotice(`已删除「${server.name}」`)
      await refresh()
    } catch (e) {
      setError(describe(e))
    }
  }

  const groups = useMemo(() => groupBySource(servers), [servers])

  return (
    <>
      <header className="page-header">
        <div>
          <h1 className="page-title">MCP</h1>
          <p className="page-desc">
            MCP 服务器在这里统一编目：平台新建的「通用」服务器可以分配给任意内核的智能体，
            各内核配置里的服务器只读收录、只能在同内核里分配。未分配的服务器不会被任何智能体加载。
            分配时会按目标内核显示静态路由预览：预计直连 / 未验证 / 不可用 / 预计经本机桥接；
            预览只代表当前设备的静态判断，不代表实际运行结果。
          </p>
        </div>
        <div className="spacer" />
        <input
          className="input"
          style={{ maxWidth: 200 }}
          value={query}
          placeholder="搜索名称、标识或说明"
          onChange={(e) => {
            setQuery(e.target.value)
            void reload({ q: e.target.value, source_kind: sourceKind || undefined })
          }}
        />
        <select
          className="select"
          style={{ maxWidth: 160 }}
          value={sourceKind}
          onChange={(e) => {
            setSourceKind(e.target.value)
            void reload({ source_kind: e.target.value || undefined, q: query || undefined })
          }}
        >
          <option value="">全部来源</option>
          <option value="manual">平台新建</option>
          <option value="user">内核配置</option>
        </select>
        <button className="btn" onClick={() => void rescan()} disabled={scanning}>
          {scanning ? '扫描中…' : '重新扫描'}
        </button>
        <button className="btn primary" onClick={() => openEditing(null)}>
          新建服务器
        </button>
      </header>

      <div className="skill-shell">
        <div className="skill-list">
          {error && <div className="banner err">{error}</div>}
          {notice && <div className="banner ok">{notice}</div>}
          {loading ? (
            <p className="dim small">正在加载…</p>
          ) : servers.length === 0 && !error ? (
            <div className="empty">
              <div className="empty-icon">🔌</div>
              <p>目录里还没有 MCP 服务器。可以点「新建服务器」，或「重新扫描」收录本机已有的配置。</p>
            </div>
          ) : (
            groups.map((group) => (
              <div key={group.key}>
                <div className="card-section-title" style={{ padding: '8px 4px 4px' }}>
                  {group.label}（{group.items.length}）
                </div>
                {group.items.map((server) => (
                  <div
                    key={server.id}
                    className={`chat-item${server.id === selected ? ' active' : ''}`}
                    onClick={() => selectServer(server.id)}
                  >
                    <div className="chat-item-title">{server.name}</div>
                    <div className="chat-item-meta">
                      <span className="pill">{transportLabel(server.transport)}</span>
                      {server.auth_mode === 'identity' && (
                        <span className="pill brand">{authModeLabel(server.auth_mode)}</span>
                      )}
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
                              : server.source_label
                            : '来源已消失'}
                      </span>
                      {!server.enabled && <span className="pill">已停用</span>}
                      {server.used_by_agents > 0 && (
                        <span className="pill brand">被 {server.used_by_agents} 个智能体使用</span>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            ))
          )}
        </div>

        <div className="skill-pane">
          {detail ? (
            <div style={{ padding: 22, overflow: 'auto' }}>
              <McpDetailBody
                server={detail}
                onAssign={() => {
                  rememberOpener()
                  setAssigning(detail)
                }}
                onEdit={() => openEditing(detail)}
                onToggle={() => void toggleEnabled(detail)}
                onDelete={() => void remove(detail)}
                onRefreshServer={async () => {
                  if (selectedRef.current === detail.id) await loadDetail(detail.id)
                }}
              />
            </div>
          ) : detailLoading ? (
            <div className="empty">
              <p>正在读取详情…</p>
            </div>
          ) : (
            <div className="empty">
              <div className="empty-icon">🔌</div>
              <p>左侧选择一个 MCP 服务器，查看它的连接方式与分配情况。</p>
            </div>
          )}
        </div>
      </div>

      {editing !== undefined && (
        <Modal
          wide
          title={editing ? `编辑 MCP 服务器 · ${editing.name}` : '新建 MCP 服务器'}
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
              const opened = editingOpenedRef.current
              const wasEditing = editing !== null
              closeEditing()
              const closedToken = editingSeq.current
              setNotice(`已保存「${row.name}」`)
              await refresh()
              if (editingSeq.current !== closedToken) return
              if (selectedRef.current === row.id) {
                await loadDetail(row.id)
                return
              }
              // 保存期间用户已改选别的服务：只刷新列表，不覆盖当前详情或抢走选择。
              const selectionChanged =
                opened !== null &&
                (selectedRef.current !== opened.selected ||
                  detailSeq.current !== opened.seq)
              if (selectionChanged) return
              if (!wasEditing) selectServer(row.id)
            }}
          />
        </Modal>
      )}

      {assigning && (
        <Modal
          title={`分配「${assigning.name}」`}
          onClose={() => {
            setAssigning(null)
            restoreOpener()
          }}
        >
          <McpAssignPanel
            server={assigning}
            agents={agents}
            onChanged={async () => {
              const guard = beginDetailWrite(assigning.id)
              await refresh()
              if (detailWriteStillCurrent(guard)) await loadDetail(assigning.id)
            }}
          />
        </Modal>
      )}
    </>
  )
}

function groupBySource(
  servers: McpServer[],
): { key: string; label: string; items: McpServer[] }[] {
  const groups = new Map<string, { key: string; label: string; items: McpServer[] }>()
  for (const server of servers) {
    const key = server.type_id ?? PLATFORM_GROUP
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

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
