import { useCallback, useEffect, useMemo, useState } from 'react'
import { useAuth } from './AuthGate'
import { api, ApiError } from '../lib/api'
import type { MemoryConfigItem, MemoryHealth } from '../lib/types'
/**
 * 记忆系统设置（两端共用）：Basic Memory 的 `bm config` 外壳面板。
 *
 * 按 docs/计划任务/basic-memory-layering-plan.md §P3 的铁律实现：
 * - 只碰标准 key，按前缀动态分组（`semantic_embedding_*` 自动成组），上游新增字段自动出现；
 * - `source=env` 的值置灰只读（由环境变量控制）；
 * - 敏感键（api_key 等）只回掩码，保存时传回掩码＝保持原值；
 * - 修改后需重启 MCP 进程才生效（面板给出提示）；
 * - bm 未安装时展示「安装记忆系统」引导（复制安装命令 → 装好重新检测）。
 * 两端复用同一份（桌面端＝设置页标签、移动端＝设置页配置入口），
 * 样式只用 `card` / `field` / `banner` 等两端样式表都有的原语类。
 */

/** 分组的展示顺序：语义检索（embedding）优先，其余归「其它」。 */
const GROUP_ORDER = [
  { id: 'semantic', label: '语义检索（embedding）', prefix: 'semantic_' },
  { id: 'other', label: '其它配置', prefix: '' },
] as const

/** 敏感键的判断（与后端 _SECRET_MARKERS 同口径）。 */
function isSecretKey(key: string): boolean {
  const lower = key.toLowerCase()
  return ['api_key', 'token', 'secret', 'password'].some((m) => lower.includes(m))
}

function formatSize(bytes: number | undefined): string {
  if (!bytes) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB']
  const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1)
  return `${(bytes / 1024 ** i).toFixed(1)} ${units[i]}`
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}

