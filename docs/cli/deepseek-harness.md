# DeepSeek Harness 接入说明

> 适配器：`backend/app/agents/builtin/deepseek_harness.py`
> 可执行文件：`dsh`；内核 id：`deepseek-harness`。

DeepSeek Harness（`dsh`）是 DeepSeek 的一体化智能体框架。平台只走它的 **SDK 模式**
（`dsh sdk`，0.4 起）：一次运行常驻一个子进程，通过 stdin / stdout 上的
JSON-RPC 2.0 双向对话（`initialize` → `session/resume` 或新建会话 →
`session/prompt` → `session/wait` → `shutdown`），内核自己维护会话、工具循环与技能，
平台负责网关、人格文件、技能 / MCP 的隔离物化与插件治理。

---

## 1. 元数据与能力

| 项 | 值 |
| --- | --- |
| `id` / `name` | `deepseek-harness` / `DeepSeek Harness` |
| `vendor` | DeepSeek |
| `runtime` | `Runtime.CLI` |
| `executable` | `dsh` |
| `protocol` | `anthropic`（DeepSeek Messages 与 Anthropic 协议兼容） |
| `usage_protocol` | `deepseek_camel`（待真实样本确认） |
| `api_key_env` | `DEEPSEEK_API_KEY` |
| `base_url_env` | `DEEPSEEK_BASE_URL` |
| `default_gateway` | `https://api.deepseek.com/anthropic` |
| `default_model` | `deepseek-flash` |
| `default_models` | `deepseek-flash`、`deepseek-v4-pro` |
| `default_auth_style` | `x-api-key` |
| `provisioner` | npm 包 `@deepseek-ai/dsh` |
| `logo` | `/icons/kernels/deepseek.webp`（真彩色） |

`Capabilities`：

```text
streaming=True  sessions=True  native_system_prompt=True  tools=True
mcp=True        permission_modes=True  working_directory=True
skills=True     recording_gateway=True
```

> **Node.js ≥ 24.22** 是硬要求（对齐 `@deepseek-ai/dsh@0.4.0-rc.1` 的 `engines`）。
> 版本不达标时 `provisioning_note` 会常驻提醒。

---

## 2. 安装、更新与登录

| 动作 | 命令 |
| --- | --- |
| 安装 | npm 全局安装 `@deepseek-ai/dsh`，带 npm 冲突清扫 |
| 更新 | 同一包装命令，包规格 `@deepseek-ai/dsh@latest` |
| 卸载 | `npm uninstall -g @deepseek-ai/dsh` |
| 查最新版 | `npm view @deepseek-ai/dsh version` |
| 登录 | 无账号登录；官方身份由 `DEEPSEEK_API_KEY` 表达 |

平台不会代跑登录，也没有 `auth_status`。官方链路通过播种的
「DeepSeek Harness 官方」网关提供地址与密钥；自定义网关同样走环境变量注入。

---

## 3. 运行协议

### 3.1 argv 与首帧

```text
dsh sdk
  [--patch <home>/coda-mcp.patch.yml]
  --patch <home>/coda.patch.yml
  [...extra_args]
```

- `stdin_hold=True`：stdin 只写第一帧 `initialize` 且保持打开，后续请求由适配器经
  `AgentRun.send()` 排队、运行层统一代写。
- launcher 的 `--patch` 必须排在所有 app 参数之前；`sdk` 子命令没有 app 参数。
- 提示词**不走 stdin**，而是在握手后以 `session/prompt` 请求发送。
- 没有 `--model` 旗标：模型通过 `coda.patch.yml` 的 `agent-default-model` 与
  `initialize.params.model` 双重下发。
- 没有最大轮数参数，也没有平台侧重试；超时 / 取消由运行层统一管理
  （取消会终止整个进程树）。

### 3.2 JSON-RPC 2.0 握手与状态机

请求 id 固定为：

| Request ID | Method | 触发时机 |
| --- | --- | --- |
| `1` | `initialize` | 随 `Invocation.stdin` 首帧发出 |
| `2` | `session/resume` | 收到 `id=1` 成功响应，且 `resume_supported(ctx)` 为真时发出 |
| `3` | `session/prompt` 或 `session/query` | 无旧会话时在 `id=1` 后立即发出；有旧会话时在 `id=2` 成功后发出 |
| `4` | `session/wait` | 收到 `id=3` 成功响应后发出 |
| `5` | `shutdown` | 收到 `id=4` 响应（或任意前置步骤报错）后发出 |

