import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { AddKernelForm } from './AddKernelForm'
import { useAuth } from './AuthGate'
import { KernelLogo } from './KernelLogo'
import { Modal } from './Modal'
import { api, ApiError } from '../lib/api'
import { formatListTime } from '../lib/datetime'
import { trackKernelLogoReady } from '../lib/kernelIcons'
import { ACTION_LABELS } from '../lib/provision'
import { HIDDEN_RUNTIME_IDS } from '../lib/runtimeUi'
import { parseVersion, updateTargetOf } from '../lib/runtimeVersion'
import type {
  ActiveCollabRun,
  AgentRuntime,
  Overview,
  ProvisionJobInfo,
  RuntimeAction,
  RuntimeAuth,
  RuntimeLatest,
} from '../lib/types'

/**
 * 内核管理：各 CLI 内核在本机的那份可执行文件（装没装、什么版本、要不要升级）。
 *
 * 与「智能体」页分工不同：那里配置的是「怎么调用某个内核」，这里管的是**内核本身**。
 * 安装 / 更新 / 卸载都是改本机环境的长任务，执行过程以日志流实时回显、随时可中止。
 *
 * 交互：列表只给**一行摘要**（Logo · 名称 · 公司 / 版本 · 状态），点卡片进**详情页**
 * （`pages/KernelDetailPage.tsx`）看完整信息、账号与维护动作 —— 卡片本身保持干净。
 * 详情用独立路由（`/settings/kernels/:runtimeId`）而不是弹层：安装日志、二维码、
 * 双向登录输入都要地方，后续账号池与轮询策略也需要可深链的落脚点。
 */
