# Coda 的 MCP 身份分配与 Memora 接入计划

**设计提案，尚未实施** · 2026-12-20 · [打开零基础交互演示](memora-mcp-demo.html) · [现有记忆系统](../功能文档/记忆系统.md) · [现有架构](../架构/architecture.md)

**审查结论**　保留 Coda 管理服务、身份和分配的权威。只在「已授权的本轮选择 → 内核可消费的连接描述」之间提取一个可注入的准备函数。首版生产实现只有原生直连。CLI 仍由 CLI 发工具请求，进程内内核仍用自己的客户端。这个边界能替换连接目标，不能接管所有内核的工具循环。

**阅读路径**　§1 交付范围 → §2 现状图与证据 → §3–4 数据与交互 → §5 本次架构图与执行边界 → §6–7 实施和验证 → §8 未来目标图与选型 → §9 风险与放行。

## 1. 决策与交付边界

目标是在每位用户的目录里只维护一份 Memora 连接。研究助手和写作助手分别使用自己的 Memora Agent，能在各自的私有项目中写同名笔记，也能按授权共同查阅团队项目。第一次发布交付手动绑定、连接验证、双端操作、旧配置兼容和可回退的小范围试用。自动开户与历史笔记搬迁分别上线。

| 容易混淆的数量关系 | 本方案的处理 |
| --- | --- |
| 一个地址对应多个 Agent | 服务保存地址，身份保存经过验证的外部主体标识 |
| 一个 Memora Agent 有多枚 Token | 指向同一私有项目。本次改为凭据子表，可同时保存多枚已验证 Token。每个身份明确指定一个当前版本，其余可用于待切换或回退。每轮仅解析一枚，不轮询 |
| 一个 Coda 智能体使用多个服务 | 每个服务单独绑定身份。相同的 Authorization 字段互不覆盖 |
| 一个智能体访问多个知识库 | 一个 Memora 身份可见私有项目和获授权的共享项目，调用时选项目。首版同一服务只挂一个身份 |
| 确有同时登录同一服务多个账号的需要 | 另案引入绑定别名、独立工具名和按别名授权的协作选择器。现有复合主键与工具命名无法安全表达，首版拒绝重复分配 |

若只给分配表加 Token，重新排序、反向分配和换钥都容易碰到秘密。若每个智能体复制服务，地址、参数和健康检查会分叉。单独建身份表会增加关联查询和生命周期管理，但能让分配仅传 ID，换钥不改绑定。普通环境变量凭据仍由原系统管理。这里也不使用[账号轮询](统一凭据池与轮询层方案.md)，换身份会改变能读取的数据。

### 1.1 相对初稿的取舍

| 决策 | 本轮开发内容（方案获批后） | 推迟的内容 |
| --- | --- | --- |
| 保留 | 现有目录、共享鉴权、服务与身份分离、绑定联合主键、Memora 独占、Basic Memory 兼容、手动接入 | 搬库、旧服务退役、自动创建 Agent |
| 修订 | 身份与多枚凭据分表，业务选身份，准备连接时才取密。先开放通过验证的 HTTP Bearer 组合 | 按设备同时选不同 Token、任意 OAuth、身份级 stdio 环境变量模板 |
| 执行 | 保留原生路径，增加能力判断、显式错误、替身测试和最小只读身份验证 | 第三方依赖、网关部署、通用代理、跨运行连接池、统一工具目录、协议互转、新 SDK、第二套生产执行引擎 |

### 1.2 SDK 与多租户约束

参照 [SDK 化与 SaaS 多租户架构审查](../架构/sdk-multitenancy-review.md)。以下约束作用于本次新增路径，不要求先实现宿主登录、模板系统或完整租户数据库。

- **绑定目标是个人实例。** 保留 AgentProfile 作为用户侧实例。模板可以建议使用 Memora，不携带实际身份、Token、私有项目、用户偏好或工作目录。即使同用一个模板，也要按每个成员的实例独立授权。独占来自用户范围内的有效绑定，不能用模板 ID 代替。
- **执行范围来自可信入口。** 首版显式传入实际归属、profile、对话或协作步骤、设备和执行标识。当前部署使用固定的本地应用和租户范围。后续由已验证的宿主成员映射提供，不能由模型或前端直接指定。运行时解析和取密不得依赖 HTTP 请求对象。当前正式 run_id 在配置物化后才生成，准备阶段用独立执行标识关联，不能把对话 ID 当成本轮凭证。
- **共享只共享允许的内容。** 同一服务地址、内核、模板或同名主体都不构成共享授权。将来如支持租户公共服务定义，分离定义可见范围和个人执行授权。首版沿用本机按用户播种，不新增全局服务目录。宿主接入前把身份唯一性、独占检查、缓存和委派限定到实际应用、租户与成员范围，或等价的内部成员键。
- **区分本机与托管环境。** 手动接入面向现有独立部署。未来 SaaS 由已授权的集成方预配或受限管理接口映射 Memora 主体，不要求最终用户另行注册。先验证外部工作空间及共享范围，不能假定一个租户必然对应一个 Memora Workspace。托管环境未具备运行级授权时不开放系统管理 MCP，也不自动回退到本机 Basic Memory 共享项目。

## 2. 当前架构与源码审查

下文以当前工作区的 [架构 §6](../架构/architecture.md)、[内核索引](../cli/README.md)、[协作方案](collaboration-design.md)、[设备说明](../功能文档/device-entry.md) 和源码交叉核对。路径默认相对 `backend/app/`。架构 §6 的适配器表是节选，不能把未列出的内核一律判为无能力。源码标识描述现状，后文新增名称均为建议。

### 2.1 图一 · 今天谁真正连接服务

