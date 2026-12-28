# 多内核 MCP 连接路由实施手册

> **状态**　正在复审。返工请先读 [R1–R9 验收清单与复现脚本](mcp-recheck/README.md)。下文记录基于 `db6c9be` 的原实施计划，执行前核对当前工作区已实现的部分。背景与实测记录见[设计方案](mcp-runtime-routing.md)。项目规则以 [AGENTS.md](../../AGENTS.md) 为准。
>
> **第一批交付 T01–T07**　让用户在分配时就知道服务能否使用，运行不再悄悄丢工具或换协议。**第二批 T08–T11**　有了可复现的互通测试，再单独实现旧 SSE 桥接试点。T12 是后续扩展条件，不纳入首批。每批都可独立构建、验证、回退。

## 0. 给执行者的开工指令

1. 读完项目规则、本文和[架构文档 §6](../架构/architecture.md)。先看 `git status --short`，不要覆盖已有工作。核对下表锚点，函数改名时按职责定位。先复现再改。首批不新增依赖、数据表、配置开关、适配器事件、后台进程或外部服务。
2. 按任务顺序完成，每项补回归测试。不要为了让测试通过修改架构守卫、绕过旧身份检查或写入用户数据。遇到新增产品语义与仓库规则冲突，采用本文标出的兼容行为，列明待决策差异，继续独立任务。
3. 每批结束交付变更清单、运行命令、通过/失败/跳过/未执行项、CLI 证据表、已知限制和回退验证。测试凭据只能用临时随机值，不打印、不进快照。没有对应 CLI 时用替身跑自动化，并将真机列标为未执行。
4. 仅接手首批时，到 T07 为止。接手完整方案时，继续执行第二批，试点默认关闭。缺少真机证据的组合保持关闭，仍完成其可离线验证的测试。禁止把试点顺带扩展成全部 MCP 流量的中转服务。

### 改动导航

| 现有位置 | 找到这些符号 | 改动限度 |
| --- | --- | --- |
| [agents/base.py](../../backend/app/agents/base.py)、[agents/mcp.py](../../backend/app/agents/mcp.py) | `McpCompatibility`、`mcp_compatibility`、`McpMount`、`McpServerSpec` | 保持原生能力的唯一判据，补挂载结果 |
| [runtime/mcp_execution.py](../../backend/app/runtime/mcp_execution.py) | `McpScope`、`resolve_bindings`、`check_selections`、`prepare_connections` | 在选择之后、受限读取之前接入纯决策 |
| [runtime/mcp.py](../../backend/app/runtime/mcp.py) | `_resolve_bindings`、`replace_bindings`、`_selection_reader`、`prepare_mcp_home` | 复用授权与原子写入，组织实际连接，避免往此文件继续堆规则 |
| [api/agents.py](../../backend/app/api/agents.py)、[api/mcp.py](../../backend/app/api/mcp.py) | `_drop_incompatible_mcp_servers`、`set_agent_mcp_servers`、`_require_visible` | 换内核、双向分配、预览权限和状态码 |
| [runtime/service.py](../../backend/app/runtime/service.py)、[collab/execution.py](../../backend/app/collab/execution.py) | `_prepare_reserved`、`PreparedRun`、`PreparedStep`、`release_prepared` | 实际运行范围、准备和收尾。协作只能经 execution 访问运行层 |
| [frontend/src/lib/mcpBindings.ts](../../frontend/src/lib/mcpBindings.ts) | `validateDraft`、`assignable`、`mcp_revision` | 双端合用预览和草稿逻辑，不复制内核能力表 |

### 执行顺序与分批回退

| 里程碑 | 依赖与可交付成果 | 允许合入的条件 |
| --- | --- | --- |
| T01–T03 | 先复现，再改能力、纯决策和运行入口。单独运行纯函数用例，随后跑挂载与身份回归 | 首次失败记录保留在报告中，最终用例均通过 |
| T04–T06 | 在同一规则上补特殊路径，再接预览 API 与双端页面 | 后端可先发布，旧前端仍能保存和移除绑定。页面不得依赖尚未部署的必填字段 |
| T07 | 互通样例可提前准备，交付前用最终实现复跑 | A1–A5 有明确结论，未实测能力不额外开放 |
| T08–T11 | 协议样例 → 独立桥 → 受管连接 → 真机试点 | 默认关闭时等价于第一批。试点启用前 B1–B3 通过 |
| T12 | 只记录扩展条件 | 不创建空实现和预留表 |

## 1. 先锁定设计边界

### 1.1 四件事分别由谁判断

| 问题 | 权威来源 | 不能据此推断 |
| --- | --- | --- |
| 这轮有权使用哪些服务 | 用户归属、有效绑定、协作覆盖、执行范围与平台内部声明 | 能看到服务就能运行 |
| 内核能否直接使用该组合 | 适配器的 `mcp_compatibility(transport, auth_mode)` | 有 MCP 总开关就支持所有传输 |
| 本轮该走哪条路径 | 拟新增 `runtime/mcp_routing.py` 内的纯函数 | 能通过桥使用就等于原生支持 |
| 运行到哪一步 | 实际渲染、写入结果、握手、枚举和调用证据 | 配置已写入就等于模型可调用 |

