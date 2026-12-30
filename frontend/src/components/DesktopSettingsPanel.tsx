import { useCallback, useEffect, useState } from 'react'
import { desktopAutoStart, desktopDataDir } from '../lib/desktop'
import type {
  DesktopAutoStartInfo,
  DesktopDataDirInfo,
  DesktopDataDirSource,
} from '../lib/types'

/**
 * 「设置 → 桌面 → 数据目录」。
 *
 * 为什么需要它：桌面版默认把 SQLite / 工作区 / 附件 / 内核隔离配置放在
 * `%APPDATA%\Coda\data`（或对应平台的 userData），C 盘吃紧时用户应能把整份数据
 * 迁到别的磁盘。真正的目录选择、复制与重启都在 Electron 主进程做（`paths.ts` +
 * `index.ts` 的 `desktop-data-dir:*` IPC）；这里只负责展示与触发。
 *
 * 只在桌面本机模式出现：网页 / Docker / 移动端没有壳，也没有可切换的本机数据目录。
 */
const SOURCE_TEXT: Record<DesktopDataDirSource, string> = {
  default: '默认位置（随应用数据目录）',
  custom: '自定义位置（在设置里选择）',
  env: '环境变量 CODA_DATA_DIR 指定',
  fallback: '默认位置不可写，已自动回退',
}

export function DesktopSettingsPanel() {
  const bridge = desktopDataDir()
  const autoStartBridge = desktopAutoStart()
  const [info, setInfo] = useState<DesktopDataDirInfo | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const [autoStartInfo, setAutoStartInfo] = useState<DesktopAutoStartInfo | null>(null)
  const [autoStartBusy, setAutoStartBusy] = useState(false)
  const [autoStartError, setAutoStartError] = useState<string | null>(null)
  const [autoStartNotice, setAutoStartNotice] = useState<string | null>(null)

  const load = useCallback(async () => {
    if (!bridge) return
    try {
      const result = await bridge.get()
      if ('error' in result) {
        setError(result.error)
        return
      }
      setInfo(result)
      setError(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : '读取数据目录失败')
    }
  }, [bridge])

  useEffect(() => {
    void load()
  }, [load])

  const loadAutoStart = useCallback(async () => {
    if (!autoStartBridge) return
    try {
      const result = await autoStartBridge.get()
      if ('error' in result) {
        setAutoStartError(result.error)
        return
      }
      setAutoStartInfo(result)
      setAutoStartError(null)
    } catch (e) {
      setAutoStartError(e instanceof Error ? e.message : '读取开机自动启动设置失败')
    }
  }, [autoStartBridge])

  useEffect(() => {
    void loadAutoStart()
  }, [loadAutoStart])

  if (!bridge && !autoStartBridge) {
    return (
      <section className="card">
        <div className="card-title">数据目录</div>
        <p className="dim small">只有桌面版可以修改数据目录。</p>
      </section>
    )
  }

  const open = async () => {
    if (!bridge) return
    setError(null)
    try {
      const result = await bridge.open()
      if (result?.error) setError(result.error)
    } catch (e) {
      setError(e instanceof Error ? e.message : '无法打开目录')
    }
  }

  const change = async () => {
    if (!bridge) return
    setBusy(true)
    setError(null)
    setMessage(null)
    try {
      const result = await bridge.change()
      if (result?.canceled) return
      if (result?.error) {
        setError(result.error)
        return
      }
      setMessage('目录已切换，应用正在重启…')
    } catch (e) {
      setError(e instanceof Error ? e.message : '更改数据目录失败')
    } finally {
      setBusy(false)
    }
  }

  const toggleAutoStart = async () => {
    if (!autoStartInfo || !autoStartBridge) return
    setAutoStartBusy(true)
    setAutoStartError(null)
    setAutoStartNotice(null)
    try {
      const result = await autoStartBridge.set(!autoStartInfo.enabled)
      if (result.error) {
        setAutoStartError(result.error)
        return
      }
      setAutoStartInfo({ ...autoStartInfo, enabled: Boolean(result.enabled) })
      setAutoStartNotice(result.enabled ? '已开启开机自动启动。' : '已关闭开机自动启动。')
    } catch (e) {
      setAutoStartError(e instanceof Error ? e.message : '设置开机自动启动失败')
    } finally {
      setAutoStartBusy(false)
    }
  }

  return (
    <>
      {bridge && (
        <section className="card stack">
          <div>
            <h2 className="card-section-title">数据目录</h2>
            <p className="dim small" style={{ marginTop: 6 }}>
              对话数据库、工作区、附件、头像和内核隔离配置都放在这里。C 盘空间不足时，
              可以换到其他磁盘上的空目录；选择「迁移并重启」会把现有数据一起复制过去。
            </p>
          </div>

          <div className="stack" style={{ gap: 6 }}>
            <span className="dim small">当前目录</span>
            <code className="data-dir-path">{info?.current ?? '正在读取…'}</code>
            {info && (
              <span className="dim small">
                来源：{SOURCE_TEXT[info.source]}
                {info.source === 'custom' ? `（默认：${info.default}）` : ''}
              </span>
            )}
          </div>

          {error && <div className="banner err">{error}</div>}
          {message && <div className="banner ok">{message}</div>}

          <div className="row wrap" style={{ gap: 8 }}>
            <button
              type="button"
              className="btn"
              onClick={() => void open()}
              disabled={busy || !info}
            >
              打开目录
            </button>
            <button
              type="button"
              className="btn primary"
              onClick={() => void change()}
              disabled={busy || !info || info.envOverride}
            >
              {busy ? '正在处理…' : '更改目录'}
            </button>
          </div>

          {info?.envOverride && (
            <p className="dim small">
              当前目录由环境变量 <span className="mono-sm">CODA_DATA_DIR</span> 接管，
              设置页不能修改；请先改环境变量再重启应用。
            </p>
          )}
          <p className="dim small">
            迁移会先停止后端，再复制数据并自动重启应用。迁移失败会回到原目录，不会丢数据。
          </p>
        </section>
      )}

      {autoStartBridge && (
        <section className="card stack">
          <div>
            <h2 className="card-section-title">开机自动启动</h2>
            <p className="dim small" style={{ marginTop: 6 }}>
              开机后自动在后台启动 Coda 并驻留系统托盘，打开主界面无需等待初始化。
            </p>
          </div>
          <div className="row wrap" style={{ gap: 8, alignItems: 'center' }}>
            <button
              type="button"
              className={autoStartInfo?.enabled ? 'btn' : 'btn primary'}
              onClick={() => void toggleAutoStart()}
              disabled={autoStartBusy || !autoStartInfo?.supported}
            >
              {autoStartInfo?.enabled ? '关闭开机自动启动' : '开启开机自动启动'}
            </button>
            <span className="dim small">
              {autoStartInfo
                ? autoStartInfo.supported
                  ? autoStartInfo.enabled
                    ? '已开启。'
                    : '已关闭。'
                  : '仅安装版支持开机自动启动。'
                : '正在读取设置…'}
            </span>
          </div>
          {autoStartError && <div className="banner err">{autoStartError}</div>}
          {autoStartNotice && <div className="banner ok">{autoStartNotice}</div>}
        </section>
      )}
    </>
  )
}
