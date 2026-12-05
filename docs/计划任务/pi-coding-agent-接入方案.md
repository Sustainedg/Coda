# Pi Coding Agent 接入方案

> 状态：**方案已落地**（`backend/app/agents/builtin/pi.py`）。落地后的真实行为、
> 测试与偏差记录见 `docs/cli/pi.md`；本文保留为设计与调研依据。
> 适用对象：要把 Pi（`@earendil-works/pi-coding-agent`）接成平台一等公民的工程师。
> 调研版本：npm `@earendil-works/pi-coding-agent@1.8.0`（2026-12），Node.js ≥ 22.19.0。
> 事实基线：Coda 当前工作区。**代码是唯一事实来源**；本文与代码冲突时以代码为准。
>
> 相关文档：`AGENTS.md`（铁律与分层）、`docs/架构/architecture.md`（运行时序）、
> `docs/架构/usage-normalization.md`（用量口径）、`docs/cli/claude-code.md`（最完整的 CLI 接入样本）、
> `docs/cli/README.md`（跨内核能力对照）。

---

## 0. 一句话结论

**新增一个内置 CLI 适配器 `pi`，P0 走 Pi 的 JSON 模式（`--mode json`）——每轮一个子进程、`--session-id` 续接、stdin 传提示词；用 `<对话隔离家>` 同时收口配置、技能、MCP 与会话；网关写进 `models.json` 的自定义 provider。**

这条路把 Pi 的能力映射到现有框架的公共契约上，**不需要改 `runtime/`、`api/`、前端表单**：

- 运行层已经有「CLI 子进程 + JSONL 解析 + 逐条事件脱敏」；
- 技能 / MCP 已经有「编目 → 分配 → 物化 → 隔离目录」；
- 适配器只负责：声明元数据、拼 argv/env、写 Pi 自己的配置文件、解析 Pi 的 JSONL。

P0 不做 RPC 常驻模式；RPC 作为 P1 的增强项（图片输入、`get_session_stats`、运行中 steer/abort），
因为平台当前就是「一轮一进程」，JSON 模式已经覆盖 90% 的用户价值。

---

## 1. 现有 Claude Code 是怎么接进来的

### 1.1 公共路径

新增内核的公共入口只有一条：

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

`backend/app/agents/registry.py` 首次使用时自动导入 `builtin/` 下的所有模块，
所以「新增一个文件」就是注册动作；框架层不硬编码任何内核 id（架构守卫测试会打回）。

### 1.2 Claude Code 适配器的关键实现

| 钩子 / 声明 | Claude Code 的做法 | 框架负责什么 |
| --- | --- | --- |
| `provisioner` | npm 包 `@anthropic-ai/claude-code`，安装 / 更新 / 卸载 / 查最新版 | 在受控子进程里执行、流式回显、超时、脱敏 |
| `build_invocation()` | `claude -p --output-format stream-json --verbose ...`；人格走 `--append-system-prompt` / `--system-prompt`；MCP 走 `--mcp-config + --strict-mcp-config` | 起子进程、写 stdin、读 stdout/stderr、取消、超时 |
| `parse_line()` | 解析 `stream-json`：`session_id`、`assistant`、`user`、`result`、`stream_event`、`compact_boundary` | 把 `AgentEvent` 落库、推 SSE、擦除密钥 |
| `skill_mount()` | `home_name="claude-home"`，技能写 `home/skills`；关闭 bundled 技能与内置插件；携带 `settings*.json` | 在 `<数据目录>/agent-homes/<对话 id>/<home_name>/` 下物化 |
| `mcp_mount()` | 写 `home/mcp.json`，运行期 `--strict-mcp-config` 只认这一份 | 解密 `ctx.mcp_servers`，写文件，权限 0600 |
| `system_defaults()` | 读进程环境与 `~/.claude/settings*.json`，回填网关 / 模型 / 密钥 | 新建智能体时展示真实默认值 |
| `usage_protocol` | `anthropic`，由框架统一归一化 | 账本、成本、窗口快照 |
| 事件 | 只产出 `session / text.delta / thinking.delta / tool.call / tool.result / usage.raw / context.* / log / error` | `run.started` / `run.finished` 由运行层产出 |

### 1.3 可以直接复用的结论

1. **人格注入**：CLI 适配器把 `ctx.system_prompt` 交给内核自己的系统提示词入口；
   `Capabilities.native_system_prompt=True`。
2. **会话续接**：平台只存 `session_id`；适配器在 `build_invocation` 里翻译成内核的续接参数。
3. **严格仅分配**：技能与 MCP 都落在「一对话一个隔离家」；靠内核自己的配置目录 / 严格旗标收口。
4. **用量**：适配器不自己算钱，只上报原始 usage；`usage_protocol` 决定归一化口径。
5. **测试**：解析用真实样本；物化用临时目录；隔离变量、密钥不落日志各一条。

Pi 的接入完全沿用这套骨架，差异只在「Pi 的配置目录、事件名、续接参数、网关配置形状」不同。

---

## 2. Pi 的关键事实（调研结论）

> 下列行为已在 `1.8.0` 上用本地 mock OpenAI 兼容端点与 mock MCP server 实测；
> 未实测的条目会标「文档」。

### 2.1 安装与运行形态

| 项 | 事实 |
| --- | --- |
| npm 包 | `@earendil-works/pi-coding-agent`，bin 为 `pi` |
| Node | `>= 22.19.0` |
| 官方安装 | `curl -fsSL https://pi.dev/install.sh \| sh`（Windows 是 PowerShell 脚本） |
| npm 安装 | `npm install -g --ignore-scripts @earendil-works/pi-coding-agent`（官方 README 明确支持） |
| 四种模式 | 交互 TUI / `--print` 文本 / `--mode json` 一次性 JSONL / `--mode rpc` 常驻双向 JSONL |
| 版本 | `pi --version` 输出干净版本号（如 `1.8.0`） |