**控制复杂度的决定**　先保留两参数钩子及 `McpCompatibility.ok`，不要给每个内核新增一份独立能力注册表。各内核共同的判断可在叶子层抽成纯函数，实际传入哪些组合仍由适配器决定。不要使用“传输集合 × 认证集合”的笛卡尔积，例如 HTTP 身份开放不能推导出 stdio 身份开放。

首批版本差异只记录证据，无需每轮跑 `--version`。同一适配器真正出现版本或模式分歧时，再增加可选、无密的关键字上下文，默认值保持旧调用可用。同步升级所有覆盖方法和测试替身。内核自行解释版本及启动模式，平台不得读取特定内核的 options 键。无法识别时走保守结果。无需为未来组合先实现插件中心、通用规则语言或持久化缓存。

### 1.2 最小内部契约

在 `runtime/mcp_routing.py` 使用不可变、带 slots 的数据类，只有纯计算。它可依赖 `agents/base.py` 与 `agents/mcp.py`，不依赖 ORM、HTTP、运行注册表、`runtime/mcp.py` 或 `mcp_execution.py`。由调用者将已检查的数据投影成以下字段，不构造假 `McpScope`。

| 对象 | 必需信息 | 约束 |
| --- | --- | --- |
| `RouteRequest` | 批内唯一引用、slug、来源种类、原始 transport、auth_mode、required、所需 capabilities | 不传 URL、命令、参数、env、headers、令牌、ORM、身份或凭据对象。内部项与数据库项用不同种类的引用 |
| `RouteDecision` | 引用、native_status、route、target_transport、reason_code、中文 reason | route 为 direct / blocked，第二批增加 bridge。blocked 的 target_transport 为空，直连等于原始传输，桥接表示内核侧传输 |
| `plan_connections(definition, requests)` | 输出等长、同序的决策元组 | 只调用已有能力钩子。按本批不同组合复用结果，避免跨请求缓存。预览的多个候选相互独立，不在此判断它们是否同时分配 |
| `McpMount` 新增 `mounted_names` | 原始 slug → 实际配置键 | 按真正写入的条目生成。空字典表示没有写入，过渡期 None 表示未上报。内置 MCP 适配器最终均需上报，第三方未上报不能标成已核实 |

对同一决定分别应用“界面新增/接口写入/保留/运行”的动作，由 `mcp_routing.py` 中一个纯策略函数给出 `allow / warn / reject / skip`。调用方传操作与是否已有相同绑定，不能传“是否允许”。授权、归属、软删除、身份校验和重名冲突优先级更高，仍由已有服务层处理。禁止把决策写回服务表、绑定表或路由快照。

### 1.3 决策表与兼容策略

| 情况 | 新增绑定 | 已有关系随整表保存或换内核 | 实际运行 |
| --- | --- | --- | --- |
| 已支持直连 | 允许 | 保留 | 按原协议直连 |
| shared / none 未验证，原有配置路径存在 | 明示未验证，允许兼容尝试 | 保留并提示 | direct + 警告，不能显示已验证 |
| shared / none 明确不支持，无可用桥 | 新界面不提供新增，旧接口按下段执行 | 通用项保留并提示，允许移除 | blocked + 告警，不取该项密钥、不写入、不启动 |
| 身份项或其他必需项，未知或不支持 | 拒绝 | 不允许通过换内核隐式解除身份 | 整批失败，所有 MCP reader 调用次数为零 |
| 已验证桥接，且符合试点范围 | 第二批允许并标注桥接 | 保留原始服务 | 仅走指定桥，不再同时直连 |
| 只读扫描项跨内核 | 拒绝 | 沿用换内核时移除不匹配扫描项的现行规则 | 不得通过桥跨内核使用 |

**共享项的兼容边界**　[AGENTS.md §3.9](../../AGENTS.md) 规定共享与无鉴权沿用升级前行为。首批保留原 PUT 的存储兼容性，两种请求形态 `mcp_ids` 和 `bindings` 一视同仁。对已知不能执行的可选项，旧客户端仍可保存关系，回读明确标为 blocked；新界面按预览禁用新增。若产品决定收紧写入，单独同步约定、旧客户端和用例后，才对新增且 blocked 的项返回 422。不要用客户端版本、请求形态或内核 ID 猜测权限。既有绑定按服务 ID 和身份 ID 比较，重排位置不算新增。已停用、被删除、身份过期或被撤销按原规则处理，兼容策略不覆盖这些检查。

必需性独立于认证方式。保留平台目前只接受 HTTP + Bearer 独立身份的入口限制。CLI 原生支持凭据交付不证明可在首次模型请求前强制枚举。首批不增加虚构的“严格模式”，不自行关闭现有身份入口；已知必需项失败立即中止，不能观察的阶段如实标注，未验证的新增身份组合不放行。

## 2. 第一批任务清单

### T01　固定现状与测试样例

- 新建 `backend/tests/test_mcp_routing.py`。一个可计数的假适配器分别返回三态，一个假 reader 只记录被读取的服务 ID。覆盖三种传输 × 三种认证，区分服务形状本身非法与适配器未知。输入顺序颠倒后，必需项失败依然零读取。
- 先用同名、同 URL 的 HTTP 和旧 SSE 比较 Codex 配置，再复现 DSH、Pi “查询支持但挂载跳过”。保留 [DSH 现有测试](../../backend/tests/test_deepseek_harness.py)中跳过和告警的保护。最终断言是能力、计划与真实配置相符，不能把误报固化成正确行为。
- 记录无 MCP 内核、已有共享分配、独立身份、空分配、换内核与重生成的基线。只用临时目录的 HOME、工作目录和测试库，不触碰真实内核配置。

