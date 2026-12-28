"""Pi Coding Agent（``@earendil-works/pi-coding-agent``）适配器。

Pi 是 Earendil Works 的终端编码智能体：一次运行一个子进程，``--mode json`` 把
会话事件逐行写成 JSONL，提示词从 stdin 读入。平台按「一轮一进程」接它：

* 启动：``pi --mode json`` + 隔离配置目录（``PI_CODING_AGENT_DIR``）；
* 网关：写隔离目录的 ``models.json``（自定义 provider，密钥只引用环境变量）；
* 人格：写 ``APPEND_SYSTEM.md`` / ``SYSTEM.md``（不拼 argv，避免 Windows 命令行上限）；
* 技能 / MCP：``--no-skills --skill <家>/skills`` 与 ``--no-approve`` + ``mcp.json``
  做到「分配到的才生效」；
* 解析：``session / message_* / tool_execution_* / compaction_end / auto_retry_*``。

详细事实与实测记录见 ``docs/cli/pi.md``。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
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
    error,
    log,
    session,
    text_delta,
    thinking_delta,
    tool_call,
    tool_result,
    usage_raw,
)
from ..mcp import McpMount, McpServerSpec, parse_json_servers
from ..metering import PROTOCOL_PI
from ..registry import register_agent
from ..skills import SkillMount, SkillRoot, SkillSpec, scan_skill_roots
from .util import (
    as_list,
    context_tokens,
    flatten_content,
    npm_cli,
    npm_install_argv,
    npm_prepare_argv,
    truthy,
)

#: npm 包与可执行文件名。
_PACKAGE = "@earendil-works/pi-coding-agent"
_BINARY = "pi"

#: Pi 的 Node 版本下限（``package.json`` 的 ``engines``）。
_NODE_MIN = (22, 19)

#: 隔离家里的配置文件名（与 Pi 的 ``<agent-dir>`` 布局一致）。
_MODELS_FILE = "models.json"
_SETTINGS_FILE = "settings.json"
_MCP_FILE = "mcp.json"
_SYSTEM_FILE = "SYSTEM.md"
_APPEND_SYSTEM_FILE = "APPEND_SYSTEM.md"

#: 会话 JSONL 落在隔离家里，避免不同对话串会话。
_SESSIONS_SUBDIR = "sessions"

#: 平台写入 ``models.json`` 时使用的 provider 名与密钥环境变量。
_PROVIDER_KEY = "coda"
_API_KEY_ENV = "PI_CODA_API_KEY"

#: Pi 支持的 wire 协议（``models.json`` 的 ``api`` 字段）。
_GATEWAY_APIS = (
    "openai-completions",
    "openai-responses",
    "anthropic-messages",
    "google-generative-ai",
)

#: 平台默认上下文窗口 / 输出上限 / 原生压缩默认值（与 Pi 的 schema 默认值一致）。
_DEFAULT_CONTEXT_WINDOW = 128_000
_DEFAULT_MAX_OUTPUT = 16_384
_DEFAULT_RESERVE_TOKENS = 16_384
_DEFAULT_KEEP_RECENT_TOKENS = 20_000

#: 会话 id 只允许字母、数字、``.``、``_``、``-``，且首尾必须是字母或数字。
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")

#: Pi 的 MCP server 名只接受 ``[A-Za-z0-9_-]``；``-`` 与 ``_`` 视为同名。
_SERVER_NAME_ALLOWED = re.compile(r"[^A-Za-z0-9_-]+")


def config_dir() -> Path:
    """Pi 的真实配置目录。

    只用于扫描本机已有配置；**运行时**永远使用对话级隔离目录
    （``PI_CODING_AGENT_DIR`` 指向 ``ctx.home_dir``）。
    """
    override = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".pi" / "agent"


@lru_cache(maxsize=1)
def _node_version() -> tuple[int, int] | None:
    """本机 Node 的主次版本号；探测不到返回 ``None``。

    ``node --version`` 是毫秒级且只跑一次（``lru_cache``）；Node 不会在服务进程内
    被换掉，缓存到重启足够。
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


def _read_json(path: Path) -> dict[str, Any]:
    """读取 JSON 配置；缺失 / 损坏 / 非对象一律当作空字典（只读扫描不得抛错）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_text(path: Path, content: str) -> None:
    """写配置文件并收紧权限（可能含密钥或人格）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o600)


