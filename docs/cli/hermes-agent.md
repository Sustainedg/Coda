# Hermes Agent 接入说明

> 适配器：`backend/app/agents/builtin/hermes_agent.py`
> 可执行文件：`hermes`；内核 id：`hermes-agent`。

Hermes 是 Nous Research 的自进化智能体。平台通过
`hermes chat --oneshot --format stream-json -q <prompt>` 子进程接入：
内核自己维护会话、工具循环与技能学习，平台负责网关、人格文件（`SOUL.md` 或提示词）
以及技能 / MCP 的隔离物化。

---

## 1. 元数据与能力

| 项 | 值 |
| --- | --- |
| `id` / `name` | `hermes-agent` / `Hermes Agent` |
| `vendor` | Nous Research |
| `runtime` | `Runtime.CLI` |
| `executable` | `hermes` |
| `protocol` | `openai` |
| `usage_protocol` | `unknown`（只上报 `usage.raw`） |
| `api_key_env` | `OPENROUTER_API_KEY` |
| `base_url_env` | **无**（Hermes 不读 `OPENROUTER_BASE_URL`） |
| `default_gateway` | `https://openrouter.ai/api/v1` |
| `default_model` | `anthropic/claude-sonnet-4.6` |
| `default_models` | `anthropic/claude-sonnet-4.6`、`anthropic/claude-haiku-4.6`、`openai/gpt-5.5`、`google/gemini-2.5-pro` |
| `default_auth_style` | `bearer` |
| `provisioner` | 官方安装脚本（`curl … | bash`） |
| `logo` | `/icons/kernels/hermes.webp`（真彩色） |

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
| 安装 | `sh -c "curl -fsSL https://hermes-agent.nousresearch.com/install.sh \| bash"` |
| 更新 | `hermes update --yes` |
| 卸载 | 删除 `${HERMES_INSTALL_DIR:-$HOME/.local/share/hermes-agent}` 与 `$HOME/.hermes` |
| 查最新版 | `hermes update --check`，用正则 `\bv(\d+\.\d+\.\d+)\b` 取版本号 |
| 登录 | 未声明；靠 API Key / 自定义供应商 |

> 卸载会删除 `~/.hermes`（配置、登录、技能全丢），执行前要确认。

---

## 3. 运行协议

### 3.1 argv 顺序

```text
hermes chat
  [--oneshot]                       # 默认 true
  --format stream-json
  [--model <model>]
  [--provider custom --base-url <gateway_url> --api-key <api_key>]
  # 或 [--provider <provider>]
  [--yolo | --safe-mode]
  [--toolsets <a,b,c>]
  [--resume <session_id>]
  [...extra_args]
  -q <prompt>
```

- 提示词走 **命令行参数 `-q`**，不是 stdin；受 argv 长度限制，内容会出现在进程参数里。
- `cwd = ctx.workspace_dir`；`Invocation.files` 不使用。
- `oneshot=False` 时可能进入交互式会话，非交互运行有挂住风险；平台默认开启 `oneshot`。

### 3.2 环境与隔离

| 变量 | 作用 |
| --- | --- |
| `OPENROUTER_API_KEY` | 官方 OpenRouter 链路密钥 |
| `HERMES_HOME` | 指向 `ctx.home_dir`（每对话隔离目录） |
| `HERMES_RUNTIME_DIR` | 指向**真实**的 `~/.hermes/tools`，避免隔离目录重建运行时 |

隔离处理：

- `HERMES_HOME` 指到隔离家后，真实 `~/.hermes` 里的配置、技能、记忆**不可见**；
- `_share_runtime()` 把真实 `~/.hermes/tools`、`~/.hermes/installs` 软链进隔离家；
- `_runtime_store()` 读 `~/.hermes/tools/facts.json` 的 `packages.python.entry`，
  校验真实 Python 路径存在后设置 `HERMES_RUNTIME_DIR`。这很关键：否则内核可能在
  隔离目录重写共享启动器，目录删除后所有 `hermes` 调用都会 `exec: not found`。

### 3.3 人格注入

`system_prompt_mode` 两档：

| 值 | 行为 |
| --- | --- |
| `prepend`（默认） | 把 `system_prompt + "\n\n---\n\n" + prompt` 放进 `-q` |
| `soul` | 写 `<home>/SOUL.md`，由内核从 `HERMES_HOME` 读取并注入系统提示词 |

旧配置值 `config` 被当作 `soul` 处理，避免人格被静默丢弃。

---

## 4. 事件解析

| 输入 | 平台事件 |
| --- | --- |
| `system` + `subtype=init` | 有非空 `session_id` 时发 `session`；有 `model` 时发一条 `log` |
| `text` | `message.delta`（不判断 role，不做去重） |
| `tool_use` | `tool.call`（`tool_call_id` / `id` / `tool_id`） |
| `tool_result` | `tool.result`（`output` / `result`，`is_error` / `error`） |
| `result` | 补发会话；`tokens` dict → `usage.raw` 原样；`error` → `error`；`exit_code` 非 0/130 → `error`；没发过正文时补发 `result.text` |
| `error` | `error` |
| 其它 | **静默丢弃** |

