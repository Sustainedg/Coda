import { useEffect, useState } from 'react'
import { api, ApiError } from '../lib/api'
import { Modal } from './Modal'
import type { BackupConfigView, BackupRunView, BackupRestorePending } from '../lib/types'

/**
 * WebDAV 备份面板（设置页，仅管理员）。
 *
 * 配置 WebDAV 地址与口令 → 手动 / 定时把「数据库快照（config）」与
 * 「数据库 + 数据目录文件（full）」备份到 WebDAV → 历史里可以下载回来保管，
 * 或把某次备份暂存到服务端、重启后生效（恢复）。桌面端与移动端共用此组件。
 */
export function BackupPanel() {
  const [cfg, setCfg] = useState<BackupConfigView | null>(null)
  const [runs, setRuns] = useState<BackupRunView[]>([])
  const [pending, setPending] = useState<BackupRestorePending | null>(null)
  // 表单草稿：password 只在输入了新值时随请求提交（留空 = 不改动现有口令）
  const [draft, setDraft] = useState<Partial<BackupConfigView> & { password?: string }>({})
  const [running, setRunning] = useState<'config' | 'full' | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [confirmRestore, setConfirmRestore] = useState<BackupRunView | null>(null)
  // 历史区标签页：versions = 只看成功的备份版本；logs = 全部备份日志（含失败原因）
  const [historyTab, setHistoryTab] = useState<'versions' | 'logs'>('versions')

  const reload = async () => {
    try {
      const [config, runList, restorePending] = await Promise.all([
        api.backupConfig(),
        api.backupRuns(),
        api.backupRestorePending(),
      ])
      setCfg(config)
      setDraft(config)
      setRuns(runList)
      setPending(restorePending)
      setError(null)
    } catch (e) {
      setError(describe(e))
    }
  }

  useEffect(() => {
    void reload()
  }, [])

  const save = async () => {
    setBusy(true)
    setError(null)
    try {
      const saved = await api.saveBackupConfig(draft)
      setCfg(saved)
      setDraft(saved)
      setNotice('备份配置已保存')
    } catch (e) {
      setError(describe(e))
    } finally {
      setBusy(false)
    }
  }

  const test = async () => {
    setBusy(true)
    setError(null)
    try {
      // 先保存再测：测的是服务端存的配置（与定时任务看到的一致）
      const saved = await api.saveBackupConfig(draft)
      setCfg(saved)
      setDraft(saved)
      const result = await api.backupTest()
      setNotice(result.message)
    } catch (e) {
      setError(describe(e))
    } finally {
      setBusy(false)
    }
  }

  const runBackup = async (kind: 'config' | 'full') => {
    setRunning(kind)
    setError(null)
    try {
      const run = await api.backupRun(kind)
      setNotice(
        run.status === 'success'
          ? `备份完成：${run.remote_name}（${formatSize(run.size)}）`
          : `备份失败：${run.error ?? '未知原因'}`,
      )
      await reload()
    } catch (e) {
      setError(describe(e))
    } finally {
      setRunning(null)
    }
  }

  const restore = async (run: BackupRunView) => {
    setConfirmRestore(null)
    setBusy(true)
    setError(null)
    try {
      const result = await api.backupRestore(run.id)
      setPending(result)
      setNotice('已下载到恢复暂存目录：重启服务后生效')
      await reload()
    } catch (e) {
      setError(describe(e))
    } finally {
      setBusy(false)
    }
  }

  if (!cfg) {
    return (
      <section className="card">
        <div className="card-title">WebDAV 备份</div>
        <p className="dim small">{error ?? '正在读取备份配置…'}</p>
      </section>
    )
  }

  const patch = (updates: Partial<BackupConfigView> & { password?: string }) =>
    setDraft((prev) => ({ ...prev, ...updates }))

  return (
    <section className="stack">
      <h2 className="card-section-title">WebDAV 备份</h2>

      {error && <div className="banner err">{error}</div>}
      {notice && !error && <div className="banner">{notice}</div>}
      {pending && pending.pending.length > 0 && (
        <div className="banner">
          有 {pending.pending.length} 份恢复内容暂存待生效：重启服务后自动恢复
          （旧数据库会保留为 coda.db.pre-restore.bak）。
        </div>
      )}

      {/* 配置卡片 */}
      <div className="card">
        <div className="card-title">备份目标</div>
        <div className="stack" style={{ gap: 8 }}>
          <div>
            <label className="field-label">WebDAV 地址</label>
            <input
              className="input"
              type="text"
              placeholder="https://dav.example.com/dav"
              value={draft.base_url ?? ''}
              onChange={(e) => patch({ base_url: e.target.value })}
              disabled={busy}
            />
          </div>
          <div className="row wrap" style={{ gap: 8 }}>
            <div style={{ flex: 1, minWidth: 140 }}>
              <label className="field-label">用户名</label>
              <input
                className="input"
                type="text"
                value={draft.username ?? ''}
                onChange={(e) => patch({ username: e.target.value })}
                disabled={busy}
              />
            </div>
            <div style={{ flex: 1, minWidth: 140 }}>
              <label className="field-label">
                口令{cfg.password_set ? `（已设置 ${cfg.password_preview ?? ''}，留空不改动）` : ''}
              </label>
              <input
                className="input"
                type="password"
                value={draft.password ?? ''}
                placeholder={cfg.password_set ? '留空保持不变' : 'WebDAV 口令'}
                onChange={(e) => patch({ password: e.target.value })}
                disabled={busy}
              />
            </div>
          </div>
          <div className="row wrap" style={{ gap: 8 }}>
            <div style={{ flex: 1, minWidth: 140 }}>
              <label className="field-label">远端目录</label>
              <input
                className="input"
                type="text"
                value={draft.remote_dir ?? ''}
                onChange={(e) => patch({ remote_dir: e.target.value })}
                disabled={busy}
              />
            </div>
            <div style={{ width: 110 }}>
              <label className="field-label">保留份数</label>
              <input
                className="input"
                type="number"
                min={1}
                max={100}
                value={draft.keep_count ?? 10}
                onChange={(e) => patch({ keep_count: Number(e.target.value) })}
                disabled={busy}
              />
            </div>
          </div>

          <div className="card-title" style={{ marginTop: 8 }}>
            备份内容与定时
          </div>
          <label className="row" style={{ gap: 8, alignItems: 'center' }}>
            <input
              type="checkbox"
              checked={draft.backup_config_enabled ?? true}
              onChange={(e) => patch({ backup_config_enabled: e.target.checked })}
              disabled={busy}
            />
            <span>备份配置（数据库快照：网关 / 智能体 / 凭据 / 对话记录等）</span>
          </label>
          <label className="row" style={{ gap: 8, alignItems: 'center' }}>
            <input
              type="checkbox"
              checked={draft.backup_full_enabled ?? false}
              onChange={(e) => patch({ backup_full_enabled: e.target.checked })}
              disabled={busy}
            />
            <span>完整备份（数据库 + 工作目录 / 技能库 / 头像文件，体积大）</span>
          </label>
          <div className="row wrap" style={{ gap: 8, alignItems: 'flex-end' }}>
            <div>
              <label className="field-label">定时方式</label>
              <select
                className="input"
                value={draft.schedule_mode ?? 'interval'}
                onChange={(e) => patch({ schedule_mode: e.target.value as 'interval' | 'daily' })}
                disabled={busy}
              >
                <option value="interval">每 N 小时</option>
                <option value="daily">每天固定时刻</option>
              </select>
            </div>
            {(draft.schedule_mode ?? 'interval') === 'interval' ? (
              <div style={{ width: 120 }}>
                <label className="field-label">间隔（小时）</label>
                <input
                  className="input"
                  type="number"
                  min={1}
                  max={720}
                  value={draft.interval_hours ?? 24}
                  onChange={(e) => patch({ interval_hours: Number(e.target.value) })}
                  disabled={busy}
                />
              </div>
            ) : (
              <div style={{ width: 120 }}>
                <label className="field-label">每天时刻</label>
                <input
                  className="input"
                  type="time"
                  value={draft.daily_time ?? '03:00'}
                  onChange={(e) => patch({ daily_time: e.target.value })}
                  disabled={busy}
                />
              </div>
            )}
          </div>

          <div className="row wrap" style={{ gap: 8, marginTop: 8 }}>
            <button className="btn primary" onClick={() => void save()} disabled={busy}>
              {busy ? '处理中…' : '保存配置'}
            </button>
            <button className="btn" onClick={() => void test()} disabled={busy}>
              测试连接
            </button>
            <button
              className="btn"
              onClick={() => void runBackup('config')}
              disabled={busy || running !== null}
            >
              {running === 'config' ? '备份中…' : '立即备份配置'}
            </button>
            <button
              className="btn"
              onClick={() => void runBackup('full')}
              disabled={busy || running !== null}
            >
              {running === 'full' ? '备份中…' : '立即完整备份'}
            </button>
          </div>
          <p className="dim small">
            备份不会包含加密密钥文件（secret.key）——密钥加密的数据恢复后只有用同一份密钥才能解开，
            请把它与备份一同另行保管。
          </p>
        </div>
      </div>

      {/* 历史卡片：按标签分成「历史版本」（只看成功备份）与「备份记录」（全部日志） */}
      <div className="card">
        <div className="row" style={{ gap: 8, alignItems: 'center' }}>
          <div className="card-title">备份历史</div>
          <div className="row" style={{ gap: 6 }}>
            <button
              className={`btn sm${historyTab === 'versions' ? ' primary' : ''}`}
              onClick={() => setHistoryTab('versions')}
            >
              历史版本（{runs.filter((r) => r.status === 'success').length}）
            </button>
            <button
              className={`btn sm${historyTab === 'logs' ? ' primary' : ''}`}
              onClick={() => setHistoryTab('logs')}
            >
              备份记录（{runs.length}）
            </button>
          </div>
        </div>
        {runs.length === 0 ? (
          <p className="dim small">还没有备份记录。配置好 WebDAV 后点「立即备份」跑一次试试。</p>
        ) : historyTab === 'versions' ? (
          (() => {
            const versions = runs.filter((r) => r.status === 'success')
            if (versions.length === 0)
              return <p className="dim small">还没有成功的备份版本。</p>
            return (
              <div className="stack" style={{ gap: 6 }}>
                {versions.map((run) => (
                  <div key={run.id} className="row wrap" style={{ gap: 8, alignItems: 'center' }}>
                    <span className="pill ok">{statusLabel(run.status)}</span>
                    <span style={{ minWidth: 0, flex: 1 }} className="small">
                      {run.kind === 'config' ? '配置' : '完整'} · {formatTime(run.started_at)} ·{' '}
                      {formatSize(run.size)}
                      {run.trigger === 'scheduled' ? ' · 定时' : ''}
                    </span>
                    <button className="btn sm" onClick={() => setConfirmRestore(run)} disabled={busy}>
                      恢复
                    </button>
                  </div>
                ))}
              </div>
            )
          })()
        ) : (
          <div className="stack" style={{ gap: 6 }}>
            {runs.map((run) => (
              <div key={run.id} className="row wrap" style={{ gap: 8, alignItems: 'center' }}>
                <span className={`pill${run.status === 'success' ? ' ok' : run.status === 'failed' ? ' err' : ''}`}>
                  {statusLabel(run.status)}
                </span>
                <span style={{ minWidth: 0, flex: 1 }} className="small">
                  {run.kind === 'config' ? '配置' : '完整'} · {formatTime(run.started_at)} ·{' '}
                  {formatSize(run.size)}
                  {run.trigger === 'scheduled' ? ' · 定时' : ''}
                  {run.error ? ` · ${run.error}` : ''}
                </span>
                {run.status === 'success' && (
                  <button
                    className="btn sm"
                    onClick={() => setConfirmRestore(run)}
                    disabled={busy}
                  >
                    恢复
                  </button>
                )}
              </div>
            ))}
          </div>
        )}
      </div>

      {/* 恢复二次确认 */}
      {confirmRestore && (
        <Modal
          title="确认恢复这份备份？"
          onClose={() => {
            if (!busy) setConfirmRestore(null)
          }}
        >
          <p className="small">
            将把「{confirmRestore.kind === 'config' ? '配置备份' : '完整备份'}」
            （{confirmRestore.remote_name}，{formatSize(confirmRestore.size)}）下载到服务端暂存，
            重启服务后覆盖当前数据 —— 现有的对话、智能体与网关配置会被备份里的内容替换，
            旧数据库保留为 coda.db.pre-restore.bak。
          </p>
          <div className="row" style={{ gap: 8, marginTop: 12 }}>
            <button className="btn danger" onClick={() => void restore(confirmRestore)} disabled={busy}>
              下载并暂存
            </button>
            <button className="btn" onClick={() => setConfirmRestore(null)}>
              取消
            </button>
          </div>
        </Modal>
      )}
    </section>
  )
}

function statusLabel(status: BackupRunView['status']): string {
  if (status === 'success') return '成功'
  if (status === 'failed') return '失败'
  if (status === 'running') return '进行中'
  return '已暂存'
}

function formatSize(size: number): string {
  if (size >= 1024 * 1024) return `${(size / 1024 / 1024).toFixed(1)} MB`
  if (size >= 1024) return `${(size / 1024).toFixed(0)} KB`
  return `${size} B`
}

function formatTime(iso: string): string {
  const date = new Date(iso)
  return date.toLocaleString('zh-CN', { hour12: false })
}

function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}
