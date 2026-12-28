# Pi Coding Agent 接入说明

> 状态：**适配器已落地**（`backend/app/agents/builtin/pi.py`）。
> 调研 / 落地版本：npm `@earendil-works/pi-coding-agent@1.8.0`（2026-12），Node.js ≥ 22.19.0。
> 事实来源：**Pi 1.8.0 真机 + 本地 mock OpenAI 端点回环实测**，不是文档摘抄。
> 方案稿见 `docs/计划任务/pi-coding-agent-接入方案.md`；本文记录落地后的真实行为。

---

## 1. 一句话结论

**Pi 走 JSON 模式接入：每轮一个子进程，`--mode json` + `--session-id` 续接，提示词走
stdin；配置、技能、MCP、会话全部收口在对话级隔离目录（`PI_CODING_AGENT_DIR`）；
网关写进隔离目录的 `models.json`。**

不需要改 `runtime/`、`api/`、前端表单：适配器只负责声明元数据、拼 argv/env、
写 Pi 自己的配置文件、解析 JSONL。

---

## 2. 实测事实（1.8.0）

### 2.1 安装与运行形态

| 项 | 事实 |
| --- | --- |
| npm 包 | `@earendil-works/pi-coding-agent`，bin `pi` |
| Node | `engines: >=22.19.0` |
| 安装 | `npm install -g --ignore-scripts @earendil-works/pi-coding-agent`（官方 README 明确支持，且说明正常安装不需要生命周期脚本） |
| 模式 | 交互 TUI / `--print` 文本 / `--mode json` 一次性 JSONL / `--mode rpc` 常驻 |
| 版本 | `pi --version` → `1.8.0`（干净版本号） |

### 2.2 JSON 模式

```bash
printf 'Say hello' | pi --mode json --agent-dir <home>
```

- 从 **stdin 读取提示词**（`readPipedStdin()` + `buildInitialMessage`，已实测）；
- stdout 只放 JSONL，诊断走 stderr；
- 提示词跑完进程自动退出；
- 事件顺序实测：

```text
session → agent_start → turn_start
  → message_start(system) → message_end(system)
  → message_start(user)   → message_end(user)
  → message_start(assistant, pending)
  → message_update(text_delta / thinking_delta / toolcall_*)
  → message_end(assistant)
  → tool_execution_start / tool_execution_end（如有工具）
  → message_end(toolResult)（如有工具）
  → turn_end → agent_end → agent_settled
```

- `message_update` 是**增量**；`message_end.message` 是权威全文；
- `tool_execution_start` 带 `toolName / toolCallId / args`；
  `tool_execution_end` 带 `result.content / isError / durationMs`；
- `message_end(assistant)` 的 `usage`：

```json
{
  "input": 10, "output": 2,
  "cacheRead": 0, "cacheWrite": 0,
  "reasoning": 0, "totalTokens": 12,
  "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}
}
```

- 模型报错会出现在事件流里，但**进程不一定非零退出**。适配器在
  `stopReason=error` / `stopReason=aborted` / `agent_end.willRetry` 上分别产出
  `error` / `log(warn)`，不能只看退出码。

### 2.3 配置目录

| 路径 | 作用 |
| --- | --- |
| `<agent-dir>/settings.json` | 默认 provider / model、压缩、工具、资源路径 |
| `<agent-dir>/models.json` | 自定义 provider、模型、baseUrl、apiKey |
| `<agent-dir>/auth.json` | 登录态 / API Key（含密钥；P0 不共享） |
| `<agent-dir>/mcp.json` | 用户级 MCP 服务器 |
| `<agent-dir>/skills/` | 用户级技能 |
| `<agent-dir>/SYSTEM.md` | 替换 Pi 默认系统提示词 |
| `<agent-dir>/APPEND_SYSTEM.md` | 追加系统提示词（实测自动加载） |
| `--agent-dir <dir>` / `PI_CODING_AGENT_DIR` | 改整个配置目录 |

项目级配置在 `<workspace>/.pi/`，需要项目信任；`--no-approve` 会忽略这些
trust-gated 的项目本地配置与资源。