```mermaid
flowchart TB
  UI["MCP 页面 / 智能体设置"] --> API["api/mcp.py 与 api/agents.py"]
  S["内核只读扫描 / 内置按用户播种"] --> DB["mcp_servers + agent_mcp_servers"]
  API --> DB
  R["对话 / IM / 召唤"] --> L["本机 runtime/service"]
  R --> D["远程设备转发整轮请求"]
  D --> E["目标端 api/devices 选本地智能体"]
  E --> L
  L --> P["prepare_mcp_home"]
  C["协作 execution + 节点覆盖"] --> P
  DB --> Q["mcp_servers_for_agent → spec_from_row 解密"]
  Q --> P
  X["Basic Memory / 任务卡按上下文追加"] --> P
  P --> M["ctx.mcp_servers + mcp_mount 生成文件计划"]
  M --> F["隔离目录 / 内核启动参数"]
  F --> CLI["CLI 内的 MCP Client"]
  M --> H["OpenAI 兼容内核读取 ctx，McpPool"]
  CLI ==>|实际 MCP 请求| T["外部或内置 MCP Server"]
  H ==>|实际 MCP 请求| T
```

细箭头表示配置、调用关系或整轮转发；粗箭头才是 MCP 数据流。远端分支进入目标机的同一套代码。进程内客户端直接读上下文，文件清单只用于排障。

**能力判定。** 仓库有可独立辨认的最小 MCP Client 实现，使用范围限于 OpenAI 兼容内核及其自建实例。未发现面向所有内核、接受下游 MCP 请求并转发到任意上游的独立 Proxy 或 Gateway。模型 Gateway、记录网关、HTTP 网络代理、设备 SSE 转发、Basic Memory 常驻服务、图片 HTTP 容器分别处理模型、网络、整轮运行或单项工具。它们均不承担通用 MCP 请求路由。配置编目和文件生成也没有经过每次 tools/call 的数据流。

### 2.2 现有链路与责任归属

1. **管理**。见 [runtime/mcp.py](../../backend/app/runtime/mcp.py) 的 discover_catalog、rescan、ensure_builtin_servers、create_row、update_row、list_rows。手建通用项归用户，扫描项按 type_id 与来源只读收录，内置项按用户播种。available、enabled、deleted_at 决定可用范围，不能证明网络健康。内核可见性和 slug 冲突要在分配与运行两端复核。
2. **凭据与绑定**。现有 [models.py](../../backend/app/models.py) 的 McpServer 保存加密 env/headers，security.py 加解密，read_view 掩码，AgentMcpServer 只记录服务、智能体和位置。普通 Credential 经 agent_credentials 注入进程；模型 Gateway 持模型密钥；内置系统管理有托管 PAT。不存在全部 MCP 共用的单一平台 Token，也没有按分配解析外部身份的表。
3. **执行准备**。[runtime/service.py](../../backend/app/runtime/service.py) 的 _prepare_turn 选实际 profile，召唤用独立 scope，先技能后 MCP。prepare_mcp_home 对 auxiliary 提前退出，否则按 override_ids 或分配取行，过滤后 spec_from_row 就已解密，再按条件加入内部能力。definition.mcp_mount 产出 McpMount，框架复用 home_dir 写 files 或 workspace_files。任务卡 home 确定后还会重新渲染。不可把有副作用的取密或远端注册放进渲染钩子。
4. **内核执行**。[agents/mcp.py](../../backend/app/agents/mcp.py) 只定义规格、配置计划和解析渲染工具。[runtime/runner.py](../../backend/app/runtime/runner.py) 按 build_invocation 起 CLI 并消费输出，或消费 stream，负责取消、超时、擦除。CLI 内部发现和调用工具，Coda 只能看到其公开事件。出现 tool.call 事件不表示 Coda 转发了请求，也不能据此承诺逐工具拦截。
5. **进程内执行**。[openai_harness.py](../../backend/app/agents/builtin/openai_harness.py) 每轮创建 [harness_mcp.McpPool](../../backend/app/agents/builtin/harness_mcp.py)，connect_all 并行握手、tools/list → tool_specs 加入模型工具 → owns/call 路由 tools/call → 结果回模型 → finally close。仅支持工具子集。单服务连接失败当前可告警后跳过。HttpConnection 声明初始版本 2024-11-05，接收返回版本并发后续协议头，处理 JSON、事件流和会话 ID。不能据此推断任意版本兼容。
6. **内置与旁路**。[builtin_mcp.py](../../backend/app/builtin_mcp.py) 声明 image-gen、coda-admin、task-card，脚本在 scripts/mcp。前两项通过普通分配，托管参数由声明指定。任务卡目录项不可分配，运行时追加内部规格，runtime/task_card_mcp.py 按轮写凭据并收尾。旧 Basic Memory 由 agent_memory.memory_spec 自动追加并过滤重复，和普通分配分开。两种内部例外保留原生命周期，不塞进身份表。
7. **协作**。[collab/execution.py](../../backend/app/collab/execution.py) 是协作到 runtime 的边界，step/chat 共用准备函数。node.mcp_ids 替换普通列表，当前可选未预分配但合规的服务。空数组不会自动关闭另行追加的旧 Basic Memory。_home_scope 只含 run、profile、channel，同一 profile 并行同通道需验证是否被调度器排斥，不能先假定文件互斥。
8. **设备**。[devices/dispatch.py](../../backend/app/devices/dispatch.py) 使用设备令牌向 /api/devices/runs 发送指令、远端对话和可选 profile 等，无源端 MCP 配置。[api/devices.py](../../backend/app/api/devices.py) 按授权归属选择点名或同类型默认智能体，_remote_conversation 可按归属续用旧对话，再 prepare_run。目标端才是取密边界。续用时需核对旧对话的实际 profile 与本次点名是否相同。IM 经 im/bridge 复用对话链路。

### 2.3 内核能力分账

下表只说明 [适配器源码](../../backend/app/agents/builtin/) 能表达什么。除进程内实现外，协议协商、请求头是否实际发送、工具发现和结果格式须按安装版本验证。配置写入成功只算第一步。

