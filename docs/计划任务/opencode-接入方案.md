# OpenCode 接入方案

> 状态：**方案评审稿，尚未落地**。
> 适用对象：要把 OpenCode 接成平台一等公民的工程师。
> 调研版本：**OpenCode V2 / `@opencode/cli@2.4.4`**（2026-12）。
> 事实基线：Coda 当前工作区。**代码是唯一事实来源**；本文与代码冲突时以代码为准。
>
> 相关文档：`AGENTS.md`（铁律与分层）、`docs/架构/architecture.md`（运行时序）、
> `docs/架构/usage-normalization.md`（用量口径）、`docs/cli/claude-code.md`、
> `docs/计划任务/pi-coding-agent-接入方案.md`（同为 CLI 内核的近期样本）。

---

## 0. 一句话结论

**新增内置 CLI 适配器 `opencode`，P0 走 OpenCode V2 的 `opencode run --standalone --format json`：每轮一个私有 server、`--session` 续接、stdin 传提示词；用 `XDG_*` 把 config / data / state / cache 全部关进对话隔离家；用 `OPENCODE_CONFIG_CONTENT` 注入网关、人格 agent、权限与策略；用 `mcp.use` / `skill.use` / `provider.use` 策略做严格仅分配。**

这条路和现有 Claude Code / Pi 的接入骨架一致：

- 运行层负责「子进程 + JSONL + 事件落库 + 密钥擦除」；
- 适配器负责「拼 argv/env、写 OpenCode 自己的配置、解析 JSON 事件」；
- 技能 / MCP 仍然走「编目 → 分配 → 物化 → 隔离」；
- **不需要改 `runtime/`、`api/`、前端表单**。

P0 不接 `opencode serve` HTTP API，也不接 `opencode acp`；它们是 P1 的增强项（交互式权限、压缩事件、长驻进程）。

> **版本提醒**：OpenCode 同时存在 V1（npm `opencode-ai@1.19.x`，配置用 `permission`）和
> V2（npm `@opencode/cli@2.x`，配置用 `permissions` / `policies`）。本方案按当前官方文档的
> **V2** 做；V1 的配置面不同，不在 P0 兼容范围内。适配器需要做版本检查，避免把 V1 当 V2 用。

---

## 1. 现有 Claude Code / Pi 的接入骨架

### 1.1 公共契约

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

框架负责：

- 起子进程、写 stdin、读 stdout/stderr、取消、超时、脱敏；
- 把 `AgentContext` 交给适配器（网关、密钥、人格、历史、技能、MCP、工作目录）；
- 把适配器产出的事件落库、推 SSE；
- 技能编目 / 分配 / 物化，MCP 编目 / 分配 / 物化。

### 1.2 可直接复用的做法

| 问题 | Claude Code / Pi 的做法 | OpenCode 对应 |
| --- | --- | --- |
| 元数据 | `@register_agent` + `AgentDefinition` | 一样 |
| 运行 | 一轮一进程，JSONL 输出 | `opencode run --standalone --format json` |
| 续接 | `--resume` / `--session-id` | `--session <ses_...>` |
| 人格 | `--append-system-prompt` / 文件 | 自定义 agent 的 `system` |
| 技能隔离 | 隔离家 + 关闭内置技能 | 隔离 `XDG_CONFIG_HOME` + `skill.use` 策略 |
| MCP 隔离 | `--strict-mcp-config` / 隔离 mcp.json | 隔离家 + `mcp.use` 策略 |
| 用量 | `usage.raw` + `usage_protocol` | `step_finish.tokens` + 新协议 |
| 安装 | `RuntimeProvisioner` + npm | `@opencode/cli` + 必须执行 postinstall |

OpenCode 的差异主要集中在「配置面更大」和「权限 / 策略是 V2 的新机制」，适配器需要多写一点配置合成逻辑。

---

## 2. OpenCode 的关键事实（调研结论）

> 下列行为已在 **OpenCode 2.4.4** 上用本地 mock OpenAI 兼容端点与 mock MCP server 实测；
> 未实测的条目会标「文档」。

### 2.1 安装与版本

| 项 | 事实 |
| --- | --- |
| V2 npm 包 | `@opencode/cli`（bin：`opencode`，另带 `opencode2`） |
| V1 npm 包 | `opencode-ai`（bin：`opencode`，配置面不同） |
| 安装 | `npm install -g @opencode/cli`；**postinstall 会下载平台二进制，必须允许执行** |
| 体积 | 平台二进制约 200–270 MB（按平台不同） |
| 版本输出 | `opencode v2.4.4` |
| 运行形态 | TUI / `run` 一次性 / `serve` HTTP 服务 / `acp` Agent Client Protocol |

### 2.2 `run --format json`（P0 选它）

```bash
opencode run --standalone --format json --agent coda --title "..." ...
```

- `--standalone`：为本次运行起一个**私有 server**，不连共享后台服务；
- `--format json`：stdout 输出 NDJSON，stderr 是日志；
- 提示词可以来自 **stdin**（无 message 参数时读取 stdin，已实测）；
- 进程在提示词跑完后退出；退出码由最终 session outcome 决定；
- 实测 JSON 事件：

