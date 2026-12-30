"""OpenCode V2（``@opencode/cli``）适配器。

采用 ``opencode run --standalone --format json`` 一轮一进程模式：

* 启动：私有 server（``--standalone``）+ NDJSON 事件流（``--format json``）+ stdin 传提示词；
* 隔离：四个 ``XDG_*`` 目录关进对话级隔离家 ``opencode-home``；
* 网关与策略：通过最高优先级的 ``OPENCODE_CONFIG_CONTENT``（零明文）注入多协议网关、
  人格引用（``{file:...}``，Windows 统一正斜杠）、权限、策略与原生压缩参数；
* 严格仅分配：``policies`` 先 ``deny *`` 再逐项放行 ``provider.use`` / ``mcp.use`` /
  ``skill.use`` / ``plugin.use``，阻止项目配置与未分配资源越权加载；
* MCP 独立身份：按 OpenCode 原生 ``{env:VAR}`` 占位符实现磁盘零明文渲染；
  按证据原则，真机验证通过后再放开 ``identity_supported=("http",)``；
* 用量：``step_finish.part.tokens`` 在 ``run.state`` 内跨 step 累加后上报 ``usage.raw``，
  避免运行层覆盖前序步骤消耗；``context.usage`` 只上报单步窗口占用。

详细设计与验证记录见 ``docs/cli/opencode.md``。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..base import (
    AgentContext,
    AgentDefinition,
    AgentRun,
    Availability,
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
from ..mcp import McpMount, McpServerSpec, plan_required_http_env, safe_slug
from ..metering import PROTOCOL_OPENCODE
from ..registry import register_agent
from ..skills import SkillMount, SkillRoot, SkillSpec, scan_skill_roots
from .util import (
    as_list,
    context_tokens,
    flatten_content,
    npm_cli,
    npm_install_argv,
    npm_prepare_argv,
    spawn_argv,
    truthy,
    workspace_only,
)

#: npm 包与可执行文件名（仅支持 OpenCode V2）。
_PACKAGE = "@opencode/cli"
_BINARY = "opencode"

#: 隔离家目录名（``skill_mount`` 与 ``mcp_mount`` 共用同一份）。
_HOME_NAME = "opencode-home"
_SKILLS_SUBDIR = "config/opencode/skills"
_MCP_REL_FILE = "config/opencode/opencode.json"
_PERSONA_FILE = "persona.md"

#: 网关 provider 键名与密钥环境变量名。
_PROVIDER_KEY = "coda"
_API_KEY_ENV = "CODA_GATEWAY_API_KEY"

#: 默认窗口 / 输出上限 / 压缩保留 token。
_DEFAULT_CONTEXT_WINDOW = 128_000
_DEFAULT_MAX_OUTPUT = 16_384
_DEFAULT_KEEP_TOKENS = 20_000

#: 网关协议选项 → OpenCode provider SDK 包名。
_GATEWAY_PACKAGES: dict[str, str] = {
    "openai-compatible": "@opencode/ai/providers/openai-compatible",
    "openai-compatible-responses": "@opencode/ai/providers/openai-compatible/responses",
    "anthropic-compatible": "@opencode/ai/providers/anthropic-compatible",
}

#: OpenCode V2 会话 ID 格式（``ses_...``）。
_SESSION_ID_RE = re.compile(r"^ses_[A-Za-z0-9_-]+$")
#: 版本号正则（兼容 ``opencode v2.4.4`` / ``2.4.4`` / ``1.2.15``）。
_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)(?:\.(\d+))?")
#: MCP server 键名清洗：仅保留字母、数字、下划线与连字符。
_SERVER_KEY_ALLOWED = re.compile(r"[^A-Za-z0-9_-]+")
#: 标题换行/空白折叠（防止 Windows ``cmd.exe`` 截断后续参数）。
_WHITESPACE_RE = re.compile(r"\s+")
#: 剥离对象/数组末尾尾逗号（用于只读扫描用户 opencode.jsonc）。
_JSONC_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


def _strip_jsonc_comments(raw: str) -> str:
    """按字符状态机剥离 ``//`` 与 ``/* */`` 注释，跳过双引号字符串字面量。

    避免正则破坏包含 glob（如 ``"src/**/*.ts"``）的字符串。
    """
    out: list[str] = []
    i = 0
    n = len(raw)
    in_string = False
    escape = False
    while i < n:
        ch = raw[i]
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "/":
                i += 2
                while i < n and raw[i] != "\n":
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                    i += 1
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def config_dir() -> Path:
    """OpenCode 的真实用户配置目录（仅用于只读扫描本机已有技能与 MCP）。"""
    override = os.environ.get("OPENCODE_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "opencode"


def _parse_major_version(text: str) -> tuple[int | None, str]:
    """从 ``opencode --version`` 输出提取 ``(主版本, 完整版本串)``。"""
    cleaned = (text or "").strip().splitlines()[0].strip() if (text or "").strip() else ""
    if not cleaned:
        return None, ""
    match = _VERSION_RE.search(cleaned)
    if not match:
        return None, cleaned
    major = int(match.group(1))
    version = match.group(0).lstrip("v")
    return major, version


def _read_json_or_jsonc(path: Path) -> dict[str, Any]:
    """尽力读取 JSON / JSONC 文件；缺失或损坏一律返回空字典。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        pass
    stripped = _strip_jsonc_comments(raw)
    stripped = _JSONC_TRAILING_COMMA_RE.sub(r"\1", stripped)
    try:
        data = json.loads(stripped)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _write_private_text(path: Path, content: str) -> None:
    """写入配置文件并收紧权限。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def _remove(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def _positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, float):
        value = int(value)
    if isinstance(value, int) and value > 0:
        return value
    return default


def _sanitize_title(raw: str | None, fallback_prompt: str) -> str:
    """清洗 ``--title`` 参数为单行文本，防止 Windows ``cmd.exe`` 截断。"""
    text = (raw or "").strip() or (fallback_prompt or "").strip()
    single = _WHITESPACE_RE.sub(" ", text).strip()
    if not single:
        return "Coda"
    return single[:50]


def _server_key_map(servers: Iterable[McpServerSpec]) -> dict[str, str]:
    """为 MCP 服务器生成确定性配置键映射：``原始 slug -> 清洗后键名``。

    ``mcp_mount()``、``McpMount.mounted_names`` 与 ``policies.mcp.use`` 必须共用
    本函数，确保落盘键名、审计映射与策略放行完全一致。
    """
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for spec in servers:
        source_key = spec.slug or spec.name
        if not source_key:
            continue
        cleaned = _SERVER_KEY_ALLOWED.sub("_", source_key.strip()).strip("_")
        if not cleaned:
            cleaned = "server"
        base = cleaned[:64]
        candidate = base
        index = 2
        while candidate.lower() in used:
            suffix = f"_{index}"
            candidate = f"{base[: 64 - len(suffix)]}{suffix}"
            index += 1
        used.add(candidate.lower())
        mapping[spec.slug] = candidate
    return mapping


def _render_mcp_config(
    servers: Iterable[McpServerSpec], notes: list[str]
) -> tuple[str, dict[str, str], bool]:
    """把分配到的 MCP 服务器渲染为 OpenCode V2 的 ``opencode.json``。

    返回 ``(JSON 文本, mounted_names, secret_free_files)``。
    """
    server_list = list(servers or ())
    key_map = _server_key_map(server_list)
    plan = plan_required_http_env(server_list)
    entries: dict[str, dict[str, Any]] = {}
    mounted: dict[str, str] = {}
    has_required_or_bridge = any(
        spec.required or getattr(spec, "managed_bridge", False)
        for spec in server_list
    )

    for spec in server_list:
        if spec.required:
            if spec.transport != "http" or not (spec.url or "").strip():
                raise ValueError(
                    f"必需的 MCP 服务「{spec.name}」配置不完整（仅支持带地址的 Streamable HTTP）。"
                )
        if spec.transport == "sse":
            notes.append(
                f"MCP 服务器「{spec.name}」使用旧 SSE 传输，OpenCode V2 不支持，已跳过。"
            )
            continue
        key = key_map.get(spec.slug)
        if not key:
            notes.append(f"MCP 服务器「{spec.name}」无法生成合法配置键，已跳过。")
            continue

        if spec.transport == "stdio":
            command = [spec.command or "", *[str(a) for a in (spec.args or [])]]
            entry: dict[str, Any] = {
                "type": "local",
                "command": command,
                "codemode": False,
            }
            if spec.env:
                entry["environment"] = dict(spec.env)
        else:
            headers: dict[str, str] = {}
            bearer_var = plan.bearer_vars.get(spec.slug)
            header_vars = plan.header_vars.get(spec.slug, {})
            for h_name, h_val in (spec.headers or {}).items():
                if bearer_var and h_name.lower() == "authorization":
                    headers[h_name] = f"Bearer {{env:{bearer_var}}}"
                elif h_name in header_vars:
                    headers[h_name] = f"{{env:{header_vars[h_name]}}}"
                else:
                    headers[h_name] = str(h_val)
            entry = {
                "type": "remote",
                "url": spec.url or "",
                "oauth": False,
                "codemode": False,
            }
            if headers:
                entry["headers"] = headers

        entries[key] = entry
        mounted[spec.slug] = key

    payload: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        "mcp": {"servers": entries},
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    return text, mounted, has_required_or_bridge


@register_agent
class OpenCodeAgent(AgentDefinition):
    id = "opencode"
    name = "OpenCode"
    vendor = "Anomaly"
    description = (
        "Anomaly 的终端编码智能体 OpenCode V2：一轮一进程（--standalone --format json）、"
        "会话续接、原生人格、策略级严格仅分配技能与 MCP，自定义网关通过零明文配置注入。"
    )
    runtime = Runtime.CLI
    executable = _BINARY
    provisioner = RuntimeProvisioner(
        manager="npm",
        package=_PACKAGE,
        # 禁止加 --ignore-scripts：postinstall 负责复制/下载平台原生二进制。
        install_argv=npm_install_argv(_PACKAGE, bin_name=_BINARY),
        update_argv=npm_install_argv(_PACKAGE, bin_name=_BINARY, latest=True),
        uninstall_argv=npm_cli("uninstall", "-g", _PACKAGE),
        latest_argv=npm_cli("view", _PACKAGE, "version"),
        prepare_argv=npm_prepare_argv(_PACKAGE),
        homepage="https://opencode.ai",
        note=(
            "需要 OpenCode V2（@opencode/cli 2.x），首次安装会下载约 200–270 MB 平台二进制；"
            "无 AVX2 的 x86 机器若遇 Bus error（exit 135），请改用 baseline 二进制。"
            "官方登录态暂不共享，使用前请先绑定兼容网关。"
        ),
    )
    api_key_env = _API_KEY_ENV
    base_url_env = None
    default_gateway = None
    default_model = None
    protocol = "openai"
    usage_protocol = PROTOCOL_OPENCODE
    default_auth_style = "bearer"
    docs_url = "https://opencode.ai/docs"
    logo = "/icons/kernels/opencode.svg"
    logo_style = "mask"
    # P0 没有官方网关/默认模型，空库首启不自动播种，避免白跑一次版本探测。
    auto_provision = False
    selectable = True
    skill_invocation_tool_names = ("skill",)
    capabilities = Capabilities(
        streaming=True,
        sessions=True,
        native_system_prompt=True,
        tools=True,
        mcp=True,
        permission_modes=False,
        working_directory=True,
        skills=True,
        recording_gateway=True,
    )
    config_fields = (
        ConfigField(
            "gateway_api",
            "网关协议",
            FieldType.SELECT,
            default="openai-compatible",
            options=[
                {
                    "value": "openai-compatible",
                    "label": "OpenAI Chat Completions 兼容（通常带 /v1）",
                },
                {
                    "value": "openai-compatible-responses",
                    "label": "OpenAI Responses 兼容（通常带 /v1）",
                },
                {
                    "value": "anthropic-compatible",
                    "label": "Anthropic Messages 兼容（通常不带 /v1）",
                },
            ],
            help=(
                "决定 providers.coda.package；必须与所绑网关的 wire 协议一致。"
                "OpenAI 兼容地址通常带 /v1，Anthropic 兼容通常不带 /v1。"
            ),
        ),
        ConfigField(
            "file_access_scope",
            "文件访问范围",
            FieldType.SELECT,
            default="unrestricted",
            options=[
                {"value": "unrestricted", "label": "不限制（默认）"},
                {"value": "workspace_only", "label": "仅限工作目录"},
            ],
            help=(
                "选「仅限工作目录」时追加 external_directory: deny 规则。"
                "注意这是应用层约束，shell 工具仍具有宿主用户权限，强隔离需容器。"
            ),
        ),
        ConfigField(
            "show_thinking",
            "输出思考过程",
            FieldType.BOOLEAN,
            default=True,
            help="对应 --thinking；关闭后不输出 reasoning 事件。",
        ),
        ConfigField(
            "auto_approve",
            "自动批准权限请求",
            FieldType.BOOLEAN,
            default=False,
            help=(
                "对应 --auto：把默认 ask（如读取 .env）自动转为 allow，但不会绕过 deny。"
                "默认关闭；需要无人值守时再显式开启。"
            ),
        ),
        ConfigField(
            "auto_compaction",
            "原生自动压缩",
            FieldType.BOOLEAN,
            default=True,
            help=(
                "写 compaction.auto。关闭后平台压缩是唯一压缩；"
                "注意 run --format json 当前不发送 session.compacted 通知。"
            ),
        ),
        ConfigField(
            "max_output_tokens",
            "最大输出 token",
            FieldType.NUMBER,
            default=_DEFAULT_MAX_OUTPUT,
            advanced=True,
            help="写 providers.coda.models.<model>.limit.output。",
        ),
        ConfigField(
            "variant",
            "模型变体",
            FieldType.STRING,
            advanced=True,
            placeholder="例如 high / max",
            help="对应 --variant。",
        ),
        ConfigField(
            "session_title",
            "会话标题",
            FieldType.STRING,
            advanced=True,
            placeholder="留空时取本轮提示词前 50 字",
            help="对应 --title；传入可避免 OpenCode 额外调用内部 title agent 消耗 token。",
        ),
        ConfigField("extra_args", "额外命令行参数", FieldType.STRING_LIST, advanced=True),
        ConfigField("env", "环境变量", FieldType.KEYVALUE, advanced=True, group="env"),
    )

    # -- 探测与版本门禁 ------------------------------------------------------

    def _resolve_binary(self) -> str | None:
        binary = self.executable or _BINARY
        resolved = shutil.which(binary)
        if resolved:
            return resolved
        local_bin = os.path.join(os.environ.get("HOME", ""), ".local", "bin")
        candidate = os.path.join(local_bin, binary)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
        return None

    def _run_version(self) -> tuple[int | None, str, int | None, str, str | None]:
        """执行 ``opencode --version``，返回 ``(major, version, returncode, detail, resolved)``。"""
        binary = self.executable or _BINARY
        resolved = self._resolve_binary()
        if not resolved:
            return None, "", None, f"未找到 {binary} 可执行文件", None
        try:
            proc = subprocess.run(
                spawn_argv([resolved, "--version"]),
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return None, "", None, f"执行 {binary} --version 失败：{exc}", resolved
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if proc.returncode != 0:
            if proc.returncode in (135, -7):
                hint = (
                    "检测到疑似 CPU AVX2 指令集不兼容（Bus error / exit 135），"
                    "请改用同版本的 @opencode/cli baseline 二进制。"
                )
            else:
                snippet = combined.strip().splitlines()[0] if combined.strip() else ""
                hint = f"{binary} --version 退出码 {proc.returncode}" + (
                    f"：{snippet}" if snippet else ""
                )
            return None, "", proc.returncode, hint, resolved
        major, version = _parse_major_version(combined)
        return major, version, 0, "", resolved

    def _validate_gateway_ctx(self, ctx: AgentContext) -> None:
        if ctx.gateway_passthrough:
            raise ValueError(
                "OpenCode 暂不支持官方登录态直通，请绑定带密钥的自定义网关。"
            )
        model = (ctx.model or self.default_model or "").strip()
        auth_style = (ctx.auth_style or self.default_auth_style or "bearer").strip().lower()
        needs_key = auth_style != "none"
        if (
            not (ctx.gateway_url or "").strip()
            or not model
            or (needs_key and not (ctx.api_key or "").strip())
        ):
            raise ValueError(
                "OpenCode 当前未共享本机官方登录态，请先在智能体配置中绑定兼容网关并选择模型。"
            )

    def availability(self) -> Availability:
        binary = self.executable or _BINARY
        resolved = self._resolve_binary()
        if not resolved:
            return Availability(installed=False, detail=f"未安装 {binary}（需要 @opencode/cli 2.x）")
        major, version, code, detail, path = self._run_version()
        if code != 0:
            return Availability(installed=True, version=None, detail=detail)
        if major is not None and major < 2:
            return Availability(
                installed=True,
                version=version or None,
                detail=f"检测到 OpenCode V1（{version or major}），请升级安装 @opencode/cli 2.x",
            )
        return Availability(installed=True, version=version or None, detail=path)

    async def probe(self, ctx: AgentContext) -> tuple[bool, str]:
        if ctx is not None:
            try:
                self._validate_gateway_ctx(ctx)
            except ValueError as exc:
                return False, str(exc)
        major, version, code, detail, _path = await asyncio.to_thread(self._run_version)
        if code is None or code != 0:
            return False, detail
        if major is not None and major < 2:
            return (
                False,
                f"检测到 OpenCode V1（{version or major}），Coda 仅支持 V2（@opencode/cli 2.x），"
                "请先卸载 opencode-ai 并安装 @opencode/cli。",
            )
        return True, f"OpenCode V2 可用（{version or '未知版本'}）"

    # -- 会话续接 ------------------------------------------------------------

    def resume_supported(self, ctx: AgentContext) -> bool:
        return bool(ctx.session_id and _SESSION_ID_RE.match(ctx.session_id))

    # -- 技能 ----------------------------------------------------------------

    def skill_roots(self) -> list[SkillRoot]:
        """仅扫描 OpenCode 自有全局技能目录，避免与 Claude Code 等产生双份重复条目。"""
        return [SkillRoot(str(config_dir() / "skills"), source_kind="user")]

    def discover_skills(self) -> list[SkillSpec]:
        return scan_skill_roots(self.skill_roots(), type_id=self.id)

    def skill_mount(self, ctx: AgentContext) -> SkillMount:
        notes: list[str] = []
        if ctx.workspace_dir:
            extra = Path(ctx.workspace_dir) / ".opencode" / "skills"
            if extra.is_dir() and any(extra.iterdir()):
                notes.append(
                    f"工作目录自带的 {extra} 将被策略拒绝，本次运行只认平台分配到的技能。"
                )
        return SkillMount(
            home_name=_HOME_NAME,
            skills_subdir=_SKILLS_SUBDIR,
            notes=notes,
        )

    def skill_invocation(
        self, tool_name: str, tool_input: dict[str, Any]
    ) -> str | None:
        if tool_name != "skill":
            return None
        value = tool_input.get("id") or tool_input.get("name")
        return str(value).strip() or None

    # -- MCP -----------------------------------------------------------------

    def discover_mcp_servers(self) -> list[McpServerSpec]:
        """只读扫描用户全局 ``opencode.json`` / ``opencode.jsonc`` 中的 ``mcp.servers``。"""
        root = config_dir()
        data: dict[str, Any] = {}
        for filename in ("opencode.json", "opencode.jsonc"):
            candidate = root / filename
            if candidate.is_file():
                data = _read_json_or_jsonc(candidate)
                if data:
                    break
        mcp_block = data.get("mcp")
        if not isinstance(mcp_block, dict):
            return []
        servers = mcp_block.get("servers")
        if not isinstance(servers, dict):
            return []
        specs: list[McpServerSpec] = []
        for raw_name, entry in servers.items():
            if not isinstance(entry, dict):
                continue
            if entry.get("disabled") is True or entry.get("enabled") is False:
                continue
            name = str(raw_name).strip()
            slug = safe_slug(name)
            if not name or slug is None:
                continue
            kind = str(entry.get("type") or "").strip().lower()
            if kind == "local":
                cmd_list = entry.get("command")
                if isinstance(cmd_list, list) and cmd_list:
                    command = str(cmd_list[0])
                    args = [str(item) for item in cmd_list[1:]]
                elif isinstance(cmd_list, str) and cmd_list.strip():
                    command = cmd_list.strip()
                    args = []
                else:
                    continue
                env_raw = entry.get("environment")
                env = (
                    {str(k): str(v) for k, v in env_raw.items() if v is not None}
                    if isinstance(env_raw, dict)
                    else {}
                )
                specs.append(
                    McpServerSpec(
                        name=name,
                        slug=slug,
                        transport="stdio",
                        command=command,
                        args=args,
                        env=env,
                        type_id=self.id,
                        source_kind="user",
                    )
                )
            elif kind == "remote":
                url = str(entry.get("url") or "").strip()
                if not url:
                    continue
                headers_raw = entry.get("headers")
                headers = (
                    {str(k): str(v) for k, v in headers_raw.items() if v is not None}
                    if isinstance(headers_raw, dict)
                    else {}
                )
                specs.append(
                    McpServerSpec(
                        name=name,
                        slug=slug,
                        transport="http",
                        url=url,
                        headers=headers,
                        type_id=self.id,
                        source_kind="user",
                    )
                )
        return specs

    def mcp_mount(self, ctx: AgentContext) -> McpMount:
        notes: list[str] = []
        if ctx.workspace_dir:
            for filename in ("opencode.json", "opencode.jsonc"):
                project = Path(ctx.workspace_dir) / filename
                if project.is_file():
                    notes.append(
                        f"工作目录自带的 {project} 中的未分配 MCP 将被策略拒绝，"
                        "本次运行只认平台分配到的服务器。"
                    )
                    break
        text, mounted, has_env_secret = _render_mcp_config(ctx.mcp_servers, notes)
        return McpMount(
            home_name=_HOME_NAME,
            files={_MCP_REL_FILE: text},
            notes=notes,
            secret_free_files=has_env_secret,
            mounted_names=mounted,
        )

    def mcp_compatibility(
        self,
        transport: str,
        auth_mode: str,
        *,
        bridge_context: McpBridgeContext | None = None,
    ) -> McpCompatibility:
        base = super().mcp_compatibility(transport, auth_mode)
        if base.status == "unsupported":
            return base
        if bridge_context is not None:
            return McpCompatibility(
                "unknown",
                "OpenCode 尚未验证本机受管 HTTP 入口",
            )
        return declared_mcp_compatibility(
            self.name,
            transport,
            auth_mode,
            shared_supported=("stdio", "http"),
            shared_unsupported=("sse",),
            # 已于 opencode v2.7.0（Windows）真机验通 {env:CODA_MCP_BEARER_0}
            # 零明文携带 Bearer 访问受保护 Streamable HTTP MCP。
            identity_supported=("http",),
            shared_unsupported_reason=(
                "OpenCode V2 不支持旧 SSE 传输，可改用服务商提供的 Streamable HTTP 地址。"
            ),
            identity_reason=(
                f"OpenCode 尚未完成「{transport} + 独立身份」的真机验证。"
            ),
        )

    # -- 构造启动命令与配置 --------------------------------------------------

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        self._validate_gateway_ctx(ctx)
        model = (ctx.model or self.default_model or "").strip()
        auth_style = (ctx.auth_style or self.default_auth_style or "bearer").strip().lower()

        options = ctx.options or {}
        home = Path(ctx.home_dir) if ctx.home_dir else None
        stdin_text = ctx.prompt or ""
        prompt_ref: str | None = None

        if ctx.auxiliary:
            # 辅助运行的人格改走 stdin，避免内联进 JSON 配置时被 {env:...} / {file:...} 误展开。
            if ctx.system_prompt:
                stdin_text = f"{ctx.system_prompt}\n\n{stdin_text}" if stdin_text else ctx.system_prompt
        else:
            if home is not None:
                persona_path = home / _PERSONA_FILE
                if ctx.system_prompt:
                    _write_private_text(persona_path, ctx.system_prompt)
                    # 统一使用正斜杠，避免 Windows 反斜杠破坏 JSON 字符串转义。
                    prompt_ref = f"{{file:{persona_path.as_posix()}}}"
                else:
                    _remove(persona_path)
            elif ctx.system_prompt:
                stdin_text = f"{ctx.system_prompt}\n\n{stdin_text}" if stdin_text else ctx.system_prompt

        config_payload = self._build_config_content(
            ctx,
            model=model,
            auth_style=auth_style,
            options=options,
            prompt_ref=prompt_ref,
        )

        variant = "" if ctx.auxiliary else str(options.get("variant") or "").strip()
        model_ref = f"{_PROVIDER_KEY}/{model}#{variant}" if variant else f"{_PROVIDER_KEY}/{model}"

        argv: list[str] = [
            self.executable or _BINARY,
            "run",
            "--standalone",
            "--format",
            "json",
            "--agent",
            _PROVIDER_KEY,
            "--title",
            _sanitize_title(options.get("session_title"), ctx.prompt or ""),
            "--archived",
            "--model",
            model_ref,
        ]

        if not ctx.auxiliary:
            if self.resume_supported(ctx) and ctx.session_id:
                argv += ["--session", ctx.session_id]
            if truthy(options.get("show_thinking", True)):
                argv.append("--thinking")
            if truthy(options.get("auto_approve", False)):
                argv.append("--auto")

        argv += [str(item) for item in as_list(options.get("extra_args") or [])]

        env = self.effective_env(ctx)
        if ctx.auxiliary:
            # 辅助运行使用临时 XDG 目录，不触碰对话隔离家的 opencode.db / opencode.json。
            env["XDG_CONFIG_HOME"] = "{{RUN_DIR}}/aux-xdg/config"
            env["XDG_DATA_HOME"] = "{{RUN_DIR}}/aux-xdg/data"
            env["XDG_STATE_HOME"] = "{{RUN_DIR}}/aux-xdg/state"
            env["XDG_CACHE_HOME"] = "{{RUN_DIR}}/aux-xdg/cache"
            env["OPENCODE_CONFIG_DIR"] = "{{RUN_DIR}}/aux-xdg/config/opencode"
        else:
            if home is not None:
                env["XDG_CONFIG_HOME"] = str(home / "config")
                env["XDG_DATA_HOME"] = str(home / "data")
                env["XDG_STATE_HOME"] = str(home / "state")
                env["XDG_CACHE_HOME"] = str(home / "cache")
                env["OPENCODE_CONFIG_DIR"] = str(home / "config" / "opencode")
            else:
                env["XDG_CONFIG_HOME"] = "{{RUN_DIR}}/xdg/config"
                env["XDG_DATA_HOME"] = "{{RUN_DIR}}/xdg/data"
                env["XDG_STATE_HOME"] = "{{RUN_DIR}}/xdg/state"
                env["XDG_CACHE_HOME"] = "{{RUN_DIR}}/xdg/cache"
                env["OPENCODE_CONFIG_DIR"] = "{{RUN_DIR}}/xdg/config/opencode"
            # 在 effective_env 之后注入必需 HTTP MCP 凭据，防止被用户自定义 env 覆盖。
            plan = plan_required_http_env(ctx.mcp_servers or ())
            if plan.env_values:
                env.update(plan.env_values)

        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(
            config_payload, ensure_ascii=False, separators=(",", ":")
        )
        env.setdefault("OPENCODE_DISABLE_AUTOUPDATE", "1")
        env.setdefault("OPENCODE_DISABLE_MODELS_FETCH", "1")
        env.setdefault("OPENCODE_DISABLE_FREE_MODELS", "1")
        env.setdefault("OPENCODE_DISABLE_CLAUDE_CODE_SKILLS", "1")
        env.setdefault("OPENCODE_LOG_LEVEL", "error")
        env.setdefault("CI", "1")

        return Invocation(argv=argv, env=env, cwd=ctx.workspace_dir, stdin=stdin_text)

    def _build_config_content(
        self,
        ctx: AgentContext,
        *,
        model: str,
        auth_style: str,
        options: dict[str, Any],
        prompt_ref: str | None,
    ) -> dict[str, Any]:
        gateway_api = str(options.get("gateway_api") or "openai-compatible").strip()
        package = _GATEWAY_PACKAGES.get(gateway_api, _GATEWAY_PACKAGES["openai-compatible"])

        limit_context = _positive_int(ctx.context_limit_tokens, _DEFAULT_CONTEXT_WINDOW)
        limit_output = _positive_int(options.get("max_output_tokens"), _DEFAULT_MAX_OUTPUT)

        provider: dict[str, Any] = {
            "name": "Coda",
            "env": [] if auth_style == "none" else [_API_KEY_ENV],
            "package": package,
            "settings": {
                "baseURL": (ctx.gateway_url or "").rstrip("/"),
            },
            "models": {
                model: {
                    "modelID": model,
                    "name": model,
                    "limit": {
                        "context": limit_context,
                        "output": limit_output,
                    },
                }
            },
        }
        if auth_style == "x-api-key" and gateway_api != "anthropic-compatible":
            provider["headers"] = {"x-api-key": f"{{env:{_API_KEY_ENV}}}"}
        elif auth_style == "bearer" and gateway_api == "anthropic-compatible":
            # 实测 @opencode/ai/providers/anthropic-compatible 默认仅发 x-api-key；
            # 当中转网关显式配置 auth_style=bearer 时补齐 Authorization 头。
            provider["headers"] = {"Authorization": f"Bearer {{env:{_API_KEY_ENV}}}"}

        agent_cfg: dict[str, Any] = {
            "mode": "primary",
            "description": ctx.agent_name or "Coda",
            "model": f"{_PROVIDER_KEY}/{model}",
        }
        if not ctx.auxiliary and prompt_ref:
            agent_cfg["system"] = prompt_ref

        policies: list[dict[str, str]] = [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": _PROVIDER_KEY, "effect": "allow"},
            {"action": "plugin.use", "resource": "*", "effect": "deny"},
            {"action": "mcp.use", "resource": "*", "effect": "deny"},
            {"action": "skill.use", "resource": "*", "effect": "deny"},
        ]

        if ctx.auxiliary:
            policies.append({"action": "tool.use", "resource": "*", "effect": "deny"})
            permissions: list[dict[str, str]] = [
                {"action": "*", "resource": "*", "effect": "deny"},
            ]
            compaction: dict[str, Any] = {"auto": False}
        else:
            key_map = _server_key_map(ctx.mcp_servers or ())
            for spec in ctx.mcp_servers or ():
                if spec.transport == "sse":
                    continue
                mapped = key_map.get(spec.slug)
                if mapped:
                    policies.append(
                        {"action": "mcp.use", "resource": mapped, "effect": "allow"}
                    )
            for skill in ctx.skills or ():
                if skill.slug:
                    policies.append(
                        {"action": "skill.use", "resource": skill.slug, "effect": "allow"}
                    )

            permissions = [{"action": "*", "resource": "*", "effect": "allow"}]
            if workspace_only(ctx):
                permissions.append(
                    {"action": "external_directory", "resource": "*", "effect": "deny"}
                )
            compaction = self._compaction_config(ctx, options)

        return {
            "$schema": "https://opencode.ai/config.json",
            "update": "disable",
            "model": f"{_PROVIDER_KEY}/{model}",
            "default_agent": _PROVIDER_KEY,
            "agents": {_PROVIDER_KEY: agent_cfg},
            "providers": {_PROVIDER_KEY: provider},
            "permissions": permissions,
            "policies": policies,
            "compaction": compaction,
        }

    @staticmethod
    def _compaction_config(ctx: AgentContext, options: dict[str, Any]) -> dict[str, Any]:
        if not truthy(options.get("auto_compaction", True)):
            return {"auto": False}
        limit = ctx.context_limit_tokens
        trigger = ctx.context_trigger_tokens
        if (
            isinstance(limit, int)
            and not isinstance(limit, bool)
            and isinstance(trigger, int)
            and not isinstance(trigger, bool)
            and limit > 0
            and trigger > 0
            and limit > trigger
        ):
            buffer_pct = max(1, min(95, round((limit - trigger) / limit * 100)))
            keep_tokens = min(_DEFAULT_KEEP_TOKENS, max(2_000, trigger // 4))
            return {
                "auto": True,
                "keep": {"tokens": keep_tokens},
                "buffer": f"{buffer_pct}%",
            }
        return {
            "auto": True,
            "keep": {"tokens": _DEFAULT_KEEP_TOKENS},
            "buffer": "20%",
        }

    # -- 事件解析 ------------------------------------------------------------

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
        state.setdefault("session_emitted", None)
        state.setdefault("text_seen", {})
        state.setdefault("reasoning_seen", {})
        state.setdefault("tool_emitted", set())
        state.setdefault(
            "usage_totals",
            {
                "input": 0,
                "output": 0,
                "reasoning": 0,
                "cache": {"read": 0, "write": 0},
                "has_reasoning": False,
                "seen": False,
            },
        )
        state.setdefault("cost_usd", 0.0)

        sid = str(payload.get("sessionID") or "").strip()
        if sid and not state["session_emitted"]:
            state["session_emitted"] = sid
            yield session(sid)

        kind = payload.get("type")
        part = payload.get("part") if isinstance(payload.get("part"), dict) else {}

        if kind == "step_start":
            message_id = payload.get("messageID") or part.get("messageID")
            if message_id:
                state["current_message_id"] = str(message_id)
            return

        if kind == "text":
            delta = _extract_incremental(
                state["text_seen"], str(part.get("id") or ""), part.get("text")
            )
            if delta:
                yield text_delta(delta)
            return

        if kind == "reasoning":
            delta = _extract_incremental(
                state["reasoning_seen"], str(part.get("id") or ""), part.get("text")
            )
            if delta:
                yield thinking_delta(delta)
            return

        if kind == "tool_use":
            part_id = str(part.get("id") or part.get("callID") or "").strip() or None
            tool_name = str(part.get("tool") or "tool")
            tool_state = part.get("state") if isinstance(part.get("state"), dict) else {}
            status = str(tool_state.get("status") or "").lower()
            is_intermediate = status in ("pending", "running")

            called_set = state.setdefault("tool_called", set())
            if not (part_id and part_id in called_set):
                if part_id:
                    called_set.add(part_id)
                tool_input = tool_state.get("input")
                if isinstance(tool_input, dict):
                    yield tool_call(tool_name, part_id, **tool_input)
                else:
                    yield tool_call(tool_name, part_id, arguments=tool_input)

            if is_intermediate:
                return
            if part_id and part_id in state["tool_emitted"]:
                return
            if part_id:
                state["tool_emitted"].add(part_id)
            is_error = status == "error"
            raw_output = tool_state.get("error") if is_error else tool_state.get("output")
            yield tool_result(part_id, flatten_content(raw_output), is_error)
            return

        if kind == "step_finish":
            cost = part.get("cost")
            if (
                isinstance(cost, (int, float))
                and not isinstance(cost, bool)
                and math.isfinite(cost)
            ):
                state["cost_usd"] += float(cost)
                run.result["cost_usd"] = round(state["cost_usd"], 8)

            tokens = part.get("tokens")
            if isinstance(tokens, dict) and tokens:
                totals = state["usage_totals"]
                step_in = _as_int(tokens.get("input"))
                step_out = _as_int(tokens.get("output"))
                step_reasoning = tokens.get("reasoning")
                cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
                step_cache_read = _as_int(cache.get("read"))
                step_cache_write = _as_int(cache.get("write"))

                totals["input"] += step_in
                totals["output"] += step_out
                totals["cache"]["read"] += step_cache_read
                totals["cache"]["write"] += step_cache_write
                if (
                    isinstance(step_reasoning, (int, float))
                    and not isinstance(step_reasoning, bool)
                    and math.isfinite(step_reasoning)
                ):
                    totals["reasoning"] += int(step_reasoning)
                    totals["has_reasoning"] = True
                totals["seen"] = True

                # 运行层对 usage.raw 是覆盖写入，因此这里发送跨 step 的累计快照。
                cumulative: dict[str, Any] = {
                    "input": totals["input"],
                    "output": totals["output"],
                    "cache": {
                        "read": totals["cache"]["read"],
                        "write": totals["cache"]["write"],
                    },
                }
                if totals["has_reasoning"]:
                    cumulative["reasoning"] = totals["reasoning"]
                yield usage_raw(cumulative)

                # context.usage 仅使用当前单步窗口占用。
                step_ctx = context_tokens(tokens, protocol=PROTOCOL_OPENCODE)
                if step_ctx > 0:
                    yield context_usage(step_ctx)
            return

        if kind == "retry":
            attempt = payload.get("attempt") or part.get("attempt")
            err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            msg = err.get("message") or part.get("message") or "未知错误"
            yield log(f"OpenCode 重试（第 {attempt or '?'} 次）：{msg}", "warn")
            return

        if kind == "background_wait":
            yield log(f"OpenCode 等待后台任务：{part.get('message') or ''}".strip(), "info")
            return

        if kind == "error":
            raw_err = payload.get("error")
            if isinstance(raw_err, str) and raw_err.strip():
                yield error(raw_err.strip())
                return
            err = raw_err if isinstance(raw_err, dict) else {}
            err_data = err.get("data") if isinstance(err.get("data"), dict) else {}
            msg = str(
                err.get("message")
                or err_data.get("message")
                or payload.get("message")
                or "OpenCode 运行失败"
            )
            err_type = err.get("type") or err.get("name")
            status = err.get("status") or err_data.get("statusCode") or err_data.get("status")
            meta = [str(x) for x in (err_type, status) if x]
            yield error(f"{msg}（{' / '.join(meta)}）" if meta else msg)
            return

        yield log(f"OpenCode 未识别事件：{kind!r}", "debug")


def _extract_incremental(
    seen: dict[str, str], part_id: str, raw_text: Any
) -> str:
    """按 ``part.id`` 对增量文本去重：累积帧取后缀，独立增量直接透传。"""
    if not isinstance(raw_text, str) or not raw_text:
        return ""
    if not part_id:
        return raw_text
    prev = seen.get(part_id, "")
    if not prev:
        seen[part_id] = raw_text
        return raw_text
    if raw_text == prev:
        return ""
    if raw_text.startswith(prev):
        seen[part_id] = raw_text
        return raw_text[len(prev):]
    seen[part_id] = prev + raw_text
    return raw_text


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(value)
    return 0
