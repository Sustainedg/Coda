"""阿里 Qwen Code CLI 适配器。

Qwen Code（npm 包 ``@qwen-code/qwen-code``，可执行文件 ``qwen``）的 headless
协议与 Claude Code 几乎逐字对齐：``-p ""`` + stdin、``--output-format stream-json``、
``--resume``、``--system-prompt``、``--mcp-config`` 都在。它是**多协议内核**，
第三方模型走 OpenAI 兼容网关，网关配置写进隔离目录的 ``settings.json``。

与其它 npm 内核最大的不同是隔离键：Qwen 的配置目录是 ``QWEN_HOME``（未设时
``~/.qwen``），但它还有第二个技能根 ``os.homedir()/.agents/skills``，只认 ``HOME``
（Windows 上只认 ``USERPROFILE``）。所以本适配器把 ``HOME`` 整个指向隔离家，
而不是只设 ``QWEN_HOME``。详见 ``docs/cli/qwen-code-cli.md``。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Iterable

from ..base import (
    AgentContext,
    AgentDefinition,
    AgentRun,
    AuthStatus,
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
from ..mcp import (
    TASK_CARD_MCP_TOOL,
    McpMount,
    McpServerSpec,
    parse_json_servers,
    to_json_config,
    to_json_config_with_names,
)
from ..metering import PROTOCOL_ANTHROPIC
from ..registry import register_agent
from ..skills import (
    MARKET_SOURCE,
    SkillMount,
    SkillRoot,
    SkillSpec,
    scan_skill_roots,
)
from .util import (
    as_list,
    context_tokens,
    flatten_content,
    npm_cli,
    npm_install_argv,
    npm_prepare_argv,
    truthy,
)

#: 设备码登录助手（``login_argv`` 指向它，输出 ``QR_IMAGE=``）。
_LOGIN_HELPER = Path(__file__).resolve().with_name("qwen_login.py")

#: 隔离家根目录下的 MCP 配置文件，``--mcp-config`` 指向它。
_MCP_FILE = "mcp.json"

#: 平台「技能市场」安装目录（``<配置>/skills/.skillhub/<skill>``），沿用 Claude/CodeBuddy 的遗留编目根。
_MARKET_DIRNAME = ".skillhub"

#: 隔离家里内核自己的配置子目录（``HOME=<隔离家>`` 时配置目录就是 ``<家>/.qwen``）。
_QWEN_SUBDIR = ".qwen"

#: 隔离家里的技能目录：``<家>/.qwen/skills``。
_SKILLS_SUBDIR = f"{_QWEN_SUBDIR}/skills"

#: Qwen 的配置文件与登录凭据（都在 ``<家>/.qwen`` 下）。
_SETTINGS_FILE = "settings.json"
_CREDENTIALS_FILE = "oauth_creds.json"

#: 一个永远匹配不到任何服务器的白名单名字：本轮没有分配 MCP 服务器时用它，
#: 配合 ``--mcp-config`` 把用户级 / 项目级配置里的服务器全部挡在门外。
#: （``--allowed-mcp-server-names`` 传空数组虽然也能挡住，但后跟其它参数时容易被
#: 命令行解析器吞掉；给一个显式哨兵最稳。）
_NO_MCP_SERVERS = "__coda_none__"

#: Qwen 的 OpenAI 兼容 provider 名称（``settings.modelProviders.openai``）。
_PROVIDER_KEY = "openai"

#: 平台写入 provider 时的默认上下文窗口（内核用它做窗口提示，不影响真实请求）。
_DEFAULT_CONTEXT_WINDOW = 100_000


def config_dir(home: str | Path | None = None) -> Path:
    """Qwen 的配置目录。

    * ``home`` 非空：返回 ``<home>/.qwen`` —— 运行期 ``HOME`` 指向隔离家，
      配置目录就落在隔离家里；
    * 否则尊重本机真实的 ``QWEN_HOME``（直接作为配置根，不再追加 ``.qwen``），
      未设置时用 ``~/.qwen``。
    """
    if home is not None:
        return Path(home).expanduser() / _QWEN_SUBDIR
    override = os.environ.get("QWEN_HOME", "").strip()
    return Path(override).expanduser() if override else Path.home() / _QWEN_SUBDIR


def settings_file(home: str | Path | None = None) -> Path:
    """Qwen 的用户级配置文件（``<配置目录>/settings.json``）。"""
    return config_dir(home) / _SETTINGS_FILE


def credentials_file(home: str | Path | None = None) -> Path:
    """Qwen 的设备码登录凭据（``<配置目录>/oauth_creds.json``）。"""
    return config_dir(home) / _CREDENTIALS_FILE


def read_system_settings(home: str | Path | None = None) -> dict[str, Any]:
    """读取本机真实的 ``settings.json``；缺失或损坏时当作「未配置」。"""
    try:
        data = json.loads(settings_file(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


@register_agent
class QwenCliAgent(AgentDefinition):
    id = "qwen-cli"
    name = "Qwen Code"
    vendor = "Alibaba"
    description = (
        "阿里 Qwen Code CLI 的终端智能体。流式 JSONL 输出，支持会话续接、原生人格、"
        "技能与 MCP；官方链路走设备码登录，自定义网关走 OpenAI 兼容的 settings.json。"
    )
    runtime = Runtime.CLI
    executable = "qwen"
    provisioner = RuntimeProvisioner(
        manager="npm",
        package="@qwen-code/qwen-code",
        #: 安装 / 更新走包装命令：本机既有的同名可执行文件（另一个 node 装的、
        #: 用户手写的垫片）会让 npm 直接失败在 EEXIST，先把这种占位挪开。
        install_argv=npm_install_argv("@qwen-code/qwen-code", bin_name="qwen"),
        update_argv=npm_install_argv("@qwen-code/qwen-code", bin_name="qwen", latest=True),
        uninstall_argv=npm_cli("uninstall", "-g", "@qwen-code/qwen-code"),
        latest_argv=npm_cli("view", "@qwen-code/qwen-code", "version"),
        prepare_argv=npm_prepare_argv("@qwen-code/qwen-code"),
        #: Qwen 的官方登录是 OAuth 设备码流程：助手直接请求公开端点、出二维码、
        #: 轮询 token 并落盘，不需要拉起内核进程。
        login_argv=[sys.executable or "python3", str(_LOGIN_HELPER)],
        homepage="https://github.com/QwenLM/qwen-code",
        note=(
            "登录：在「内核管理」点「登录」会显示设备码授权链接与二维码；"
            "浏览器打开 chat.qwen.ai 登录 Qwen 账号并确认配对码即可"
            "（登录态保存在服务所在机器上，之后所有对话共用）。"
            "自定义网关走 OpenAI 兼容协议，地址与密钥绑定在网关里。"
            "本内核需要 Node.js ≥ 22。"
        ),
    )
    #: 三件套之一：自定义网关的密钥经框架合并进子进程 env。
    api_key_env = "OPENAI_API_KEY"
    #: 故意不声明 ``OPENAI_BASE_URL``：它属于「官方直连」语义，平台网关走
    #: ``settings.json`` 的 ``modelProviders``，两者不混用。
    base_url_env = None
    #: 官方链路是「本机设备码登录」，不播种官方网关。
    default_gateway = None
    #: 官方 OAuth 当前可用的默认模型（包内 ``QWEN_OAUTH_MODELS``）。
    default_model = "coder-model"
    protocol = "openai"
    #: 内核上报的 usage 是 input/cache 分离形状（与 Claude Code 同构）。
    usage_protocol = PROTOCOL_ANTHROPIC
    default_auth_style = "bearer"
    default_models = ["coder-model"]
    docs_url = "https://qwenlm.github.io/qwen-code-docs/"
    logo = "/icons/kernels/qwen.webp"
    #: Qwen 的蓝色几何标是真彩色的，按原色显示才认得出来。
    logo_style = "image"
    capabilities = Capabilities(
        streaming=True,
        sessions=True,
        native_system_prompt=True,
        tools=True,
        mcp=True,
        permission_modes=True,
        working_directory=True,
        skills=True,
        # 第一版**不声明** recording_gateway：settings.json 的写入时机在
        # build_invocation()（能拿到记录网关的代理地址），但代理 token 是否能被
        # 内核当作 OPENAI_API_KEY 正常使用尚未实测；先如实写 False，别让界面以为能对账。
    )
    config_fields = (
        ConfigField(
            "approval_mode",
            "权限模式",
            FieldType.SELECT,
            default="yolo",
            options=[
                {"value": "plan", "label": "plan · 只做计划，不改文件不执行命令"},
                {"value": "default", "label": "default · 文件修改与命令需要确认"},
                {"value": "auto-edit", "label": "auto-edit · 自动接受文件修改"},
                {"value": "auto", "label": "auto · 由模型判断，安全操作自动放行"},
                {"value": "yolo", "label": "yolo · 跳过全部权限检查"},
            ],
            help=(
                "headless 运行没有授权弹窗：默认 yolo 才能无人值守地读写文件与执行命令。"
                "yolo 会让智能体直接操作你的机器，请只在受信任 / 沙箱环境中使用。"
            ),
        ),
        ConfigField(
            "system_prompt_mode",
            "人格注入方式",
            FieldType.SELECT,
            default="append",
            options=[
                {"value": "append", "label": "追加到 Qwen Code 原有系统提示词之后"},
                {"value": "replace", "label": "完全替换系统提示词"},
            ],
            help=(
                "默认追加：替换会冲掉内核自带的工具说明与安全约束，容易让工具调用退化。"
            ),
        ),
        ConfigField("partial_messages", "逐字流式输出", FieldType.BOOLEAN, default=True),
        ConfigField(
            "allowed_tools",
            "工具白名单",
            FieldType.STRING_LIST,
            advanced=True,
            placeholder="例如 read_file edit run_shell_command",
            help="透传给 --allowed-tools：列出的工具调用不再逐次确认。",
        ),
        ConfigField("extra_args", "额外命令行参数", FieldType.STRING_LIST, advanced=True),
        ConfigField("env", "环境变量", FieldType.KEYVALUE, advanced=True, group="env"),
    )

    # -- 元数据 --------------------------------------------------------------

    def system_defaults(self) -> dict[str, Any]:
        """从本机真实配置里取默认模型 / 网关 / 密钥，让界面与运行对齐。

        只读配置层：``model.name`` 作为模型，``modelProviders.openai[0]`` 的
        ``baseUrl`` 作为网关地址，``envKey`` 指向的进程 env 作为密钥。官方 OAuth
        登录态不是网关，不回填。
        """
        settings = read_system_settings()
        file_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
        file_env = {str(k): str(v) for k, v in file_env.items() if v not in (None, "")}

        def pick(name: str) -> str | None:
            # 进程环境变量优先于 settings 里的 env（与内核读取顺序一致）。
            return os.environ.get(name) or file_env.get(name) or None

        model_obj = settings.get("model") if isinstance(settings.get("model"), dict) else {}
        model = pick("OPENAI_MODEL") or str(model_obj.get("name") or "").strip() or None

        providers = settings.get("modelProviders")
        openai = providers.get(_PROVIDER_KEY) if isinstance(providers, dict) else None
        provider = openai[0] if isinstance(openai, list) and openai else None
        gateway = None
        api_key = None
        if isinstance(provider, dict):
            gateway = str(provider.get("baseUrl") or "").strip() or None
            env_key = str(provider.get("envKey") or self.api_key_env or "").strip()
            if env_key:
                api_key = pick(env_key)

        defaults: dict[str, Any] = {}
        if gateway:
            defaults["gateway_url"] = gateway
        if model:
            defaults["model"] = model
        if api_key:
            defaults["api_key"] = api_key
        return defaults

    def auth_status(self) -> AuthStatus:
        """尽力而为地判断官方链路是否已就绪（只做配置层判断，不联网）。

        顺序与方案一致：先看 ``OPENAI_API_KEY``（已配置密钥 → 未知，平台不校验），
        再看 ``oauth_creds.json``（有 token → 已登录），最后给出三条修法。
        """
        settings = read_system_settings()
        file_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
        if os.environ.get("OPENAI_API_KEY") or file_env.get("OPENAI_API_KEY"):
            return AuthStatus(
                required=True,
                logged_in=None,
                detail="已通过 OPENAI_API_KEY 配置凭据（平台不联网校验，以运行结果为准）",
            )

        try:
            creds = json.loads(credentials_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            creds = {}
        if isinstance(creds, dict) and (
            str(creds.get("access_token") or "").strip()
            or str(creds.get("refresh_token") or "").strip()
        ):
            expiry = creds.get("expiry_date")
            detail = "检测到 Qwen 账号登录凭据（以运行结果为准）"
            if isinstance(expiry, (int, float)) and not isinstance(expiry, bool):
                if expiry < time.time() * 1000:
                    detail += "；凭据已过期，内核会在下次请求时尝试自动刷新"
                else:
                    expires_at = time.strftime(
                        "%Y-%m-%d %H:%M", time.localtime(expiry / 1000)
                    )
                    detail += f"；到期时间 {expires_at}"
            return AuthStatus(required=True, logged_in=True, detail=detail)

        return AuthStatus(
            required=True,
            logged_in=False,
            detail=(
                "未检测到登录凭据。可在「内核管理」里点「登录」：平台会显示设备码授权链接"
                "与二维码，浏览器打开 chat.qwen.ai 登录并确认配对码即可。\n"
                "也可以在智能体里绑定一个 OpenAI 兼容网关，或在「环境变量」里配置"
                " OPENAI_API_KEY（并让内核选中 openai 鉴权类型）。"
            ),
        )

    # -- 技能 ----------------------------------------------------------------

    def skill_roots(self) -> list[SkillRoot]:
        """本内核的技能根：平台市场 + 个人技能 + ``~/.agents/skills``。

        注意第二个根只认 ``HOME``（Windows 上 ``USERPROFILE``），不认 ``QWEN_HOME``；
        运行期把 ``HOME`` 指向隔离家，它才会跟着隔离。
        """
        root = config_dir()
        return [
            SkillRoot(str(root / "skills" / _MARKET_DIRNAME), source_kind=MARKET_SOURCE),
            SkillRoot(str(root / "skills"), source_kind="user"),
            SkillRoot(str(Path.home() / ".agents" / "skills"), source_kind="user"),
        ]

    def discover_skills(self) -> list[SkillSpec]:
        """扫描本内核声明的技能根（个人技能 + 平台市场技能 + ``.agents`` 技能）。"""
        return scan_skill_roots(self.skill_roots(), type_id=self.id)

    def skill_mount(self, ctx: AgentContext) -> SkillMount:
        """严格仅分配：技能落进 ``<隔离家>/.qwen/skills``，并携带本机登录凭据。

        ``settings.json`` **不放在 patch 里**：它要在 ``build_invocation()`` 写，
        那时才拿得到记录网关的最终地址（见 ``_sync_settings_json``）。
        """
        notes: list[str] = []
        if ctx.workspace_dir:
            extra = Path(ctx.workspace_dir) / _QWEN_SUBDIR / "skills"
            if extra.is_dir() and any(extra.iterdir()):
                notes.append(
                    f"工作目录自带的 {extra} 已被内核的 skills.disabledLevels 关闭，不会加载"
                )
        root = config_dir()
        return SkillMount(
            home_name="qwen-home",
            skills_subdir=_SKILLS_SUBDIR,
            # 官方登录态跟随 HOME：宿主机登录凭据每轮复制进隔离家，
            # 重新登录后下一轮即生效（materialize 的 carry 每轮都执行）。
            carry=[(str(root / _CREDENTIALS_FILE), f"{_QWEN_SUBDIR}/{_CREDENTIALS_FILE}")],
            notes=notes,
        )

    skill_invocation_tool_names = ("skill",)

    def skill_invocation(self, tool_name: str, tool_input: dict[str, Any]) -> str | None:
        """Qwen 通过内置的 ``skill`` 工具调用技能（**小写**，参数 ``skill``）。"""
        if tool_name != "skill":
            return None
        return str(tool_input.get("skill") or "").strip() or None

    # -- MCP -----------------------------------------------------------------

    def discover_mcp_servers(self) -> list[McpServerSpec]:
        """扫描用户级 ``settings.json`` 的 ``mcpServers``（只读、尽力而为）。"""
        return parse_json_servers(
            read_system_settings(), type_id=self.id, source_kind="user"
        )

    def mcp_mount(self, ctx: AgentContext) -> McpMount:
        """把分配到的服务器写成隔离家根目录的 ``mcp.json``，并用白名单收窄。

        Qwen **没有** ``--strict-mcp-config``：``--mcp-config`` 只是「再加载一份」，
        用户级 / 项目级配置仍会加载。严格仅分配靠
        ``--allowed-mcp-server-names`` 把白名单以外的服务器全部挡掉。
        """
        notes: list[str] = []
        if ctx.workspace_dir:
            project = Path(ctx.workspace_dir) / _QWEN_SUBDIR / _SETTINGS_FILE
            if project.is_file():
                notes.append(
                    f"工作目录自带的 {project} 里的 MCP 服务器不会生效"
                    "（本次运行只认平台分配到的服务器）"
                )
        content, mounted = to_json_config_with_names(ctx.mcp_servers)
        return McpMount(
            home_name="qwen-home",
            files={_MCP_FILE: content},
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
        """Qwen Code 目前只有配置写入证据，所有组合都标未验证并保留原生尝试。"""
        base = super().mcp_compatibility(transport, auth_mode)
        if base.status == "unsupported":
            return base
        if bridge_context is not None:
            return McpCompatibility(
                "unknown",
                "Qwen Code 尚未验证本机受管 HTTP 入口",
            )
        return declared_mcp_compatibility(
            self.name,
            transport,
            auth_mode,
            identity_reason=(
                f"Qwen Code 还没有验证过「{transport} + 独立身份」的组合"
            ),
        )

    # -- 构造启动命令 --------------------------------------------------------

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        options = ctx.options
        argv: list[str] = [
            self.executable or "qwen",
            "-p",
            "",
            "--output-format",
            "stream-json",
        ]
        # ``-y`` 是 yolo 的别名，与 ``--approval-mode`` 同用会报错，只走后者。
        argv += ["--approval-mode", options.get("approval_mode") or "yolo"]
        if truthy(options.get("partial_messages", True)):
            argv.append("--include-partial-messages")

        if ctx.model:
            argv += ["-m", ctx.model]

        if ctx.system_prompt:
            flag = (
                "--system-prompt"
                if options.get("system_prompt_mode") == "replace"
                else "--append-system-prompt"
            )
            argv += [flag, ctx.system_prompt]

        if ctx.session_id:
            argv += ["--resume", ctx.session_id]

        allowed_tools = [str(item) for item in as_list(options.get("allowed_tools") or [])]
        # 任务进度卡是平台内部工具：只预允许这一个工具，不放开整个 MCP server。
        if ctx.task_card_mcp and TASK_CARD_MCP_TOOL not in allowed_tools:
            allowed_tools.append(TASK_CARD_MCP_TOOL)
        if allowed_tools:
            argv += ["--allowed-tools", *allowed_tools]

        argv += [str(a) for a in as_list(options.get("extra_args") or [])]

        env = self.effective_env(ctx)
        # 关掉 stderr 的 yolo 警告；CI=1 让内核走无人值守分支。
        env.setdefault("QWEN_CODE_SUPPRESS_YOLO_WARNING", "1")
        env.setdefault("CI", "1")

        if ctx.home_dir:
            home = Path(ctx.home_dir)
            # HOME 是隔离键：配置目录会变成 <家>/.qwen，技能的第二个根
            # <家>/.agents/skills 与 oauth_creds.json 也一起落进隔离家。
            env["HOME"] = str(home)
            env.pop("QWEN_HOME", None)
            if sys.platform == "win32":
                # Node 的 os.homedir() 在 Windows 上读 USERPROFILE，不认 HOME；
                # 不补这一行，~/.agents/skills 与凭据都会跑到真实家目录。
                env["USERPROFILE"] = str(home)
            # 此时 ctx.gateway_url 已是最终值（记录网关替换发生在 build_invocation 之前）。
            self._sync_settings_json(home, ctx)
            mcp_file = home / _MCP_FILE
            if mcp_file.is_file():
                names = [spec.slug for spec in ctx.mcp_servers]
                argv += ["--mcp-config", str(mcp_file)]
                argv += [
                    "--allowed-mcp-server-names",
                    *(names or [_NO_MCP_SERVERS]),
                ]
        return Invocation(argv=argv, env=env, cwd=ctx.workspace_dir, stdin=ctx.prompt)

    def _sync_settings_json(self, home: Path, ctx: AgentContext) -> None:
        """把网关路由与技能开关写进隔离家的 ``.qwen/settings.json``。

        与 CodeBuddy 的 ``models.json`` 不同，Qwen 的自定义 provider 走 settings：

        * ``security.auth.selectedType = "openai"``；
        * ``modelProviders.openai[0]`` 的 ``id`` / ``name`` 取 ``ctx.model``，
          ``baseUrl`` **原样**填 ``ctx.gateway_url``（基址，内核自己追加
          ``/chat/completions``，不要拼成完整 URL）；
        * ``model.name`` 与 ``--model`` 同源，避免 ``-m`` 跑偏到阿里云端点；
        * ``skills.disabledLevels = ["bundled", "project"]`` 关掉自带与项目技能。

        没有网关时清掉上一轮的网关配置，让内核回落到本机登录态。
        """
        target = home / _QWEN_SUBDIR / _SETTINGS_FILE
        data: dict[str, Any] = {}
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                data = existing
        except (OSError, ValueError):
            data = {}

        skills = data.get("skills") if isinstance(data.get("skills"), dict) else {}
        skills["disabledLevels"] = ["bundled", "project"]
        data["skills"] = skills

        if ctx.gateway_url and ctx.api_key:
            model_id = ctx.model or self.default_model
            security = data.get("security") if isinstance(data.get("security"), dict) else {}
            auth = security.get("auth") if isinstance(security.get("auth"), dict) else {}
            auth["selectedType"] = _PROVIDER_KEY
            security["auth"] = auth
            data["security"] = security

            providers = (
                data.get("modelProviders")
                if isinstance(data.get("modelProviders"), dict)
                else {}
            )
            providers[_PROVIDER_KEY] = [
                {
                    "id": model_id,
                    "name": model_id,
                    "baseUrl": ctx.gateway_url,
                    "envKey": self.api_key_env or "OPENAI_API_KEY",
                    "generationConfig": {"contextWindowSize": _DEFAULT_CONTEXT_WINDOW},
                }
            ]
            data["modelProviders"] = providers

            model = data.get("model") if isinstance(data.get("model"), dict) else {}
            model["name"] = model_id
            data["model"] = model
        else:
            # 上一轮可能绑过网关：不清理的话，这一轮会继续打旧地址 / 旧模型。
            security = data.get("security")
            if isinstance(security, dict):
                auth = security.get("auth")
                if isinstance(auth, dict) and auth.get("selectedType") == _PROVIDER_KEY:
                    auth.pop("selectedType", None)
            providers = data.get("modelProviders")
            if isinstance(providers, dict):
                providers.pop(_PROVIDER_KEY, None)
            model = data.get("model")
            if isinstance(model, dict):
                model.pop("name", None)

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.chmod(target, 0o600)
        except OSError as exc:
            # 静默失败会让这次运行打到官方登录态上、报一个看不懂的鉴权错误；
            # 直接把原因抛给用户，比「看起来能跑但用错了模型」好。
            raise RuntimeError(f"无法写入 Qwen 的 settings.json（{target}）：{exc}") from exc

    # -- 解析输出 ------------------------------------------------------------

    def parse_line(self, line: str, run: AgentRun) -> Iterable[AgentEvent]:
        line = line.strip()
        if not line or not line.startswith("{"):
            if line:
                # ``-p`` 的 deprecated 警告等非 JSON 行只在调试级别回显。
                yield log(line, "debug")
            return
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            yield log(line, "debug")
            return
        yield from self._dispatch(payload, run)

    def _dispatch(self, payload: dict[str, Any], run: AgentRun) -> Iterable[AgentEvent]:
        kind = payload.get("type")
        sid = payload.get("session_id")
        if sid and sid != run.state.get("session"):
            run.state["session"] = sid
            yield session(sid)

        if kind == "stream_event":
            yield from self._from_stream_event(payload.get("event") or {}, run)
        elif kind == "assistant":
            yield from self._from_assistant(payload.get("message") or {}, run)
        elif kind == "user":
            yield from self._from_tool_results(payload.get("message") or {})
        elif kind == "result":
            yield from self._from_result(payload, run)
        elif kind == "system" and payload.get("subtype") == "init":
            run.state["model"] = payload.get("model")
            tools = payload.get("tools") or []
            mcp_servers = payload.get("mcp_servers") or []
            slash_commands = payload.get("slash_commands") or []
            yield log(
                f"会话已就绪 · 模型 {payload.get('model')} · {len(tools)} 个工具"
                f" · {len(mcp_servers)} 个 MCP 服务器 · {len(slash_commands)} 个斜杠命令"
            )

    def _from_stream_event(self, event: dict[str, Any], run: AgentRun) -> Iterable[AgentEvent]:
        kind = event.get("type")
        if kind == "message_start":
            # 单次请求的输入 token 在 ``message_start.message.usage`` 里。
            # Qwen 的 OpenAI 兼容链路实测常常不下发 usage（全 0），由 assistant 兜底。
            tokens = context_tokens(
                (event.get("message") or {}).get("usage") or {},
                protocol=PROTOCOL_ANTHROPIC,
            )
            if tokens:
                yield context_usage(tokens)
            return
        if kind == "message_delta":
            tokens = context_tokens(event.get("usage") or {}, protocol=PROTOCOL_ANTHROPIC)
            if tokens:
                yield context_usage(tokens)
            return
        if kind != "content_block_delta":
            # goal_state / message_stop / content_block_start/stop 等非增量帧直接忽略；
            # 工具参数（input_json_delta）由 assistant 补发，不在这里重复。
            return
        delta = event.get("delta") or {}
        if delta.get("type") == "text_delta" and delta.get("text"):
            run.state["partial"] = True
            yield text_delta(delta["text"])
        elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
            yield thinking_delta(delta["thinking"])

    def _from_assistant(self, message: dict[str, Any], run: AgentRun) -> Iterable[AgentEvent]:
        tokens = context_tokens(message.get("usage") or {}, protocol=PROTOCOL_ANTHROPIC)
        if tokens:
            yield context_usage(tokens)
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text"):
                # 已有逐字增量，不再重复输出整段文本。
                if not run.state.get("partial"):
                    yield text_delta(block["text"])
            elif block.get("type") == "tool_use":
                yield tool_call(
                    block.get("name") or "tool", block.get("id"), **(block.get("input") or {})
                )

    def _from_tool_results(self, message: dict[str, Any]) -> Iterable[AgentEvent]:
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                yield tool_result(
                    block.get("tool_use_id"),
                    flatten_content(block.get("content")),
                    bool(block.get("is_error")),
                )

    def _from_result(self, payload: dict[str, Any], run: AgentRun) -> Iterable[AgentEvent]:
        raw_usage = payload.get("usage")
        if isinstance(raw_usage, dict) and raw_usage:
            # 原样上报：嵌套字段由运行层按 usage_protocol 统一归一化。
            yield usage_raw(raw_usage)
        for src in ("duration_ms", "num_turns"):
            if payload.get(src) is not None:
                run.result[src] = payload[src]
        run.state["is_error"] = bool(payload.get("is_error"))
        if payload.get("is_error"):
            detail = payload.get("result")
            if not detail and isinstance(payload.get("error"), dict):
                detail = payload["error"].get("message")
            yield error(detail or "Qwen Code 报告了一个错误")