### 2.4 技能

- 标准 `SKILL.md`，与 Claude Code 技能格式兼容；
- 扫描位置：`<agent-dir>/skills`、`~/.agents/skills`、`.pi/skills`、`.agents/skills`；
- `--no-skills` 关闭「发现 + 配置里的技能」；
- `--skill <path>` 显式加载技能文件或目录，**即使同时用了 `--no-skills` 仍然生效**
  （实测）；
- Pi 没有 Claude Code 那样的 `Skill` 工具调用，模型按需读 `SKILL.md` 正文；
  P0 的技能调用统计留空。

### 2.5 MCP

- 配置形状与 Claude Code 一样：`{"mcpServers": {...}}`；
- 用户级 `<agent-dir>/mcp.json`，项目级 `.pi/mcp.json`（需信任）；
- 支持 stdio 与 streamable HTTP，**不支持旧 SSE**；
- 工具名 `mcp__<server>__<tool>`；
- 默认 `exposure=codemode`：工具不会直接声明给模型；
- 设 `"exposure": "direct"` 后，工具直接进入模型工具列表（**已用 mock MCP 实测**）；
- server 名只允许字母、数字、`_`、`-`，且 `-` 与 `_` 视为同名；
- `--no-extensions -e builtin:mcp` 只保留内置 MCP，关掉用户 / 项目扩展。

### 2.6 网关与模型

`models.json` 声明任意兼容端点：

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
- `apiKey` 支持 `$NAME` / `${NAME}` 从环境变量取值，明文不必落盘；
- `authHeader: true` = 发送 `Authorization: Bearer`；Anthropic 风格用 `x-api-key`
  时置 `false`，适配器同时写显式 `headers` 兜底；
- `settings.json` 用 `defaultProvider` / `defaultModel` 选择默认模型；
- **模型 id 带 `/` 不会被当成 provider 前缀**：不通过 `--model` 传，写
  `settings.json.defaultModel`（实测 `vendor/some-model` 原样发送）。

### 2.7 会话

- 会话是 JSONL 文件，默认在 `<agent-dir>/sessions/`，按工作目录分组；
- `--session-id <id>`：存在则打开，不存在则用这个 id 新建（已实测）；
- id 只允许字母、数字、`.`、`_`、`-`，且首尾必须是字母或数字；
- **非法 id 会让 Pi 直接退出 1**（实测），所以适配器先校验再决定是否传；
- `--session-dir <dir>` / `PI_CODING_AGENT_SESSION_DIR`：改会话存储位置。

### 2.8 压缩

- 原生自动压缩由 `settings.json` 的 `compaction.enabled / reserveTokens /
  keepRecentTokens` 控制；
- 压缩事件 `compaction_start` / `compaction_end` 会出现在 JSON 流里；
- 适配器把 `compaction_end.result.tokensBefore / estimatedTokensAfter` 映射成平台的
  `context.compacted`（`trigger / pre_tokens / post_tokens`）。

---

## 3. 适配器实现

### 3.1 元数据

| 项 | 值 |
| --- | --- |
| `id` / `name` | `pi` / `Pi Coding Agent` |
| `vendor` | `Earendil Works` |
| `runtime` / `executable` | `Runtime.CLI` / `pi` |
| `protocol` | `openai` |
| `usage_protocol` | `PROTOCOL_PI = "pi_camel"` |
| `default_auth_style` | `bearer` |
| `api_key_env` | `PI_CODA_API_KEY` |
| `base_url_env` | `None`（地址写进 `models.json`） |
| `default_gateway` / `default_model` | `None`（Pi 没有单一官方端点） |
| `provisioner` | npm 包，安装 / 更新带 `--ignore-scripts` |
| `logo` | `/icons/kernels/pi.svg`（`mask`，24×24 单色 π 形标） |
| `capabilities` | streaming / sessions / native_system_prompt / tools / mcp / skills / working_directory / recording_gateway（`permission_modes=False`） |

### 3.2 启动命令

