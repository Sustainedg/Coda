import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError } from '../lib/api'
import type { MarketSkill, MarketSkillList } from '../lib/types'

/** 排序方式：与后端 `sort_by` 对齐。 */
const SORTS = [
  { value: 'score', label: '综合评分' },
  { value: 'downloads', label: '下载量' },
  { value: 'updated', label: '最近更新' },
  { value: 'stars', label: '收藏数' },
]

const PAGE_SIZE = 24

/**
 * 技能市场：浏览并安装腾讯 SkillHub（skillhub.cn）上的技能。
 *
 * 安装后技能落在**当前用户**的统一技能中心（唯一一份、内核无关），
 * 仍需分配给智能体才会在运行时生效。
 * - 技能页模式：安装成功后可在横幅里点「去分配给智能体」；
 * - 智能体页直装模式（传 `targetAgent`）：未安装时「安装并分配」一步完成，
 *   已安装但未分配时直接「直接分配」（不重复下载），已分配时显示「已分配」。
 */
export function SkillsMarket({
  onInstalled,
  onAssigned,
  onAssignSkill,
  variant = 'desktop',
  targetAgent,
  assignedSkillIds = [],
}: {
  onInstalled?: (message: string) => void | Promise<void>
  onAssigned?: () => void | Promise<void>
  /** 技能页市场模式的快捷入口：点了之后由页面打开分配弹层 */
  onAssignSkill?: (skillId: string, skillName: string) => void | Promise<void>
  variant?: 'desktop' | 'mobile'
  /** 智能体页直装模式：安装 / 分配直接作用于该智能体 */
  targetAgent?: { id: string; name: string }
  /** 直装模式下该智能体当前已分配的技能 id 列表 */
  assignedSkillIds?: string[]
}) {
  const [data, setData] = useState<MarketSkillList | null>(null)
  const [query, setQuery] = useState('')
  const [sortBy, setSortBy] = useState('score')
  const [page, setPage] = useState(1)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [lastInstalled, setLastInstalled] = useState<{ id: string; name: string } | null>(null)
  const [installing, setInstalling] = useState<string | null>(null)
  // 已安装的市场技能：键是 slug（技能中心唯一一行），值是编目行 id（卸载 / 直接分配用）。
  const [installed, setInstalled] = useState<Record<string, string>>({})
  const timer = useRef<number | null>(null)
  const assignedSet = new Set(assignedSkillIds)

  const load = useCallback(
    async (opts: { page: number; keyword: string; sort: string }) => {
      setLoading(true)
      try {
        setData(
          await api.listMarketSkills({
            page: opts.page,
            page_size: PAGE_SIZE,
            sort_by: opts.sort,
            keyword: opts.keyword || undefined,
          }),
        )
        setError(null)
      } catch (e) {
        setError(describe(e))
      } finally {
        setLoading(false)
      }
    },
    [],
  )

  const refreshInstalled = useCallback(async () => {
    try {
      const rows = await api.listSkills({ source_kind: 'market' })
      const map: Record<string, string> = {}
      for (const row of rows) {
        if (!row.available || !row.is_own) continue // 已卸载的 / 别人的 / 共享老技能不算
        // 技能中心唯一一行，按 slug 记一条即可。
        map[row.slug] = row.id
      }
      setInstalled(map)
    } catch {
      // 本地编目读不到不影响浏览市场，静默忽略。
    }
  }, [])

  useEffect(() => {
    void load({ page: 1, keyword: '', sort: 'score' })
    void refreshInstalled()
  }, [load, refreshInstalled])

  const search = (value: string) => {
    setQuery(value)
    if (timer.current) window.clearTimeout(timer.current)
    timer.current = window.setTimeout(() => {
      setPage(1)
      void load({ page: 1, keyword: value, sort: sortBy })
    }, 350)
  }

  const changeSort = (value: string) => {
    setSortBy(value)
    setPage(1)
    void load({ page: 1, keyword: query, sort: value })
  }

  const goto = (next: number) => {
    setPage(next)
    void load({ page: next, keyword: query, sort: sortBy })
  }

  const install = async (skill: MarketSkill) => {
    setInstalling(skill.slug)
    setNotice(null)
    setLastInstalled(null)
    try {
      const result = await api.installMarketSkill({
        slug: skill.slug,
        ...(targetAgent ? { agent_profile_ids: [targetAgent.id] } : {}),
      })
      await refreshInstalled()
      const hint = result.requires_api_key
        ? '（该技能需要第三方 API 密钥，记得在「设置 → 凭据」里配好）'
        : ''
      if (targetAgent) {
        const warning = result.assign_warnings?.find((item) => item.agent_id === targetAgent.id)
        const message = warning
          ? `已安装「${result.name}」到技能中心，但未分配给「${targetAgent.name}」：${warning.reason}`
          : `已安装「${result.name}」并分配给「${targetAgent.name}」${hint}`
        setNotice(message)
        await onInstalled?.(message)
        await onAssigned?.()
      } else {
        const skipped = result.warnings?.length
          ? `（${result.warnings.join('；')}）`
          : ''
        const message =
          `已把「${result.name}」安装到技能中心（唯一一份、可跨内核分配，重新安装即更新）${skipped}` +
          `，请到「智能体 → 技能」分配给智能体后生效${hint}`
        setNotice(message)
        setLastInstalled({ id: result.skill_id, name: result.name })
        await onInstalled?.(message)
      }
      setError(null)
    } catch (e) {
      setError(describe(e))
    } finally {
      setInstalling(null)
    }
  }

  /** 已安装但未分配：直接追加到当前智能体，不重复下载。 */
  const assign = async (skill: MarketSkill) => {
    if (!targetAgent) return
    const skillId = installed[skill.slug]
    if (!skillId) return
    setInstalling(skill.slug)
    setNotice(null)
    try {
      // 追加绑定以服务端已保存的分配为底，不能把页面上未保存的草稿一起提交。
      const fresh = await api.getAgent(targetAgent.id)
      const next = [...new Set([...(fresh.skill_ids ?? []), skillId])]
      await api.setAgentSkills(targetAgent.id, next)
      const message = `已把「${skill.name}」分配给「${targetAgent.name}」`
      setNotice(message)
      await onInstalled?.(message)
      await onAssigned?.()
      setError(null)
    } catch (e) {
      setError(describe(e))
    } finally {
      setInstalling(null)
    }
  }

  const uninstall = async (skill: MarketSkill) => {
    const skillId = installed[skill.slug]
    if (!skillId) return
    setInstalling(skill.slug)
    setNotice(null)
    setLastInstalled(null)
    try {
      await api.uninstallMarketSkill(skillId)
      await refreshInstalled()
      const message = `已从技能中心卸载「${skill.name}」`
      setNotice(message)
      await onInstalled?.(message)
      setError(null)
    } catch (e) {
      setError(describe(e))
    } finally {
      setInstalling(null)
    }
  }

  const header = (
    <div className="row wrap" style={{ gap: 10, alignItems: 'center' }}>
      <input
        className="input"
        style={{ flex: 1, minWidth: 180 }}
        value={query}
        placeholder="搜索腾讯 SkillHub（名称 / 说明）"
        onChange={(e) => search(e.target.value)}
      />
      <select className="select" value={sortBy} onChange={(e) => changeSort(e.target.value)}>
        {SORTS.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
    </div>
  )

  const body = data?.items ?? []

  return (
    <div
      className="stack"
      style={{ padding: variant === 'mobile' ? 0 : '16px 22px', overflow: 'auto' }}
    >
      {header}
      <div className="dim small">
        技能来源：腾讯 SkillHub（skillhub.cn）。装进技能中心后全内核通用（一份文件只存一份，
        重新安装即同步更新）
        {targetAgent
          ? `；在这里可直接安装并分配给「${targetAgent.name}」。`
          : '；安装后到「智能体 → 技能」分配给智能体即可生效，或在智能体页直接导入 / 从市场安装。'}
      </div>
      {error && <div className="banner err">{error}</div>}
      {notice && (
        <div className="banner ok">
          <span>{notice}</span>
          {!targetAgent && lastInstalled && onAssignSkill && (
            <button
              className="btn sm"
              style={{ marginLeft: 8 }}
              onClick={() => void onAssignSkill(lastInstalled.id, lastInstalled.name)}
            >
              去分配给智能体
            </button>
          )}
        </div>
      )}

      {loading ? (
        <p className="dim small">正在加载技能市场…</p>
      ) : body.length === 0 ? (
        <div className="empty">
          <div className="empty-icon">🛒</div>
          <p>没有找到技能。换个关键词试试，或到 skillhub.cn 看看。</p>
        </div>
      ) : (
        <div className={`skills-market-cards ${variant === 'mobile' ? 'stack' : 'grid'}`}>
          {body.map((skill) => {
            const installedId = installed[skill.slug]
            const assignedToTarget = Boolean(
              targetAgent && installedId && assignedSet.has(installedId),
            )
            return (
              <div className="card" key={skill.slug}>
                <div className="card-head">
                  <SkillIcon url={skill.icon_url} name={skill.name} />
                  <div style={{ minWidth: 0 }}>
                    <div className="card-title">{skill.name}</div>
                    <div className="card-sub">
                      {skill.author ? `作者 ${skill.author}` : skill.owner ?? ''}
                    </div>
                  </div>
                  <div className="card-actions">
                    {targetAgent ? (
                      assignedToTarget ? (
                        <span className="pill ok">已分配</span>
                      ) : installedId ? (
                        <button
                          className="btn primary"
                          disabled={installing === skill.slug}
                          onClick={() => void assign(skill)}
                        >
                          {installing === skill.slug ? '分配中…' : '直接分配'}
                        </button>
                      ) : (
                        <button
                          className="btn primary"
                          disabled={installing === skill.slug}
                          onClick={() => void install(skill)}
                        >
                          {installing === skill.slug ? '安装中…' : '安装并分配'}
                        </button>
                      )
                    ) : installedId ? (
                      <button
                        className="btn danger"
                        disabled={installing === skill.slug}
                        onClick={() => void uninstall(skill)}
                      >
                        {installing === skill.slug ? '卸载中…' : '卸载'}
                      </button>
                    ) : (
                      <button
                        className="btn primary"
                        disabled={installing === skill.slug}
                        onClick={() => void install(skill)}
                      >
                        {installing === skill.slug ? '安装中…' : '安装'}
                      </button>
                    )}
                  </div>
                </div>

                <div className="row wrap" style={{ gap: 6 }}>
                  {skill.version && <span className="pill">v{skill.version}</span>}
                  {skill.category && <span className="pill">{skill.category}</span>}
                  <span className="pill">⬇ {formatCount(skill.downloads)}</span>
                  {skill.stars > 0 && <span className="pill">★ {skill.stars}</span>}
                  {skill.verified && <span className="pill ok">官方认证</span>}
                  {skill.security && (
                    <span className={`pill${skill.security.includes('安全') ? ' ok' : ' warn'}`}>
                      {skill.security}
                    </span>
                  )}
                  {skill.requires_api_key && <span className="pill warn">需要 API 密钥</span>}
                </div>

                <p className="card-sub" style={{ marginTop: 6, lineHeight: 1.6 }}>
                  {skill.description || '（无描述）'}
                </p>

                <div className="row" style={{ gap: 10, marginTop: 'auto' }}>
                  <a
                    className="btn ghost"
                    href={skill.url}
                    target="_blank"
                    rel="noreferrer"
                    style={{ marginLeft: 'auto' }}
                  >
                    在市场查看 ↗
                  </a>
                </div>
              </div>
            )
          })}
        </div>
      )}

      <div className="row" style={{ gap: 10, alignItems: 'center' }}>
        <span className="dim small">
          第 {data?.page ?? page} 页 · 共 {formatCount(data?.total ?? 0)} 个技能
        </span>
        <div className="spacer" />
        <button className="btn" disabled={page <= 1 || loading} onClick={() => goto(page - 1)}>
          上一页
        </button>
        <button className="btn" disabled={!data?.has_more || loading} onClick={() => goto(page + 1)}>
          下一页
        </button>
      </div>
    </div>
  )
}

/** 市场技能图标：有图就用图；没图或图挂了退回首字，卡片高度保持一致。 */
function SkillIcon({ url, name }: { url?: string | null; name: string }) {
  const src = normalizeIconUrl(url)
  const [broken, setBroken] = useState(false)

  useEffect(() => setBroken(false), [src])

  if (src && !broken) {
    return (
      <img
        className="skill-icon"
        src={src}
        alt=""
        loading="lazy"
        referrerPolicy="no-referrer"
        onError={() => setBroken(true)}
      />
    )
  }
  return (
    <div className="skill-icon skill-icon-fallback" aria-hidden="true">
      {Array.from(name.trim())[0]?.toUpperCase() || '🧩'}
    </div>
  )
}

/** 市场偶尔给相对路径；统一补成完整地址，`<img>` 才能直接加载。 */
function normalizeIconUrl(url?: string | null): string {
  const value = (url || '').trim()
  if (!value) return ''
  if (value.startsWith('//')) return `https:${value}`
  if (value.startsWith('/')) return `https://skillhub.cn${value}`
  return value
}

function formatCount(value: number): string {
  if (value >= 10000) return `${(value / 10000).toFixed(1)} 万`
  return String(value)
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