`initialize.params`：`cwd`、`provider: "deepseek-official"`、`model`、
`reasoningEffort`（有配置时）、`approvalRequests: false`、
`capabilities: {"userQuestions": false}`。

- **新会话**：`initialize` 成功后本地生成 `session-<uuid>`，立刻产出 `session` 事件，
  跳过 `session/resume` 直接发 `session/prompt`。
- **续接**：`session_id` 以 `session-` 开头时先发 `session/resume`（带 `permissionMode`），
  成功后不重复发 `session` 事件（`run.session_id` 已是该值），再发 `session/prompt`。
- **`/compact`**：提示词以 `/compact` 开头（后面是行尾或空白）时，`id=3` 改发
  `session/query`；收到 `result.kind=="command"` 后记录 `execution.commandId`，
  由 `session.query.completed` 的 `finalResponse` 在收尾时补发一条 `message.delta`。
  官方 `/compact` 不接受任何参数：带参数（如 `/compact now`）时 SDK 服务端的
  `queryCommand()` 会把 `/compact` 回落成普通 `prompt`（`session/query` 返回
  `kind=="prompt"`），适配器照常按普通回合推进。命令真正失败（busy / summary /
  persistence 等）时 `execution.result.kind=="error"`、
  `session.query.completed.finishReason=="error"`：此时产出 `error` 事件并标记本轮失败，
  不会把报错当正常正文输出（`finishReason` 缺失时以 `execution.result.kind` 兜底）。
  注意 `session.query.completed` 通知可能先于 `id=3` 的响应到达，状态机与到达顺序无关。
- **收尾**：必须先收到 `id=5` 的 `shutdown` 响应才 `run.mark_done()`（确保内核完成
  会话持久化刷盘再退出）；`finish()` 兜底：进程提前 EOF 且本轮没有 `turn/end`、
  没有写出正文、也没有已记录错误时，补发一条 `error` 事件。
- **服务端反向请求**（同时含 `id` 与 `method`）防御性应答，防止挂死：
  `approval/request` → `{"outcome": "rejected"}`；`user-question/ask` →
  `{"cancelled": true}`；其余 → `error: -32601 Method not supported`。

### 3.3 隔离环境

| 变量 | 值 / 作用 |
| --- | --- |
| `DSH_HOME` | `ctx.home_dir`（每对话隔离目录） |
| `DSH_AGENTS_HOME` | `ctx.home_dir/agents`，隔离本机 `~/.agents` |
| `DSH_PERMISSION_MODE` | 权限模式（`read-only` / `workspace-write` / `danger-full-access`） |
| `DEEPSEEK_BASE_URL` | 网关地址（绑定网关时） |
| `DEEPSEEK_API_KEY` | 网关密钥 |

没有 `home_dir`（单测或非隔离路径）时，人格退回拼进 `session/prompt` 文本：
`system_prompt + "\n\n---\n\n" + prompt`。

### 3.4 两个覆盖层

**`coda.patch.yml`**（每次运行重写，按顺序）：

1. `sdk-jsonrpc-server`：`maxTokensAsSuccess: false`、`startupWaitMs: 0`；
2. `agent-default-model`（有 `model` 或 `reasoning_effort` 时）：
   `provider: "deepseek-official"`、`model`、可选 `reasoningEffort`；
3. `sandbox-policy`（`mode` / `workspaceRoot` / 可选 `additionalWritableRoots`）、
   `approval`（`policy: "never"`）与 `permission`（三档 preset 的 `approval`
   **全部覆写为 `never`** —— 非交互运行没有审批通道）；
4. `skill-filesystem`（非辅助运行）：`includeDefaultRoots: false`、`watch: false`、
   `customSkillDirs: [<home>/skills]`。这会关闭本机 / 项目 / `~/.agents` 的默认技能根，
   保证**严格仅分配**；
5. `compaction-basic`（见 §6，辅助运行不写）；
6. 插件禁用列表（见 §3.5）。