```json
{"type":"step_start","timestamp":...,"sessionID":"ses_...","part":{"type":"step-start",...}}
{"type":"text","timestamp":...,"sessionID":"ses_...","part":{"type":"text","text":"Hello",...}}
{"type":"tool_use","timestamp":...,"sessionID":"ses_...","part":{
  "type":"tool","id":"call_1","tool":"read",
  "state":{"status":"completed","input":{"path":"/tmp/x"},"output":"...","title":"read",...}
}}
{"type":"step_finish","timestamp":...,"sessionID":"ses_...","part":{
  "type":"step-finish","reason":"stop","cost":0,
  "tokens":{"input":60,"output":3,"reasoning":7,"cache":{"read":40,"write":0}}
}}
```

要点：

- `text` / `reasoning` 的 `part.text` 是**增量**（源码里按已打印长度取 suffix）；
- `tool_use` 在工具**完成后**才发一次，包含 `state.status`、`input`、`output` 或 `error`；
- `step_finish` 每个模型 step 一条，带该 step 的 tokens 与 cost；
- `error` / `retry` / `background_wait` 也会出现在 JSON 流里；
- **没有 `session.idle`**；进程退出就是结束。

### 2.3 会话

- 会话存 SQLite，默认 `<data-dir>/opencode/opencode.db`；
- `--session <id>`：续接；不存在则用该 id 新建（文档）；
- 首次事件里带 `sessionID`（`ses_...`）；
- `--title` 给新会话设标题；**不传 `--title` 时 OpenCode 会额外调用一次内部 title agent**（实测：多一次模型请求）。平台应始终传 `--title`，避免多花一次 token；
- `--archived`：会话创建后归档，不出现在 OpenCode 的会话列表里；平台内部使用建议加。

### 2.4 配置目录与隔离

| 路径 | 作用 | 隔离方式 |
| --- | --- | --- |
| `$XDG_CONFIG_HOME/opencode/opencode.json(c)` | 全局配置 | `XDG_CONFIG_HOME=<home>/config` |
| `$XDG_DATA_HOME/opencode/opencode.db` | 会话 / 凭据数据库 | `XDG_DATA_HOME=<home>/data` |
| `$XDG_STATE_HOME` / `$XDG_CACHE_HOME` | 状态 / 缓存 | 一并指进隔离家 |
| `<config>/skills` | 全局技能 | 物化目标 |
| 项目 `opencode.json` / `.opencode/opencode.json` | 项目配置 | **V2 没有可用的「禁用项目配置」开关**（实测两个 env 都无效）；用 `OPENCODE_CONFIG_CONTENT` + `policies` 收口 |
| `~/.claude/skills` / `~/.agents/skills` | 兼容技能 | 策略 `skill.use` 拒绝未分配 |

> **关键点**：`OPENCODE_CONFIG_CONTENT` 的优先级高于项目配置（源码 `above = [...content, ...managedSettings]`）。
> 实测：项目 `opencode.json` 里的 `model` / `permissions` 会被 content 覆盖；项目里新增的 MCP / 技能会被
> `policies` 拒绝。因此 P0 用「content 注入 + policies 兜底」，不依赖禁用项目配置。

### 2.5 配置能力

- 自定义 provider：`providers.<id>`，支持 `package`、`settings.baseURL`、`env`、`models`；
- 系统提示词：自定义 agent 的 `agents.<id>.system`，支持 `{file:...}` 变量替换（已实测）；
- 权限：`permissions` 有序规则，`allow` / `deny` / `ask`，最后匹配者胜；
- 策略：`policies` 是硬约束，`provider.use` / `mcp.use` / `skill.use` / `plugin.use` /
  `tool.use` 等，`deny` 不会被项目配置放宽；
- 压缩：`compaction.auto` / `keep.tokens` / `buffer`；
- 插件：项目 / 全局 / npm 包；V2 的 `run` **没有 `--pure`**，用 `policies` 的 `plugin.use` 拒绝。

### 2.6 MCP

- 配置形状：`mcp.servers.<name>`；
- 本地：`{ "type": "local", "command": ["npx", ...], "environment": {...}, "codemode": false }`；
- 远程：`{ "type": "remote", "url": "...", "headers": {...}, "oauth": false, "codemode": false }`；
- **`codemode: false` 让工具直接声明给模型**（已实测：工具列表出现 `allowed_echo`）；
- 默认 `codemode: true` 会走 Code Mode，工具不直接可见；
- 只支持 stdio 与 Streamable HTTP，**不支持旧 SSE**；
- `policies.mcp.use` 可以按 server 名硬拒绝（已实测：项目里加的 `forbidden` 没有连上）。

### 2.7 技能

- 标准 `SKILL.md`；
- 全局 `<config>/skills`，兼容 `~/.claude/skills`、`~/.agents/skills`，项目 `.opencode/skills`；
- 模型通过 `skill` 工具按 ID 加载；
- `policies.skill.use` 可以按技能 ID 硬拒绝（已实测：项目里的 `forbidden-skill` 没有出现在提示词里）。

### 2.8 用量

`step_finish.part.tokens` 形状：

```json
{"input": 60, "output": 3, "reasoning": 7, "cache": {"read": 40, "write": 0}}
```

实测语义（mock：`prompt_tokens=100, cached_tokens=40, completion_tokens=10, reasoning_tokens=7`）：

- `input = 60`：**不含缓存**；
- `cache.read = 40`：缓存读；
- `output = 3`：**不含 reasoning**；
- `reasoning = 7`：单独计数；
- 因此 `context = input + cache.read + cache.write`，`output + reasoning` 才是完整输出。

### 2.9 权限与安全

