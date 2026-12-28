# Claude Code 接入说明

> 适配器：`backend/app/agents/builtin/claude_code.py`
> 可执行文件：`claude`；内核 id：`claude-code`。

Claude Code 是 Anthropic 官方的终端编码智能体，也是平台**能力最完整**的 CLI 内核：
原生系统提示词、会话续接、技能、MCP、权限模式、原生上下文压缩与窗口上报都已接上。
平台只负责拼装人格与记忆、物化技能 / MCP、注入网关，不介入内核自己的工具循环。

---

## 1. 元数据与能力

| 项 | 值 |
| --- | --- |
| `id` / `name` | `claude-code` / `Claude Code` |
| `vendor` | Anthropic |
| `runtime` | `Runtime.CLI` |
| `executable` | `claude` |
| `protocol` | `anthropic`（Anthropic Messages） |
| `usage_protocol` | `anthropic` |
| `api_key_env` | `ANTHROPIC_AUTH_TOKEN` |
| `base_url_env` | `ANTHROPIC_BASE_URL` |
| `default_gateway` | `https://api.anthropic.com` |
| `default_model` | `sonnet` |
| `default_auth_style` | `x-api-key` |
| `provisioner` | npm 包 `@anthropic-ai/claude-code` |
| `logo` | `/icons/kernels/claude.webp`（真彩色） |

`Capabilities`：

```text
streaming=True  sessions=True  native_system_prompt=True  tools=True
mcp=True        permission_modes=True  working_directory=True
skills=True     recording_gateway=True
```

---

## 2. 安装、更新与登录

| 动作 | 命令 |
| --- | --- |
| 安装 | npm 全局安装 `@anthropic-ai/claude-code`，安装前让出被占用的同名 `claude` 可执行文件 |
| 更新 | 同一个 npm 包装命令，包规格为 `@anthropic-ai/claude-code@latest` |
| 卸载 | `npm uninstall -g @anthropic-ai/claude-code` |
| 查最新版 | `npm view @anthropic-ai/claude-code version` |
| 登录 | 未声明 `login_argv`：使用内核自己的登录态（宿主机 `claude` 登录），平台不代跑 |

登录态沿用真实 `HOME` 下的 `~/.claude`；运行时只把 **`CLAUDE_CONFIG_DIR`** 指到隔离目录，
不改 `HOME`。因此本机登录仍然可见，平台不额外复制凭据。

> Claude Code 拒绝 root + `bypassPermissions`，除非进程环境里有 `IS_SANDBOX=1`。
> 适配器只在「root 且选择 bypass」时自动补这个变量，且只发一次提示。

---

## 3. 运行协议

### 3.1 argv 顺序

```text
claude -p --output-format stream-json --verbose
  [--include-partial-messages]
  [--model <model>]
  --permission-mode <mode>
  [--dangerously-skip-permissions]        # 仅 bypassPermissions
  [--system-prompt-file <path> | --append-system-prompt-file <path>]
  --system-prompt-snapshot off            # 只要注入了人格就加
  [--resume <session_id>]
  [--autocompact <value>]
  [--allowedTools <a> <b> ...]
  [--disallowedTools <a> <b> ...]
  [...extra_args]
  [--mcp-config <home>/mcp.json --strict-mcp-config]
```

- 提示词走 **stdin**。
- 人格正文写进本次运行的临时目录（`system-prompt.txt`），argv 里只传文件路径。
  多行正文直接放进 argv 会被 Windows 的 `cmd.exe` 在第一个换行处截断，
  连 `--resume` / `--mcp-config` 一起静默丢弃（npm 分发的 `claude.cmd` 必须经 cmd 启动）。
- `cwd = ctx.workspace_dir`。
- `--system-prompt-snapshot off` 很关键：否则 `--resume` 会重放第一次请求时的旧人格，
  用户改了人格 / 记忆要等新会话才生效。适配器只要注入人格就关闭快照。
- MCP 旗标放在最后，确保 `--strict-mcp-config` 覆盖本机与项目配置。

### 3.2 环境变量

