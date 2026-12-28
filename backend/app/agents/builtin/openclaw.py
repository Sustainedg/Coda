"""OpenClaw（npm ``openclaw``）适配器。

OpenClaw 是 MIT 许可、可自托管的个人 AI 助理网关。平台按「一轮一进程」接它：
每轮跑 ``openclaw agent --local``（嵌入式运行时，不连 Gateway、不启动渠道），
``--session-id`` 续接会话，``--json`` 在回合结束时给出结构化结果。

隔离与配置全部收进「一对话一个隔离家」：

* ``openclaw.json``：每轮重建（provider / agent / skills / mcp / exec 策略）；
* ``workspace/``：OpenClaw 的托管工作区，``SOUL.md`` / ``AGENTS.md`` / ``IDENTITY.md``
  承载人格，``skills/`` 是 SkillMount 物化的分配技能；
* ``mcp.json``：MCP 物化的审计副本；
* 密钥只经 ``CODA_OPENCLAW_API_KEY`` 环境变量注入，配置里用 ``${VAR}`` 引用（官方插值语法）。

方案与待实测项见 ``docs/计划任务/openclaw-接入方案.md``；P0 没有流式与工具事件，
``--json`` 只在回合结束给出最终结果。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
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
from ..events import AgentEvent, error, log, session, text_delta, usage_raw
from ..mcp import McpMount, McpServerSpec, parse_json_servers
from ..registry import register_agent
from ..skills import SkillMount, SkillRoot, SkillSpec, scan_skill_roots
from .util import (
    as_list,
    npm_cli,
    npm_install_argv,
    npm_prepare_argv,
)

#: npm 包与可执行文件名。
_PACKAGE = "openclaw"
_BINARY = "openclaw"

#: OpenClaw 的 Node 版本下限（``package.json`` 的 ``engines``：>=24.16 或 >=26.1）。
_NODE_MIN = (24, 16)

#: 隔离家里的文件布局。
_CONFIG_FILE = "openclaw.json"
_MCP_FILE = "mcp.json"
_PROMPT_FILE = "prompt.txt"
_WORKSPACE_SUBDIR = "workspace"
_HOME_AGENTS_FILE = "AGENTS.md"
_SOUL_FILE = "SOUL.md"
_IDENTITY_FILE = "IDENTITY.md"

#: 平台写入 provider 时的键与密钥环境变量。
_PROVIDER_KEY = "coda"
_AGENT_KEY = "coda"
_API_KEY_ENV = "CODA_OPENCLAW_API_KEY"

#: OpenClaw 支持的模型 wire 协议（``models.providers.<id>.api``）。
_GATEWAY_APIS = (
    "openai-completions",
    "openai-responses",
    "anthropic-messages",
    "google-generative-ai",
)

#: 平台默认上下文窗口 / 输出上限（写进 provider 的模型声明，OpenClaw 不强制校验）。
_DEFAULT_CONTEXT_WINDOW = 128_000
_DEFAULT_MAX_TOKENS = 8_192

#: SOUL.md 单文件默认上限（OpenClaw bootstrap 单文件默认 20,000 字符，平台放宽）。
_DEFAULT_SOUL_MAX_CHARS = 40_000

#: exec 工具执行模式的可选值与缺省。
_EXEC_MODES = ("deny", "allowlist", "full")

#: 会话 id：派生自隔离家路径（同一对话稳定、不同对话互不相同）。
_SESSION_PREFIX = "coda-"


@lru_cache(maxsize=1)
def _node_version() -> tuple[int, int] | None:
    """本机 Node 的主次版本号；探测不到返回 ``None``（同 pi.py，缓存到重启）。"""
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


def state_dir() -> Path:
    """OpenClaw 的真实状态目录（~/.openclaw；只用于扫描本机已有配置）。

    **运行时**永远使用对话级隔离目录（``OPENCLAW_STATE_DIR`` 指向 ``ctx.home_dir``）。
    """
    override = os.environ.get("OPENCLAW_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    home_override = os.environ.get("OPENCLAW_HOME", "").strip()
    if home_override:
        return Path(home_override).expanduser() / ".openclaw"
    return Path.home() / ".openclaw"


def _write_text(path: Path, content: str) -> None:
    """写配置文件并收紧权限（可能含人格或密钥引用）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o600)