注意：

- 没有 `thinking.delta`、`context.usage`、`context.window`、`context.compacted`。
- `usage.raw` 保留 `input/output/total/cache_read/cache_write` 短字段，
  协议为 `unknown`，账本保持 pending / unknown。
- `exit_code=130` 视为用户中断，不报错。
- `init` 的 `session_id` 常为空，真正 id 在 `result` 补发；首轮 `result` 丢失时可能断会话。

---

## 5. 记忆机制

### 5.1 平台核心记忆 / 用户偏好（跨对话，生效）

`app/persona.py` 拼出 `ctx.system_prompt`（核心记忆 → 用户偏好 → 知识库 →
人格 → 凭据说明），随后按 `system_prompt_mode`：

- `prepend`：折进 `-q` 提示词；
- `soul`：写 `SOUL.md`，由内核原生注入。

因此平台记忆每轮都会重新进入，改记忆下一轮生效。

### 5.2 内核原生记忆 / 规则

- Hermes 从 `HERMES_HOME` 读取 `SOUL.md`；适配器没有额外的原生记忆目录配置。
- 隔离 `HERMES_HOME` 后，真实 `~/.hermes` 下的用户配置、技能、记忆**不进入本轮运行**；
  只有 `tools/installs` 被软链共享。
- 适配器不读 `AGENTS.md` / `CLAUDE.md`，也没有传 `--ignore-rules`；
  工作目录规则文件是否加载由内核默认行为决定。
- 跨对话的原生记忆：**没有平台级共享机制**；会话状态随隔离目录按对话切分。

### 5.3 知识库（Basic Memory MCP）

`capabilities.mcp=True`，启用知识库后平台追加 `basic-memory` server；
Hermes 从隔离 `config.yaml` 读到它，用 MCP 工具读写笔记。
详见 [`docs/功能文档/记忆系统.md`](../功能文档/记忆系统.md)。

---

## 6. 上下文与压缩

| 项 | 行为 |
| --- | --- |
| 窗口快照 | ❌ 不发射 `context.usage` |
| 真实窗口 | ❌ 不发射 `context.window` |
| 原生压缩 | ❌ 不暴露内部 context engine 的压缩 |
| 会话 | ✅ `--resume <session_id>`，会话随 `HERMES_HOME` 隔离 |
| 平台压缩 | 唯一压缩：折叠早期消息、清 `session_id`、下一轮注入摘要 |

- 面板显示「按内容估算」，`measured=false`。
- `stream-json` 只在终态 `result` 给整轮累计 token（`session_input_tokens` 是累计值），
  不能当窗口占用。
- 平台压缩是唯一压缩，长对话连续性由平台摘要保证。

---

## 7. 技能

能力声明 `skills=True`。

### 7.1 扫描根

| 根 | 来源 | 说明 |
| --- | --- | --- |
| `~/.hermes/skills` | `user` | 可安装；深度 2 |
| `~/.hermes/skills/.skillhub` | `market` | 技能市场安装目录 |

`discover_skills()` 在上述扫描结果上按**归属清单**重新归类：

- `.bundled_manifest`（每行 `name:hash`，v1 纯名字）里的技能 → `system`（内核自带）；
- `.curator_suppressed` 里的技能 → 也按 `system`；
- `.skillhub` 市场目录不参与该系统归类；
- 清单缺失时退回「全按用户技能」。

这是「自带与用户混放」内核的合规做法：**按归属清单认，不按目录猜**。

### 7.2 物化与严格仅分配

- `skill_mount()`：`SkillMount(home_name="hermes-home", skills_subdir="skills")`。
- 运行期 `HERMES_HOME=<home>`，框架只把分配到的技能物化到 `home/skills`。
- 取消分配后下一轮技能消失。
- `seed_skills()`：若 `~/.hermes/skills` 下没有任何 `SKILL.md`，执行
  `hermes --run-module tools.skills_sync`（300 秒超时，失败不影响安装），
  让内核把自带技能落盘；已有用户技能时不补。
- `skill_invocation()` / `skill_prompt()` 未覆盖：不统计技能调用，也不注入提示词索引。

---

## 8. MCP

### 8.1 扫描

`discover_mcp_servers()` 只读 `~/.hermes/config.yaml` 的 `mcp_servers` 块，
用 `parse_json_servers` 解析成 `McpServerSpec`；文件缺失 / 损坏 / 无 PyYAML 时返回空列表。
形状与 Claude Code 相同：`command/args/env` 或 `url/headers`。

### 8.2 物化

`mcp_mount()`：

```yaml
mcp_servers:
  <slug>:
    command: ...
    args: [...]
    env: {...}
  <http-slug>:
    type: http
    url: ...
    headers: {...}
```

