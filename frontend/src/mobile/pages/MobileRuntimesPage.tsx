import { useEffect, useRef, useState } from 'react'
import { AddKernelForm } from '../../components/AddKernelForm'
import { useAuth } from '../../components/AuthGate'
import { RefreshIcon } from '../../components/Icons'
import { KernelLogo } from '../../components/KernelLogo'
import { KernelNetworkPanel } from '../../components/KernelNetworkPanel'
import { LoginDeviceCode } from '../../components/LoginDeviceCode'
import { LoginInput } from '../../components/LoginInput'
import { api } from '../../lib/api'
import { HIDDEN_RUNTIME_IDS } from '../../lib/runtimeUi'
import { parseVersion, updateTargetOf } from '../../lib/runtimeVersion'
import type {
  AgentRuntime,
  KernelAccountPool,
  ProvisionEvent,
  ProvisionJobInfo,
  RuntimeAction,
  RuntimeAccount,
  RuntimeAuth,
} from '../../lib/types'
import { MobileSheet } from '../components/MobileSheet'
import { MobileTopBar } from '../components/MobileTopBar'
import { describeError, relativeTime } from '../util'

const ACTION_LABELS: Record<RuntimeAction, string> = {
  install: '安装',
  update: '更新',
  uninstall: '卸载',
  login: '登录',
}

interface LogLine {
  text: string
  level?: string
}

interface Job {
  runtimeId: string
  name: string
  action: RuntimeAction
  lines: LogLine[]
  /** 登录动作产出的二维码（data URL）；其它动作恒为 null */
  qr?: string | null
  /** 双向登录请求输入时的提示文本（OAuth 授权码）；没有则隐藏输入框 */
  inputPrompt?: string | null
  /** 设备码登录的授权页面链接；任务结束后清空 */
  link?: string | null
  /** 设备码登录的配对码；任务结束后清空 */
  code?: string | null
  status: 'running' | 'ok' | 'error'
  error?: string | null
}

/**
 * 内核管理（移动端）：与桌面端同一套接口，交互改成卡片 + 底部弹层。
 *
 * 这里只管「装 / 升 / 卸」这一件事；用某个内核的智能体（网关 · 模型 · 人格）在「智能体」页维护。
 * 日志在弹层里滚动，可随时中止。
 */
