# OpenAI 兼容内核（openai-harness）接入说明

> 适配器：`backend/app/agents/builtin/openai_harness.py`
> 支撑模块：`harness_tools.py`、`harness_skills.py`、`harness_mcp.py`
> 内核 id：`openai-harness`（`selectable=False`，不再出现在「新建智能体」下拉）。

这是平台**进程内**的 OpenAI 兼容内核：没有 CLI 子进程，直接用 `httpx` 调
`/chat/completions`，自带工具循环、技能索引、MCP 客户端与上下文事件。
任意 OpenAI 兼容端点（OpenRouter、vLLM、Ollama、Kimi、GLM…）都能通过它接入；
用户在内核管理里自建的「OpenAI 兼容内核」也是它的命名实例。

---

## 1. 元数据与能力

| 项 | 值 |
| --- | --- |
| `id` / `name` | `openai-harness` / `OpenAI 兼容内核` |
| `vendor` | 通用 |
| `runtime` | `Runtime.API`（进程内） |
| `executable` | 无 |
| `protocol` | `openai` |
| `usage_protocol` | `openai_chat`（只走 `/chat/completions`） |
| `api_key_env` | `OPENAI_API_KEY` |
| `base_url_env` | `OPENAI_BASE_URL` |
| `default_gateway` | `https://api.openai.com/v1` |
| `default_model` | `gpt-4o-mini` |
| `default_auth_style` | `bearer` |
| `provisioner` | 无（进程内运行，平台不安装） |
| `selectable` | `false`（逃生舱模板） |
| `logo` | `/icons/kernels/openai.webp`（真彩色） |

`Capabilities`：

```text
streaming=True  sessions=False  native_system_prompt=True  tools=True
mcp=True        permission_modes=False  working_directory=True
skills=True     recording_gateway=True
```

> 自建内核（`runtime/custom_kernels.py`）不是另一个适配器：
> 它读取 `CustomKernel` + 随行 `Gateway`，用 `build_custom_definition()`
> 构造一个 `OpenAICompatibleHarness` 实例，再 `register_instance()` 登记。
> 地址 / 密钥 / 模型白名单仍只落在网关。

---

## 2. 请求与工具循环

### 2.1 请求

```text
POST <gateway_url>/chat/completions
Authorization: Bearer <api_key>
Content-Type: application/json
```

请求体：

- `model`：`ctx.model` 或 `default_model`；
- `messages`：`system`（有人格时）+ 历史（只取 user/assistant 的最终回复）+ 本轮 user；
- `stream: true`；
- `stream_options: {include_usage: true}`；
- `tools`：仅在非空时出现（空时省略，避免 `tools: null` 被部分网关 400）；
- `temperature` / `max_tokens`：有值才写；
- `extra_body`：逐键合入顶层。

URL 归一化：网关地址以 `/chat/completions` 结尾则原样使用，否则拼上
`/chat/completions`。网关地址为空直接报错。

### 2.2 工具循环

```text
for step in range(max_steps + 1):
    请求模型
    若没有 tool_calls：结束
    追加 assistant 的 content + tool_calls
    逐个执行工具，追加 role="tool" 结果
```

- 最多 `max_steps + 1` 次请求；最后一步会移除 `tools` 强制收尾。
- 单请求超时 600 秒、连接超时 20 秒；整体超时仍由运行层控制。
- **无重试、无指数退避**：网关 4xx/5xx 或网络错误直接发 `error` 并结束本轮。
- 取消 / 超时由运行层 break，生成器 `finally` 关闭 MCP 连接与 stdio 子进程。

### 2.3 内置工具

`harness_tools.TOOL_SPECS`：

| 工具 | 参数 | 行为 |
| --- | --- | --- |
| `run_shell` | `command` | 在工作目录执行 shell；超时 kill；输出含退出码 |
| `read_file` | `path`、`start_line`、`max_lines` | 带行号分页读取 UTF-8 |
| `write_file` | `path`、`content` | 自动建父目录，覆盖写 |
| `list_dir` | `path` | 排序列出，目录在前 |
| `read_skill` | `name`、`path` | 读取分配到的技能正文（见 §7） |

路径限制：所有路径 `resolve()` 后必须等于工作目录或位于其下；绝对路径、`..`、
符号链接逃逸都会被拒绝。单个工具结果最多 8000 字符。

---

## 3. 记忆机制

### 3.1 平台核心记忆 / 用户偏好（跨对话，生效）

`app/persona.py` 拼出 `ctx.system_prompt`（核心记忆 → 用户偏好 → 知识库 →
人格 → 凭据说明），每轮作为 `system` 消息**重传**。因此：

- 改记忆下一轮立即生效；
- 记忆块计入上下文估算，但不参与平台压缩折叠；
- 凭据说明只告诉模型「变量名存在」，明文不进提示词。

### 3.2 内核原生记忆

**没有。** 进程内内核不维护文件型记忆，也没有跨会话记忆目录。
所有长期信息只能来自：

1. 平台核心记忆 / 用户偏好；
2. Basic Memory 知识库（MCP）；
3. 工作目录里的项目文件（由模型用工具读写）。

