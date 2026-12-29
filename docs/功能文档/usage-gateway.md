# 上下文计量与记录网关（功能文档）

> 关联文档：`docs/架构/architecture.md` §4.4 / §4.5、`docs/说明/context-usage.md`、
> `docs/功能文档/上下文窗口与自动压缩.md`、`docs/功能文档/轨迹调试视图.md`、
> `docs/架构/usage-normalization.md`

本文是「计量 / 记录网关 / 成本」这条链路的**现状说明书**：能做什么、口径是
什么、怎么配置、边界在哪。实现口径见 `docs/说明/context-usage.md` 与代码注释。

---

## 1. 解决什么问题

改造前，平台只能看到**内核上报的二手数据**：CLI 拿 `base_url + api_key` 直连上游，平台
等 `stream-json` / `result` 事件上报 token。于是：

- 内核不报 → 只能按内容估算，窗口数字不准；
- 用量读 `messages.usage`，删对话 / 删消息用量就消失；
- 同一请求多次上报 / 重试无法请求级去重；
- 没有成本口径。

现在的目标是：**平台自己过磅（一手账本）+ 原生解析兜底 + 历史消息一次性回填**，并且**不重复记账**。

---

## 2. 总体架构

```text
[scoped] CLI ──► 本机记录网关 ──► 上游（同协议直通，平台注入密钥）
                    │ 响应终态读 usage
                    ▼
              usage_records（单一账本）
                    ▲
 [native] 适配器解析内核事件 ──┘（运行中实时更新同一行）

用量页 / 上下文面板 / 审计 / 成本 都读这个账本
```

三条链路的权威边界：

| 形态 | 请求走向 | 计量来源 |
| --- | --- | --- |
| **记录网关（scoped）** | CLI → 本机代理 → 上游 | 代理在响应终态读上游 `usage`（一手） |
| **原生（global）** | CLI 直连上游 | 适配器解析内核事件（二手兜底）；运行中实时入账 |
| **进程内 Harness** | 平台自己的 HTTP 客户端 | 本身就是一手（`source=harness`） |

> **历史说明**：裸模型代理「外部模型 API」（`/api/model-gateway` + `/api/api-keys` + 设置页
> 「外部 API」）已下线。`usage_records.origin` / `api_key_id` 两列按向后兼容原则**无损保留**，
> 旧库残留的 `origin=external` 行默认不进入用量统计，也不会出现在「按智能体」榜单。

**互斥不双记**：一次 run 收尾按 `gateway > native > harness > none` 判权。已有 gateway 行时，
原生 `usage` 只做展示、不再入账；没有才把原生累计补进本 run 的唯一那一行；两边都没有就记
`unknown`，**不伪造 0**。

---

## 3. 计量口径

### 3.1 token 归一化

`runtime/usage_ledger.normalize_usage()` 把各家协议归一成六个字段：

| 协议 | 输入侧记法 | 窗口占用（`context_tokens`） |
| --- | --- | --- |
| Anthropic Messages | `input_tokens` 与缓存**分离** | `input + cache_read + cache_creation` |
| OpenAI Chat | `prompt_tokens` **包含**缓存 | `prompt_tokens` |
| OpenAI Responses | `input_tokens` **包含**缓存 | `input_tokens` |

- 输出：`output_tokens`；推理：`reasoning_tokens`（Responses 的 `output_tokens_details`）。
- **缺数据返回 `None`**，不写 0；`unknown` 是诚实的「未记录」。

### 3.2 上下文窗口

- 运行中：上下文面板优先读**当前 run 最新一条账本**的 `context_tokens`（网关请求终态即落账；
  原生 / harness 的 `context.usage` 也**实时入账**——每 run 一行、运行中更新、收尾补计费）。
- 运行结束：仍以 `messages.context_tokens` 快照为主（账本行用于校准），避免「最新请求 +
  其后消息」重复计算。
- 快照失效线：平台压缩时间、内核原生压缩时间、`session_id` 清空；比较的是**采集时刻**
  （`context_snapshot_at`），不是消息创建时刻。

### 3.3 单一账本（启动一次性回填）

用量页**只读 `usage_records` 这一张表**，不再按 `usage_ledger_started_at` 做「旧消息段 + 账本段」
双源拼接。老库升级时的历史用量靠**启动一次性幂等回填**补齐：

