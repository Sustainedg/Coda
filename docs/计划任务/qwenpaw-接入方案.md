# QwenPaw 接入方案

> **修订说明（2026-12-04）：QwenPaw 只能按常驻进程接入。**
> 正式方案见 [`qwenpaw-常驻进程接入方案.md`](./qwenpaw-常驻进程接入方案.md)。
> 本文保留为 ACP / REST 协议调研与按会话 ACP 的参考，不再作为默认接入路径。

> 状态：**方案评审稿，尚未落地**。
> 调研对象：`agentscope-ai/QwenPaw`（PyPI `qwenpaw`，2.3.x 系列；Python 3.11–3.13）。
> 事实基线：Coda 当前工作区。**代码是唯一事实来源**；本文与代码冲突时以代码为准。
>
> 相关文档：`AGENTS.md`（铁律与分层）、`docs/架构/architecture.md`（运行时序）、
> `docs/架构/usage-normalization.md`（用量口径）、`docs/cli/claude-code.md`、
> `docs/计划任务/pi-coding-agent-接入方案.md`、`docs/计划任务/opencode-接入方案.md`。

---

## 0. 一句话结论

**QwenPaw 不是编码 CLI，而是一个自托管的个人 AI 助理服务。** 它有两种官方接入面：

1. **REST API**：`qwenpaw app` 起一个常驻服务，`POST /api/console/chat` 返回 SSE；
2. **ACP Server**：`qwenpaw acp` 通过 stdio JSON-RPC 把自己暴露成一个 ACP agent。

给 Coda 接入时，推荐：

> **P0 做 ACP 适配器 `qwenpaw`：每轮一个 `qwenpaw acp` 子进程，NDJSON JSON-RPC；用 `--runtime-provider openai-env` 注入网关；用 `session/new` 的 `mcpServers` 注入平台 MCP；用隔离的 `QWENPAW_WORKING_DIR` 承载人格、技能、会话和记忆。**
>
> **P1 再做 REST sidecar**：如果生产环境更看重「一次启动、长期复用、QwenPaw 自己管记忆/频道」，就用 `qwenpaw app` + `POST /api/console/chat`。

原因：

- ACP 与现有平台「一轮一进程 + 子进程 JSON-RPC」的骨架最接近，能复用 `stdin_hold` / `AgentRun.send()`；
- ACP 能在 `session/new` 里按会话注入 MCP，最贴合平台「严格仅分配」；
- ACP 能通过 `--runtime-provider openai-env` 直接吃平台网关，不用改 QwenPaw 的全局配置；
- REST 更适合长驻、多会话、QwenPaw 自己管理记忆/频道的生产部署，但需要平台新增「服务生命周期管理」。

> **注意**：QwenPaw 的 ACP 启动很重（Python 依赖多、首次 workspace bootstrap 可能需要 10–60 秒）。
> P0 先接受「首 token 慢」；如果体验不可接受，P1 必须做常驻 ACP 进程池或 REST sidecar。
>
> **调研边界**：本文基于 QwenPaw 2.3.x 的官方文档与源码（`src/qwenpaw/agents/acp/`、
> `cli/acp_cmd.py`、技能/人格/配置文档）整理；ACP 帧格式用仓库内的
> `tests/integration/fixtures/acp_mock_runner.py` 与 `acp` SDK 交叉核对。
> 由于 QwenPaw 依赖较重，本次**未在本机完整安装启动**，落地前必须做一次真实
> `qwenpaw acp` 握手与权限/usage 联调。

---

## 1. 先搞清楚 QwenPaw 是什么

### 1.1 定位

QwenPaw 是 AgentScope 团队的个人 AI 助理：

- 支持钉钉、飞书、微信、Discord、Telegram、iMessage、QQ 等频道；
- 有 Web Console、TUI、桌面应用；
- 有三层记忆（工作上下文、逐字历史、ReMe 知识库）；
- 有 Skills、插件市场、MCP、定时任务、多智能体、ACP 编排；
- 自带 Sandbox、Tool Guard、File Guard、Skill Scanner、Access Policy；
- 数据默认在本地 `~/.qwenpaw`，也可 Docker / 云端部署。

**它不是 Claude Code / Codex / Pi / OpenCode 那种「一个 prompt 跑一轮代码」的 CLI**，
而是一个有自己会话、记忆、频道、插件体系的服务。接入时要先决定边界：

- 让 QwenPaw 继续做「主控」，Coda 只是它的一个客户端？
- 还是让 Coda 做「主控」，QwenPaw 只是 Coda 的一个内核？

本文按第二种（Coda 主控、QwenPaw 作为内核）设计；如果要做第一种，直接用 REST/频道即可。

### 1.2 安装与运行

| 项 | 事实 |
| --- | --- |
| PyPI | `qwenpaw`（Python >=3.11,<3.14） |
| 安装 | `pip install qwenpaw` / `uv tool install qwenpaw` / `pipx install qwenpaw` |
| 初始化 | `qwenpaw init --defaults`（或交互式 `qwenpaw init`） |
| Web 控制台 | `qwenpaw app`，默认 `http://127.0.0.1:8088/` |
| TUI | `qwenpaw` / `qwenpaw tui --resume <id>` |
| ACP Server | `qwenpaw acp [--agent <id>] [--workspace <dir>] [--runtime-provider openai-env]` |
| 工作目录 | `QWENPAW_WORKING_DIR`，默认 `~/.qwenpaw` |
| 密钥目录 | `QWENPAW_SECRET_DIR`，默认 `~/.qwenpaw.secret` |
| 配置 | `$QWENPAW_WORKING_DIR/config.json` + `workspaces/{agent_id}/agent.json` |
| 技能 | `skill_pool/` + `workspaces/{agent_id}/skills/` + `skill.json` |
| 人格 | `workspaces/{agent_id}/AGENTS.md` / `SOUL.md` / `PROFILE.md` |

