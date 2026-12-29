import { useCallback, useEffect, useMemo, useState } from 'react'
import { api } from '../../lib/api'
import { AgentAvatar } from '../../components/AgentAvatar'
import { CollapsibleGroup } from '../../components/CollapsibleGroup'
import { SkillAssignPanel } from '../../components/SkillAssignPanel'
import { SkillImportForm } from '../../components/SkillImportForm'
import { useExpandMap } from '../../lib/collapse'
import { downloadBlob } from '../../lib/download'
import { SKILL_ORIGIN_OPTIONS, groupSkillsByOrigin } from '../../lib/skills'
import { skillViewMode, toggleSkillViewMode, type SkillViewMode } from '../../lib/skillView'
import type {
  AgentProfile,
  AgentType,
  Skill,
  SkillDetail,
  SkillTransferResult,
} from '../../lib/types'
import { SkillsMarket } from '../../components/SkillsMarket'
import { MarkdownView } from '../../components/MarkdownView'
import { stripFrontmatter } from '../../lib/skillBody'
import { MobileSheet } from '../components/MobileSheet'
import { MobileTopBar } from '../components/MobileTopBar'
import { describeError } from '../util'

/** 技能：本地编目 + 技能市场两个页签；技能只有被智能体分配后才生效。 */
export function MobileSkillsPage() {
  const [tab, setTab] = useState<'local' | 'market'>('local')
  const [marketAssign, setMarketAssign] = useState<SkillDetail | null>(null)
  const [marketAgents, setMarketAgents] = useState<AgentProfile[]>([])
  const [marketTypes, setMarketTypes] = useState<AgentType[]>([])
  const [marketError, setMarketError] = useState<string | null>(null)

  const openMarketAssign = async (skillId: string) => {
    setMarketError(null)
    try {
      const [skill, agentList, typeList] = await Promise.all([
        api.getSkill(skillId),
        api.listAgents(),
        api.agentTypes(),
      ])
      setMarketAgents(agentList)
      setMarketTypes(typeList)
      setMarketAssign(skill)
    } catch (e) {
      setMarketError(describeError(e))
    }
  }

  return (
    <div className="m-page">
      <MobileTopBar title="技能" subtitle="统一编目 · 通过智能体分配生效" />
      <div className="m-page-body">
        <div className="tabs" style={{ marginBottom: 12 }}>
          <button
            className={`tab${tab === 'local' ? ' active' : ''}`}
            onClick={() => setTab('local')}
          >
            本地技能
          </button>
          <button
            className={`tab${tab === 'market' ? ' active' : ''}`}
            onClick={() => setTab('market')}
          >
            技能市场
          </button>
        </div>
        {tab === 'market' ? (
          <>
            {marketError && <div className="banner err">{marketError}</div>}
            <SkillsMarket
              variant="mobile"
              onAssignSkill={(skillId) => openMarketAssign(skillId)}
            />
          </>
        ) : (
          <MobileSkillsLocal />
        )}
      </div>
      {marketAssign && (
        <MobileSheet
          title={`分配「${marketAssign.name}」`}
          onClose={() => setMarketAssign(null)}
        >
          <SkillAssignPanel
            skill={marketAssign}
            agents={marketAgents}
            types={marketTypes}
            onChanged={async () => {
              try {
                const [freshSkill, freshAgents] = await Promise.all([
                  api.getSkill(marketAssign.id),
                  api.listAgents(),
                ])
                setMarketAssign(freshSkill)
                setMarketAgents(freshAgents)
              } catch (e) {
                setMarketError(describeError(e))
              }
            }}
          />
        </MobileSheet>
      )}
    </div>
  )
}