### T02　修正原生能力与配置生成

1. 在 `agents/base.py` 保留总开关关闭时的 unsupported。对未声明的新组合默认 unknown。给当前适配器明确声明，避免一改基类就让全部旧内核能力消失。更新 `McpCompatibility` 的说明，删除“所有 unknown 都阻止运行”的歧义。
2. 按下表处理。适配器内部可共享同一判断助手，前端、API 和 runtime 不出现内核 ID 分支。身份分支单独保留现状，尤其不要让旧 SSE 的普通项判断覆盖身份用例期待的 unknown。
3. 给每个内置挂载实现补 `mounted_names`。从同一个生成循环或配置对象计算，禁止简单照抄输入列表。JSON、TOML 解析回读只在测试做。Pi、DSH、OpenClaw 验证归一化后的键名、碰撞与跳过项。进程内 Harness 的映射仅表示收到清单。
4. 生成配置之后，在写入前对照计划检查遗漏、意外新增和重复键。任何多出的服务、名称覆盖或必需项遗漏均失败。可选项遗漏必须告警，剔除后使用剩余项重新生成一次，结果仍不一致则停止。任务卡填入 HOME 后的最终渲染也要复核。空分配仍要写空配置或剥离旧表。

| 适配器文件（均在 `backend/app/agents/builtin/`） | 首批处理 |
| --- | --- |
| `deepseek_harness.py`、`pi.py` | 共享和无鉴权的旧 SSE 明确 unsupported。保留直接调用挂载函数时的防御性跳过 |
| `codex.py` | 当前渲染器无法表达旧 SSE，两个启动模式都不能将其当普通 URL 写出。判断放在适配器中，勿改变其他内核的通用 URL 解析 |
| `claude_code.py`、`codebuddy_cli.py` | 保留三种配置以及现有 HTTP 身份交付。将厂商声明与本机验证阶段分开 |
| `qwen_cli.py`、`hermes_agent.py`、`openclaw.py` | 只有配置证据的组合标未验证、保留原生尝试。保持白名单与原生隔离方式 |
| `openai_harness.py`、`harness_mcp.py` | 保留三种工具客户端、必需项限制及其自建实例。不得改成先绕桥 |
| 其余声明无 MCP 的适配器 | 不为通过测试伪造挂载。OpenCode 当前只有接入计划，禁止顺手新增适配器 |

**验收**　动态枚举 `all_agents()` 校验能力与挂载契约，不把当前内核数量写死。原有两参数调用、[CLI 身份测试](../../backend/tests/test_mcp_cli_identity.py)、隔离与脱敏测试保持通过。

### T03　贯通选择、准备和运行

```text
真实 profile / scope → resolve_bindings → 加入平台候选元数据
 → 校验整个集合 → plan_connections → 处理必需失败和可选跳过
 → 只读取有效项 → check_prepared_spec 原目标校验
 → 生成最终 ctx.mcp_servers → 挂载核对 → 写入 → 启动 → 收尾
```

- 别混淆两个同名职责。`runtime/mcp.py:_resolve_bindings` 校验待保存的分配，`runtime/mcp_execution.py:resolve_bindings` 选择本轮实际服务。各自在现有归属校验之后使用同一纯决策。保留 `identity_compatibility`、`identity_support_for` 作为兼容入口，原生判断仍走同一钩子。
- 保留 `check_selections`、`prepare_connections` 的直接调用保护及 `prepare_one` 测试替身。建议在 `mcp_execution.py` 新增内部批处理函数返回规格与告警，原函数保持现有返回类型，二者共享实现。禁止让外部传入“已通过校验”的列表绕过检查。计划不会取密；检查失败发生在任一 MCP reader 前。准备中途失败不返回部分结果。
- `prepare_mcp_home` 仍为生产物化入口。无 scope 的旧调用也检查兼容性，先选无密元数据再构造规格，不能先由 `mcp_servers_for_agent` 解密所有服务。旧路径不开放身份或桥接。不传 profile/session 的挂载单测仍能运行。
- 复用 `_selection_reader` 的短会话复核范围、归属、启用、来源、slug、版本、绑定和身份。预览不锁定运行结果。旧对话按 [conversation_profile](../../backend/app/runtime/profile_snapshot.py) 返回的实际内核和选项判断，权限仍用当前关系。不能回写快照或复制授权。
- 可选项跳过使用现有 `mcp_warnings` / 步骤 warnings，按服务与原因去重。若隔离配置写失败可能加载旧服务，必须阻止启动，不能只返回“本轮未挂载”。准备错误沿用 `McpError → ConfigurationError` 或 `StepError`，运行中失败沿用 error 事件。准备取消必须向上传播，释放对话占用，重生成失败保留旧回复。

### T04　补齐特殊路径与事务