### 1.3 三种「接入」方向

| 方向 | 说明 | 是否适合 Coda |
| --- | --- | --- |
| QwenPaw 作为 **ACP Server** | `qwenpaw acp`，外部客户端连进来 | ✅ P0 推荐 |
| QwenPaw 作为 **REST 服务** | `qwenpaw app`，HTTP/SSE | ✅ P1 |
| QwenPaw 作为 **ACP Client / 编排者** | QwenPaw 通过 `delegate_external_agent` 调 OpenCode / Qwen Code / Claude Code / Codex | ❌ 这是 QwenPaw 去调别人，不是 Coda 接 QwenPaw |
| QwenPaw 接 **IM 频道** | 钉钉/飞书/微信等插件 | ❌ 不是内核接入；是它自己的频道能力 |

---

## 2. 现有 CLI 内核的接入骨架

所有 CLI 内核都走同一套：

```python
@register_agent
class SomeAgent(AgentDefinition):
    id = "some"
    runtime = Runtime.CLI
    executable = "some"
    capabilities = Capabilities(...)
    config_fields = (ConfigField(...), ...)

    def build_invocation(self, ctx: AgentContext) -> Invocation: ...
    def parse_line(self, line: str, run: AgentRun) -> Iterable[AgentEvent]: ...
```

QwenPaw 的 ACP 接入可以直接复用 Codex app-server 的模式：

- `Invocation.stdin` 只放第一帧 `initialize`；
- `Invocation.stdin_hold = True`；
- 解析到响应后用 `AgentRun.send()` 发下一帧；
- 用 `AgentRun.mark_done()` 收工；
- 运行层统一写 stdin、读 stdout、擦除密钥。

---

## 3. ACP 协议：QwenPaw 的「可编程内核」接口

### 3.1 进程与传输

```bash
qwenpaw acp \
  [--agent <agent_id>] \
  [--workspace <workspace_dir>] \
  [--debug] \
  [--local-diagnostics] \
  [--runtime-provider openai-env] \
  [--agent-mode <mode>] \
  [--goal-token-budget <n>]
```

- stdio JSON-RPC 2.0；
- **NDJSON**：一行一个 JSON 对象；stdout 只放协议，stderr 放日志；
- 进程通过 stdin/stdout 与客户端通信，直到客户端关闭 stdin。

### 3.2 方法

| 方向 | 方法 | 说明 |
| --- | --- | --- |
| client → agent | `initialize` | 握手，返回 agentCapabilities / agentInfo |
| client → agent | `session/new` | 新建会话；可带 `cwd`、`mcpServers` |
| client → agent | `session/load` | 按 id 加载 / 接入已有会话 |
| client → agent | `session/resume` | 恢复关闭的会话 |
| client → agent | `session/list` | 列出活跃会话 |
| client → agent | `session/close` | 关闭并清理会话 |
| client → agent | `session/prompt` | 发送用户消息，流式返回 |
| client → agent | `session/set_model` | 切换模型 |
| client → agent | `session/set_config_option` | 切换配置项（如 `mode`） |
| client → agent | `session/cancel` | 通知取消当前 prompt |
| agent → client | `session/update` | 流式更新通知 |
| agent → client | `session/request_permission` | 工具权限请求，需要客户端回复 |

### 3.3 流式更新

`session/update` 的 `params.update.sessionUpdate` 可能是：

| 类型 | 平台事件 |
| --- | --- |
| `agent_message_chunk` | `text_delta` |
| `agent_thought_chunk` | `thinking_delta` |
| `tool_call` | `tool_call` |
| `tool_call_update` | `tool_result` |
| `usage_update` | `context_usage` / `context.window` |
| `available_commands_update` | 忽略 / `log(debug)` |
| `current_mode_update` | 忽略 |
| `plan` | 忽略 / 可选展示 |

### 3.4 权限请求

QwenPaw 在工具执行前可能发：

```json
{
  "jsonrpc": "2.0",
  "id": 9001,
  "method": "session/request_permission",
  "params": {
    "sessionId": "sess-1",
    "toolCall": {
      "toolCallId": "t1",
      "title": "run_shell",
      "kind": "execute",
      "status": "pending",
      "rawInput": {"command": "rm -rf /tmp/x"}
    },
    "options": [
      {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
      {"optionId": "deny", "name": "Deny", "kind": "reject_once"}
    ]
  }
}
```

客户端回复：

```json
{"jsonrpc":"2.0","id":9001,"result":{"outcome":{"outcome":"selected","optionId":"allow"}}}
```

拒绝 / 取消：

```json
{"jsonrpc":"2.0","id":9001,"result":{"outcome":{"outcome":"cancelled"}}}
```

### 3.5 用量

QwenPaw 通过两种方式上报：

1. `agent_message_chunk` 的 `_meta.usage`：

