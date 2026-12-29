# 对外 MCP Server

> **实施状态**：M1–M3 已完成（协议、鉴权、工具与资源、观测投影、协作编排、stdio 代理、管理接口、前端面板与测试）；M4（`admin_ro` / `admin_rw` 平台配置管理工具）仅预留作用域、尚未绑定工具，属可选增强；另有一项已知边界（出站 MCP 未透传 `X-Coda-Hop-Count`）。详见 §10。

## 1. 功能定位

Coda 作为标准 **MCP Server** 对外提供服务，让 Cursor、Claude Code、Claude Desktop、Codex、Antigravity 等外部客户端安全地调用 Coda 的智能体与多智能体协作组，并通过多种互补视图观测运行进度、工具调用与报错根因。

对外 MCP 是**入站 MCP**（Coda 作 Server），与 `runtime/mcp.py` 管理的**出站 MCP**（Coda 作 Client）职责和安全边界完全不同，物理隔离在独立旁路域 `backend/app/mcp_server/`。

## 2. 模块与边界

| 模块 | 职责 |
| --- | --- |
| `protocol.py` | 纯协议叶子：JSON-RPC 2.0 封包、MCP 握手版本、错误码、工具/资源结构；只依赖标准库与 Pydantic |
| `tables.py` | 旁路表 `mcp_access_tokens`（`cmcp_` 令牌只存 sha256）与 `ADDITIVE_COLUMNS` 登记 |
| `auth.py` | 令牌签发/校验、作用域、智能体/协作组白名单、hop 深度、令牌级并发槽位 |
| `registry.py` | `@register_tool` / `@register_resource`、按作用域动态裁剪、参数校验与统一错误包装 |
| `bridge.py` | **唯一运行/协作边界**：所有对 `runtime.*` / `collab.*` 的访问都经此模块 |
| `observer.py` | 统一观测投影：运行态 `ActiveRun` 与落库态 `Message.parts` / `CollabStep.parts` 对齐 |
| `tools/*` | 插件化工具模块（`agents` / `observe` / `conversations` / `collab` / `resources`），由 `tools/__init__.py:load_all()` 登记 |
| `transport.py` | Streamable HTTP `/api/mcp`：JSON 响应、SSE 进度/日志、Session、心跳与取消等待 |
| `api.py` | 管理面 `/api/mcp-tokens`：令牌 CRUD、一次性明文与客户端配置片段 |
| `scripts/mcp/coda_mcp_proxy.py` | 极薄 stdio → Streamable HTTP 代理，兼容纯 stdio 客户端 |

依赖方向约束（有 `backend/tests/test_mcp_server_architecture.py` 守卫）：

- `agents/`、`runtime/`、`collab/`、`im/` 不得反向 `import app.mcp_server`。
- `tools/*`、`observer.py`、`transport.py`、`registry.py` 不得直接依赖 `runtime` / `collab` / `api` / `db` / `models`。
- `api.py` 只依赖 `db` / `models` / `auth_deps` / `settings` / `mcp_server.*`。
- `mcp_server/` 内不出现具体内核 id 或 `type_id == ...` 分支。

## 3. 接入方式

### 3.1 Streamable HTTP

- 协议端点：`POST /api/mcp`（`Content-Type: application/json`，`Accept` 可带 `text/event-stream`）。
- 管理端点：`/api/mcp-tokens`。
- 鉴权：`Authorization: Bearer cmcp_...`。不接受 JWT、`pat_`、`dev_` 或 URL query 令牌；桌面本机回环也不豁免。
- 仅当 `CODA_AUTH_ENABLED=false` 时退回本机无鉴权模式。
- `GET /api/mcp` 固定返回 `405`（不开放独立 GET SSE 流，所有通知随 POST SSE 下发）；`DELETE /api/mcp` 删除会话。
- 支持协议版本：`2025-03-26`、`2024-11-05`；未知版本回最新版。
- 客户端请求 `initialize` 后获得 `Mcp-Session-Id`；后续可带会话头使用会话级日志级别，也可无状态请求。无效或他人的会话头返回 `404`。
- 服务端重启后会话表清空；`coda_mcp_proxy.py` 遇 `404` 会清空旧会话并自动重试一次。

### 3.2 纯 stdio 客户端

`scripts/mcp/coda_mcp_proxy.py` 只做逐行 JSON-RPC 转发，环境变量：

- `CODA_MCP_URL`：端点地址，默认 `http://127.0.0.1:8010/api/mcp`
- `CODA_MCP_TOKEN`：`cmcp_...` 令牌
- `CODA_MCP_TIMEOUT`：单次请求超时秒数，默认 `240`