| 场景 | 实施要求 | 失败时确认 |
| --- | --- | --- |
| 进度卡 | 在 `_begin_task_card_context` 前判断内部 stdio 候选，沿用主场、持久会话与原开关条件。若无路径，走已有围栏提示，不设置 `ctx.task_card_mcp`，不创建令牌。仍只预允许 update_task_card | 开始后写凭据失败需 finish 并清理标记，不能保留无效配置或权限。若提示已按 MCP 注入且无法安全重建，终止准备 |
| Basic Memory | [agent_memory.memory_spec](../../backend/app/runtime/agent_memory.py) 的共享模式候选依次为 HTTP、stdio，私有只允许 stdio。先按能力过滤候选，物化时才执行 `ensure_project` 和 `shared_url`。让函数只选允许的候选，核对真实返回协议。不要由 runtime 猜测 CLI 配置 | HTTP 未起且 stdio 不可用时明确告警，不能悄悄越过计划。保留项目约束。知识库提示、估算与物化须一致 |
| Memora | 仍走身份选择、项目范围、凭据版本及严格校验。用原有 `memory_turn_from_selections` 结果，不自动替换为 Basic Memory | 缺凭据、必需项被覆盖或身份停用时失败。节点显式排除该服务时不生成相关提示 |
| 特殊名称 | 任务卡、Basic Memory 与普通服务相撞按原优先规则，必需项相撞失败。Basic Memory 的旧手工配置还要沿用 `is_memory_spec`，不能只按名字删除 | 无密阶段可确定的冲突在读取前拒绝。必须读取后才能识别的旧形状在挂载前二次检查 |
| 换内核、复制 | [冻结路由](../../backend/app/runtime/profile_snapshot.py)、默认项、技能、绑定、知识库与凭据引用同一入口提交。复制不继承身份。换内核移除扫描项时沿用 force_revision。通用项仅显示告警不改绑定版本 | 让末尾凭据写入故意失败，回滚后另开会话核对以上各项和版本。身份不兼容换核返回 409，引导先显式解绑 |
| 协作 | 节点 `mcp_ids=None` 继承，空数组排除普通项，非空采用原节点授权规则。节点可选同归属的通用服务，身份必须已有该执行者的有效绑定。覆盖不回写。两条准备路径都走 execution 边界 | 同时运行两节点，一个取消不影响另一个。变更智能体后重跑重新判断。不要把节点选择当成永久分配 |
| IM、召唤、远程、辅助 | IM 走原运行桥。召唤按被召唤者及独立范围。远端自己选服务和判断能力，本机只转发既有协议。辅助调用空集合且不能重读上轮 MCP 文件 | 控制端零取密、零本地子进程。辅助调用零连接，重生成失败时原回复和占用状态正确 |

### T05　增加一个只读批量预览接口

**拟新增** `POST /api/mcp-servers/route-preview`，放在 `api/mcp.py` 的动态 ID 路由之前。Pydantic 模型放在 `schemas.py`，嵌套请求均 `extra="forbid"`。它只回答“给定内核和可见服务是否匹配”，不模拟整个写事务。多个内核可共用一次请求，反向分配无需按智能体逐页请求。

```json
{
  "pairs": [
    {"type_id":"deepseek-harness","mcp_server_id":"svc-search"},
    {"type_id":"claude-code","mcp_server_id":"svc-search"}
  ]
}
```

以下响应仅表示当前设备的静态判断。

```json
{
  "items": [
    {"type_id":"deepseek-harness","mcp_server_id":"svc-search","native_status":"unsupported","route":"blocked","target_transport":null,"reason_code":"transport_unsupported","reason":"此内核无法直连旧 SSE，可改用服务商提供的 Streamable HTTP 地址。","can_add":false},
    {"type_id":"claude-code","mcp_server_id":"svc-search","native_status":"supported","route":"direct","target_transport":"sse","reason_code":"native_supported","reason":null,"can_add":true}
  ]
}
```

- 每批 1–200 对，服务 ID 长度沿用绑定契约，拒绝空字符串及重复对，响应顺序与输入一致。前端先去重再分批。服务按 ID 集合查询，内核从当前可见注册定义取。禁止逐对取完整智能体详情或执行 `availability()`。测试中对 1 对和 200 对记录 SQL 数，不能随配对数线性增长。
- 按目录可见性和 `_require_visible` 复核，内置与独立身份必须严格归属。不存在、已删、越权的对象统一 404，不返回部分数据。格式非法 422。可见但不可用的组合返回 200 和逐项原因。禁止客户端传入身份令牌、目标 URL、owner、device、路径、是否已验证等字段。
- `can_add` 只控制候选可选性，仍需身份选择、独占、版本和权限校验。预览对互斥候选不提前报重名，保存最终集合时才核对。原因码建议固定为 `native_supported / native_unverified / no_mcp / transport_unsupported / identity_unverified / source_mismatch / unavailable / internal_only / bridge_ready`。可用性、来源优先于传输，未知码回退为“无法判断”。不可用项保留独立的原生能力结果。
- 请求不写库、不解密、不创建进度卡、不启动 CLI 或网络探针。无需返回身份名、凭据 ID、原始地址、命令和配置。预览不改变 `mcp_revision`，也不替代 PUT 的 `expected_revision`、`confirm_memory_switch` 与身份独占检查。API 预览不足以确认远端或历史对话的实际路径。
- 在 `AgentMcpBrief` 增加可选的 `route_preview`，复用同一输出投影，不由 HTTP 回调自己。原有 `mcp_identity_support`、`identity_support` 等字段保留。维持 `mcp_ids` 与 `bindings` 二选一，旧客户端不能误删身份。管理员可见不代表可代用，执行时仍按智能体归属复核。