export function KernelManager() {
  const { isAdmin } = useAuth()
  const navigate = useNavigate()
  const [runtimes, setRuntimes] = useState<AgentRuntime[]>([])
  const [latest, setLatest] = useState<Record<string, RuntimeLatest>>({})
  const [checking, setChecking] = useState<Record<string, boolean>>({})
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [provisionJobs, setProvisionJobs] = useState<Record<string, ProvisionJobInfo>>({})
  /** 账号型内核的登录状态（按内核 id 缓存；列表里顺手探测一次，卡片直接显示） */
  const [auth, setAuth] = useState<Record<string, RuntimeAuth | null>>({})
  const [authLoading, setAuthLoading] = useState<Record<string, boolean>>({})
  /** 「正在运行」：对话域的运行表（overview.active_runs）+ 协作域的运行表（另一张表）一起列出 */
  const [activeRuns, setActiveRuns] = useState<Overview['active_runs']>([])
  const [collabRuns, setCollabRuns] = useState<ActiveCollabRun[]>([])
  /** 「添加内核」弹层：目前只开放 OpenAI 兼容（直连 OpenAI 兼容网关）。 */
  const [adding, setAdding] = useState(false)
  /**
   * 「页面可见」的时刻：组件挂载即代表这一页已经出现在屏幕上。
   * 图标耗时的度量以它为起点（页面可见 → 图标全部显示完成）。
   */
  const visibleAtRef = useRef(performance.now())
  /** 是否已经记过一次图标耗时（手动刷新不再重复记）。 */
  const measuredRef = useRef(false)

  const checkLatest = async (runtime: AgentRuntime) => {
    if (!runtime.provisioning.commands?.latest?.length) return
    setChecking((prev) => ({ ...prev, [runtime.id]: true }))
    try {
      const result = await api.checkRuntimeLatest(runtime.id)
      setLatest((prev) => ({ ...prev, [runtime.id]: result }))
    } catch (e) {
      setLatest((prev) => ({ ...prev, [runtime.id]: { supported: false, latest: null, error: describe(e) } }))
    } finally {
      setChecking((prev) => ({ ...prev, [runtime.id]: false }))
    }
  }

  /** 读取账号型内核的登录状态（列表首屏调用）。 */
  const loadAuth = async (runtime: AgentRuntime) => {
    setAuthLoading((prev) => ({ ...prev, [runtime.id]: true }))
    try {
      const status = await api.getRuntimeAuth(runtime.id)
      setAuth((prev) => ({ ...prev, [runtime.id]: status }))
    } catch (e) {
      setAuth((prev) => ({
        ...prev,
        [runtime.id]: {
          supported: false,
          required: false,
          logged_in: null,
          detail: describe(e),
        },
      }))
    } finally {
      setAuthLoading((prev) => ({ ...prev, [runtime.id]: false }))
    }
  }

  const reload = async () => {
    const apiStartedAt = performance.now()
    try {
      // 无实体的内核（自定义 CLI / OpenAI 兼容）不进列表 —— 见 HIDDEN_RUNTIME_IDS 的说明。
      const items = (await api.listRuntimes()).filter((item) => !HIDDEN_RUNTIME_IDS.has(item.id))
      const apiMs = performance.now() - apiStartedAt
      setRuntimes(items)
      setError(null)
      // 账号型内核：列表里顺手探一次登录状态（与移动端同一策略），卡片才能直接
      // 显示「已登录 / 未登录」，而不是非得点进详情才知道（探测是本地配置读取）。
      for (const item of items) {
        if (
          item.provisioning.installed &&
          (item.provisioning.commands?.login?.length || item.auth_supported)
        ) {
          void loadAuth(item)
        }
      }
      // 「检查更新」是每个内核一次远端查询（npm view 之类），不能挡住首屏：
      // 卡片先出来，查到结果再逐个补上。该接口仅管理员可用，成员不要自动触发。
      setLoading(false)
      // 图标秒显的度量：页面可见 → 全部图标显示完成（含内核列表接口的耗时）。
      // 只记首次进入这一笔：手动「刷新」不是「进入页面」，混进来会污染统计。
      if (!measuredRef.current) {
        measuredRef.current = true
        void trackKernelLogoReady(
          items.map((item) => item.logo ?? ''),
          visibleAtRef.current,
          apiMs,
        )
      }
      if (isAdmin) {
        await Promise.all(items.map((item) => checkLatest(item)))
      }
      // 任务日志可能带登录二维码等短期凭据，接口只对管理员开放：成员不要自动调用。
      if (isAdmin) {
        try {
          const jobs = await api.listProvisionJobs()
          setProvisionJobs(Object.fromEntries(jobs.map((j) => [j.runtime_id, j])))
        } catch {
          /* 忽略 */
        }
      }
    } catch (e) {
      setError(describe(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void reload()
  }, [])

  /** 「正在运行」每 8 秒刷新：状态与时长自己在走，开着这页就能盯着任务跑完。 */
  useEffect(() => {
    const loadRuns = async () => {
      try {
        const [info, collab] = await Promise.all([api.overview(), api.listActiveCollabRuns()])
        setActiveRuns(info.active_runs)
        setCollabRuns(collab)
      } catch {
        /* 运行表拉不到不影响内核列表：下一轮再试 */
      }
    }
    void loadRuns()
    const timer = setInterval(() => void loadRuns(), 8000)
    return () => clearInterval(timer)
  }, [])

  return (
    <div className="stack">
      {error && <div className="banner err">{error}</div>}

      {/* 正在运行：跑着的智能体一眼可见（对话域 + 协作域两张运行表合在一起）；
          有活儿在干时才显示这一段，空闲时整个板块不出现。 */}
      {activeRuns.length + collabRuns.length > 0 && (
        <section className="stack">
          <h2 className="card-section-title">正在运行</h2>
          <div className="grid">
            {activeRuns.map((run) => (
              <div className="card" key={run.id}>
                <div className="card-head">
                  <div>
                    <div className="card-title">{run.agent_name}</div>
                    <div className="card-sub mono-sm">{run.id}</div>
                  </div>
                  <span className="pill ok" style={{ marginLeft: 'auto' }}>
                    <span className="dot" />
                    {run.status} · {run.elapsed_seconds}s
                  </span>
                </div>
              </div>
            ))}
            {collabRuns.map((run) => (
              <button
                type="button"
                className="card card-clickable"
                key={`${run.kind}-${run.run_id}-${run.agent_name}`}
                onClick={() => navigate(`/collab/runs/${run.run_id}`)}
                title="打开这条协作运行"
              >
                <div className="card-head">
                  <div style={{ minWidth: 0 }}>
                    <div className="card-title">{run.agent_name}</div>
                    <div className="card-sub">
                      {run.kind === 'chat' ? '入口智能体的对话回复' : '协作工单步骤'}
                      {run.title ? ` · ${run.title}` : ''}
                    </div>
                  </div>
                  <span className="pill brand" style={{ marginLeft: 'auto' }}>
                    <span className="dot" />
                    协作 · {run.elapsed_seconds}s
                  </span>
                </div>
              </button>
            ))}
          </div>
        </section>
      )}

      <div className="row" style={{ gap: 8 }}>
        <span className="dim small" style={{ flex: 1 }}>
          共 {runtimes.length} 个内核 · 点卡片进入详情（信息 / 账号 / 安装 · 更新 · 卸载）
        </span>
        {isAdmin && (
          <button className="btn primary" onClick={() => setAdding(true)}>
            + 添加内核
          </button>
        )}
        <button className="btn" onClick={() => void reload()} disabled={loading}>
          ↻ 刷新
        </button>
      </div>

      {loading && runtimes.length === 0 && (
        <div className="empty">
          <p>正在读取内核状态…</p>
        </div>
      )}
      {!loading && runtimes.length === 0 && !error && (
        <div className="empty">
          <div className="empty-icon">🧬</div>
          <p>没有已注册的内核。</p>
        </div>
      )}

      <div className="runtime-grid">
        {runtimes.map((runtime) => (
          <KernelCard
            key={runtime.id}
            runtime={runtime}
            latest={latest[runtime.id]}
            checking={Boolean(checking[runtime.id])}
            auth={auth[runtime.id] ?? null}
            authLoading={Boolean(authLoading[runtime.id])}
            busy={provisionJobs[runtime.id]?.status === 'running'}
            runningAction={provisionJobs[runtime.id]?.status === 'running' ? provisionJobs[runtime.id].action : null}
            onOpen={() => navigate(`/settings/kernels/${encodeURIComponent(runtime.id)}`)}
          />
        ))}
      </div>

      {adding && (
        <AddKernelModal
          onClose={() => setAdding(false)}
          onSaved={async (runtime) => {
            setAdding(false)
            await reload()
            navigate(`/settings/kernels/${encodeURIComponent(runtime.id)}`)
          }}
        />
      )}
    </div>
  )
}

/**
 * 「添加内核」弹层：表单本体是两端共享的 `components/AddKernelForm.tsx`，
 * 这里只负责套一层 `Modal` 并处理保存后的跳转。
 */
function AddKernelModal({
  onClose,
  onSaved,
}: {
  onClose: () => void
  onSaved: (runtime: AgentRuntime) => void | Promise<void>
}) {
  return (
    <Modal
      wide
      title="添加内核"
      onClose={onClose}
      footer={null}
    >
      <AddKernelForm
        onSaved={onSaved}
        footer={({ saving, submit }) => (
          <div className="row" style={{ gap: 9, justifyContent: 'flex-end', marginTop: 16 }}>
            <button className="btn ghost" onClick={onClose}>
              取消
            </button>
            <button className="btn primary" onClick={submit} disabled={saving}>
              {saving ? '保存中…' : '添加内核'}
            </button>
          </div>
        )}
      />
    </Modal>
  )
}

/** 列表卡片：**一行摘要**，整张卡是一个按钮 —— 点它进详情页。 */
function KernelCard({
  runtime,
  latest,
  checking,
  auth,
  authLoading,
  busy,
  runningAction,
  onOpen,
}: {
  runtime: AgentRuntime
  latest?: RuntimeLatest
  checking: boolean
  auth: RuntimeAuth | null
  authLoading: boolean
  busy: boolean
  runningAction: RuntimeAction | null
  onOpen: () => void
}) {
  const provisioning = runtime.provisioning
  const current = parseVersion(provisioning.version)
  // 查到比本机**更高**的远端版本才算「有更新」；没查到更新（还没查完 / 查询失败 /
  // 远端不比本机新）就默认按「已是最新」显示 —— 远端查询是 npm view，很慢，不能空等。
  // 连「查询最新版本」命令都没有的内核不参与这个默认（无从判断，别给假结论）。
  const canCheckVersion = Boolean(provisioning.commands?.latest?.length)
  const updateTarget = updateTargetOf(provisioning.version, latest)
  const versionPillTitle = checking
    ? '正在查询远端最新版本…'
    : latest?.error
      ? `远端版本查询失败（${latest.error}），暂按已是最新显示`
      : undefined
  // 账号型内核：实现了登录态探测就在卡片上亮出「已登录 / 未登录」（与移动端一致）。
  const authSupported = Boolean(provisioning.commands?.login?.length) || Boolean(runtime.auth_supported)
  const loggedIn = auth?.logged_in === true
  const authLabel = authLoading
    ? '检查登录…'
    : loggedIn
      ? '已登录'
      : auth?.logged_in === false
        ? '未登录'
        : '登录未知'
  return (
    <button
      type="button"
      className="card card-clickable"
      onClick={onOpen}
      aria-label={`查看内核「${runtime.name}」的详情`}
    >
      <span className="runtime-head">
        <KernelLogo logo={runtime.logo} style={runtime.logo_style} />
        <span className="runtime-card-text">
          <span className="card-title">{runtime.name}</span>
          <span className="card-sub runtime-sub">
            <span>{kernelSummary(runtime, current)}</span>
            {busy && runningAction ? (
              <span className="pill brand">正在{ACTION_LABELS[runningAction]}…</span>
            ) : provisioning.installed && current && canCheckVersion ? (
              updateTarget ? (
                <span className="pill warn" title={`远端最新版本 ${updateTarget}，点卡片进详情更新`}>
                  可更新 {updateTarget}
                </span>
              ) : (
                <span className="pill ok" title={versionPillTitle}>
                  已是最新
                </span>
              )
            ) : null}
            {authSupported && provisioning.installed && (
              <span className={`pill ${loggedIn ? 'ok' : 'warn'}`}>{authLabel}</span>
            )}
          </span>
          <span className="dim small">{detectedLabel(provisioning.checked_at)}</span>
        </span>
        <span className="runtime-card-chevron" aria-hidden>
          ›
        </span>
      </span>
    </button>
  )
}

/** 卡片副标题：所属公司 + 当前版本（卡片上只留这三样，其余信息在详情里）。 */
function kernelSummary(runtime: AgentRuntime, current: string | null): string {
  const provisioning = runtime.provisioning
  if (!provisioning.supported) {
    return `${runtime.vendor} · ${runtime.runtime === 'api' ? '进程内运行' : '自备可执行文件'}`
  }
  if (!provisioning.installed) return `${runtime.vendor} · 未安装`
  // 进程内 API 内核没有「安装版本」这回事：直接说明它是直连网关。
  if (runtime.runtime === 'api') return `${runtime.vendor} · 直连网关`
  // 装了但版本探测不出来（例如原生程序缺运行库）：别把「版本未知」误报成「未安装」。
  return current ? `${runtime.vendor} · 当前版本 ${current}` : `${runtime.vendor} · 已安装`
}

/** 「检测于 …」：安装状态是后端缓存 + 定时检测的，不是每次打开页面实时探的。 */
function detectedLabel(checkedAt: string | null | undefined): string {
  return checkedAt ? `检测于 ${formatListTime(checkedAt)}` : '尚未检测'
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
