"""DeepSeek Harness（``dsh``）CLI 适配器。

DeepSeek Harness 是 DeepSeek AI 开源的一体化智能体框架，官方以 npm 包
``@deepseek-ai/dsh`` 分发。平台只走它的 ``sdk`` profile（0.4 起）：一次运行
常驻一个子进程，通过 stdin / stdout 上的 JSON-RPC 2.0 双向对话
（``initialize`` → ``session/resume`` 或新建会话 → ``session/prompt`` →
``session/wait`` → ``shutdown``），运行事件以 ``session.event`` 通知的形式流入。

这里只声明「怎么启动、怎么解析、配置落在哪」三件事：

* 启动：``dsh sdk --patch …``，首帧 ``initialize`` 走 stdin 并保持管道打开；
* 解析：JSON-RPC 响应 / 服务端反向请求 / 通知三类帧，会话事件映射成平台事件；
* 隔离：``DSH_HOME`` 指向对话级隔离目录，技能、会话与 MCP 配置都落在里面，
  人格写进 ``$DSH_HOME/AGENTS.md``（dsh 自己的全局指令文件）；三层插件
  patch（``coda.patch.yml``）负责权限、插件禁用、技能根与原生压缩。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from ..base import (
    AgentContext,
    AgentDefinition,
    AgentRun,
    Capabilities,
    ConfigField,
    FieldType,
    Invocation,
    McpBridgeContext,
    McpCompatibility,
    Runtime,
    RuntimeProvisioner,
    declared_mcp_compatibility,
)
from ..events import (
    AgentEvent,
    context_compacted,
    context_usage,
    context_window,
    error,
    log,
    session,
    text_delta,
    thinking_delta,
    tool_call,
    tool_result,
    usage_raw,
)
from ..mcp import McpMount, McpServerSpec, plan_required_http_env
from ..metering import PROTOCOL_DEEPSEEK
from ..registry import register_agent
from ..skills import SkillMount, SkillRoot, SkillSpec, scan_skill_roots
from .util import (
    as_list,
    context_tokens,
    flatten_content,
    npm_cli,
    npm_install_argv,
    npm_prepare_argv,
)

#: 隔离目录里的两个 patch 文件：模型/技能/插件配置由适配器自己写，MCP 由框架物化。
_OVERLAY_FILE = "coda.patch.yml"
_MCP_FILE = "coda-mcp.patch.yml"

#: 技能目录名；dsh 的 ``skill-filesystem`` 从这里读技能。
_SKILLS_SUBDIR = "skills"

#: dsh 的默认安装包与可执行文件名。
_PACKAGE = "@deepseek-ai/dsh"
_BINARY = "dsh"

#: dsh 的 MCP 服务器名只接受 ``[A-Za-z0-9_-]{1,32}``。
_SERVER_NAME_ALLOWED = re.compile(r"[^A-Za-z0-9_-]+")

#: 用户填写的 Cordis 插件行 id 的合法形状（避免注入非法 YAML）。
_PLUGIN_ID_ALLOWED = re.compile(r"[A-Za-z0-9_-]{1,64}")

#: dsh 要求的 Node 主次版本下限（``package.json`` 的 ``engines``）。
_NODE_MIN = (24, 22)

#: 已知官方模型的默认上下文窗口（仅用于手动上限换算，不替代内核实时上报）。
_OFFICIAL_MODEL_WINDOWS: dict[str, int] = {
    "deepseek-flash": 1_048_576,
    "deepseek-v4-pro": 1_048_576,
}
_DEFAULT_MODEL_WINDOW = 1_000_000

#: A 类插件：安全 / 隔离 / 无宿主 UI / 与 Coda 平台冲突，必须始终禁用。
_HARD_DISABLED_PLUGINS: tuple[str, ...] = (
    # 认证与凭据隔离（凭据仅经 Coda 网关环境变量交付）
    "credentials",
    "authorization",
    "deepseek-account",
    "llm-deepseek-account",
    # MCP 严格仅分配（禁止读本机全局 MCP 清单，改由 coda-mcp.patch.yml 逐条挂载 dsh-mcp-client）
    "mcp-manager",
    # 技能严格仅分配（禁用无条件注入的内置 Office 技能；改由 skill_roots 编目、用户按需分配）
    "skill-office",
    # 禁止模型运行期篡改全局 npm 插件
    "tool-plugin-manager",
    # DSH Desktop 专属前端 UI 卡片与插件推荐（Coda 不渲染）
    "action-cards",
    "creation-recommendations",
    "plugin-recommendations",
    # DSH Desktop 前端连接基础设施
    "connection",
    "file-upload",
    "workspace",
    # 短生命周期子进程退出即停，定时任务会假成功（定时任务由 Coda 平台托管）
    "schedule",
    "tool-schedule",
    # Coda 当前无 user-question/ask 交互弹窗通道，开启会导致工具调用报错
    "tool-ask-user",
    # 保持会话无 preset，确保与存量 headless 会话双向可续接
    "agent-preset-registry",
    # 关闭 DSH 官方反馈命令与隐藏标题 LLM
    "command-feedback",
    "session-title-llm",
)

#: B 类：实用工具组映射（用户可通过 disabled_tools 按组名或原始 id 停用）。
_TOOL_GROUPS: dict[str, tuple[str, ...]] = {
    "document": ("office-kit", "tool-document"),
    "present": ("present", "file-reference-local", "deliverable-file-references"),
    "web": ("tool-web",),
    "subagent": (
        "tool-subagent",
        "tool-subagent-fork",
        "tool-subagent-control",
        "tool-agent-team",
    ),
    "goal": ("tool-goal", "command-goal"),
    "todo": ("tool-todo",),
    "cordis": ("cordis-host-runner", "tool-cordis"),
}

#: 默认关闭的工具组（cordis 默认关闭，由布尔配置 ``enable_cordis`` 打开）。
_DEFAULT_DISABLED_TOOL_GROUPS: tuple[str, ...] = ("cordis",)

#: 平台内部辅助运行（ctx.auxiliary=True）额外禁用的全部核心工具与技能加载，只做轻量化单次补全。
_AUXILIARY_DISABLED_PLUGINS: tuple[str, ...] = (
    "tool-bash",
    "tool-pwsh",
    "tool-jobs",
    "tool-fs",
    "tool-fs-search",
    "tool-skill",
    "skill-filesystem",
    "mcp-resources",
    "plan-mode",
    "office-kit",
    "tool-document",
    "present",
    "file-reference-local",
    "deliverable-file-references",
    "tool-web",
    "tool-subagent",
    "tool-subagent-fork",
    "tool-subagent-control",
    "tool-agent-team",
    "tool-goal",
    "command-goal",
    "tool-todo",
    "cordis-host-runner",
    "tool-cordis",
)

#: dsh 的 sdk 状态机请求 id（initialize / resume / prompt|query / wait / shutdown）。
_RPC_INITIALIZE = 1
_RPC_RESUME = 2
_RPC_PROMPT = 3
_RPC_WAIT = 4
_RPC_SHUTDOWN = 5


@lru_cache(maxsize=1)
def _node_version() -> tuple[int, int] | None:
    """本机 Node 的主次版本号；探测不到返回 ``None``（调用方保守展示提醒）。

    ``node --version`` 是毫秒级且只跑一次（``lru_cache``），不会像内核
    ``--version`` 那样冷启动两秒；Node 不会在服务进程内被换掉，缓存到重启足够。
    """
    try:
        out = subprocess.run(
            ["node", "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.match(r"v?(\d+)\.(\d+)", (out.stdout or out.stderr).strip())
    return (int(match.group(1)), int(match.group(2))) if match else None


def dsh_home() -> Path:
    """dsh 的真实配置目录（认 ``DSH_HOME``，默认 ``~/.dsh``）。

    只用于「扫描本机已有配置」；**运行时**永远使用对话级隔离目录。
    """
    override = os.environ.get("DSH_HOME")
    return Path(override).expanduser() if override else Path.home() / ".dsh"


def _scalar(value: Any) -> str:
    """把一个值写成安全的 YAML 标量。

    JSON 的双引号字符串本身就是合法的 YAML 标量，因此这里直接借 ``json.dumps``
    转义换行、引号与反斜杠，不引入额外的 YAML 依赖（适配器只依赖标准库）。
    """
    return json.dumps(str(value), ensure_ascii=False)


def _server_name(slug: str, index: int, used: set[str]) -> str:
    """把平台里的服务器标识裁成 dsh 接受的名字，并保证同一组合内唯一。"""
    base = _SERVER_NAME_ALLOWED.sub("-", slug or "").strip("-")[:28]
    if not base:
        base = f"mcp-{index}"
    name = base
    suffix = 2
    while name in used:
        tail = f"-{suffix}"
        name = f"{base[: 32 - len(tail)]}{tail}"
        suffix += 1
    used.add(name)
    return name


def _dsh_package_dir() -> Path | None:
    """定位 ``@deepseek-ai/dsh`` 的安装目录（纯文件系统操作，不启子进程）。

    找不到可执行文件或三处候选都不像 npm 包目录时返回 ``None``（只读编目，
    尽力而为）。候选顺序：

    1. POSIX 全局安装软链 ``<prefix>/bin/dsh -> .../dsh/lib/bin.js``；
    2. Windows npm 全局垫片 ``<prefix>/dsh.cmd``（旁边是 ``node_modules``）；
    3. POSIX 非软链壳脚本 ``<prefix>/bin/dsh``（``<prefix>/lib/node_modules/...``）。
    """
    found = shutil.which(_BINARY)
    if not found:
        return None
    found_path = Path(found)
    try:
        resolved = found_path.resolve()
    except OSError:
        resolved = found_path
    candidates = [
        resolved.parent.parent,
        found_path.parent / "node_modules" / "@deepseek-ai" / "dsh",
        found_path.parent.parent / "lib" / "node_modules" / "@deepseek-ai" / "dsh",
    ]
    for cand in candidates:
        try:
            if (cand / "package.json").is_file():
                return cand
        except OSError:
            continue
    return None


def _bundled_skill_roots(pkg_dir: Path) -> list[Path]:
    """包自带的只读技能根（``office`` 与 ``dsh-doc`` / ``dsh-upgrade-plugin``）。

    对每组「包名 + 子目录」，先查嵌套依赖（``pkg_dir/node_modules/@deepseek-ai/…``），
    再查提升依赖（``pkg_dir.parent/…``）；前者优先，目录存在即收集并去重。
    """
    pairs: tuple[tuple[str, str], ...] = (
        ("dsh-skill-office", "assets"),
        ("dsh-agent-preset", "skills"),
    )
    roots: list[Path] = []
    seen: set[str] = set()
    for pkg, subdir in pairs:
        for base in (pkg_dir / "node_modules" / "@deepseek-ai", pkg_dir.parent):
            cand = base / pkg / subdir
            try:
                if not cand.is_dir():
                    continue
            except OSError:
                continue
            key = str(cand)
            if key in seen:
                break
            seen.add(key)
            roots.append(cand)
            break
    return roots


def _is_number(value: Any) -> bool:
    """是否为可参与累加的数值（排除 bool）。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _stream_usage(stream: Any) -> dict[str, Any] | None:
    """从 ``assistant/attempt`` / ``assistant/message`` 的 ``stream`` 里提取最后一个 usage 记录。

    对齐 ``dsh-llm`` 的 ``lastAssistantStreamChunk(stream, "usage")``：真实的
    ``AssistantStreamRecord`` 是嵌套形状
    ``{"type": "chunk", "time": ..., "chunk": {"type": "usage", "usage": {...}}}``；
    同时兼容扁平形状 ``{"type": "usage", "usage": {...}}`` 作为兜底。
    """
    if not isinstance(stream, list):
        return None
    last: dict[str, Any] | None = None
    for item in stream:
        if not isinstance(item, dict):
            continue
        chunk = item.get("chunk") if item.get("type") == "chunk" else item
        if not isinstance(chunk, dict) or chunk.get("type") != "usage":
            continue
        usage = chunk.get("usage")
        if isinstance(usage, dict) and usage:
            last = usage
    return last


