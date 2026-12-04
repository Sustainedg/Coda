# QwenPaw 常驻进程接入方案（修订）

> 状态：**方案评审稿，尚未落地**。
> 修订原因：QwenPaw 的启动 / workspace bootstrap / 依赖加载都很重，**只能按常驻进程接入**；
> 原先「每轮一个 `qwenpaw acp`」的 P0 方案不再采用。
> 调研版本：QwenPaw 2.3.x（PyPI `qwenpaw`；Python 3.11–3.13）。
>
> 相关文档：`docs/计划任务/qwenpaw-接入方案.md`（ACP/REST 协议调研稿）、
> `AGENTS.md`、`docs/架构/architecture.md`、`docs/架构/usage-normalization.md`。

---

## 0. 一句话结论

**P0 = 常驻 `qwenpaw app` + `Runtime.API` 适配器。**

- 一个 QwenPaw 服务实例（建议按平台用户 / 部署实例）常驻；
- Coda 通过 `POST /api/console/chat` 发消息，读 SSE；
- `X-Agent-Id` 映射平台智能体，`session_id` 映射平台对话；
- 取消/超时用 `POST /api/console/chat/stop`；
- 服务由部署层或桌面 sidecar 管理，平台不按轮启停。

**不再采用**：每轮 `qwenpaw acp` 子进程。ACP 仍保留为「需要按对话强隔离」时的 P1 备选，
但不再作为默认路径。

---

## 1. 为什么只能常驻

| 成本 | 说明 |
| --- | --- |
| Python 依赖 | agentscope、playwright、reme、onnxruntime 等，导入本身就重 |
| workspace bootstrap | 首次启动要加载配置、记忆、技能、插件、MCP，可能 10–60 秒 |
| 进程初始化 | QwenPaw 的 `Workspace.start()` 是完整应用生命周期，不是轻量 CLI |
| 会话/记忆 | 常驻服务天然持有 chat、memory、task tracker、cron、heartbeat |
| 官方设计 | `qwenpaw app` 是 FastAPI/uvicorn 常驻服务；TUI/Console/频道共享同一服务 |

每轮起停会把上述成本重复一遍，用户体验不可接受。因此：

- **默认：一个 QwenPaw 服务常驻，多个会话复用；**
- **例外：需要强隔离时，才考虑「每对话一个常驻 ACP 进程」的进程池。**

---

## 2. 目标架构

```text
┌────────────────────┐      HTTP/SSE       ┌──────────────────────┐
│  Coda Backend      │ ──────────────────> │  QwenPaw Service     │
│  QwenPaw adapter   │                     │  qwenpaw app         │
│  (Runtime.API)     │ <────────────────── │  127.0.0.1:<port>    │
└────────────────────┘                     └──────────────────────┘
          │                                           │
          │ 读写隔离目录 / 配置同步                     │ workspaces/<agent>/
          ▼                                           ▼
┌────────────────────┐                     ┌──────────────────────┐
│ <data>/qwenpaw/    │                     │ agent.json           │
│   <owner>/         │                     │ SOUL.md / AGENTS.md  │
│   config / secret  │                     │ skills/ / skill.json │
└────────────────────┘                     └──────────────────────┘
```

### 2.1 服务实例粒度

| 粒度 | 适用 | 说明 |
| --- | --- | --- |
| **一部署一实例** | 单用户桌面 / 单人部署 | 最简单；所有智能体共用一个服务 |
| **一平台用户一实例** | 多用户 SaaS / 企业 | QwenPaw 单用户模型；每用户独立 working dir / port / secret |
| **QwenPaw Hub** | 多用户、统一托管 | 需要额外接 Hub，不在 P0 |

P0 建议：

- 单用户桌面：一部署一实例；
- 多用户后端：一平台用户一实例，按需启动、空闲停止；
- 不要把多个平台用户混进同一个 QwenPaw working dir。

### 2.2 端口与绑定

```bash
qwenpaw app --host 127.0.0.1 --port <allocated> --log-level warning
```