### 3.3 知识库（Basic Memory MCP）

智能体开启知识库后，`prepare_mcp_home` 追加 `basic-memory` server，
`McpPool` 在第一次模型请求前直接连接（共享库优先常驻 HTTP，私有库走 stdio）。
模型通过 `bm_search` / `bm_read` / `bm_write` 等工具读写笔记。
详见 [`docs/功能文档/记忆系统.md`](../功能文档/记忆系统.md)。

### 3.4 历史回放

`sessions=False`，没有服务端会话。每轮从数据库回放：

- 最近 **24 条 / 40000 字符**的最终回复；
- 只保留 `role` 与 `content`，**工具调用 / 工具结果 / 推理过程不重放**；
- 有平台压缩摘要时，摘要作为第一条 `role="user"` 消息插在最前。

---

## 4. 上下文与压缩

| 项 | 行为 |
| --- | --- |
| 窗口快照 | ✅ 每次请求的 `prompt_tokens` → `context.usage`（多步工具循环每步更新） |
| 真实窗口 | ❌ 不上报 `context.window` |
| 原生压缩 | ❌ 不上报 `context.compacted`，也不读平台上限 / 阈值 |
| 平台压缩 | 唯一压缩：折叠早期消息、生成摘要，下一轮随历史回放 |

- 因为 `sessions=False`，平台压缩不需要清 `session_id`；下一轮直接用「摘要 + 最近回复」。
- 估算按非会话型内核的规则：只算会真正回放的最终回复，工具片段不计。
- 运行中 `context.usage` 会以 `source=harness` 实时写进一手账本。

用量归一化：`openai_chat` 口径下 `cache_in_input=True`、`reasoning_in_output=True`，
`verified=False`（缓存 / 推理口径以供应商实际上报为准）。

---

## 5. 技能

能力声明 `skills=True`，走「提示词索引 + 按需读取」的渐进披露。

### 5.1 索引

物化完成后，框架调用 `skill_prompt()`，把 `harness_skills.render_skill_index()`
生成的 `<available_skills>` 追加到 `ctx.system_prompt`：

- 每个技能只给 `name` / `description` / `when_to_use` / `location`；
- 总长上限 **8 KiB**；超长先压缩描述，再截断并显式标注；
- 只收录物化后确实存在的技能；
- 辅助运行（平台内部一次性调用，`auxiliary=True`）**不注入索引、不提供工具**。

### 5.2 读取

`read_skill(name, path="SKILL.md")`：

- `name` 可用 slug、frontmatter `name` 或目录名；
- 路径必须相对、解析后仍在技能根内；拒绝绝对路径、盘符、`..`、符号链接逃逸；
- `SKILL.md` 上限 64 KiB，其它文件 200 KiB；文件列表最多 50 个；
- 二进制文件不读取，返回提示；
- 只读 `limit+1` 字节，不把大文件整块进内存。

### 5.3 物化

`skill_mount()`：`home_name="openai-harness-home"`，`skills_subdir="skills"`。
框架只物化分配到的技能；`SkillReader` 优先读物化副本，副本缺失才回退源路径。

`skill_invocation()` 只认 `read_skill`，用于技能用量统计。

---

## 6. MCP

### 6.1 连接方式

进程内内核不读配置文件。`McpPool` 直接使用 `ctx.mcp_servers`：

- 在第一次模型请求前**并发连接**所有服务器；
- 支持的传输：**stdio / Streamable HTTP / 旧版 SSE**；
- 工具名统一为 `mcp__<slug>__<tool>`，重名或超长时追加 8 位摘要；
- 单个服务器连接 / 握手 / 列工具失败只产一条 `log` 告警，不阻断对话；
- 工具调用失败返回 `is_error` 结果，模型可以继续；
- 运行结束 / 取消时 `finally` 关闭连接、终止 stdio 子进程。
- 能力声明：共享 / 无鉴权支持 stdio / Streamable HTTP / 旧 SSE，独立身份仅
  HTTP + Bearer + tools 为 `supported`；`mcp_mount()` 上报清单映射（仅表示收到清单，
  不代表配置写入）；本机受管桥入口尚无真机证据，保持 `unknown`。

### 6.2 上限

| 项 | 默认 / 上限 |
| --- | --- |
| `mcp_connect_timeout` | 15 秒（连接 / 握手 / 列工具） |
| `mcp_call_timeout` | 120 秒（单次调用） |
| `mcp_max_tools` | 64（配置夹到 1–256） |
| 每服务器工具数 | 32 |
| 服务器数 | 16 |
| 单行消息 | 8 MiB |
| 工具描述 | 2 KiB |
| 工具 schema | 16 KiB |
| 工具结果 | 8000 字符 |

### 6.3 清单与密钥

`mcp_mount()` 只写一份**不含密钥**的 `<home>/mcp-servers.json`
（`name` / `slug` / `transport`），用于强制建出隔离家目录与排障；
真正的连接参数来自 `ctx.mcp_servers`。

密钥处理：