/** 本地技能：统一技能中心视图（平铺 / 按来源分组两种视图切换）。 */
function MobileSkillsLocal() {
  const [skills, setSkills] = useState<Skill[]>([])
  const [query, setQuery] = useState('')
  const [originKind, setOriginKind] = useState('')
  const [selected, setSelected] = useState<SkillDetail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [scanning, setScanning] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [loading, setLoading] = useState(true)
  // 两个弹层：导入（列表顶部）、分配（详情页动作条）
  const [importing, setImporting] = useState(false)
  const [assigning, setAssigning] = useState<SkillDetail | null>(null)
  const [agents, setAgents] = useState<AgentProfile[]>([])
  const [types, setTypes] = useState<AgentType[]>([])
  /** 列表视图：平铺（默认）/ 按来源分组；与桌面端共用偏好。 */
  const [viewMode, setViewMode] = useState<SkillViewMode>(() => skillViewMode())
  /** 分组视图的展开状态（默认折叠：先给目录，要看哪个来源点开哪个）。 */
  const { isExpanded, toggle } = useExpandMap()

  const reload = useCallback(async (params?: { origin_kind?: string; q?: string }) => {
    try {
      // 已卸载的市场技能不该再出现；后端会过滤，这里再兜一层（旧数据里可能还留着失效行）。
      const rows = await api.listSkills(params)
      setSkills(rows.filter((skill) => !(skill.is_market && !skill.available)))
      setError(null)
    } catch (e) {
      setError(describeError(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void reload()
  }, [reload])

  const rescan = async () => {
    setScanning(true)
    setNotice(null)
    try {
      const result = await api.rescanSkills()
      setNotice(
        `扫描完成：新增 ${result.added}、更新 ${result.updated}、` +
          `清理已消失 ${result.removed}（解除分配 ${result.unassigned}）、` +
          `未扫描到 ${result.missing}，共 ${result.total}`,
      )
      await reload({ origin_kind: originKind || undefined, q: query || undefined })
    } catch (e) {
      setError(describeError(e))
    } finally {
      setScanning(false)
    }
  }

  const openDetail = async (skill: Skill) => {
    setError(null)
    try {
      setSelected(await api.getSkill(skill.id))
    } catch (e) {
      setError(describeError(e))
    }
  }

  const deleteSelected = async () => {
    if (!selected) return
    if (
      !confirm(
        `删除技能「${selected.name}」？会移除技能文件并解除所有智能体对它的分配。`,
      )
    ) {
      return
    }
    setDeleting(true)
    setNotice(null)
    try {
      const result = await api.deleteSkill(selected.id)
      setNotice(`已删除「${result.name}」`)
      setSelected(null)
      await reload({ origin_kind: originKind || undefined, q: query || undefined })
    } catch (e) {
      setError(describeError(e))
    } finally {
      setDeleting(false)
    }
  }

  const exportSelected = async () => {
    if (!selected) return
    setExporting(true)
    setNotice(null)
    try {
      const blob = await api.exportSkill(selected.id)
      downloadBlob(blob, `${selected.slug}.zip`)
      setNotice(`已导出「${selected.name}」`)
    } catch (e) {
      setError(describeError(e))
    } finally {
      setExporting(false)
    }
  }

  const openAssign = async () => {
    if (!selected) return
    setError(null)
    try {
      const [agentList, typeList] = await Promise.all([api.listAgents(), api.agentTypes()])
      setAgents(agentList)
      setTypes(typeList)
      setAssigning(selected)
    } catch (e) {
      setError(describeError(e))
    }
  }

  const openImport = async () => {
    setError(null)
    try {
      const [agentList, typeList] = await Promise.all([api.listAgents(), api.agentTypes()])
      setAgents(agentList)
      setTypes(typeList)
      setImporting(true)
    } catch (e) {
      setError(describeError(e))
    }
  }

  const afterTransfer = async (
    action: string,
    result: SkillTransferResult,
  ) => {
    setImporting(false)
    setAssigning(null)
    const assigned = result.assigned_agent_ids?.length ?? 0
    const warnings = result.assign_warnings ?? []
    const assignText = assigned > 0 ? `，并已分配给 ${assigned} 个智能体` : ''
    const warnText = warnings.length
      ? `；${warnings.length} 个智能体被跳过：${warnings
          .map((item) => `${item.agent_name}（${item.reason}）`)
          .join('、')}`
      : ''
    setNotice(
      `${action}「${result.name}」到技能中心${assignText}${warnText}；` +
        '未分配的话仍在「智能体 → 技能」里勾选后生效',
    )
    await reload({ origin_kind: originKind || undefined, q: query || undefined })
    try {
      setSelected(await api.getSkill(result.skill_id))
    } catch (e) {
      // 新技能已经落盘并刷新过列表；详情读不到只是这一步失败，照常提示用户。
      setError(describeError(e))
    }
  }

  // 按来源分组展示（与桌面端共用同一口径）。
  const groups = useMemo(() => groupSkillsByOrigin(skills), [skills])
  const switchView = () => setViewMode((current) => toggleSkillViewMode(current))

  return (
    <div className="stack">
      <div className="row" style={{ gap: 8 }}>
        <span className="dim small" style={{ flex: 1 }}>
          {viewMode === 'flat' ? '技能中心全部技能一张清单' : '按来源分组查看'}
        </span>
        <button className="btn" onClick={() => void rescan()} disabled={scanning}>
          {scanning ? '扫描中…' : '扫描'}
        </button>
        <button
          className="btn"
          onClick={switchView}
          title="平铺：所有技能一张清单；分组：按来源归类查看"
        >
          {viewMode === 'flat' ? '分组' : '平铺'}
        </button>
        <button className="btn primary" onClick={() => void openImport()}>
          导入
        </button>
      </div>
      <div className="stack">
          <input
            className="input"
            value={query}
            placeholder="搜索技能名或说明"
            onChange={(event) => {
              setQuery(event.target.value)
              void reload({ q: event.target.value, origin_kind: originKind || undefined })
            }}
          />
          <select
            className="select"
            value={originKind}
            onChange={(event) => {
              setOriginKind(event.target.value)
              void reload({ origin_kind: event.target.value || undefined, q: query || undefined })
            }}
          >
            {SKILL_ORIGIN_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>

          {error && <div className="banner err">{error}</div>}
          {notice && <div className="banner info">{notice}</div>}

          {loading ? (
            <p className="dim small">正在加载…</p>
          ) : skills.length === 0 ? (
            <div className="m-empty">
              <div className="m-empty-icon">🧩</div>
              <p>没有扫描到技能</p>
              <p className="dim small">点上方「重新扫描」刷新各内核的技能目录。</p>
            </div>
          ) : viewMode === 'flat' ? (
            skills.map((skill) => (
              <button
                key={skill.id}
                className="m-item"
                onClick={() => void openDetail(skill)}
              >
                <span className="m-item-main">
                  <span className="m-item-title">{skill.name}</span>
                  <span className="m-item-sub">{skill.description || '（无描述）'}</span>
                </span>
                <span className="pill">
                  {skill.available ? skill.origin_label : '未扫描到'}
                </span>
                {skill.owner_name && !skill.is_own && (
                  <span className="pill">用户 {skill.owner_name}</span>
                )}
                <span className="m-item-chevron">›</span>
              </button>
            ))
          ) : (
            groups.map((group) => (
              <CollapsibleGroup
                key={group.key}
                title={group.title}
                count={group.items.length}
                expanded={isExpanded(group.key)}
                onToggle={() => toggle(group.key)}
              >
                {group.items.map((skill) => (
                  <button key={skill.id} className="m-item" onClick={() => void openDetail(skill)}>
                    <span className="m-item-main">
                      <span className="m-item-title">{skill.name}</span>
                      <span className="m-item-sub">{skill.description || '（无描述）'}</span>
                    </span>
                    <span className="pill">{skill.available ? skill.origin_label : '未扫描到'}</span>
                    {skill.owner_name && !skill.is_own && (
                      <span className="pill">用户 {skill.owner_name}</span>
                    )}
                    <span className="m-item-chevron">›</span>
                  </button>
                ))}
              </CollapsibleGroup>
            ))
          )}
        </div>

      {selected && (
        <MobileSheet
          full
          title="技能详情"
          onClose={() => setSelected(null)}
          escapeDisabled={Boolean(assigning)}
          footer={
            selected.deletable ? (
              <button
                className="btn danger block"
                onClick={() => void deleteSelected()}
                disabled={deleting}
              >
                {deleting ? '删除中…' : '删除技能'}
              </button>
            ) : undefined
          }
        >
          <div className="m-skill-detail">
            <header className="m-skill-hero">
              <div className="m-skill-kicker">
                <span className="pill brand">{selected.origin_label}</span>
                <span className="m-skill-kernel">
                  {selected.type_id
                    ? (selected.type_name ?? selected.type_id)
                    : 'Coda 技能中心（全内核通用）'}
                </span>
                {!selected.available && <span className="pill err">未扫描到</span>}
              </div>
              <h2 className="m-skill-title">{selected.name}</h2>
              {selected.description && <p className="m-skill-desc">{selected.description}</p>}
              <div className="m-skill-chips">
                <span className="m-skill-chip">{selected.file_count} 个文件</span>
                {selected.owner_name && !selected.is_own && (
                  <span className="m-skill-chip">用户 {selected.owner_name}</span>
                )}
                {selected.version && <span className="m-skill-chip">v{selected.version}</span>}
                {selected.author && <span className="m-skill-chip">作者 {selected.author}</span>}
              </div>
            </header>

            <div className="row wrap" style={{ gap: 8 }}>
              <button
                className="btn sm"
                onClick={() => void exportSelected()}
                disabled={exporting || !selected.available}
              >
                {exporting ? '导出中…' : '导出'}
              </button>
              <button
                className="btn sm"
                onClick={() => void openAssign()}
                disabled={!selected.available}
              >
                分配
              </button>
            </div>

            {selected.note && <div className="banner info">{selected.note}</div>}

            <section className="m-skill-section">
              <div className="m-skill-section-head">
                <h3>使用它的智能体</h3>
                <span>{selected.agents.length}</span>
              </div>
              {selected.agents.length === 0 ? (
                <p className="m-skill-empty">还没有智能体分配这个技能。</p>
              ) : (
                <div className="m-skill-agents">
                  {selected.agents.map((agent) => (
                    <span className="m-skill-agent" key={agent.id}>
                      <span className="m-skill-agent-avatar">
                        <AgentAvatar avatar={agent.avatar} avatarPreset={agent.avatar_preset} agentId={agent.id} />
                      </span>
                      {agent.name}
                    </span>
                  ))}
                </div>
              )}
            </section>

            {selected.when_to_use && (
              <section className="m-skill-section">
                <div className="m-skill-section-head">
                  <h3>适用场景</h3>
                </div>
                <p className="m-skill-text">{selected.when_to_use}</p>
              </section>
            )}

            <section className="m-skill-section">
              <div className="m-skill-section-head">
                <h3>完整描述</h3>
                <span>SKILL.md</span>
              </div>
              {selected.body ? (
                <>
                  <div className="m-skill-body">
                    <MarkdownView text={stripFrontmatter(selected.body)} />
                  </div>
                  {selected.body_truncated && (
                    <p className="m-skill-empty">内容过长，已截断显示。</p>
                  )}
                </>
              ) : (
                <p className="m-skill-empty">（SKILL.md 为空或不可读）</p>
              )}
            </section>

            <section className="m-skill-section">
              <div className="m-skill-section-head">
                <h3>允许的工具</h3>
              </div>
              {selected.allowed_tools.length === 0 ? (
                <p className="m-skill-empty">未声明允许的工具。</p>
              ) : (
                <div className="row wrap" style={{ gap: 6 }}>
                  {selected.allowed_tools.map((tool) => (
                    <span className="pill" key={tool}>
                      {tool}
                    </span>
                  ))}
                </div>
              )}
            </section>

            {selected.files.length > 0 && (
              <section className="m-skill-section">
                <div className="m-skill-section-head">
                  <h3>文件清单</h3>
                  <span>{selected.files.length}</span>
                </div>
                <ul className="m-skill-file-list">
                  {selected.files.map((file) => (
                    <li key={file.path}>
                      <span className="m-skill-file-name">{file.path}</span>
                      <span className="m-skill-file-size">{formatBytes(file.size)}</span>
                    </li>
                  ))}
                </ul>
              </section>
            )}
          </div>
        </MobileSheet>
      )}

      {importing && (
        <MobileSheet title="导入技能" onClose={() => setImporting(false)}>
          <SkillImportForm
            agents={agents}
            types={types}
            onCancel={() => setImporting(false)}
            onImported={(result) => void afterTransfer('已导入', result)}
          />
        </MobileSheet>
      )}

      {assigning && (
        <MobileSheet
          title={`分配「${assigning.name}」`}
          onClose={() => setAssigning(null)}
        >
          <SkillAssignPanel
            skill={assigning}
            agents={agents}
            types={types}
            onChanged={async () => {
              const [freshDetail, freshAgents] = await Promise.all([
                api.getSkill(assigning.id),
                api.listAgents(),
              ])
              setAssigning(freshDetail)
              setSelected(freshDetail)
              setAgents(freshAgents)
              await reload({ origin_kind: originKind || undefined, q: query || undefined })
            }}
          />
        </MobileSheet>
      )}
    </div>
  )
}

function formatBytes(size: number): string {
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}