- 用 `yaml.dump(default_flow_style=False, allow_unicode=True)` 序列化；
- 写 `home_name="hermes-home"` 的 `config.yaml`；
- **整文件覆盖写**：只含分配到的服务器，不携带真实 `~/.hermes` 里已发现的其它服务器；
- 即使零分配也会写一份 `mcp_servers: {}`，防止上一轮残留；
- 文件权限 0600，`env` / `headers` 明文由框架解密注入，不进提示词 / 事件 / 日志。
- 能力声明：目前只有配置写入证据，所有传输 / 认证组合均标 `unknown`（共享 / 无鉴权保留
  兼容尝试并提示未验证；独立身份拒绝）；`mounted_names` 从同一生成对象上报。

### 8.3 任务进度卡

`capabilities.mcp=True`，平台内部任务卡 MCP 会随 `config.yaml` 挂上；
`--yolo`（默认）保证工具调用自动批准。

---

## 9. 权限与工具

| 配置 | 行为 |
| --- | --- |
| `approval_mode=yolo`（默认） | `--yolo`，自动批准所有工具调用 |
| `approval_mode=safe` | `--safe-mode`，禁用个人配置 / 规则 / 插件 / MCP |
| `approval_mode=default` | 不带旗标，每次询问；非交互可能卡住 |
| `toolsets` | `--toolsets a,b,c`；留空用 Hermes 默认工具集 |

- 没有独立文件沙箱参数；工具可达范围由 Hermes 自身与工作目录决定。
- `safe` 会禁用 MCP，需要任务卡 / 知识库时不要选它。

---

## 10. 模型与鉴权

- 官方链路：OpenRouter，`default_gateway` + `OPENROUTER_API_KEY`；
  官方网关可播种，但平台不注入地址 / 密钥，由内核按自身配置处理。
- 自定义网关：**必须走命令行**
  `--provider custom --base-url <gateway_url> --api-key <api_key>`。
  `OPENROUTER_BASE_URL` 会被忽略（实测会拿网关密钥请求真 OpenRouter 导致 401）。
- 用户自选 provider：未绑网关时 `--provider <value>`。
- `auth_status` / 模型发现 / 多账号：均未实现。
- 记录网关：`recording_gateway=True`，即使没有 `base_url_env` 也可启用。

---

## 11. 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `approval_mode` | select | `yolo` | yolo / safe / default |
| `system_prompt_mode` | select | `prepend` | prepend / soul |
| `toolsets` | string_list | 空 | 逗号分隔；留空用内核默认 |
| `provider` | string | 空 | 未绑网关时生效 |
| `oneshot` | boolean | `true` | 回答后退出，不进入交互式会话 |
| `extra_args` | string_list（高级） | 空 | 追加到 `-q` 之前 |
| `env` | keyvalue（高级） | 空 | 子进程环境 |

---

## 12. 已知限制

1. **不读 `OPENROUTER_BASE_URL`**：自定义端点只能命令行传参。
2. **非交互必须 `--yolo`**：`default` 模式可能卡在授权提示。
3. **隔离 `HERMES_HOME` 会忽略真实 `~/.hermes` 配置**；`config.yaml` 每轮被整文件覆盖。
4. **`HERMES_RUNTIME_DIR` 必须锚定真实 `tools`**：否则共享启动器被重写，后续调用失败。
5. **`tools/installs` 软链失败只跳过**：内核会退化为在隔离家重装依赖（数百 MB、要联网）。
6. **提示词在 argv 里**：受长度限制，且进程列表可见。
7. **未知事件静默丢弃**：排障要靠原始 stdout 轨迹。
8. **`init` 的 session_id 常为空**：真正 id 在 `result`；首轮 result 丢失可能断会话。
9. **`usage_protocol=unknown`**：账本保持 pending，不做归一化。
10. **`exit_code=130` 不报错**：视为用户中断。
11. **卸载会删 `~/.hermes`**：配置、登录、技能全部丢失。
12. **Windows 无 `sh` 时安装 / 卸载失败**：命令显式用 `sh -c`。
13. **`safe` 模式禁用 MCP**：知识库 / 任务卡不可用。
14. **`oneshot=False` 可能挂住**：平台默认开启 oneshot。

---

## 13. 代码与测试

| 文件 | 作用 |
| --- | --- |
| `backend/app/agents/builtin/hermes_agent.py` | 适配器 |
| `backend/tests/test_adapters.py` | argv、网关、`--resume`、`--yolo`、人格、`HERMES_HOME`、运行时目录、事件解析 |
| `backend/tests/test_skills.py` | `.bundled_manifest` 归类、市场技能、curator 清单 |
| `backend/tests/test_gateway_binding.py` | 无 `base_url_env` 时记录网关仍可启用 |
| `backend/tests/test_usage_wiring.py` | `unknown` 协议的账本行为 |
| `backend/tests/test_runtimes.py` | 官方脚本安装 / 更新 / 卸载 / 版本探测 |
| `backend/tests/test_task_card_mcp.py` | 任务卡 MCP 支持内核列表 |
