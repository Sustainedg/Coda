# 架构说明

## 1. 分层的目标

这个系统要长期承接「越来越多智能体」。因此把**易变**的部分（各种智能体的调用方式与输出格式）
压缩到一个极薄的插件层，把**稳定**的部分（流式传输、会话记忆、持久化、UI 表单、取消与超时）
全部沉淀到框架里。

```
             ┌────────────────────────── 稳定层（很少改） ──────────────────────────┐
 HTTP/SSE ──→ api/ ──→ runtime/service.py ──→ runtime/runner.py ──→ 规范化事件 ──→ 前端
                            │                       │
                            │                       └──→ agents/builtin/*   ← 易变层（唯一扩展点）
                            └──→ SQLModel / SQLite
             └──────────────────────────────────────────────────────────────────────┘
```

## 2. 一次运行的完整时序

```
前端  POST /api/conversations/{id}/messages  {content, attachments}
 │
 ├─ api/conversations.send_message()
 │    └─ service.prepare_run()
 │         ├─ 载入 Conversation → AgentProfile → AgentDefinition（+ Gateway 提供密钥/地址）
 │         ├─ 智能体技能：agent_skills → skills 表 → 物化到 agent-homes/<对话>/<内核配置目录>
 │         ├─ 智能体 MCP：agent_mcp_servers → mcp_servers 表 → 解密后按内核形状写进同一个隔离目录
 │         ├─ capability 决策：
 │         │    支持 session  → 只发本轮 prompt，靠智能体自己的记忆续接；
 │         │                   断档那轮（换智能体/目录、重置记忆）用最近几轮最终回复兜底，不失忆
 │         │    不支持 session → 回放数据库里的最近 N 轮（transcript）
 │         │    无原生人格   → 把 system prompt 折进 prompt
 │         ├─ @ 召唤（可选）：消息带 summon_profile_id 时，这一轮换被召唤的智能体作答
 │         │    —— 共享对话历史（最终回复前置上下文），但不续接主场会话、不共用隔离目录，
 │         │       技能 / MCP 按召唤者自己的分配物化到一次性 summon- 目录；归属与记忆不动
 │         ├─ 附件（可选）：先 POST /{id}/attachments 存进工作目录，这里把相对路径并进 prompt
 │         ├─ 落库 user message + 占位 assistant message(status=streaming)
 │         ├─ 自动为首轮对话生成标题
 │         └─ registry.register() 生成 run_id（供取消/追踪）
 │
 ├─ 返回 StreamingResponse(text/event-stream)
 │    └─ 后台任务 service._execute_prepared()（与 HTTP 连接解耦）
 │         └─ service.consume_run()
 │              └─ runner.stream_run()
 │              ├─ Runtime.CLI → create_subprocess_exec(argv, env, cwd, stdin)
 │              │     ├─ 逐行读取 stdout（自建行缓冲，不受 asyncio 64 KiB 上限约束）
 │              │     │     → definition.parse_line() → 规范化事件
 │              │     ├─ 物化 Invocation.files（如 gemini 的系统提示词文件）
 │              │     ├─ 每秒检查取消信号 / 全局超时
 │              │     └─ stderr 汇总，非 0 退出时作为 error 事件上报
 │              └─ Runtime.API → definition.stream(ctx)
 │                    └─ 流式 chat/completions + 工具循环（工具在工作目录内执行）
 │
 └─ 每个事件：既 publish 给当前订阅者，也在 consume_run 里被累积
      （文本、推理、工具调用/结果、usage / usage.raw、session_id）
    finally 块无论成功/失败/取消都会写回 assistant message 并 commit
```

**运行占用与替换**：所有入口在准备阶段由 `_prepare_turn` 同步预占对话，已占用返回冲突。
准备完成后由活动运行接管，直至结束。重生成复用原用户消息，从历史上下文排除待替换回复，
并在同一事务提交新回复与删除旧回复。失败和取消保留旧回复。远程重生成暂不支持。
运行表和共享账号占用表作用域为单进程，部署多工作进程前必须引入跨进程协调及流式转发。

**运行生命周期与事务边界**（R7c 至 R7i）

- **准备阶段**由 `_prepare_turn` 预占对话并持有 `PrepareResources`。本地和远端准备都在
  提交前通过 `TurnCommit` 固定助手消息 ID 与 run_id。`_commit_turn` 在收到取消时等待
  提交任务结束再传播取消。若提交确认失败，先释放原事务，再用独立事务只更新本轮仍为
  `streaming` 的行。取消写 `interrupted`，异常写 `error`，真正回滚的消息不会被补造。
- **启动交接**由 `start_run` 创建后台任务并注册完成回调。任务首次调度前被取消时，回调
  接管收尾。启动中止、首次读取失败及执行异常共用 `_settle_prepared`。同一运行的调用者
  共享 `ActiveRun.settlement_task`，依次处理记录网关、受管文件、租约、消息、任务卡、
  轨迹与订阅。正常用户停止仍通过 `cancel_event` 传递给执行层。
- **回复终态**由 `_execute_prepared` 暂存内核的 `run.finished`，正文和工具事件照常实时转发。
  回复与重生成替换在同一事务提交后，`_publish_terminal` 只发布一次与持久化结果匹配的终态。
  若回复回滚，收尾使用运行登记中的稳定标识补写，避免访问已过期的 ORM 对象。若异常补写
  未命中，按两个标识核对已保存的回复，避免把提交确认丢失或后续取消误报为回复失败。
- **会话决策**由 `SessionPlan` 明确区分准备前持久化的会话 ID、本轮是否主动要求新会话
  （重生成 / `reset_session`）、隔离目录新建导致的物理失效与是否允许写回主场会话。
  `@ 召唤` 忽略 `reset_session`，跳过主场自动压缩，保留用户设置的上限与阈值，不借用主场
  内核上报的窗口。只有拥有会话的运行能写回会话 ID、内核窗口和原生压缩时间。召唤轮自己的
  消息快照、计量与事件仍然保留。新隔离目录创建时按准备前的持久化 ID 记录失效，
  并由 `note_fresh_home` 在作用域目录写入持久标记 `.coda-session-invalidated.json`：独立短事务
  按「仍等于旧值」条件清除 `conversation.session_id`，取消时等该写事务结束再传播取消，
  失败则保留标记供下次准备重试；主事务只在提交前 `flag_modified` 写空，避免提前 autoflush
  占用 SQLite 写锁。已有有效隔离目录下的失败回滚保留原会话，正常新会话建立后只续接新 ID。

**执行与连接解耦**：`send_message` 在 `prepare_run` 之后用 `service.start_run()` 把这一轮丢进
后台任务（`ActiveRun` 持有单份事件缓冲与更新通知，订阅者各自按游标读取），HTTP 的 SSE 只负责订阅。客户端刷新 /
关页面只会让订阅者离开，**不会** kill 子进程或中断这一轮；重新打开对话时，详情里的
`active_run` 会让前端改为订阅 `GET /api/conversations/{id}/stream`，先重放缓冲、再收实时增量
（另一台设备同样如此）。快照里的 `agent_name` / `agent_profile_id` / `agent_avatar` 描述的是
**本轮作答者**：@ 召唤轮是被召唤的智能体，不是对话归属的那一个 —— 重连时实时卡片据此显示
正确的名字与头像。真正取消只走 `POST /api/conversations/{id}/cancel`。

CLI 的 stdout 由 `runner._StreamLines` 拆行：`asyncio.StreamReader.readline()` 在单行超过 64 KiB
缓冲上限时会抛 `ValueError`（「Separator is found, but chunk is longer than limit」），而内核常常把整段代码
或工具结果塞进一行 JSONL，所以框架层不能把行长当成已知量。超过 64 MiB 的单行只丢该行并补一条
`log(warn)`，不会把整轮运行判成 error（铁律 10 / 11）。

**协作域**（`app/collab/`，见 `docs/计划任务/collaboration-design.md`）是第二个编排器：它**不重写执行链路**，
每一步仍然调用 `runtime.runner.stream_run()`，因此取消、超时、脱敏都复用同一套实现。
单步限时不走全局默认：团队预算的 `budget.step_timeout_seconds`（默认 36000 秒，`0 = 不限`）经
`execution.prepare_step()` / `prepare_chat()` 落成 `handle.timeout_seconds`，其中 0 转成 -1
（runner 的「负数 = 不限」），再交给 `stream_run()`；全局 `run_timeout_seconds` 只服务对话域，
且**默认为空 = 不限时**——普通对话不该被平台级硬时限掐断，需要护栏的部署自行配置。
区别只在编排与记忆：

```
collab.engine.consume_turn()  ── 取就绪工单跑一步（max_parallel>1 时同父兄弟工单同波并行）
      └─ collab.execution.prepare_step()   # 全域唯一接触 runtime/agents 的边界
           ├─ ctx.history = []、ctx.session_id = None   ← 每一步都是全新会话，不共享记忆
           └─ ctx.prompt = prompt.build_step_prompt(...) # 只含工单字段与 gist 摘要
      └─ runner.stream_run(ctx) → AgentEvent → 累积 → 解析 work_order → 更新工单 → 交给下一个岗位
      └─ 根工单收尾 → 交回入口智能体做一次收尾汇报（附全流程工单汇总）→ 结论回到用户那条主会话
      └─ 入口智能体聊天（并行）→ prepare_chat() → 只读工单快照 + 最近聊天（+ 附件路径）→ 独立 chat_bus 推给用户
```

协作域使用自有的信封协议 `collab.*`（`app/collab/protocol.py`），与下面的智能体事件协议**分属两层**，
互不干扰；因此新增协作事件**不需要**改 `agents/events.py` / `consume_run` / `applyAgentEvent`。

## 3. 规范化事件协议

| 事件 | 载荷 | 用途 |
| --- | --- | --- |
| `run.started` | `payload.run_id` | 建立运行标识 |
| `message.delta` | `text` | 正文增量 |
| `thinking.delta` | `text` | 推理增量（如 `reasoning_content`、Claude thinking） |
| `tool.call` | `name`, `call_id`, `payload.input` | 工具调用 |
| `tool.result` | `call_id`, `payload.output`, `payload.is_error` | 工具结果 |
| `usage` | 任意数值 | 整轮累计的 token / 费用 / 耗时（计费口径） |
| `usage.raw` | 原始 usage 对象（可含嵌套 / 字符串） | 内核的原始小票；运行层按协议归一化后入账，并与 `usage` 分开（不污染数值契约） |
| `context.usage` | `payload.tokens` | **单次请求**的输入 token（上下文窗口占用，落 `messages.context_tokens`） |
| `context.window` | `payload.tokens` | 内核上报的**真实上下文窗口大小**（落 `conversations.context_kernel_window_tokens`；平台上限设为「自动」时跟随它） |
| `context.compacted` | `payload.trigger/pre_tokens/post_tokens/messages_summarized…` | 内核侧**原生压缩**通知（如 Claude Code auto-compact）；运行层发日志提醒并使压缩前的快照失效 |
| `session` | `payload.session_id` | 智能体侧会话 id，落库以支持多轮 |
| `log` | `text`, `payload.level` | 命令回显、诊断信息 |
| `error` | `text` | 可展示的错误 |
| `run.finished` | `payload.status` ∈ ok/error/cancelled | 终态 |

前端 `applyAgentEvent()`（`lib/agentStream.ts`）与后端 `consume_run()` 都只依赖这张表。

> 框架自有三个**传输层**事件，不进入适配器事件协议：`turn.started`（启动一轮前同步发出）、
> `task_card`（任务进度卡落库后推送 `payload.card` 快照，MCP 通道一轮可多次）、
> `stream.closed`（SSE 收尾）。**适配器不允许产出这三个。**

> 协作运行另有一层 `collab.*` 信封（`collab.run.started` / `collab.step.started` / `collab.step.event`
> / `collab.step.finished` / `collab.ticket.created` / `collab.ticket.updated` / `collab.run.status`
> / `collab.notice` / `collab.chat.started` / `collab.chat.event` / `collab.chat.finished`），
> 它包住原始 `AgentEvent` 后发给协作页；**不是**对这张表的扩展。
>
> 「内核管理」页（设置 → 内核管理）的安装 / 更新 / 卸载也走自有信封（`provision.started` / `provision.output` /
> `provision.qr` / `provision.link` / `provision.code` / `provision.input` / `provision.finished`），
> 由 `runtime/provisioning.py` 产出，同样**不属于**这张事件表。

## 4. 适配器的契约

```python
class AgentDefinition(ABC):
    id / name / vendor / runtime / capabilities / config_fields   # 元数据（驱动 UI）
    api_key_env / base_url_env / default_gateway / default_model  # BYO gateway 约定
    protocol / default_auth_style / default_models                 # 官方链路与自定义网关的匹配依据
    executable                                                    # 安装探测

    def availability() -> Availability          # 依赖 shutil.which + --version
    def coerce_options(raw) -> dict             # 按 config_fields 校验/补默认值
    def effective_env(ctx) -> dict              # 凭据 → 框架约定的环境变量
    def system_defaults() -> dict               # 读取本机真实配置（网关/模型/凭据）
    def resolve_gateway/resolve_model(value)    # 「未自定义」时回落到本机真实配置

    def build_invocation(ctx) -> Invocation      # CLI：argv/env/cwd/stdin/files
    def parse_line(line, run) -> Iterable[Event] # CLI：逐行解析（run.state 存放解析状态）
    async def stream(ctx) -> AsyncIterator[Event]# API：进程内直接产事件

    def skill_roots() -> list[SkillRoot]         # 技能：本内核的技能根（路径 + 来源 + 是否可安装）
    def discover_skills() -> list[SkillSpec]     # 技能：扫描上面这些根（默认由框架 scan_skill_roots 完成）
    def skill_mount(ctx) -> SkillMount | None    # 技能：把分配到的技能物化到哪里
    def skill_prompt(ctx, *, skills_root) -> str | None  # 进程内内核：把技能索引渲染成提示词

    def discover_mcp_servers() -> list[McpServerSpec]  # MCP：只读扫描本机已有的 MCP 配置
    def mcp_mount(ctx) -> McpMount | None              # MCP：把分配到的服务器写到哪里

    logo / logo_style                             # 官方 Logo；mask=单色 SVG 遮罩染色，image=真彩色位图原色显示
    provisioner                                   # 运行时：如何安装 / 更新 / 卸载本内核
```

`capabilities` 决定了平台在框架层面**如何**照顾这个智能体：

- `sessions=True` → 平台把 `session_id` 存到对话上，下一轮只发增量；没有可续接会话的那一轮
  （新对话、刚换智能体 / 工作目录、手动重置记忆、隔离目录重建），平台把库里最近几轮的
  **最终回复**（`_clip_history` 的产物，不含工具调用与推理过程）作为前置上下文拼进 prompt，
  一旦本轮建立新的内核会话，下一轮自动恢复原生续接 —— 换智能体不再失忆。
- `native_system_prompt=False` → 平台把人格折进 prompt（或按适配器自己的方式注入）。
- `working_directory=True` → 为每个对话分配独立工作目录作为 cwd。
- `permission_modes / tools` → 供前端展示能力徽标，并按需渲染对应配置项。
- `mcp=True` → 该内核支持 MCP：适配器**必须**实现 `discover_mcp_servers()` 与 `mcp_mount()`
  （有架构守卫测试）；框架据 `mcp_mount` 把智能体分配到的 MCP 服务器写进隔离目录。
- `skills=True` → 该内核支持技能：适配器**必须**实现 `skill_mount()`（有架构守卫测试）。
  能力判定只看这个声明，不从 `skill_roots()` 推断；进程内内核可以没有原生技能根，
  通过 `skill_prompt()` + `read_skill` 工具加载分配到的技能。

`resume_supported(ctx)` 是可选钩子：Codex 老版本没有 `exec resume`，适配器可以在
选项里让用户切换成「回放 transcript」，框架会据此走另一条分支。

`system_defaults()` 是可选钩子：需要对齐 CLI 自身系统级配置的适配器可以覆盖它，
从本机读取真实默认值（Claude Code 读 `~/.claude/settings*.json` 的 `env` 与 `model`，
进程环境变量优先）。框架在新建智能体、展示配置与构建运行上下文时，会把「仍等于内置
默认值」的网关/模型视为未自定义，回落到这份真实配置；用户显式填写过的值则保持不变。

### 4.1 运行时管理（安装 / 更新 / 卸载）

「运行时」= 某个 CLI 适配器依赖的**本机可执行文件**（界面上这一栏叫「内核管理」——
「运行时」是代码里的说法，`runtime/` / `provisioner` / `/api/runtimes` 这些标识符都没改）。
「设置 → 内核管理」的列表卡片只留
**官方 Logo + 内核名 + 所属公司 + 当前版本 + 状态**，**点卡片进独立详情页**
（`pages/KernelDetailPage.tsx`，路由 `/settings/kernels/:runtimeId`）。详情按
**概览 → 网络 → 账号 → 维护 → 任务日志**分段：安装 / 更新 / 卸载、检查更新、安装日志与
多账号切换都在这一页；后续账号池与自动轮询策略也落在「账号」这一段（可深链、刷新可恢复，
弹层装不下这些内容）：

- **Logo 由适配器声明**（`AgentDefinition.logo` 指向 `/icons/kernels/*`）。默认
  `logo_style="mask"`：前端用 `components/KernelLogo.tsx` 把单色 SVG 当遮罩染成当前文字色，
  深浅两套外观共用一份图形；`logo_style="image"` 时按原色渲染真彩色位图（PNG/WebP，透明底），
  品牌图标不再被染成剪影。前端**不**按 `type_id` 写映射（铁律 1）。