- 只绑定 `127.0.0.1`；远程访问才开认证 + 反代；
- localhost 请求自动跳过 Web 认证（QwenPaw 行为），平台后端同机时无需 token；
- 如跨机部署，设置 `QWENPAW_AUTH_ENABLED=true`，用 `POST /api/auth/login` 拿 token，
  请求带 `Authorization: Bearer <token>`；
- QwenPaw 只有一个 worker（`--workers` 已废弃），并发靠 asyncio；
- 端口由平台分配（优先随机空闲端口），写入服务注册表。

---

## 3. 服务生命周期

P0 可以由「部署层」管理（systemd / Docker / 桌面 sidecar），平台只配置 base URL。
P1 建议平台自己加一个 `QwenPawServiceManager`，负责：

```text
ensure(owner_id) -> base_url
  ├── 已有健康实例：复用
  ├── 加锁（同一 owner 只起一个）
  ├── 选择空闲端口
  ├── 启动 qwenpaw app
  ├── 轮询 GET /api/healthz，直到 200 或超时（默认 90s）
  └── 返回 base_url
stop(owner_id)
  ├── 优雅 SIGTERM
  ├── 等待退出（默认 10s）
  └── 超时 kill 进程树
```

### 3.1 健康检查

```http
GET /api/healthz
```

- `200 {"status":"ok","agents_loaded":[...]}`：就绪；
- `503 {"status":"starting",...}`：启动中；
- 启动超时、反复崩溃：记错误，避免无限重启。

### 3.2 空闲与停止

- QwenPaw 可能有 cron / heartbeat / 后台任务；**不要仅凭「没有对话」就停服务**；
- P0 默认不自动停；P1 可以按「无活跃会话 + 无 cron/heartbeat + 空闲 N 分钟」停止；
- 删除平台用户 / 对话时，是否删除 QwenPaw working dir 要单独配置，默认保留。

### 3.3 日志与可观测

- QwenPaw 日志在 `QWENPAW_WORKING_DIR/qwenpaw.log`（`qwenpaw daemon logs` 可读）；
- 平台服务管理器额外收集 stdout/stderr；
- 记录：启动耗时、healthz 状态、端口、PID、重启次数、最近错误。

### 3.4 崩溃与重启

- 进程退出非 0 → 指数退避重启（如 2s、5s、15s、30s，最多 5 次）；
- 连续失败 → 标记服务不可用，返回明确错误，不要每轮重试拖死请求；
- 配置/安装错误（Python 版本、依赖缺失）不自动重启，直接报可操作错误。

---

## 4. 平台 ↔ QwenPaw 映射

| Coda | QwenPaw | 说明 |
| --- | --- | --- |
| 平台用户 / owner | 服务实例 + `QWENPAW_WORKING_DIR` | 一用户一实例；P0 单用户可共用 |
| 智能体 `AgentProfile` | `X-Agent-Id` + `workspaces/<agent_id>` | 一个平台智能体对应一个 QwenPaw agent |
| 对话 `Conversation` | `session_id` | 同一对话复用同一个 session |
| 一次运行 | `POST /api/console/chat` | SSE 流式 |
| 取消 / 超时 | `POST /api/console/chat/stop?chat_id=<session_id>` | QwenPaw 断开 SSE 不会自动停 |
| 模型 | QwenPaw provider + model slot | 平台智能体模型同步到 QwenPaw |
| 技能 | `workspaces/<agent>/skills` + `skill.json` | 按平台分配物化 |
| MCP | `agent.json` 的 MCP 配置 / API | 按平台分配同步 |
| 人格 | `workspaces/<agent>/SOUL.md` | 平台 `ctx.system_prompt` 写入 |
| 用量 | SSE `usage` / `/api/token-usage` | 平台账本 |
| 记忆 | QwenPaw 自己的 memory | 与平台核心记忆分层，见 §8 |

### 4.1 Agent ID

- 平台侧给每个 `AgentProfile` 分配一个稳定的 QwenPaw agent ID，例如：
  `coda-<profile_id>`；
- 首次使用时通过 QwenPaw API `POST /api/agents` 创建，或写 `config.json` / `agent.json`；
- `X-Agent-Id` 必须与 QwenPaw agent ID 一致；
- 平台智能体删除时，QwenPaw agent 可软删除 / 保留，按产品策略。

### 4.2 Session ID

