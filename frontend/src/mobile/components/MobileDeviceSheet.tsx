import { useCallback, useEffect, useState } from 'react'
import { api } from '../../lib/api'
import {
  AUTO_DEVICE_ID,
  describeDevice,
  executionDevices,
  localCallbackEndpoint,
} from '../../lib/devices'
import type { Device, DeviceAgent } from '../../lib/types'
import { MobileSheet } from './MobileSheet'
import { describeError } from '../util'

/**
 * 移动端「选执行端」弹层 —— 方案 07 的第一步。
 *
 * 与桌面端同一个交互（新建对话先选设备、顶栏可转移执行端），但**按触屏重做**：
 * 用底部弹层而不是居中弹窗，选项整行可点，配对表单给足触摸高度。
 * 逻辑与桌面端共用 `lib/devices.ts` 里的纯函数，样式各写一份（移动端不加载 index.css）。
 */
interface Props {
  /** 新建（选完就开一条新对话）/ 转移（换掉这条对话的执行端）。 */
  mode: 'create' | 'transfer'
  /** 当前绑定的设备 id（转移时预选它）。 */
  currentDeviceId?: string | null
  /**
   * 确认：回传设备 id（或 `auto` = 自动路由），顺带回传「那台设备上的智能体 id」。
   *
   * 智能体 id 只有选了**远程**设备才有意义：那是对面那台机器的智能体。
   */
  onConfirm: (deviceId: string, deviceAgentProfileId?: string | null) => void
  onClose: () => void
}

export function MobileDeviceSheet({ mode, currentDeviceId, onConfirm, onClose }: Props) {
  const [devices, setDevices] = useState<Device[]>([])
  const [picked, setPicked] = useState<string>(currentDeviceId || '')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [pairing, setPairing] = useState(false)
  const [endpoint, setEndpoint] = useState('')
  const [code, setCode] = useState('')
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  /** 选中那台设备上的智能体（远程设备才有）。 */
  const [deviceAgents, setDeviceAgents] = useState<DeviceAgent[]>([])
  const [pickedAgent, setPickedAgent] = useState('')

  const load = useCallback(async () => {
    try {
      const snapshot = await api.listDevices()
      const choices = executionDevices(snapshot.devices)
      setDevices(choices)
      setError(null)
      // 默认选中本机：单设备用户点一下就能走。
      setPicked((prev) => {
        if (prev) return prev
        const local = choices.find((device) => device.kind === 'local')
        return local?.id ?? AUTO_DEVICE_ID
      })
    } catch (e) {
      setError(describeError(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const pair = useCallback(async () => {
    setBusy(true)
    setError(null)
    try {
      // 本机在对端可被访问的地址：带上它就是**双向**配对，对端也能反向派活给本机。
      const callback = await localCallbackEndpoint()
      const device = await api.registerRemoteDevice({
        endpoint: endpoint.trim(),
        code: code.trim(),
        name: name.trim() || undefined,
        callback_endpoint: callback || undefined,
      })
      setPairing(false)
      setEndpoint('')
      setCode('')
      setName('')
      await load()
      setPicked(device.id)
    } catch (e) {
      setError(describeError(e))
    } finally {
      setBusy(false)
    }
  }, [code, endpoint, load, name])

  // 选了远程设备就把**那台设备上的**智能体拉出来：本地智能体在那台机器上根本不存在。
  useEffect(() => {
    const device = devices.find((item) => item.id === picked)
    if (!device || device.kind !== 'remote') {
      setDeviceAgents([])
      setPickedAgent('')
      return
    }
    let alive = true
    api
      .listDeviceAgents(device.id)
      .then((data) => {
        if (!alive) return
        setDeviceAgents(data.agents ?? [])
        setPickedAgent((prev) =>
          prev && data.agents?.some((a) => a.id === prev) ? prev : data.agents?.[0]?.id ?? '',
        )
      })
      .catch(() => {
        if (alive) setDeviceAgents([])
      })
    return () => {
      alive = false
    }
  }, [devices, picked])

  const title = mode === 'create' ? '要在哪台设备上干活？' : '把这条对话交给哪台设备？'

  return (
    <MobileSheet
      title={title}
      onClose={onClose}
      footer={
        <>
          <button className="btn ghost" onClick={onClose}>
            取消
          </button>
          <button
            className="btn primary"
            onClick={() => onConfirm(picked, pickedAgent || null)}
            disabled={loading}
          >
            {mode === 'create' ? '开始对话' : '转移并继续'}
          </button>
        </>
      }
    >
      {error && <div className="banner err">{error}</div>}
      {loading ? (
        <p className="dim">正在读设备…</p>
      ) : (
        <div className="m-device-options">
          {devices.map((device) => (
            <button
              key={device.id}
              className={`m-device-option${picked === device.id ? ' selected' : ''}`}
              onClick={() => setPicked(device.id)}
            >
              <span className="m-device-main">
                <b>{device.name}</b>
                <small>{describeDevice(device)}</small>
              </span>
              <span className={`m-device-dot ${device.status}`} />
            </button>
          ))}
          <button
            className={`m-device-option${picked === AUTO_DEVICE_ID ? ' selected' : ''}`}
            onClick={() => setPicked(AUTO_DEVICE_ID)}
          >
            <span className="m-device-main">
              <b>自动路由</b>
              <small>按设备能力与当前负载自动分配</small>
            </span>
          </button>
        </div>
      )}

      {deviceAgents.length > 0 && (
        <div className="m-device-options">
          <p className="dim">这台设备上的智能体</p>
          {deviceAgents.map((agent) => (
            <button
              key={agent.id}
              className={`m-device-option${pickedAgent === agent.id ? ' selected' : ''}`}
              onClick={() => setPickedAgent(agent.id)}
            >
              <span className="m-device-main">
                <b>{agent.name}</b>
                <small>{agent.tagline || agent.type_id}</small>
              </span>
            </button>
          ))}
        </div>
      )}

      {!pairing ? (
        <button className="btn ghost m-device-pair-entry" onClick={() => setPairing(true)}>
          ＋ 配对新设备
        </button>
      ) : (
        <div className="m-device-pair">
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
          <label>
            <span>设备名称</span>
            <input
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="书房 NAS（不填就用它的主机名）"
              autoComplete="off"
              spellCheck={false}
            />
          </label>
          <p className="dim">
            在那台机器上打开「设置 → 设备 → 生成配对码」，把地址和码填到这里。
            配上之后两台机器互为执行端：谁发起都行，都能用对方的智能体。
          </p>
          <button
            className="btn primary"
            onClick={() => void pair()}
            disabled={busy || !endpoint.trim() || !code.trim()}
          >
            {busy ? '连接中…' : '连接'}
          </button>
        </div>
      )}
    </MobileSheet>
  )
}