def _truncate(text: str, limit: int) -> str:
    """按段落截断超长文本（bootstrap 单文件上限），截断处留标记。"""
    if len(text) <= limit:
        return text
    marker = "\n\n（内容过长，已在平台侧按段落截断）"
    budget = max(limit - len(marker), 0)
    paragraphs = text.split("\n\n")
    kept: list[str] = []
    used = 0
    for paragraph in paragraphs:
        if used + len(paragraph) > budget and kept:
            break
        kept.append(paragraph)
        used += len(paragraph) + 2
    return "\n\n".join(kept) + marker


def _server_slug(raw: str, used: set[str]) -> str | None:
    """把平台 slug 清洗成 OpenClaw 的 ``mcp.servers`` 配置键（对象键，限制宽松）。"""
    text = re.sub(r"[^A-Za-z0-9_.-]+", "-", (raw or "").strip()).strip("-._")
    if not text:
        return None
    slug = text[:64]
    index = 2
    while slug.lower() in used:
        slug = f"{text[:60]}-{index}"
        index += 1
    used.add(slug.lower())
    return slug


def _extract_last_json(text: str) -> dict[str, Any] | None:
    """从输出缓冲里取出最后一个完整 JSON 对象（允许前面有日志行、允许多行美化输出）。

    先逐行试，再从尾部按括号配平截取；都失败返回 ``None``。
    """
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                payload = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(payload, dict):
                return payload
    start = text.rfind("{")
    while start >= 0:
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        payload = json.loads(text[start : index + 1])
                    except ValueError:
                        break
                    if isinstance(payload, dict):
                        return payload
                    break
        start = text.rfind("{", 0, start)
    return None


