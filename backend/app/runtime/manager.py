"""跟踪正在运行的任务，以便列出、取消与回收。"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .processes import kill_tree

if TYPE_CHECKING:  # 只为类型标注：运行表不依赖轨迹的具体存储实现
    from ..agents.base import TraceSink


@dataclass
class ActiveRun:
    id: str
    conversation_id: str
    agent_name: str
    #: 发起这次运行的对话所属用户；``None`` 是鉴权关闭 / 历史数据，视为管理员可见。
    owner_id: str | None = None
    #: 本轮作答的智能体：@ 召唤轮是**被召唤者**，普通轮是对话归属的智能体。
    #: 重连的客户端据此在实时卡片上显示正确的名字与头像（不能想当然用对话归属者）。
    agent_profile_id: str | None = None
    agent_avatar: str | None = None
    #: 内置头像包编号（快照）：重连的客户端据此画 ``/avatars/<它>.webp``。
    agent_avatar_preset: str | None = None
    started_at: float = field(default_factory=time.time)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    process: Any = None
    finished: bool = False
    status: str = "running"
    #: 后台执行任务（连接断开后仍继续，见 ``runtime.service.start_run``）
    task: asyncio.Task | None = None
    #: 本轮的用户消息 / 助手消息 id：重连的客户端据此知道哪条消息正在生成
    user_message_id: str | None = None
    assistant_message_id: str | None = None
    #: 已产生的事件。新订阅者（刷新页面 / 另一台设备）先从这份缓冲重放，
    #: 再接着收实时事件，因此晚到也能看到完整的一轮输出。
    events: list[dict[str, Any]] = field(default_factory=list)
    #: 与 ``events`` 一一对应的到达时刻（epoch 秒，仅进程内观测投影使用）。
    #: 不进入事件字典本身，避免改变既有 SSE / 前端事件协议。
    event_times: list[float] = field(default_factory=list, repr=False)
    #: 各订阅者只持有游标，共享一份历史和下一次更新通知。
    changed: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    ended: bool = False
    #: 本次运行的单次执行时限（秒）：``0`` 表示「这次没指定」（对话域走全局默认，
    #: 而全局默认为空 = 不限时）；正数 = 限死；负数 = 本次不限时。
    #: 协作域通过它把团队预算的「单步限时」传进执行层，覆盖全局默认值。
    timeout_seconds: int = 0
    #: CLI 适配器从内核自带任务工具归一出的一份平台卡片块（见 ``AgentRun.task_card_block``）；
    #: 收尾时作为围栏 / MCP 之后的兜底应用。只存在于进程内，不写数据库。
    task_card_block: dict[str, Any] | None = None
    #: 本轮要从模型文本里擦除的敏感值（凭据 / 网关密钥 / MCP env+header）。
    #: 只用于任务卡这类不经 :func:`runner.scrub_event` 的写入路径；不进快照 / 日志。
    secrets: list[str] = field(default_factory=list, repr=False)
    #: 本轮轨迹采集器（实现是 ``runtime.trace.TraceRecorder``，契约是 ``TraceSink``）；
    #: 未开调试时为 ``None``。记录网关转发时按 ``run_id`` 反查它，把 CLI 内核真实报文
    #: 补进同一条轨迹。只依赖叶子层的协议，不把轨迹的存储实现压进运行表。
    trace: "TraceSink | None" = None
    #: 运行登记持有收尾任务，后台协程首次调度前取消或请求离开后仍能完成回收。
    settlement_task: asyncio.Task[None] | None = field(default=None, repr=False)

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "conversation_id": self.conversation_id,
            "agent_name": self.agent_name,
            "agent_profile_id": self.agent_profile_id,
            "agent_avatar": self.agent_avatar,
            "agent_avatar_preset": self.agent_avatar_preset,
            "status": self.status,
            "elapsed_seconds": round(time.time() - self.started_at, 1),
            "assistant_message_id": self.assistant_message_id,
            "user_message_id": self.user_message_id,
        }

    def publish(self, event: dict[str, Any]) -> None:
        """把一条事件记进缓冲并广播给当前所有订阅者（没有订阅者也要记）。"""
        if self.ended:
            return
        self.events.append(event)
        self.event_times.append(time.time())
        if not self.changed.is_set():
            self.changed.set()

    def close(self) -> None:
        """唤醒所有订阅者，读完已发布的事件后结束。"""
        self.ended = True
        self.changed.set()

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        """按游标读取共享事件，慢客户端不再积压独立队列或复制历史。"""
        cursor = 0
        while True:
            while cursor < len(self.events):
                event = self.events[cursor]
                cursor += 1
                yield event
            if self.ended:
                return
            # 当前事件循环中检查长度到登记等待之间没有挂起点。
            self.changed.clear()
            await self.changed.wait()


class RunRegistry:
    def __init__(self) -> None:
        self._runs: dict[str, ActiveRun] = {}
        self._preparing: set[str] = set()

    def busy(self, conversation_id: str) -> bool:
        return conversation_id in self._preparing or self.active_for(conversation_id) is not None

    def reserve(self, conversation_id: str) -> bool:
        """单事件循环内同步检查并占用，覆盖首次查库到登记运行之间的空档。"""
        if self.busy(conversation_id):
            return False
        self._preparing.add(conversation_id)
        return True

    def release(self, conversation_id: str) -> None:
        self._preparing.discard(conversation_id)

    def register(
        self,
        conversation_id: str,
        agent_name: str,
        owner_id: str | None = None,
        *,
        run_id: str | None = None,
        agent_profile_id: str | None = None,
        agent_avatar: str | None = None,
        agent_avatar_preset: str | None = None,
    ) -> ActiveRun:
        if self.active_for(conversation_id) is not None:
            raise RuntimeError("这条对话已有活动运行，不能重复登记")
        run = ActiveRun(
            id=run_id or uuid.uuid4().hex,
            conversation_id=conversation_id,
            agent_name=agent_name,
            owner_id=owner_id,
            agent_profile_id=agent_profile_id,
            agent_avatar=agent_avatar,
            agent_avatar_preset=agent_avatar_preset,
        )
        self._runs[run.id] = run
        return run

    def get(self, run_id: str) -> ActiveRun | None:
        return self._runs.get(run_id)

    def active_for(self, conversation_id: str) -> ActiveRun | None:
        for run in self._runs.values():
            if run.conversation_id == conversation_id and not run.finished:
                return run
        return None

    def finish(self, run: ActiveRun, status: str = "ok") -> None:
        run.finished = True
        run.status = status
        self._runs.pop(run.id, None)

    def cancel(self, run_id: str) -> bool:
        run = self._runs.get(run_id)
        if not run:
            return False
        run.cancel_event.set()
        # Windows 上内核经 .cmd 垫片启动（pid 是 cmd.exe），必须连进程树一起杀，
        # 否则 node 内核会变成孤儿继续跑（取消等于没生效）。
        kill_tree(run.process)
        return True

    def cancel_for_conversation(self, conversation_id: str) -> bool:
        run = self.active_for(conversation_id)
        return self.cancel(run.id) if run else False

    def list(self, owner_id: str | None = None) -> list[dict[str, Any]]:
        """列出运行；``owner_id`` 非空时只列该用户的（管理员传 None 看全部）。"""
        return [
            r.snapshot()
            for r in self._runs.values()
            if owner_id is None or r.owner_id in (None, owner_id)
        ]


registry = RunRegistry()
