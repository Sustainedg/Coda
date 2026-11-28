/**
 * 移动端「工单看板」：和桌面端同一份数据（`lib/ticketBoard.ts`），换成手机上做得顺的交互。
 *
 * 桌面是三栏并排（列表 / 时间线 / 规则），手机上并排不起来，于是拆成两步：
 * 顶上一个下拉选工单，下面「流转 / 规则」两个分段 —— 一屏只回答一个问题。
 * 卡片刻度（动作徽章、越权红框、底部小字元数据）与桌面端完全一致，用的是同一批组件。
 *
 * 实时性：页面挂载时若运行仍在跑，直接订阅运行总线（复用 `MobileCollabRunPage` 的
 * 重连模式）——「正在调用什么工具」必须逐字出现，而不是等 4 秒轮询。没有订阅时
 * （运行没在跑）退回落库步骤的 `streaming` 行推导，同一份判定逻辑。
 *
 * 本页属于移动端（`/m/`）：不引用桌面端的页面与 `index.css`，只复用 `lib/*` 与纯展示件。
 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { api, streamGet } from '../../lib/api'
import {
  applyCollabEvent,
  makeCollabTurn,
  type CollabTurnState,
} from '../../lib/collabStream'
import type { CollabEvent, CollabRunDetail, CollabTeam, AgentProfile } from '../../lib/types'
import {
  buildBoardModel,
  formatTokens,
  liveActivityFromSteps,
  liveActivityMap,
  mergeLiveTickets,
  stageToneOf,
  stageViewOf,
  type BoardLiveActivity,
} from '../../lib/ticketBoard'
import { useAutoRefresh } from '../../lib/useAutoRefresh'
import {
  BoardAvatar,
  BoardBriefSections,
  BoardEntryCard,
  BoardLegend,
  BoardLiveCard,
  BoardStageTrack,
  BoardStatePill,
} from '../../components/TicketBoardKit'
import { MobileTopBar } from '../components/MobileTopBar'
import { describeError } from '../util'

/** 一次订阅可能收到协作信封，也可能收到传输层的 ``stream.closed`` 收尾标记。 */
type RunEvent = CollabEvent | { type: 'stream.closed' }

type Tab = 'flow' | 'rule'

