# DeepSeek Harness 接入说明

> 适配器：`backend/app/agents/builtin/deepseek_harness.py`
> 可执行文件：`dsh`；内核 id：`deepseek-harness`。

DeepSeek Harness（`dsh`）是 DeepSeek 的终端智能体。平台通过
`dsh headless --json` 子进程接入：内核自己维护会话、工具循环与技能，
平台负责网关、人格文件、技能 / MCP 的隔离物化。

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

> **Node.js ≥ 24.9** 是硬要求。版本不达标时 `provisioning_note` 会常驻提醒。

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

### 3.1 argv 顺序

```text
dsh headless
  [--patch <home>/coda-mcp.patch.yml]
  --patch <home>/coda.patch.yml
  --json
  [--session-id <id>]
  --permission-mode <mode>
  --approval-policy never
  [...extra_args]
  -
```

- 提示词走 **stdin**（末尾 `-`）。
- `--patch` 必须排在第一个内核不认识的参数 `--json` **之前**。
- `--approval-policy never` 恒开：非交互运行没有审批通道，MCP 工具（含任务卡）
  统一按「从不询问」执行。
- 没有 `--model` 旗标：模型通过覆盖层 `coda.patch.yml` 下发。
- 没有最大轮数参数，也没有平台侧重试；超时 / 取消由运行层统一管理
  （取消会终止整个进程树）。

### 3.2 隔离环境

| 变量 | 值 / 作用 |
| --- | --- |
| `DSH_HOME` | `ctx.home_dir`（每对话隔离目录） |
| `DSH_AGENTS_HOME` | `ctx.home_dir/agents`，隔离本机 `~/.agents` |
| `DEEPSEEK_BASE_URL` | 网关地址（绑定网关时） |
| `DEEPSEEK_API_KEY` | 网关密钥 |

没有 `home_dir`（单测或非隔离路径）时，人格退回拼进 stdin：
`system_prompt + "\n\n---\n\n" + prompt`。

### 3.3 两个覆盖层

**`coda.patch.yml`**（每次运行重写）：

- 有 model 或 reasoning effort 时插入 `agent-default-model`：
  `provider: deepseek-official`，`model` 取 `ctx.model` 或 `deepseek-flash`；
- 永远插入 `skill-filesystem`：
  `includeDefaultRoots: false`、`watch: false`、`customSkillDirs: [<home>/skills]`。
  这会关闭本机 / 项目 / `~/.agents` 的默认技能根，保证**严格仅分配**。

**`coda-mcp.patch.yml`**：由 `mcp_mount()` 生成，见 §8。

---

## 4. 事件解析

`parse_line()` 处理八类事件：

| 事件 | 平台事件 |
| --- | --- |
| `session` | `session` |
| `status`（`phase=step_end`） | `usage.raw`（原样驼峰）+ `context.usage` |
| `text` | `message.delta` |
| `thinking` | `thinking.delta` |
| `tool_call` | `tool.call`（`tool` / `name`，`callId`，输入非 dict 时包成 `{"input": ...}`） |
| `tool_result` | `tool.result`（`status=="error"` 为错误） |
| `error` | `error`，并标记本轮失败 |
| `final` | 补发会话；没有流式正文时补发 `final.text`；`reason.kind != completed` 视为失败 |
| 其它 / 非 JSON | debug 日志 |

- **不产 `usage` 数值事件**，只产 `usage.raw`，由 `metering` 按 `deepseek_camel` 归一化。
- `deepseek_camel` 口径当前标注为「待真实样本确认」：缓存 / 推理是否包含在输入里尚未验证。
- 窗口占用 = `inputTokens + cacheReadTokens + cacheWriteTokens`。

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
| 窗口快照 | ✅ `status(step_end)` 的输入 token → `context.usage` |
| 真实窗口 | ❌ 不上报 `context.window` |
| 原生压缩 | ❌ 不上报 `context.compacted`，也不读平台上限 / 阈值 |
| 会话 | ✅ `--session-id`，但只采纳 `session-` 前缀的 id |
| 平台压缩 | 唯一压缩：折叠早期消息、清 `session_id`、下一轮注入摘要 |

注意事项：

- 只有 `session-*` 形式的 id 会被透传。换过内核的存量 id（如 `sess-42`）会被丢弃，
  本轮开新会话；此时 `ctx.session_id` 仍非空，服务层可能不注入历史，
  表现为**一轮「失忆」**，下一轮拿到新 session 后恢复。