- `runtime/usage_ledger.backfill_legacy_messages()` 把历史 `messages.usage` 补成
  `source=legacy` 的账本行，写完在 `platform_settings` 记 `usage_ledger_legacy_backfilled`；
- 之后的启动读到标记即毫秒级短路，不再扫消息表；
- 防双记：消息带 `run_id` 且该 run 已有 gateway / native / harness 行 → 跳过；无 `run_id`
  但落在账本启用之后的旧消息 → 跳过；
- 归一化**保留 `message.usage_protocol`**（避免 `deepseek_camel` / `pi_camel` 分离式被当成包含式）。

据此，**用量总览 = 账本明细求和 = 对话页已落库汇总**，三处 100% 一致；空计费行
（只有窗口快照 / 上游失败）统一由 `has_billing_tokens()` 排除。

### 3.4 技能调用轻量索引（`skill_usage_records`）

技能调用来自 `Message.parts` 里的工具轨迹，而 `parts` 体积很大（单条可达数百 KB 至数 MB）；
为了避免「用量」页扫全库并反序列化 `parts`，技能调用单独落在极轻量的
`skill_usage_records`（每条助手消息的每个技能一行，同条消息多次调用合并进 `calls`）：

- **实时写入**：`runtime/service.py` 落库助手消息时，在同一事务里调用
  `runtime/skill_usage.record_message_skill_calls()`（只 `flush`、不 `commit`，随消息一起提交或回滚）；
- **后台回填**：服务启动后的后台预热执行 `backfill_skill_usage()`，按 `(created_at, id)` keyset
  游标分批扫描历史消息并 `INSERT OR IGNORE` 幂等写入，完成后记 `platform_settings.skill_usage_backfilled_at`；
- **查询路径**：回填完成后只聚合轻量表（0 次访问 `messages`）；回填前（含单测不跑 lifespan）
  走带时间 / 归属 / 智能体 / 内核 / `instr(parts, ...)` 预筛的回退路径，并与已实时入表的记录按
  `message_id` 去重合并，两条路径响应一致；
- **级联清理**：外键挂在 `messages.id` / `conversations.id` 并 `ON DELETE CASCADE`，删消息、
  删对话、重生成替换旧回复时自动清理，不留脏数据。

---

## 4. 数据模型

```text
usage_records(id, owner_id, conversation_id, run_id, request_id, source, origin,
              api_key_id, agent_type_id, agent_profile_id, model, provider, base_url,
              input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
              reasoning_tokens, context_tokens, api_calls, api_duration_ms,
              cost_usd, cost_source, cost_pricing JSON, is_estimated,
              request_started_at, created_at)
              # UNIQUE(run_id, source, request_id) 去重（INSERT OR IGNORE）
              # 缺数据 = NULL；cost_source = reported / estimated / unknown

usage_pricing(id, owner_id, model_pattern, input/output/cache_read/cache_creation_per_million,
              enabled, created_at, updated_at)
              # 手工价（美元/百万 token）；owner_id 为空 = 平台级

skill_usage_records(id, message_id, conversation_id, owner_id, agent_profile_id,
                    type_id, skill_slug, calls, created_at)
                    # UNIQUE(message_id, type_id, skill_slug)
                    # 外键 messages.id / conversations.id（ON DELETE CASCADE）
                    # 索引：(owner_id, created_at) / (agent_profile_id, created_at)
```

- `source`：`gateway` / `native` / `harness` / `legacy`。
- `origin` / `api_key_id`：**历史兼容保留列**（曾用于已下线的外部模型 API）；新逻辑不再写入，
  旧库 / 老备份仍有这两列，默认统计口径排除 `origin=external` 行。
- `cost_pricing`：成本依据（手工价 id / 目录模型 + 快照哈希 + 费率）。
- 新表由 `create_all` 自动建；后加列（`api_key_id`、`cost_pricing`）登记在
  `models.ADDITIVE_COLUMNS["usage_records"]`，旧库启动自动补列。

---

## 5. 记录网关（scoped）

**代码**：`runtime/recording_gateway.py`（纯逻辑）、`api/usage_gateway.py`（路由）、
`api/_forward.py`（流式转发）、`runtime/gateway.py:bind_recording()`。

**启用条件**（`service._recording_gateway_binding`）：