### T06　双端交互与竞态

1. 类型和请求分别进 `frontend/src/lib/types.ts`、`lib/api.ts`。在 `lib/mcpBindings.ts` 抽出共享预览 hook，以内核 ID 和服务 ID 成对索引。只缓存当前页面的一次有效请求，切换用户、修改服务、重扫、换内核、更新版本后失效。请求序号或中止信号丢弃迟到响应。
2. 正向分配接 `McpBindingEditor` 与 `McpPicker`，反向分配接 `McpAssignPanel`。智能体编辑页按草稿的目标内核预览，显示“保留但本轮不可用 / 切换后移除扫描项 / 需先解绑身份”。不要仅根据旧智能体的身份字段判断目标内核。桌面 `NodeInspector`、移动 `CollabNodeForm` 共用选择器，继承与显式空集保持可区分。
3. 已绑定的 blocked 项必须可取消，不能因为过滤候选就丢掉草稿里的 ID。预览超时或失败显示重试及“未能检查”，不得显示绿色成功，不清空既有关系。可删除或取消修改。出现保存冲突刷新详情，保留可恢复草稿，不自动覆盖新版本。
4. 目录和智能体页文案使用“预计直连 / 未验证 / 不可用 / 预计经本机桥接”。运行事实用“已下发 / 已握手 / 已枚举 / 调用成功或失败”，只跟随真实证据。首批复用已有日志与错误展示，无需另做仪表盘或新建 SSE 事件。移动端更新 `frontend/public/m/sw.js` 缓存名，样式和组件白名单遵循项目约定。

### T07　首批交付与验证工具

- 参考 [现有身份验证脚本](../../scripts/verify_cli_mcp_identity.py)，新增 `scripts/verify_mcp_transports.py` 及测试专用样例。无需模型账号，默认只跑项目内模拟服务和客户端。显式指定本机内核时使用隔离 HOME、XDG、工作目录和虚构环境，禁止带入个人配置、凭据或插件。各内核命令适配放测试脚本或测试夹具，不进入生产 runtime。
- 三种服务提供相同的只读 echo 工具。旧 SSE 入口拒绝直接 POST，握手返回不同的消息路径。Streamable HTTP 同时覆盖 JSON 响应和 SSE 响应。记录模拟端实际收到的 initialize、initialized、tools/list、tools/call 和参数回显，避免仅看 CLI 退出码。未分配的诱饵服务计数恒为零。
- 记录操作系统、CLI 精确版本、启动模式、Coda 提交、协议、认证、配置、握手、枚举数、调用回显、取消后残留、未执行原因。无 CLI、缺少运行权限、无法观察均不算通过。至少一次经 Coda 的真实对话核对授权项可用、未分配项未出现，独立 CLI 的 `mcp list` 不替代此项。
- 按第 4 节验证并更新 `docs/架构/architecture.md` §6、`docs/cli/README.md` 及涉及内核文档。给测试脚本附可复现的运行说明。第一批交付不得依赖第二批存在。

## 3. 第二批任务清单

### T08　界定桥接能力，先验证协议再接生产

**唯一试点**　当前执行设备上的 CLI → 回环 Streamable HTTP → 同设备受管桥 → 老式 SSE 工具服务。测试先用 Codex app-server，再测 DSH 和 Pi。试点的好处是新内核只需证明自己能安全连接这个 HTTP 入口，旧 SSE 客户端只维护一份。

满足以下条件才产生 bridge 决策，其余保持第一批结果。

- [settings.py](../../backend/app/settings.py) 增加部署级 `CODA_MCP_SSE_BRIDGE`，默认关闭，文档示例同步 `backend/.env.example`。这是生产功能开关，不能改变 `prepare_one` 实现或指定其他服务器。关闭时不启动监听、不分配票据。
- 仅平台手工配置的 `transport=sse`、`auth_mode=none`、非必需项，且原生结果因旧 SSE 明确不支持。无入口、未验证、停用、扫描、内置、身份或 shared 均不尝试。shared 即使暂时没有请求头也不能猜成 none。禁止自动改旧行。服务若需要上游授权，试点不会解决它。
- 支持范围限工具。禁止把既有名称、地址或路径后缀当能力证据。首次实际握手核对上游支持 tools。若上游还要求桥无法提供的能力、工具契约无法保真或用户需要资源、提示词等能力，则拒绝并报告具体限制。服务元数据不能证明只需工具时，界面明确“仅转发工具，连接时复核”。
- 在现有能力钩子上增加可选的“本地受管 HTTP 入口”判定上下文，检查配置隔离、环境变量引用、回环可达与续接时端点刷新，不能用 `http + identity` 的结果代替。对传输、启动模式、版本、系统有条件的支持，只在执行端有对应验证记录时放行。无证据保持 unknown。各适配器只声明入口能力，不知道真实上游是什么。纯决策函数接收无密开关与能力事实，不读环境、不查注册表。
- 第一个可合并增量仅含协议测试和假内核，不对真实内核默认放行。后续以 T07 证据补适配器声明，给出明确的验证版本与模式。Pi 当前没有已验证的票据交付路径，不能因为能生成 HTTP 配置就勾选支持。

