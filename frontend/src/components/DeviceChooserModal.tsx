import { useCallback, useEffect, useState } from 'react'
import { api, ApiError, isNetworkError } from '../lib/api'
import { AUTO_DEVICE_ID, describeDevice, executionDevices, fetchDevices } from '../lib/devices'
import type { Device } from '../lib/types'
import { Modal } from './Modal'
import { PlugIcon } from './Icons'

/**
 * 「选执行端」弹层 —— 方案 07 的核心交互。
 *
 * 两种用法（同一个组件，标题与文案随模式变）：
 * - **新建对话**：新建的第一步就是选设备，选好后这条对话只在这台设备上跑；
 * - **转移执行端**：聊天页顶栏的绑定胶囊点开就是它，转移会写一条审计。
 *
 * 除了选设备，这里还负责「配对新设备」：填对面那台机器的地址 + 它给的配对码，
 * 登记完它就出现在列表里（默认是「本机」在第一个）。
 */
interface Props {
  /** 新建（选完就开一条新对话）/ 转移（换掉这条对话的执行端）。 */
  mode: 'create' | 'transfer'
  /** 当前绑定的设备 id（转移时预选它）。 */
  currentDeviceId?: string | null
  /** 确认：回传设备 id，或 `auto`（自动路由）。 */
  onConfirm: (deviceId: string) => void
  onClose: () => void
}

export function DeviceChooserModal({ mode, currentDeviceId, onConfirm, onClose }: Props) {
  const [devices, setDevices] = useState<Device[]>([])
  const [picked, setPicked] = useState<string>(currentDeviceId || '')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  /** 配对新设备：地址 + 配对码 */
  const [pairing, setPairing] = useState(false)
  const [endpoint, setEndpoint] = useState('')
  const [code, setCode] = useState('')
  const [pairingBusy, setPairingBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      const snapshot = await fetchDevices()
      const choices = executionDevices(snapshot.devices)
      setDevices(choices)
      setError(null)
      // 默认选中**本机**：单设备用户点一下就能走；转移动作则预选当前绑定。
      setPicked((prev) => {
        if (prev) return prev
        const local = choices.find((device) => device.kind === 'local')
        return local?.id ?? AUTO_DEVICE_ID
      })
    } catch (e) {
      setError(describe(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const confirm = useCallback(() => {
    onConfirm(picked)
  }, [onConfirm, picked])

  const doPair = useCallback(async () => {
    setPairingBusy(true)
    setError(null)
    try {
      const device = await api.registerRemoteDevice({ endpoint: endpoint.trim(), code: code.trim() })
      setNotice(`已连上「${device.name}」`)
      setPairing(false)
      setEndpoint('')
      setCode('')
      await load()
      setPicked(device.id)
    } catch (e) {
      setError(describe(e))
    } finally {
      setPairingBusy(false)
    }
  }, [code, endpoint, load])

  const togglePin = useCallback(
    async (device: Device) => {
      try {
        await api.updateDevice(device.id, { pinned: !device.pinned })
        await load()
      } catch (e) {
        setError(describe(e))
      }
    },
    [load],
  )

  const title = mode === 'create' ? '要在哪台设备上干活？' : '把这条对话交给哪台设备？'
  const hint =
    mode === 'create'
      ? '每台电脑是一个执行端；选好后这条对话只在这台设备上运行。'
      : '转移后会写一条审计事件，已有消息不会丢。'

  return (
    <Modal
      title={title}
      onClose={onClose}
      extraClass="device-chooser"
      footer={
        <>
          <span className="dim">{notice ?? hint}</span>
          <div className="device-chooser-foot-actions">
            <button className="btn ghost" onClick={onClose}>
              取消
            </button>
            <button className="btn primary" onClick={confirm} disabled={loading}>
              {mode === 'create' ? '开始对话' : '转移并继续'}
            </button>
          </div>
        </>
      }
    >
      {error && <div className="banner error">{error}</div>}
      {loading ? (
        <p className="dim">正在读设备…</p>
      ) : (
        <div className="device-options">
          {devices.map((device) => (
            <button
              key={device.id}
              className={`device-option${picked === device.id ? ' selected' : ''}`}
              onClick={() => setPicked(device.id)}
            >
              <span className="device-os">
                <PlugIcon size={18} />
              </span>
              <span className="device-option-main">
                <b>{device.name}</b>
                <small>
                  {describeDevice(device)}
                  {device.endpoint ? ` · ${device.endpoint}` : ''}
                </small>
              </span>
              <span
                className={`status-dot ${device.status}`}
                title={device.status === 'online' ? '在线' : '离线'}
              />
              {device.kind === 'remote' && (
                <span
                  className="device-pin"
                  role="button"
                  tabIndex={0}
                  title={device.pinned ? '取消「记住这台设备」' : '记住这台设备'}
                  onClick={(e) => {
                    e.stopPropagation()
                    void togglePin(device)
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.stopPropagation()
                      void togglePin(device)
                    }
                  }}
                >
                  {device.pinned ? '★' : '☆'}
                </span>
              )}
            </button>
          ))}
          <button
            className={`device-option auto${picked === AUTO_DEVICE_ID ? ' selected' : ''}`}
            onClick={() => setPicked(AUTO_DEVICE_ID)}
          >
            <span className="device-os">
              <PlugIcon size={18} />
            </span>
            <span className="device-option-main">
              <b>自动路由</b>
              <small>按设备能力与当前负载自动分配</small>
            </span>
          </button>
        </div>
      )}

      {!pairing ? (
        <button className="btn ghost sm device-pair-entry" onClick={() => setPairing(true)}>
          ＋ 配对新设备
        </button>
      ) : (
        <div className="device-pair-form">
          <label>
            <span>设备地址</span>
            <input
              value={endpoint}
              onChange={(e) => setEndpoint(e.target.value)}
              placeholder="http://192.168.1.10:8010"
              autoComplete="off"
              spellCheck={false}
            />
          </label>
          <label>
            <span>配对码</span>
            <input
              value={code}
              onChange={(e) => setCode(e.target.value)}
              placeholder="6 位数字"
              inputMode="numeric"
              autoComplete="off"
            />
          </label>
          <div className="device-pair-actions">
            <button className="btn ghost sm" onClick={() => setPairing(false)}>
              取消
            </button>
            <button
              className="btn primary sm"
              onClick={() => void doPair()}
              disabled={pairingBusy || !endpoint.trim() || !code.trim()}
            >
              {pairingBusy ? '连接中…' : '连接'}
            </button>
          </div>
          <p className="dim device-pair-tip">
            在那台机器上打开「设置 → 设备 → 生成配对码」，把地址和码填到这里。
          </p>
        </div>
      )}
    </Modal>
  )
}

/** 把错误转成可直接展示的中文提示（与对话页同一口径）。 */
function describe(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  // 切后台 / 断网时浏览器抛的是「Load failed」这类原生英文，不该原样丢给用户。
  if (isNetworkError(error)) return '连接中断：请检查网络后重试'
  return error instanceof Error ? error.message : String(error)
}
