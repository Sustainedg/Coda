# 自定义 CLI（custom-cli）接入说明

> 适配器：`backend/app/agents/builtin/custom_cli.py`
> 内核 id：`custom-cli`（`selectable=False`、`auto_provision=False`，不在「新建智能体」下拉，
> 也不参与首启播种）。

`custom-cli` 是一个**声明式逃生舱**：不写 Python，只填「命令 + 参数 + 输出格式 +
JSON 路径」，就能把任意命令行智能体接成平台的一等公民。它适合：

- 私有 / 内部 CLI，没有现成适配器；
- 只输出纯文本、或输出结构化 JSONL 的工具；
- 临时验证某个 CLI 能不能用，再决定是否写正式适配器。

> 如果你要接的是 **OpenAI 兼容 HTTP 端点**，不要用 `custom-cli`：在内核管理里
> 「添加 OpenAI 兼容内核」即可，它构造的是 `openai-harness` 的命名实例，
> 自带工具循环、技能与 MCP。

---

## 1. 能力边界（先看这张表）

| 能力 | 是否支持 |
| --- | --- |
| 流式文本 | ✅ 纯文本模式或 JSONL `text_path` |
| 工具调用 / 结果解析 | ✅ 配置 `tool_path` / `tool_result_path` |
| 会话续接 | ⚠️ 仅在 `args` 里写 `{session}`，适配器不会自动加 resume 参数 |
| 平台人格 / 核心记忆 | ⚠️ 仅在「不可续接」时由框架折进 prompt；配置了 `session_path` 后不会注入 |
| 上下文窗口 / 原生压缩 | ❌ 不读上限 / 阈值，不发 context 事件 |
| 技能 | ❌ `skills=False` |
| MCP | ❌ `mcp=False` |
| 权限模式 / 沙箱 | ❌ 仅 `cwd` 约束 |
| 平台安装 / 登录 | ❌ `provisioner=None`，可执行文件由用户自备 |

---

## 2. 元数据与能力

| 项 | 值 |
| --- | --- |
| `id` / `name` | `custom-cli` / `自定义 CLI` |
| `vendor` | 自定义 |
| `runtime` | `Runtime.CLI` |
| `executable` | `None`（由 `options.command` 决定） |
| `auto_provision` | `false` |
| `selectable` | `false` |
| `provisioner` | `None` |
| `logo` | `/icons/kernels/cli.svg`（单色遮罩） |

`Capabilities`：

```text
streaming=True  sessions=True  native_system_prompt=False  tools=True
mcp=False       permission_modes=False  working_directory=True
skills=False    recording_gateway=False
```

> `sessions=True` 是声明能力；实际是否真的续接取决于 `session_path` 与
> `args` 里有没有 `{session}`（见 §5）。

---

## 3. 运行协议

### 3.1 命令拼装

```text
<command> <args...>
```

- `command` 必填；为空直接抛
  `ValueError("自定义 CLI 智能体必须填写「可执行命令」")`，运行层转成 `error` 事件。
- `args` 为空时默认 `["-p", "{prompt}"]`。
- 占位符替换：

| 占位符 | 值 |
| --- | --- |
| `{prompt}` | 本轮提示词 |
| `{model}` | 模型名 |
| `{gateway}` | 网关地址 |
| `{api_key}` | 网关密钥 |
| `{workspace}` | 工作目录 |
| `{session}` | 会话 id |
| `{agent}` | 智能体名 |

未知占位符原样保留，不报错。

### 3.2 stdin 与提示词（重要）

```python
prompt_mode = ctx.option("prompt_mode") or "stdin"
stdin = None if any("{prompt}" in a for a in raw_args) else None
if prompt_mode == "stdin":
    stdin = ctx.prompt
elif not any("{prompt}" in a for a in raw_args):
    argv.append(ctx.prompt)
```

第一行是无效赋值（两个分支都是 `None`），实际行为是：

| 配置 | 结果 |
| --- | --- |
| `prompt_mode=stdin`（默认），默认 args `["-p","{prompt}"]` | **提示词同时出现在 argv 和 stdin** |
| `prompt_mode=stdin`，args 里也写了 `{prompt}` | 同样重复传 |
| `prompt_mode=arg`，args 里有 `{prompt}` | 只走 argv |
| `prompt_mode=arg`，args 里没有 `{prompt}` | argv 末尾追加提示词 |

**接入建议**：

- 若目标 CLI 从 stdin 读提示词：设 `prompt_mode=stdin`，并把 `args` 设为一个
  不含 `{prompt}` 的**非空**参数列表（例如 `["--json"]`）；不要留空，留空会回落到
  默认的 `["-p","{prompt}"]`，导致重复；
