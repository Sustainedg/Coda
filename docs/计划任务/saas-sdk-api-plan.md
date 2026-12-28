# 对外 SaaS SDK 接口与运行时纯底层下沉方案

> **状态**：设计提案，待拍板 / 开工。
> **架构基线**：本文严格承接 [SDK 化与 SaaS 多租户架构审查](../架构/sdk-multitenancy-review.md) 的 12 项原则，并与 [架构说明](../架构/architecture.md)、[对外 MCP Server](../功能文档/external-mcp-server.md) 保持分层一致。

---

## 1. 背景与目标

Coda 的适配器层（`agents/builtin/*`）与规范化事件协议（`agents/events.py`）已经把十余种异构 CLI / API 智能体收敛为统一契约，具备作为外部 SaaS 平台「多智能体能力底座」的基础。

但直接把现有接口暴露给外部 SaaS 存在三类问题：

1. **现有 `/api/*` 是面向自家 Web / Mobile / Desktop 的 BFF**：无版本号、掺杂界面字段（`unread`、`avatar_preset`、`participants`、`/reusable`）、大量接口返回无类型 `dict`、错误只有面向弹窗的中文文案，无法作为长期稳定的对外契约。
2. **现有 `/api/mcp`（对外 MCP Server）面向 LLM / AI 工具调用设计**：协议强制 JSON-RPC 2.0 封装、结果有 24 KiB UTF-8 截断、缺少毫秒级打字机 `message.delta` 流、缺少二进制附件上传与 Webhook、单一路由不利于 API 网关做路由级限流与监控。
3. **进程内嵌入整个后端不可行**：`runtime/manager.py`、`runtime/accounts.py`、`db.py`、`settings.py` 等依赖单进程全局单例与本地文件系统，不适合直接被外部 SaaS 进程 `import`。

**本方案目标**：

- 采用 **「Coda 独立部署为控制面服务 + 独立版本化对外接口 `/api/v1/*` + 多语言极薄 Client SDK」** 形态，让外部 SaaS 平台跨语言、低成本集成，并确保 **90% 的日常升级（加新内核、升级 CLI、改参数解析、调整内部网关/计费）对 SaaS 零代码改动**；
- **不做重型「一核两壳」重构**，保持现有 `mcp_server/` 完整独立、零回归风险；同时**只把 4 块纯底层、无协议耦合的能力下沉到 `runtime/` 共享**，消除独立接口带来的重复实现与口径漂移风险；
- 严格遵守渐进演进原则（不提前把单机形态改造成分布式集群），同时把多租户身份、安全边界与未来演进接口留干净。

---

## 2. 方案选型结论：为什么是「独立接口 + 纯底层下沉 `runtime/`」

| 方案 | 优点 | 缺点 | 结论 |
| --- | --- | --- | --- |
| 直接对 `/api/*` 包 SDK | 零后端开发 | BFF 跟着自家 UI 频繁变化，SaaS 被迫反复改代码 | **淘汰** |
| 只演进现有 `/api/mcp` | 前期代码最少、AI 客户端开箱即用 | 无打字机流式 delta、24 KiB 截断、无上传/Webhook/结构化错误码，传统 SaaS 体验差 | **保留给 AI 生态，不强充通用 SaaS API** |
| 强拆「一核两壳」（抽公共外部业务核） | 业务门面理论上只有一份 | 核易被 LLM 语义与程序语义撕裂（长出 `if is_mcp`）；需先大改 `mcp_server/` 及其守卫 | **不采用** |
| **独立 `sdk_api/`（`/api/v1`）+ 纯底层下沉 `runtime/`** | 契约完全面向 SaaS；零侵入现有 `mcp_server/`；顺应 Coda 旁路域架构；纯底层共用避免口径漂移 | 需建一套 `/api/v1` 路由与凭据管理；两个旁路域各自维护薄编排 | **采用** |

---

## 3. 总体分层与依赖方向

延续 `collab/`、`im/`、`mcp_server/` 的**旁路域 + 唯一运行边界**设计，新增独立旁路域 `backend/app/sdk_api/`：

