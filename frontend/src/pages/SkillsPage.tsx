import { useEffect, useState } from 'react'
import { api, ApiError } from '../lib/api'
import { CollapsibleGroup } from '../components/CollapsibleGroup'
import { Modal } from '../components/Modal'
import { SkillAssignPanel } from '../components/SkillAssignPanel'
import { SkillImportForm } from '../components/SkillImportForm'
import { useExpandMap } from '../lib/collapse'
import { downloadBlob } from '../lib/download'
import { SKILL_ORIGIN_OPTIONS, groupSkillsByOrigin } from '../lib/skills'
import { skillViewMode, toggleSkillViewMode, type SkillViewMode } from '../lib/skillView'
import type {
  AgentProfile,
  AgentType,
  Skill,
  SkillDetail,
  SkillTransferResult,
} from '../lib/types'
import { AgentAvatar } from '../components/AgentAvatar'
import { SkillsMarket } from '../components/SkillsMarket'
import { MarkdownView } from '../components/MarkdownView'
import { stripFrontmatter } from '../lib/skillBody'

/**
 * 技能页：统一技能中心。内核自带、用户自制（导入）与市场安装的技能都汇进同一张目录，
 * 每个技能只有唯一一行（内核无关），可跨内核直接分配给智能体；这里负责查看、导入 / 导出、
 * 分配与重新扫描。
 *
 * 列表有两种视图（右上角切换，记忆在 localStorage）：
 * - 平铺（默认）：所有技能一张清单；
 * - 按来源分组：按自制 / 技能市场 / 各内核自带与插件 / 宿主机共享归类，默认折叠、点开看。
 */