**`coda-mcp.patch.yml`**：由 `mcp_mount()` 生成，见 §8。辅助运行不挂载该文件。

### 3.5 三层插件治理

| 层 | 内容 | 行为 |
| --- | --- | --- |
| A 类（硬禁用） | 认证/账号（`credentials`、`authorization`、`deepseek-account`、`llm-deepseek-account`）、`mcp-manager`、`skill-office`、`tool-plugin-manager`、Desktop UI 卡片与推荐（`action-cards`、`creation-recommendations`、`plugin-recommendations`）、Desktop 连接设施（`connection`、`file-upload`、`workspace`）、定时任务（`schedule`、`tool-schedule`）、`tool-ask-user`、`agent-preset-registry`、`command-feedback`、`session-title-llm` | 始终 `disabled: true` |
| B 类（实用工具组） | `document` → `office-kit` / `tool-document`；`present` → `present` / `file-reference-local` / `deliverable-file-references`；`web` → `tool-web`；`subagent` → `tool-subagent` / `tool-subagent-fork` / `tool-subagent-control` / `tool-agent-team`；`goal` → `tool-goal` / `command-goal`；`todo` → `tool-todo`；`cordis` → `cordis-host-runner` / `tool-cordis` | 默认开启，用户可用 `disabled_tools` 按组名或原始插件 id 停用；**`cordis` 默认关闭，由布尔配置 `enable_cordis` 开关开启** |
| 辅助运行（`ctx.auxiliary=True`） | 全部核心工具、技能加载、计划模式与 MCP 资源插件 | 额外 `disabled: true`，只做轻量化单次补全 |

`cordis` 的开关是布尔配置 `enable_cordis`（默认 `False`）：`False` 时把 `cordis` 组
（`cordis-host-runner` / `tool-cordis`）并入禁用列表；`True` 时不再自动禁用。用户若在
`disabled_tools` 里显式写了 `cordis`、`cordis-host-runner` 或 `tool-cordis`，仍以显式停用为准。
自定义插件 id 需匹配 `[A-Za-z0-9_-]{1,64}`，非法项忽略，避免注入非法 YAML。

---

## 4. 事件解析

`parse_line()` 处理三类帧：**响应**（含 `id`、无 `method`）、**服务端反向请求**
（含 `id` 与 `method`）、**通知**（含 `method`、无 `id`）。`session.event` 通知的
`event.type` 映射如下：

| `SessionEvent` | 平台事件 |
| --- | --- |
| `request/context` | `context.window`（`contextWindow`，去重上报） |
| `compaction/start` | `log`（手动 / 自动提示），暂存压缩信息 |
| `compaction/summary` | `usage.raw`（摘要请求用量，不发 `context.usage`）；记录 `pre_tokens` / `messages_summarized` |
| `compaction/end` | `context.compacted`（无 `error` 时；字段过滤 `None`）；有 `error` 时 `log(warn)` |
| `compaction/prune` | `log(debug)` |
| `assistant/attempt` | 从 `stream` 末尾 `type=="usage"` 记录（嵌套在 `{type:"chunk", chunk:{...}}` 里）累加当前 step 用量 |
| `assistant/message` | 累加 `usage` 或 `stream` 用量；记录「已提交消息的单次请求用量」作窗口快照；`content` 的 `reasoning` → `thinking.delta`、`text` → `message.delta` |
| `step/end` | 用量完整时 `usage.raw`（step 累计，计费口径）+ `context.usage`（取已提交消息的单次请求占用 = 输入 + 缓存读 + 缓存写，缺失时回落累计值） |
| `tool/call` | `tool.call`（`name` / `callId`；`arguments` 是 JSON 字符串时解析，失败或非 dict 包成 `{"input": ...}`） |
| `tool/result` | `tool.result`（**只处理 `surfaceOp == "append"`**；压缩回放节点跳过，防重复 `callId`）；`isError` 且正文为空时回落 `data.error` 的 `[code] reason` |
| `todo/write` | 归一到 `run.task_card_block`（与 CodeBuddy 同格式；有效项 < 2 时置 `None`） |
| `turn/end` | 记录结束；`reason.kind` 非 `""` / `completed` 时按 `error` / `max-tokens` / 其他分别报错并标记本轮失败 |
| 其它 | `log(debug)`，不中断运行 |

