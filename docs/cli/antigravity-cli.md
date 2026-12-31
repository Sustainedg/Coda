# Antigravity CLI 接入说明

> 适配器：`backend/app/agents/builtin/antigravity_cli.py`
> 账号槽位：`backend/app/agents/builtin/antigravity_accounts.py`
> 登录助手：`backend/app/agents/builtin/antigravity_login.py`
> 可执行文件：`agy`；内核 id：`antigravity-cli`（旧 id `gemini-cli` 会自动迁移）。

Antigravity CLI 是 Google 的终端智能体。平台把它当**账号型 CLI 内核**接入：不注入 API Key，
不接管模型网关，靠本机 Google OAuth 登录态工作；支持多账号槽位存档/切换与账号池并发轮询；
会话通过 `--conversation` 续接，人格由平台拼进提示词，技能与 MCP 暂未接入。

---

## 1. 内核定位

| 维度 | 结论 |
| --- | --- |
| 运行方式 | 子进程 `agy`，逐行 JSON 输出 |
| 鉴权 | Google OAuth（账号登录），**没有 API Key / Base URL 注入缝** |
| 会话 | 内核侧持久会话，`--conversation <id>` 续接 |
| 原生人格 | **不支持**系统提示词旗标；平台把人格拼进 stdin |
| 技能 | **不接入**（`skills=False`） |
| MCP | **不接入**（`mcp=False`；`agy mcp` 的本地落盘格式尚未确认，不写假配置面） |
| 上下文快照 | 只有终态累计用量，**没有单次请求的窗口占用** |
| 原生压缩 | 不暴露 |

一句话：能聊天、能调工具、能续接，但**记忆与上下文完全靠平台层**，技能和 MCP 是明确的空白区。

---

## 2. 元数据与能力

```python
@register_agent
class AntigravityCliAgent(AgentDefinition):
    id = "antigravity-cli"
    name = "Antigravity CLI"
    vendor = "Google"
    runtime = Runtime.CLI
    executable = "agy"
    legacy_ids = ("gemini-cli",)
    protocol = "openai"
    usage_protocol = PROTOCOL_UNKNOWN
    api_key_env = None
    base_url_env = None
    default_gateway = None       # 不播种官方网关
    default_model = None
    docs_url = "https://antigravity.google/docs/cli-getting-started"
    logo = "/icons/kernels/antigravity.webp"
    logo_style = "image"
```

`Capabilities`：

| 字段 | 值 | 含义 |
| --- | --- | --- |
| `streaming` | `True` | 逐行 JSON 流 |
| `sessions` | `True` | `--conversation` 续接 |
| `native_system_prompt` | `False` | 人格折进 prompt |
| `tools` | `True` | 内核自带工具 |
| `mcp` | `False` | 不扫描 / 不物化 MCP |
| `permission_modes` | `True` | 四种审批模式 |
| `working_directory` | `True` | 每个对话独立工作目录 |
| `skills` | `False` | 不扫描 / 不物化技能 |
| `recording_gateway` | `False` | 没有可注入的 base_url |

---

## 3. 安装、更新与登录

### 3.1 平台代管命令

| 动作 | 命令 |
| --- | --- |
| 安装 | `bash -c "curl -fsSL https://antigravity.google/cli/install.sh \| bash"`，落到 `~/.local/bin/agy` |
| 更新 | `agy update`（内核自更新） |
| 卸载 | 删除 `~/.local/bin/agy` |
| 查最新版 | **没有**「查最新版」子命令，`latest_argv=[]`，界面不显示「检查更新」 |
| 登录 | `python3 antigravity_login.py` |

### 3.2 OAuth 登录链路与多账号槽位

`agy` v1.6+ 原生提供 `agy login --no-browser`，配合 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`
绕开系统密钥环（Keychain / Credential Manager / Secret Service），纯文件落盘。平台登录助手
在**全新的隔离临时主目录**里执行登录（避免被本机已有账号拦截）：

1. 助手先 POST `https://oauth2.googleapis.com/token` 探一次链路（HTTP 4xx/5xx 也算可达，
   避免浪费一次性授权码）；
2. 在隔离临时 `HOME` 下启动 `agy login --no-browser`（跨平台，Windows / Linux / macOS
   均无需伪终端；若旧版本不支持该子命令，POSIX 自动回落到 `ANTIGRAVITY_REMOTE_OOB_AUTH=1` + 伪终端）；
3. 抓到授权链接后同时输出 `AUTH_LINK=<url>` 与 `QR_IMAGE=<png路径>`；
4. 检测到输入提示后打印 `INPUT_PROMPT=<提示文本>`（支持无换行交互式提示），平台把用户提交的授权码或完整回调 URL 经 stdin 写回；
5. 登录成功后把临时主目录里的凭据原样存档到 `~/.gemini/antigravity-cli/platform-accounts/`
   （**不直接改写本机当前实时登录态**，切号统一经过框架的账号占用保护机制）。

约束：

- 授权码一次有效；网络类失败最多自动重跑 2 轮，`invalid_grant` 不重跑。
- 国内访问 Google 域名需要代理；安装、登录、运行三处都受影响。
- 二维码依赖 `segno`；缺失时只输出授权链接，登录流程不中断。

