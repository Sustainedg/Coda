import { useEffect, useRef, useState } from 'react'
import { api, updateStream } from '../../lib/api'
import { DEFAULT_CHECK_HOUR, useAutoCheckUpdates } from '../../lib/autoCheckUpdates'
import { CheckIcon, SettingsIcon } from '../../components/Icons'
import type { UpdateStatus } from '../../lib/types'
import { refreshShell } from '../pwa'
import { describeError } from '../util'
import { MobileSheet } from './MobileSheet'

/** 进行中的动作：检测 / 安装 / 回滚 / 等后端重启（区分更新与回滚，按钮文案才准确）。 */
type Phase = 'check' | 'install' | 'rollback' | 'waiting-update' | 'waiting-rollback' | null

/**
 * 移动端「设置 → 版本更新」面板（仅管理员渲染，接口本身也要求管理员）。
 *
 * 与桌面端 `components/UpdatePanel.tsx` 共用后端同一条 GitHub Release 通道：
 * 检测 → 下载安装 / 回滚 → 后端 `execv` 原地重启。移动端是 PWA，重启回来后
 * **不能只 reload**：独立应用里的 Service Worker 还缓存着旧外壳，得走
 * `pwa.ts:refreshShell()` 先清缓存再重载，才会拿到新构建产物。
 *
 * 交互按触屏重做：版本号一行、动作按钮一行；自动检查设置收进底部弹层。
 */