- 若目标 CLI 只认命令行位置参数：设 `prompt_mode=arg`，并在 `args` 末尾写 `{prompt}`；
- 不要把密钥写进 `{api_key}` 参数，优先用 `api_key_env`。

### 3.3 环境

`effective_env(ctx)` 只处理用户 `env`；随后：

- 若 `ctx.api_key` 且配置了 `api_key_env`，写入同名环境变量；
- 若 `ctx.gateway_url` 且配置了 `gateway_env`，写入同名环境变量。

不设置 `HOME`、不建隔离目录、不做技能 / MCP 物化。

---

## 4. 输出解析

### 4.1 纯文本模式

`output_format=text`（默认）：每个非空行发 `message.delta`，并保留换行。
无法解析工具调用、用量与会话。

### 4.2 JSONL 模式

`output_format=jsonl`：

| 配置 | 行为 |
| --- | --- |
| `session_path` | 从每条 JSON 取会话 id；变化时发 `session` |
| `tool_path` | 命中时发 `tool.call`；工具名取该路径，参数取父级 `args` 或顶层 `args` |
| `tool_result_path` | 命中时发 `tool.result`；也识别 `type=="tool_result"` |
| `usage_path` | `result` / `usage` / `turn.completed` / `done` 时取 dict → `usage` |
| `text_path` | 取文本；未配置则丢弃该行 |
| `delta_mode` | `true`（默认）每行是增量；`false` 每行是累计文本，适配器做差分 |

特殊处理：

- `type=="error"` 发 `error`；
- JSON 解析失败只进 debug 日志，不中断运行；
- 非字符串文本用 `flatten_content` 压平。

### 4.3 用量协议

`usage_style` 决定账本归一化协议：

| 值 | 协议 |
| --- | --- |
| `auto`（默认） | 按实际字段识别；有歧义时可能归为 unknown |
| `anthropic` | Anthropic Messages |
| `openai_chat` | OpenAI Chat Completions |
| `openai_responses` | OpenAI Responses |
| `gemini` | Gemini |
| `deepseek` | DeepSeek |

字段名有歧义时显式指定，别依赖 `auto`。

---

## 5. 会话与历史

`resume_supported(ctx)` 只看 `bool(ctx.option("session_path"))`。

- 配置了 `session_path`：框架认为可续接，**不再用 `transcript_prompt` 重放历史**。
  适配器也不会自动追加任何 resume 参数，必须由用户在 `args` 里写 `{session}`。
- 未配置 `session_path`：框架判定不可续接，把「人格 + 历史 + 新问题」拼进 `ctx.prompt`。
  此时平台人格与核心记忆能生效。

两种容易踩的坑：

1. **配了 `session_path` 但 args 没写 `{session}`**：框架以为在续接、实际没有，
   表现为「上下文丢失」；
2. **配了 `session_path` 后人格不注入**：因为框架不再走 `transcript_prompt`，
   而适配器自身完全不使用 `ctx.system_prompt`。

---

## 6. 记忆机制

| 层 | 现状 |
| --- | --- |
| 平台核心记忆 / 用户偏好 | ⚠️ 仅当框架走 `transcript_prompt`（未配置 `session_path`）时折进 prompt |
| 平台人格 | ⚠️ 同上；配置 `session_path` 后不会注入 |
| 内核原生记忆 | 取决于外部 CLI 自己；适配器不读 `AGENTS.md` / `CLAUDE.md`，不建记忆目录 |
| 知识库（Basic Memory） | ❌ `mcp=False`，不会挂载 |
| 跨对话记忆 | 取决于外部 CLI 的会话机制；平台不提供共享记忆目录 |

接入建议：

- 如果外部 CLI 有原生系统提示词参数，优先用 `args` 把人格 / 记忆文件路径传进去；
- 如果它只能从 stdin 读提示词，保持「未配置 `session_path`」让平台折历史，
  或自己在 `args` 里拼一个包含人格的包装脚本；
- 不要把核心记忆写进用户项目目录。

---

## 7. 上下文与压缩

- 不读 `ctx.context_limit_tokens` / `ctx.context_trigger_tokens`；
- 不发射 `context.usage` / `context.window` / `context.compacted`；
- 面板只能按内容估算；
- 平台压缩是唯一压缩；压缩后清 `session_id`，下一轮按 `transcript_prompt` 或
  `prior_context_prompt` 注入摘要。

---

## 8. 技能与 MCP