1. `CODA_RECORDING_GATEWAY` 不是 `off`（默认 `off`）；
2. 适配器声明 `Capabilities.recording_gateway`（「有注入缝」的唯一判据，**不再要求**
   `base_url_env`：hermes 走命令行、CodeBuddy 走 `models.json`，注入代码早已就绪）；
3. 网关形态：
   - 自定义网关（`kind="custom"`）→ `inject` 模式；
   - 官方网关 + 已填 API Key → `inject` 模式；
   - 官方网关 + 无密钥（OAuth）→ **仅 `on` 模式**下 passthrough，平台不注入密钥，
     由内核用自己的登录态直通（实验性，见 §14）；
4. 没有任何 base_url 写入点的内核（Doubao / Antigravity / Custom CLI）不在覆盖范围。

`auto` 模式只启用前两类稳定形态；官方 OAuth 需要强制 `on` 才会尝试。

**流程**：

1. 每个 run 生成 256-bit 一次性 token（TTL 2h，run 结束吊销），注册上游地址 / 密钥 / 归属；
2. CLI 的 `base_url` 指向 `/api/internal/usage-gateway/<token>`，`api_key` 换成代理 token
   （passthrough 时不换，内核继续用自己的凭据）；
3. 路由校验**回环来源 + 有效 token**，同协议转发、tee 响应流、解析 usage；
4. 响应终态（正常 / 取消 / 断开 / 上游异常）立即写账本；
5. **开启轨迹调试时**（`users.trace_debug` + `run.trace` 已就位），转发层把脱敏后的
   请求 / 响应写进 `trace_events`（`transport="gateway"`），补上 CLI 内核「真实发出去
   什么」这块空白。CLI 内核写；API 内核（Harness）跳过，避免与它自己的采集双记。

**安全**：只收 loopback；上游密钥只存在服务端内存；正文**默认不落库**，只有用户主动
开启轨迹调试时才脱敏写入轨迹（不进消息表、不进日志）；轨迹里的请求头只保留白名单
（`Content-Type` / `anthropic-version` / 鉴权头等），自定义头一律丢弃，鉴权值掩码为 `***`；
passthrough 模式下从客户端请求头收集凭据值，一并从上游错误体里擦除。子进程 env 里只有
代理 token。转发失败返回 502，但**已测用量保留**。

**不做**：跨协议翻译、请求体改写、工具执行、公网暴露。

---

## 6. 原生实时入账

**代码**：`usage_ledger.record_native_snapshot_isolated()` + `service.consume_run()`。

- 收到原生 `context.usage` 事件（且不是 record 模式）就写账：
  - **每个 run 一行**（`request_id = <run_id>:native`），运行中不断更新 `context_tokens`；
  - 独立会话提交，面板下一次轮询即可见；
  - 同值重复上报**节流**，不重复写库；
  - 收尾 `finalize=True` 把整轮计费计数补进同一行并计算成本，**不新增行**。
- record 模式下原生事件只做展示，不写原生行（gateway 是权威源）。
- 认证源判定 `resolve_authority` 识别 `gateway / native / harness`。

---

## 7. 上下文压缩

### 7.1 平台压缩（每轮开始前）

`prepare_run` / `regenerate_last` 在发送前估算；达到阈值就把更早的消息折叠成摘要、清
`session_id` 重开会话。估算与压缩决策共用 `runtime/context.py` 的唯一入口。

### 7.2 原生压缩配置（下发给内核）

平台把**生效上限 / 触发阈值**写进 `AgentContext.context_limit_tokens / context_trigger_tokens`，
适配器据此生成内核自己的压缩配置：

| 内核 | 下发方式 |
| --- | --- |
| Claude Code | `CLAUDE_CODE_AUTO_COMPACT_WINDOW` + `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`（百分比按 100K–1M 夹取后的窗口算；用户显式 `--autocompact` 时不覆盖） |
| Codex | `-c model_context_window=<上限>` + `-c model_auto_compact_token_limit=<阈值>`（Codex 自己在 90% 内再夹取） |

这样「平台压缩」和「内核原生压缩」共用同一阈值，不会出现「面板说没超、内核却提前压」。

### 7.3 内核原生压缩事件

内核自己压缩（如 Claude Code auto-compact）时上报 `context.compacted`；运行层记下
`context_kernel_compacted_at`，让更早的快照失效；若带 `post_tokens`，它直接成为最新快照。

---

