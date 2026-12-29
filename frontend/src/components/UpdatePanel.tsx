import { useEffect, useRef, useState } from 'react'
import { api, ApiError, updateStream } from '../lib/api'
import { isNetworkError } from '../lib/api'
import { DEFAULT_CHECK_HOUR, useAutoCheckUpdates } from '../lib/autoCheckUpdates'
import { desktopUpdates } from '../lib/desktop'
import { formatUpdateSourceLabel, validateUpdateBaseUrlClient } from '../lib/updateSettings'
import { CheckIcon, SettingsIcon } from './Icons'
import { Modal } from './Modal'
import type {
  DesktopUpdateBridge,
  DesktopUpdateConfig,
  DesktopUpdateState,
  UpdateConfig,
  UpdateConfigSavePayload,
  UpdateStatus,
} from '../lib/types'

/**
 * 「设置 → 关于」的版本更新面板。按运行形态分成两套：
 *
 * - **桌面端**（`window.codaDesktop.updates` 存在）：与托盘「检查桌面端更新…」
 *   共用 electron-updater，下载的是**完整安装包**，下载完点「重启安装」。
 * - **网页 / Docker 部署**：走后端 GitHub Release 通道（`coda.tar.gz`）。
 *
 * 后端通道的流程（安装 / 回滚是 SSE 长动作，最后进程会原地重启）：
 *   1. `POST /api/update/install` 逐条收 `update.*` 事件；
 *   2. 收到 `update.restarting` 后进入「等待服务回来」——轮询 `/api/health`，
 *      exec 重启有几秒不可用窗口，接口 200 且版本号变化即成功；
 *   3. 刷新整页（`location.reload()`）：前端产物也换新了，必须重载才拿到。
 *
 * 界面刻意只留版本号、状态、按钮 —— 部署形态 / 更新来源这些说明
 * 一律不写在这里（想知道的人自会去看文档）。日志小窗只在有动作时出现。
 */
export function UpdatePanel({
  currentVersion,
  onLatestRelease,
}: {
  currentVersion: string
  /** 检测到远端最新 Release 后回调（无论是否比当前新）：关于页用它把新版记录合进版本历史。 */
  onLatestRelease?: (latest: NonNullable<UpdateStatus['latest']>) => void
}) {
  // 桌面端只有一条更新通道：下载**完整安装包**（与托盘菜单同一个 electron-updater）。
  // 浏览器 / Docker 部署仍走后端 `/api/update/*`（`coda.tar.gz` 一键更新）。
  return desktopUpdates() ? (
    <DesktopUpdatePanel />
  ) : (
    <ServerUpdatePanel currentVersion={currentVersion} onLatestRelease={onLatestRelease} />
  )
}