### 2.2 JSON 模式（P0 选它）

```bash
pi --mode json --session-id <id> ...
```

- 从 **stdin 读取首条提示词**（`readPipedStdin()` + `buildInitialMessage`，已实测）；
- stdout 只放 JSONL，诊断走 stderr；
- 进程在提示词跑完后自动退出；
- 事件顺序实测：

```text
session → agent_start → turn_start
  → message_start(system) → message_end(system)
  → message_start(user)   → message_end(user)
  → message_start(assistant, pending)
  → message_update(text_delta / thinking_delta / toolcall_*)
  → message_end(assistant, stopReason=stop|toolUse|error|aborted)
  → tool_execution_start / tool_execution_end（如有工具）
  → message_end(toolResult)（如有工具）
  → turn_end
  → agent_end
  → agent_settled
```

- `message_update` 是**增量**；`message_end.message` 是权威全文；
- `tool_execution_start` 带 `toolName / toolCallId / args`；
  `tool_execution_end` 带 `result.content / isError / durationMs`；
- `message_end(assistant)` 的 `usage` 形状：

```json
{
  "input": 10, "output": 2,
  "cacheRead": 0, "cacheWrite": 0,
  "reasoning": 0, "totalTokens": 12,
  "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}
}
```

- 失败语义：模型报错会出现在事件流里，但**进程不一定非零退出**。适配器必须在
  `stopReason=error` / `agent_end.willRetry` / `auto_retry_*` 上产出 `error` 或 `log`，
  不能只看退出码。

### 2.3 会话

- 会话是 JSONL 文件，默认在 `<agent-dir>/sessions/`，按工作目录分组；
- `--session-id <id>`：存在则打开，不存在则用这个 id 新建（已实测）；
- `--session-dir <dir>` / `PI_CODING_AGENT_SESSION_DIR`：改会话存储位置；
- `--no-session`：临时会话，不落盘；
- 会话 id 只允许字母、数字、`.`、`_`、`-`，且首尾必须是字母或数字。

### 2.4 配置目录与资源

| 路径 | 作用 |
| --- | --- |
| `<agent-dir>/settings.json` | 默认 provider / model、工具、压缩、资源路径 |
| `<agent-dir>/models.json` | 自定义 provider、模型、baseUrl、apiKey |
| `<agent-dir>/auth.json` | 登录态 / API Key（**含密钥**） |
| `<agent-dir>/mcp.json` | 用户级 MCP 服务器 |
| `<agent-dir>/skills/` | 用户级技能 |
| `<agent-dir>/SYSTEM.md` | 替换 Pi 默认系统提示词 |
| `<agent-dir>/APPEND_SYSTEM.md` | 追加系统提示词（**已实测自动加载**） |
| `<agent-dir>/extensions/` | 用户级 TypeScript 扩展 |
| `--agent-dir <dir>` / `PI_CODING_AGENT_DIR` | 改整个配置目录 |

项目级配置在 `<workspace>/.pi/`，**需要项目信任**；`--no-approve` 会忽略这些
trust-gated 的项目本地配置与资源（文档）。

### 2.5 技能

- 标准 `SKILL.md`，与 Claude Code 的技能格式兼容；
- 扫描位置：`<agent-dir>/skills`、`~/.agents/skills`、`.pi/skills`、`.agents/skills`；
- `--no-skills` 关闭「发现 + 配置里的技能」；
- `--skill <path>` 显式加载技能文件或目录，**即使同时用了 `--no-skills` 仍然生效**（已实测）；
- 模型是按需读 `SKILL.md` 正文，没有 Claude Code 那样的 `Skill` 工具调用；
  因此 P0 的「技能调用统计」只能留空或做启发式识别。

### 2.6 MCP

- 配置文件形状与 Claude Code 一样：`{"mcpServers": {...}}`；
- 用户级 `<agent-dir>/mcp.json`，项目级 `.pi/mcp.json`（需信任）；
- 支持 stdio 与 streamable HTTP，**不支持旧 SSE**；
- 工具名 `mcp__<server>__<tool>`；
- 默认 `exposure=codemode`：工具不会直接声明给模型，要靠 codemode 脚本调用；
- 设 `"exposure": "direct"` 后，工具直接进入模型工具列表（**已用 mock MCP 实测**）；
- server 名只允许字母、数字、`_`、`-`，比平台的 `safe_slug` 更严格。

### 2.7 网关与模型

`models.json` 可以声明任意兼容端点：

```json
{
  "providers": {
    "coda": {
      "name": "Coda",
      "baseUrl": "https://gateway.example.com/v1",
      "api": "openai-completions",
      "apiKey": "$PI_CODA_API_KEY",
      "authHeader": true,
      "models": [
        {
          "id": "my-model",
          "name": "my-model",
          "contextWindow": 200000,
          "maxTokens": 16384,
          "input": ["text", "image"],
          "reasoning": true,
          "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
        }
      ]
    }
  }
}
```

- `api` 支持 `openai-completions`、`openai-responses`、`anthropic-messages`、
  `google-generative-ai`；
- `apiKey` 支持 `$NAME` / `${NAME}` 从环境变量取值，**明文不必落盘**；
- `authHeader: true` = 发送 `Authorization: Bearer`；Anthropic 风格用 `x-api-key` 时置 `false`；
- `settings.json` 用 `defaultProvider` / `defaultModel` 选择默认模型。

### 2.8 压缩与权限

- 原生自动压缩由 `settings.json` 的 `compaction.enabled / reserveTokens / keepRecentTokens` 控制；
- 压缩事件 `compaction_start` / `compaction_end` 会出现在 JSON 流里；
- Pi **不会逐次询问工具权限**（文档原话：does not ask before every tool call）；
- 没有 Claude Code 那种 `permission_mode`；工具最终受操作系统权限约束；
- 项目资源、扩展、技能都可以执行代码，**不可信工作目录必须靠容器 / 沙箱**。