- `opencode run` 是非交互的：遇到 `ask` 会**自动拒绝**（源码 `PERMISSION_REJECTED_FEEDBACK`）；
- `--auto` 会自动批准「没有被显式 deny」的请求（源码 `input.auto`）；
- `permissions` 默认基础策略是 `* allow`，但 `.env` 读取默认 `ask`；
- `external_directory` 可以硬拒绝工作目录外的路径（应用层，不是 OS 沙箱）；
- `shell` 仍以宿主用户权限运行，目录推断是 best effort。

---

## 3. 接入方案

### 3.1 元数据与能力

| 项 | 值 |
| --- | --- |
| 适配器文件 | `backend/app/agents/builtin/opencode.py` |
| `id` / `name` | `opencode` / `OpenCode` |
| `vendor` | `Anomaly` |
| `runtime` | `Runtime.CLI` |
| `executable` | `opencode` |
| `protocol` | `openai`（官方链路不绑定单一供应商；自定义网关见 `gateway_api`） |
| `usage_protocol` | 新增 `PROTOCOL_OPENCODE = "opencode"` |
| `default_auth_style` | `bearer` |
| `api_key_env` | `CODA_GATEWAY_API_KEY`（供 provider 的 `env` 列表引用） |
| `base_url_env` | `None`（地址写进配置） |
| `default_gateway` | `None` |
| `default_model` | `None` |
| `provisioner` | npm 包 `@opencode/cli` |
| `logo` | `/icons/kernels/opencode.svg`（`mask`） |
| `auto_provision` / `selectable` | `True` / `True` |

`Capabilities`：

```text
streaming=True  sessions=True  native_system_prompt=True  tools=True
mcp=True        skills=True    working_directory=True
permission_modes=False          recording_gateway=True
```

说明：

- `permission_modes=False`：OpenCode 没有 Claude Code 那种权限档位，不要伪装；
- `recording_gateway=True`：自定义 provider 的 `settings.baseURL` 可以指向记录网关；
- `mcp=True` / `skills=True` 会触发架构守卫，必须实现 `mcp_mount()` / `skill_mount()`。

### 3.2 运行模式：P0 `run --format json`

| 方案 | 优点 | 缺点 | 结论 |
| --- | --- | --- | --- |
| `run --format json` | 一轮一进程，和现有 runner 同构；stdin 传 prompt；事件齐全；实测可用 | 没有交互式权限；没有运行中转向；工具完成才发事件 | **P0 采用** |
| `serve` HTTP + SSE | 长驻、权限交互、压缩事件、会话 API | 要管理 server 生命周期；平台当前没有「对话级常驻进程」 | P1 |
| `acp` | 编辑器级协议，权限/工具事件完整 | 需要实现 ACP 客户端；复杂度最高 | P2 |

P0 不引入常驻进程；OpenCode 自己会在 `--standalone` 下起一个私有 server，但生命周期跟随本次 `run`。

### 3.3 启动命令

```text
opencode run
  --standalone
  --format json
  --agent coda
  --title <标题>
  --archived
  [--session <ses_...>]
  [--model coda/<model>]
  [--variant <variant>]
  [--thinking]
  [--auto]
```

- 提示词走 **stdin**（`Invocation.stdin = ctx.prompt`）；
- `cwd = ctx.workspace_dir`；
- `--session` 只在 `ctx.session_id` 形如 `ses_...` 时传；
- `--model` 用 `coda/<model>`；model 里带 `/` 时仍按「第一个 `/` 切 provider」处理，
  文档与实测均支持；
- `--title` 用对话标题或 `prompt[:50]`，**必须传**，避免 title agent 多一次调用；
- `--thinking` 由配置项控制，默认开启（否则 reasoning 事件不出现）；
- `--auto` 由配置项控制，默认开启；不可信目录不要开。

### 3.4 环境变量与隔离

| 变量 | 值 / 作用 |
| --- | --- |
| `XDG_CONFIG_HOME` | `<ctx.home_dir>/config` |
| `XDG_DATA_HOME` | `<ctx.home_dir>/data`（SQLite 会话 / 凭据） |
| `XDG_STATE_HOME` | `<ctx.home_dir>/state` |
| `XDG_CACHE_HOME` | `<ctx.home_dir>/cache` |
| `CODA_GATEWAY_API_KEY` | 平台网关密钥；provider 的 `env` 列表引用 |
| `OPENCODE_CONFIG_CONTENT` | 本轮完整配置（provider / agent / permissions / policies / compaction） |
| `OPENCODE_DISABLE_AUTOUPDATE` | `1` |
| `OPENCODE_DISABLE_MODELS_FETCH` | `1`（自定义 provider 不需要目录刷新） |
| `OPENCODE_DISABLE_FREE_MODELS` | `1` |
| `OPENCODE_DISABLE_CLAUDE_CODE_SKILLS` | `1`（减少兼容技能扫描） |
| `OPENCODE_LOG_LEVEL` | `error` |
| `CI` | `1` |

`HOME` 保持真实用户家目录（避免破坏 git / shell / 其它工具），
但 `~/.claude/skills`、`~/.agents/skills` 由 `policies.skill.use` 拒绝，不会生效。

### 3.5 配置合成

#### 3.5.1 `OPENCODE_CONFIG_CONTENT`

`build_invocation()` 生成一份 JSON，塞进 `OPENCODE_CONFIG_CONTENT`。它是**最高优先级**配置层，
用于覆盖项目配置并注入平台网关 / 人格 / 权限 / 策略。

