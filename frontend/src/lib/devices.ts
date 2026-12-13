/**
 * 设备（执行端）的共享小工具。
 *
 * 方案 07「新建会话先选设备」：设备不是设置项，而是干活的路径上的一环 ——
 * 新建对话先选它，聊天页顶栏常显绑定关系。
 *
 * 这里只放**两端共用**的纯逻辑（取列表、名字与系统的中文说法）；
 * 界面组件在 `components/DeviceChooserModal.tsx`（选设备）与
 * `components/DevicePill.tsx`（顶栏绑定胶囊）。
 */
import { api } from './api'
import { desktopLan } from './desktop'
import type { Device, DeviceAgent, PickerAgent } from './types'

/** 取设备列表（执行端 + 已授权客户端）。 */
export function fetchDevices(): Promise<{ devices: Device[]; local_id: string }> {
  return api.listDevices()
}

/** 系统的中文说法（界面上一律说中文，不直接甩 windows / macos）。 */
export function platformLabel(platform: string): string {
  switch (platform) {
    case 'windows':
      return 'Windows'
    case 'macos':
      return 'macOS'
    case 'linux':
      return 'Linux'
    default:
      return '未知系统'
  }
}

/** 设备列表里能当执行端用的那些（本机 + 远程）；「已授权客户端」不算。 */
export function executionDevices(devices: Device[]): Device[] {
  return devices.filter((device) => device.kind === 'local' || device.kind === 'remote')
}

/**
 * 设备的一句话说明：名字 + 系统 + 在线状态。
 * 离线时说清是离线（而不是灰着不说），用户才知道为什么发不出去。
 */
export function describeDevice(device: Device): string {
  const system = platformLabel(device.platform)
  if (device.kind === 'local') return `${system} · 本机`
  return device.status === 'online' ? `${system} · 在线` : `${system} · 离线`
}

/**
 * 本机在**对端**可被访问的地址（双向配对要用）。
 *
 * 桌面端取局域网地址（开了「允许局域网访问」才有）；网页端取当前站点 origin。
 * 桌面端没开局域网访问时返回空串 —— 那就没有对端能访问到的地址，
 * 与其登记一个连不上的地址，不如退回单方向（界面会提示先开局域网访问）。
 */
export async function localCallbackEndpoint(): Promise<string> {
  const bridge = desktopLan()
  if (!bridge) return window.location.origin
  try {
    const info = await bridge.get()
    // 没开「允许局域网访问」就没有对外地址（后端还只听着 127.0.0.1，对端连不上）。
    if (!('enabled' in info) || !info.enabled) return ''
    const addresses = 'addresses' in info ? (info.addresses ?? []) : []
    return addresses[0] ?? ''
  } catch {
    return ''
  }
}

/**
 * 远端设备上的智能体 → 挑选器条目。
 *
 * 选了远程设备之后，挑选器要列的是**那台设备上的**智能体；它们的 id 属于对面
 * 那台机器，但挑选器只用到名字与头像，所以转成与本地智能体同形的条目即可。
 */
export function toPickerAgents(agents: DeviceAgent[]): PickerAgent[] {
  return agents.map((agent) => ({
    id: agent.id,
    name: agent.name,
    avatar_preset: agent.avatar_preset,
    avatar_file: agent.avatar_file,
    tagline: agent.tagline,
    type_id: agent.type_id,
    type_name: agent.type_id,
    is_default: false,
  }))
}

/** 自动路由这一项在界面上的 id（与后端约定的 "auto" 一致）。 */
export const AUTO_DEVICE_ID = 'auto'

/** 本机设备的固定 id（与后端 `devices.service.LOCAL_DEVICE_ID` 一致）。 */
export const LOCAL_DEVICE_ID = 'local'

/**
 * 两个绑定值是不是同一台设备。
 *
 * 复用空对话前要问一句：空对话绑在别的设备上就不能挪过来 ——
 * 那会把「这条对话在哪台机器上干活」弄错。空值与「local」都按本机算
 * （升级前的对话没有绑定值）。
 */
export function sameDevice(a?: string | null, b?: string | null): boolean {
  const normalize = (value?: string | null) => (!value ? LOCAL_DEVICE_ID : value)
  return normalize(a) === normalize(b)
}
