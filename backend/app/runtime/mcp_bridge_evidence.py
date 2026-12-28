"""本机桥接执行端事实记录（R9：按设备 / 可执行文件 / 启动模式核实能力）。

设计边界：

* 框架**不主动探测**：预览与普通运行只读这里已有的验证记录；没有记录就是
  ``unknown``（保守，四项事实全 False、版本与启动模式为空）。
* 记录只在执行端真正做过验证时写入（例如本机桥接联测脚本 / 后续检测流程）。
* 失效条件：设备不同、内核类型不同、可执行文件指纹变化、操作系统变化、
  启动模式缺失或不匹配。进程重启后记录清空，回到保守 unknown。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import time
from dataclasses import dataclass

from ..agents.base import AgentDefinition, McpBridgeContext
from .mcp_execution import McpScope


@dataclass(frozen=True, slots=True)
class BridgeEvidence:
    """一份某设备 / 内核的桥接能力验证记录。"""

    device_id: str
    type_id: str
    executable_fingerprint: str
    os_name: str
    launch_mode: str
    cli_version: str
    isolation: bool
    env_credential_delivery: bool
    loopback_reachable: bool
    resume_refresh: bool
    recorded_at: float


#: 进程内证据表：键为 ``(device_id, type_id)``。进程重启即失效，保持保守。
_evidence: dict[tuple[str, str], BridgeEvidence] = {}


def executable_fingerprint(definition: AgentDefinition) -> str:
    """执行文件指纹：解析真实路径 + 大小 + 修改时间；无本地可执行文件用进程内标记。

    可执行文件被替换 / 升级后指纹变化，旧证据自动失效（不能沿用旧版本的能力结论）。
    """
    name = getattr(definition, "executable", None)
    if not name:
        return f"in-process:{definition.id}"
    resolved = shutil.which(str(name)) or str(name)
    try:
        stat = os.stat(resolved)
    except OSError:
        return f"missing:{definition.id}:{resolved}"
    raw = f"{os.path.realpath(resolved)}|{stat.st_size}|{stat.st_mtime_ns}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def device_key(scope: McpScope | None) -> str:
    """隔离键：本机用 ``local``，绑定远程设备时用设备 id。"""
    if scope is not None:
        device_id = getattr(scope, "device_id", None)
        if device_id:
            return str(device_id)
    return "local"


def record_bridge_evidence(
    definition: AgentDefinition,
    *,
    device_id: str = "local",
    os_name: str | None = None,
    launch_mode: str = "default",
    cli_version: str = "",
    isolation: bool = True,
    env_credential_delivery: bool = True,
    loopback_reachable: bool = True,
    resume_refresh: bool = True,
) -> BridgeEvidence:
    """登记一份验证结果（只能由真实验证入口调用；预览不得调用）。"""
    if not launch_mode:
        raise ValueError("启动模式不能为空")
    evidence = BridgeEvidence(
        device_id=device_id,
        type_id=definition.id,
        executable_fingerprint=executable_fingerprint(definition),
        os_name=os_name or os.name,
        launch_mode=str(launch_mode),
        cli_version=str(cli_version or ""),
        isolation=bool(isolation),
        env_credential_delivery=bool(env_credential_delivery),
        loopback_reachable=bool(loopback_reachable),
        resume_refresh=bool(resume_refresh),
        recorded_at=time.time(),
    )
    _evidence[(device_id, definition.id)] = evidence
    return evidence


def clear_bridge_evidence(
    *,
    device_id: str | None = None,
    type_id: str | None = None,
) -> None:
    """清空证据（测试与非本机迁移时使用）。"""
    if device_id is None and type_id is None:
        _evidence.clear()
        return
    for key in list(_evidence):
        if device_id is not None and key[0] != device_id:
            continue
        if type_id is not None and key[1] != type_id:
            continue
        _evidence.pop(key, None)


def _conservative_context() -> McpBridgeContext:
    return McpBridgeContext(os_name=os.name, capabilities=("tools",))


def resolve_bridge_context(
    definition: AgentDefinition | None,
    scope: McpScope | None = None,
    *,
    launch_mode: str | None = None,
) -> McpBridgeContext:
    """把当前设备/内核事实投影成无密上下文；没有有效证据保持 unknown。

    ``launch_mode`` 由适配器在真正执行时提供（可选）；缺省时只接受记录的
    ``default`` 模式。任何失效条件命中都退回保守上下文，绝不猜测。
    """
    if definition is None:
        return _conservative_context()
    key = (device_key(scope), definition.id)
    evidence = _evidence.get(key)
    if evidence is None:
        return _conservative_context()
    if (
        evidence.type_id != definition.id
        or evidence.os_name != os.name
        or evidence.executable_fingerprint != executable_fingerprint(definition)
        or not evidence.launch_mode
    ):
        return _conservative_context()
    wanted_mode = launch_mode or "default"
    if evidence.launch_mode != wanted_mode:
        return _conservative_context()
    return McpBridgeContext(
        os_name=evidence.os_name,
        launch_mode=evidence.launch_mode,
        cli_version=evidence.cli_version or None,
        capabilities=("tools",),
        isolation=evidence.isolation,
        env_credential_delivery=evidence.env_credential_delivery,
        loopback_reachable=evidence.loopback_reachable,
        resume_refresh=evidence.resume_refresh,
    )


__all__ = [
    "BridgeEvidence",
    "clear_bridge_evidence",
    "device_key",
    "executable_fingerprint",
    "record_bridge_evidence",
    "resolve_bridge_context",
]