```text
  Web / Mobile / Desktop        AI 客户端 / 编排平台          外部 SaaS 后端 / 前端 SDK
         │                              │                               │
     /api/*                         /api/mcp                        /api/v1/*
         ▼                              ▼                               ▼
     ┌────────┐                 ┌──────────────┐                ┌──────────────┐
     │  api/  │                 │ mcp_server/  │                │   sdk_api/   │
     │ (BFF)  │                 │ (已有，独立) │                │ (新增，独立) │
     │        │                 │  bridge.py   │                │  bridge.py   │
     └───┬────┘                 └──────┬───────┘                └──────┬───────┘
         │                             │                               │
         └─────────────────────────────┼───────────────────────────────┘
                                       ▼
        ┌───────────────────────────────────────────────────────────────────┐
        │                           runtime/                                │
        │  既有：service.py · runner.py · manager.py · skills.py · mcp.py   │
        │  下沉共享（纯底层，无协议耦合）：                                 │
        │    · observation.py     （Live ⇄ Persisted 统一观测投影）         │
        │    · workspace_files.py （工作区安全列举 / 探测 / 流式读写）       │
        │    · external_quota.py  （跨入口统一外部运行并发护栏）             │
        │    · access_scope.py    （服务端可信访问范围值对象）               │
        └──────────────────────────────┬────────────────────────────────────┘
                                       ▼
                           agents/（唯一扩展点，叶子层）
                                       ▼
               models / db / settings / security / auth_deps / attachments / devices
```

### 硬性依赖约束（配套 `backend/tests/test_sdk_api_architecture.py` 架构守卫）

1. **禁止横向耦合**：`sdk_api/` 与 `mcp_server/`、`im/`、`api/` 互相禁止 `import`（彻底物理隔离）。
2. **禁止反向依赖**：`agents/`、`runtime/`、`collab/`、`im/`、`mcp_server/` 均不得 `import app.sdk_api`。
3. **单一运行边界**：`sdk_api/` 内部只有 `sdk_api/bridge.py` 允许访问 `app.runtime.*` 与 `app.collab.*`；`router.py`、`schemas.py`、`errors.py`、`auth.py` 禁止绕过 `bridge.py` 直接碰运行层或对话业务表。
4. **零内核分支**：`sdk_api/` 与下沉的 `runtime/` 共享模块内严禁出现 `type_id == ...` 或任何具体内核 ID。
5. **下沉模块纯洁性**：`runtime/observation.py`、`runtime/workspace_files.py`、`runtime/external_quota.py` 严禁出现 `is_mcp`、`is_sdk` 等协议判断，也不依赖 FastAPI / HTTP 状态码 / MCP 24 KiB 截断。

---

## 4. 核心设计一：下沉到 `runtime/` 的纯底层共享能力

只下沉**真正容易漂移、且与具体外部协议无关**的纯底层能力，共 4 个小模块：

### 4.1 `runtime/observation.py` —— 统一观测投影

- **现状问题**：目前 [mcp_server/observer.py](../../backend/app/mcp_server/observer.py) 承担了「把运行态 `ActiveRun.events` 与落库态 `Message.parts` 投影成游标一致的结构化时间线」的重逻辑（连续 `message.delta` / `thinking.delta` 合并、剥离 `task_card` 围栏、配对 `tool_call` / `tool_result`、运行中断补 error、敏感词擦除），被锁在 `mcp_server/` 内部。
- **下沉内容**：
  - 将数据结构 `ObservedEntry`、`ToolCallView`、`OBSERVE_CHANNELS` 与纯投影函数（`project_live_events(...)`、`project_persisted_parts(...)`、`build_tool_calls(...)`、`build_run_summary(...)`）下沉至 `runtime/observation.py`；
  - 全部操作面向纯数据结构（事件列表 / parts 列表 / secrets 集合），**不持有数据库会话、不依赖 `McpCallContext`、不做 24 KiB 文本截断**。
- **两侧消费方式**：
  - `mcp_server/observer.py` 退化为薄适配层：调 `runtime/observation.py` 拿结构化结果，再按 MCP 规范做 24 KiB 截断与 LLM 提示文案拼装；
  - `sdk_api/bridge.py` 直接复用同一份投影提供 `GET /api/v1/runs/{run_id}`（运行总览 / 工具列表 / 分页日志），保证落库前后口径与 MCP 100% 一致。

### 4.2 `runtime/workspace_files.py` —— 工作区安全文件操作