---

## 3. 接入方案

### 3.1 元数据与能力

| 项 | 值 |
| --- | --- |
| 适配器文件 | `backend/app/agents/builtin/pi.py` |
| `id` / `name` | `pi` / `Pi Coding Agent` |
| `vendor` | `Earendil Works` |
| `runtime` | `Runtime.CLI` |
| `executable` | `pi` |
| `protocol` | `openai`（官方链路不绑定单一供应商；自定义网关见 `gateway_api`） |
| `usage_protocol` | 新增 `PROTOCOL_PI = "pi_camel"` |
| `default_auth_style` | `bearer` |
| `api_key_env` | `PI_CODA_API_KEY`（供 `models.json` 用 `$PI_CODA_API_KEY` 引用） |
| `base_url_env` | `None`（地址写进 `models.json`，不走环境变量） |
| `default_gateway` | `None`（Pi 没有单一官方端点；由用户网关提供） |
| `default_model` | `None` |
| `provisioner` | npm 包 `@earendil-works/pi-coding-agent` |
| `logo` | `/icons/kernels/pi.svg`（`mask`，π 形标） |
| `auto_provision` / `selectable` | `True` / `True` |

`Capabilities`：

```text
streaming=True  sessions=True  native_system_prompt=True  tools=True
mcp=True        skills=True    working_directory=True
permission_modes=False          recording_gateway=True
```

说明：

- `permission_modes=False`：Pi 没有可映射的权限档位，不要伪装成有；
- `recording_gateway=True`：自定义 `models.json` 的 `baseUrl` 可以指向记录网关，
  但前提是 `gateway_api` 选对（OpenAI / Anthropic / Gemini 兼容）；
- `mcp=True` / `skills=True` 会触发架构守卫测试，必须实现 `mcp_mount()` / `skill_mount()`。

### 3.2 运行模式：P0 JSON，P1 RPC

| 方案 | 优点 | 缺点 | 结论 |
| --- | --- | --- | --- |
| JSON 模式 | 一轮一进程，和现有 runner 完全同构；`--session-id` 续接；stdin 传提示词；事件流完整 | 没有运行中 steer/abort；没有 `get_session_stats`；图片只能走 `@file` | **P0 采用** |
| RPC 模式 | 官方推荐的进程集成；可 `get_state` / `get_session_stats` / `abort` / steer；支持图片 | 需要命令 id 关联、`stdin_hold`、`agent_settled` 收工；复杂度高 | P1 增强 |
| `--print` 文本 | 最简单 | 没有结构化事件、没有工具/用量 | 不采用 |

P0 不引入「对话级常驻进程」；平台仍然是一轮一进程。RPC 只在未来需要
「同一进程内多轮 / 运行中转向」时才有额外收益。

### 3.3 启动命令

```text
pi --mode json
  [--thinking <off|minimal|low|medium|high|xhigh|max>]
  [--tools <a,b,c>]
  [--exclude-tools <a,b,c>]
  [--no-skills --skill <home>/skills]
  [--no-extensions -e builtin:mcp]
  [--no-prompt-templates]
  [--no-approve]
  [--no-context-files]           # 仅当 load_context_files=false
  [--no-session]                 # 仅 auxiliary
  [--session-id <id>]            # 仅已有会话且 id 合法
  [extra_args...]
```

- `cwd = ctx.workspace_dir`；
- 提示词走 **stdin**（`Invocation.stdin = ctx.prompt`），不拼进 argv；
- 模型不通过 `--model` 传，写进 `settings.json` 的 `defaultProvider/defaultModel`，
  避免模型 id 里带 `/` 时被 Pi 当成 provider 前缀；
- `--no-extensions -e builtin:mcp`：只保留内置 MCP 支持，关掉用户 / 项目扩展；
- `--no-skills --skill <home>/skills`：只加载平台分配到的技能（已实测）；
- `--no-approve`：忽略项目 `.pi/` 下 trust-gated 的配置、技能、MCP、扩展；
- `--no-prompt-templates`：平台没有「提示词模板」的分配概念，直接关掉；
- `--no-context-files`：仅当用户选择「不加载 AGENTS.md / CLAUDE.md」时加。

> **不要**加 `--no-mcp`：P0 需要任务进度卡与分配到的 MCP 服务器。
> `--no-mcp` 只用于 `auxiliary=True` 的一次性辅助运行。

### 3.4 环境变量

| 变量 | 值 / 作用 |
| --- | --- |
| `PI_CODING_AGENT_DIR` | `ctx.home_dir`（一对话一个隔离家） |
| `PI_CODING_AGENT_SESSION_DIR` | `<ctx.home_dir>/sessions` |
| `PI_CODA_API_KEY` | 平台网关密钥；`models.json` 用 `$PI_CODA_API_KEY` 引用 |
| `PI_OFFLINE` | `1`，关闭启动时的版本检查与模型目录刷新 |
| `CI` | `1`，无人值守 |
| `NO_COLOR` | `1`（可选，JSON 模式本来不输出颜色） |

`effective_env(ctx)` 已经会按 `api_key_env` 注入 `PI_CODA_API_KEY`；适配器再叠加
`ctx.option("env")` 与上述默认值即可。

### 3.5 隔离目录与配置物化

`skill_mount()` 与 `mcp_mount()` 共用 `home_name="pi-home"`：