| 变量 | 来源 / 作用 |
| --- | --- |
| `ANTHROPIC_BASE_URL` | 平台网关地址（绑定了网关时） |
| `ANTHROPIC_API_KEY` | `auth_style=x-api-key` 时的密钥 |
| `ANTHROPIC_AUTH_TOKEN` | 其它鉴权方式（Bearer / token）的密钥 |
| `CLAUDE_CONFIG_DIR` | **强制**指向 `ctx.home_dir`（每对话隔离目录） |
| `CLAUDE_CODE_DISABLE_BUNDLED_SKILLS` | 默认 `1`，关闭内核自带技能 |
| `CLAUDE_CODE_AUTO_COMPACT_WINDOW` | 平台上限，用户没显式填 `autocompact` 时注入 |
| `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` | 平台触发阈值换算出的百分比 |
| `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` | 默认 `1`，关闭非必要流量 |
| `CI` | 默认 `1` |
| `IS_SANDBOX` | 仅 root + bypass 时自动补 |

`effective_env` 先按 `api_key_env` / `base_url_env` 注入，再叠加用户 `env`；
随后 `_apply_auth_style` 会清掉两种 Anthropic 密钥变量，按声明的鉴权方式只留一个。

---

## 4. 事件解析

| 输入帧 | 平台事件 |
| --- | --- |
| 任意帧顶层 `session_id` | `session` |
| `autocompact_state.value.effective_window` | `context.window`（数字且 ≥1） |
| `stream_event` → `message_start` | `context.usage`（`message.usage` 的输入侧合计） |
| `stream_event` → `message_delta` | `context.usage`（真实窗口占用的主来源） |
| `stream_event` → `content_block_delta` | `text_delta` / `thinking_delta` |
| `assistant` | 未流过增量时补发全文；`tool_use` → `tool.call`；`message.usage` → `context.usage` |
| `user` | `tool_result` |
| `result` | `usage.raw`（原样保留嵌套字段）；`is_error` → `error` |
| `system` + `subtype=init` | 记录模型 / 技能数，发一条 `log` |
| `system` + `subtype=compact_boundary` | `context.compacted`（字段白名单） |

要点：

- **窗口占用取 `message_delta`**。Claude Code 2.1.327 的 `message_start.usage` 常为全 0，
  只看它会永远显示「按内容估算」。
- `result.usage` 是整轮累计，**不能**当窗口占用。
- 增量去重是整轮级：只要出现过任意 `text_delta`，后续 `assistant` 不再补发全文。
- 用量协议是 Anthropic 形状：窗口占用 = `input_tokens + cache_read_input_tokens +
  cache_creation_input_tokens`（新格式的 `cache_creation` 嵌套字典会先求和）；
  OpenAI 风格的 `prompt_tokens` 已含缓存，不能再重复加。

---

## 5. 记忆机制

Claude Code 的记忆分三条线，互不替代：

### 5.1 平台核心记忆 / 用户偏好（跨对话，生效）

`agent_profiles.core_memory` + `user_preferences` 由 `app/persona.py` 每轮拼进
`ctx.system_prompt`，顺序为：

```text
【核心记忆】
【用户偏好】
【知识库】（启用时）
<人格>
<凭据说明>
```

适配器把人格写进临时文件，通过 `--append-system-prompt-file`（默认）或
`--system-prompt-file`（替换）把路径发给内核，并关闭系统提示词快照，
所以**改记忆下一轮立即生效**，不需要清 `session_id`。

### 5.2 内核原生文件记忆（对话内，默认不跨对话）

Claude Code 自带文件型 auto-memory（`MEMORY.md` 索引 + 一条事实一个文件），
在无头 `-p` 模式也会触发记忆抽取。但它的默认路径在
`$CLAUDE_CONFIG_DIR/projects/<cwd>/memory/`，而平台把 `CLAUDE_CONFIG_DIR` 指向
**每对话一个**的隔离目录：

```text
<数据目录>/agent-homes/<对话 id>/claude-home/projects/<cwd>/memory/
```

结果是：

- A 对话的记忆在 A 的隔离家，B 对话读不到；
- auto-dream（跨会话整合）同样被限制在单个隔离家内；
- 删除对话会连同隔离目录一起删掉。

**跨对话共享原生记忆尚未实现。** 内核提供 `autoMemoryDirectory` /
`CLAUDE_COWORK_MEMORY_PATH_OVERRIDE` 等覆盖口，设计记录见
[`docs/计划任务/claude-native-memory-plan.md`](../计划任务/claude-native-memory-plan.md)；
当前适配器没有设置这些键，也没有对应的 `ConfigField`。

### 5.3 知识库（Basic Memory MCP，跨对话）

智能体开启「知识库」后，平台在运行时追加一条 `basic-memory` MCP server，
Claude Code 通过 MCP 工具读写 Markdown 笔记。这是**独立于内核原生记忆**的外挂记忆，
详见 [`docs/功能文档/记忆系统.md`](../功能文档/记忆系统.md)。