- 平台对话第一次运行时没有 QwenPaw session：
  - 用平台 `conversation.id` 派生，如 `coda-<conversation_id>`；
  - 或生成 UUID；
- 之后把 QwenPaw 返回 / 确认的 `session_id` 存进平台对话；
- 同一对话后续请求复用；
- 平台压缩 / 重置时清 `session_id`，下一轮新建；
- 不同对话绝不共用 session。

---

## 5. 聊天适配器（Runtime.API）

### 5.1 请求

```http
POST /api/console/chat
Content-Type: application/json
X-Agent-Id: coda-<profile_id>
[Authorization: Bearer <token>]

{
  "input": [
    {
      "role": "user",
      "content": [
        {"type": "text", "text": "<ctx.prompt>"}
      ]
    }
  ],
  "session_id": "coda-<conversation_id>",
  "user_id": "<owner_id 或 agent_id>",
  "channel": "console"
}
```

### 5.2 SSE 响应

QwenPaw 返回 `text/event-stream`，每行 `data: {...}`：

```text
data: {"sequence_number":0,"object":"response","status":"created",...}
data: {"sequence_number":1,"object":"response","status":"in_progress","output":[...]}
data: {"sequence_number":2,"object":"response","status":"in_progress","output":[...]}
data: {"sequence_number":3,"object":"response","status":"completed","output":[...],"usage":{...}}
```

字段：

- `status`: `created` / `in_progress` / `completed` / `failed`
- `output`: `[{role:"assistant", content:[{type:"text",text:"..."}]}]`
- `error`: 失败时
- `usage`: 完成时（QwenPaw 自己的 token 统计）
- `session_id`: 可能出现在事件里；没有就用请求里的。

### 5.3 文本增量

QwenPaw 的 `output` 可能是**累计文本**而不是纯增量（取决于底层 Response 事件）。
适配器必须：

- 按 `message id / content index` 记录已输出文本；
- 新文本以旧文本为前缀 → 只发 suffix；
- 不以前缀开头 → 视为新内容 / 重置；
- 完成时若从未发过全文，补一次。

这与 OpenCode / Pi 的「增量去重」逻辑一致，避免重复输出。

### 5.4 错误

- `status=failed` → `error(error.message)`；
- SSE 断开但未 `completed` → 如果 HTTP 正常关闭，按取消/失败处理；
- QwenPaw 的 run 可能在客户端断开后继续，**必须**在 `finally` 调 stop；
- 认证失败 401 / agent 不存在 404 / 正在运行 409 → 明确映射成平台错误。

### 5.5 取消 / 超时

QwenPaw 的注释明确：

> Stream agent response. Run continues in background after disconnect.
> Stop via `POST /console/chat/stop`.

因此：

```python
finally:
    await client.post(
        "/api/console/chat/stop",
        params={"chat_id": session_id, "cancel_reason": "user"},
        timeout=5,
    )
```

- 平台运行取消 → runner 关闭 async generator → `finally` 调 stop；
- 平台运行超时 → 同样调 stop；
- `stop` 失败只记日志，不要掩盖原始取消；
- 重复 stop 要幂等处理（404 / stopped=false 可接受）。

### 5.6 并发

- 同一个 `chat_id` 同时只能跑一个 run；QwenPaw 返回 409；
- 不同 session 可以并发；
- 平台侧仍按「一个对话一个活跃 run」控制；
- 不要为了吞吐把同一个 session 拆并发。

---

## 6. 模型与网关配置

常驻服务不能像 ACP 那样用 `--runtime-provider openai-env` 注入临时 provider；
需要在服务启动 / agent 创建时配置 QwenPaw 的 provider。

### 6.1 方案 A：服务启动前配置（推荐 P0）

QwenPaw 提供 provider API：

```http
POST /api/models/custom-providers
{
  "id": "coda-gateway",
  "name": "Coda Gateway",
  "default_base_url": "https://gateway.example.com/v1",
  "api_key": "<key>",
  "chat_model": "OpenAIChatModel",
  "models": [{"id": "<model>", "name": "<model>"}],
  "auto_discover": false
}
```

或对现有 provider：