export function MobileTicketBoardPage() {
  const { runId } = useParams<{ runId: string }>()
  const navigate = useNavigate()
  // 从岗位实时对话里的工单卡点进来：?ticket=<id> 直接选中这张工单。
  const [searchParams] = useSearchParams()
  const requestedTicketId = searchParams.get('ticket')

  const [detail, setDetail] = useState<CollabRunDetail | null>(null)
  const [teams, setTeams] = useState<CollabTeam[]>([])
  const [agents, setAgents] = useState<AgentProfile[]>([])
  const [tab, setTab] = useState<Tab>('flow')
  const [selectedId, setSelectedId] = useState<string | null>(requestedTicketId)
  const [error, setError] = useState<string | null>(null)
  const [turn, setTurn] = useState<CollabTurnState | null>(null)
  const abortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    if (requestedTicketId) setSelectedId(requestedTicketId)
  }, [requestedTicketId])

  /** 拉一次运行详情；失败走 setError 并返回 null（订阅循环靠返回值判断是否继续）。 */
  const load = useCallback(async (id: string): Promise<CollabRunDetail | null> => {
    try {
      const next = await api.getCollabRun(id)
      setDetail(next)
      setError(null)
      return next
    } catch (e) {
      setError(describeError(e))
      return null
    }
  }, [])

  useEffect(() => {
    if (!runId) return
    void load(runId)
    // 智能体名与头像只是「好看一点」，拿不到也不能挡住看板，所以失败静默。
    void Promise.all([api.listCollabTeams(), api.listAgents()])
      .then(([teamList, agentList]) => {
        setTeams(teamList)
        setAgents(agentList)
      })
      .catch(() => undefined)
  }, [runId, load])

  // 手机常常停在一边看，协作还在跑时定时对齐一次；跑完就不再轮询。
  // 有 SSE 订阅在跑时同样停掉（本页 subscribe 拉的流就是最新状态，轮询只会抢话）。
  const running = detail?.status === 'running'
  useAutoRefresh(() => (runId ? load(runId) : undefined), {
    enabled: Boolean(runId) && running && !turn,
  })

  /**
   * 运行还在跑就订阅总线：实时活动（正在调用什么工具）必须逐字出现。
   * 断线按运行页同一套模式退避重连（总线会补发本轮事件），运行收尾就自然停。
   */
  useEffect(() => {
    if (!runId) return
    let cancelled = false
    const controller = new AbortController()
    abortRef.current = controller
    const onEvent = (event: RunEvent) => {
      if (event.type === 'stream.closed') return
      setTurn((prev) =>
        prev ? applyCollabEvent(prev, event) : prev,
      )
    }
    const watch = async () => {
      let attempt = 0
      while (!cancelled && !controller.signal.aborted && attempt < 30) {
        if (attempt > 0) {
          await new Promise((resolve) => setTimeout(resolve, Math.min(800 * attempt, 3000)))
          if (cancelled || controller.signal.aborted) break
        }
        attempt += 1
        try {
          // 先拉一次详情确认还在跑，不在跑就不订阅（挂起等用户时不空转）。
          const latest = await load(runId)
          if (cancelled || controller.signal.aborted) break
          if (!latest || latest.status !== 'running') break
          setTurn((prev) => prev ?? makeCollabTurn(latest, latest.tickets, latest.steps, new Set()))
          await streamGet<RunEvent>(`/api/collab/runs/${runId}/stream`, onEvent, controller.signal)
        } catch {
          // 网络层断开不是运行结束：退避后重订阅；错误统一走 load 里的 setError。
        }
      }
    }
    void watch()
    return () => {
      cancelled = true
      controller.abort()
      abortRef.current = null
    }
    // 只在挂载 / 换运行时起一次：详情里的运行状态由 watch 循环自己看管。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runId])

  const team = useMemo(
    () => teams.find((item) => item.id === detail?.team_id) ?? null,
    [teams, detail],
  )
  /** 这次运行自己的编排图（第一次推进时冻结）：看板上的岗位名与流转图按它渲染。 */
  const graph = detail?.graph ?? team?.graph ?? null
  const nodeLabel = useCallback(
    (key: string) => graph?.nodes.find((node) => node.key === key)?.label || key,
    [graph],
  )
  const model = useMemo(
    () =>
      detail
        ? buildBoardModel({
            tickets: mergeLiveTickets(detail.tickets, turn?.tickets ?? null),
            steps: detail.steps,
            graph,
            agents,
            nodeLabel,
          })
        : null,
    [detail, turn?.tickets, graph, agents, nodeLabel],
  )
  const active = model
    ? model.tickets.find((ticket) => ticket.id === (selectedId ?? model.focusedId)) ?? model.tickets[0] ?? null
    : null
  // 实时活动：SSE 优先，没订阅上（运行没在跑）就用落库 streaming 行兜底——同一份判定。
  const activities = useMemo<Map<string, BoardLiveActivity>>(() => {
    if (turn?.live?.length) return liveActivityMap(turn.live, nodeLabel)
    if (detail) return liveActivityFromSteps(detail.steps, nodeLabel)
    return new Map<string, BoardLiveActivity>()
  }, [turn?.live, detail, nodeLabel])
  const activeLive = active ? activities.get(active.id) ?? null : null

  return (
    <div className="m-page">
      <MobileTopBar
        onBack={() => navigate(runId ? `/collab/runs/${runId}` : '/collab')}
        title="工单看板"
        subtitle={
          model
            ? `${detail?.title ?? '本次协作'} · ${model.totals.tickets} 张工单`
            : '正在读取工单……'
        }
      />

      {error && <div className="banner err" style={{ margin: '10px 12px 0' }}>{error}</div>}

      {model && active ? (
        <>
          <div className="m-board-picker">
            <select
              className="m-board-select"
              value={active.id}
              aria-label="选择工单"
              onChange={(event) => setSelectedId(event.target.value)}
            >
              {model.tickets.map((ticket) => (
                <option key={ticket.id} value={ticket.id}>
                  {`${'　'.repeat(Math.min(ticket.depth, 3))}${ticket.title} · ${ticket.stateLabel}`}
                </option>
              ))}
            </select>
            <div className="m-board-picker-meta">
              <BoardStatePill ticket={active} />
              <BoardAvatar
                avatar={active.holderFace.avatar}
                avatarPreset={active.holderFace.avatarPreset}
                avatarFile={active.holderFace.avatarFile}
                agentId={active.holderFace.agentId}
                label={active.holderLabel}
                duty={active.holderDuty}
                size="sm"
              />
              <span>当前处理人：{active.holderLabel}</span>
            </div>
            {/* 状态通道条：走到哪了一眼可见（与桌面端同一零件） */}
            <BoardStageTrack view={stageViewOf(active.state, active.round)} tone={stageToneOf(active.state)} />
            {/* 实时活动卡：正在跑的步骤此刻在干什么 */}
            {activeLive && <BoardLiveCard activity={activeLive} />}
          </div>

          <div className="m-board-tabs" role="tablist">
            <button
              type="button"
              role="tab"
              aria-selected={tab === 'flow'}
              className={`m-board-tab${tab === 'flow' ? ' active' : ''}`}
              onClick={() => setTab('flow')}
            >
              流转 {active.stats.steps}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === 'rule'}
              className={`m-board-tab${tab === 'rule' ? ' active' : ''}`}
              onClick={() => setTab('rule')}
            >
              工单规则
            </button>
          </div>

          <div className="m-page-body">
            {tab === 'flow' ? (
              <div className="m-board-flow">
                <div className="m-board-chips">
                  <span>发起人 {active.ownerLabel}</span>
                  <span>返工 {active.round} / {active.maxRounds} 轮</span>
                  <span>{active.stats.handoffs} 次交接</span>
                  {formatTokens(active.stats.tokens) && <span>累计 {formatTokens(active.stats.tokens)}</span>}
                  {active.stats.violations > 0 && (
                    <span className="danger">⚠ {active.stats.violations} 条越权审计</span>
                  )}
                </div>

                {active.reviewComment && (
                  <div className={`m-board-note${active.verdict === 'pass' ? ' ok' : ' warn'}`}>
                    <span className="m-board-note-label">审查意见</span>
                    <span>{active.reviewComment}</span>
                  </div>
                )}

                {active.escalation?.reason && (
                  <div className="m-board-note warn">
                    <span className="m-board-note-label">
                      {active.state === 'escalated' ? '上报中' : '曾上报'} · {active.escalation.from} 交回
                    </span>
                    <span>{active.escalation.reason}</span>
                    {active.escalation.need && <span>需要：{active.escalation.need}</span>}
                    {active.escalation.hops.length > 0 && (
                      <span className="dim small">已经过 {active.escalation.hops.join(' → ')}</span>
                    )}
                  </div>
                )}

                {(active.summary || active.artifacts.length > 0) && (
                  <div className="m-board-note">
                    <span className="m-board-note-label">产出</span>
                    {active.summary && <span>{active.summary}</span>}
                    {active.artifacts.length > 0 && (
                      <div className="m-board-files">
                        {active.artifacts.map((artifact) => (
                          <span key={artifact.key} className="mono">{artifact.label}</span>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                {active.entries.length === 0 ? (
                  <p className="dim small">还没有智能体处理过它。</p>
                ) : (
                  <ol className="m-board-list">
                    {active.entries.map((entry) => (
                      <BoardEntryCard key={entry.id} entry={entry} onOpenTicket={setSelectedId} />
                    ))}
                  </ol>
                )}
              </div>
            ) : (
              <div className="m-board-rule">
                <dl className="m-board-rows">
                  <Row label="工单编号"><span className="mono">{active.id}</span></Row>
                  <Row label="当前处理人">
                    {active.holderLabel}
                    {active.holderDuty ? `（${active.holderDuty}）` : ''}
                  </Row>
                  <Row label="发起人">{active.ownerLabel}</Row>
                  <Row label="返工轮次">{active.round} / {active.maxRounds} 轮</Row>
                  <Row label="父工单">{active.parentTicketId ?? '—（根工单）'}</Row>
                </dl>
                <BoardBriefSections ticket={active} />
                <div className="m-board-note">
                  <span className="m-board-note-label">动作徽章</span>
                  <BoardLegend />
                  <span className="dim small">
                    红色高亮 = 只读节点改动了工作目录（越权审计）。流转卡只留标题；token、耗时、工具流水等细节在「过程」折叠里看。
                  </span>
                </div>
              </div>
            )}
          </div>
        </>
      ) : (
        <div className="m-page-body">
          {detail && model && model.tickets.length === 0 ? (
            <p className="dim small">这次协作还没有工单。入口智能体把活派出去之后就会出现。</p>
          ) : (
            <p className="dim small">{error ? '' : '正在读取这次协作的工单……'}</p>
          )}
        </div>
      )}
    </div>
  )
}

/** 右栏（这里是「工单规则」分段）里的一行「字段 → 值」。 */
function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="m-board-row">
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  )
}
