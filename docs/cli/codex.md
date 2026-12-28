# Codex CLI 接入说明

> 适配器：`backend/app/agents/builtin/codex.py`
> 可执行文件：`codex`；内核 id：`codex`。

Codex 是 OpenAI 的终端编码智能体。平台接入了它的两种运行形态：

- **`app-server`（默认）**：`codex app-server --listen stdio://` 常驻 JSON-RPC，
  逐字流式、能上报真实上下文窗口，推荐；
- **`exec`**：`codex exec --json` 一次性执行，兼容旧版本，整段返回。

两种形态的能力边界不同，尤其**人格注入**与**上下文事件**，下面分别说明。

---

## 1. 元数据与能力

| 项 | 值 |
| --- | --- |
| `id` / `name` | `codex` / `Codex CLI` |
| `vendor` | OpenAI |
| `runtime` | `Runtime.CLI` |
| `executable` | `codex` |
| `protocol` | `openai` |
| `usage_protocol` | `openai_responses` |
| `api_key_env` | `OPENAI_API_KEY` |
| `base_url_env` | `OPENAI_BASE_URL`（声明保留，但新版 Codex 已不读，见 §10） |
| `default_gateway` | `https://api.openai.com/v1` |
| `default_model` | `gpt-5-codex` |
| `default_auth_style` | `bearer` |
| `provisioner` | npm 包 `@openai/codex` |
| `login_argv` / 登录助手 | `codex_login.py`（调 `codex login --device-auth`） |
| 登录状态 / 多账号 | `auth_status()` 只读本机 `auth.json` 与槽位索引；支持多账号槽位切换 / 删除 |
| `logo` | `/icons/kernels/openai.webp`（真彩色） |

`Capabilities`：

```text
streaming=True  sessions=True  native_system_prompt=False  tools=True
mcp=True        permission_modes=True  working_directory=True
skills=True     recording_gateway=True
```

> `native_system_prompt=False` 是准确的：Codex 没有系统提示词参数。
> 人格在 `exec` 模式折进 stdin；在 `app-server` 模式**当前不会下发**（见 §5.2）。

---

## 2. 安装、更新与登录

| 动作 | 命令 |
| --- | --- |
| 安装 | npm 全局安装 `@openai/codex`（含原生二进制），带 npm 冲突清扫 |
| 更新 | 同一个包装命令，包规格 `@openai/codex@latest` |
| 卸载 | `npm uninstall -g @openai/codex` |
| 查最新版 | `npm view @openai/codex version` |
| 登录 | `codex login --device-auth`（经 `codex_login.py` 助手；输出授权链接 + 配对码，配对码 15 分钟有效，成功写 `auth.json`） |

登录态与自定义供应商配置在 `~/.codex`。详情页点「登录」后平台跑 `codex_login.py`：
它调 `codex login --device-auth`，把内核输出翻成平台通用协议 `AUTH_LINK=<url>` 与
`DEVICE_CODE=<配对码>`（链接 / 配对码不进任务日志，只留在管理员内存任务队列，重连时重放、
任务收尾清除）。用户在浏览器打开授权页面并填入配对码完成授权后，内核把凭据写进
`auth.json` 并退出 0；平台随后把这份 `auth.json` 字节原样存成一个账号槽位。
技能物化时 `carry` 会把 `config.toml` 与 `auth.json` 复制进隔离的 `CODEX_HOME`，否则会丢登录
或丢供应商；`auth.json` 每轮运行物化时复制一次，所以账号切换只对之后启动的对话（下一轮）生效，
正在执行的一轮不换号。

---

## 3. 运行形态与 argv

### 3.1 `exec` 模式

```text
codex exec
  [resume <session_id>]          # 仅 resume_style=subcommand 且有 session
  --json
  --skip-git-repo-check
  [-m <model>]
  -s <sandbox_mode>              # 新建会话
  # 或 -c sandbox_mode="<mode>"  # resume 时
  [-c approval_policy="never"]   # full_auto
  [-C <workspace_dir>]           # 新建会话
  [-c key=value ...]             # 配置覆盖
  [...extra_args]
```

提示词走 stdin；若有人格，实际为 `system_prompt + "\n\n---\n\n" + prompt`。

### 3.2 `app-server` 模式

```text
codex app-server --listen stdio://
  [-c key=value ...]
  [...extra_args]
```

- `stdin_hold=True`：第一帧只写 `initialize`，之后由适配器通过 `AgentRun.send()`
  排队 `thread/start` / `thread/resume`、`turn/start`。
- `initialize` 的 `clientInfo.name` 固定为 `coda`。
- `thread/start` 参数包含 `approvalPolicy="never"`、`cwd`、`model`、`sandbox`。
- `turn/start` 参数包含 `threadId`、`input`、可选 `effort`。