| 实现 | 源码观察 | Memora 直连前的验证或限制 |
| --- | --- | --- |
| Claude Code / CodeBuddy CLI | claude_code.py、codebuddy_cli.py 用 to_json_config 和严格配置参数，能写 HTTP、SSE、stdio | 分别验证严格模式、Bearer、工具可见和文件权限 |
| DeepSeek Harness | deepseek_harness.py 写 coda-mcp.patch.yml，插入 dsh-mcp-client，支持 streamable-http + headers 和 stdio，旧 SSE 告警跳过 | 是外部 CLI。测覆盖层、名称改写、头与空列表清理 |
| Codex | codex.py 剥除本机表后重建 TOML，远程写 url/http_headers | 渲染未显式区分两种远程传输，不能承诺旧 SSE；检查本机配置残留 |
| Qwen CLI | qwen_cli.py 加载 JSON 与服务名白名单 | 检查项目同名项、空白名单和实际目标 |
| Hermes Agent | hermes_agent.py 写 config.yaml 的 mcp_servers | 检查内核版本能否解释 HTTP 类型及头 |
| Pi | pi.py 生成 mcp.json，HTTP 带头，跳过旧 SSE | 检查项目配置隔离、清理与名称冲突 |
| OpenClaw | openclaw.py 同时生成 mcp.json 副本与 openclaw.json 实际配置，区分远程传输 | 两处都检查秘密、权限和清理，不能只测审计副本 |
| OpenAI 兼容 / 自建 | openai_harness.py + harness_mcp.py，stdio、Streamable HTTP、旧 SSE，清单无密钥 | 首选可控基线，实测协商版本、工具错误与关闭 |
| 豆包 CLI / Antigravity CLI / 自定义 CLI | doubao_cli.py、antigravity_cli.py 显式关闭，custom_cli.py 无对应挂载，基类默认关闭 | 当前不可挂。未来即使有网关也需要内核工具入口，不能靠换地址解决 |

### 2.4 修改落点

| 现有入口（相对仓库根目录） | 现状与实施动作 |
| --- | --- |
| `backend/app/models.py`、`schemas.py` | 服务可带加密 env 和 headers。分配只有两个 ID 与顺序。扩展读写契约，禁止在响应中嵌套密文或明文 |
| `backend/app/runtime/mcp.py` | 分配现为先删再建并内部提交。改为计算增删改差异、只 flush。运行时在 mcp_servers_for_agent 批量取身份，统一解析后交给 prepare_mcp_home |
| `backend/app/api/agents.py`、`api/mcp.py` | 分配接口负责最终提交。核查复制智能体、切换内核清理、反向分配、删除和详情摘要 |
| `backend/app/builtin_mcp.py` | 扩展内置声明支持用户可配置端点、身份参数、独占策略与验证器引用。保留原平台托管参数，禁止向 Memora 注入 Coda PAT |
| `backend/app/knowledge_base.py`、`runtime/agent_memory.py`、`main.py`、`api/agents.py` | 旧知识库独立于普通分配。共享模式可用常驻 HTTP，私有模式用项目约束。按提供方限定预热、建项目、安装检查和提示词 |
| `backend/app/collab/execution.py`、`runtime/service.py` | 共用解析入口。协作节点覆盖服务列表，身份只取执行者本人的有效绑定 |
| `frontend/src/components/` | 同时改 McpPicker、McpAssignPanel、McpDetailBody，覆盖从智能体选服务、从服务分配智能体两条路径。双端类型与校验放 lib/ |

对照 Memora 仓库的 `docs/agent-mcp.md`、`backend/memora/api/agent_mcp.py`、`backend/memora/api/agents.py`。工具运行只依赖 Streamable HTTP 的 `/mcp/agent`，保存前推荐复用同源只读项目发现接口（§5.3），管理接口当前要求人类用户登录。Coda 内置 Basic Memory 已能按项目区分私有与共享。这里解决的是外部服务如何辨认调用者。

## 3. 数据契约与不变量

所有新字段按旧库可读设计，加列登记在 `models.ADDITIVE_COLUMNS`，新表在 init_db 建表前加载。保留既有外键语义。升级前先在匿名化旧库副本上重复执行两次。

| 实体 | 新增或修改 | 约束 |
| --- | --- | --- |
| mcp_servers | auth_mode 默认 shared，auth_schema 只存参数定义，binding_policy 默认 reusable，endpoint_revision 默认 1 | none 无鉴权，shared 沿用服务级配置，identity 必须选身份。扫描项保持只读。内置声明为权威，播种不得覆盖用户端点或身份 |
| mcp_identities | id、owner_id、mcp_server_id、name、instance_key、subject_key、enabled、version、created_at、updated_at、deleted_at | 外键 RESTRICT。按归属、服务、状态建索引。无鉴权本地模式用稳定的本地归属键，不能把空值当所有人 |
| mcp_identity_credentials | id、identity_id、label、secret_encrypted、status、expires_at、verified_revision、verified_at、created_at、retired_at | 外键 RESTRICT。按 identity_id 建条件唯一索引限定 status=active 最多一行。原始 Token 经 security.py 加密，前缀由连接准备时生成 |
| agent_mcp_servers | 可空 identity_id 外键 RESTRICT，保留 position 与原复合主键 | 身份与服务、智能体同归属且服务一致。identity 模式必填，其余模式禁止指定。实现前验证 SQLite 旧表加列后的外键实际生效 |
| agent_profiles | memory_provider 默认 basic_memory，沿用 memory_enabled | 旧 memory_mode 仅给旧提供方。Memora 开关与对应分配同事务写入，启用时必须有唯一有效绑定，关闭时移除绑定，保留身份与远端数据 |

**凭据选择。** A1 和 A2 可以属于研究身份，B1 属于写作身份。创建身份与首枚 active 同事务。补录 A2 先验证同一主体，存为 standby。激活时核对身份 version、服务版本、归属、有效期和最近验证，重新验证再以条件更新将 A1 转 standby、A2 转 active 并递增 version。失败回滚，独立会话应仍读到 A1。撤销或泄露时置 retired 并清密文，允许暂时没有 active，身份显示“待换钥”，新运行阻断。旧钥匙只能在仍有效且复验成功后手动切回，远端已撤销就必须补发。过期时间未知不代表永不过期。Memora 手动轮换建议先另签、切换、验证新运行，再撤旧。不要把远端立即失效的轮换误作可回滚事务。