export function SkillsPage() {
  const [tab, setTab] = useState<'local' | 'market'>('local')
  const [skills, setSkills] = useState<Skill[]>([])
  const [query, setQuery] = useState('')
  const [originKind, setOriginKind] = useState('')
  const [selected, setSelected] = useState<string | null>(null)
  const [detail, setDetail] = useState<SkillDetail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [scanning, setScanning] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [exporting, setExporting] = useState(false)
  // 两个弹层：导入（列表顶部）、分配（详情右上角）
  const [importing, setImporting] = useState(false)
  const [assigning, setAssigning] = useState<SkillDetail | null>(null)
  const [agents, setAgents] = useState<AgentProfile[]>([])
  const [types, setTypes] = useState<AgentType[]>([])
  /** 列表视图：平铺 / 按来源分组（记忆在 localStorage，默认平铺）。 */
  const [viewMode, setViewMode] = useState<SkillViewMode>(() => skillViewMode())
  /** 按来源分组视图的展开状态（默认折叠：先给目录，要看谁点开谁）。 */
  const { isExpanded, toggle } = useExpandMap()

  const reload = async (params?: { origin_kind?: string; q?: string }) => {
    try {
      // 已卸载的市场技能不该再出现；后端会过滤，这里再兜一层（旧数据里可能还留着失效行）。
      const rows = await api.listSkills(params)
      setSkills(rows.filter((skill) => !(skill.is_market && !skill.available)))
      setError(null)
    } catch (e) {
      setError(describe(e))
    }
  }

  useEffect(() => {
    void reload()
  }, [])

  useEffect(() => {
    if (!selected) {
      setDetail(null)
      return
    }
    let cancelled = false
    api
      .getSkill(selected)
      .then((data) => {
        if (!cancelled) setDetail(data)
      })
      .catch((e) => {
        if (!cancelled) setError(describe(e))
      })
    return () => {
      cancelled = true
    }
  }, [selected])

  const rescan = async () => {
    setScanning(true)
    try {
      const result = await api.rescanSkills()
      const summary =
        `扫描完成：新增 ${result.added} · 更新 ${result.updated} · ` +
        `清理已消失 ${result.removed}（解除分配 ${result.unassigned}） · ` +
        `未扫描到 ${result.missing} · 共 ${result.total}`
      setNotice(summary)
      await reload({ origin_kind: originKind || undefined, q: query || undefined })
    } catch (e) {
      setError(describe(e))
    } finally {
      setScanning(false)
    }
  }

  const applyFilter = async (next: { origin_kind?: string; q?: string }) => {
    await reload(next)
    if (selected && !skills.length) setSelected(null)
  }

  const removeSkill = async (skill: SkillDetail) => {
    if (
      !confirm(
        `删除技能「${skill.name}」？会移除技能文件并解除所有智能体对它的分配。`,
      )
    ) {
      return
    }
    setDeleting(true)
    setNotice(null)
    try {
      const result = await api.deleteSkill(skill.id)
      setNotice(`已删除「${result.name}」`)
      setSelected(null)
      setDetail(null)
      await reload({ origin_kind: originKind || undefined, q: query || undefined })
    } catch (e) {
      setError(describe(e))
    } finally {
      setDeleting(false)
    }
  }

  const exportSkill = async (skill: SkillDetail) => {
    setExporting(true)
    setNotice(null)
    setError(null)
    try {
      const blob = await api.exportSkill(skill.id)
      downloadBlob(blob, `${skill.slug}.zip`)
      setNotice(`已导出「${skill.name}」`)
    } catch (e) {
      setError(describe(e))
    } finally {
      setExporting(false)
    }
  }

  const openAssign = async (skill: SkillDetail) => {
    setError(null)
    try {
      const [agentList, typeList] = await Promise.all([api.listAgents(), api.agentTypes()])
      setAgents(agentList)
      setTypes(typeList)
      setAssigning(skill)
    } catch (e) {
      setError(describe(e))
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
      setError(describe(e))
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
    setSelected(result.skill_id)
  }

  const groups = groupSkillsByOrigin(skills)
  const switchView = () => {
    setViewMode((current) => toggleSkillViewMode(current))
    setSelected(null)
  }

  return (
    <>
      <header className="page-header">
        <div>
          <h1 className="page-title">技能</h1>
          <p className="page-desc">
            统一技能中心：内核自带技能全平台共享，导入与市场安装的技能属于你自己的技能库，
            每个技能只有唯一一份（内核无关），可跨内核直接分配给智能体并在运行时生效；
            管理员可以查看全部用户的技能库。
          </p>
        </div>
        <div className="spacer" />
        <div className="tabs">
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
        {tab === 'local' && (
          <>
          <input
            className="input"
            style={{ maxWidth: 220 }}
            value={query}
            placeholder="搜索技能名或说明"
            onChange={(e) => {
              setQuery(e.target.value)
              void applyFilter({ q: e.target.value, origin_kind: originKind || undefined })
            }}
          />
          <select
            className="select"
            style={{ maxWidth: 170 }}
            value={originKind}
            onChange={(e) => {
              setOriginKind(e.target.value)
              void applyFilter({ origin_kind: e.target.value || undefined, q: query || undefined })
            }}
          >
            {SKILL_ORIGIN_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
          <button className="btn" onClick={() => void rescan()} disabled={scanning}>
            {scanning ? '扫描中…' : '重新扫描'}
          </button>
          <button
            className="btn"
            onClick={switchView}
            title="平铺：所有技能一张清单；分组：按来源归类查看"
          >
            {viewMode === 'flat' ? '按来源分组' : '平铺显示'}
          </button>
          <button
            className="btn primary"
            onClick={() => void openImport()}
            title="把自己的技能压缩包导入技能中心"
          >
            导入技能
          </button>
          </>
        )}
      </header>

      {tab === 'market' ? (
        <SkillsMarket
          onInstalled={async (message) => {
            setNotice(message)
            await reload({ origin_kind: originKind || undefined, q: query || undefined })
          }}
          onAssignSkill={async (skillId) => {
            setError(null)
            try {
              const [skill, agentList, typeList] = await Promise.all([
                api.getSkill(skillId),
                api.listAgents(),
                api.agentTypes(),
              ])
              setAgents(agentList)
              setTypes(typeList)
              setSelected(skillId)
              setDetail(skill)
              setAssigning(skill)
            } catch (e) {
              setError(describe(e))
            }
          }}
        />
      ) : (
      <div className="skill-shell">
        <div className="skill-list">
          {error && <div className="banner err">{error}</div>}
          {notice && <div className="banner ok">{notice}</div>}
          {skills.length === 0 && !error && (
            <div className="empty">
              <div className="empty-icon">🧩</div>
              <p>没有扫描到技能。点右上角「重新扫描」试试。</p>
            </div>
          )}
          {viewMode === 'flat' ? (
            skills.map((skill) => (
              <div
                key={skill.id}
                className={`chat-item${skill.id === selected ? ' active' : ''}`}
                onClick={() => setSelected(skill.id)}
              >
                <div className="chat-item-title">{skill.name}</div>
                <div className="chat-item-meta">
                  <span className={`pill${skill.available ? '' : ' err'}`}>
                    {skill.available ? skill.origin_label : '未扫描到'}
                  </span>
                  {skill.owner_name && !skill.is_own && (
                    <span className="pill">用户 {skill.owner_name}</span>
                  )}
                  {skill.used_by_agents > 0 && (
                    <span className="pill brand">被 {skill.used_by_agents} 个智能体使用</span>
                  )}
                </div>
              </div>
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
                <div
                  key={skill.id}
                  className={`chat-item${skill.id === selected ? ' active' : ''}`}
                  onClick={() => setSelected(skill.id)}
                >
                  <div className="chat-item-title">{skill.name}</div>
                  <div className="chat-item-meta">
                    <span className={`pill${skill.available ? '' : ' err'}`}>
                      {skill.available ? skill.origin_label : '未扫描到'}
                    </span>
                    {skill.owner_name && !skill.is_own && (
                      <span className="pill">用户 {skill.owner_name}</span>
                    )}
                    {skill.used_by_agents > 0 && (
                      <span className="pill brand">被 {skill.used_by_agents} 个智能体使用</span>
                    )}
                  </div>
                </div>
              ))}
            </CollapsibleGroup>
          ))
          )}
        </div>

        <div className="skill-pane">
          {detail ? (
            <SkillDetailPane
              skill={detail}
              deleting={deleting}
              exporting={exporting}
              onExport={() => void exportSkill(detail)}
              onAssign={() => void openAssign(detail)}
              onDelete={() => void removeSkill(detail)}
            />
          ) : (
            <div className="empty">
              <div className="empty-icon">📖</div>
              <p>左侧选择一个技能，查看它的完整描述。</p>
            </div>
          )}
        </div>
      </div>
      )}

      {importing && (
        <Modal title="导入技能" onClose={() => setImporting(false)}>
          <SkillImportForm
            agents={agents}
            types={types}
            onCancel={() => setImporting(false)}
            onImported={(result) => void afterTransfer('已导入', result)}
          />
        </Modal>
      )}

      {assigning && (
        <Modal title={`分配「${assigning.name}」`} onClose={() => setAssigning(null)}>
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
              setDetail(freshDetail)
              setAgents(freshAgents)
              await reload({ origin_kind: originKind || undefined, q: query || undefined })
            }}
          />
        </Modal>
      )}
    </>
  )
}