```json
{
  "$schema": "https://opencode.ai/config.json",
  "model": "coda/<model>",
  "default_agent": "coda",
  "agents": {
    "coda": {
      "mode": "primary",
      "description": "<智能体名>",
      "model": "coda/<model>",
      "system": "{file:<home>/persona.md}"
    }
  },
  "providers": {
    "coda": {
      "name": "Coda",
      "env": ["CODA_GATEWAY_API_KEY"],
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "<ctx.gateway_url>"
      },
      "models": {
        "<model>": {
          "modelID": "<model>",
          "name": "<model>",
          "limit": {
            "context": "<ctx.context_limit_tokens 或 128000>",
            "output": 16384
          }
        }
      }
    }
  },
  "permissions": [
    { "action": "*", "resource": "*", "effect": "allow" }
  ],
  "policies": [
    { "action": "provider.use", "resource": "*", "effect": "deny" },
    { "action": "provider.use", "resource": "coda", "effect": "allow" },
    { "action": "plugin.use", "resource": "*", "effect": "deny" },
    { "action": "mcp.use", "resource": "*", "effect": "deny" },
    { "action": "skill.use", "resource": "*", "effect": "deny" }
  ],
  "compaction": {
    "auto": true,
    "keep": { "tokens": 20000 },
    "buffer": "20%"
  }
}
```

要点：

- **人格走自定义 agent 的 `system`**，`{file:<home>/persona.md}` 由 `build_invocation()` 写出；
  实测 `{file:...}` 会被替换成文件内容；
- 项目 `.opencode/agents/coda.md` 即使同名也**不会覆盖** content 里的 `agents.coda`（已实测）；
- `permissions` 先给全允许；`workspace_only` 时在末尾追加
  `{ "action": "external_directory", "resource": "*", "effect": "deny" }`；
- `policies` 按「宽 deny → 具体 allow」排列，最后匹配者胜；
- `compaction.buffer` 按平台阈值换算：`limit - trigger` 占窗口的百分比。

#### 3.5.2 全局配置里的 MCP

