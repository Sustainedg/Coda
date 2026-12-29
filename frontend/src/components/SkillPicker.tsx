import { useMemo, useState } from 'react'
import { findSlugConflict, isCrossKernelSkill } from '../lib/skills'
import type { Skill } from '../lib/types'

interface Props {
  skills: Skill[]
  selected: string[]
  onChange: (next: string[]) => void
  /** 目标智能体内核：用于提示「跨内核来源」（不传则不提示） */
  agentTypeId?: string | null
}

/**
 * 技能目录：搜索框 + 勾选列表（展示技能中心全部技能，不限内核）。
 *
 * - 每项显示 `origin_label` 来源徽章；
 * - 与已选技能同目录名（slug）的未选项互斥禁用，提示与哪一项冲突；
 * - 跨内核来源给出温和提示，提醒留意专有工具依赖。
 * 弹层外壳交给两端各自的弹层组件（桌面端 `Modal`、移动端 `MobileSheet`）。
 */
export function SkillPicker({ skills, selected, onChange, agentTypeId }: Props) {
  const [query, setQuery] = useState('')
  const keyword = query.trim().toLowerCase()
  const filtered = useMemo(
    () =>
      keyword
        ? skills.filter((skill) =>
            `${skill.name} ${skill.description ?? ''}`.toLowerCase().includes(keyword),
          )
        : skills,
    [skills, keyword],
  )

  const toggle = (id: string) =>
    onChange(selected.includes(id) ? selected.filter((item) => item !== id) : [...selected, id])

  const visibleIds = filtered.map((skill) => skill.id)
  const conflictOf = (skill: Skill) => findSlugConflict(skill, selected, skills)
  const eligibleVisibleIds = filtered
    .filter((skill) => selected.includes(skill.id) || conflictOf(skill) === null)
    .map((skill) => skill.id)
  const allVisiblePicked =
    eligibleVisibleIds.length > 0 &&
    eligibleVisibleIds.every((id) => selected.includes(id))
  // 「全选」按列表顺序贪心挑：同一 slug 至多选一个，已有同 slug 已选项时跳过其余项。
  const selectableVisibleIds: string[] = []
  const takenSlugs = new Set(
    selected
      .map((id) => skills.find((skill) => skill.id === id)?.slug)
      .filter((slug): slug is string => Boolean(slug)),
  )
  for (const skill of filtered) {
    if (selected.includes(skill.id) || takenSlugs.has(skill.slug)) continue
    takenSlugs.add(skill.slug)
    selectableVisibleIds.push(skill.id)
  }

  return (
    <div className="stack" style={{ gap: 10 }}>
      <input
        className="input"
        autoFocus
        placeholder="搜索技能…"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
      />

      <div className="row wrap" style={{ gap: 8 }}>
        <button
          type="button"
          className="btn sm ghost"
          disabled={eligibleVisibleIds.length === 0}
          onClick={() =>
            onChange(
              allVisiblePicked
                ? selected.filter((id) => !visibleIds.includes(id))
                : [...new Set([...selected, ...selectableVisibleIds])],
            )
          }
        >
          {allVisiblePicked ? '取消全选' : `全选（${selectableVisibleIds.length}）`}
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

      {filtered.length === 0 ? (
        <p className="dim small">{keyword ? '没有匹配的技能。' : '技能中心还没有可用的技能。'}</p>
      ) : (
        <div className="skill-picker">
          {filtered.map((skill) => {
            const picked = selected.includes(skill.id)
            const conflict = conflictOf(skill)
            const cross = isCrossKernelSkill(skill, agentTypeId)
            return (
              <label
                key={skill.id}
                className="skill-option"
                title={conflict ? `与已选「${conflict.name}」目录名同为 ${skill.slug}` : undefined}
              >
                <input
                  type="checkbox"
                  checked={picked}
                  disabled={!picked && conflict !== null}
                  onChange={() => toggle(skill.id)}
                />
                <span className="skill-option-body">
                  <span className="skill-option-name">
                    {skill.name}
                    {skill.origin_label && <span className="pill">{skill.origin_label}</span>}
                    {!skill.available && <span className="pill err">未扫描到</span>}
                  </span>
                  <span className="dim small">{skill.description || '（无描述）'}</span>
                  {conflict && (
                    <span className="dim small" style={{ color: 'var(--danger)' }}>
                      与已选「{conflict.name}」同名冲突
                    </span>
                  )}
                  {cross && (
                    <span className="dim small">
                      来自「{skill.type_name ?? skill.type_id}」，跨内核请留意专有工具依赖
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