- **现状问题**：`attachments.py` 已负责附件上传与单文件路径防穿越（`resolve_workspace_file`），但目录遍历、隐藏文件过滤、4096 字节二进制判别、64 KiB 流式分块按字符切片等逻辑目前散落在 `mcp_server/bridge.py` 中。
- **下沉内容**：
  - 复用叶子层 `attachments.py` 的路径安全校验，在 `runtime/workspace_files.py` 提供统一的工作区只读/写入原语：
    - `list_workspace_files(workspace, *, prefix, limit, cursor)`（拒绝隐藏文件与越界软链）；
    - `inspect_workspace_file(workspace, rel_path)`（先 `stat`、读前 4096 字节判二进制、推断 MIME）；
    - `read_workspace_text_slice(workspace, rel_path, *, offset, limit)`（64 KiB 分块流式解码）；
    - `open_workspace_file_stream(workspace, rel_path)`（供 `/api/v1` 二进制流式下载）；
    - 统一抛出带机器可读 `code` 的 `WorkspaceFileError`（如 `PATH_TRAVERSAL`、`FILE_NOT_FOUND`、`BINARY_NOT_TEXT`、`FILE_TOO_LARGE`）。
- **收益**：`mcp_server/`、`sdk_api/` 与后续工作区接口共用同一把路径安全尺子，不会出现一边防住了软链穿越、另一边漏掉的问题。

### 4.3 `runtime/external_quota.py` —— 跨入口统一外部运行并发护栏

- **现状问题**：[mcp_server/auth.py](../../backend/app/mcp_server/auth.py) 用模块级内存字典 `_slots` 限制单令牌并发；若 `sdk_api` 再各自维护一套内存计数器，MCP 占满 3 个 + SDK 占满 3 个会叠加压垮宿主机。
- **下沉内容**：
  - 提供统一的并发槽位管理器 `ExternalConcurrencyGuard`（初期单进程内存实现，接口签名支持异步 `try_acquire / release`，为未来切换 Redis 分布式锁预留替换点）；
  - 支持**两级护栏**：
    1. **全局外部运行上限**（新增配置 `CODA_EXTERNAL_MAX_CONCURRENT_RUNS`，默认如 `8`，跨 MCP 与 SDK 共同扣减）；
    2. **调用方级上限**（按 `bucket_key`，如 `mcp:<token_id>` 或 `sdk:<app_id>` 独立限流）。
  - 槽位统一绑定到 `ActiveRun` 或后台任务完成回调释放，避免异常路径泄漏槽位。

### 4.4 `runtime/access_scope.py` —— 服务端可信访问范围（最小语义落点）

承接 [sdk-multitenancy-review.md](../架构/sdk-multitenancy-review.md) §2：

- 定义不可变只读值对象 `AccessScope`（不含任何密钥、令牌明文或 ORM 对象）：
  ```python
  @dataclass(frozen=True, slots=True)
  class AccessScope:
      source: str                     # "web" | "desktop" | "mcp" | "sdk" | "im" | "device"
      app_id: str | None              # 已验证的宿主应用 ID（非调用方自报）
      tenant_id: str | None           # 服务端核实后的租户标识
      owner_id: str | None            # 映射到的内部归属用户 ID
      external_subject: str | None    # 宿主侧稳定主体 ID（仅用于审计与逻辑映射）
      actor: str                      # 实际调用方标识（如 "sdk_key:<id>"）
      allowed_agent_ids: frozenset[str] | None = None
      allowed_team_ids: frozenset[str] | None = None
  ```
- **核心原则**：`AccessScope` 只能由已验证凭据的鉴权层构造，绝不从请求体直接反序列化；`sdk_api` 率先完整使用，现有 Web / Desktop 入口不强制一次性改写，保持向后兼容。

---

## 5. 核心设计二：独立旁路域 `backend/app/sdk_api/`

### 5.1 模块布局

