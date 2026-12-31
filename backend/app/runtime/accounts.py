"""共享登录态的内核按账号占用，同一账号可并行，不允许运行中换号。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from ..agents import AgentDefinition


class AccountError(RuntimeError):
    """当前运行无法使用指定登录态。"""


class AccountBusyError(AccountError):
    """当前内核正在使用或切换其他账号（占用冲突）。"""


@dataclass(slots=True)
class _Use:
    account_id: str | None
    count: int = 0
    switching: bool = False


_active: dict[str, _Use] = {}


@asynccontextmanager
async def use_account(
    definition: AgentDefinition, account_id: str | None, *, manual: bool = False
) -> AsyncIterator[None]:
    """单事件循环内先登记再切换。冲突立即返回，避免运行排队占用协作预算。"""
    key = definition.id
    state = _active.get(key)
    if state is not None:
        if manual or state.switching or state.account_id != account_id:
            raise AccountBusyError("该内核正在切换或使用其他账号，请等运行结束后重试")
    else:
        state = _Use(account_id)
        _active[key] = state
    state.count += 1
    try:
        if state.count == 1 and account_id:
            state.switching = True
            # 取消等待不能中断线程中的文件写入，等写入结束再释放占用。
            task = asyncio.create_task(asyncio.to_thread(definition.activate_account, account_id))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.gather(task, return_exceptions=True)
                raise
            except KeyError as exc:
                if manual:
                    raise
                raise AccountError("指定的内核账号已不存在，请重新选择账号") from exc
            except (RuntimeError, OSError) as exc:
                raise AccountError("切换内核账号失败，请检查登录状态") from exc
            finally:
                state.switching = False
        yield
    finally:
        state.count -= 1
        if not state.count:
            _active.pop(key, None)