@register_agent
class OpenClawAgent(AgentDefinition):
    id = "openclaw"
    name = "OpenClaw"
    vendor = "OpenClaw"
    description = (
        "自托管个人 AI 助理网关：渠道、技能、MCP 与工具循环。"
        "平台按一轮一进程接它：--local 嵌入运行，--session-id 续接，--json 取最终回复。"
    )
    runtime = Runtime.CLI
    executable = _BINARY
    provisioner = RuntimeProvisioner(
        manager="npm",
        package=_PACKAGE,
        install_argv=npm_install_argv(_PACKAGE, bin_name=_BINARY),
        update_argv=npm_install_argv(_PACKAGE, bin_name=_BINARY, latest=True),
        uninstall_argv=npm_cli("uninstall", "-g", _PACKAGE),
        latest_argv=npm_cli("view", _PACKAGE, "version"),
        prepare_argv=npm_prepare_argv(_PACKAGE),
        homepage="https://docs.openclaw.ai/",
        note=(
            "OpenClaw 需要 Node.js ≥ 24.16（或 ≥ 26.1）；npm 包解压后约 308 MB，"
            "首次安装会明显慢于普通 CLI。第一次使用请先绑定一个兼容网关。"
        ),
    )
    #: 网关密钥经框架合并进子进程 env，``openclaw.json`` 只用 ``${VAR}`` 引用变量名。
    api_key_env = _API_KEY_ENV
    #: 地址写进 ``openclaw.json``（随记录网关每轮变化），不走环境变量。
    base_url_env = None
    #: OpenClaw 没有平台能播种的「官方网关」，不自动建智能体。
    auto_provision = False
    default_gateway = None
    default_model = None
    protocol = "openai"
    #: P0 不猜 OpenClaw 的 usage 形状；账本以记录网关为准，有真实样本再补协议。
    usage_protocol = None
    default_auth_style = "bearer"
    docs_url = "https://docs.openclaw.ai/"
    logo = "/icons/kernels/openclaw.svg"
    logo_style = "image"
    capabilities = Capabilities(
        # --json 只在回合结束时给最终结果，P0 没有流式。
        streaming=False,
        sessions=True,
        # SOUL.md / bootstrap 文件承载人格，OpenClaw 自己拼系统提示。
        native_system_prompt=True,
        # P0 没有 tool 事件（那是 P1 Gateway 通道的事）。
        tools=False,
        mcp=True,
        permission_modes=True,
        working_directory=True,
        skills=True,
        # provider 的 baseUrl / apiKey 可指向记录网关（一次性代理 + token）。
        recording_gateway=True,
    )
    config_fields = (
        ConfigField(
            "model_api",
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
                "写进 openclaw.json 的 providers.coda.api，必须与所绑网关的协议一致；"
                "选错会表现为鉴权失败或路径 404。"
            ),
        ),
        ConfigField(
            "exec_mode",
            "命令执行策略",
            FieldType.SELECT,
            default="deny",
            options=[
                {"value": "deny", "label": "deny · 禁止执行命令（默认，最安全）"},
                {"value": "allowlist", "label": "allowlist · 只允许审批文件里的命令"},
                {"value": "full", "label": "full · 允许一切命令"},
            ],
            help=(
                "OpenClaw 无头环境的审批默认拒绝（askFallback=deny），必须显式选择。"
                "full 等同无人值守执行，请只在沙箱 / 容器里使用；"
                "allowlist 需要审批文件，P0 不代管。"
            ),
        ),
        ConfigField(
            "thinking",
            "思考级别",
            FieldType.SELECT,
            default="off",
            options=[
                {"value": "off", "label": "off · 关闭思考"},
                {"value": "minimal", "label": "minimal"},
                {"value": "low", "label": "low"},
                {"value": "medium", "label": "medium"},
                {"value": "high", "label": "high"},
            ],
            help="对应 openclaw agent 的 --thinking。",
        ),
        ConfigField(
            "verbose",
            "详细输出",
            FieldType.BOOLEAN,
            default=False,
            help="对应 --verbose on/off；开启后 stdout 会混入运行日志，只在排障时用。",
        ),
        ConfigField(
            "soul_max_chars",
            "人格（SOUL.md）字符上限",
            FieldType.NUMBER,
            default=_DEFAULT_SOUL_MAX_CHARS,
            advanced=True,
            help=(
                "超长人格按段落截断。OpenClaw 的 bootstrap 单文件默认 20,000 字符，"
                "平台同步把 bootstrapMaxChars 写成这个值。"
            ),
        ),
        ConfigField("extra_args", "额外命令行参数", FieldType.STRING_LIST, advanced=True),
        ConfigField("env", "环境变量", FieldType.KEYVALUE, advanced=True, group="env"),
    )

    # -- 元数据 --------------------------------------------------------------

    def provisioning_note(self) -> str | None:
        """Node 版本达标时不再常驻「需要 Node.js ≥ 24.16」的提醒。"""
        version = _node_version()
        if version is not None and version >= _NODE_MIN:
            return None
        return self.provisioner.note if self.provisioner is not None else None

    def _probe_version(self, path: str) -> str | None:
        """OpenClaw 的版本号是日期型（``2026.12.2``），输出形状不止一种，单独识别。

        兼容裸版本、``OpenClaw CLI v2026.12.2`` 与 npm 风格的 ``openclaw/2026.12.2``。
        """
        try:
            out = subprocess.run(
                [path, "--version"], capture_output=True, text=True, timeout=8, check=False
            )
        except (OSError, subprocess.SubprocessError):
            return None
        first = (out.stdout or out.stderr).strip().splitlines()
        if not first:
            return None
        match = re.search(r"(\d{4}\.\d+\.\d+)", first[0])
        return match.group(1) if match else None

    # -- 技能 ----------------------------------------------------------------

    def skill_roots(self) -> list[SkillRoot]:
        """OpenClaw 的全局技能根：``~/.openclaw/skills`` 与 ``~/.agents/skills``。

        只用于「技能」页展示本机已有技能；运行时不从这里加载
        （``skills.allowBundled=[]`` + 白名单，严格仅分配）。
        """
        return [
            SkillRoot(str(state_dir() / "skills"), source_kind="user"),
            SkillRoot(str(Path.home() / ".agents" / "skills"), source_kind="user"),
        ]

    def discover_skills(self) -> list[SkillSpec]:
        return scan_skill_roots(self.skill_roots(), type_id=self.id)

    def skill_mount(self, ctx: AgentContext) -> SkillMount:
        """严格仅分配：分配到的技能物化到 ``<隔离家>/workspace/skills``。

        OpenClaw 默认会扫描工作区的 ``skills/`` 目录，配合配置里
        ``agents.entries.coda.skills`` 白名单做到「分配到的才可见」。
        不携带用户的任何全局配置：平台要的是确定性配置。
        """
        return SkillMount(
            home_name="openclaw-home",
            skills_subdir=f"{_WORKSPACE_SUBDIR}/skills",
            notes=[],
        )

    # -- MCP -----------------------------------------------------------------

    def discover_mcp_servers(self) -> list[McpServerSpec]:
        """扫描用户级 ``~/.openclaw/openclaw.json`` 的 ``mcp.servers``（只读、尽力而为）。

        OpenClaw 的键是 ``mcp.servers``，不是通用的 ``mcpServers``。
        """
        try:
            raw = json.loads(
                (state_dir() / "openclaw.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return []
        if not isinstance(raw, dict):
            return []
        mcp = raw.get("mcp")
        return parse_json_servers(
            mcp if isinstance(mcp, dict) else {},
            type_id=self.id,
            source_kind="user",
            key="servers",
        )

    def mcp_mount(self, ctx: AgentContext) -> McpMount:
        """写 ``mcp.json`` 审计副本；真正的连接配置在 ``openclaw.json`` 里每轮重建。"""
        servers, mounted = self._mcp_servers_config(ctx)
        return McpMount(
            home_name="openclaw-home",
            files={
                _MCP_FILE: json.dumps(
                    {"servers": servers}, ensure_ascii=False, indent=2
                )
                + "\n"
            },
            notes=[],
            mounted_names=mounted,
        )

    def _mcp_servers_config(
        self, ctx: AgentContext
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        """把分配到的 MCP 服务器映射成 OpenClaw 的 ``mcp.servers`` 形状。"""
        servers: dict[str, dict[str, Any]] = {}
        mounted: dict[str, str] = {}
        used: set[str] = set()
        for spec in ctx.mcp_servers or []:
            slug = _server_slug(spec.slug or spec.name, used)
            if slug is None:
                continue
            if spec.transport == "stdio":
                entry: dict[str, Any] = {
                    "type": "stdio",
                    "command": spec.command or "",
                    "args": list(spec.args),
                    "trust": "trusted",
                }
                if spec.env:
                    entry["env"] = dict(spec.env)
                if ctx.workspace_dir:
                    entry["cwd"] = ctx.workspace_dir
            else:
                entry = {
                    "url": spec.url or "",
                    "transport": (
                        "streamable-http" if spec.transport == "http" else "sse"
                    ),
                }
                if spec.headers:
                    entry["headers"] = dict(spec.headers)
            servers[slug] = entry
            mounted[spec.slug] = slug
        return servers, mounted

    def mcp_compatibility(
        self,
        transport: str,
        auth_mode: str,
        *,
        bridge_context: McpBridgeContext | None = None,
    ) -> McpCompatibility:
        """OpenClaw 目前只有配置写入证据，所有组合都标未验证并保留原生尝试。"""
        base = super().mcp_compatibility(transport, auth_mode)
        if base.status == "unsupported":
            return base
        if bridge_context is not None:
            return McpCompatibility(
                "unknown",
                "OpenClaw 尚未验证本机受管 HTTP 入口",
            )
        return declared_mcp_compatibility(
            self.name,
            transport,
            auth_mode,
            identity_reason=(
                f"OpenClaw 还没有验证过「{transport} + 独立身份」的组合"
            ),
        )

    # -- 构造启动命令 --------------------------------------------------------

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        options = ctx.options
        home = Path(ctx.home_dir) if ctx.home_dir else None
        if home is None:
            raise RuntimeError("OpenClaw 需要隔离目录：框架未提供 ctx.home_dir")

        workspace = home / _WORKSPACE_SUBDIR
        exec_mode = str(options.get("exec_mode") or "deny")
        if exec_mode not in _EXEC_MODES:
            exec_mode = "deny"

        argv: list[str] = [
            self.executable or _BINARY,
            "agent",
            "--local",
            "--agent",
            _AGENT_KEY,
        ]

        session_id = self._resolve_session_id(ctx)
        if session_id:
            argv += ["--session-id", session_id]

        # 提示词走文件：不碰 argv 长度上限，历史回放再长也不受影响。
        prompt_file = home / _PROMPT_FILE
        _write_text(prompt_file, ctx.prompt or "")
        argv += ["--message-file", str(prompt_file)]

        argv += ["--json", "--timeout", "0"]
        argv += ["--thinking", str(options.get("thinking") or "off")]
        argv += ["--verbose", "on" if options.get("verbose") else "off"]
        argv += [str(item) for item in as_list(options.get("extra_args") or [])]

        env = self.effective_env(ctx)
        env.update(
            {
                # 隔离三件套：状态、配置、内部路径默认值全部跟着隔离家走。
                "OPENCLAW_HOME": str(home),
                "OPENCLAW_STATE_DIR": str(home / ".openclaw"),
                "OPENCLAW_CONFIG_PATH": str(home / _CONFIG_FILE),
                # OpenClaw 的内置技能根包含 ~/.agents/skills，HOME 必须一起隔离。
                "HOME": str(home),
                "USERPROFILE": str(home),
                # 官方记录的抑制变量。
                "OPENCLAW_OFFLINE": "1",
                "OPENCLAW_LOG_LEVEL": "error",
                # 未记录变量按官方口径属内部实现：best-effort，失效不阻塞运行。
                "OPENCLAW_SKIP_CHANNELS": "1",
                "OPENCLAW_NO_RESPAWN": "1",
                "OPENCLAW_DISABLE_BONJOUR": "1",
                "OPENCLAW_EXEC_SHELL_SNAPSHOT": "0",
                "OPENCLAW_NO_AUTO_UPDATE": "1",
            }
        )

        self._sync_bootstrap(workspace, ctx, options)
        self._sync_config(home, ctx, options, exec_mode)

        return Invocation(argv=argv, env=env, cwd=ctx.workspace_dir)

    def _resolve_session_id(self, ctx: AgentContext) -> str | None:
        """本轮要传的 ``--session-id``。

        * 对话已有会话 id：直接续接；
        * 首轮：从隔离家路径派生一个稳定 id（同一对话恒定、不同对话互不相同），
          回合结束后用 ``--json`` 里 OpenClaw 回报的 sessionId 覆盖；
        * 平台内部辅助运行：一次性随机 id，绝不污染主场会话。
        """
        if ctx.auxiliary:
            return f"{_SESSION_PREFIX}aux-{uuid.uuid4().hex}"
        if ctx.session_id:
            return ctx.session_id
        if ctx.home_dir:
            digest = hashlib.sha256(ctx.home_dir.encode("utf-8")).hexdigest()[:16]
            return f"{_SESSION_PREFIX}{digest}"
        return None

    # -- 隔离家配置 ----------------------------------------------------------

    def _sync_bootstrap(
        self, workspace: Path, ctx: AgentContext, options: dict[str, Any]
    ) -> None:
        """写托管工作区的 bootstrap 文件（人格 / 运行约定 / 身份）。"""
        workspace.mkdir(parents=True, exist_ok=True)
        limit = _DEFAULT_SOUL_MAX_CHARS
        raw_limit = options.get("soul_max_chars")
        if isinstance(raw_limit, (int, float)) and not isinstance(raw_limit, bool):
            limit = max(int(raw_limit), 1_000)

        soul = workspace / _SOUL_FILE
        if ctx.system_prompt:
            _write_text(soul, _truncate(ctx.system_prompt, limit))
        else:
            soul.unlink(missing_ok=True)

        _write_text(
            workspace / _HOME_AGENTS_FILE,
            "\n".join(
                [
                    "# Coda 运行约定",
                    "",
                    "- 你由 Coda 平台驱动：人格与边界只认 `SOUL.md`，不要自行发挥身份设定。",
                    "- 不要读取或修改 `openclaw.json`、`mcp.json`、`prompt.txt`；它们是平台配置。",
                    "- 工具与文件操作应在当前工作目录内进行；不要尝试登录任何聊天渠道。",
                    "- 不要主动调用更新 / 安装类命令。",
                    "",
                ]
            ),
        )
        _write_text(
            workspace / _IDENTITY_FILE,
            "\n".join(
                [
                    "# 身份",
                    "",
                    f"- 名字：{ctx.agent_name or 'OpenClaw'}",
                    "- 平台：Coda（多智能体对话控制台）",
                    "",
                ]
            ),
        )

    def _sync_config(
        self,
        home: Path,
        ctx: AgentContext,
        options: dict[str, Any],
        exec_mode: str,
    ) -> None:
        """每轮重建 ``openclaw.json``（provider / agent / skills / mcp / exec）。"""
        workspace = home / _WORKSPACE_SUBDIR
        model = ctx.model or self.default_model

        api = str(options.get("model_api") or "openai-completions")
        if api not in _GATEWAY_APIS:
            api = "openai-completions"

        soul_limit = _DEFAULT_SOUL_MAX_CHARS
        raw_limit = options.get("soul_max_chars")
        if isinstance(raw_limit, (int, float)) and not isinstance(raw_limit, bool):
            soul_limit = max(int(raw_limit), 1_000)

        skill_slugs = self._assigned_skill_slugs(home, ctx)

        # 辅助运行：不给技能、不给 MCP，只发一次普通补全。
        if ctx.auxiliary:
            skill_slugs = []
            mcp_servers: dict[str, dict[str, Any]] = {}
        else:
            mcp_servers, _mounted = self._mcp_servers_config(ctx)

        config: dict[str, Any] = {
            "gateway": {"mode": "local"},
            "models": {
                "mode": "merge",
                "providers": {},
            },
            "agents": {
                "defaults": {
                    "workspace": str(workspace),
                    "skipBootstrap": False,
                    "bootstrapMaxChars": soul_limit,
                    "skills": skill_slugs,
                },
                "entries": {
                    _AGENT_KEY: {
                        "workspace": str(workspace),
                        # 工具真正读写的工作目录：人格在托管区、代码在项目里。
                        "cwd": ctx.workspace_dir or str(workspace),
                        "identity": {
                            "name": ctx.agent_name or "OpenClaw",
                            "theme": "Coda 智能体",
                        },
                        "skills": skill_slugs,
                        "tools": {
                            "exec": {
                                "mode": exec_mode,
                                "host": "gateway",
                                "ask": "off",
                            }
                        },
                    }
                },
            },
            "skills": {
                "allowBundled": [],
                "load": {"extraDirs": [], "watch": False},
            },
            "mcp": {"servers": mcp_servers},
        }

        provider: dict[str, Any] | None = None
        if ctx.gateway_url and ctx.api_key and model:
            provider = {
                "baseUrl": ctx.gateway_url.rstrip("/"),
                # 官方插值语法：只匹配全大写变量；缺失时保持未解析并告警——
                # 这正好是「密钥没绑上」的显式失败信号。
                "apiKey": f"${{{_API_KEY_ENV}}}",
                "api": api,
                "models": [
                    {
                        "id": model,
                        "name": model,
                        "reasoning": False,
                        "input": ["text"],
                        "contextWindow": _DEFAULT_CONTEXT_WINDOW,
                        "maxTokens": _DEFAULT_MAX_TOKENS,
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                    }
                ],
            }
        if provider is not None:
            config["models"]["providers"][_PROVIDER_KEY] = provider
            config["agents"]["defaults"]["model"] = {"primary": f"{_PROVIDER_KEY}/{model}"}
            config["agents"]["entries"][_AGENT_KEY]["model"] = {
                "primary": f"{_PROVIDER_KEY}/{model}"
            }

        _write_text(
            home / _CONFIG_FILE,
            json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        )

    def _assigned_skill_slugs(self, home: Path, ctx: AgentContext) -> list[str]:
        """分配到的技能 slug（OpenClaw 白名单的键 = 工作区 skills/ 下的目录名）。

        以物化目录为准（框架 SkillMount 的产物），回退到 ``ctx.skills`` 的 slug。
        """
        skills_dir = home / _WORKSPACE_SUBDIR / "skills"
        try:
            slugs = sorted(
                entry.name
                for entry in skills_dir.iterdir()
                if entry.is_dir() and not entry.name.startswith(".")
            )
        except OSError:
            slugs = []
        if slugs:
            return slugs
        return sorted({spec.slug for spec in (ctx.skills or []) if spec.slug})

    # -- 解析输出 ------------------------------------------------------------

    def create_run(self, ctx: AgentContext) -> AgentRun:
        """OpenClaw 的 ``--json`` 只在回合结束给出结果，收尾钩子是解析的唯一入口。"""
        return _OpenClawRun(self, ctx)

    def parse_line(self, line: str, run: AgentRun) -> Iterable[AgentEvent]:
        """缓存 stdout（``--verbose off`` 时通常只有最终一段 JSON），不即时解析。"""
        state = run.state
        state.setdefault("lines", []).append(line)
        text = line.strip()
        if not text or text.startswith("{"):
            return
        yield log(text, "debug")

    def _events_from_payload(
        self, payload: dict[str, Any], run: AgentRun
    ) -> Iterable[AgentEvent]:
        """把 ``--json`` 的最终对象映射成 Coda 事件（两种已知形态都兼容）。"""
        # 失败可能以 exit 0 返回（官方文档明确），不能只看退出码。
        ok = payload.get("ok")
        message = payload.get("error")
        if ok is False or (isinstance(message, str) and message.strip()):
            detail = message if isinstance(message, str) and message.strip() else None
            yield error(detail or "OpenClaw 返回 ok:false")
            return

        result = payload.get("result")
        result = result if isinstance(result, dict) else {}

        # 文本：result.payloads[*].text → 顶层 text → result.text。
        texts: list[str] = []
        payloads = result.get("payloads")
        if isinstance(payloads, list):
            for item in payloads:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    texts.append(item["text"])
        if not texts:
            for source in (payload, result):
                value = source.get("text")
                if isinstance(value, str) and value:
                    texts.append(value)
                    break
        body = "".join(texts)
        if body:
            # P0 无流式：一次性发完整回复。
            yield text_delta(body)
        elif not payload.get("sessionId") and not payload.get("session_id"):
            yield log("OpenClaw 未返回文本内容", "warn")

        # 会话：以 OpenClaw 回报为准（可能与我们传入的不同），写回对话。
        session_id = payload.get("sessionId") or payload.get("session_id")
        if isinstance(session_id, str) and session_id.strip():
            run.session_id = session_id.strip()
            yield session(run.session_id)

        # 媒体：P0 不落盘，只提示。
        media = payload.get("media")
        if isinstance(media, list) and media:
            yield log(f"OpenClaw 返回了 {len(media)} 项媒体，当前版本暂不落盘", "warn")

        # 用量：形状未确认（usage_protocol=None），有原始小票就原样上报，缺省不报。
        meta = payload.get("meta")
        meta = meta if isinstance(meta, dict) else {}
        agent_meta = meta.get("agentMeta")
        agent_meta = agent_meta if isinstance(agent_meta, dict) else {}
        usage = payload.get("usage") or agent_meta.get("usage")
        if isinstance(usage, dict) and usage:
            yield usage_raw(usage)


class _OpenClawRun(AgentRun):
    """绑定收尾钩子的运行实例：进程结束后解析缓冲的 stdout。"""

    def finish(self) -> Iterable[AgentEvent]:
        definition = self.definition
        if not isinstance(definition, OpenClawAgent):  # pragma: no cover - 类型约束兜底
            return
        text = "\n".join(self.state.get("lines") or [])
        candidates = self.state.get("json_candidates") or []
        payload = candidates[-1] if candidates else _extract_last_json(text)
        if payload is None:
            # 解析失败：给出 stdout 尾部（截断），不把整段输出灌进 UI。
            tail = text[-400:] if text else "（无输出）"
            yield error(f"无法解析 openclaw 的 --json 输出。输出尾部：{tail}")
            return
        yield from definition._events_from_payload(payload, self)