```text
backend/app/sdk_api/
  ├── __init__.py
  ├── tables.py        # 旁路表（sdk_apps / sdk_api_keys / sdk_subject_bindings / sdk_idempotency_keys）+ ADDITIVE_COLUMNS
  ├── errors.py        # 稳定机器可读错误码枚举 + 统一错误响应信封
  ├── auth.py          # csdk_ 令牌校验、作用域、外部主体解析、AccessScope 构造
  ├── schemas.py       # 严格强类型 Pydantic 请求/响应模型（禁止裸 dict，供 OpenAPI 生成 SDK）
  ├── bridge.py        # 唯一运行/协作边界（访问 runtime.* / collab.*）
  ├── webhooks.py      # （M3）异步 Webhook 签名投递、退避重试与投递日志
  ├── router.py        # 面向外部 SaaS 的公开协议路由：/api/v1/*
  └── admin_api.py     # 面向 Coda 管理员的配置路由：/api/sdk-apps（签发/吊销 Key、配白名单与限流）
```

路由挂载方式（[api/__init__.py](../../backend/app/api/__init__.py)）：
- 公开数据面挂在 `/api/v1`（通过 `CODA_SDK_API_ENABLED` 开关控制，默认开启或按部署关闭；桌面局域网模式默认**不**放行）；
- 管理面挂在 `/api/sdk-apps`（走现有 `current_user` + `require_user_token`，拒绝 `dev_` 设备令牌与局域网回环绕过）。

### 5.2 鉴权与外部主体隔离模型

1. **独立凭证格式**：`csdk_` + 64 位随机十六进制（256 位熵），数据库只存 `sha256` 哈希与掩码，明文仅创建时返回一次。
2. **禁止本地降级**：`/api/v1/*` **绝不**接受 JWT、`pat_`、`dev_`、`cmcp_` 或 URL query 令牌；桌面回环免登与虚拟管理员规则一律不生效；`CODA_AUTH_ENABLED=false` 时也要求显式配置开关或拒绝托管模式回退（遵守审查文档 §2.2）。
3. **细粒度 Scope**：
   - `agents:read`（查询白名单智能体与能力）
   - `sessions:write`（创建 / 查询 / 重置 / 删除对话）
   - `runs:write`（发起运行 / 订阅 SSE / 取消 / 查询运行状态）
   - `files:read` / `files:write`（工作区产物读取与附件上传）
   - `usage:read`（查询本应用 / 租户维度的用量与费用）
   - `collab:write`（可选，M3 协作编排）
4. **外部租户与主体映射（避免 SaaS 终端用户重新注册 Coda）**：
   - SaaS 后端使用 `Authorization: Bearer csdk_...` 调用，可选通过请求头传递 `X-External-Tenant` 与 `X-External-User`；
   - **归属解析策略分两档（按 App 配置明确声明）**：
     - **应用单主体模式（M1 默认，最快落地）**：所有会话归属该 App 绑定的内部 `owner_id`，并通过 `external_tenant_id` + `external_user_id` 元数据列在会话级强制过滤，禁止跨外部主体访问对话；
     - **外部主体独立映射模式（M2 增强）**：通过 `sdk_subject_bindings(app_id, external_tenant_id, external_user_id) → internal_user_id`（服务端自动创建无口令外部主体用户行，明确标记 `auth_mode="external"`，禁止本地口令登录、不触发首次注册管理员规则），让每个外部终端用户在资产、记忆、工作目录维度彻底独立。
   - **强制约束**：请求体中禁止出现 `owner_id` 字段；外部主体一旦停用，立即拒绝新运行并取消相关活动任务。

### 5.3 公开契约 `/api/v1/*` 清单

#### 统一错误信封（全接口强制）

```json
{
  "error": {
    "code": "RUN_CONFLICT",
    "message": "当前会话已有正在执行的运行，请等待结束或先取消",
    "retryable": true,
    "request_id": "req_01J...",
    "details": {
      "active_run_id": "run_..."
    }
  }
}
```

固定错误码集合（新增只增不删、不改语义）：
`UNAUTHORIZED`（401）、`FORBIDDEN_SCOPE`（403）、`AGENT_NOT_ALLOWED`（403）、`NOT_FOUND`（404）、`RUN_CONFLICT`（409）、`IDEMPOTENCY_CONFLICT`（409）、`PAYLOAD_TOO_LARGE`（413）、`VALIDATION_ERROR`（422）、`CONCURRENCY_LIMIT_EXCEEDED`（429）、`QUOTA_EXCEEDED`（429）、`UPSTREAM_ERROR`（502）、`INTERNAL_ERROR`（500）。

#### 核心端点（6 组极简原语）