- **图标是内嵌的**（图标秒显）：`scripts/gen_kernel_logos.py` 把 `public/icons/kernels/*`
  的图形在构建期内嵌进 `frontend/src/lib/kernelLogos.ts`，界面通过
  `lib/kernelIcons.ts` 取地址 —— 运行期**不从外部路径读图形**，也没有图标的网络请求。
  原因：图标原本由后端的 SPA 兜底路由返回（带 `Cache-Control: no-cache`），每次进页面
  都要重新校验一遍；更要命的是管理员的「检查更新」（`npm view`）会把浏览器每域名的
  连接数占满，图标请求排在后面，实测要等 1.6～2.5 秒才画出来。内嵌后零请求、零排队。
  图形本身仍是手工 / 厂商产物（不归生成脚本管）；改了图形要重跑一次该脚本，
  `tests/test_frontend_assets.py` 会核对清单与文件一致。
  计时：页内埋点在 `window.__kernelLogoPerf`（`lib/kernelIcons.ts`），
  复测用 `node scripts/measure_kernel_icons.mjs <地址> 10`（要本机有 chromium）；
  完整的验证记录见 `docs/说明/kernel-icon-perf.md`。
- **账号型内核可以登录**：适配器声明 `RuntimeProvisioner.login_argv` 与
  `AgentDefinition.auth_status()`，内核详情页据此显示「已登录 / 未登录」和「登录」按钮。
  登录命令按通用约定输出 `QR_IMAGE=<图片路径>`，框架读出图片（校验 PNG/JPEG/WebP 与大小）
  后以 `provision.qr` 事件推给前端；登录结束后重新调一次 `auth_status()` 收尾。
  需要把浏览器里的授权码贴回来的 OAuth 内核（如 Antigravity CLI）再输出一行
  `INPUT_PROMPT=<提示文本>`：框架据此产出 `provision.input` 事件并保持登录子进程的 stdin
  打开，界面弹出的输入框经 `POST /runtimes/{id}/login/input` 把文本写回子进程。
  设备码 / 配对码型登录（如 Codex）的助手输出两行协议 `AUTH_LINK=<url>` 与
  `DEVICE_CODE=<配对码>`：框架校验后分别产出 `provision.link` / `provision.code` 事件，
  界面用共享的 `components/LoginDeviceCode.tsx` 显示可点击的授权页面与配对码（可复制）。
  这两条协议行只在 `login` 动作里识别、不进任务日志；链接 / 配对码只留在内存任务队列，
  管理员重连时重放、任务收尾即清除（任务列表快照不含它们）。
  只能交互式登录、没有可代跑子命令、也没有可编程登录入口的内核**不要声明
  `login_argv`**：只要适配器实现了 `auth_status()`，`GET /api/runtimes` 就会带
  `auth_supported=true`（前端展示登录状态）；但 `provisioning.commands.login` 为空时界面
  不会显示一个点了必然失败的「登录」按钮。如果内核提供了本地 HTTP 登录 API / OAuth 设备码
  之类可编程入口，适配器可以写一个登录助手脚本（仍按 `QR_IMAGE=` 协议输出二维码，
  例如 CodeBuddy 的 `codebuddy_login.py`），框架不因此认识具体内核。
- **多账号**：适配器在 `auth_status()` 返回 `accounts`（`RuntimeAccount` 列表），并覆盖
  `activate_account()` / `remove_account()`，框架就提供 `POST /runtimes/{id}/accounts/{账号}/activate`
  与 `DELETE /runtimes/{id}/accounts/{账号}`；内核详情页据此渲染「切换 / 删除」。
  槽位怎么存（文件快照 / 独立 HOME / 内核自己的多账号）是适配器的知识，框架只做接口
  （例如 CodeBuddy 的快照槽位、Codex 的 `platform-accounts/` 槽位）。
  智能体可以按 `AgentProfile.account_id` 指定用哪个槽位：只在「官方默认」链路生效（自定义网关
  自带地址与密钥，不看内核登录态）。对话、协作及重生成由 `runtime/accounts.py` 在执行期保护共享登录态。
  同一槽位可并行，冲突或切换失败会明确终止本轮，手动切换冲突返回 409。自动起标题走网关直连、不启动内核，因此也**不切号**（后台任务不该动
  整台机器的登录态）。这是机器级设置，只有管理员能指定（普通成员编辑时原样带回不算修改）。
- **只有确认有更新才给「更新」按钮**：远端最新版本是**缓存 + 后台补测**的
  （`runtime_status` 表的 `latest_version` / `latest_checked_at`，有效期 12 小时）：
  列表接口（`GET /api/runtimes`）只读缓存随行返回（`latest` 字段），缺行 / 过期的
  由 `availability.scheduler` 串行补测 —— 请求路径**绝不**跑 `npm view`（实测每次进页面
  对每个内核各起一次 npm 进程会把打开速度拖到十几秒）。查到远端确实更高才显示
  「更新到 <版本>」；没查过、已是最新、上次查询失败都按「已是最新」兜底显示。
  详情页的「检查更新」按钮是唯一强刷入口：真实跑一次查询命令并把结果回写缓存。
  没有声明 `latest_argv` 的内核无法判断版本，仍保留普通「更新」入口，
  否则等于没有升级手段。
- **内核级网络设置**（`kernel_network_settings`）：内核详情页的「网络」段可以按内核选择
  `inherit`（跟随全局代理）/ `proxy`（使用代理，可覆盖地址）/ `direct`（直连，清除代理变量）。
  设置同时作用于该内核的安装 / 更新 / 查询版本命令（`runtime/provisioning._provision_env`）
  与智能体运行出口（CLI 子进程由 `runtime/runner.py` 注入，进程内 API 内核由适配器建客户端时读取
  `AgentContext.network_mode/network_proxy`）。语义：`inherit` = 安装命令沿用全局代理、运行不额外
  干预；`proxy` = 两者都用给定代理（留空回落全局）；`direct` = 两者都清除代理变量。
  出口过滤 `CODA_EGRESS_MODE` 始终优先：`block` / `allowlist` 模式下 `direct` 不会去掉 blackhole 代理。
- **用户可添加 OpenAI 兼容内核**（直连 OpenAI 兼容网关）：`POST /api/runtimes/custom`
  同时创建一行 `CustomKernel` 与随行的自定义 `Gateway`（地址 / 密钥 / 模型白名单都在网关表，
  密钥仍只经 `app.security`）。启动时 `runtime/custom_kernels.load_all()` 把它们构造成
  `OpenAICompatibleHarness` 实例并登记进注册表，之后 `all_agents()` / `get_agent()` 与内置
  内核完全同构；新建智能体没选网关时自动绑定内核的 `preferred_gateway_id`。
  「添加内核」当前只开放这一种类型，内置内核仍只能通过新增适配器模块接入（铁律 1）。
- **两端功能对齐**：添加内核的表单（`components/AddKernelForm.tsx`）与内核级网络设置面板
  （`components/KernelNetworkPanel.tsx`）都是**一处实现、两端共用**——桌面端套 `Modal` /
  详情页，移动端套 `MobileSheet`；移动端内核页同样有「添加内核 / 删除自建内核 / 网络」入口。

和技能一样，**「用哪个包管理器、包名叫什么、装到哪儿」是适配器的知识**：适配器声明
`provisioner = RuntimeProvisioner(manager=…, package=…, install_argv=…, update_argv=…,
uninstall_argv=…, latest_argv=…, prepare_argv=…, login_argv=…)`，框架（`runtime/provisioning.py`）只负责按声明执行：

```
适配器声明命令 ──▶ runtime/provisioning.stream_provision() ──▶ 受控子进程
                                                              ├─ 动作前先跑 prepare_argv（清扫残留，失败只告警）
                                                              ├─ 逐行流式回显（SSE provision.output）
                                                              ├─ 总超时（settings.provision_timeout_seconds）
                                                              ├─ 命令脱敏（runner._redact）
                                                              └─ 客户端断开即 kill（同一次运行的取消语义）
```

- **动作前先清扫（`prepare_argv`）**：上一次动作被中途打断（超时、服务重启）可能在本机
  留下让包管理器再也无法覆写安装目录的残留 —— 典型是 npm 的中转目录（卸载 / 覆盖安装前
  先把旧目录 rename 成 `.<包名>-<安装路径哈希>` 再删掉），而中转名只由绝对路径决定，
  于是之后**每一次**安装 / 更新 / 卸载都会永久撞上 `ENOTEMPTY`。适配器声明这条清扫命令
  （内置的 npm 内核用 `builtin/util.py:npm_prepare_argv()` 生成），框架在同一次动作的
  最前面跑一遍并回显它的输出；清扫与动作共用同一个总时限，清扫自己失败只回一行告警、
  **不**中断动作 —— 成败始终只由动作自己的退出码决定。

- **安装 / 更新还要自己处理「本机既有的同名可执行文件」**：`<npm 前缀>/bin/<命令>` 可能
  已经被别的安装占着（系统里另一个 node 装的同一内核、用户手写的垫片），而 npm 只肯覆盖
  **指向自己安装目录**的链接，否则整个动作直接失败在 `EEXIST`（连包都不装）。所以 npm 内核的
  `install_argv` / `update_argv` 由 `builtin/util.py:npm_install_argv()` 生成：先判断那个占位
  是不是自己的（解析后落在 npm 全局目录里就不动它），不是就挪到一个隐藏备份名
  （`.<命令>.coda-bak`）让出位置，npm 失败再把备份放回原位 —— 不留「命令没了、包也没装上」
  的半截状态。包装命令顺带负责调用 npm，所以它天然只挂在安装 / 更新上；卸载不建链接，
  `uninstall_argv` 保持原样，确认框里显示的就是它。

**安装状态与版本是缓存出来的，不是每次打开页面现探的**：探测要起一次 `内核 --version`
子进程（gemini 这类 Node CLI 冷启动接近 2 秒），而后端是单进程单事件循环 —— 同步探测会
把**整站所有接口**一起冻住（实测开网页时并发的读数请求被拖到 20 秒）。因此
`runtime/availability.py` 采用与技能编目同构的「编目 + 定时刷新」：

```
读接口 ──▶ runtime/availability.statuses() ──▶ runtime_status 表（只读，缺行时只查 PATH）
                     │ 未命中 / 过期 → 登记进待测集合（不等待、不建任务）
                     ▼
runtime/availability.scheduler()（lifespan 启动，随服务关闭取消）
        ├─ 启动补齐：缺行 / 过期才补测（重启频繁，光靠定点容易整天漏掉）
        ├─ 消费待测集合（每 WATCH_INTERVAL 秒看一次）
        └─ 每天 DAILY_CHECK_HOUR=7 点（东八区）全量重测
                     │
安装 / 更新 / 卸载收尾 ──┴─▶ refresh_definition() + 界面「重新检测」按钮
```

- 探测一律在**工作线程**里跑（`asyncio.to_thread`），即使慢也不占用事件循环；
- 界面卡片据此显示「检测于 …」；可用性只是展示元数据，一次运行并不依赖它
  （`runtime/service.prepare_run` 不读它），所以缓存过期最多是版本号晚几小时。
- `provision.*` 是安装器**自有的信封**（`provision.started / provision.output /
  provision.qr / provision.link / provision.code / provision.input / provision.finished`），与协作域的
  `collab.*` 同理，**不是**适配器事件协议，因此不参与铁律 5 的四处同步。其中 `provision.qr` /
  `provision.link` / `provision.code` 与 `provision.input` 只在「登录」动作里出现：
  `provision.qr` 是短期登录二维码，`provision.link`（`url`）/ `provision.code`（`code`）是设备码登录的
  授权页面链接与配对码（仅内存任务队列、管理员重连时重放、收尾清除，不进日志 / 快照），
  `provision.input` 是「请把授权码贴回来」的提示（不含凭据）；登录子进程的输入写回接口同样只对管理员开放。
- 未声明 `provisioner` 的适配器（进程内 API 内核、`custom-cli`）卡片副标题写明
  「进程内运行」/「自备可执行文件」，平台不代管它们的环境。卸载属于破坏性操作，接口要求显式 `confirm`。

### 4.2 凭据库（Credential）

网关密钥是**模型提供方**的密钥；智能体干活时还会用到别的密钥（GitHub token、数据库口令…），
这类叫**凭据**，与网关彻底分开。凭据是**全局一份**：

- `credentials(id, name, description, value_encrypted)`：凭据本身，在「设置 → 凭据库」里维护；
- `agent_credentials(agent_profile_id, credential_id, position)`：智能体 → 凭据的引用关系，
  与 `agent_skills` 同一套思路 —— 智能体运行时能拿到的凭据只能来自这张表。

纯逻辑在 `app/credentials.py`（叶子模块，对话域与协作域共用），读库 / 落库 / 引用关系在
`runtime/credentials.py`：

- **落库即加密**：值只经 `security.encrypt()`；接口只回 `{id, name, description, has_value, masked}`，
  明文永不出库（`reads()`）。改值时值留空 = 不换值，所以回显掩码不会被写回去。
- **名即环境变量名**：`name` 必须是合法环境变量名（`^[A-Za-z_][A-Za-z0-9_]{0,63}$`），否则 422；
  库里重名同样 422。
- **两条入口**：智能体设定页的**「环境变量」标签**里点名字输入框就是凭据库（挑一条＝建立引用；
  输入新名字 + 值＝顺手新建一条并引用），设置页的「凭据库」负责改名 / 换值 / 删除。
  仍被未删除的智能体引用时删除返回 409。
- **只以环境变量注入**：`runner` 把 `ctx.credentials` 合并进子进程环境（适配器/网关给的同名变量
  优先，网关仍是模型密钥的唯一来源）；进程内 API 内核把同一份交给它的 `run_shell`。
  模型只知道变量名 —— 框架把人名的名字清单（`notice()`）并进人格文本，**值不进提示词**。
- **值会被擦除**：运行层对每条事件过一遍 `scrub_event()`，即使子进程把值回显出来，
  也进不了 SSE、落库内容与命令行回显（`runner._redact`）。

### 4.2.1 凭据信任边界与网络出口过滤

**信任边界声明**：有 shell 访问或网络访问的智能体（Claude Code、Codex、Gemini CLI、DeepSeek Harness、
custom-cli、OpenAI 兼容内核）原则上能读到注入的凭据值。平台做了多层防护，但无法阻止一个有 shell + 网络的 AI
把信息间接传出去——这是信任边界，不是 bug。

**网络出口过滤**：

- 设置项 `CODA_EGRESS_MODE`（`off` / `block` / `allowlist`，默认 `off`）与
  `CODA_EGRESS_ALLOWED_HOSTS`（逗号分隔域名白名单）。
- `off`：不限制（默认，保持向后兼容）。
- `block`：禁止所有出站网络——子进程注入 blackhole 代理环境变量
  `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` 指向不可达端口；API 内核的 httpx 客户端用
  `EgressTransport` 包装，拒绝非白名单连接。
- `allowlist`：只允许白名单里的域名（网关地址自动加入白名单）。
- 纯逻辑在 `app/egress.py`（叶子模块），CLI 注入在 `runner.py`，API 注入在 `openai_harness.py`。

**API 内核工具结果擦除**：进程内 API 内核的工具输出（`run_shell` 等）在回填给模型的
`messages` 列表前，先用 `credentials.scrub()` 擦掉凭据值。这样模型在后续推理的上下文里也看不到
明文（之前只擦了事件流，没擦回填给模型的工具结果）。

**纵深防御建议**：对高危服务（如 GitHub、数据库），可选用「凭据代理 MCP」模式——把凭据封装在一个
MCP 服务器里，AI 只能调用暴露的工具（如 `create_pr`），永远拿不到原始密钥。这是**可选项**，不是
通用方案：要为每个服务单独封装，且无法覆盖用户自定义凭据。当前平台不内置这类 MCP，但支持用户自己建。

**已有的保护链路**（简要回顾，不重复细节）：加密落库 → 只以环境变量注入 → 事件流 `scrub_event`
擦除 → 命令回显 `_redact` 脱敏 → 接口只回掩码；网络出口与 API 工具结果擦除补上了事件流之外的
两个环节。

### 4.3 网关与密钥（Gateway）

**网关是 API 密钥的唯一来源**（`gateways` 表）：每个网关一条 `base_url` + 一份加密密钥，
由两类组成 ——

- **官方链路**（`kind="official"`）：启动播种按适配器声明的 `default_gateway` / `default_model`
  / `protocol` / `default_auth_style` / `default_models` 生成，一个内核一条，不能被删除；
- **自定义网关**（`kind="custom"`）：用户在「设置 → 自定义网关」里创建，带 `protocol`
  （openai / anthropic / gemini）与 `auth_style`（bearer / x-api-key / query / none）。

界面约定：设置页只列**自定义网关**（官方链路不在这里维护）；智能体配置里的「官方默认」
就是 `gateway_id = null` —— 等价于「平台不接管路由」，`resolve_runtime()` 回落到适配器从本机
读到的配置（`system_defaults()`）并且不注入密钥，由内核自己按环境 / 配置文件里的凭据处理。
因此智能体侧永远只有两个选项：官方默认，或一条自定义网关。

智能体（`AgentProfile`）只引用一个 `gateway_id` 并从它的 `selected_models` 白名单里选模型；
运行时由 `runtime/gateway.py:bind_gateway()` 决定这次注入什么（`resolve_runtime()` 只做转发）：
只有**自定义**网关才注入 `base_url` + 解密后的密钥 + `auth_style`，官方默认（或没选）一律
回落到 `resolve_gateway(None)`。密钥**从不下发**：接口只回掩码（`api_key_set` /
`api_key_preview`）。

模型优先级：**这条对话单独指定的模型**（`Conversation.model`，聊天页输入框上方的芯片可改）→
智能体默认模型（`AgentProfile.model`）→ 内核默认。对话级模型只影响下一轮，不清空会话记忆；
换智能体时会自动清掉（旧模型可能属于另一个网关）。可选清单由
`GET /api/conversations/{id}/models` 给出：自定义网关只返回白名单，官方默认链路返回空清单、
由界面改为手填模型名。

- **「获取模型」= 服务端探测**：`POST /api/gateways/probe` 按协议打对应端点
  （openai `/models`、anthropic `/v1/models`、gemini `/v1beta/models`），返回清单但不落库；
  `runtime/gateway_probe.py` 负责 URL 归一化与各协议的鉴权头。
- **「必须成功才能保存」是服务端不变量**：`selected_models` 至少一项 —— 探测成功勾选，
  或走「手动旁路」录入（界面在探测失败时自动展开）。
- 被**未删除**的智能体引用的网关不能删（409）；官方链路一律 409。

### 4.4 记录网关与一手账本（默认关闭）

