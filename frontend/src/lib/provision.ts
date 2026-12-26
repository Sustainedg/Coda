/**
 * 内核安装 / 更新 / 卸载 / 登录任务的界面共用类型与文案。
 *
 * 这类任务由后端的 provision 信封驱动（`provision.started` / `output` / `qr` / `input` /
 * `finished`，见 `docs/架构/architecture.md` 的事件表）。列表卡片只需知道「哪个内核在跑什么」，
 * 详情页还要接住日志、二维码与双向登录输入，因此把两处共用的部分收在这里，避免各写一份。
 */
import type { RuntimeAction } from './types'

/** 四个维护动作的界面文案。 */
export const ACTION_LABELS: Record<RuntimeAction, string> = {
  install: '安装',
  update: '更新',
  uninstall: '卸载',
  login: '登录',
}

/** 日志里的一行；`level` 目前只有 `warn` 会换色。 */
export interface ProvisionLogLine {
  text: string
  level?: string
}

/** 一次进行中（或刚结束）的内核维护任务，详情页据此渲染日志与扫码。 */
export interface ProvisionJob {
  runtimeId: string
  name: string
  action: RuntimeAction
  lines: ProvisionLogLine[]
  /** 登录动作产出的二维码（data URL）；其它动作恒为 null */
  qr?: string | null
  /** 双向登录请求输入时的提示文本（OAuth 授权码）；没有则隐藏输入框 */
  inputPrompt?: string | null
  /** 设备码登录的授权页面链接；任务结束后清空 */
  link?: string | null
  /** 设备码登录的配对码；任务结束后清空 */
  code?: string | null
  status: 'running' | 'ok' | 'error'
  error?: string | null
}