**独占检查。** Memora 声明 exclusive。执行只读项目发现，取唯一 agent_private 的平台项目 ID 作为已验证主体依据，记录规范化实例地址与项目 ID。不能用昵称、用户手填 ID 或 Token 字符串判等。无法唯一识别时拒绝绑定。对同一归属、实例、主体建立有效身份唯一索引，独占绑定用数据库唯一占用记录或等效唯一约束防并发，和分配一同提交。普通 reusable 服务不占用。地址别名、其他 Coda 部署和跨用户复用无法仅凭本地索引排除，真正授权始终由 Memora 校验。后续有稳定实例 ID 时替代地址。

**通用服务的验证边界。** 没有主体发现能力的手建服务只能声明本地身份标签，subject_key 留空，明确显示“外部身份未核实”。不为这类服务承诺不同 Token 属于同一个账号，不开放需验证主体的多钥匙切换或独占保证。Memora 内置项必须完成主体核验，不能降级为仅凭标签分配。用户另建同地址的普通服务仍可能绕开平台的独占约定，Memora 自身的项目授权始终是最终边界。

**字段合并。** 初版 auth_schema 只允许受控的 HTTP Bearer 声明，不开放脚本或任意头模板。服务的旧 env/headers 继续原路径，身份表不存渲染后的头。Memora 只接受原始 Token，生成一次 Bearer 前缀。拒绝换行、重复头、大小写冲突、越权修改 URL、命令、参数和未声明的环境变量。identity 模式禁止服务级鉴权残留。已有共享服务切模式需先解除冲突、显式重新配置，禁止自动复制旧密钥。

## 4. API 与前端交互

以下为拟议契约，路径均含 /api。角色与归属检查先于解密，管理员也不能借用他人内置身份。

| 请求 | 行为 |
| --- | --- |
| GET /api/mcp-servers/{sid}/identities | 返回可选身份、掩码、绑定摘要、验证时间及状态，过滤其他用户 |
| POST /api/mcp-servers/{sid}/identities | 输入名称与秘密，验证端点和主体后加密保存。返回 ID，不回显秘密 |
| PATCH /api/mcp-servers/{sid}/identities/{iid} | 带 version 改名或停用，不接受秘密或外部主体覆盖 |
| GET、POST /api/mcp-servers/{sid}/identities/{iid}/credentials | 列举脱敏标签、状态和有效期，或新增一枚待用凭据，拒绝掩码和其他主体 |
| POST .../credentials/{cid}/activate、DELETE .../credentials/{cid} | 显式切换、退出本地使用。均带身份版本，当前凭据停用前展示影响范围。无自动重试其他钥匙 |
| POST /api/mcp-servers/{sid}/identities/{iid}/verify | 只读重验，返回私有项目及可见共享项目的权限摘要。拒绝任意覆盖目标 URL |
| DELETE /api/mcp-servers/{sid}/identities/{iid} | 有绑定返回 409 并列出本人受影响项。解除后软删、清除密文，本地删除不代表远端撤销 |
| PUT /api/agents/{profile_id}/mcp-servers | 扩展原有整表替换接口，数组顺序即展示顺序，响应带绑定摘要。与旧 mcp_ids 两种输入互斥 |

新请求示例（ID 为示意）：

```json
{
  "bindings": [
    {"mcp_server_id": "memora-1", "identity_id": "research-1"},
    {"mcp_server_id": "image-1", "identity_id": null}
  ]
}
```

旧客户端只传 mcp_ids 时，保留仍在列表中的原身份；新增需要身份的项或隐式移除已有身份项时返回 409 并提示升级，避免旧页面无意解绑。普通旧分配保持原行为，包括 mcp_ids 依原顺序去重。新 bindings 中重复的服务 ID、参数格式错误返回 422，越权资源返回 404，占用或版本冲突返回 409，远端不可达或超时返回 502/504。远端 401 显示“凭据无效或已撤销”，避免误触发 Coda 登录退出。