```json
{
  "usage": {
    "inputTokens": 1234,
    "outputTokens": 56,
    "totalTokens": 1290,
    "model": "qwen3-coder",
    "contextSize": 128000,
    "compactRatio": 0.8
  }
}
```

2. `usage_update`：

```json
{"sessionUpdate":"usage_update","used":1234,"size":128000}
```

平台可以把 `usage_update` 直接映射成 `context.usage` / `context.window`。

---

## 4. 推荐方案：ACP 适配器（P0）

### 4.1 元数据与能力

| 项 | 值 |
| --- | --- |
| 适配器文件 | `backend/app/agents/builtin/qwenpaw.py` |
| `id` / `name` | `qwenpaw` / `QwenPaw` |
| `vendor` | `AgentScope` |
| `runtime` | `Runtime.CLI` |
| `executable` | `qwenpaw` |
| `protocol` | `openai`（网关协议由 `gateway_api` 决定） |
| `usage_protocol` | 新增 `PROTOCOL_QWENPAW = "qwenpaw"` |
| `default_auth_style` | `bearer` |
| `api_key_env` | `OPENAI_API_KEY`（ACP runtime provider 用） |
| `base_url_env` | `OPENAI_BASE_URL` |
| `default_gateway` | `None` |
| `default_model` | `None` |
| `provisioner` | `uv tool install qwenpaw` / `pipx install qwenpaw` |
| `logo` | `/icons/kernels/qwenpaw.svg`（`mask`） |
| `auto_provision` / `selectable` | `True` / `True` |

`Capabilities`：

```text
streaming=True  sessions=True  native_system_prompt=True  tools=True
mcp=True        skills=True    working_directory=True
permission_modes=False          recording_gateway=True
```

### 4.2 启动命令

```text
qwenpaw acp
  --agent default
  [--agent-mode code]          # 可选：启用 Python 工具编排
  [--debug]                    # 仅排障
  [--local-diagnostics]        # 可选：把真实错误透给客户端
```

- `cwd = ctx.workspace_dir`；
- `stdin` 第一帧是 `initialize`；
- `stdin_hold=True`；
- 后续帧由 `AgentRun.send()` 发出。

### 4.3 环境变量与隔离

| 变量 | 值 / 作用 |
| --- | --- |
| `QWENPAW_WORKING_DIR` | `<ctx.home_dir>/qwenpaw` |
| `QWENPAW_SECRET_DIR` | `<ctx.home_dir>/qwenpaw.secret` |
| `QWENPAW_KEYRING_ACCOUNT` | 可选；开发/隔离安装时避免与真实安装共用 keyring |
| `OPENAI_BASE_URL` | 平台网关地址（ACP runtime provider） |
| `OPENAI_API_KEY` | 平台密钥 |
| `OPENAI_MODEL` | 模型 id |
| `QWENPAW_MODEL_INFO_JSON` | 模型元信息（protocol / 上下文 / 最大输出 / 工具支持） |
| `XDG_CACHE_HOME` | `<ctx.home_dir>/cache`（避免污染真实缓存） |
| `CI` | `1` |
| `NO_COLOR` | `1` |

`QWENPAW_WORKING_DIR` 下：

```text
<home>/qwenpaw/
  config.json
  workspaces/
    default/
      agent.json
      AGENTS.md
      SOUL.md
      PROFILE.md
      skills/
      skill.json
  skill_pool/
<home>/qwenpaw.secret/
```

### 4.4 网关注入

QwenPaw ACP 有一个专门的「临时 provider」入口：

```bash
qwenpaw acp --runtime-provider openai-env
```

它读取：

- `OPENAI_BASE_URL`
- `OPENAI_API_KEY`
- `OPENAI_MODEL`
- 可选 `QWENPAW_MODEL_INFO_JSON`

`QWENPAW_MODEL_INFO_JSON` 可以指定：

```json
{
  "protocol": "chat",
  "max_input_tokens": 200000,
  "max_output_tokens": 16384,
  "supports_tool_calling": true
}
```

`protocol` 支持 `chat` / `responses` / `anthropic`，因此：

| 平台网关协议 | `protocol` |
| --- | --- |
| OpenAI Chat | `chat` |
| OpenAI Responses | `responses` |
| Anthropic Messages | `anthropic` |

这是 QwenPaw 接入里最关键的「不用改它全局配置」的缝：平台只注入环境变量，
运行时 provider 不落盘，进程结束就消失。

> P0 要求智能体绑定一个兼容网关。没有 `OPENAI_BASE_URL` / `OPENAI_API_KEY` /
> `OPENAI_MODEL` 时，`--runtime-provider openai-env` 会直接报缺环境变量；
> 官方账号登录态不在 P0 范围内。

### 4.5 人格

QwenPaw 的系统提示词由工作区里的 Markdown 人设文件组成：

```text
workspaces/default/
  AGENTS.md    # 操作规范、记忆策略、工具说明
  SOUL.md      # 核心身份、风格、边界
  PROFILE.md   # 身份信息与用户资料
```

平台 `ctx.system_prompt`（核心记忆 + 用户偏好 + 知识库提示 + 人格）可以：

- 写入 `SOUL.md`（推荐）；
- 追加到 `AGENTS.md`（不推荐，会覆盖 QwenPaw 的操作规范）；
- 或写一个 `PLATFORM.md`，并把它加入 `agent.json.system_prompt_files`。