export function MobileUpdatePanel({ currentVersion }: { currentVersion: string }) {
  const [status, setStatus] = useState<UpdateStatus | null>(null)
  const [checking, setChecking] = useState(false)
  const [phase, setPhase] = useState<Phase>(null)
  const [log, setLog] = useState<string[]>([])
  const [error, setError] = useState<string | null>(null)
  const [doneBanner, setDoneBanner] = useState<string | null>(null)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const autoCheck = useAutoCheckUpdates()

  const timerRef = useRef<number | null>(null)
  /** 已进入「等重启」：此时 SSE 断开是预期行为，不能当成更新失败。 */
  const waitingRef = useRef(false)
  const logRef = useRef<HTMLPreElement | null>(null)

  useEffect(() => {
    return () => {
      if (timerRef.current) window.clearInterval(timerRef.current)
    }
  }, [])

  useEffect(() => {
    const node = logRef.current
    if (node) node.scrollTop = node.scrollHeight
  }, [log])

  const appendLog = (line: string) => setLog((prev) => [...prev, line])

  const loadStatus = async (withCheck: boolean) => {
    setChecking(withCheck)
    setPhase(withCheck ? 'check' : null)
    setError(null)
    try {
      setStatus(withCheck ? await api.updateCheck() : await api.updateStatus())
    } catch (e) {
      setError(describeError(e))
    } finally {
      setChecking(false)
      setPhase(null)
    }
  }

  // 首次挂载先拿本地状态；开着自动检查才打 GitHub（默认关闭，别让进设置页就发远端请求）。
  useEffect(() => {
    void loadStatus(autoCheck.hour !== null)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    if (!status?.pending_restart) return
    const { action, version, from_version } = status.pending_restart
    setDoneBanner(
      action === 'update'
        ? `已更新 ${from_version} → ${version}，服务已重启`
        : `已回滚到 ${version}（来自 ${from_version}）`,
    )
    const timer = window.setTimeout(() => setDoneBanner(null), 10_000)
    return () => window.clearTimeout(timer)
  }, [status?.pending_restart])

  /** 轮询 /api/health 直到后端回来（版本号变成目标版本），然后清缓存重载。 */
  const waitRestart = (targetVersion: string, action: 'update' | 'rollback') => {
    waitingRef.current = true
    setPhase(action === 'update' ? 'waiting-update' : 'waiting-rollback')
    appendLog('服务正在重启，等待恢复…')
    let attempts = 0
    timerRef.current = window.setInterval(async () => {
      attempts += 1
      try {
        const health = await api.health()
        if (health.status === 'ok' && health.version === targetVersion) {
          if (timerRef.current) window.clearInterval(timerRef.current)
          appendLog(`已恢复到 ${health.version}，刷新应用…`)
          // PWA 要点：直接 reload 可能继续用旧外壳，先清掉 Service Worker 的离线缓存。
          await refreshShell()
        }
      } catch {
        // 重启窗口期：连接被拒 / 被掐断都正常，继续轮询。
      }
      if (attempts > 120) {
        if (timerRef.current) window.clearInterval(timerRef.current)
        waitingRef.current = false
        setPhase(null)
        setError('服务 2 分钟内没有恢复，请查看服务日志排查启动失败原因')
      }
    }, 1000)
  }

  const runStream = (path: '/api/update/install' | '/api/update/rollback') => {
    waitingRef.current = false
    setPhase(path === '/api/update/install' ? 'install' : 'rollback')
    setError(null)
    setLog([])
    appendLog(path === '/api/update/install' ? '开始更新…' : '开始回滚…')
    updateStream(path, (event) => {
      if (event.type === 'update.downloading') {
        appendLog(`下载 ${event.version}（${Math.round(event.size / 1024 / 1024)} MB）…`)
      } else if (event.type === 'update.restarting') {
        appendLog(`${event.action === 'update' ? '安装' : '回滚'}完成：${event.version}`)
        waitRestart(event.version, event.action)
      } else if (event.type === 'update.error') {
        waitingRef.current = false
        appendLog(`失败：${event.message}`)
        setError(event.message)
        setPhase(null)
      }
    }).catch((e: unknown) => {
      // 重启开始时 SSE 必然断开：这不是失败，等 health 轮询有结论。
      if (waitingRef.current) return
      setError(describeError(e))
      setPhase(null)
    })
  }

  const busy = phase !== null
  const current = status?.current_version || currentVersion || '…'
  const updateAvailable = Boolean(
    status?.update_available && status.latest && status.latest.version !== current,
  )
  const upToDate = Boolean(status?.latest && status.latest.version === current)

  return (
    <section className="stack">
      <h2 className="card-section-title">版本更新</h2>

      {doneBanner && (
        <div className="banner ok m-update-done">
          <span className="m-update-done-check">
            <CheckIcon size={14} />
          </span>
          {doneBanner}
        </div>
      )}
      {error && <div className="banner err">{error}</div>}

      {/* 版本号 + 状态一行，动作按钮单独一行：手机上按钮挨着文字会挤成一团。 */}
      <div className={`card m-update-card${phase ? ' busy' : ''}`}>
        {phase && <span className="m-update-progress" aria-hidden />}
        <div className="m-update-version-row">
          <span className="m-update-current">{current}</span>
          {updateAvailable && (
            <>
              <span className="m-update-arrow hot" aria-hidden>
                →
              </span>
              <span className="m-update-next">{status?.latest?.version}</span>
            </>
          )}
          {upToDate && (
            <span className="m-update-up-to-date">
              <CheckIcon size={13} /> 已是最新
            </span>
          )}
          <button
            className="m-icon-btn"
            onClick={() => setSettingsOpen(true)}
            aria-label="更新设置"
            aria-haspopup="dialog"
            title="更新设置（自动检查）"
          >
            <SettingsIcon size={17} />
          </button>
        </div>

        <div className="m-update-actions">
          <button className="btn sm" disabled={busy || checking} onClick={() => void loadStatus(true)}>
            {checking ? '检测中…' : '检测更新'}
          </button>
          {status?.can_install && updateAvailable && (
            <button className="btn sm primary" disabled={busy} onClick={() => runStream('/api/update/install')}>
              {phase === 'install' || phase === 'waiting-update' ? '更新中…' : '更新'}
            </button>
          )}
          {status?.rollback_available && (
            <button className="btn sm ghost" disabled={busy} onClick={() => runStream('/api/update/rollback')}>
              {phase === 'rollback' || phase === 'waiting-rollback' ? '回滚中…' : '回滚'}
            </button>
          )}
        </div>

        {status?.mode === 'source' && (
          <p className="m-update-hint">
            源码模式：请在仓库里 <code className="mono-sm">git pull</code> 后重启服务。
          </p>
        )}
        {!status && !error && <p className="m-update-hint">正在读取版本状态…</p>}
      </div>

      {/* 日志只在有动作时出现：设置页平时不留一块空终端。 */}
      {log.length > 0 && (
        <pre ref={logRef} className="m-update-log mono-sm">
          {log.join('\n')}
        </pre>
      )}

      {settingsOpen && (
        <UpdateSettingsSheet
          hour={autoCheck.hour}
          onSave={(next) => {
            autoCheck.setHour(next)
            setSettingsOpen(false)
            if (next !== null) void loadStatus(true)
          }}
          onClose={() => setSettingsOpen(false)}
        />
      )}
    </section>
  )
}

/**
 * 更新设置弹层：只留一个开关。
 *
 * 桌面端还会选「每天几点」；手机上这个偏好实际生效的时机是「打开设置页时检测一次」，
 * 所以只给开关，不去展示一个用户以为会定时执行的时刻。偏好与桌面端共用 localStorage。
 */
function UpdateSettingsSheet({
  hour,
  onSave,
  onClose,
}: {
  hour: number | null
  onSave: (hour: number | null) => void
  onClose: () => void
}) {
  const [enabled, setEnabled] = useState(hour !== null)
  return (
    <MobileSheet
      title="更新设置"
      onClose={onClose}
      footer={
        <>
          <button className="btn ghost" onClick={onClose}>
            取消
          </button>
          <button className="btn primary" onClick={() => onSave(enabled ? (hour ?? DEFAULT_CHECK_HOUR) : null)}>
            保存
          </button>
        </>
      }
    >
      <label className="m-update-toggle">
        <span className="m-item-main">
          <span className="m-update-toggle-title">自动检查更新</span>
          <span className="m-update-toggle-sub">打开设置页时检测一次远端 Release（仅本机偏好）</span>
        </span>
        <input
          type="checkbox"
          checked={enabled}
          onChange={(event) => setEnabled(event.target.checked)}
          aria-label="开启自动检查更新"
        />
      </label>
    </MobileSheet>
  )
}