`mcp_mount()` 写 `<home>/config/opencode/opencode.json`：

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "coda-task-card": {
        "type": "local",
        "command": ["python3", "-I", "/path/to/task_card_mcp_server.py"],
        "environment": {},
        "codemode": false
      }
    }
  }
}
```

- `codemode: false` 让 MCP 工具直接进入模型工具列表（已实测）；
- 远程 server 用 `type: "remote"`、`url`、`headers`、`oauth: false`；
- 这个文件是全局配置，`OPENCODE_CONFIG_CONTENT` 在其上覆盖冲突键；两者合并；
- 项目 `.opencode/opencode.json` 里的 server 会被 `policies.mcp.use` 拒绝（已实测）。

#### 3.5.3 策略里的白名单

`build_invocation()` 在生成 content 时，把分配到的 MCP / 技能追加到 `policies`：

```json
[
  { "action": "mcp.use", "resource": "*", "effect": "deny" },
  { "action": "mcp.use", "resource": "coda-task-card", "effect": "allow" },
  { "action": "mcp.use", "resource": "my-mcp", "effect": "allow" },
  { "action": "skill.use", "resource": "*", "effect": "deny" },
  { "action": "skill.use", "resource": "my-skill", "effect": "allow" }
]
```

注意：

- server 名要按 OpenCode 的规则清洗：只保留 `[A-Za-z0-9_-]`，其余替换为 `_`；
- 技能 ID 是目录名（`SkillSpec.slug`），策略资源用它；
- 如果清洗后重名，追加确定性后缀，并保证 policies 与实际写入的 server 名一致。

### 3.6 人格 / 记忆 / 规则

- 平台人格（核心记忆 + 用户偏好 + 知识库提示 + 人格）已由
  `compose_system_prompt()` 拼进 `ctx.system_prompt`；
- 适配器写入 `<home>/persona.md`，并在 agent 的 `system` 里用 `{file:<home>/persona.md}` 引用；
- OpenCode 仍会加载项目 `AGENTS.md` / `instructions`；这与 Claude Code 读取项目规则的行为一致；
- 如果用户选择不加载项目规则，可以后续加 `instructions: []` / 清理 AGENTS.md 的选项；
  P0 不强制。

### 3.7 技能

- `skill_roots()`：
  - `<config-dir>/skills`（`$XDG_CONFIG_HOME/opencode/skills` 或 `~/.config/opencode/skills`）；
  - `~/.claude/skills`；
  - `~/.agents/skills`；
- `discover_skills()`：`scan_skill_roots()`；
- `skill_mount()`：

```python
return SkillMount(
    home_name="opencode-home",
    skills_subdir="config/opencode/skills",
    notes=notes,
)
```

- 运行期 `XDG_CONFIG_HOME=<home>/config`，OpenCode 只从隔离家的 `skills` 读取「平台分配」；
- 项目 `.opencode/skills`、`~/.claude/skills` 等仍会被发现，但 `policies.skill.use` 只放行
  分配到的 ID（已实测）；
- `skill_invocation()`：OpenCode 有专门的 `skill` 工具，参数 `id`；
  直接 `if tool_name == "skill": return tool_input.get("id")`，技能用量可以准确统计。

### 3.8 MCP

- `discover_mcp_servers()`：读真实用户全局配置
  `$XDG_CONFIG_HOME/opencode/opencode.json(c)`，解析 `mcp.servers`：
  - `type=local`：`command` 列表拆成 `command` + `args`，`environment` → `env`；
  - `type=remote`：`url` + `headers`，transport=`http`；
  - `disabled=true` 跳过；
  - **SSE 不支持**，`type` 不会是 sse；如遇到旧格式，跳过并提示。
- `mcp_mount(ctx)`：写 `<home>/config/opencode/opencode.json` 的 `mcp.servers`；
  - 本地：`{"type":"local","command":[...],"environment":{...},"codemode":false}`；
  - 远程：`{"type":"remote","url":"...","headers":{...},"oauth":false,"codemode":false}`；
  - `home_name="opencode-home"`，与 `skill_mount` 一致；
  - `notes` 提示：项目 `.opencode/opencode.json` 的 MCP 会被策略拒绝；SSE 已跳过。
- 运行期策略：
  - `policies.mcp.use` 先 deny `*`，再 allow 分配到的 server 名；
  - 任务卡 `coda-task-card` 由框架追加到 `ctx.mcp_servers`，同样写入并 allow；
  - 密钥只出现在 `opencode.json` / content（0600），运行层逐条事件擦除。

### 3.9 事件解析

`parse_line()` 只处理 JSON 对象；非 JSON 行走 `log(debug)`。

状态建议：

```python
run.state["session_emitted"] = None
run.state["text_seen"] = {}       # part.id -> 已输出文本
run.state["reasoning_seen"] = {}
run.state["tool_emitted"] = set() # part.id
```

| OpenCode 事件 | 平台事件 | 处理要点 |
| --- | --- | --- |
| 任意事件顶层 `sessionID` | `session(id)` | 只发一次 |
| `step_start` | 无 | 记录 messageID / step |
| `text` | `text_delta(part.text)` | 源码里已是增量；仍按 `part.id` 做前缀去重 |
| `reasoning` | `thinking_delta(part.text)` | 仅在 `--thinking` 时出现 |
| `tool_use` | `tool_call` + `tool_result` | `part.tool`、`part.id`；`state.status=completed` 用 `state.output`，`error` 用 `state.error` |
| `step_finish` | `usage.raw` + `context.usage` | `part.tokens` 原样上报；上下文 = `input + cache.read + cache.write` |
| `retry` | `log(warn)` | `attempt` / `error.message` |
| `error` | `error(error.message)` | 进程可能同时以非零退出 |
| `background_wait` | `log(info)` | 后台任务列表，可选 |
| 其他 | `log(debug)` | 前向兼容 |

注意：

- `tool_use` 只在工具完成后发一次，所以适配器一次产出 `tool_call` + `tool_result`；
  平台 UI 会看到「调用 + 结果」同时到达，这是 OpenCode `run --format json` 的协议限制；
- `tool_use.part.state.status` 只有 `completed` / `error`（JSON 路径）；
- `step_finish` 每个 step 一条，工具循环会有多条；每条都要上报 usage；
- `text` 事件可能是同一个 `part.id` 的多次增量；用 `text_seen` 保证不重复；
- 没有 `session.idle`；进程退出即收工，不需要 `mark_done()`。

### 3.10 用量口径

新增 `PROTOCOL_OPENCODE = "opencode"`：

```python
_RULES[PROTOCOL_OPENCODE] = ProtocolRules(
    protocol=PROTOCOL_OPENCODE,
    cache_in_input=False,       # input 与 cache.read/cache.write 分离
    reasoning_in_output=True,   # 归一化时把 reasoning 折进 output
    verified=False,             # 2.4.4 mock 样本已核对；真实供应商样本待补
)

def _normalize_opencode(raw):
    input_tokens = _num0(raw, "input")
    reasoning = _num0(raw, "reasoning")
    output = _num0(raw, "output") + reasoning   # OpenCode 的 output 不含 reasoning
    cache = raw.get("cache") or {}
    cache_read = _num0(cache, "read")
    cache_creation = _num0(cache, "write")
    return _finish(
        input_tokens=input_tokens,
        output_tokens=output,
        cache_read=cache_read,
        cache_creation=cache_creation,
        reasoning=reasoning,
        context=input_tokens + cache_read + cache_creation,
    )
