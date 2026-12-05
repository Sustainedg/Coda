# OpenClaw 接入方案

> 状态：**P0 适配器已实现（2026-12-05）**。落地内容：`backend/app/agents/builtin/openclaw.py`
> （隔离家 / 配置合成 / bootstrap 人格 / 技能与 MCP 物化 / `--json` 收尾解析 / provisioner）+
> `backend/tests/test_openclaw_adapter.py`（21 例）+ 内核图标。**真实冒烟（§5.3，M0 spike）
> 尚未执行**——装上 OpenClaw 后按 §5.3 验证待实测项，再补真实样本进测试。
> 适用对象：要把 OpenClaw 接成 Coda 一等公民的工程师。
> 调研版本：**OpenClaw `2026.12.2`**（npm `openclaw`，2026-12-04 的 `latest`）。
> 事实基线：Coda 当前工作区。**代码是唯一事实来源**；本文与代码冲突时以代码为准。
>
> 相关文档：`AGENTS.md`（铁律与分层）、`docs/架构/architecture.md`（运行时序）、
> `docs/架构/usage-normalization.md`（用量口径）、`docs/cli/README.md`（跨内核能力对照）、
> `docs/计划任务/opencode-接入方案.md` 与 `docs/计划任务/pi-coding-agent-接入方案.md`（同类 CLI 样本）。
>
> 调研方式：OpenClaw 官方文档 + npm registry 元数据 + 与现有 CLI 内核的契约对照。
> **本文没有完成 OpenClaw 二进制的本机实测**（包解压后约 308 MB，调研环境网络受限）；
> 文中标「待实测」的条目，是 P0 开工第一步必须用 mock OpenAI 兼容网关验证的假设。
>
> **2026-12-05 二次核对**（官方文档逐条验证）：`--message-file` 已存在（P0 直接用）；
> `--timeout 0` 可禁用 CLI 截止；`${VAR}` 配置插值为官方特性（仅全大写，缺失保持未解析并告警）；
> `OPENCLAW_HOME` / `OPENCLAW_STATE_DIR` / `OPENCLAW_CONFIG_PATH` / `OPENCLAW_OFFLINE` 为官方记录变量，
> `OPENCLAW_SKIP_CHANNELS` 等未记录变量属内部实现、可能随时消失；`--session-id` 官方确认为
> 显式会话选择器；cwd 的 `.env` 会被读取（低信任、忽略 provider 凭据、不覆盖已有值）。

---

## 0. 一句话结论

**P0 新增一个内置 CLI 适配器 `openclaw`：每轮一个 `openclaw agent --local` 子进程，`--session-id` 续接，`--json` 取最终回复；用 `OPENCLAW_HOME` / `OPENCLAW_CONFIG_PATH` / `HOME` 把状态、配置、技能、MCP 全部收进「一对话一隔离家」；人格写 `SOUL.md`，网关与 agent 写 `openclaw.json`。**

这条路和现有 Claude Code / OpenCode / Pi 的接入骨架一致，**不需要改 `runtime/`、`api/`、前端表单**：

- 运行层已经有「CLI 子进程 + JSON 解析 + 逐条事件脱敏 + 取消 / 超时」；
- 技能 / MCP 已经有「编目 → 分配 → 物化 → 隔离目录」；
- 适配器只负责：声明元数据、拼 argv/env、写 OpenClaw 自己的配置与 bootstrap 文件、解析 `--json`。

P0 不接 Gateway WebSocket，也不要求用户先跑一个常驻 OpenClaw 服务；这两件事放 P1。
**P0 的代价是「没有 token 级流式、没有工具事件」**——`--json` 只在回合结束时给最终结果。
如果产品必须先看到打字机效果，就把 P1 的常驻 Gateway 提前，或先用 P0.5 的「非 `--json` 文本流」做过渡。

---

## 1. OpenClaw 是什么（调研结论）

### 1.1 定位

OpenClaw 是一个 **MIT 许可、可自托管、本地优先的个人 AI 助理网关**：

- 一侧接聊天渠道（WhatsApp / Telegram / Discord / Slack / Signal / iMessage / 飞书 / QQ / Matrix / LINE / Teams / 微信插件等）；
- 中间是 Gateway（WebSocket 控制面）+ Agent Loop（会话串行、工具循环、流式事件）；
- 另一侧接模型提供商、技能（`SKILL.md`）、MCP 服务器、插件、节点（macOS / iOS / Android / 无头 node）。

它和 Coda 的关系不是「谁替代谁」，而是两层不同的东西：

| | Coda | OpenClaw |
| --- | --- | --- |
| 核心 | 多内核编排、多用户、多智能体协作、统一密钥 | 单机个人助理、渠道接入、技能 / MCP 运行时 |
| 渠道 | Telegram / 飞书 / 钉钉 / 企业微信 / QQ / Discord / Slack / 微信个人号 | 更广：WhatsApp / Signal / iMessage / Matrix / LINE / Teams / Google Chat… |
| 内核 | Claude Code / Codex / OpenCode / Pi… | 自带 Pi 系 agent runtime，也可把外部 CLI 注册成 CLI backend |
| 协作 | 工单、办公室实况、@ 召唤 | 多 agent 配置，但没有 Coda 这套协作域 |
| 密钥 | 网关统一加密、只回掩码 | 本地配置文件 / 环境变量 / 登录态 |

所以「接入 OpenClaw」有四种完全不同的含义，必须先选路线。

### 1.2 版本与安装事实

| 项 | 事实 |
| --- | --- |
| npm 包 | `openclaw` |
| 调研版本 | `2026.12.2`（`latest`；另有 `extended-stable` / `beta` 标签） |
| bin | `openclaw.mjs`（命令名 `openclaw`） |
| Node engines | `>=24.16.0 <25 || >=26.1.0` |
| 包体积 | 解压后约 **307,863,563 字节（约 294 MiB / 308 MB）** |
| 官方安装 | `npm install -g openclaw@latest`（也支持 pnpm / bun / Docker） |
| Coda Docker | 运行阶段装的是 **Node v24.22.3**，满足 engines；源码 / 桌面端要单独检查 |
| 配置文件 | 默认 `~/.openclaw/openclaw.json`，JSON5 |
| 许可 | MIT |

> 注意：OpenClaw 的版本号是「日期型」（`2026.12.2`），不是语义化 `x.y.z`。
> 现有 `_VERSION_OUTPUT_RE` 能识别 `2026.12.2` / `OpenClaw CLI v2026.12.2`，
> 但适配器仍应做一次明确的版本门槛（建议 `>=2026.12`），避免把旧版 `agents.list` 配置当新版 `agents.entries` 用。

### 1.3 架构与扩展面

**Gateway（WebSocket 控制面）**

- 传输：WebSocket 文本帧，JSON。
- 第一帧必须是 `connect`；Gateway 先发 `connect.challenge`，客户端回 `connect` 请求，
  带 `minProtocol` / `maxProtocol`、`client`、`role`、`scopes`、`auth.token`，可选 `device` 签名。
