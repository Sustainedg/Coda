import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useAuth } from './AuthGate'
import { api, ApiError } from '../lib/api'
import type {
  MemoryConfigItem,
  MemoryEmbeddingStatus,
  MemoryEmbeddingTest,
  MemoryHealth,
  MemoryStorageInfo,
} from '../lib/types'
import {
  MEMORY_GROUPS,
  memoryDraftValue,
  memoryMetaFor,
  memoryValueLabel,
} from '../lib/memoryConfigMeta'
import type { MemoryConfigGroupId } from '../lib/memoryConfigMeta'
/**
 * 记忆系统设置（两端共用）：Basic Memory 的 `bm config` 外壳面板。
 *
 * 按 docs/计划任务/basic-memory-layering-plan.md §P3 的铁律实现：
 * - 只碰标准 key，按 `memoryConfigMeta` 里的中文说明分组；未收录的新字段落到
 *   「其它配置」且仍可编辑（上游新增字段不会丢）；
 * - 每项都有中文名称、说明、建议值；高级项默认折叠，避免一屏 90 个英文 key；
 * - `source=env` 的值置灰只读（由环境变量控制）；
 * - 敏感键（api_key 等）只回掩码，保存时传回掩码＝保持原值；
 * - 修改后需重启 MCP 进程才生效（面板给出提示）；
 * - bm 未安装时展示「安装记忆系统」引导（复制安装命令 → 装好重新检测）。
 * 两端复用同一份（桌面端＝设置页标签、移动端＝设置页配置入口），
 * 样式只用 `card` / `field` / `banner` 等两端样式表都有的原语类。
 */

