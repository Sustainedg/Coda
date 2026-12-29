import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError } from './api'
import { getAccessToken } from './auth'
import {
  dayInputValue,
  usageRangeQuery,
  type UsageRangeKind,
  type UsageRangeQuery,
} from './usage'
import type { UsageOverview } from './types'

/** 用量总览的短时缓存：同一范围切回时先出旧数据，再后台刷新。 */
const CACHE_TTL_MS = 30_000
/** 进程内最多缓存这么多组「账号 + 范围」结果，避免无限增长。 */
const CACHE_MAX_ENTRIES = 24

interface CacheEntry {
  data: UsageOverview
  at: number
}

const overviewCache = new Map<string, CacheEntry>()

/** 清空用量总览缓存（登出或测试需要隔离时调用）。 */
export function clearUsageOverviewCache(): void {
  overviewCache.clear()
}

interface CacheKeyInput {
  agentId?: string
  query: UsageRangeQuery
}

/**
 * 缓存键必须绑定当前认证作用域：切换账号后不能命中上一个账号的用量数据。
 * 令牌在每次请求时读取 localStorage，随登录 / 登出自然变化。
 */
function usageCacheKey(input: CacheKeyInput): string {
  const scope = getAccessToken() ?? '__anon__'
  return JSON.stringify([
    scope,
    input.agentId ?? '',
    input.query.start ?? '',
    input.query.end ?? '',
    input.query.tz_offset,
  ])
}

function readCache(key: string): UsageOverview | null {
  const entry = overviewCache.get(key)
  if (!entry) return null
  if (Date.now() - entry.at > CACHE_TTL_MS) {
    overviewCache.delete(key)
    return null
  }
  // 命中时刷新插入顺序，保持 LRU 近似。
  overviewCache.delete(key)
  overviewCache.set(key, entry)
  return entry.data
}

function writeCache(key: string, data: UsageOverview): void {
  overviewCache.delete(key)
  overviewCache.set(key, { data, at: Date.now() })
  while (overviewCache.size > CACHE_MAX_ENTRIES) {
    const oldest = overviewCache.keys().next().value
    if (oldest === undefined) break
    overviewCache.delete(oldest)
  }
}

function defaultDescribeError(error: unknown): string {
  if (error instanceof ApiError) return `${error.status} · ${error.message}`
  return error instanceof Error ? error.message : String(error)
}

function isAbortError(error: unknown, signal: AbortSignal): boolean {
  if (signal.aborted) return true
  if (error instanceof DOMException && error.name === 'AbortError') return true
  return (
    typeof error === 'object'
    && error !== null
    && (error as { name?: string }).name === 'AbortError'
  )
}

export interface UseUsageOverviewOptions {
  /** 只统计这一个智能体（智能体设定页「统计」标签用）。 */
  agentId?: string
  /** 自定义错误文案（移动端传 `describeError`）。 */
  describeError?: (error: unknown) => string
  /** 是否自动加载（用量页在账本明细 / 模型单价视图下传 false，避免多余请求）。 */
  enabled?: boolean
}

export interface UseUsageOverviewResult {
  range: UsageRangeKind
  setRange: (value: UsageRangeKind) => void
  customStart: string
  setCustomStart: (value: string) => void
  customEnd: string
  setCustomEnd: (value: string) => void
  data: UsageOverview | null
  loading: boolean
  error: string | null
  refresh: () => void
}

/**
 * 用量总览的统一数据 Hook（桌面「用量」页、移动端「用量」页、智能体「统计」标签共用）。
 *
 * 机制：
 * 1. `AbortController` 在范围 / 智能体变化与组件卸载时取消旧请求；
 * 2. 递增序号防乱序，只有最新一次请求能写状态；
 * 3. 30 秒 SWR 缓存（按账号令牌隔离，最多 24 条）—— 命中时先显示缓存再静默刷新；
 * 4. 手动 `refresh()` 绕过缓存并显示加载态。
 */
export function useUsageOverview(
  options?: UseUsageOverviewOptions,
): UseUsageOverviewResult {
  const agentId = options?.agentId
  const describe = options?.describeError ?? defaultDescribeError
  const enabled = options?.enabled ?? true

  const [range, setRange] = useState<UsageRangeKind>('week')
  const [customStart, setCustomStart] = useState(() =>
    dayInputValue(new Date(Date.now() - 6 * 86_400_000)),
  )
  const [customEnd, setCustomEnd] = useState(() => dayInputValue(new Date()))
  const [data, setData] = useState<UsageOverview | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const requestSeqRef = useRef(0)
  // 描述函数用 ref 承接：调用方传内联箭头函数时不会让 load 身份变化而反复请求。
  const describeRef = useRef(describe)
  describeRef.current = describe

  const load = useCallback(
    async (loadOptions?: { force?: boolean }) => {
      const force = loadOptions?.force ?? false
      const params = usageRangeQuery(range, customStart, customEnd)
      const cacheKey = usageCacheKey({ agentId, query: params })
      const cached = force ? null : readCache(cacheKey)

      abortRef.current?.abort()
      const controller = new AbortController()
      abortRef.current = controller
      const seq = ++requestSeqRef.current

      if (cached) {
        // 命中缓存：先出旧数据，不显示骨架屏；随后后台静默拉最新结果。
        setData(cached)
        setError(null)
        setLoading(false)
      } else {
        setLoading(true)
      }

      try {
        const requestedParams = agentId ? { ...params, agent_id: agentId } : params
        const next = await api.usageOverview(requestedParams, {
          signal: controller.signal,
        })
        if (seq !== requestSeqRef.current || controller.signal.aborted) return
        writeCache(cacheKey, next)
        setData(next)
        setError(null)
      } catch (e) {
        if (isAbortError(e, controller.signal)) return
        if (seq !== requestSeqRef.current) return
        setError(describeRef.current(e))
      } finally {
        if (seq === requestSeqRef.current && !controller.signal.aborted) {
          setLoading(false)
        }
      }
    },
    [agentId, customEnd, customStart, range],
  )

  useEffect(() => {
    if (!enabled) {
      abortRef.current?.abort()
      return
    }
    void load()
    return () => {
      abortRef.current?.abort()
    }
  }, [enabled, load])

  const refresh = useCallback(() => {
    void load({ force: true })
  }, [load])

  return {
    range,
    setRange,
    customStart,
    setCustomStart,
    customEnd,
    setCustomEnd,
    data,
    loading,
    error,
    refresh,
  }
}