```

- `context.usage` = `input + cache.read + cache.write`；
- `total_tokens` 由平台派生 = context + output；
- `step_finish.cost` 是美元，不是 token；如需要可写 `run.result["cost_usd"]` 留档；
- 在 `test_usage_wiring.py` 加 `("opencode", PROTOCOL_OPENCODE)`；
- 在 `docs/架构/usage-normalization.md` 协议表加一行。

### 3.11 会话续接与压缩

**续接**：

- `ctx.session_id` 形如 `ses_...` → `--session <id>`；
- 否则不传，让 OpenCode 新建；从首条事件的 `sessionID` 取回；
- SQLite 在隔离 `XDG_DATA_HOME` 下，不同对话不串库；
- 平台压缩后清 `session_id`，下一轮新建。

**压缩**：

- OpenCode 原生压缩由 `compaction.auto` / `keep.tokens` / `buffer` 控制；
- `run --format json` **不输出 `session.compacted` 事件**（源码 reconcile 只发 text/tool/step）；
  P0 无法感知原生压缩，平台快照可能滞后；文档要写明；
- 如果用户关闭原生压缩（`auto: false`），平台压缩是唯一压缩；
- 平台侧压缩逻辑不变：达到阈值折叠历史、清 `session_id`、下一轮重开。

**上下文窗口**：

- `run --format json` 的 `step_finish` 没有窗口大小；
- P0 用平台配置的 `context_limit_tokens` 作为 provider 的 `limit.context`；
- P1 如果切 `serve` / ACP，可上报真实窗口。

### 3.12 安装、更新与版本

`RuntimeProvisioner`：

```python
RuntimeProvisioner(
    manager="npm",
    package="@opencode/cli",
    install_argv=npm_install_argv("@opencode/cli", bin_name="opencode"),
    update_argv=npm_install_argv("@opencode/cli", bin_name="opencode", latest=True),
    uninstall_argv=npm_cli("uninstall", "-g", "@opencode/cli"),
    latest_argv=npm_cli("view", "@opencode/cli", "version"),
    prepare_argv=npm_prepare_argv("@opencode/cli"),
    homepage="https://opencode.ai",
)
```

- **不要加 `--ignore-scripts`**：`@opencode/cli` 的 postinstall 负责把平台二进制复制到 `bin/`；
  禁用脚本会导致装完没有可执行文件；
- `provisioning_note()`：提示「OpenCode 2.x；首次安装会下载约 200–270 MB 的平台二进制」；
- `availability()` / `build_invocation()` 校验版本：`opencode v2.x`；
  如果检测到 V1（`1.x`），直接给出可操作的错误「请安装 `@opencode/cli` 2.x」；
- 官方安装脚本是 `curl -fsSL https://opencode.ai/install | bash`，平台走 npm 包即可；
- 登录 P0 不做：`opencode auth login` 会走交互式浏览器 / 设备码，平台不代跑；
  官方账号登录态在隔离后的 SQLite 里，P0 默认要求绑定网关（P1 再做 auth 复用）。

### 3.13 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `gateway_api` | select | `openai-compatible` | `openai-compatible` / `openai-compatible-responses` / `anthropic-compatible` |
| `show_thinking` | boolean | `true` | 对应 `--thinking` |
| `auto_approve` | boolean | `true` | 对应 `--auto`；不可信目录关闭 |
| `max_output_tokens` | number（高级） | 16384 | 写 provider 的 `limit.output` |
| `variant` | string（高级） | 空 | 对应 `--variant` |
| `auto_compaction` | boolean | `true` | 写 `compaction.auto` |
| `session_title` | string（高级） | 空 | 写 `--title`；空时用 prompt 前 50 字 |
| `extra_args` | string_list（高级） | 空 | 兜底旗标 |
| `env` | keyvalue（高级） | 空 | 子进程环境 |

`permission_mode` / `file_access_scope` **不作为通用档位提供**：

- OpenCode 的权限模型是 `permissions` 规则 + `policies`，不是几个固定档位；
- `workspace_only` 通过 `external_directory: deny` 实现，但 shell 仍是宿主权限，文档要写明
  「应用层约束，不是 OS 沙箱」。

### 3.14 安全边界与已知限制

1. **非交互权限**：不开 `--auto` 时，`ask` 会被自动拒绝；开了 `--auto` 则自动批准未显式 deny 的请求，
   只能在可信工作目录 / 容器里用；
2. **项目配置不能被完全禁用**：V2 没有可用的禁用开关；靠 `OPENCODE_CONFIG_CONTENT` 覆盖冲突键 +
   `policies` 拒绝未分配的 provider / MCP / skill / plugin；
3. **项目 `AGENTS.md` / `instructions` 仍会加载**：与 Claude Code 读项目规则一致；
4. **原生压缩不可见**：`run --format json` 不发 `session.compacted`，平台快照可能滞后；
5. **工具事件无开始**：`tool_use` 只在完成后发一次，无法显示「正在执行」；
6. **不支持 SSE MCP**：遇到 SSE 直接跳过并提示；
7. **官方登录态 P0 不共享**：隔离后的 SQLite 没有真实账号；
8. **V1 / V2 不兼容**：配置面不同，适配器只支持 V2；
9. **安装包很大**：首次安装下载 200–270 MB，桌面端更新要有进度与磁盘检查；
10. **title agent**：不传 `--title` 会多一次模型调用；平台必须始终传。

---

## 4. 代码改动清单

### 4.1 新增

| 文件 | 内容 |
| --- | --- |
| `backend/app/agents/builtin/opencode.py` | 适配器：元数据、provisioner、`build_invocation`、`parse_line`、`skill_mount`、`discover_skills`、`mcp_mount`、`discover_mcp_servers`、`_build_config_content`、`_write_persona`、`_write_mcp_config` |
| `frontend/public/icons/kernels/opencode.svg` | OpenCode 的 `< >` 形标（mask） |
| `docs/cli/opencode.md` | 单内核接入说明 |
| `backend/tests/test_opencode_adapter.py` | argv / 配置 / 事件 / 物化 / 用量 |

### 4.2 修改

| 文件 | 改动 |
| --- | --- |
| `backend/app/agents/metering.py` | 新增 `PROTOCOL_OPENCODE`、规则、归一化 |
| `backend/tests/test_usage_normalize.py` | 加 OpenCode 的嵌套 `cache` / `reasoning` 样本 |
| `backend/tests/test_usage_wiring.py` | 加 `("opencode", PROTOCOL_OPENCODE)` |
| `backend/tests/test_architecture.py` | `BUILTIN_IDS` 加 `opencode` |
| `docs/cli/README.md` | 能力表加一行 |
| `docs/架构/usage-normalization.md` | 协议表加 `opencode` |

