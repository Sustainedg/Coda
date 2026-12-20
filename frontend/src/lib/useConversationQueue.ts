import { useEffect, useMemo, useRef, useState } from 'react'
import type { AttachmentRef } from './types'

interface QueuedMessage {
  conversationId: string
  content: string
  attachments: AttachmentRef[]
}

/** 按对话保留待发消息。切回原对话时继续发送，其他对话的队首不会堵住当前对话。 */
export function useConversationQueue(
  conversationId: string | undefined,
  runActive: boolean,
  send: (content: string, attachments: AttachmentRef[]) => Promise<boolean>,
) {
  const [queue, setQueue] = useState<QueuedMessage[]>([])
  const activeQueue = useMemo(
    () => queue.filter((item) => item.conversationId === conversationId),
    [queue, conversationId],
  )
  const sending = useRef<QueuedMessage | null>(null)

  useEffect(() => {
    const next = activeQueue[0]
    if (!next || runActive || sending.current === next) return
    sending.current = next
    setQueue((prev) => prev.filter((item) => item !== next))
    // 发送函数负责在首个事件前失败时恢复草稿和附件。
    void send(next.content, next.attachments).finally(() => {
      if (sending.current === next) sending.current = null
    })
  }, [activeQueue, runActive, send])

  function enqueue(content: string, attachments: AttachmentRef[]) {
    if (conversationId) {
      setQueue((prev) => [...prev, { conversationId, content, attachments }])
    }
  }

  function cancelQueue() {
    setQueue((prev) => prev.filter((item) => item.conversationId !== conversationId))
  }

  return { activeQueue, enqueue, cancelQueue }
}