通知级处理：

- `session.event`：只处理 `params.sessionId == 主会话 id` 的事件，子代理 / 其它会话
  事件直接忽略；
- `session.query.completed`：记录主会话的 `finalResponse` 与 `finishReason`；
- `subagent.started` / `subagent.finished`：`log(info)`；
- `session.status`：忽略。

其它细节：

- 请求响应带 `error` 对象时：`id=5` 直接收工（不覆盖已有错误）；其余立即产出
  `error` 事件并触发 `shutdown`。
- 输出是**步级**的（`assistant/message` 整段给出），不是逐 token 流式。
- 真实 `stream` 记录是 `{"type":"chunk","time":…,"chunk":{"type":"usage","usage":{…}}}`
  （`dsh-llm` 的 `AssistantStreamRecord`）；适配器优先取嵌套 `chunk`，同时兼容扁平
  `{"type":"usage","usage":{…}}` 形状。
- **不产 `usage` 数值事件**，只产 `usage.raw`，由 `metering` 按 `deepseek_camel` 归一化；
  `metering._SHAPE_BY_PROTOCOL` 已补充 `PROTOCOL_DEEPSEEK → RESPONSE_SHAPE_ANTHROPIC`。
- `deepseek_camel` 口径当前标注为「待真实样本确认」：缓存 / 推理是否包含在输入里尚未验证。
- 当前 step 用量累加对齐 `dsh-headless` 的 `addUsage`：`inputTokens` / `outputTokens`
  必选累加；`totalTokens` / `cacheReadTokens` / `cacheWriteTokens` / `reasoningTokens`
  仅两边都是数值时相加，否则省略该键；任一 attempt 缺用量时本 step 不上报。
- `context.usage` 是**单次模型请求**的窗口快照：发生重试时 step 累计值会放大 N 倍，
  因此优先用已提交 `assistant/message` 的 `usage`（或 `stream` 里的 usage），缺失时才回落累计值。

---

## 5. 记忆机制

### 5.1 平台核心记忆 / 用户偏好（跨对话，生效）

`app/persona.py` 拼出 `ctx.system_prompt`（核心记忆 → 用户偏好 → 知识库 →
人格 → 凭据说明）。适配器把它写进 **`$DSH_HOME/AGENTS.md`**：

- 这是 dsh 的原生注入点，内核启动时读取；
- 人格为空时**删除旧文件**，避免上一轮的残留继续生效；
- 每次运行重写，因此改记忆下一轮立即生效。

### 5.2 内核原生会话 / 记忆

- dsh 的会话、配置、工具状态都在隔离的 `DSH_HOME` 内；
  **没有跨对话共享的原生记忆目录**。
- 适配器不读 `ctx.history`：服务端会话由 dsh 自己维护；
  平台只在没有 `session_id` 时用 `prior_context_prompt` 注入最近几轮最终回复。
- `DSH_AGENTS_HOME=<home>/agents` 隔离本机 `~/.agents` 下的指令与技能，
  避免用户个人配置漏进一次运行。
- 工作目录里的项目规则文件是否被 dsh 读取，由内核自身决定；平台不写、不改。

### 5.3 知识库（Basic Memory MCP）

启用知识库后，平台在运行时追加 `basic-memory` MCP server；
dsh 通过 `coda-mcp.patch.yml` 里的 `dsh-mcp-client` 连上，
用 MCP 工具读写笔记。详见 [`docs/功能文档/记忆系统.md`](../功能文档/记忆系统.md)。

---

## 6. 上下文与压缩

| 项 | 行为 |
| --- | --- |
| 窗口快照 | ✅ `step/end` 用已提交消息的单次请求输入 token → `context.usage`（重试不放大） |
| 真实窗口 | ✅ `request/context` 的 `contextWindow` → `context.window` |
| 原生压缩 | ✅ 平台上限 / 阈值 → `compaction-basic` patch；内核事件 → `context.compacted` |
| 手动压缩 | ✅ 提示词 `/compact`（无参数）→ `session/query`，由内核压缩并回传结果；失败按 `finishReason=error` 报错 |
| 会话 | ✅ `session/resume`；`resume_supported()` 只认 `session-` 前缀，消除切内核首轮失忆 |