```text
<数据目录>/agent-homes/<对话 id>/pi-home/
  ├── skills/                  # 平台分配到的技能（每次重建）
  ├── mcp.json                 # 平台分配到的 MCP 服务器
  ├── models.json              # 平台网关
  ├── settings.json            # 默认 provider/model、压缩、工具
  ├── APPEND_SYSTEM.md         # 人格（append 模式）
  ├── SYSTEM.md                # 人格（replace 模式）
  └── sessions/                # Pi 的会话 JSONL
```

- 运行期 `PI_CODING_AGENT_DIR` 指向这个家，Pi 的 `settings/models/mcp/skills/auth`
  全部跟着走，不会读真实 `~/.pi/agent`；
- 删除对话时框架会连同隔离家一起删，会话文件也随之清理；
- `auth.json` 含密钥；P0 不复制、不软链，官方登录态暂不支持（见 §3.13）。

### 3.6 网关与模型注入

在 `build_invocation()` 里写 `<home>/models.json` 与 `<home>/settings.json`，
模式与 CodeBuddy 的 `_sync_models_json()`、Qwen 的 `_sync_settings_json()` 一致。

**models.json**（密钥只引用环境变量）：

```json
{
  "providers": {
    "coda": {
      "name": "Coda",
      "baseUrl": "<ctx.gateway_url>",
      "api": "<gateway_api>",
      "apiKey": "$PI_CODA_API_KEY",
      "authHeader": true,
      "models": [
        {
          "id": "<ctx.model 或 default_model>",
          "name": "<同 id>",
          "contextWindow": "<ctx.context_limit_tokens 或 128000>",
          "maxTokens": 16384,
          "input": ["text", "image"],
          "reasoning": true,
          "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
        }
      ]
    }
  }
}
```

- `gateway_api` 是新增的 `ConfigField`：
  `openai-completions`（默认）/ `openai-responses` / `anthropic-messages` / `google-generative-ai`；
- `authHeader`：`ctx.auth_style == "x-api-key"` 时为 `false`，其余为 `true`；
- `contextWindow` 用平台上下文上限，让 Pi 的原生压缩和平台阈值同口径；
- 没有网关 / 没有密钥时：删除上一轮的 `models.json`，并在 `settings.json` 里清掉
  `defaultProvider/defaultModel`，让 Pi 回落到它自己的登录态（P0 默认不可用，见 §3.13）。

**settings.json**：

```json
{
  "defaultProvider": "coda",
  "defaultModel": "<model>",
  "compaction": {
    "enabled": true,
    "reserveTokens": 16384,
    "keepRecentTokens": 20000
  }
}
```

- `reserveTokens` 建议按平台阈值换算：`max(0, context_limit - context_trigger)`；
  没有有效值时保留 Pi 默认 16384；
- 用户把「原生压缩」关掉时写 `"enabled": false`，平台压缩成为唯一压缩；
- 文件权限 `0600`。

> 长期可以给 `AgentContext` 增加 `gateway_protocol`，让适配器自动选择 `api`；
> P0 先用手动 `gateway_api` 配置，避免改框架契约。

### 3.7 人格、记忆与规则文件

Pi 的系统提示词入口与 Claude Code 同类：

- `--system-prompt <text|file>`：完全替换；
- `--append-system-prompt <text|file>`：追加；
- 也会自动加载 `<agent-dir>/SYSTEM.md` / `<agent-dir>/APPEND_SYSTEM.md`（**已实测**）。

推荐**写文件而不是拼 argv**：

- append 模式：写 `<home>/APPEND_SYSTEM.md`，删除 `<home>/SYSTEM.md`；
- replace 模式：写 `<home>/SYSTEM.md`，删除 `<home>/APPEND_SYSTEM.md`；
- `ctx.system_prompt` 为空时两个文件都删除，避免上一轮的人格残留；
- 这样不会碰 Windows 的 32KB 命令行上限，也不会把长人格放进进程列表。

平台核心记忆 / 用户偏好 / 知识库提示已经由 `compose_system_prompt()` 拼进
`ctx.system_prompt`，适配器不需要再拼一次。Pi 每轮都是新进程，所以改人格下一轮立即生效，
不存在 Claude Code 那种「系统提示词快照」问题。

`AGENTS.md` / `CLAUDE.md`：

- 默认允许 Pi 自己加载（`load_context_files=True`）；
- 用户关掉时加 `--no-context-files`；
- 平台不往工作目录写人格或记忆。

### 3.8 技能

- `skill_roots()`：
  - `<agent-dir>/skills` → `source_kind="user"`；
  - `~/.agents/skills` → `source_kind="user"`（Pi 的共享技能目录）；
  - 平台技能市场由用户技能库托管，不直接写内核全局目录。
- `discover_skills()`：`scan_skill_roots(self.skill_roots(), type_id=self.id)`；
- `skill_mount()`：

```python
return SkillMount(
    home_name="pi-home",
    skills_subdir="skills",
    # 不 carry 用户真实的 settings.json / models.json：
    # 平台要的是确定性配置，用户本机默认值不应该偷偷生效。
    notes=notes,
)
```

- 运行期加 `--no-skills --skill <home>/skills`，做到「分配到的技能 == 内核能看到的技能」；
- 如果 `<home>/skills` 不存在或为空，可以只加 `--no-skills`，避免 `--skill` 指向空路径；
- `skill_invocation()`：P0 返回 `None`（Pi 没有专门的 Skill 工具调用）；
  P1 可以识别 `read` 工具读取 `<skills>/<slug>/SKILL.md` 的路径，做启发式统计。

### 3.9 MCP

- `discover_mcp_servers()`：读 `<agent-dir>/mcp.json`（尊重 `PI_CODING_AGENT_DIR`），
  用 `parse_json_servers()` 编目；
- `mcp_mount()`：写 `<home>/mcp.json`，形状 `{"mcpServers": {...}}`；
- 每个 server 强制 `"exposure": "direct"`：

