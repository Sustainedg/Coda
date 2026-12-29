import { useCallback, useEffect, useMemo, useRef, useState, type DragEvent } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { api, ApiError } from '../lib/api'
import {
  findUnusedConversation,
  notifyConversationsChanged,
  runningConversationIds,
  sortConversationsByRecent,
  useConversationsChanged,
} from '../lib/conversations'
import {
  autoExpandActiveFolder,
  clearFolderOrder,
  conversationFolderKey,
  groupConversationsByProject,
  isFolderExpanded,
  readConversationViewMode,
  readFolderExpandedOverrides,
  readFolderOrder,
  reorderFolderKeys,
  toggleFolderExpanded,
  writeConversationViewMode,
  writeFolderExpandedOverrides,
  writeFolderOrder,
  type ConversationViewMode,
  type FolderDropPosition,
} from '../lib/conversationGroups'
import { formatListTime } from '../lib/datetime'
import {
  AUTO_DEVICE_ID,
  LOCAL_DEVICE_ID,
  toPickerAgents,
} from '../lib/devices'
import type { Conversation, AgentProfile, DeviceAgent, PickerAgent } from '../lib/types'
import { sameConversationList, useAutoRefresh } from '../lib/useAutoRefresh'
import {
  FolderIcon,
  ListViewIcon,
  PencilIcon,
  PlusIcon,
  RefreshIcon,
  TrashIcon,
} from './Icons'
import { AgentAvatar } from './AgentAvatar'
import { ConversationAvatar } from './ConversationAvatar'
import { DeviceChooserModal } from './DeviceChooserModal'

/**
 * 左侧栏下半部分的对话列表（桌面端）：与移动端抽屉里那份同构 —— 导航在上、列表在下。
 *
 * 每行行首是这条对话的头像（`ConversationAvatar`）：单聊一枚，用过 @ 召唤的对话按群聊
 * 样式把多枚头像叠起来。列表默认以「项目文件夹」展示：相同工作目录的对话归入同一
 * 文件夹，未指定工作目录的普通对话统一归入「默认」文件夹；标题栏可一键切换到时间平铺。
 *
 * 每行在鼠标移上去时浮出两个小图标：
 * - 「✎」就地重命名（回车提交，Esc 取消）；
 * - 「🗑」直接删除（删掉的正是当前打开的那条时，自动落到剩下的最近一条）。
 *
 * 会话级操作（重新生成 / 重置记忆 / 复制工作目录）只在移动端抽屉的「⋯」里提供 ——
 * 桌面端列表刻意不再放这一枚，避免悬停时按钮过密。
 *
 * 标题左侧还有两种状态点（不占悬停图标的位置）：
 * - 正在回复：旋转的小环，数据来自列表接口的 `active_runs`；
 * - 有未读回复：实心点，数据来自列表接口的 `unread`（最后一条已完成的助手回复晚于已读时间）。
 * 两者同时成立时只显示「正在回复」；文件夹折叠时同样在文件夹标题行透出这两种状态。
 *
 * 列表自己拉数据（4 秒一轮 + 聊天页改动后的广播），不跟聊天页共用一个状态 ——
 * 与移动端抽屉一样的做法，两边谁都不必等对方。
 *
 * 「新建对话」在本组件内统一实现：标题栏的「＋」、空状态按钮、文件夹悬停的「＋」
 * 都先弹执行端选择弹层（`DeviceChooserModal`），选完再新建或复用空对话。
 */