## 8. 成本

**代码**：`runtime/usage_ledger.apply_cost()`、`app/model_catalog.py`。

优先级：**手工价 > models.dev 目录价 > unknown**。

- 手工价：按 owner（个人 + 平台级）与**最长前缀**匹配；
- 目录价：按 provider/model（含 provider 别名、`provider/model` 前缀写法）匹配；不认识的
  中转**不继承**官方价；
- 两种价都记 `cost_source=estimated`，并把依据写进 `cost_pricing`；`reported` 留给上游明确
  报价（目前未接入）；
- **只对新写入行计价，不重算历史**；目录刷新 / 改价都不会回改旧行；
- 只有窗口快照、没有任何计费计数的行不算成本（避免“假装 0”）。

**目录刷新**：启动先读磁盘快照（`<data_dir>/models/models.dev.json`），后台从 models.dev 拉
一次；15s 超时、20MiB 上限、原子替换、失败保留旧快照，不阻塞启动。

**覆盖率**：用量页返回 `cost_usd`（没有已定价行时为 `null`）与 `cost_coverage`
（reported / estimated / unknown 行数）。

---

## 9. 外部模型 API（已下线）

裸模型透传代理「外部模型 API」（`app/api_keys.py`、`api/api_keys.py`、`api/model_gateway.py`、
设置页「外部 API」面板）已**下线并移除代码**。它没有独立于对话 / 内部记录网关的价值，而相关
的**账本明细 / CSV 导出**与**手工模型单价**已迁入「用量」页承接。

保留项（**不要误删**）：内部记录网关（`runtime/recording_gateway.py`、`api/usage_gateway.py`、
`api/_forward.py`、`runtime/gateway.py:bind_recording()`）、`usage_records` / `usage_pricing` 模型、
`model_catalog.py`，以及 `usage_records.origin` / `api_key_id` 两列（向后兼容保留）。

---

## 10. 审计与回填

- `GET /api/usage/records`：账本明细分页（`run_id` / `conversation_id` / `source` /
  `start`+`end` / `agent_id` 过滤）。默认只看含真实计费 token 的行（`include_empty=true`
  可看仅窗口快照行），默认排除历史外部残留（`include_external=true` 可带上）。
  管理员看全部，普通用户只看自己。
- `GET /api/usage/records/export.csv`：CSV 导出（最多 5 万行，带 BOM），过滤口径与明细分页一致。
- `runtime/usage_ledger.backfill_legacy_messages()`：启动时一次性把历史 `messages.usage` 补成
  `source=legacy` 的账本行（幂等，写 `usage_ledger_legacy_backfilled` 标记后短路）。
- `scripts/backfill_usage_records.py`：离线版，与启动回填同逻辑；默认 dry-run，`--apply` 才写；
  脚本以 `force` 无视完成标记重新扫描，确保预览与写入看到的是同一批消息。
- `GET /api/conversations/{id}` 的 `usage_summary`：单对话账本汇总（与总览同源），供对话页
  「本对话消耗」显示；在途 `active_run` 的账本行已从基线排除，流式增量由前端 `live` 叠加。
- `runtime/skill_usage.backfill_skill_usage()`：启动后后台回填历史技能调用到
  `skill_usage_records`（幂等，写 `skill_usage_backfilled_at` 标记；不阻塞 `/api/health`）。
- `bootstrap.backfill_ownership`：鉴权开启时把老账本行与技能调用索引的 `owner_id` 回填给管理员
  （`usage_pricing` 的 `owner_id=NULL` 是平台级语义，**不回填**）。

---

## 11. 配置项

| 环境变量 / 设置 | 默认 | 说明 |
| --- | --- | --- |
| `CODA_RECORDING_GATEWAY` | `off` | `off` / `auto` / `on` 记录网关灰度 |
| `CODA_RECORDING_GATEWAY_BASE` | `http://127.0.0.1:<port>` | 代理对外地址（Docker / 端口转发时覆盖） |
| `CODA_MODELS_DEV_URL` | `https://models.dev/api.json` | 目录价来源；留空 = 不下载，只用磁盘快照 |
| 上下文设置（`platform_settings`） | 上限 128k、阈值 80%、`limit_mode=auto` | 自动模式跟随内核真实窗口 |

---

## 12. 接口清单

