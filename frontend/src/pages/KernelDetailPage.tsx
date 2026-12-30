import { useCallback, useEffect, useRef, useState, type RefObject } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useAuth } from '../components/AuthGate'
import { RefreshIcon } from '../components/Icons'
import { KernelLogo } from '../components/KernelLogo'
import { KernelNetworkPanel } from '../components/KernelNetworkPanel'
import { LoginDeviceCode } from '../components/LoginDeviceCode'
import { LoginInput } from '../components/LoginInput'
import { api, ApiError } from '../lib/api'
import { formatListTime } from '../lib/datetime'
import { ACTION_LABELS, type ProvisionJob } from '../lib/provision'
import { HIDDEN_RUNTIME_IDS } from '../lib/runtimeUi'
import { parseVersion, updateTargetOf } from '../lib/runtimeVersion'
import type {
  AgentRuntime,
  KernelAccountPool,
  ProvisionEvent,
  ProvisionJobInfo,
  RuntimeAction,
  RuntimeAccount,
  RuntimeAuth,
  RuntimeLatest,
} from '../lib/types'

/**
 * 内核详情页（`/settings/kernels/:runtimeId`）。
 *
 * 从「设置 → 内核管理」的卡片点进来：列表只给一行摘要，这里给完整信息与维护入口。
 * 用**独立页面**而不是弹层，原因有二：
 * 1. 安装日志 / 二维码 / 双向登录输入都要地方，弹层很快就挤满；
 * 2. 地址可收藏、可刷新恢复 —— 多账号与自动轮询会在这里长出「账号池 / 策略」两块设置，
 *    它们同样需要可深链的地址（见 `docs/计划任务/统一凭据池与轮询层方案.md`）。
 *
 * 页面按「概览 → 账号 → 维护 → 任务日志」分段：账号区现在是登录槽位 + 手动切换，
 * 后续账号池与轮询策略直接落在这块，不用再挪页面结构。
 */