### 3.3 登录态探测、多账号切换与账号池隔离

`auth_status()` **同步、不联网、不启内核**：优先检查精确文件型凭据
`~/.gemini/antigravity-cli/antigravity-oauth-token-unified`（配合标记文件
`antigravity-oauth-token-unified-session`）与 `antigravity-oauth-token`，兼容旧式
小 `*.json` 兜底扫描；账号优先取 `id_token_email` / `email`，兜底解析 `id_token` JWT。

- **多账号槽位（`antigravity_accounts.py`）**：存档在 `~/.gemini/antigravity-cli/platform-accounts/`
  （`index.json` 仅存元数据，不含 token），支持 `activate_account()` / `remove_account()`，
  切换时同步维护 `antigravity-oauth-token-unified-session` 标记；共享索引读写受跨进程文件锁保护。
- **账号池并发（`AntigravityAccountProvider`）**：`materialize()` 为每次运行构造独立
  `fake-home`，写入目标槽位凭据并注入 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`、
  `AGY_UNIFIED_LOGIN=1/0`、`AGY_CLI_DISABLE_AUTO_UPDATE=1`；同时 `build_invocation()`
  自动附加 `--no-server`，避免不同账号误连同一个共享 local CLI server。账号池模式下
  `resume_supported(ctx)` 返回 `False`（走平台历史回放，避免临时目录删除后 `--conversation` 找不到会话）。
  运行结束后 `capture()` 在锁内重新校验磁盘当前槽位摘要与账号身份，按真 CAS 规则回写刷新后的 token。

---

## 4. 运行协议

### 4.1 精确 argv 顺序

```
agy
  --output-format stream-json
  [审批模式旗标]
  [--model <model>]
  [--conversation <session_id>]
  [--sandbox]
  [...extra_args]
  -p ""