```json
{
  "mcpServers": {
    "coda-task-card": {
      "command": "python3",
      "args": ["-I", "/path/to/task_card_mcp_server.py"],
      "env": {"...": "..."},
      "exposure": "direct",
      "description": "平台任务进度卡"
    }
  }
}
```

为什么必须 `direct`：

- Pi 默认 `codemode` 暴露，工具要靠 `codemode` 脚本或 `tool_search` 才能调用；
- 平台分配的 MCP 通常是小集合，直接声明更可预期，也能让任务卡工具稳定可见；
- **已实测**：`--no-extensions -e builtin:mcp` + `exposure=direct` 时，
  模型工具列表里出现 `mcp__mock__echo`，调用链正常。

严格性：

- `--no-extensions -e builtin:mcp`：只保留内置 MCP，关掉用户 / 项目扩展；
- `--no-approve`：项目 `.pi/mcp.json` 不生效；
- 用户级 MCP 只来自隔离家的 `mcp.json`，也就是平台分配结果；
- **SSE 不支持**：`McpServerSpec.transport == "sse"` 时跳过，并在 `notes` 里说明；
- **server 名要按 Pi 的规则再清洗**：只保留 `[A-Za-z0-9_-]`，其余替换为 `_`；
  清洗后若重名，追加确定性后缀；任务卡 slug 本身合法，不受影响。
- 密钥只写进 `mcp.json`，权限 0600；运行层逐条事件擦除。

### 3.10 事件解析映射

`parse_line()` 只处理 JSON 对象；非 JSON 行走 `log(debug)`。建议状态：

```python
run.state["assistant"] = {"text": False, "thinking": False}
run.state["seen_tool_calls"] = set()
run.state["seen_tool_results"] = set()
run.state["session_emitted"] = None
```

| Pi 帧 | 平台事件 | 处理要点 |
| --- | --- | --- |
| `session`（首帧） | `session(id)` | 只发一次；`id` 就是会话 id |
| `message_start` role=assistant | 无 | 重置本条 assistant 的 delta 标记 |
| `message_update.assistantMessageEvent.type=text_delta` | `text_delta(delta)` | 标记 `text=True` |
| `...thinking_delta` | `thinking_delta(delta)` | 标记 `thinking=True` |
| `...toolcall_start/end` | 无 | 工具调用以 `tool_execution_start` 为准 |
| `message_end` role=assistant | `usage.raw` + `context.usage` | 原始 usage 原样上报；窗口占用 = `input+cacheRead+cacheWrite` |
| `message_end` role=assistant 且无 delta | `text_delta(全文)` | 防止只有 `message_end` 的路径丢内容 |
| `message_end` role=assistant，`stopReason=error` | `error(errorMessage)` | Pi 可能仍以 0 退出，必须显式报错 |
| `message_end` role=assistant，`stopReason=aborted` | `log(warn)` | 不标错误 |
| `message_end` role=toolResult | `tool_result` | 若 `tool_execution_end` 已发过同 id，跳过 |
| `tool_execution_start` | `tool_call(name, id, **args)` | 记录 id |
| `tool_execution_end` | `tool_result(id, flatten(content), isError)` | 记录 id |
| `compaction_start` | 无 / `log` | 可选 |
| `compaction_end` | `context_compacted` | `trigger=reason`、`pre_tokens=tokensBefore`、`post_tokens=estimatedTokensAfter` |
| `auto_retry_start/end` | `log(warn/info)` | 不要把可重试错误标成整轮失败 |
| `extension_error` | `log(warn)` | 扩展异常不应把整轮带崩 |
| `agent_end.willRetry=true` | `log(warn)` | 后面还可能自动重试 |
| `agent_settled` | RPC 模式 `run.mark_done()`；JSON 模式无 | JSON 模式进程自己退出 |
| 其他 | 忽略 / `log(debug)` | 前向兼容 |

去重原则：

- 文本 / 思考：以 `message_update` 增量为主，`message_end` 只在「本条没有任何增量」时补全文；
- 工具：`tool_execution_*` 为主，`message_end` 里的 `toolCall` / `toolResult` 只补漏；
- usage：只在 `message_end(assistant)` 上报一次，不要用 `message_update` 里重复的累计值。

### 3.11 用量口径

Pi 的 Usage 是「输入与缓存分离」的驼峰形状：

```json
{"input": 10, "output": 2, "cacheRead": 0, "cacheWrite": 0,
 "reasoning": 0, "totalTokens": 12}
```

现有 `openai_compat_camel` 规则把缓存当成输入的子集，**不能直接用**。新增：

```python
PROTOCOL_PI = "pi_camel"

_RULES[PROTOCOL_PI] = ProtocolRules(
    protocol=PROTOCOL_PI,
    cache_in_input=False,       # input 与 cacheRead/cacheWrite 分离（文档 + session 示例）
    reasoning_in_output=True,   # reasoning 已包含在 output 里
    # 1.8.0 的基础样本已核对；缓存非零的样本还没采，先保持未验证标记。
    verified=False,
)

def _normalize_pi(raw):
    input_tokens = _num0(raw, "input")
    cache_read = _num0(raw, "cacheRead")
    cache_creation = _num0(raw, "cacheWrite")
    output = _num0(raw, "output")
    reasoning = _num(raw, "reasoning")
    return _finish(
        input_tokens=input_tokens,
        output_tokens=output,
        cache_read=cache_read,
        cache_creation=cache_creation,
        reasoning=reasoning,
        context=input_tokens + cache_read + cache_creation,
    )
```

- `context.usage` 取 `input + cacheRead + cacheWrite`；
- `totalTokens` 只做一致性校验，不拿来当窗口占用；
- `usage.cost.total` 是美元，不是 token；P0 不映射到账本 token，
  如需要可写 `run.result["cost_usd"]` 留档；
