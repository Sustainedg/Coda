import { useCallback, useEffect, useState } from 'react'
import { api, ApiError, isNetworkError } from '../lib/api'
import {
  AUTO_DEVICE_ID,
  describeDevice,
  executionDevices,
  fetchDevices,
  localCallbackEndpoint,
} from '../lib/devices'
import type { Device, DeviceAgent } from '../lib/types'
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
  /**
   * 确认：回传设备 id（或 `auto` = 自动路由），顺带回传「那台设备上的智能体 id」。
   *
   * 智能体 id 只有选了**远程**设备才有意义：那是对面那台机器的智能体，
   * 本地没有这一行，所以单独带出来。
   */
  onConfirm: (deviceId: string, deviceAgentProfileId?: string | null) => void
  onClose: () => void
}

export function DeviceChooserModal({ mode, currentDeviceId, onConfirm, onClose }: Props) {
  const [devices, setDevices] = useState<Device[]>([])
  const [picked, setPicked] = useState<string>(currentDeviceId || '')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  /** 配对新设备：地址 + 配对码 + 给它起个名字 */
  const [pairing, setPairing] = useState(false)
  const [endpoint, setEndpoint] = useState('')
  const [code, setCode] = useState('')
  const [name, setName] = useState('')
  const [pairingBusy, setPairingBusy] = useState(false)
  /** 选中那台设备上的智能体（远程设备才有）。 */
  const [deviceAgents, setDeviceAgents] = useState<DeviceAgent[]>([])
  const [pickedAgent, setPickedAgent] = useState('')
  /** 本机没有对端能访问到的地址（桌面端没开局域网访问）→ 这次只能单向。 */
  const [oneWay, setOneWay] = useState(false)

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

  // 打开配对表单时看一眼本机有没有对端能访问到的地址（桌面端要开局域网访问）。
  useEffect(() => {
    if (!pairing) return
    let alive = true
    void localCallbackEndpoint().then((value) => {
      if (alive) setOneWay(!value)
    })
    return () => {
      alive = false
    }
  }, [pairing])

  const confirm = useCallback(() => {
    onConfirm(picked, pickedAgent || null)
  }, [onConfirm, picked, pickedAgent])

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
        const agents = data.agents ?? []
        setDeviceAgents(agents)
        // 默认用第一个：有几个就挑哪个都比「让对端自己挑」更可控。
        setPickedAgent((prev) =>
          prev && agents.some((item) => item.id === prev) ? prev : agents[0]?.id ?? '',
        )
      })
      .catch(() => {
        if (alive) setDeviceAgents([])
      })
    return () => {
      alive = false
    }
  }, [devices, picked])

  const doPair = useCallback(async () => {
    setPairingBusy(true)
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
      setNotice(`已连上「${device.name}」`)
      setPairing(false)
      setEndpoint('')
      setCode('')
      setName('')
      await load()
      setPicked(device.id)
    } catch (e) {
      setError(describe(e))
    } finally {
      setPairingBusy(false)
    }
  }, [code, endpoint, load, name])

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

      {deviceAgents.length > 0 && (
        <div className="device-agent-list">
          <div className="device-agent-title">这台设备上的智能体</div>
          <div className="device-options">
            {deviceAgents.map((agent) => (
              <button
                key={agent.id}
                className={`device-option${pickedAgent === agent.id ? ' selected' : ''}`}
                onClick={() => setPickedAgent(agent.id)}
              >
                <span className="device-option-main">
                  <b>{agent.name}</b>
                  <small>{agent.tagline || agent.type_id}</small>
                </span>
              </button>
            ))}
          </div>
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
            配上之后两台机器**互为执行端**：谁发起都行，都能用对方的智能体。
          </p>
          {oneWay && (
            <p className="dim device-pair-tip">
              本机还没开「允许局域网访问」，对面暂时连不到你 —— 这次只能它用你。
              到「设置 → 允许局域网访问」打开后重新配一次，就是双向的。
            </p>
          )}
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
