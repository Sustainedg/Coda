"""扫码登录会话：进程内存 + TTL 的临时登记表。

扫码会话的生命周期只有几十秒到几分钟，不值得落库 —— 服务重启后未完成的扫码作废，
用户重新点一次即可。这里只做「存取 + 过期 + 并发上限 + 归属校验」四件事，
不理解也不解释 ``state`` 里的平台私有内容（那是适配器的知识）。

本模块是框架层：不得出现任何平台 id 字面量（分层守卫会查）。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .service import ImError

#: 会话默认有效期（秒）：扫码 + 手机确认通常一分钟内完成，给足余量。
DEFAULT_TTL = 600.0
#: 每个用户同时进行的扫码会话上限：``start`` 会真实打一次上游接口，
#: 没上限的话刷接口可以无限拉二维码（也容易触发上游风控）。
MAX_PER_USER = 3


@dataclass(slots=True)
class QrSession:
    id: str
    user_id: str
    platform: str
    agent_profile_id: str
    options: dict[str, bool]
    state: dict[str, Any]
    interval: float
    created_at: float
    expires_in: float = DEFAULT_TTL


@dataclass(slots=True)
class QrStore:
    """内存里的扫码会话表；按 ``QrSession`` 存取，过期即删。"""

    sessions: dict[str, QrSession] = field(default_factory=dict)

    def _gc(self) -> None:
        now = time.time()
        for key in [
            key
            for key, item in self.sessions.items()
            if now - item.created_at > item.expires_in
        ]:
            self.sessions.pop(key, None)

    def count_for(self, user_id: str) -> int:
        self._gc()
        return sum(1 for item in self.sessions.values() if item.user_id == user_id)

    def create(
        self,
        *,
        user_id: str,
        platform: str,
        agent_profile_id: str,
        options: dict[str, bool],
        state: dict[str, Any],
        interval: float,
        expires_in: float,
    ) -> QrSession:
        if self.count_for(user_id) >= MAX_PER_USER:
            raise ImError("请先完成或等待已有的二维码过期", status_code=429)
        session = QrSession(
            id=f"qrs_{uuid.uuid4().hex}",
            user_id=user_id,
            platform=platform,
            agent_profile_id=agent_profile_id,
            options=dict(options),
            state=dict(state),
            interval=float(interval),
            created_at=time.time(),
            expires_in=float(expires_in),
        )
        self.sessions[session.id] = session
        return session

    def get(self, session_id: str, user_id: str) -> QrSession:
        """取一个属于当前用户的会话；不存在 / 已过期 / 不是本人的分别报 404 / 403。"""
        self._gc()
        session = self.sessions.get(session_id)
        if session is None:
            raise ImError("二维码已过期，请重新生成", status_code=404)
        if session.user_id != user_id:
            raise ImError("这个扫码会话不属于当前用户", status_code=403)
        return session

    def pop(self, session_id: str) -> QrSession | None:
        return self.sessions.pop(session_id, None)


__all__ = ["DEFAULT_TTL", "MAX_PER_USER", "QrSession", "QrStore"]