| 分组 | 方法与路径 | 说明 |
| --- | --- | --- |
| **Agents** | `GET /api/v1/agents` | 列出当前 Key 白名单内可见的智能体（ID、名称、简介、能力标记、默认模型；不含系统提示词、密钥、网关细节） |
| **Sessions** | `POST /api/v1/sessions` | 创建会话（指定 `agent_id`、可选 `title`、`model`、`metadata`；**禁止调用方传任意宿主机 `workspace_dir`**，由服务端分配受控目录） |
| | `GET /api/v1/sessions` | 游标分页列出会话（支持按 `external_user_id` / `agent_id` 过滤，严禁全表拉取） |
| | `GET /api/v1/sessions/{id}` | 获取会话详情与当前活动运行摘要 |
| | `GET /api/v1/sessions/{id}/messages` | 游标分页获取消息历史（结构化 parts，不暴露内部 ORM 原样字段） |
| | `POST /api/v1/sessions/{id}/reset` | 重置内核会话记忆与摘要 |
| | `DELETE /api/v1/sessions/{id}` | 取消运行并清理会话、消息与隔离目录 |
| **Runs** | `POST /api/v1/sessions/{id}/runs` | 发起一轮运行；支持 `Idempotency-Key` 请求头、支持 `stream: true`（直接返回 SSE 流）或 `stream: false`（立即返回 `202 Accepted` + `run_id`）、可选 `auto_title: false`（默认关闭 UI 起标题副流程）、可选 `webhook_url`（M3） |
| | `GET /api/v1/runs/{run_id}` | 读取统一观测总览（复用 `runtime/observation.py`：状态、阶段、文本、结构化工具列表、用量、错误） |
| | `GET /api/v1/runs/{run_id}/events` | 订阅该运行的原生规范化 SSE 事件流，支持 `after_seq` / `Last-Event-ID` 断线重连续传与 15s 心跳 |
| | `POST /api/v1/runs/{run_id}/cancel` | 取消指定运行（幂等：已结束返回当前终态） |
| **Files** | `POST /api/v1/sessions/{id}/files` | 上传附件（multipart/form-data，落入受控工作区 `attachments/`，返回逻辑 `file_path`） |
| | `GET /api/v1/sessions/{id}/files` | 列出工作区文件（复用 `runtime/workspace_files.py`） |
| | `GET /api/v1/sessions/{id}/files/{path}` | 下载二进制文件或分段读取文本 |
| **Usage** | `GET /api/v1/usage` | 按时间区间、`external_tenant_id`、`external_user_id`、`run_id` 查询 token 用量与费用明细 |
| **Collab**（M3） | `GET /api/v1/collab/teams` / `POST /api/v1/collab/runs` / `GET /api/v1/collab/runs/{id}` / `.../events` / `.../cancel` | 按需开放多智能体协作编排与观测 |

#### SSE 事件契约（面向程序与前端打字机 UI）

直接透传 Coda 规范化事件协议的稳定子集，并每条附带会话运行内递增的 `seq`（作为 SSE `id:` 字段支持原生 `Last-Event-ID` 续传）：

```text
id: 12
event: message.delta
data: {"seq":12,"run_id":"run_...","type":"message.delta","text":"正在分析..."}

id: 13
event: tool.call
data: {"seq":13,"run_id":"run_...","type":"tool.call","call_id":"c1","name":"search","input":{...}}

id: 14
event: run.finished
data: {"seq":14,"run_id":"run_...","type":"run.finished","status":"ok","usage":{...}}
```

- **过滤内部传输噪声**：不向外部暴露 `task_card` 内部围栏细节或未脱敏日志；所有文本/工具输出均经过 `credentials.scrub` 脱敏。

---

## 6. 版本治理与「升级免改代码」保障机制

要让外部 SaaS 在 Coda 日常升级时**不用改代码、甚至不用重发版**，必须用自动化测试钉死以下 4 条契约铁律：

1. **Additive-Only（只增不删、只宽不严）**：
   - `/api/v1` 响应只允许新增**可选字段**，禁止删除、改名或收窄已有字段类型；
   - 请求参数新增必须带默认值，不得把原可选参数改为必填；
   - 新增事件类型不得破坏老消费者。
2. **Client SDK 容错规范**：
   - 官方提供的薄 SDK（TypeScript / Python，位于独立目录 `sdks/typescript/`、`sdks/python/`，通过 OpenAPI 生成类型 + 手写 ~200 行 SSE 迭代与 `Last-Event-ID` 重连封装）必须做到：**反序列化忽略未知字段、事件分发器对未知事件类型默认透传或忽略（不抛异常）**。
