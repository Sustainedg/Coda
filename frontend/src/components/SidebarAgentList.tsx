import { useCallback, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api, ApiError } from '../lib/api'
import { useAutoRefresh } from '../lib/useAutoRefresh'
import { AgentAvatar } from './AgentAvatar'
import type { AgentProfile } from '../lib/types'

/** 上一次拉到的智能体清单缓存：刷新页面后先同步渲染这份，再等网络回来对齐（秒显示）。 */
const CACHE_KEY = 'coda.sidebar-agents'

function readCache(): AgentProfile[] {
  try {
    const raw = localStorage.getItem(CACHE_KEY)
    const parsed = raw ? (JSON.parse(raw) as AgentProfile[]) : []
    return Array.isArray(parsed) ? parsed : []
  } catch {
    return []
  }
}

/**
 * 左侧栏下半部分的智能体列表（桌面端）：替代原来的对话列表 ——
 * 对话列表已挪进对话页内部（与协作页的协作任务列表同一位置），这里按
 * 「大头像 + 名称」展示所有智能体，点击进入该智能体的设定页。
 */
export function SidebarAgentList() {
  const navigate = useNavigate()
  // 初始值直接吃缓存：刷新页面时列表第一帧就有内容，不会先空一拍。
  const [agents, setAgents] = useState<AgentProfile[]>(readCache)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const items = await api.listAgents()
      setAgents(items)
      try {
        localStorage.setItem(CACHE_KEY, JSON.stringify(items))
      } catch {
        // 存不进去（隐私模式 / 配额满）就退回纯网络加载，不影响使用。
      }
      setError(null)
    } catch (e) {
      setError(describe(e))
    }
  }, [])

  // 智能体数量少、变化不频繁：15 秒一轮足够（改名 / 换头像后不会滞后太久）。
  useAutoRefresh(load, { intervalMs: 15000 })

  return (
    <div className="sidebar-conversations">
      <div className="sidebar-section-head">
        <span className="card-section-title">智能体</span>
      </div>

      {error && <div className="banner err">{error}</div>}

      <div className="sidebar-scroll">
        {agents.length === 0 ? (
          <p className="dim small" style={{ padding: '8px 8px 4px', lineHeight: 1.6 }}>
            还没有智能体：到「智能体」页创建一个（内核 + 网关 + 模型 + 人格设定）。
          </p>
        ) : (
          agents.map((agent) => (
            <button
              key={agent.id}
              type="button"
              className={`sidebar-agent-item${agent.enabled ? '' : ' disabled'}`}
              onClick={() => navigate(`/agents/${agent.id}`)}
              title={agent.enabled ? `打开「${agent.name}」的设定` : `「${agent.name}」已停用，点开仍可编辑`}
            >
              <AgentAvatar
                avatar={agent.avatar}
                avatarPreset={agent.avatar_preset}
                avatarFile={agent.avatar_file}
                agentId={agent.id}
                size={24}
              />
              <span className="sidebar-agent-name">
                {agent.name}
                {agent.is_default && <span className="pill brand">默认</span>}
              </span>
            </button>
          ))
        )}
      </div>
    </div>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