### 5.4 规则文件

适配器不显式读写 `CLAUDE.md` / `AGENTS.md`；内核是否加载工作目录里的规则文件由
Claude Code 自己决定。工作目录是用户的项目目录，平台不会往里写人格或记忆。

---

## 6. 上下文与压缩

| 机制 | 行为 |
| --- | --- |
| 会话 | `--resume <session_id>` 续接；`session_id` 由内核生成 |
| 窗口快照 | ✅ `message_start` / `message_delta` / `assistant` 的 usage |
| 真实窗口 | ✅ `autocompact_state.value.effective_window` → `context.window`（`-p` 模式实测多半不下发，走兜底值） |
| 原生压缩事件 | ✅ `system/compact_boundary` → `context.compacted` |
| 原生压缩参数 | 用户显式填 `autocompact` → `--autocompact <值>`；留空 → 注入 `CLAUDE_CODE_AUTO_COMPACT_WINDOW` + `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` |
| 平台压缩 | 达到平台阈值时折叠早期消息、清 `session_id`，下一轮以「摘要 + 最近若干轮」重开 |

平台压缩与内核压缩并存：

- 平台压缩：摘要在平台侧生成，**清 session_id 重开会话**；
- 内核压缩：在会话内折叠，会话连续，压缩后发 `compact_boundary`；
- 平台的窗口 / 阈值会翻译成内核自己的压缩环境变量，两者共用同一阈值；
- 用户一旦显式填 `autocompact`，平台不再覆盖内核参数。

排错：面板一直显示「按内容估算」时，先抓一次真实 `-p` 帧流，确认
`message_delta.usage` 是否存在，而不是只看 `message_start`。

---

## 7. 技能

能力声明 `skills=True`，完整实现四个钩子。

### 7.1 扫描根

| 根 | 来源 | 说明 |
| --- | --- | --- |
| `~/.claude/skills/.skillhub` | `market` | 技能市场安装目录 |
| `~/.claude/skills` | `user` | 本机用户技能 |
| 已安装插件 `installPath` | `plugin` | 读 `~/.claude/plugins/installed_plugins.json`，**只认已安装**；每个插件一个根并加插件名前缀 |
| 旧内核插件缓存 | `plugin` | 清单缺失时兜底扫 `plugins/cache/<市场>/<插件>/<版本>/`；不扫未安装的 `plugins/marketplaces/` |

### 7.2 物化与隔离

- `skill_mount()`：`home_name="claude-home"`，技能写进 `home/skills`。
- `carry`：本机 `~/.claude/settings.json`、`settings.local.json` 复制进隔离家。
- `patch`：
  - 关闭内置插件 `cc-plugin-agents-md@builtin`、`cc-plugin-plugin-authoring@builtin`；
  - `disableBundledSkills=True`；
  - `skillOverrides={"doctor":"off"}`；
  - `file_access_scope=workspace_only` 时写入三个 `block*OutsideWorkingDirectories`；
  - 挂了任务卡 MCP 时只预允许 `mcp__coda-task-card__update_task_card`。
- 运行期 `CLAUDE_CONFIG_DIR` 指向隔离家，内核只看到**分配到的**技能。
- `skill_invocation()` 认 `Skill` 工具，从 `skill` / `command` / `name` 取技能名。

### 7.3 边界

- 工作目录自带的 `.claude/skills` 仍可能被内核额外加载，平台只给 `notes` 提示，
  不会删除或改写用户项目。
- 插件技能只认「已安装清单」，市场目录的克隆不算已安装。

---

## 8. MCP

### 8.1 扫描与物化

- `discover_mcp_servers()`：读 `~/.claude.json` 的 `mcpServers`（有 `CLAUDE_CONFIG_DIR`
  时跟随该变量），只读扫描，不抛错。
- `mcp_mount()`：写 `home/mcp.json`，格式 `{"mcpServers": {...}}`；stdio 为
  `{command,args,env}`，http/sse 为 `{type,url,headers}`。
- 运行期追加：

  ```text
  --mcp-config <home>/mcp.json --strict-mcp-config
  ```

  `--strict-mcp-config` 让内核**只认这份文件**，本机 `~/.claude.json` 与工作目录
  `.mcp.json` 全部忽略。

### 8.2 任务进度卡

平台内部任务卡 MCP（slug `coda-task-card`）由框架追加到 `ctx.mcp_servers`，
Claude 侧只在 `settings.json.permissions.allow` 预允许
`mcp__coda-task-card__update_task_card` 这一个工具，不放开整个 server。