/** 一项配置是否属于「高级」：单项标记，或整组都是高级。 */
function isAdvancedItem(item: MemoryConfigItem): boolean {
  const meta = memoryMetaFor(item.key)
  if (meta.advanced) return true
  return MEMORY_GROUPS.find((group) => group.id === meta.group)?.advanced === true
}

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
  /** 笔记存储位置：根目录 + 已有项目路径（只影响新建项目）。 */
  const [storage, setStorage] = useState<MemoryStorageInfo | null>(null)
  const [notesRootDraft, setNotesRootDraft] = useState('')
  const [savingStorage, setSavingStorage] = useState(false)
  /** 本体目录（config.json / memory.db / 模型缓存）：保存时迁移文件。 */
  const [stateRootDraft, setStateRootDraft] = useState('')
  const [savingState, setSavingState] = useState(false)
  /** 完整 bm doctor 自检很慢（20 秒+），只在用户点按钮时跑。 */
  const [checkingHealth, setCheckingHealth] = useState(false)
  /** 向量模型配置 + 真实向量化测试结果（按需检查）。 */
  const [embedding, setEmbedding] = useState<MemoryEmbeddingStatus | null>(null)
  const [embeddingTest, setEmbeddingTest] = useState<MemoryEmbeddingTest | null>(null)
  const [checkingEmbedding, setCheckingEmbedding] = useState(false)
  const [embeddingError, setEmbeddingError] = useState<string | null>(null)
  /** 正在重建索引的项目名；null = 空闲。 */
  const [reindexing, setReindexing] = useState<string | null>(null)
  const [reindexLog, setReindexLog] = useState<{ text: string; level?: string }[]>([])
  /** 高级配置默认折叠：一次展示 90 个英文 key 太劝退。 */
  const [showAdvanced, setShowAdvanced] = useState(false)
  /** 一键安装：输出行（含 level）与进行中标记 */
  const [installLog, setInstallLog] = useState<{ text: string; level?: string }[]>([])
  const [installing, setInstalling] = useState(false)

  /** 读取各项目索引状态；失败只影响「向量模型」卡片，不打断面板。 */
  const loadEmbeddingStatus = useCallback(async (refresh = false) => {
    try {
      const status = await api.getMemoryEmbedding(refresh)
      setEmbedding(status)
      setEmbeddingError(null)
    } catch (e) {
      setEmbeddingError(describe(e))
    }
  }, [])

  /** stale-while-revalidate：后台补拉的定时器（静默刷新，不转 loading）。 */
  const refetchTimer = useRef<number | null>(null)

  /** 静默补拉一次配置（不转 loading、失败不打扰用户）。 */
  const silentRefetch = useCallback(async () => {
    try {
      const config = await api.listMemoryConfig(false)
      setItems(config.items ?? [])
      setInstallCommand(
        config.installed === false
          ? config.install_command ?? 'uv tool install basic-memory'
          : null,
      )
      setError(null)
    } catch {
      // 后台补拉失败：面板上仍是旧值，不打扰用户。
    }
  }, [])

  /** 服务端返回 refreshing=true（缓存过期、后台正在重跑 bm）时，稍后静默补拉一次。 */
  const scheduleSilentRefetch = useCallback(() => {
    if (refetchTimer.current !== null) window.clearTimeout(refetchTimer.current)
    // 后台重跑 bm 约 1.7 秒（起一次 Python 解释器），3 秒后补拉基本已是新缓存。
    refetchTimer.current = window.setTimeout(() => {
      refetchTimer.current = null
      void silentRefetch()
    }, 3000)
  }, [silentRefetch])

  useEffect(() => {
    return () => {
      if (refetchTimer.current !== null) window.clearTimeout(refetchTimer.current)
    }
  }, [])

  const reload = useCallback(async (refresh = false) => {
    setLoading(true)
    try {
      // 配置是面板的主内容，先单独拉：健康检查（bm doctor）可能因为初始化 / 网络
      // 卡上几十秒，不能让它拖住整块面板一直停在「正在读取」。
      const config = await api.listMemoryConfig(refresh)
      setItems(config.items ?? [])
      // bm 未安装：接口回 installed=false + 安装命令 → 展示安装引导
      setInstallCommand(
        config.installed === false
          ? config.install_command ?? 'uv tool install basic-memory'
          : null,
      )
      setError(null)
      // 缓存过期：本次拿到的是旧值，后台刷新完成后静默补拉新值。
      if (config.refreshing) scheduleSilentRefetch()
    } catch (e) {
      setError(describe(e))
    } finally {
      setLoading(false)
    }
    // 存储位置随后单独拉（只影响「笔记存储位置」卡片）。
    try {
      const info = await api.getMemoryStorage()
      setStorage(info)
      setNotesRootDraft(info.notes_root)
      setStateRootDraft(info.state_root)
    } catch (e) {
      setError(describe(e))
    }
    // 健康检查随后单独拉；失败只影响「存储状态」卡片，不影响配置面板。
    try {
      const h = await api.getMemoryHealth()
      setHealth(h)
    } catch (e) {
      setError(describe(e))
    }
    // 索引状态也在后台拉：首屏不被 7 秒的项目扫描拖住，状态到了自动出现。
    void loadEmbeddingStatus(refresh)
  }, [loadEmbeddingStatus, scheduleSilentRefetch])

  useEffect(() => {
    // 记忆系统是平台级配置（管理员专用）：成员不拉接口，避免必现的 403。
    if (!isAdmin) {
      setLoading(false)
      return
    }
    void reload()
  }, [reload, isAdmin])

  const groups = useMemo(() => {
    const byGroup = new Map<MemoryConfigGroupId, MemoryConfigItem[]>()
    for (const item of items) {
      const group = memoryMetaFor(item.key).group
      const bucket = byGroup.get(group) ?? []
      bucket.push(item)
      byGroup.set(group, bucket)
    }
    return MEMORY_GROUPS.map((group) => ({
      ...group,
      items: (byGroup.get(group.id) ?? []).filter(
        (item) => showAdvanced || !isAdvancedItem(item),
      ),
    })).filter((group) => group.items.length > 0)
  }, [items, showAdvanced])

  const advancedCount = useMemo(
    () => items.filter((item) => isAdvancedItem(item)).length,
    [items],
  )

  /** 首屏先用配置项拼一个摘要；点「检查向量模型」后再用后端实测结果覆盖。 */
  const embeddingSummary = useMemo(() => {
    const values = new Map(items.map((item) => [item.key, item.value]))
    const config = embedding?.config
    return {
      provider: config?.provider ?? values.get('semantic_embedding_provider') ?? '—',
      model: config?.model ?? values.get('semantic_embedding_model') ?? '—',
      apiBase: config?.api_base ?? values.get('semantic_embedding_api_base') ?? '',
      apiKeySet:
        config?.api_key_set ?? Boolean(values.get('semantic_embedding_api_key')),
      dimensions: config?.dimensions ?? values.get('semantic_embedding_dimensions') ?? '',
    }
  }, [items, embedding])

  const startEdit = (item: MemoryConfigItem) => {
    const meta = memoryMetaFor(item.key)
    setEditing(item.key)
    setDraft(memoryDraftValue(meta, item.value))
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
      await reload(true)
    }
  }, [reload])

  const save = async (key: string) => {
    const meta = memoryMetaFor(key)
    const value = draft.trim()
    // 敏感项留空＝保持原值（界面回显的是掩码，空值不能当新密钥写进去）。
    if (!value && isSecretKey(key)) {
      setEditing(null)
      return
    }
    setSaving(true)
    try {
      if (!value) {
        // 文本 / 下拉留空＝恢复默认，比让 bm 校验空字符串更友好。
        await api.unsetMemoryConfig(key)
        setNotice(`「${meta.label}」已恢复默认。修改需重启记忆 MCP 进程后生效。`)
      } else {
        await api.setMemoryConfig(key, value)
        setNotice(`已保存「${meta.label}」。修改需重启记忆 MCP 进程后生效。`)
      }
      setEditing(null)
      await reload()
    } catch (e) {
      setError(describe(e))
    } finally {
      setSaving(false)
    }
  }

  const reset = async (key: string) => {
    const meta = memoryMetaFor(key)
    if (!confirm(`恢复「${meta.label}」为默认值？`)) return
    setSaving(true)
    try {
      await api.unsetMemoryConfig(key)
      setEditing(null)
      setNotice(`「${meta.label}」已恢复默认。修改需重启记忆 MCP 进程后生效。`)
      await reload()
    } catch (e) {
      setError(describe(e))
    } finally {
      setSaving(false)
    }
  }

  /** 保存笔记根目录：已有项目整体迁移进新根目录的布局。 */
  const saveNotesRoot = async () => {
    const target = notesRootDraft.trim()
    if (
      target &&
      storage &&
      target !== storage.notes_root &&
      storage.projects.length > 0 &&
      !confirm(
        `把笔记根目录改到：\n${target}\n\n` +
          `已有 ${storage.projects.length} 个项目会整体迁移到新位置（文件搬移 + 记录更新），` +
          '失败会自动回滚。继续？',
      )
    ) {
      return
    }
    setSavingStorage(true)
    setError(null)
    try {
      const info = await api.setMemoryStorage(target || null)
      setStorage(info)
      setNotesRootDraft(info.notes_root)
      setStateRootDraft(info.state_root)
      setNotice(
        target
          ? `笔记根目录已保存：${info.projects.length} 个项目已按布局迁移（shared/ 与 agents/）。`
          : `已恢复默认笔记根目录：${info.default_notes_root}（已有项目保持原位）`,
      )
    } catch (e) {
      setError(describe(e))
    } finally {
      setSavingStorage(false)
    }
  }

  /** 保存本体目录：迁移 config.json / memory.db / 模型缓存到新位置。 */
  const saveStateRoot = async () => {
    const target = stateRootDraft.trim()
    if (
      target &&
      storage &&
      target !== storage.state_root &&
      !confirm(
        `把知识库本体（配置、索引数据库、模型缓存）迁移到：\n${target}\n\n` +
          '保存后平台会把现有文件复制过去；原目录保留不动，确认新位置可用后可手动删除。继续？',
      )
    ) {
      return
    }
    setSavingState(true)
    setError(null)
    try {
      const info = await api.setMemoryStorage(undefined, target)
      setStorage(info)
      setStateRootDraft(info.state_root)
      setNotesRootDraft(info.notes_root)
      setNotice(
        target
          ? '本体目录已保存：config.json / memory.db / 模型缓存已迁移到新位置（原目录保留）。'
          : '已恢复默认本体目录（文件保持原位，不自动迁移）。',
      )
    } catch (e) {
      setError(describe(e))
    } finally {
      setSavingState(false)
    }
  }

  /** 检查向量模型：配置 / 项目索引状态 + 一次真实向量化（验证云端可用性）。 */
  const checkEmbedding = async () => {
    setCheckingEmbedding(true)
    setError(null)
    try {
      const [statusResult, testResult] = await Promise.allSettled([
        api.getMemoryEmbedding(true),
        api.testMemoryEmbedding(),
      ])
      if (statusResult.status === 'fulfilled') setEmbedding(statusResult.value)
      else setError(describe(statusResult.reason))
      if (testResult.status === 'fulfilled') setEmbeddingTest(testResult.value)
      else setError(describe(testResult.reason))
    } finally {
      setCheckingEmbedding(false)
    }
  }

  /** 重建一个项目的向量索引（会调用云端 embedding，可能产生费用）。 */
  const reindexProject = async (project: string) => {
    if (
      !confirm(
        `重建「${project}」的向量索引？会把该项目所有笔记重新向量化，可能调用云端接口并产生费用。`,
      )
    ) {
      return
    }
    setReindexing(project)
    setReindexLog([])
    setError(null)
    setNotice(null)
    try {
      await api.reindexMemory(project, (event) => {
        if (event.type === 'output' && event.text) {
          setReindexLog((prev) => [...prev, { text: event.text!, level: event.level }])
        }
        if (event.type === 'finished') {
          if (event.ok) setNotice(`「${project}」索引重建完成`)
          else setError(event.error ?? '索引重建失败：请查看输出')
        }
      })
    } catch (e) {
      setError(describe(e))
    } finally {
      setReindexing(null)
      // 重新拉一次真实索引状态（跳过缓存）
      await loadEmbeddingStatus(true)
    }
  }

  /** 用户主动点「运行健康检查」时才跑 bm doctor，避免首屏被 20 秒自检拖住。 */
  const runDeepCheck = async () => {
    setCheckingHealth(true)
    setError(null)
    setNotice(null)
    try {
      const detail = await api.getMemoryHealth(true)
      setHealth(detail)
      setNotice('健康检查完成')
    } catch (e) {
      setError(describe(e))
    } finally {
      setCheckingHealth(false)
    }
  }

  const resetNotesRoot = async () => {
    if (!confirm('恢复默认笔记根目录？已有项目保持在当前位置，不会移动。')) return
    setSavingStorage(true)
    setError(null)
    try {
      const info = await api.setMemoryStorage(null)
      setStorage(info)
      setNotesRootDraft(info.notes_root)
      setStateRootDraft(info.state_root)
      setNotice(`已恢复默认笔记根目录：${info.default_notes_root}（已有项目保持原位）`)
    } catch (e) {
      setError(describe(e))
    } finally {
      setSavingStorage(false)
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

      {/* 笔记存储位置：本体固定，笔记根可配；只影响新建项目 */}
      {storage && (
        <section className="card">
          <div className="card-title">知识库存储位置</div>
          <p className="dim small" style={{ marginTop: -4 }}>
            笔记文件与知识库本体（配置、索引数据库、模型缓存）可以放在同一个父目录下、
            用不同文件夹隔离（例如「知识库/notes」与「知识库/state」）。笔记根目录只影响
            之后新建的项目；本体目录保存时会把现有文件迁移过去。
          </p>
          <div className="field">
            <label className="field-label">本体目录（config.json / memory.db / 模型缓存）</label>
            <div className="row wrap" style={{ gap: 8 }}>
              <input
                className="input mono"
                style={{ flex: 1, minWidth: 220 }}
                value={stateRootDraft}
                onChange={(e) => setStateRootDraft(e.target.value)}
                placeholder={storage.default_state_root}
                disabled={savingState}
              />
              <button
                className="btn primary"
                onClick={() => void saveStateRoot()}
                disabled={savingState}
              >
                {savingState ? '迁移中…' : '保存并迁移'}
              </button>
            </div>
            <span className="field-help">
              当前：
              <code className="mono-sm">{storage.state_root}</code>；默认（bm 安装位置旁的
              <code className="mono-sm">.basic-memory</code>）：
              <code className="mono-sm">{storage.default_state_root}</code>。
              保存会把整个本体复制到新位置（原目录保留），数据库与笔记互为兄弟文件夹、不能重叠。
            </span>
          </div>
          <div className="field">
            <label className="field-label">笔记根目录</label>
            <div className="row wrap" style={{ gap: 8 }}>
              <input
                className="input mono"
                style={{ flex: 1, minWidth: 220 }}
                value={notesRootDraft}
                onChange={(e) => setNotesRootDraft(e.target.value)}
                placeholder={storage.default_notes_root}
                disabled={savingStorage}
              />
              <button
                className="btn primary"
                onClick={() => void saveNotesRoot()}
                disabled={savingStorage}
              >
                {savingStorage ? '迁移中…' : '保存'}
              </button>
              {storage.customized && (
                <button
                  className="btn"
                  onClick={() => void resetNotesRoot()}
                  disabled={savingStorage}
                >
                  恢复默认
                </button>
              )}
            </div>
            <span className="field-help">
              默认：<code className="mono-sm">{storage.default_notes_root}</code>；
              共享库放在 <code className="mono-sm">shared/</code>，
              独立库放在 <code className="mono-sm">agents/agent-&lt;id8&gt;/</code>，
              普通项目放在 <code className="mono-sm">projects/&lt;名&gt;/</code>。
              保存时已有项目会整体迁移到新布局（失败自动回滚）；根目录不能与本体目录重叠。
            </span>
          </div>
          {storage.outside_root_count > 0 && (
            <div className="field">
              <label className="field-label">
                根目录外的项目（{storage.outside_root_count}）
              </label>
              <span className="field-help" style={{ marginBottom: 4 }}>
                这些项目不在当前根目录下（可能由旧设置遗留）。再保存一次笔记根目录即可把它们迁进布局。
              </span>
              <div className="stack" style={{ gap: 4 }}>
                {storage.projects
                  .filter((project) => !project.inside_root)
                  .map((project) => (
                    <div key={project.name} className="row wrap" style={{ gap: 8 }}>
                      <span className="pill">{project.name}</span>
                      <span className="mono-sm dim" style={{ wordBreak: 'break-all' }}>
                        {project.path || '（未记录路径）'}
                      </span>
                    </div>
                  ))}
              </div>
            </div>
          )}
        </section>
      )}

      {/* 存储状态 + 健康检查 */}
      <section className="card">
        <div className="row" style={{ gap: 10, justifyContent: 'space-between' }}>
          <div className="card-title">存储状态</div>
          <button
            className="btn sm"
            onClick={() => void runDeepCheck()}
            disabled={checkingHealth}
          >
            {checkingHealth ? '检查中…' : '运行健康检查'}
          </button>
        </div>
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
          <p className="dim small">
            <span className="spin">◌</span> 正在读取存储状态…
          </p>
        )}
        {health?.doctor && (
          <details style={{ marginTop: 8 }}>
            <summary className="dim small">bm doctor 输出</summary>
            <pre className="mono-sm" style={{ whiteSpace: 'pre-wrap', margin: '8px 0 0' }}>
              {health.doctor}
            </pre>
          </details>
        )}
        <p className="dim small" style={{ marginTop: 8 }}>
          首屏只做轻量检查；点右上角按钮运行 bm doctor（默认跳过 embedding 自检，约 5~6 秒）。
        </p>
      </section>

      {/* 向量模型：配置摘要 + 按需真实探测，避免“填了云端模型但不知道有没有生效” */}
      <section className="card">
        <div className="row" style={{ gap: 10, justifyContent: 'space-between' }}>
          <div className="card-title">向量模型</div>
          <button
            className="btn sm"
            onClick={() => void checkEmbedding()}
            disabled={checkingEmbedding}
          >
            {checkingEmbedding ? '检查中…' : '检查向量模型'}
          </button>
        </div>
        <p className="dim small" style={{ marginTop: -4 }}>
          提供商、模型、API 地址、API 密钥都在下方「语义检索（embedding）」分组里编辑。
          新笔记写入 / 文件变化会自动增量索引；只有更换提供商、模型、维度或 API 地址后，
          旧向量不会自动重算，才需要重建索引（也可以直接在下方项目行点按钮）。
        </p>
        {embeddingSummary.provider.trim().toLowerCase() !== 'fastembed' &&
          embeddingSummary.provider !== '—' &&
          !embeddingSummary.apiKeySet && (
            <div className="banner err" style={{ marginTop: 10 }}>
              当前是云端提供商，但 API 密钥还没配置。请到下方「语义检索（embedding）」分组填写
              「嵌入 API 密钥」。
            </div>
          )}
        {embeddingSummary.apiBase
          .trim()
          .replace(/\/+$/, '')
          .toLowerCase()
          .endsWith('/embeddings') && (
          <div className="banner err" style={{ marginTop: 10 }}>
            API 地址不要带 /embeddings：这里只需要填到 /v1 为止，客户端会自动拼上
            /embeddings，否则会请求成 /embeddings/embeddings 并返回 404。
          </div>
        )}
        <div className="grid">
          <div className="card" style={{ gap: 4 }}>
            <span className="card-section-title">提供商</span>
            <span className="mono-sm">{embeddingSummary.provider}</span>
          </div>
          <div className="card" style={{ gap: 4 }}>
            <span className="card-section-title">模型</span>
            <span className="mono-sm" style={{ wordBreak: 'break-all' }}>
              {embeddingSummary.model}
            </span>
          </div>
          <div className="card" style={{ gap: 4 }}>
            <span className="card-section-title">API 地址</span>
            <span className="mono-sm" style={{ wordBreak: 'break-all' }}>
              {embeddingSummary.apiBase || '官方默认'}
            </span>
          </div>
          <div className="card" style={{ gap: 4 }}>
            <span className="card-section-title">API 密钥</span>
            <span>{embeddingSummary.apiKeySet ? '已配置（掩码）' : '未配置'}</span>
          </div>
          <div className="card" style={{ gap: 4 }}>
            <span className="card-section-title">维度</span>
            <span>{embeddingSummary.dimensions || '使用模型默认值'}</span>
          </div>
        </div>
        {embedding?.config.error && (
          <div className="banner err" style={{ marginTop: 10 }}>
            {embedding.config.error}
          </div>
        )}
        {embeddingTest &&
          (embeddingTest.ok ? (
            <div className="banner ok" style={{ marginTop: 10 }}>
              实测通过：{embeddingTest.model ?? embeddingSummary.model} ·{' '}
              {embeddingTest.dimensions ?? '—'} 维 · {embeddingTest.elapsed_ms ?? '—'} ms
            </div>
          ) : (
            <div className="banner err" style={{ marginTop: 10 }}>
              <div>测试失败：{embeddingTest.error ?? '未知错误'}</div>
              {embeddingTest.hint && <div className="small">{embeddingTest.hint}</div>}
              {embeddingTest.endpoint && (
                <div className="mono-sm" style={{ wordBreak: 'break-all' }}>
                  实际请求：{embeddingTest.endpoint}
                </div>
              )}
            </div>
          ))}
        <div className="field" style={{ marginTop: 10 }}>
          <div className="row" style={{ gap: 10, justifyContent: 'space-between' }}>
            <label className="field-label">项目索引状态</label>
            <button
              className="btn sm ghost"
              onClick={() => void loadEmbeddingStatus(true)}
              disabled={checkingEmbedding || reindexing !== null}
            >
              刷新状态
            </button>
          </div>
          {embeddingError && <div className="banner err">{embeddingError}</div>}
          {!embedding && !embeddingError && (
            <span className="dim small">
              <span className="spin">◌</span> 正在读取各项目索引状态…
            </span>
          )}
          {embedding && (
            <div className="stack" style={{ gap: 6 }}>
              {embedding.projects.length === 0 && (
                <span className="dim small">还没有项目。</span>
              )}
              {embedding.projects.map((project) => {
                const chunks = project.total_chunks ?? 0
                const embeddings = project.total_embeddings ?? 0
                const needsRebuild =
                  project.reindex_recommended || (chunks > 0 && embeddings < chunks)
                return (
                  <div key={project.name} className="stack" style={{ gap: 4 }}>
                    <div className="row wrap" style={{ gap: 8, alignItems: 'center' }}>
                      <span className="pill">{project.name}</span>
                      {project.error ? (
                        <span className="dim small" style={{ color: 'var(--danger, #e5484d)' }}>
                          {project.error}
                        </span>
                      ) : (
                        <span className="dim small">
                          {project.provider ?? '—'} · {project.model ?? '—'} ·{' '}
                          {project.dimensions ?? '默认'} 维；向量 {embeddings} / 块 {chunks}
                        </span>
                      )}
                      {!project.error && (
                        <button
                          className="btn sm"
                          onClick={() => void reindexProject(project.name)}
                          disabled={reindexing !== null}
                        >
                          {reindexing === project.name
                            ? '索引中…'
                            : chunks === 0
                              ? '建立索引'
                              : needsRebuild
                                ? '重建索引'
                                : '重新索引'}
                        </button>
                      )}
                    </div>
                    {!project.error && (
                      <span className="dim small">
                        {project.reindex_recommended
                          ? `建议重建索引：${project.reindex_reason ?? '当前配置与已存向量不一致'}。`
                          : chunks === 0
                            ? '当前项目没有可索引内容（0 块）；检查项目路径下是否有 Markdown 笔记。'
                            : '索引与当前模型一致，无需重建。'}
                      </span>
                    )}
                  </div>
                )
              })}
            </div>
          )}
          {reindexLog.length > 0 && (
            <pre
              className="mono-sm"
              style={{
                whiteSpace: 'pre-wrap',
                margin: '8px 0 0',
                maxHeight: 220,
                overflow: 'auto',
                background: 'var(--bg-hover, rgba(128,128,128,.1))',
                padding: 10,
                borderRadius: 8,
              }}
            >
              {reindexLog.map((line, index) => (
                <span
                  key={index}
                  style={line.level === 'error' ? { color: 'var(--danger, #e5484d)' } : undefined}
                >
                  {line.text}
                  {'\n'}
                </span>
              ))}
              {reindexing && <span className="spin">◌</span>}
            </pre>
          )}
        </div>
      </section>

      {/* 高级配置开关：默认只看常用的十几项，避免 90 个英文 key 劝退 */}
      {advancedCount > 0 && (
        <div className="row wrap" style={{ gap: 8, alignItems: 'center' }}>
          <button className="btn sm" onClick={() => setShowAdvanced((value) => !value)}>
            {showAdvanced ? '隐藏高级配置' : `显示高级配置（${advancedCount}）`}
          </button>
          <button
            className="btn sm ghost"
            onClick={() => void reload(true)}
            disabled={loading}
          >
            刷新配置
          </button>
          <span className="dim small">高级项改错可能影响记忆库，不确定就保持默认。</span>
        </div>
      )}

      {/* 配置分组 */}
      {groups.map((group) => (
        <section className="card" key={group.id}>
          <div className="card-title">{group.label}</div>
          <p className="dim small" style={{ marginTop: -4 }}>{group.description}</p>
          <div className="stack" style={{ gap: 6 }}>
            {group.items.map((item) => {
              const meta = memoryMetaFor(item.key)
              const secret = isSecretKey(item.key)
              const readOnly = item.source === 'env'
              const isEditing = editing === item.key
              const display = memoryValueLabel(meta, item.value)
              const hasOptions = Boolean(meta.options?.length)
              return (
                <div
                  key={item.key}
                  style={{
                    display: 'grid',
                    gridTemplateColumns: 'minmax(0, 1.5fr) minmax(0, 1fr) auto',
                    gap: 10,
                    alignItems: 'center',
                    padding: '8px 0',
                    borderBottom: '1px solid var(--border, rgba(128,128,128,.15))',
                  }}
                >
                  <div className="stack" style={{ gap: 2 }}>
                    <span style={{ fontWeight: 600 }}>
                      {meta.label}
                      {secret && <span className="pill" style={{ marginLeft: 6 }}>敏感</span>}
                      {readOnly && <span className="pill" style={{ marginLeft: 6 }}>环境变量</span>}
                    </span>
                    <span className="mono-sm dim" style={{ wordBreak: 'break-all' }}>
                      {item.key}
                    </span>
                    <span className="dim small">{meta.description}</span>
                    {meta.suggestion && (
                      <span className="dim small">建议：{meta.suggestion}</span>
                    )}
                  </div>
                  {isEditing && !readOnly ? (
                    hasOptions ? (
                      <select
                        className="input"
                        autoFocus
                        value={draft}
                        onChange={(e) => setDraft(e.target.value)}
                      >
                        <option value="">默认（未设置）</option>
                        {draft &&
                          !meta.options?.some((option) => option.value === draft) && (
                            <option value={draft}>{draft}（当前值）</option>
                          )}
                        {meta.options?.map((option) => (
                          <option key={option.value} value={option.value}>
                            {option.label}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        className="input mono"
                        autoFocus
                        type={secret ? 'password' : 'text'}
                        value={draft}
                        placeholder={secret ? '留空＝保持原值' : '留空＝恢复默认'}
                        onChange={(e) => setDraft(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') void save(item.key)
                          if (e.key === 'Escape') setEditing(null)
                        }}
                      />
                    )
                  ) : (
                    <span className="mono-sm" style={{ wordBreak: 'break-all' }}>
                      {display ?? <span className="dim">（未设置）</span>}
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
