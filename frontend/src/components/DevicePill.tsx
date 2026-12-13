import { useCallback, useEffect, useState } from 'react'
import { api, ApiError } from '../lib/api'
import { AUTO_DEVICE_ID, describeDevice } from '../lib/devices'
import type { Device } from '../lib/types'
import { DeviceChooserModal } from './DeviceChooserModal'
import { PlugIcon } from './Icons'

/**
 * 聊天页顶栏的**绑定胶囊**：常显「这条对话绑在哪台设备上」。
 *
 * 方案 07：会话与设备强绑定，绑定关系不能藏在设置里 —— 顶栏这一颗就是它。
 * 点一下弹出「转移执行端」，换机器要走它（并留审计）。
 *
 * 设备列表变化不多（配对 / 吊销 / 探活），所以这里拉一次就够：
 * 顶栏显示的是「绑的是谁」，不是「谁在线」的实时看板。
 */
interface Props {
  /** 这条对话绑定的设备 id；为空 = 本机。 */
  deviceId?: string | null
  /** 转移执行端（写审计）。 */
  onTransfer: (deviceId: string) => void
}

export function DevicePill({ deviceId, onTransfer }: Props) {
  const [devices, setDevices] = useState<Device[]>([])
  const [open, setOpen] = useState(false)

  useEffect(() => {
    let alive = true
    void (async () => {
      try {
        const snapshot = await api.listDevices()
        if (alive) setDevices(snapshot.devices)
      } catch {
        // 读不到设备列表就别显示胶囊：顶栏不该因为设备服务出错而空一块。
      }
    })()
    return () => {
      alive = false
    }
  }, [])

  const current = devices.find((device) => device.id === deviceId)
  // 自动路由没有具体设备：显示成「自动路由」，别骗人说绑在本机。
  const label = current ? current.name : deviceId === AUTO_DEVICE_ID ? '自动路由' : '本机'
  const offline = current !== undefined && current.status !== 'online'

  const transfer = useCallback(
    (next: string) => {
      setOpen(false)
      if (next !== (deviceId ?? '')) onTransfer(next)
    },
    [deviceId, onTransfer],
  )

  return (
    <>
      <button
        className={`device-pill${offline ? ' offline' : ''}`}
        onClick={() => setOpen(true)}
        title={
          current
            ? `${current.name}（${describeDevice(current)}）· 点一下转移执行端`
            : '本机执行端 · 点一下转移执行端'
        }
      >
        <PlugIcon size={15} />
        <span>绑定：{label}</span>
        {current && <span className={`status-dot ${current.status}`} />}
        <span className="device-pill-hint">转移</span>
      </button>
      {open && (
        <DeviceChooserModal
          mode="transfer"
          currentDeviceId={deviceId ?? null}
          onConfirm={transfer}
          onClose={() => setOpen(false)}
        />
      )}
    </>
  )
}

/** 转移失败时给一句人话（调用方用它弹提示）。 */
export function describeTransferError(e: unknown): string {
  if (e instanceof ApiError) return e.message
  if (e instanceof Error) return e.message
  return '转移执行端失败'
}
