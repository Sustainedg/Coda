import type { AgentType, Gateway } from './types'

/**
 * 新建 / 设定智能体时可选的网关（桌面端、移动端与新建弹窗共用这一份）。
 *
 * 只列自建网关（官方链路对应「官方默认」，由空值表达）；协议与内核一致的自建网关
 * 排在前面，不一致的也保留在后面 —— 选中时界面会给出「协议不一致，运行可能失败」的提示，
 * 但不强行隐藏（有些网关就是故意走转换层）。
 */
export function gatewaysFor(type: AgentType | null, gateways: Gateway[]): Gateway[] {
  const custom = gateways.filter((gateway) => gateway.kind === 'custom')
  const protocol = type?.protocol
  if (!protocol) return custom
  const matches = (gateway: Gateway) => gateway.protocol === protocol
  return [...custom.filter(matches), ...custom.filter((gateway) => !matches(gateway))]
}
