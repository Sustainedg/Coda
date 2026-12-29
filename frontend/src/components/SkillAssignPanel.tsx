import { useState } from 'react'
import { api, ApiError } from '../lib/api'
import { isCrossKernelSkill } from '../lib/skills'
import type { AgentProfile, AgentType, SkillDetail } from '../lib/types'
import { AgentAvatar } from './AgentAvatar'

/**
 * 「把这个技能分配给哪些智能体」的勾选面板（两端共用）。
 *
 * 统一技能中心支持跨内核直接分配：只要智能体所属内核声明了 `capabilities.skills`，
 * 不论技能来自哪里都可以勾选；同目录名冲突由后端 422 拦截并在顶部横幅清晰展示。
 */
export function SkillAssignPanel({
  skill,
  agents,
  types,
  onChanged,
}: {
  skill: SkillDetail
  agents: AgentProfile[]
  types: AgentType[]
  onChanged: () => Promise<void>
}) {
  const [picked, setPicked] = useState<string[]>(skill.agents.map((agent) => agent.id))
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const typeById = new Map(types.map((item) => [item.id, item]))
  const candidates = agents.filter((agent) => {
    if (!typeById.get(agent.type_id)?.capabilities.skills) return false
    // 用户技能库按用户隔离：管理员也不能把某个用户的技能分配给别人的智能体。
    if (skill.owner_id && agent.owner_id !== skill.owner_id) return false
    return true
  })
  const others = agents.length - candidates.length
  const kernelName = (typeId: string) =>
    typeById.get(typeId)?.name ?? agents.find((agent) => agent.type_id === typeId)?.type_name ?? typeId

  const toggle = async (agent: AgentProfile) => {
    const on = !picked.includes(agent.id)
    const next = on
      ? [...new Set([...agent.skill_ids, skill.id])]
      : agent.skill_ids.filter((id) => id !== skill.id)
    setBusy(agent.id)
    setError(null)
    try {
      await api.setAgentSkills(agent.id, next)
      setPicked((prev) =>
        on ? [...new Set([...prev, agent.id])] : prev.filter((id) => id !== agent.id),
      )
      await onChanged()
    } catch (e) {
      setError(describe(e))
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="stack" style={{ gap: 10 }}>
      {error && <div className="banner err">{error}</div>}
      <p className="dim small">
        勾选即生效：分配后这些智能体下一次运行就会加载这个技能，取消勾选则立即解除。
        技能中心支持跨内核直接分配，只要目标内核支持技能即可。
      </p>
      {candidates.length === 0 ? (
        <p className="dim small">
          还没有所属内核支持技能的智能体可以分配。
        </p>
      ) : (
        <div className="skill-picker">
          {candidates.map((agent) => (
            <label key={agent.id} className="skill-option">
              <input
                type="checkbox"
                checked={picked.includes(agent.id)}
                disabled={busy === agent.id}
                onChange={() => void toggle(agent)}
              />
              <span className="skill-option-body">
                <span className="skill-option-name">
                  <AgentAvatar
                    avatar={agent.avatar}
                    avatarPreset={agent.avatar_preset}
                    avatarFile={agent.avatar_file}
                    agentId={agent.id}
                    size={16}
                    className="agent-avatar-inline"
                  />{' '}
                  {agent.name}
                  <span className="pill">{kernelName(agent.type_id)}</span>
                  {isCrossKernelSkill(skill, agent.type_id) && (
                    <span className="pill warn" title="技能来自其它内核，请留意专有工具依赖">
                      跨内核来源
                    </span>
                  )}
                </span>
                <span className="dim small">{agent.tagline || '（无备注）'}</span>
              </span>
            </label>
          ))}
        </div>
      )}
      {others > 0 && (
        <span className="field-help">
          另有 {others} 个智能体因所属内核不支持技能或归属不同，无法分配。
        </span>
      )}
    </div>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