```text
pi --mode json
  [--thinking <level>]
  [--tools <a,b,c>]
  [--exclude-tools <a,b,c>]
  --no-skills [--skill <home>/skills]
  --no-extensions -e builtin:mcp
  --no-prompt-templates
  --no-approve
  [--no-context-files]
  [--session-id <id>]      # 仅 id 合法时
  [--no-tools --no-mcp --no-session]   # 仅 auxiliary
  [extra_args...]
```

- `cwd = ctx.workspace_dir`；
- 提示词走 **stdin**（`Invocation.stdin = ctx.prompt`），不拼进 argv；
- 模型不通过 `--model` 传，写进 `settings.json` 的 `defaultProvider/defaultModel`；
- `--no-skills --skill <home>/skills`：只加载平台分配到的技能；
- `--no-approve`：忽略项目 `.pi/` 下 trust-gated 的配置、技能、MCP、扩展；
- `--no-context-files`：仅当用户选择「不加载 AGENTS.md / CLAUDE.md」时加。

> **不要**加 `--no-mcp`：P0 需要任务进度卡与分配到的 MCP 服务器。
> `--no-mcp` 只用于 `auxiliary=True` 的一次性辅助运行。

> `extra_args` 是**逃生舱**：它会追加在隔离旗标之后，能覆盖上面的默认行为
> （例如 `--agent-dir` 会换掉隔离家，`--approve` 会重新加载项目 `.pi` 资源，
> `--continue` / `--resume` 会跳出对话级会话）。默认留空；确实需要时再填，
> 并自行承担「严格仅分配」被绕过的后果。

### 3.3 环境变量

| 变量 | 值 / 作用 |
| --- | --- |
| `PI_CODING_AGENT_DIR` | `ctx.home_dir`（一对话一个隔离家） |
| `PI_CODING_AGENT_SESSION_DIR` | `<ctx.home_dir>/sessions` |
| `PI_CODA_API_KEY` | 平台网关密钥；`models.json` 用 `$PI_CODA_API_KEY` 引用 |
| `PI_OFFLINE` | `1`，关闭启动时的版本检查与模型目录刷新 |
| `CI` | `1`，无人值守 |

`effective_env(ctx)` 已按 `api_key_env` 注入 `PI_CODA_API_KEY`；适配器再叠加
`ctx.option("env")` 与上述默认值。

### 3.4 隔离目录

`skill_mount()` 与 `mcp_mount()` 共用 `home_name="pi-home"`：

```text
<数据目录>/agent-homes/<对话 id>/pi-home/
  ├── skills/                  # 平台分配到的技能（每次重建）
  ├── mcp.json                 # 平台分配到的 MCP 服务器
  ├── models.json              # 平台网关
  ├── settings.json            # 默认 provider/model、压缩
  ├── APPEND_SYSTEM.md         # 人格（append 模式）
  ├── SYSTEM.md                # 人格（replace 模式）
  └── sessions/                # Pi 的会话 JSONL
```

- 运行期 `PI_CODING_AGENT_DIR` 指向这个家，Pi 不会读真实 `~/.pi/agent`；
- 删除对话时框架会连同隔离家一起删，会话文件也随之清理；
- `auth.json` 含密钥；P0 不复制、不软链，官方登录态暂不支持。

### 3.5 人格

推荐写文件而不是拼 argv：

- append 模式：写 `<home>/APPEND_SYSTEM.md`，删除 `<home>/SYSTEM.md`；
- replace 模式：写 `<home>/SYSTEM.md`，删除 `<home>/APPEND_SYSTEM.md`；
- `ctx.system_prompt` 为空时两个文件都删除，避免上一轮的人格残留。

平台核心记忆 / 用户偏好 / 知识库提示已经由 `compose_system_prompt()` 拼进
`ctx.system_prompt`，适配器不需要再拼一次。Pi 每轮都是新进程，改人格下一轮立即生效。

### 3.6 技能

- `skill_roots()`：`<agent-dir>/skills` 与 `~/.agents/skills`（只读扫描）；
- `skill_mount()`：`home_name="pi-home"`、`skills_subdir="skills"`；
- 运行期 `--no-skills --skill <home>/skills`，做到「分配到的技能 == 内核能看到的技能」；
- `<home>/skills` 不存在或为空时只加 `--no-skills`，避免 `--skill` 指向空路径；
- `skill_invocation()` 不实现（Pi 没有专门的 Skill 工具调用）。