/** 网页 / Docker 部署的版本更新面板（后端 Release 通道）。 */
function ServerUpdatePanel({
  currentVersion,
  onLatestRelease,
}: {
  currentVersion: string
  onLatestRelease?: (latest: NonNullable<UpdateStatus['latest']>) => void
}) {
  const [status, setStatus] = useState<UpdateStatus | null>(null)
  const [checking, setChecking] = useState(false)
  /** 「更新设置」弹窗开合 */
  const [settingsOpen, setSettingsOpen] = useState(false)
  /** 自动检查更新：每日检查时刻（null = 关闭，本机偏好）。开着的话挂载时也顺手打一次远端检测。 */
  const autoCheck = useAutoCheckUpdates()
  const [error, setError] = useState<string | null>(null)
  /** 进行中的动作：'check' | 'install' | 'rollback' | 'waiting'（用于禁用按钮与进度展示） */
  const [phase, setPhase] = useState<'check' | 'install' | 'rollback' | 'waiting' | null>(null)
  const [log, setLog] = useState<string[]>([])
  /** 刚完成的更新 / 回滚（重启回来后展示的结果横幅，几秒后自动消失） */
  const [doneBanner, setDoneBanner] = useState<string | null>(null)
  const timerRef = useRef<number | null>(null)
  /** 日志窗口：新行进来自动滚到底（更新中用户盯着的就是「现在跑到哪一步了」）。 */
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

  const describe = (e: unknown): string => {
    if (e instanceof ApiError) return e.message
    if (isNetworkError(e)) return '网络中断，请稍后重试'
    return String(e)
  }

  const loadStatus = async (withCheck: boolean) => {
    setChecking(withCheck)
    setPhase(withCheck ? 'check' : null)
    setError(null)
    try {
      const result = withCheck ? await api.updateCheck() : await api.updateStatus()
      setStatus(result)
      // 检测到远端 Release 就把原始信息交出去：关于页的版本记录会把新版合进时间线
      if (result.latest && onLatestRelease) onLatestRelease(result.latest)
      // 检测结果不写日志：卡片上的「✓ 已是最新 / → 新版本号」就是结果本身，
      // 再往日志里记一条「远端最新版本：…」只会像一行删不掉的残留提示。
      // 日志只留给真正的长动作（下载 / 安装 / 等重启）。
    } catch (e) {
      setError(describe(e))
    } finally {
      setChecking(false)
      setPhase(null)
    }
  }

  // 首次挂载先拿本地状态；开着自动检查就顺手打一次远端检测（否则不打 GitHub）。
  useEffect(() => {
    void loadStatus(autoCheck.hour !== null)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    if (status?.pending_restart) {
      const { action, version, from_version } = status.pending_restart
      setDoneBanner(
        action === 'update'
          ? `已更新 ${from_version} → ${version}，服务已重启`
          : `已回滚到 ${version}（来自 ${from_version}）`,
      )
      const t = window.setTimeout(() => setDoneBanner(null), 10_000)
      return () => window.clearTimeout(t)
    }
  }, [status?.pending_restart])

  /** 轮询 /api/health 直到后端回来（版本号变成目标版本），然后整页重载。 */
  const waitRestart = (targetVersion: string) => {
    setPhase('waiting')
    appendLog('服务正在重启，等待恢复…')
    let attempts = 0
    timerRef.current = window.setInterval(async () => {
      attempts += 1
      try {
        const health = await api.health()
        if (health.status === 'ok' && health.version === targetVersion) {
          if (timerRef.current) window.clearInterval(timerRef.current)
          appendLog(`已恢复到 ${health.version}，刷新页面…`)
          window.location.reload()
        }
        // 版本号没到目标：还在旧进程上（exec 未发生或仍在初始化），继续等
      } catch {
        // 重启窗口期：连接被拒 / 掐断，继续轮询
      }
      if (attempts > 120) {
        // 2 分钟还没回来：多半起不来了，停下让用户看日志
        if (timerRef.current) window.clearInterval(timerRef.current)
        setPhase(null)
        setError('服务 2 分钟内没有恢复，请查看服务日志排查启动失败原因')
      }
    }, 1000)
  }

  const runStream = (path: '/api/update/install' | '/api/update/rollback') => {
    setPhase(path === '/api/update/install' ? 'install' : 'rollback')
    setError(null)
    setLog([])
    appendLog(path === '/api/update/install' ? '开始更新…' : '开始回滚…')
    updateStream(path, (event) => {
      if (event.type === 'update.downloading') {
        appendLog(`下载 ${event.version}（${Math.round(event.size / 1024 / 1024)} MB）…`)
      } else if (event.type === 'update.restarting') {
        appendLog(`${event.action === 'update' ? '安装' : '回滚'}完成：${event.version}`)
        waitRestart(event.version)
      } else if (event.type === 'update.error') {
        appendLog(`失败：${event.message}`)
        setError(event.message)
        setPhase(null)
      }
    }).catch((e: unknown) => {
      // 流层面断开：若已进入 waiting 说明重启已开始，忽略；否则是真错误
      if (phase === 'waiting') return
      setError(describe(e))
      setPhase(null)
    })
  }

  const busy = phase !== null
  const updateAvailable = status?.update_available && status.latest && status.latest.version !== currentVersion
  const upToDate = status?.latest && status.latest.version === currentVersion

  return (
    <section className="stack">
      <h2 className="card-section-title">版本更新</h2>

      {doneBanner && (
        <div className="banner ok update-done">
          <span className="update-done-check">
            <CheckIcon size={14} />
          </span>
          {doneBanner}
        </div>
      )}
      {error && <div className="banner err">{error}</div>}

      {/* 一张卡三个元素：当前版本号、状态（最新 / 有新版本 / 进行中）、按钮。
          有新版本时右侧给「→ 新版本号」；动作进行中整卡顶部跑流动光条。 */}
      <div className={`update-card${phase ? ' busy' : ''}`}>
        {phase && <span className="update-card-progress" aria-hidden />}
        <div className="update-card-row">
          <span className="update-current">{currentVersion}</span>
          {updateAvailable && (
            <span className="update-arrow hot" aria-hidden>
              →
            </span>
          )}
          {updateAvailable && <span className="update-next">{status?.latest?.version}</span>}
          {upToDate && (
            <span className="update-up-to-date">
              <CheckIcon size={13} /> 已是最新
            </span>
          )}
          <span className="update-actions">
            <button className="btn sm" disabled={busy || checking} onClick={() => void loadStatus(true)}>
              {checking ? '检测中…' : '检测更新'}
            </button>
            {status?.can_install && updateAvailable && (
              <button className="btn sm primary" disabled={busy} onClick={() => runStream('/api/update/install')}>
                {phase === 'install' || phase === 'waiting' ? '更新中…' : '更新'}
              </button>
            )}
            {status?.rollback_available && (
              <button className="btn sm ghost" disabled={busy} onClick={() => runStream('/api/update/rollback')}>
                {phase === 'rollback' ? '回滚中…' : '回滚'}
              </button>
            )}
            {/* 更新设置：齿轮，与动作按钮一道贴右 —— 它们都是「对版本号做的事」 */}
            <button
              className="update-settings-btn"
              onClick={() => setSettingsOpen(true)}
              aria-label="更新设置"
              aria-haspopup="dialog"
              title="更新设置（自动检查的时刻）"
            >
              <SettingsIcon size={16} />
            </button>
          </span>
        </div>
        {status?.mode === 'source' && updateAvailable && (
          <p className="update-source-hint">
            源码模式：请在仓库里 <code className="mono-sm">git pull</code> 后重启服务。
          </p>
        )}
      </div>

      {/* 日志小窗：只在有动作时出现，静悄悄的界面不留一块空终端。 */}
      {log.length > 0 && (
        <pre ref={logRef} className="update-log mono-sm">
          {log.join('\n')}
        </pre>
      )}

      {/* 更新设置弹窗：自动检查的开关 + 每天几点检查（本机偏好）。 */}
      {settingsOpen && (
        <UpdateSettingsModal
          hour={autoCheck.hour}
          onSave={(next) => {
            autoCheck.setHour(next)
            setSettingsOpen(false)
          }}
          onClose={() => setSettingsOpen(false)}
        />
      )}
    </section>
  )
}