- 帧形状：`{type:"req", id, method, params}` / `{type:"res", id, ok, payload|error}` /
  `{type:"event", event, payload, seq?, stateVersion?}`。
- 角色：`operator`（控制面）/ `node`（能力宿主）；operator scopes 含
  `operator.read` / `.write` / `.admin` / `.approvals` / `.pairing`。
- 关键方法：`agent`（立即返回 `{runId, acceptedAt}`）、`agent.wait`（等终态）、
  `send`（按渠道 / 账号 / 目标直接发消息，必须带 `idempotencyKey`）、`health`、`tools.catalog`。
- 关键事件流：`assistant`（文本增量）、`tool`（工具开始 / 更新 / 结束）、
  `lifecycle`（`start` / `finishing` / `end` / `error`）、`compaction`。

**Agent Loop**

- `agent` RPC 解析 `sessionKey` / `sessionId`，持久化会话元数据，立即返回 `runId`；
- 真正运行在 `agentCommand` → `runEmbeddedAgent`（Pi 系运行时）里；
- 每个 session key 串行，避免工具 / 历史竞争；
- 会话启动时加载技能快照、bootstrap 文件（`AGENTS.md` / `SOUL.md` / `TOOLS.md` / `IDENTITY.md` / `USER.md` / `MEMORY.md`）、
  拼系统提示，再进入模型推理与工具循环；
- 超时由 `agents.defaults.timeoutSeconds` 控制（默认 600 秒）。

**配置面（P0 真正要写的部分）**

- 模型提供商：`models.providers.<id>`，支持 `baseUrl`、`apiKey`、`api`
  （`openai-completions` / `openai-responses` / `anthropic-messages` / `google-generative-ai`）、
  `models[]`（`id` / `name` / `reasoning` / `input` / `contextWindow` / `maxTokens` / `cost`）；
- Agent：当前 schema 是 `agents.defaults.*` + `agents.entries.<id>.*`（旧版是 `agents.list[]`，
  `openclaw doctor --fix` 可迁移）；常用键：
  `workspace`、`cwd`、`model`、`identity`、`skills`、`tools`；
- 技能：`skills.allowBundled`、`skills.load.extraDirs`、`skills.load.watch`、`skills.entries`；
  内置技能根包括 `~/.openclaw/skills`、`~/.agents/skills`、工作区 `skills/`；
  `agents.entries.<id>.skills` 是**最终白名单**，`[]` 表示一个都不给；
- MCP：`mcp.servers.<name>`，stdio 用 `{type:"stdio", command, args, cwd, env, trust}`，
  远程用 `{url, transport:"streamable-http"|"sse", headers, auth}`；
- 工具执行：`tools.exec.mode`（`deny` / `allowlist` / `ask` / `auto` / `full`）、
  `tools.exec.host`（`sandbox` / `gateway` / `node`）、`tools.exec.ask`；
  **无头 / 无审批 UI 时 `askFallback` 默认 `deny`**，这是 P0 必须显式处理的坑；
- bootstrap：`agents.defaults.skipBootstrap`、`bootstrapMaxChars`（默认单文件 20,000 字符）、
  `bootstrapTotalMaxChars`；`agents.entries.<id>.cwd` 可以让「bootstrap / 技能留在托管工作区，
  工具跑在真实项目目录」。

**插件 / 反向接入面**

- `registerCliBackend(...)`：把一个本地 CLI 注册成 OpenClaw 的「CLI backend」，模型引用形如
  `coda-cli/<model>`；这是「OpenClaw 渠道 → Coda 智能体」最干净的插槽；
- `registerTool(...)`：给 OpenClaw agent 注册工具；
- `registerChannel(...)`：注册新的聊天渠道；
- `registerGatewayMethod(...)` / `registerCommand(...)` / hooks：控制面、斜杠命令、生命周期钩子。

### 1.4 与 Coda 的互补点

- **Coda 缺的渠道**：WhatsApp、Signal、iMessage、Matrix、LINE、Teams、Google Chat、SMS…
- **OpenClaw 缺的平台能力**：多用户鉴权、技能市场、MCP 编目 / 严格分配、协作工单、统一网关与用量账本。
- **共同点**：都支持 `SKILL.md`、MCP、模型网关、多会话。

这决定了推荐路线：**先把 OpenClaw 当 Coda 的内核（P0），再按需要做渠道 / 反向接入（P2）**。

---

## 2. 四条接入路线与选择

| 路线 | 做法 | 用户得到什么 | 改动面 | 建议 |
| --- | --- | --- | --- | --- |
| **A. OpenClaw 作为 Coda 内核** | 新增 `openclaw` CLI 适配器 | 在 Coda 的对话 / IM / 协作里使用 OpenClaw agent | 1 个适配器 + 测试 + 图标 | **P0，推荐** |
| B. Coda 作为 OpenClaw 的 CLI backend | 写 `coda-cli` 垫片 + OpenClaw 插件 `registerCliBackend` | OpenClaw 的 WhatsApp / Signal / iMessage 等渠道由 Coda agent 回复 | Coda 无头 API + 垫片 + OpenClaw 插件 | P2 |
| C. OpenClaw 渠道作为 Coda IM 平台 | Coda 新增 `im/platforms/openclaw.py`，连 Gateway WS | Coda 用户可绑定 OpenClaw 渠道 | IM 适配器 + 配对 / 路由 | P2 |
| D. 双向 MCP | Coda 暴露 `coda_ask` MCP 工具；OpenClaw 配 `mcp.servers.coda` | OpenClaw agent 可把任务转交 Coda | 1 个 MCP 工具 | P2，成本最低 |

**为什么 P0 不选 B/C？**

- B/C 都要求 OpenClaw 常驻 Gateway、渠道登录、消息回环去重；P0 直接做会把「内核接入」和「渠道桥」两件事绑死。
- D 很便宜，但它是「OpenClaw 调 Coda」，不是「Coda 用 OpenClaw」，不能替代内核接入。
- A 复用 Coda 现有 CLI 内核骨架，风险最小，能先把「OpenClaw agent 到底好不好用」验证掉。

---

## 3. P0：内置 CLI 适配器 `openclaw`

### 3.1 适配器元数据