def _remove(path: Path) -> None:
    """删除上一轮残留；删不掉也不影响本轮（文件可能被系统占用）。"""
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def _positive_int(value: Any, default: int) -> int:
    """取正整数配置；非法值回落到默认值。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, float):
        value = int(value)
    if isinstance(value, int) and value > 0:
        return value
    return default


def _server_slug(raw: str, used: set[str]) -> str | None:
    """把平台 slug 再按 Pi 的规则清洗，并避免 ``-`` / ``_`` 归一后重名。"""
    text = _SERVER_NAME_ALLOWED.sub("-", (raw or "").strip()).strip("-._")
    if not text:
        return None
    base = text[:64]
    slug = base
    index = 2
    while slug.replace("_", "-").lower() in used:
        slug = f"{base[:60]}-{index}"
        index += 1
    used.add(slug.replace("_", "-").lower())
    return slug


def _render_mcp_config(
    servers: Iterable[McpServerSpec], notes: list[str]
) -> tuple[str, dict[str, str]]:
    """把分配到的 MCP 服务器写成 Pi 的 ``mcp.json``（强制 ``exposure=direct``）。

    Pi 默认 ``codemode`` 暴露，工具不会直接声明给模型；平台分配的是小集合，
    直接声明更可预期。旧 SSE 传输 Pi 不支持，跳过并提示。
    """
    entries: dict[str, dict[str, Any]] = {}
    mounted: dict[str, str] = {}
    used: set[str] = set()
    for spec in servers:
        if spec.transport == "sse":
            notes.append(f"MCP 服务器「{spec.name}」使用旧 SSE 传输，Pi 不支持，已跳过")
            continue
        slug = _server_slug(spec.slug or spec.name, used)
        if slug is None:
            notes.append(f"MCP 服务器「{spec.name}」的名字无法写成 Pi 的配置键，已跳过")
            continue
        if spec.transport == "stdio":
            entry: dict[str, Any] = {
                "command": spec.command or "",
                "args": list(spec.args),
            }
            if spec.env:
                entry["env"] = dict(spec.env)
        else:
            entry = {"type": "http", "url": spec.url or ""}
            if spec.headers:
                entry["headers"] = dict(spec.headers)
        entry["exposure"] = "direct"
        if spec.description:
            entry["description"] = spec.description
        entries[slug] = entry
        mounted[spec.slug] = slug
    text = json.dumps({"mcpServers": entries}, ensure_ascii=False, indent=2) + "\n"
    return text, mounted


def _content_text(content: Any, block_type: str) -> str:
    """从 Pi 的 message.content 里拼出指定块的正文。"""
    if isinstance(content, str):
        return content if block_type == "text" else ""
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") != block_type:
            continue
        value = block.get("text") if block_type == "text" else block.get("thinking")
        if isinstance(value, str) and value:
            parts.append(value)
    return "".join(parts)


@register_agent
class PiAgent(AgentDefinition):
    id = "pi"
    name = "Pi Coding Agent"
    vendor = "Earendil Works"
    description = (
        "Earendil Works 的终端编码智能体 Pi：JSON 事件流、会话续接、原生人格，"
        "技能与 MCP 严格仅分配；自定义网关写进隔离目录的 models.json。"
    )
    runtime = Runtime.CLI
    executable = _BINARY
    provisioner = RuntimeProvisioner(
        manager="npm",
        package=_PACKAGE,
        #: 官方 README 明确要求 ``--ignore-scripts``：Pi 的正常安装不需要生命周期
        #: 脚本，关掉可以少一层供应链风险。
        install_argv=npm_install_argv(
            _PACKAGE, bin_name=_BINARY, extra_args=("--ignore-scripts",)
        ),
        update_argv=npm_install_argv(
            _PACKAGE, bin_name=_BINARY, latest=True, extra_args=("--ignore-scripts",)
        ),
        uninstall_argv=npm_cli("uninstall", "-g", _PACKAGE),
        latest_argv=npm_cli("view", _PACKAGE, "version"),
        prepare_argv=npm_prepare_argv(_PACKAGE),
        homepage="https://pi.dev",
        note=(
            "Pi 需要 Node.js ≥ 22.19。安装 / 更新走 npm；官方登录态不共享，"
            "第一次使用请先在智能体里绑定一个 OpenAI / Anthropic / Gemini 兼容网关。"
        ),
    )
    #: 网关密钥经框架合并进子进程 env，``models.json`` 只引用变量名。
    api_key_env = _API_KEY_ENV
    #: 地址写进 ``models.json``，不走环境变量。
    base_url_env = None
    #: Pi 没有单一官方端点；官方登录态 P0 不共享，因此不播种官方网关。
    default_gateway = None
    default_model = None
    protocol = "openai"
    #: Pi 的 usage 是 ``input / output / cacheRead / cacheWrite`` 分离形状。
    usage_protocol = PROTOCOL_PI
    default_auth_style = "bearer"
    docs_url = "https://pi.dev"
    logo = "/icons/kernels/pi.svg"
    logo_style = "image"
    capabilities = Capabilities(
        streaming=True,
        sessions=True,
        native_system_prompt=True,
        tools=True,
        mcp=True,
        permission_modes=False,
        working_directory=True,
        skills=True,
        # models.json 的 baseUrl 可以指向记录网关（Bearer 密钥已验证），
        # 前提是 gateway_api 与网关协议一致。
        recording_gateway=True,
    )
    config_fields = (
        ConfigField(
            "system_prompt_mode",
            "人格注入方式",
            FieldType.SELECT,
            default="append",
            options=[
                {"value": "append", "label": "追加到 Pi 原有系统提示词之后"},
                {"value": "replace", "label": "完全替换系统提示词"},
            ],
            help=(
                "默认追加：替换会冲掉 Pi 自带的工具说明与安全约束，容易让工具调用退化。"
            ),
        ),
        ConfigField(
            "gateway_api",
            "网关协议",
            FieldType.SELECT,
            default="openai-completions",
            options=[
                {"value": "openai-completions", "label": "OpenAI Chat Completions"},
                {"value": "openai-responses", "label": "OpenAI Responses"},
                {"value": "anthropic-messages", "label": "Anthropic Messages"},
                {"value": "google-generative-ai", "label": "Google Generative AI"},
            ],
            help=(
                "写进 models.json 的 api 字段，必须与所绑网关的协议一致；"
                "选错会表现为鉴权失败或路径 404。"
            ),
        ),
        ConfigField(
            "thinking_level",
            "思考级别",
            FieldType.SELECT,
            options=[
                {"value": "off", "label": "off · 关闭思考"},
                {"value": "minimal", "label": "minimal"},
                {"value": "low", "label": "low"},
                {"value": "medium", "label": "medium（Pi 默认）"},
                {"value": "high", "label": "high"},
                {"value": "xhigh", "label": "xhigh"},
                {"value": "max", "label": "max"},
            ],
            help="对应 --thinking；留空使用 Pi 的默认级别（medium）。",
        ),
        ConfigField(
            "tools",
            "工具白名单",
            FieldType.STRING_LIST,
            advanced=True,
            placeholder="例如 read,bash,edit,write",
            help=(
                "对应 --tools。注意：Pi 会保留 MCP 工具，除非某一项以 mcp__ 开头；"
                "要连 MCP 一起收窄请用「排除工具」。"
            ),
        ),
        ConfigField(
            "exclude_tools",
            "排除工具",
            FieldType.STRING_LIST,
            advanced=True,
            placeholder="例如 bash",
            help="对应 --exclude-tools；对内置工具与 MCP 工具同时生效。",
        ),
        ConfigField(
            "auto_compaction",
            "原生自动压缩",
            FieldType.BOOLEAN,
            default=True,
            help=(
                "写 settings.json 的 compaction.enabled。关闭后平台压缩是唯一的压缩；"
                "开启时两者共用同一窗口上限，避免面板没超、Pi 先压。"
            ),
        ),
        ConfigField(
            "load_context_files",
            "加载 AGENTS.md / CLAUDE.md",
            FieldType.BOOLEAN,
            default=True,
            help="关闭时加 --no-context-files；默认允许 Pi 自己读取工作目录的规则文件。",
        ),
        ConfigField(
            "max_output_tokens",
            "最大输出 token",
            FieldType.NUMBER,
            default=_DEFAULT_MAX_OUTPUT,
            advanced=True,
            help="写 models.json 的 maxTokens。",
        ),
        ConfigField("extra_args", "额外命令行参数", FieldType.STRING_LIST, advanced=True),
        ConfigField("env", "环境变量", FieldType.KEYVALUE, advanced=True, group="env"),
    )

    # -- 元数据 --------------------------------------------------------------

    def provisioning_note(self) -> str | None:
        """Node 版本达标时不再常驻「需要 Node.js ≥ 22.19」的提醒。"""
        version = _node_version()
        if version is not None and version >= _NODE_MIN:
            return None
        return self.provisioner.note if self.provisioner is not None else None

    # -- 技能 ----------------------------------------------------------------

    def skill_roots(self) -> list[SkillRoot]:
        """本内核声明式技能根：``<agent-dir>/skills`` 与 ``~/.agents/skills``。

        只用于扫描本机已有技能；运行期 ``--no-skills`` 关掉自动发现，
        仅通过 ``--skill <隔离家>/skills`` 加载平台分配到的技能。
        """
        root = config_dir()
        return [
            SkillRoot(str(root / "skills"), source_kind="user"),
            SkillRoot(str(Path.home() / ".agents" / "skills"), source_kind="user"),
        ]

    def discover_skills(self) -> list[SkillSpec]:
        return scan_skill_roots(self.skill_roots(), type_id=self.id)

    def skill_mount(self, ctx: AgentContext) -> SkillMount:
        """严格仅分配：分配到的技能落进 ``<隔离家>/skills``。

        不携带用户的 ``settings.json`` / ``models.json``：平台要的是确定性配置，
        本机默认值不应该偷偷生效。
        """
        notes: list[str] = []
        if ctx.workspace_dir:
            extra = Path(ctx.workspace_dir) / ".pi" / "skills"
            if extra.is_dir() and any(extra.iterdir()):
                notes.append(
                    f"工作目录自带的 {extra} 默认会被 --no-approve 忽略，"
                    "这些技能不在智能体分配范围内"
                )
        return SkillMount(
            home_name="pi-home",
            skills_subdir="skills",
            notes=notes,
        )

    # -- MCP -----------------------------------------------------------------

    def discover_mcp_servers(self) -> list[McpServerSpec]:
        """扫描用户级 ``<agent-dir>/mcp.json``（只读、尽力而为）。"""
        return parse_json_servers(
            _read_json(config_dir() / _MCP_FILE),
            type_id=self.id,
            source_kind="user",
        )

    def mcp_mount(self, ctx: AgentContext) -> McpMount:
        """把分配到的服务器写成隔离家根目录的 ``mcp.json``。

        ``--no-approve`` 让项目级 ``.pi/mcp.json`` 不生效；用户级配置只来自
        这个隔离家，因此天然做到「只认平台分配」。
        """
        notes: list[str] = []
        if ctx.workspace_dir:
            project = Path(ctx.workspace_dir) / ".pi" / _MCP_FILE
            if project.is_file():
                notes.append(
                    f"工作目录自带的 {project} 默认会被 --no-approve 忽略，"
                    "本次运行只认平台分配到的服务器"
                )
        text, mounted = _render_mcp_config(ctx.mcp_servers, notes)
        return McpMount(
            home_name="pi-home",
            files={_MCP_FILE: text},
            notes=notes,
            mounted_names=mounted,
        )

    def mcp_compatibility(
        self,
        transport: str,
        auth_mode: str,
        *,
        bridge_context: McpBridgeContext | None = None,
    ) -> McpCompatibility:
        """Pi 支持 stdio / Streamable HTTP 的共享与无鉴权连接；旧 SSE 明确不支持。"""
        base = super().mcp_compatibility(transport, auth_mode)
        if base.status == "unsupported":
            return base
        if bridge_context is not None:
            return McpCompatibility(
                "unknown",
                "Pi 尚未验证本机受管 HTTP 入口",
            )
        return declared_mcp_compatibility(
            self.name,
            transport,
            auth_mode,
            shared_supported=("stdio", "http"),
            shared_unsupported=("sse",),
            identity_supported=(),
            shared_unsupported_reason=(
                "Pi 不支持旧 SSE 传输，可改用服务商提供的 Streamable HTTP 地址。"
            ),
            identity_reason=(
                f"Pi 还没有验证过「{transport} + 独立身份」的组合"
            ),
        )

    # -- 构造启动命令 --------------------------------------------------------

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        options = ctx.options
        argv: list[str] = [self.executable or _BINARY, "--mode", "json"]

        thinking = options.get("thinking_level")
        if thinking:
            argv += ["--thinking", str(thinking)]

        tools = [str(item) for item in as_list(options.get("tools") or [])]
        if tools:
            argv += ["--tools", ",".join(tools)]
        exclude_tools = [
            str(item) for item in as_list(options.get("exclude_tools") or [])
        ]
        if exclude_tools:
            argv += ["--exclude-tools", ",".join(exclude_tools)]

        home = Path(ctx.home_dir) if ctx.home_dir else None

        # 技能严格仅分配：关掉自动发现，只显式加载隔离家里的技能目录。
        argv.append("--no-skills")
        if not ctx.auxiliary and home is not None:
            skills_dir = home / "skills"
            if skills_dir.is_dir() and any(skills_dir.iterdir()):
                argv += ["--skill", str(skills_dir)]

        # 扩展：只保留内置 MCP，关掉用户 / 项目扩展；模板与项目信任一并收口。
        argv += ["--no-extensions", "-e", "builtin:mcp"]
        argv.append("--no-prompt-templates")
        argv.append("--no-approve")
        if not truthy(options.get("load_context_files", True)):
            argv.append("--no-context-files")

        if ctx.session_id and _SESSION_ID_RE.match(ctx.session_id):
            argv += ["--session-id", ctx.session_id]

        if ctx.auxiliary:
            # 平台内部一次性调用：不落会话、不挂 MCP、不给工具。
            argv += ["--no-tools", "--no-mcp", "--no-session"]

        argv += [str(item) for item in as_list(options.get("extra_args") or [])]

        env = self.effective_env(ctx)
        if home is not None:
            # 隔离键：配置、会话、技能、MCP 全部跟着这个家走，不读真实 ~/.pi/agent。
            env["PI_CODING_AGENT_DIR"] = str(home)
            env["PI_CODING_AGENT_SESSION_DIR"] = str(home / _SESSIONS_SUBDIR)
        env.setdefault("PI_OFFLINE", "1")
        env.setdefault("CI", "1")

        if home is not None:
            self._sync_system_prompt(home, ctx, options)
            self._sync_models_json(home, ctx, options)
            self._sync_settings_json(home, ctx, options)

        return Invocation(argv=argv, env=env, cwd=ctx.workspace_dir, stdin=ctx.prompt)

    # -- 隔离家配置 ----------------------------------------------------------

    def _sync_system_prompt(
        self, home: Path, ctx: AgentContext, options: dict[str, Any]
    ) -> None:
        """按模式写 ``APPEND_SYSTEM.md`` / ``SYSTEM.md``，并清掉另一种。

        写文件而不是拼 argv：不会碰 Windows 的 32KB 命令行上限，也不会把长人格
        放进进程列表。``ctx.system_prompt`` 为空时两个都删，避免上一轮残留。
        """
        append_file = home / _APPEND_SYSTEM_FILE
        replace_file = home / _SYSTEM_FILE
        if not ctx.system_prompt:
            _remove(append_file)
            _remove(replace_file)
            return
        if (options.get("system_prompt_mode") or "append") == "replace":
            _write_text(replace_file, ctx.system_prompt)
            _remove(append_file)
        else:
            _write_text(append_file, ctx.system_prompt)
            _remove(replace_file)

    def _sync_models_json(
        self, home: Path, ctx: AgentContext, options: dict[str, Any]
    ) -> None:
        """把平台网关写进 ``models.json``；没有网关 / 密钥 / 模型时清掉残留。

        密钥用 ``$PI_CODA_API_KEY`` 引用进程环境变量，明文不落盘。
        """
        target = home / _MODELS_FILE
        model = ctx.model or self.default_model
        if not (ctx.gateway_url and ctx.api_key and model):
            _remove(target)
            return

        api = str(options.get("gateway_api") or "openai-completions")
        if api not in _GATEWAY_APIS:
            api = "openai-completions"

        provider: dict[str, Any] = {
            "name": "Coda",
            "baseUrl": ctx.gateway_url.rstrip("/"),
            "api": api,
            "apiKey": f"${_API_KEY_ENV}",
            # Bearer 是 Pi 的默认；x-api-key 风格显式写头，兼容非 Anthropic 网关。
            "authHeader": ctx.auth_style != "x-api-key",
            "models": [
                {
                    "id": model,
                    "name": model,
                    "contextWindow": _positive_int(
                        ctx.context_limit_tokens, _DEFAULT_CONTEXT_WINDOW
                    ),
                    "maxTokens": _positive_int(
                        options.get("max_output_tokens"), _DEFAULT_MAX_OUTPUT
                    ),
                    "input": ["text", "image"],
                    "reasoning": True,
                    "cost": {
                        "input": 0,
                        "output": 0,
                        "cacheRead": 0,
                        "cacheWrite": 0,
                    },
                }
            ],
        }
        if ctx.auth_style == "x-api-key":
            provider["headers"] = {"x-api-key": f"${_API_KEY_ENV}"}
        payload = {"providers": {_PROVIDER_KEY: provider}}

        try:
            _write_text(
                target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            )
        except OSError as exc:
            # 静默失败会让这次运行报一个看不懂的鉴权错误；直接说明原因。
            raise RuntimeError(f"无法写入 Pi 的 models.json（{target}）：{exc}") from exc

    def _sync_settings_json(
        self, home: Path, ctx: AgentContext, options: dict[str, Any]
    ) -> None:
        """写默认 provider / 模型与原生压缩参数；没有网关时清掉旧默认值。"""
        target = home / _SETTINGS_FILE
        data = _read_json(target)
        model = ctx.model or self.default_model

        if ctx.gateway_url and ctx.api_key and model:
            data["defaultProvider"] = _PROVIDER_KEY
            data["defaultModel"] = model
        else:
            # 上一轮可能绑过网关：不清理会继续打旧地址 / 旧模型。
            data.pop("defaultProvider", None)
            data.pop("defaultModel", None)

        data["compaction"] = {
            "enabled": truthy(options.get("auto_compaction", True)),
            "reserveTokens": self._reserve_tokens(ctx),
            "keepRecentTokens": _DEFAULT_KEEP_RECENT_TOKENS,
        }

        try:
            _write_text(
                target, json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            )
        except OSError as exc:
            raise RuntimeError(f"无法写入 Pi 的 settings.json（{target}）：{exc}") from exc

    @staticmethod
    def _reserve_tokens(ctx: AgentContext) -> int:
        """原生压缩的预留 token：``max(0, 上限 - 触发阈值)``。

        与平台共用同一个上下文口径，避免「面板说没超、Pi 却提前压」。
        """
        limit = ctx.context_limit_tokens
        trigger = ctx.context_trigger_tokens
        if (
            isinstance(limit, int)
            and not isinstance(limit, bool)
            and isinstance(trigger, int)
            and not isinstance(trigger, bool)
            and limit > 0
            and trigger > 0
        ):
            return max(0, limit - trigger)
        return _DEFAULT_RESERVE_TOKENS

    # -- 解析输出 ------------------------------------------------------------

    def parse_line(self, line: str, run: AgentRun) -> Iterable[AgentEvent]:
        text = line.strip()
        if not text:
            return
        if not text.startswith("{"):
            yield log(text, "debug")
            return
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            yield log(text, "debug")
            return
        if not isinstance(payload, dict):
            yield log(text, "debug")
            return
        yield from self._dispatch(payload, run)

    def _dispatch(
        self, payload: dict[str, Any], run: AgentRun
    ) -> Iterable[AgentEvent]:
        state = run.state
        state.setdefault("assistant", {"text": False, "thinking": False})
        state.setdefault("seen_tool_calls", set())
        state.setdefault("seen_tool_results", set())

        kind = payload.get("type")

        if kind == "session":
            if not state.get("session_emitted"):
                state["session_emitted"] = True
                session_id = str(payload.get("id") or "").strip()
                if session_id:
                    yield session(session_id)
            return

        if kind == "message_start":
            message = payload.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                state["assistant"] = {"text": False, "thinking": False}
            return

        if kind == "message_update":
            event = payload.get("assistantMessageEvent")
            if not isinstance(event, dict):
                return
            event_type = event.get("type")
            if event_type == "text_delta":
                delta = event.get("delta")
                if isinstance(delta, str) and delta:
                    state["assistant"]["text"] = True
                    yield text_delta(delta)
            elif event_type == "thinking_delta":
                delta = event.get("delta")
                if isinstance(delta, str) and delta:
                    state["assistant"]["thinking"] = True
                    yield thinking_delta(delta)
            return

        if kind == "message_end":
            yield from self._message_end(payload, run)
            return

        if kind == "tool_execution_start":
            call_id = str(payload.get("toolCallId") or "").strip() or None
            seen_calls = state["seen_tool_calls"]
            if call_id and call_id in seen_calls:
                return
            if call_id:
                seen_calls.add(call_id)
            name = str(payload.get("toolName") or "tool")
            args = payload.get("args")
            if isinstance(args, dict):
                yield tool_call(name, call_id, **args)
            else:
                yield tool_call(name, call_id, arguments=args)
            return

        if kind == "tool_execution_end":
            call_id = str(payload.get("toolCallId") or "").strip() or None
            result = payload.get("result")
            content = result.get("content") if isinstance(result, dict) else result
            if call_id:
                state["seen_tool_results"].add(call_id)
            yield tool_result(
                call_id,
                flatten_content(content),
                bool(payload.get("isError")),
            )
            return

        if kind == "compaction_end":
            result = payload.get("result")
            if isinstance(result, dict):
                yield context_compacted(
                    trigger=payload.get("reason"),
                    pre_tokens=result.get("tokensBefore"),
                    post_tokens=result.get("estimatedTokensAfter"),
                )
            elif payload.get("aborted"):
                yield log("Pi 原生压缩被中止", "warn")
            elif payload.get("errorMessage"):
                yield log(f"Pi 原生压缩失败：{payload.get('errorMessage')}", "warn")
            return

        if kind == "auto_retry_start":
            attempt = payload.get("attempt")
            total = payload.get("maxAttempts")
            reason = payload.get("errorMessage") or "未知错误"
            yield log(f"Pi 自动重试（{attempt}/{total}）：{reason}", "warn")
            return

        if kind == "auto_retry_end":
            if payload.get("success") is False:
                reason = payload.get("finalError") or "自动重试最终失败"
                yield log(f"Pi 自动重试失败：{reason}", "warn")
            return

        if kind == "extension_error":
            detail = payload.get("error") or "未知扩展错误"
            yield log(f"Pi 扩展异常：{detail}", "warn")
            return

        if kind == "agent_end" and payload.get("willRetry"):
            yield log("Pi 本轮结束，但还会自动恢复 / 重试", "warn")
            return

        # agent_start / turn_start / turn_end / agent_settled / queue_update 等：
        # JSON 模式由进程收尾，无需额外事件；前向兼容，静默忽略。
        return

    def _message_end(
        self, payload: dict[str, Any], run: AgentRun
    ) -> Iterable[AgentEvent]:
        message = payload.get("message")
        if not isinstance(message, dict):
            return
        role = message.get("role")

        if role == "assistant":
            usage = message.get("usage")
            if isinstance(usage, dict) and usage:
                # 原始小票原样上报；运行层按 PROTOCOL_PI 归一化。
                yield usage_raw(usage)
                tokens = context_tokens(usage, protocol=PROTOCOL_PI)
                if tokens > 0:
                    yield context_usage(tokens)

            state = run.state.get("assistant") or {"text": False, "thinking": False}
            content = message.get("content")
            if not state.get("text"):
                body = _content_text(content, "text")
                if body:
                    yield text_delta(body)
            if not state.get("thinking"):
                thinking = _content_text(content, "thinking")
                if thinking:
                    yield thinking_delta(thinking)
            run.state["assistant"] = {"text": False, "thinking": False}

            stop_reason = message.get("stopReason")
            if stop_reason == "error":
                yield error(
                    str(message.get("errorMessage") or "Pi 模型请求失败")
                )
            elif stop_reason == "aborted":
                # 中止是用户 / 运行层的主动行为，不标成整轮失败。
                yield log("Pi 本轮已中止", "warn")
            return

        if role == "toolResult":
            call_id = str(
                message.get("toolCallId") or message.get("tool_call_id") or ""
            ).strip() or None
            seen = run.state.setdefault("seen_tool_results", set())
            if call_id and call_id in seen:
                return
            if call_id:
                seen.add(call_id)
            yield tool_result(
                call_id,
                flatten_content(message.get("content")),
                bool(message.get("isError")),
            )
            return
