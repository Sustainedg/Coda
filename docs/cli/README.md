# CLI 接入总览

> 本目录集中说明平台如何接入各种 CLI / 进程内内核，以及每个内核在
> **记忆、上下文、技能、MCP** 四条线上的真实行为与边界。
> 单个内核的实现细节以对应适配器文件为准；本文只讲公共机制与对照关系。

---

## 1. 已接入的内核

| 文档 | 内核 id | 运行形态 | 一句话定位 |
| --- | --- | --- | --- |
| [`claude-code.md`](claude-code.md) | `claude-code` | CLI `claude` | 能力最完整：原生人格、技能、MCP、上下文压缩全接 |
| [`codex.md`](codex.md) | `codex` | CLI `codex`（app-server / exec） | JSON-RPC 常驻，窗口可信；app-server 人格注入有缺口 |
| [`deepseek-harness.md`](deepseek-harness.md) | `deepseek-harness` | CLI `dsh`（`sdk` JSON-RPC） | SDK 双向 JSON-RPC；AGENTS.md 原生人格，覆盖层做严格技能 / MCP 与原生压缩 |
| [`openai-harness.md`](openai-harness.md) | `openai-harness` | 进程内 HTTP | 任意 OpenAI 兼容端点；自带工具循环与 MCP 客户端 |
| [`antigravity-cli.md`](antigravity-cli.md) | `antigravity-cli` | CLI `agy` | 账号型；技能 / MCP 暂未接入 |
| [`codebuddy-cli.md`](codebuddy-cli.md) | `codebuddy-cli` | CLI `codebuddy` | Claude Code 同构；models.json 网关、多账号 |
| [`doubao-cli.md`](doubao-cli.md) | `doubao-cli` | CLI `doubao` | 扫码登录；HOME 隔离；无 MCP、无用量 |
| [`hermes-agent.md`](hermes-agent.md) | `hermes-agent` | CLI `hermes` | SOUL.md 人格；技能归属清单；MCP 写 YAML |
| [`custom-cli.md`](custom-cli.md) | `custom-cli` | 任意 CLI | 零代码声明式逃生舱；无技能 / MCP |
| [`qwen-code-cli.md`](qwen-code-cli.md) | `qwen-cli` | CLI `qwen` | HOME / USERPROFILE 双键隔离、设备码登录、Auto-Memory、技能与 MCP；自定义网关写 `settings.json` |
| [`pi.md`](pi.md) | `pi` | CLI `pi` | JSON 事件流、`--session-id` 续接；隔离家收口 `models.json` / 技能 / MCP；原生压缩 |
| [`openclaw.md`](openclaw.md) | `openclaw` | CLI `openclaw`（agent --local） | 一轮一进程、`--session-id` 续接、`--json` 收尾；`openclaw.json` 每轮重建，密钥只走 `${VAR}`（真实冒烟待做，见 `docs/计划任务/openclaw-接入方案.md`） |
| [`opencode.md`](opencode.md) | `opencode` | CLI `opencode`（run --standalone） | V2 一轮一进程、NDJSON、`--session` 续接；`XDG_*` + `OPENCODE_CONFIG_CONTENT` 零明文网关与策略收口（真机冒烟待做） |
| [`minimax-code-cli-plan.md`](minimax-code-cli-plan.md) | — | 方案（未落地） | mcode、数据目录、技能串味与 MCP 缺口 |

---

## 2. 能力对照表

### 2.1 运行与会话