```python
@register_agent
class OpenClawAgent(AgentDefinition):
    id = "openclaw"
    name = "OpenClaw"
    vendor = "OpenClaw"
    description = "自托管个人 AI 助理：渠道、技能、MCP 与工具循环"
    runtime = Runtime.CLI
    executable = "openclaw"
    logo = "/icons/kernels/openclaw.webp"   # 或 24×24 单色 SVG + logo_style="mask"
    logo_style = "image"
    docs_url = "https://docs.openclaw.ai/"
    auto_provision = False                  # 没有「官方网关」，不能在首启凭空播种
    selectable = True
    protocol = "openai"
    default_gateway = None
    default_model = None
    usage_protocol = None                   # P0 不猜 OpenClaw 的 usage 形状；靠记录网关
    capabilities = Capabilities(
        streaming=False,          # --json 只有最终结果
        sessions=True,            # --session-id
        native_system_prompt=True,# SOUL.md / bootstrap 文件
        tools=False,              # P0 没有 tool 事件
        mcp=True,
        permission_modes=True,    # exec_mode
        working_directory=True,
        skills=True,
    recording_gateway=True,   # provider baseUrl/apiKey 可注入
)
# 密钥环境变量建议按 pi.py 的模式显式声明，框架据此把解密后的网关密钥合并进子进程 env：
#     api_key_env = "CODA_OPENCLAW_API_KEY"
# 适配器在 build_invocation() 里不要自己再写一遍 ctx.api_key（以框架合并为准，网关/适配器同名变量适配器优先）。
```

**为什么 `auto_provision = False`？**
OpenClaw 没有 Coda 能自动播种的「官方模型网关」。首启自动建一个没有可用模型 / 密钥的智能体，
用户点进去只会看到 401。让它作为「可选内核」出现在新建下拉里，由用户先选一个 Coda 网关即可。

### 3.2 隔离目录与目录布局

复用框架的「一对话一个隔离家」：

```text
<data>/agent-homes/<conversation-id>/openclaw-home/
├── openclaw.json              # 每轮重建：provider / agent / skills / mcp
├── mcp.json                   # MCP 物化副本（便于排障 / 测试）
├── workspace/                 # OpenClaw 的“托管工作区”
│   ├── SOUL.md                # 人格 / 核心记忆 / 用户偏好
│   ├── AGENTS.md              # Coda 运行约定（短）
│   ├── IDENTITY.md            # 名字 / emoji
│   └── skills/<slug>/...      # 分配到的技能（SkillMount 物化）
└── .openclaw/                 # 会话 / 登录态 / 状态
```

关键环境变量（`build_invocation()` 里写）：

```bash
HOME=<home>                         # 隔离 ~/.agents/skills 等
USERPROFILE=<home>                  # Windows 上 Node 的 os.homedir()
OPENCLAW_HOME=<home>                # OpenClaw 内部路径默认值
OPENCLAW_STATE_DIR=<home>/.openclaw
OPENCLAW_CONFIG_PATH=<home>/openclaw.json
OPENCLAW_SKIP_CHANNELS=1            # 不启动任何渠道（未记录变量，best-effort）
OPENCLAW_NO_RESPAWN=1               # 同上，未记录
OPENCLAW_DISABLE_BONJOUR=1          # 同上，未记录
OPENCLAW_EXEC_SHELL_SNAPSHOT=0      # 同上，未记录
OPENCLAW_NO_AUTO_UPDATE=1           # 同上，未记录
OPENCLAW_OFFLINE=1                  # 官方记录：阻止下载 fd / ripgrep 辅助二进制
OPENCLAW_LOG_LEVEL=error            # 官方记录：覆盖文件与控制台日志级别
CODA_OPENCLAW_API_KEY=<ctx.api_key> # 只进环境，不进配置文件
```

> `HOME` / `USERPROFILE` 是严格隔离的关键：OpenClaw 的内置技能根包含 `~/.agents/skills`，
> 只设 `OPENCLAW_HOME` 挡不住它。框架的 `SkillMount` 已经把技能写进
> `<home>/workspace/skills`，再把 `HOME` 指过去，才不会把用户个人技能带进一次运行。
> （官方文档确认 `OPENCLAW_HOME` 的优先级是 `OPENCLAW_HOME` > `$HOME` > `USERPROFILE`，
> 三个都设上，任何一层都不依赖用户真实家目录。）

> **cwd 的 `.env` 会被读取**：OpenClaw 按「进程环境 → cwd `.env` → 全局 `.env` → 配置 env 块」
> 的优先级收集环境变量，且**不覆盖已有值**。Coda 把 cwd 指向用户项目目录，项目里若有 `.env`
> 会进入子进程环境（官方已按低信任处理：忽略 provider 凭据与受保护的运行时控制项）。
> 这不影响 Coda 注入的 `CODA_OPENCLAW_API_KEY`（进程环境优先），但要写进方案说明，
> 排障时知道这个来源的存在。未记录的 `OPENCLAW_*` 变量按官方口径是内部实现细节、可能随时
> 消失——适配器把它们当 best-effort，某条失效不应导致运行失败。

### 3.3 配置合成：`openclaw.json`

P0 每轮在 `build_invocation()` 里重建（此时记录网关已经替换完，`ctx.gateway_url` 是最终地址）：

```json5
{
  gateway: { mode: "local" },
  models: {
    mode: "merge",
    providers: {
      coda: {
        baseUrl: "https://gateway.example.com/v1",
        apiKey: "${CODA_OPENCLAW_API_KEY}",
        api: "openai-completions",
        models: [{
          id: "gpt-4o",
          name: "gpt-4o",
          reasoning: false,
          input: ["text"],
          contextWindow: 128000,
          maxTokens: 8192,
          cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }
        }]
      }
    }
  },
  agents: {
    defaults: {
      workspace: "<home>/workspace",
      skipBootstrap: true,
      bootstrapMaxChars: 40000,
      skills: ["assigned-skill"]
    },
    entries: {
      coda: {
        workspace: "<home>/workspace",
        cwd: "<ctx.workspace_dir>",          // 工具真正读写的工作目录
        model: { primary: "coda/gpt-4o" },
        identity: { name: "<智能体名>", theme: "Coda 智能体", emoji: "🐝" },
        skills: ["assigned-skill"],
        tools: {
          exec: { mode: "deny", host: "gateway", ask: "off" }
        }
      }
    }
  },
  skills: {
    allowBundled: [],
    load: { extraDirs: [], watch: false }
  },
  mcp: {
    servers: {
      "basic-memory": {
        type: "stdio",
        command: "python",
        args: ["-m", "basic_memory", "mcp"],
        env: { "BASIC_MEMORY_PROJECT": "agent-shared" },
        cwd: "<ctx.workspace_dir>",
        trust: "trusted"
      }
    }
  }
}
```

逐项说明：