| 接口 | 作用 |
| --- | --- |
| `GET /api/usage/overview` | 单一账本汇总 + `by_source` + `cost_usd` / `cost_coverage` |
| `GET /api/usage/records` | 账本明细（分页 / 时间 / 来源 / 智能体 / 空行过滤） |
| `GET /api/usage/records/export.csv` | 账本 CSV 导出（过滤口径同上） |
| `GET/POST/DELETE /api/usage/pricing` | 手工单价 |
| `/api/internal/usage-gateway/<token>/<path>` | 记录网关内部转发（一次性 token + 回环） |
| `GET /api/conversations/{id}` | 含 `usage_summary`（单对话账本汇总） |
| `GET /api/conversations/{id}/context` | 上下文面板（运行中账本快照优先） |

---

## 13. 测试

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_usage_ledger.py` | 归一化、窗口口径、去重、权威源、成本、回填 |
| `tests/test_recording_gateway.py` | token 生命周期、URL 拼接、转发头、SSE 解析、运行中实时入账、网关报文轨迹、passthrough 凭据擦除 |
| `tests/test_trace.py` | 轨迹开关、脱敏、结构感知裁剪、体积上限、分页与级联删除 |
| `tests/test_gateway_binding.py` | direct / record / 回退 / 官方 vs 自定义 |
| `tests/test_model_catalog.py` | 目录解析、别名/前缀查价、坏数据保留旧快照 |
| `tests/test_native_compaction.py` | Claude/Codex 原生压缩配置与窗口夹取 |
| `tests/test_usage.py` / `test_context.py` | 单一账本合账/回填/成本覆盖率、上下文账本分支 |
| `tests/test_usage_performance.py` | 用量总览性能护栏（不读 `messages.parts` / 不扫 `messages` / 不加载大 JSON 列 / 无技能不查 `skills` 表）、回填前后响应一致、回填幂等与级联清理 |

完成定义：`bash scripts/test.sh` 全绿；前端改动时 `npm run build` 全绿。

---

## 14. 已知边界（重要）

以下都是**有意留白**或明确未做，不要误以为已覆盖：

1. **官方 OAuth passthrough 只做了实验性版本**（2026-11-28）：官方网关无密钥时，
   仅在 `CODA_RECORDING_GATEWAY=on` 下把 base_url 指向代理、不注入任何密钥，由内核用
   自己的登录态直通；`auto` 不碰，且尚未在真实订阅账号上全量实测。Codex 走具名
   provider + `requires_openai_auth`（并原样透传 `chatgpt-account-id` / `originator` /
   `session_id` 等身份头），Claude Code 走 `ANTHROPIC_BASE_URL`。
   采集细节与边界见 [`轨迹调试视图.md`](轨迹调试视图.md)。
2. **不做跨协议翻译**：只支持同协议直通（Anthropic Messages / OpenAI Chat / Responses）。
   OpenAI 客户端 → Anthropic 上游这类场景不支持；Gemini 协议也不在代理范围内。
3. **「注入缝」不等于「`base_url_env`」**：hermes 走命令行
   `--provider custom --base-url`、CodeBuddy 走 `models.json` 的 `url` 字段——两者的
   `Capabilities.recording_gateway` 已声明，判定逻辑读这个能力，`base_url_env` 不再是门槛。
   CodeBuddy 注意协议错配：请求是 OpenAI Chat、usage 是 Anthropic 形状，账本按
   `usage_protocol` 归一化。真正无法代理的是**没有任何 base_url 写入点**的内核：
   Doubao / Antigravity / Custom CLI，轨迹里如实标注「不可见」，不伪造。
   详见 [`轨迹调试视图.md`](轨迹调试视图.md)。
4. **内部 run 没有配额 / 限流**：记录网关转发内部流量时不做额度判断。
5. **外部模型 API 已下线**：不再有外部 Key 的请求数 / token 配额、USD 预算或模型白名单；
   相关后端代码与设置页入口均已移除（`usage_records.origin` / `api_key_id` 仅作兼容保留）。
6. **目录价是参考估算**：按 provider/model 精确/别名/前缀匹配；模型短别名（如 `sonnet`）可能
   查不到完整模型 id；不继承未知中转的官方价；不重算历史。没有上下文分档 / 推理单独计价。
7. **平台不做运行中自动压缩**：平台压缩只在每轮开始前触发；运行中的压缩交给内核自己的
   auto-compact（由 7.2 的配置驱动）。不做「按账本水位在流中途改上下文」。
8. **不是逐 token 实时计量**：记录网关在请求终态落账；原生按事件（每请求/步）更新，不是
   每个 token 一次。
9. **账本明细已迁入「用量」页**：支持时间范围联动、来源筛选、分页加载与 CSV 导出；
   移动端仍保持轻量总览，不重复实现这些低频管理动作。
10. **移动端不提供账本明细 / 单价管理**：这些低频管理动作只在桌面端「用量」页。
11. **公网安全需自行补齐**：默认监听 `0.0.0.0`；TLS、反向代理、来源限制、限流不在本项目内。
12. **回填只补账本启用前的通用历史**：没有对照实现那种按内核逐轮修复（Codex rollout 修复）
    的离线工具。
13. **流式上游错误未逐块擦除密钥**：非流式错误体已读出来擦掉上游密钥；`text/event-stream`
    的错误片段无法跨块可靠替换，保持原样转发（上游在 SSE 错误里回显密钥属于极少数情况）。
14. **MITM 抓包没有做**：无注入缝的内核（Doubao / Antigravity）只能靠正向代理 + 证书
    解密，项目里没有 CA / CONNECT 隧道底座，且可能被证书固定挡住。当前不引入这类能力，
    轨迹里如实标注「不可见」。见 [`轨迹调试视图.md`](轨迹调试视图.md) 的「已知边界」。
15. **网关轨迹的响应正文有采集上限**：成功响应（含流式）在内存里最多留 2 MiB 原始
    字节，超出后停采并置 `truncated=true`；它不影响转发本身，只是轨迹里的响应体不完整。

---

## 15. 与 ekko-studio 的差异（速查）

| 维度 | 本项目 | ekko-studio（0.8.32） |
| --- | --- | --- |
| scoped 网关 | Claude Code / Codex / hermes / CodeBuddy / 两个 Harness，同协议（官方 OAuth 实验性 passthrough） | 多内核 + **跨协议翻译**（Anthropic ↔ OpenAI Responses ↔ Gemini） |
| 原生计量 | Claude/Codex/Harness；其余估算 | 7 种内核逐家权威边界 + 修复工具 |
| 上下文 | 平台压缩 + Claude/Codex 原生配置 | 6 种内核原生压缩配置生成 + 版本化估算 |
| 成本 | 手工价 > 目录价，coverage | 目录 + 分档 + 缓存/推理价 + coverage |
| 外部模型 API | 已下线（已移除代码） | USD 预算 + 未定价门禁 + 模型白名单 |
| 实时用量 | 每 run 单行实时更新 | 逐 model_call 落账 + 时间窗 live activity |

差异不是“谁对谁错”：本项目是本地优先、Python 栈、同协议优先；对照实现是多租户产品级。
上面的「未完成」清单就是若要继续对齐时的路线图。

---

## 16. 相关文件

```text
backend/app/models.py                         # UsageRecord / UsagePricing / ADDITIVE_COLUMNS
backend/app/runtime/usage_ledger.py           # 归一化、去重、权威源、成本、原生实时行
backend/app/runtime/recording_gateway.py      # 一次性 token、转发、tee、记账
backend/app/runtime/gateway.py                # GatewayBinding direct / record
backend/app/runtime/context.py                # 上下文口径、运行中账本快照
backend/app/runtime/service.py                # 运行层接线、原生实时入账、原生压缩策略
backend/app/api/usage.py                      # 用量总览 / 明细 / 导出 / 单价
backend/app/api/usage_gateway.py              # 内部记录网关路由
backend/app/api/_forward.py                   # 内部记录网关的流式转发 / 一手记账
backend/app/model_catalog.py                  # models.dev 目录价
backend/app/agents/builtin/util.py            # 原生压缩配置纯函数
backend/app/agents/builtin/claude_code.py     # Claude 压缩环境变量
backend/app/agents/builtin/codex.py           # Codex -c 压缩覆盖
scripts/backfill_usage_records.py             # 历史回填（默认 dry-run）
frontend/src/components/UsageReport.tsx       # 用量页（来源 / 成本）
frontend/src/components/UsageLedgerPanel.tsx  # 用量页「账本明细」视图
frontend/src/components/UsagePricingPanel.tsx # 用量页「模型单价」视图
```