### 6.1 原生压缩配置换算

平台把 `ctx.context_limit_tokens` / `ctx.context_trigger_tokens`（均为正整数且
非辅助运行）换算成 `coda.patch.yml` 的 `compaction-basic` 配置：

```yaml
- id: compaction-basic
  config:
    auto: true
    thresholdRatio: <threshold_ratio>
    headroomTokens: <headroom>
    maxTokens: <max_tokens>
    minSummaryTokens: <min_summary>
```

- 已知模型窗口：`deepseek-flash` / `deepseek-v4-pro` 均按 `1_048_576` 计，
  未知模型按 `1_000_000` 兜底；
- 触发比例 `policy_ratio = trigger / limit`；用户手动上限小于内核真实窗口时，
  折算为 `min(policy_ratio, trigger / known_window)`（保留官方 `/models` 动态目录能力，
  不改 `llm-deepseek.models`），夹紧到 `[0.05, 0.95]` 并保留 4 位小数；
- `headroomTokens`、`maxTokens`、`minSummaryTokens` 按安全公式计算，满足
  `dsh-compaction-basic` 的 `pressureBudget > 0` 等全部约束，避免
  `TargetPressureConfigError`。

### 6.2 压缩事件

- `compaction/start`：记录 `sourceCommandId` 是否为空 → `trigger` 为 `manual` / `auto`；
- `compaction/summary`：`shadowedTokenCount` → `pre_tokens`、`shadowedSeqs` 长度 →
  `messages_summarized`；`usage` 只走 `usage.raw`（摘要请求的上下文不代表主对话窗口）；
- `compaction/end`：产出 `context.compacted`（失败时 `log(warn)`），运行层据此注入
  压缩提醒并失效旧快照；
- `/compact` 命令：`session/query` 的 `session.query.completed.finalResponse`
  在没有流式正文时补发一条 `message.delta`（缺省文案「已完成内核上下文压缩。」）；
  `finishReason == "error"`（或 `execution.result.kind == "error"`）时改为产出 `error`
  事件并标记 `run.state["is_error"] = True`。官方 `/compact` 不带参数；带参数（如
  `/compact now`）会被 SDK 服务端回落成普通 prompt（`kind:"prompt"`），按一般问答处理。

---

## 7. 技能

能力声明 `skills=True`，使用内核的 `skill-filesystem` 机制。

### 7.1 扫描根

| 根 | 来源 | 说明 |
| --- | --- | --- |
| `$DSH_HOME/skills` | `user`，可安装 | 用户技能根（`DSH_HOME` 认环境变量，默认 `~/.dsh`） |
| `@deepseek-ai/dsh` 包内 `dsh-skill-office/assets` | `system`，只读 | 内置 `office` 技能 |
| `@deepseek-ai/dsh` 包内 `dsh-agent-preset/skills` | `system`，只读 | 内置 `dsh-doc`、`dsh-upgrade-plugin` 技能 |
| 平台技能库 | 由框架统一托管 | 市场 / 导入 / 挂载的技能，物化时进入 `home/skills` |

扫描深度为 1。包目录定位（`_dsh_package_dir()`，纯文件系统、不启子进程）依次检查：
POSIX 全局软链解析后的 `parent.parent`、Windows npm 垫片旁的
`node_modules/@deepseek-ai/dsh`、POSIX 非软链壳脚本的
`<prefix>/lib/node_modules/@deepseek-ai/dsh`；内置技能根先找包内嵌套依赖
（`pkg_dir/node_modules/@deepseek-ai/<pkg>/<subdir>`）再找提升依赖
（`pkg_dir.parent/<pkg>/<subdir>`），命中即收集并去重。

### 7.2 物化与严格仅分配

- `skill_mount()`：`SkillMount(home_name="dsh-home", skills_subdir="skills")`，
  技能写进 `home/skills`。
- 覆盖层 `coda.patch.yml` 里：`includeDefaultRoots: false` +
  `customSkillDirs: [<home>/skills]`，同时**始终禁用 `skill-office` 插件**
  （它会在未分配时无条件注入内置 Office 技能）。这关掉本机、项目、`~/.agents`
  与安装包内技能的自动加载，内核**只看到分配到的技能**。