export function ConversationList() {
  const navigate = useNavigate()
  const { pathname } = useLocation()

  const [conversations, setConversations] = useState<Conversation[]>([])
  const [agents, setAgents] = useState<AgentProfile[]>([])
  /** 正在跑着的对话 id：这些行显示「正在回复」的旋转小环 */
  const [runningIds, setRunningIds] = useState<Set<string>>(() => new Set())
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  /** 正在新建：所有「＋」都禁用，防连点。 */
  const [creating, setCreating] = useState(false)
  /**
   * true 时下半部分换成「选智能体新建对话」。
   *
   * 这只是**兜底**：正常情况下「＋」直接用默认智能体开一条对话，
   * 只有还没设过默认（且可选智能体不止一个）时才退回来让用户挑一个。
   */
  const [pickerOpen, setPickerOpen] = useState(false)
  /**
   * 方案 07：新建对话的**第一步**是选执行端。弹层开着时侧栏的「＋」收起来，
   * 别跟弹层里的设备列表抢戏。
   */
  const [devicePickerOpen, setDevicePickerOpen] = useState(false)
  /** 从某个项目文件夹点「＋」进来时记下的工作目录；普通新建为 undefined。 */
  const [pendingWorkspaceDir, setPendingWorkspaceDir] = useState<string | undefined>(undefined)
  /** 已经选好的执行端（选完设备、还要挑智能体时先记着）。 */
  const [pendingDeviceId, setPendingDeviceId] = useState<string | undefined>(undefined)
  /** 那台**远程**设备上的智能体名单（挑智能体时要列它那边的，不是本机的）。 */
  const [pendingDeviceAgents, setPendingDeviceAgents] = useState<DeviceAgent[]>([])
  /** 正在就地重命名的对话 id（下面那支输入框） */
  const [renamingId, setRenamingId] = useState<string | null>(null)
  const [renameDraft, setRenameDraft] = useState('')
  /** Esc 取消重命名后，紧接着的 blur 不该把草稿提交上去 */
  const cancelRenameRef = useRef(false)

  /** 列表视图偏好（默认项目文件夹），双端共用同一个 localStorage 键。 */
  const [viewMode, setViewMode] = useState<ConversationViewMode>(() => readConversationViewMode())
  /** 用户手动展开 / 折叠覆盖表。 */
  const [expandedOverrides, setExpandedOverrides] = useState<Record<string, boolean>>(() =>
    readFolderExpandedOverrides(),
  )
  /** 用户手动拖拽后的文件夹顺序。 */
  const [folderOrder, setFolderOrder] = useState<string[]>(() => readFolderOrder())
  /** 拖拽瞬态：正在拖的文件夹 key 与落点指示。 */
  const [draggingKey, setDraggingKey] = useState<string | null>(null)
  const [dropTarget, setDropTarget] = useState<{
    key: string
    position: FolderDropPosition
  } | null>(null)

  const activeId = /^\/chat\/([^/]+)/.exec(pathname)?.[1] ?? null
  const activeConversation = conversations.find((item) => item.id === activeId) ?? null
  const activeFolderKey = activeConversation ? conversationFolderKey(activeConversation) : null

  const load = useCallback(async () => {
    try {
      const snapshot = await api.listConversations()
      // 「正在回复」的对话整组置顶，组内再按最近活动倒序；后端已按同一口径排过，
      // 这里再排一次作为兜底（见 lib/conversations）。
      const running = runningConversationIds(snapshot.active_runs)
      const items = sortConversationsByRecent(snapshot.items, running)
      setConversations((prev) => (sameConversationList(prev, items) ? prev : items))
      setRunningIds((prev) => (sameIdSet(prev, running) ? prev : running))
      setError(null)
      return items
    } catch (e) {
      setError(describe(e))
      return []
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  // 跨设备同步：另一台设备发的消息会让标题、条数与时间自己变。
  // 4 秒一轮（聊天页本身是 3 秒）：正在回复的动画要在几秒内出现，8 秒太迟了。
  useAutoRefresh(load, { intervalMs: 4000 })
  // 本端在聊天页里发消息 / 删对话之后，列表立刻对齐，不用等下一次轮询。
  useConversationsChanged(() => void load())

  // 路由切到另一条对话，或在聊天页把当前对话改到别的目录后，自动展开目标文件夹；
  // 用户手动收起当前对话所在文件夹时 id 与目录都没变，这里不会跟用户对着干。
  const prevActiveRef = useRef<{ id: string | null; folderKey: string | null }>({
    id: null,
    folderKey: null,
  })
  useEffect(() => {
    const prev = prevActiveRef.current
    if (prev.id === activeId && prev.folderKey === activeFolderKey) return
    prevActiveRef.current = { id: activeId, folderKey: activeFolderKey }
    const next = autoExpandActiveFolder(expandedOverrides, activeFolderKey)
    if (!next) return
    writeFolderExpandedOverrides(next)
    setExpandedOverrides(next)
  }, [activeId, activeFolderKey, expandedOverrides])

  const openPicker = useCallback(async () => {
    setPickerOpen(true)
    setError(null)
    try {
      setAgents(await api.listAgents())
    } catch (e) {
      setError(describe(e))
    }
  }, [])

  /**
   * 新建对话。
   *
   * 不带智能体 = 用「默认智能体」（智能体卡片右上角那颗五角星），工作目录按调用方传入
   * （项目文件夹的「＋」带该目录，标题栏的「＋」留空）—— 进去后在输入框上方还能改。
   *
   * 方案 07：执行端是**新建的第一步**（``deviceId``）—— 选了哪台设备，这条对话
   * 就只在那台设备上跑。
   *
   * 真开新对话之前先找一条「从未被使用」的空对话（没发过消息、标题没动过、输入框没草稿）：
   * 有就直接跳过去，连点也不会堆出一排「新对话」。用户在挑选器里明确点了某个智能体时
   * 跳过这步 —— 人家点名要「跟这个人」开一条新的。空对话**执行端与工作目录都一致**
   * 才能复用：绑在别的设备上的、或属于别的项目目录的空对话都不能挪过来。
   */
  const create = useCallback(
    async (
      agentId?: string,
      deviceId?: string,
      deviceAgentId?: string | null,
      workspaceDir?: string,
    ) => {
      setCreating(true)
      setError(null)
      try {
        if (!agentId && !deviceAgentId) {
          // 复用空对话：问后端要**候选**，不拉全量列表 —— 对话一多，
          // 那一次全量查询要好几百毫秒到几秒，而新建本身只要几毫秒。
          const candidates = await api.listReusableConversations()
          const unused = findUnusedConversation(candidates, {
            deviceId,
            workspaceDir: workspaceDir ?? null,
          })
          if (unused) {
            setPickerOpen(false)
            setPendingWorkspaceDir(undefined)
            navigate(`/chat/${unused.id}`)
            return
          }
        }
        const conversation = await api.createConversation({
          // 挑的是**远端**智能体时，本机那个只是占位（本地仍要有一个智能体定内核类型）。
          agent_profile_id: deviceAgentId ? undefined : agentId,
          device_id: deviceId,
          device_agent_profile_id: deviceAgentId ?? undefined,
          workspace_dir: workspaceDir,
        })
        setPickerOpen(false)
        setPendingWorkspaceDir(undefined)
        await load()
        notifyConversationsChanged()
        navigate(`/chat/${conversation.id}`)
      } catch (e) {
        // 还没设过默认智能体（或者一个智能体都没有）：退回「挑一个」的老路径，并把原因说清楚。
        // 注意保留 pendingWorkspaceDir：用户在挑智能体列表里点选时仍要带上这个项目目录。
        setError(describe(e))
        await openPicker()
      } finally {
        setCreating(false)
      }
    },
    [load, navigate, openPicker],
  )

  /**
   * 新建对话的统一入口：先选执行端，选完才开对话；弹层里取消 = 这次不新建。
   * 传 `workspaceDir` 表示从某个项目文件夹里点「＋」进来（普通新建留空）。
   */
  const startNewConversation = useCallback((workspaceDir?: string) => {
    setPendingWorkspaceDir(workspaceDir)
    setDevicePickerOpen(true)
  }, [])

  /**
   * 选好执行端：记下来，然后开对话（没有默认智能体时会退到「挑一个」）。
   *
   * 选的是**远程**设备时，「挑一个」要列**那台设备上的**智能体 —— 本机的智能体
   * 在那台机器上不存在，挑了也跑不起来。
   */
  const confirmDevice = useCallback(
    async (deviceId: string, deviceAgentId?: string | null) => {
      setDevicePickerOpen(false)
      setPendingDeviceId(deviceId)
      if (deviceAgentId) {
        await create(undefined, deviceId, deviceAgentId, pendingWorkspaceDir)
        return
      }
      // 远程设备：先把那边的智能体名单拉回来（挑智能体时要列它）。
      if (deviceId !== LOCAL_DEVICE_ID && deviceId !== AUTO_DEVICE_ID) {
        try {
          const data = await api.listDeviceAgents(deviceId)
          setPendingDeviceAgents(data.agents ?? [])
        } catch {
          setPendingDeviceAgents([])
        }
      } else {
        setPendingDeviceAgents([])
      }
      await create(undefined, deviceId, undefined, pendingWorkspaceDir)
    },
    [create, pendingWorkspaceDir],
  )

  /**
   * 挑智能体时要列的名单。
   *
   * 选了**远程**设备就列**那台设备上的**智能体 —— 本机的智能体在那台机器上不存在，
   * 挑了也跑不起来（这正是「选了设备还显示本机智能体」的毛病）。
   */
  const remotePickerAgents = toPickerAgents(pendingDeviceAgents)
  const pickerAgents: PickerAgent[] =
    remotePickerAgents.length > 0 ? remotePickerAgents : agents

  const startRename = (conversation: Conversation) => {
    cancelRenameRef.current = false
    setRenamingId(conversation.id)
    setRenameDraft(conversation.title)
  }

  const commitRename = async (conversation: Conversation) => {
    if (cancelRenameRef.current) {
      cancelRenameRef.current = false
      setRenamingId(null)
      return
    }
    const title = renameDraft.trim()
    setRenamingId(null)
    if (!title || title === conversation.title) return
    try {
      await api.updateConversation(conversation.id, { title })
      await load()
      notifyConversationsChanged()
    } catch (e) {
      setError(describe(e))
    }
  }

  const remove = async (conversation: Conversation) => {
    if (!confirm(`删除对话「${conversation.title}」？`)) return
    try {
      await api.deleteConversation(conversation.id)
    } catch (e) {
      setError(describe(e))
      return
    }
    setError(null)
    const remaining = await load()
    notifyConversationsChanged()
    // 删掉的正是当前打开的那条：落到剩下的最近一条（一条都没有时给空状态）。
    if (conversation.id !== activeId) return
    if (remaining.length > 0) navigate(`/chat/${remaining[0].id}`, { replace: true })
    else navigate('/chat', { replace: true })
  }

  const groups = useMemo(
    () =>
      groupConversationsByProject(conversations, runningIds, {
        activeId,
        manualOrder: folderOrder,
      }),
    [conversations, runningIds, activeId, folderOrder],
  )
  const canDrag = !pickerOpen && groups.length > 1

  const toggleFolder = (key: string) => {
    const expanded = isFolderExpanded(key, expandedOverrides, activeFolderKey)
    const next = toggleFolderExpanded(expandedOverrides, key, expanded)
    writeFolderExpandedOverrides(next)
    setExpandedOverrides(next)
  }

  const toggleViewMode = () => {
    const next: ConversationViewMode = viewMode === 'project' ? 'flat' : 'project'
    writeConversationViewMode(next)
    setViewMode(next)
  }

  const resetFolderOrder = () => {
    clearFolderOrder()
    setFolderOrder([])
  }

  const handleDragStart = (event: DragEvent<HTMLDivElement>, key: string) => {
    const target = event.target as HTMLElement | null
    // 从「＋」按钮或输入框起拖不算拖文件夹。
    if (target && (target.closest('.conv-folder-new') || target.closest('input, textarea'))) {
      event.preventDefault()
      return
    }
    event.dataTransfer.effectAllowed = 'move'
    event.dataTransfer.setData('text/coda-folder-key', key)
    event.dataTransfer.setData('text/plain', key)
    setDraggingKey(key)
    setDropTarget(null)
  }

  const handleDragOver = (event: DragEvent<HTMLDivElement>, key: string) => {
    if (!draggingKey || draggingKey === key) return
    event.preventDefault()
    event.dataTransfer.dropEffect = 'move'
    const rect = event.currentTarget.getBoundingClientRect()
    const position: FolderDropPosition =
      event.clientY < rect.top + rect.height / 2 ? 'before' : 'after'
    setDropTarget((prev) =>
      prev && prev.key === key && prev.position === position ? prev : { key, position },
    )
  }

  const handleDragLeave = (event: DragEvent<HTMLDivElement>, key: string) => {
    // 鼠标在头部子元素之间移动也会触发 dragLeave；只有真正离开整个头部才清落点线。
    if (event.currentTarget.contains(event.relatedTarget as Node | null)) return
    setDropTarget((prev) => (prev?.key === key ? null : prev))
  }

  const handleDrop = (event: DragEvent<HTMLDivElement>, key: string) => {
    event.preventDefault()
    const sourceKey = draggingKey || event.dataTransfer.getData('text/coda-folder-key')
    let position: FolderDropPosition
    if (dropTarget && dropTarget.key === key) {
      position = dropTarget.position
    } else {
      const rect = event.currentTarget.getBoundingClientRect()
      position = event.clientY < rect.top + rect.height / 2 ? 'before' : 'after'
    }
    if (!sourceKey || sourceKey === key) {
      setDraggingKey(null)
      setDropTarget(null)
      return
    }
    const visibleKeys = groups.map((group) => group.key)
    const nextOrder = reorderFolderKeys(visibleKeys, sourceKey, key, position)
    // 落点没有实际改变顺序时不写入手动顺序，避免误切入「手动排序模式」。
    const changed = nextOrder.some((item, index) => item !== visibleKeys[index])
    if (changed) {
      writeFolderOrder(nextOrder)
      setFolderOrder(nextOrder)
    }
    setDraggingKey(null)
    setDropTarget(null)
  }

  const handleDragEnd = () => {
    setDraggingKey(null)
    setDropTarget(null)
  }

  /** 单条对话行：时间平铺视图与项目文件夹内容区共用这一份渲染。 */
  const renderConversationItem = (conversation: Conversation) => {
    const running = runningIds.has(conversation.id)
    // 当前打开的那条正在看，不亮未读；正在回复时以动画优先。
    const unread = Boolean(conversation.unread) && !running && conversation.id !== activeId
    return (
      <div
        key={conversation.id}
        className={`chat-item${conversation.id === activeId ? ' active' : ''}`}
      >
        {renamingId === conversation.id ? (
          <input
            className="chat-item-rename"
            autoFocus
            value={renameDraft}
            onChange={(event) => setRenameDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter') void commitRename(conversation)
              else if (event.key === 'Escape') {
                cancelRenameRef.current = true
                setRenamingId(null)
              }
            }}
            onBlur={() => void commitRename(conversation)}
            aria-label={`重命名对话「${conversation.title}」`}
          />
        ) : (
          <button className="chat-item-main" onClick={() => navigate(`/chat/${conversation.id}`)}>
            <ConversationAvatar conversation={conversation} />
            <span className="chat-item-body">
              <span className="chat-item-head">
                {running ? (
                  <span
                    className="chat-item-state running"
                    role="img"
                    aria-label="智能体正在回复"
                    title="智能体正在回复…"
                  />
                ) : unread ? (
                  <span
                    className="chat-item-state unread"
                    role="img"
                    aria-label="有未读回复"
                    title="有未读回复"
                  />
                ) : null}
                <span className="chat-item-title">{conversation.title}</span>
              </span>
              <span className="chat-item-meta">
                <span>{conversation.agent_name}</span>
                {/* 群聊行（用过 @ 召唤）留给「谁 + 时间」：条数在窄侧栏里会把智能体名
                    挤成「C…」，而头像叠片本身已经说明了这是多人对话。 */}
                {(conversation.participants?.length ?? 0) <= 1 && (
                  <>
                    <span>·</span>
                    <span>{conversation.message_count} 条</span>
                  </>
                )}
                <span className="chat-item-time">{formatListTime(conversation.updated_at)}</span>
              </span>
            </span>
          </button>
        )}

        <div className="chat-item-actions">
          <button
            className="chat-item-act"
            onClick={() => startRename(conversation)}
            aria-label={`重命名对话「${conversation.title}」`}
            title="重命名"
          >
            <PencilIcon size={14} />
          </button>
          <button
            className="chat-item-act danger"
            onClick={() => void remove(conversation)}
            aria-label={`删除对话「${conversation.title}」`}
            title="删除"
          >
            <TrashIcon size={14} />
          </button>
        </div>
      </div>
    )
  }

  return (
    <div className="sidebar-conversations">
      <div className="sidebar-section-head">
        <span className="card-section-title">对话</span>
        {/* 标题右侧：恢复自动排序（仅手动排过序且处于项目视图时出现）、视图切换、新建。
            挑智能体的浮层开着时先收起来，免得和浮层里的「选智能体」抢戏。 */}
        <div className="sidebar-head-actions">
          {!pickerOpen && viewMode === 'project' && folderOrder.length > 0 && (
            <button
              type="button"
              className="sidebar-head-btn"
              onClick={resetFolderOrder}
              title="恢复按活跃度自动排序"
              aria-label="恢复按活跃度自动排序"
            >
              <RefreshIcon size={15} />
            </button>
          )}
          {!pickerOpen && (
            <button
              type="button"
              className="sidebar-head-btn"
              onClick={toggleViewMode}
              title={viewMode === 'project' ? '切换为按时间平铺' : '切换为按项目文件夹显示'}
              aria-label={viewMode === 'project' ? '切换为按时间平铺' : '切换为按项目文件夹显示'}
            >
              {viewMode === 'project' ? <ListViewIcon size={15} /> : <FolderIcon size={15} />}
            </button>
          )}
          {!pickerOpen && (
            <button
              className="sidebar-new-btn"
              onClick={() => startNewConversation()}
              disabled={creating}
              title="新建对话（先选执行端，智能体与工作目录进去后还能改）"
              aria-label="新建对话"
            >
              <PlusIcon size={15} />
            </button>
          )}
        </div>
      </div>

      {error && <div className="banner err">{error}</div>}

      <div className="sidebar-scroll">
        {pickerOpen ? (
          pickerAgents.length === 0 ? (
            <p className="dim small" style={{ padding: '8px 8px 4px', lineHeight: 1.6 }}>
              还没有智能体。先到「智能体」页创建一个：内核 + 网关 + 模型 + 人格设定。
            </p>
          ) : (
            <div className="sidebar-picker">
              {/* 原来的「取消」靠头部新建按钮切换；入口挪到顶栏后在这里给一条返回 */}
              <button
                className="chat-item"
                onClick={() => {
                  setPickerOpen(false)
                  setPendingWorkspaceDir(undefined)
                }}
                title="返回对话列表"
              >
                <span className="chat-item-title">← 返回对话列表</span>
              </button>
              {pickerAgents.map((agent) => (
                <button
                  key={agent.id}
                  className="chat-item"
                  disabled={creating}
                  onClick={() =>
                    void create(
                      remotePickerAgents.length > 0 ? undefined : agent.id,
                      pendingDeviceId,
                      remotePickerAgents.length > 0 ? agent.id : undefined,
                      pendingWorkspaceDir,
                    )
                  }
                  title={`与「${agent.name}」开始新对话`}
                >
                  <span className="chat-item-title">
                    <AgentAvatar
                      avatar={agent.avatar}
                      avatarPreset={agent.avatar_preset}
                      avatarFile={agent.avatar_file}
                      agentId={agent.id}
                      size={18}
                      className="agent-avatar-inline"
                    />{' '}
                    {agent.name}
                    {agent.is_default && <span className="pill brand">默认</span>}
                  </span>
                  <span className="chat-item-meta">
                    <span>{agent.type_name ?? agent.type_id}</span>
                  </span>
                </button>
              ))}
            </div>
          )
        ) : loading && conversations.length === 0 ? (
          <p className="dim small" style={{ padding: '8px' }}>
            正在加载对话…
          </p>
        ) : conversations.length === 0 ? (
          <div className="sidebar-empty">
            <p className="dim small">
              还没有对话：点下面的按钮用默认智能体开始，进去后还能在输入框上方换智能体与工作目录。
            </p>
            <button
              className="btn sm primary"
              onClick={() => startNewConversation()}
              disabled={creating}
              title="选一台执行端，用它开一条新对话"
            >
              ＋ 新建对话
            </button>
          </div>
        ) : viewMode === 'project' ? (
          groups.map((group) => {
            const expanded = isFolderExpanded(group.key, expandedOverrides, activeFolderKey)
            const hasActive = group.items.some((item) => item.id === activeId)
            const dropPosition = dropTarget?.key === group.key ? dropTarget.position : null
            const dropClass =
              dropPosition !== null && (dropPosition === 'before' || !expanded)
                ? `drop-${dropPosition}`
                : ''
            const showFolderDropAfter = dropPosition === 'after' && expanded
            const headClassName = [
              'conv-folder-head',
              expanded ? 'open' : '',
              hasActive ? 'has-active' : '',
              draggingKey === group.key ? 'dragging' : '',
              dropClass,
            ]
              .filter(Boolean)
              .join(' ')
            return (
              <div
                key={group.key}
                className={`conv-folder${showFolderDropAfter ? ' drop-after' : ''}`}
              >
                <div
                  className={headClassName}
                  draggable={canDrag}
                  onDragStart={(event) => handleDragStart(event, group.key)}
                  onDragOver={(event) => handleDragOver(event, group.key)}
                  onDragLeave={(event) => handleDragLeave(event, group.key)}
                  onDrop={(event) => handleDrop(event, group.key)}
                  onDragEnd={handleDragEnd}
                >
                  {/* 展开 / 折叠是主按钮；右侧「＋」是平级按钮（button 不能嵌套 button）。 */}
                  <button
                    type="button"
                    className="conv-folder-toggle"
                    aria-expanded={expanded}
                    onClick={() => toggleFolder(group.key)}
                    title={group.fullPath ?? '未指定项目目录的普通对话'}
                  >
                    <span className="conv-folder-caret" aria-hidden="true">
                      ▶
                    </span>
                    <FolderIcon size={14} className="conv-folder-icon" />
                    <span className="conv-folder-name">{group.label}</span>
                    {!expanded && group.hasRunning ? (
                      <span
                        className="chat-item-state running"
                        role="img"
                        aria-label="智能体正在回复"
                        title="智能体正在回复…"
                      />
                    ) : !expanded && group.hasUnread ? (
                      <span
                        className="chat-item-state unread"
                        role="img"
                        aria-label="有未读回复"
                        title="有未读回复"
                      />
                    ) : null}
                    <span className="conv-folder-count">{group.items.length}</span>
                  </button>
                  <button
                    type="button"
                    className="conv-folder-new"
                    draggable={false}
                    onMouseDown={(event) => event.stopPropagation()}
                    onDragStart={(event) => event.preventDefault()}
                    onClick={(event) => {
                      event.stopPropagation()
                      startNewConversation(group.fullPath ?? undefined)
                    }}
                    disabled={creating}
                    title={
                      group.fullPath
                        ? `在「${group.label}」中新建对话`
                        : '在「默认」中新建一条普通对话'
                    }
                    aria-label={
                      group.fullPath
                        ? `在「${group.label}」中新建对话`
                        : '在「默认」中新建对话'
                    }
                  >
                    <PlusIcon size={13} />
                  </button>
                </div>
                {expanded && (
                  <div className="conv-folder-items">
                    {group.items.map(renderConversationItem)}
                  </div>
                )}
              </div>
            )
          })
        ) : (
          conversations.map(renderConversationItem)
        )}
      </div>
      {/* 方案 07：新建对话的第一步 —— 选执行端。取消时清掉上次项目目录，避免残留。 */}
      {devicePickerOpen && (
        <DeviceChooserModal
          mode="create"
          onConfirm={(deviceId, deviceAgentId) => void confirmDevice(deviceId, deviceAgentId)}
          onClose={() => {
            setDevicePickerOpen(false)
            setPendingWorkspaceDir(undefined)
          }}
        />
      )}
    </div>
  )
}

function sameIdSet(left: Set<string>, right: Set<string>): boolean {
  if (left.size !== right.size) return false
  for (const id of left) if (!right.has(id)) return false
  return true
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