```http
PUT /api/models/{provider_id}/config
{
  "api_key": "<key>",
  "base_url": "https://gateway.example.com/v1",
  "chat_model": "OpenAIChatModel",
  "auto_discover": false
}
```

再设置 agent 的模型：

```http
PUT /api/models/active
{
  "provider_id": "coda-gateway",
  "model": "<model>",
  "model_type": "chat",
  "scope": "agent",
  "agent_id": "coda-<profile_id>"
}
```

- `chat_model` 决定协议（OpenAI Chat / Responses / Anthropic 等）；
- 密钥由 QwenPaw 存进自己的 secret 存储；平台不要把密钥写进日志；
- 平台侧模型变化时，调用 `PUT /api/models/active` 同步；
- 具体 `chat_model` 名称以 QwenPaw 版本为准，联调时确认。

### 6.2 方案 B：用户先配置好 QwenPaw（P0 外部服务）

如果 QwenPaw 由用户 / 运维独立部署：

- 平台只配置 `base_url` / `agent_id` / `auth_token`；
- 模型、provider、密钥由 QwenPaw Console 配置；
- 平台智能体的模型选择不生效，或只做展示；
- 适合「QwenPaw 是主、Coda 是客户端」的部署。

### 6.3 方案 C：REST + 每轮临时 provider（不推荐）

QwenPaw REST 没有 ACP 的 `--runtime-provider` 等价物；每轮改全局 provider 会影响并发会话。
不要这么做。

---

## 7. 人格、技能、MCP 同步

常驻服务下，这些是 **agent 级配置**，不是每轮请求参数。

### 7.1 人格

- 平台 `ctx.system_prompt` 写入 `workspaces/<agent>/SOUL.md`；
- 保留 QwenPaw 的 `AGENTS.md`（操作规范 / 安全 / 工具说明）；
- `PROFILE.md` 可存用户资料；
- `agent.json.system_prompt_files` 决定加载顺序；
- QwenPaw 支持热重载（人设文件修改后自动生效），但大改建议重启 agent / 服务。

### 7.2 技能

```text
workspaces/<agent>/
  skills/
    my-skill/
      SKILL.md
  skill.json
```

`skill.json`：

```json
{
  "schema_version": "workspace-skill-manifest.v1",
  "version": 1,
  "skills": {
    "my-skill": {
      "enabled": true,
      "channels": ["all"],
      "source": "headless"
    }
  }
}
```

- 每次平台分配变化时重建 workspace skills；
- 未分配的技能从 workspace 移除；
- 技能变更后调用 QwenPaw 的 reload / 重启 agent（按版本确认）；
- 不要直接改 `skill_pool/` 来绕过工作区隔离。

### 7.3 MCP

两种方式：

1. 写 `workspaces/<agent>/agent.json` 的 MCP 配置，然后热重载 / 重启 agent；
2. 调 QwenPaw 的 MCP API（若当前版本支持）。

任务卡 MCP 同样按平台 `ctx.mcp_servers` 同步，不要只挂用户 MCP。

### 7.4 同步时机

- 智能体创建 / 修改（人格、模型、技能、MCP）→ 同步；
- 分配变化 → 同步；
- 服务启动 → 全量 reconcile；
- 同步失败 → 不阻塞普通聊天，但要在「内核状态」里暴露错误；
- 同步操作要幂等，重复执行不产生重复技能 / MCP。

---

## 8. 记忆边界

QwenPaw 有三层记忆；平台也有核心记忆 / 用户偏好 / 知识库。必须明确：

| 层 | 归属 | P0 建议 |
| --- | --- | --- |
| 平台核心记忆 / 用户偏好 | Coda | 每轮拼进 `ctx.system_prompt`，写入 `SOUL.md` |
| 平台知识库（Basic Memory） | Coda | 通过 MCP 注入，或写进 `AGENTS.md` 提示 |
| QwenPaw 工作上下文 / 逐字历史 | QwenPaw | 由 QwenPaw 自己管理 |
| QwenPaw ReMe 知识库 | QwenPaw | 保留，但不要在平台侧重复建一份 |
| QwenPaw `MEMORY.md` | QwenPaw | 不默认加载，按需检索 |

建议：

