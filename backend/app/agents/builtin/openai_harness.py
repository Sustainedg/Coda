"""面向任意 OpenAI 兼容对话端点的进程内智能体内核。

这个适配器家族覆盖了没有官方 CLI 的模型供应商：
Kimi、GLM、Qwen、OpenRouter、vLLM/Ollama…
所谓「内核」就是智能体循环本身：流式补全 + 沙箱化工具循环，
让一个普通的对话模型表现得像一个编码智能体。
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, AsyncIterator, Iterable

import httpx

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
    declared_mcp_compatibility,
)
from ..events import (
    AgentEvent,
    context_usage,
    error,
    log,
    text_delta,
    thinking_delta,
    tool_call,
    tool_result,
    usage,
)
from ..mcp import McpMount
from ..metering import PROTOCOL_OPENAI_CHAT
from ..registry import register_agent
from ..skills import SkillMount
from .harness_mcp import McpPool
from .harness_skills import (
    READ_SKILL_SPEC,
    SkillReadError,
    SkillReader,
    render_skill_index,
)
from .harness_tools import ToolError, WorkspaceTools
from .util import kernel_http_client
from ...credentials import scrub
from ...egress import wrap_client

DEFAULT_MAX_STEPS = 12

#: 技能与 MCP 共用的对话隔离目录名；两者必须一致（AGENTS.md §3.9）。
_HOME_NAME = "openai-harness-home"
_SKILLS_SUBDIR = "skills"

#: 轨迹里允许原样保留的 HTTP 头（其余一律掩码为 ``***``）。
_TRACE_SAFE_HEADERS = {
    "content-type",
    "accept",
    "anthropic-version",
    "anthropic-beta",
    "user-agent",
    "http-referer",
    "x-title",
}


def _trace_headers(headers: dict[str, str]) -> dict[str, str]:
    """白名单脱敏：安全头原样保留，其余（含 Authorization / x-api-key）掩码。"""
    return {
        key: value if key.lower() in _TRACE_SAFE_HEADERS else "***"
        for key, value in headers.items()
    }


_TRACE_SAFE_RESPONSE_HEADERS = {
    "content-type",
    "x-request-id",
    "request-id",
    "openai-request-id",
    "anthropic-request-id",
    "cf-ray",
    "retry-after",
}
_TRACE_RESPONSE_PREFIXES = ("x-ratelimit-", "anthropic-ratelimit-", "openai-")
_SENSITIVE_HEADER_PARTS = ("key", "token", "secret", "cookie", "auth")


def _trace_response_headers(headers: httpx.Headers) -> dict[str, str]:
    """叶子层白名单安全响应头提取（不反向依赖 runtime）。"""
    out: dict[str, str] = {}
    for key, value in headers.items():
        lower = key.lower()
        if any(part in lower for part in _SENSITIVE_HEADER_PARTS):
            continue
        if lower in _TRACE_SAFE_RESPONSE_HEADERS or lower.startswith(_TRACE_RESPONSE_PREFIXES):
            out[key] = value
    return out


class _RawSse:
    """SSE 原始行旁路累积：只留头 256 KiB + 尾 128 KiB，避免长响应撑爆内存。"""

    _HEAD_LIMIT = 256 * 1024
    _TAIL_LIMIT = 128 * 1024

    def __init__(self) -> None:
        self._head: list[str] = []
        self._tail: list[str] = []
        self._head_bytes = 0
        self._tail_bytes = 0
        self.truncated = False

    def add(self, line: str) -> None:
        size = len(line.encode("utf-8")) + 1
        if not self.truncated and self._head_bytes + size <= self._HEAD_LIMIT:
            self._head.append(line)
            self._head_bytes += size
            return
        self.truncated = True
        self._tail.append(line)
        self._tail_bytes += size
        while self._tail and self._tail_bytes > self._TAIL_LIMIT:
            old = self._tail.pop(0)
            self._tail_bytes -= len(old.encode("utf-8")) + 1

    def lines(self) -> list[str]:
        return [*self._head, *self._tail]


class OpenAIHarnessBase(AgentDefinition):
    runtime = Runtime.API
    executable = None
    capabilities = Capabilities(
        streaming=True,
        sessions=False,  # 由数据库回放对话记录（transcript）
        native_system_prompt=True,
        tools=True,
        # 进程内内核自己实现 MCP 客户端与技能索引（见 harness_mcp / harness_skills）。
        mcp=True,
        permission_modes=False,
        working_directory=True,
        skills=True,
        # 接受 OPENAI_BASE_URL 覆盖。API 内核自己已采集真实请求 / 响应，
        # 网关只负责记账、**不重复写轨迹**（见 service 的 capture_trace 判定）。
        recording_gateway=True,
    )
    config_fields = (
        ConfigField(
            "max_steps",
            "单轮最大步数",
            FieldType.NUMBER,
            default=DEFAULT_MAX_STEPS,
            help="一轮用户消息内，最多允许多少次「调用工具 → 再推理」的往返。",
        ),
        ConfigField("allow_shell", "启用 shell 工具", FieldType.BOOLEAN, default=True),
        ConfigField(
            "shell_timeout",
            "shell 超时（秒）",
            FieldType.NUMBER,
            default=120,
            advanced=True,
        ),
        ConfigField(
            "temperature",
            "采样温度",
            FieldType.NUMBER,
            default=0.3,
            advanced=True,
        ),
        ConfigField("max_tokens", "最大输出 token 数", FieldType.NUMBER, advanced=True),
        ConfigField(
            "extra_headers",
            "额外 HTTP 请求头",
            FieldType.KEYVALUE,
            advanced=True,
            help="部分网关需要特定路由请求头时使用。",
        ),
        ConfigField(
            "extra_body",
            "额外请求体字段",
            FieldType.KEYVALUE,
            advanced=True,
        ),
        ConfigField(
            "mcp_connect_timeout",
            "MCP 连接超时（秒）",
            FieldType.NUMBER,
            default=15,
            advanced=True,
            help="单个 MCP 服务器连接 / 握手 / 列出工具的上限；失败只告警，不影响对话。",
        ),
        ConfigField(
            "mcp_call_timeout",
            "MCP 调用超时（秒）",
            FieldType.NUMBER,
            default=120,
            advanced=True,
            help="单次 MCP 工具调用的上限；超时会返回错误结果，模型可以继续。",
        ),
        ConfigField(
            "mcp_max_tools",
            "MCP 工具上限",
            FieldType.NUMBER,
            default=64,
            advanced=True,
            help="本轮回灌给模型的 MCP 工具数量上限，避免弱模型在过多工具间选错。",
        ),
    )

    def availability(self) -> Availability:
        return Availability(True, detail="进程内运行，无需本地可执行文件")

    def create_client(self) -> httpx.AsyncClient:
        """可被子类覆盖，便于测试或自定义传输层注入 httpx 客户端。"""
        return httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=20.0))

    def network_client(self, ctx: AgentContext) -> httpx.AsyncClient:
        """按内核的网络设置创建客户端；默认模式仍走 ``create_client``。

        ``direct`` / ``proxy`` / ``inherit`` 三分支与 MCP 传输共用
        :func:`kernel_http_client`，避免两条链路各走一套网络设置。
        """
        return kernel_http_client(
            ctx,
            timeout=httpx.Timeout(600.0, connect=20.0),
            factory=self.create_client,
        )

    # -- HTTP 请求 -----------------------------------------------------------

    def chat_completions_url(self, ctx: AgentContext) -> str:
        base = (ctx.gateway_url or self.default_gateway or "").rstrip("/")
        if not base:
            raise RuntimeError("进程内 API 型智能体必须填写网关地址")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def build_messages(self, ctx: AgentContext) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if ctx.system_prompt:
            messages.append({"role": "system", "content": ctx.system_prompt})
        for turn in ctx.history:
            role = turn.get("role")
            if role in ("user", "assistant") and turn.get("content"):
                messages.append({"role": role, "content": turn["content"]})
        messages.append({"role": "user", "content": ctx.prompt})
        return messages

    def request_payload(
        self,
        ctx: AgentContext,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        options = ctx.options
        if tools is None:
            tools = self.tool_specs(ctx) or []
        payload: dict[str, Any] = {
            "model": ctx.model or self.default_model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        # 空工具列表时省略 ``tools`` 字段：辅助运行（起标题）不需要工具，
        # 部分网关对 ``tools: null`` 也会报 400。
        if tools:
            payload["tools"] = tools
        if options.get("temperature") is not None:
            payload["temperature"] = float(options["temperature"])
        if options.get("max_tokens"):
            payload["max_tokens"] = int(options["max_tokens"])
        for key, value in (options.get("extra_body") or {}).items():
            payload[key] = value
        return payload

    def tool_specs(self, ctx: AgentContext) -> list[dict[str, Any]] | None:
        from .harness_tools import TOOL_SPECS

        return list(TOOL_SPECS)

    # -- 技能 / MCP 物化声明 --------------------------------------------------

    def skill_mount(self, ctx: AgentContext) -> SkillMount:
        """进程内内核没有原生技能目录；技能物化进对话隔离目录的 ``skills/``。"""
        return SkillMount(home_name=_HOME_NAME, skills_subdir=_SKILLS_SUBDIR)

    def mcp_mount(self, ctx: AgentContext) -> McpMount:
        """写一份**不含密钥**的清单。

        进程内内核不读配置文件；这份清单有两个用途：强制建出隔离家目录
        （任务进度卡凭据需要），以及排障 / 轨迹里能看到本轮挂了哪些服务器。
        """
        manifest = [
            {"name": spec.name, "slug": spec.slug, "transport": spec.transport}
            for spec in ctx.mcp_servers or []
        ]
        mounted = {spec.slug: spec.slug for spec in ctx.mcp_servers or []}
        return McpMount(
            home_name=_HOME_NAME,
            files={
                "mcp-servers.json": json.dumps(
                    manifest, ensure_ascii=False, indent=2
                )
            },
            mounted_names=mounted,
        )

    def skill_prompt(self, ctx: AgentContext, *, skills_root: Path) -> str | None:
        return render_skill_index(skills_root, ctx.skills)

    def mcp_compatibility(
        self,
        transport: str,
        auth_mode: str,
        *,
        bridge_context: McpBridgeContext | None = None,
    ) -> McpCompatibility:
        """进程内内核已验证的组合：**HTTP + Bearer + tools**。

                其它组合（stdio / sse 的独立身份）没有实测过，一律 ``unknown``：
                没有证据就不开放。
        """
        base = super().mcp_compatibility(transport, auth_mode)
        if base.status == "unsupported":
            return base
        if bridge_context is not None:
            return McpCompatibility(
                "unknown",
                "进程内内核 尚未验证本机受管 HTTP 入口",
            )
        return declared_mcp_compatibility(
            self.name,
            transport,
            auth_mode,
            shared_supported=("stdio", "http", "sse"),
            identity_supported=("http",),
            identity_reason=(
                f"进程内内核还没有验证过「{transport} + 独立身份」的组合"
            ),
        )

    skill_invocation_tool_names = ("read_skill",)

    def skill_invocation(self, tool_name: str, tool_input: dict[str, Any]) -> str | None:
        if tool_name != "read_skill":
            return None
        name = tool_input.get("name")
        return str(name) if isinstance(name, str) and name.strip() else None

    def http_headers(self, ctx: AgentContext) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if ctx.api_key:
            headers["Authorization"] = f"Bearer {ctx.api_key}"
        for key, value in (ctx.option("extra_headers") or {}).items():
            headers[str(key)] = str(value)
        return headers

    # -- 智能体循环 ----------------------------------------------------------

    async def stream(self, ctx: AgentContext) -> AsyncIterator[AgentEvent]:
        messages = self.build_messages(ctx)
        workspace = WorkspaceTools(
            root=ctx.workspace_dir or ".",
            allow_shell=bool(ctx.option("allow_shell", True)),
            timeout=int(ctx.option("shell_timeout", 120) or 120),
            # 智能体凭据只在子 shell 里可见；模型只知道变量名（见 app.credentials）。
            env=ctx.credentials,
        )
        max_steps = int(ctx.option("max_steps", DEFAULT_MAX_STEPS) or DEFAULT_MAX_STEPS)
        totals: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
        url = self.chat_completions_url(ctx)

        # 辅助运行（起标题）不发工具、不连 MCP、不注入技能索引。
        tools: list[dict[str, Any]] = (
            [] if ctx.auxiliary else list(self.tool_specs(ctx) or [])
        )
        skill_reader: SkillReader | None = None
        if not ctx.auxiliary and ctx.skills:
            skills_root = (
                Path(ctx.home_dir) / _SKILLS_SUBDIR if ctx.home_dir else None
            )
            skill_reader = SkillReader(skills_root, ctx.skills)
            tools.append(READ_SKILL_SPEC)

        pool = McpPool(
            ctx,
            connect_timeout=float(ctx.option("mcp_connect_timeout", 15) or 15),
            call_timeout=float(ctx.option("mcp_call_timeout", 120) or 120),
            max_tools=int(ctx.option("mcp_max_tools", 64) or 64),
            # inherit 模式下复用网关客户端的工厂（测试替换 create_client 也生效）；
            # direct / proxy 由 kernel_http_client 统一处理。
            client_factory=self.create_client,
        )
        try:
            if not ctx.auxiliary and ctx.mcp_servers:
                for warning in await pool.connect_all():
                    yield log(f"MCP：{warning}", "warn")
                tools.extend(pool.tool_specs())
            secrets = self._tool_secrets(ctx, pool)

            async with wrap_client(
                self.network_client(ctx), extra_hosts=[url]
            ) as client:
                for step in range(max_steps + 1):
                    payload = self.request_payload(ctx, messages, tools=tools)
                    if step == max_steps:
                        payload.pop("tools", None)
                    collected: dict[str, Any] = {
                        "content": "",
                        "reasoning": "",
                        "tool_calls": [],
                    }
                    try:
                        async for event in self._stream_request(
                            client, url, payload, ctx, collected, totals, step=step
                        ):
                            yield event
                    except httpx.HTTPStatusError as exc:
                        body = exc.response.text[:500]
                        yield error(f"网关返回 {exc.response.status_code}：{body}")
                        return
                    except httpx.HTTPError as exc:
                        yield error(f"网关请求失败：{exc}")
                        return

                    calls = collected["tool_calls"]
                    if not calls:
                        break

                    messages.append(
                        {
                            "role": "assistant",
                            "content": collected["content"] or None,
                            "tool_calls": [
                                {
                                    "id": c["id"],
                                    "type": "function",
                                    "function": {
                                        "name": c["name"],
                                        "arguments": c["arguments"],
                                    },
                                }
                                for c in calls
                            ],
                        }
                    )
                    async for event in self._execute_tools(
                        calls,
                        workspace,
                        messages,
                        ctx,
                        skill_reader=skill_reader,
                        pool=pool,
                        secrets=secrets,
                        step=step,
                    ):
                        yield event
        finally:
            # 无论正常结束、提前 return 还是被取消，都要收掉 MCP 子进程 / HTTP 连接。
            await pool.close()

        if totals["prompt_tokens"] or totals["completion_tokens"]:
            yield usage(**totals)

    def _tool_secrets(self, ctx: AgentContext, pool: McpPool) -> list[str]:
        """工具输出回填前要擦掉的值：智能体凭据 + 网关密钥 + MCP env / header。"""
        secrets: list[str] = []
        if ctx.credentials:
            secrets.extend(str(value) for value in ctx.credentials.values() if value)
        if ctx.api_key:
            secrets.append(ctx.api_key)
        secrets.extend(pool.secrets())
        return list(dict.fromkeys(secrets))

    async def _stream_request(
        self,
        client: httpx.AsyncClient,
        url: str,
        payload: dict[str, Any],
        ctx: AgentContext,
        collected: dict[str, Any],
        totals: dict[str, int],
        *,
        step: int,
    ) -> AsyncIterator[AgentEvent]:
        trace = ctx.trace
        headers = self.http_headers(ctx)
        started = time.monotonic()
        raw = _RawSse()
        status_code: int | None = None
        finish_reason: str | None = None
        chunk_count = 0
        step_usage: dict[str, int] = {}
        response_headers: dict[str, str] = {}
        raw_error_body: str | None = None

        if trace is not None:
            await trace.request(
                {
                    "transport": "http",
                    "method": "POST",
                    "url": url,
                    "model": payload.get("model"),
                    "headers": _trace_headers(headers),
                    "body": payload,
                    "step": step,
                },
                immediate=True,
            )

        def payload_for_response(
            error_text: str | None = None,
            *,
            error_body: str | None = None,
        ) -> dict[str, Any]:
            data: dict[str, Any] = {
                "transport": "http",
                "status_code": status_code,
                "headers": response_headers,
                "finish_reason": finish_reason,
                "usage": step_usage or None,
                "raw_sse": raw.lines(),
                "chunk_count": chunk_count,
                "step": step,
            }
            if error_body is not None:
                data["body"] = error_body
            elif error_text is None:
                data["assembled"] = {
                    "content": collected.get("content", ""),
                    "reasoning": collected.get("reasoning", ""),
                    "tool_calls": list(collected.get("tool_calls") or []),
                }
            if error_text:
                data["error"] = error_text
            return data

        try:
            async with client.stream("POST", url, json=payload, headers=headers) as response:
                status_code = response.status_code
                response_headers = _trace_response_headers(response.headers)
                if response.status_code >= 400:
                    raw_error_body = (await response.aread()).decode("utf-8", "replace")[:8192]
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    raw.add(line)
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    chunk_count += 1
                    if chunk.get("usage"):
                        for key in ("prompt_tokens", "completion_tokens"):
                            value = chunk["usage"].get(key, 0) or 0
                            totals[key] += value
                            step_usage[key] = step_usage.get(key, 0) + value
                    for choice in chunk.get("choices") or []:
                        # 补读 finish_reason（全仓库此前完全没读，见方案 §10 偏差 4）。
                        reason = choice.get("finish_reason")
                        if reason:
                            finish_reason = reason
                        delta = choice.get("delta") or {}
                        if delta.get("reasoning_content"):
                            collected["reasoning"] += delta["reasoning_content"]
                            yield thinking_delta(delta["reasoning_content"])
                        if delta.get("content"):
                            collected["content"] += delta["content"]
                            yield text_delta(delta["content"])
                        for call in delta.get("tool_calls") or []:
                            _merge_tool_call(collected["tool_calls"], call)
            if trace is not None:
                await trace.response(
                    payload_for_response(),
                    duration_ms=int((time.monotonic() - started) * 1000),
                    truncated=raw.truncated,
                )
        except (Exception, asyncio.CancelledError) as exc:
            if trace is not None:
                await trace.response(
                    payload_for_response(str(exc), error_body=raw_error_body),
                    duration_ms=int((time.monotonic() - started) * 1000),
                    error=str(exc),
                    truncated=raw.truncated,
                )
            raise
        # 本次请求实际携带的输入 token：多步工具循环里每一步都要更新，
        # 否则上下文窗口只会停在第一轮的旧数上。
        prompt_tokens = step_usage.get("prompt_tokens") or 0
        if prompt_tokens > 0:
            yield context_usage(prompt_tokens)

    async def _execute_tools(
        self,
        calls: list[dict[str, Any]],
        workspace: WorkspaceTools,
        messages: list[dict[str, Any]],
        ctx: AgentContext,
        *,
        skill_reader: SkillReader | None = None,
        pool: McpPool | None = None,
        secrets: Iterable[str] = (),
        step: int | None = None,
    ) -> AsyncIterator[AgentEvent]:
        # 工具输出可能回显凭据值（如 printenv），回填给模型的 messages 前先擦掉，
        # 否则模型在后续推理的上下文里能看到明文（事件流已有 scrub_event，这里补 messages 侧）。
        secret_list = list(secrets)
        for call in calls:
            name = call["name"] or "tool"
            try:
                arguments = json.loads(call["arguments"] or "{}")
            except json.JSONDecodeError:
                arguments = {}
            if not isinstance(arguments, dict):
                arguments = {}
            tc_event = tool_call(name, call["id"], **arguments)
            if step is not None:
                tc_event.payload["step"] = step
            yield tc_event
            try:
                if name == "read_skill" and skill_reader is not None:
                    output = skill_reader.call(**arguments)
                    is_error = False
                elif pool is not None and pool.owns(name):
                    result = await pool.call(name, arguments)
                    output, is_error = result.text, result.is_error
                else:
                    output = await workspace.call(name, arguments)
                    is_error = False
            except (ToolError, SkillReadError) as exc:
                output, is_error = str(exc), True
            except (TypeError, ValueError, AttributeError) as exc:
                # 模型可能把 name/path 传成数字 / 对象；不能因为一次坏入参把整轮打崩。
                output, is_error = f"工具入参不合法：{exc}", True
            if secret_list:
                output = scrub(output, secret_list)
            yield tool_result(call["id"], output, is_error)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": output if not is_error else f"ERROR: {output}",
                }
            )
        return

    async def probe_api(self, ctx: AgentContext) -> tuple[bool, str]:
        url = self.chat_completions_url(ctx)
        models_url = url[: -len("/chat/completions")] + "/models"
        # 连通性测试与正式运行用同一份内核网络设置。
        client_kwargs: dict[str, Any] = {}
        if ctx.network_mode == "direct":
            client_kwargs["trust_env"] = False
        elif ctx.network_mode == "proxy" and ctx.network_proxy:
            client_kwargs["proxy"] = ctx.network_proxy
        try:
            async with wrap_client(
                httpx.AsyncClient(timeout=15.0, **client_kwargs), extra_hosts=[models_url]
            ) as client:
                response = await client.get(models_url, headers=self.http_headers(ctx))
            if response.status_code < 400:
                return True, f"网关可达（HTTP {response.status_code}）"
            return False, f"网关返回 {response.status_code}：{response.text[:200]}"
        except httpx.HTTPError as exc:
            return False, f"无法连接网关：{exc}"

    # API 型智能体用不到，仅为满足基类契约而保留
    def build_invocation(self, ctx: AgentContext) -> Invocation:  # pragma: no cover
        raise NotImplementedError("进程内 API 型智能体不启动子进程")

    def parse_line(self, line: str, run: AgentRun) -> Iterable[AgentEvent]:  # pragma: no cover
        return ()


def _merge_tool_call(bucket: list[dict[str, Any]], chunk: dict[str, Any]) -> None:
    """OpenAI 会按 index 分片下发工具调用，这里做合并。"""
    index = chunk.get("index", 0)
    while len(bucket) <= index:
        bucket.append({"id": "", "name": "", "arguments": ""})
    slot = bucket[index]
    if chunk.get("id"):
        slot["id"] = chunk["id"]
    function = chunk.get("function") or {}
    if function.get("name"):
        slot["name"] = function["name"]
    if function.get("arguments"):
        slot["arguments"] += function["arguments"]


#: 用户自建内核的默认徽标（沿用通用 OpenAI 兼容图标）。
CUSTOM_KERNEL_LOGO = "/icons/kernels/openai.webp"


def build_custom_definition(
    *,
    kernel_id: str,
    name: str,
    vendor: str,
    description: str,
    base_url: str,
    models: list[str],
    default_model: str | None,
    gateway_id: str,
    logo: str | None = None,
) -> AgentDefinition:
    """按用户配置构造一个 OpenAI 兼容内核实例（只构造，不注册）。

    配置来自 ``CustomKernel`` 与随行的 ``Gateway``；框架层读出后把**纯值**传进来，
    适配器仍然不碰数据库 / 上层模块（铁律 2）。实例由框架层登记进注册表。
    """
    definition = OpenAICompatibleHarness()
    definition.id = kernel_id
    definition.name = name
    definition.vendor = vendor
    definition.description = description
    definition.default_gateway = base_url
    definition.default_models = list(models)
    definition.default_model = default_model or (models[0] if models else None)
    definition.logo = logo or CUSTOM_KERNEL_LOGO
    definition.logo_style = "image"
    definition.selectable = True
    definition.auto_provision = False
    definition.custom = True
    definition.preferred_gateway_id = gateway_id
    return definition


@register_agent
class OpenAICompatibleHarness(OpenAIHarnessBase):
    id = "openai-harness"
    name = "OpenAI 兼容内核"
    vendor = "通用"
    description = (
        "任意兼容 /chat/completions 的端点，由内置工具循环驱动。"
        "覆盖 OpenRouter、vLLM、Ollama、Kimi、GLM 等。"
    )
    api_key_env = "OPENAI_API_KEY"
    base_url_env = "OPENAI_BASE_URL"
    default_gateway = "https://api.openai.com/v1"
    default_model = "gpt-4o-mini"
    protocol = "openai"
    #: 当前 harness 只走 /chat/completions，usage 是 OpenAI Chat 形状。
    usage_protocol = PROTOCOL_OPENAI_CHAT
    default_auth_style = "bearer"
    default_models = ["gpt-4o-mini"]
    logo = "/icons/kernels/openai.webp"
    #: OpenAI 的立体徽标是真彩色的，按原色显示才认得出来。
    logo_style = "image"
    #: 通用兼容模板：不在「新建智能体」的内核下拉里推荐，存量智能体照旧可用。
    selectable = False