- 在 `test_usage_wiring.py` 的适配器协议断言里加 `("pi", PROTOCOL_PI)`；
- 在 `docs/架构/usage-normalization.md` 的协议表里加一行。

### 3.12 会话续接与压缩

**续接**：

- `ctx.session_id` 存在且符合 Pi 的 id 规则 → 加 `--session-id <id>`；
- 不存在 / 不合法 → 不加，让 Pi 生成 UUID；从首帧 `session` 事件拿回来存库；
- `--session-dir` 指向隔离家，避免不同对话串会话；
- 平台压缩后清 `session_id`，下一轮自然新建会话。

**压缩**：

- 平台压缩：现有逻辑不变，清 `session_id` 重开；
- Pi 原生压缩：由 `settings.json.compaction` 控制，`compaction_end` 发 `context.compacted`；
- 两者共用同一 `contextWindow` / 阈值，避免「面板没超、Pi 先压」；
- 用户关掉原生压缩时，平台压缩是唯一压缩。

**上下文窗口**：

- JSON 模式不直接下发 `contextWindow`；
- P0 用平台配置的 `context_limit_tokens` 作为 Pi 的 `models.json.contextWindow`，
  面板仍按平台口径显示；
- P1 如果切 RPC，可用 `get_session_stats.data.contextUsage.contextWindow` 上报
  `context.window`，让「自动」上限跟随真实窗口。

### 3.13 安装、更新与登录

`RuntimeProvisioner`：

```python
RuntimeProvisioner(
    manager="npm",
    package="@earendil-works/pi-coding-agent",
    install_argv=npm_install_argv(
        "@earendil-works/pi-coding-agent",
        bin_name="pi",
        extra_args=("--ignore-scripts",),   # 需要给 util.npm_install_argv 加这个参数
    ),
    update_argv=npm_install_argv(
        "@earendil-works/pi-coding-agent",
        bin_name="pi",
        latest=True,
        extra_args=("--ignore-scripts",),
    ),
    uninstall_argv=npm_cli("uninstall", "-g", "@earendil-works/pi-coding-agent"),
    latest_argv=npm_cli("view", "@earendil-works/pi-coding-agent", "version"),
    prepare_argv=npm_prepare_argv("@earendil-works/pi-coding-agent"),
    homepage="https://pi.dev",
)
```

- `provisioning_note()`：检测 `node --version`，低于 22.19 时提示升级 Node；
- `pi --version` 输出干净版本号，`availability()` 可直接用；
- **登录 P0 不做**：`pi auth login <provider>` 需要交互终端，平台不代跑；
  `auth_status()` 可以先不实现，内核卡片只显示安装状态；
- 官方账号登录态在 `<agent-dir>/auth.json`，隔离后会丢。P1 可选方案：
  在隔离家里把 `auth.json` 软链到真实 `~/.pi/agent/auth.json`（只读复用 + 刷新回写），
  同时仍然保留「技能 / MCP / settings 由平台管理」。这需要单独的安全评审。

### 3.14 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `system_prompt_mode` | select | `append` | append / replace |
| `gateway_api` | select | `openai-completions` | `openai-completions` / `openai-responses` / `anthropic-messages` / `google-generative-ai` |
| `thinking_level` | select | 空 | 对应 `--thinking`；空 = Pi 默认（medium） |
| `tools` | string_list（高级） | 空 | 对应 `--tools` |
| `exclude_tools` | string_list（高级） | 空 | 对应 `--exclude-tools` |
| `auto_compaction` | boolean | `true` | 写 `settings.json.compaction.enabled` |
| `load_context_files` | boolean | `true` | false 时加 `--no-context-files` |
| `max_output_tokens` | number（高级） | 16384 | 写 `models.json.maxTokens` |
| `extra_args` | string_list（高级） | 空 | 兜底旗标 |
| `env` | keyvalue（高级） | 空 | 子进程环境 |

`permission_mode` / `file_access_scope` **不提供**：Pi 没有可映射的权限档位，
也不提供应用层工作目录沙箱。需要强隔离时用容器，而不是给用户一个会骗人的开关。

### 3.15 安全边界与已知限制

1. **Pi 不逐次确认工具调用**：无人值守运行必须放在可信工作目录或容器里；
2. **没有应用层工作目录锁**：`read/edit/write/bash` 受 OS 权限约束；
   平台不提供 `workspace_only` 这个选项，避免「看起来锁了、实际没锁」；
3. **扩展是任意 TypeScript 代码**：P0 用 `--no-extensions -e builtin:mcp` 只保留内置 MCP；
4. **SSE MCP 不支持**：分配了 SSE server 时跳过并提示；
5. **官方 OAuth 登录态 P0 不共享**：隔离家没有 `auth.json`，官方登录用户需等 P1；
6. **技能调用统计 P0 为空**：Pi 没有专门的 Skill 工具；P1 再做启发式；
7. **JSON 模式不上报真实窗口**：用平台配置上限；P1 RPC 再补；
8. **Pi 会话文件包含完整对话与工具输出**：随对话隔离家删除；导出 / 分享前需人工检查；
9. **模型 id 可能带 `/`**：不通过 `--model` 传，写 `settings.json` 的 `defaultModel`，
   避免被 Pi 解析成 provider 前缀。

---

## 4. 代码改动清单

### 4.1 新增

| 文件 | 内容 |
| --- | --- |
| `backend/app/agents/builtin/pi.py` | 适配器：元数据、provisioner、`build_invocation`、`parse_line`、`skill_mount`、`discover_skills`、`mcp_mount`、`discover_mcp_servers`、`_sync_models_json`、`_sync_settings_json`、`_sync_system_prompt` |
| `frontend/public/icons/kernels/pi.svg` | Pi 的 π 形标（mask） |
| `docs/cli/pi.md` | 单内核接入说明（能力、argv、事件、技能、MCP、限制） |
| `backend/tests/test_pi_adapter.py` | argv / 事件 / 物化 / 用量 / 安全默认值 |