P0 建议：

1. 首次运行让 QwenPaw bootstrap 创建默认 `AGENTS.md` / `SOUL.md` / `PROFILE.md`；
2. 之后每轮把平台人格写入 `SOUL.md`；
3. 不覆盖 `AGENTS.md`，保留 QwenPaw 自己的安全 / 记忆 / 工具规范；
4. 记录 `system_prompt_files` 的实际顺序，避免人格被放在不期望的位置。

### 4.6 技能

QwenPaw 的技能分两层：

- 技能池：`$QWENPAW_WORKING_DIR/skill_pool/`
- 工作区副本：`$QWENPAW_WORKING_DIR/workspaces/{agent_id}/skills/`

平台只需要物化「工作区副本」：

```python
SkillMount(
    home_name="qwenpaw-home",
    skills_subdir="qwenpaw/workspaces/default/skills",
)
```

并写 `skill.json` 清单：

```json
{
  "schema_version": "workspace-skill-manifest.v1",
  "version": 1,
  "skills": {
    "my-skill": {
      "enabled": true,
      "channels": ["all"],
      "source": "headless"
    }
  }
}
```

- 每个技能目录含 `SKILL.md`；
- 未分配的技能不写、也不 enable；
- 如果 QwenPaw 的 Skill Scanner 拦截，按它的提示修正，不要绕过；
- `skill_invocation()`：QwenPaw 通过工具加载技能，工具名/参数需真实联调后识别；
  P0 可先返回 `None`，P1 再补统计。

### 4.7 MCP

ACP 的 `session/new` / `session/load` 支持 `mcpServers`：

```json
{
  "cwd": "/path/to/workspace",
  "mcpServers": [
    {
      "name": "coda-task-card",
      "command": "python3",
      "args": ["-I", "/path/to/task_card_mcp_server.py"],
      "env": [
        {"name": "TOKEN", "value": "..."}
      ]
    },
    {
      "type": "http",
      "name": "my-http-mcp",
      "url": "https://example.com/mcp",
      "headers": [
        {"name": "Authorization", "value": "Bearer ..."}
      ]
    }
  ]
}
```

映射：

| 平台 `McpServerSpec` | ACP |
| --- | --- |
| `transport=stdio` | `{name, command, args, env:[{name,value}]}` |
| `transport=http` | `{type:"http", name, url, headers:[{name,value}]}` |
| `transport=sse` | `{type:"sse", name, url, headers:[{name,value}]}` |

- 任务卡 MCP 由框架追加到 `ctx.mcp_servers`，同样传入；
- QwenPaw 会把这些 server 变成 **transient DriverCards**，默认策略是 `ASK`；
  适配器必须处理 `session/request_permission`（见 4.9）；
- `mcp_mount(ctx)` 仍要实现（架构守卫要求），可以只写一份审计清单/说明，
  真正注入在 `build_invocation()` / `parse_line()` 里完成；
- `discover_mcp_servers()` 可以只读扫描真实 `~/.qwenpaw` 的 `agent.json`，
  失败返回空列表，不得抛错。

### 4.8 会话

- `ctx.session_id` 存在 → 发 `session/load`：

```json
{"jsonrpc":"2.0","id":2,"method":"session/load","params":{
  "cwd":"/path/to/workspace",
  "sessionId":"<ctx.session_id>",
  "mcpServers":[...]
}}
```

- 没有 / load 失败 → 发 `session/new`：

```json
{"jsonrpc":"2.0","id":2,"method":"session/new","params":{
  "cwd":"/path/to/workspace",
  "mcpServers":[...]
}}
```

- 从响应 `result.sessionId` 拿到会话 id，发 `session` 事件；
- 之后发 `session/prompt`：

```json
{"jsonrpc":"2.0","id":3,"method":"session/prompt","params":{
  "sessionId":"...",
  "prompt":[{"type":"text","text":"<ctx.prompt>"}]
}}
```

- 收到 `session/prompt` 响应后 `run.mark_done()`；
- 可选先发 `session/close`，再收工。

### 4.9 权限处理

平台没有人工审批入口，必须二选一：

| 配置 | 行为 |
| --- | --- |
| `auto_approve=True`（默认） | 在 `options` 里选第一个 `kind` 以 `allow` 开头的选项；没有则 `cancelled` |
| `auto_approve=False` | 直接回 `cancelled`，模型收到拒绝反馈继续 |

同时记录一条 `log(warn)`：

```text
QwenPaw 请求执行「<title>」；平台无人审批，已自动放行/拒绝
```

> 自动放行只适合可信工作目录 / 容器；不可信目录请关闭 `auto_approve`，
> 或把 QwenPaw 的 Tool Guard 配置为更严格的模式。

### 4.10 事件解析

`parse_line()` 处理 JSON-RPC 三类帧：

1. **带 `id` + `result` / `error`**：客户端请求的响应；
2. **带 `id` + `method`**：agent 反向请求（权限）；
3. **只有 `method`**：通知（`session/update`）。

状态建议：

```python
run.state["pending"] = {}          # id -> "initialize" / "session" / "prompt"
run.state["session_emitted"] = None
run.state["tool_seen"] = set()
```