### 8.3 密钥

MCP 的 `env` / `headers` 值由框架加密落库、运行时解密注入；写进隔离文件的权限是 0600。
运行层会逐条事件擦除凭据值与网关密钥。

### 8.4 路由与验证

- 能力声明：共享 / 无鉴权支持 stdio、Streamable HTTP、旧 SSE；独立身份仅 HTTP + Bearer
  `supported`，stdio / 旧 SSE 为 `unknown`；本机受管桥入口尚无真机证据，保持 `unknown`。
- `mcp_mount()` 从同一生成循环上报 `mounted_names`（原始 slug → 配置键），供框架写入前核实；
- 旧 SSE 不再被误报为普通 HTTP；预览接口与分配页显示逐项路径与原因；
- 验证脚本：`backend/.venv/bin/python scripts/verify_mcp_transports.py --json`。

---

## 9. 权限与文件访问

| 配置 | 作用 |
| --- | --- |
| `permission_mode` | `acceptEdits`（默认）/ `auto` / `manual` / `plan` / `dontAsk` / `bypassPermissions` |
| `file_access_scope` | `unrestricted`（默认）/ `workspace_only` |
| `allowed_tools` | `--allowedTools` |
| `disallowed_tools` | `--disallowedTools` |
| `sandbox` | 无独立字段；root + bypass 时自动 `IS_SANDBOX=1` |

`workspace_only` 把 `Read/Grep/Glob/Edit/Write` 锁在对话工作目录，并写进隔离的
`settings.json.permissions`；**这是应用层约束，Bash 仍可能访问其它路径**，强隔离需要容器。

---

## 10. 模型与鉴权

- 官方链路：`ANTHROPIC_BASE_URL` + `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN`。
- 自定义网关：同一个注入缝，协议为 Anthropic Messages；`recording_gateway=True`。
- `system_defaults()` 会读进程环境与 `~/.claude/settings.json` / `settings.local.json`
  （后者覆盖前者），回填 `gateway_url`、`model`、`api_key`；用户显式填的值不被覆盖。
- **模型发现：未实现**（`supports_model_discovery=False`）。
- **登录状态 / 多账号：未实现**（`auth_status` 为 `None`）。

---

## 11. 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `permission_mode` | select | `acceptEdits` | 六档；bypass 有风险，help 明确仅限沙箱 |
| `file_access_scope` | select | `unrestricted` | `workspace_only` 注入文件工具权限块 |
| `system_prompt_mode` | select | `append` | append / replace |
| `partial_messages` | boolean | `true` | `--include-partial-messages` |
| `autocompact` | string（高级） | 空 | 内核原生压缩；`auto` 或 ≥100k 的 token 数 |
| `allowed_tools` | string_list（高级） | 空 | 工具白名单 |
| `disallowed_tools` | string_list（高级） | 空 | 工具黑名单 |
| `extra_args` | string_list（高级） | 空 | 兜底旗标 |
| `env` | keyvalue（高级） | 空 | 子进程环境 |

---

## 12. 已知限制

1. **原生记忆不跨对话**：隔离目录按对话切分；共享方案尚未实施。
2. **`autocompact_state` 在 `-p` 模式常不下发**：窗口大小多走兜底值，但占用快照仍准确。
3. **旧版本不认 `--system-prompt-snapshot`**：平台只管理 2.1.3xx；更老版本会拒绝启动。
4. **`-p` 的权限语义**：headless 没有人工审批，默认 `acceptEdits` 能干活但不会自动放行
   Bash；需要全自动时显式选 `bypassPermissions` 并接受风险。
5. **工作目录规则 / 技能 / MCP 不会被平台清空**：`.claude/skills` 与项目配置仍可能被内核读取，
   只有 MCP 被 `--strict-mcp-config` 严格限制。
6. **没有模型发现、登录状态、多账号**：这些要回到宿主机 CLI 处理。

---

## 13. 代码与测试

| 文件 | 作用 |
| --- | --- |
| `backend/app/agents/builtin/claude_code.py` | 适配器 |
| `backend/tests/test_adapters.py` | argv、鉴权、快照关闭、事件解析、窗口上报、workspace_only |
| `backend/tests/test_native_compaction.py` | 原生压缩环境变量与显式 `--autocompact` |
| `backend/tests/test_context.py` | `compact_boundary` 白名单、压缩事件 |
| `backend/tests/test_skillhub.py` | 技能根扫描与跨内核共享 |
| `backend/tests/test_recording_gateway.py` | 记录网关绑定与轨迹 |