代理支持 JSON 与 SSE 响应、自动记住 `Mcp-Session-Id`；诊断日志只写 stderr。管理接口返回的 stdio 配置使用脚本绝对路径，避免客户端工作目录不在仓库根时找不到脚本。

### 3.3 桌面端局域网与回环

- `CODA_MCP_SERVER_ENABLED`（默认 `true`）：关闭时 `/api/mcp` 返回 `404`。
- `CODA_DESKTOP_LAN_MCP_ENABLED`（默认 `true`）：桌面端开启「允许局域网连接」时默认一并放行 `/api/mcp`（端点自身强制 `cmcp_` 令牌鉴权，回环亦不豁免）；设为 `false` 可单独关闭局域网访问 `/api/mcp`。管理接口 `/api/mcp-tokens` 永不随局域网放行。
- `CODA_MCP_SERVER_MAX_HOP_DEPTH`（默认 `2`）：读取 `X-Coda-Hop-Count`，达到上限时 `tools/call` 返回 `isError: true` 拦截疑似回环。
- **已知边界**：当前只做入站跳数校验；出站 HTTP MCP 客户端尚未自动递增并透传 `X-Coda-Hop-Count`。

### 3.4 跨机器 / Docker / 直接运行接入说明

- 服务监听：直接运行或容器部署需监听 `0.0.0.0`（`scripts/serve.sh`、`docker/docker-compose.yml` 默认如此，或 `uvicorn --host 0.0.0.0 --port 8010`）。
- 对外地址：设置 `CODA_PUBLIC_BASE_URL`（例如 `https://coda.example.com` 或 `http://192.168.1.10:8010`），管理接口返回的端点与客户端配置片段会读取该地址；未设置时回退当前请求来源，本机以 `127.0.0.1` 打开页面时前端可手动改成服务器 IP / 域名。
- 反向代理：关闭响应缓冲（如 Nginx `proxy_buffering off`）并透传 `Mcp-Session-Id` 请求 / 响应头，避免 SSE 进度与心跳被攒到收尾。
- 防火墙：跨机器访问时需放行服务器专用网络端口；管理接口 `/api/mcp-tokens` 仍按用户鉴权，不随桌面局域网放行。
- 浏览器跨域客户端：`CORSMiddleware` 已暴露 `Mcp-Session-Id` 响应头，跨域请求可读取会话头。

## 4. 令牌、作用域与归属

### 4.1 令牌

- 格式：`cmcp_` + 64 位十六进制（256 位随机熵，总长 69）；库中只存 sha256 与展示掩码。
- 明文只在 `POST /api/mcp-tokens` 响应出现一次；列表只回掩码。
- 支持启停、编辑、吊销（写 `revoked_at`，立即失效）、删除、过期时间与最近使用时间节流更新。
- **已吊销令牌禁止再 PATCH**（返回 `409`），避免出现「已吊销但 enabled=true」的矛盾状态。
- 改口令 / 管理员重置口令会吊销该用户的全部 MCP 令牌。
- 令牌管理接口拒绝设备令牌（`dev_`）调用。

### 4.2 作用域

| Scope | 解锁能力 |
| --- | --- |
| `agents`（默认） | 智能体列表、`coda_chat`、取消运行、运行总览 / 日志 / 工具审计、`coda://agents`、`coda://runs/*` |
| `conversations_ro` | 历史对话摘要 / 消息 / 任务卡 |
| `files_ro` | 对话工作目录文件列表与只读内容 |
| `trace_ro` | `coda_chat(enable_trace=true)` 与 `coda_get_run_trace` |
| `collab` | 协作组列表、启动 / 回复 / 取消协作与协作观测 |
| `admin_ro` / `admin_rw` | M4 预留，当前无工具绑定 |

`tools/list` 与 `resources/list` 按令牌作用域动态裁剪；无权工具调用返回 JSON-RPC `-32601`。

### 4.3 白名单与多用户归属

- `allowed_agent_ids` / `allowed_team_ids` 为空表示归属用户全部资产；非空时在列表、调用、续接已有对话与协作观测中均二次校验。
- 白名单校验按**令牌归属用户**（`row.owner_id`）而不是当前操作者校验；管理员可管理他人令牌，但只能选择令牌主人名下的智能体 / 协作组。
- 对话、运行日志、工作目录文件、轨迹严格按令牌归属用户校验（管理员也不豁免）。
- 管理面令牌列表与前端「外部 MCP」面板展示/过滤归属用户的资产；鉴权关闭时按无归属语义放行。
- 单令牌并发上限默认 3；查询进度与取消不占并发槽位。
- `coda_list_conversations` 的智能体白名单过滤下推到 SQL，分页与 offset 语义正确。