| 内核 | 会话续接 | 人格注入 | 隔离变量 / 目录 |
| --- | --- | --- | --- |
| Claude Code | `--resume` | `--append-system-prompt` / `--system-prompt` | `CLAUDE_CONFIG_DIR` |
| Codex | `exec resume` / `thread/resume` | exec 折进 stdin；app-server 当前不下发 | `CODEX_HOME` |
| DeepSeek Harness | `session/resume`（只认 `session-` 前缀） | 写 `$DSH_HOME/AGENTS.md` | `DSH_HOME` / `DSH_AGENTS_HOME` |
| OpenAI Harness | 无服务端会话，DB 回放 | 每轮 `system` 消息 | 无（进程内） |
| Antigravity CLI | `--conversation` | 折进 stdin | 无（真实 `~/.gemini`） |
| CodeBuddy CLI | `--resume` | `--append-system-prompt` / `--system-prompt` | `CODEBUDDY_CONFIG_DIR` |
| 豆包 CLI | `--resume` | 折进 stdin | `HOME`（+ 平台维护 `XDG_DATA_HOME`） |
| Qwen Code | `--resume` | `--append-system-prompt` / `--system-prompt` | `HOME`（Windows 同时设 `USERPROFILE`） |
| Pi Agent | `--session-id` | `APPEND_SYSTEM.md` / `SYSTEM.md` | `PI_CODING_AGENT_DIR` |
| OpenCode V2 | `--session`（只认 `ses_` 前缀） | `persona.md`（`{file:...}` 正斜杠） | `XDG_CONFIG_HOME` / `XDG_DATA_HOME` / `XDG_STATE_HOME` / `XDG_CACHE_HOME` |
| OpenClaw | `--session-id`（首轮由隔离家路径派生） | `SOUL.md` / `AGENTS.md` / `IDENTITY.md`（平台写托管区） | `OPENCLAW_HOME` / `OPENCLAW_STATE_DIR` / `OPENCLAW_CONFIG_PATH` + `HOME` |
| Hermes | `--resume` | `SOUL.md` 或 `-q` 前置 | `HERMES_HOME` |
| Custom CLI | 仅 `{session}` 占位符 | 仅不可续接时框架折进 prompt | 无 |

### 2.2 记忆、上下文、技能、MCP

| 内核 | 平台核心记忆 | 内核原生记忆 | 知识库 MCP | 技能 | MCP | 窗口快照 | 原生压缩 |
| --- | :---: | --- | :---: | :---: | :---: | :---: | :---: |
| Claude Code | ✅ | `MEMORY.md`（按对话隔离，不跨会话） | ✅ | ✅ | ✅ | ✅ | ✅ |
| Codex | ⚠️ 仅 exec / transcript | `AGENTS.md`（内核读；平台不隔离） | ✅ | ✅ | ✅ | app-server ✅ | app-server ✅ |
| DeepSeek Harness | ✅ | `AGENTS.md`（平台写） | ✅ | ✅ | ✅（无 SSE） | ✅ | ✅ |
| OpenAI Harness | ✅ | 无 | ✅ | ✅（索引 + `read_skill`） | ✅（stdio / HTTP / SSE） | ✅ | ❌ |
| Antigravity CLI | ✅ | 未接入 | ❌ | ❌ | ❌ | ❌ | ❌ |
| CodeBuddy CLI | ✅ | 配置 / 会话随隔离目录 | ✅ | ✅ | ✅ | ✅ | ✅ |
| 豆包 CLI | ✅ | 无（`AGENTS.md` 会改用户项目，不写） | ❌ | ✅ | ❌ | ❌ | ❌ |
| Qwen Code | ✅ | Auto-Memory（`memories/`，按对话隔离） | ✅ | ✅ | ✅ | ✅ | ❌ |
| Pi Agent | ✅ | 无（会话 JSONL 随隔离家） | ✅ | ✅ | ✅ | ✅ | ✅ |
| OpenCode V2 | ✅ | 无（SQLite 会话随 `XDG_DATA_HOME`） | ⚠️ 待真机验 `{env:VAR}` | ✅ | ✅（无 SSE） | ✅（单步 `step_finish`） | ⚠️ 仅配置下发（无 `compact` 事件） |
| OpenClaw | ✅ | 无（`SOUL.md` 每轮按配置重建，不积累） | ✅ | ✅ | ✅ | ❌（P0 无 context 事件） | ❌ |
| Hermes | ✅ | `SOUL.md`（平台写） | ✅ | ✅ | ✅ | ❌ | ❌ |
| Custom CLI | ⚠️ 仅不可续接时 | 取决于外部 CLI | ❌ | ❌ | ❌ | ❌ | ❌ |