| 配置 | 作用 | 注意 |
| --- | --- | --- |
| `gateway.mode: "local"` | 明确本地嵌入运行 | `--local` 已经强制本地，双保险 |
| `models.providers.coda` | 把 Coda 网关伪装成 OpenClaw 自定义 provider | `baseUrl` 随记录网关变化，必须每轮重建 |
| `apiKey: "${CODA_OPENCLAW_API_KEY}"` | 密钥只从环境取 | 官方特性：配置字符串支持 `${VAR}` 插值，只匹配全大写 `[A-Z_][A-Z0-9_]*`；**变量缺失时保持未解析并告警、值对消费方不可用**（这本身就是一个可依赖的失败信号） |
| `api` | 上游协议 | 默认 `openai-completions`；Anthropic / Gemini 网关需在字段里选 |
| `agents.entries.coda.workspace` | bootstrap / 技能 / 记忆的托管区 | 不要指向用户项目，避免 `SOUL.md` 污染 |
| `agents.entries.coda.cwd` | 工具实际工作目录 | 指向 `ctx.workspace_dir`，这样「人格在托管区、代码在项目里」 |
| `agents.entries.coda.skills` | 最终技能白名单 | `[]` = 一个都不给；只写分配到的 slug |
| `skills.allowBundled: []` | 关闭 OpenClaw 自带技能 | 严格仅分配 |
| `skills.load.extraDirs: []` | 不扫描额外面 | 托管区已由 `SkillMount` 写入 |
| `skills.load.watch: false` | 不启动文件监听 | 每轮短命进程没必要 |
| `mcp.servers` | 只写分配到的 MCP | 与 `ctx.mcp_servers` 一一对应 |
| `tools.exec.mode` | 无头工具执行策略 | 默认 `deny`；要执行命令必须显式改 `full` / `allowlist` |

**模型 API 的选择**：`AgentContext` 目前没有 `gateway.protocol` 字段，适配器无法自动知道网关是
OpenAI / Anthropic / Gemini。P0 用 `ConfigField("model_api", ...)` 让用户选，默认
`openai-completions`；若后续要自动，给 `AgentContext` 增加 `gateway_protocol` 是更干净的做法
（属于核心契约变更，单独评审）。

**模型 id**：OpenClaw 的模型引用是 `provider/model`。如果 Coda 的模型名本身含 `/`，
`coda/<model>` 仍应按第一个 `/` 切分；P0 先用一个真实模型验证，不通过就做 `id` 映射表。

### 3.4 人格注入

OpenClaw 的系统提示由它自己拼：基础提示 + 技能提示 + bootstrap 文件 + 每次运行的覆盖。
官方推荐的人格入口是工作区的 bootstrap 文件，不是 `agents.*.systemPrompt`：

| 文件 | 内容 | 是否每轮加载 |
| --- | --- | --- |
| `SOUL.md` | 人格、边界、语气、价值观 | 文档口径不一：有的写「每轮」，有的写「新会话首轮」——待实测 |
| `AGENTS.md` | 运行约定 / 启动流程 | 每轮 |
| `IDENTITY.md` | 名字、风格、emoji、自我介绍 | 每轮 |
| `USER.md` | 用户画像 / 偏好 | 仅 main session |
| `MEMORY.md` | 长期记忆 | 仅 main session |

P0 做法：

- `SOUL.md` ← `ctx.system_prompt`（已含核心记忆、用户偏好、知识库提示、人格、凭据说明）；
- `AGENTS.md` ← 一段固定的「Coda 运行约定」：只读 `SOUL.md` 的人格、不要修改 `openclaw.json`、
  工具在 `cwd` 内工作、不要尝试登录渠道；
- `IDENTITY.md` ← 智能体名 / emoji；
- 不写 `USER.md` / `MEMORY.md`，跨对话记忆交给平台核心记忆与 Basic Memory MCP；
- 单文件默认 20,000 字符上限，超长时按段落截断并在 `log` 事件里明确告知；
  需要更长时把 `bootstrapMaxChars` 调到 40,000（配置项），不要无限放大。

**风险**：如果当前版本只在「新会话首轮」注入 `SOUL.md`，用户改人格后旧会话不会立刻生效。
P0 先接受「改人格后新会话生效」，并在测试里验证；要立刻生效，P1 用 `before_agent_start`
的 `prependContext` 或重启会话。

### 3.5 技能：严格仅分配

```python
def skill_mount(self, ctx: AgentContext) -> SkillMount:
    return SkillMount(
        home_name="openclaw-home",
        skills_subdir="workspace/skills",
        notes=[],
    )
```

- `SkillMount` 把分配到的技能物化到 `<home>/workspace/skills/<slug>/`；
- 配置里 `agents.entries.coda.skills = [slug...]`，这是**最终白名单**；
- `skills.allowBundled = []` 关掉自带技能；
- `skills.load.extraDirs = []`，`watch = false`；
- `HOME` / `OPENCLAW_HOME` 隔离 `~/.openclaw/skills` 与 `~/.agents/skills`；
- 工作区里如果本来有 `skills/`，因为 `agents.entries.coda.skills` 是最终白名单，
  未分配的不会被模型看到；`SkillMount` 的 notes 可以提示用户。

**编目**：`skill_roots()` 返回 OpenClaw 的全局技能根（`~/.openclaw/skills`、`~/.agents/skills`），
`discover_skills()` 用 `scan_skill_roots()` 只读扫描；运行时不从这里加载，只用于「技能」页展示。
`skill_invocation()` P0 返回 `None`，不统计技能调用；P1 解析 `tool` 事件后再补。

### 3.6 MCP：只写分配到的服务器

`mcp_mount()` 写一份 `mcp.json` 作为审计副本：

```python
def mcp_mount(self, ctx: AgentContext) -> McpMount:
    servers = {}
    for spec in ctx.mcp_servers:
        if spec.transport == "stdio":
            servers[spec.slug] = {
                "type": "stdio",
                "command": spec.command or "",
                "args": list(spec.args),
                "env": dict(spec.env),
                "cwd": ctx.workspace_dir or "",
                "trust": "trusted",
            }
        else:
            servers[spec.slug] = {
                "url": spec.url or "",
                "transport": "streamable-http" if spec.transport == "http" else "sse",
                "headers": dict(spec.headers),
            }
    return McpMount(
        home_name="openclaw-home",
        files={"mcp.json": json.dumps({"servers": servers}, ensure_ascii=False, indent=2)},
    )
```

`build_invocation()` 再把同一份 `servers` 写进 `openclaw.json` 的 `mcp.servers`。
**必须用 `ctx.mcp_servers`，不要读 `mcp.json`**：任务卡 / 知识库是框架在本轮动态追加的，
`mcp.json` 只是物化结果，`ctx` 才是最终事实。

MCP 隔离边界：

- 只写 `openclaw.json` 的 `mcp.servers`；不把本机 `~/.openclaw/openclaw.json` 带进来；
- `HOME` 隔离后，OpenClaw 读不到用户全局 MCP；
- 任务卡 MCP（`CODA_TASK_CARD_MCP=1` 时）会作为 `ctx.mcp_servers` 的一员自动出现；
- `openclaw mcp status --verbose` / `openclaw mcp doctor` 可用于排障；
- `discover_mcp_servers()` 需要自定义解析：OpenClaw 的键是 `mcp.servers`，不是
  `mcpServers`；不要直接复用 `parse_json_servers(key="mcpServers")`。

### 3.7 会话：`--session-id` 一对话一条