- **单一事实源**：跨对话稳定记忆放平台核心记忆 / 知识库；
- QwenPaw 记忆只做「该 agent 的长期运行上下文」；
- 不要同时让两边都做「自动记忆抽取」，否则会双写 / 冲突；
- 如果用户要 QwenPaw 原生记忆，平台核心记忆就只保留人格与偏好。

---

## 9. 适配器设计

### 9.1 元数据

| 项 | 值 |
| --- | --- |
| 文件 | `backend/app/agents/builtin/qwenpaw.py` |
| `id` / `name` | `qwenpaw` / `QwenPaw` |
| `vendor` | `AgentScope` |
| `runtime` | `Runtime.API` |
| `executable` | `None` |
| `protocol` | `openai`（实际由 QwenPaw provider 决定） |
| `usage_protocol` | 新增 `PROTOCOL_QWENPAW = "qwenpaw"` |
| `provisioner` | `None`（服务由部署层管理）或服务安装器 |
| `capabilities` | `streaming=True`、`sessions=True`、`mcp=False`、`skills=False`（P0 由 QwenPaw 管） |

> 如果 P0 不做技能 / MCP 同步，`skills=False` / `mcp=False` 更诚实；
> 不要让平台 UI 以为分配了技能/MCP 就一定会生效。

### 9.2 配置项

| key | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `base_url` | string | `http://127.0.0.1:8088` | QwenPaw 服务地址 |
| `agent_id` | string | `default` | QwenPaw `X-Agent-Id` |
| `auth_token` | secret（高级） | 空 | 跨机 / 开认证时使用 |
| `request_timeout` | number（高级） | 0 | 0 = 不限；普通对话不应被短超时掐断 |
| `user_id` | string（高级） | 空 | QwenPaw `user_id`；空时用平台 agent id |
| `channel` | string（高级） | `console` | QwenPaw channel |

### 9.3 `stream()`

```python
async def stream(self, ctx: AgentContext) -> AsyncIterator[AgentEvent]:
    base = ctx.option("base_url", "http://127.0.0.1:8088").rstrip("/")
    agent_id = ctx.option("agent_id", "default")
    session_id = ctx.session_id or f"coda-{uuid4().hex}"
    headers = {"X-Agent-Id": agent_id, "Content-Type": "application/json"}
    if token := ctx.option("auth_token"):
        headers["Authorization"] = f"Bearer {token}"
    payload = {
        "input": [{"role": "user", "content": [{"type": "text", "text": ctx.prompt}]}],
        "session_id": session_id,
        "user_id": ctx.option("user_id") or ctx.agent_id,
        "channel": ctx.option("channel", "console"),
    }
    yield session(session_id)
    try:
        async with client.stream("POST", f"{base}/api/console/chat", json=payload, headers=headers) as resp:
            ...
            async for line in resp.aiter_lines():
                ...
                yield ...
    finally:
        await self._stop(base, session_id, headers)
```

- `client` 建议用 `httpx.AsyncClient`，`timeout=None` 或按配置；
- SSE 行解析：`data: ` 前缀，JSON 对象；
- 文本去重按 §5.3；
- `usage` → `usage_raw` / `context.usage`；
- `status=failed` → `error`；
- `finally` 调 stop。

### 9.4 会话事件

- 首次运行发 `session(session_id)`，平台存库；
- 如果 QwenPaw 事件里返回不同 session id，以 QwenPaw 为准；
- `ctx.session_id` 有值时直接复用；
- 平台压缩后清 `session_id`。

### 9.5 用量

QwenPaw SSE `usage` 形状以实际联调为准；可能是：

```json
{"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
```

或 camelCase。适配器统一转成 `usage_raw`，新增 `PROTOCOL_QWENPAW`：

```python
def _normalize_qwenpaw(raw):
    prompt = _num0(raw, "prompt_tokens", "inputTokens", "input_tokens")
    output = _num0(raw, "completion_tokens", "outputTokens", "output_tokens")
    return _finish(
        input_tokens=prompt,
        output_tokens=output,
        cache_read=0,
        cache_creation=0,
        reasoning=None,
        context=prompt,
    )
```