def _accumulate_step_usage(state: dict[str, Any], next_usage: Any) -> None:
    """把一个 attempt / message 的 usage 累进当前 step（对齐 ``json-stream.ts:addUsage``）。

    * 非空字典才累加；空 / 非字典记为「本 step 的用量不完整」，收尾时不上报；
    * 必选桶（``inputTokens``、``outputTokens``）恒累加；
    * 可选桶（``totalTokens``、``cacheReadTokens``、``cacheWriteTokens``、
      ``reasoningTokens``）仅有「两边都存在且为数值」时相加，否则省略该键。
    """
    if not isinstance(next_usage, dict) or not next_usage:
        state["step_usage_complete"] = False
        return
    current = state.get("step_usage")
    if not isinstance(current, dict):
        state["step_usage"] = dict(next_usage)
        return
    for key in ("inputTokens", "outputTokens"):
        left = current.get(key)
        right = next_usage.get(key)
        current[key] = (left if _is_number(left) else 0) + (right if _is_number(right) else 0)
    for key in ("totalTokens", "cacheReadTokens", "cacheWriteTokens", "reasoningTokens"):
        left = current.get(key)
        right = next_usage.get(key)
        if _is_number(left) and _is_number(right):
            current[key] = left + right
        else:
            current.pop(key, None)


def _send_rpc(
    run: AgentRun,
    req_id: int,
    method: str,
    params: dict[str, Any] | None = None,
) -> None:
    """把一帧 JSON-RPC 请求排进「写回内核 stdin」的队列。"""
    frame: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        frame["params"] = params
    run.send(json.dumps(frame, ensure_ascii=False) + "\n")