**试点的版本取值**　由执行端沿用内核可用性检查的已知结果，路由预览不得触发探测。若现有接口拿不到可复用的版本，先在显式内核检测时产生进程内记录，按可执行文件路径、文件变更标识和运行模式失效。无记录时提示需要检测，不能仅凭测试机证据猜测生产版本。条件依赖特定模式且预览缺少模式时，返回保守判断并提示实际运行会复核；需要精确预览时仅增加可选的已授权 profile_id，由服务端读取模式，禁止客户端提交任意启动参数。

### T09　实现最小协议桥

采用已有 FastAPI、uvicorn 和 httpx。建议 `runtime/mcp_bridge.py` 管监听与租约，`runtime/mcp_bridge_protocol.py` 管请求、会话和错误映射。路由装在**独立的回环应用**，不进入主应用的公共路由，不导入 `app.api` 或 `app.mcp_server`。不要复用 `/api/mcp`、外部令牌或模型记录网关。

**客户端复用边界**　现有 [harness_mcp.py](../../backend/app/agents/builtin/harness_mcp.py) 的 `_PendingRpc.call_tool` 会把结果变成文本，`list_tools` 会合并分页，`McpPool` 会重命名。桥不能直接拿这三者当透明转发器。先在同层辅助模块抽取旧 SSE 会话与原始 JSON-RPC 请求接口，保留旧导入与测试兼容。协议代码只收连接所需数据、超时与受控 HTTP 客户端，不能获得数据库会话和整轮凭据。Harness 在外层继续做原有归一化。只在出现复用时再抽取其他传输。

**协议流程**　两跳分别协商版本、请求 ID 和会话。依据 [Streamable HTTP 规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) 与[取消规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/cancellation) 执行，明确支持的版本及未支持行为。禁止把上游 2024-11-05 直接伪装成已完整实现新版协议。

| 步骤 | 行为与断言 |
| --- | --- |
| HTTP 入口 | 仅接收预设 MCP 路径。POST 校验类型、长度与单条 JSON-RPC 结构，普通请求返回 JSON，已接收的通知返回 202 空体。不提供独立事件流时 GET 返回 405。拒绝不支持的版本与批量形态，校验协商后的协议头 |
| initialize | 票据通过后才建上游 SSE 连接，校验事件给出的 endpoint，发送初始化，保留上游协商结果。向下游只声明已实现的能力，生成独立会话 ID。不能把上游 URL、响应头或会话 ID 暴露给内核 |
| 会话 | 后续请求按票据和会话双重校验，缺失或失效按规范返回错误。支持客户端在同一轮内多次初始化，各会话独立计数、独立关闭。DELETE 关闭对应会话，不能释放其他会话或其他服务 |
| tools/list | 保留名称、描述、inputSchema、outputSchema、annotations。分页游标限当前会话。限制页数、条数、响应大小，防止循环游标。只允许调用已公布的工具。超限、重名或结构无效要报错，不偷偷改名或截断 |
| tools/call | 校验工具名与参数，按请求对应的上游会话调用一次。保持 content、structuredContent、isError 和非文本内容约定，能力不匹配显式失败。工具业务错误与 JSON-RPC 协议错误分开。超时、断线或结果未知时禁止自动重放 |
| 取消与异常 | 转换请求 ID，取消只影响对应调用。清理 pending、流、后台任务。运行取消关闭整条租约。未知方法返回标准错误，不将未知方法或请求头直接转交上游。错误消息只含允许公开的原因 |

沿用项目既有限额作为起点。示例初值为每轮最多 16 个服务、每服务 32 个工具、每次枚举最多 20 页。按整轮预算统计，明确多会话、并发、字节上限和超时，使用有界读流，不能先把无限正文读入内存再检查。工具调用超时取剩余运行预算和操作上限中较小的有效值，普通对话无限时也要有独立的连接与调用超时。协作步使用自己的预算。取消不得被通用异常处理吞掉。

### T10　打通受管连接、凭据和生命周期

