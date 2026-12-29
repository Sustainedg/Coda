import { useMemo, useState } from 'react'
import { api, ApiError } from '../lib/api'
import { getStoredUser } from '../lib/auth'
import type { AgentProfile, AgentType, SkillTransferResult } from '../lib/types'
import { MAX_SKILL_ARCHIVE_BYTES, readFileAsBase64, validateSkillArchive } from '../lib/skillFiles'

/**
 * 导入技能表单（两端共用）：选择一个 zip 压缩包，导入到当前用户的统一技能中心。
 *
 * - 在技能页打开时：可选勾选「导入后立即分配给智能体」（只列支持技能的内核，不限内核）；
 * - 在智能体页打开时（传 `targetAgent`）：标题 / 提示写明「导入并直接分配给该智能体」，
 *   提交时自动带上 `agent_profile_ids`。
 * 弹层外壳交给两端各自的组件（桌面端 `Modal`、移动端 `MobileSheet`），这里只负责表单本身。
 */
export function SkillImportForm({
  onImported,
  onCancel,
  targetAgent,
  agents,
  types,
}: {
  onImported: (result: SkillTransferResult) => void | Promise<void>
  onCancel: () => void
  targetAgent?: { id: string; name: string }
  agents?: AgentProfile[]
  types?: AgentType[]
}) {
  const [file, setFile] = useState<File | null>(null)
  const [selectedAgents, setSelectedAgents] = useState<string[]>([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const capableTypeIds = useMemo(
    () => new Set((types ?? []).filter((item) => item.capabilities.skills).map((item) => item.id)),
    [types],
  )
  const selectableAgents = useMemo(() => {
    if (targetAgent || !agents || !types) return []
    const currentUserId = getStoredUser()?.id
    return agents.filter((agent) => {
      if (!capableTypeIds.has(agent.type_id)) return false
      // 用户技能库按用户隔离：已登录时只列自己的智能体，避免勾了也会被后端跳过。
      return !currentUserId || agent.owner_id === currentUserId
    })
  }, [agents, types, targetAgent, capableTypeIds])

  const toggleAgent = (id: string) =>
    setSelectedAgents((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id],
    )

  const submit = async () => {
    if (!file) {
      setError('请先选择一个技能压缩包')
      return
    }
    const invalid = validateSkillArchive(file)
    if (invalid) {
      setError(invalid)
      return
    }
    setBusy(true)
    setError(null)
    try {
      const content_base64 = await readFileAsBase64(file)
      const agentProfileIds = targetAgent ? [targetAgent.id] : selectedAgents
      const result = await api.importSkill({
        name: file.name,
        content_base64,
        ...(agentProfileIds.length > 0 ? { agent_profile_ids: agentProfileIds } : {}),
      })
      await onImported(result)
    } catch (e) {
      setError(describe(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="stack" style={{ gap: 14 }}>
      {targetAgent ? (
        <div className="banner info">
          导入并直接分配给「{targetAgent.name}」；技能会先进入技能中心，再追加绑定到该智能体。
        </div>
      ) : (
        <div className="banner info">
          技能会解压到当前用户的技能中心（全内核通用，一份文件只存一份）；导入后仍可再分配给智能体。
        </div>
      )}

      <label className="field">
        <span className="field-label">技能压缩包</span>
        <input
          className="input"
          type="file"
          accept=".zip,application/zip"
          disabled={busy}
          onChange={(event) => {
            setFile(event.target.files?.[0] ?? null)
            setError(null)
          }}
        />
        <span className="field-help">
          支持 .zip，包内需要有 SKILL.md（推荐放一层同名目录）。单个技能不超过{' '}
          {MAX_SKILL_ARCHIVE_BYTES / 1024 / 1024} MB。
        </span>
      </label>

      {!targetAgent && selectableAgents.length > 0 && (
        <div className="field">
          <span className="field-label">导入后立即分配给智能体（可选，可多选）</span>
          <div className="skill-picker">
            {selectableAgents.map((agent) => {
              const type = (types ?? []).find((item) => item.id === agent.type_id)
              return (
                <label key={agent.id} className="skill-option">
                  <input
                    type="checkbox"
                    checked={selectedAgents.includes(agent.id)}
                    disabled={busy}
                    onChange={() => toggleAgent(agent.id)}
                  />
                  <span className="skill-option-body">
                    <span className="skill-option-name">
                      {agent.name}
                      <span className="pill">{type?.name ?? agent.type_name ?? agent.type_id}</span>
                    </span>
                    <span className="dim small">{agent.tagline || '（无备注）'}</span>
                  </span>
                </label>
              )
            })}
          </div>
          <span className="field-help">
            只列出所属内核支持技能的智能体；同目录名冲突的智能体会被跳过并在完成后提示。
          </span>
        </div>
      )}

      {error && <div className="banner err">{error}</div>}

      <div className="row" style={{ gap: 9, justifyContent: 'flex-end' }}>
        <button className="btn ghost" onClick={onCancel} disabled={busy}>
          取消
        </button>
        <button className="btn primary" onClick={() => void submit()} disabled={busy}>
          {busy ? '导入中…' : targetAgent ? '导入并分配' : '导入技能'}
        </button>
      </div>
    </div>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