def _begin_shutdown(run: AgentRun, state: dict[str, Any]) -> None:
    """发出 ``shutdown``（只发一次）。

    **不要**在这里立刻 ``run.mark_done()``：必须等 ``id=5`` 的 shutdown 响应
    到达后再收工，确保 dsh 完成会话持久化刷盘再退出。
    """
    if state.get("shutting_down"):
        return
    state["shutting_down"] = True
    _send_rpc(run, _RPC_SHUTDOWN, "shutdown")


def _sdk_state(run: AgentRun) -> dict[str, Any]:
    """本次运行的 sdk 状态机（全部解析状态都放在 ``run.state``，适配器保持无状态）。"""
    return run.state.setdefault(
        "sdk",
        {
            "session_id": None,            # 本轮实际使用的 session-* id
            "session_emitted": False,      # 是否已产出 session 事件
            "window_emitted": None,        # 已上报的 context.window（去重）
            "step_usage": None,            # 当前 step 累计的 usage dict
            "step_usage_complete": True,   # 是否有 attempt 缺 usage（对齐 dsh-headless 语义）
            "last_message_usage": None,    # 已提交 assistant/message 的单次请求 usage（窗口快照）
            "compaction": {},              # 暂存当前 compaction/start|summary 信息
            "query_command_id": None,      # 若执行了 /compact 等命令，记录其 commandId
            "command_response": None,      # session.query.completed 返回的 finalResponse
            "command_finish_reason": None, # session.query.completed 返回的 finishReason
            "command_result_kind": None,   # session/query 应答里 execution.result.kind（兜底）
            "command_result_text": None,   # session/query 应答里 execution.result.text（兜底）
            "shutting_down": False,        # 是否已发出 shutdown
            "finished": False,             # 是否已收到 shutdown 响应并完成
            "turn_ended": False,           # 是否已收到本轮 turn/end
        },
    )


class _DeepSeekHarnessRun(AgentRun):
    """DeepSeek Harness 专用运行对象：收尾时兜底「进程提前 EOF」。"""

    def finish(self) -> Iterable[AgentEvent]:
        state = self.state.get("sdk") or {}
        if (
            not state.get("finished")
            and not self.state.get("is_error")
            and not state.get("turn_ended")
            and not self.emitted_text
        ):
            self.state["is_error"] = True
            yield error("DeepSeek Harness SDK 进程在完成前意外退出")
        yield from super().finish()