### 4.2 修改

| 文件 | 改动 |
| --- | --- |
| `backend/app/agents/metering.py` | 新增 `PROTOCOL_PI`、别名、规则、归一化函数 |
| `backend/app/agents/builtin/util.py` | `npm_install_argv(..., extra_args=())`，用于 `--ignore-scripts` |
| `backend/tests/test_usage_normalize.py` | 加 Pi usage 样本与断言 |
| `backend/tests/test_usage_wiring.py` | 加 `("pi", PROTOCOL_PI)` |
| `backend/tests/test_architecture.py` | `BUILTIN_IDS` 加 `pi` |
| `docs/cli/README.md` | 能力表加一行；运行/记忆/技能/MCP 对照表加 Pi |
| `docs/架构/usage-normalization.md` | 协议表加 `pi_camel` |

**不需要改**：`runtime/runner.py`、`runtime/service.py`、`api/*`、前端页面与表单。
Pi 的差异全部收在适配器与 metering 协议里。

### 4.3 `pi.py` 的方法骨架

```python
@register_agent
class PiAgent(AgentDefinition):
    id = "pi"
    name = "Pi Coding Agent"
    vendor = "Earendil Works"
    runtime = Runtime.CLI
    executable = "pi"
    api_key_env = "PI_CODA_API_KEY"
    usage_protocol = PROTOCOL_PI
    capabilities = Capabilities(
        streaming=True, sessions=True, native_system_prompt=True,
        tools=True, mcp=True, skills=True, working_directory=True,
        permission_modes=False, recording_gateway=True,
    )
    config_fields = (...)
    provisioner = RuntimeProvisioner(...)

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        home = Path(ctx.home_dir) if ctx.home_dir else None
        argv = [self.executable or "pi", "--mode", "json"]
        # 1) 工具 / 思考 / 额外参数
        # 2) 技能：--no-skills --skill <home>/skills
        # 3) 扩展：--no-extensions -e builtin:mcp
        # 4) 资源：--no-prompt-templates --no-approve（+ 可选 --no-context-files）
        # 5) 会话：--session-id（合法时）
        # 6) auxiliary：--no-session --no-tools --no-mcp
        env = self.effective_env(ctx)
        env.update({
            "PI_CODING_AGENT_DIR": str(home),
            "PI_CODING_AGENT_SESSION_DIR": str(home / "sessions"),
            "PI_OFFLINE": "1",
            "CI": "1",
        })
        if home:
            self._sync_system_prompt(home, ctx)
            self._sync_models_json(home, ctx)
            self._sync_settings_json(home, ctx)
        return Invocation(argv=argv, env=env, cwd=ctx.workspace_dir, stdin=ctx.prompt)

    def parse_line(self, line: str, run: AgentRun) -> Iterable[AgentEvent]:
        ...
```

> `_sync_*` 允许在 `build_invocation()` 里写隔离家文件，和 CodeBuddy / Qwen 的现有做法一致；
> 它们是适配器自己的知识，不把「Pi 的配置形状」泄漏到框架层。

---

## 5. 测试计划

### 5.1 适配器单测

1. **argv**
   - 基础：`--mode json`、无 `--model`、stdin=prompt；
   - 网关：`models.json` 有 `coda` provider、`api` 映射、`$PI_CODA_API_KEY`、`authHeader`；
   - 会话：合法 id 加 `--session-id`，非法 id 不加；
   - 技能：有分配时 `--no-skills --skill <home>/skills`；
   - MCP：`--no-extensions -e builtin:mcp`，没有额外 `--mcp-config`；
   - auxiliary：`--no-session --no-tools --no-mcp`；**仍写 models/settings**
     （否则 Pi 没有可用 provider，落地时按可运行性修正，见 `docs/cli/pi.md` §4.10）。
2. **parse_line**
   - 用本方案实测的真实事件样本：session / text_delta / thinking_delta /
     toolcall_* / message_end / tool_execution_* / compaction_end / agent_settled；
   - 文本与工具去重：有增量时不再补全文；tool_execution 已发时不再补 message_end；
   - `stopReason=error` 产出 `error`；`aborted` 不产出 `error`；
   - usage：`input=10, output=2, cacheRead=0, cacheWrite=0, total=12` →
     `context_tokens=10`，`output_tokens=2`。
3. **物化**
   - `skill_mount`：`home_name=pi-home`、`skills_subdir=skills`；
   - `mcp_mount`：JSON 形状、`exposure=direct`、SSE 跳过、server 名清洗；
   - `APPEND_SYSTEM.md` / `SYSTEM.md` 按模式写入，切换模式时清理旧文件。
4. **契约**
   - `test_architecture.py` 的 skills / MCP 守卫；
   - `BUILTIN_IDS` 包含 `pi`；
   - 适配器不依赖 `app.models` / `app.api` 等上层模块。

### 5.2 用量单测

- `normalize_usage(pi_usage, protocol=PROTOCOL_PI)` 的七个标准字段；
- `cacheRead/cacheWrite` 与 `input` 分离；
- `reasoning` 不重复加入 total；
- `totalTokens` 与派生值不一致时只告警、不覆盖派生值；
- `test_usage_wiring.py` 断言 `get_agent("pi").usage_protocol_for(ctx) == PROTOCOL_PI`。

### 5.3 集成冒烟

用本地 mock OpenAI 兼容端点 + mock MCP server，跑一轮：

```bash
printf 'echo' | pi --mode json \
  --agent-dir <tmp>/pi-home \
  --session-dir <tmp>/pi-home/sessions \
  --provider coda --model test \
  --no-extensions -e builtin:mcp \
  --no-skills --skill <tmp>/pi-home/skills \
  --no-approve --no-context-files
```