- 首轮：适配器生成 `coda-<uuid4>`，作为 `--session-id` 传入；OpenClaw 在指定 agent 下创建可恢复会话；
- 解析 `--json` 里的 `sessionId`，用 `session(...)` 事件写回 Coda；后续轮次直接用 `ctx.session_id`；
- 若 OpenClaw 返回的 `sessionId` 与传入的不同，以返回值为准（下一轮用它续接）；
- 会话文件在 `<home>/.openclaw/` 下，随隔离家持久化；
- Coda 的 `note_fresh_home` 会在隔离家重建时清掉 `session_id`，与现有内核行为一致。

> 官方 CLI 文档已确认 `--session-id` 是显式会话选择器（与 `--to` / `--session-key` / `--agent`
> 并列，「至少传入一个会话选择器」），用法成立。仍待实测的是 `--local` 模式下 ID 不存在时
> 是否自动创建可恢复会话（官方文档说 CLI 不预读会话元数据，ID 由 Gateway 创建；`--local`
> 走嵌入运行时，需要一次 spike 确认）。若不支持，降级为「首轮不传 `--session-id`，从 `--json`
> 取回 `sessionId`」，但要解决「`--agent` 默认 main session 会被多条对话共用」的问题——
> 这是 P0 的阻塞项。

### 3.8 启动命令

```bash
openclaw agent \
  --local \
  --agent coda \
  --session-id <session-id> \
  --message-file <home>/prompt.txt \
  --json \
  --timeout 0 \
  --thinking off \
  --verbose off
```

- `--local`：强制嵌入运行时，不连 Gateway，不启动渠道；
- `--agent coda`：使用配置里的 `agents.entries.coda`；
- `--message-file`：官方已支持的选项（`-m, --message-file`，UTF-8 文件），**P0 直接用它传 prompt**
  ——文件写进隔离家（`<home>/prompt.txt`，每轮覆盖），彻底绕开 argv 的 `ARG_MAX` 限制，
  历史回放再长也不受影响；旧方案的「超长 prompt 报错」逻辑不再需要；
- `--json`：结构化输出；P0 只在结束时拿到最终结果；
- `--timeout 0`：官方语义是禁用 CLI 的总截止时间。**不要照抄官方默认 600**——Coda 的取消 /
  超时由运行层统一负责（铁律 10：普通对话默认不限时），在 OpenClaw 里再写一个 600 秒截止
  会造出两个互不相认的超时；如需内核级限时，作为 `ConfigField` 暴露、默认 `0`；
- `--thinking` / `--verbose`：映射 `ConfigField`（`--verbose` 官方取值 `on|full|off`）；
- `extra_args` 追加在最后，便于用户透传新参数。

### 3.9 `--json` 解析与事件映射

输出有两种已见形态（不同版本 / 调用方）：

```json
{
  "ok": true,
  "runId": "run_...",
  "origin": "gateway",
  "result": {
    "payloads": [{ "text": "最终回复" }],
    "meta": {
      "agentMeta": { "provider": "coda", "model": "gpt-4o" },
      "durationMs": 1234,
      "executionTrace": { "fallbackUsed": false }
    }
  }
}
```

```json
{
  "text": "最终回复",
  "media": [],
  "sessionId": "coda-...",
  "runId": "run_...",
  "agentId": "coda",
  "model": "coda/gpt-4o"
}
```

P0 解析策略：

1. `parse_line()` 只把 stdout 行追加到 `run.state["stdout"]`，不即时解析；
2. `finish()` 从缓冲区里提取最后一个完整 JSON 对象（允许前面有日志行）；
3. 同时兼容 `result.payloads[*].text` 与顶层 `text`；
4. `ok == false` 或存在 `error` 时产出 `error`；**不要只看退出码**——文档明确说失败可能以 exit 0 返回；
5. `sessionId` / `session_id` → `session(...)`；
6. `usage` / `agentMeta.usage` 存在时 → `usage_raw(...)`；形状未确认，P0 宁可不上报也不乱算；
7. `media` 非空 → `log` 提示「OpenClaw 返回了媒体，P0 暂不落盘」，P1 再复制进工作区；
8. 解析失败 → `error` + stderr 尾部（由运行层补）。

| OpenClaw | Coda 事件 | 说明 |
| --- | --- | --- |
| 最终文本 | `message.delta` | P0 一次性发完整文本 |
| `sessionId` | `session` | 写回 `conversation.session_id` |
| `usage` | `usage.raw` | 形状待实测；缺省不报 |
| `ok:false` / `error` | `error` | exit 0 也可能是失败 |
| `media` / 降级信息 | `log` | P0 只提示，不落盘 |
| 工具调用 | 无 | P1 的 Gateway 事件才有 |

### 3.10 用量与记录网关

- `capabilities.recording_gateway = True`：OpenClaw 的 provider 支持任意 `baseUrl` + `apiKey`，
  正好接 Coda 的记录网关；
- 配置在 `build_invocation()` 里写，此时 `ctx.gateway_url` / `ctx.api_key` 已被
  `_apply_recording_gateway` 替换成一次性代理地址与 token；
- `apiKey` 用 `${CODA_OPENCLAW_API_KEY}` 引用环境变量，明文不落盘；
- `usage_protocol = None`：P0 不猜 OpenClaw 的 usage 形状，账本以记录网关为准；
- 记录网关关闭时，OpenClaw 自己的 usage 若在 JSON 里出现，再按实际样本补 `usage_protocol`。

### 3.11 权限与安全

**工具执行（P0 最大的坑）**

OpenClaw 的 exec 审批在无头 / 无 UI 环境下 `askFallback` 默认 `deny`：
任何需要弹窗的请求都会被拒绝。P0 必须显式配置：

| `exec_mode` | 写入 | 行为 | 建议 |
| --- | --- | --- | --- |
| `deny` | `tools.exec.mode="deny"` | 完全禁止 exec | **默认**，最安全 |
| `allowlist` | `tools.exec.mode="allowlist"` + `ask="off"` | 只允许审批文件里的命令 | 需要时再配 |
| `full` | `tools.exec.mode="full"` + `ask="off"` | 允许一切命令 | 只在容器 / 沙箱里用，界面显示红字警告 |

- 默认 `deny` 会让 OpenClaw 只能读文件 / 用 MCP，不能执行命令；这是有意的安全默认；
- 用户明确选择 `full` 时，在 `ConfigField.help` 里写清「等同无人值守，请只在沙箱使用」；
- 不要自动把 `askFallback` 改成 `allow`；这是绕过审批，不是配置。

**其它**

- `OPENCLAW_SKIP_CHANNELS=1`：不加载任何渠道，避免误登录 / 误发消息；
- `OPENCLAW_NO_AUTO_UPDATE=1`：不在对话中途自更新；
- 隔离 `HOME`：不读用户真实 `~/.openclaw` / `~/.agents`；
- 配置目录 0700、文件 0600（框架 `ensure_home` 已做目录；`build_invocation` 写文件后补 `chmod`）；
- 密钥只进 env；`argv` 里只有 prompt，不含 key；运行层 `_redact` 仍会兜底；
- `cwd` 指向对话工作目录；OpenClaw 工具默认可以越出 `cwd`，P0 不做强路径护栏，
  需要时用 OpenClaw 的 sandbox / 工具策略，或在容器里跑；