| ACP 帧 | 平台事件 |
| --- | --- |
| `initialize` response | 无（记录版本 / 能力） |
| `session/new` / `session/load` response | `session(sessionId)`，随后发 `session/prompt` |
| `session/update` → `agent_message_chunk` | `text_delta(content.text)` |
| `session/update` → `agent_thought_chunk` | `thinking_delta(content.text)` |
| `session/update` → `tool_call` | `tool_call(title, toolCallId, **rawInput)` |
| `session/update` → `tool_call_update` status=completed | `tool_result(toolCallId, flatten(content), False)` |
| `session/update` → `tool_call_update` status=failed | `tool_result(toolCallId, error/content, True)` |
| `session/update` → `usage_update` | `context_usage(used)` + `context_window(size)` |
| `agent_message_chunk._meta.usage` | `usage_raw(usage)` + `context_usage(inputTokens)` |
| `session/request_permission` | 回权限结果，`log(warn)` |
| `session/prompt` response | `run.mark_done()`；`stopReason=cancelled` 记 `log`，`refusal` 记 `log` |
| JSON-RPC `error` | `error(message)` + `run.mark_done()` |
| 其他 | `log(debug)` |

注意：

- `agent_message_chunk` 可能是空文本 + 只有 `_meta.usage`；
- `tool_call_update` 需要按 `toolCallId` 对应到 `tool_call`；
- ACP 的 `content` 是 content block 数组，用 `flatten_content()` 收敛；
- QwenPaw 可能发 keepalive（空 `agent_message_chunk` + `_meta`），忽略即可；
- 不要假设 `session/update` 顺序严格；按 id / 类型做容错。

### 4.11 用量

QwenPaw 的 ACP usage 是归一化后的 camelCase：

```json
{"inputTokens":1234,"outputTokens":56,"totalTokens":1290,"contextSize":128000}
```

新增 `PROTOCOL_QWENPAW = "qwenpaw"`：

```python
_RULES[PROTOCOL_QWENPAW] = ProtocolRules(
    protocol=PROTOCOL_QWENPAW,
    cache_in_input=None,       # QwenPaw 没有把缓存明细透到 ACP
    reasoning_in_output=None,  # 未透出 reasoning
    verified=False,
)

def _normalize_qwenpaw(raw):
    input_tokens = _num0(raw, "inputTokens")
    output = _num0(raw, "outputTokens")
    return _finish(
        input_tokens=input_tokens,
        output_tokens=output,
        cache_read=0,
        cache_creation=0,
        reasoning=None,
        context=input_tokens,
    )
```

- `usage_update.used` → `context.usage`；
- `usage_update.size` → `context.window`；
- `contextSize` 也可以补 `context.window`；
- 缓存明细缺失时不要伪造；真实计费优先以记录网关为准。

### 4.12 安装与更新

QwenPaw 是 Python 包，平台目前没有现成的 Python provisioner，建议：

| 方案 | 命令 |
| --- | --- |
| `uv`（推荐） | `uv tool install --python 3.12 qwenpaw` |
| `pipx` | `pipx install qwenpaw` |
| 官方脚本 | `curl -fsSL https://qwenpaw.agentscope.io/install.sh \| bash` |

`RuntimeProvisioner`：

```python
RuntimeProvisioner(
    manager="uv",
    package="qwenpaw",
    install_argv=["uv", "tool", "install", "--python", "3.12", "qwenpaw"],
    update_argv=["uv", "tool", "upgrade", "qwenpaw"],
    uninstall_argv=["uv", "tool", "uninstall", "qwenpaw"],
    latest_argv=["uv", "pip", "index", "versions", "qwenpaw"],  # 或走 PyPI JSON
    homepage="https://qwenpaw.agentscope.io",
)
```

注意：

- Python 必须在 3.11–3.13；
- 依赖很重（agentscope、playwright、reme、onnxruntime 等），首次安装可能几分钟、数 GB；
- 首次 `qwenpaw acp` 要 bootstrap workspace，可能 10–60 秒；
- `qwenpaw --version` 用于可用性探测；
- 不建议把 QwenPaw 装进平台后端自己的 venv，避免依赖冲突；用 `uv tool` / `pipx`
  或独立虚拟环境。

### 4.13 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `gateway_api` | select | `chat` | `chat` / `responses` / `anthropic`，写 `QWENPAW_MODEL_INFO_JSON.protocol` |
| `agent_mode` | select | `default` | `default` / `code` / `goal` / `mission`；对应 `--agent-mode` |
| `auto_approve` | boolean | `true` | ACP 权限请求自动放行；不可信目录关闭 |
| `max_output_tokens` | number（高级） | 16384 | 写 `max_output_tokens` |
| `extra_args` | string_list（高级） | 空 | 兜底旗标 |
| `env` | keyvalue（高级） | 空 | 子进程环境 |

`permission_modes` / `file_access_scope` 不提供固定档位：QwenPaw 的权限是
Tool Guard + ACP 权限请求，不是 Claude Code 那种档位。

### 4.14 安全边界与已知限制