- 缓存明细缺失时不要伪造；
- 真实计费优先用记录网关；
- 如果 QwenPaw 返回 `context_size` / `compact_ratio`，可补 `context.window`。

---

## 10. 多用户与隔离

QwenPaw 是单用户模型，P0 必须明确：

| 部署 | 方案 |
| --- | --- |
| 本地桌面 / 单用户 | 一个 QwenPaw 服务，一个 working dir；所有平台智能体共用 |
| 多用户后端 | 每个平台用户一个 QwenPaw 服务实例 + 独立 `QWENPAW_WORKING_DIR` / `QWENPAW_SECRET_DIR` / port |
| 企业托管 | 评估 QwenPaw Hub；不要直接共享 working dir |

隔离目录：

```text
<data>/qwenpaw/<owner_id>/
  qwenpaw/            # QWENPAW_WORKING_DIR
  qwenpaw.secret/     # QWENPAW_SECRET_DIR
  logs/
```

- 不要用真实 `~/.qwenpaw`；
- QwenPaw 的 keyring / master key 在 headless 环境要单独验证；
- 删除用户 / 对话时的数据保留策略要单独定义；
- 端口、PID、日志按 owner 隔离。

---

## 11. 安全

| 风险 | 处理 |
| --- | --- |
| 服务暴露到公网 | 只绑 `127.0.0.1`；跨机必须开 `QWENPAW_AUTH_ENABLED` + token + 反代 |
| 平台与 QwenPaw 同机免认证 | 依赖 loopback；确保没有其它本机用户可访问端口 |
| 工具执行 / shell | QwenPaw 有 Sandbox / Tool Guard / File Guard；平台仍建议容器 |
| 密钥 | 只进 QwenPaw secret / 平台网关加密；不进日志、SSE、接口响应 |
| 多用户串数据 | 一用户一实例 / 独立 working dir；不要共享 session |
| 服务被 SSRF / 内网访问 | `base_url` 只允许管理员配置；校验 scheme/host |
| 取消不生效 | 必须显式调 `/chat/stop`；不要只断开 SSE |
| 后台任务 | QwenPaw cron / heartbeat 可能继续跑；停服务前确认 |

---

## 12. 代码改动清单

### 12.1 新增

| 文件 | 内容 |
| --- | --- |
| `backend/app/agents/builtin/qwenpaw.py` | `Runtime.API` 适配器：SSE 请求、事件解析、usage、stop |
| `frontend/public/icons/kernels/qwenpaw.svg` | QwenPaw 图标 |
| `docs/cli/qwenpaw.md` | 内核说明 |
| `backend/tests/test_qwenpaw_adapter.py` | 请求 / SSE 解析 / stop / usage |
| `backend/app/runtime/qwenpaw_service.py`（P1） | 可选服务管理器：启动/停止/health/port |

### 12.2 修改

| 文件 | 改动 |
| --- | --- |
| `backend/app/agents/metering.py` | 新增 `PROTOCOL_QWENPAW` |
| `backend/tests/test_usage_normalize.py` | 加 QwenPaw usage 样本 |
| `backend/tests/test_usage_wiring.py` | 加 `("qwenpaw", PROTOCOL_QWENPAW)` |
| `backend/tests/test_architecture.py` | `BUILTIN_IDS` 加 `qwenpaw` |
| `docs/cli/README.md` | 能力表加一行 |
| `docs/架构/usage-normalization.md` | 协议表加 `qwenpaw` |

P0 **不需要**改 `runtime/runner.py`：`Runtime.API` 已有 `stream()` 路径。
P1 服务管理器需要框架层支持（`AgentContext.service_url` 或 runtime service registry）。

---

## 13. 测试计划

### 13.1 适配器单测

- 请求体：`input` / `session_id` / `user_id` / `channel`；
- `X-Agent-Id` / `Authorization`；
- SSE 解析：
  - `created` / `in_progress` / `completed`；
  - 累计文本去重；
  - `usage`；
  - `status=failed` / `error`；
- 取消：`finally` 调用 `/api/console/chat/stop`；
- 404 / 409 / 401 的明确错误；
- session 事件只发一次。

### 13.2 服务冒烟