- 不把 `~/.openclaw/exec-approvals.json` 带进隔离家；P0 不启用 allowlist 文件，
  避免用户全局审批串进来。

### 3.12 安装 / 更新 / 探测

```python
provisioner = RuntimeProvisioner(
    manager="npm",
    package="openclaw",
    install_argv=npm_install_argv("openclaw", bin_name="openclaw"),
    update_argv=npm_install_argv("openclaw", bin_name="openclaw", latest=True),
    uninstall_argv=npm_cli("uninstall", "-g", "openclaw"),
    latest_argv=npm_cli("view", "openclaw", "version"),
    prepare_argv=npm_prepare_argv("openclaw"),
    homepage="https://github.com/openclaw/openclaw",
    note=(
        "OpenClaw 需要 Node.js >= 24.16（或 >= 26.1）；"
        "npm 包解压后约 308 MB，首次安装会明显慢于普通 CLI。"
    ),
)
```

- `availability()` 用默认的 `openclaw --version` 探测；裸版本 `2026.12.2` 与
  `OpenClaw CLI v2026.12.2` 能被现有 `_VERSION_OUTPUT_RE` 识别；
  若实际输出是 npm 风格的 `openclaw/2026.12.2`，适配器需覆盖 `_probe_version()` 补一个正则；
- `probe()` 额外检查 Node 版本（`node --version`）与 `openclaw --version`，
  Node 不满足时给出可操作的错误；
- 不建议声明 `login_argv`：OpenClaw 的渠道登录是渠道专属的，P0 不碰；
- 卸载 / 更新走 npm；`prepare_argv` 清理 npm 中断残留，与 Qwen / Pi 一致；
- Docker / 桌面端已带 Node 24.22.3；源码运行需用户自备 Node 24.16+。

### 3.13 错误处理清单

| 场景 | 行为 |
| --- | --- |
| PATH 里没有 `openclaw` | `availability` 返回未安装，内核页给「安装」按钮 |
| Node 版本不够 | `probe` / 安装输出明确提示，不静默失败 |
| 网关 401 / 404 | `error` 事件，提示检查网关地址 / 密钥 / 模型 |
| `--json` 返回 `ok:false` | `error`，即使退出码是 0 |
| 退出码 1 且无 JSON | 运行层用 stderr 尾部产出 `error` |
| 会话不存在 / 隔离家重建 | 清 `session_id`，本轮按新会话跑（框架已有 `note_fresh_home`） |
| 配置 schema 不兼容 | `log` + `error`，提示运行 `openclaw doctor --fix` 或升级适配器 |
| 配置里 `${CODA_OPENCLAW_API_KEY}` 未解析 | 官方行为：变量缺失时保持未解析并告警 → `error`，提示密钥 / 网关未绑定，不要静默把空密钥发给网关 |
| 未记录的 `OPENCLAW_*` 隔离变量失效 | best-effort：某条变量在新版本消失不阻塞运行，但要在 `log` 里提示「隔离可能降级」 |
| 超时 / 取消 | 运行层杀进程树，`run.finished cancelled`（CLI `--timeout 0`，不做双重超时） |
| JSON 解析失败 | `error` + stdout 尾部（截断），不把整段输出灌进 UI |
| 媒体返回 | `log` 提示，P0 不落盘 |

---

## 4. P0 代码改动清单

| 文件 | 改动 |
| --- | --- |
| `backend/app/agents/builtin/openclaw.py` | 新增适配器（元数据、配置合成、技能 / MCP 物化、启动、解析） |
| `frontend/public/icons/kernels/openclaw.webp` | 新增品牌图（透明底、≤512×512）；或 24×24 SVG 走 `mask` |
| `backend/tests/test_openclaw_adapter.py` | 解析、配置、隔离、技能、MCP、错误、会话 |
| `docs/计划任务/openclaw-接入方案.md` | 本文 |
| `docs/README.md` | 「计划任务」表加一行 |
| `backend/app/runtime/` / `api/` / 前端 | **不改** |
| 依赖 | **不新增**（`websockets` 已在 requirements，P1 才用） |

适配器只能 import `agents/base.py`、`agents/events.py`、`agents/skills.py`、`agents/mcp.py`、
`agents/metering.py`、`builtin/util.py`、标准库；不得 import `runtime.*` / `api.*` / `models`。
架构守卫 `backend/tests/test_architecture.py` 会检查。

---

## 5. 测试与验收

### 5.1 单元测试（不依赖真实 OpenClaw）

- 配置合成：给定 `ctx`（网关 / 模型 / 技能 / MCP / 工作目录），断言 `openclaw.json` 的
  `models.providers.coda`、`agents.entries.coda`、`skills`、`mcp.servers` 形状；
- 隔离：`HOME` / `OPENCLAW_HOME` / `OPENCLAW_CONFIG_PATH` 都落在 `ctx.home_dir` 下；
- 技能：`SkillMount` 的 `home_name` / `skills_subdir` 正确；未分配技能不出现在白名单；
- MCP：stdio / http / sse 三种映射；密钥只出现在 env / headers，不出现在日志；
- 解析：两种 `--json` 形态、`ok:false`、空 payload、媒体、无 usage；
- 会话：首轮生成 ID、返回值覆盖、次轮复用；
- 错误：解析失败、超长 prompt、缺模型。

### 5.2 集成测试（假 `openclaw` 可执行文件）

在 `PATH` 里放一个 Python / shell 假 `openclaw`：

- 读取 `--message` / `--session-id` / `--json`，按约定输出两种 JSON；
- 断言 Coda 的 `send_message` 流里出现 `session` + `message.delta`；
- 断言取消 / 超时会杀进程；
- 断言日志里没有 `CODA_OPENCLAW_API_KEY` 的值。

### 5.3 真实冒烟（P0 开工第一步）

1. 装 `openclaw@2026.12.2`（Node 24.22.3）；
2. 起一个 mock OpenAI 兼容网关（Coda 的 `openai-harness` 测试夹具或本地 FastAPI）；
3. 手写一份 3.3 的 `openclaw.json`，跑：
   ```bash
   OPENCLAW_HOME=/tmp/oc OPENCLAW_CONFIG_PATH=/tmp/oc/openclaw.json \
   CODA_OPENCLAW_API_KEY=test \
   openclaw agent --local --agent coda --session-id coda-test \
     --message "只回复 ok" --json --timeout 60
   ```
4. 验证：会话是否创建、第二轮是否续接、`--json` 形状、`ok:false` 的退出码、
   `SOUL.md` 是否生效、`skills` 白名单是否生效、MCP 工具是否可调用、`tools.exec.mode=full`
   是否能执行命令；
5. 把真实样本补进 `test_openclaw_adapter.py`。