### 3.7 MCP

- `discover_mcp_servers()`：读 `<agent-dir>/mcp.json`，用 `parse_json_servers()` 编目；
- `mcp_mount()`：写 `<home>/mcp.json`，每个 server 强制 `"exposure": "direct"`；
- `--no-extensions -e builtin:mcp` + `--no-approve`：只认内置 MCP 与分配结果；
- **SSE 不支持**：`McpServerSpec.transport == "sse"` 时跳过并在 `notes` 说明；
- **server 名按 Pi 的规则再清洗**：只保留 `[A-Za-z0-9_-]`，`-` / `_` 归一后重名
  追加确定性后缀；任务卡 slug `coda-task-card` 本身合法。
- 能力声明：共享 / 无鉴权 stdio、Streamable HTTP 为 `supported`，旧 SSE 明确
  `unsupported`；独立身份所有组合保持 `unknown`（没有已验证的票据交付路径，桥接也不开放）；
  `mounted_names` 上报清洗 / 去重后的实际配置键。

### 3.8 事件映射

| Pi 帧 | 平台事件 | 处理要点 |
| --- | --- | --- |
| `session`（首帧） | `session(id)` | 只发一次 |
| `message_start` role=assistant | 无 | 重置本条 assistant 的 delta 标记 |
| `message_update.assistantMessageEvent.type=text_delta` | `text_delta(delta)` | 标记 `text=True` |
| `...thinking_delta` | `thinking_delta(delta)` | 标记 `thinking=True` |
| `...toolcall_start/end` | 无 | 工具调用以 `tool_execution_start` 为准 |
| `message_end` role=assistant | `usage.raw` + `context.usage` | 窗口占用 = `input+cacheRead+cacheWrite` |
| `message_end` role=assistant 且无 delta | `text_delta(全文)` | 防止只有 `message_end` 的路径丢内容 |
| `message_end` role=assistant，`stopReason=error` | `error(errorMessage)` | Pi 可能仍以 0 退出，必须显式报错 |
| `message_end` role=assistant，`stopReason=aborted` | `log(warn)` | 不标错误 |
| `message_end` role=toolResult | `tool_result` | 若 `tool_execution_end` 已发过同 id，跳过 |
| `tool_execution_start` | `tool_call(name, id, **args)` | 记录 id |
| `tool_execution_end` | `tool_result(id, flatten(content), isError)` | 记录 id |
| `compaction_end` | `context.compacted` | `trigger=reason`、`pre_tokens=tokensBefore`、`post_tokens=estimatedTokensAfter` |
| `auto_retry_start/end` | `log(warn/info)` | 不要把可重试错误标成整轮失败 |
| `extension_error` | `log(warn)` | 扩展异常不应把整轮带崩 |
| `agent_end.willRetry=true` | `log(warn)` | 后面还可能自动重试 |
| 其他 | 忽略 | 前向兼容 |

去重原则：

- 文本 / 思考：以 `message_update` 增量为主，`message_end` 只在「本条没有任何增量」时补全文；
- 工具：`tool_execution_*` 为主，`message_end` 里的 `toolResult` 只补漏；
- usage：只在 `message_end(assistant)` 上报一次。

### 3.9 用量口径

新增 `PROTOCOL_PI = "pi_camel"`：

```python
ProtocolRules(
    protocol=PROTOCOL_PI,
    cache_in_input=False,       # input 与 cacheRead/cacheWrite 分离
    reasoning_in_output=True,   # reasoning 已包含在 output 里
    verified=False,             # 缓存非零的真实样本待补采
)
```

- `context.usage` 取 `input + cacheRead + cacheWrite`；
- `totalTokens` 只做一致性校验，不拿来当窗口占用；
- `usage.cost.total` 是美元，不是 token；P0 不映射到账本 token。

### 3.10 会话与压缩