```bash
qwenpaw init --defaults
QWENPAW_WORKING_DIR=/tmp/qwenpaw-test \
  qwenpaw app --host 127.0.0.1 --port 18088
curl http://127.0.0.1:18088/api/healthz
curl -N -X POST http://127.0.0.1:18088/api/console/chat \
  -H 'Content-Type: application/json' \
  -H 'X-Agent-Id: default' \
  -d '{"input":[{"role":"user","content":[{"type":"text","text":"hi"}]}],"session_id":"s1","channel":"console"}'
```

断言：healthz 200、SSE 有 completed、stop 可中止长任务。

### 13.3 用 fake SSE server 做 CI

CI 不装 QwenPaw，用本地 fake FastAPI/HTTP server 模拟：

- `/api/healthz`；
- `/api/console/chat` SSE；
- `/api/console/chat/stop`；
- 401 / 404 / 409。

这样适配器测试不依赖 QwenPaw 重依赖。

---

## 14. 分阶段实施

### P0：外部常驻服务 + REST 适配器

1. QwenPaw 服务由部署层 / 用户启动；
2. 新增 `Runtime.API` 适配器；
3. 配置 `base_url` / `agent_id` / `token`；
4. SSE 解析、usage、stop、错误映射；
5. fake SSE 测试 + 真实服务冒烟；
6. 文档。

**验收**：平台能新建 QwenPaw 智能体，填服务地址后对话；取消能停；会话可续；用量入账。

### P1：平台托管服务

1. `QwenPawServiceManager`：按 owner 启动/停止、health、port、日志、重启；
2. 服务启动时配置 provider / model（API）；
3. 同步人格 / 技能 / MCP；
4. 多用户隔离；
5. 空闲停止策略。

### P2：深度集成

1. QwenPaw agent 创建 / 删除 / 模型切换 API；
2. 技能市场 / MCP 同步；
3. 压缩、权限、频道能力；
4. QwenPaw Hub。

---

## 15. 验收标准

- [ ] QwenPaw 服务常驻，不再每轮起停；
- [ ] 平台能配置 `base_url` / `agent_id` / token；
- [ ] SSE 文本 / 错误 / usage 正确；
- [ ] 取消/超时显式调用 `/chat/stop`；
- [ ] 同一 session 不并发，不同 session 可并发；
- [ ] 会话续接正确；
- [ ] 服务健康检查、启动超时、崩溃提示清晰；
- [ ] 密钥不进日志 / SSE / 接口；
- [ ] 多用户隔离明确（一用户一实例 / 独立 working dir）；
- [ ] 测试全绿，文档同步。

---

## 16. 风险与待确认

| 风险 | 处理 |
| --- | --- |
| QwenPaw 单用户模型 | 多用户必须一用户一实例或 Hub |
| 服务启动慢 / 重 | 常驻 + healthz + 启动超时；P1 服务管理器 |
| SSE `output` 是累计还是增量 | 用前缀去重兼容两种；真实联调确认 |
| 断开 SSE 不取消 | 必须显式 `/chat/stop` |
| 模型 / provider 配置复杂 | P0 外部配置；P1 用 API 同步 |
| 技能 / MCP 同步 | P0 先 `skills=False` / `mcp=False`；P1 再做 |
| 记忆双写 | 明确平台核心记忆 vs QwenPaw 原生记忆 |
| 服务暴露 | 只绑 127.0.0.1；跨机开认证 |
| QwenPaw 版本漂移 | 固定验证版本；错误可操作 |
| 端口 / 进程管理 | P1 服务管理器统一 |

---

## 17. 与 ACP 方案的关系

| 方案 | 状态 | 适用 |
| --- | --- | --- |
| **常驻 `qwenpaw app` + REST** | **P0 正式方案** | 默认 |
| 常驻 ACP 进程池（每对话一个 `qwenpaw acp` 常驻） | P1 备选 | 需要按对话强隔离、且能接受每对话一个重进程 |
| 每轮 `qwenpaw acp` | 不采用 | 启动成本太高 |

ACP 的协议细节保留在 `docs/计划任务/qwenpaw-接入方案.md`，作为「按会话 ACP」的参考；
正式接入以本文的常驻 REST 方案为准。