图例：✅ 支持；⚠️ 有条件；❌ 不接入 / 不上报。

---

## 3. 适配器契约

所有内核都走同一个插件层：

```python
@register_agent
class SomeAgent(AgentDefinition):
    id = "some-cli"
    name = "Some CLI"
    runtime = Runtime.CLI                # 或 Runtime.API
    executable = "some"
    capabilities = Capabilities(...)
    config_fields = (ConfigField(...), ...)

    def build_invocation(self, ctx) -> Invocation: ...   # CLI
    def parse_line(self, line, run): ...                 # CLI
    async def stream(self, ctx): ...                     # API
```

框架统一负责：

- 起子进程 / 发 HTTP、读流、超时、取消、脱敏；
- 把 `AgentContext` 交给适配器（网关、密钥、人格、历史、技能、MCP、工作目录）；
- 把适配器产出的规范化事件落库、推 SSE；
- 技能的编目 / 分配 / 物化，MCP 的编目 / 分配 / 物化。

适配器**不碰数据库、不写 HTTP、不做 UI**，也不为具体内核在 `runtime/` / `api/` / 前端开分支。
新增内核的完整步骤见 [`AGENTS.md`](../../AGENTS.md) §4.1；本文只列与文档相关的四条线。

---

## 4. 记忆机制

平台里的「记忆」是三层，不要混为一谈：

### 4.1 平台侧：核心记忆 / 用户偏好 / 人格

- 存储：`agent_profiles.core_memory`、`user_preferences`、`system_prompt`。
- 拼装：`app/persona.py:compose_system_prompt()`，顺序固定：

  ```text
  【核心记忆】
  【用户偏好】
  【知识库】（启用时）
  <人格>
  <凭据说明>
  ```

- 注入：随 `AgentContext.system_prompt` 交给适配器。
  - `native_system_prompt=True` 的内核：走自己的系统提示词参数 / 文件；
  - `native_system_prompt=False` 的内核：框架折进 prompt，或适配器自己拼。
- 作用域：**该智能体的所有对话、协作工单、IM 会话**，改了下轮生效。
- 软上限：每字段 4000 字符（超限只警告不拦截）；计入上下文估算，但不参与压缩折叠。

### 4.2 内核原生：文件型记忆 / 规则

各内核各回各家，没有通用格式：

| 内核 | 原生入口 | 平台是否接管 |
| --- | --- | --- |
| Claude Code | `CLAUDE.md`、auto-memory（`MEMORY.md`） | 不接管；记忆随 `CLAUDE_CONFIG_DIR` 按对话隔离，跨对话共享未实现 |
| Codex | `AGENTS.md` | 不接管；内核自己读工作目录 |
| DeepSeek Harness | `AGENTS.md` | 平台每轮写入 `$DSH_HOME/AGENTS.md` |
| Qwen Code | Auto-Memory（`<配置目录>/memories/`） | 不接管；因 `HOME` 按对话隔离，原生记忆默认不跨对话 |
| Hermes | `SOUL.md` | 平台按配置写入隔离家 |
| OpenClaw | `SOUL.md` / `IDENTITY.md` | 平台每轮写入隔离家托管区（人格随配置重建，不跨对话积累） |
| Antigravity / 豆包 / Custom | 无平台接管的原生记忆 | 不接管 |
| OpenAI Harness | 无 | 不适用 |

关键结论：

- **会话续接不等于跨会话记忆**。`session_id` 只保证同一条对话内的连续性；
  换对话 / 换工作目录 / 平台压缩后清 `session_id`，内核会话就重开。