均为 **未接入**：

- `capabilities.skills=False`：没有 `skill_roots` / `skill_mount` / `skill_invocation`；
  平台不会扫描、不会物化技能。
- `capabilities.mcp=False`：没有 `discover_mcp_servers` / `mcp_mount`；
  外部 CLI 自带的 MCP 配置平台不扫描、不分配、不隔离。

若目标 CLI 支持技能 / MCP，且希望平台统一管理，应该写正式适配器
（参考 [`docs/cli/README.md`](README.md) 的「新增 CLI 适配器」清单）。

---

## 9. 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `command` | string（必填） | — | 可执行文件或绝对路径 |
| `args` | string_list | 空 → `["-p","{prompt}"]` | 支持 §3.1 的占位符 |
| `prompt_mode` | select | `stdin` | `stdin` / `arg` |
| `output_format` | select | `text` | `text` / `jsonl` |
| `text_path` | string（高级） | 空 | JSON 路径，如 `item.text` |
| `delta_mode` | boolean（高级） | `true` | 关闭表示每行是累计全文 |
| `session_path` | string（高级） | 空 | 如 `session_id` |
| `tool_path` | string（高级） | 空 | 如 `tool_call.name` |
| `tool_result_path` | string（高级） | 空 | 如 `tool_call.output` |
| `usage_path` | string（高级） | 空 | 如 `usage` |
| `usage_style` | select（高级） | `auto` | 账本协议 |
| `api_key_env` | string（高级） | 空 | 把密钥写进同名环境变量 |
| `gateway_env` | string（高级） | 空 | 把网关地址写进同名环境变量 |
| `env` | keyvalue（高级） | 空 | 子进程环境 |

---

## 10. 示例

### 10.1 纯文本 CLI

```jsonc
{
  "command": "my-agent",
  "args": ["--json"],
  "prompt_mode": "stdin",
  "output_format": "text"
}
```

### 10.2 JSONL + 会话 + 工具

```jsonc
{
  "command": "my-agent",
  "args": [
    "--output-format", "jsonl",
    "--model", "{model}",
    "--session", "{session}"
  ],
  "prompt_mode": "stdin",
  "output_format": "jsonl",
  "text_path": "item.text",
  "delta_mode": true,
  "session_path": "session_id",
  "tool_path": "tool_call.name",
  "tool_result_path": "tool_call.output",
  "usage_path": "usage",
  "usage_style": "openai_chat",
  "api_key_env": "MY_AGENT_API_KEY",
  "gateway_env": "MY_AGENT_BASE_URL"
}
```

### 10.3 命令行位置参数

```jsonc
{
  "command": "/opt/bin/my-agent",
  "args": ["--message", "{prompt}"],
  "prompt_mode": "arg",
  "output_format": "text"
}
```

---

## 11. 已知限制

1. **默认配置会重复传提示词**（argv 与 stdin 各一份）；按 §3.2 调整。
2. **不会自动追加 resume 参数**：续接完全靠 `{session}`。
3. **`session_path` 有值但 args 没用 `{session}`** → 框架误判可续接，历史不重放。
4. **配置 `session_path` 时人格不注入**：适配器不用 `ctx.system_prompt`。
5. **纯文本模式每行补 `\n`**：可能与原文换行叠加。
6. **`command` 为空直接抛错**：运行层会显示 `error`。
7. **未知占位符原样保留**：便于试错，但也可能把 `{foo}` 传给外部命令。
8. **无沙箱 / 权限 / 文件范围控制**：只有 `cwd` 约束。
9. **`{api_key}` 放 args 会进进程列表**：优先用 `api_key_env`。
10. **`availability()` 恒 True**：`executable=None`，安装页可能显示「已安装」，
    实际要跑一次连通性测试（`probe`）才知道命令是否可用。
11. **`auto_provision=False` / `selectable=False`**：只能显式创建或使用存量智能体。

---

## 12. 代码与测试

| 文件 | 作用 |
| --- | --- |
| `backend/app/agents/builtin/custom_cli.py` | 适配器 |
| `backend/tests/test_adapters.py` | 声明式 args、占位符、文本 / JSONL 解析 |
| `backend/tests/test_runner.py` | 超长 JSONL 行、进程退出后的收尾 |
| `backend/tests/test_usage_wiring.py` | `usage_style` → 协议映射 |
| `backend/tests/test_api.py` | 通用智能体校验（头像、归属、类型列表） |
| `backend/app/runtime/custom_kernels.py` | 自建 **OpenAI 兼容内核**（不是 custom-cli）的登记 |