export function MobileRuntimesPage() {
  const { isAdmin } = useAuth()
  const [runtimes, setRuntimes] = useState<AgentRuntime[]>([])
  const [refreshing, setRefreshing] = useState<Record<string, boolean>>({})
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [job, setJob] = useState<Job | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const showLogRef = useRef(false)
  const [showLog, setShowLog] = useState(false)
  const [provisionJobs, setProvisionJobs] = useState<Record<string, ProvisionJobInfo>>({})
  /** 账号型内核的登录状态（按内核 id 缓存） */
  const [auth, setAuth] = useState<Record<string, RuntimeAuth | null>>({})
  const [authLoading, setAuthLoading] = useState<Record<string, boolean>>({})
  /** 「添加内核」弹层（表单与桌面端共用 `components/AddKernelForm.tsx`）。 */
  const [adding, setAdding] = useState(false)
  /** 正在看网络设置的内核 id（每个内核一张弹层，与桌面详情页同一份面板）。 */
  const [networkId, setNetworkId] = useState<string | null>(null)
  /** 正在看「账号与轮询」的内核 id。 */
  const [poolRuntimeId, setPoolRuntimeId] = useState<string | null>(null)

  const logRef = useRef<HTMLPreElement>(null)

  /** 「检查更新」按钮：强刷一次远端版本并把结果回写进列表状态（后端同时回写缓存）。 */
  const checkLatest = async (runtime: AgentRuntime) => {
    if (!runtime.provisioning.commands?.latest?.length) return
    setRuntimes((prev) =>
      prev.map((item) =>
        item.id === runtime.id
          ? { ...item, latest: { supported: false, latest: null, command: null, error: null } }
          : item,
      ),
    )
    try {
      const result = await api.checkRuntimeLatest(runtime.id)
      setRuntimes((prev) =>
        prev.map((item) => (item.id === runtime.id ? { ...item, latest: result } : item)),
      )
    } catch (e) {
      setRuntimes((prev) =>
        prev.map((item) =>
          item.id === runtime.id
            ? {
                ...item,
                latest: { supported: false, latest: null, error: describeError(e) },
              }
            : item,
        ),
      )
    }
  }

  /** 强制重测一个内核（后端把结果写回缓存，界面直接用新值覆盖）。 */
  const refreshStatus = async (runtime: AgentRuntime) => {
    setRefreshing((prev) => ({ ...prev, [runtime.id]: true }))
    try {
      const status = await api.refreshRuntime(runtime.id)
      setRuntimes((prev) =>
        prev.map((item) =>
          item.id === runtime.id
            ? {
                ...item,
                provisioning: {
                  ...item.provisioning,
                  installed: status.installed,
                  version: status.version ?? null,
                  path: status.installed ? status.detail ?? null : null,
                  checked_at: status.checked_at ?? null,
                },
              }
            : item,
        ),
      )
      setError(null)
    } catch (e) {
      setError(describeError(e))
    } finally {
      setRefreshing((prev) => ({ ...prev, [runtime.id]: false }))
    }
  }

  /** 读取账号型内核的登录状态（刷新列表、登录结束后调用）。 */
  const loadAuth = async (runtime: AgentRuntime) => {
    setAuthLoading((prev) => ({ ...prev, [runtime.id]: true }))
    try {
      const status = await api.getRuntimeAuth(runtime.id)
      setAuth((prev) => ({ ...prev, [runtime.id]: status }))
    } catch (e) {
      setAuth((prev) => ({
        ...prev,
        [runtime.id]: { supported: false, required: false, logged_in: null, detail: describeError(e) },
      }))
    } finally {
      setAuthLoading((prev) => ({ ...prev, [runtime.id]: false }))
    }
  }

  /** 多账号内核：切换一个已保存的账号（移动端直接点账号名）。 */
  const switchAccount = async (runtime: AgentRuntime, accountId: string) => {
    try {
      const status = await api.activateRuntimeAccount(runtime.id, accountId)
      setAuth((prev) => ({ ...prev, [runtime.id]: status }))
    } catch (e) {
      setError(describeError(e))
    }
  }

  /** 删除一个用户自建的内核（内置内核没有删除入口）；仍被智能体引用时后端 409。 */
  const removeKernel = async (runtime: AgentRuntime) => {
    if (
      !confirm(
        `确认删除内核「${runtime.name}」？\n它随内核创建的网关也会一并删除；仍被智能体引用时会被拒绝。`,
      )
    )
      return
    try {
      await api.deleteCustomKernel(runtime.id)
      await reload()
    } catch (e) {
      setError(describeError(e))
    }
  }

  const reload = async () => {
    try {
      // 无实体的内核（自定义 CLI / OpenAI 兼容）不进列表 —— 见 HIDDEN_RUNTIME_IDS 的说明。
      const items = (await api.listRuntimes()).filter((item) => !HIDDEN_RUNTIME_IDS.has(item.id))
      setRuntimes(items)
      setError(null)
      // 账号型内核：列表里带登录状态的，顺手探一次（有登录命令或实现了登录态探测）。
      for (const item of items) {
        if (
          item.provisioning.installed &&
          (item.provisioning.commands?.login?.length || item.auth_supported)
        ) {
          void loadAuth(item)
        }
      }
      // 远端最新版本随列表接口的缓存返回（runtime.latest），不再前端逐个查询。
      setLoading(false)
      try {
        const jobs = await api.listProvisionJobs()
        setProvisionJobs(Object.fromEntries(jobs.map((j) => [j.runtime_id, j])))
      } catch {
        /* 忽略 */
      }
    } catch (e) {
      setError(describeError(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void reload()
    return () => abortRef.current?.abort()
  }, [])

  useEffect(() => {
    if (logRef.current) {
      logRef.current.scrollTop = logRef.current.scrollHeight
    }
  }, [job?.lines])

  /** 双向登录：把界面输入的授权码写回正在等待的登录进程。 */
  const submitLoginInput = async (text: string) => {
    if (!job) return
    try {
      await api.loginRuntimeInput(job.runtimeId, text)
      setJob((prev) => (prev ? { ...prev, inputPrompt: null } : prev))
    } catch (e) {
      setJob((prev) => (prev ? { ...prev, error: describeError(e) } : prev))
    }
  }

  const start = async (runtime: AgentRuntime, action: RuntimeAction) => {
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
    setShowLog(true)
    showLogRef.current = true
    setProvisionJobs((prev) => ({
      ...prev,
      [runtime.id]: { runtime_id: runtime.id, name: runtime.name, action, status: 'running', started_at: Date.now() / 1000 },
    }))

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
          prev ? { ...prev, status: event.ok ? 'ok' : 'error', error: event.error, link: null, code: null } : prev,
        )
        if (event.auth) {
          setAuth((prev) => ({ ...prev, [runtime.id]: event.auth ?? null }))
        }
        setProvisionJobs((prev) =>
          prev[runtime.id]
            ? { ...prev, [runtime.id]: { ...prev[runtime.id], status: event.ok ? 'ok' : 'error', error: event.error } }
            : prev,
        )
        if (!showLogRef.current) {
          setShowLog(true)
          showLogRef.current = true
        }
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
        prev ? { ...prev, status: 'error', error: controller.signal.aborted ? '已中止' : describeError(e) } : prev,
      )
      if (!showLogRef.current) {
        setShowLog(true)
        showLogRef.current = true
      }
    } finally {
      abortRef.current = null
      void reload()
      if (action === 'login') void loadAuth(runtime)
    }
  }

  /** 从后端重连到一个进行中 / 已完成的任务，获取全部日志。 */
  const viewProgress = async (runtimeId: string) => {
    const info = provisionJobs[runtimeId]
    if (!info) return
    setShowLog(true)
    showLogRef.current = true
    if (job && job.runtimeId === runtimeId && job.lines.length > 0) return
    setJob({
      runtimeId,
      name: info.name,
      action: info.action,
      lines: [],
      qr: null,
      inputPrompt: null,
      link: null,
      code: null,
      status: info.status,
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
          prev ? { ...prev, status: event.ok ? 'ok' : 'error', error: event.error, link: null, code: null } : prev,
        )
        if (event.auth) {
          setAuth((prev) => ({ ...prev, [runtimeId]: event.auth ?? null }))
        }
        setProvisionJobs((prev) =>
          prev[runtimeId]
            ? { ...prev, [runtimeId]: { ...prev[runtimeId], status: event.ok ? 'ok' : 'error', error: event.error } }
            : prev,
        )
      }
    }
    try {
      await api.streamProvisionJob(runtimeId, onEvent, controller.signal)
    } catch {
      /* 忽略 */
    } finally {
      abortRef.current = null
      void reload()
    }
  }

  return (
    <div className="m-page">
      <MobileTopBar
        title="内核管理"
        subtitle="内核安装状态与版本"
        actions={
          <div className="row" style={{ gap: 4 }}>
            {isAdmin && (
              <button className="m-icon-btn" onClick={() => setAdding(true)} aria-label="添加内核">
                ＋
              </button>
            )}
            <button className="m-icon-btn" onClick={() => void reload()} aria-label="刷新">
              ↻
            </button>
          </div>
        }
      />
      <div className="m-page-body">
        <div className="stack">
          {error && <div className="banner err">{error}</div>}
          {loading && <div className="m-empty">正在读取内核状态…</div>}

          <div className="m-list">
            {runtimes.map((runtime) => {
              const provisioning = runtime.provisioning
              const managed = provisioning.supported
              const canCheck = isAdmin && Boolean(provisioning.commands?.latest?.length)
              const current = parseVersion(provisioning.version)
              // 只有**确认有更新**时才显示更新按钮；缓存里没查到（还没查过 /
              // 上次查询失败 / 远端不比本机新）就按已是最新兜底，界面绝不空等远端查询。
              const updateTarget = updateTargetOf(provisioning.version, runtime.latest)
              const showUpdate =
                isAdmin &&
                managed &&
                provisioning.installed &&
                Boolean(provisioning.commands?.update?.length) &&
                (updateTarget !== null || !canCheck)
              const busy = provisionJobs[runtime.id]?.status === 'running'
              const loginSupported = Boolean(provisioning.commands?.login?.length)
              // 没有登录命令、但实现了登录态探测的内核：只展示状态，不给登录按钮。
              const authSupported = loginSupported || Boolean(runtime.auth_supported)
              const authInfo = auth[runtime.id]
              const loggedIn = authInfo?.logged_in === true
              return (
                <div className="card runtime-card" key={runtime.id}>
                  <div className="runtime-head">
                    <KernelLogo logo={runtime.logo} style={runtime.logo_style} />
                    <div className="m-item-main">
                      <div className="m-item-title">{runtime.name}</div>
                      <div className="m-item-sub runtime-sub">
                        <span>{kernelSummary(runtime, current)}</span>
                        {busy ? null : provisioning.installed && current && Boolean(provisioning.commands?.latest?.length) ? (
                          updateTarget ? (
                            <span className="pill warn">可更新 {updateTarget}</span>
                          ) : (
                            <span className="pill ok" title={runtime.latest?.error ? `远端版本查询失败（${runtime.latest.error}），暂按已是最新显示` : undefined}>
                              已是最新
                            </span>
                          )
                        ) : null}
                        {authSupported && provisioning.installed && (
                          <span className={`pill ${loggedIn ? 'ok' : 'warn'}`}>
                            {authLoading[runtime.id]
                              ? '检查登录…'
                              : authInfo?.logged_in === true
                                ? '已登录'
                                : authInfo?.logged_in === false
                                  ? '未登录'
                                  : '登录未知'}
                          </span>
                        )}
                      </div>
                      <div className="dim small">{detectedLabel(provisioning.checked_at)}</div>
                    </div>
                    {/* 「重新检测」收成右上角一个小图标（状态本来就带缓存，偶尔点一次） */}
                    {isAdmin && (
                      <button
                        className="m-icon-btn"
                        onClick={() => void refreshStatus(runtime)}
                        disabled={Boolean(refreshing[runtime.id]) || busy}
                        aria-label="重新检测"
                        title="重新检测安装状态与版本"
                      >
                        <RefreshIcon size={17} className={refreshing[runtime.id] ? 'm-spin' : undefined} />
                      </button>
                    )}
                  </div>

                  {managed && provisioning.note && <div className="banner warn">{provisioning.note}</div>}

                  {/* 多账号：内核只保留当前登录态，平台把每次登录存成槽位，点一下即可切换。 */}
                  {isAdmin && authInfo?.accounts && authInfo.accounts.length > 0 && provisioning.installed && (
                    <div className="row wrap" style={{ gap: 6 }}>
                      {authInfo.accounts.map((account) =>
                        account.active ? (
                          <span key={account.id} className="pill ok">
                            ✓ {account.label}
                          </span>
                        ) : (
                          <button
                            key={account.id}
                            className="btn sm"
                            disabled={busy}
                            onClick={() => void switchAccount(runtime, account.id)}
                          >
                            {account.label}
                          </button>
                        ),
                      )}
                    </div>
                  )}

                  <div className="row wrap" style={{ gap: 6 }}>
                    {busy && (
                      <>
                        <span className="pill brand">正在{ACTION_LABELS[provisionJobs[runtime.id]!.action]}…</span>
                        <button
                          className="btn sm"
                          onClick={() => void viewProgress(runtime.id)}
                        >
                          查看进度
                        </button>
                      </>
                    )}
                    {canCheck && (
                      <button
                        className="btn sm"
                        onClick={() => void checkLatest(runtime)}
                        disabled={busy}
                      >
                        检查更新
                      </button>
                    )}
                    {isAdmin && managed && !provisioning.installed && provisioning.commands?.install?.length ? (
                      <button className="btn sm primary" onClick={() => void start(runtime, 'install')} disabled={busy}>
                        安装
                      </button>
                    ) : null}
                    {showUpdate ? (
                      <button className="btn sm primary" onClick={() => void start(runtime, 'update')} disabled={busy}>
                        {updateTarget ? `更新到 ${updateTarget}` : '更新'}
                      </button>
                    ) : null}
                    {isAdmin && loginSupported && provisioning.installed ? (
                      <button
                        className={`btn sm${loggedIn ? '' : ' primary'}`}
                        onClick={() => void start(runtime, 'login')}
                        disabled={busy}
                      >
                        {loggedIn ? (authInfo?.accounts?.length ? '登录其他账号' : '重新登录') : '登录'}
                      </button>
                    ) : null}
                    {isAdmin && managed && provisioning.installed && provisioning.commands?.uninstall?.length ? (
                      <button className="btn sm danger" onClick={() => void start(runtime, 'uninstall')} disabled={busy}>
                        卸载
                      </button>
                    ) : null}
                    {/* 网络设置对所有人可见（面板内部按管理员禁用编辑），与桌面详情页一致。 */}
                    <button className="btn sm" onClick={() => setNetworkId(runtime.id)} disabled={busy}>
                      网络
                    </button>
                    {isAdmin && runtime.supports_account_pool && provisioning.installed && authInfo?.pool && (
                      <button
                        className="btn sm"
                        onClick={() => setPoolRuntimeId(runtime.id)}
                        disabled={busy}
                      >
                        账号与轮询
                      </button>
                    )}
                    {isAdmin && runtime.custom && (
                      <button className="btn sm danger" onClick={() => void removeKernel(runtime)} disabled={busy}>
                        删除内核
                      </button>
                    )}
                    {runtime.docs_url && (
                      <a className="btn sm ghost" href={runtime.docs_url} target="_blank" rel="noreferrer">
                        文档 ↗
                      </a>
                    )}
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      </div>

      {adding && (
        <MobileSheet title="添加内核" onClose={() => setAdding(false)} full>
          <AddKernelForm
            onSaved={async () => {
              setAdding(false)
              await reload()
            }}
            footer={({ saving, submit }) => (
              <button className="btn primary block" onClick={submit} disabled={saving}>
                {saving ? '保存中…' : '添加内核'}
              </button>
            )}
          />
        </MobileSheet>
      )}

      {networkId && (
        <MobileSheet title="网络设置" onClose={() => setNetworkId(null)}>
          <KernelNetworkPanel typeId={networkId} />
        </MobileSheet>
      )}

      {poolRuntimeId && (() => {
        const runtime = runtimes.find((item) => item.id === poolRuntimeId)
        const authInfo = auth[poolRuntimeId]
        if (!runtime || !authInfo) return null
        return (
          <MobileSheet title="账号与轮询" onClose={() => setPoolRuntimeId(null)} full>
            <MobileAccountPoolSheet
              runtime={runtime}
              auth={authInfo}
              onAuthChange={(next) =>
                setAuth((prev) => ({ ...prev, [runtime.id]: next }))
              }
            />
          </MobileSheet>
        )
      })()}

      {job && showLog && (
        <MobileSheet
          title={`${ACTION_LABELS[job.action]}「${job.name}」`}
          onClose={() => {
            if (job.status === 'running') {
              setShowLog(false)
              showLogRef.current = false
            } else {
              if (job) void api.clearProvisionJob(job.runtimeId).catch(() => {})
              setProvisionJobs((prev) => {
                const next = { ...prev }
                if (job) delete next[job.runtimeId]
                return next
              })
              setJob(null)
              setShowLog(false)
              showLogRef.current = false
            }
          }}
          full
          footer={
            job.status === 'running' ? (
              <button className="btn danger block" onClick={() => abortRef.current?.abort()}>
                中止
              </button>
            ) : (
              <button
                className="btn block"
                onClick={() => {
                  if (job) void api.clearProvisionJob(job.runtimeId).catch(() => {})
                  setProvisionJobs((prev) => {
                    const next = { ...prev }
                    if (job) delete next[job.runtimeId]
                    return next
                  })
                  setJob(null)
                  setShowLog(false)
                  showLogRef.current = false
                }}
              >
                关闭
              </button>
            )
          }
        >
          <div className="stack" style={{ gap: 10 }}>
            <div className="row wrap" style={{ gap: 8 }}>
              <span className={`pill ${job.status === 'running' ? 'brand' : job.status === 'ok' ? 'ok' : 'err'}`}>
                {job.status === 'running' ? '进行中…' : job.status === 'ok' ? '完成' : '失败'}
              </span>
              <span className="dim small">任务在服务器本地执行。</span>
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
              <LoginInput prompt={job.inputPrompt} onSubmit={submitLoginInput} />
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
        </MobileSheet>
      )}
    </div>
  )
}

/** 卡片副标题：所属公司 + 当前版本（卡片上只留这三样，其余信息收进按钮后面的动作里）。 */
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

/** 「检测于 …」：安装状态由后端缓存 + 定时检测，不是每次打开页面实时探的。 */
function detectedLabel(checkedAt: string | null | undefined): string {
  const text = relativeTime(checkedAt)
  return text ? `检测于 ${text}` : '尚未检测'
}

/** 冻结剩余时间（移动端）：已过期返回空串。 */
function frozenRemainingMobile(until: string | null | undefined): string {
  if (!until) return ''
  const ms = new Date(until).getTime() - Date.now()
  if (!Number.isFinite(ms) || ms <= 0) return ''
  const totalMinutes = Math.ceil(ms / 60000)
  const hours = Math.floor(totalMinutes / 60)
  const minutes = totalMinutes % 60
  return hours > 0 ? `${hours}小时${minutes}分` : `${minutes}分`
}

/** 移动端「账号与轮询」弹层内容：策略表单 + 上/下移排序 + 冻结 / 解冻。 */
function MobileAccountPoolSheet({
  runtime,
  auth,
  onAuthChange,
}: {
  runtime: AgentRuntime
  auth: RuntimeAuth
  onAuthChange: (next: RuntimeAuth) => void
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
      setError(describeError(e))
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
      setError(describeError(e))
    } finally {
      setActionBusy(false)
    }
  }

  const move = async (index: number, delta: number) => {
    const target = index + delta
    if (target < 0 || target >= localAccounts.length) return
    const previous = localAccounts
    const next = [...localAccounts]
    const [item] = next.splice(index, 1)
    next.splice(target, 0, item)
    setLocalAccounts(next)
    setError(null)
    try {
      onAuthChange(await api.reorderRuntimeAccounts(runtime.id, next.map((a) => a.id)))
    } catch (e) {
      setLocalAccounts(previous)
      setError(describeError(e))
    }
  }

  const disabled = actionBusy

  return (
    <div className="m-account-pool">
      {error && <div className="banner err">{error}</div>}
      <div className="m-account-pool-card">
        <label className="m-account-pool-check">
          <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
          <span>启用多账号自动轮询</span>
        </label>
        <p className="m-account-pool-hint">
          按下方顺序优先使用；同会话保持原账号以最大化缓存，新会话从 #1 开始，单账号达到并发上限后自动进入下一个账号。
        </p>
        <label className="m-account-pool-field">
          <span>单账号并发上限</span>
          <input
            type="number"
            min={1}
            max={64}
            value={maxConcurrent}
            onChange={(e) => setMaxConcurrent(Number(e.target.value))}
          />
        </label>
        <label className="m-account-pool-field">
          <span>额度用尽冻结时长（小时）</span>
          <input
            type="number"
            min={1}
            max={720}
            value={freezeHours}
            onChange={(e) => setFreezeHours(Number(e.target.value))}
          />
        </label>
        <div className="m-account-pool-quick">
          {[1, 6, 24].map((h) => (
            <button key={h} className="btn sm ghost" type="button" onClick={() => setFreezeHours(h)}>
              {h}h
            </button>
          ))}
        </div>
        <label className="m-account-pool-check">
          <input
            type="checkbox"
            checked={autoRetry}
            onChange={(e) => setAutoRetry(e.target.checked)}
          />
          <span>首响应前遇额度不足自动切换下一账号重试</span>
        </label>
        <label className="m-account-pool-field">
          <span>最多重试次数</span>
          <input
            type="number"
            min={0}
            max={16}
            value={maxRetries}
            onChange={(e) => setMaxRetries(Number(e.target.value))}
          />
        </label>
        <button
          className="btn primary block"
          type="button"
          onClick={() => void savePool()}
          disabled={saving}
        >
          {saving ? '保存中…' : '保存策略'}
        </button>
      </div>

      <div className="m-account-pool-list">
        {localAccounts.length === 0 ? (
          <div className="dim small">还没有保存的账号 —— 先在上方「登录」完成授权后会自动加入账号队列。</div>
        ) : (
          localAccounts.map((account, index) => {
            const status = account.status ?? 'ready'
            const leases = account.active_leases ?? 0
            const remaining = status === 'frozen' ? frozenRemainingMobile(account.frozen_until) : ''
            return (
              <div className="m-account-pool-row" key={account.id}>
                <div className="m-account-pool-row-head">
                  <span className="m-account-pool-order">#{index + 1}</span>
                  <span className="m-account-pool-name">{account.label}</span>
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
                </div>
                {status === 'frozen' && account.freeze_reason && (
                  <div className="dim small" style={{ marginTop: 4 }}>
                    {account.freeze_reason}
                  </div>
                )}
                <div className="m-account-pool-row-actions">
                  <button
                    className="btn sm"
                    type="button"
                    onClick={() => void move(index, -1)}
                    disabled={disabled || index === 0}
                  >
                    ↑ 上移
                  </button>
                  <button
                    className="btn sm"
                    type="button"
                    onClick={() => void move(index, 1)}
                    disabled={disabled || index === localAccounts.length - 1}
                  >
                    ↓ 下移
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
                  )}
                  {status === 'ready' && (
                    <button
                      className="btn sm ghost"
                      type="button"
                      onClick={() =>
                        void applyAuth(() => api.activateRuntimeAccount(runtime.id, account.id))
                      }
                      disabled={disabled}
                    >
                      切换
                    </button>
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
                    className="btn sm danger"
                    type="button"
                    onClick={() => {
                      if (!confirm('确认删除这份已保存的账号？当前正在使用的登录态不受影响。')) return
                      void applyAuth(() => api.removeRuntimeAccount(runtime.id, account.id))
                    }}
                    disabled={disabled}
                  >
                    删除
                  </button>
                </div>
              </div>
            )
          })
        )}
      </div>
    </div>
  )
}