- 取消分配后下一轮物化集合变化，技能立即消失。
- 技能调用统计：工具名 `skill`，入参 `{name}`。
- 平台不注入技能索引提示词（未覆盖 `skill_prompt`），渐进披露由 dsh 自己实现。

### 7.3 `office` 技能与 `tool-document` 联动

`dsh-tool-document` 的默认配置 `activationSkills: ['office']`：模型调用
`skill(name="office")` 后自动解锁 `document_render`、`document_convert`、
`document_recalculate` 三个工具。运行时禁用 `skill-office` 插件保证未分配时模型
看不到 `office`；用户在 Coda「技能」页把编目到的 `office` 技能分配给智能体后，
Coda 会把 `office/SKILL.md` 物化到 `<home>/skills/office/SKILL.md`，由
`skill-filesystem` 加载，模型调用 `skill(name="office")` 即可无缝启用 Office
文档工具，完全不违背铁律 13。

---

## 8. MCP

### 8.1 物化

`mcp_mount()` 写 `<home>/coda-mcp.patch.yml`，`home_name="dsh-home"`：

- 有服务器时，每个服务器一行 `insert`：
  `id: coda-mcp-<name>`、`name: '@deepseek-ai/dsh-mcp-client'`、
  `config.serverName` / `transport` / 连接参数；
- **没有服务器时写空列表**。每次重建，防止上一轮残留让「取消分配」失效。

### 8.2 传输

| 传输 | 支持 |
| --- | --- |
| `stdio` | ✅ `command` / `args` / `env` |
| `http` | ✅ `transport: streamable-http` + `url` / `headers` |
| `sse` | ❌ 跳过并在 `notes` 提示「DeepSeek Harness 不支持 SSE 传输」 |

名称会裁到 `[A-Za-z0-9_-]{1,32}`，冲突时追加 `-2`、`-3`；
YAML 标量统一 `json.dumps` 转义。`env` / `headers` 的明文由框架解密注入，
文件权限 0600，不进提示词 / 事件 / 日志。

能力声明与挂载保持一致：共享 / 无鉴权支持 stdio、Streamable HTTP，旧 SSE 明确
`unsupported`；独立身份仅 HTTP + Bearer `supported`；`mounted_names` 上报裁剪 / 去重后的
实际 `serverName`，跳过项不进入映射。本机受管桥入口尚无真机证据，保持 `unknown`。

必需 HTTP 服务器的身份令牌用 YAML 的 `!!js` 标签从 `process.env` 读取
（`!!js '`Bearer ${process.env.CODA_MCP_BEARER_0}`'`），落盘零明文，令牌只经
子进程环境变量交付。

### 8.3 扫描

`discover_mcp_servers()` 扫 `$DSH_HOME/profiles/*/cordis.patch.yml`，
同时识别 `mcp` 管理器的 `config.servers` 表和独立的
`@deepseek-ai/dsh-mcp-client` 行；`streamable-http` 或只有 URL → `http`，
有 `command` → `stdio`。无 PyYAML 时返回空列表，解析失败一律跳过、不抛错。

### 8.4 任务进度卡

`capabilities.mcp=True`，平台内部任务卡 MCP 会随 `coda-mcp.patch.yml` 挂上；
覆盖层的 `approval.policy: never` 与 `permission` preset 的 `approval: never`
保证它无需人工确认即可执行。内核自带 `todo/write` 事件也会归一出平台任务卡块
（兜底展示通道）。

---

## 9. 权限与工具

| 配置 | 行为 |
| --- | --- |
| `permission_mode` | `read-only` / `workspace-write`（默认）/ `danger-full-access` |
| `approval.policy` | 恒 `never`；`permission` 三档 preset 的 `approval` 同样覆写为 `never` |
| `add_dirs` | 写入 `sandbox-policy.config.additionalWritableRoots`（workspace-write 额外可写目录） |
| `disabled_tools` | 按工具组名或 Cordis 插件行 id 停用；默认空（`cordis` 由 `enable_cordis` 单独控制） |
| `enable_cordis` | 布尔开关（默认关闭）：开启后才向模型暴露 `cordis-host-runner` / `tool-cordis` |
| 工具清单 | 由 dsh 内核提供，平台不声明、不做白名单 |