**不需要改**：`runtime/runner.py`、`runtime/service.py`、`api/*`、前端页面与表单。

### 4.3 `opencode.py` 方法骨架

```python
@register_agent
class OpenCodeAgent(AgentDefinition):
    id = "opencode"
    name = "OpenCode"
    vendor = "Anomaly"
    runtime = Runtime.CLI
    executable = "opencode"
    api_key_env = "CODA_GATEWAY_API_KEY"
    usage_protocol = PROTOCOL_OPENCODE
    capabilities = Capabilities(
        streaming=True, sessions=True, native_system_prompt=True,
        tools=True, mcp=True, skills=True, working_directory=True,
        permission_modes=False, recording_gateway=True,
    )
    config_fields = (...)
    provisioner = RuntimeProvisioner(...)

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        home = Path(ctx.home_dir)
        self._write_persona(home, ctx)          # <home>/persona.md
        content = self._build_config_content(home, ctx)
        argv = [
            "opencode", "run",
            "--standalone",
            "--format", "json",
            "--agent", "coda",
            "--title", self._title(ctx),
            "--archived",
        ]
        if ctx.session_id and ctx.session_id.startswith("ses_"):
            argv += ["--session", ctx.session_id]
        if ctx.model:
            argv += ["--model", f"coda/{ctx.model}"]
        if ctx.option("variant"):
            argv += ["--variant", str(ctx.option("variant"))]
        if truthy(ctx.option("show_thinking", True)):
            argv.append("--thinking")
        if truthy(ctx.option("auto_approve", True)):
            argv.append("--auto")
        argv += [str(a) for a in as_list(ctx.option("extra_args"))]
        env = self.effective_env(ctx)
        env.update({
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_STATE_HOME": str(home / "state"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "OPENCODE_CONFIG_CONTENT": json.dumps(content, ensure_ascii=False),
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_FREE_MODELS": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "1",
            "OPENCODE_LOG_LEVEL": "error",
            "CI": "1",
        })
        return Invocation(argv=argv, env=env, cwd=ctx.workspace_dir, stdin=ctx.prompt)

    def parse_line(self, line: str, run: AgentRun) -> Iterable[AgentEvent]:
        ...
```

> `build_invocation()` 里写配置文件与 CodeBuddy / Qwen / Pi 的现有做法一致；
> 「OpenCode 的配置形状」属于适配器知识，不下沉到框架。

---

## 5. 测试计划

### 5.1 适配器单测

1. **argv / env**
   - `run --standalone --format json --agent coda --title ... --archived`；
   - 有会话：`--session ses_x`；非法 id 不传；
   - `--model coda/<model>`、`--variant`、`--thinking`、`--auto`；
   - `XDG_*` 四个变量都指向隔离家；
   - `OPENCODE_CONFIG_CONTENT` 是合法 JSON，包含 provider / agent / policies；
2. **配置**
   - provider 的 `package` / `settings.baseURL` / `env` / `models.limit`；
   - `agents.coda.system` 引用 `{file:<home>/persona.md}`；
   - `workspace_only` 追加 `external_directory: deny`；
   - `policies` 包含 provider / plugin / mcp / skill 的 deny + allow；
   - 没有 MCP / 技能时，只有 deny。
3. **parse_line**
   - 用本方案实测样本：`step_start` / `text` / `tool_use` / `step_finish` / `retry` / `error`；
   - 同一 `part.id` 多次 `text` 只发增量；
   - `tool_use` 一次产出 `tool_call` + `tool_result`；
   - `step_finish.tokens` → `usage.raw` + `context.usage`；
   - `sessionID` 只发一次 `session`。
4. **物化**
   - `skill_mount`：`home_name=opencode-home`、`skills_subdir=config/opencode/skills`；
   - `mcp_mount`：`mcp.servers` 形状、`codemode:false`、SSE 跳过、名称清洗；
   - persona 文件写入 / 清理。
5. **契约**
   - `test_architecture.py` 的 skills / MCP 守卫；
   - `BUILTIN_IDS` 包含 `opencode`；
   - 适配器不依赖上层模块。

### 5.2 用量单测

- `normalize_usage(opencode_raw, protocol=PROTOCOL_OPENCODE)`：
  - `input=60, cache.read=40` → `input_tokens=60, cache_read=40, context=100`；
  - `output=3, reasoning=7` → `output_tokens=10, reasoning=7`；
  - `cache.write` 非零时计入 context；
- `test_usage_wiring.py` 断言 `get_agent("opencode").usage_protocol_for(ctx) == PROTOCOL_OPENCODE`。

### 5.3 集成冒烟

用本地 mock OpenAI 兼容端点 + mock MCP server：

```bash
printf 'Say hello' | opencode run \
  --standalone --format json --agent coda --title "smoke" --archived --auto
```

断言：

- 首条事件有 `sessionID`；
- `text` 事件拼出的全文正确；
- MCP 工具在模型 tools 列表里；
- `step_finish.tokens` 能归一化成标准字段；
- 退出码 0，stderr 无致命错误。

### 5.4 严格性冒烟

准备一个项目 `opencode.json`，塞入：

- 一个未分配的 MCP server；
- 一个未分配的 provider；
- 一个未分配的技能；
- 一个插件。

断言：

- 未分配 MCP 不连接、不出现在 tools；
- 未分配技能不出现在提示词；
- provider 被 `provider.use` 拒绝；
- 插件被 `plugin.use` 拒绝；
- 平台分配到的 MCP / 技能正常可用。