- 面板显示 `measured=true`（有每步窗口快照），但**窗口大小未知**，上限走用户配置 / 兜底值。
- 平台压缩是唯一压缩，长对话的连续性由平台摘要保证。

---

## 7. 技能

能力声明 `skills=True`，使用内核的 `skill-filesystem` 机制。

### 7.1 扫描根

| 根 | 来源 |
| --- | --- |
| `$DSH_HOME/skills` | `user`，可安装 |
| 市场目录 | 由平台技能库统一管理，物化时进入 `home/skills` |

`DSH_HOME` 认环境变量，默认 `~/.dsh`。扫描深度为 1。

### 7.2 物化与严格仅分配

- `skill_mount()`：`SkillMount(home_name="dsh-home", skills_subdir="skills")`，
  技能写进 `home/skills`。
- 覆盖层 `coda.patch.yml` 里：
  `includeDefaultRoots: false` + `customSkillDirs: [<home>/skills]`。
  这同时关掉本机、项目与 `~/.agents` 的默认根，内核**只看到分配到的技能**。
- 取消分配后下一轮物化集合变化，技能立即消失。
- 技能调用统计：工具名 `skill`，入参 `{name}`。
- 平台不注入技能索引提示词（未覆盖 `skill_prompt`），渐进披露由 dsh 自己实现。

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

### 8.3 扫描

`discover_mcp_servers()` 扫 `$DSH_HOME/profiles/*/cordis.patch.yml`，
同时识别 `mcp` 管理器的 `config.servers` 表和独立的
`@deepseek-ai/dsh-mcp-client` 行；`streamable-http` 或只有 URL → `http`，
有 `command` → `stdio`。无 PyYAML 时返回空列表，解析失败一律跳过、不抛错。

### 8.4 任务进度卡

`capabilities.mcp=True`，平台内部任务卡 MCP 会随 `coda-mcp.patch.yml` 挂上；
`--approval-policy never` 保证它无需人工确认即可执行。

---

## 9. 权限与工具

| 配置 | 行为 |
| --- | --- |
| `permission_mode` | `read-only` / `workspace-write`（默认）/ `danger-full-access` |
| `--approval-policy never` | 恒开；非交互没有审批通道 |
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
- 模型通过覆盖层 `agent-default-model.config.model` 下发；
  未设置时用 `deepseek-flash`。
- 覆盖层里的 `provider` 硬编码为 `deepseek-official`；换非官方兼容端点时，
  只能靠 `DEEPSEEK_BASE_URL` 指向代理 / 网关。
- 模型发现 / 登录状态 / 多账号：均未实现。

---

## 11. 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `permission_mode` | select | `workspace-write` | 三档沙箱权限 |
| `reasoning_effort` | select（高级） | 空 | 空 / off / low / high / max；写进覆盖层 |
| `extra_args` | string_list（高级） | 空 | 原样追加 |
| `env` | keyvalue（高级） | 空 | 子进程环境，优先级最高 |

---

## 12. 已知限制

1. **Node ≥ 24.9**：不达标时内核可能装不上或跑不起来。
2. **只认 `session-` 前缀的会话 id**：外来 id 会被丢弃，可能丢一轮上下文。
3. **不支持 SSE 传输的 MCP**。
4. **没有 `--model` 旗标**：模型只能靠覆盖层，排障时不要找不存在的参数。
5. **无原生压缩对接**：平台压缩是唯一压缩。
6. **`deepseek_camel` 用量协议未验证**：缓存 / 推理口径可能有偏差。
7. **`provider` 固定 `deepseek-official`**：兼容端点要靠 base URL 代理。
8. **`discover_mcp_servers` 依赖 PyYAML**：缺失时静默返回空。
9. **覆盖层与 `AGENTS.md` 每轮重写**：人格清空会删除 `AGENTS.md`。
10. **`provisioning_note` 的 Node 版本探测有进程级缓存**：服务运行中不会反复重探。

---

## 13. 代码与测试

| 文件 | 作用 |
| --- | --- |
| `backend/app/agents/builtin/deepseek_harness.py` | 适配器 |
| `backend/tests/test_deepseek_harness.py` | argv、覆盖层、会话前缀、事件解析、MCP、技能 |
| `backend/tests/test_native_compaction.py` | 平台上下文参数（该内核不消费，验证不影响） |
| `backend/tests/test_usage_wiring.py` | `deepseek_camel` 账本行为 |
| `backend/tests/test_task_card_mcp.py` | 任务卡 MCP 支持内核列表 |