### 3.3 配置覆盖（两种模式共用）

按顺序写入 `-c`：

1. `otel.metrics_exporter="none"`（始终；避免内网连不上 `ab.chatgpt.com` 时退出卡 10 秒）
2. 有网关时：
   - `model_provider=<provider>`（`provider_name` 或默认 `coda`）
   - `model_providers.<provider>.name`
   - `model_providers.<provider>.base_url`
   - 非 passthrough：`model_providers.<provider>.env_key="OPENAI_API_KEY"`
   - passthrough：`model_providers.<provider>.requires_openai_auth=true`（不写 env_key）
   - **不写 `wire_api`**：新旧版本默认不同，写死任一边都会报错
3. 有 `reasoning_effort`：`model_reasoning_effort`
4. 有平台上下文配置：`model_context_window`、`model_auto_compact_token_limit`

环境变量：`effective_env(ctx)` → `CODEX_DISABLE_TELEMETRY=1`；有隔离家时强制
`CODEX_HOME=<home>`。

---

## 4. 会话续接

| `resume_style` | 行为 |
| --- | --- |
| `subcommand`（默认） | `exec`：`codex exec resume <id>`；`app-server`：`thread/resume` |
| `transcript` | 不续接内核线程；框架把人格 + 历史 + 新问题折进 prompt |
| `none` | 单轮，不带上下文 |

- `resume_supported(ctx)` 只在 `resume_style=="subcommand"` 时为真。
- 不可续接时，框架改走 `transcript_prompt`，把人格与历史一起放进 `ctx.prompt`，
  并清空 `ctx.system_prompt`。
- 可续接但当前没有 `session_id` 时，框架用 `prior_context_prompt` 注入最近几轮最终回复，
  建立新线程后下一轮恢复原生续接。

> `transcript` 的「重放完整对话记录」由**框架**完成，适配器本身不读 `ctx.history`。

---

## 5. 记忆机制

### 5.1 平台核心记忆 / 用户偏好（跨对话，生效条件依赖模式）

`app/persona.py` 每轮拼出 `ctx.system_prompt`（核心记忆 → 用户偏好 → 知识库 →
人格 → 凭据说明）。Codex 的注入路径分两种：

| 模式 | 人格 / 记忆是否到达内核 |
| --- | --- |
| `exec` | ✅ 折进 stdin：`system_prompt + "\n\n---\n\n" + prompt` |
| `app-server` + `resume_style=subcommand` | ❌ **当前不会下发**：`thread/start` / `turn/start` 都不带 system prompt |
| `app-server` + `resume_style=transcript/none` | ✅ 框架把 system prompt 折进 `ctx.prompt`，随 `turn/start` 下发 |

这是当前代码的确定行为。需要在 app-server 模式下使用平台记忆时，把 `resume_style`
改成 `transcript`（代价是每轮重放历史），或等待适配器补上系统提示词注入。

### 5.2 内核原生记忆 / 规则

- Codex 自身会读取工作目录的 `AGENTS.md` 等项目规则文件；适配器**不注入、不隔离、不改写**
  这些文件。工作目录是用户项目，平台不会把人格或记忆写进去。
- 内核会话记录落在隔离的 `CODEX_HOME` 下（每对话一个目录），因此**会话内可续接，
  跨对话不共享**。
- 适配器没有配置跨会话的原生记忆目录；平台侧也没有把 `~/.codex` 的记忆做成共享。

### 5.3 知识库（Basic Memory MCP）

智能体开启「知识库」后，平台通过 MCP 追加 `basic-memory` server；
Codex 从隔离 `config.toml` 读到它，用 MCP 工具读写笔记。详见
[`docs/功能文档/记忆系统.md`](../功能文档/记忆系统.md)。

---

## 6. 上下文与压缩

### 6.1 exec 模式

- **没有** `context.usage` / `context.window` / `context.compacted` 解析。
- 只有 `turn.completed.usage` → 整轮 `usage`，不能当窗口占用。
- 平台面板只能按内容估算；平台压缩是唯一压缩。

### 6.2 app-server 模式

| 内容 | 行为 |
| --- | --- |
| 窗口占用 | `thread/tokenUsage/updated` 的 `last.inputTokens` → `context.usage` |
| 真实窗口 | 同一帧的 `tokenUsage.modelContextWindow` → `context.window` |
| 原生压缩 | 新协议 `item/completed` 的 `contextCompaction`；老协议 `thread/compacted`（Deprecated）→ `context.compacted` |
| 原生压缩参数 | `-c model_context_window`、`-c model_auto_compact_token_limit`，由平台上限 / 阈值翻译 |

Codex 自己会在约 90% 上限内再夹取。平台压缩与内核压缩并存：
平台压缩清 `session_id` 重开线程，内核压缩在线程内完成并重置快照。