### 5.4 验收标准

- [ ] 内核页可安装 / 更新 / 卸载 OpenClaw，版本显示正确；
- [ ] 新建智能体时能选 OpenClaw + 任一 Coda 网关；
- [ ] 单轮对话能拿到最终回复；多轮会话连续；
- [ ] 人格（`SOUL.md`）生效；改人格后新会话生效（P0 可接受）；
- [ ] 分配技能后模型能看到，取消分配后看不到；未分配技能不泄漏；
- [ ] MCP 工具可调用；任务卡 MCP 可上报；知识库 MCP 可检索；
- [ ] 记录网关能记到 token / 成本（若开启）；
- [ ] 取消 / 超时能杀掉子进程；
- [ ] 日志 / 配置 / 事件里没有明文密钥；
- [ ] 两个对话的 `openclaw-home` 互不共享会话 / 技能 / 状态；
- [ ] Windows 下 `HOME` / `USERPROFILE` 隔离生效（至少一条 CI 或手测）。

---

## 6. P1：常驻 Gateway，补流式与工具事件

P0 的 `--json` 只有最终结果，体验上会「等很久然后一次性出字」。P1 用 Gateway WebSocket 解决。

### 6.1 两种部署形态

| 形态 | 做法 | 优点 | 缺点 |
| --- | --- | --- | --- |
| **P1a 外部 Gateway** | 用户自己跑 `openclaw gateway`，Coda 只填 URL + token | 简单、可复用、多对话共享 | 隔离弱；技能 / MCP 是全局的；一个 agent 的会话可能混 |
| **P1b 嵌入 Gateway** | Coda 每个对话 / 每个智能体拉起一个 `openclaw gateway --allow-unconfigured` | 隔离强、可写每对话配置 | 进程重、端口 / 内存 / 启动时间；要自己做 supervisor |

推荐顺序：**P1a 先做**（验证协议与事件映射），**P1b 再按隔离需求做**。

### 6.2 Gateway 客户端

Coda 后端已有 `websockets==17.4`，不需要新依赖。

```text
连接 ws://127.0.0.1:<port>
  ← event: connect.challenge {nonce, ts}
  → req: connect {
      minProtocol: 3, maxProtocol: 3,
      client: {id: "coda", version: "...", platform: "linux", mode: "operator"},
      role: "operator",
      scopes: ["operator.read", "operator.write"],
      auth: {token: "<gateway token>"}
    }
  ← res: hello-ok {protocol, policy}
  → req: agent {message, agentId, sessionId, timeoutMs}
  ← res: {runId, acceptedAt}
  ← event: agent {stream: "assistant", ...}   # 文本增量
  ← event: agent {stream: "tool", ...}        # 工具开始 / 更新 / 结束
  ← event: agent {stream: "lifecycle", phase: "end" | "error"}
  → req: agent.wait {runId, timeoutMs}
```

事件映射：

| Gateway 事件 | Coda 事件 |
| --- | --- |
| `stream:"assistant"` delta | `message.delta` |
| `stream:"assistant"` reasoning | `thinking.delta` |
| `stream:"tool"` start | `tool.call` |
| `stream:"tool"` end | `tool.result` |
| `stream:"lifecycle"` end | 结束本轮 |
| `stream:"lifecycle"` error | `error` |
| `compaction` | `context.compacted` |
| usage 元数据 | `usage.raw` / `context.usage` |

### 6.3 进程与环境

嵌入模式启动命令（来自 OpenClaw 官方 embedding 指南）：

```bash
openclaw gateway --allow-unconfigured
```

关键环境：

```bash
OPENCLAW_SKIP_CHANNELS=1
OPENCLAW_NO_RESPAWN=1
OPENCLAW_DISABLE_BONJOUR=1
OPENCLAW_EXEC_SHELL_SNAPSHOT=0
OPENCLAW_HOME=<home>
OPENCLAW_CONFIG_PATH=<home>/openclaw.json
OPENCLAW_GATEWAY_TOKEN=<随机 token>
```

- 端口由 Coda 分配（先探测空闲端口），或让 Gateway 输出实际端口后解析；
- 启动后轮询 `health` / `hello-ok`，带超时；
- 取消：先 `agent.abort`（若存在）或发取消 RPC，再 kill 进程树；
- 进程退出 / 端口占用 / token 失效要有明确 `error`，不要静默重试；
- 一个对话一个 Gateway 时，按 conversation id 缓存，空闲 TTL 回收；
- 外部模式把 URL / token 存进凭据（加密），不要放普通 `options` 明文。

### 6.4 权限 / 审批

Gateway 模式会暴露 `exec.approval.requested` 事件。Coda 当前没有通用的「工具审批」UI，
P1 有两种选择：

- **自动拒绝**（安全默认）：收到审批请求回 `deny`，并在对话里提示用户改用 `exec_mode=full`；
- **自动允许**（仅沙箱）：配置 `tools.exec.mode=full` + `ask=off`，不产生审批请求。

不要在没有 UI 的情况下假装「审批通过」；这会让安全边界形同虚设。

---

## 7. P2：渠道与反向接入（可选）

### 7.1 P2-A：Coda 新增 IM 平台 `openclaw`

让 Coda 用户绑定 OpenClaw 的渠道（WhatsApp / Signal / iMessage / Matrix…）。

- `PLATFORMS` 加一条 `Platform(id="openclaw", ...)`；
- 字段：`gateway_url`、`gateway_token`、`channel`、`account_id`、`allow_from`；
- `check()`：连 Gateway WS，调 `health` / 渠道状态；
- `connect()`：订阅 `session.message` / `chat.*`（或 OpenClaw webhook `message.received`），
  把入站消息映射成 Coda 的 `InboundMessage`；
- `send()`：调 Gateway `send` RPC：
  ```json
  {"to": "<peer>", "message": "<text>", "channel": "whatsapp",
   "accountId": "...", "idempotencyKey": "<uuid>"}
  ```
- 只走长连接，不需要公网回调，符合 Coda IM 的「客户端往外连」约束；
- **必须做回环去重**：OpenClaw 自己的 agent 也会回复同一渠道；要么给 Coda 配一个专用
  OpenClaw agent（不自动回复），要么按 `sessionKey` / `origin` 过滤自己发的消息。

### 7.2 P2-B：OpenClaw 的 CLI backend 指向 Coda

这是「OpenClaw 渠道 → Coda 智能体」最干净的形态：

1. 写一个 `coda-cli` 垫片（Node 或 Python），接受 OpenClaw CLI backend 的 argv / stdin，
   调用 Coda 的无头 API（创建 / 复用对话，读 SSE，返回最终文本）；
2. OpenClaw 插件 `definePluginEntry` + `api.registerCliBackend(...)`，id 用 `coda-cli`；
3. OpenClaw 用户把模型设为 `coda-cli/<agent>`，渠道消息就由 Coda 智能体回复；
4. Coda 侧需要一个稳定的「按外部 session key 找对话」的接口；现有
   `POST /api/conversations` + `POST /api/conversations/{id}/messages` 可以拼出来，
   但建议加一个专用的无头端点，避免垫片自己处理 SSE / 标题 / 附件。