export function KernelDetailPage() {
  const { runtimeId = '' } = useParams<{ runtimeId: string }>()
  const navigate = useNavigate()
  const { isAdmin } = useAuth()
  const [runtime, setRuntime] = useState<AgentRuntime | null>(null)
  const [latest, setLatest] = useState<RuntimeLatest | undefined>()
  const [auth, setAuth] = useState<RuntimeAuth | null>(null)
  const [authLoading, setAuthLoading] = useState(false)
  const [checking, setChecking] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [job, setJob] = useState<ProvisionJob | null>(null)
  const [loading, setLoading] = useState(true)
  const [notFound, setNotFound] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const logRef = useRef<HTMLPreElement>(null)
  /** 卸载时要知道最后一条任务状态（是否还能安全清理记录），用 ref 躲开闭包旧值。 */
  const jobRef = useRef<ProvisionJob | null>(null)

  useEffect(() => {
    jobRef.current = job
  }, [job])

  useEffect(() => {
    if (logRef.current) {
      logRef.current.scrollTop = logRef.current.scrollHeight
    }
  }, [job?.lines])

  /** 读取账号型内核的登录状态（首屏、登录结束、切换账号后调用）。 */
  const loadAuth = useCallback(async (id: string) => {
    setAuthLoading(true)
    try {
      setAuth(await api.getRuntimeAuth(id))
    } catch (e) {
      setAuth({ supported: false, required: false, logged_in: null, detail: describe(e) })
    } finally {
      setAuthLoading(false)
    }
  }, [])

  /** 查询远端最新版本（「检查更新」按钮：强刷一次并回写后端缓存；只有管理员能查）。 */
  const checkLatest = useCallback(async (id: string) => {
    setChecking(true)
    try {
      setLatest(await api.checkRuntimeLatest(id))
    } catch (e) {
      setLatest({ supported: false, latest: null, error: describe(e) })
    } finally {
      setChecking(false)
    }
  }, [])

  /**
   * 从后端重新读取这个内核。`locate` 决定找不到时是否落「已下线」状态：
   * 首次进入要区分「还在加载」与「真的没有」，动作完成后的刷新则保留现有内容。
   */
  const reload = useCallback(async () => {
    try {
      const items = await api.listRuntimes()
      const found = items.find((item) => item.id === runtimeId) ?? null
      if (!found || HIDDEN_RUNTIME_IDS.has(found.id)) {
        setNotFound(true)
        setRuntime(null)
        return
      }
      setNotFound(false)
      setRuntime(found)
      // 远端最新版本直接用列表接口带回的缓存结果；想立刻确认点「检查更新」强刷。
      setLatest(found.latest ?? undefined)
      setError(null)
      // 账号型内核：顺手探一次登录态（本地配置读取，不慢）。
      if (
        found.provisioning.installed &&
        (found.provisioning.commands?.login?.length || found.auth_supported)
      ) {
        void loadAuth(found.id)
      }
    } catch (e) {
      setError(describe(e))
    } finally {
      setLoading(false)
    }
  }, [runtimeId, loadAuth])

  /** 重连到一个进行中 / 刚完成的任务输出流（刷新页面后恢复日志）。 */
  const attachJob = useCallback(async (info: ProvisionJobInfo) => {
    setJob({
      runtimeId: info.runtime_id,
      name: info.name,
      action: info.action,
      lines: [],
      qr: null,
      inputPrompt: null,
      link: null,
      code: null,
      status: info.status,
      error: info.error ?? null,
    })
    const controller = new AbortController()
    abortRef.current = controller
    const onEvent = (event: ProvisionEvent) => {
      if (event.type === 'provision.started' && event.command) {
        setJob((prev) =>
          prev ? { ...prev, lines: [...prev.lines, { text: `执行命令：${event.command}` }] } : prev,
        )
      } else if (event.type === 'provision.output') {
        setJob((prev) =>
          prev ? { ...prev, lines: [...prev.lines, { text: event.text ?? '', level: event.level }] } : prev,
        )
      } else if (event.type === 'provision.qr') {
        setJob((prev) => (prev ? { ...prev, qr: event.data_url ?? null } : prev))
      } else if (event.type === 'provision.input') {
        setJob((prev) => (prev ? { ...prev, inputPrompt: event.prompt ?? null } : prev))
      } else if (event.type === 'provision.link') {
        setJob((prev) => (prev ? { ...prev, link: event.url ?? null } : prev))
      } else if (event.type === 'provision.code') {
        setJob((prev) => (prev ? { ...prev, code: event.code ?? null } : prev))
      } else if (event.type === 'provision.finished') {
        setJob((prev) =>
          prev
            ? { ...prev, status: event.ok ? 'ok' : 'error', error: event.error ?? null, link: null, code: null }
            : prev,
        )
        if (event.auth) setAuth(event.auth)
      }
    }
    try {
      await api.streamProvisionJob(info.runtime_id, onEvent, controller.signal)
    } catch {
      /* 任务可能已被清理；页面保留已有状态即可 */
    } finally {
      abortRef.current = null
    }
  }, [])

  useEffect(() => {
    void reload()
    // 页面可能从刷新 / 深链直接打开：把后端还记着的任务流接回来。
    // 任务日志带登录二维码等短期凭据，接口只对管理员开放，成员不要自动调用。
    if (isAdmin) {
      void api
        .listProvisionJobs()
        .then((jobs) => {
          const info = jobs.find((item) => item.runtime_id === runtimeId)
          if (info && !jobRef.current) void attachJob(info)
        })
        .catch(() => {
          /* 任务表拉不到不影响详情信息 */
        })
    }
    return () => {
      abortRef.current?.abort()
      // 离开页面时清掉已结束的任务记录；还在跑的任务留着，回到列表还能接上进度。
      const finished = jobRef.current
      if (finished && finished.runtimeId === runtimeId && finished.status !== 'running') {
        void api.clearProvisionJob(runtimeId).catch(() => {})
      }
    }
  }, [runtimeId, isAdmin, reload, attachJob])

  /** 强制重测安装状态与版本（「重新检测」）。 */
  const refreshStatus = async () => {
    if (!runtime) return
    setRefreshing(true)
    try {
      const status = await api.refreshRuntime(runtime.id)
      setRuntime((prev) =>
        prev
          ? {
              ...prev,
              provisioning: {
                ...prev.provisioning,
                installed: status.installed,
                version: status.version ?? null,
                path: status.installed ? status.detail ?? null : null,
                checked_at: status.checked_at ?? null,
              },
            }
          : prev,
      )
      setError(null)
      // 用户在终端里 /login 之后，回到这里点「重新检测」就能把「未登录」翻成「已登录」。
      if (
        status.installed &&
        (runtime.provisioning.commands?.login?.length || runtime.auth_supported)
      ) {
        void loadAuth(runtime.id)
      }
    } catch (e) {
      setError(describe(e))
    } finally {
      setRefreshing(false)
    }
  }

  /** 多账号内核：切换 / 删除一个已保存的账号，成功后就地刷新登录状态。 */
  const switchAccount = async (accountId: string, remove = false) => {
    if (!runtime) return
    try {
      const status = remove
        ? await api.removeRuntimeAccount(runtime.id, accountId)
        : await api.activateRuntimeAccount(runtime.id, accountId)
      setAuth(status)
    } catch (e) {
      setError(describe(e))
      setAuth((current) => ({
        supported: true,
        required: current?.required ?? true,
        logged_in: current?.logged_in ?? null,
        account: current?.account ?? null,
        accounts: current?.accounts ?? null,
        detail: describe(e),
      }))
    }
  }

  const start = async (action: RuntimeAction) => {
    if (!runtime) return
    if (action === 'uninstall') {
      const command = (runtime.provisioning.commands?.uninstall ?? []).join(' ')
      if (!confirm(`确认卸载内核「${runtime.name}」？\n将执行：${command}`)) return
    }
    const controller = new AbortController()
    abortRef.current = controller
    setJob({
      runtimeId: runtime.id,
      name: runtime.name,
      action,
      lines: [],
      qr: null,
      inputPrompt: null,
      link: null,
      code: null,
      status: 'running',
    })

    const onEvent = (event: ProvisionEvent) => {
      if (event.type === 'provision.started' && event.command) {
        setJob((prev) =>
          prev ? { ...prev, lines: [...prev.lines, { text: `执行命令：${event.command}` }] } : prev,
        )
      } else if (event.type === 'provision.output') {
        setJob((prev) =>
          prev ? { ...prev, lines: [...prev.lines, { text: event.text ?? '', level: event.level }] } : prev,
        )
      } else if (event.type === 'provision.qr') {
        setJob((prev) => (prev ? { ...prev, qr: event.data_url ?? null } : prev))
      } else if (event.type === 'provision.input') {
        setJob((prev) => (prev ? { ...prev, inputPrompt: event.prompt ?? null } : prev))
      } else if (event.type === 'provision.link') {
        setJob((prev) => (prev ? { ...prev, link: event.url ?? null } : prev))
      } else if (event.type === 'provision.code') {
        setJob((prev) => (prev ? { ...prev, code: event.code ?? null } : prev))
      } else if (event.type === 'provision.finished') {
        setJob((prev) =>
          prev
            ? { ...prev, status: event.ok ? 'ok' : 'error', error: event.error ?? null, link: null, code: null }
            : prev,
        )
        if (event.auth) setAuth(event.auth)
      }
    }

    const call =
      action === 'install'
        ? api.installRuntime
        : action === 'update'
          ? api.updateRuntime
          : action === 'login'
            ? api.loginRuntime
            : api.uninstallRuntime
    try {
      await call(runtime.id, onEvent, controller.signal)
    } catch (e) {
      setJob((prev) =>
        prev ? { ...prev, status: 'error', error: controller.signal.aborted ? '已中止' : describe(e) } : prev,
      )
    } finally {
      abortRef.current = null
      void reload()
      if (action === 'login') void loadAuth(runtime.id)
    }
  }

  const cancel = () => {
    abortRef.current?.abort()
    setJob((prev) => (prev ? { ...prev, status: 'error', error: '已中止' } : prev))
  }

  /** 双向登录：把界面输入的授权码提交给正在等待的登录进程。 */
  const submitLoginInput = async (text: string) => {
    if (!runtime) return
    try {
      await api.loginRuntimeInput(runtime.id, text)
      setJob((prev) => (prev ? { ...prev, inputPrompt: null } : prev))
    } catch (e) {
      setJob((prev) => (prev ? { ...prev, error: describe(e) } : prev))
    }
  }

  const backToList = () => navigate('/settings?tab=kernels')

  /** 删除用户自建内核（内置内核没有删除入口）。 */
  const removeKernel = async () => {
    if (!runtime) return
    if (
      !confirm(
        `确认删除内核「${runtime.name}」？\n它随内核创建的网关也会一并删除；仍被智能体引用时会被拒绝。`,
      )
    )
      return
    try {
      await api.deleteCustomKernel(runtime.id)
      backToList()
    } catch (e) {
      setError(describe(e))
    }
  }

  return (
    <>
      <header className="page-header">
        <div style={{ minWidth: 0 }}>
          <Link className="btn sm ghost" to="/settings?tab=kernels">
            ‹ 返回内核管理
          </Link>
          <h1 className="page-title" style={{ marginTop: 10 }}>
            内核 · {runtime?.name ?? '…'}
          </h1>
          <p className="page-desc">
            {runtime
              ? `${runtime.vendor} · ${runtime.runtime === 'api' ? '进程内运行' : '本地 CLI'} · ${runtime.agents} 个智能体在用`
              : '正在读取内核信息…'}
          </p>
        </div>
      </header>

      <div className="page-body stack">
        {error && <div className="banner err">{error}</div>}

        {loading && !runtime && !notFound && (
          <div className="empty">
            <p>正在读取内核信息…</p>
          </div>
        )}

        {notFound && (
          <div className="empty">
            <div className="empty-icon">🧬</div>
            <p>没有找到这个内核（可能已下线或从未注册）。</p>
            <button className="btn sm" style={{ marginTop: 12 }} onClick={backToList}>
              返回内核管理
            </button>
          </div>
        )}

        {runtime && (
          <KernelDetailContent
            runtime={runtime}
            latest={latest}
            checking={checking}
            refreshing={refreshing}
            job={job}
            auth={auth}
            authLoading={authLoading}
            logRef={logRef}
            onRefresh={() => void refreshStatus()}
            onCheck={() => void checkLatest(runtime.id)}
            onRun={(action) => void start(action)}
            onCancel={cancel}
            onSubmitInput={(text) => void submitLoginInput(text)}
            onDelete={() => void removeKernel()}
            onSwitchAccount={(accountId) => void switchAccount(accountId)}
            onRemoveAccount={(accountId) => {
              if (!confirm('确认删除这份已保存的账号？当前正在使用的登录态不受影响。')) return
              void switchAccount(accountId, true)
            }}
            onAuthChange={setAuth}
          />
        )}
      </div>
    </>
  )
}

