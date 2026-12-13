"""把一轮运行**转发**给远程设备（发起方一侧）。

对话绑到远程设备后，这一轮不在本机跑：本机把「这一轮要干什么」发给那台机器，
再把它的执行事件原样接回来（见 ``runtime/service.py`` 的远程分支）。

这一层是**叶子层**：只依赖 ``app.agents.events``（事件协议）、``httpx`` 与标准库，
不 import ``app.api.*`` / ``app.runtime.*`` / ``app.models``。运行层需要的两个信息
（远端对话 id、远端 run id）通过 :class:`RemoteRun` 这个可变状态对象回传。

协议（两端对称，远端那侧见 ``api/devices.py``）：

* 请求：``POST {设备地址}/api/devices/runs``，``Authorization: Bearer dev_…``；
  体里带 ``agent_type_id`` / ``model`` / ``prompt`` / ``conversation_id``（远端对话 id）等。
* 响应：SSE，``data:`` 里是**平台自己的事件字典**（与适配器事件协议同形），
  所以本机不用翻译协议 —— 收到什么就还原成什么。
* 远端对话 id 放在响应头 ``X-Coda-Conversation``（流开始前就能读到）。
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from ..agents.events import AgentEvent, EventType, error, run_finished, run_started

#: 连接超时（秒）：设备地址写错 / 机器没开机时要尽快报错，而不是干等。
CONNECT_TIMEOUT = 10.0

#: 远端事件里**本机不转发**的类型：
#: - ``run.started`` / ``run.finished``：由**本机**运行层产出（适配器不产出这两个）；
#: - ``turn.started`` / ``stream.closed``：传输层自有事件，对本机没有意义；
#: - ``task_card``：卡片存在远端的库里，本机拿不到它，透传只会让界面点不开。
_IGNORED_TYPES = frozenset(
    {"run.started", "run.finished", "turn.started", "stream.closed", "task_card"}
)

logger = logging.getLogger("coda")

#: 事件类型名 → 枚举值（``agents/events.py`` 是权威，这里只做反向映射）。
_EVENT_TYPES = {item.value: item for item in EventType}


@dataclass(slots=True)
class RemoteRun:
    """一次远程执行的状态：``dispatch`` 往里填，运行层事后读。"""

    #: 远端那条对话的 id（下次转发带回去就能续上远端的历史与内核会话）。
    conversation_id: str | None = None
    #: 远端那一轮的 run id（取消时要用）。
    run_id: str | None = None


@dataclass(slots=True)
class RemoteRequest:
    """转发一轮所需的全部信息（由运行层组装）。"""

    #: 远端设备地址（``http://host:port``）。
    endpoint: str
    #: 设备令牌明文（发起方持有，加密落库）。
    token: str
    #: 内核类型 id（远端据此挑同类型的智能体来跑）。
    agent_type_id: str
    #: 本轮的用户输入。
    prompt: str
    #: 对话标题（远端建对话时用）。
    title: str | None = None
    #: 本轮单独指定的模型；为空表示用远端智能体自己的默认模型。
    model: str | None = None
    #: 远端工作目录；为空表示由远端自己分配沙箱。
    workspace_dir: str | None = None
    #: 远端对话 id（续接用）；为空表示在远端新开一条。
    conversation_id: str | None = None
    #: 远端那边要用的**那一个**智能体 id（来客在「选设备」时挑的）；
    #: 为空 = 按内核类型让远端自己挑一个（老行为）。
    agent_profile_id: str | None = None


def _event_from_dict(data: dict[str, Any]) -> AgentEvent | None:
    """把远端的事件字典还原成本机的 :class:`AgentEvent`。

    认得的类型原样还原；认不出的（远端版本更新时新增的类型）**丢弃**而不是透传 ——
    本机的协议枚举里没有它，硬塞会让落库与前端解析炸掉。
    """
    kind = data.get("type")
    event_type = _EVENT_TYPES.get(kind) if isinstance(kind, str) else None
    if event_type is None:
        return None
    payload = data.get("payload")
    return AgentEvent(
        event_type,
        text=data.get("text"),
        name=data.get("name"),
        call_id=data.get("call_id"),
        payload=payload if isinstance(payload, dict) else {},
    )


async def _cancel_remote(request: RemoteRequest, run_id: str) -> None:
    """通知远端取消那一轮（尽力而为：远端已经收工就算了）。"""
    url = f"{request.endpoint.rstrip('/')}/api/devices/runs/{run_id}/cancel"
    try:
        async with httpx.AsyncClient(timeout=CONNECT_TIMEOUT) as client:
            await client.post(url, headers={"Authorization": f"Bearer {request.token}"})
    except Exception:  # noqa: BLE001 - 取消是尽力而为：远端不可达不该把错误抛给用户
        # 本机已经停下了，但远端那一轮可能还在跑（继续烧 token）—— 留一条日志便于排查。
        logger.warning("通知远程设备取消失败（远端可能仍在运行）", exc_info=True)


async def stream_remote_run(
    request: RemoteRequest,
    *,
    cancel_event: asyncio.Event,
    timeout_seconds: int | None = None,
    state: RemoteRun | None = None,
) -> AsyncIterator[AgentEvent]:
    """把一轮转发给远程设备，产出本机形态的执行事件。

    取消与超时都在这里兜住：用户点取消 → 关掉连接并通知远端；超时 → 同样收工，
    并产出 ``error`` 事件（铁律 10：长任务必须可取消、可超时）。
    """
    url = f"{request.endpoint.rstrip('/')}/api/devices/runs"
    headers = {"Authorization": f"Bearer {request.token}"}
    body = {
        "agent_type_id": request.agent_type_id,
        "prompt": request.prompt,
        "model": request.model,
        "title": request.title,
        "workspace_dir": request.workspace_dir,
        "conversation_id": request.conversation_id,
        "agent_profile_id": request.agent_profile_id,
    }
    deadline = (
        None if not timeout_seconds or timeout_seconds <= 0
        else asyncio.get_event_loop().time() + timeout_seconds
    )
    yield run_started("")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(CONNECT_TIMEOUT, read=None)) as client:
            async with client.stream(
                "POST", url, json=body, headers=headers
            ) as response:
                if response.status_code >= 400:
                    detail = await _error_detail(response)
                    yield error(f"远程设备拒绝了这一轮：{detail}")
                    yield run_finished("error")
                    return
                if state is not None:
                    state.conversation_id = response.headers.get("x-coda-conversation") or None
                    state.run_id = response.headers.get("x-coda-run") or None
                async for line in response.aiter_lines():
                    if cancel_event.is_set():
                        break
                    if deadline is not None and asyncio.get_event_loop().time() > deadline:
                        yield error(f"远程执行超过 {timeout_seconds} 秒上限，已终止")
                        yield run_finished("error")
                        return
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw:
                        continue
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        # 远端发来的不是 JSON：跳过这一行，不让整条流断掉。
                        continue
                    if not isinstance(data, dict):
                        continue
                    kind = data.get("type")
                    if isinstance(kind, str) and kind in _IGNORED_TYPES:
                        continue
                    event = _event_from_dict(data)
                    if event is not None:
                        yield event
    except asyncio.CancelledError:
        raise
    except httpx.HTTPError as exc:
        yield error(f"连不上远程设备：{exc}")
        yield run_finished("error")
        return
    except Exception as exc:  # noqa: BLE001 - 转发失败必须显式产出 error 事件
        yield error(f"转发到远程设备失败：{exc}")
        yield run_finished("error")
        return
    if cancel_event.is_set():
        if state is not None and state.run_id:
            await _cancel_remote(request, state.run_id)
        yield run_finished("cancelled")
        return
    yield run_finished("ok")


async def _error_detail(response: httpx.Response) -> str:
    """把远端的错误响应读成人能看懂的一句话。"""
    try:
        text = await response.aread()
        text = text.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - 读不到正文就用状态码兜底
        return f"HTTP {response.status_code}"
    try:
        payload = json.loads(text)
    except ValueError:
        return text[:200] or f"HTTP {response.status_code}"
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail:
            return detail
    return f"HTTP {response.status_code}"