> `context.window` 来自官方 JSON Schema 的 `modelContextWindow`，字段稳定可信。

---

## 7. 技能

能力声明 `skills=True`。

### 7.1 扫描根

| 根 | 来源 |
| --- | --- |
| `$CODEX_HOME/skills/.skillhub` | `market` |
| `$CODEX_HOME/skills` | `user` |
| `$CODEX_HOME/skills/.system` | `system`（内核自带，只读） |

`seed_skills()`：若 `.system` 不存在，执行 `codex debug prompt-input`（120 秒超时，
失败吞掉）让内核把系统技能落盘；由框架在安装 / 更新后与启动扫描前调用。

### 7.2 物化与隔离

- `skill_mount()`：`home_name="codex-home"`，技能写进 `home/skills`。
- `carry`：`config.toml`、`auth.json`（存在才带）。`auth.json` 每轮运行都会随隔离家物化复制一次，
  所以切换账号槽位（写回真实 `auth.json`）对之后启动的对话 / 下一轮生效，正在执行的一轮不换号。
- 运行期 `CODEX_HOME=<home>`，框架只物化分配到的技能。
- **没有显式禁用自带技能的配置**：隔离目录里通常只有分配到的技能；
  `.system` 不随 `carry` 复制，内核是否在隔离家重新播种取决于 Codex 自身。
- `skill_invocation()` 未实现：Codex 的技能调用不会计入平台技能用量。

### 7.3 边界

- 工作目录里 Codex 自己的技能 / 规则是否被加载，适配器没有做开关；
  严格隔离依赖 `CODEX_HOME` 与工作目录的分离。
- 技能市场安装目录单独列根，避免与用户技能同名覆盖。

---

## 8. MCP

### 8.1 扫描与物化

- `discover_mcp_servers()`：读 `$CODEX_HOME/config.toml` 的 `[mcp_servers.*]`。
- `mcp_mount()`：
  1. 读取本机 `config.toml` 原文；
  2. `strip_toml_table(..., "mcp_servers")` 剥掉本机自带的 MCP 表；
  3. `render_toml_servers(ctx.mcp_servers, table="mcp_servers")` 追加分配到的服务器；
  4. 整文件写进隔离 `CODEX_HOME/config.toml`。
- 没有 `--strict-mcp-config` 之类旗标；严格仅分配靠「隔离 + 剥离本机表」。
- stdio：`command` / `args` / `[mcp_servers."slug".env]`；
  http/sse：`url` / `[mcp_servers."slug".http_headers]`。
- 工作目录里的项目级 Codex 配置，适配器未处理。

### 8.1.1 能力与路由

- 共享 / 无鉴权支持 stdio、Streamable HTTP；旧 SSE 明确 `unsupported`，`mcp_mount()` 直接
  跳过并在 `notes` 说明，**不再把旧 SSE 当普通 URL 写成 `url`**；独立身份仅 HTTP + Bearer
  `supported`（`bearer_token_env_var`，磁盘零明文），其余组合 `unknown`；
- 两个启动模式（app-server / exec）共用同一份能力与挂载判断；`mounted_names` 只包含实际
  写入 `[mcp_servers.*]` 的项；
- 本机受管 HTTP 入口尚无真机证据，桥接声明保持 `unknown`；
- 验证脚本：`backend/.venv/bin/python scripts/verify_mcp_transports.py --json`。

### 8.2 任务进度卡

框架追加 slug `coda-task-card` 的 server 与 `CODA_TASK_CARD_HOME`。
Codex 侧不做工具白名单：`exec` 是非交互，`app-server` 的 `approvalPolicy` 恒为
`"never"`，任务卡工具直接执行。

### 8.3 审批

`app-server` 没有人工确认入口。服务端发来的审批 / 提问请求一律自动拒绝：

| 请求 | 应答 |
| --- | --- |
| 命令执行审批 | `{"decision":"decline"}` |
| 文件修改审批 | `{"decision":"decline"}` |
| 工具请求用户输入 | `{"answers":{}}` |
| MCP elicitation | `{"action":"decline","content":null}` |
| 旧版 applyPatch / execCommand | `{"decision":"abort"}` |
| 其它 | JSON-RPC `-32601` |

同时发一条 `warn` 日志，说明「平台没有人工确认入口，已自动拒绝」。需要审批的操作
在无人值守下会失败。

---

## 9. 权限与沙箱

| 配置 | 作用 |
| --- | --- |
| `sandbox_mode` | `read-only` / `workspace-write` / `danger-full-access` |
| `file_access_scope=workspace_only` | 强制 `workspace-write`（OS 级 landlock + seccomp），覆盖单独选择的沙箱模式 |
| `full_auto` | `approval_policy="never"`；app-server 恒为 never |
| 工具白名单 | 无；工具可达范围由沙箱决定 |