3. **OpenAPI 快照守卫**：
   - 新增 `backend/tests/test_sdk_v1_contract.py` 导出 `/api/v1` 的 OpenAPI Schema 快照并做向后兼容检查（破坏性字段变更直接红灯阻断 CI）。
4. **多版本演进规则**：
   - 任何破坏性改动一律开启 `/api/v2`，`/api/v1` 保持只维护状态并给予明确废弃窗口（响应头返回 `Deprecation` / `Sunset`）。

---

## 7. 安全边界与非目标（与多租户审查对齐）

在当前单机 / SQLite / 本地子进程架构下，**必须向接入方明确声明以下安全边界，不得越界承诺**：

1. **执行隔离边界**：`runtime/isolation.py` 只隔离技能与 MCP 配置，**不是 OS 级进程沙箱**。
   - 在容器 / microVM 执行面落地前，通过 `/api/v1` 暴露给互不信任外部终端用户的智能体，**应默认限定为进程内 API 内核或无任意 shell 权限的受控智能体**；若需开放 Claude Code / Codex 等带宿主机 shell 的 CLI 内核，当前阶段必须采用 **「每租户独立 Coda 容器/实例部署」**。
2. **高权限能力默认关闭**：
   - `/api/v1` 创建的会话**禁止**指定宿主机绝对 `workspace_dir`；
   - **禁止**向外部 SDK 开放系统管理 MCP（`coda_admin_mcp_server`）、内核安装/更新/登录接口与共享账号切换；
   - 未具备租户级隔离后端前，**禁止**把本机共享 Basic Memory 作为多租户私有记忆后端。
3. **明确本期不做（防过度设计）**：
   - 不在 M0–M2 强制迁移 PostgreSQL 或引入 Redis / K8s；
   - 不修改既有 Web / Mobile / Desktop 的 `/api/*` BFF 行为；
   - 不删除或重构现有 `mcp_server/` 的协议与前端配置面板。

---

## 8. 分阶段实施路线图

### M0：纯底层下沉与零回归验证（预计 2~3 天）
- [ ] 新增 `backend/app/runtime/observation.py`，从 `mcp_server/observer.py` 抽离纯投影逻辑；`mcp_server/observer.py` 改为薄封装调用。
- [ ] 新增 `backend/app/runtime/workspace_files.py`，统一目录列举、安全路径检查、二进制探测与分块流式读取；`mcp_server/bridge.py` 切入复用。
- [ ] 新增 `backend/app/runtime/external_quota.py`（全局 + 分桶两级并发槽位）与 `backend/app/runtime/access_scope.py`（只读 `AccessScope`）；`mcp_server/auth.py` 切入复用 `external_quota`。
- [ ] 同步更新 `backend/tests/test_mcp_server_architecture.py`（允许 `mcp_server/bridge.py` 与 `auth.py` 经规定边界调用下沉模块），确保现有全量 `bash scripts/test.sh` 全绿。

### M1：`sdk_api/` 核心骨架与最小可用 `/api/v1`（预计 4~5 天）
- [ ] `sdk_api/tables.py`：定义 `sdk_apps`、`sdk_api_keys`、`sdk_idempotency_keys` 旁路表及 `ADDITIVE_COLUMNS` + `_REQUIRED_INDEXES`（在 `db.py` 登记）。
- [ ] `sdk_api/errors.py` & `sdk_api/auth.py`：实现 `csdk_` 鉴权、Scope、白名单、禁止本地免登降级、构造 `AccessScope`。
- [ ] `sdk_api/schemas.py`、`sdk_api/bridge.py`、`sdk_api/router.py`：实现 `Agents`、`Sessions`、`Runs`（含 `stream: true|false`、SSE `after_seq` / `Last-Event-ID` 续传、取消）、`auto_title` 可控开关。
- [ ] 新增 `backend/tests/test_sdk_api_architecture.py`（守卫隔离方向与零内核分支）及功能/隔离负例单测（跨 App、跨外部主体、白名单越权、并发上限、取消与异常释放）。