现状的计量是「内核上报的二手数据」：CLI 拿 `base_url + api_key` **直连上游**，平台只能等
`stream-json` / `result` 事件上报 token。记录网关把自定义网关的流量改走**本机反向代理**，
由平台自己读上游 `usage` 记账：

```
CLI → http://127.0.0.1:<port>/api/internal/usage-gateway/<token>/... → 上游
                     │ tee 响应流，解析 usage
                     ▼
              usage_records（一手账本，UNIQUE(run_id, source, request_id) 去重）
```

- **开关**：`CODA_RECORDING_GATEWAY=off | auto | on`，默认 `off`；关闭即全部回退直连。
- **启用条件**（`runtime/service._recording_gateway_binding`）：适配器声明
  `Capabilities.recording_gateway`（「有注入缝」的唯一判据，`base_url_env` 不再是门槛；
  hermes 走命令行、CodeBuddy 走 `models.json`），且网关是自定义网关或官方网关 + API Key
  （`inject` 模式）。官方网关无密钥（OAuth）只在强制 `on` 且内核为 CLI 时走实验性
  passthrough（平台不注入密钥，透传内核自己的鉴权头）。无注入缝的内核（Doubao /
  Antigravity / Custom CLI）保持直连。
- **互斥不双记**：一次 run 收尾按 `gateway > native > none` 判权（`runtime/usage_ledger.py`）。
  已有 gateway 行时原生 `usage` 只做展示；没有才把本轮原生累计作为一行 `source=native` 入账；
  两边都没有就记 `unknown`，**不伪造 0**。
- **安全**：代理只监听回环、路由再校验来源；每 run 一个 256-bit 一次性 token（TTL 2h，run
  结束吊销）；`inject` 模式下上游密钥留在服务端内存，子进程 env 里只有代理 token；
  正文默认不落库。开启轨迹调试时，转发层额外写脱敏的 `transport="gateway"` 轨迹事件
  （CLI 内核真实报文；API 内核跳过以防双记），passthrough 的客户端凭据值也从错误体里擦除。
- **回退**：代理注册失败 / 不可达不自动改走直连（避免半轮混源）；本轮失败但已测用量保留。

> 记录网关只做**同协议转发**（Anthropic Messages / OpenAI Chat / Responses），不做跨协议翻译、
> 不做公网模型网关。用量页与上下文面板已切到账本：用量页按
> `usage_ledger_started_at` 分段（启用前读 `messages`、之后读 `usage_records`，两段相加），
> 并返回可选的 `by_source`；上下文面板在**运行中**优先读当前 run 最新一条账本的
> `context_tokens`（记录网关在请求终态落账；原生 / harness 的 `context.usage` 也**实时
> 入账**——每个 run 一行、运行中更新，收尾再把整轮计费补进同一行），运行结束后仍以
> `messages.context_tokens` 快照为主（账本行用于校准）。可选回填脚本见
> `scripts/backfill_usage_records.py`（默认 dry-run）。

### 4.5 外部模型 API（可选产品化）

平台也可以对外提供模型入口，让脚本 / 第三方客户端用平台签发的密钥调用：

```
外部客户端 → /api/model-gateway/v1/...（Bearer cosk_…）→ key 绑定的上游网关
                        │ 注入上游密钥（inject）、同协议直通
                        ▼
              usage_records（origin=external, api_key_id=…）
```

- **API Key**（`api_keys`）：`POST/GET/PATCH/DELETE /api/api-keys`；**只存 sha256**，明文
  `cosk_…` 只在签发时返回一次，列表只给掩码；吊销保留审计行。key 必须绑定**自定义网关**。
- **外部网关**：`/api/model-gateway/{path}`（`include_in_schema=False`）。同协议直通，复用
  记录网关的转发 / tee 逻辑（`api/_forward.py`）；`origin=external`、`api_key_id` 落账。
  `?api_key=` 只用于鉴权，转发前会从查询串里剔除，不泄露给上游。`/models` 这类非推理请求
  只转发、不记账、不占配额。
- **配额**：按 key 的日 / 月请求数与 token 数，**转发前按已用量判**，超限 429。当前请求
  的 token 要等响应终态才知道，所以是「不预扣」的保守策略。
- **成本**（`usage_pricing` + models.dev 目录）：**手工价 > 目录价 > unknown**。手工价按
  owner（个人 + 平台级）与最长前缀匹配；目录价按 provider/model（含 provider 别名、
  `provider/model` 前缀写法）匹配，不认识的中转**不继承**官方价。只对**写入之后**的新账本行
  计价（`cost_source=estimated` + `cost_pricing` 记录依据），**不重算历史**。目录在启动时读
  磁盘快照、后台从 `models.dev` 刷新（失败保留旧快照，不阻塞启动）。
  `GET/POST/DELETE /api/usage/pricing`；用量页额外返回 `cost_usd` / `cost_coverage`
  （reported / estimated / unknown 行数）。
- **审计**：`GET /api/usage/records`（分页明细）+ `GET /api/usage/records/export.csv`
  （CSV 导出，最多 5 万行）。管理员看全部，普通用户只看自己。
- **前端**：设置 → **外部 API** 面板（`components/ExternalApiPanel.tsx`）提供 Key 签发 /
  吊销（明文只显示一次 + 复制）、单价维护、最近账本审计与 CSV 导出；用量页已能显示账本
  口径与 `by_source`。该面板只在桌面端设置页出现（低频管理动作，移动端不重复实现）。

> **网络暴露提醒**：平台不主动做公网网关，但默认部署脚本 / Docker **监听 `0.0.0.0`**
> （`scripts/serve.sh` 与 `docker-compose.yml`），因此 `/api/model-gateway/...` 在服务可达的
> 网络里就能被访问——**唯一的门是 `cosk_…` 密钥**。只给本机用请设 `CODA_HOST=127.0.0.1`
> （Docker 则把端口映射写成 `127.0.0.1:8010:8010`）；真要对局域网 / 公网开放，请加反向代理
> + TLS + 来源限制，并确保 `CODA_AUTH_ENABLED=true`（否则能访问服务的人都能签 Key）。

## 5. 技能（Skill）

技能是各智能体内核的能力包（一个目录 + ``SKILL.md``）。平台把它们**统一编目**，
再通过**智能体分配**决定某个智能体能用哪些技能。技能分两类：

* **共享技能**：内核自带 / 宿主机上已有的技能，由适配器 ``skill_roots()`` 只读扫描，
  ``owner_id`` 为空，全平台可见、只读；
* **用户技能库**：导入、市场安装、挂载到其它内核的技能，**按 slug 只存一份**，落在
  ``<数据目录>/skill-libraries/<owner_id>/<slug>``，按用户隔离；被哪些内核引用登记在
  ``<owner_id>/.mounts.json``。

一份技能文件被多个内核共用（引用挂载），市场更新覆盖唯一实体后，所有挂载它的内核同时生效；
运行时再按「智能体分配」物化进各自的隔离目录。

```
内核技能根（共享） ──discover_skills()──┐
                                        ├─▶ 统一目录(skills 表) ──分配──▶ agent_skills ──▶ 运行时物化
用户技能库（按 owner） ──library scan────┘   （owner_id 隔离）   （智能体弹窗）      agent-homes/<对话>/…
  ~/.claude/skills
  ~/.claude/plugins/cache（已安装插件）
  $CODEX_HOME/skills
  <数据目录>/skill-libraries/<用户>/<技能>          # 一份实体
  <数据目录>/skill-libraries/<用户>/.mounts.json    # 被哪些内核引用
```

- **编目**：适配器用 `skill_roots()` 声明自己的技能根（路径 + 来源 + 是否可安装），框架用
  `scan_skill_roots()` 统一扫描，去重（同一个 slug 按「平台技能 > 市场技能 > 个人 > 项目 > 插件 > 系统」
  取优先级最高的一份）后写入 `skills` 表；同时扫描各用户的技能库
  （`<数据目录>/skill-libraries/<owner>/<技能>`），按 `.mounts.json` 展开成「一个内核一行」，
  `owner_id` 记归属，所有行共享同一个 `path`。重扫时以磁盘为准：技能目录**确实不存在、
  且技能根（父目录）还在**时，解除 `agent_skills` 分配并删掉编目行（技能都没了，分配是
  幽灵引用）；目录还在、只是这一轮没扫到，或连技能根都不在（数据卷没挂上）时只把
  `available` 置 False，保住分配。用户技能库实体消失时同步摘掉 `.mounts.json` 里的失效
  引用（技能库根目录本身不在时不动登记）。旧布局 `<owner>/<内核>/<技能>` 在重扫时自动迁移
  （同 slug 合并引用，内容冲突时市场份优先、另一份挪进 `.conflicts/`）。
  来源标签见 `runtime/skills.py:SOURCE_LABELS`。
- **按用户隔离**：共享技能（`owner_id` 为空）所有人可见只读；用户技能只有主人与管理员可见，
  标识带归属（`<type>:lib:<owner 或 local>:<slug>`），因此不同用户导入同名技能不会冲掉对方。
  列表 / 详情 / 分配 / 用量 / 删除全链路按这条规则过滤。
- **插件技能只认「已安装」**：`plugins/marketplaces/<市场>/` 只是市场目录的克隆（可浏览、未安装），
  真正的插件技能在 `plugins/cache/<市场>/<插件>/<版本>/`，由 `installed_plugins.json` 指向。
  插件技能只读（卸载走插件管理器），目录消失后不在列表里留失效行。
- **同名技能靠命名空间共存**：技能标识与物化目录名都取自 `slug`（技能目录名）。多个插件各带一个
  `access` 时，`SkillRoot.namespace` 会把它变成 `<插件名>-access`，原始目录名记在
  `SkillSpec.extra["original_slug"]`，展示名带上来源（`access · telegram`）。
- **分配**：`agent_skills` 是智能体能用的技能的**唯一来源**；`PUT /api/agents/{id}/skills` 整表替换。
  类型与智能体的内核不一致、或技能不在该智能体主人可见范围（别人的用户技能）时，
  界面直接禁止选择，服务端再兜底返回 422。
- **导入 / 导出 / 跨内核挂载**：技能页可以把一个技能导出成 zip（`GET /api/skills/{id}/export`，只读），
  把 zip 导入自己的技能库（`POST /api/skills/import`，内容走 base64，同名不覆盖），
  或把同一份技能挂载到自己另一个内核（`POST /api/skills/{id}/copy`，只登记引用，不复制文件）。
  共享技能第一次挂载时会收进技能库；之后所有内核共用这一份。三者都只动技能目录 / 引用登记，
  导入 / 挂载后仍需「智能体分配」才会在运行时生效。
- **物化（严格仅分配）**：适配器的 `skill_mount(ctx)` 声明「我的内核从哪里读技能」——
  例如 Claude Code 用 `CLAUDE_CONFIG_DIR` 指向一个只含「分配到的技能 + 本机 settings」的隔离
  配置目录，并关闭内核自带的 bundled 技能与内置插件；Codex 用 `CODEX_HOME`。
  框架按这份声明把技能目录复制进 `agent-homes/<对话ID>/<内核配置目录>`，并携带/打补丁
  必要的配置文件。复制**优先硬链接**（技能库与隔离目录同在数据目录下、同盘）：
  inode 共享、零拷贝；链接不可用（跨盘 / 平台或权限不支持）时自动降级普通复制，
  产物内容一致。会被框架改写的副本在改写前先断开链接（frontmatter 同步的
  `SKILL.md`），源目录始终只读；`carry` 配置文件始终普通复制（它随后会被补丁改写）。
  加了前缀的副本会同步改写 `SKILL.md` 的
  `name`（Claude Code 按目录名调用，Hermes 按 frontmatter 的 `name` 查找）。
  物化带**无变化快速路径**：每轮成功物化后在隔离目录写 `.skills-manifest.json`
  （技能集合 + 每个源文件的「大小 + mtime」签名）；下一轮先比对，集合与源内容都没变
  （且物化目录都还在）时跳过重建直接复用，多轮对话不再重抄同一批文件。取消分配、
  技能更新、清单损坏或任何比对失败都回到全量重建——「取消分配即立刻消失」的强一致
  语义不变；`carry` / `patch`（内核配置携带与补丁）不走快速路径，每轮照做。
  每次重建技能子目录，残留没删干净时不写清单（宁可下轮重建，不把脏目录标记成可复用）。
  市场更新（先删源目录再重写）不会影响已物化副本持有的旧 inode；内容偏旧由
  清单的 mtime 签名捕捉，下一轮自动重建拿到新内容。

  隔离目录放在数据目录而不是临时目录：内核的会话记录也写在自己的配置目录下，
  每次运行都换目录会导致多轮对话无法续接。

- **调用统计**：适配器的 `skill_invocation(tool_name, tool_input)` 声明「本内核的技能调用长什么样」
  （Claude Code 是内置的 `Skill` 工具，参数带技能目录名；默认不识别）。「用量」页据此从已落库的
  消息 `parts` 里数出技能**调用次数**（`GET /api/usage/overview`），不额外落库、对历史消息同样生效。

- **边界**：内核自带的少量技能（如 Claude Code 的 `doctor`）需要通过 `skillOverrides` 逐个关闭；
  内核还会读取工作目录下的 `<工作目录>/.claude/skills`，这类技能不在分配范围内，运行时会给出提示。

### 5.1 技能市场（SkillHub）