`exec resume` 不认 `-s` / `-C`，只能用 `-c sandbox_mode=...`，工作目录由进程 cwd 提供。

---

## 10. 模型与鉴权

- **新版 Codex 已不读 `OPENAI_BASE_URL`**。自定义网关必须写成具名
  `model_provider` + `model_providers.<provider>.base_url`，密钥经
  `env_key="OPENAI_API_KEY"` 引用。
- ChatGPT 官方登录（passthrough）用 `requires_openai_auth=true`，不写 env_key，
  由 Codex 用自己登录的账号鉴权。
- `provider_name` 可自定义；留空用内置名 `coda`。
- 不下发 `wire_api`，避免新旧版本默认协议不同导致启动失败。
- **登录状态**：`auth_status()` 只读本机 `auth.json` 与槽位索引（不联网、不跑 CLI、不吐 token）；
  `auth.json` 缺失 / 内容不完整时显式给出中文指引或要求重新登录。
- **多账号槽位**：每次登录成功后把 `auth.json` 字节原样存进 `~/.codex/platform-accounts/`
  （索引只存元数据、不含 token；槽位文件 0600、目录 0700）。平台接口可切换 / 删除槽位：
  切换把选定槽位字节原样写回 `auth.json`，删除不动当前正在用的 `auth.json`；多个槽位可在内核
  详情页（桌面 + 移动端）查看、切换。切换只影响之后启动的对话，正在跑的一轮不换号。
- `system_defaults()` / 模型发现：**未实现**。
- 记录网关：`recording_gateway=True`，ChatGPT 身份头
  （`chatgpt-account-id`、`originator: codex_cli_rs`、`session_id`）原样透传。

---

## 11. 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `transport` | select | `app-server` | `app-server` 逐字流式；`exec` 兼容旧版 |
| `sandbox_mode` | select | `workspace-write` | 三档沙箱 |
| `file_access_scope` | select | `unrestricted` | `workspace_only` 强制 workspace-write |
| `full_auto` | boolean | `false` | `approval_policy=never` |
| `provider_name` | string（高级） | 空 | 自定义供应商名；仅绑网关时生效 |
| `resume_style` | select | `subcommand` | `subcommand` / `transcript` / `none` |
| `reasoning_effort` | select（高级） | 空 | minimal / low / medium / high |
| `extra_args` | string_list（高级） | 空 | 兜底旗标 |
| `env` | keyvalue（高级） | 空 | 子进程环境 |

---

## 12. 已知限制

1. **app-server 模式下人格 / 记忆不会下发**（§5.1）；需要时改用 `transcript`。
2. **exec 模式没有上下文快照 / 原生压缩事件**，只有整轮 usage。
3. **`OPENAI_BASE_URL` 不可靠**，自定义网关必须走具名 provider。
4. **app-server 审批一律拒绝**，没有人工确认入口。
5. **`codex exec resume` 不认 `-s` / `-C`**，沙箱只能配置覆盖。
6. **Codex 自带技能不随 npm 包分发**，要靠 `codex debug prompt-input` 播种；
   隔离 `CODEX_HOME` 不会自动带上 `.system`。
7. **`-c otel.metrics_exporter="none"` 始终注入**，避免退出卡顿；旧版不认识的键会被忽略。
8. **没有 `system_defaults` / 模型发现**。
9. **脏行不崩**：合法 JSON 但不是对象时只进 debug 日志。

---

## 13. 代码与测试

| 文件 | 作用 |
| --- | --- |
| `backend/app/agents/builtin/codex.py` | 适配器 |
| `backend/app/agents/builtin/codex_login.py` | 设备码登录助手（`login_argv` 指向它，输出 `AUTH_LINK=` / `DEVICE_CODE=`；成功后存账号槽位） |
| `backend/app/agents/builtin/codex_accounts.py` | 多账号槽位：存档 / 切换 / 删除（`platform-accounts/`） |
| `backend/tests/test_adapters.py` | exec / app-server argv、网关 provider、事件解析、审批拒绝、窗口上报、workspace_only、登录态与账号槽位 |
| `backend/tests/test_codex_login.py` | 登录助手：脱敏、协议行提取、超时与快照存档 |
| `backend/tests/test_codex_accounts.py` | 账号槽位：存档、切换、删除、索引损坏与路径穿越 |
| `backend/tests/test_provisioning_login_links.py` | `provision.link` / `provision.code` 协议行、校验、重连重放与收尾清除 |
| `backend/tests/test_native_compaction.py` | `model_context_window` / `model_auto_compact_token_limit` |
| `backend/tests/test_skillhub.py` | 技能根与跨内核共享 |
| `backend/tests/test_recording_gateway.py` | ChatGPT 身份头透传 |