1. **分清两种规格**。受限 reader 返回真实 `upstream_spec`，先通过现有 `check_prepared_spec` 校验；直连直接使用，桥接才创建 `kernel_spec`。第二次核对计划引用、原始 slug、required、局部端点、租约与 scope。只有内核侧规格交给 `ctx.mcp_servers`。不能放宽原函数的传输一致性检查，不能把桥地址写回服务行。
2. **分清必需与凭据交付**。`plan_required_http_env` 目前只为 required HTTP 项生成变量。桥接服务是可选项，不能伪造 required。建议给运行内规格增加默认关闭的受管交付标志，沿用原身份变量编号，桥票据用独立命名空间。生成配置与构造命令共用同一纯映射，后注入覆盖同名用户变量。兼容现有两类身份头。扩展 `prepare_mcp_home` 中受管路径、扫描、原子写入及清理条件，包含可选桥票据；`runner._run_secrets`、错误日志、命令回显、轨迹与事件都测试擦除。P2 必测“一条身份 + 两条桥 + 一条普通服务”顺序互换。
3. **资源所有权**。运行进程按需创建一个回环监听器，绑定 `127.0.0.1` 和系统分配端口。并发首次启动加锁，绑定到实际 socket 后报告地址，失败释放 socket。生命周期由应用持有，禁止覆盖主服务信号处理或输出请求日志。运行持有独立、可幂等 `aclose()` 的租约组，以 `scope.execution_id` 关联，不能依赖尚未分配的 run_id。租约映射每服务一条，单一固定路径按授权选服务，无需 URL 中携带任何秘密。
4. **限权**。票据只经内核专用环境变量传递，限定执行范围、服务、设备和有效期。禁止复用 PAT、cmcp、身份令牌或浏览器会话。入口同时核对回环来源、Host、Origin 与授权，不接受调用方指定的目标。只允许预选来源，经现有 egress、网络模式和代理策略访问。旧 SSE 的消息地址、重定向与初始地址同样受限，试点仅接受同源消息端点，不转发下游认证头。入口无票据绝不能触发上游连接。
5. **变更与撤销**。每次新建上游会话前、每次实际调用前用短读会话核对用户、执行范围、服务状态、绑定及版本。对协作覆盖复用原范围判据。普通服务编辑未必递增 endpoint_revision，试点同时比较服务 updated_at 和租约内固定的规范化地址；变化即失效，不能让旧授权随地址迁移。拒绝后续调用，关闭对应会话，已发出的副作用不能宣称回滚。票据有硬失效与运行结束回收，长对话按活跃运行续期，进程重启不恢复。
6. **收尾**。准备阶段先建立局部资源栈，成功后才移交 `PreparedRun` 或 `PreparedStep`。准备异常、未启动即取消、`_execute_prepared` 异常、`consume_run` 结束、协作 prepare_step / prepare_chat 失败、`release_prepared`、应用关闭均有明确释放点。先拒绝新调用，再取消在途操作、关连接、撤销票据、执行原文件清理。清理失败记脱敏诊断，不覆盖首次异常。不要将租约塞入 `CleanupRecord.files`，文件为空也必须回收租约。
7. **故障隔离**。监听器不可用时已知可选项明确告警、移除并重新核对最终清单。上游在 CLI 启动后失败时返回脱敏错误，区分上下游阶段，不改原始服务，不影响同轮直连项。无授权、审批拒绝或超时均不能切换路径。不能确保回环可达、凭据不落盘或续接刷新时禁用该组合。

### T11　试点放行与回退

- 联测同一轮的原生 stdio、原生 HTTP 身份、旧 SSE 桥。桥仅处理第三项。使用独立模拟上游记录调用次数，核对工具名、参数、分页、非文本结果、业务失败、协议失败与超时。以同一上游的已知成功直连为对照。
- 两个用户、同一用户两个智能体、同智能体并发两轮、不同协作节点分别隔离。轮次结束后旧票据不可再用，续接能读取新配置。Windows、macOS、Linux、容器及远程设备按实测分别登记，不能用一台机器的证据放开全部环境。
- 记录桥开关关闭、开启但全直连、开启且一项桥接三组数据。相同机器各跑至少 10 轮，记录首次工具可见时间、中位数、最慢值、峰值连接数、进程数、取消至释放耗时。全直连零桥租约、零额外上游连接，结束后零活动租约、零遗留子进程。错误映射、越权、重复调用、泄密、残留任一失败都不放行。
- 回退演练在隔离实例关闭开关并重启，再运行相同对话。旧 SSE 回到第一批的明确提示，直连项可调用，数据库未出现任何桥地址或临时授权。第一批若需回退，恢复成套前后端版本并刷新移动缓存，无迁移或删库操作。

### T12　扩展条件，先不开发

| 后续需求 | 最小改动 | 不应牵动 |
| --- | --- | --- |
| 新 CLI 或同 CLI 新版本 | 在适配器声明能力、实现配置隔离、登记版本证据并跑公共契约 | API、页面与框架内核名单 |
| 新上游传输 | 增加传输契约、校验和客户端，明确桥可转换的组合后复用现有路径 | 每个内核重复实现相同上游协议 |
| HTTP 转本地 stdio | 先验证 cwd、最小环境、子进程树、取消、跨平台打包和桌面端启动 | 已有原生 stdio 路径 |
| 身份代理、OAuth、资源、提示词 | 分别评审撤销、权限和端到端能力，再扩展测试矩阵 | 不把现有 tools 通过视为其他能力通过 |
| 常驻独立网关或跨轮池化 | 先有连接开销、故障率和并发数据，明确隔离键与失效规则 | 服务、绑定、身份三张业务模型不加入厂商专用字段 |

## 4. 交付检查表

