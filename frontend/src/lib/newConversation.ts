/**
 * 「新建对话」这条动作的跨组件出口。
 *
 * 侧栏里有两枚「＋」：导航行「对话」右侧那枚，和对话列表标题右侧那枚。两个按钮不在
 * 同一棵组件树上，但**新建只有一份实现**（`components/ConversationList.tsx`：挑默认
 * 智能体 / 复用空对话 / 兜底弹「选智能体」）。谁点了都广播一个请求过去，由列表那边
 * 统一干活 —— 别在 App 外壳里再抄一份新建逻辑。
 *
 * 用自定义事件对齐 —— 与「对话有改动」的广播同一套做法（见 `lib/conversations.ts`）。
 */
import { useEffect, useSyncExternalStore } from 'react'

/** 请求新建一条对话。 */
const REQUEST_EVENT = 'coda:new-conversation-request'
/** 状态变化（正在新建 / 选择器开合），detail 是最新状态。 */
const STATE_EVENT = 'coda:new-conversation-state'

export interface NewConversationState {
  /** 正在新建：所有「＋」都禁用，防连点。 */
  creating: boolean
  /** 兜底的「选智能体」浮层开着：侧栏里的「＋」都收起来，别跟浮层抢戏。 */
  pickerOpen: boolean
}

let state: NewConversationState = { creating: false, pickerOpen: false }

/** 快照：只在状态真变了时换一个新对象，`useSyncExternalStore` 才不会反复重渲染。 */
function readState(): NewConversationState {
  return state
}

function subscribeState(onChange: () => void): () => void {
  window.addEventListener(STATE_EVENT, onChange)
  return () => window.removeEventListener(STATE_EVENT, onChange)
}

/** 改状态并广播（由真正干活的 `ConversationList` 调用）。 */
export function setNewConversationState(patch: Partial<NewConversationState>): void {
  state = { ...state, ...patch }
  window.dispatchEvent(new CustomEvent(STATE_EVENT, { detail: state }))
}

/** 订阅「新建对话」的状态。 */
export function useNewConversationState(): NewConversationState {
  return useSyncExternalStore(subscribeState, readState)
}

/** 请求新建一条对话（谁发起都行：侧栏导航的「＋」、对话列表标题的「＋」）。 */
export function requestNewConversation(): void {
  window.dispatchEvent(new Event(REQUEST_EVENT))
}

/** 订阅「请求新建对话」（handler 请用 `useCallback` 包一层，避免每次渲染重订阅）。 */
export function useNewConversationRequested(handler: () => void): void {
  useEffect(() => {
    window.addEventListener(REQUEST_EVENT, handler)
    return () => window.removeEventListener(REQUEST_EVENT, handler)
  }, [handler])
}