1. **启动重**：每轮一个 `qwenpaw acp` 进程，首 token 慢；P1 需要常驻进程池 / REST；
2. **安装重**：Python + 大量依赖 + 浏览器运行时；
3. **QwenPaw 自己的记忆 / 技能 / 频道体系**：与平台核心记忆、技能分配有重叠，要明确边界；
4. **权限自动放行**：`auto_approve=True` 只适合可信目录；
5. **缓存用量缺失**：ACP 不透出 cache read/write，平台只能按 inputTokens 记账；
6. **原生压缩不可见**：ACP 没有 `context.compacted` 事件，平台压缩仍是主机制；
7. **Session load 语义**：依赖 QwenPaw 持久化；load 失败要回退 `session/new`；
8. **QwenPaw 版本漂移**：ACP 协议、usage meta、技能 manifest 都可能变；
9. **keyring / 密钥**：QwenPaw 默认用系统 keyring；隔离安装要确认 headless 环境可用；
10. **网络 / 遥测**：QwenPaw 可能发版本检查、模型目录、插件网络请求，需按部署策略关闭/代理。

---

## 5. 备选方案：REST sidecar（P1）

如果不想每轮起一个重进程，或者希望 QwenPaw 自己管理记忆 / 频道 / 多会话：

### 5.1 形态

```bash
qwenpaw app --port 8088
```

平台后端作为 HTTP 客户端：

```http
POST /api/console/chat
Content-Type: application/json
X-Agent-Id: default
Authorization: Bearer <token>   # 远端才需要；localhost 免认证

{
  "input": [{"role":"user","content":[{"type":"text","text":"..."}]}],
  "session_id": "coda-conv-123",
  "user_id": "coda-user-1",
  "channel": "console"
}
```

响应是 SSE：

```text
data: {"sequence_number":2,"object":"response","status":"in_progress","output":[...]}
data: {"sequence_number":3,"object":"response","status":"completed","usage":{...}}
```

### 5.2 适配器形态

- `Runtime.API`；
- `stream(ctx)` 用 `httpx.AsyncClient.stream()` 读 SSE；
- `ctx.prompt` → `input`；
- `ctx.session_id` → `session_id`；
- 平台智能体 → QwenPaw `X-Agent-Id`（需要配置一个 agent_id）；
- `usage` → `usage_raw` / `context.usage`；
- 不启动子进程，不需要 `stdin_hold`。

### 5.3 服务生命周期

需要平台决定：

| 模式 | 说明 |
| --- | --- |
| 外部服务 | 用户自己 `qwenpaw app`，平台只填 base URL / token |
| 桌面 sidecar | 桌面端启动/停止 QwenPaw 子进程，平台连 localhost |
| 一用户一实例 | 每个平台用户一个 QwenPaw working dir / port |
| Hub 多用户 | QwenPaw Hub 统一托管，平台连 Hub |

P0 不建议平台托管服务；P1 再按部署形态做。

### 5.4 REST 的取舍

| 优点 | 缺点 |
| --- | --- |
| 一次启动、长期复用，首 token 快 | 需要服务生命周期、端口、健康检查、认证 |
| QwenPaw 自己管记忆 / 技能 / 频道 / 定时任务 | 平台技能 / MCP 分配不能自动映射 |
| 适合多会话、多用户 | 多租户隔离、keyring、数据目录要额外设计 |
| SSE 协议简单 | 事件粒度比 ACP 粗，权限交互有限 |

---

## 6. 代码改动清单

### 6.1 新增

| 文件 | 内容 |
| --- | --- |
| `backend/app/agents/builtin/qwenpaw.py` | ACP 适配器：元数据、provisioner、`build_invocation`、`parse_line`、`skill_mount`、`discover_skills`、`mcp_mount`、`discover_mcp_servers`、`_write_persona`、`_write_skill_manifest` |
| `frontend/public/icons/kernels/qwenpaw.svg` | QwenPaw 的 paw/π 标（mask） |
| `docs/cli/qwenpaw.md` | 单内核接入说明 |
| `backend/tests/test_qwenpaw_adapter.py` | ACP 帧、argv/env、MCP 映射、技能/人格、用量 |

### 6.2 修改

| 文件 | 改动 |
| --- | --- |
| `backend/app/agents/metering.py` | 新增 `PROTOCOL_QWENPAW`、规则、归一化 |
| `backend/tests/test_usage_normalize.py` | 加 QwenPaw usage 样本 |
| `backend/tests/test_usage_wiring.py` | 加 `("qwenpaw", PROTOCOL_QWENPAW)` |
| `backend/tests/test_architecture.py` | `BUILTIN_IDS` 加 `qwenpaw` |
| `docs/cli/README.md` | 能力表加一行 |
| `docs/架构/usage-normalization.md` | 协议表加 `qwenpaw` |

**不需要改**：`runtime/runner.py`、`runtime/service.py`、`api/*`、前端页面与表单。
ACP 走现有的 `stdin_hold` / `AgentRun.send()` / `mark_done()` 路径。

### 6.3 适配器骨架