- `ctx.session_id` 存在且符合 Pi 的 id 规则 → 加 `--session-id`；
- 不存在 / 不合法 → 不加，让 Pi 生成 UUID；从首帧 `session` 事件拿回来存库；
- `PI_CODING_AGENT_SESSION_DIR` 指向隔离家，避免不同对话串会话；
- 平台压缩后清 `session_id`，下一轮自然新建会话；
- Pi 原生压缩由 `settings.json.compaction` 控制，`compaction_end` 发 `context.compacted`；
  `reserveTokens = max(0, 上限 - 触发阈值)`，与平台共用同一窗口口径；
- 用户关掉原生压缩时，平台压缩是唯一压缩。

---

## 4. 已知限制

1. **Pi 不逐次确认工具调用**：无人值守运行必须放在可信工作目录或容器里；
2. **没有应用层工作目录锁**：`read/edit/write/bash` 受 OS 权限约束，平台不提供
   `workspace_only` 这个会骗人的开关；
3. **扩展是任意 TypeScript 代码**：P0 用 `--no-extensions -e builtin:mcp` 只保留内置 MCP；
4. **SSE MCP 不支持**：分配了 SSE server 时跳过并提示；
5. **官方 OAuth 登录态 P0 不共享**：隔离家没有 `auth.json`，官方登录用户需等后续；
6. **技能调用统计为空**：Pi 没有专门的 Skill 工具；
7. **JSON 模式不上报真实窗口大小**：用平台配置的 `context_limit_tokens` 作为
   `models.json.contextWindow`；P1 若切 RPC 可用 `get_session_stats` 补；
8. **Pi 会话文件包含完整对话与工具输出**：随对话隔离家删除；导出 / 分享前需人工检查；
9. **`authHeader=false` 的 x-api-key 网关**：适配器同时写显式 `headers`，但非
   Anthropic 风格的网关仍建议先用 OpenAI 兼容链路联调；
10. **辅助运行仍会写 `models.json` / `settings.json`**：否则 Pi 没有可用 provider，
    与方案稿「辅助运行不写配置」的初稿不同，落地按可运行性修正；
11. **`google-generative-ai` 网关的鉴权头未实测**：P0 优先用 OpenAI / Anthropic
    兼容链路；Gemini 兼容网关联调时先抓一次请求头确认。

---

## 5. 测试

| 文件 | 覆盖 |
| --- | --- |
| `backend/tests/test_pi_adapter.py` | argv / 配置物化 / 人格模式 / 会话 id / 技能 / MCP / 事件解析 / 用量 / 错误 |
| `backend/tests/test_usage_normalize.py` + `fixtures/usage/pi_message_end_real.json` | `pi_camel` 的真实 usage 样本 |
| `backend/tests/test_usage_wiring.py` | `pi` 的协议声明 |
| `backend/tests/test_architecture.py` | 注册表、技能 / MCP 守卫、中文文案 |
| `backend/tests/test_frontend_assets.py` | 图标必须 24×24、进内嵌清单 |

---

## 6. 落地复核（2026-12-04）

用 Pi 1.8.0 + 本地 mock OpenAI 端点回环确认：

1. `--mode json` 从 stdin 读提示词，首帧是 `session`；
2. `models.json` 的 `baseUrl` / `apiKey: "$PI_CODA_API_KEY"` / `authHeader:true`
   生效，请求带 `Authorization: Bearer …`；
3. `settings.json.defaultProvider/defaultModel` 生效；模型 id 带 `/` 也不会被当
   provider 前缀；
4. `APPEND_SYSTEM.md` 自动加载；`--no-skills --skill <dir>` 只加载分配技能；
5. `--no-approve` 下项目 `.pi/skills` 与 `.pi/mcp.json` 都不生效；
6. `--no-extensions -e builtin:mcp` + `exposure:direct` 时工具列表出现
   `mcp__mock__echo`；
7. `--session-id conv123` 第二轮请求带上历史；非法 id 直接退出 1；
8. usage 形状、事件顺序与本文一致。

方案稿与实现的差异：辅助运行仍写模型配置（见 §4.10）；x-api-key 额外写显式
`headers`；`run.result["cost_usd"]` 没有消费者，P0 不写入。