1. **服务页**填写一次地址，选择“身份管理 → 添加身份”。验证结果显示私有项目及授权摘要，不能查看已保存 Token。身份详情区分当前、待用、停用，提供添加、验证、切换及移除入口。对可复用身份展示所有受影响绑定。
2. **智能体页**勾选独立身份服务后展开下拉框，选择并保存。反向分配面板同样要求逐个选择，选完才提交。占用项禁选并标注原因。
3. **知识库页**选择 Memora 即复用同一绑定。切换提供方前显示会停止挂载的旧库，保留旧设置。权限在 Memora 调整，Coda 刷新显示，不提供本地提权。
4. **复制或删除**不复制独占绑定，副本默认关闭对应知识库。软删除原智能体先停用占用并阻止历史继续使用该独占身份，明确解绑后才允许转交。换内核若不支持该连接，提示并要求确认解除，不能静默切换身份。
5. **桌面与 /m/** 共用请求、表单规则、状态和错误翻译。小屏改用全屏选择器。保存失败保留非秘密输入，清空临时秘密。键盘可完成选择，状态有文字。

## 5. 本次架构与最小执行边界

### 5.1 图二 · 只有一个生产实现

```mermaid
flowchart TB
  subgraph CP["Coda 控制平面"]
    A["服务与身份管理 API"] --> B["服务 / 绑定 / 身份 / 多枚加密凭据"]
    V["Memora 身份验证与项目摘要"] --> A
  end
  B -->|只查元数据| R["本轮解析：归属、覆盖、身份、版本、能力要求"]
  R -->|无秘密的选择| N["原生准备函数 prepare_native"]
  B -->|限定本轮的取密函数| N
  N -->|每项一个新 McpServerSpec| G["合并内部项、校验冲突、统一物化"]
  I["旧知识库与任务卡"] --> G
  G --> K["适配器 mcp_mount / build_invocation / stream"]
  K --> C["CLI 自带客户端"]
  K --> H["进程内 McpPool"]
  C ==>|直连| M["Memora 或其他服务"]
  H ==>|直连| M
  F["仅测试：替身返回虚构端点"] -.-> G
```

### 5.2 依赖与调用约定

保持 prepare_mcp_home 为对话与协作共用门面，不让调用方传厂商对象。提取以下小函数即可，首版无需插件注册表、Provider 继承树或跨服务 RPC。函数名为草案。

| 边界 | 输入 → 输出 | 不拥有的责任 |
| --- | --- | --- |
| 控制平面 api → runtime/mcp.py 与身份服务 | 管理请求 → 目录、绑定、状态摘要。只在写入和显式验证时接收秘密 | 不持有内核配置、网关账号表或工具路由 |
| resolve_bindings | 会话、实际 profile、覆盖列表、本轮范围 → 有序的只读选择列表。只投影必要列，不提前解密 | 不启动客户端、不调用第三方管理 API |
| 连接准备函数，唯一替换点 | 单个选择、范围受限的取密回调 → 一份新 McpServerSpec，或有原因的失败。首版只有 prepare_native | 不写文件、不改分配、不负责工具调用 |
| 配置与隔离 | 门面汇总全部规格，核对下游组合，调用一次逻辑挂载，再按现有任务卡规则重渲染和写入 | 不把具体 CLI 文件格式写进 runtime |
| 内核适配器 | 叶子契约 agents/base.py、agents/mcp.py → 能力声明、配置计划、调用方式、可观测事件 | 不加载 ORM、不解析用户权限、不依赖 runtime 或 Gateway SDK |

最小签名示意，下面的取密回调是本轮闭包。prepare_native 只接触本项，不接收整个 Session、profile、网关管理凭据或任意身份查询接口。

```python
# 伪代码：门面内部以参数注入替身，生产默认选择原生函数。
async def prepare_connections(selections, prepare_one=prepare_native):
    specs = []
    for item in selections:
        check_supported(item)
        spec = await prepare_one(item, scoped_reader(item))
        check_output(item, spec)
        specs.append(spec)
    return specs
```

- **选择内容**包括逻辑服务 ID、稳定 slug、来源、传输要求、身份与凭据引用、端点与身份版本、实际执行范围（归属、profile、设备、调用场景、隔离标识）。旧 shared 只引用服务。不要把整个 ORM、可能含密的 args、URL、env 或 headers 拷进日志、可序列化选择或测试快照。
- **受限读取**按已选引用检查当前授权、启用、版本和端点，返回本项必要的连接材料。版本改变则中止本轮准备，不能临时换身份。旧 spec_from_row 拆出共用构造逻辑，shared 保持原样；identity 仅装配当前一枚。每次创建全新可变容器，禁止共享字典。取密后到进程启动仍有竞态，停用不保证已发出请求失效。
- **共用结果**是内核可消费的下游连接规格，可能含秘密，仅在受信任执行路径使用。检查 slug 唯一、目标来源与选定路径一致，先集齐再物化。McpServerSpec 不充当持久化身份模型。未来一对多聚合、需要租约清理或绕过内核自行驱动工具时再评估新接口。
- **能力最小集**沿用 Capabilities.mcp，增加适配器可选的连接兼容性判断，只针对实际需要的传输、鉴权头、隔离落点和工具能力。分“确认支持、明确不支持、未经验证”。既有 shared 保持原行为并显示警告。新 identity 要求组合已验证，未知或不支持在取密前拒绝。未来网关模式分别检查内核到网关与网关到上游，不能把上游传输要求硬编码成内核要求。
- **错误与可观测性**区分配置不支持、凭据不可用、写入失败、握手失败、工具拒绝、内核不可观测。前置失败走 McpError 和既有 API/运行错误，连接期可见错误走现有 log/error 或工具错误。进程内必需连接要从 connect_all 的部分失败中识别该项，终止并关闭已开连接；旧可选项继续告警。CLI 没有公开握手结果时只能显示“配置已下发，连接未确认”，不从日志缺失推断成功。不能识别协议失败又无法验证的组合不列为支持。无统一 connect/list_tools/call_tool/close 契约。
- **依赖方向**仅 runtime 编排调用上述函数，协作仍只通过 execution.py，适配器只依赖叶子。数据库、加密、任务上下文留在 Coda。无 ORM 的选择值、能力判定与纯配置转换有第二个真实使用方时才抽包；不要把整个 runtime 或 harness_mcp 作为公共 SDK。

### 5.3 Memora 接入与是否需要桥接

**首版不新增协议桥。** Memora 的 backend/memora/api/agent_mcp.py 已提供无状态、JSON 响应的 Streamable HTTP POST /mcp/agent，使用 Agent Bearer，拒绝查询参数。首选验证现有 HttpConnection 与一条能写 HTTP 头的 CLI。验证 initialize、initialized、tools/list、tools/call、协议版本响应、Accept、Host/Origin、工具 isError 与正文。若只有进程内客户端存在具体版本缺口，限定修复该客户端并补回归；若某 CLI 只支持 stdio 或没有 MCP 入口，标记不支持，禁止改用裸露密钥的命令行脚本。

**分开验证主体与链路。** Memora 的 api/agent_memory.py 已提供 GET /api/agent/v1/projects，与 MCP 的 list_projects 共用 identity 和 AgentMemory.discover，application/agents.py 返回 id、name、visibility、access。建议以受信任的同源实例基址派生两个固定路径，由内置声明指向只读验证器，保存时校验唯一私有 ID。它仅用于身份验证，执行仍走 MCP。反代若只开放 MCP，改用经过验证的只读 list_projects 探测或暂不开放绑定，绝不试探其他主机。REST 成功不能标成 MCP 已连通。实际调用再以 list_projects 结果核对，主体不符立即停用并排查路由；CLI 不可观测时需上线前人工核对，无法保证每次自动校验。

**业务差异停在边缘。** 内置声明指定传输、鉴权、独占策略与验证器。knowledge_base 维护工具提示，persona.compose_system_prompt 目前较早拼接 notice，应在组装提示前取得本轮有效选择，或按已解析结果延迟生成，避免协作覆盖后仍提示可用。对话、协作和反向分配共享同一份选择。Memora 作为正常分配只挂一次，不通过 agent_memory 再注入；与旧提供方切换在同一提交中完成。手建普通 HTTP 服务复用连接准备，不要求认识 agent_private。

### 5.4 每轮运行与失效处理

1. 按实际执行设备、用户、智能体解析本轮服务列表。协作 override_ids 为 null 时沿用分配，空数组表示不选。保留原 shared 覆盖行为；identity 服务必须已有本人的绑定。禁止节点传入身份或秘密。远程设备只解析目标端自己的绑定，缺失则报错，不随转发携带源端 Token。
2. 批量取服务与绑定，检查归属、可用性、内核能力、独占占用、有效期及端点版本。明确请求的身份无效时在启动前报错，不借用共享身份。辅助运行排除知识库，节点排除 Memora 时也不生成其提示词。
3. 用 security.py 在本轮构造独立 McpServerSpec，禁止修改共享缓存。原有适配器负责配置格式，框架不按 type_id 或 builtin_key 分支。进程内客户端每条连接单独带头；支持环境变量引用的 CLI 优先用隔离引用；会将秘密写入可共享工作区的适配器先禁止该模式，待具备安全物化后开放。
4. 对话切换智能体、解除分配、修改端点、轮换或撤销后，按配置版本失效连接与旧配置。空列表也清理平台上轮生成的条目，不碰用户文件。并行工单若可能共用同一 scope，增加步骤执行实例标识或串行保护。当前 _write_files 先写再 chmod，失败只告警。含密配置改为同目录私有临时文件、校验权限后原子替换；多文件失败阻止启动并清理本轮产物，不承诺跨文件原子性。清理失败且有残留风险时阻止复用。MCP 实时读取，不进 route_snapshot、协作图或历史消息。
5. 提示词按实际挂载生成。Memora 先 list_projects，再用平台 project_id 调 search_notes、read_note、create_note；默认写私有项目。共享写入需明确目标与写权限。更新先读 sha256，冲突重读。旧 bm_* 提示词只给旧库。对话人格与核心记忆保持原状。
6. 更换端点后所有旧验证失效，展示受影响清单。先由用户确认新目标，再使用新提交的凭据验证，禁止自动试发旧密钥。复用出口策略，远程要求 HTTPS，本机允许明确的回环地址，禁止携密跨址重定向。探测有超时和取消。日志、事件、错误、追踪、命令回显同时覆盖原始值及组合后的请求头。
7. 本地停用阻止新运行，提示已运行任务需取消并在 Memora 撤销才能立即切断旧凭据。具备任意文件读取能力的进程需独立系统用户或容器。切换身份不会抹除对话中已引用的笔记，敏感场景新建对话。

## 6. 实施顺序与退出条件

| 批次 | 交付与依赖 | 进入下一批前必须证明 |
| --- | --- | --- |
| 0 · 基线 | 固定当前 CLI 版本、样例配置与模拟服务，先验 HTTP 可达性与现有测试基线 | 记录各组合可表达、已实测、未支持三类证据，确认至少一条可行链路 |
| A · 数据与服务层 | 新表、兼容列、唯一占用、解析器、API、分配事务，默认不开新入口 | 旧库重复升级无变化，老请求可用，并发绑定只有一次成功 |
| B · 通用界面与执行 | A 后先封装原生准备函数并通过替身测试，再接双端、协作、设备、配置清理、脱敏与能力矩阵 | 双向分配结果一致，换人和取消分配无旧头残留，不支持的内核明确拒绝 |
| C · Memora 手动接入 | 依赖 B，增加内置声明、验证器、提供方切换和提示词。先用测试用户 | 两个不同私有项目隔离、共享权限生效、旧 Basic Memory 可切回。此处可独立发布 |
| D · 可选自动开户 | 依赖 Memora 新增受限的工作空间管理授权及可恢复的签发协议 | 断网重试不重复开户，管理凭据从未进入运行端。未满足时保留手动模式 |
| E · 数据迁移与退役 | 依赖 C 和迁移演练，独立于 D | 完成授权核对、内容对账、恢复演练和用户确认后才考虑停止旧服务 |

**跨系统恢复。** 首版先在 Memora 手动创建身份，Coda 远端只读验证通过后再开本地短事务，提交前重查归属与版本。绑定失败已有身份仍可重选。自动开户阶段保存操作编号与阶段，用同一 request_id 重试创建，记录外部 Agent ID。签发结果丢失时先核对并撤销孤立凭据，再补发，不能假定签发幂等。加密入库与本地绑定一次提交，失败写脱敏待处理记录。撤销失败可重试，禁止自动删有内容的项目。管理凭据仅用于后端，不能复用人类登录 Cookie。

**旧库切换。** 按用户盘点 main、agent-shared 与实际私有项目，核实历史共享库的数据归属。保留源库备份，逐项确认目标和授权，先试拷贝再冻结旧写入。按源项目、路径、摘要记录进度，目标文件同名异内容时暂停，不覆盖。核对数量、正文摘要、附件、链接和索引检索样本，无法迁移项单列；确认后切换单个智能体，禁止双写。回退先暂停新写入，导出并人工核对切换后的增量，再恢复旧提供方和绑定。旧版本程序不理解身份限制，降级前先停新任务、禁用并解除新服务、清理配置，再用已验证备份恢复，保留新数据。禁止删库重建。

## 7. 验收清单

- [ ] 数据与事务：旧库、空库、本地无鉴权、重复迁移、并发占用、重排、版本冲突。注入提交失败后独立会话验证原字段、引用、顺序与默认项。
- [ ] 边界：跨用户、跨服务、同主体两枚 Token、伪造身份、复制、停用、软删、换址、换钥、取消、超时、401/404/409。使用合成标记检查日志、SSE、响应、追踪与工作区均无秘密。
- [ ] 双端与执行：普通对话、重生成、IM、并行协作、节点空覆盖、远程设备、辅助任务、切换智能体。逐内核记录 HTTP 头、隔离、清理和拒绝路径的实测结果。
- [ ] Memora 实例：甲乙调用 list_projects 得到不同私有 ID，分别在 verify/same.md 写 R17 与 W29，读取只见各自内容，跨项目读取返回工具错误 404。共享项目甲可写乙只读，乙写失败；撤销甲不影响乙。相同主体换钥后项目 ID 不变。
- [ ] 发布验证：前端先执行 `cd frontend && npm run build`，再在仓库根执行 `bash scripts/test.sh`，确认 pytest 与 tsc --noEmit 结果。使用隔离数据启动并验收两端，分别记录通过、跳过、未执行。同步架构 §6、内置 MCP、记忆系统、协作与适配器文档，完成后按索引约定转为现状文档。

### 7.1 可替换性与隔离测试设计

以下是开发阶段待执行用例。用临时 SQLite、同一归属下两个 profile、一份服务、身份 A/B、凭据 A1/A2/B1 和本地模拟 HTTP 服务，另建其他归属的负例。凭据均为测试数据，断言失败只输出标签。以相同输入重复调用真实门面，禁止在测试中跳过权限解析和最终挂载。

| 用例与现有测试落点 | 操作 | 通过标准 |
| --- | --- | --- |
| 替换准备函数，test_mcp.py | 先原生准备，再注入只接受无密选择的替身，返回本地模拟端点与虚构短期票据。把替身的上游取密回调设为调用即失败 | 注册、分配 API、数据库行、提示和工具逻辑名相同；只有目标与下游鉴权不同。用同一适配器生成配置并执行一次模拟 tools/call，替身路径无上游密钥。越权时两种实现调用次数均为零 |
| 范围传递，test_ownership.py、test_mcp.py | 本轮用两个用户实例、同名服务和伪造绑定验证取密前拒绝。未来增加两个宿主同号用户、同一模板跨租户、群聊及撤权后重试 | 两个实例各自取密；错归属、无绑定或已撤销的请求既不取密也不生成文件。授权验证脱离 Web 入口仍生效 |
| 多凭据与并发，test_mcp.py、test_harness_mcp.py | A/B 用同一 URL，以屏障交错 initialize、list、call，模拟服务按请求验预期身份。A1→A2 期间暂停旧准备，恢复后重查版本 | 无串用，旧准备中止，新轮只用 A2，B 始终 B1。不同 session、请求头、配置字典与文件互不污染。401 不自动尝试备用凭据 |
| 并行及设备，test_collab_node_overrides.py、test_devices.py | 相同 profile 的两个节点不同覆盖，另开聊天；模拟远端点名、未点名、旧对话与新点名冲突 | 未选服务不能因别的节点写文件而出现。远端请求体无源端配置，冲突必须拒绝或显式新建，不能借用旧对话身份 |
| 原生兼容，test_adapters.py、test_deepseek_harness.py、test_task_card_mcp.py | 对照旧配置解析树、参数、挂载顺序，覆盖空分配、任务卡重渲染、辅助和旧库 | 必要行为等价，无重复取密。注入写文件失败不能启动含旧凭据的进程 |
| 能力与协议，test_harness_mcp.py、test_runner.py | 模拟 mcp=False、只支持 stdio、头不支持、未知版本、握手拒绝、工具 isError、卡住与取消 | 已知不支持不取密不落盘；必需项失败可识别，旧可选项仍告警；不把工具错误报成连接成功或自动再写一次，资源被关闭 |
| 去专用化，test_architecture.py、test_knowledge_base.py | 以另一虚构 Bearer 服务通过同一准备函数；用两种内核消费相同 Memora 分配 | 通用执行函数无 Memora 工具名、type_id、厂商 SDK 或内核文件格式分支；仅知识库提示和验证器理解项目语义 |
| 真实冒烟，独立测试工作空间 | 进程内客户端和至少一个已验证 CLI 各跑 §7 的双助手场景，记录内核版本、协议、头、授权、清理与回退 | 两条真实路径通过才宣称跨内核支持。缺少环境时列出未执行组合并缩小开放范围，模拟结果不替代真实兼容性结论 |

替身证明的是连接目标可以替换。它不证明第三方网关的委派、吊销、协议转换或会话隔离已经可用。禁止为通过测试新增第二个生产 Provider。

## 8. 未来接入成熟网关（不进入本次开发）

### 8.1 图三 · 分服务共存的目标形态

```mermaid
flowchart TB
  DB["原有服务、身份、凭据、绑定"] --> R["执行端 Coda：解析本轮授权"]
  R --> P{"按服务、内核能力、场景选路径"}
  P --> N["原生连接准备"]
  P --> W["网关连接准备适配器"]
  N -->|原生描述| K["同一内核适配器汇总配置"]
  W -->|网关地址与限时票据| K
  W -.->|授权映射或受控同步| G["选定的成熟 MCP Gateway"]
  K --> C["CLI 客户端或进程内客户端"]
  C ==>|获准直连的服务| D["本地 stdio 或旧 MCP"]
  C ==>|网关票据| G
  G -->|受限取密或密钥引用| V["受信凭据边界"]
  G ==>|上游身份 A 或 B| M["Memora 等外部 MCP"]
```

图中直连与经网关的请求可属于同一轮的不同服务。一个逻辑服务只走一条路径。网关准备适配器只对接厂商配置与授权接口，实际 MCP 流量由内核客户端和网关处理。网关的可达性、认证方法和功能均待验证。

### 8.2 身份与信任边界

1. Coda 继续维护用户、授权绑定与凭据版本，Memora 继续判定项目权限。网关只接收执行所需的派生授权。必要的外部路由 ID 或映射缓存放在适配器私有存储，可从 Coda 元数据重建，禁止在服务、身份、绑定主表增加厂商必填字段。
2. 优先按逻辑服务提供独立下游入口，保留现有 slug、工具名、参数与结果语义。由执行端为本轮授权换取短时票据，限制受众、用户、设备、智能体、服务、身份、凭据版本、运行和有效期。身份来自受信绑定，不能信任模型传来的 project_id、任意自报身份头或 URL 参数。工具发现和实际调用都校验授权。
3. 内核只拿网关票据。网关通过受控密钥引用、按授权临时获取或受信部署的密钥设施使用选定上游凭据，移除下游 Authorization 后重新设置上游鉴权。拒绝把 Coda PAT、设备令牌或人类登录态透传。若候选只能为整个服务存一枚静态 Token，无法维持 A/B 隔离，该服务留在直连路径。增加网关会扩大受信系统范围，须评估其日志、备份、管理面与撤销能力。
4. 工具缓存、连接与会话至少按归属、服务、主体、授权范围及凭据版本隔离。轮换、解绑、取消、超时后旧票据如何吊销、长任务如何续期、缓存何时失效需在选型时验证。无法限制票据作用域、无法保证失效时限就不迁移。
5. 网关若只提供聚合端点，先验证同名工具、命名空间、授权裁剪、列表分页、错误语义与上下文占用。不能保持现有语义时再考虑批量准备接口。若必须独立租约，届时在准备与收尾间增加显式释放，不把副作用藏在 mcp_mount。完全无工具入口的内核另行评估，网关不能提供缺失的模型工具循环。

### 8.3 候选调研与迁移成本

以下链接指向项目自身资料，仅作为后续验证起点。不同候选解决的问题不同，尚未安装、压测或确认与 Coda 的租户模型相容。

| 候选 | 值得验证的切入点 | 主要成本或淘汰条件 |
| --- | --- | --- |
| [FastMCP Proxy Provider](https://gofastmcp.com/docs/servers/providers/proxy) | Python 代理与服务组合 | 验证请求级授权与客户端隔离，需要自建大量管理和运维能力时不选 |
| [IBM ContextForge](https://github.com/IBM/mcp-context-forge) | 已有网关、注册与代理能力 | 验证外部身份映射、权限同步、部署和升级成本，避免两套授权来源 |
| [Supergateway](https://github.com/supercorp-ai/supergateway) | stdio 与远程传输桥接 | 适合先验证传输缺口，另测进程隔离、凭据注入和生命周期 |
| [MCPJungle](https://github.com/mcpjungle/MCPJungle) | 集中管理和连接多个 MCP 服务 | 验证同地址不同主体、工具命名、撤销与现有目录如何共存 |
| [MCP 官方 Python SDK](https://github.com/modelcontextprotocol/python-sdk) | 客户端、服务端协议实现及互通验证 | 可用于缩小协议维护范围。若仍需自行构建完整网关，超出本次范围 |

### 8.4 小步切换和撤回

1. **先确定是否值得引入**。累计真实失败组合、重复连接开销、无法隐藏长期凭据的场景和维护成本。仅配置字段差异优先修适配器。出现跨内核重复桥接或强制凭据隔离需求，再做网关试验。
2. **隔离验证**。在测试部署用 A/B 两身份重放只读发现和读笔记，比较工具清单、权限、结果、脱敏、超时和取消。测首轮延迟、并发失败率、内存与故障恢复，对照同版本直连基线确定上线阈值。禁止影子执行生产写入。
3. **按需加路由**。未来在执行端使用独立部署策略按服务、内核声明能力、设备与运行场景匹配，缺省 native。先一个测试用户的一项 HTTP 服务，再扩到指定内核、对话与协作。每轮冻结选定路径，保留本地 stdio、旧库和内部任务卡直连。内核适配器继续只认最终连接、配置和事件，不访问第三方管理 API。
4. **回退**。发现跨身份、权限放大或秘密泄露立即停发票、取消受影响运行、撤销暴露凭据、清理临时配置与会话。仅在允许上游密钥进入该内核且原生能力已验证时，由管理员切回下一轮直连；强制隐藏密钥的服务保持不可用。请求中途禁止自动改道或重放写操作。回退只变策略，不改绑定和用户端点。
5. **成本边界**。一服务一入口且鉴权兼容时主要增加连接准备、部署和测试。需要命名重写、会话黏性或令牌续期时需修改生命周期和适配器。完全不同的工具调用模型可能要求新的执行契约，不能承诺零重构。

## 9. 风险、未决问题与放行记录

| 风险或未知项 | 负责边界与验证方式 | 未通过时的选择 |
| --- | --- | --- |
| REST 同源路径未开放、代理改写协议头、私有项目 ID 发生变化 | Memora 集成侧比对 REST 与实际 list_projects，验证反代部署 | 不自动改绑，重新核验并由用户确认 |
| 相同 scope 并发写入、CLI 插件读其他配置、常驻进程复用旧连接 | 运行层并行压力测试、检查空分配和切换后的实际工具清单 | 串行化或使用独立执行目录，无法隔离的组合关闭身份模式 |
| 密钥进入配置文件、CLI 环境或第三方日志 | 适配器逐项审计。文件权限不能隔绝同一系统用户，直连必然有受信客户端接触上游凭据 | 强隔离场景使用独立环境或暂不开放，等待可验证的委派路径 |
| 远端版本落后、未点名时默认智能体变化 | 设备端确认实际执行者与远端绑定，展示远端配置状态 | 不从源端补发密钥，不把本地验证标为远端成功 |
| 老版本忽略身份字段、旧客户端整表替换 | 发布前在副本演练升级、停用与降级 | 按 §6 恢复，禁用身份服务后才允许旧版本接管 |
| 网关可替换性被高估 | 架构测试检查无厂商字段和反向依赖，未来用真实候选运行 §7.1 | 保持原生，记录不兼容点，单独评审扩展 |

每次放行保存一张记录，列出 Coda 版本、执行设备、内核版本、服务版本、传输与鉴权、实测结果、失败原因和回退验证。**本文件交付的是代码审查和测试设计。新身份表、连接准备函数、Memora 真实联调和网关均未实施。**