/**
 * 桌面端的版本更新面板：与托盘「检查桌面端更新…」共用同一个 electron-updater 状态机。
 *
 * 更新形态只有一种 —— **下载完整安装包**（Windows NSIS / macOS zip；Windows 支持
 * `.blockmap` 差分，只传变化的数据块）。不存在「只换后端源码」的轻量通道：
 * 新安装包里的后端代码会在下次启动时由 bootstrap.ts 物化并切 current。
 */
function DesktopUpdatePanel() {
  // 初始化时抓一次桥对象：contextBridge 的嵌套对象不保证引用稳定，
  // 直接放进 useEffect 依赖会导致每轮渲染都重新订阅。
  const [bridge] = useState(() => desktopUpdates() as DesktopUpdateBridge);
  const [state, setState] = useState<DesktopUpdateState | null>(null);
  const [checking, setChecking] = useState(false);
  /** 「更新设置」弹窗开合（备用高速更新源） */
  const [settingsOpen, setSettingsOpen] = useState(false);

  useEffect(() => {
    let alive = true;
    void bridge
      .status()
      .then((next) => {
        if (alive) setState(next);
      })
      .catch(() => undefined);
    // 后台检查 / 下载的进度由主进程推送，页面实时刷新
    const off = bridge.onState((next) => setState(next));
    return () => {
      alive = false;
      off();
    };
  }, [bridge]);

  const check = async () => {
    setChecking(true);
    try {
      setState(await bridge.check());
    } catch {
      // IPC 层失败（主进程异常 / 桥不可用）：进度事件拿不到时至少别让按钮卡死
      setState((prev) =>
        prev ? { ...prev, phase: 'error', error: '更新检查失败，请稍后重试' } : prev,
      );
    } finally {
      setChecking(false);
    }
  };

  const phase = state?.phase ?? 'idle';
  const percent = state?.percent ?? 0;
  const downloaded = phase === 'downloaded';
  const updating = checking || phase === 'checking' || phase === 'downloading';
  const unsupported = phase === 'unsupported';
  const upToDate = phase === 'up-to-date';
  const updateAvailable = Boolean(
    state?.available_version && state.available_version !== state.current_version,
  );

  return (
    <section className="stack">
      <h2 className="card-section-title">版本更新</h2>

      {state?.error && <div className="banner err">{state.error}</div>}

      <div className={`update-card${updating ? ' busy' : ''}`}>
        {updating && <span className="update-card-progress" aria-hidden />}
        <div className="update-card-row">
          <span className="update-current">{state?.current_version || '…'}</span>
          {updateAvailable && (
            <>
              <span className="update-arrow hot" aria-hidden>
                →
              </span>
              <span className="update-next">{state?.available_version}</span>
            </>
          )}
          {upToDate && (
            <span className="update-up-to-date">
              <CheckIcon size={13} /> 已是最新
            </span>
          )}
          {phase === 'downloading' && <span className="dim small">下载中 {percent}%</span>}
          {downloaded && <span className="dim small">安装包已下载</span>}
          <span className="update-actions">
            <button className="btn sm" disabled={updating || unsupported} onClick={() => void check()}>
              {updating ? '检测中…' : '检测更新'}
            </button>
            {downloaded && (
              <button className="btn sm primary" onClick={() => void bridge.install()}>
                重启安装
              </button>
            )}
            {/* 更新设置：齿轮，与动作按钮一道贴右 —— 它也是「对版本号做的事」 */}
            <button
              className="update-settings-btn"
              onClick={() => setSettingsOpen(true)}
              aria-label="更新设置"
              aria-haspopup="dialog"
              title="更新设置（备用更新源）"
            >
              <SettingsIcon size={16} />
            </button>
          </span>
        </div>
        <p className="update-source-hint">
          桌面端更新会下载完整安装包（Windows 支持差分下载，只传变化的数据块）；
          下载完成后点「重启安装」生效。
        </p>
      </div>

      {settingsOpen && (
        <DesktopUpdateSettingsModal bridge={bridge} onClose={() => setSettingsOpen(false)} />
      )}
    </section>
  );
}