/** 详情正文：概览 · 账号 · 维护 · 任务日志。 */
function KernelDetailContent({
  runtime,
  latest,
  checking,
  refreshing,
  job,
  auth,
  authLoading,
  logRef,
  onRefresh,
  onCheck,
  onRun,
  onCancel,
  onSubmitInput,
  onDelete,
  onSwitchAccount,
  onRemoveAccount,
  onAuthChange,
}: {
  runtime: AgentRuntime
  latest?: RuntimeLatest
  checking: boolean
  refreshing: boolean
  job: ProvisionJob | null
  auth: RuntimeAuth | null
  authLoading: boolean
  logRef: RefObject<HTMLPreElement>
  onRefresh: () => void
  onCheck: () => void
  onRun: (action: RuntimeAction) => void
  onCancel: () => void
  onSubmitInput: (text: string) => void
  onDelete: () => void
  onSwitchAccount: (accountId: string) => void
  onRemoveAccount: (accountId: string) => void
  onAuthChange: (next: RuntimeAuth) => void
}) {
  const { isAdmin } = useAuth()
  const provisioning = runtime.provisioning
  const managed = provisioning.supported
  // 远端版本只认真正的版本号：旧缓存里可能残留人类可读报告 / loader 报错，别当版本展示。
  const remote = parseVersion(latest?.latest ?? null)
  const canCheck = isAdmin && Boolean(provisioning.commands?.latest?.length)
  const current = parseVersion(provisioning.version)
  const busy = job?.status === 'running'
  // 账号型内核：只有声明了登录命令才显示「登录」按钮；登录状态则只要适配器
  // 实现了探测（`auth_supported`）就展示 —— 有些内核只能交互式登录，平台代跑不了，
  // 但「已登录 / 未登录 / 无法判断」对管理员仍然有用。
  const loginSupported = Boolean(provisioning.commands?.login?.length)
  const authSupported = loginSupported || Boolean(runtime.auth_supported)
  const loggedIn = auth?.logged_in === true
  const authLabel = authLoading
    ? '检查中…'
    : loggedIn
      ? `已登录${auth?.account ? ` · ${auth.account}` : ''}`
      : auth?.logged_in === false
        ? '未登录'
        : (auth?.detail ?? '未知')
  // 只有**确认有更新**时才显示更新按钮。能查远端版本的内核在查询完成前不显示，
  // 免得每次点进来都先闪一个「更新」再消失；查不到 / 已是最新同样不显示。
  // 不支持查询内核版本的内核（canCheck=false）保留普通「更新」，否则没有升级入口。
  const updateTarget = updateTargetOf(provisioning.version, latest)
  const upToDate = Boolean(remote && current && !updateTarget)
  const showUpdate =
    isAdmin &&
    managed &&
    provisioning.installed &&
    Boolean(provisioning.commands?.update?.length) &&
    (updateTarget !== null || !canCheck)
  const accounts = Array.isArray(auth?.accounts) ? auth!.accounts! : null
  const poolEnabled = Boolean(isAdmin && runtime.supports_account_pool && auth?.pool)

  return (
    <>
      {/* 概览：安装态、版本、登录态与检测时间。只读信息，动作在下面两块。 */}
      <section className="card stack">
        <div className="runtime-head">
          <KernelLogo logo={runtime.logo} style={runtime.logo_style} />
          <div style={{ minWidth: 0, flex: 1 }}>
            <div className="card-title">{runtime.name}</div>
            <div className="card-sub">
              {runtime.vendor} · {runtime.runtime === 'api' ? '进程内运行' : '本地 CLI'}
            </div>
          </div>
          <span className={`pill ${provisioning.installed ? 'ok' : managed ? 'warn' : ''}`}>
            {provisioning.installed ? '已安装' : managed ? '未安装' : '不适用'}
          </span>
          {updateTarget && <span className="pill warn">可更新到 {updateTarget}</span>}
        </div>

        {managed && provisioning.note && <div className="banner warn">{provisioning.note}</div>}

        <dl className="kv">
          <dt>安装方式</dt>
          <dd>
            {managed
              ? '平台代管（可安装 / 更新 / 卸载）'
              : runtime.runtime === 'api'
                ? '进程内运行'
                : '自备可执行文件'}
          </dd>
          {runtime.custom && runtime.base_url && (
            <>
              <dt>网关地址</dt>
              <dd className="mono-sm">{runtime.base_url}</dd>
            </>
          )}
          <dt>当前版本</dt>
          <dd>{current ?? '—'}</dd>
          {canCheck && (
            <>
              <dt>远端最新</dt>
              <dd>
                {checking ? '查询中…' : (remote ?? (latest?.error ? '查询失败' : '—'))}
                {!checking && upToDate && remote ? '（已是最新）' : ''}
              </dd>
            </>
          )}
          {authSupported && provisioning.installed && (
            <>
              <dt>登录状态</dt>
              <dd className={loggedIn ? undefined : 'dim'}>{authLabel}</dd>
            </>
          )}
          <dt>使用中的智能体</dt>
          <dd>{runtime.agents} 个</dd>
          <dt>检测时间</dt>
          <dd>{detectedLabel(provisioning.checked_at)}</dd>
        </dl>
      </section>

      {/* 网络：每个内核可以单独选择代理 / 直连，作用于安装命令与运行时出口。 */}
      <section className="stack">
        <h2 className="card-section-title">网络</h2>
        <KernelNetworkPanel typeId={runtime.id} />
      </section>

      {/* 账号：现在是「登录槽位 + 手动切换」。账号池与自动轮询会直接长在这块，
          所以这里先把「当前账号 / 已保存账号 / 登录入口」拆开摆清楚。 */}
      {authSupported && provisioning.installed && (
        <section className="stack">
          <h2 className="card-section-title">账号</h2>
          <div className="card stack">
            {/* 未登录时把适配器给出的登录方式亮出来（多行指引，保留换行）。
                有些内核（如 CodeBuddy）没有可代跑的登录命令，这块就是唯一的「登录方式」。 */}
            {auth?.logged_in === false && auth.detail && (
              <div className="banner warn" style={{ whiteSpace: 'pre-line' }}>
                {auth.detail}
              </div>
            )}

            {poolEnabled ? (
              <KernelAccountPoolPanel
                runtime={runtime}
                auth={auth!}
                busy={busy}
                onAuthChange={onAuthChange}
                onSwitchAccount={onSwitchAccount}
                onRemoveAccount={onRemoveAccount}
              />
            ) : (
              accounts && (
              <>
                <div className="dim small">
                  已保存的账号（切换后新对话生效，正在运行的任务不受影响）：
                </div>
                {accounts.length === 0 ? (
                  <div className="dim small">
                    还没有保存的账号 —— 点「登录」完成授权后会自动保存；再点「登录其他账号」即可加入第二个账号。
                  </div>
                ) : (
                  accounts.map((account) => (
                    <div key={account.id} className="row wrap" style={{ gap: 8, alignItems: 'center' }}>
                      <span className={account.active ? undefined : 'dim'}>
                        {account.active ? '● ' : '○ '}
                        {account.label}
                      </span>
                      {account.active ? (
                        <span className="pill ok">当前</span>
                      ) : (
                        <>
                          <button className="btn sm" onClick={() => onSwitchAccount(account.id)} disabled={busy}>
                            切换
                          </button>
                          <button
                            className="btn sm ghost"
                            onClick={() => onRemoveAccount(account.id)}
                            disabled={busy}
                          >
                            删除
                          </button>
                        </>
                      )}
                    </div>
                  ))
                )}
              </>
              )
            )}

            <div className="row wrap" style={{ gap: 8 }}>
              {isAdmin && loginSupported && !loggedIn && (
                <button className="btn sm primary" onClick={() => onRun('login')} disabled={busy}>
                  登录
                </button>
              )}
              {isAdmin && loginSupported && loggedIn && (
                <button className="btn sm" onClick={() => onRun('login')} disabled={busy}>
                  {auth?.accounts?.length ? '登录其他账号' : '重新登录'}
                </button>
              )}
            </div>
          </div>
        </section>
      )}

      {/* 维护：安装 / 更新 / 卸载 / 检查更新 / 重新检测。 */}
      <section className="stack">
        <h2 className="card-section-title">维护</h2>
        <div className="card stack">
          <div className="row wrap" style={{ gap: 8 }}>
            {isAdmin && managed && !provisioning.installed && provisioning.commands?.install?.length ? (
              <button className="btn sm primary" onClick={() => onRun('install')} disabled={busy}>
                安装
              </button>
            ) : null}
            {showUpdate ? (
              <button className="btn sm primary" onClick={() => onRun('update')} disabled={busy}>
                {updateTarget ? `更新到 ${updateTarget}` : '更新'}
              </button>
            ) : null}
            {isAdmin && managed && provisioning.installed && provisioning.commands?.uninstall?.length ? (
              <button className="btn sm danger" onClick={() => onRun('uninstall')} disabled={busy}>
                卸载
              </button>
            ) : null}
            {canCheck && (
              <button className="btn sm" onClick={onCheck} disabled={checking || busy}>
                {checking ? '查询中…' : '检查更新'}
              </button>
            )}
            {isAdmin && runtime.custom && (
              <button className="btn sm danger" onClick={onDelete} disabled={busy}>
                删除内核
              </button>
            )}
            {isAdmin && (
              <button className="btn sm" onClick={onRefresh} disabled={refreshing || busy}>
                <RefreshIcon size={14} className={refreshing ? 'spin' : undefined} />
                重新检测
              </button>
            )}
            {runtime.docs_url && (
              <a className="btn sm ghost" href={runtime.docs_url} target="_blank" rel="noreferrer">
                文档 ↗
              </a>
            )}
          </div>
          {!isAdmin && (
            <p className="dim small" style={{ margin: 0 }}>
              安装 / 更新 / 卸载与登录由管理员操作；你可以查看当前状态。
            </p>
          )}
        </div>
      </section>

      {/* 任务日志：有任务才出现；关掉页面不会中断（任务在服务器本地跑，回来还能接上）。 */}
      {job && (
        <section className="stack">
          <h2 className="card-section-title">任务日志</h2>
          <div className="card stack">
            <div className="row wrap" style={{ gap: 8 }}>
              <span className={`pill ${job.status === 'running' ? 'brand' : job.status === 'ok' ? 'ok' : 'err'}`}>
                {job.status === 'running'
                  ? `正在${ACTION_LABELS[job.action]}…`
                  : job.status === 'ok'
                    ? '完成'
                    : '失败'}
              </span>
              <span className="dim small">{ACTION_LABELS[job.action]}任务在服务器本地执行，关掉页面不会中断。</span>
              {job.status === 'running' && (
                <button className="btn sm danger" onClick={onCancel}>
                  中止
                </button>
              )}
            </div>
            {job.error && <div className={`banner ${job.status === 'ok' ? 'info' : 'err'}`}>{job.error}</div>}
            {job.qr && (
              <div className="login-qr">
                <img src={job.qr} alt="登录二维码" />
                <span>用手机扫描二维码完成登录；扫码成功后状态会自动更新。</span>
              </div>
            )}
            {job.status === 'running' && (job.link || job.code) && (
              <LoginDeviceCode link={job.link} code={job.code} />
            )}
            {job.inputPrompt && job.status === 'running' && (
              <LoginInput prompt={job.inputPrompt} onSubmit={onSubmitInput} />
            )}
            <pre className="runtime-log" ref={logRef}>
              {job.lines.length === 0
                ? '等待输出…'
                : job.lines.map((line, index) => (
                    <span key={index} className={line.level === 'warn' ? 'runtime-log-warn' : undefined}>
                      {line.text}
                      {'\n'}
                    </span>
                  ))}
            </pre>
          </div>
        </section>
      )}
    </>
  )
}