---

## 6. 分阶段实施

### P0：可用

1. 新增 `PROTOCOL_OPENCODE` 与归一化；
2. 新增 `opencode.py`：`run --format json`、配置 content、隔离 XDG、agent 人格、技能、MCP、策略、会话；
3. provisioner + 版本检查（V2）；
4. 文档 + 单测 + 架构守卫；
5. 本地 mock 冒烟。

**验收**：平台能新建 OpenCode 智能体，绑定网关后完成「读代码 → 改文件 → 跑命令 → 多轮对话」；
技能 / MCP / 任务卡可用；用量入账；取消 / 超时正常。

### P1：增强

1. `opencode serve` + `/event` SSE：权限交互、`session.compacted`、真实窗口；
2. `--attach` 复用 server，减少每轮启动开销；
3. 模型发现：解析 `opencode models`；
4. 官方账号登录态（隔离 SQLite 的 auth 复用，需要安全评审）；
5. 技能 / MCP 之外的 `policies` 可配置化（例如 web 访问、shell 白名单）。

### P2：体验

1. `opencode acp` 做编辑器级双向集成；
2. 权限卡片：把 `permission.asked` 映射成平台审批；
3. 运行中 steer / abort（依赖 server 长驻）。

---

## 7. 验收标准（Definition of Done）

- [ ] `opencode` 出现在「新建智能体」的内核下拉；
- [ ] 绑定 OpenAI / Anthropic 兼容网关都能跑通一轮对话；
- [ ] 会话续接：第二轮带上一轮历史（OpenCode SQLite 可验证）；
- [ ] 技能严格仅分配：项目 / `~/.claude` / `~/.agents` 的未分配技能不生效；
- [ ] MCP 严格仅分配：项目里的未分配 server 不连接，分配的 server 工具可见；
- [ ] 任务进度卡 MCP 可用；
- [ ] 文本 / 思考 / 工具调用 / 工具结果 / 用量 / 错误事件正确落库；
- [ ] 取消运行能杀掉进程树，不留下 `opencode` / server 进程；
- [ ] 密钥不出现在日志、SSE、接口响应、argv 中；
- [ ] V1 环境给出明确升级错误，而不是跑出奇怪的配置错误；
- [ ] `test_architecture.py` / `test_usage_*` / 适配器测试全绿；
- [ ] `docs/cli/opencode.md` 与 `docs/cli/README.md` 已同步；
- [ ] 已知限制（权限、压缩事件、SSE、登录态）写进文档与 help。

---

## 8. 风险与待确认

| 风险 / 待确认 | 影响 | 处理 |
| --- | --- | --- |
| V1 / V2 混装 | 配置报错 / 行为不一致 | 版本检查，只支持 `@opencode/cli` 2.x；V1 明确报错 |
| `run --format json` 不是稳定公开协议 | 事件字段可能变 | 只依赖实测字段；未知事件降级 `log(debug)`；文档标版本 2.4.4 |
| 项目配置无法禁用 | 项目可能注入 provider / MCP / 技能 | content 覆盖 + policies 兜底；MCP / 技能拒绝已实测，provider / plugin 走同一策略机制 |
| 项目插件在策略前加载 | 插件可能执行代码 | `plugin.use` deny；不可信目录用容器；P1 关注 ACP / serve |
| 原生压缩事件不可见 | 平台快照滞后 | 文档写明；P1 用 serve 事件补 |
| `--auto` 安全 | 自动批准权限 | 默认仅可信目录；help 明确风险；可关闭 |
| `external_directory` 只是应用层 | shell 仍可越界 | 文档写明；强隔离用容器 |
| title agent 多一次调用 | 多花 token | 始终传 `--title`；实测可避免 |
| 安装包大 | 首次安装慢 / 磁盘 | provisioning_note 提示；P1 可做镜像 |
| `text` 事件是增量 | 拼接错误会重复 | 按 `part.id` + 前缀去重 |
| `tool_use` 只有完成态 | 无法显示执行中 | 文档写明；P1 用 serve 事件 |
| `OPENCODE_CONFIG_CONTENT` 体积 | 环境变量过长 | 人格走 `{file:...}`；策略列表通常很小 |

---

## 9. 附：本次验证过的命令与结果

```bash
# 1) 基础 JSON 流
printf 'Say hello' | opencode run \
  --standalone --format json --agent coda --title "smoke" --archived

# 2) 事件样本（节选）
# {"type":"step_start",...}
# {"type":"text",...,"part":{"type":"text","text":"Hello from OpenCode"}}
# {"type":"tool_use",...,"part":{"tool":"read","state":{"status":"completed",...}}}
# {"type":"step_finish",...,"part":{"reason":"stop","tokens":{"input":60,"output":3,"reasoning":7,"cache":{"read":40,"write":0}}}}

# 3) 严格策略
# 项目 opencode.json 放 forbidden MCP / forbidden skill；
# 平台 content 放 allowed MCP / allowed skill + policies。
# 结果：allowed_echo 出现在 tools；forbidden 不出现。

# 4) 会话续接
opencode run --standalone --format json --agent coda --session <ses_id> "Second turn"
# 第二次请求包含第一轮 user 消息。
```

预期：首条事件有 `sessionID`；`text` 是增量；`tool_use` 一次带调用与结果；
`step_finish` 每个 step 一条 usage；退出码 0。