```

审批模式映射：

| `approval_mode` | 旗标 |
| --- | --- |
| `yolo`（默认） | `--dangerously-skip-permissions` |
| `auto_edit` | `--mode accept-edits` |
| `plan` | `--mode plan` |
| `default` | 不追加（每次询问；非交互场景可能卡住） |

其它：

- `cwd = ctx.workspace_dir`。
- 提示词走 stdin；人格非空时实际 stdin 为 `system_prompt + "\n\n---\n\n" + prompt`。
- 环境变量只合并用户 `env`，再补 `CI=1`、`NO_COLOR=1`。
- **不设置 `HOME`、不写配置目录**：使用真实的 `~/.gemini/antigravity-cli`，
  登录态与内核会话在所有对话之间共享。
- `Invocation.files` 为空。

> `default_model=None` 使「模型等于默认值就跳过」的哨兵实际不生效：任何非空 `ctx.model`
> 都会传 `--model`。

### 4.2 事件解析

`parse_line()` 支持三类形状，容错优先：

| 输入 | 映射 |
| --- | --- |
| 任意事件里的 `session_id` / `conversation_id` | `session` |
| `init` / `start` / `session`，或 `system` + `subtype=init` | 记录模型并 `log`，不产正文 |
| `assistant` / `message` 的 `content[]`：`text` / `output_text` | `message.delta` |
| `tool_use` / `tool_call` / `tool` | `tool.call` |
| `tool_result` / `tool_output` | `tool.result` |
| `result` / `done` / `complete` / `finish` | `usage`（只保留 `*_tokens`、`total_tokens`、`duration_ms` 数值）；错误时 `error`；没发过正文时补发 `result` 文本 |
| 平铺 `message` / `assistant` / `response` / `delta` / `text` | `message.delta` |
| 未知事件 / 非 JSON | `log(..., "debug")` |

注意：

- 没有 `thinking.delta`。
- Gemini 风格的驼峰用量字段（如 `promptTokenCount`）会被过滤掉，**不要依赖它做计量**。
- `system` 的非 init 事件直接静默丢弃。

### 4.3 会话与历史

- 普通模式（非账号池）：首次看到 `session_id` / `conversation_id` 即发 `session` 事件，
  运行层把它写回对话；下一轮带 `--conversation <id>`，平台**不重放历史**。
- 账号池模式：每轮使用独立临时 `fake-home` 且不保留本地会话库，`resume_supported(ctx)`
  返回 `False`，框架不持久化临时会话 id、改用平台历史回放（切回普通模式时也不会误续接
  已被清理的临时会话）。
- 如果 `session_id` 为空（新对话、隔离目录首次创建等），框架把最近几轮**最终回复**
  拼进 `prompt`，建立新会话后下一轮恢复原生续接。

---

## 5. 记忆机制

| 层 | 现状 |
| --- | --- |
| 平台核心记忆 / 用户偏好 | **生效**：`persona.compose_system_prompt` 拼成 `ctx.system_prompt`，再折进 stdin 提示词 |
| 平台人格 | **生效**：同上，拼在用户提示前 |
| 知识库（Basic Memory） | **不可用**：`capabilities.mcp=False`，平台不会挂载 Basic Memory MCP |
| 内核原生记忆 | **未确认 / 未接入**：适配器不读 `AGENTS.md`、`CLAUDE.md` 或任何记忆目录 |
| 跨对话记忆 | 只有平台核心记忆 / 用户偏好；内核会话记忆被 `--conversation` 限制在单条对话 |

因此：**平台侧记忆每轮都会重新进入提示词；内核侧没有可共享的长期记忆。**
需要跨会话知识时，应换用支持 MCP 的内核，或让智能体通过工作目录里的文件自行记录
（这属于项目文件，不是平台记忆）。

---

## 6. 上下文与压缩

- **窗口快照：无。** 协议只在终态 `result` 给整轮累计用量，没有「单次请求输入 token」，
  适配器不发射 `context.usage`。
- **窗口大小：无。** 不发射 `context.window`。
- **原生压缩：无。** 不发射 `context.compacted`，也不读
  `ctx.context_limit_tokens` / `ctx.context_trigger_tokens`。
- 平台侧仍按内容估算上下文占用（`measured=false`），阈值判断与自动压缩照常工作；
  平台压缩会清空 `session_id`，下一轮以「摘要 + 最近若干轮」重新开始。

结论：**平台压缩是唯一压缩**，面板会显示「按内容估算」。

---

## 7. 技能

**未接入。**

- `capabilities.skills=False`。
- `skill_roots()` / `discover_skills()` / `skill_mount()` / `skill_invocation()` / `skill_prompt()`
  均未覆盖。
- 即使 `agy` 自身有技能机制，平台不扫描、不物化、不注入；技能页不会把该内核作为可分配目标。

---

## 8. MCP

**未接入。**

- `capabilities.mcp=False`。
- `discover_mcp_servers()` / `mcp_mount()` 均未覆盖。
- 原因：`agy mcp` 的本地配置落盘格式尚未确认。宁可不支持，也不写一个假的配置面。
- 后果：智能体从支持 MCP 的内核改成 Antigravity 时，内核专属 MCP 分配会被丢弃；
  只剩平台通用 MCP 的分配记录，但运行时也不会挂载。

---

## 9. 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `approval_mode` | select | `yolo` | `yolo` / `auto_edit` / `default` / `plan`，映射见 §4.1 |
| `sandbox` | boolean | `false` | `--sandbox`；使用内核自带沙箱，需本机支持 |
| `extra_args` | string_list | 空 | 原样追加到 argv（`-p ""` 之前） |
| `env` | keyvalue | 空 | 合并进子进程环境 |

---

## 10. 已知限制

1. **没有 API Key 链路**：官方 OAuth 是唯一路径，不能绑自定义网关。
2. **账号池暂不做原生会话持久化**：账号池并发模式使用 per-run 隔离 `fake-home`，多轮靠平台历史回放；普通模式仍使用宿主机 `~/.gemini/antigravity-cli` 下的登录态与会话。
3. **技能 / MCP 空白**：不要声明能力，否则架构守卫会要求不存在的 mount。
4. **上下文计量不可靠**：只有终态累计用量，且驼峰字段会被过滤；面板只能估算。
5. **跨平台登录与真机验证**：`agy` v1.6+ 支持 `agy login --no-browser`（Windows / Linux / macOS 均无需伪终端）；旧版本回落 OOB 流程仍仅限 POSIX。真实 Google OAuth 多账号与会话落盘行为待真机进一步确认。
6. **授权码有效期限制**：网络慢 / 代理不稳时容易失败，需要重试（旧版 OOB 窗口约 60 秒）。
7. **人格折进提示词**：人格越长，用户提示可用的窗口越小；与用户正文混在同一段 stdin 里。
8. **未知事件静默**：`system` 非 init 和非 JSON 输出只进 debug 日志，排障要看轨迹。

---

## 11. 代码与测试

| 文件 | 作用 |
| --- | --- |
| `backend/app/agents/builtin/antigravity_cli.py` | 适配器与 `AntigravityAccountProvider` |
| `backend/app/agents/builtin/antigravity_accounts.py` | 多账号槽位：存档 / 切换 / 删除 / CAS 回写 |
| `backend/app/agents/builtin/antigravity_login.py` | OAuth 跨平台登录助手（隔离临时 HOME + 自动存槽位） |
| `backend/tests/test_antigravity_accounts.py` | 账号槽位：存档、统一标记同步、切换、删除、索引容错 |
| `backend/tests/test_antigravity_account_provider.py` | 账号池隔离物化、并发槽位、CAS 回写、报错分类与 `--no-server` |
| `backend/tests/test_adapters.py` | argv、`--conversation`、stdin 人格、事件解析 |
| `backend/tests/test_provisioning_login_input.py` | 登录助手、凭据扫描、代理与重试 |
| `backend/tests/test_runtimes.py` | 官方脚本安装、无「查最新版」、登录脚本存在 |
| `backend/tests/test_gateways.py` | 不播种官方网关；`gemini-cli` 迁移 |
| `backend/tests/test_usage_wiring.py` | `usage_protocol=unknown` 的账本行为 |