/** 更新设置弹窗：自动检查偏好（本机） + 备用高速更新源 + 可选 GitHub Token（后端配置）。 */
function UpdateSettingsModal({
  hour,
  onSave,
  onClose,
}: {
  hour: number | null
  onSave: (hour: number | null) => void
  onClose: () => void
}) {
  const [enabled, setEnabled] = useState(hour !== null)
  const [pick, setPick] = useState(hour ?? DEFAULT_CHECK_HOUR)
  /** 服务端配置：打开弹窗时加载，失败显式展示并可重试 */
  const [config, setConfig] = useState<UpdateConfig | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [reloadKey, setReloadKey] = useState(0)
  const [r2Input, setR2Input] = useState('')
  const [tokenInput, setTokenInput] = useState('')
  const [clearToken, setClearToken] = useState(false)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)

  useEffect(() => {
    let alive = true
    setLoading(true)
    setLoadError(null)
    void api
      .updateConfig()
      .then((result) => {
        if (!alive) return
        setConfig(result)
        // 文本框只编辑「自定义设置」：当前来自环境变量 / 官方默认时留空，避免误把生效值固化成自定义值
        setR2Input(result.r2_source === 'settings' ? (result.r2_base_url ?? '') : '')
        setClearToken(false)
      })
      .catch((e: unknown) => {
        if (alive) setLoadError(describeError(e))
      })
      .finally(() => {
        if (alive) setLoading(false)
      })
    return () => {
      alive = false
    }
  }, [reloadKey])

  const initialR2 =
    config && config.r2_source === 'settings' ? (config.r2_base_url ?? '') : ''

  const save = async () => {
    setSaveError(null)
    const trimmedUrl = r2Input.trim()
    // 先本地校验 URL：不合法显示中文错误横幅，不发请求
    const urlError = validateUpdateBaseUrlClient(trimmedUrl)
    if (urlError) {
      setSaveError(urlError)
      return
    }
    const payload: UpdateConfigSavePayload = {}
    if (config) {
      // 只有被用户改过的字段才提交；未改动的字段保持后端原值
      if (trimmedUrl !== initialR2) {
        payload.r2_base_url = trimmedUrl === '' ? null : trimmedUrl
      }
      const token = tokenInput.trim()
      if (token !== '') {
        payload.github_token = token
      } else if (clearToken) {
        payload.clear_github_token = true
      }
    }
    setSaving(true)
    try {
      if (Object.keys(payload).length > 0) {
        await api.saveUpdateConfig(payload)
      }
      onSave(enabled ? pick : null)
    } catch (e) {
      setSaveError(describeError(e))
    } finally {
      setSaving(false)
    }
  }

  const toggleClearToken = () => {
    if (clearToken) {
      setClearToken(false)
    } else {
      setClearToken(true)
      setTokenInput('')
    }
  }

  return (
    <Modal
      title="更新设置"
      onClose={onClose}
      footer={
        <>
          <button className="btn ghost" onClick={onClose} disabled={saving}>
            取消
          </button>
          <button
            className="btn primary"
            onClick={() => void save()}
            disabled={saving || loading}
          >
            {saving ? '保存中…' : '保存'}
          </button>
        </>
      }
    >
      <div className="stack" style={{ gap: 12 }}>
        {/* 主开关：一行说明 + 开关本身，左右分开（标题在左、勾选框在右，常见的设置行） */}
        <label className="update-toggle">
          <span className="update-toggle-main">
            <span className="update-toggle-title">自动检查更新</span>
            <span className="update-toggle-sub">每天在设定时刻检测一次新版本</span>
          </span>
          <input
            type="checkbox"
            checked={enabled}
            onChange={(event) => setEnabled(event.target.checked)}
            aria-label="开启自动检查更新"
          />
        </label>
        {/* 时刻选择：开起来才出现。当前时刻大字 + 左右微调，比一列 24 项的下拉更直观 */}
        {enabled && (
          <div className="update-hour-card">
            <span className="update-hour-label">每天检查时刻</span>
            <div className="update-hour-picker">
              <button
                type="button"
                className="update-hour-step"
                onClick={() => setPick((h) => (h + 23) % 24)}
                aria-label="提前一小时"
              >
                −
              </button>
              <span className="update-hour-value">{String(pick).padStart(2, '0')}:00</span>
              <button
                type="button"
                className="update-hour-step"
                onClick={() => setPick((h) => (h + 1) % 24)}
                aria-label="推迟一小时"
              >
                ＋
              </button>
            </div>
          </div>
        )}

        {loading && <span className="update-settings-source">正在读取更新源配置…</span>}
        {loadError && (
          <div className="stack" style={{ gap: 8 }}>
            <div className="banner err">{loadError}</div>
            <div>
              <button
                type="button"
                className="btn sm"
                onClick={() => setReloadKey((key) => key + 1)}
              >
                重试
              </button>
            </div>
          </div>
        )}

        {config && (
          <>
            {/* 备用高速更新源：GitHub 快速稳定时不会请求它，只在慢 / 超时 / 受限时自动切换 */}
            <section className="update-settings-section">
              <span className="update-settings-section-title">
                备用高速更新源（Cloudflare R2 / 静态源）
              </span>
              <p className="update-settings-desc">
                优先检测 GitHub 网络质量；当 GitHub 访问慢、超时或受限时自动切换到该更新源
              </p>
              <input
                id="update-r2-base-url"
                className="input"
                type="url"
                value={r2Input}
                placeholder="https://dl.example.com/coda"
                spellCheck={false}
                autoComplete="off"
                disabled={saving}
                onChange={(event) => setR2Input(event.target.value)}
              />
              <span className="update-settings-source">
                当前生效来源：{formatUpdateSourceLabel(config.r2_source)}
                {config.r2_source !== 'settings' && config.r2_base_url
                  ? `（${config.r2_base_url}）`
                  : ''}
              </span>
              <span className="update-settings-hint-inline">留空表示跟随默认 / 仅走 GitHub</span>
            </section>

            {/* GitHub Token：只发往官方 GitHub API 域，加密存储、接口只回掩码 */}
            <section className="update-settings-section">
              <span className="update-settings-section-title">GitHub Token（可选）</span>
              <p className="update-settings-desc">
                检测更新已默认免 API 限流；如仍遇 403 或私有仓库可填入只读 Token（加密存储，绝不发给其他源）
              </p>
              <input
                id="update-github-token"
                className="input"
                type="password"
                value={tokenInput}
                placeholder={config.github_token_configured ? '留空保持不变' : 'ghp_…'}
                spellCheck={false}
                autoComplete="off"
                disabled={saving}
                onChange={(event) => {
                  const next = event.target.value
                  setTokenInput(next)
                  if (next.trim() !== '') setClearToken(false)
                }}
              />
              {config.github_token_configured ? (
                <div className="update-settings-token-row">
                  <span className="update-settings-source">
                    已配置：{config.github_token_masked ?? '已隐藏'}（
                    {formatUpdateSourceLabel(config.github_token_source)}），留空保持不变
                  </span>
                  <button
                    type="button"
                    className="btn sm ghost"
                    disabled={saving}
                    onClick={toggleClearToken}
                  >
                    {clearToken ? '撤销清除' : '清除'}
                  </button>
                </div>
              ) : (
                <span className="update-settings-source">未配置</span>
              )}
              {clearToken && (
                <span className="update-settings-hint-inline">保存后将清除已保存的 Token</span>
              )}
            </section>
          </>
        )}

        {saveError && <div className="banner err">{saveError}</div>}
      </div>
    </Modal>
  )
}