function SkillDetailPane({
  skill,
  deleting,
  exporting,
  onExport,
  onAssign,
  onDelete,
}: {
  skill: SkillDetail
  deleting: boolean
  exporting: boolean
  onExport: () => void
  onAssign: () => void
  onDelete: () => void
}) {
  const kernel = skill.type_id
    ? (skill.type_name ?? skill.type_id)
    : 'Coda 技能中心（全内核通用）'
  const sourceText = skill.type_id
    ? `${skill.origin_label}（来源内核：${skill.type_name ?? skill.type_id}）`
    : `${skill.origin_label} · Coda 技能中心（全内核通用）`
  return (
    <div className="skill-detail">
      <header className="skill-detail-hero">
        <div className="skill-detail-hero-top">
          <div className="skill-detail-eyebrow">
            <span className="pill brand">{skill.origin_label}</span>
            <span className="skill-detail-kernel">{kernel}</span>
            {!skill.available && <span className="pill err">未扫描到</span>}
          </div>
          <div className="skill-detail-buttons">
            <button
              className="btn sm"
              onClick={onExport}
              disabled={exporting || !skill.available}
              title="把技能目录打包成 zip 下载"
            >
              {exporting ? '导出中…' : '导出'}
            </button>
            <button
              className="btn sm"
              onClick={onAssign}
              disabled={!skill.available}
              title="把这个技能分配给支持技能的智能体"
            >
              分配
            </button>
            {skill.deletable && (
              <button
                className="btn sm danger"
                onClick={onDelete}
                disabled={deleting}
                title="会删除它的源目录，并解除所有智能体对它的分配"
              >
                {deleting ? '删除中…' : '删除'}
              </button>
            )}
          </div>
        </div>
        <h2 className="skill-detail-title">{skill.name}</h2>
        {skill.description && <p className="skill-detail-desc">{skill.description}</p>}
        <div className="skill-detail-chips">
          <span className="skill-chip">
            {skill.file_count} 个文件 · {formatBytes(skill.total_bytes)}
          </span>
          <span className="skill-chip">{skill.origin_label}</span>
          <span className="skill-chip">
            {skill.agents.length > 0 ? `被 ${skill.agents.length} 个智能体使用` : '尚未分配'}
          </span>
          {skill.version && <span className="skill-chip">v{skill.version}</span>}
          {skill.author && <span className="skill-chip">作者 {skill.author}</span>}
          {skill.is_market && skill.source_url && (
            <a className="skill-chip skill-chip-link" href={skill.source_url} target="_blank" rel="noreferrer">
              去腾讯 SkillHub 查看 ↗
            </a>
          )}
        </div>
      </header>

      {skill.note && <div className="banner info">{skill.note}</div>}

      <div className="skill-detail-columns">
        <section className="skill-detail-card">
          <div className="skill-detail-card-head">
            <h3 className="skill-detail-card-title">使用它的智能体</h3>
            <span className="skill-detail-count">{skill.agents.length}</span>
          </div>
          {skill.agents.length > 0 ? (
            <div className="skill-detail-agents">
              {skill.agents.map((agent) => (
                <span className="skill-agent" key={agent.id}>
                  <AgentAvatar avatar={agent.avatar} avatarPreset={agent.avatar_preset} agentId={agent.id} size={22} className="skill-agent-avatar" />
                  <span className="skill-agent-name">{agent.name}</span>
                </span>
              ))}
            </div>
          ) : (
            <p className="skill-detail-empty">尚未分配给任何智能体，当前不会被使用。</p>
          )}
        </section>

        <section className="skill-detail-card">
          <div className="skill-detail-card-head">
            <h3 className="skill-detail-card-title">基本信息</h3>
          </div>
          <dl className="skill-detail-kv">
            <dt>来源</dt>
            <dd>{sourceText}</dd>
            <dt>所属用户</dt>
            <dd>{skill.owner_name || (skill.owner_id ? '其他用户' : '全平台共享')}</dd>
            <dt>来源分类</dt>
            <dd>{skill.source_label}</dd>
            <dt>版本</dt>
            <dd>{skill.version || '—'}</dd>
            <dt>作者</dt>
            <dd>{skill.author || '—'}</dd>
            <dt>标识</dt>
            <dd className="mono-sm">{skill.id}</dd>
          </dl>
        </section>
      </div>

      <section className="skill-detail-card">
        <div className="skill-detail-card-head">
          <h3 className="skill-detail-card-title">完整描述</h3>
          <span className="skill-detail-card-sub">SKILL.md</span>
        </div>
        {skill.body ? (
          <>
            <div className="skill-detail-body">
              <MarkdownView text={stripFrontmatter(skill.body)} />
            </div>
            {skill.body_truncated && (
              <p className="skill-detail-empty">内容过长，已截断显示。</p>
            )}
          </>
        ) : (
          <p className="skill-detail-empty">（SKILL.md 为空或不可读）</p>
        )}
      </section>

      {skill.when_to_use && (
        <section className="skill-detail-card">
          <div className="skill-detail-card-head">
            <h3 className="skill-detail-card-title">适用场景</h3>
          </div>
          <p className="skill-detail-text">{skill.when_to_use}</p>
        </section>
      )}

      <div className="skill-detail-columns">
        <section className="skill-detail-card">
          <div className="skill-detail-card-head">
            <h3 className="skill-detail-card-title">来源目录</h3>
          </div>
          <dl className="skill-detail-kv">
            <dt>路径</dt>
            <dd className="mono-sm skill-detail-path">{skill.path}</dd>
            <dt>内容指纹</dt>
            <dd className="mono-sm">{skill.fingerprint || '—'}</dd>
            <dt>文件数</dt>
            <dd>
              {skill.file_count} 个 · {formatBytes(skill.total_bytes)}
            </dd>
          </dl>
        </section>

        <section className="skill-detail-card">
          <div className="skill-detail-card-head">
            <h3 className="skill-detail-card-title">允许的工具</h3>
          </div>
          {skill.allowed_tools.length > 0 ? (
            <div className="chips">
              {skill.allowed_tools.map((tool) => (
                <span className="pill mono-sm" key={tool}>
                  {tool}
                </span>
              ))}
            </div>
          ) : (
            <p className="skill-detail-empty">未声明允许的工具。</p>
          )}
        </section>
      </div>

      {skill.files.length > 0 && (
        <section className="skill-detail-card">
          <div className="skill-detail-card-head">
            <h3 className="skill-detail-card-title">文件清单</h3>
            <span className="skill-detail-count">{skill.files.length}</span>
          </div>
          <ul className="skill-file-list">
            {skill.files.map((file) => (
              <li key={file.path}>
                <span className="skill-file-name">{file.path}</span>
                <span className="skill-file-size">{formatBytes(file.size)}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  )
}

function formatBytes(size: number): string {
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