断言：

- 首帧 `session`；
- 工具列表包含 `mcp__...`；
- 文本增量与最终全文一致；
- `tool_execution_start/end` 成对；
- 退出码 0，stderr 为空（或在可接受范围内）。

---

## 6. 分阶段实施

### P0：可用（建议先做）

1. 新增 `PROTOCOL_PI` 与归一化；
2. 新增 `pi.py`：JSON 模式、网关、技能、MCP、人格文件、会话续接、事件解析；
3. provisioner（npm）与 `--ignore-scripts`；
4. 文档 + 单测 + 架构守卫；
5. 本地 mock 冒烟。

**验收**：平台能新建 Pi 智能体，绑定网关后完成「读代码 → 改文件 → 跑命令 → 多轮对话」；
技能分配、MCP 分配、任务进度卡都能用；用量入账；取消 / 超时正常。

### P1：增强

1. RPC 模式：`stdin_hold` + `prompt` 命令 + `agent_settled` 收工；
2. `get_session_stats` 上报 `context.window`；
3. 图片输入（RPC `prompt.images`）；
4. 官方 OAuth 登录态（`auth.json` 软链方案 + 安全评审）；
5. 技能调用统计（`read` 路径启发式）。

### P2：体验

1. 模型发现：`pi --list-models --json`（如果版本支持结构化输出）或解析表格；
2. 登录状态卡片：`pi auth check --provider <p> --json`；
3. 运行中 steer / abort（依赖 RPC 与进程常驻，属于框架级改动）。

---

## 7. 验收标准（Definition of Done）

- [ ] `pi` 出现在「新建智能体」的内核下拉，图标 / 名称 / 厂商正确；
- [ ] 绑定 OpenAI / Anthropic / Gemini 兼容网关都能跑通一轮对话；
- [ ] 会话续接：第二轮请求带上一轮历史（Pi session JSONL 可验证）；
- [ ] 技能严格仅分配：未分配的 `~/.agents/skills` / 项目 `.pi/skills` 不生效；
- [ ] MCP 严格仅分配：项目 `.pi/mcp.json` 不生效，分配的 server 工具可见；
- [ ] 任务进度卡 MCP 可用；
- [ ] 文本 / 思考 / 工具调用 / 工具结果 / 用量 / 错误事件正确落库与展示；
- [ ] 取消运行能杀掉子进程树，不留下 Pi 进程；
- [ ] 密钥不出现在日志、SSE、接口响应、Pi argv 中；
- [ ] `test_architecture.py` / `test_usage_*` / 新增适配器测试全绿；
- [ ] `docs/cli/pi.md` 与 `docs/cli/README.md` 已同步；
- [ ] 已知限制在文档与 UI help 中明确写出。

---

## 8. 风险与待确认

| 风险 / 待确认 | 影响 | 处理 |
| --- | --- | --- |
| Pi 版本迭代快（1.x） | 事件字段 / 配置键可能变 | 适配器只依赖已实测字段；解析失败降级为 `log(debug)`；文档标注调研版本 |
| `authHeader=false` 在 Anthropic 兼容网关上的实际请求头 | 鉴权可能失败 | P0 用 OpenAI 兼容网关为主；Anthropic 网关联调时抓一次请求头确认 |
| 项目 `.pi/SYSTEM.md` 与 `--no-approve` 的交互 | 可能加载非预期人格 | 已用 `--no-approve`；联调时用 `APPEND_SYSTEM.md` 标记验证 |
| 模型 id 含 `/` | `--model` 解析成 provider 前缀 | 不传 `--model`，写 `settings.json.defaultModel` |
| Pi 的 `compaction` 阈值与平台阈值不一致 | 提前 / 延后压缩 | `reserveTokens = limit - trigger`，并在文档写明两套机制 |
| 扩展 / 技能可执行代码 | 安全风险 | P0 关闭所有扩展，只保留内置 MCP；不可信目录用容器 |
| 官方登录态隔离 | 官方订阅用户不可用 | P1 做 `auth.json` 软链；P0 明确要求绑定网关 |
| npm `--ignore-scripts` | 需要小改 `util.npm_install_argv` | 加可选参数，默认不变，不影响现有内核 |
| `pi` 可执行文件名过于通用 | 可能与其他工具冲突 | 安装前由 `npm_install_argv` 处理同名 bin 占位；文档提示 |

---

## 9. 附：最小验证命令（已在本机跑通）

```bash
# 1) 用假 OpenAI 端点验证 JSON 事件流
printf 'Say hello' | pi --mode json \
  --agent-dir /tmp/pi-home \
  --provider mock --model test \
  --no-session --no-extensions --no-skills --no-approve --no-context-files

# 2) 验证严格技能
mkdir -p /tmp/pi-home/skills/demo
cat > /tmp/pi-home/skills/demo/SKILL.md <<'MD'
---
name: demo
description: demo skill
---
Do demo things.
MD
printf 'hi' | pi --mode json --agent-dir /tmp/pi-home \
  --provider mock --model test \
  --no-extensions -e builtin:mcp --no-skills --skill /tmp/pi-home/skills \
  --no-approve --no-context-files

# 3) 验证 MCP direct 暴露
cat > /tmp/pi-home/mcp.json <<'JSON'
{"mcpServers":{"mock":{"command":"python3","args":["-I","/tmp/mock_mcp.py"],"exposure":"direct"}}}
JSON
printf 'hi' | pi --mode json --agent-dir /tmp/pi-home \
  --provider mock --model test \
  --no-extensions -e builtin:mcp --no-skills --no-approve --no-context-files
```

预期：首帧 `session`；工具列表出现 `mcp__mock__echo`；`message_update` 有 `text_delta`；
`message_end` 有 usage；`agent_settled` 收尾。