- 平台核心记忆是**唯一稳定跨对话**的记忆层；内核原生记忆默认被「一对话一隔离目录」切碎。
- 需要跨对话知识时，优先启用 Basic Memory 知识库，而不是假设内核会共享记忆文件。

### 4.3 外挂：Basic Memory（知识库 MCP）

- 智能体开关：`memory_enabled` / `memory_mode`（`shared` / `private`）。
- 运行时由框架追加 `basic-memory` MCP server，不需要用户在 MCP 页手工分配。
- 只有 `capabilities.mcp=True` 的内核能开启；换到不支持 MCP 的内核时后端自动关闭。
- 项目名、工具名与调用约定由 `app/knowledge_base.notice` 注入提示词。
- 详见 [`docs/功能文档/记忆系统.md`](../功能文档/记忆系统.md)。

---

## 5. 上下文与压缩

### 5.1 两档计量

| 档 | 来源 | 适用 |
| --- | --- | --- |
| 内核快照（优先） | 适配器发 `context.usage`，取**单次请求**的输入 token | Claude Code、CodeBuddy、Qwen Code、Codex app-server、DeepSeek / OpenAI Harness |
| 内容估算（兜底） | CJK 1 字 ≈ 1 token，其余 4 字符 ≈ 1 token | Antigravity、豆包、Hermes、Custom CLI，以及快照失效时 |

- `result` 里的用量是**整轮累计**，不能当窗口占用。
- Anthropic 风格 `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`
  相加；OpenAI 风格 `prompt_tokens` 已含缓存，不重复加。
- 快照失效条件：会话被压缩 / 重置、@ 召唤轮、平台压缩之后、内核原生压缩之后。

### 5.2 平台压缩

- 触发：`prepare_run` / `regenerate_last` 前估算，达到阈值（默认 80%）就压。
- 策略：保留系统提示与最近若干轮（最多 8 条、最少 2 条），更早的折叠成摘要；
  原始消息一条不删。
- 压缩后**清 `session_id`**，下一轮用「摘要 + 最近若干轮」重开会话。
- 失败不打断本轮，沿用原始历史并提示「压缩失败」。

### 5.3 内核原生压缩

- 适配器解析内核的压缩信号，发 `context.compacted`；
- 平台把上限 / 阈值翻译成内核自己的配置：
  - Claude Code：`CLAUDE_CODE_AUTO_COMPACT_WINDOW` / `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`；
  - Codex：`-c model_context_window` / `-c model_auto_compact_token_limit`；
- 内核压缩在会话内完成，不清 `session_id`；平台用时间戳让压缩前的快照失效。
- 没有原生压缩的内核（Antigravity、豆包、Hermes、DeepSeek / OpenAI Harness、Custom）：
  **平台压缩是唯一压缩**。

逐内核对接细节见
[`docs/功能文档/上下文窗口与自动压缩.md`](../功能文档/上下文窗口与自动压缩.md) §6.1。

---

## 6. 技能

统一机制：**编目 → 分配 → 物化 → 隔离目录**。

1. **编目**：适配器用 `skill_roots()` 声明本机技能根，框架 `scan_skill_roots()` 只读扫描，
   写入 `skills` 表；
2. **分配**：`agent_skills` 是唯一事实源；未分配的技能绝不会生效（严格仅分配）；
3. **物化**：每轮把分配到的技能写进
   `<数据目录>/agent-homes/<对话 id>/<home_name>/skills/`，硬链接优先；
4. **隔离**：适配器在 `build_invocation()` / `stream()` 里把 `ctx.home_dir` 写进内核的
   配置目录环境变量（`CLAUDE_CONFIG_DIR`、`CODEX_HOME`、`DSH_HOME`、`HERMES_HOME`…）。

两种实现路线：

| 路线 | 适用 | 做法 |
| --- | --- | --- |
| 原生技能目录 | CLI 内核 | `skill_roots()` + `discover_skills()` + `skill_mount()`；用命令行 / 配置开关关闭内核自带技能与外部根 |
| 提示词索引 | 进程内内核 | `skill_prompt()` 生成 `<available_skills>`，再提供只读 `read_skill` 工具按需读取正文 |

