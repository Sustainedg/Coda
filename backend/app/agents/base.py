"""每个智能体集成都要实现的契约。

接入一个全新的智能体（Gemini CLI、Aider…），只需在
``app/agents/builtin`` 下新增一个模块，定义 :class:`AgentDefinition` 的子类
并用 :func:`register_agent` 装饰即可，代码库其他部分无需改动。
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, AsyncIterator, ClassVar, Iterable, Literal, Protocol, Sequence

from .events import AgentEvent, EventType
from .mcp import McpMount, McpServerSpec
from .skills import SkillMount, SkillRoot, SkillSpec


#: ``内核 --version`` 输出的「版本号行」形态：最多几个前缀词之后跟 ``v1.2.3``。
#:
#: 例：``doubao 2.38.4``、``Hermes Agent v0.23.3 (2026.9.24)``、``node v22.1.0``。
#: 版本探测**必须**用它把关：内核起不来时（例如缺共享库）动态链接器会把
#: ``<可执行文件路径>: error while loading shared libraries: …`` 打到 stderr，
#: 首行碰巧是路径，直接截断当版本展示就会变成一串路径（见 ``_probe_version``）。
_VERSION_OUTPUT_RE = re.compile(r"^(?:\S+\s+){0,4}v?\d+\.\d+(?:\.\d+)*")


class FieldType(str, Enum):
    STRING = "string"
    SECRET = "secret"
    NUMBER = "number"
    BOOLEAN = "boolean"
    SELECT = "select"
    TEXTAREA = "textarea"
    KEYVALUE = "keyvalue"
    STRING_LIST = "string_list"


class Runtime(str, Enum):
    """适配器与智能体的通信方式。"""

    CLI = "cli"  # 启动子进程
    API = "api"  # 进程内直接发起 HTTP 调用（OpenAI 兼容端点）


class TraceSink(Protocol):
    """轨迹采集的**叶子协议**：适配器只看到这组方法，不依赖存储实现。

    真正的写库实现在 ``runtime.trace.TraceRecorder``；协议放在 ``agents/base.py``
    是为了让适配器（叶子层）能可选地记录请求/响应，同时不反向依赖 runtime。
    所有方法都必须**尽力而为**：采集失败不能影响正常回复与事件流。
    """

    async def request(
        self,
        payload: dict[str, Any],
        *,
        duration_ms: int | None = None,
        error: str | None = None,
        truncated: bool = False,
        immediate: bool = False,
    ) -> None: ...

    async def response(
        self,
        payload: dict[str, Any],
        *,
        duration_ms: int | None = None,
        error: str | None = None,
        truncated: bool = False,
        immediate: bool = False,
    ) -> None: ...

    async def on_event(self, event: AgentEvent) -> None: ...

    async def flush(self) -> None: ...


@dataclass(slots=True)
class McpCompatibility:
    """某个内核能不能用「传输方式 + 认证模式」这一组合。

    * ``supported``：已验证可用；
    * ``unsupported``：明确不支持（例如内核根本没有 MCP 能力）；
    * ``unknown``：还没验证过（例如尚未实测的 CLI 组合）。

    三态只描述**原生能力**：独立身份或必需项遇到 ``unknown / unsupported``
    仍拒绝新增绑定与运行；共享 / 无鉴权的 ``unknown`` 在适配器具备配置路径时
    允许按升级前行为兼容尝试并给出未验证告警（见 ``runtime/mcp_routing.py``）。
    """

    status: str
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "supported"

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason}


@dataclass(frozen=True, slots=True)
class McpBridgeContext:
    """判定「本机受管 HTTP 入口」能力时的**无密**上下文。

    只有适配器知道自己是否在某个系统 / 版本 / 启动模式下验证过：
    * 配置能否隔离；
    * 票据能否只经环境变量引用交付；
    * 内核所在网络能否到达执行端回环监听；
    * 续接会话时能否刷新端点。

    平台不读取特定内核的 options 键，也不凭 ``http + identity`` 的结果推断；
    缺少证据时适配器必须返回 ``unknown``。
    """

    os_name: str = ""
    launch_mode: str | None = None
    cli_version: str | None = None
    capabilities: tuple[str, ...] = ("tools",)
    #: 四个环境事实默认 False：没有证据一律按「无法保证」处理，适配器据此返回
    #: unknown。平台只在能自证本机事实时（见 runtime/mcp.py:_bridge_context）才置 True。
    isolation: bool = False
    env_credential_delivery: bool = False
    loopback_reachable: bool = False
    resume_refresh: bool = False


_MCP_TRANSPORT_LABELS = {
    "stdio": "stdio",
    "http": "Streamable HTTP",
    "sse": "旧 SSE",
}
_MCP_AUTH_LABELS = {
    "shared": "共享凭据",
    "none": "无鉴权",
    "identity": "独立身份",
}


def declared_mcp_compatibility(
    name: str,
    transport: str,
    auth_mode: str,
    *,
    shared_supported: tuple[str, ...] = (),
    shared_unsupported: tuple[str, ...] = (),
    identity_supported: tuple[str, ...] = (),
    shared_unsupported_reason: str | None = None,
    identity_reason: str | None = None,
) -> McpCompatibility:
    """适配器显式声明组合能力的共享助手（叶子层纯函数）。

    每个内核实际传哪些组合仍由适配器自己决定；框架层不维护内核名单。
    """
    transport_label = _MCP_TRANSPORT_LABELS.get(transport, transport)
    auth_label = _MCP_AUTH_LABELS.get(auth_mode, auth_mode)
    if auth_mode in ("shared", "none"):
        if transport in shared_supported:
            return McpCompatibility("supported")
        if transport in shared_unsupported:
            return McpCompatibility(
                "unsupported",
                shared_unsupported_reason
                or f"内核「{name}」不支持「{transport_label} + {auth_label}」组合。",
            )
        return McpCompatibility(
            "unknown",
            f"内核「{name}」尚未验证「{transport_label} + {auth_label}」组合。",
        )
    if auth_mode == "identity":
        if transport in identity_supported:
            return McpCompatibility("supported")
        return McpCompatibility(
            "unknown",
            identity_reason
            or f"内核「{name}」尚未验证「{transport_label} + 独立身份」的组合。",
        )
    return McpCompatibility(
        "unknown",
        f"内核「{name}」尚未验证「{transport_label} + {auth_label}」组合。",
    )


@dataclass(slots=True)
class ConfigField:
    """一个可由用户编辑的配置项的声明式描述。

    界面会统一按声明渲染这些字段，因此新增智能体自带表单，无需改动前端。
    """

    key: str
    label: str
    type: FieldType = FieldType.STRING
    required: bool = False
    default: Any = None
    placeholder: str | None = None
    help: str | None = None
    options: list[dict[str, str]] | None = None
    advanced: bool = False
    #: 所属分组（前端按它把字段摆到不同的设置页里）。``None`` = 常规字段，
    #: 跟其他字段一起渲染；``"env"`` = 这是一条**环境变量相关配置**（键值对，
    #: 或 API 密钥 / 网关变量名），界面把它单独放进「环境变量」那一页，
    #: 而不是混在通用设置里。
    group: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "type": self.type.value,
            "required": self.required,
            "default": self.default,
            "placeholder": self.placeholder,
            "help": self.help,
            "options": self.options,
            "advanced": self.advanced,
            "group": self.group,
        }


@dataclass(slots=True)
class Capabilities:
    streaming: bool = True
    sessions: bool = False          # 能否在服务端续接会话 / 线程
    native_system_prompt: bool = False
    tools: bool = False
    mcp: bool = False
    permission_modes: bool = False
    working_directory: bool = False
    #: 是否支持技能（声明即表示适配器实现了 discover_skills/skill_mount）
    skills: bool = False
    #: 是否可接入记录网关：声明即表示该内核**接受任意形式的 base_url 覆盖**
    #: （环境变量 / 配置文件 / 命令行参数皆可），且其协议（Anthropic Messages /
    #: OpenAI Chat / Responses）在网关的支持范围内。
    #: 它是「有没有注入缝」的唯一判据；``base_url_env`` 只是其中一种实现方式，
    #: 不再是启用条件。只影响记录网关的启用判定，不改变调用代码。
    recording_gateway: bool = False

    def to_dict(self) -> dict[str, bool]:
        return {
            "streaming": self.streaming,
            "sessions": self.sessions,
            "native_system_prompt": self.native_system_prompt,
            "tools": self.tools,
            "mcp": self.mcp,
            "permission_modes": self.permission_modes,
            "working_directory": self.working_directory,
            "skills": self.skills,
            "recording_gateway": self.recording_gateway,
        }


@dataclass(slots=True)
class Availability:
    installed: bool
    version: str | None = None
    detail: str | None = None
    #: 这个结论是什么时候检测出来的。适配器现探时留空；框架层从缓存表读出时带上时间戳，
    #: 界面据此提示「检测于 …」（见 ``runtime/availability.py``）。
    checked_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "installed": self.installed,
            "version": self.version,
            "detail": self.detail,
            "checked_at": self.checked_at.isoformat() if self.checked_at else None,
        }


@dataclass(slots=True)
class RuntimeAccount:
    """账号型内核的一份已保存登录（平台侧的「账号槽位」）。

    内核自己通常只维护「当前这一个」登录态；平台把每次登录的凭据原样存成槽位后，
    就能在多个账号之间切换。``id`` 只在本运行时内唯一，前端用它调切换 / 删除接口。
    """

    id: str
    #: 展示名（昵称 / 邮箱 + 企业），界面上直接显示
    label: str
    #: 补充说明（企业、保存时间等），可空
    detail: str | None = None
    #: 是否是当前正在使用的账号
    active: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "detail": self.detail, "active": self.active}


@dataclass(slots=True)
class AuthStatus:
    """账号型内核的登录状态（扫码 / OAuth 这类没有 API Key 的内核）。

    有些内核靠「本机登录态」工作（豆包 CLI、CodeBuddy 官方链路…），平台没有可注入的
    密钥。适配器用 :meth:`AgentDefinition.auth_status` 现探一次，内核详情页据此显示
    「已登录 / 未登录」并给出登录入口。
    """

    #: 是否真的需要登录（``False`` 时 ``logged_in`` 没有意义）
    required: bool = True
    #: ``True`` / ``False``；``None`` 表示探测失败，原因写在 ``detail``
    logged_in: bool | None = None
    detail: str | None = None
    #: 可选的账号标识（邮箱 / 昵称），没有就不展示
    account: str | None = None
    #: 已保存的账号槽位；``None`` 表示该内核不支持多账号
    accounts: list[RuntimeAccount] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "required": self.required,
            "logged_in": self.logged_in,
            "detail": self.detail,
            "account": self.account,
            "accounts": None if self.accounts is None else [a.to_dict() for a in self.accounts],
        }


@dataclass(slots=True)
class AccountFailure:
    """适配器识别出的账号级失败分类（quota = 额度/限流，auth = 登录态失效）。"""

    kind: Literal["quota", "auth"]
    reason: str
    retry_after_seconds: int | None = None


@dataclass(slots=True)
class AccountMount:
    """一次运行所需的账号隔离环境描述。"""

    env: dict[str, str] = field(default_factory=dict)
    #: 物化时源槽位凭据的 SHA-256 摘要，供 capture() 做 CAS 防覆盖校验
    base_sha256: str | None = None
    #: 面向用户的非敏感提示（绝不得包含凭据明文）
    notes: list[str] = field(default_factory=list)


class AccountProvider(Protocol):
    """内核级账号槽位隔离物化、CAS 回写与报错分类契约（无状态叶子接口）。"""

    def list_accounts(self) -> list[RuntimeAccount]: ...

    def materialize(
        self, account_id: str, *, run_dir: Path, home_dir: Path | None
    ) -> AccountMount: ...

    def capture(
        self,
        account_id: str,
        *,
        run_dir: Path,
        home_dir: Path | None,
        base_sha256: str | None,
    ) -> None: ...

    def classify_failure(
        self, text: str, *, status_code: int | None = None
    ) -> AccountFailure | None: ...


@dataclass(slots=True)
class RuntimeProvisioner:
    """声明「平台如何安装 / 更新 / 卸载这个内核的运行时」。

    这里只描述**命令**，不描述策略：框架负责在受控子进程里执行、逐行流式回显、
    总超时与脱敏。「用哪个包管理器、装到哪儿、包名叫什么」是**适配器**的知识
    （与技能目录同理），框架不认识任何具体内核。

    未声明（``None``）表示该运行时不由平台管理：进程内 API 内核无需安装，
    ``custom-cli`` 这类由用户自备可执行文件的适配器也不该被平台改环境。
    """

    #: 包管理器标识（npm / pipx / brew / 手动…），仅用于界面展示
    manager: str
    #: 包名，用于界面展示与「检查更新」的默认命令
    package: str | None = None
    #: 安装 / 更新 / 卸载 / 查询最新版本的完整命令；空列表表示该项不支持
    install_argv: list[str] = field(default_factory=list)
    update_argv: list[str] = field(default_factory=list)
    uninstall_argv: list[str] = field(default_factory=list)
    latest_argv: list[str] = field(default_factory=list)
    #: 解析「查询最新版本」输出的正则（最后一个非空捕获组即版本号）。
    #:
    #: 留空时沿用「最后一行非空输出就是版本号」——那是 ``npm view <pkg> version``
    #: 这类只打印裸版本号的命令的形态。输出人类可读报告的内核（如 hermes 的
    #: ``update --check``，末尾还有一句安装提示）**必须**声明它，否则提示语会被
    #: 当成版本号显示在「可更新到 …」里。
    latest_regex: str | None = None
    #: 账号型内核的登录命令（例如 ``doubao login --qr=png``）。它不改变安装状态，
    #: 只把登录态写进内核自己的配置目录；登录命令输出 ``QR_IMAGE=<图片路径>`` 时，
    #: 框架会把图片读出来转成 data URL 推给界面（见 ``runtime/provisioning.py``）。
    login_argv: list[str] = field(default_factory=list)
    #: 执行上面各动作命令**之前**先跑的「清扫」命令，用来清掉上一次被中断的动作留下的
    #: 残留（例如 npm 的 rename 中转目录）。空列表表示无需清扫；框架照常执行、逐行回显，
    #: 但它失败**不**中断动作 —— 动作的成败只由动作自己的退出码决定。
    prepare_argv: list[str] = field(default_factory=list)
    homepage: str | None = None
    #: 适配器想提醒用户的事项（例如「本机当前不是用该包管理器装的」）
    note: str | None = None

    def argv_for(self, action: str) -> list[str]:
        return {
            "install": self.install_argv,
            "update": self.update_argv,
            "uninstall": self.uninstall_argv,
            "login": self.login_argv,
        }.get(action, [])

    def supports(self, action: str) -> bool:
        return bool(self.argv_for(action))

    def to_dict(self) -> dict[str, Any]:
        return {
            "manager": self.manager,
            "package": self.package,
            "homepage": self.homepage,
            "note": self.note,
            "commands": {
                "install": list(self.install_argv),
                "update": list(self.update_argv),
                "uninstall": list(self.uninstall_argv),
                "latest": list(self.latest_argv),
                "login": list(self.login_argv),
            },
        }


@dataclass(slots=True)
class Invocation:
    """一次运行所需的完整启动描述（子进程或 HTTP 目标）。"""

    argv: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    stdin: str | None = None
    #: 为 True 时运行器保持 stdin 打开：适配器可以在解析过程中用 ``AgentRun.send()``
    #: 把后续请求写回内核（双向 JSON-RPC 协议，例如 Codex app-server）。
    #: 为 False 时照旧写完 ``stdin`` 立刻关闭，让内核看到 EOF。
    stdin_hold: bool = False
    #: 运行器在启动前必须写入的文件（相对路径 -> 内容）。argv / env 里可用
    #: ``{{RUN_DIR}}`` 引用这份文件的落盘目录（运行层启动前替换成真实路径）。
    files: dict[str, str] = field(default_factory=dict)
    #: 适配器期望事件载荷出现在哪条流上
    stream: str = "stdout"


@dataclass(slots=True)
class AgentContext:
    """从数据库解析出的、适配器构建一次运行所需的全部上下文。"""

    agent_id: str
    agent_name: str
    #: 智能体上合并后的 options
    options: dict[str, Any] = field(default_factory=dict)
    gateway_url: str | None = None
    api_key: str | None = None
    #: 内核级网络设置（框架按内核 id 解析，见 ``runtime/kernel_network.py``）：
    #: ``inherit``（跟随全局）/ ``proxy``（走代理）/ ``direct``（直连）。
    #: 适配器只在需要自己创建 HTTP 客户端时读取它；CLI 子进程的环境变量由运行层统一处理。
    network_mode: str = "inherit"
    #: ``proxy`` 模式下实际生效的代理地址；其余模式为 None。
    network_proxy: str | None = None
    #: ``True`` = 网关地址指向记录网关，但平台**不注入密钥**：内核要用自己的登录态
    #: （官方 OAuth）直通。适配器据此决定「不写密钥、但仍把 base_url 指向代理」。
    gateway_passthrough: bool = False
    #: 智能体自己的凭据（解密后的「环境变量名 → 明文」）；由框架合并进子进程环境变量，
    #: 值不得出现在提示词、日志、事件与接口响应里（见 app.credentials）
    credentials: dict[str, str] = field(default_factory=dict)
    #: 所选网关声明的鉴权方式（bearer / x-api-key / query / none）；官方默认时为 None
    auth_style: str | None = None
    model: str | None = None
    #: 平台解析出的「原生压缩」参数（上下文上限 / 触发阈值，tokens）。适配器据此生成
    #: 内核自己的压缩配置（Claude Code 的环境变量 / Codex 的 ``-c`` 覆盖）；为空 = 不干预，
    #: 内核用自己的默认。与平台侧压缩共用同一个阈值，避免「面板说没超、内核却提前压」。
    context_limit_tokens: int | None = None
    context_trigger_tokens: int | None = None
    #: 人格（智能体的系统提示词，已由框架解析成最终文本）
    system_prompt: str | None = None
    #: 工作目录
    workspace_dir: str | None = None
    #: 多轮会话支持
    session_id: str | None = None
    #: 本轮准备前对话持久化的主场会话 ID（仅对话主场运行填写）。用于区分
    #: 「本轮主动要求新会话（重生成 / 重置）」与「隔离目录新建导致旧会话物理失效」；
    #: 一次性召唤与协作运行保持 None，避免失效判断外溢。
    persisted_session_id: str | None = None
    #: 本轮是否因隔离目录重建而**明确失效**了原来持久化的会话 ID（R4c）。
    #: 只有隔离层真正清掉一个非空会话时才置 True，不能从 session_id 为空反推
    #: （一次性召唤等场景为空但不得影响主场会话）。
    session_invalidated: bool = False
    #: 对话记录；注入给无法在服务端续接会话的智能体
    history: list[dict[str, str]] = field(default_factory=list)
    prompt: str = ""
    #: 智能体分配到的技能（框架按内核类型过滤后注入）
    skills: list[SkillSpec] = field(default_factory=list)
    #: 适配器渲染的技能索引块（由技能物化阶段写入，**尚未**并入 system_prompt；
    #: 运行层在拿到最终知识库提示后统一组合，避免任一阶段重新赋值把索引覆盖掉）。
    skill_index_prompt: str | None = None
    #: 智能体分配到的 MCP 服务器（框架解密后注入；值不得写进提示词、日志或事件）
    mcp_servers: list[McpServerSpec] = field(default_factory=list)
    #: 框架物化好的内核隔离配置目录（技能与 MCP 共用同一个「家」）；
    #: 适配器据此设置内核的配置目录环境变量。
    home_dir: str | None = None
    #: 本轮是否挂了平台内部的任务进度卡 MCP server（由运行层在物化前设置）。
    #: 适配器据此只预允许这一个工具，避免非任务卡轮次也写权限配置。
    task_card_mcp: bool = False
    #: 本轮受管桥接单次操作上限（秒）；协作步使用自己的预算，普通对话默认不传，
    #: 由运行层按全局对话时限或桥接操作上限取较小值。
    mcp_bridge_timeout_seconds: float | None = None
    #: 辅助运行（平台内部发起的一次性调用）：跳过技能索引、MCP 连接与工具，避免无谓的启动与 token。
    auxiliary: bool = False
    #: 可选的轨迹采集器（``None`` = 本轮没开调试，适配器零开销、零写库）。
    #: 协议见 :class:`TraceSink`，实现见 ``runtime.trace.TraceRecorder``。
    trace: TraceSink | None = None
    #: 使用共享登录态的官方链路由执行层统一保护，空槽位表示沿用当前账号。
    use_kernel_login: bool = False
    account_id: str | None = None
    #: 账号池物化出的环境变量覆盖（runner 最后合并，覆盖宿主机 HOME / 配置目录等）
    credential_env: dict[str, str] = field(default_factory=dict)
    #: 本轮从内核账号池选中的成员 id（非池模式为 None）
    credential_member_id: str | None = None
    #: 本轮选中的适配器槽位 id（对应 RuntimeAccount.id，供 runner 调 materialize/capture）
    credential_slot_ref: str | None = None
    #: 本轮物化时的源槽位摘要（仅摘要非凭据）
    credential_base_sha256: str | None = None

    def option(self, key: str, default: Any = None) -> Any:
        value = self.options.get(key, default)
        return default if value in (None, "") else value


class AgentDefinition(ABC):
    """单个智能体集成的静态描述与运行行为。"""

    id: ClassVar[str]
    name: ClassVar[str]
    #: 该适配器取代过的旧 id（已下线 / 改名的内核）。启动时框架据此把存量智能体迁到本适配器；
    #: 只影响迁移、不参与运行。这是**声明**：框架层不再硬编码任何具体内核 id。
    legacy_ids: ClassVar[tuple[str, ...]] = ()
    description: ClassVar[str] = ""
    vendor: ClassVar[str] = ""
    runtime: ClassVar[Runtime] = Runtime.CLI
    capabilities: ClassVar[Capabilities] = Capabilities()
    config_fields: ClassVar[Sequence[ConfigField]] = ()
    #: 按「自带网关 / 自带密钥」约定使用的环境变量名
    api_key_env: ClassVar[str | None] = None
    base_url_env: ClassVar[str | None] = None
    default_gateway: ClassVar[str | None] = None
    default_model: ClassVar[str | None] = None
    #: 官方链路的协议与鉴权方式（决定「获取模型」怎么请求，以及播种官方网关的默认值）
    protocol: ClassVar[str] = "openai"
    #: 该适配器**原始 usage** 的协议（见 ``app.agents.metering``）。
    #: ``None`` = 未知 / 待真实样本确认，归一化层会走字段兜底或按 pending 阻塞。
    #: 注意它和上面的 ``protocol`` 不是一回事：``protocol`` 是“怎么请求模型”，
    #: ``usage_protocol`` 是“模型返回的 token 小票怎么写”。
    usage_protocol: ClassVar[str | None] = None
    default_auth_style: ClassVar[str] = "bearer"
    #: 官方链路可选的模型清单（播种官方网关时作为默认白名单；用户可再改）
    default_models: ClassVar[list[str]] = []
    docs_url: ClassVar[str | None] = None
    #: 该内核的官方 Logo（前端静态资源路径，如 ``/icons/kernels/claude.webp``）；
    #: ``None`` 表示界面退回只用文字名。它只是「一张图」，不参与任何运行行为。
    logo: ClassVar[str | None] = None
    #: Logo 的渲染方式：
    #: * ``mask`` —— 单色 SVG 当遮罩，染成当前文字色（深浅外观自适应，旧内核默认）；
    #: * ``image`` —— 真彩色位图（PNG / WebP）或彩色 SVG，按原色显示。
    logo_style: ClassVar[str] = "mask"
    #: 必须存在于 PATH 中的可执行文件（仅 CLI 适配器）
    executable: ClassVar[str | None] = None
    #: 该内核的运行时如何安装 / 更新 / 卸载；``None`` 表示不由平台管理
    provisioner: ClassVar[RuntimeProvisioner | None] = None
    #: 首次启动播种时是否允许为该适配器创建实例
    #: （需要用户先填写配置才能工作的模板设为 False）
    auto_provision: ClassVar[bool] = True
    #: 是否出现在「新建智能体」的内核下拉里。
    #: ``False`` 只影响新建选择：存量智能体仍可正常编辑、运行，
    #: 内核管理与运行时页也照旧展示（它们是「逃生舱」型模板，不再作为推荐入口）。
    selectable: ClassVar[bool] = True
    #: 是否是用户在内核管理页自己添加的内核（不是仓库里的适配器模块）。
    #: 界面据此显示「删除内核」；框架不依据它做运行行为分支。
    custom: ClassVar[bool] = False
    #: 该内核自带的网关 id：创建智能体时若没选网关，框架自动绑定它。
    #: 只有「地址 + 密钥一起配置」的自定义内核需要（内置内核保持 None）。
    preferred_gateway_id: ClassVar[str | None] = None

    # -- 元数据与自省 --------------------------------------------------------

    def descriptor(self, availability: Availability | None = None) -> dict[str, Any]:
        """适配器的静态自省 + 本机真实可用性。

        ``availability`` 由框架层注入：框架把检测结果缓存在 ``runtime_status`` 表里并定时刷新，
        请求路径只读缓存。不传则现探一次 —— 那是同步阻塞的子进程调用，只允许出现在
        启动播种与测试里，**请求路径禁止**走到这一步（否则会冻住整个事件循环）。
        """
        availability = availability or self.availability()
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "vendor": self.vendor,
            "runtime": self.runtime.value,
            "capabilities": self.capabilities.to_dict(),
            "config_fields": [f.to_dict() for f in self.config_fields],
            "api_key_env": self.api_key_env,
            "base_url_env": self.base_url_env,
            "default_gateway": self.default_gateway,
            "default_model": self.default_model,
            "protocol": self.protocol,
            "default_auth_style": self.default_auth_style,
            "default_models": list(self.default_models),
            #: 是否实现了 `discover_models()`（前端据此决定要不要显示「获取模型」按钮）。
            "supports_model_discovery": self.supports_model_discovery(),
            "docs_url": self.docs_url,
            "logo": self.logo,
            "logo_style": self.logo_style,
            "executable": self.executable,
            "selectable": self.selectable,
            #: 用户自建内核（内核管理页可删）；内置适配器恒为 False。
            "custom": self.custom,
            #: 新建智能体时默认绑定的网关（自定义内核把「地址 + 密钥」绑在一起）。
            "preferred_gateway_id": self.preferred_gateway_id,
            #: 是否支持「登录多个账号、按智能体指定用哪个」（多账号槽位）。
            #: 为 True 时智能体设定页会在「官方默认」链路下多出一个账号下拉框。
            "supports_accounts": self.supports_accounts(),
            "availability": availability.to_dict(),
            "provisioning": self.provisioning(availability),
        }

    def provisioning(self, availability: Availability | None = None) -> dict[str, Any]:
        """本机真实的安装状态 + 适配器声明的维护方式，供「运行时」页展示。

        ``availability`` 同 :meth:`descriptor`：由框架层注入缓存值，不传则现探一次。
        """
        availability = availability or self.availability()
        data: dict[str, Any] = {
            "supported": self.provisioner is not None,
            "manager": None,
            "package": None,
            "homepage": None,
            "note": None,
            "commands": None,
            "installed": availability.installed,
            "version": availability.version,
            "path": availability.detail if availability.installed else None,
            #: 这份安装状态是什么时候检测的（界面提示「检测于 …」）。
            "checked_at": availability.checked_at.isoformat() if availability.checked_at else None,
        }
        if self.provisioner is not None:
            data.update(self.provisioner.to_dict())
        # 备注可能是「条件提醒」（例如 Node 版本要求）：适配器可以覆盖
        # `provisioning_note()`，在环境达标时返回 None，别在界面上常驻一条没用的警告。
        data["note"] = self.provisioning_note()
        return data

    def provisioning_note(self) -> str | None:
        """「内核管理」里展示的提醒；默认取 ``provisioner.note``。

        前提条件型的提醒（如「需要 Node.js ≥ 24.9」）应该覆盖本方法，
        在检测到环境已达标时返回 ``None``。实现只允许做轻量、带缓存的判断，
        **不要**在这里跑内核本身（请求路径不能等子进程）。
        """
        return self.provisioner.note if self.provisioner is not None else None

    def auth_status(self) -> AuthStatus | None:
        """账号型内核的登录状态；``None`` 表示该内核不需要登录（默认）。

        实现必须是**尽力而为**的：起子进程探测、超时、解析失败都不能抛异常，
        失败时返回 ``logged_in=None`` 并把原因写进 ``detail``。
        框架既用它渲染内核详情，也在一次「登录」动作结束后重新取结论。
        """
        return None

    def supports_auth(self) -> bool:
        """是否实现了登录态探测（即覆盖了 :meth:`auth_status`）。

        框架据此决定「内核管理」卡片要不要显示登录状态：实现了探测的内核即便
        没有可代跑的登录命令（例如只有交互式 TUI 才能登录的内核），也值得把
        「已登录 / 未登录 / 无法判断」摆给管理员看，而不是藏起来。
        """
        return type(self).auth_status is not AgentDefinition.auth_status

    def activate_account(self, account_id: str) -> None:
        """切换到某个已保存的账号（多账号内核才需要覆盖）。

        同步执行、可能做文件 / 子进程操作，调用方会放进线程池。未知 ``account_id``
        抛 ``KeyError``；切换失败抛 ``RuntimeError``（消息直接回给界面）。
        """
        raise KeyError(account_id)

    def remove_account(self, account_id: str) -> None:
        """删除一个已保存的账号。未知 ``account_id`` 抛 ``KeyError``。"""
        raise KeyError(account_id)

    def supports_accounts(self) -> bool:
        """是否支持多账号切换（覆盖了 :meth:`activate_account` 即为支持）。"""
        return type(self).activate_account is not AgentDefinition.activate_account

    def account_provider(self) -> AccountProvider | None:
        """返回本内核的账号池隔离挂载实现；None 表示不支持账号池轮询。"""
        return None

    def supports_account_pool(self) -> bool:
        return self.account_provider() is not None

    def availability(self) -> Availability:
        if not self.executable:
            return Availability(True, detail="进程内运行，无需本地可执行文件")
        path = shutil.which(self.executable)
        if not path:
            #: 用户安装脚本（curl | bash 等）常把可执行文件放到 ~/.local/bin，
            #: 服务进程的 PATH 可能不含该目录，这里兜底查一次。
            local_bin = os.path.join(os.environ.get("HOME", ""), ".local", "bin")
            candidate = os.path.join(local_bin, self.executable)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                path = candidate
        if not path:
            return Availability(False, detail=f"未在 PATH 中找到 `{self.executable}`")
        return Availability(True, version=self._probe_version(path), detail=path)

    def _probe_version(self, path: str) -> str | None:
        """跑一次 ``--version`` 取版本号；输出不像版本号时返回 ``None``。

        「不像版本号」不只是脏数据：内核因缺运行库 / 权限问题起不来时，
        子进程会在 stderr 打出 ``<路径>: error while loading shared libraries: …``。
        这种首行如果被当成版本截断展示，界面上就会出现「当前版本 = 一串路径」。
        宁可显示「—」，也不要展示一个假的版本号。
        """
        try:
            out = subprocess.run(
                [path, "--version"], capture_output=True, text=True, timeout=8, check=False
            )
            first = (out.stdout or out.stderr).strip().splitlines()[0].strip()[:80]
            return first if _VERSION_OUTPUT_RE.match(first) else None
        except Exception:  # noqa: BLE001 - 可用性探测绝不能向调用方抛异常
            return None

    def system_defaults(self) -> dict[str, Any]:
        """本机真实配置里的默认值（网关地址 / 模型 / 凭据 / 选项）。

        适配器可以覆盖此钩子，从 CLI 自身的系统级配置（例如 Claude Code 的
        ``~/.claude/settings.json``）读取真实默认值。框架在「新建智能体」或
        「字段仍是内置默认值」时用它兜底，从而让界面展示与一次真实运行都对齐
        本机的真实配置。适配器只允许依赖标准库，因此在这里读文件是安全的。
        默认返回空字典。
        """
        return {}

    def supports_model_discovery(self) -> bool:
        """是否实现了向内核查询模型清单的钩子。

        前端用描述符里的 ``supports_model_discovery`` 决定要不要显示「获取模型」；
        返回 ``False`` 时不展示按钮，用户只能手填模型名。
        """
        return type(self).discover_models is not AgentDefinition.discover_models

    def discover_models(self) -> list[str] | None:
        """向内核询问当前账号可用的模型清单。

        默认 ``None`` = 该内核不支持自动发现。实现方可能会起子进程或联网，
        因此**只允许**由用户显式触发的「获取模型」调用，禁止塞进列表 / 详情这类
        普通请求路径；调用方必须放到线程里执行，别阻塞事件循环。
        """
        return None

    def resolve_gateway(self, gateway_url: str | None) -> str | None:
        """把等于内置默认值的网关视为「未自定义」，回落到本机真实配置。"""
        if gateway_url and gateway_url != self.default_gateway:
            return gateway_url
        return self.system_defaults().get("gateway_url") or gateway_url

    def resolve_model(self, model: str | None) -> str | None:
        """把等于内置默认值的模型视为「未自定义」，回落到本机真实配置。"""
        if model and model != self.default_model:
            return model
        return self.system_defaults().get("model") or model

    def usage_protocol_for(self, ctx: AgentContext) -> str | None:
        """本次运行的**原始 usage 协议**（见 ``app.agents.metering``）。

        默认取类级声明；需要按用户配置 / 请求形态动态选择的适配器
        （Custom CLI、Harness）覆盖它。返回 ``None`` = 未知，由归一化层兜底/阻塞。
        """
        return self.usage_protocol

    def fields_by_key(self) -> dict[str, ConfigField]:
        return {f.key: f for f in self.config_fields}

    def coerce_options(self, raw: dict[str, Any]) -> dict[str, Any]:
        """按 config_fields 校验并规整用户提交的 options。"""
        coerced: dict[str, Any] = {}
        for field_ in self.config_fields:
            if field_.key in raw:
                value = raw[field_.key]
                if field_.type is FieldType.NUMBER and value is not None:
                    value = float(value) if isinstance(value, str) and "." in value else int(value)
                elif field_.type is FieldType.BOOLEAN:
                    value = bool(value)
            else:
                value = field_.default
            if value not in (None, "", [], {}):
                coerced[field_.key] = value
        for key, value in (raw or {}).items():  # 保留未知键，保持前向兼容
            coerced.setdefault(key, value)
        return coerced

    def effective_env(self, ctx: AgentContext) -> dict[str, str]:
        """按「自带网关 / 自带 API 密钥」约定生成环境变量，并叠加用户自定义项。"""
        env: dict[str, str] = {}
        if self.base_url_env and ctx.gateway_url:
            env[self.base_url_env] = ctx.gateway_url
        if self.api_key_env and ctx.api_key:
            env[self.api_key_env] = ctx.api_key
        for key, value in (ctx.option("env") or {}).items():
            env[str(key)] = str(value)
        return env

    # -- 运行时 --------------------------------------------------------------

    @abstractmethod
    def build_invocation(self, ctx: AgentContext) -> Invocation:
        """把一次运行请求解析成具体的启动描述。"""

    @abstractmethod
    def parse_line(self, line: str, run: "AgentRun") -> Iterable[AgentEvent]:
        """把一行原始输出翻译成零个或多个规范化事件。

        解析状态统一放在 ``run.state`` 这个字典里，因此适配器本身保持无状态。
        """

    def create_run(self, ctx: AgentContext) -> "AgentRun":
        return AgentRun(self, ctx)

    async def stream(self, ctx: AgentContext) -> AsyncIterator[AgentEvent]:
        """``Runtime.API`` 型适配器使用的进程内执行入口。"""
        raise NotImplementedError(f"{self.id} 未实现进程内流式接口")
        yield  # pragma: no cover - 使其成为异步生成器

    async def probe(self, ctx: AgentContext) -> tuple[bool, str]:
        """给「连通性测试」按钮用的轻量探测：检查运行环境、凭据与连通性。"""
        if self.runtime is Runtime.CLI:
            # 探测要起一次子进程（`内核 --version`），丢到线程里跑，别占用事件循环。
            availability = await asyncio.to_thread(self.availability)
            if not availability.installed:
                return False, availability.detail or "缺少可执行文件"
            if not ctx.api_key and not self.api_key_env:
                return True, "CLI 已就绪（该适配器无需 API 密钥）"
            if not ctx.api_key:
                return True, "CLI 已就绪（使用环境中的默认凭据）"
            return True, f"配置校验通过（{availability.version or '本地 CLI'}）"
        return await self.probe_api(ctx)

    async def probe_api(self, ctx: AgentContext) -> tuple[bool, str]:
        return True, "该适配器未提供探测实现"

    # -- 技能 ----------------------------------------------------------------

    def skill_roots(self) -> list[SkillRoot]:
        """本内核的技能根（「技能放在哪」的权威声明）。

        适配器只声明**路径与来源**，框架据此统一扫描（编目）。导入 / 市场安装 / 跨内核
        复制都写进平台托管的用户技能库（按用户隔离），**不再**写这些内核全局目录；
        :attr:`SkillRoot.installable` 仍标记本机可写根，用于升级前老市场技能的卸载护栏。
        默认没有技能根；有技能目录的内核（Claude Code、Codex）覆盖此钩子。实现必须是
        尽力而为的：目录不存在、权限不足都不允许抛错，返回空列表即可。
        """
        return []

    def discover_skills(self) -> list[SkillSpec]:
        """交给平台统一编目的技能（只读扫描本机文件系统）。

        默认没有技能；据有技能目录的内核（Claude Code、Codex）覆盖此钩子。
        实现必须是尽力而为的：目录不存在、权限不足、frontmatter 损坏都不允许抛错。
        """
        return []

    def seed_skills(self) -> list[str]:
        """让内核把**自带的系统技能**落到它自己的技能目录里（幂等、尽力而为）。

        有些内核的内置技能不随安装包分发，要由内核自己「首次运行」时才写进
        ``~/.<内核>/skills``（Codex 的 ``.system``、Hermes 的 ``skills`` 都是这样）。
        平台在**安装 / 更新之后**和**启动扫描之前**调用此钩子补齐，否则「技能」页
        永远只有市场技能，看不到内核自带的那些。

        返回本次实际执行的动作描述（用于日志）；无需播种时返回空列表。
        实现绝不能抛错：播种失败只意味着少几个技能，不能影响安装或启动。
        """
        return []

    def skill_mount(self, ctx: AgentContext) -> SkillMount | None:
        """声明「把智能体分配到的技能物化到哪里」；返回 ``None`` 表示该内核不支持技能。

        适配器负责声明自己内核的隔离方式（配置目录、需要携带的配置文件、
        需要关闭的内核自带技能）；框架只按声明执行，不关心具体是哪个内核。
        """
        return None

    #: 该内核把「技能调用」表达为哪些工具名（对应 ``parts`` 里 ``tool_call.name``）。
    #: 凡覆盖 :meth:`skill_invocation` 的适配器都必须同步声明，框架据此在查询与回填时
    #: 跳过不支持技能识别的内核并做 SQL 级预筛选。空元组 = 不识别技能调用。
    skill_invocation_tool_names: tuple[str, ...] = ()

    def skill_invocation(self, tool_name: str, tool_input: dict[str, Any]) -> str | None:
        """把一次工具调用识别成「技能调用」时返回技能目录名（slug），否则返回 ``None``。

        技能在各内核里怎么被调用是**适配器**的知识：Claude Code 走内置的 ``Skill`` 工具，
        别家可能压根没有可识别的形式。框架在统计技能用量时只问这一句，命中才算一次调用 ——
        默认不识别，未声明该能力的内核不会被计入技能调用。
        """
        return None

    def skill_prompt(self, ctx: AgentContext, *, skills_root: Path) -> str | None:
        """把分配给本内核的技能渲染成提示词块；``None`` = 不通过提示词加载技能。

        CLI 内核由内核自己扫描技能目录，不需要这个钩子；进程内内核没有原生技能机制，
        用索引 + ``read_skill`` 工具实现渐进披露。框架在物化完成后调用它，并把返回的
        文本追加到 ``ctx.system_prompt``。
        """
        return None

    # -- MCP 服务器 ----------------------------------------------------------

    def discover_mcp_servers(self) -> list[McpServerSpec]:
        """交给平台统一编目的 MCP 服务器（只读扫描本机已有的内核配置）。

        默认没有；能挂 MCP 的内核（Claude Code、Codex、Gemini CLI）覆盖此钩子。
        实现必须是尽力而为的：配置不存在、损坏、权限不足都不允许抛错。
        """
        return []

    def mcp_mount(self, ctx: AgentContext) -> McpMount | None:
        """声明「把智能体分配到的 MCP 服务器写到哪里」；``None`` 表示该内核不支持 MCP。

        ``ctx.mcp_servers`` 是框架解密后注入的分配结果（含明文密钥），适配器负责按自己
        内核的配置形状把它序列化进 ``McpMount.files`` / ``workspace_files``；
        框架只按声明写文件，不关心具体是哪个内核。
        """
        return None

    def mcp_compatibility(
        self,
        transport: str,
        auth_mode: str,
        *,
        bridge_context: McpBridgeContext | None = None,
    ) -> McpCompatibility:
        """这个内核能不能用「传输方式 + 认证模式」这一组合。

        这是**唯一**的能力判据：分配、换内核、运行与接口读模型都问它，
        不允许各处各维护一份内核清单。

        默认口径：内核没有 MCP 能力 → ``unsupported``；其余未显式声明的组合
        一律 ``unknown``（没有证据就不宣称支持）。各内置适配器覆盖本方法或用
        :func:`declared_mcp_compatibility` 明确声明，避免基类变化让既有能力消失。
        """
        if not self.capabilities.mcp:
            return McpCompatibility("unsupported", f"内核「{self.name}」不支持 MCP")
        if bridge_context is not None:
            return McpCompatibility(
                "unknown",
                f"内核「{self.name}」尚未验证本机受管 HTTP 入口",
            )
        transport_label = _MCP_TRANSPORT_LABELS.get(transport, transport)
        auth_label = _MCP_AUTH_LABELS.get(auth_mode, auth_mode)
        return McpCompatibility(
            "unknown",
            f"内核「{self.name}」尚未验证「{transport_label} + {auth_label}」组合。",
        )


class AgentRun:
    """把无状态的 :class:`AgentDefinition` 绑定到一次具体运行上。

    ``state`` 是本次运行私有的临时字典，适配器可以在里面保存解析状态
    （去重标记、工具调用记账等），无需任何全局可变结构。
    """

    def __init__(self, definition: AgentDefinition, ctx: AgentContext) -> None:
        self.definition = definition
        self.ctx = ctx
        self.state: dict[str, Any] = {}
        self.emitted_text = ""
        self.thinking = ""
        self.session_id = ctx.session_id
        self.tool_calls: list[dict[str, Any]] = []
        self.result: dict[str, Any] = {}
        #: 适配器可从内核自带的任务工具（如 TaskCreate/TaskUpdate/TaskList）归一出
        #: 一份平台卡片块（形状与 task_card 围栏一致）；运行层在收尾时作为围栏 /
        #: MCP 之后的兜底应用。适配器只产出数据，不自己持久化。
        self.task_card_block: dict[str, Any] | None = None
        #: 适配器声明「本次运行的事件流已经结束」，运行层据此收工（适用于常驻的 JSON-RPC 内核）。
        self.done = False
        self._outbound: list[str] = []

    def build_invocation(self) -> Invocation:
        return self.definition.build_invocation(self.ctx)

    def feed(self, line: str) -> Iterable[AgentEvent]:
        for event in self.definition.parse_line(line, self):
            self._observe(event)
            yield event

    def send(self, payload: str) -> None:
        """把一行原始内容排进「写回内核 stdin」的队列。

        适配器只生产数据，不自己碰子进程；真正的写入由运行层统一执行，
        取消、超时与凭据擦除因此仍然只有一份实现。仅对 ``Invocation.stdin_hold`` 的启动有效。
        """
        self._outbound.append(payload)

    def take_outbound(self) -> list[str]:
        """取出并清空待写队列（运行层每读完一行都会调用一次）。"""
        if not self._outbound:
            return []
        outbound = self._outbound
        self._outbound = []
        return outbound

    def mark_done(self) -> None:
        """声明事件流已结束；运行层会停止读取、关闭 stdin 并等待内核退出。"""
        self.done = True

    def _observe(self, event: AgentEvent) -> None:
        if event.type is EventType.MESSAGE_DELTA and event.text:
            self.emitted_text += event.text
        elif event.type is EventType.THINKING_DELTA and event.text:
            self.thinking += event.text
        elif event.type is EventType.SESSION:
            self.session_id = event.payload.get("session_id", self.session_id)
        elif event.type is EventType.TOOL_CALL:
            self.tool_calls.append({"id": event.call_id, "name": event.name, **(event.payload or {})})

    def finish(self) -> Iterable[AgentEvent]:
        """给需要在结束时补发事件的适配器使用的钩子。"""
        return ()