```python
@register_agent
class QwenPawAgent(AgentDefinition):
    id = "qwenpaw"
    name = "QwenPaw"
    vendor = "AgentScope"
    runtime = Runtime.CLI
    executable = "qwenpaw"
    api_key_env = "OPENAI_API_KEY"
    base_url_env = "OPENAI_BASE_URL"
    usage_protocol = PROTOCOL_QWENPAW
    capabilities = Capabilities(
        streaming=True, sessions=True, native_system_prompt=True,
        tools=True, mcp=True, skills=True, working_directory=True,
        permission_modes=False, recording_gateway=True,
    )
    config_fields = (...)
    provisioner = RuntimeProvisioner(...)

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        home = Path(ctx.home_dir)
        self._write_persona(home, ctx)
        self._write_skill_manifest(home, ctx)
        argv = [
            "qwenpaw", "acp",
            "--agent", "default",
            "--local-diagnostics",
        ]
        if ctx.option("agent_mode"):
            argv += ["--agent-mode", str(ctx.option("agent_mode"))]
        env = self.effective_env(ctx)
        env.update({
            "QWENPAW_WORKING_DIR": str(home / "qwenpaw"),
            "QWENPAW_SECRET_DIR": str(home / "qwenpaw.secret"),
            "OPENAI_MODEL": ctx.model or "",
            "QWENPAW_MODEL_INFO_JSON": json.dumps({
                "protocol": ctx.option("gateway_api", "chat"),
                "max_input_tokens": ctx.context_limit_tokens or 128000,
                "max_output_tokens": int(ctx.option("max_output_tokens", 16384)),
                "supports_tool_calling": True,
            }),
            "XDG_CACHE_HOME": str(home / "cache"),
            "CI": "1",
            "NO_COLOR": "1",
        })
        initialize = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "coda", "version": "1.0"},
            },
        }
        return Invocation(
            argv=argv,
            env=env,
            cwd=ctx.workspace_dir,
            stdin=json.dumps(initialize, ensure_ascii=False) + "\n",
            stdin_hold=True,
        )

    def parse_line(self, line: str, run: AgentRun) -> Iterable[AgentEvent]:
        ...
```

> 真实实现里还要把 `ctx.mcp_servers` 映射成 ACP `mcpServers`，
> 在 `initialize` 完成后发 `session/load` / `session/new`，再发 `session/prompt`。

---

## 7. 测试计划

### 7.1 适配器单测

1. **argv / env**
   - `qwenpaw acp --agent default`；
   - `QWENPAW_WORKING_DIR` / `QWENPAW_SECRET_DIR` / `OPENAI_*` / `QWENPAW_MODEL_INFO_JSON`；
   - `--agent-mode` 可选；
   - `stdin` 第一帧是合法 `initialize`，`stdin_hold=True`；
2. **ACP 帧**
   - `initialize` response → 发 `session/new` 或 `session/load`；
   - `session/new` response → 发 `session/prompt`，发 `session` 事件；
   - `session/update`：
     - `agent_message_chunk` → `text_delta`；
     - `agent_thought_chunk` → `thinking_delta`；
     - `tool_call` / `tool_call_update` → `tool_call` / `tool_result`；
     - `usage_update` → `context_usage` / `context_window`；
   - `session/request_permission` → 自动 allow / reject，回 JSON-RPC；
   - `session/prompt` response → `mark_done()`；
   - JSON-RPC error → `error` + `mark_done()`；
3. **MCP 映射**
   - stdio → `{name, command, args, env:[{name,value}]}`；
   - http → `{type:"http", ...}`；
   - sse → `{type:"sse", ...}`；
   - 任务卡 slug 正确；
   - server 名重复 / 非法时清洗或报错；
4. **技能 / 人格**
   - `skill_mount` 路径 `qwenpaw/workspaces/default/skills`；
   - `skill.json` 清单结构；
   - `SOUL.md` 写入平台人格；
   - 不覆盖 `AGENTS.md`；
5. **契约**
   - `test_architecture.py` 的 skills / MCP 守卫；
   - `BUILTIN_IDS` 包含 `qwenpaw`；
   - 适配器不依赖上层模块。

### 7.2 用量单测

- `normalize_usage(usage, protocol=PROTOCOL_QWENPAW)`：
  - `inputTokens=100, outputTokens=10` → `input_tokens=100, output_tokens=10, context=100`；
  - `usage_update.used/size` → `context.usage` / `context.window`；
  - cache 缺失不伪造；
- `test_usage_wiring.py` 断言 `usage_protocol_for(ctx) == PROTOCOL_QWENPAW`。

### 7.3 集成冒烟

QwenPaw 安装重，测试优先用 **fake ACP agent**（参考 QwenPaw 仓库
`tests/integration/fixtures/acp_mock_runner.py`）：

- 假 agent 响应 `initialize` / `session/new` / `session/prompt`；
- 发一条 `agent_message_chunk`、一条 `tool_call`、一条 `tool_call_update`、
  `usage_update`、`session/request_permission`；
- 断言平台事件序列、权限回复、`mark_done()`。

真实冒烟（可选，CI 外）：

```bash
# 安装
uv tool install --python 3.12 qwenpaw
# 初始化隔离工作区
QWENPAW_WORKING_DIR=/tmp/qwenpaw-test qwenpaw init --defaults
# 启动 ACP
QWENPAW_WORKING_DIR=/tmp/qwenpaw-test \
OPENAI_BASE_URL=http://127.0.0.1:18767/v1 \
OPENAI_API_KEY=test OPENAI_MODEL=test \
qwenpaw acp --runtime-provider openai-env
```

然后用适配器的 `initialize` / `session/new` / `session/prompt` 帧做一次真实握手。

---

## 8. 分阶段实施

### P0：ACP 可用

1. 新增 `PROTOCOL_QWENPAW`；
2. 新增 `qwenpaw.py`：ACP 握手、会话、prompt、事件、权限、MCP、人格、技能；
3. provisioner（`uv tool` / `pipx`）；
4. 文档 + 单测 + 架构守卫；
5. fake ACP agent 集成测试。