代价：Coda 的协作 / IM 能力不会自动出现在 OpenClaw 渠道里；OpenClaw 只把 Coda 当「模型后端」。
适合「我已经用 OpenClaw 接了一堆渠道，只想换更聪明的后端」的用户。

### 7.3 P2-C：MCP 工具 `coda_ask`（最低成本）

- 在 `scripts/mcp/coda_admin_mcp_server.py` 增加一个 `coda_ask` 工具：
  入参 `agent_id` / `message` / `conversation_id?`，内部创建 / 复用对话，等最终回复，返回文本；
- OpenClaw 配置：
  ```json5
  { mcp: { servers: { coda: {
      type: "stdio",
      command: "python",
      args: ["/path/to/coda_admin_mcp_server.py"],
      env: { CODA_BASE_URL: "...", CODA_TOKEN: "pat_...", CODA_MODE: "rw" },
      trust: "trusted"
  } } } }
  ```
- OpenClaw agent 在需要时把任务转交 Coda；不需要改 Coda 内核 / IM。
- 注意：这等于把 Coda 的 PAT 交给 OpenClaw 进程；只给可信 agent，`CODA_MODE` 按需。

**P2 优先级建议**：C（1–2 天，立刻可用）→ A（3–5 天，渠道补全）→ B（5–8 天，深度集成）。

---

## 8. 风险与未验证项

| # | 风险 | 影响 | 处理 |
| --- | --- | --- | --- |
| 1 | `--json` 实际形状与文档不一致 | 解析失败 / 空白回复 | P0 第一步用真实样本；同时兼容两种已知形态 |
| 2 | `--local` + `--session-id` 不自动建会话 | 多轮断 / 多对话共用 main session | spike 验证；降级方案见 3.7，必要时 P0 改常驻 Gateway |
| 3 | `agents.entries` 与 `agents.list` 版本差异 | 配置被忽略 / 启动失败 | 版本门槛 `>=2026.12`；`openclaw doctor --fix`；配置兼容层 |
| 4 | bootstrap 文件只在首轮注入 | 改人格不立即生效 | P0 接受；P1 用 hook 或新会话 |
| 5 | 无头 exec 审批默认拒绝 | 工具不可用 | 显式 `exec_mode`；默认 `deny`，`full` 仅沙箱 |
| 6 | 包体积 308 MB + Node 24.16+ | 安装慢 / 旧环境装不上 | 内核页提示；Docker 已满足；桌面端检查 Node |
| 7 | 每轮冷启动 | 首字延迟高 | P0 接受；P1 常驻 Gateway / 进程池 |
| 8 | 无 tool 事件 | 用户看不到工具调用 | P0 文档说明；P1 补 |
| 9 | usage 形状未知 | 无记录网关时无账本 | 默认开记录网关；有样本再补 `usage_protocol` |
| 10 | ~~提示词走 argv 触发 ARG_MAX~~ | 已消除 | `--message-file` 官方已存在，P0 改用文件传 prompt（见 3.8） |
| 11 | `OPENCLAW_SKIP_CHANNELS` 等未记录变量随时可能消失 | 渠道自启 / 自更新等行为不可控 | 官方口径「未记录变量属内部实现」：best-effort 注入 + 失效时 `log` 提示；优先用有官方记录的变量（`OPENCLAW_OFFLINE` / `OPENCLAW_LOG_LEVEL`） |
| 12 | 用户全局 `~/.openclaw` 污染 | 技能 / MCP / 登录态串味 | `HOME` + `OPENCLAW_HOME` + 配置路径三件套 |

---

## 9. 里程碑与工作量

| 阶段 | 内容 | 预估 |
| --- | --- | --- |
| **M0 Spike** | 装 OpenClaw、mock 网关、验证 CLI / 配置 / 会话 / JSON / 技能 / MCP | 1–2 天 |
| **M1 P0 适配器** | `openclaw.py`、配置合成、解析、错误处理、单元 / 集成测试 | 3–5 天 |
| **M2 P0 硬化** | 技能 / MCP / 任务卡 / 隔离 / Windows / 文档 / 图标 | 2–3 天 |
| **M3 P1 Gateway** | WS 客户端、进程 supervisor、流式 / 工具事件、审批策略 | 5–8 天 |
| **M4 P2** | `coda_ask` MCP（1–2 天）→ IM 渠道（3–5 天）→ CLI backend（5–8 天） | 按需 |

P0 合计约 **1.5–2 周**（含一次真实冒烟）；如果 M0 发现 `--local` 会话不可用，
P0 要改成「常驻 Gateway」或「每对话一个 Gateway」，工作量按 M3 计。

---

## 10. 需要拍板的决策

1. **P0 是否接受「无流式、无工具事件」？** 接受 → 按本文；不接受 → P0 直接做 P1b。
2. **默认 `exec_mode`**：建议 `deny`（安全），需要命令的用户显式切 `full`；是否同意？
3. **是否强制选 Coda 网关？** 建议是；OpenClaw 没有官方网关，`auto_provision=False`。
4. **模型 API 选择**：P0 用 `model_api` 字段，还是给 `AgentContext` 加 `gateway_protocol`？
   建议先用字段，减少核心契约改动。
5. **P2 优先级**：先做 `coda_ask`（低成本）还是先做 OpenClaw 渠道（用户价值）？
6. **图标**：用 OpenClaw 官方龙虾图（WebP）还是单色 SVG 遮罩？需要确认品牌资源授权。

---

## 11. 参考资料

- OpenClaw 官方文档：<https://docs.openclaw.ai/>
- Gateway 协议：<https://docs.openclaw.ai/gateway/protocol>
- 嵌入 OpenClaw：<https://docs.openclaw.ai/gateway/embedding>
- 配置扩展（MCP / skills / plugins）：<https://docs.openclaw.ai/gateway/config-extensions>
- MCP 服务器：<https://docs.openclaw.ai/tools/mcp>
- Agent 运行时：<https://docs.openclaw.ai/concepts/agent>
- Agent Loop：<https://docs.openclaw.ai/concepts/agent-loop>
- `openclaw agent` CLI：<https://docs.openclaw.ai/tools/agent-send>
- 插件 SDK：<https://docs.openclaw.ai/plugins/sdk-overview>
- CLI backend 插件：<https://docs.openclaw.ai/plugins/cli-backend-plugins>
- 渠道列表：<https://docs.openclaw.ai/channels>
- npm 包：<https://www.npmjs.com/package/openclaw>
- Coda 内部：`AGENTS.md`、`docs/架构/architecture.md`、`docs/架构/usage-normalization.md`、
  `docs/cli/README.md`、`backend/app/agents/base.py`、`backend/app/agents/builtin/qwen_cli.py`。