| 编号 | 必须可复现的断言 |
| --- | --- |
| A1 | 同一 SSE 服务分别预览 DSH、Pi、Codex、CC，前 3 项首批 blocked，CC 可直连。相同 URL 改成 HTTP 重新计算，旧响应不能覆盖新结果 |
| A2 | 有效直连 + 可选不兼容项，仅前者进入配置。换成必需失败项，整批无 MCP 取密、无进程、无残留。全部被跳过仍覆盖旧文件 |
| A3 | 两种 PUT、反向分配、身份独占、停用、软删除、换钥、过期版本、跨用户、同名和换核事务回滚全覆盖。预览不产生写入和外部 I/O |
| A4 | 任务卡关闭、仅 HTTP 假内核、Basic Memory 私有和共享回落、Memora 节点排除、辅助运行、冻结路由与重新生成各有独立断言 |
| A5 | 双端从目录分配、智能体页改分配、切内核、节点继承与清空各跑一遍。模拟预览失败和请求乱序。移动端验证 /m/ 深链、离线外壳和更新 |
| B1 | 关闭开关与纯直连不启动桥。开启后不合格组合仍关闭。桥票据和身份变量互不影响，配置、日志、事件、接口、轨迹均不含测试秘密 |
| B2 | 上游断开、跨来源消息地址、无效会话、取消、重复初始化、启动中止与进程关闭全部释放；同轮其他服务和其他用户不受影响。工具仅调用一次 |
| B3 | 真实 CLI 使用平台生成的配置完成发现、调用、续接、取消。模拟结果与真机分列。恢复开关后无需重新分配 |

从仓库根目录执行，新增测试文件由后续全量命令自动收集。前端变更先构建，再启动或重启隔离应用并收集依赖 dist 的测试，不要边构建边运行测试。

```bash
(cd frontend && npm run build)
bash scripts/test.sh -k 'mcp or memory or architecture or mobile_web or deepseek_harness or pi_adapter'
bash scripts/test.sh
(cd frontend && npm run typecheck)
curl -fsS http://127.0.0.1:8010/api/health
```

健康检查使用实际启动的隔离端口。若脚本输出跳过类型检查，不能记为通过。测试使用 `backend/conftest.py` 提供的临时数据目录。单独启动的联调实例也要显式设置临时数据目录、数据库和工作目录。核对工作区改动，确认不包含 CLI 配置、临时密钥或真实对话。

## 5. 复审增量实现记录

本轮的提交边界、后台生命周期、会话失效与召唤隔离统一由运行层承担，不新增数据表或依赖：

| 问题 | 实现位置 | 约定 |
| --- | --- | --- |
| R7e 提交窗口 | `runtime/service.py` 的 `TurnCommit` / `_commit_turn` / `PrepareResources` / `_settle_prepare_resources` | 提交前保存不可变消息 ID 与 run_id；取消时等待提交子任务结束或回滚再传播取消；本地与远端共用提交与异常恢复；独立条件终态更新只命中本轮仍 streaming 的行，提交失败不补造，重生成失败保留旧回复 |
| R7f 后台首次读取 | `runtime/service.py` 的 `_execute_prepared` / `_settle_background` / `_settle_prepared` / `_ensure_settlement` | `start_run` 交接后由后台任务负责全量收尾；首次读取对话 / 消息失败或取消、异常、后台任务取消都复用幂等收尾（记录网关解绑、受管文件 / 桥接租约、任务卡上下文与凭据目录、轨迹、运行登记、事件订阅），清理步骤互不阻塞，终态事件不重复 |
| R4d 会话失效 | `runtime/isolation.py`、`runtime/skills.py`、`runtime/mcp.py`、`runtime/service.py`、`agents/base.py` | `AgentContext.persisted_session_id` 记录准备前的持久化主场会话；`note_fresh_home` 据它而非本轮 `ctx.session_id` 判断物理失效，并在隔离目录首次创建（可能失败 / 取消）前写入作用域持久失效标记；独立短事务按旧值条件清空，取消等待完成、失败保留标记下轮重试；主事务提交前才标脏会话字段，避免提前 autoflush 抢锁；召唤不发散 |
| R4e 召唤与重置 | `schemas.py`、`runtime/service.py` | `reset_session` 只在主场生效；召唤轮忽略该字段、不修改 / 清空主场会话、跳过自动压缩；保留既有 API 兼容性，不新增前端字段 |
| R7g 回复保存 | `runtime/service.py` 的 `_execute_prepared`、`_publish_terminal` | 正文和工具事件实时转发，终态按实际落库结果发布一次。重生成回滚保留旧回复，解除占用后可以再次发送 |
| R7h 提交确认异常 | `_commit_turn`、`_mark_turn_terminal` | 等原事务结束，按消息 ID 与运行 ID 条件补写。未命中时核对数据库，已经保存的成功回复仍向客户端报告成功 |
| R7i 首次调度前取消 | `_on_background_task_done`、`ActiveRun.settlement_task` | 回调接管尚未进入后台协程的运行，共享收尾任务由运行登记持有 |
| R4f 跨内核召唤 | `apply_context_policy`、`PreparedRun.owns_conversation_state` | 召唤不继承主场内核探测到的窗口，保留手动配置。主场会话 ID、原生窗口和压缩时间由主场写回 |

正式回归见 `backend/tests/test_mcp_transaction.py` 和 `backend/tests/test_mcp_settlement.py`。
从仓库根目录独立运行 `backend/.venv/bin/python docs/计划任务/mcp-recheck/settlement.py`，
核对回滚、重生成、取消、提交确认故障、召唤和正常对照共 9 项。历史复审报告保留修复前观测值。

**交接报告模板**

```text
完成任务与对应文件
自动化命令及通过、失败、跳过、未执行数量
真机证据（设备 / 系统 / CLI 版本 / 模式 / 认证 / 传输 / 观察到的最后阶段）
首批 A1–A5 或第二批 B1–B3 的复现结果
旧数据、失败回滚、清理和回退结果
尚未开放的组合、原因及下一项任务
```
