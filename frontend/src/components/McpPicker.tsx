import { useMemo, useState } from 'react'
import { mcpRouteStatus, type McpServerRoutePreviewState } from '../lib/mcpBindings'
import type { McpRoutePreviewItem, McpServer } from '../lib/types'

interface Props {
  servers: McpServer[]
  selected: string[]
  onChange: (next: string[]) => void
  /** 路由预览状态（按 server id 索引，由调用方按目标内核批量预取后传入） */
  routePreview?: McpServerRoutePreviewState
}

/** 传输方式的中文说法（编目里存的是 stdio / http / sse）。 */
export function transportLabel(transport: string): string {
  if (transport === 'stdio') return '本地进程'
  if (transport === 'http') return 'HTTP'
  if (transport === 'sse') return 'SSE'
  return transport
}

/** 路由预览状态 pill：未拿到结果时明确显示「正在检查 / 未能检查」，绝不显示成功。 */
export function McpRoutePill({
  item,
  loading = false,
  error = null,
}: {
  item?: McpRoutePreviewItem | null
  loading?: boolean
  error?: string | null
}) {
  const status = mcpRouteStatus(item)
  if (status) return <span className={`pill ${status.pillClass}`}>{status.label}</span>
  if (loading) return <span className="pill">正在检查…</span>
  if (error) return <span className="pill warn">未能检查</span>
  return <span className="pill">无法判断</span>
}

/** 预览失败 / 加载中的统一提示：失败时显示重试，不把未检查写成成功。 */
export function McpRoutePreviewNotice({
  loading = false,
  error = null,
  retry,
}: {
  loading?: boolean
  error?: string | null
  retry?: () => void
}) {
  if (error) {
    return (
      <div className="banner err">
        路由预览未能检查：{error}（已有绑定不会被清空）
        {retry && (
          <button
            type="button"
            className="btn sm"
            style={{ marginLeft: 8 }}
            onClick={() => retry()}
          >
            重试
          </button>
        )}
      </div>
    )
  }
  if (loading) {
    return <span className="field-help">正在检查路由预览…</span>
  }
  return null
}

/**
 * MCP 目录：搜索框 + 勾选列表。
 *
 * 只负责「搜 / 勾」，弹层外壳交给两端各自的弹层组件（桌面端 `Modal`、移动端 `MobileSheet`），
 * 因此两端共用同一份搜索与勾选逻辑（移动端不加载 index.css，但可以复用 components/）。
 */
export function McpPicker({ servers, selected, onChange, routePreview }: Props) {
  const [query, setQuery] = useState('')
  const keyword = query.trim().toLowerCase()
  const previewItems = routePreview?.items ?? {}
  const previewLoading = Boolean(routePreview?.loading)
  const previewError = routePreview?.error ?? null

  // 平台内部能力（任务进度卡）由运行层自动挂载，不参与普通分配；
  // 已勾选的项即便来自旧内核 / 已不可分配，也保留在列表里让用户可以取消。
  const assignable = useMemo(
    () =>
      servers.filter(
        (server) => server.assignable !== false || selected.includes(server.id),
      ),
    [servers, selected],
  )
  const filtered = useMemo(
    () =>
      keyword
        ? assignable.filter((server) =>
            `${server.name} ${server.slug} ${server.description ?? ''}`
              .toLowerCase()
              .includes(keyword),
          )
        : assignable,
    [assignable, keyword],
  )

  const canAddServer = (serverId: string): boolean => {
    if (!routePreview) return true
    const item = previewItems[serverId]
    if (!item) return false
    return Boolean(mcpRouteStatus(item)?.canAdd)
  }

  const toggle = (id: string) => {
    if (selected.includes(id)) {
      onChange(selected.filter((item) => item !== id))
      return
    }
    if (!canAddServer(id)) return
    onChange([...selected, id])
  }

  const visibleIds = filtered.map((server) => server.id)
  const addableVisibleIds = filtered
    .filter((server) => selected.includes(server.id) || canAddServer(server.id))
    .map((server) => server.id)
  const allVisiblePicked =
    addableVisibleIds.length > 0 &&
    addableVisibleIds.every((id) => selected.includes(id))

  return (
    <div className="stack" style={{ gap: 10 }}>
      <input
        className="input"
        autoFocus
        placeholder="搜索 MCP 服务器…"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
      />

      <div className="row wrap" style={{ gap: 8 }}>
        <button
          type="button"
          className="btn sm ghost"
          disabled={addableVisibleIds.length === 0}
          onClick={() =>
            onChange(
              allVisiblePicked
                ? selected.filter((id) => !visibleIds.includes(id))
                : [
                    ...new Set([
                      ...selected,
                      ...addableVisibleIds.filter((id) => canAddServer(id)),
                    ]),
                  ],
            )
          }
        >
          {allVisiblePicked ? '取消全选' : `全选（${addableVisibleIds.length}）`}
        </button>
        <button
          type="button"
          className="btn sm ghost"
          disabled={selected.length === 0}
          onClick={() => onChange([])}
        >
          清空
        </button>
        <span className="dim small">已选 {selected.length} 个</span>
      </div>

      <McpRoutePreviewNotice
        loading={previewLoading}
        error={previewError}
        retry={routePreview?.retry}
      />

      {filtered.length === 0 ? (
        <p className="dim small">
          {keyword ? '没有匹配的 MCP 服务器。' : '目录里还没有可以分配的 MCP 服务器。'}
        </p>
      ) : (
        <div className="skill-picker">
          {filtered.map((server) => {
            const isSelected = selected.includes(server.id)
            const item = previewItems[server.id] ?? null
            const status = mcpRouteStatus(item)
            const missingPreview = Boolean(routePreview) && !item
            // 已选项始终允许取消；未选候选只有在预览明确允许时才能勾选。
            const disabled = !isSelected && Boolean(routePreview) && !status?.canAdd
            const reasonText =
              status?.reason ??
              (missingPreview
                ? previewError
                  ? `未能检查路由：${previewError}`
                  : previewLoading
                    ? '正在检查路由能力…'
                    : '无法判断这个组合能否新增'
                : null)
            return (
              <label
                key={server.id}
                className="skill-option"
                style={disabled ? { opacity: 0.72 } : undefined}
              >
                <input
                  type="checkbox"
                  checked={isSelected}
                  disabled={disabled}
                  onChange={() => toggle(server.id)}
                />
                <span className="skill-option-body">
                  <span className="skill-option-name">
                    {server.name}
                    <span className="pill mono-sm">{transportLabel(server.transport)}</span>
                    {routePreview && (
                      <McpRoutePill
                        item={item}
                        loading={previewLoading}
                        error={previewError}
                      />
                    )}
                    {!server.enabled && <span className="pill">已停用</span>}
                    {!server.available && <span className="pill err">来源已消失</span>}
                  </span>
                  <span className="dim small">
                    {server.description || server.url || server.command || '（无描述）'}
                  </span>
                  {reasonText && (
                    <span
                      className={`mcp-bind-issue ${
                        status && !status.canAdd ? 'err' : status?.unverified ? 'warn' : ''
                      }`}
                    >
                      {reasonText}
                    </span>
                  )}
                </span>
              </label>
            )
          })}
        </div>
      )}
    </div>
  )
}