平台的「技能」页可以把**腾讯 SkillHub**（[skillhub.cn](https://skillhub.cn)）的技能**装进自己的技能库**：

```
skillhub.cn ──/api/skills 列表 / /api/v1/skills/{slug} 详情──▶ 浏览
           └─/api/v1/download?slug=…（zip）──▶ 安全解压到
                <数据目录>/skill-libraries/<owner_id>/<slug>
```

- **安装 = 写当前用户的技能库**（不是内核全局目录）：落点是平台托管的
  `skill_libraries_root/<owner>/<技能>`，天然按用户隔离；适配器只负责声明
  「本机原生技能根在哪」，不参与用户库路径。
- **一份实体、多内核引用**：安装不再指定内核，默认挂到**全部支持技能的内核**；重新安装同一个
  slug = 覆盖唯一实体，所有内核同时生效。某个内核已有同 slug 的其它技能时跳过它并在 `warnings`
  里说明（物化会撞名）。市场页卸载按**实体整体**移除：断开全部智能体分配、删除全部编目行与唯一
  目录；技能页的 `DELETE /api/skills/{id}` 仍只摘本内核引用（最后一个引用消失才删实体）。
- **装完仍需分配**：安装只是把技能放进了该用户的编目范围（`source_kind=market`），要
  智能体真正用上，还得在「智能体 → 技能」里分配——与内核自带技能同一套「严格仅分配」规则。
- **可卸载，但有护栏**：市场页卸载要求目录内有市场安装标记（``.skillhub.json``）**且**目录落在
  当前用户的技能库内；别人的技能、内核自带技能永远不会被市场卸载接口删掉。
  卸载按实体整体断开「智能体 → 技能」分配、删掉全部内核的编目记录并移除唯一目录——已卸载的技能
  不再出现在技能页/市场列表里（目录被外部删掉的旧记录也会被列表过滤掉）。
- **技能页可删自己的技能**：`DELETE /api/skills/{id}` 允许删除自己技能库里、非内核自带
  （`source_kind != system`）的技能；管理员可以删共享 / 他人的技能。删除同样断开分配、删编目记录；
  磁盘侧只允许删用户技能库（或内核技能根）之内、含 `SKILL.md` 的目录，越界路径一律拒绝。
- **解压安全**：拒绝 zip-slip（绝对路径 / `..`）、跳过符号链接、限制文件数与解压后总字节数。
- **接口**：`GET/POST /api/skillhub/*`（列表 / 内核 / 详情 / 安装 / 卸载），见 ``api/skillhub.py``。

## 6. MCP 服务器（Model Context Protocol）

MCP（Model Context Protocol）服务器是内核使用的**外部工具服务**：一个本地进程（stdio）或一个
HTTP / SSE 端点。与技能完全对称，平台把它们**统一编目**，再通过**智能体分配**决定某个智能体
能连哪些服务器；「哪个内核把 MCP 配置放在哪、长什么形状」是**适配器的知识**，框架不硬编码。

```
各内核 MCP 配置 ──discover_mcp_servers()──▶ 统一目录(mcp_servers) ──分配──▶ agent_mcp_servers ──▶ 运行时物化
  ~/.claude.json                          （只读索引 + 平台新建通用项） （智能体弹窗）      agent-homes/<对话>/…
  $CODEX_HOME/config.toml
  ~/.gemini/settings.json
```

- **三类来源**：`type_id is None`（`source_kind=manual`）是平台通用服务器，可以分配给任意内核的
  智能体。其中 `builtin_key` 非空的是**平台内置**（图片生成 / 系统管理 / 任务进度卡 / Memora），启动时按
  `app/builtin_mcp.py` 的声明为每个用户幂等播种：连接方式由平台维护，且不能删除
  （不需要时停用）；内置项**只对所属用户可见**。其中任务进度卡是 `assignable=False`
  的展示项（按轮自动挂载，不能分配 / 编辑），其余内置项可分配；管理员也不跨用户查看
  别人的副本（系统管理 MCP 的 PAT 不能串用）。系统管理的平台地址与专用令牌由平台自动填写
  （`CODA_PUBLIC_BASE_URL` 可覆盖地址），用户只需关心权限模式；生图等部署相关参数仍需用户填写。
  Memora 是唯一的 HTTP 内置项：没有随包脚本，地址由用户按自己的部署填写
  （`endpoint_editable`，首版只支持根路径的 `/mcp/agent`），填好地址前保持「待配置」
  （`available=False`）；凭据按「身份」各自录入，平台只用一次只读的项目列表请求核验它属于哪个主体。
  **独立身份（`auth_mode=identity`）**只开放 HTTP + Bearer：服务行不接受 env / headers / command /
  args 或 URL 里的秘密（返回 422）。服务、身份、凭据、绑定四层分离：`mcp_identities` 存经过核验的
  外部主体（同用户 + 同服务实例 + 同主体的唯一索引 `uq_mcp_verified_subject`）；
  `mcp_identity_credentials` 存同一身份的多枚凭据（同一身份同时只有一枚 `active`，
  条件唯一索引 `uq_mcp_active_credential`），其余为待用或已退役；`agent_mcp_servers.identity_id`
  让绑定指向身份而不直接存 Token（独占服务 `exclusive=1` 时 `uq_agent_mcp_exclusive_identity`
  保证一个身份只被一个智能体占用）。接口在 `/api/mcp-servers/{id}/identities` 下
  （列出 / 新建 / 改名停用 / 删除、凭据补录 / 激活 / 退役、显式重验）。换址走
  `change_endpoint`：需要 `expected_endpoint_revision` 与显式确认，端点版本递增后旧凭据的
  `verified_revision` 落后于端点版本（身份状态变成 `endpoint_changed` 失效），必须解绑并清理旧身份后
  在新地址重新录入。运行侧只认实际执行者已绑定的
  身份：每轮只解析一枚 `active` 凭据（不轮询、不因失败借用其它凭据），没有可用凭据时在取密前
  以配置错误阻断；能否使用该组合只看适配器的 `mcp_compatibility(transport, auth_mode)`
  （默认 `unknown`，进程内内核 `openai-harness` 及其派生的自建 OpenAI 兼容内核只对
  HTTP + Bearer + tools 声明 `supported`；四个 CLI 内核 `claude-code` / `codex` /
  `deepseek-harness` / `codebuddy-cli` 对 HTTP + 独立身份声明 `supported`，见下文
  「独立身份的磁盘零明文交付」）。身份与凭据
  值只经 `app/security.py` 加密，接口只回掩码。
  `builtin_key` 为空的则是用户在「MCP」页新建的，可编辑 / 停用 / 删除。
  `type_id` 非空（`source_kind=user`）是从某个内核自己的配置里只读扫出来的，**只能分配给同内核**
  的智能体，平台不接管它的内容（改 / 删返回 403）。
- **编目**：适配器用 `discover_mcp_servers()` 只读扫描本机配置（解析 / 渲染的共享工具在
  `agents/mcp.py`），`POST /api/mcp-servers/rescan` 把结果同步进 `mcp_servers` 表。配置里不再存在的
  服务器只标记 `available=False`，**不删行**（分配关系不断链）。
- **分配**：`agent_mcp_servers` 是智能体能挂的 MCP 的**唯一来源**；
  `PUT /api/agents/{id}/mcp-servers` 整表替换。不在同一内核的扫描项、以及同一次分配里两个重名标识
  （写进内核配置会互相覆盖）都会被拒（422）。换内核时，来自原内核配置的分配自动丢弃，平台通用的保留。
- **统一连接路由与预览（第一批）**：`runtime/mcp_routing.py` 是唯一纯决策层，
  `plan_connections` 只问适配器 `mcp_compatibility(transport, auth_mode)`，输出
  `direct / blocked / bridge`、目标传输、稳定原因码与中文原因；`route_action` 把同一决策
  应用到界面新增 / 接口写入 / 保留 / 运行（`allow / warn / reject / skip`）。
  - 能力三态：`supported` 已验证、`unsupported` 明确不支持、`unknown` 未验证；基类对未显式
    声明的新组合默认 `unknown`，各内置适配器在自身文件里明确声明（DSH / Pi / Codex 对共享与
    无鉴权的旧 SSE 明确 `unsupported`；Claude Code / CodeBuddy 支持三种传输；Qwen / Hermes /
    OpenClaw 仅配置证据的组合标未验证并保留兼容尝试；OpenAI Harness 三种工具客户端保留；
    无 MCP 入口的适配器不伪造挂载）。
  - 共享 / 无鉴权未验证组合允许按原配置兼容尝试并告警，明确不支持的可选项在运行时跳过；
    独立身份或必需项未知 / 不支持时整批拒绝，且发生在任一 MCP reader 取密之前。
  - `McpMount.mounted_names` 上报「原始 slug → 实际配置键」；物化前对照计划检查必需项遗漏、
    意外多出、重名覆盖与可选项遗漏（可选项剔除后重渲染一次，仍不一致则停止）。
  - `POST /api/mcp-servers/route-preview`（1–200 对、不可重复、`extra=forbid`）只读返回逐项
    静态判断；`AgentMcpBrief.route_preview` 复用同一投影。预览不写库、不解密、不探测、
    不改 `mcp_revision`，不替代 PUT 的乐观锁与身份独占检查。
  - 旧 PUT 两种形态保留存储兼容性：已知不可用的共享项旧客户端仍可保存，回读明确标 blocked；
    新界面按 `can_add` 禁用新增，但已绑定项始终可移除。
- **物化（严格仅分配）**：适配器的 `mcp_mount(ctx)` 声明「把分配到的服务器写到哪里」——写进隔离
  配置目录的文件（`McpMount.files`）或工作目录里的项目级配置（`McpMount.workspace_files`）：

  | 内核 | 落点 | 隔离手段 |
  | --- | --- | --- |
  | Claude Code | 隔离目录的 `mcp.json` | `--mcp-config <file> --strict-mcp-config`（本机 / 项目的其它 MCP 一律不认） |
  | Codex | 隔离 `CODEX_HOME/config.toml` 的 `[mcp_servers.*]` | 先剥掉技能物化带过来的本机配置，再追加分配到的 |
  | Antigravity CLI | 暂未支持 | `agy mcp` 的本地落盘格式尚未确认，v1 不声明 MCP mount（宁可不支持，也不写假的配置面） |
  | OpenAI 兼容内核（`openai-harness`） | 不读配置文件；隔离目录只写一份 `mcp-servers.json` 清单 | 进程内自研最小客户端（`harness_mcp.py`）直接连 `ctx.mcp_servers`：stdio / Streamable HTTP / 旧 SSE，只认本轮的分配结果 |

  技能与 MCP **共用同一个「家」**（`AgentContext.home_dir`）：同一个隔离目录里既有分配到的技能，
  也有分配到的 MCP 声明，每次运行重建，取消分配即立刻消失。（只把配置写进工作目录的内核
  没有这个家，框架不会凭空给它建一个空目录。）
- **独立身份的磁盘零明文交付（`McpMount.secret_free_files`）**：CLI 内核挂载必需的 HTTP 独立身份
  连接时，不再把令牌写进含密文件（`sensitive_files`），而是只在配置文件里写环境变量占位符，
  令牌明文由 `build_invocation` 注入子进程 `Invocation.env`：
  `agents/mcp.py:plan_required_http_env` 是纯函数，只按「`required=True` 且 `transport == "http"`」
  的服务器顺序生成确定性映射 `CODA_MCP_BEARER_<idx>`（值为**裸令牌**，不含 `Bearer ` 前缀）与
  `CODA_MCP_HEADER_<idx>_<hidx>`（非 Bearer 请求头 / 非 Bearer 形式的 Authorization，完整值），
  不受任务进度卡 / 共享服务增删影响；适配器在 `effective_env` 之后覆盖注入，
  防止用户 `options["env"]` 劫持同名变量。适配器用 `McpMount.secret_free_files=True` 声明
  「本轮落盘文件不含明文密钥」，框架因此不要求 `sensitive_files`，缺少 POSIX 权限位的 Windows
  也能开放 CLI 独立身份；**零信任兜底不降级**——仍对全部落盘文件做逐字节明文密钥扫描，
  一旦发现泄露立刻 409 阻断写入，且仍禁止 CLI 独立身份写入 `workspace_files`。
  已开放的四个内核：`claude-code` / `codebuddy-cli` 用 `Bearer ${CODA_MCP_BEARER_n}`、
  `deepseek-harness` 用 ``!!js '`Bearer ${process.env.CODA_MCP_BEARER_n}`'``、
  `codex` 用 `bearer_token_env_var = "CODA_MCP_BEARER_n"`；其余 CLI 内核保持 `unknown`。
- **进程内内核（`openai-harness` 及其派生的自建 OpenAI 兼容内核）**：每次运行在
  `definition.stream()` 里建一个 `McpPool`，
  在第一次模型请求前并行连接所有服务器并汇总工具（`mcp__<slug>__<tool>`），运行结束 / 取消时
  在 `finally` 里关闭连接、终止 stdio 子进程。单个服务器连接 / 握手失败只产出一条 `log` 告警，
  不阻断对话；工具调用超时返回 `is_error` 结果，模型可以继续。入口 / 调用超时、每服务器工具数、
  schema 与结果长度都有上限，MCP 的 `env` / `headers` 值、`Authorization` 里的
  裸 token 片段与 URL query 值都不进提示词、事件或日志（`runner._run_secrets`
  覆盖；`credentials.secret_variants` / `url_secret_values` 负责展开）。
- **网络设置**：MCP 的 stdio 走 `kernel_net_env`，HTTP / SSE 与主 API 共用
  `agents/builtin/util.py:kernel_http_client`，同样遵循内核的 `inherit` / `direct` / `proxy`
  三种网络设置；出口过滤仍在 `wrap_client` 里统一执行。
- **密钥只经 `app/security.py`**：`env` / `headers` 的值加密落库（键明文、值密文），接口只回键名与
  掩码，明文只在「解密后注入适配器」的一瞬间存在。编辑语义：**列出的键留空＝保持原值、删掉整行＝
  删除、新键必须给值**（`runtime/mcp.py:_merge_pairs`）。
- **被引用时不可删**：`DELETE /api/mcp-servers/{id}` 在仍有未删除的智能体挂着它时返回 409；
  平台新建的服务器走软删除（`deleted_at`），历史对话与协作历史照旧可读。
- **接口**：`GET/POST /api/mcp-servers`、`POST /api/mcp-servers/rescan`、
  `POST /api/mcp-servers/route-preview`、`GET/PATCH/DELETE /api/mcp-servers/{id}`、
  `PUT /api/agents/{id}/mcp-servers`，见 `api/mcp.py`。
- **界面**：「MCP」页左侧是编目列表，点一条在右侧看详情。详情由
  `components/McpDetailBody.tsx` **一处实现、两端共用**（桌面端右侧面板 / 移动端详情弹层，
  移动端多传 `showName={false}` 因为弹层标题已经写了名字）：身份头（图标 + 名称 + 来源 · 内核 ·
  传输方式 · 标识 + 可用状态）→ 操作 → 「连接方式 / 密钥 / 分配」三张带图标的卡片 → 一句说明。
  值一律**换行**而不是省略号截断（启动命令很长）；样式是两端各一份的 `.mcp-*` 共享段
  （`tests/test_mobile_web.py::test_mcp_detail_styles_are_identical_on_both_ends` 守着逐字一致）。
  分配页 / 智能体页 / 协作节点选择器共用 `lib/mcpBindings.ts` 的预览 hook 与文案：
  预计直连 / 未验证 / 不可用 / 预计经本机桥接；运行事实只跟随真实日志与错误。

**旧 SSE 本机桥接试点（第二批，默认关闭）**：`CODA_MCP_SSE_BRIDGE=1` 时，
`runtime/mcp_bridge.py` 按需启动仅绑定 `127.0.0.1` 的回环 FastAPI/uvicorn 监听，
`runtime/mcp_bridge_protocol.py` 负责 Streamable HTTP 入口与原始 JSON-RPC 转换，
`agents/builtin/mcp_wire.py` 提供保留原始结果的旧 SSE / HTTP 会话（不经过模型侧改名或截断）。
仅对「平台手工配置、`transport=sse`、`auth_mode=none`、非必需、非内置、非扫描且原生结果
明确因旧 SSE 不支持」的服务尝试桥接；适配器还须在无密 `McpBridgeContext`
（配置隔离、环境变量引用、回环可达、续接刷新、版本/模式证据）下明确声明支持，
**没有真机证据的组合保持 `unknown`**。桥票据只经内核环境变量命名空间
`CODA_MCP_BRIDGE_<idx>` 交付、落盘只有占位符，租约绑定执行范围 / 服务 / 绑定版本与地址，
运行结束、取消、准备失败、协作释放与应用关闭都会回收；数据库里的原始服务地址与传输方式
始终不变。关闭开关时不启动监听、不分配票据，行为与第一批完全一致。

**任务进度卡 MCP（平台内部能力，展示项不可分配）**：声明 `Capabilities.mcp` 的内核在
`CODA_TASK_CARD_MCP=1` 时，`runtime/service.prepare_run` 会为每轮生成随机
`context_id`，并在 `prepare_mcp_home` 里追加一个平台内部 stdio server
（`scripts/mcp/task_card_mcp_server.py`，slug `coda-task-card`，工具
`update_task_card`）。它同时以 `assignable=False` 的平台内置项播种进 `mcp_servers`：
在「MCP」页**可见**，但不能分配、不能编辑（真正的运行配置仍由运行层按每轮
`context_id` 追加到隔离配置里，不经过 `agent_mcp_servers`）。

- 每轮令牌 `tc_…` 与上下文绑定在 `runtime/task_card_mcp.py`；凭据写进该对话家目录的
  `task-card/context-<sha256(context_id)[:16]>/auth.json`（目录 0700 / 文件 0600），
  轮末 `finish` 吊销并删除；日志只记 `context_id[:8]`，绝不记录令牌。
- 写入口 `POST /api/internal/task-cards/update`（`include_in_schema=False`）只认
  `Authorization: Bearer tc_…`；请求体字段白名单 `context_id/action/title/items`，
  出现 `conversation_id` / `run_id` / `version` 一律 422。对话、run、锚点与归属只来自
  绑定；每 context 最多 120 次调用（429，防模型死循环）。
- 落库复用 `apply_block(source="mcp")`：一轮可多次更新（不按 `last_run_id` 跳过），
  合并 / 三态 / 乐观锁语义与围栏完全相同。收尾时本轮 MCP 已写则忽略围栏，
  未写则围栏兜底；正文与 parts 的协议块**无条件剥离**。
- **运行中即时展示**：内部接口写库成功后向 `ActiveRun.publish` 一条 `task_card`
  传输层事件（`payload.card`）；围栏 / 内核快照在收尾落库后由
  `runtime/service._publish_task_card()` 补发一次。前端在 SSE 回调里直接更新卡片，
  不必等整轮结束再拉详情。
- **文本擦除**：MCP 工具 / 内核任务桥接的卡片文本不经过 `runner.scrub_event`，
  写入前用 `ActiveRun.secrets`（`runner.run_secrets(ctx)`）擦 `title` 与每项
  `text`，防止模型把凭据值带进 `task_cards` 表与 SSE（铁律 6）。
- **内核任务工具桥接**：CodeBuddy 的 `TaskCreate/TaskUpdate/TaskList` 由适配器归一成
  `AgentRun.task_card_block`，runner 复制到 `ActiveRun`；`consume_run` 在没有 MCP /
  合法围栏块时用 `source="kernel"` 应用。平台 `task_cards` 仍是唯一展示源，内核工具只是
  输入；不做双向同步、不直接读内核会话文件。详见
  [`功能文档/任务进度卡.md`](../功能文档/任务进度卡.md)。
- 部署约束：绑定在进程内存，当前按**单进程**运行；启用多 worker 必须把绑定与令牌
  哈希迁到数据库 / Redis，或做粘性会话。
- 前端 `MessageView` 按工具名前缀隐藏内部工具轨迹（否则同一轮会同时出现工具卡与
  任务卡）；只影响展示，不改事件与落库。

任务进度卡在 `_begin_task_card_context` 之前先按路由计划判断内部 stdio 候选；内核没有路径时
退回已有围栏协议，不创建令牌、不设置 `ctx.task_card_mcp`；已创建上下文后凭据落盘失败会
`finish` 并终止准备，不保留无效配置或权限。

**知识库：声明式 `prompt_notice` 的普通内置 MCP**：Basic Memory 捆绑功能已彻底移除，
平台不再内置 / 安装 / 自动挂载 `basic-memory`。内核 system prompt 里的知识库说明来自**声明**：

- `app/builtin_mcp.py` 的 `BuiltinServer.prompt_notice: str | None`（Memora 的说明文案就在
  `MEMORA.prompt_notice`）；普通服务 / 未声明的内置项为空；
- 框架层**只认「声明了 `prompt_notice` 的内置 MCP 服务」**，不得特判 `memora`、具体
  `type_id` 或 `builtin_key`：
  - `mcp_execution.prompt_notices_from_selections(selections, scenario=…)` 按已选好的无密选择
    收集（`AUXILIARY` 返回空）；
  - `mcp_execution.mounted_prompt_notices(selections, mcp_servers)` **只在 `item.slug` 出现在
    最终 `ctx.mcp_servers` 里时**才贡献文案（R4：准备失败 / 路由剔除 / 挂载审计去掉都不注入）；
  - 运行层（`runtime/service.py`、`collab/execution.py`）在 `prepare_mcp_home()` 之后用
    `mounted_prompt_notices` 重拼最终 `system_prompt`（保留技能索引）；辅助运行与协作节点
    `node.mcp_ids` 排除都不注入；
  - `mcp_execution.estimate_mcp_notices(session, profile)` 只读元数据（不取密 / 不发 HTTP），
    逐项校验归属、可用、启用与身份 / 凭据就绪；不可用则跳过并标记 `approximate=True`，
    估算接口据此注明近似（`mcp_notices_estimate` / `mcp_notices_note`）。
- **Memora 就是普通内置 MCP 服务**：`builtin_key=memora`、`auth_mode=identity`、
  `binding_policy=exclusive`、`transport=http`（首版只支持根路径 `/mcp/agent`），由
  `agent_mcp_servers` 分配生效（单一事实来源）；不再有 `memory_enabled` / `memory_provider` /
  `memory_binding` / `confirm_memory_switch` 等旧字段与 `basic_memory ↔ memora` 双写逻辑。
  身份从 `agent_mcp_servers` 读取，不在 profile 另存身份或 Token；`PATCH /api/agents/{id}`
  只负责普通字段，MCP 分配统一走 `PUT /api/agents/{id}/mcp-servers` 的 `bindings`
  （乐观锁 `expected_revision` / `expected_type_id`）。换内核丢弃不兼容 MCP 时显式递增
  `mcp_revision`；跨用户换核且涉及独立身份绑定返回 404。
- **旧库兼容**：`agent_profiles` 仍保留 `memory_enabled` / `memory_mode` / `memory_provider`
  三个**已废弃的历史兼容列**（旧库 `create_all` 建表时 `NOT NULL` 且没有 SQL 默认值），
  新逻辑不再读写；只保留 ORM 映射与 Python 默认值，避免旧库新建智能体 `INSERT` 报
  `NOT NULL constraint failed`。旧库的历史 `basic_memory` 记录不再挂载 `bm`，旧的 `memora`
  记录（带绑定）无缝继续挂载并注入 `MEMORA.prompt_notice`。用户磁盘上的 `.basic-memory`
  与历史笔记**绝不删除**。
- 旧 `/api/system/memory/*` 路由、请求模型与 Basic Memory 相关模块（`knowledge_base.py`、
  `runtime/agent_memory.py`、`runtime/memory_http.py`、`runtime/memory_settings.py`）均已删除；
  设置页不再有「知识库」标签，智能体「记忆」页只剩「核心记忆 + 用户偏好 + 保存」。详见
  [`功能文档/记忆系统.md`](../功能文档/记忆系统.md)。

**验证工具（T07）**：`scripts/verify_mcp_transports.py` 默认只启动项目内回环模拟服务
（stdio / Streamable HTTP JSON 响应 / Streamable HTTP SSE 响应 / 旧 SSE），用进程内客户端
真实完成握手、枚举、调用与参数回显核对，并检查旧 SSE 拒绝直接 POST、未分配诱饵零连接；
输出记录系统、Coda 提交、协议、认证、配置、握手、工具数、调用回显与残留。显式传入
`--kernel <id>` 时只在隔离 HOME / XDG / 工作目录与虚构环境里调用本机 CLI；没有模型端点或
无法观察工具调用时如实记为未执行，不把 `mcp list` 当成通过。

详见 [`功能文档/记忆系统.md`](../功能文档/记忆系统.md)（声明式 `prompt_notice` 与内置 Memora MCP）。

**平台内置的通用服务器**：`scripts/mcp/image_mcp_server.py` 是随平台分发的一个「图片生成」MCP
服务器（stdio、纯标准库）——把 OpenAI 兼容网关的生图接口包成一个 `generate_image` 工具：
不传参考图走 `POST /v1/images/generations`（文生图）；传 `image` / `images` 则走
`POST /v1/images/edits`（图生图 / 图片编辑，支持一次给多张参考图）。

它是**内置服务器**（声明在 `backend/app/builtin_mcp.py`）：平台启动时为每个用户自动播种一条
平台通用记录（`runtime/mcp.py:ensure_builtin_servers_for_all`，注册新用户时也会补），用户
不需要自己新建、也不需要找脚本路径。连接方式（启动命令 = 当前解释器、参数 = 脚本路径）由
平台维护，界面上只读；用户只需要在「MCP」页的**参数**里填写网关地址与模型名 —— **模型不写死**，
按自己的网关填。参数最终仍以环境变量注入（加密落库、运行时注入）：

| 参数（环境变量） | 说明 |
| --- | --- |
| `IMAGE_GEN_GATEWAY` | 生图网关地址（裸域名或带 `/v1` 都行，自动归一化），必填 |
| `IMAGE_GEN_MODEL` | 生图模型名（需支持图片编辑时才有图生图能力，如 `doubao-seedream-5-lite`），必填 |
| `IMAGE_GEN_API_KEY` | 网关密钥（无鉴权的本地网关可不填） |
| `IMAGE_GEN_TIMEOUT` | 单次生图超时秒数（默认 300） |
| `IMAGE_PUBLIC_BASE_URL` | 可选：图片的对外访问前缀（如静态图床 `https://img.example.com`）。设置后工具结果回**绝对 URL**，适合经 MCPHub 等网关代跑、与平台不在同一文件系统的场景；不设置则回工作目录内的相对路径 |
| `IMAGE_GEN_INPUT_ROOTS` | 可选：额外的只读输入根目录（冒号分隔）。网关代跑时按相对路径到这些根目录的下一层查找调用方留在工作区里的参考图 |
| `IMAGE_RETENTION_MINUTES` | 可选：生成图片本地保留多少分钟后自动清理（0 / 未设置＝不清理）。网关代跑时图片只是给客户端取回的中转，客户端（平台的取图逻辑见下文）拿到副本后即可清理 |

**独立 HTTP 容器（集中管理形态）**：不想让生图跟着 MCPHub 的 stdio 进程走时，可以用
`docker/image-mcp/` 把它单独跑成一个容器：`server.py` 用 MCP SDK 的 Streamable HTTP 传输
把同一份 `generate_image` 暴露成 `POST /mcp`，并在同一端口用 `GET /images/<文件名>`
托管生成的图片（不再需要单独的 nginx 图床）。生图逻辑仍复用
`scripts/mcp/image_mcp_server.py`，两份入口共享同一套环境变量与 `generated-images/` 目录。

* 镜像：`docker/image-mcp/Dockerfile`（构建上下文是仓库根目录），MCP 依赖只有
  `mcp==1.30.0` + `uvicorn`，不引入到后端 `requirements.txt`；
* 运行配置：宿主机 `/vol1/1000/docker/image-mcp/`（`docker-compose.yml` + `.env` + `data/`），
  端口 `3070`；`.env` 里的 `IMAGE_MCP_TOKEN` 同时是 `/mcp` 的 Bearer 令牌；
* `IMAGE_PUBLIC_BASE_URL` 指向本容器自己的 `/images/`（如 `http://<宿主机IP>:3070/images`），
  因此工具结果直接是可访问 URL，配合 `CODA_IMAGE_INGEST_PREFIXES` 落库前取回；
* 图生图参考图：把 Coda 的 `workspaces/` 只读挂到容器里，用 `IMAGE_GEN_INPUT_ROOTS` 指过去；
* Magpie（`/library`）用 `library mcp add image-gen http://image-mcp:8000/mcp
  header=Authorization="Bearer <IMAGE_MCP_TOKEN>"` 登记，就能在它的 MCP hub 里集中路由；
  对外暴露的工具名是 `image-gen__generate_image`（MCPHub 那份是 `generate_image`）。

参考图取值：**工作目录内的相对路径**（如 `attachments/a.png`、`generated-images/b.png`）或
http(s) 图片地址。本地文件由服务器读成 base64 data URL 再发给网关 —— 网关在另一台机器上，
拿不到本机路径。只支持 PNG / JPEG / WebP，单张 ≤ 10 MB、一次最多 10 张。

生成的图片落在本进程工作目录的 `generated-images/` 下；工具结果回什么取决于部署形态：

* **本地直连**（平台内直接起进程，工作目录就是对话工作目录）：回**工作目录内的相对路径**
  （如 `generated-images/image-….png`）——大图不进上下文，模型把该路径写进 `![](…)` 即可
  在页面上显示成图（前端按相对路径换成只读文件出口的 URL）。
* **网关代跑**（配了 `IMAGE_PUBLIC_BASE_URL`）：回**绝对 URL**（图片由图床托管，跨进程 /
  跨容器可访问）。这种形态下图片只在 MCP 侧有一份，所以平台在助手消息落库前会把它取回
  对话工作目录并改写成相对路径，保证对话历史自包含（`app/image_ingest.py`，前缀由
  `CODA_IMAGE_INGEST_PREFIXES` 显式配置）。

**纯文本图片路径也要能显示**：模型/工具不一定按约定写 Markdown 图片，常见形态是
「文件：xxx.jpg」+「位置：/app/data/workspaces/<id>/」或直接贴工作目录绝对路径。
前端 `lib/media.tsx` 的 `extractImagePaths()` 从正文里识别图片路径，原样交给对话/协作的
只读文件出口；后端 `attachments.resolve_workspace_file()` 仍严格校验路径必须位于当前工作目录内
（容器内的绝对路径只要确实在当前工作目录下也能直接取到）。这条兜底只影响展示，不改变生成/落盘格式。

**Windows 盘符路径**（`D:\coda_data\…\a.png`、`D:/coda_data/…/a.png`）走同一条链路，
但盘符里的 `:` 不是 URL 协议分隔符，前端两处入口都单独放行：`MarkdownView` 用自定义
`urlTransform` 跳过 react-markdown 的默认协议过滤（否则 `D:` 不在白名单，`src` 会被清空），
`extractImagePaths()` 在跳过「协议头」前先判断 `isWindowsDrivePath()`。后端在 Windows 上
照常按工作目录校验；自定义数据目录到其它盘符时不会再退化成纯文字。

服务器内部按「协议层 → 工具层 → 客户端层 → 配置层」单向分层，测试见
`backend/tests/test_image_mcp.py`。

## 7. 数据模型

```
users(id, username UNIQUE, display_name, email, password_hash, token_version, role(admin|member),
      is_active, avatar_file, pat_hash, pat_issued_at, builtin_mcp_pat_hash, builtin_mcp_pat_issued_at,
      trace_debug, created_at, updated_at)
                                                         ← 口令只存 PBKDF2 哈希；token_version 用于吊销旧令牌；
                                                           pat_hash 是个人访问令牌（PAT）的 sha256，明文只在签发时返回一次；
                                                           builtin_mcp_pat_hash 是系统管理 MCP 专用 PAT 的 sha256，与用户 PAT 分开；
                                                           trace_debug 是用户级轨迹调试开关
gateways(id, name, kind(official|custom), type_id, protocol, auth_style, base_url,
         api_key_encrypted, selected_models JSON, model_catalog JSON, extra_headers JSON,
         enabled, last_probed_at, deleted_at, owner_id)   ← API 密钥的唯一来源
custom_kernels(id="ck-…", name, vendor, description, gateway_id→gateways, default_model, logo,
               enabled, created_at, updated_at, deleted_at, owner_id)
               # 用户自建 OpenAI 兼容内核：没有可执行文件，是 OpenAICompatibleHarness 的命名实例；
               # 地址 / 密钥 / 模型白名单都落在随行创建的 kind="custom" 网关上
agent_profiles(id, name, avatar, avatar_preset, avatar_file, tagline, description, system_prompt,
               core_memory, user_preferences, memory_enabled, memory_mode, memory_provider, type_id,
               gateway_id→gateways, model, account_id,
               options JSON, enabled, is_default, group_name, deleted_at, owner_id)
               -- account_id = 多账号内核的账号槽位（只在官方默认链路生效，见 §4.1）
               -- is_default = 当前用户的默认智能体（同一 owner_id 下至多一个）
               -- group_name = 智能体页折叠分组名（空串 = 未分组）
               -- 头像优先级：avatar_file（自定义上传）> avatar_preset（内置头像包）
               -- 两者都空时按 id 稳定兜底一张头像包图片；avatar（emoji）已下线，仅兼容历史数据
               -- 内置头像包分「人物 / 卡通」两类，画廊按分类分组；清单见 frontend/src/lib/avatarPack.ts
               -- core_memory / user_preferences 是「核心记忆 / 用户偏好」：跨对话的长效事实，
               -- 由 app.persona.compose_system_prompt 拼进 system prompt 最前方（协作与 IM 同样生效），
               -- 现为手动编辑，未来会有程序化写入方（见 docs/说明/agent-core-memory.md）
               -- memory_enabled / memory_mode / memory_provider = 已废弃的历史兼容列（旧库建表时
               -- NOT NULL 且无 SQL 默认值，只保留映射与默认值兜底 INSERT）；Basic Memory 捆绑已移除，
               -- 新逻辑不再读写；Memora 绑定只认 agent_mcp_servers，提示见 builtin_mcp.MEMORA.prompt_notice
credentials(id, name, description, value_encrypted, created_at, updated_at, deleted_at, owner_id)
agent_credentials(agent_profile_id→agent_profiles, credential_id→credentials，复合主键 + position)
conversations(id, title, agent_profile_id→agent_profiles, session_id, workspace_dir, model, archived,
              last_read_at, context_summary, context_compacted_count, context_compacted_at,
              context_kernel_compacted_at, context_kernel_window_tokens, owner_id,
              device_id, device_session_id, device_agent_profile_id, created_at, updated_at)
              # last_read_at 为空 = 升级前的旧对话，一律当已读
              # context_summary / context_compacted_count 是自动压缩的摘要与已折叠条数（原文仍全在 messages）
              # context_kernel_compacted_at = 内核原生压缩的时刻（让压缩前的窗口快照失效）
              # context_kernel_window_tokens = 内核上报的真实窗口（上限「自动」模式跟随它）
              # device_id = 绑定的执行端（设备 id）：空 = 本机，auto = 自动路由
              # device_session_id = 远端那条对话的 id（转发时带回去续接远端历史）
              # device_agent_profile_id = 这条对话在**远端**用哪个智能体（对面库里的 id）
messages(id, conversation_id→conversations, role, content, parts JSON, usage JSON, usage_protocol,
         status, error, agent_profile_id, context_tokens, context_snapshot_at)
                               # usage_protocol = 该 usage 快照的 wire 协议（老行为空 = 按字段兜底）
                               # agent_profile_id 为空 = 对话归属的智能体；非空 = @ 召唤的智能体
                               # 回答的那一轮（消息仍在对话流里，归属与主场会话记忆不变）
                               # context_tokens = 本轮最后一次模型请求的输入 token（上下文窗口快照）
                               # context_snapshot_at = 该快照的**采集时刻**（≠ 消息创建时刻；
                               #   快照失效判定比它，比 created_at 会误杀压缩后新上报的快照）
usage_records(id, owner_id, conversation_id, run_id, request_id, upstream_request_id,
              source(gateway|native|harness|legacy), telemetry_source(agent_report|gateway_proxy),
              origin(internal|external), api_key_id, agent_type_id, agent_profile_id, model, provider,
              base_url, usage_protocol, normalizer_version, response_shape, input_tokens, output_tokens,
              cache_read_tokens, cache_creation_tokens, reasoning_tokens, context_tokens, raw_usage JSON,
              api_calls, api_duration_ms, cost_usd, cost_source, cost_pricing JSON,
              is_estimated, request_started_at, created_at)
              # 一手账本：UNIQUE(run_id, source, request_id) 去重，INSERT OR IGNORE 写入
              # 跨来源幂等另有 UNIQUE(upstream_request_id)（可空）；telemetry_source 区分 Agent 自报 / 网关旁路
              # Message.usage 只是展示快照；用量页 / 审计 / 成本的权威源是本表
              # 缺数据记 NULL + cost_source=unknown，不伪造 0
              # api_key_id：外部流量归属（internal 为空）；老库由 ADDITIVE_COLUMNS 补列
api_keys(id, owner_id, name, gateway_id→gateways, key_mask, key_hash UNIQUE, enabled, revoked_at,
         last_used_at, daily/monthly request/token limits, created_at, updated_at)
         # 只存 sha256；明文 cosk_… 只在签发时返回一次；配额为空/0 = 不限制
usage_pricing(id, owner_id, model_pattern, input/output/cache_read/cache_creation_per_million,
              enabled, created_at, updated_at)
              # 手工价（美元/百万 token）；只对写入之后的新账本行生效，不重算历史
task_cards(id, conversation_id→conversations UNIQUE, anchor_message_id, title, items JSON,
           version, last_run_id, created_at, updated_at)
           # 一个对话最多一张；items = [{id,text,status,done,done_at,updated_at}]
           # status = pending|in_progress|completed；done 是为旧前端派生的布尔值
           # 客户端没有任何写接口：写入方只有运行收尾的围栏解析、内部 MCP 接口
           # （source="mcp"）与适配器内核任务快照（source="kernel"）
           # anchor_message_id 决定卡片插在对话流的哪一条助手消息之后
trace_events(id, conversation_id→conversations, owner_id, run_id, turn_index, seq, type,
             payload JSON, duration_ms, error, truncated, bytes, created_at)
             # 轨迹调试的旁路表：seq 在同一会话内严格递增，按 (conversation_id, created_at)
             # 读时间线，按 (conversation_id, run_id) 看单轮；采集失败不影响正常回复
skills(id="<type_id>:<slug>", type_id, slug, name, description, source_kind, path, fingerprint,
       version, author, when_to_use, allowed_tools JSON, files JSON, total_bytes, meta JSON,
       available, note, source_url, owner_id, discovered_at, updated_at)
       # source_kind 含 market（市场技能，可卸载）；owner_id 为空 = 内核自带 / 宿主机共享技能
agent_skills(agent_profile_id→agent_profiles, skill_id→skills，复合主键 + position)
mcp_servers(id, name, slug, description, type_id(空=平台通用), source_kind(manual|user),
            builtin_key(空=非内置，如 image-gen), transport(stdio|http|sse), command, args JSON, url,
            env_encrypted JSON, headers_encrypted JSON, enabled, available, note,
            discovered_at, updated_at, deleted_at, owner_id)
agent_mcp_servers(agent_profile_id→agent_profiles, mcp_server_id→mcp_servers，复合主键 + position)

-- 设备域（执行端，见 docs/功能文档/device-entry.md）
devices(id, owner_id, name, platform, kind(local|remote|client), endpoint,
        token_hash, token_encrypted, peer_token_hash, capabilities JSON, workspace_dir,
        status, last_seen_at, pinned, created_at, updated_at, revoked_at)
        # 本机是固定 id="local"（永远在线、无令牌）；remote = 我能向它转发；
        # client = 执行方记下的「谁可以向我发起执行」（老式单向配对才有）
        # remote 行：token_encrypted = **我出示**给对端的令牌（加密落库）；
        # peer_token_hash = **对端出示**给我的那枚（双向配对才有，只留哈希）
device_pairing_codes(id, owner_id, code_hash UNIQUE, created_at, expires_at, used_at)
        # 一次性配对码（6 位数字、5 分钟 TTL）；只存哈希
device_audit_events(id, owner_id, device_id, conversation_id, action, detail, created_at)
        # 绑定 / 转移 / 吊销 / 配对的流水

-- 框架层内部表（缓存 / 平台键值 / 网络设置）
runtime_status(type_id PRIMARY KEY, installed, version, detail, checked_at)
                # 「内核管理」的可用性缓存：读接口只读这里，探测由后台线程 / 定时任务做
kernel_network_settings(type_id PRIMARY KEY, mode(inherit|proxy|direct), proxy_url, updated_at)
platform_settings(key PRIMARY KEY, value, updated_at)
                # 平台级键值（代理、标题、上下文等配置）

-- 协作域（独立于对话域，见 docs/计划任务/collaboration-design.md）
collab_teams(id, name, description, entry_key, workspace_dir, graph JSON, budget JSON, owner_id)
collab_runs(id, team_id→collab_teams, title, goal, status, entry_key, workspace_dir, budget, usage,
            graph JSON, steps_used, tickets_used, step_seq, error, owner_id)
            # graph = 第一次推进时冻结的编排图快照（空 = 未开跑或老数据，见 store.backfill_run_graphs）
            # step_seq = 步骤序号计数器（波次并行下原子取号用）
collab_tickets(id, run_id→collab_runs, parent_ticket_id→collab_tickets,
               from_agent_profile_id→agent_profiles, to_agent_profile_id→agent_profiles,
               owner_key, holder_key, submitter_key, title, brief JSON, state,
               round, max_rounds, verdict, review_comment, result JSON, closed_at, report_at)
collab_steps(id, run_id→collab_runs, ticket_id→collab_tickets, agent_profile_id→agent_profiles,
             role_key, duty, sequence, action, status, content, gist, parts JSON, usage JSON,
             error, audit JSON)
collab_messages(id, run_id→collab_runs, sender, role_key, agent_profile_id→agent_profiles,
                sequence, status, content, parts JSON, usage JSON, error, meta JSON)

-- IM 域（旁路：通道，不是成员，见 docs/功能文档/im.md）
im_connections(id, platform, account_name, account_id, fields JSON, secrets JSON,
               agent_profile_id→agent_profiles, enabled, last_status, last_error,
               runtime JSON, options JSON, owner_id)
im_peers(id, connection_id→im_connections, sender_id, sender_name,
         state(pending|allowed|denied), chat_key, chat_kind, chat_title)
im_chats(id, connection_id→im_connections, chat_key, kind(direct|group), title,
         agent_profile_id→agent_profiles, conversation_id→conversations)
```

设计取舍：

- **历史路由**：`agent_profile_id` 只表示归属。首次编辑智能体内核、网关或模型之前，`freeze_before_edit`
  在同一事务将原内核、网关引用、默认模型及内核选项密文写入尚未冻结的对话 `route_snapshot`。
  切换内核才解密旧选项。对话显式模型优先，显式换智能体清空快照。旧行从升级时的可用配置开始保护，
  无法追溯更早的变更。人格、技能、MCP、凭据分配与网关实体仍实时读取；停用阻止运行，软删除允许原对话续聊。
- **默认智能体按用户各有一颗星**：`agent_profiles.is_default`（同一 `owner_id` 下至多一个，
  点亮时会摘掉同一用户其它智能体的星，删掉带星的那颗会自动补一颗）；新建对话不传
  `agent_profile_id` 时回落到当前用户的星 —— 还没有星时先用他自己「唯一启用的那个」，
  一个可用的都没有才报 422。老库启动时由 `ensure_default_agent` 补星。
- **任务进度卡片是对话级对象，不是消息的一部分**：进度会反复变化，写回旧消息会篡改历史、
  也会和消息落库路径抢同一行；因此单独建 `task_cards`（一个对话唯一一张）。模型在正文末尾
  输出一个 `task_card` 围栏 JSON 块声明建卡 / 勾选，运行收尾时服务端解析、从正文与
  `parts` 里剥离后落库；**没有客户端写接口**，界面只读。`completed` 是终态（不可回退），
  `pending ↔ in_progress` 可切换；旧协议 `done:true/false` 仍兼容。
  解析失败 / 冲突一律保持原状态并记日志。模型把块写成 ```json 或裸 JSON 时同样认
  （只认正文收尾处、且结构像任务卡，中段 JSON 示例不动）。声明了 `Capabilities.mcp` 的
  内核在 `CODA_TASK_CARD_MCP=1` 时改走内部工具通道（见 §6「任务进度卡 MCP」），三条输入
  （MCP / 围栏 / 适配器内核任务快照）共用同一个 `apply_block`；优先级 MCP > 围栏 > 内核快照。
  卡片支持 `pending / in_progress / completed` 三态，`done` 为旧前端派生保留。卡片
  **常驻渲染在输入框上方**，默认收起成一行，点开看任务项与状态；折叠状态只存前端
  localStorage。
- **`parts` 用 JSON**：工具调用/结果/推理的形态随智能体变化，无需为每种智能体建表；
  它是按真实发生顺序排列的时间线（`thinking` / `text` / `tool_call` / `tool_result`），
  前端据此按**真实顺序**渲染，只把**连续**出现的「思考 / 工具调用 / 工具结果」收进一个默认折叠的
  「过程」块（点开可按原顺序逐条查看），正文仍内联显示 —— 折叠不改变先后顺序，也不按类型归组。
  旧消息没有内联 `text` 段，前端会用 `content` 合成一段兜底，保持向后兼容。
- **密钥只存在网关里**：智能体不直接持有密钥，只引用 `gateway_id`；要换密钥改网关一处即可，
  多个智能体共享同一条链路时不会各存一份。
- **凭据是全局一份 + 引用**：`credentials` 存值、`agent_credentials` 存「哪个智能体能拿到」，
  多个智能体能共用同一条（改一处即全体生效）；加密落库、只以环境变量注入、值不进提示词 /
  日志 / 事件 / 响应。工作目录不在智能体上（建对话、建协作任务时才指定，
  `workspace_dir` 只属于 `Conversation` / `collab_*`）。
- **技能目录消失 → 分配一起消失**：技能是从文件系统扫描出来的，重扫发现目录**确实不存在、
  且技能根（父目录）还在**时，会解除 `agent_skills` 里的分配并删掉编目行（连同用户技能库里
  失效的 `.mounts.json` 引用）——技能本体都没了，留着分配只会让智能体的技能列表和磁盘对不上。
  只有「目录还在、这一轮没扫到」，或连技能根都不在（数据卷暂时没挂上、这一轮无法判断）时，
  才只标记 `available=false` 并保住分配（防一次扫描落空就清空配置）。智能体被删除时分配关系
  保留（见下条）。
- **MCP 也是只增不删 + 严格仅分配**：扫描来的服务器在配置里消失只标记 `available=false`，
  `agent_mcp_servers` 是智能体能挂什么 MCP 的唯一来源；平台新建的服务器可软删除，
  但仍被未删除的智能体引用时拒绝删除（409）。
- **删除智能体 / 网关只做软删除**：外键全是 `RESTRICT`，而历史对话与历史工单都引用着智能体，
  硬删会连历史一起打断。所以 `DELETE /api/agents/{id}` 只写 `deleted_at`：它从所有可选列表里
  消失（新建对话、新建协作节点都拒绝它），但历史对话仍能显示当时的名字 / 头像、也仍能继续对话。
- **协作域的分工键**：工单用 `owner_key`（谁拆的谁汇总）、`holder_key`（现在谁握着）、
  `submitter_key`（最近提交者，打回时默认退回给他）记岗位流转；步骤用 `gist` 存**引擎派生**的
  一句话摘要 —— 拼下游 prompt 时只读 `gist`、不读 `content`，从数据通路上保证"下游只看工单、
  看不到上游对话"。岗位用 key 而不是智能体 id，是因为智能体可以改绑，历史工单仍要能复现。
- **IM 是通道，不是成员**：`im_connections` 把「聊天软件里的一个机器人」绑到一个智能体，
  消息进来就是**用户说的话**（交给 `runtime.service` 的同一套运行链路），回复只发回发起这一轮
  的那个聊天；`im_peers` 保证只有配对过的账号能进智能体，`im_chats` 记聊天 → 对话的对应关系
  （一条聊天固定一条对话，上下文才连续）。凭据按字段加密存在 `secrets` 里，接口只回字段名。
- **加字段要能容忍旧行**：`create_all` 只建新表、**不会给已存在的表加列**，所以"后加的可选列"
  登记在 `models.py` 的 `ADDITIVE_COLUMNS`（对话域）、`collab/tables.py` 的
  `ADDITIVE_COLUMNS`（协作域）与 `im/tables.py` 的 `ADDITIVE_COLUMNS`（IM 域），
  由 `db.init_db` 用 `ALTER TABLE ... ADD COLUMN`（带默认值）
  幂等补齐：现有 `coda.db` 启动后自动对齐，不重建、不丢数据。
- **外键用 `ON DELETE RESTRICT`**：仍被**未删除**的智能体引用的网关不能删（409，避免历史断裂）；
  删除对话时显式清理消息（SQLite 已开启 `PRAGMA foreign_keys`）。

### 7.1 多用户与鉴权

本节描述单个部署内的用户与资产归属。多个宿主应用与租户共用实例的前提见 [SDK 化与 SaaS 多租户架构审查](sdk-multitenancy-review.md)。

- **会话**：登录 / 注册返回无状态 JWT（HS256，7 天），签名密钥由 `security._load_key()`
  再派生一层（密钥来自 `CODA_SECRET_KEY`，未配置时用 `data/secret.key`）。前端存
  localStorage，`lib/api.ts` 统一附加 `Authorization: Bearer`；`<img src>` 这类不能带请求头
  的资源允许 `?access_token=`（只有 `app/auth_deps.py` 在没有 Bearer 头时才读它）。
  令牌带 `ver`，与 `users.token_version` 比对；改口令 / 管理员重置口令会 +1，旧令牌立即失效。
  改自己的口令时响应会返回一份新令牌，前端保存后当前设备不必重新登录。
- **个人访问令牌（PAT）**：`pat_` 前缀的长效程序化凭据，给 MCP 服务器等脚本以用户身份
  调 REST API 用。每个用户同时只有一份（`users.pat_hash`，只存 sha256 哈希，明文仅在
  「设置 → 账号」生成时返回一次）；`current_user` 按前缀分流 —— PAT 直接按哈希等值查库，
  查不到即 401（吊销 = 清空哈希）。接口：`POST/GET/DELETE /api/auth/me/pat`（签发 / 状态 /
  吊销，均限本人）；重新生成立即吊销旧令牌，改口令 / 管理员重置口令时一并吊销。
  平台自带的「系统管理」MCP 另用一份**自动签发的专用令牌**（`users.builtin_mcp_pat_hash`），
  与用户自己的 PAT 分开：启动 / 登录时若配置里没有可用令牌就自动补发，不轮换用户已有 PAT。
  用户的凭据一变（重新生成 / 吊销 PAT、改口令、管理员重置口令）或配置里的令牌被删改时，
  `runtime.mcp.refresh_builtin_tokens` **当场**补发一份新的写回加密配置 —— 不用等平台重启，
  系统管理 MCP 不会中途 401；仍然有效的令牌不会被多此一举地轮换。
- **口令**：`auth.py` 用 PBKDF2-HMAC-SHA256（600k 次、16 字节盐）存
  `pbkdf2$<迭代>$<盐>$<哈希>`；明文口令永不入库 / 进日志 / 进响应。哈希 / 校验在接口里
  放线程池执行，避免阻塞事件循环。
- **头像**：`app/avatars.py` 是唯一实现（校验 / 落盘 / 读取）。只收 PNG / JPEG / WebP 位图
  （按魔数认，≤2 MB；SVG 会被拒绝 —— 它能内嵌脚本，而头像直接进 `<img>`），文件名由服务端按
  「用户 id + 内容摘要」生成并落在 `<数据目录>/avatars/`，库里只存 `users.avatar_file`。
  接口：`PUT/DELETE /api/auth/me/avatar`（本人）、`GET /api/auth/users/{id}/avatar`（任何登录用户，
  用户列表与协作消息要显示）。前端 `lib/avatar.ts` 带令牌 `fetch` 成 blob + object URL 渲染，
  避免把令牌拼进图片 URL；展示统一走 `components/UserAvatar.tsx`。
- **归属**：`owner_id` 覆盖网关、智能体、凭据、对话、MCP 服务器、协作组与协作运行。
  非管理员的列表只回自己的行：网关额外包含官方链路，扫描来的 MCP 是只读共享目录；
  按 id 读取别人的行返回 404（官方网关与扫描来的 MCP 保持与列表一致）。跨用户引用
  （网关 / 凭据 / 平台通用 MCP / 协作图节点上的智能体）在写入或启动运行前拒绝。
  用量与运行表也按归属过滤。
- **管理员**：可管理用户及一般配置资产。对话内容仍按本人归属检查，管理员也不能通过对话接口
  读取他人的消息、附件或轨迹。内置 MCP 按用户隔离。管理员不能降级或禁用当前登录的自己，
  系统至少保留一名启用中的管理员。
- **开关**：`CODA_AUTH_ENABLED` 默认开启（多用户形态），单用户部署可显式设为 `false`；
  开启后 `current_user` 校验令牌，未登录返回 401。`CODA_REGISTRATION_OPEN=false` 关闭自助注册，
  只能由管理员建用户。首任管理员可由 `CODA_ADMIN_USERNAME` / `CODA_ADMIN_PASSWORD`
  在空库首启时创建；老库的存量行由 `bootstrap.backfill_ownership` 回填给管理员
  （`.ownership_backfilled` 防重）。
- **前端**：`components/AuthGate.tsx` 是唯一入口 —— 未登录显示 `LoginScreen`，登录后
  桌面侧边栏 / 移动抽屉显示当前账号；个人资料与用户管理两端共用
  `AccountPanel` / `UserAdminPanel`。

### 7.2 设备域（执行端）

设备 = 一台跑对话的机器。对话与它**强绑定**：这一轮真的跑在它上面。
交互取自 `demo/device-entry-design` 的方案 07（新建会话先选设备），完整说明见
`docs/功能文档/device-entry.md`。

- **分层**：设备域（`app/devices/`）是**叶子层**，与 `app.egress` / `app.credentials` 同级 ——
  `api` 层与 `runtime` 层都可以依赖它，它不依赖它们（守卫测试
  `tests/test_devices_architecture.py` 盯着）。转发客户端 `devices/dispatch.py` 只依赖
  `httpx` 与事件协议。
- **本机**是固定 id `local` 的一行设备（启动时幂等登记，永远在线）。
  对话没绑设备（老数据）时按本机处理，行为与升级前完全一致。
- **远程设备**经配对登记：执行方签发 `dev_` 令牌（一次性配对码换，5 分钟 TTL、
  按 IP 限流），发起方加密持有令牌。转发时请求里只有「要干什么」，
  人格 / 网关凭据 / 技能 / MCP 全在执行方自己那边。
- **配对是双向的**：握手时双方各签一枚令牌（发起方多报自己的地址与一枚自签令牌），
  两台机器互为执行端 —— 谁发起都行，都能用对方的智能体；每个方向各管各的令牌
  （`token_encrypted` 我出示的 / `peer_token_hash` 对端出示给我的）。
- **智能体跟着设备走**：选了远程设备就列**那台设备上的**智能体（对面用设备令牌
  给出自己的名单，只含归属用户自己的）；对话上记 `device_agent_profile_id`，
  转发时点名要哪一个。
- **在线状态靠探活**：后台定期拉对面的 `/api/devices/info`，拉得到就算在线；
  超时按离线算。绑着的设备掉线时**不**退回本机，而是报错并提示转移 —— 强绑定的保证。
- **转移执行端写审计**（`device_audit_events`），历史消息留在库里不丢。

## 8. 扩展点

| 想做的事 | 需要改的地方 |
| --- | --- |
| 接入新 CLI 智能体 | 在 `agents/builtin/` 加一个模块 |
| 接入新模型供应商（无官方 CLI） | 复用 `openai_harness.py` 的基类，加一个子类声明默认网关/模型 |
| 零代码接入私有 CLI | 用 `custom-cli` 适配器填命令 + JSON 取值路径 |
| 让运行时可由平台安装 / 更新 | 在该适配器声明 `provisioner`（`RuntimeProvisioner`），界面自动出现按钮 |
| 新增可配置项 | 在该适配器加一个 `ConfigField`，前端表单自动出现 |
| 新增移动端页面 | 在 `frontend/src/mobile/` 加页面并在 `MobileApp.tsx` 注册路由（桌面端不受影响） |
| 让某个适配器支持技能 | 声明 `capabilities.skills=True`，实现 `skill_roots()`、`discover_skills()` 与 `skill_mount()` |
| 从技能市场安装 / 卸载技能 | 框架已内置（`app/skillhub.py` + `api/skillhub.py`）；只要适配器声明了 `installable` 的技能根 |
| 让某个适配器支持 MCP | 声明 `capabilities.mcp=True`，实现 `discover_mcp_servers()` 与 `mcp_mount()` |
| 接入一个新的 MCP 服务器 | 平台新建（「MCP」页）或写进内核自己的配置后「重新扫描」；分配在「智能体 → MCP」里做 |
| 新增一个平台内置 MCP 服务器 | 在 `app/builtin_mcp.py` 的 `BUILTIN_SERVERS` 加一条声明（脚本随 Release 打包），启动时自动播种 |
| 新增协作能力（多智能体工单流转） | 全部在 `app/collab/`（独立域，不碰框架层），见 `docs/计划任务/collaboration-design.md` |
| 换掉事件传输（SSE→WebSocket） | 只改 `transport/sse.py` 与前端 `streamApi` |
| 换掉存储（SQLite→Postgres） | 只改 `settings.database_url` 与 `db.py` |
| 发布一个新版本 | 改 `backend/app/__init__.py` 的 `__version__`（唯一版本源；**只在公开发版时递增**，日常提交不动）→ 提交 → `bash scripts/release.sh`（构建前端、打 tar.gz、`gh release create`）；运行端在「设置 → 关于」一键更新 |

### 8.1 平台自更新（版本级 · GitHub 优先测速 + Cloudflare R2 自适应）

「设置 → 关于」的检测更新吃的是**版本发布**（GitHub Release / R2 静态清单），不是 main 分支
—— 版本级发布才构成一次更新，日常 commit 不算。默认策略 `github_first`（省钱自适应）：
先对 GitHub 做短预算探测（总超时 3s、延迟阈值 1500ms）；**快速稳定时直接用 GitHub，全程
0 次请求 R2**；慢 / 超时 / 403 限流 / 连接失败时自动切 Cloudflare R2 并把 GitHub 记入内存
不稳冷却（默认 10 分钟）；GitHub 偏慢但拿到有效结果、而 R2 也挂时兜底复用慢 GitHub 结果。
另支持 `r2_first` / `race` 策略；未配置 R2 时只走 GitHub 完整预算（20s），与既有行为一致。
两种部署形态：

- **托管模式**（Docker / 任意进程管理器）：`releases/` 下按版本各占一个子目录，
  `current` 软链指向正在运行的版本。更新 = 下载 Release 产物包（`coda.tar.gz`，
  含预构建 `frontend/dist`）→ 校验 SHA256 → 安全解压成新子目录 → 原子切指针 →
  `os.execv` 原地重启进程。**同 PID 自替换**：容器里 uvicorn 是 PID 1，容器不退出、
  不需要 docker.sock；进程管理器（PyPanel 等）完全无感知。回滚 = 指针切回旧目录 +
  同样重启；`releases/` 保留最近 3 个版本。
- **源码模式**（仓库里直接跑，无 `current` 链）：只检测、不安装 —— 升级动的是正在
  运行的代码本身，开发机上由 git 管。

```
GitHub（Web Redirect 302 免 API / REST ETag 304 / 可选加密 Token）
   │ 快速（3s / 1500ms）→ 直接用 GitHub（0 次 R2 请求）
   │ 慢 / 超时 / 403 → 冷却 10 分钟，切 Cloudflare R2 latest.json
   ▼
SourceManager（app/update_sources.py）：检测选源 → 流式下载（分块 / 体积上限 / 5s·128KB/s 低速守卫）
   │ 主源下载失败或龟速 → 延迟解析备用源同版本（版本一致 + sha256 冲突拦截）
   ▼
check_latest() / install_release()（app/selfupdate.py）：下载 → 安全解压（防穿越/跳链接）
   → releases/<版本>/ → 原子切 current → os.execv 重启
界面（关于页 UpdatePanel）：SSE 收 update.* 事件 → 轮询 /api/health 等版本号变化 → 整页重载
```

GitHub 去 API 403 三重防线：Web Redirect 免 API 探测（默认主通道）、REST API `ETag` /
`If-None-Match` 304 缓存、`resolve_sha256` 走版本内 `sha256_candidates` / 正文 / 产物
`.sha256`（不再打 tags API）；可选 GitHub Token 只经 `security` 加密入库、掩码回传、仅发往
GitHub API 主机，绝不发给 R2。
静态清单（`latest.json` / `coda-release.json` v1）字段扁平：
`schema/version/tag/title/notes/published_at/asset_name/asset_size/sha256/asset_url/sha256_url`；
`sha256` 必填、`asset_size` 正整数且不超过 `MAX_ARCHIVE_BYTES`，相对地址按清单 URL 解析。
`app/update_manifest.py` 提供规范化 JSON 与可选 Ed25519 签名校验（`scripts/update_signing.py`
为可选安全增强，非日常发布必需）。
配置层 `app/update_config.py`：`PlatformSetting（界面保存） > 环境变量 > 内置默认`；代理直接
读 `PlatformSetting.proxy_url`（无 `api.system` 反向导入）；新增 `GET/PUT /api/update/config`
（管理员，Token 只回掩码、非法值 422 不落盘、保存后清理 ETag 缓存与冷却）。配置隐藏：
`/api/update/check`、`/api/update/status` 与 `Release.to_dict()` 不返回 `source_id` /
`candidates` / `asset_url` 等内部调度字段；面向用户的错误文案不带源地址。
实现在 `app/update_sources.py` + `app/update_config.py` + `app/selfupdate.py`（叶子层，不 import
`app.api.*` / `app.runtime.*`），路由在 `api/update.py`（`update.*` SSE 信封是本模块自有的，
不属于适配器事件协议）。
发布侧 `scripts/release.sh` 生成 `coda-release.json`（随 GitHub Release 上传）与 `latest.json`，
若配置 `CODA_R2_ENDPOINT` / `CODA_R2_BUCKET`（及访问密钥）则调用 `scripts/publish_r2.sh server`
先传不可变 `V<版本>/coda.tar.gz(.sha256)` / `coda-release.json`，最后覆盖 `latest.json`；
`latest.json` / `latest*.yml` 用 `no-cache, no-store, must-revalidate`，不可变产物长缓存
`immutable`。`.github/workflows/desktop.yml` publish job 在滚动 Release 后以同样顺序把桌面安装包
与 `latest*.yml` 同步到 R2 `desktop-latest/`（未配置 Secrets 自动跳过）。桌面端 `electron-updater`
先 3s / 1500ms 探针测 GitHub 健康度（快速走 GitHub、不稳切 R2，10 分钟冷却，失败自动回退）；
网页端 / 桌面端 / 移动端「更新设置」支持备用源地址与可选 GitHub Token。
Docker 形态 `docker/Dockerfile` + `docker/entrypoint.sh`（空卷 bootstrap 本期仍单源，不变）。
**源码在构建时打进镜像**（`/image-app`），`/app` 卷只存版本目录与 venv：空卷首启直接用
镜像自带代码落一个版本，即「构建什么就运行什么」；`CODA_FETCH_RELEASE_ON_EMPTY=1`
才恢复「空卷先联网拉最新 Release」的旧行为。后续升级统一走上面的更新机制。
entrypoint 的依赖安装**必须**走 `run_with_install_proxy`：pip 只认 `HTTP(S)_PROXY`，
不认 `CODA_INSTALL_PROXY`，漏了就是直连 PyPI（国内网络会卡二十多分钟）；
`CODA_PIP_INDEX_URL` 可改走国内镜像，二者取其一即可把首启压到几十秒。
真实内网地址只写在部署侧 compose（不入 git），仓库模板用占位符。

### 8.2 WebDAV 备份（平台级 · 管理员）

「设置 → 备份」把平台的数据库与用户文件定时备份到管理员的 WebDAV 网盘（坚果云 /
Alist / NAS 均可），需要时下载回来**重启恢复**。全部接口 `/api/backup/*` 限管理员，
前端桌面端与移动端共用一个 `BackupPanel`（成员端不显示入口）。

- **两类备份**：`config`（数据库的 SQLite 在线快照，不锁库）与 `full`（快照 +
  用户文件：工作目录 / 技能库 / 头像，打成 `tar.gz`）。内核隔离目录
  （`agent-homes`）不进备份——那是会话缓存，换机器无用。
- **路径一律取自 settings**：数据库文件从数据库地址解析（尊重 `CODA_DATABASE_URL`），
  工作目录 / 技能库分别取 `workspaces_root` / `skill_libraries_root`（尊重
  `CODA_WORKSPACE_DIR` 等自定义路径）。完整备份在归档里用稳定的逻辑名，
  恢复时按**当前** settings 映射回真实目录，换机器也能落对位置。
- **配置与历史分家**：WebDAV 配置（地址 / 口令 / 定时策略）存 `platform_settings`
  键值表（口令经 `app.security` 加密落库、接口只回掩码，留空 = 不改动）；每次运行的
  结果（状态 / 体积 / 远端文件名 / 失败原因）记 `backup_runs` 表。定时策略两种：
  每 N 小时 / 每天固定时刻（HH:MM 按**服务器本地时间**判断）。
- **模块分工**：`app/backup.py`（编排：配置存取 / 快照 / 打包 / 调度 / 恢复暂存）、
  `app/backup_webdav.py`（叶子工具：只用标准库 + httpx 手写的最小 WebDAV 客户端，
  PUT/GET 大文件流式分块、Digest 认证自动重试、429 限流按 `Retry-After` 等待重试，
  出口过滤由编排层 `egress.wrap_client` 套上）、`api/backup.py`（薄路由层）。
- **恢复是重启生效**：从历史里点「恢复」→ 下载到数据目录 `restore-pending/` → 重启时
  `lifespan` 在 `init_db` **之前**落地（当前库自动保留为 `coda.db.pre-restore.bak`，
  WAL 残留一并清掉）。远端目录会先做规范化（去掉 `..` / 多余斜杠）；解包走
  `tarfile` 的 `data` 过滤器，防路径穿越与链接逃逸。
- 备份**不包含** `secret.key`（加密密钥）：密钥加密的数据恢复后只有用同一份密钥才解得开，
  界面上明确提醒管理员把密钥与备份一同另行保管。

## 9. 已知边界

- CLI 适配器的多轮依赖各工具自身的会话续接；`custom-cli` 若声明不出 `session_path`，
  平台会退化为 transcript 回放。
- `codex exec` 与 `codex exec resume` 认的旗标不一样：`-s/--sandbox`、`-C/--cd` 只挂在 `exec` 上，新版 `exec` 也去掉了 `--full-auto`。适配器按子命令分别表达 —— 沙箱在 `exec` 上用 `-s`、恢复会话时走 `-c sandbox_mode=…`；全自动走 `-c approval_policy=never`。`resume` 这一子命令形式在不同 Codex 版本间也有差异，所以做成了可选策略（app-server 模式下对应 `thread/resume`）。
- 新版 Codex 不再读 `OPENAI_BASE_URL`（内置 provider 拿着它也会直奔 api.openai.com），所以自定义网关
  一律经一个具名 `model_provider` 注入（名字取「自定义供应商名称」，留空用内置名 `coda`）；
  没走网关时（官方默认 / 本机登录态）不注入任何 provider。`wire_api` 也不再由平台下发 ——
  0.4x 起只剩 `responses`、更早的版本默认 `chat`，写死任何一边都会在另一边直接报错。
- Codex 默认走「接口模式 = app-server」：`codex app-server --listen stdio://` 是 Codex 自己的
  JSON-RPC 通道（TUI 也用这条），回复按 `item/agentMessage/delta` **逐字**推送，思考走
  `item/reasoning/summaryTextDelta`，用量走 `thread/tokenUsage/updated`。个别不支持 app-server
  的旧版本可在智能体选项里切回「接口模式 = exec」（`codex exec --json` 只在整条消息完成时给一个
  `item.completed`，回复是整段出现的）。
- app-server 是**常驻**内核：适配器只声明第一帧 `initialize`（`Invocation.stdin_hold=True`），
  拿到应答后再用 `AgentRun.send()` 排队 `thread/start`（或 `thread/resume`）与 `turn/start`，
  由执行层统一代写 stdin，并在适配器 `mark_done()` 后关掉 stdin 收工（关不掉则 5 秒后强杀）。
  适配器仍然只生产数据、不碰子进程，取消 / 超时 / 凭据擦除依旧只有一份实现。
- app-server 没有人工确认入口，所以服务端反向请求（命令 / 补丁审批、`requestUserInput`、
  MCP elicitation）一律自动拒绝，并在对话里显式提示——否则该轮会一直等一个不会到来的答复。
- Codex 默认把 OTEL 指标导出到它的分析后端，连不上时会在**退出前**干等满 10 秒
  （表现为「回复完还要等一会儿才结束」）。适配器用 `-c otel.metrics_exporter="none"` 关掉它；
  要自己接 OTEL 的可以在「额外命令行参数」里再覆盖回来。
- Codex 已支持平台原生登录、登录状态与多账号槽位：登录走 `codex login --device-auth`
  （助手 `codex_login.py` 输出 `AUTH_LINK=` / `DEVICE_CODE=`，成功后把 `auth.json` 存成
  `~/.codex/platform-accounts/` 槽位）；`auth_status()` 只读 `auth.json` 与槽位索引（不联网、不跑 CLI），
  多账号切换把选定槽位字节原样写回 `auth.json`，下次运行物化时生效，正在跑的一轮不换号。
- Antigravity CLI 没有系统提示词旗标，人格统一拼进提示词最前面（`AGENTS.md` 属于用户项目，不写）。
- 工具循环（API harness）的权限模型是「工作目录沙箱」，没有做命令级审批。
- 技能「严格仅分配」只保证**平台注入的技能 == 智能体分配**：内核自带的个别技能（Claude Code 的
  `doctor`）要靠 `skillOverrides` 关闭；工作目录自带的 `.claude/skills` 会被内核直接读取，
  平台只提示、不删除用户文件。
- 技能支持「查看 + 分配 + 导入 / 导出 / 跨内核挂载 + 市场安装 / 卸载」；平台负责编目、分配、
  物化与这些导入 / 导出动作，技能正文仍不在平台内编辑（文件由各内核或用户技能库自己维护）。
- MCP 的「严格仅分配」同样只保证**平台注入的服务器 == 智能体分配**，各内核的隔离强度不一样：
  Claude Code 用 `--strict-mcp-config` 能彻底关掉其它 MCP（工作目录自带的 `.mcp.json` 一律不生效，
  运行时会提示）；Codex 靠改写隔离 `config.toml` 做到；Antigravity CLI 的本地 MCP 配置面
  尚未确认，v1 直接不声明 MCP 支持，避免「写了配置但内核不认」的假隔离。
- 协作域按与对话域相同的「严格仅分配」规则物化技能与 MCP：工单节点可以在协作编排里覆盖默认分配
  （`node.skill_ids` / `node.mcp_ids`），未覆盖时沿用智能体自己的分配；每一步仍然物化进该步骤的
  隔离目录（`collab/execution.py` 的 `prepare_skill_home` / `prepare_mcp_home`）。
- 运行时的安装 / 更新按适配器声明的命令执行（内置 CLI 内核为官方 npm 包）。若某台机器上的
  内核是用别的方式装的（例如发行版包、容器、垫片脚本），平台更新会按声明的包管理器**另装一份**；
  页面会显示当前可执行文件路径供核对，但不会自动识别、也不会去卸载非本平台安装的副本。

## 10. 移动端与 PWA

移动端不是桌面端的「窄屏适配」，而是**另一条物理独立的链接**：`/m/`。

```
frontend/
├── index.html              # 桌面端入口 → /
├── m/index.html            # 移动端入口 → /m/
├── public/m/               # 移动端 PWA 资产（manifest + Service Worker）
├── public/icons/           # 两端口共用的应用图标（由 scripts/gen_icons.py 生成；
│                           #   界面品牌标 components/BrandMark.tsx 直接用这张品牌图）
└── src/
    ├── App.tsx · pages/ · index.css                  # 桌面端
    ├── components/                                   # 两端共用的纯展示组件（Composer · Icons · MessageView…）
    └── mobile/                                       # 移动端（独立页面与样式表）
        ├── main.tsx · MobileApp.tsx · mobile.css
        ├── components/（顶栏 · 左侧抽屉 · 底部弹层）
        └── pages/（对话 · 智能体 · 技能 · MCP · 协作 · 用量 · 凭据 · 网关 · 内核 · 账号 · 设置）
```

- **只共享基础设施，不共享界面**：两端共用 `lib/`（`api` / `types` / `agentStream` / `usage` / `collabDraft`）
  与纯展示组件（`DynamicForm` / `MessageView` / `MarkdownView` / `ConversationThread` /
  `CollabAgentThread` / `Composer` / `Icons`）；页面、路由、样式表各自独立
  （移动端用底部弹层替代桌面端的居中 Modal）。
- **后端只保留一个 SPA 兜底**：`main.py:resolve_spa_target()` 按前缀把深链分派到 `dist/index.html`
  或 `dist/m/index.html`，其余静态文件原样返回；`/assets` 由两端口共享。
  ⚠️ `/api/` 下的漏网请求**不**走这个兜底：`main.py` 明确回 JSON 404（`接口不存在：/api/xxx`）。
  兜底一旦回 HTML，前端 `response.json()` 就会解析失败 —— WebKit 抛出的是与业务无关的
  "The string did not match the expected pattern."（Chromium 又是另一种说法），排查成本极高。
- **接口错误文案不交给浏览器**：`lib/api.ts` 先把响应读成文本再自己 `JSON.parse`：
  空响应体按「没有返回」处理，非 JSON（反向代理的登录页 / 静态兜底）转成中文提示，
  并带上 HTTP 状态与 `Content-Type`，不暴露浏览器方言的解析异常。
- **PWA**：`public/m/manifest.webmanifest`（`scope` 与 `start_url` 都是 `/m/`）+
  `public/m/sw.js`（安装期预缓存入口 HTML 与其引用的构建产物；导航网络优先、离线回落外壳）。
  Service Worker 的作用域只在 `/m/`，且 `/api/`（含 SSE 长连接）永不缓存、一律直连后端——
  离线只保证「界面能打开」，对话仍需联网。
- **改了外壳就要 bump 缓存版本**：`sw.js` 的缓存名带版本号（`coda-m-shell-v2`…），
  动过入口 HTML / 样式表 / 构建产物就 +1 —— 已安装的独立应用才会在下次打开时换掉旧外壳。
  独立应用没有地址栏也没有刷新按钮，因此设置页提供了「更新到最新版本」（`mobile/pwa.ts:refreshShell()`：
  注销 SW、清掉 `coda-m-*` 缓存再重载），作为卡在旧外壳时的自助出口。
- **移动端没有底部 Tab，只有左侧抽屉**：打开就是聊天界面（`/chat` 自动进入最近一次对话，
  一条都没有时给空状态引导），点顶栏左上角的 logo 弹出左侧抽屉
  （`mobile/components/MobileDrawer.tsx`）—— **上半部分是主导航**（对话 / 智能体 / 协作组 / 技能 /
  MCP / 用量，与桌面侧栏同一份菜单），左下角账号菜单里是「设置 / 退出登录」；**下半部分是对话列表**
  （`＋ 新建` 直接选智能体开聊）。
  桌面端左侧栏（`App.tsx` 的 `NAV` + `components/ConversationList.tsx`）现在是**同一份菜单**
  （顺序、命名、行样式都对齐）；「内核管理」与「自定义网关」两边都不占菜单，收在「设置」页里（桌面端是标签页，移动端是配置入口）。
  **「新建对话」的入口在主导航「对话」那一行的行尾，两端都在**（桌面端 `App.tsx` 的 `.nav-item`、
  移动端抽屉的 `.m-drawer-nav-item`）：行尾那枚「＋」是真正的 `<button>`，不塞进 `<a>` 里
  （所以导航行包了一层容器）。**新建的实现各端一份**（桌面端 `components/ConversationList.tsx`、
  移动端抽屉），桌面端两枚入口（导航行尾 + 对话列表标题）共用同一份实现 ——
  桌面端那枚通过 `lib/newConversation.ts` 的广播喊一声，由列表那边统一干活，别在别处再抄一份。
  抽屉由 `MobileApp` 统一持有，任何顶级页面的顶栏默认就是那个 logo 按钮（`MobileTopBar`
  在没有 `onBack` 时自动渲染），子页面仍是返回箭头。
  两端的对话列表项都显示时间：今天只显示 `14:23`，其余显示日期 + 时间（口径统一在 `lib/datetime.ts`）。
  **行首是这条对话的头像**（`components/ConversationAvatar.tsx`）：单聊画一枚；被 @ 召唤过的对话
  按群聊样式把多枚头像叠成一摞（最多 3 枚 + 「+N」）。参与者来自列表接口的 `participants`
  （主场智能体排第一，召唤者按首次出场排；只查一次 `messages.agent_profile_id` 分组，不打 N+1）。
  **列表先按「是否还在回复」分组，再按「最近活动」倒序**：AI 还没回复完的对话（运行表
  `registry` 里还有它的运行）整组压在所有已完成的对话上面，组内按
  `conversations.updated_at` 与最后一条消息时间的较晚者排序 —— 一轮长回复期间用户新开的
  对话不会把还在出字的那条挤下去。前端 `lib/conversations.ts:sortConversationsByRecent`
  用同一口径再兜底排一次（传入 `active_runs` 拼出的运行中 id 集合）—— 刚发过消息的对话立刻置顶。
  手机抽屉里每个对话行右侧的「⋯」是会话级操作（重新生成 / 重置记忆 / 复制工作目录 / 删除）的入口：
  它只把路由 state（`openActions`）交给聊天页，由聊天页弹面板 —— 那几件事要用到消息与会话状态。
  桌面端左侧栏对话行不提供「⋯」：悬停只浮出「✎ 重命名 / 🗑 删除」，清除记忆改用输入框里的
  `/clear` 命令（提交时拦截，调 `resetSession` 后提示，不发送消息）。
- **朗读（语音合成）**：开关在对话页顶栏右上角（原有「⋯ 更多操作」的位置），**默认关闭**，
  开启后新回复会被念出来（`lib/tts.ts`：Markdown 先转纯文本，长文按句读切段排队，新输出打断旧的
  一条；开关存 `localStorage['coda.tts']`，只影响这台设备）。判定「新回复」放在聊天页观察
  `messages` 的效果里，所以另一台设备写入、由 `useAutoRefresh` 拉回来的回复同样会念；iOS 两个坑
  一起处理：首次发声在点开关的手势里 `unlockSpeech()` 解锁，打断旧的一条时 `cancel()` 与 `speak()`
  分开两轮执行。
- **导出对话**：对话页顶栏的导出按钮打开一张导出表单（`components/ConversationExportForm.tsx`，
  两端共用），可选「图片 / Markdown」与「对话内容 / 完整数据（含思考与工具调用）」。图片由
  `lib/shareImage.ts` 把当前对话（标题 + 气泡 + 代码块 + 页脚）用 Canvas 画成长图后直接下载
  （不引第三方依赖；过长时整体降采样，避免撞上 iOS 的画布面积上限）；Markdown 由
  `lib/conversationExport.ts` 按同一份消息数据生成，同样走浏览器本地下载。
- **对话页顶栏只有一行居中的对话名称**：不再显示智能体名与内核 / 会话说明（那是开始聊之前的信息，
  聊起来之后更该知道「这段在说什么」），右边仍是导出与朗读两个按钮；两端的顶栏都是三栏布局，
  标题落在正中，超长自动省略。
- **对话标题自动生成**：新对话的第一句话之后，平台按「设置 → 对话标题」指定的「网关 + 模型」
  直接发一次非流式补全（按网关协议走 OpenAI Chat / Anthropic Messages / Gemini generateContent），
  把首条消息概括成短标题写回（`runtime/titles.py`）。**不启动任何智能体**，因此不碰人格、技能、
  MCP 或内核会话。不指定网关就跟随「默认网关」——默认智能体绑定的网关（一个智能体都没有时
  退到第一个该用户可用的网关 —— 本人 / 官方链路 / 自建内核网关，**不跨用户**）；模型留空
  就用该网关白名单的第一个模型；开关默认开启。它是**尽力而为**
  的后台增强：失败保留首行兜底标题，且只改标题、不动 `updated_at`（换名字不是一次「活动」，
  不该把对话顶到列表最前）。**失败不打扰用户但留痕**：原因与时间写进平台设置
  （`title_last_error*`），显示在「设置 → 对话」里，成功一次就清掉 —— 后台增强也得有自查出口
  （铁律 11）。
- **分组与折叠**：智能体有 `group_name`（旧库自动补空串），智能体页按分组折叠展示（默认展开）；
  技能页按内核折叠（**默认折叠**）。两处都用同一个组件 `components/CollapsibleGroup.tsx` 与
  同一份展开状态 `lib/collapse.ts`，样式在两端各写一份、共享段逐字一致（有守卫测试）。
- **配置在「智能体」页，安装在内核管理**：网关升格为密钥的唯一来源后，「实例配置」这个概念
  取消了 —— 智能体（内核 + 网关 + 模型 + 人格 + 技能）在两端各自的「智能体」页维护，
  适配器选项仍由 `DynamicForm` 渲染；内核只管**本机那份可执行文件**的装 / 升 / 卸。
  **内核管理只有一处**（桌面端「设置 → 内核管理」；移动端「设置 → 内核管理」进独立一页），
  老地址 `/runtimes` 重定向到桌面端那个标签页。
- **桌面端设置页按设置类型分标签页**：系统（主题 / 网络代理） · 桌面 · 账号 · 用户（仅管理员） ·
  对话 · 网关 · 外部 API · 凭据 · 备份 · 内核管理 · 关于（`pages/SettingsPage.tsx` 的 `ALL_TABS`），当前页写在
  `?tab=` 上（刷新、分享链接、老地址重定向都能落到正确的页）。标签栏独占一行（页头只留标题，
  分割线交给标签栏）；标签数量以 `ALL_TABS` 为准，不在文档里写死。
  分页只是分组 —— 各项设置的组件与语义没变，每个组件仍自带标题与说明；**只读信息收进「关于」**
  （只留版本记录，系统信息已剔除）；「内核管理」直接给内核卡片
  （`components/KernelManager.tsx`，点卡片进详情），**不再嵌套一个「运行时」入口 + 适配器清单**。
  概览只在「关于」按需拉一次（进去时拉，不轮询），别的标签页不做无谓请求。
- **「正在运行」随内核进「内核管理」**：任务运行状态与内核安装态同页展示，每 8 秒刷新。
  它要问两处：对话的运行登记在 `runtime.manager.registry`（`GET /api/system/overview`
  的 `active_runs`），协作的岗位与入口对话登记在**协作域自己**的句柄表里
  （`collab/execution.py` 的 `registry` / `chat_registry`）—— 两套表互不相通，所以「内核管理」
  同时取 `overview.active_runs` 与 `GET /api/collab/active-runs` 再合并展示（后者由协作域自己给，
  框架层不反向依赖协作域）。**只查一处就会漏掉另一半正在跑的智能体。**
- **标签页只有一份样式**：`.tabs` / `.tab`（设置 / 技能 / 用量 / 协作导航共用，两端各写一份、
  逐字一致）。形态是**凹槽 + 抬起的选中块**（更高的面 + 外阴影 + 一道细边，选中态前面一颗会亮起的
  品牌色圆点 —— 不选中也占位，切换时文字不会左右跳），带 `:focus-visible` 焦点环与
  `prefers-reduced-motion` 降级；选中态文字用 `--text` 压在面板色上，两种主题都过 WCAG AA。
- **移动端设置页**只留「外观 / 配置 / 备份（仅管理员）/
  版本更新（仅管理员）/ 更多」：运行概览、版本记录这类信息
  看桌面端即可；「版本更新」与桌面端共用 `/api/update/*`（检测 · 更新 · 回滚，后端重启后走
  `mobile/pwa.ts:refreshShell()` 清缓存再重载，避免 PWA 继续吃旧外壳），成员看不到入口。
  「更新到最新版本」（自助清缓存重载）保留在「更多」里 —— 独立应用没有刷新按钮。
  **移动端不跟桌面端的分标签页**：它刻意只留「现在要动的开关」。
- **移动端输入框**：附件下沉成共享模块 `app/attachments.py`（校验 / 落盘 / 拼提示词只有一份）；
  先 `POST /api/conversations/{id}/attachments` 落到对话工作目录的 `attachments/`（内容走 base64，
  省掉 multipart 依赖），发消息时随 `attachments` 一起提交，由 `service.compose_user_content()` 把
  路径写进用户提示词 —— 与内核无关，任何能读工作目录的智能体都自动支持；单个附件上限 8 MB。
  协作聊天走同一套：`POST /api/collab/runs/{id}/attachments` + `engine.prepare_chat()` 的
  `compose_with_attachments()`（只有附件、没有正文也允许）。
  语音走浏览器的 Web Speech API（`lib/speech.ts`，两端共用；不支持时按钮仍显示，点一下给出中文说明），
  只把识别文字填进草稿。
  输入区就是屏幕最下面那一块，只留 6px 收边：token 用量在输入框**下方**（三项单行：缓存命中 /
  输入 / 输出），底部安全区**不照搬** —— iOS 独立应用里安全区 34px，Home 条本身只占 ~13px，
  照搬会在输入框下面空出一截；输入区底色一直铺到屏幕底边。附件 / 语音 / 发送（运行中是停止）
  都是**框内**的图标按钮（线条 SVG，见 `components/Icons.tsx`；emoji 在各系统上大小不一），
  输入框不再有背景提示文字。
  另外，移动端 PWA 的状态栏样式是**系统默认**（`default`，入口 `m/index.html` 声明）：状态栏由
  iOS 自己画、不与页面重叠，`fixed` 外壳贴的可视视口正好从状态栏正下方开始，顶部与底部都
  严丝合缝，**不需要任何视口补偿**。曾经用 `black-translucent`（沉浸式，内容画到状态栏底下），
  但 iOS 26 独立应用在该模式下 fixed / 可视视口比物理屏上下各矮一条状态栏、坐标系整体错位
  （顶部露画布、输入区按钮行掉进看不见的带里），配过的整套补偿（`100lvh` 外壳、
  `src/mobile/viewport.ts` 的 `--vv-*` gap 注入、`kb-open` 退回）随沉浸式一起下线；
  守卫测试 `test_mobile_shell_is_pinned_to_the_visible_viewport` 断言补偿体系与沉浸式
  都不许悄悄回来。
  对话消息从线程**顶部**开始往下排（曾经的「短对话贴输入区」设计 —— 有消息时第一条
  `margin-top: auto` 吃满上方空间 —— 已按用户要求下线，守卫
  `test_mobile_thread_starts_from_the_top`；`.m-thread` 的 `flex: 1 0 0` 是 iOS WebKit
  上大内容把输入区挤出外壳的防御）。
- **输入区只有一份**：`components/Composer.tsx`（受控：草稿 / 附件 / 上传 / 发送都由
  页面给），两端的对话页与协作运行页（含聊天弹层）共用，交互与样式必须完全一致；
  样式段在 `index.css` 与 `mobile.css` 各写一份（桌面端 / 移动端各一段微调），共享那段逐字一致。
- **协作运行页 = 一张协作流程图**：`/m/collab/runs/:id` 主区整屏铺那张可拖动 / 双指缩放的
  分层流程图（`MobileCollabProgress` → `CollabFlowMap`，两端共用同一份组件），时间线与
  「需要你决定」卡片收进整屏对话弹层 —— **点入口智能体节点**才出来（顶栏不放对话按钮），点其他
  岗位开只读岗位会话。**没有「聊天 / 推进」模式切换**（V0.43 移除）：所有消息统一走 `/chat`
  （可带附件），是否推进任务由入口智能体判断 —— 它认为需要推进时在回复末尾附 `chat_advance` 块，
  界面渲染「推进任务」决策卡，用户点选后指令才进 `/messages`；挂起后的续跑走「继续 / 重试」按钮。
  流程图沿用编排画布的视觉语言（点阵底纹 + 正交折线 + 箭头），配色走 `--canvas-*` 主题变量，
  浅色下整张图一起变浅。
- **外观（深色 / 浅色 / 跟随系统）**：两端共用 `lib/theme.ts` —— 模式存在 localStorage 的
  `coda.theme`，**没设置过默认「跟随系统」**（按系统的 `prefers-color-scheme` 决定首屏外观），
  解析结果写在 `<html data-theme>`，`applyTheme()` 同时更新
  `meta[name=theme-color]`（状态栏 / Android 系统导航条这些「原生外壳」跟着换色）。
  移动端状态栏是系统默认样式（`default`，入口声明、深浅主题都不动）：状态栏由 iOS 自己画、
  背景跟随 `theme-color`，不存在沉浸式坐标错位（曾经按主题在 `black-translucent` / `default`
  间切换的逻辑已随沉浸式一起下线）。两个入口 HTML 各有一段等价的内联脚本，在首屏渲染前就把
  主题定下来（否则浅色系统用户每次打开都会先闪一下深色外壳）。两份样式表各自的 `:root` 是
  深色兜底（脚本未执行时用），浅色只是 `[data-theme='light']` 覆盖块（变量 + 少量写死深色的
  装饰），`html` 也铺主题底色 —— 系统预留或回弹露出的那一条才不会跟页面两个色。
  桌面壳的窗口底色与启动页同样按 `nativeTheme` 跟随系统。
- **移动端的取舍**：协作域不提供可视化画布（连线需要精确拖拽，手机上体验很差），
  改在「协作组」详情页用**表单**编排：岗位是卡片、连线是「从谁到谁」的下拉选择；
  两端的字段语义、默认值与中文标签共用 `lib/collabDraft.ts` 一份，校验一律走服务端
  `POST /api/collab/teams/{id}/validate`。
- **外壳钉在可视视口上**：`.m-app` 用 `position: fixed; top/right/bottom/left: 0`，而不是
  `100vh`/`100dvh` 配 `height: 100%` 父链 —— 真机上地址栏与底部工具栏会伸缩，两者高度经常对不齐，
  底栏就会浮起来留一条缝或被工具栏压住。固定定位跟的是可视视口，刘海与 Home 条交给
  `env(safe-area-inset-*)`。PWA（独立应用）也一样：状态栏是系统默认样式（`default`），
  可视视口正好从状态栏正下方开始，外壳顶与底都严丝合缝（守卫测试
  `test_mobile_shell_is_pinned_to_the_visible_viewport` —— 它同时断言沉浸式与视口补偿体系
  不许悄悄回来）。
- **移动端锁定缩放**：移动端采用「固定外壳」布局（顶栏 + 内部滚动区 + 左侧抽屉），随手指缩放会
  让外壳错位，因此入口视口写 `maximum-scale=1.0, user-scalable=no`，并用 `mobile.css` 的
  `touch-action: pan-x pan-y` 兜底（iOS Safari 自 iOS 10 起忽略 `user-scalable=no`，只有
  `touch-action` 真正生效）。因此移动端输入框字号统一 ≥ 16px —— iOS 聚焦小于 16px 的输入框会
  强制放大页面。桌面端不禁用缩放（浏览器缩放是它的无障碍能力）。

---

## 11. 协作流程图实况呈现层

协作进度的主视图是一张**分层流程图**（`components/CollabFlowMap.tsx`，桌面端进度板与
移动端运行页共用同一份组件）：把这次协作画成「谁向谁派活」的节点图，替代早期版本的
等距办公室动画（拟人化 v2 已随动画一起退役，相关底图 / 生成脚本 / 拟人化守卫均已删除）。

### 11.1 视觉与交互

| 元素 | 形态 |
| --- | --- |
| **节点** | 头像 + 昵称 + 状态一行的小卡片；等待中的岗位半透明 |
| **状态徽标** | 头像右上角一枚圆徽标：绿▶=执行中（呼吸）、黄?=等你决定、红!=出错、灰…=等待、绿✓=完成 |
| **连线** | 与编排画布同一套配色（assign 灰紫 / review 青 / rework 黄），回流（打回 / 返工）为虚线 |
| **详情卡** | 点节点弹出：状态、最近动作、跑了几步、在办的工单、跳转该岗位实时对话 |
| **画布** | 点阵底纹 + 拖动平移；桌面端支持滚轮缩放，移动端单指拖动 |

布局优先还原协作组设定画布保存的坐标（`layoutFlowNodesFromCanvas`，原样照搬）；旧图没有
坐标时才用 `lib/collabProgress.ts` 的 `buildFlowRows` 派生「一行一层」（入口领导者独占第一行，
往下每行并排）。有画布坐标时连线复用 `lib/collabRouting.routeEdge`，与设定画布同一套路由，
端口方向 / 避障 / 多条线错开都一致。

**界面只留图本身**：桌面端进度覆盖层（`CollabProgressBoard`）与移动端运行页的流程图区
都不再带标题、状态、完成度或使用说明 —— 「协作进度」开关挂在顶栏，状态徽标与图例
（`.flow-map-legend`）自解释，说明文字与运行摘要（步数 / 工单 / 预算 / token、工单状态计数）
只保留在左栏运行列表与工单看板里。覆盖层没有关闭按钮时由顶栏开关或 Esc 收起。

### 11.2 样式与守卫

- 样式段在 `index.css` 与 `mobile.css` 各写一份（「协作流程图」横幅），共享段逐字一致，
  守卫 `test_mobile_web.py::test_flow_styles_are_identical_on_both_ends`；
- 配色走 `--canvas-*` 主题变量（与编排画布共用），浅色由 `[data-theme='light']` 覆盖，
  不写死深色；
- 状态徽标的呼吸 / 辉光动画在 `prefers-reduced-motion: reduce` 下静默，状态色保留；
- 移动端外壳缓存版本随外壳样式表改动 +1（`public/m/sw.js`），否则已装到主屏的 PWA
  换不到新样式。