**验收**：平台能新建 QwenPaw 智能体，绑定网关后完成一轮对话；技能 / MCP / 任务卡可用；
会话可续接；取消能杀进程；用量入账。

### P1：性能与部署

1. 常驻 ACP 进程池（按对话），解决每轮启动慢；
2. 或 REST sidecar（`qwenpaw app` + `/api/console/chat`）；
3. 模型发现（QwenPaw providers / models API）；
4. 登录态 / auth token / 多用户隔离；
5. 压缩事件、权限交互、频道能力。

### P2：体验

1. QwenPaw 自己的记忆 / 技能 / 频道与平台能力做明确取舍；
2. 多智能体 / Hub；
3. 运行中 steer / abort。

---

## 9. 验收标准（Definition of Done）

- [ ] `qwenpaw` 出现在「新建智能体」的内核下拉；
- [ ] 绑定 OpenAI / Anthropic / Responses 兼容网关都能跑通一轮对话；
- [ ] ACP `initialize` / `session/new` / `session/prompt` 握手正确；
- [ ] 会话续接：第二轮 `session/load` 能带上一轮历史；
- [ ] MCP 严格仅分配：`ctx.mcp_servers` 全部通过 ACP `mcpServers` 注入；
- [ ] 任务进度卡 MCP 可用；
- [ ] 技能 / 人格物化到隔离 `QWENPAW_WORKING_DIR`；
- [ ] 文本 / 思考 / 工具调用 / 工具结果 / 用量 / 错误事件正确落库；
- [ ] 权限请求有明确的 allow/reject 策略，且日志可审计；
- [ ] 取消运行能杀掉 `qwenpaw acp` 进程树；
- [ ] 密钥不出现在日志、SSE、接口响应、argv 中；
- [ ] 版本检查 / 安装提示清晰；
- [ ] `test_architecture.py` / `test_usage_*` / 适配器测试全绿；
- [ ] `docs/cli/qwenpaw.md` 与 `docs/cli/README.md` 已同步；
- [ ] 已知限制（启动重、安装重、缓存缺失、压缩事件缺失）写进文档。

---

## 10. 风险与待确认

| 风险 / 待确认 | 影响 | 处理 |
| --- | --- | --- |
| QwenPaw 是「助理服务」而非编码 CLI | 能力边界 / 体验与 CC 不同 | 明确 Coda 主控、QwenPaw 内核；文档写清 |
| 每轮启动 `qwenpaw acp` 很重 | 首 token 10–60 秒 | P0 接受；P1 常驻进程池或 REST |
| Python 依赖巨大 | 安装慢、磁盘占用、依赖冲突 | `uv tool` / `pipx` 独立环境；provisioning_note |
| ACP 协议 / usage meta 随版本变 | 解析失败 | 只依赖实测字段；未知帧降级 `log(debug)`；版本检查 |
| 权限自动放行 | 安全风险 | 默认仅可信目录；可关闭；容器隔离 |
| 技能 manifest / bootstrap 覆盖 | 分配技能不生效 | 写 `skill.json` + `workspaces/default/skills`；真实联调 |
| Session load 语义不确定 | 续接失败 | load 失败回退 `session/new` |
| 缓存用量缺失 | 记账不准 | 记录网关优先；adapter 只报 input/output |
| 压缩事件缺失 | 上下文快照滞后 | 平台压缩为主；P1 REST/ACP 补 |
| keyring / 密钥目录 | headless 环境不可用 | `QWENPAW_SECRET_DIR` 隔离 + 联调 |
| 与 QwenPaw 自身记忆/技能重叠 | 双份记忆 / 技能冲突 | 明确平台与 QwenPaw 的职责边界 |

---

## 11. 附：ACP 最小帧序列

```text
client → {"jsonrpc":"2.0","id":1,"method":"initialize","params":{
  "protocolVersion":1,
  "clientCapabilities":{},
  "clientInfo":{"name":"coda","version":"1.0"}
}}

agent  → {"jsonrpc":"2.0","id":1,"result":{
  "protocolVersion":1,
  "agentCapabilities":{"loadSession":true,"sessionCapabilities":{"close":{},"list":{},"resume":{}}},
  "agentInfo":{"name":"qwenpaw","title":"QwenPaw","version":"..."}
}}

client → {"jsonrpc":"2.0","id":2,"method":"session/new","params":{
  "cwd":"/path/to/workspace",
  "mcpServers":[...]
}}

agent  → {"jsonrpc":"2.0","id":2,"result":{"sessionId":"sess-1","models":{...},"configOptions":[...]}}

client → {"jsonrpc":"2.0","id":3,"method":"session/prompt","params":{
  "sessionId":"sess-1",
  "prompt":[{"type":"text","text":"hello"}]
}}

agent  → {"jsonrpc":"2.0","method":"session/update","params":{
  "sessionId":"sess-1",
  "update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"hi"}}
}}

agent  → {"jsonrpc":"2.0","method":"session/update","params":{
  "sessionId":"sess-1",
  "update":{"sessionUpdate":"usage_update","used":123,"size":128000}
}}

agent  → {"jsonrpc":"2.0","id":3,"result":{"stopReason":"end_turn"}}

client → {"jsonrpc":"2.0","id":4,"method":"session/close","params":{"sessionId":"sess-1"}}
```