边界：

- 能力只看 `Capabilities.skills`，不从「有没有技能根」推断；
- 声明 `skills=True` 必须实现 `skill_mount()`（有架构守卫测试）；
- 工作目录里用户自带的技能不会被平台删除，只在 `notes` 里提示「不在分配范围」；
- 技能市场安装目录单独列根，避免与用户技能同名覆盖。

详见 [`docs/功能文档/skills-mechanism.md`](../功能文档/skills-mechanism.md)。

---

## 7. MCP

与技能完全对称：**编目 → 分配 → 物化 → 严格仅分配**。

| 内核 | 落点 | 隔离手段 |
| --- | --- | --- |
| Claude Code | `home/mcp.json` | `--mcp-config <file> --strict-mcp-config` |
| CodeBuddy CLI | `home/mcp.json` | 同名旗标（协议同构） |
| Codex | `home/config.toml` 的 `[mcp_servers.*]` | 先剥掉本机表，再追加分配到的 |
| DeepSeek Harness | `home/coda-mcp.patch.yml` | `dsh-mcp-client` 覆盖层；旧 SSE 明确不支持 |
| Pi | `home/mcp.json` | `exposure=direct`；旧 SSE 明确不支持 |
| OpenCode V2 | `home/config/opencode/opencode.json` | `codemode: false` + `policies.mcp.use` 白名单；旧 SSE 明确不支持；必需 HTTP 用 `{env:VAR}` 零明文 |
| Qwen Code | `home/mcp.json` | `--allowed-mcp-server-names` 白名单；仅配置证据标未验证 |
| Hermes | `home/config.yaml` 的 `mcp_servers` | 整文件覆盖写 |
| OpenClaw | `home/openclaw.json` 的 `mcp.servers` + `mcp.json` 审计副本 | 整文件每轮重建 |
| OpenAI Harness | 不读配置；`home/mcp-servers.json` 只是无密钥清单 | `McpPool` 直接读 `ctx.mcp_servers`（stdio / HTTP / SSE） |
| Antigravity CLI | — | 未接入（`agy mcp` 落盘格式未确认） |
| 豆包 CLI | — | 未接入（二进制里没有本地 MCP 配置面） |
| Custom CLI | — | 未接入 |

公共约定：

- `AgentContext.mcp_servers` 是**本轮生效的服务器**，由框架解密后注入；
  `env` / `headers` 明文只允许出现在物化产物里，接口只回掩码；
- `home_name` 必须与 `skill_mount()` 一致：技能与 MCP 共用同一个「家」；
- 声明 `mcp=True` 必须实现 `mcp_mount()`（有架构守卫测试）；
- 能力三态只由适配器 `mcp_compatibility(transport, auth_mode)` 声明；共享 / 无鉴权未验证组合
  保留兼容尝试并告警，独立身份或必需项未知 / 不支持时整批拒绝；
- `McpMount.mounted_names` 上报实际挂载映射，框架写入前对照计划核实遗漏 / 多出 / 重名；
- 批量只读预览 `POST /api/mcp-servers/route-preview` 与 `AgentMcpBrief.route_preview` 共用
  `runtime/mcp_routing.py` 的纯决策与输出投影；
- 旧 SSE 本机桥接试点由 `CODA_MCP_SSE_BRIDGE` 控制（默认关闭），只对已验证的本机受管 HTTP
  入口声明开放；未验证的内核组合保持关闭；
- 平台内部任务进度卡 MCP（slug `coda-task-card`）由运行层按轮追加，
  不需要分配；支持 MCP 的内核都能用；
- 平台知识库（slug `basic-memory`）同样由运行层按智能体开关追加。
- 三类来源（平台通用 / 内核扫描 / 平台内置）与编辑语义见
  [`docs/架构/architecture.md`](../架构/architecture.md) §6。

