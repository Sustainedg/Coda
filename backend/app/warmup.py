"""启动预热状态（叶子模块）。

`lifespan` 写入、`/api/health` 只读。放在独立模块而不是 `main.py`，是为了守住
`api → runtime → agents` 的单向依赖：`api/system.py` 不能反向 import 组合根
`main`（`docs/架构/ai-coding-standard.md` §2.2）。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class WarmupState:
    """启动预热进度：`/api/health` 据此返回 `warmup` 字段（向后兼容，只加不改）。

    前端 / 壳可以读它显示「正在扫描技能…」；字段缺省时老消费方不受影响。
    """

    #: 预热是否已完成。初始为 False：没跑过预热（如只 import 应用、不启 lifespan）
    #: 时不能谎报「已完成」。
    done: bool = False
    current: str | None = None
    started_at: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {"done": self.done, "current": self.current, "started_at": self.started_at}


#: 进程级单例：lifespan 写入，health 接口只读。
warmup_state = WarmupState()