## 5. 协议行为

- 方法：`initialize`、`ping`、`logging/setLevel`、`tools/list`、`tools/call`、`resources/list`、`resources/templates/list`、`resources/read`，以及通知 `notifications/initialized`、`notifications/cancelled`。
- JSON-RPC 错误码：`-32700` 解析失败、`-32600` 非法请求、`-32601` 未知方法/无权工具/不可见资源、`-32602` 参数校验失败、`-32603` 内部错误（不回显堆栈与密钥）。
- 业务执行错误返回正常 result 且 `isError: true`，文本为可读中文原因。
- `tools/call` 命中 `supports_progress` 工具（`coda_chat`）且 `Accept` 含 `text/event-stream`、`_meta.progressToken` 存在时，返回 SSE：`notifications/progress`、`notifications/message`（按 `logging/setLevel` 过滤）、15 秒心跳注释行与最终 JSON-RPC 响应。
- `notifications/cancelled` 仅中断客户端等待，默认不取消已下发的后台 Coda 运行；真正取消用 `coda_cancel_run`。
- 工具结果单次上限 24 KiB，按 **UTF-8 字节**截断并给出 `truncated: true` 与分页读取指引。

## 6. 工具与 Resources

### 6.1 工具

- 智能体与执行：`coda_list_agents`、`coda_chat`（`wait_seconds=0` 异步句柄；默认 45 秒软等待，超时不取消）、`coda_cancel_run`
- 观测排障：`coda_get_run_summary`、`coda_read_run_log`、`coda_list_tool_calls`、`coda_get_tool_call`、`coda_get_run_trace`
- 历史与文件：`coda_list_conversations`、`coda_get_conversation`、`coda_list_workspace_files`、`coda_read_workspace_file`
- 协作：`coda_list_teams`、`coda_start_collab`、`coda_get_collab_summary`、`coda_read_collab_timeline`、`coda_get_collab_step_detail`、`coda_reply_collab`、`coda_cancel_collab`

工作目录读取先 `stat` 获取体积，仅读前 4096 字节判二进制；文本文件按 64 KiB 字节块流式解码，按字符偏移切片并统计 `total_chars`，不把整文件读入内存。隐藏路径、`..` 穿越与越界软链接一律拒绝。

### 6.2 Resources

- 静态：`coda://agents`
- 模板：`coda://runs/{run_id}/summary|output|tools|tools/{call_id}|logs`
- 对话：`coda://conversations/{id}/messages|task-card|files/{path}`
- 协作：`coda://collab/{collab_run_id}/tickets|steps/{step_id}`

资源与工具共用 `bridge.py` / `observer.py` 的归属与投影口径。

## 7. 观测投影与持久化

### 7.1 五种互补视图

1. 总览仪表盘：`coda_get_run_summary`（状态、当前阶段、活跃工具、统计、最近活动、错误、回复尾部、任务卡）
2. 通道化增量日志：`coda_read_run_log`（`output` / `thinking` / `tools` / `logs` / `errors` / `task_card`，`after_cursor` 续读）
3. 工具执行审计：`coda_list_tool_calls` + `coda_get_tool_call`（失败过滤、偏移分段读长输出）
4. 深度 Trace：`coda_get_run_trace`（`trace_ro`，按 `seq` 游标与类型过滤）
5. 实时推送与只读 Resources：POST SSE + `coda://*`

### 7.2 游标对齐

- 运行态把连续 `message.delta` / `thinking.delta` 合并为同一逻辑条目；落库态直接投影 `Message.parts`，两边条目序号一致。
- 运行态文本剥掉 `task_card` 围栏后若为空，直接丢弃该条目；`task_card` 事件不占观测游标位，统一走 `summary.task_card` 与对话任务卡接口/资源，避免 Live → Persisted 游标偏移。
- 运行态末尾仍在增长的 `text` / `thinking` 标记 `in_progress`，`coda_read_run_log` 不推进 `next_cursor`，只给 `live_tail` 预览，待落库后再返回完整块。
- 工具调用按 `call_id` 配对 `tool_call` / `tool_result`；运行结束时仍无返回的工具标为 `error` 并提示「运行中断，未收到工具返回」。

### 7.3 持久化

- `messages.run_id` 是本轮运行 id（本机与远程两条准备路径都在落库助手消息前预生成并传入运行表）；`messages` 旧库通过 `ADDITIVE_COLUMNS` 补列，索引 `ix_messages_run_id` 登记在 `db._REQUIRED_INDEXES`。
- `consume_run` 将 `tool_call` / `tool_result` 的 `ts` 与 `duration_ms` 写入 `parts`；脱敏后的 `log`（最多 200 条，超限后 warn/error 至多再保留 50 条并记截断说明，单条 2000 字）与 `error` 也写入 `parts`。`command` / `debug` 级内部诊断日志不写入用户消息过程。
- 网页/移动端气泡与对话导出都会忽略 `log` / `error` 块，不会混入智能体正文。
- 协作步骤直接复用同一份 `project_parts` / 工具配对逻辑。