可复现验证：`backend/.venv/bin/python scripts/verify_mcp_transports.py --json`
默认只跑项目内模拟服务与进程内客户端（stdio / Streamable HTTP JSON / Streamable HTTP SSE /
旧 SSE，另含诱饵服务）；显式加 `--kernel <id>` 时使用隔离 HOME / XDG / 工作目录与虚构环境，
缺少 CLI 或无法观察工具调用时报告为未执行。

---

## 8. 网关、密钥与鉴权

| 模式 | 适用范围 | 做法 |
| --- | --- | --- |
| 平台网关 | 有 API Key 的内核 | `AgentContext.gateway_url / api_key`，适配器写进环境变量或配置 |
| 本机登录 | 账号型内核（Antigravity、CodeBuddy 官方、豆包） | `gateway_id=null`，不注入密钥，CLI 读本机登录态 |
| 自带配置 | Codex 自定义 provider、CodeBuddy `models.json`、Qwen `settings.json` | 适配器把网关写进内核自己的配置形状 |
| 进程内 | OpenAI Harness | `Authorization: Bearer` 直连 `/chat/completions` |

红线：

- 明文密钥禁止入库、进日志、进 SSE、进接口响应；
- 凭据只以环境变量注入子进程，运行层逐条事件擦除；
- 不要把密钥放进命令行参数（会出现在进程列表）；用 `*_env` 字段。

---

## 9. 隔离目录

CLI 内核的技能 / MCP / 会话都落在：

```text
<数据目录>/agent-homes/<对话 id>/<home_name>/
```

- `home_name` 由适配器声明（`claude-home`、`codex-home`、`dsh-home`、`qwen-home`…）；
- 技能与 MCP 共用同一个家，顺序是「先物化技能定下 home_dir，再写 MCP」；
- 首次创建隔离家会清空 `session_id`（旧会话文件不在新家里）；
- 删除对话会删除对应隔离目录；
- 账号型内核的登录态**不跟隔离目录走**（Antigravity / CodeBuddy / 豆包各有真实 HOME
  或数据目录），适配器需要时用软链把真实数据接进来。

---

## 10. 新增一个 CLI 适配器

最短路径（详细契约见 [`AGENTS.md`](../../AGENTS.md) §4.1 / §4.6 / §4.11）：

1. 在 `backend/app/agents/builtin/` 新建模块，`@register_agent` 装饰子类；
2. 声明 `id / name / vendor / runtime / executable / capabilities / config_fields /
   provisioner / logo`；
3. 实现 `build_invocation()`（argv / env / cwd / stdin）与 `parse_line()`；
4. 如果要技能：声明 `skills=True`，实现 `skill_roots()` / `discover_skills()` /
   `skill_mount()` / `skill_invocation()`，并在 argv 或配置里关闭内核自带技能与外部根；
5. 如果要 MCP：声明 `mcp=True`，实现 `discover_mcp_servers()` / `mcp_mount()`；
6. 如果要上下文快照：在真实 wire 协议里找「单次请求输入 token」，发 `context.usage`；
   有原生压缩就发 `context.compacted`，有真实窗口就发 `context.window`；
7. 如果要人格 / 记忆：确认内核是原生系统提示词还是折进 prompt，并写清楚
   `native_system_prompt` 的真实行为；
8. 加测试：解析用真实样本，物化用临时目录，权限 / 隔离 / 密钥各一条；
9. 在 `docs/cli/README.md` 的能力表加一行，并新建 `docs/cli/<id>.md`。

---

## 11. 文档维护约定

- 本文的能力表是**跨内核对照**；单个内核的细节写在各自文档，避免复制粘贴两份。
- 代码是唯一事实来源。适配器改了能力 / 路径 / 事件，先改代码，再同步对应文档与本文表格。
- 「未实现 / 不支持」要明确写出来，不要用模糊措辞掩盖空白区。
- 计划中的内核（MiniMax）在文档标题与首段标明「尚未落地」。