### M2：文件、幂等、用量与管理面（预计 3~4 天）
- [ ] 实现 `/api/v1/sessions/{id}/files` 上传/列举/下载（复用 `runtime/workspace_files.py` 与 `attachments.py`）。
- [ ] 实现 `Idempotency-Key` 幂等去重（相同 Key + 相同载荷返回既有 Run 句柄，载荷冲突返回 `409 IDEMPOTENCY_CONFLICT`）。
- [ ] 实现 `/api/v1/usage` 按外部应用/租户/用户/Run 聚合查询；在 `usage_records` 补 `sdk_app_id` 可选列（遵循 `ADDITIVE_COLUMNS`）。
- [ ] 实现 `sdk_api/admin_api.py`（`/api/sdk-apps` 管理接口）与轻量管理面板，支持签发/轮换/吊销 `csdk_`、配置白名单与并发额度。
- [ ] （按需）实现 `sdk_subject_bindings` 外部主体独立映射模式。

### M3：异步 Webhook、协作接口与薄 Client SDK（预计 3~5 天）
- [ ] `sdk_api/webhooks.py`：支持运行终态 / 关键事件异步推送、HMAC-SHA256 签名与指数退避重试，投递目标接入 `app/egress.py` 防 SSRF。
- [ ] 实现 `backend/tests/test_sdk_v1_contract.py`（OpenAPI `/api/v1` 向后兼容守卫）。
- [ ] 在 `sdks/typescript/` 与 `sdks/python/` 产出极薄 Client SDK（OpenAPI 生成强类型 + 手写 SSE 流式重连器与容错解析）。
- [ ] 按需开放 `/api/v1/collab/*` 协作编排端点。

### M4：规模化与强沙箱演进（按真实业务体量触发，不提前建设）
- [ ] **数据库升级**：从 SQLite 迁移至 PostgreSQL + Alembic（保持单机版仍可用 SQLite）。
- [ ] **运行时状态外置**：将 `runtime/manager.py` 的事件缓冲与 `runtime/external_quota.py` 切换为 Redis Streams + 分布式锁，支持多 Worker / 多实例无状态扩容。
- [ ] **控制面与沙箱执行面分离**：沿着现有 [devices/dispatch.py](../../backend/app/devices/dispatch.py) 的远程执行协议演进，将执行端抽象为容器 / microVM Worker 池，为外部多租户安全开放 CLI 代码执行类智能体。

---

## 9. 验收标准（最小验证集）

1. **架构守卫全绿**：`test_architecture.py`、`test_mcp_server_architecture.py`、`test_sdk_api_architecture.py`、`test_docs_consistency.py` 全部通过。
2. **零回归**：现有 Web / Mobile / Desktop 对话与对外 MCP Server 全量测试无退化；MCP 与 SDK 共享同一全局并发上限，叠加压测不突破阈值。
3. **多租户与负例隔离**（对照审查文档 §6）：
   - 两个 App 传入相同的 `X-External-User: 42`，会话、消息、文件、用量完全隔离，互相访问返回 `404`；
   - 缺少令牌、使用 `pat_` / `cmcp_` / `dev_` 令牌或桌面回环无令牌调用 `/api/v1/*`，一律返回 `401`；
   - 请求越权智能体、尝试传入 `../` 路径穿越或宿主机绝对路径，一律被明确错误码拦截；
   - `Idempotency-Key` 并发重放只触发一次真实运行；断线后带 `Last-Event-ID` 重连不丢事件、不中断后台运行。
4. **契约稳定性**：模拟新增一个可选响应字段与一个未知 SSE 事件类型，老版本薄 Client SDK 正常消费不报错。

---

## 10. 开工前待拍板问题

1. **首批接入 SaaS 的形态**：是内部业务系统（可信任同网段）还是对外商业化多租户 SaaS？这决定 M1 是否需要同步启用「外部主体独立映射」以及是否放开 CLI 内核。
2. **首批薄 Client SDK 语言**：优先 TypeScript（Node / 浏览器 BFF）还是 Python，或两者同时产出？
3. **Webhook 优先级**：首批调用方是否主要是长耗时异步任务（需要把 Webhook 从 M3 提前到 M1/M2）？
4. **凭据入口收口**：后台管理界面是把「外部 SDK 应用」单独建一个设置页，还是与「外部 MCP」「API Key」统一收进「开放平台 / 集成凭据」一级分组下展示？