@register_agent
class DeepSeekHarnessAgent(AgentDefinition):
    id = "deepseek-harness"
    name = "DeepSeek Harness"
    vendor = "DeepSeek"
    description = (
        "DeepSeek AI 开源的一体化智能体框架（dsh）。通过 SDK 模式（双向 JSON-RPC）运行，"
        "支持会话续接、真实上下文窗口、原生压缩、沙箱权限、技能与 MCP。"
    )
    runtime = Runtime.CLI
    executable = _BINARY
    provisioner = RuntimeProvisioner(
        manager="npm",
        package=_PACKAGE,
        #: 安装 / 更新走冲突感知包装（本机既有的同名可执行文件会让 npm 失败在 EEXIST）。
        install_argv=npm_install_argv(_PACKAGE, bin_name=_BINARY),
        update_argv=npm_install_argv(_PACKAGE, bin_name=_BINARY, latest=True),
        uninstall_argv=npm_cli("uninstall", "-g", _PACKAGE),
        latest_argv=npm_cli("view", _PACKAGE, "version"),
        prepare_argv=npm_prepare_argv(_PACKAGE),
        homepage="https://github.com/deepseek-ai/deepseek-harness",
        note="需要 Node.js 24.22 或更高版本。",
    )
    #: sdk profile 从启动环境读取 DeepSeek 凭据（它禁用了内置凭据库）。
    api_key_env = "DEEPSEEK_API_KEY"
    base_url_env = "DEEPSEEK_BASE_URL"
    #: DeepSeek 的 Messages 接口与 Anthropic 协议兼容。
    default_gateway = "https://api.deepseek.com/anthropic"
    default_model = "deepseek-flash"
    protocol = "anthropic"
    #: dsh 的 usage 是驼峰字段；暂按“输入与缓存分离”处理，待真实样本确认。
    usage_protocol = PROTOCOL_DEEPSEEK
    default_auth_style = "x-api-key"
    default_models = ["deepseek-flash", "deepseek-v4-pro"]
    docs_url = "https://deepseek-harness.github.io/deepseek-harness/"
    logo = "/icons/kernels/deepseek.webp"
    #: 蓝鲸标是真彩色的，按原色显示才认得出来。
    logo_style = "image"
    capabilities = Capabilities(
        streaming=True,
        sessions=True,
        #: 人格写进 $DSH_HOME/AGENTS.md，由内核在系统提示词里原生加载。
        native_system_prompt=True,
        tools=True,
        mcp=True,
        permission_modes=True,
        working_directory=True,
        skills=True,
        # 接受 DEEPSEEK_BASE_URL 覆盖；协议（Anthropic Messages）在网关支持范围内。
        recording_gateway=True,
    )
    config_fields = (
        ConfigField(
            "permission_mode",
            "权限模式",
            FieldType.SELECT,
            default="workspace-write",
            options=[
                {"value": "read-only", "label": "read-only · 只读"},
                {"value": "workspace-write", "label": "workspace-write · 可写工作目录（推荐）"},
                {"value": "danger-full-access", "label": "danger-full-access · 完全访问（危险）"},
            ],
            help="非交互运行没有审批通道，工具调用统一按「从不询问」执行。",
        ),
        ConfigField(
            "reasoning_effort",
            "推理强度",
            FieldType.SELECT,
            default="",
            options=[
                {"value": "", "label": "内核默认"},
                {"value": "off", "label": "off · 关闭"},
                {"value": "low", "label": "low · 低"},
                {"value": "high", "label": "high · 高"},
                {"value": "max", "label": "max · 最高"},
            ],
            advanced=True,
        ),
        ConfigField(
            "disabled_tools",
            "停用的内置工具组",
            FieldType.STRING_LIST,
            placeholder="例如：document、web、subagent、goal、present、todo、cordis",
            help=(
                "按工具组名（document / present / web / subagent / goal / todo / cordis）"
                "或 Cordis 插件行 id 在启动阶段禁用，停用后不向模型暴露工具定义。"
                "cordis 组默认关闭，由「启用 DSH 自检工具」开关控制。"
            ),
            advanced=True,
        ),
        ConfigField(
            "enable_cordis",
            "启用 DSH 自检工具（cordis）",
            FieldType.BOOLEAN,
            default=False,
            advanced=True,
            help=(
                "DSH 插件开发自检工具组（cordis-host-runner / tool-cordis）。默认关闭；"
                "开启后向模型暴露，若同时把 cordis 写进「停用的内置工具组」仍以停用为准。"
            ),
        ),
        ConfigField(
            "add_dirs",
            "额外可写目录",
            FieldType.STRING_LIST,
            advanced=True,
            help="在 workspace-write 权限模式下额外允许写入的绝对路径（如共享 Git 元数据目录）。",
        ),
        ConfigField(
            "extra_args",
            "额外启动器参数",
            FieldType.STRING_LIST,
            advanced=True,
            help="追加到 dsh sdk 命令后的 launcher 参数（例如额外的 --patch 文件路径）。",
        ),
        ConfigField("env", "环境变量", FieldType.KEYVALUE, advanced=True, group="env"),
    )

    # -- 内核管理备注 -----------------------------------------------------------

    def provisioning_note(self) -> str | None:
        """Node 版本达标时不再常驻「需要 Node.js 24.22」的警告。

        探测不到 Node（或输出不认识）时保守展示 —— 这种环境下 dsh 本来也起不来，
        提醒仍然有用；只有确认版本达标才把提示收掉。
        """
        version = _node_version()
        if version is not None and version >= _NODE_MIN:
            return None
        return self.provisioner.note if self.provisioner is not None else None

    # -- 技能 -------------------------------------------------------------------

    def skill_roots(self) -> list[SkillRoot]:
        """本机 dsh 的用户技能根 + 安装包自带的只读技能根。

        * ``$DSH_HOME/skills``：用户技能（可安装）；
        * ``@deepseek-ai/dsh`` 包自带的 ``office``、``dsh-doc``、``dsh-upgrade-plugin``：
          来源 ``system``、只读编目（不安装进这里，运行时仍严格仅分配）。

        dsh 的文件系统技能提供方默认还会扫描项目目录与 ``~/.agents``；运行时由
        :meth:`_overlay` 关掉那些默认根，只保留本次物化进隔离目录的技能。
        """
        roots = [
            SkillRoot(
                str(dsh_home() / _SKILLS_SUBDIR),
                source_kind="user",
                installable=True,
                max_depth=1,
            )
        ]
        pkg_dir = _dsh_package_dir()
        if pkg_dir is not None:
            for path in _bundled_skill_roots(pkg_dir):
                roots.append(
                    SkillRoot(
                        str(path),
                        source_kind="system",
                        installable=False,
                        max_depth=1,
                    )
                )
        return roots

    def discover_skills(self) -> list[SkillSpec]:
        return scan_skill_roots(self.skill_roots(), type_id=self.id)

    def skill_mount(self, ctx: AgentContext) -> SkillMount:
        return SkillMount(home_name="dsh-home", skills_subdir=_SKILLS_SUBDIR)

    skill_invocation_tool_names = ("skill",)

    def skill_invocation(self, tool_name: str, tool_input: dict[str, Any]) -> str | None:
        """dsh 的技能加载工具叫 ``skill``，入参是 ``{name}``。"""
        if tool_name != "skill":
            return None
        name = tool_input.get("name")
        return str(name) if isinstance(name, str) and name.strip() else None

    # -- MCP --------------------------------------------------------------------

    def discover_mcp_servers(self) -> list[McpServerSpec]:
        """只读扫描本机 profile patch 里的 MCP 配置（尽力而为、不得抛错）。

        dsh 的 MCP 配置有两种写法：``mcp`` 管理器的 ``config.servers`` 表，
        以及一条条独立的 ``dsh-mcp-client`` 行。两种都收，扫到哪算哪。
        """
        try:
            import yaml
        except ImportError:  # pragma: no cover - 平台依赖里始终有 PyYAML
            return []

        specs: list[McpServerSpec] = []
        for path in sorted(dsh_home().glob("profiles/*/cordis.patch.yml")):
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, list):
                continue
            for item in raw:
                if not isinstance(item, dict):
                    continue
                config = item.get("config")
                if not isinstance(config, dict):
                    continue
                servers = config.get("servers")
                if isinstance(servers, dict):
                    for name, entry in servers.items():
                        spec = self._entry_to_spec(str(name), entry)
                        if spec is not None:
                            specs.append(spec)
                if str(item.get("name") or "") == "@deepseek-ai/dsh-mcp-client":
                    name = config.get("serverName")
                    if isinstance(name, str):
                        spec = self._entry_to_spec(name, config)
                        if spec is not None:
                            specs.append(spec)
        return specs

    def _entry_to_spec(self, name: str, entry: Any) -> McpServerSpec | None:
        if not isinstance(entry, dict):
            return None
        transport = str(entry.get("transport") or "").strip().lower()
        command = entry.get("command")
        url = entry.get("url")
        if transport == "streamable-http" or (url and not command):
            transport = "http"
        elif command:
            transport = "stdio"
        else:
            return None
        env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
        headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else {}
        args = entry.get("args") if isinstance(entry.get("args"), list) else []
        return McpServerSpec(
            name=name,
            slug=name,
            transport=transport,
            command=str(command) if command else None,
            args=[str(item) for item in args],
            url=str(url) if url else None,
            env={str(k): str(v) for k, v in env.items() if v not in (None, "")},
            headers={str(k): str(v) for k, v in headers.items() if v not in (None, "")},
            type_id=self.id,
            source_kind="user",
        )

    def mcp_mount(self, ctx: AgentContext) -> McpMount:
        """把分配到的服务器写成一条 ``insert`` 覆盖层。

        dsh 的 sdk profile 不挂 MCP 管理器，但挂一条 ``dsh-mcp-client``
        只需要在 profile 覆盖层里插入一行。覆盖层每次运行重建；没有服务器时
        写成空列表，避免上一轮的文件残留让取消分配失效。

        必需 HTTP 服务器的身份令牌用 YAML 的 ``!!js`` 标签从 ``process.env`` 读取
        （``!!js '`Bearer ${process.env.CODA_MCP_BEARER_0}`'``），落盘文件零明文；
        令牌只经子进程环境变量交付，因此不受 POSIX 权限位限制（Windows 同样可用）。
        """
        rows: list[str] = []
        notes: list[str] = []
        used: set[str] = set()
        mounted: dict[str, str] = {}
        plan = plan_required_http_env(ctx.mcp_servers)
        for index, server in enumerate(ctx.mcp_servers):
            if server.required and (server.transport != "http" or not server.url):
                # 必需项不能静默跳过（那会让本轮悄悄少一个必用服务）；
                # 抛错由 prepare_mcp_home 的 render_mount() 捕获并转成 409。
                raise ValueError(f"必需的 MCP 服务「{server.name}」配置不完整")
            if server.transport == "sse":
                notes.append(f"DeepSeek Harness 不支持 SSE 传输，已跳过 MCP「{server.name}」")
                continue
            if server.transport == "http" and not server.url:
                notes.append(f"MCP「{server.name}」缺少地址，已跳过")
                continue
            if server.transport != "http" and not server.command:
                notes.append(f"MCP「{server.name}」缺少启动命令，已跳过")
                continue
            name = _server_name(server.slug, index, used)
            mounted[server.slug] = name
            rows += [
                f"    - id: {_scalar(f'coda-mcp-{name}')}",
                "      name: '@deepseek-ai/dsh-mcp-client'",
                "      config:",
                f"        serverName: {_scalar(name)}",
            ]
            if server.transport == "http":
                rows += [
                    "        transport: streamable-http",
                    f"        url: {_scalar(server.url or '')}",
                ]
                if server.headers:
                    bearer_var = plan.bearer_vars.get(server.slug)
                    header_map = plan.header_vars.get(server.slug) or {}
                    rows.append("        headers:")
                    for key, value in server.headers.items():
                        if bearer_var and key.lower() == "authorization":
                            rows.append(
                                f"          {_scalar(key)}: !!js "
                                f"'`Bearer ${{process.env.{bearer_var}}}`'"
                            )
                        elif key in header_map:
                            rows.append(
                                f"          {_scalar(key)}: !!js process.env.{header_map[key]}"
                            )
                        else:
                            rows.append(f"          {_scalar(key)}: {_scalar(value)}")
            else:
                rows += [
                    "        transport: stdio",
                    f"        command: {_scalar(server.command or '')}",
                ]
                if server.args:
                    rows.append("        args:")
                    rows += [f"          - {_scalar(arg)}" for arg in server.args]
                if server.env:
                    rows.append("        env:")
                    rows += [
                        f"          {_scalar(key)}: {_scalar(value)}"
                        for key, value in server.env.items()
                    ]
        content = "- insert:\n" + "\n".join(rows) + "\n" if rows else "[]\n"
        return McpMount(
            home_name="dsh-home",
            files={_MCP_FILE: content},
            notes=notes,
            secret_free_files=any(spec.required or spec.managed_bridge for spec in ctx.mcp_servers),
            mounted_names=mounted,
        )

    def mcp_compatibility(
        self,
        transport: str,
        auth_mode: str,
        *,
        bridge_context: McpBridgeContext | None = None,
    ) -> McpCompatibility:
        """DeepSeek Harness 支持 HTTP + Bearer 独立身份（!!js 引用环境变量，磁盘零明文）。"""
        base = super().mcp_compatibility(transport, auth_mode)
        if base.status == "unsupported":
            return base
        if bridge_context is not None:
            return McpCompatibility(
                "unknown",
                "DeepSeek Harness 尚未验证本机受管 HTTP 入口",
            )
        return declared_mcp_compatibility(
            self.name,
            transport,
            auth_mode,
            shared_supported=("stdio", "http"),
            shared_unsupported=("sse",),
            identity_supported=("http",),
            shared_unsupported_reason=(
                "DeepSeek Harness 不支持旧 SSE 传输，可改用服务商提供的 Streamable HTTP 地址。"
            ),
            identity_reason=(
                f"DeepSeek Harness 还没有验证过「{transport} + 独立身份」的组合"
            ),
        )

    # -- 构造启动命令 -----------------------------------------------------------

    def resume_supported(self, ctx: AgentContext) -> bool:
        """dsh 只接受自己生成的 ``session-*`` 会话 id；切内核带来的外来 id 不能续接。"""
        return bool(ctx.session_id and str(ctx.session_id).startswith("session-"))

    def _effective_prompt(self, ctx: AgentContext) -> str:
        """本轮要发给内核的提示词。

        没有隔离目录（例如单测直接构造 context）时人格无处落盘，退回把人格拼进
        提示词，避免修改 ``ctx`` 字段。
        """
        if not ctx.home_dir and ctx.system_prompt:
            return f"{ctx.system_prompt}\n\n---\n\n{ctx.prompt}"
        return ctx.prompt

    def _compaction_patch(self, ctx: AgentContext) -> dict[str, Any] | None:
        """把平台上下文上限 / 触发阈值翻译成 ``compaction-basic`` 配置块。

        平台侧压缩与内核压缩共用同一个阈值；为了让内核在「用户手动设了小于
        真实窗口的上限」时仍能沿用官方 ``/models`` 动态目录，不改
        ``llm-deepseek.models``，而是把触发点折算成内核窗口的比例。
        """
        if ctx.auxiliary:
            return None
        limit = ctx.context_limit_tokens
        trigger = ctx.context_trigger_tokens
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            return None
        if not isinstance(trigger, int) or isinstance(trigger, bool) or trigger <= 0:
            return None
        model = ctx.model or self.default_model or ""
        known_window = _OFFICIAL_MODEL_WINDOWS.get(model, _DEFAULT_MODEL_WINDOW)
        policy_ratio = trigger / limit
        if limit < known_window:
            effective_ratio = min(policy_ratio, trigger / known_window)
        else:
            effective_ratio = policy_ratio
        threshold_ratio = round(min(0.95, max(0.05, effective_ratio)), 4)
        # 防止触发 dsh-compaction-basic 的 TargetPressureConfigError：
        # pressureBudget = window - headroom > 0 且 maxTokens / minSummaryTokens 自洽。
        available = max(1024, known_window - int(known_window * threshold_ratio))
        headroom = min(32_768, max(1024, available // 2))
        summary_max = min(65_536, max(1024, available))
        min_summary = min(16_384, summary_max, max(1024, available // 2))
        return {
            "auto": True,
            "thresholdRatio": threshold_ratio,
            "headroomTokens": headroom,
            "maxTokens": summary_max,
            "minSummaryTokens": min_summary,
        }

    def _disabled_plugin_ids(self, ctx: AgentContext) -> list[str]:
        """本次运行要禁用的 Cordis 插件行 id（保序去重）。

        ``cordis`` 组默认关闭，由布尔配置 ``enable_cordis`` 控制开关：框架的
        ``coerce_options()`` 对字符串列表的空值没有稳定保留语义（类型循环会剔除
        ``[]``，靠未知键兜底才留下），开关用独立布尔项才能稳定穿透到运行期。
        用户显式写进 ``disabled_tools`` 的 ``cordis``（组名或插件行 id）仍以显式停用为准。
        """
        disabled: list[str] = list(_HARD_DISABLED_PLUGINS)
        if not ctx.option("enable_cordis", False):
            for group in _DEFAULT_DISABLED_TOOL_GROUPS:
                disabled += list(_TOOL_GROUPS[group])
        for token in as_list(ctx.options.get("disabled_tools")):
            if token in _TOOL_GROUPS:
                disabled += list(_TOOL_GROUPS[token])
            elif _PLUGIN_ID_ALLOWED.fullmatch(token):
                disabled.append(token)
        if ctx.auxiliary:
            disabled += list(_AUXILIARY_DISABLED_PLUGINS)
        seen: set[str] = set()
        ordered: list[str] = []
        for item in disabled:
            if item not in seen:
                seen.add(item)
                ordered.append(item)
        return ordered

    def _overlay(self, ctx: AgentContext, home: Path) -> str:
        """``coda.patch.yml``：SDK 服务器、模型、沙箱权限、技能根、原生压缩与插件治理。"""
        lines: list[str] = []
        # 1. SDK 服务器配置：错误末尾不当作成功；启动不等就绪探测。
        lines += [
            "- id: sdk-jsonrpc-server",
            "  config:",
            "    maxTokensAsSuccess: false",
            "    startupWaitMs: 0",
        ]
        # 2. 默认模型与推理强度（有任一项才写）。
        model = ctx.model or None
        effort = ctx.option("reasoning_effort")
        if model or effort:
            lines += [
                "- id: agent-default-model",
                "  config:",
                f"    provider: {_scalar('deepseek-official')}",
                f"    model: {_scalar(model or self.default_model)}",
            ]
            if effort:
                lines.append(f"    reasoningEffort: {_scalar(effort)}")
        # 3. 权限与沙箱：非交互运行没有审批通道，三档 preset 一律 never。
        perm_mode = str(ctx.option("permission_mode") or "workspace-write")
        cwd_val = ctx.workspace_dir or str(home)
        lines += [
            "- id: sandbox-policy",
            "  config:",
            f"    mode: {_scalar(perm_mode)}",
            f"    workspaceRoot: {_scalar(cwd_val)}",
        ]
        add_dirs = [str(item) for item in as_list(ctx.option("add_dirs") or [])]
        if add_dirs:
            lines.append("    additionalWritableRoots:")
            lines += [f"      - {_scalar(item)}" for item in add_dirs]
        lines += [
            "- id: approval",
            "  config:",
            f"    policy: {_scalar('never')}",
            "- id: permission",
            "  config:",
            "    presets:",
            "      read-only:",
            f"        sandbox: {_scalar('read-only')}",
            f"        approval: {_scalar('never')}",
            "      workspace-write:",
            f"        sandbox: {_scalar('workspace-write')}",
            f"        approval: {_scalar('never')}",
            "      danger-full-access:",
            f"        sandbox: {_scalar('danger-full-access')}",
            f"        approval: {_scalar('never')}",
        ]
        # 4. 技能严格隔离（辅助运行里 skill-filesystem 已被整条禁用）。
        if not ctx.auxiliary:
            lines += [
                "- id: skill-filesystem",
                "  config:",
                "    includeDefaultRoots: false",
                "    watch: false",
                "    customSkillDirs:",
                f"      - {_scalar(str(home / _SKILLS_SUBDIR))}",
            ]
        # 5. 原生压缩配置（手工 / 辅助运行不写）。
        compaction = self._compaction_patch(ctx)
        if compaction is not None:
            lines += [
                "- id: compaction-basic",
                "  config:",
                "    auto: true",
                f"    thresholdRatio: {compaction['thresholdRatio']}",
                f"    headroomTokens: {compaction['headroomTokens']}",
                f"    maxTokens: {compaction['maxTokens']}",
                f"    minSummaryTokens: {compaction['minSummaryTokens']}",
            ]
        # 6. 插件禁用列表（A 类 + 用户停用 + 辅助运行附加）。
        for plugin_id in self._disabled_plugin_ids(ctx):
            lines += [
                f"- id: {_scalar(plugin_id)}",
                "  disabled: true",
            ]
        return "\n".join(lines) + "\n"

    def _write_instructions(self, home: Path, prompt: str | None) -> None:
        """把人格写进 ``$DSH_HOME/AGENTS.md``（dsh 的用户级指令文件）。

        这是 dsh 原生的注入点：它会在第一次请求时把文件内容作为持久基线并入
        系统提示词，恢复会话时还会对账更新。人格为空时删掉旧文件，避免上一份
        残留继续生效。
        """
        target = home / "AGENTS.md"
        if prompt:
            target.write_text(prompt, encoding="utf-8")
        else:
            try:
                target.unlink()
            except FileNotFoundError:
                pass

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        argv = [self.executable or _BINARY, "sdk"]
        home = Path(ctx.home_dir) if ctx.home_dir else None

        if home is not None:
            home.mkdir(parents=True, exist_ok=True)
            overlay = home / _OVERLAY_FILE
            overlay.write_text(self._overlay(ctx, home), encoding="utf-8")
            # launcher 的 --patch 必须排在所有 app 参数之前；sdk 子命令没有 app 参数。
            # 辅助运行跳过 prepare_mcp_home，不会注入身份环境变量：绝不能读上一轮
            # 留下的占位符配置（process.env 为空时 dsh 会配置校验失败）。
            if not ctx.auxiliary:
                mcp_patch = home / _MCP_FILE
                if mcp_patch.is_file():
                    argv += ["--patch", str(mcp_patch)]
            argv += ["--patch", str(overlay)]

        argv += [str(item) for item in as_list(ctx.option("extra_args") or [])]

        env = self.effective_env(ctx)
        env["DSH_PERMISSION_MODE"] = str(ctx.option("permission_mode") or "workspace-write")
        # 独立身份凭据只经环境变量交付（覆盖同名用户变量，防止被 options["env"] 劫持）。
        if not ctx.auxiliary:
            env.update(plan_required_http_env(ctx.mcp_servers or []).env_values)
        if home is not None:
            env["DSH_HOME"] = str(home)
            # 隔离共享 agents 根，避免读到本机 ~/.agents 下的技能与指令。
            env["DSH_AGENTS_HOME"] = str(home / "agents")
            self._write_instructions(home, ctx.system_prompt)

        init_params: dict[str, Any] = {
            "cwd": ctx.workspace_dir or (str(home) if home is not None else os.getcwd()),
            "provider": "deepseek-official",
            "model": ctx.model or self.default_model,
            "approvalRequests": False,
            "capabilities": {"userQuestions": False},
        }
        effort = ctx.option("reasoning_effort")
        if effort:
            init_params["reasoningEffort"] = str(effort)

        init_frame = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": _RPC_INITIALIZE,
                    "method": "initialize",
                    "params": init_params,
                },
                ensure_ascii=False,
            )
            + "\n"
        )

        return Invocation(
            argv=argv,
            env=env,
            cwd=ctx.workspace_dir,
            stdin=init_frame,
            stdin_hold=True,
        )

    def create_run(self, ctx: AgentContext) -> AgentRun:
        """返回带收尾兜底的运行对象（进程提前 EOF 时补一条错误事件）。"""
        return _DeepSeekHarnessRun(self, ctx)

    # -- 解析输出 ---------------------------------------------------------------

    def parse_line(self, line: str, run: AgentRun) -> Iterable[AgentEvent]:
        line = line.strip()
        if not line:
            return
        if not line.startswith("{"):
            yield log(line, "debug")
            return
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            yield log(line, "debug")
            return
        if not isinstance(payload, dict):
            yield log(line, "debug")
            return
        yield from self._dispatch(payload, run)

    def _dispatch(self, payload: dict[str, Any], run: AgentRun) -> Iterable[AgentEvent]:
        state = _sdk_state(run)
        method = payload.get("method")
        if method and "id" in payload:
            yield from self._answer_server_request(payload, run)
            return
        if method:
            yield from self._handle_notification(payload, run, state)
            return
        if "id" in payload:
            yield from self._handle_response(payload, run, state)
            return
        # 不认识的非 JSON-RPC 帧不吵用户：按调试日志留痕。
        yield log(json.dumps(payload, ensure_ascii=False), "debug")

    def _answer_server_request(
        self, payload: dict[str, Any], run: AgentRun
    ) -> Iterable[AgentEvent]:
        """应答 dsh 的服务端反向请求，防止本轮一直等一个不会到来的答复。"""
        req_id = payload.get("id")
        method = payload.get("method")
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if method == "approval/request":
            reply["result"] = {"outcome": "rejected"}
        elif method == "user-question/ask":
            reply["result"] = {"cancelled": True}
        else:
            reply["error"] = {"code": -32601, "message": "Method not supported"}
        run.send(json.dumps(reply, ensure_ascii=False) + "\n")
        return ()

    def _handle_response(
        self, payload: dict[str, Any], run: AgentRun, state: dict[str, Any]
    ) -> Iterable[AgentEvent]:
        """处理 ``initialize`` / ``session/resume`` / ``prompt|query`` /
        ``session/wait`` / ``shutdown`` 的应答，驱动状态机前进。"""
        rid = payload.get("id")
        err = payload.get("error")
        if isinstance(err, dict) and err:
            msg = err.get("message") or "DeepSeek Harness SDK 返回错误"
            if rid == _RPC_SHUTDOWN:
                # shutdown 自身报错：进程反正要退，直接收工，不覆盖前面的错误。
                state["finished"] = True
                run.mark_done()
                return
            run.state["is_error"] = True
            yield error(f"DeepSeek Harness 错误：{msg}")
            _begin_shutdown(run, state)
            return
        result = payload.get("result")
        result = result if isinstance(result, dict) else {}

        if rid == _RPC_INITIALIZE:
            if self.resume_supported(run.ctx):
                sid = str(run.ctx.session_id)
                state["session_id"] = sid
                _send_rpc(
                    run,
                    _RPC_RESUME,
                    "session/resume",
                    {
                        "sessionId": sid,
                        "permissionMode": str(
                            run.ctx.option("permission_mode") or "workspace-write"
                        ),
                    },
                )
            else:
                sid = f"session-{uuid.uuid4()}"
                state["session_id"] = sid
                yield session(sid)
                state["session_emitted"] = True
                self._send_prompt_or_query(run, state)
            return

        if rid == _RPC_RESUME:
            if not state.get("session_emitted") and run.session_id != state.get("session_id"):
                yield session(str(state.get("session_id")))
                state["session_emitted"] = True
            self._send_prompt_or_query(run, state)
            return

        if rid == _RPC_PROMPT:
            if result.get("kind") == "command":
                execution = result.get("execution")
                execution = execution if isinstance(execution, dict) else {}
                state["query_command_id"] = execution.get("commandId")
                command_result = execution.get("result")
                if isinstance(command_result, dict):
                    # 命令失败（压缩 busy / summary / persistence 等）时 execution.result.kind == "error"；
                    # session.query.completed 的 finishReason 是主判据，这里留兜底。
                    state["command_result_kind"] = command_result.get("kind")
                    state["command_result_text"] = command_result.get("text")
            _send_rpc(
                run,
                _RPC_WAIT,
                "session/wait",
                {"sessionId": state.get("session_id")},
            )
            return

        if rid == _RPC_WAIT:
            if state.get("query_command_id"):
                finish_reason = state.get("command_finish_reason")
                failed = (
                    finish_reason not in (None, "completed")
                    or state.get("command_result_kind") == "error"
                )
                detail = str(
                    state.get("command_response")
                    or state.get("command_result_text")
                    or ""
                ).strip()
                if failed:
                    run.state["is_error"] = True
                    yield error(f"DeepSeek Harness 命令执行失败：{detail or '未知错误'}")
                elif not run.emitted_text:
                    yield text_delta(detail or "已完成内核上下文压缩。")
            _begin_shutdown(run, state)
            return

        if rid == _RPC_SHUTDOWN:
            state["finished"] = True
            run.mark_done()
            return

    def _send_prompt_or_query(self, run: AgentRun, state: dict[str, Any]) -> None:
        """发 ``session/prompt``；提示词是 ``/compact`` 命令时改为 ``session/query``。"""
        prompt_text = self._effective_prompt(run.ctx)
        stripped = prompt_text.lstrip()
        is_compact_cmd = stripped.startswith("/compact") and (
            len(stripped) == 8 or stripped[8].isspace()
        )
        sid = state.get("session_id")
        if is_compact_cmd:
            _send_rpc(
                run,
                _RPC_PROMPT,
                "session/query",
                {
                    "sessionId": sid,
                    "contentBlocks": [{"type": "text", "text": prompt_text.strip()}],
                },
            )
            return
        _send_rpc(
            run,
            _RPC_PROMPT,
            "session/prompt",
            {
                "sessionId": sid,
                "contentBlocks": [{"type": "text", "text": prompt_text}],
            },
        )

    def _handle_notification(
        self, payload: dict[str, Any], run: AgentRun, state: dict[str, Any]
    ) -> Iterable[AgentEvent]:
        method = payload.get("method")
        params = payload.get("params")
        params = params if isinstance(params, dict) else {}

        if method == "session.event":
            main_session = state.get("session_id")
            if params.get("sessionId") != main_session:
                # 子代理 / 其它会话的会话事件：忽略，避免污染主会话的正文、用量与工具列表。
                return
            event = params.get("event")
            if isinstance(event, dict):
                yield from self._dispatch_session_event(event, run, state)
            return

        if method == "session.query.completed":
            if params.get("sessionId") == state.get("session_id"):
                state["command_response"] = params.get("finalResponse")
                finish_reason = params.get("finishReason")
                if finish_reason:
                    state["command_finish_reason"] = str(finish_reason)
            return

        if method == "subagent.started":
            yield log(f"子代理已启动（{params.get('childSessionId') or ''}）", "info")
            return

        if method == "subagent.finished":
            status = params.get("status") or "ok"
            yield log(f"子代理已结束（{params.get('agentId') or ''} · {status}）", "info")
            return

        if method == "session.status":
            return

    def _dispatch_session_event(
        self, event: dict[str, Any], run: AgentRun, state: dict[str, Any]
    ) -> Iterable[AgentEvent]:
        """把一条 dsh ``SessionEvent`` 映射成平台规范化事件。"""
        etype = event.get("type")
        data = event.get("data")
        data = data if isinstance(data, dict) else {}

        if etype == "request/context":
            cw = data.get("contextWindow")
            if _is_number(cw) and cw >= 1:
                tokens = int(cw)
                if tokens != state.get("window_emitted"):
                    state["window_emitted"] = tokens
                    yield context_window(tokens)
            return

        if etype == "compaction/start":
            is_manual = data.get("sourceCommandId") is not None
            state["compaction"] = {
                "trigger": "manual" if is_manual else "auto",
                "pre_tokens": None,
            }
            yield log(
                "内核正在手动压缩上下文…" if is_manual else "内核正在自动压缩上下文…",
                "info",
            )
            return

        if etype == "compaction/summary":
            comp = state.get("compaction")
            if not isinstance(comp, dict):
                comp = {"trigger": "auto"}
                state["compaction"] = comp
            shadowed = data.get("shadowedTokenCount")
            if _is_number(shadowed) and shadowed > 0:
                comp["pre_tokens"] = int(shadowed)
            seqs = data.get("shadowedSeqs")
            if isinstance(seqs, list) and seqs:
                comp["messages_summarized"] = len(seqs)
            usage = data.get("usage")
            if isinstance(usage, dict) and usage:
                # 摘要请求的用量照实上报；它的「上下文占用」不代表主对话窗口，不发 context.usage。
                yield usage_raw(usage)
            return

        if etype == "compaction/end":
            err = data.get("error")
            comp = state.pop("compaction", None)
            comp = comp if isinstance(comp, dict) else {}
            if err:
                yield log(f"内核上下文压缩失败：{err}", "warn")
                return
            meta = {key: value for key, value in comp.items() if value is not None}
            yield context_compacted(**meta)
            return

        if etype == "compaction/prune":
            yield log(
                f"内核已剪枝历史工具输出（约 {data.get('shadowedTokenCount') or 0} tokens）",
                "debug",
            )
            return

        if etype == "assistant/attempt":
            _accumulate_step_usage(state, _stream_usage(data.get("stream")))
            return

        if etype == "assistant/message":
            msg_usage = data.get("usage") or _stream_usage(data.get("stream"))
            _accumulate_step_usage(state, msg_usage)
            # 已提交消息的 usage 代表「这一次模型请求」的窗口占用；
            # step 累计值会乘以重试次数，不能当 context.usage 快照。
            if isinstance(msg_usage, dict) and msg_usage:
                state["last_message_usage"] = dict(msg_usage)
            message = data.get("message")
            message = message if isinstance(message, dict) else {}
            for block in message.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                text = block.get("text")
                if not text:
                    continue
                if btype == "reasoning":
                    yield thinking_delta(str(text))
                elif btype == "text":
                    yield text_delta(str(text))
            return

        if etype == "step/end":
            raw_usage = state.get("step_usage")
            snapshot_usage = state.get("last_message_usage")
            complete = state.get("step_usage_complete", True)
            state["step_usage"] = None
            state["step_usage_complete"] = True
            state["last_message_usage"] = None
            if complete and isinstance(raw_usage, dict) and raw_usage:
                yield usage_raw(raw_usage)
                source = (
                    snapshot_usage
                    if isinstance(snapshot_usage, dict) and snapshot_usage
                    else raw_usage
                )
                window = context_tokens(source, protocol=PROTOCOL_DEEPSEEK)
                if window:
                    yield context_usage(window)
            return

        if etype == "tool/call":
            name = str(data.get("name") or "tool")
            call_id = data.get("callId")
            raw_args = data.get("arguments")
            if isinstance(raw_args, dict):
                arguments = raw_args
            elif isinstance(raw_args, str):
                try:
                    parsed = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    parsed = None
                arguments = parsed if isinstance(parsed, dict) else {"input": raw_args}
            else:
                arguments = {"input": raw_args}
            yield tool_call(name, call_id, **arguments)
            return

        if etype == "tool/result":
            # 压缩替换产生的历史回放节点（surfaceOp 不是 append）：跳过，防止重复 callId。
            if event.get("surfaceOp") != "append":
                return
            message = data.get("message")
            message = message if isinstance(message, dict) else {}
            call_id = message.get("toolCallId")
            is_error = bool(message.get("isError"))
            content = message.get("content")
            texts: list[str] = []
            if isinstance(content, list):
                for block in content:
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "text"
                        and block.get("text")
                    ):
                        texts.append(str(block["text"]))
            output = "\n".join(texts) if texts else flatten_content(content)
            if is_error and not output:
                err = data.get("error")
                if isinstance(err, dict):
                    code = err.get("code")
                    reason = err.get("reason")
                    if code and reason:
                        output = f"[{code}] {reason}"
                    else:
                        output = flatten_content(err)
                elif err:
                    output = flatten_content(err)
            yield tool_result(call_id, output, is_error)
            return

        if etype == "todo/write":
            self._write_task_card(data.get("todos"), run)
            return

        if etype == "turn/end":
            state["turn_ended"] = True
            reason = data.get("reason")
            reason = reason if isinstance(reason, dict) else {}
            kind = str(reason.get("kind") or "")
            if kind in ("", "completed"):
                return
            if kind == "error":
                err = reason.get("error")
                err = err if isinstance(err, dict) else {}
                code = err.get("code")
                msg = err.get("message")
                if code and msg:
                    detail = f"DeepSeek Harness 执行失败（{code}）：{msg}"
                elif msg:
                    detail = f"DeepSeek Harness 执行失败：{msg}"
                elif code:
                    detail = f"DeepSeek Harness 执行失败（{code}）"
                else:
                    detail = f"DeepSeek Harness 以「{kind}」结束"
                run.state["is_error"] = True
                yield error(detail)
                return
            if kind == "max-tokens":
                run.state["is_error"] = True
                yield error("DeepSeek Harness 达到单步输出上限（max-tokens）")
                return
            run.state["is_error"] = True
            yield error(f"DeepSeek Harness 以「{kind}」结束")
            return

        # 未识别的 SessionEvent：不中断运行，按调试日志留痕。
        yield log(f"未识别的 dsh 事件：{etype}", "debug")

    @staticmethod
    def _write_task_card(todos: Any, run: AgentRun) -> None:
        """把 ``todo/write`` 的快照归一成平台任务进度卡（与 CodeBuddy 的格式一致）。"""
        items: list[dict[str, str]] = []
        if isinstance(todos, list):
            for todo in todos:
                if not isinstance(todo, dict):
                    continue
                text = str(todo.get("content") or "").strip()
                if not text:
                    continue
                status = str(todo.get("status") or "pending").strip().lower()
                if status not in ("pending", "in_progress", "completed"):
                    status = "pending"
                items.append({"text": text, "status": status})
        if len(items) < 2:
            run.task_card_block = None
            return
        run.task_card_block = {
            "action": "create",
            "title": items[0]["text"][:200] or "任务进度",
            "items": [
                {
                    "id": f"todo-{idx + 1}",
                    "text": item["text"][:120],
                    "status": item["status"],
                    "done": item["status"] == "completed",
                }
                for idx, item in enumerate(items)
            ],
        }