export function MemorySettingsPanel() {
  const { isAdmin } = useAuth()
  const [items, setItems] = useState<MemoryConfigItem[]>([])
  const [health, setHealth] = useState<MemoryHealth | null>(null)
  const [installCommand, setInstallCommand] = useState<string | null>(null)
  const [editing, setEditing] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  /** 一键安装：输出行（含 level）与进行中标记 */
  const [installLog, setInstallLog] = useState<{ text: string; level?: string }[]>([])
  const [installing, setInstalling] = useState(false)

  const reload = useCallback(async () => {
    setLoading(true)
    try {
      const [config, h] = await Promise.all([api.listMemoryConfig(), api.getMemoryHealth()])
      setItems(config.items ?? [])
      // bm 未安装：两个接口都会回 installed=false + 安装命令 → 展示安装引导
      setInstallCommand(
        config.installed === false
          ? config.install_command ?? h.install_command ?? 'uv tool install basic-memory'
          : null,
      )
      setHealth(h)
      setError(null)
    } catch (e) {
      setError(describe(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    // 记忆系统是平台级配置（管理员专用）：成员不拉接口，避免必现的 403。
    if (!isAdmin) {
      setLoading(false)
      return
    }
    void reload()
  }, [reload, isAdmin])

  const groups = useMemo(() => {
    const byGroup = new Map<string, MemoryConfigItem[]>()
    for (const item of items) {
      const group = item.key.startsWith('semantic_') ? 'semantic' : 'other'
      const bucket = byGroup.get(group) ?? []
      bucket.push(item)
      byGroup.set(group, bucket)
    }
    return GROUP_ORDER.filter((g) => (byGroup.get(g.id) ?? []).length > 0).map((g) => ({
      ...g,
      items: byGroup.get(g.id) ?? [],
    }))
  }, [items])

  const startEdit = (item: MemoryConfigItem) => {
    setEditing(item.key)
    setDraft(item.value ?? '')
    setError(null)
    setNotice(null)
  }

  /** 一键安装：SSE 流式接收安装输出，结束后自动重新检测（成功则进入正常面板）。 */
  const install = useCallback(async () => {
    setInstalling(true)
    setInstallLog([])
    setError(null)
    setNotice(null)
    try {
      await api.installMemory((event) => {
        if (event.type === 'output') {
          const { text, level } = event
          if (text) setInstallLog((prev) => [...prev, { text, level }])
        }
        if (event.type === 'finished') {
          if (event.ok) {
            setNotice('安装完成，记忆系统已就绪')
          } else {
            setError(event.error ?? '安装失败：请查看输出')
          }
        }
      })
    } catch (e) {
      setError(describe(e))
    } finally {
      setInstalling(false)
      // 重新检测：成功 → installCommand 置空，自动切回正常面板
      await reload()
    }
  }, [reload])

  const save = async (key: string) => {
    setSaving(true)
    try {
      await api.setMemoryConfig(key, draft)
      setEditing(null)
      setNotice(`已保存「${key}」。修改需重启记忆 MCP 进程后生效。`)
      await reload()
    } catch (e) {
      setError(describe(e))
    } finally {
      setSaving(false)
    }
  }

  const reset = async (key: string) => {
    if (!confirm(`恢复「${key}」为默认值？`)) return
    setSaving(true)
    try {
      await api.unsetMemoryConfig(key)
      setEditing(null)
      setNotice(`已恢复「${key}」为默认值。修改需重启记忆 MCP 进程后生效。`)
      await reload()
    } catch (e) {
      setError(describe(e))
    } finally {
      setSaving(false)
    }
  }

  if (loading) {
    return (
      <section className="card">
        <div className="card-title">记忆系统</div>
        <p className="dim small">
          <span className="spin">◌</span> 正在读取 Basic Memory 配置…
        </p>
      </section>
    )
  }

  // 成员视图：面板由外层「配置入口」收进管理员可见的区块，这里是兜底（不会主动出现）。
  if (!isAdmin) {
    return (
      <section className="card">
        <div className="card-title">记忆系统由管理员配置</div>
        <p className="dim small">这一项管理全平台共享的记忆库（Basic Memory），只有管理员能修改。</p>
      </section>
    )
  }

  // bm 未安装：不展示配置与报错，而是安装引导（装好后刷新即进入正常面板）。
  if (installCommand !== null) {
    return (
      <section className="card">
        <div className="card-title">安装记忆系统</div>
        <p className="dim small" style={{ marginBottom: 10 }}>
          {health?.message ?? '记忆系统（Basic Memory）尚未安装。'}
          它是各智能体共享的知识库：笔记跨对话持久保存，按项目分层、按智能体分配可见范围。
        </p>
        <div className="field">
          <label className="field-label">一键安装（在服务器上执行 uv tool install）</label>
          <div className="row wrap" style={{ gap: 8 }}>
            <button
              className="btn primary"
              onClick={() => void install()}
              disabled={installing}
            >
              {installing ? '安装中…' : '安装 Basic Memory'}
            </button>
            <button className="btn" onClick={() => void reload()} disabled={installing}>
              重新检测
            </button>
          </div>
          <span className="field-help">
            {installing
              ? '正在下载并安装（可能要几分钟），输出见下方。'
              : '也可手动安装：在服务器上执行下面的命令，装完点「重新检测」。'}
          </span>
        </div>
        <div className="field">
          <label className="field-label">手动安装命令</label>
          <div className="row" style={{ gap: 8 }}>
            <input
              className="input mono"
              readOnly
              value={installCommand}
              onFocus={(e) => e.currentTarget.select()}
              style={{ flex: 1 }}
            />
            <button
              className="btn"
              onClick={() => {
                void navigator.clipboard?.writeText(installCommand)
                setNotice('已复制安装命令')
              }}
            >
              复制
            </button>
          </div>
          <span className="field-help">
            安装后需要重启 Coda 服务（让它重新探测 bm 的位置）；若 bm 装在非常规位置，
            可给服务设 CODA_BM_PATH 环境变量显式指定。
          </span>
        </div>
        {installLog.length > 0 && (
          <div className="field">
            <label className="field-label">安装输出</label>
            <pre
              className="mono-sm"
              style={{
                whiteSpace: 'pre-wrap',
                margin: 0,
                maxHeight: 260,
                overflow: 'auto',
                background: 'var(--bg-hover, rgba(128,128,128,.1))',
                padding: 10,
                borderRadius: 8,
              }}
            >
              {installLog.map((line, index) => (
                <span
                  key={index}
                  style={line.level === 'error' ? { color: 'var(--danger, #e5484d)' } : undefined}
                >
                  {line.text}
                  {'\n'}
                </span>
              ))}
              {installing && <span className="spin">◌</span>}
            </pre>
          </div>
        )}
        {notice && <div className="banner ok" style={{ marginTop: 10 }}>{notice}</div>}
        {error && <div className="banner err" style={{ marginTop: 10 }}>{error}</div>}
      </section>
    )
  }

  return (
    <section className="stack">
      {error && <div className="banner err">{error}</div>}
      {notice && <div className="banner ok">{notice}</div>}

      {/* 存储状态 + 健康检查 */}
      <section className="card">
        <div className="card-title">存储状态</div>
        {health ? (
          <div className="grid">
            <div className="card" style={{ gap: 4 }}>
              <span className="card-section-title">数据库</span>
              <span className="mono-sm" style={{ wordBreak: 'break-all' }}>
                {health.database_path ?? '（未创建）'}
              </span>
            </div>
            <div className="card" style={{ gap: 4 }}>
              <span className="card-section-title">库大小</span>
              <span>{formatSize(health.database_size)}</span>
            </div>
            <div className="card" style={{ gap: 4 }}>
              <span className="card-section-title">项目数</span>
              <span>{health.project_count ?? '—'}</span>
            </div>
          </div>
        ) : (
          <p className="dim small">健康检查不可用。</p>
        )}
        <details style={{ marginTop: 8 }}>
          <summary className="dim small">bm doctor 输出</summary>
          <pre className="mono-sm" style={{ whiteSpace: 'pre-wrap', margin: '8px 0 0' }}>
            {health?.doctor ?? ''}
          </pre>
        </details>
      </section>

      {/* 配置分组 */}
      {groups.map((group) => (
        <section className="card" key={group.id}>
          <div className="card-title">{group.label}</div>
          <p className="dim small" style={{ marginTop: -4 }}>
            {group.id === 'semantic'
              ? '语义检索的模型与参数。切换 embedding 提供商后需重建索引（bm reindex --embeddings）。'
              : 'Basic Memory 的其余标准配置项。'}
          </p>
          <div className="stack" style={{ gap: 6 }}>
            {group.items.map((item) => {
              const secret = isSecretKey(item.key)
              const readOnly = item.source === 'env'
              const isEditing = editing === item.key
              return (
                <div
                  key={item.key}
                  style={{
                    display: 'grid',
                    gridTemplateColumns: 'minmax(180px, 1fr) minmax(200px, 2fr) auto',
                    gap: 8,
                    alignItems: 'center',
                    padding: '6px 0',
                    borderBottom: '1px solid var(--border, rgba(128,128,128,.15))',
                  }}
                >
                  <span className="mono-sm" style={{ wordBreak: 'break-all' }}>
                    {item.key}
                    {secret && <span className="pill" style={{ marginLeft: 6 }}>敏感</span>}
                    {readOnly && <span className="pill" style={{ marginLeft: 6 }}>环境变量</span>}
                  </span>
                  {isEditing && !readOnly ? (
                    <input
                      className="input mono"
                      autoFocus
                      type={secret ? 'password' : 'text'}
                      value={draft}
                      placeholder={secret ? '留空＝保持原值' : '未设置'}
                      onChange={(e) => setDraft(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') void save(item.key)
                        if (e.key === 'Escape') setEditing(null)
                      }}
                    />
                  ) : (
                    <span className="mono-sm" style={{ wordBreak: 'break-all' }}>
                      {item.value ?? <span className="dim">（未设置）</span>}
                    </span>
                  )}
                  <span className="row" style={{ gap: 6 }}>
                    {!isEditing && !readOnly && (
                      <button className="btn sm" onClick={() => startEdit(item)}>
                        编辑
                      </button>
                    )}
                    {isEditing && (
                      <>
                        <button
                          className="btn sm primary"
                          onClick={() => void save(item.key)}
                          disabled={saving}
                        >
                          保存
                        </button>
                        <button
                          className="btn sm ghost"
                          onClick={() => setEditing(null)}
                          disabled={saving}
                        >
                          取消
                        </button>
                      </>
                    )}
                    {!readOnly && !isEditing && (
                      <button
                        className="btn sm ghost"
                        onClick={() => void reset(item.key)}
                        disabled={saving}
                      >
                        恢复默认
                      </button>
                    )}
                  </span>
                </div>
              )
            })}
          </div>
        </section>
      ))}

      <section className="card">
        <div className="card-title">生效提示</div>
        <p className="dim small">
          记忆 MCP 进程只在启动时读取配置：修改以上任何一项后，需要重启对应智能体的对话
          （或等隔离目录重建）才会用新值。切换 embedding 模型后还应执行{' '}
          <code className="mono-sm">bm reindex --embeddings</code> 重建向量索引。
        </p>
      </section>
    </section>
  )
}