路径限制由内核按 permission mode 执行，平台不额外沙箱。
`danger-full-access` 只应在可信工作目录里显式选择。

---

## 10. 模型与鉴权

- 官方链路：播种「DeepSeek Harness 官方」网关，
  `protocol=anthropic`、`auth_style=x-api-key`、`base_url=default_gateway`。
- 自定义网关：`bind_gateway` 只在 `kind="custom"` 时注入地址 / 密钥；
  适配器把它们映射为 `DEEPSEEK_BASE_URL` / `DEEPSEEK_API_KEY`。
- `ctx.auth_style` 未被适配器使用；dsh 自行决定请求头。
- 模型通过覆盖层 `agent-default-model.config.model` 与 `initialize.params.model`
  双重下发；未设置时用 `deepseek-flash`。
- 覆盖层里的 `provider` 硬编码为 `deepseek-official`；换非官方兼容端点时，
  只能靠 `DEEPSEEK_BASE_URL` 指向代理 / 网关。
- 模型发现 / 登录状态 / 多账号：均未实现。

---

## 11. 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `permission_mode` | select | `workspace-write` | 三档沙箱权限 |
| `reasoning_effort` | select（高级） | 空 | 空 / off / low / high / max；写进覆盖层与 `initialize` |
| `disabled_tools` | string_list（高级） | 空 | 停用的工具组（`document` / `present` / `web` / `subagent` / `goal` / `todo` / `cordis`）或 Cordis 插件行 id |
| `enable_cordis` | boolean（高级） | `false` | 开启 DSH 插件开发自检工具组（`cordis-host-runner` / `tool-cordis`）；`cordis` 唯一开关 |
| `add_dirs` | string_list（高级） | 空 | `workspace-write` 下额外可写目录 |
| `extra_args` | string_list（高级） | 空 | 追加到 `dsh sdk` 命令后的 launcher 参数（如额外的 `--patch`） |
| `env` | keyvalue（高级） | 空 | 子进程环境，优先级最高 |

---

## 12. 已知限制

1. **依赖 dsh 0.4+ 的 SDK profile**：旧版 `headless --json` 路径已彻底移除，
   版本过旧时会在 `initialize` / 参数校验阶段报错。
2. **Node ≥ 24.22**：不达标时内核可能装不上或跑不起来。
3. **仍为步级输出**：`assistant/message` 整段给出正文与思考，不是逐 token 流式。
4. **不支持 SSE 传输的 MCP**。
5. **没有 `--model` 旗标**：模型只能靠覆盖层与 `initialize`，排障时不要找不存在的参数。
6. **`deepseek_camel` 用量协议未验证**：缓存 / 推理口径可能有偏差。
7. **`provider` 固定 `deepseek-official`**：兼容端点要靠 base URL 代理。
8. **`discover_mcp_servers` 依赖 PyYAML**：缺失时静默返回空。
9. **覆盖层与 `AGENTS.md` 每轮重写**：人格清空会删除 `AGENTS.md`。
10. **`provisioning_note` 的 Node 版本探测有进程级缓存**：服务运行中不会反复重探。
11. **`/compact` 只能无参数**：带参数会被 SDK 服务端回落成普通 prompt（交给模型处理）；
    对没有可压缩历史的会话返回内核原文「No compactable history yet.」。

---

## 13. 代码与测试

| 文件 | 作用 |
| --- | --- |
| `backend/app/agents/builtin/deepseek_harness.py` | 适配器（纯 SDK JSON-RPC 状态机） |
| `backend/tests/test_deepseek_harness.py` | 首帧、三层插件治理、内置技能编目、会话续接、事件流、`/compact`、错误处理、MCP |
| `backend/tests/test_native_compaction.py` | 平台上下文参数 → `compaction-basic` patch 换算与边界 |
| `backend/tests/test_usage_wiring.py` | `deepseek_camel` 账本行为 |
| `backend/tests/test_task_card_mcp.py` | 任务卡 MCP 支持内核列表 |
