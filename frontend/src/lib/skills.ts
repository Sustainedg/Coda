import type { Skill, SkillOriginKind } from './types'

/** 来源筛选选项（全部来源 + 五类正交来源）；桌面端与移动端共用同一份口径。 */
export const SKILL_ORIGIN_OPTIONS: { value: string; label: string }[] = [
  { value: '', label: '全部来源' },
  { value: 'custom', label: '自制技能' },
  { value: 'market', label: '腾讯 SkillHub' },
  { value: 'kernel_bundled', label: '内核自带' },
  { value: 'kernel_plugin', label: '内核插件' },
  { value: 'host_shared', label: '宿主机共享' },
]

const ORIGIN_ORDER: SkillOriginKind[] = [
  'custom',
  'market',
  'kernel_bundled',
  'kernel_plugin',
  'host_shared',
]

export interface SkillOriginGroup {
  key: string
  kind: SkillOriginKind
  title: string
  items: Skill[]
}

/**
 * 判断某技能是否与已选集合中的另一技能撞目录名（slug）。
 *
 * 同一智能体 / 同一协作节点不能同时分配两个目录名相同的技能，
 * 否则物化到隔离目录时会互相覆盖；返回冲突的另一份技能，没有则返回 null。
 */
export function findSlugConflict(
  skill: Skill,
  selectedIds: string[],
  allSkills: Skill[],
): Skill | null {
  for (const id of selectedIds) {
    if (id === skill.id) continue
    const other = allSkills.find((item) => item.id === id)
    if (other && other.slug === skill.slug) return other
  }
  return null
}

/** 技能是否来自其它内核（来源内核非空且与目标智能体内核不同）。 */
export function isCrossKernelSkill(skill: Skill, agentTypeId?: string | null): boolean {
  if (!skill.type_id || !agentTypeId) return false
  return skill.type_id !== agentTypeId
}

/**
 * 按来源分组（取代旧的按内核展开分组）：自制技能 / 技能市场 / 各内核自带 / 插件 / 宿主机。
 * 分组顺序固定，同一来源内核内的技能保持输入顺序。
 */
export function groupSkillsByOrigin(skills: Skill[]): SkillOriginGroup[] {
  const groups: SkillOriginGroup[] = []
  const buckets = new Map<string, SkillOriginGroup>()
  for (const skill of skills) {
    const kind: SkillOriginKind = skill.origin_kind || 'host_shared'
    const key =
      kind === 'custom' || kind === 'market' ? kind : `${kind}:${skill.type_id ?? ''}`
    let group = buckets.get(key)
    if (!group) {
      group = {
        key,
        kind,
        title: skill.origin_label || fallbackTitle(kind, skill),
        items: [],
      }
      buckets.set(key, group)
      groups.push(group)
    }
    group.items.push(skill)
  }
  return groups.sort((left, right) => {
    const rank = ORIGIN_ORDER.indexOf(left.kind) - ORIGIN_ORDER.indexOf(right.kind)
    return rank !== 0 ? rank : left.title.localeCompare(right.title, 'zh')
  })
}

function fallbackTitle(kind: SkillOriginKind, skill: Skill): string {
  const kernel = skill.type_name ?? skill.type_id ?? '内核'
  if (kind === 'custom') return '自制技能'
  if (kind === 'market') return '腾讯 SkillHub'
  if (kind === 'kernel_bundled') return `${kernel} 自带`
  if (kind === 'kernel_plugin') return `${kernel} 插件`
  return `${kernel} 宿主机`
}