- `env` / `headers` 的值与 URL query 值由框架解密后注入；
- `McpPool.secrets()` 收集这些值，并展开 `Bearer <token>` 变体；
- 工具输出在发事件与写回 messages 前统一 `scrub` 成 `***`；
- HTTP / SSE 走 `wrap_client` 出口过滤，stdio 走 `kernel_net_env`。

### 6.4 任务进度卡

平台内部任务卡 MCP 由框架追加到 `ctx.mcp_servers`，`McpPool` 直接从列表拿到；
`mcp-servers.json` 里不含 env，不会泄漏令牌。

---

## 7. 权限与沙箱

- `permission_modes=False`：**没有命令级审批 / 权限模式**。
- 边界只有两条：
  1. 所有文件 / shell 工具限制在工作目录；
  2. `allow_shell=false` 时禁用 `run_shell`。
- `shell_timeout` 默认 120 秒。
- 没有工具白名单 / 黑名单；工具集合固定为内置 4 个 + `read_skill` + MCP 工具。
- 强隔离需要容器 / 系统层，不能依赖本适配器。

---

## 8. 模型与鉴权

- 官方链路：`OPENAI_BASE_URL` + `OPENAI_API_KEY`，`Bearer` 鉴权。
- 自定义网关：`bind_gateway` 只对 `kind="custom"` 注入地址 / 密钥。
- **始终 `Authorization: Bearer`**：适配器忽略 `ctx.auth_style`（`x-api-key` / query /
  none 不生效），也不读 `ctx.gateway_passthrough`。需要特殊头时用 `extra_headers`
  覆盖 `Authorization`。
- `probe_api()`：把 `/chat/completions` 换成 `/models` 发 GET（15 秒），
  `<400` 即认为网关可达；部分兼容网关没实现 `/models` 会误报不可达。
- 模型发现 / 登录状态 / 多账号：均未实现。
- 记录网关：`recording_gateway=True`；API 内核在进程内自行采集请求 / 响应轨迹，
  `Authorization` 等敏感头掩码为 `***`，原始 SSE 只保留头 128 KiB + 尾 64 KiB。

---

## 9. 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `max_steps` | number | `12` | 一轮内工具 → 推理最大往返数；最多请求 `max_steps+1` 次 |
| `allow_shell` | boolean | `true` | 关闭后 `run_shell` 直接报错 |
| `shell_timeout` | number（高级） | `120` | 单条 shell 命令超时秒数 |
| `temperature` | number（高级） | `0.3` | 有值即写入请求体 |
| `max_tokens` | number（高级） | 空 | 有值即写入请求体 |
| `extra_headers` | keyvalue（高级） | 空 | 合入 HTTP 头，可覆盖 `Authorization` |
| `extra_body` | keyvalue（高级） | 空 | 顶层合入请求体 |
| `mcp_connect_timeout` | number（高级） | `15` | MCP 连接 / 握手 / 列工具上限 |
| `mcp_call_timeout` | number（高级） | `120` | 单次 MCP 调用上限 |
| `mcp_max_tools` | number（高级） | `64` | 回灌给模型的 MCP 工具数上限 |

---

## 10. 已知限制

1. **无审批 / 权限模式**：工作目录沙箱 + `allow_shell` 是全部边界。
2. **始终 Bearer**：忽略 `auth_style` 与 `gateway_passthrough`。
3. **无服务端会话**：每轮只回放最近 24 条 / 40k 字符最终回复，工具轨迹不重放。
4. **无原生压缩**：平台压缩是唯一压缩。
5. **无重试**：网关错误直接结束本轮。
6. **`max_steps` 用尽时静默移除工具**：没有「步数用尽」提示；模型可能仍想调工具。
7. **只支持 `/chat/completions`**：Responses 形态不支持。
8. **`probe_api` 依赖 `/models`**：不支持该路由的网关会误报不可达。
9. **自建内核共用隔离家目录名**：`build_custom_definition()` 构造的实例都使用
   `openai-harness-home`；同一对话里换自定义内核时目录会复用，每轮重建保证不串数据。
10. **辅助运行仍带 system prompt 与历史**：只是不发工具、不连 MCP、不注入技能索引。

---

## 11. 代码与测试

| 文件 | 作用 |
| --- | --- |
| `backend/app/agents/builtin/openai_harness.py` | 适配器与 `OpenAIHarnessBase` |
| `backend/app/agents/builtin/harness_tools.py` | 内置文件 / shell 工具与工作目录沙箱 |
| `backend/app/agents/builtin/harness_skills.py` | 技能索引与 `read_skill` |
| `backend/app/agents/builtin/harness_mcp.py` | 最小 MCP 客户端（stdio / HTTP / SSE） |
| `backend/app/runtime/custom_kernels.py` | 自建 OpenAI 兼容内核的登记 |
| `backend/tests/test_harness.py` | 工具循环、错误、沙箱、MCP、技能、辅助运行 |
| `backend/tests/test_harness_skills.py` | 技能索引与读取安全 |
| `backend/tests/test_harness_mcp.py` | 三种传输、命名、截断、超时、密钥变体 |
| `backend/tests/test_gateway_binding.py` | 网关绑定与记录网关 |