## 8. 配置与前端

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `mcp_server_enabled` | `true` | 对外 MCP 总开关；关闭时 `/api/mcp` 返回 404 |
| `mcp_server_max_hop_depth` | `2` | 入站 hop 深度上限 |
| `desktop_lan_mcp_enabled` | `true` | 桌面局域网是否一并放行 `/api/mcp`（强制 `cmcp_` 令牌鉴权，`/api/mcp-tokens` 永不放行）；设为 `false` 可单独关闭 |

前端入口：设置页「外部 MCP」标签（`ExternalMcpPanel.tsx`）：令牌列表、新建/编辑、作用域多选、智能体/协作组白名单（按令牌归属用户过滤）、并发上限、有效期、启停/吊销/删除，以及签发后一次性明文与 Claude Code / Cursor / stdio 代理三种配置片段复制。桌面端开启局域网访问时展示本机与全部局域网端点，新令牌配置支持切换局域网 / 本机端点或自定义编辑地址后实时重算配置（纯函数在 `frontend/src/lib/mcpClientConfig.ts`）。

## 9. 验证

```bash
bash scripts/test.sh
cd frontend && npm run build
```

新增测试：`tests/test_mcp_server_architecture.py`、`test_mcp_server_protocol.py`、`test_mcp_server_auth.py`、`test_mcp_server_observe.py`、`test_mcp_server_stream_and_resources.py`、`test_mcp_server_collab.py`、`test_coda_mcp_proxy.py`。

## 10. 实施状态与未完成项

### 10.1 已完成（M1–M3）

| 范围 | 状态 | 落地位置 |
| --- | --- | --- |
| 独立旁路域与分层守卫 | ✅ 已完成 | `backend/app/mcp_server/`、`tests/test_mcp_server_architecture.py` |
| JSON-RPC 2.0 / MCP 协议叶子 | ✅ 已完成 | `protocol.py` |
| `mcp_access_tokens` 表与旧库补列登记 | ✅ 已完成 | `tables.py`、`db.py` |
| `cmcp_` 令牌签发/校验/作用域/白名单/并发/过期/吊销及改口令联动 | ✅ 已完成 | `auth.py`、`api.py`、`api/auth.py` |
| Streamable HTTP `/api/mcp`（会话、SSE、心跳、取消、hop 入站拦截） | ✅ 已完成 | `transport.py` |
| 工具注册中心与 19 个工具（agents / observe / conversations / collab） | ✅ 已完成 | `registry.py`、`tools/*.py` |
| 只读 Resources（`coda://agents` 与运行/对话/协作资源模板共 11 项） | ✅ 已完成 | `tools/resources.py` |
| 统一观测投影、游标对齐与 `run_id` / `parts` 持久化 | ✅ 已完成 | `observer.py`、`bridge.py`、`runtime/service.py` |
| 管理面 `/api/mcp-tokens` 与前端「外部 MCP」面板 | ✅ 已完成 | `api.py`、`ExternalMcpPanel.tsx` |
| 纯 stdio 代理与桌面打包校验 | ✅ 已完成 | `scripts/mcp/coda_mcp_proxy.py`、`desktop/scripts/prepare-backend.mjs` |
| 配置门控与局域网放行策略 | ✅ 已完成 | `settings.py`、`lan_guard.py` |
| 自动化测试（7 个文件，最近一次运行 52 项通过） | ✅ 已完成 | `backend/tests/test_mcp_server_*.py`、`test_coda_mcp_proxy.py` |

### 10.2 未完成 / 可选后续

| 项 | 状态 | 说明 |
| --- | --- | --- |
| M4：`admin_ro` / `admin_rw` 平台配置管理工具 | ⏳ 未实现（可选） | 作用域元数据与令牌勾选已预留，但当前没有任何工具绑定；默认不勾选，不影响现有功能与安全边界。平台已有等价的「系统管理 MCP」（`scripts/mcp/coda_admin_mcp_server.py`），如要做 M4 需另行评审写操作授权、`confirm=true` 与审计口径 |
| 出站 `X-Coda-Hop-Count` 透传 | ⏳ 未实现（已知边界） | 当前只做入站跳数校验；出站 HTTP MCP 客户端尚未自动递增并透传该请求头，防回环闭环可按需补齐 |