/** 「检测于 …」：安装状态是后端缓存 + 定时检测的，不是每次打开页面实时探的。 */
function detectedLabel(checkedAt: string | null | undefined): string {
  return checkedAt ? `检测于 ${formatListTime(checkedAt)}` : '尚未检测'
}

/** 把冻结截止时间换算成「剩余 XX小时XX分」；已过期 / 无效返回空串。 */
function frozenRemaining(until: string | null | undefined): string {
  if (!until) return ''
  const ms = new Date(until).getTime() - Date.now()
  if (!Number.isFinite(ms) || ms <= 0) return ''
  const totalMinutes = Math.ceil(ms / 60000)
  const hours = Math.floor(totalMinutes / 60)
  const minutes = totalMinutes % 60
  return hours > 0 ? `${hours}小时${minutes}分` : `${minutes}分`
}

/** 内核账号池面板：轮询策略 + 拖拽排序 + 冻结 / 解冻。 */
function KernelAccountPoolPanel({
  runtime,
  auth,
  busy,
  onAuthChange,
  onSwitchAccount,
  onRemoveAccount,
}: {
  runtime: AgentRuntime
  auth: RuntimeAuth
  busy: boolean
  onAuthChange: (next: RuntimeAuth) => void
  onSwitchAccount: (accountId: string) => void
  onRemoveAccount: (accountId: string) => void
}) {
  const pool = auth.pool ?? null
  const [enabled, setEnabled] = useState(pool?.enabled ?? false)
  const [maxConcurrent, setMaxConcurrent] = useState(pool?.max_concurrent_per_member ?? 3)
  const [freezeHours, setFreezeHours] = useState((pool?.freeze_seconds ?? 86400) / 3600)
  const [autoRetry, setAutoRetry] = useState(pool?.auto_retry_on_quota ?? true)
  const [maxRetries, setMaxRetries] = useState(pool?.max_retries ?? 2)
  const [localAccounts, setLocalAccounts] = useState<RuntimeAccount[]>(
    Array.isArray(auth.accounts) ? auth.accounts : [],
  )
  const [dragIndex, setDragIndex] = useState<number | null>(null)
  const [saving, setSaving] = useState(false)
  const [actionBusy, setActionBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [, setTick] = useState(0)
  const poolKey = pool
    ? `${pool.enabled}|${pool.max_concurrent_per_member}|${pool.freeze_seconds}|${pool.auto_retry_on_quota}|${pool.max_retries}`
    : ''

  useEffect(() => {
    if (!pool) return
    setEnabled(pool.enabled)
    setMaxConcurrent(pool.max_concurrent_per_member)
    setFreezeHours(pool.freeze_seconds / 3600)
    setAutoRetry(pool.auto_retry_on_quota)
    setMaxRetries(pool.max_retries)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [poolKey])

  useEffect(() => {
    setLocalAccounts(Array.isArray(auth.accounts) ? auth.accounts : [])
  }, [auth.accounts])

  // 冻结倒计时每分钟刷新一次；若有冻结项到期，自动向后端拉一次最新状态。
  useEffect(() => {
    const timer = window.setInterval(() => {
      setTick((n) => n + 1)
      const now = Date.now()
      const hasExpired = localAccounts.some(
        (a) => a.status === 'frozen' && a.frozen_until && Date.parse(a.frozen_until) <= now,
      )
      if (hasExpired) {
        void api
          .getRuntimeAuth(runtime.id)
          .then((next) => onAuthChange(next))
          .catch(() => undefined)
      }
    }, 60000)
    return () => window.clearInterval(timer)
  }, [localAccounts, onAuthChange, runtime.id])

  const savePool = async () => {
    setSaving(true)
    setError(null)
    try {
      const body: KernelAccountPool = {
        enabled,
        strategy: pool?.strategy ?? 'sequential_sticky',
        sticky: pool?.sticky ?? true,
        max_concurrent_per_member: Math.max(1, Math.floor(Number(maxConcurrent) || 1)),
        freeze_seconds: Math.max(60, Math.round((Number(freezeHours) || 1) * 3600)),
        auto_retry_on_quota: autoRetry,
        max_retries: Math.max(0, Math.floor(Number(maxRetries) || 0)),
      }
      await api.updateKernelAccountPool(runtime.id, body)
      onAuthChange(await api.getRuntimeAuth(runtime.id))
    } catch (e) {
      setError(describe(e))
    } finally {
      setSaving(false)
    }
  }

  const applyAuth = async (action: () => Promise<RuntimeAuth>) => {
    setActionBusy(true)
    setError(null)
    try {
      onAuthChange(await action())
    } catch (e) {
      setError(describe(e))
    } finally {
      setActionBusy(false)
    }
  }

  const commitOrder = async (next: RuntimeAccount[]) => {
    const previous = localAccounts
    setLocalAccounts(next)
    setError(null)
    try {
      onAuthChange(await api.reorderRuntimeAccounts(runtime.id, next.map((a) => a.id)))
    } catch (e) {
      setLocalAccounts(previous)
      setError(describe(e))
    }
  }

  const move = (from: number, to: number) => {
    if (to < 0 || to >= localAccounts.length || from === to) return
    const next = [...localAccounts]
    const [item] = next.splice(from, 1)
    next.splice(to, 0, item)
    void commitOrder(next)
  }

  const dropAt = (targetIndex: number) => {
    if (dragIndex === null || dragIndex === targetIndex) return
    const from = dragIndex
    setDragIndex(null)
    move(from, targetIndex)
  }

  const disabled = busy || actionBusy

  return (
    <div className="stack">
      <div className="banner info">
        按拖拽顺序优先使用；同会话保持原账号以最大化缓存，新会话从 #1 开始，单账号达到并发上限后自动进入下一个账号。
      </div>
      {error && <div className="banner err">{error}</div>}
      <div className="account-pool-form">
        <label className="row" style={{ gap: 8, alignItems: 'center' }}>
          <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
          <span>启用多账号自动轮询</span>
        </label>
        <div className="row wrap" style={{ gap: 12, alignItems: 'center' }}>
          <label className="row" style={{ gap: 6, alignItems: 'center' }}>
            <span className="small">单账号并发上限</span>
            <input
              className="input"
              type="number"
              min={1}
              max={64}
              value={maxConcurrent}
              onChange={(e) => setMaxConcurrent(Number(e.target.value))}
              style={{ width: 90 }}
            />
          </label>
          <label className="row" style={{ gap: 6, alignItems: 'center' }}>
            <span className="small">额度用尽冻结时长（小时）</span>
            <input
              className="input"
              type="number"
              min={1}
              max={720}
              value={freezeHours}
              onChange={(e) => setFreezeHours(Number(e.target.value))}
              style={{ width: 90 }}
            />
            {[1, 6, 24].map((h) => (
              <button
                key={h}
                className="btn sm ghost"
                type="button"
                onClick={() => setFreezeHours(h)}
              >
                {h}h
              </button>
            ))}
          </label>
        </div>
        <div className="row wrap" style={{ gap: 12, alignItems: 'center' }}>
          <label className="row" style={{ gap: 6, alignItems: 'center' }}>
            <input
              type="checkbox"
              checked={autoRetry}
              onChange={(e) => setAutoRetry(e.target.checked)}
            />
            <span className="small">首响应前遇额度不足自动切换下一账号重试</span>
          </label>
          <label className="row" style={{ gap: 6, alignItems: 'center' }}>
            <span className="small">最多重试次数</span>
            <input
              className="input"
              type="number"
              min={0}
              max={16}
              value={maxRetries}
              onChange={(e) => setMaxRetries(Number(e.target.value))}
              style={{ width: 80 }}
            />
          </label>
          <button
            className="btn sm primary"
            type="button"
            onClick={() => void savePool()}
            disabled={saving || busy}
          >
            {saving ? '保存中…' : '保存策略'}
          </button>
        </div>
      </div>

      {localAccounts.length === 0 ? (
        <div className="dim small">
          还没有保存的账号 —— 先在上方「登录」完成授权后会自动加入账号队列。
        </div>
      ) : (
        <div className="account-pool-list">
          {localAccounts.map((account, index) => {
            const status = account.status ?? 'ready'
            const leases = account.active_leases ?? 0
            const remaining = status === 'frozen' ? frozenRemaining(account.frozen_until) : ''
            return (
              <div
                key={account.id}
                className={`account-pool-row ${dragIndex === index ? 'dragging' : ''}`}
                draggable={!disabled && localAccounts.length > 1}
                onDragStart={(e) => {
                  e.dataTransfer.setData('text/plain', String(index))
                  e.dataTransfer.effectAllowed = 'move'
                  setDragIndex(index)
                }}
                onDragOver={(e) => e.preventDefault()}
                onDrop={() => dropAt(index)}
                onDragEnd={() => setDragIndex(null)}
              >
                <span className="account-drag-handle" title="拖拽排序" aria-hidden="true">
                  ⋮⋮
                </span>
                <span className="account-order">#{index + 1}</span>
                <span className="account-name">{account.label}</span>
                {pool?.enabled && leases > 0 && (
                  <span className="pill brand">
                    运行中 {leases}/{pool.max_concurrent_per_member}
                  </span>
                )}
                {status === 'frozen' && (
                  <span className="pill warn" title={account.freeze_reason ?? undefined}>
                    冻结中{remaining ? ` · 剩余 ${remaining}` : ''}
                  </span>
                )}
                {status === 'disabled' && <span className="pill">已停用 / 需重登</span>}
                {status === 'ready' && (
                  <span className={`pill ${account.active && !pool?.enabled ? 'ok' : ''}`}>
                    {pool?.enabled ? '可用' : account.active ? '当前' : '已保存'}
                  </span>
                )}
                <span className="account-actions">
                  <button
                    className="btn sm ghost"
                    type="button"
                    onClick={() => move(index, index - 1)}
                    disabled={disabled || index === 0}
                  >
                    ↑
                  </button>
                  <button
                    className="btn sm ghost"
                    type="button"
                    onClick={() => move(index, index + 1)}
                    disabled={disabled || index === localAccounts.length - 1}
                  >
                    ↓
                  </button>
                  {status === 'frozen' && (
                    <button
                      className="btn sm primary"
                      type="button"
                      onClick={() =>
                        void applyAuth(() => api.unfreezeRuntimeAccount(runtime.id, account.id))
                      }
                      disabled={disabled}
                    >
                      恢复活跃
                    </button>
                  )}
                  {status === 'disabled' && (
                    <button
                      className="btn sm"
                      type="button"
                      onClick={() =>
                        void applyAuth(() => api.unfreezeRuntimeAccount(runtime.id, account.id))
                      }
                      disabled={disabled}
                    >
                      恢复可用
                    </button>
                  )}
                  {status === 'ready' && (
                    <>
                      <button
                        className="btn sm ghost"
                        type="button"
                        onClick={() =>
                          void applyAuth(() => api.freezeRuntimeAccount(runtime.id, account.id))
                        }
                        disabled={disabled}
                      >
                        手动冻结
                      </button>
                      <button
                        className={`btn sm${pool?.enabled ? ' ghost' : ''}`}
                        type="button"
                        onClick={() => onSwitchAccount(account.id)}
                        disabled={disabled}
                      >
                        切换
                      </button>
                    </>
                  )}
                  <button
                    className="btn sm ghost"
                    type="button"
                    onClick={() =>
                      void applyAuth(() =>
                        api.patchRuntimeAccount(runtime.id, account.id, {
                          enabled: !(account.enabled ?? true),
                        }),
                      )
                    }
                    disabled={disabled}
                  >
                    {(account.enabled ?? true) ? '停用' : '启用'}
                  </button>
                  <button
                    className="btn sm ghost"
                    type="button"
                    onClick={() => onRemoveAccount(account.id)}
                    disabled={disabled}
                  >
                    删除
                  </button>
                </span>
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