/** 桌面端「更新设置」轻量弹窗：配置 / 清空备用高速更新源（由 Electron 主进程落盘并立即生效）。 */
function DesktopUpdateSettingsModal({
  bridge,
  onClose,
}: {
  bridge: DesktopUpdateBridge
  onClose: () => void
}) {
  const [config, setConfig] = useState<DesktopUpdateConfig | null>(null);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    setLoadError(null);
    if (typeof bridge.getConfig !== 'function') {
      setLoadError('当前桌面端版本不支持更新源配置，请先升级桌面端');
      setLoading(false);
      return;
    }
    void bridge
      .getConfig()
      .then((result) => {
        if (!alive) return;
        if ('error' in result) {
          setLoadError(result.error || '读取更新配置失败');
          return;
        }
        setConfig(result);
        setInput(result.source === 'settings' ? (result.update_base_url ?? '') : '');
      })
      .catch((e: unknown) => {
        if (alive) setLoadError(describeError(e));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [bridge, reloadKey]);

  const envOverride = config?.env_override === true;

  const save = async () => {
    setSaveError(null);
    const trimmed = input.trim();
    const urlError = validateUpdateBaseUrlClient(trimmed);
    if (urlError) {
      setSaveError(urlError);
      return;
    }
    if (typeof bridge.setConfig !== 'function') {
      setSaveError('当前桌面端版本不支持更新源配置，请先升级桌面端');
      return;
    }
    setSaving(true);
    try {
      const result = await bridge.setConfig({
        update_base_url: trimmed === '' ? null : trimmed,
      });
      if (result?.ok === false || result?.error) {
        setSaveError(result.error || '保存更新设置失败');
        return;
      }
      onClose();
    } catch (e) {
      setSaveError(describeError(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      title="更新设置"
      onClose={onClose}
      footer={
        <>
          <button className="btn ghost" onClick={onClose} disabled={saving}>
            取消
          </button>
          <button
            className="btn primary"
            onClick={() => void save()}
            disabled={saving || loading || !config || envOverride}
          >
            {saving ? '保存中…' : '保存'}
          </button>
        </>
      }
    >
      <div className="stack" style={{ gap: 12 }}>
        {loading && <span className="update-settings-source">正在读取更新源配置…</span>}
        {loadError && (
          <div className="stack" style={{ gap: 8 }}>
            <div className="banner err">{loadError}</div>
            <div>
              <button
                type="button"
                className="btn sm"
                onClick={() => setReloadKey((key) => key + 1)}
              >
                重试
              </button>
            </div>
          </div>
        )}
        {config && (
          <section className="update-settings-section">
            <span className="update-settings-section-title">
              备用高速更新源（Cloudflare R2 / 静态源）
            </span>
            <p className="update-settings-desc">
              优先检测 GitHub 网络质量；当 GitHub 访问慢、超时或受限时自动切换到该更新源
            </p>
            <input
              id="desktop-update-r2-base-url"
              className="input"
              type="url"
              value={input}
              placeholder="https://dl.example.com/coda"
              spellCheck={false}
              autoComplete="off"
              disabled={saving || envOverride}
              onChange={(event) => setInput(event.target.value)}
            />
            <span className="update-settings-source">
              当前生效来源：{formatUpdateSourceLabel(config.source)}
              {config.source !== 'settings' && config.update_base_url
                ? `（${config.update_base_url}）`
                : ''}
            </span>
            {envOverride ? (
              <span className="update-settings-hint-inline">
                当前更新源由环境变量 CODA_DESKTOP_UPDATE_URL 接管
              </span>
            ) : (
              <span className="update-settings-hint-inline">留空表示跟随默认 / 仅走 GitHub</span>
            )}
          </section>
        )}
        {saveError && <div className="banner err">{saveError}</div>}
      </div>
    </Modal>
  );
}

/** 把任意异常转成可直接展示的中文提示（更新设置弹窗共用）。 */
function describeError(error: unknown): string {
  if (error instanceof ApiError) return error.message
  if (isNetworkError(error)) return '网络中断，请稍后重试'
  return error instanceof Error ? error.message : String(error)
}
