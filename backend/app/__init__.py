from __future__ import annotations

__version__ = "V0.1.23"

#: 版本记录（最新在前）。版本号只在公开发版时递增，日常提交不动版本号。
#: 版本号采用「V主.次.修订」三段式：V0.1 是首个公开版本，后续修订顺延。
#: 此前的 V0.01–V0.43 为内部迭代编号，不再逐条单列。
VERSION_HISTORY: tuple[dict[str, object], ...] = (
    {
        "version": "V0.1.23",
        "date": "2026-12-31",
        "title": "OpenCode V2 内核接入 · Antigravity 多账号与账号池轮询 · 轨迹调试视图完整度（T01–T09）· CodeBuddy 上下文窗口修复",
        "highlights": (
            "【功能】接入 OpenCode V2 内核适配器（opencode，面向 @opencode/cli 2.x）：一轮一进程 "
            "`run --standalone --format json`、stdin 传提示词、单行 `--title` 与 `--session ses_` "
            "续接；`XDG_*` + `OPENCODE_CONFIG_CONTENT` 零明文注入自定义网关与策略，密钥仅经 "
            "`CODA_GATEWAY_API_KEY` 环境变量交付；人格写 `persona.md` 以 `{file:...}` 引用，"
            "技能与 MCP 严格仅分配、HTTP 独立身份经 `{env:CODA_MCP_BEARER_*}` 实现磁盘零明文；"
            "新增 `PROTOCOL_OPENCODE` 用量归一化与 `step_finish.part.tokens` 单步上下文快照；"
            "识别 V1（opencode-ai 1.x）与无 AVX2 宿主机崩溃，附 Windows 真机冒烟记录与接入文档",
            "【功能】Antigravity CLI 多账号槽位与账号池轮询：新增 `antigravity_accounts.py` "
            "存档 / 切换 / 删除与跨进程文件锁保护，索引只存元数据不含 token；登录助手改用 "
            "`agy login --no-browser` + 隔离临时 HOME（Windows / Linux / macOS 均无需伪终端，"
            "旧版回落 POSIX OOB），存档后凭 `SAVED_ACCOUNT` 激活并自动恢复认证失效停用槽位；"
            "`AntigravityAccountProvider` 为并发运行构造独立 fake-home、附加 `--no-server` "
            "避免多账号误连同一本地 server、运行结束按真 CAS 校验回写刷新 token，账号池模式"
            "关闭临时会话续接改走平台历史回放",
            "【功能】轨迹调试视图完整度（T01–T09）：事件从五类扩到九类（新增 `run_lifecycle` / "
            "`model_output` / `usage_metrics` / `runtime_event`），记录网关在开启调试且内核声明"
            "能力时按 `auto` 自动联动（DeepSeek Harness 纳入网关转发）并如实记录跳过原因；"
            "`context_snapshot` 补齐系统提示词长度 / 哈希 / 限长脱敏正文、生效配置、网关状态、"
            "准备期告警与消息 ID；接口新增 `run_id` / `types` 过滤及 `pruned` / `min_seq` "
            "裁剪提示；前端运行期 1500ms 增量轮询、按 `turn_index` → `run_id` 分组并标注重生成、"
            "多维筛选与关键词搜索、工具调用与结果配对跳转、回跳原消息高亮、结构化 / 原始 JSON "
            "双视图与脱敏导出；无鉴权部署的调试开关改落 `platform_settings`",
            "【修复】CodeBuddy CLI 未上报内核上下文窗口导致「跟随内核」上限长期停在 128K："
            "默认注入 `CBC_SESSION_CONFIG_SYNC=1` 让 `result._meta[\"codebuddy.ai/contextWindow\"]` "
            "上报本会话实际生效窗口，并兼容 `modelUsage.<model>.contextWindow` 回退（按本轮实际"
            "模型优先匹配）；经 `context.window` 事件落库，前端 ContextMeter 改为优先采用运行期"
            "窗口口径",
            "【文档】同步 AGENTS 多账号登录协议、CLI 索引、OpenCode / Antigravity 接入说明、"
            "上下文计量与轨迹调试视图功能文档",
            "【验证】后端定向回归 207 passed（OpenCode / Antigravity 账号槽位与账号池 / 轨迹 / "
            "记录网关 / 适配器；另 3 例本机 Windows 符号链接权限与宿主 Hermes / Qwen 目录相关的"
            "既有用例失败，与本次变动无关）；前端 `tsc --noEmit` 通过；桌面端由 CI 完成双平台"
            "构建与打包版冒烟",
            "【其他】桌面端与网页 / 后端同版本 0.1.23（desktop/package.json 与 package-lock "
            "同步）；安装包由桌面 CI 追加到同一个 v0.1.23 Release（Win x64 与 macOS arm64 / "
            "x64），并刷新滚动 Release desktop-latest；服务端与桌面端产物同步至 Cloudflare R2",
        ),
    },
    {
        "version": "V0.1.22",
        "date": "2026-12-30",
        "title": "Windows 桌面端初始化与启动深度优化（W1–W5）· 直跑只读后端与运行时 Zip 打包",
        "highlights": (
            "【性能】Windows 内嵌运行时瘦身修复：fetch-python / fetch-node 同时兼容 Windows "
            "（Lib/、DLLs/、node_modules/）与 POSIX 目录布局，清理 tcl/tk 与 Tk DLL、include、"
            "stdlib 自带单测、idlelib/turtledemo/distutils 等开发模块及 37 个 *.pdb（释放约 68 MB），"
            "并清理 greenlet 单测与编译头；运行时文件数从 6,400+ 降至约 2,300",
            "【性能】消除后端 yield 后阻塞首包 /api/health：预热、可用性检测、模型目录、IM、备份、"
            "设备探活统一延迟 0.5s 后再拉起；模型目录的 SSL 上下文改用 httpx.create_ssl_context "
            "在工作线程创建；availability 调度器启动先让行 1s，不再与端口监听争抢事件循环",
            "【性能】桌面端直跑只读 resources/app-backend：打包态不再把 55MB 后端代码复制到 "
            "userData/releases/<版本>，安装收尾不再执行 21.6s 的安装期预热；构建期用 afterPack "
            "以 checked-hash 预编译后端与 MCP 脚本（本次 win-unpacked 为 173 个 .pyc），"
            "打包态注入 PYTHONDONTWRITEBYTECODE=1；历史 releases/ 于启动 5s 后先摘指针再安全清理，"
            "保留 CODA_LEGACY_RELEASES_BOOTSTRAP=1 回滚旧布局",
            "【性能】Windows Python 运行时 Zip 打包：纯 Python 标准库 → python311.zip，纯 Python "
            "第三方依赖 → Lib/site-packages/_coda_deps.zip + _coda_deps.pth（ZIP_STORED、checked-hash、"
            "固定时间戳，含二进制或数据文件的包留在磁盘）；check-runtimes 改为真实 import 校验并"
            "兼容 Zip 布局；重复构建按顶层包去重合并，不产生重复条目或残留旧子模块",
            "【功能】启动可观测性与桌面瘦身：桌面壳注入 CODA_SPAWN_TS_MS，backend.log 输出「后端模块"
            "加载完成（距 spawn Xs）」；桌面本机模式默认关闭 /docs、/redoc、/openapi.json（SPA 兜底也"
            "返回 404），可用 CODA_ENABLE_OPENAPI 显式覆盖",
            "【功能】桌面端体感优化：上次连接的远程设备 2.5s 内探活通过即先加载远端 UI，本机后端在"
            "后台异步启动；切回本机 / 打开连接管理器会等待就绪并在失败时明确提示与恢复远端界面，"
            "连接管理器的等待页放在独立窗口、绝不覆盖远端主界面；新增开机自动启动（Windows Run 项 / "
            "macOS 登录项）带 --hidden 静默驻留托盘，设置页「开机自动启动」开关仅安装版可用；再次"
            "启动实例可瞬间唤出已就绪窗口",
            "【修复】未配置 WebDAV 地址时定时备份不再每 60 秒触发必然失败并刷屏；Windows 后端日志"
            "补齐 PYTHONUTF8 / PYTHONIOENCODING，中文不再乱码；Windows 上 0.0.0.0 已占用的端口不再"
            "被误判为空闲（绑定后再连接确认）；远程加载与本机启动同时失败时走致命失败收尾而不是"
            "卡在启动页",
            "【验证】后端定向回归 121 passed（含备份、配置、启动预热、模型目录、架构与文档一致性"
            "守卫）；前端 tsc --noEmit 与 npm run build 通过；桌面端 typecheck / compile 与 "
            "check-runtimes 真实 import 通过；win-unpacked 隔离 user-data 目录冒烟 exit 0（mode=bundled、"
            "无 releases / venv / install.log，日志中文正常），--hidden 启动窗口句柄为 0、再次启动"
            "实例可正常唤出；Scheme C 用打包后 python.exe -m venv 与 venv pip --version 均通过",
            "【其他】桌面端与网页 / 后端同版本 0.1.22（desktop/package.json 与 package-lock 同步）；"
            "安装包由桌面 CI 追加到同一个 v0.1.22 Release（Win x64 与 macOS arm64 / x64），并刷新"
            "滚动 Release desktop-latest；NSIS 安装包真机安装/冷启指标对比随后执行",
        ),
    },
    {
        "version": "V0.1.21",
        "date": "2026-12-29",
        "title": "DeepSeek Harness SDK 化 · 单一用量账本与性能重构 · 多源自更新 · 移除 Basic Memory 捆绑",
        "highlights": (
            "【功能】DeepSeek Harness 切换纯 SDK 双向 JSON-RPC：适配器改为 dsh sdk 常驻 JSON-RPC "
            "状态机（initialize / session/resume / prompt|query / session/wait / shutdown），支持"
            "真实上下文窗口、compaction-basic 原生压缩换算与 /compact 命令；补齐三层插件治理"
            "（硬禁用 / disabled_tools 工具组 / enable_cordis 开关 + auxiliary 精简），技能严格"
            "仅分配并编目包内置技能；修复嵌套 AssistantStreamRecord usage 解析、context.usage "
            "重试窗口快照口径与 /compact 错误 finishReason 处理，metering 补 PROTOCOL_DEEPSEEK "
            "响应形状",
            "【功能】自更新多源分发：默认 github_first —— 先以 3s 总超时 / 1500ms 延迟阈值探测 "
            "GitHub，快速稳定时零 R2 请求，慢 / 超时 / 403 自动切 Cloudflare R2 并冷却 10 分钟；"
            "GitHub 去 403（Web Redirect 302 免 API、REST ETag/304、可选加密 Token、不再打 "
            "tags API）；流式下载加体积 / 低速 / 断流守卫；新增更新配置 API 与加密存储、桌面端"
            "测速回退与三端「更新设置」；发布脚本与桌面 CI 同步 R2，移除 OpenList，保留可选 "
            "Ed25519 签名增强",
            "【功能】移除外部模型 API，用量合账为单一账本并迁入用量页：启动一次性把历史 "
            "messages.usage 回填到 usage_records（source=legacy），overview 只读账本；桶区分 "
            "messages 轮次与 requests 请求数；records/CSV 支持时间 / 智能体 / 空行 / 来源过滤并"
            "补 api_key_id；对话详情新增 usage_summary（排除在途 active_run），双端共用 "
            "mergeConversationUsage；usage.ts 补齐 pi_camel / unknown 口径；下线 "
            "/api/model-gateway 与 /api/api-keys 及设置页「外部 API」标签，账本明细与模型单价"
            "迁入用量页（三视图、竞态守卫、刷新联动）；保留旧库 api_keys 表与 usage_records.origin "
            "/ api_key_id 兼容列",
            "【性能】用量页性能治理：新增 skill_usage_records 轻量索引（随助手消息同事务实时写入、"
            "启动后台幂等回填、外键级联清理；回填完成后只聚合轻量表、不再扫描 messages.parts，"
            "回填前走预筛回退并按 message_id 去重保证结果一致）；总览改标量聚合查询，双端用量页"
            "共用 useUsageOverview 收敛重复请求与竞态；新增 test_usage_performance.py 性能护栏",
            "【功能】移除 Basic Memory 捆绑，Memora 下沉为内置 MCP 与声明式 prompt_notice：删除"
            "后端 knowledge_base / agent_memory / memory_http / memory_settings 与全部 "
            "/api/system/memory/* 路由及旧 memory_* API/schema 字段（保留 agent_profiles 三个"
            "废弃历史兼容列与默认值，旧库可继续写入）；新增 BuiltinServer.prompt_notice，运行层"
            "与估算层只认声明并按最终实际挂载注入，辅助运行与协作 node.mcp_ids 排除不注入，"
            "估算异常降级近似并脱敏记日志；双端「记忆」页极简为「核心记忆 + 用户偏好 + 保存」，"
            "移除设置页「知识库」标签与 MemorySettingsPanel",
            "【改进】放宽技能体积上限：单技能物化上限提升至 200 MB、技能导入压缩包上限提升至 "
            "100 MB，后端适配器 / 运行时 / 技能市场与前端提示同步",
            "【改进】Pi Coding Agent 更名为 Pi Agent（适配器展示名、文档、内核图标 aria-label "
            "与内联 SVG 统一）；新增五份计划任务方案索引（DeepSeek Harness SDK 改造、Windows "
            "桌面端初始化与启动优化、对外 MCP 局域网访问、SaaS SDK API、对话列表项目文件夹展示）",
            "【文档】同步架构、AI 编码规范、AGENTS、功能文档（usage-gateway / 记忆系统 / "
            "external-mcp-server 等）与 docs/README 索引",
            "【验证】后端 pytest 全绿（含用量账本 / 性能护栏、DeepSeek Harness、MCP 与记忆回归、"
            "架构守卫与文档一致性）；前端 tsc --noEmit 与 npm run build 通过；移动端外壳随前端"
            "改动递增 PWA 缓存版本",
            "【其他】桌面端与网页 / 后端同版本 0.1.21（desktop/package.json 与 package-lock "
            "同步）；安装包由桌面 CI 追加到同一个 v0.1.21 Release（Win x64 与 macOS arm64 / "
            "x64），并刷新滚动 Release desktop-latest",
        ),
    },
    {
        "version": "V0.1.20",
        "date": "2026-12-28",
        "title": "MCP 多身份与 Memora 接入 · 对外 MCP Server · 多内核 MCP 路由与桥接",
        "highlights": (
            "【功能】MCP 身份与多凭据体系：新增 mcp_identities / mcp_identity_credentials 两张表"
            "——服务只保存地址，身份保存经核验的外部主体标识，一份身份可保存多枚凭据（同一主体"
            "只留一枚 active、独占身份只允许一个智能体占用，均由条件唯一索引兜底）；mcp_servers "
            "增 auth_mode / auth_schema / binding_policy / endpoint_revision，"
            "agent_mcp_servers 增 identity_id / exclusive，agent_profiles 增 "
            "memory_provider / mcp_revision。老库按 ADDITIVE_COLUMNS 增量补列、不重建库；旧 "
            "mcp_ids 分配照旧可用，旧服务一律按 shared 处理，行为与升级前一致",
            "【功能】MCP 兼容性收敛为唯一判据：新增 "
            "AgentDefinition.mcp_compatibility(transport, auth_mode)，分配、换内核、运行与读模型"
            "共用；默认「无 MCP 能力 = unsupported、独立身份未实测 = unknown」都阻止新增绑定与"
            "运行，只有实测通过的组合（HTTP + Bearer + tools）开放。必需项连接失败 / 协议版本"
            "未验证 / 工具额度被挤占时一律报错并停止模型请求，不降级为告警；执行范围只由后端按"
            "对话归属与场景构造、选择阶段不解密，含密产物按 0700/0600 原子写入并在运行结束 / "
            "取消 / 准备失败时清理",
            "【功能】Memora 知识库接入：新增知识库提供方（basic_memory | memora），一个 Memora "
            "身份可见私有与获授权的共享项目，按轮确认后拼装提示词；新增内置 Memora HTTP 服务与"
            "主体核验器（一次只读项目列表请求、总超时、响应上限与严格校验），补齐首配 / 换址 / "
            "待配置保护；切换知识库需显式确认，隔离旧 Basic Memory 预热与回填；双端记忆页接入"
            "切换确认与影响提示",
            "【功能】对外 MCP Server（Coda 作 Server 的入站 MCP）：新增物理隔离旁路域 "
            "mcp_server/，提供 Streamable HTTP /api/mcp、独立 cmcp_ 令牌（只存 sha256，不接受 "
            "JWT / PAT / 设备令牌 / URL query，桌面本机回环也不豁免）、五视图统一观测投影与只读 "
            "Resources、协作编排，以及 stdio → HTTP 代理（scripts/mcp/coda_mcp_proxy.py）；配套 "
            "/api/mcp-tokens 令牌管理与双端「外部 MCP」管理面板",
            "【功能】四个 CLI 内核补齐 MCP 独立身份（全平台零明文）：Claude Code / Codex / "
            "DeepSeek Harness / CodeBuddy CLI 支持 HTTP + 独立身份，令牌经子进程环境变量"
            "（CODA_MCP_BEARER_n / CODA_MCP_HEADER_i_j）交付、落盘仅占位符；新增 "
            "McpMount.secret_free_files 与 plan_required_http_env，框架仍逐字节扫描明文、发现"
            "泄露立即 409；附 55 项单测与真机冒烟脚本",
            "【功能】多内核 MCP 路由、挂载与双端预览：新增 runtime/mcp_routing.py 纯函数决策"
            "（direct / blocked / bridge），用一个决策入口按「用户归属 · 有效绑定 · 协作覆盖 · "
            "执行范围 · 能力判据」决定每项服务走哪条路径；新增只读批量预览接口与双端共享预览 "
            "hook，换内核前列出受影响服务并区分「保留但本轮不可用 / 切换后移除扫描项 / 需先解绑"
            "身份」。旧 SSE 桥接试点（CODA_MCP_SSE_BRIDGE）默认关闭，只对经验证的旧 SSE 工具"
            "服务开放，关闭时等价于仅原生直连",
            "【功能】运行一致性与路由写时快照：新增 runtime/profile_snapshot.py，编辑智能体内核 / "
            "网关 / 模型前在同一事务为旧对话冻结 route_snapshot——历史对话按当时内核与选项运行、"
            "权限仍用当前关系，换内核不再失忆也不误用新内核选项；主后端运行准备与终态释放收敛，"
            "新增对话轮次完整性回归测试（test_turn_integrity）",
            "【修复】Windows 上多行人格文本经 cmd.exe 被截断，导致 --resume / --mcp-config 等"
            "后续参数静默丢失（表现为同一会话记不住上一条）：人格正文改写进本次运行的临时文件、"
            "argv 只传路径，运行层统一物化 RUN_DIR 占位，经 cmd 的参数先折平换行（V0.1.19 分支"
            "发版时未带上，本次补齐）；本机设备智能体名单与「智能体」页同口径（管理员看全部）",
            "【文档】新增对外 MCP Server 功能文档、MCP 身份与 Memora 接入计划 / 工程实施手册 / "
            "零基础交互演示、多内核 MCP 路由设计与实施手册 / 返工复验清单、四个 CLI 内核 MCP "
            "独立身份方案、SDK 化与 SaaS 多租户架构审查；同步 architecture / ai-coding-standard / "
            "AGENTS / 记忆系统 / 各 CLI 接入文档与 docs/README 索引",
            "【验证】后端 pytest 2198 passed / 8 skipped（含架构守卫、MCP 多身份 / 令牌 / 路由 / "
            "桥接 / 结算 / 事务负例、CLI 身份、Memora 知识库与文档一致性守卫）；前端 tsc --noEmit "
            "与 npm run build 通过；移动端外壳随前端改动保持可用",
            "【其他】桌面端与网页 / 后端同版本 0.1.20（desktop/package.json 与 package-lock "
            "同步）；安装包由桌面 CI 追加到同一个 v0.1.20 Release，并刷新滚动 Release "
            "desktop-latest",
        ),
    },
    {
        "version": "V0.1.19",
        "date": "2026-12-17",
        "title": "Codex 设备码登录 · 多账号槽位 · 内核原色 Logo",
        "highlights": (
            "【功能】Codex 可视化设备码登录：登录助手提取授权链接与配对码，经通用事件交给"
            "桌面端与移动端共用的设备码卡片展示和复制；短期凭据只留内存、任务收尾即清除，"
            "不进日志与任务快照",
            "【功能】Codex 多账号槽位：登录成功后原样保存 auth.json 字节快照，支持账号切换"
            "与删除；索引只存元数据不含 token，槽位文件按 0600 落盘",
            "【改进】OpenClaw / Pi 内核换用原色 Logo；用户头像按身份生成稳定配色；路径展示"
            "兼容反斜杠与根路径",
        ),
    },
    {
        "version": "V0.1.18",
        "date": "2026-12-16",
        "title": "Windows 修复：人格走文件避开 cmd 截断 · 设备智能体口径对齐",
        "highlights": (
            "【修复】Windows 上多行人格文本经 cmd.exe 被截断，导致 --resume / --mcp-config 等"
            "后续参数静默丢失（表现为同一会话记不住上一条）：人格正文改写进本次运行的临时文件，"
            "argv 只传路径（--append-system-prompt-file / --system-prompt-file），并保留换行与缩进；"
            "运行层统一物化 {{RUN_DIR}}，经 cmd 的参数先折平换行",
            "【修复】本机设备的智能体名单（GET /api/devices/{id}/agents）与「智能体」页同口径："
            "管理员看全部；设备令牌一侧仍严格只看归属用户自己的智能体",
            "【修复】测试隔离断言在 Windows 盘符路径下误判（URL 前导斜杠），已修正"
        ),
    },
    {
        "version": "V0.1.17",
        "date": "2026-12-13",
        "title": "双向配对 · 智能体跟着设备走",
        "highlights": (
            "【功能】配对改成**双向**：握手时双方各签一枚令牌，两个方向各管各的 —— "
            "两台设备配好以后，谁发起都行，都能用对方的智能体（执行方把来客也登记成"
            "「可派活的执行端」，反向派活的名额当场就有）",
            "【功能】「新建对话 → ＋配对新设备」加**设备名称**字段：不再清一色显示「本机」 —— "
            "对端看到的是本机的主机名（kim-mbp / office-nas），本地看到的是用户起的名字；"
            "「设置 → 设备」里也能随时改名",
            "【功能】智能体选择**跟着设备走**：选了远程设备就列那台设备上的智能体"
            "（对话页「换智能体」、新建对话、侧栏挑选器都是），点名要哪一个就由那台机器跑它；"
            "远端智能体名单由对面自己给（只含归属用户自己的）",
            "【修复】设备令牌的方向不再搞反：自己出示给对端的那枚，不能拿来向自己发起执行"
        ),
    },
    {
        "version": "V0.1.16",
        "date": "2026-12-13",
        "title": "桌面端可被远端连接 · 局域网访问闸门",
        "highlights": (
            "【功能】桌面端新增「允许局域网访问」开关（连接管理器窗口 →「允许局域网访问」，"
            "重启应用生效）：打开后本机后端额外监听 0.0.0.0，远端 Coda 就能用"
            "「本机地址 + 配对码」把对话派发到这台电脑执行（跑本机的内核、凭据与工作目录）",
            "【安全】局域网暴露面按路径收窄（backend/app/lan_guard.py）：非回环来源只放行"
            "设备域的少量接口（/api/devices/info、/api/devices/pair、/api/devices/runs 与"
            "取消、探活），登录 / 对话 / 凭据这些接口一律 403 ——「开着」不等于"
            "「把整个平台暴露出去」；默认关闭",
            "【修复】桌面端连接远程设备后无法反向控制本机：补齐本机被连接链路"
            "（本机地址 + 一次性配对码 + 远端配对新设备），并修掉配对码提示文案"
        ),
    },
    {
        "version": "V0.1.15",
        "date": "2026-12-13",
        "title": "桌面端连接远程设备 · 设备令牌登录",
        "highlights": (
            "【功能】桌面端「连接远程设备」：填远端地址 + 一次性配对码（或直接粘贴设备令牌）"
            "→ 设备令牌用 Electron safeStorage 加密落盘（userData/desktop-connections.json，"
            "0600）→ 主窗口**直接加载远端 Coda 的 Web UI**（SSE / 附件 / 图片 / 下载全部同源，"
            "不做 API 代理，也就不碰 CORS、预检与版本错位）。入口三个：托盘「连接远程设备…"
            "」「切回本机」、标题栏「设备」按钮、设置→设备；连接管理器是独立窗口（/connect）；"
            "启动时按上次状态自动重连，连不上就回本机（断网不卡在启动页）",
            "【功能】后端：设备令牌（dev_）可作为远端 UI 的登录态 —— auth_deps 认 dev_ 分支，"
            "按 devices 表校验归属用户（吊销即 401「设备连接已失效」），last_seen_at 5 分钟"
            "节流续命；配对码 / 登记远程设备 / PAT / 改口令 / 用户管理一律拒绝设备令牌（403），"
            "不给凭据被横向续命的口子；/api/devices/info 增加 auth_enabled 与 "
            "remote_ui_supported 能力位（远端版本过旧时桌面明确提示升级）",
            "【功能】前端：设置新增「设备」标签 —— 生成一次性配对码（5 分钟有效）、查看与吊销"
            "已授权客户端、查看已登记的远程执行端；远端 401 或断网时显示「设备连接已失效」并"
            "提供重新配对 / 切回本机，而不是把人丢到登录页",
            "【安全】导航守卫只放行本机 origin 与当前激活的远端 origin，其余交系统浏览器；"
            "preload 按 origin 发令牌（本机给一次性会话令牌、当前远端给设备令牌、其它 origin "
            "一律 null）；updates / dataDir 桥仅本机页面暴露；公网地址强制 HTTPS（局域网 / "
            "Tailscale 允许 HTTP）；系统没有密钥环时令牌降级明文（0600）并在界面明确提示",
        ),
    },
    {
        "version": "V0.1.14",
        "date": "2026-12-05",
        "title": "微信个人号接入 · Pi / OpenClaw 内核 · 会话号续接修复",
        "highlights": (
            "【功能】微信个人号（iLink Bot）接入：扫码登录抽成平台无关通用能力"
            "（base.py 声明 qr / QrStart / QrPoll 契约，im/onboarding.py 管会话：TTL "
            "10 分钟、每用户 ≤3、归属校验；im/qr.py 用 segno 渲染 PNG；新增 "
            "POST / GET /api/im/qr/sessions）。收消息走 getupdates 长轮询（游标、"
            "去重、peers LRU），语音用上游 ASR 文本，图片 / 文件 / 视频从 CDN 下载后 "
            "AES-128-ECB 解密成 InboundFile（20MB 上限、域名白名单与扫码 redirect "
            "共用一张表、失败降级成说明文本不丢消息）；发消息走 sendmessage 带 "
            "context_token，-14 / -2 去掉 token 重试一次；含会话级凭据的适配器声明 "
            "runtime_secret，按 {\"enc\": ...} 加密落库。空响应立即返回时固定节流 1 "
            "秒，避免长轮询退化成同步热循环",
            "【功能】微信 IM 运行期间的「正在输入」：经 getconfig 取 typing_ticket"
            "（按用户缓存 24h）后持续 sendtyping 打点；拿不到票据或发送失败都静默"
            "降级，票据失效清缓存、下个节拍重取。协议字段核对自 "
            "@tencent-weixin/openclaw-weixin 2.4.10 源码",
            "【功能】接入 Pi Coding Agent 内核（pi）：JSON 模式、会话续接、隔离家配置、"
            "技能与 MCP 物化、事件解析；新增 pi_camel 用量协议与真实 usage 样本，npm "
            "安装支持 --ignore-scripts；补内核图标、接入文档与适配器 / 用量 / 架构守卫测试",
            "【功能】接入 OpenClaw 内核（openclaw）：openclaw agent --local 一轮一进程，"
            "--session-id 续接（首轮由隔离家路径派生稳定 id，辅助运行用一次性随机 id），"
            "--json 收尾解析兼容 payloads / 顶层两种形态与多行美化输出，ok:false 即使 "
            "exit 0 也报 error。隔离家用 OPENCLAW_HOME / STATE_DIR / CONFIG_PATH + "
            "HOME / USERPROFILE；openclaw.json 每轮重建（provider 用 "
            "${CODA_OPENCLAW_API_KEY} 插值，明文不落盘）；提示词走 --message-file "
            "绕开 ARG_MAX，--timeout 0 把取消 / 超时交给运行层；人格写托管区 SOUL.md / "
            "AGENTS.md / IDENTITY.md，超长按段落截断；技能 / MCP 严格仅分配（白名单 + "
            "allowBundled=[]，exec_mode 默认 deny）。附 21 例适配器测试",
            "【界面】智能体设定页 IM 标签：添加弹窗支持扫码（触屏设备只提示手动填写），"
            "手动凭据收进「兜底」折叠区；ImPlatformField 增加 required 校验",
            "【修复】会话号被 MCP 短配置值误擦导致 --resume 失败：MCP 的 env / header / "
            "URL query 只把像密钥的值纳入擦除名单，CODA_TIMEOUT=60 这类短配置不再参与"
            "子串替换；session_id / kernel_session_id 是标识符不是凭据，scrub 时直接"
            "放行；Claude Code 仅在会话号为合法 UUID 时续接，脏号降级为新会话；补对应"
            "回归测试",
            "【修复】桌面打包冒烟断言：V0.1.13 起本机模式对 127.0.0.1 的无令牌请求按本机 "
            "owner 放行，旧断言仍要求匿名 401，导致 Windows / macOS 打包版冒烟双双失败；"
            "改为带令牌与匿名都必须 200，局域网 401 的边界由后端 test_auth 覆盖，"
            "同步修正桌面说明",
            "【修复】0 会话时无处新建对话：对话页顶栏（唯一的「新建对话」入口）只属于"
            "「已打开的对话」，一条对话都没有时整块不渲染，侧栏提示又指向那个不存在的"
            "按钮 —— 用户在空列表前彻底无路可走。现在侧栏「对话」标题右侧常驻一枚「＋」"
            "（版式对齐协作组的 collab-new-btn），侧栏空状态与对话页空状态各补一个"
            "「＋ 新建对话」按钮；空状态另补错误横幅（原来错误横幅只画在已打开对话的"
            "那一支里，新建失败会点了没反应）",
            "【文档】新增 Pi / OpenClaw 内核接入文档（docs/cli/pi.md、"
            "docs/cli/openclaw.md）与 OpenClaw 接入方案核对稿；同步 docs/README、CLI "
            "索引、用量归一化与内核接入方案相关条目",
            "【验证】后端 pytest 1476 passed / 1 skipped；前端 tsc --noEmit 与 "
            "npm run build 通过；桌面端 typecheck 通过；桌面 CI 双平台构建 + 打包版冒烟",
            "【其他】桌面端与网页 / 后端同版本 0.1.14（desktop/package.json 与 "
            "package-lock 同步）；安装包由桌面 CI 追加到同一个 v0.1.14 Release，并刷新"
            "滚动 Release desktop-latest",
        ),
    },
    {
        "version": "V0.1.13",
        "date": "2026-12-04",
        "title": "WebDAV 备份 · 上下文双层配置 · 桌面端启动加速与免登录",
        "highlights": (
            "【功能】新增管理员 WebDAV 备份与恢复：配置 / 立即备份 / 历史 / 恢复四件套。"
            "config 备份是 SQLite 在线快照，full 备份在快照之外再把用户文件打包成 tar.gz；"
            "上传走统一的 egress 出口过滤，WebDAV 口令经 security 加密落库、接口只回掩码，"
            "留空表示不改动。备份路径全部取自运行时 settings：数据库地址尊重 "
            "CODA_DATABASE_URL，工作目录 / 技能库分别取 workspaces_root / "
            "skill_libraries_root；恢复按当前 settings 映射回真实目录，临时库放在目标库"
            "同目录，避免跨盘 rename 失败。restore-pending 在 init_db 之前落地，旧库保留"
            "为 .bak、WAL 一并清理，重启后生效",
            "【功能】上下文配置双层化：用户级配置之外新增对话级覆盖"
            "（conversations.context_settings_json，按 ADDITIVE_COLUMNS 登记迁移）；"
            "PUT /api/system/context 带 conversation_id 写覆盖、reset=true 清除；"
            "运行与面板统一走 resolve_settings，优先级「对话覆盖 > 用户级」。对话页上下文"
            "计量条显示当前生效值，移动端对话页也接入 ContextMeter",
            "【功能】桌面端启动加速与安装期预热（P0–P3）：P0 把 startup.log / backend.log "
            "落盘并按大小轮转，分阶段埋点，失败弹窗按阶段给出可操作建议；健康检查改为进程"
            "感知，后端退出立即失败而非空转 180 秒，失败后先停后端再弹窗，杜绝僵尸进程。"
            "P1 把技能扫描 / 内置 MCP 播种 / 协作恢复移到 yield 之后的后台串行队列，"
            "/api/health 秒级可用，warmup 状态随健康接口暴露（只加不改）。P2 由 NSIS "
            "customInstall 调用 Coda.exe --prewarm，提前物化后端、校验方案 A、compileall "
            "预编译，失败静默、首启自动补做。P3 打包加固：check-runtimes 深度校验关键包 / "
            "依赖指纹 / wheelhouse，生成 runtime-manifest.json，CODA_OFFLINE=1 可禁止在线 "
            "pip 兜底；后端子进程设置 PYTHONNOUSERSITE=1 并清空 PYTHONHOME / PYTHONPATH，"
            "避免用户级 Python 包污染打包依赖",
            "【功能】待发送队列按消息所属对话保留：切换对话不再清空排队消息，自动发送只挑"
            "当前对话的条目，避免被其他对话排在前面的消息阻塞",
            "【功能】内核管理卡片展示远端最新版本：内核缓存表补 latest 两列（同样按 "
            "ADDITIVE_COLUMNS 登记），列表接口随行返回；scheduler 启动补齐改为异步会话，"
            "不再拖住启动。内核管理页移除「正在运行」板块",
            "【界面】导航与对话列表回正：对话列表回到左侧栏，顶栏左侧改为「新建对话」"
            "气泡＋号（创建期间置灰防连点，确实没有可用对话才真开一条）；侧栏下半部分的"
            "智能体列表移除，智能体统一从智能体页进入。轨迹调试入口换成心电图式脉冲线图标，"
            "协作运行列表版式与对话列表对齐",
            "【界面】设置页重组：「外观 / 网络」合并为「系统」，新增仅管理员可见的「备份」"
            "标签；「关于」移除系统信息；「记忆系统」统一更名为「知识库」，接口错误文案与"
            "安装引导同步调整；移动端设置页补备份入口。换智能体弹窗增加搜索、收窄为窄版式，"
            "登录卡收窄；账号相关文案「口令」统一改为「密码」",
            "【修复】桌面本机模式回环免令牌：desktop_local 且已配置会话令牌时，回环地址"
            "（127.0.0.1）的无令牌请求按本机 owner 放行，浏览器直接打开本机地址免登录；"
            "局域网访问仍返回 401。AuthGate 与 desktop.ts 的免登录判断只看后端 "
            "desktop_local，不再要求页面运行在桌面壳内",
            "【修复】知识库配置读取改为 stale-while-revalidate：过期先返回旧值、后台刷新"
            "后前端静默补拉，后台任务持强引用防 GC；面板不再因为一次刷新失败就整块报错",
            "【文档】新增多份内核接入方案（OpenCode / Pi Coding Agent / QwenPaw 等）与 "
            "OpenAI harness 架构升级方案；桌面说明补充诊断日志、环境变量开关与启动预热",
            "【验证】后端 pytest 1399 passed / 1 skipped；前端 tsc --noEmit 与 npm run build "
            "通过；移动端外壳缓存版本 +1（SHELL_CACHE v158 / ASSET_CACHE v157）",
            "【其他】桌面端与网页 / 后端同版本 0.1.13（desktop/package.json 与 "
            "package-lock 同步）；安装包由桌面 CI 追加到同一个 v0.1.13 Release，并刷新"
            "滚动 Release desktop-latest",
        ),
    },
    {
        "version": "V0.1.12",
        "date": "2026-12-03",
        "title": "Qwen Code CLI 接入 · Windows 盘符图片修复 · 最近路径可删除",
        "highlights": (
            "【功能】新增阿里 Qwen Code CLI 适配器（qwen-cli，可执行文件 qwen，npm 包 "
            "@qwen-code/qwen-code）：流式 JSONL 输出，支持会话续接、原生人格、技能与 MCP；"
            "隔离键是 HOME（Windows 同时设 USERPROFILE），配置目录随之为 <隔离家>/.qwen，"
            "技能、登录凭据与 Auto-Memory 一并按对话隔离。自定义网关写进隔离目录的 "
            "settings.json（modelProviders.openai[0].baseUrl 为基址语义，内核自己追加 "
            "/chat/completions），官方链路走设备码登录",
            "【功能】Qwen 设备码登录助手：标准 OAuth 设备码 + PKCE S256，平台直接请求公开"
            "端点、渲染授权链接二维码并轮询 token；凭据 0600 原子落盘到 oauth_creds.json，"
            "二维码临时文件登录结束即删。WAF 拦截 HTML 响应、authorization_pending / "
            "slow_down / access_denied / 过期五条分支都有可读提示",
            "【功能】Qwen 技能与 MCP 严格仅分配：技能物化到 <隔离家>/.qwen/skills，并用 "
            "skills.disabledLevels 关掉 bundled / project；MCP 写成 mcp.json，再用 "
            "--allowed-mcp-server-names 白名单收窄（内核没有 --strict-mcp-config；未分配"
            "服务器时传哨兵名，挡住用户级 / 项目级配置）",
            "【界面】Qwen Code 进入「新建智能体」内核下拉：真彩 Logo（256×256 WebP）随仓库"
            "发布并内嵌进 kernelLogos；内核管理支持安装 / 更新 / 登录，详情页展示登录态与"
            "凭据到期时间，不需要 API Key",
            "【功能】工作目录面板支持删除最近路径：抽出 lib/recentWorkspaces.ts 统一桌面端与"
            "移动端的「最近用过」口径；本机已被删除的路径，重开面板不再从对话里翻出来；"
            "桌面端胶囊在 hover / focus 时显示删除按钮",
            "【修复】Windows 盘符路径图片不渲染：Markdown 图片放行 D:\\ / D:/ 盘符地址，"
            "绕过 react-markdown 的协议白名单；裸路径兜底识别盘符，避免被当成协议头跳过；"
            "图片降级成文件名时同时按 / 和 \\ 取 basename；同步架构文档的 Windows 路径说明",
            "【文档】Qwen Code CLI 接入文档补充 §8 落地复核（真实事件字段、usage 来源、"
            "设备码响应与 WAF 行为、settings.json 实测）；README / docs/cli/README / "
            "docs/README / Logo 来源清单同步登记",
            "【验证】后端 pytest 1358 passed / 1 skipped（含架构、适配器、设备码登录、"
            "Logo 与文档一致性守卫）；前端 tsc --noEmit 与 npm run build 通过；"
            "移动端外壳构建产物变化，Service Worker 的 SHELL_CACHE / ASSET_CACHE 版本各 +1；"
            "桌面端 typecheck 通过",
            "【其他】桌面端与网页 / 后端同版本 0.1.12（desktop/package.json 与 "
            "package-lock 同步）；安装包由桌面 CI 追加到同一个 v0.1.12 Release，并刷新"
            "滚动 Release desktop-latest",
        ),
    },
    {
        "version": "V0.1.11",
        "date": "2026-12-02",
        "title": "知识库存储位置可迁移 · 消息气泡时间与复制 · 协作工作台窄屏自适应",
        "highlights": (
            "【功能】知识库存储位置大修：Basic Memory 的「本体目录」（config.json / "
            "memory.db / 模型缓存）升级为平台设置项，按「平台设置 → "
            "BASIC_MEMORY_CONFIG_DIR → bm HOME」三级解析，并把最终位置显式传给 config / "
            "project / doctor / MCP / 常驻 HTTP 等全部 bm 子进程，平台与 bm 从此看同一个库；"
            "保存时把存量文件整体复制到新目录（原目录保留），并校验与笔记根目录互不嵌套",
            "【功能】笔记根目录「保存即整库搬迁」：已有项目按 shared/ · agents/<名>/ · "
            "projects/<名>/ 布局整体搬移，平台 shutil.move 真文件 + bm project move 同步 "
            "config.json 与 memory.db 两层记录（entity.file_path 是相对路径，索引无需重建）；"
            "迁移前先收掉常驻 HTTP MCP，避免文件监视器把搬家当成批量删除写进索引；两项目"
            "位置交叉、目标已存在直接拒绝；任一步失败自动回滚（含「文件已搬、记录未改」的"
            "中间态），bm sync 重建的旧位置空壳目录确认为空后清掉",
            "【界面】记忆系统面板的「笔记存储位置」升级为「知识库存储位置」：本体目录 + "
            "笔记根目录两个输入框，迁移前用 confirm 说明影响；移除「已有项目（保持原位）」"
            "区块，storage_view 新增 inside_root / outside_root_count，只对游离在根目录外的"
            "项目兜底展示；PUT /system/memory/storage 改为「出现 = 保存它（空值 = 恢复默认）、"
            "缺省 = 不动」，两个字段独立保存互不影响",
            "【性能】平台设置读取加 30 秒进程内缓存：bm_config_dir() 在每次构造子进程环境、"
            "每次读 config.json 时都要解析本体目录，不缓存则每条请求都会开一次 sqlite 连接；"
            "写入后立即失效缓存，保存后无需重启",
            "【功能】消息气泡新增发送时间与复制：气泡底部常显发送时间（今天只显示时间，跨年"
            "带日期，悬停看精确到秒）；复制按钮按「当前看得见的内容」取值 —— 普通模式复制全部"
            "正文段、只看最终回复时只复制最终回复、用户消息剔除正文末尾的附件内部清单，流式"
            "输出中不提供复制。桌面端悬停 / 键盘聚焦时出现，触屏直接常显；剪贴板逻辑统一收进 "
            "lib/clipboard.ts（navigator.clipboard 优先、execCommand 兜底），MarkdownView 与"
            "轨迹详情一并复用",
            "【功能】「只看最终回复」模式的思考气泡增加运行计时：优先以消息 created_at 为起点，"
            "刷新 / 重连后按运行快照的 elapsed_seconds 反推开始时刻，不会从 0 重新数",
            "【功能】协作编排工作台窄屏自适应：用 ResizeObserver 量工作台自身宽度（不是视口），"
            "低于「属性栏 330 + 画布最小 520」时属性栏从右侧常驻栏折成画布内的底部抽屉，收起"
            "只留一条带当前节点名的把手，选中节点 / 连线时自动展开；收起只隐藏内容不卸载，"
            "选择器与滚动位置保留。宽屏恢复常驻，移除旧的媒体查询硬切规则",
            "【修复】浅色主题按钮语义色被通用样式覆盖：主按钮 hover、已开启图标按钮 hover、"
            "发送 / 停止 / 录音 / 齿轮按钮 :active 会被通用的 --bg-hover 改底（浅色下接近纯白），"
            "出现白字白底；现由各变体把品牌 / 危险底色写回，按下只提亮不换底",
            "【修复】协作组头像堆叠的空态：不再用 🤝 emoji（系统字体缺失会变豆腐块），换成 "
            "Icons.tsx 的线条协作图标；修饰类从 .empty 改为 .team-avatar-stack-empty，避开"
            "全局空状态的 padding 把 40px 头像撑成竖椭圆",
            "【文档】新增两份计划任务文档并登记 docs/README.md：可维护性改进方案（大文件 · "
            "胖 API · 双端逻辑 · 契约自动化，P0–P3 分阶段）与技能市场多源接入方案"
            "（Provider 抽象 · source+ref 复合身份 · 游标分页 · 兼容迁移）",
            "【验证】后端 pytest 1342 passed / 1 skipped（含架构、协作、IM、移动端样式与文档"
            "一致性守卫）；前端 tsc --noEmit 与 npm run build 通过；改了移动端外壳，"
            "Service Worker 的 SHELL_CACHE / ASSET_CACHE 版本各 +1，已添加主屏的 PWA 不会"
            "继续吃旧缓存",
            "【其他】桌面端与网页 / 后端同版本 0.1.11；安装包由桌面 CI 追加到同一个 "
            "v0.1.11 Release，并刷新滚动 Release desktop-latest",
        ),
    },
    {
        "version": "V0.1.10",
        "date": "2026-12-02",
        "title": "桌面端内置 MCP 修复 · scripts/mcp 随包分发",
        "highlights": (
            "【修复】桌面端安装包漏打内置 MCP 脚本：V0.1.9 的安装包只带了 backend/ 与 "
            "frontend/dist/，没有 scripts/mcp/。内置 MCP 的脚本路径按 "
            "「<版本目录>/scripts/mcp/<server>.py」推导，于是图片生成、系统管理、任务进度卡"
            "三个 stdio 服务器在桌面端全部启动失败（ENOENT）——界面仍显示「可用」，"
            "真正调用时工具却不出现。现于 electron-builder 的 extraResources 增加 "
            "`../scripts/mcp → app-backend/scripts/mcp` 映射，首启物化到 "
            "userData/releases/<版本>/scripts/mcp 后路径自然命中；脚本均为标准库实现，"
            "嵌入式 Python 可直接运行",
            "【修复】内置 MCP 脚本缺失不再静默：启动播种时把「内置脚本缺失，请升级或重装"
            "桌面端」写进服务器 note，MCP 详情页直接展示；运行前的参数提示也追加同一条"
            "警告，避免用户在对话里猜「MCP 为什么不干活」。不把 available 置 False —— "
            "该字段的语义是「扫描来源已消失」，误用会显示成来源丢失",
            "【优化】桌面打包守卫：新增测试断言 electron-builder.yml 必须包含 "
            "`../scripts/mcp → app-backend/scripts/mcp` 映射，并校验图片生成 / 系统管理 / "
            "任务进度卡三个脚本真实存在；prepare-backend.mjs 在本地构建前也会检查该目录，"
            "缺文件直接失败而不是产出坏包",
            "【说明】安装路径与数据目录都不影响 MCP 脚本地址：安装路径只决定模板所在的 "
            "resources/app-backend，首启后代码物化到 userData/releases/<版本>/，与安装路径"
            "脱钩；数据目录只改 CODA_DATA_DIR（SQLite / workspaces / secret.key），"
            "releases/、python/、node/ 仍在 userData。MCP 的真实工作目录是对话 workspace，"
            "产物会跟随自定义数据目录",
            "【其他】桌面端与网页 / 后端同版本 0.1.10。V0.1.9 同版本重发不会重新物化"
            "（bootstrap 只看三个标志文件，版本目录已完整就跳过拷贝），因此修复版必须递增"
            "版本号；0.1.9 用户升级到 0.1.10 后内置 MCP 自动恢复，无需手动补脚本",
        ),
    },
    {
        "version": "V0.1.9",
        "date": "2026-12-02",
        "title": "内核管理大修 · 核心记忆与知识库 · 桌面端本机免登录",
        "highlights": (
            "【功能】内核管理大修：支持添加自建 OpenAI 兼容内核（随行自定义网关，密钥仍只经 "
            "security 流转），内置内核与自建内核统一进同一张列表；内核详情独立成页"
            "（/settings/kernels/:runtimeId），概览 · 网络 · 账号 · 维护 · 任务日志分栏展示，"
            "可深链、刷新可恢复，列表卡片只留一行摘要",
            "【功能】内核级网络设置：每个内核可独立选择「跟随全局 / 走代理 / 直连」，同时作用于"
            "安装类命令与运行出口；平台的出口过滤（CODA_EGRESS_MODE）始终优先，直连不能绕过"
            "安全策略。API 内核按该设置建客户端",
            "【功能】模型发现：新增 GET /api/agent-types/{id}/models（只探测不落库），"
            "自定义网关走白名单下拉，官方链路实时获取模型清单；CodeBuddy 解析 --help 的 "
            "Currently supported 列表",
            "【功能】智能体核心记忆：新增「核心记忆」与「用户偏好」两个字段（老库幂等补列），"
            "统一由 app/persona.py 按「核心记忆 → 用户偏好 → 人格 → 凭据说明」拼装，实际注入、"
            "压缩估算、协作节点与上下文接口六个消费点全部收口；桌面端与移动端共用记忆编辑框，"
            "超软上限（4000 字）保存时告警。克隆智能体会带上记忆，PATCH 不再静默清空",
            "【功能】智能体知识库（Basic Memory）：智能体可一键挂载知识库，支持「共享库 / 独立库」"
            "两种模式（共享走常驻 HTTP，独立走 stdio），人格提示词自动附带知识库说明；老部署里"
            "手工分配的 Basic Memory 启动时自动迁移为平台开关",
            "【功能】记忆系统设置面板：封装 bm config list/get/set/unset 与 bm doctor，敏感键只回"
            "掩码、传回掩码即保持原值；bm 未安装时展示「待安装」引导卡，一键 uv tool install "
            "流式回显安装进度，装完自动切回正常面板。配置按前缀自动分组，桌面端「记忆系统」标签"
            "与移动端设置页共用同一份面板",
            "【功能】任务进度卡升级：新增平台内置 MCP 通道（scripts/mcp/task_card_mcp_server.py，"
            "按轮绑定上下文、运行级令牌与 0600 凭据文件），支持围栏 / MCP / 内核快照三种来源，"
            "双写优先级 MCP > 围栏 > 内核；状态改为 pending / in_progress / completed 三态，"
            "completed 终态不可回退。卡片更新会推 task_card 传输层事件，桌面端与移动端运行中"
            "即时刷新；CodeBuddy 的 TaskCreate / TaskUpdate / TaskList 也归一成本轮任务卡",
            "【功能】OpenAI 兼容内核接入 MCP 与技能：实现最小 MCP 客户端（stdio / Streamable "
            "HTTP / 旧 SSE）与技能索引 + read_skill 工具；MCP 的 HTTP / SSE 出口遵循内核网络"
            "设置。辅助性一次性调用跳过 MCP 与技能索引，避免无谓启动开销",
            "【功能】桌面端本机免登录：桌面壳每次启动生成一次性会话令牌，后端认令牌并返回本机"
            " owner（默认最早创建的启用中管理员），老库数据归属不变；前端在壳内隐藏登录页与账号"
            "入口，侧栏底部改为齿轮按钮直达设置。免登录不等于关鉴权：匿名请求仍然 401",
            "【功能】桌面端数据目录可迁移：设置 → 桌面可查看当前目录与来源，并迁移到空目录后"
            "自动重启；Windows 安装向导在「选择安装位置」后新增数据目录页（跳过自动更新 / "
            "静默安装 / 已有配置），配置以 UTF-16LE + BOM 写入，壳侧兼容 UTF-8 与 UTF-16LE，"
            "C 盘空间不足时可换盘",
            "【功能】移动端版本更新：管理员在 /m/ 设置页新增「版本更新」，与桌面端共用 "
            "/api/update/*，支持检测 GitHub Release、一键更新与回滚，SSE 实时回显进度；"
            "更新后轮询 /api/health 确认新版本，再刷新 PWA 外壳缓存，避免独立应用继续吃旧壳",
            "【功能】自动起标题改为网关直连：不再为起标题启动内核与物化技能 / MCP，直接按网关"
            "协议（OpenAI chat/completions、responses、Anthropic messages）发一次补全请求；"
            "配置口径从「智能体 + 模型」改为「网关 + 模型」，默认网关解析不跨用户，失败仍保留"
            "首行兜底标题",
            "【功能】智能体设定页重构：改为左侧导航 + 标签分区（基础信息 · 记忆 · 环境变量 · "
            "技能 · MCP · IM · 统计），桌面端与移动端同一组标签、同一份样式；环境变量独立成页，"
            "凭据草稿支持「引用库中已有 / 顺手新建」；新建智能体从整页路由改为列表页弹窗，"
            "只填基础信息，创建后进设定页完善（老书签 /agents/new 自动重定向）",
            "【功能】职业形象全家福：头像包从人物 / 卡通两类扩到六类（+ 医疗 / 科技 / 商务 / "
            "创意），编号 081~144，共 144 张；空会话中央形象升级为 1254px 高清透明全身照"
            "（public/characters/<编号>/hd-alpha.webp），显示优先级为「自定义上传 > 全身照 > "
            "头像包小图」，加载失败回退头像包",
            "【功能】用量归一化收口：新增 agents/metering.py 做协议优先的 token 归一化，覆盖 "
            "Claude / Codex / OpenAI Chat / Responses / DeepSeek / Gemini；usage 事件拆分为数值"
            "计费 usage 与原始 usage.raw，账本新增 raw_usage / usage_protocol / "
            "normalizer_version / telemetry_source / response_shape / upstream_request_id，"
            "支持跨来源幂等去重",
            "【功能】轨迹补采网关真实报文：记录网关转发层新增 transport=gateway 轨迹，转发前写"
            "请求、响应终态写响应，SSE 解析成事件列表；单事件上限提到 2 MiB、单会话 500 条 / "
            "100 MiB，超限改为结构感知裁剪（保留 messages 结构、裁单条超长字段，兜底摘要仍是"
            "合法 JSON）。补齐 hermes / CodeBuddy / OpenAI Harness / DeepSeek Harness 的能力声明，"
            "官方网关 + API Key 可纳入注入",
            "【功能】工单看板实时化：实时活动卡消费 turn.live 与落库 streaming 行，新增状态"
            "通道条、迷你进度条、可点击子工单卡片；split 摘要逐张点名子工单。配色全部抽成 "
            "--tone-* / --board-* 变量，深浅色各自适配，样式段两端共享且无硬编码色值",
            "【功能】对话输入区改为左右插槽：上下文用量与模型选择从输入区上方挪进输入框内"
            "（左侧齿轮旁 / 右侧语音左边），桌面端与移动端结构一致；协作聊天新增落库回显去重，"
            "时间线剔除纯空白正文与内部任务卡协议块",
            "【修复】新建智能体页永远转圈：新建路由未显式传 creating 状态，页面误以为在加载已有"
            "智能体；改为路由显式传参，老入口一并修正",
            "【修复】Windows 端豆包数据目录与 CodeBuddy 登录提示：豆包 root 后端登录 / 状态探测"
            "降权到非 root 用户，缺 libgcrypt 等运行库时给出可照做的安装提示；CodeBuddy 无系统"
            "密钥环时凭据缓存随隔离目录携带",
            "【修复】测试套件摆脱宿主环境依赖：CI 首跑暴露 10 个「本地绿、CI 红」的环境断言"
            "（依赖本机装有 claude / codex / bm），改为 PATH stub、环境探测 skipif 与「如实反映"
            "本机」的接口断言；新增 tests/db_reset.py，清库必须校验 CODA_TEST_ROOT 与随机令牌，"
            "误清正式库会被直接拒绝",
            "【修复】测试管道收尾：runner 的 stdin / stderr 都有显式收尾、stdout transport 靠 GC "
            "兜底，GC 在事件循环关闭后触发会报 Event loop is closed；新增 _close_pipes() 挂进 "
            "finally，全量测试尾部警告清零。CI 新增 backend-tests.yml 强制全量 pytest，"
            "PR / push 不再只靠本地自觉",
            "【优化】文档体系重组：docs/ 从平铺改为「架构 / 功能文档 / 说明 / 计划任务」四类并建"
            "索引，已落地方案迁入对应分类，未落地方案留在计划任务；新增文档一致性守卫"
            "（三处事件清单 ↔ EventType），AGENTS.md 瘦身只留硬约束与扩展路径",
            "【其他】桌面端与网页 / 后端同版本 0.1.9；PWA 缓存版本随前端改动递增"
            "（shell v155 / assets v154），手机端能拿到新外壳与样式",
        ),
    },
    {
        "version": "V0.1.8",
        "date": "2026-11-26",
        "title": "技能机制升级 · 上下文计量修复 · 头像只留头像包",
        "highlights": (
            "【修复】上下文计量在真实内核上一直没生效：Claude Code 2.1.327 的 "
            "message_start.usage 恒为全 0，真实输入 token 推迟到 message_delta；此前的适配器"
            "按旧版行为跳过 message_delta，于是内核明明报了数、平台却永远拿不到窗口快照，"
            "面板长期只能显示「按内容估算」。现改从 message_delta.usage 取单次请求的输入侧 "
            "token（input + cache_read + cache_creation），Claude Code 与 CodeBuddy 同步修复；"
            "实测同一轮两次请求各报各的（75+14848、232+14848），而 result 是整轮累计"
            "（307+29696），不能混用",
            "【修复】内核原生压缩后的新快照被自己的失效线误杀：压缩发生在轮次中间，"
            "旧逻辑拿 message.created_at（轮次开始时刻）比压缩时刻，必然判定为过期；"
            "估算回落到「按内容估算」时又把内核已折叠的旧历史算了一遍（实测 5000 → 30131，"
            "虚高 6 倍），反过来触发一次多余的平台压缩、清掉 session_id。"
            "新增 messages.context_snapshot_at 记录快照的**采集时刻**，失效判定改比它",
            "【功能】平台上限可跟随内核真实窗口：新增 context.window 事件与 "
            "conversations.context_kernel_window_tokens；Codex 取 tokenUsage.modelContextWindow，"
            "Claude Code 解析 autocompact_state.effective_window（2.1.327 的 -p print 模式"
            "实测不下发，故实际多走兜底值）。ContextSettings 增加 limit_mode：auto 跟随内核、"
            "manual 永远以用户为准；老配置行读作 manual，升级不会悄悄改掉用户设过的上限。"
            "上下文面板新增「跟随内核 / 手动设置」开关与「内核窗口」行",
            "【功能】对接 Claude Code 原生压缩：解析 system/compact_boundary 并上报 "
            "context.compacted（元数据按白名单透传），压缩后让旧快照失效；"
            "智能体配置新增 autocompact（高级）透传 --autocompact",
            "【功能】Codex 接入内核原生压缩通知：新协议 item/completed 的 contextCompaction "
            "条目，以及老版本 thread/compacted 通知（官方标 Deprecated，两个入口都认）",
            "【功能】CodeBuddy 接入 system/compact_boundary（-p 会话执行 /compact 时发出）"
            "与 --autocompact 参数透传（高级配置，留空走内核默认）",
            "【功能】技能机制升级（P3）：物化优先用硬链接（零拷贝，源目录不可写也不影响），"
            "写回前先断链保护原件；新增 manifest 快速路径——本轮分配与上一轮逐字节一致时"
            "直接复用，不再重抄整个 skills 目录；目录符号链接按跟随复制，既保留链接语义也"
            "不丢内容",
            "【功能】跨内核批量挂载与实体聚合：同一本技能只存一份实体，在 .mounts.json 里"
            "登记挂载到多个内核（如 Claude Code 与 Codex 共用），更新一次全体生效；"
            "技能页新增「挂载到全部内核」一键操作，撞名自动跳过并汇报",
            "【功能】技能列表双视图：默认平铺（库技能按实体聚合，避免同一本书重复出现），"
            "可切回按内核分组查看；新增 docs/功能文档/skills-mechanism.md 功能手册",
            "【功能】智能体设定页拆分，信息密度更合理；内核账号支持多账号槽位（登录态可"
            "存档 / 切换 / 删除），技能市场安装改为对全部内核生效，编辑页可直接更换内核",
            "【修复】头像只保留头像包：移除 emoji 快选池与回退逻辑，AgentAvatar 按智能体 id "
            "稳定兜底一张头像包图片；消息、协作、工单、技能等展示统一收口",
            "【修复】移动端底部空白：iOS 独立应用的安全区约 34px，但 Home 指示条本身只占 "
            "~13px，整段照搬会在输入区、弹层脚、抽屉底部留出一截空白。新增 "
            "--home-bar = min(var(--safe-bottom), 13px)，钉在屏幕底边的面统一让开这一条",
            "【修复】macOS 豆包对话报「安全存储不可用」：隔离 HOME 时补链 mssdk；"
            "窄窗侧边栏无法展开：按钮常驻 + 展开时聊天区让位",
            "【优化】新增 docs/功能文档/上下文窗口与自动压缩.md（12 章）：用户视角、两档计量"
            "口径、快照失效规则、平台压缩、上限 auto/manual、逐内核对接矩阵、接口与数据模型、"
            "新内核接入四步法、排错表；并把「实机实测 / 二进制与官方 schema / 尚未实机触发」"
            "三类结论分开标注。三处事件表（architecture.md、ai-coding-standard.md §4.1、"
            "AGENTS.md §3.1）补齐 context.window",
            "【优化】规范审计修正：技能复制改为跟随目录符号链接、内核徽章显示真名、"
            "flattenSkills 注释与实现判据对齐、测试断言收紧",
            "【其他】桌面端与网页/后端同版本 0.1.8；PWA 缓存版本按前端改动 +1"
            "（shell v138 / assets v137）",
        ),
    },
    {
        "version": "V0.1.7",
        "date": "2026-11-24",
        "title": "Antigravity CLI 接入 · 任务进度卡片 · 上下文自动压缩",
        "highlights": (
            "【功能】内置内核由 Gemini CLI 切换为 Antigravity CLI（Google 官方 CLI）：OAuth "
            "账号登录、--conversation 续接、人格拼进提示词；存量 Gemini 智能体按适配器声明的 "
            "legacy_ids 自动迁移，旧官方链路与旧模型名一并清理",
            "【功能】新增双向登录协议：登录命令输出 INPUT_PROMPT= 后界面弹出输入框，授权码经 "
            "POST /runtimes/{id}/login/input 写回登录子进程 stdin；桌面端与移动端共用 LoginInput。"
            "Antigravity 走「打印链接 + 二维码 → 回填授权码」的 OOB 流程",
            "【功能】任务进度卡片：模型输出 task_card 围栏块，运行收尾解析并落 task_cards（只读、"
            "无客户端写入口）；消息正文与 parts 剥离协议块，IM 转发前同样剥掉。对话页顶部任务卡"
            "随进度更新，桌面端与移动端共用同一份样式",
            "【功能】上下文用量与自动压缩：输入框上方新增用量按钮与详情面板；达到阈值时把较早"
            "消息确定性折叠成摘要（原文一条不删），估算与裁剪放线程池执行，不堵事件循环与 SSE；"
            "上限与阈值按用户持久化，新建对话 / 重生成同样走自动压缩",
            "【功能】CodeBuddy 可视化登录与多账号：用 --serve 的本地 HTTP API 做扫码登录"
            "（codebuddy_login.py），会话落盘位置纠正为 Data/Public/auth/*.info；平台侧新增账号"
            "槽位，可登录多个账号并在内核详情里切换 / 删除",
            "【功能】技能重扫以磁盘为准：技能目录确实消失（且技能根还在）才解除 agent_skills "
            "分配并删编目行，同时摘掉用户技能库里失效的 .mounts.json 引用；技能根本身不在"
            "（数据卷没挂上 / 内核配置目录暂不可用）时只把 available 置 False，不动分配。"
            "SkillRescanResult 新增 removed / unassigned，两端技能页同步展示",
            "【优化】协作运行在第一次下发工单时冻结整张编排图：之后改协作组不再返回 409，"
            "已开跑的运行按冻结快照跑完；未开跑的运行仍跟随最新图。入口对话的消息也按同一张"
            "图路由，避免中途改图导致派错人",
            "【优化】对话内容仅本人可见：新增 require_owned_strict（管理员不豁免），对话列表 / "
            "详情 / 消息 / 附件 / 文件 / 轨迹 / 上下文 / 删除全部按 owner 收敛；用量页保留平台"
            "总量，但不再向管理员展示他人对话标题",
            "【优化】SQLite 提交成本与写锁等待：主引擎与轨迹引擎改用 synchronous=NORMAL + "
            "busy_timeout=30s。默认的 FULL 在慢盘（同步盘 / 容器 / 高 I/O）上单次提交能拖到"
            "秒级，而 SQLite 只有一个写者，其它写入排队超时即 database is locked；全量测试"
            "从 27:30 降到 9:15，锁报错归零",
            "【修复】Antigravity 登录抗网络抖动：扫码前先探 token 端点（连不上就在消耗一次性"
            "授权码之前中止）；环境里只有 CODA_INSTALL_PROXY 时自动补成标准代理变量；换 token "
            "遇 EOF / TLS 握手超时自动重跑一轮，invalid_grant 不重试；等待授权码时盯住内核进程，"
            "空行不当作提交",
            "【修复】授权码回显泄露：pty 关闭 ECHO 并在打印前兜底脱敏；Windows 顶层 import pty "
            "导致后端启动即崩；移动端此前无法完成授权码登录；PWA 缓存版本未 +1",
            "【修复】桌面端：内置 Node 的 PATH 指向可执行文件目录（POSIX 为 bin/）；打包前核对"
            "内嵌 Python / Node，缺运行时直接失败，而不是产出「能装能开、一装内核就报未找到命令」"
            "的坏包",
            "【优化】Antigravity 改用官方图标（antigravity.webp，构建期内嵌）",
        ),
    },
    {
        "version": "V0.1.6",
        "date": "2026-11-23",
        "title": "协作路由精确归一 · 对话导出 · 桌面端瘦身",
        "highlights": (
            "【功能】协作路由目标精确归一：assignee / rework_to / 子工单 assignee 先做 "
            "strip + NFKC 清洗，「显示名（key）」括号形式无条件按括号里的真 key 归一，"
            "显示名重名也能正确路由；纯显示名仍只在全图唯一时映射，模糊正则截取刻意不做，"
            "避免静默派错人",
            "【功能】路由拼写错误就地修复：同一 step 内只喂上轮工单、错误原因与合法枚举，"
            "不重发完整历史；修复轮 token 并入本步 usage；编造角色等不可修复错误仍落 BLOCKED",
            "【功能】对话导出升级：对话页顶栏「分享」改为「导出」，支持 图片 / Markdown × "
            "正文 / 完整数据 四种组合，桌面端与移动端共用 ConversationExportForm 与 "
            "buildExportMessages()，下载统一走 lib/download",
            "【功能】对话列表置顶：侧栏先按「运行表里还有运行」分组、组内再按最近活动排序；"
            "后端 active_runs 同时按 owner_id 过滤，避免跨用户看到别人的运行",
            "【功能】协作进度图与设定画布同源：删除 CollabFlowMap 自写的 canvasEdgePath / "
            "inferEdgeSides 与 CANVAS_SCALE，连线统一交给 lib/collabRouting.routeEdge，端口"
            "方向、避障、多线错开全部一致；节点尺寸改为可传参（进度图 132×88 / 画布 "
            "190×92），rework 边画虚线",
            "【功能】工单看板头像跟智能体设定同步：BoardFace 统一 emoji / 头像包 / 自定义图"
            "三字段，改由共享 AgentAvatar 渲染，智能体页换头像后看板同步生效；协作组卡片、"
            "画布交接气泡与运行时间线统一显示真头像",
            "【功能】左侧菜单栏改为线条 SVG 图标：桌面侧栏与移动抽屉共用 NavIcon 映射表，"
            "新增对话 / 智能体 / 协作组 / 技能 / MCP / 用量 6 枚线条图标，颜色走 --nav-icon"
            "（深色 / 浅色各一套），hover 与选中提亮到品牌色；移动端外壳缓存升到 v129 / v128",
            "【功能】外观默认改为「跟随系统」：含桌面窗口底色与启动页；窗口底色提成 "
            "WINDOW_BG 常量 + windowBackgroundColor()，创建窗口与系统深浅色切换共用；"
            "内核版本解析抽出 runtimeVersion.ts，桌面 / 移动内核管理共用",
            "【优化】桌面端安装包瘦身（三层构建期优化，用户侧无感知）：AppImage 下载 "
            "237.3→206.6 MB（-13%）、解压 677→499 MB（-26%）；① 目录剔除 Node 的 "
            "include/ 与 npm 文档、Python 的 tcl/tk / idlelib / lib2to3 等 19 项开发模块；"
            "② afterPack 用 strip --strip-debug 剥掉 22 个运行时二进制的调试段（仅 Linux，"
            "mac/win 自动跳过）；③ Chromium 界面语言包 55 种 → 中英 4 种。ensurepip / pip / "
            "npm 本体 / 离线 wheelhouse 保持原样，兜底链路不受影响",
            "【修复】输入区设置齿轮：齿轮气泡 z-index 60 → 组内 2 并自成堆叠上下文，弹窗"
            "（.modal-backdrop 的 50）打开时整组被盖住；侧栏抬到 z-index:20，账号菜单 / "
            "导航气泡不再被齿轮图标压住；settingsRef 只挂在齿轮 + 气泡容器上，点文本框 / "
            "加号 / 发送都能关闭气泡；禁用按钮加 pointer-events:none；新增 --composer-vscale:"
            "0.85 整体压低 15%，长高上限 160 → 136；补回归守卫测试",
            "【修复】内置 MCP 幽灵记录：内置服务器改名 / 下线后（如 arkswarm-admin → "
            "coda-admin），旧 builtin_key 行播种认领不到、列表照样显示、删除接口又拒绝删——"
            "启动时统一收尾，先断开智能体分配再软删除（deleted_at + enabled=False），"
            "幂等且不误伤当前预设",
            "【修复】events.tool_call 的两个位置参数改为 positional-only：工具入参含 name / "
            "call_id 时不再撞形参报错",
            "【修复】CodeBuddy 未登录提示改写为分步指引，用户能照着一步步完成登录",
            "【修复】应用图标改由生成脚本产出（不再手改 icon.svg），并同步 AGENTS / 架构"
            "文档口径；.coco-scratch/ 加入忽略列表",
        ),
    },
    {
        "version": "V0.1.5",
        "date": "2026-11-22",
        "title": "轨迹调试视图 · CodeBuddy 官方链路 · 图标真彩色化",
        "highlights": (
            "【功能】轨迹调试视图（对话页只读旁路）：用户级「调试模式」开关，权威值在"
            "后端 users.trace_debug、默认关闭，设置页可改、前端无法本地绕过；开启后每轮"
            "采集五类轨迹事件——上下文快照（系统提示词只存长度与哈希、正文不入库，历史"
            "消息按单条 8 KiB / 总量 32 KiB 裁剪）、模型请求、模型响应、工具调用、工具结果",
            "【功能】轨迹采集双路径：API 内核逐请求记录请求体、白名单脱敏的请求头、"
            "状态码、原始 SSE 行（头 128 KiB + 尾 64 KiB）、finish_reason、token 用量、"
            "耗时，多步工具循环按 step 分步记录；CLI 内核记录进程入参（argv 脱敏、stdin、"
            "环境变量键名、工作目录）、双向 JSON-RPC 写回、原始 stdout 与 stderr 尾部、"
            "退出码；子进程内部的真实 HTTP 报文平台不可见，界面明示「不可见环节」，"
            "不伪造、不留白",
            "【功能】轨迹的存储与安全：独立 trace_events 库表与独立写入引擎，与消息落库"
            "彻底解耦，批量落盘、SQLite 锁退避重试，采集失败只告警、绝不影响正常回复与 SSE；"
            "入库前统一脱敏（敏感键掩码、凭据值擦除、内联 base64 / 二进制替换）；单事件 "
            "256 KiB 截断、单会话 2000 条 / 20 MiB 裁剪且始终保留最新轮",
            "【功能】桌面端轨迹抽屉：挂在对话页右侧的只读旁路，按轮分组的时间线、折叠"
            "展开、单条复制、分页加载、可选脱敏的 JSON 导出，全程只有 GET 请求，不碰"
            "对话消息与运行状态",
            "【功能】CodeBuddy CLI 官方链路：新增「官方网络环境」配置项（中国版 / iOA / "
            "专享 / 私有化），仅官方链路注入 CODEBUDDY_INTERNET_ENVIRONMENT；登录态探测"
            "识别 CODEBUDDY_AUTH_TOKEN / CODEBUDDY_API_KEY / apiKeyHelper 与本机凭据缓存，"
            "无登录子命令的内核也展示「已登录 / 未登录 / 未知」",
            "【功能】图标真彩色化：内核 Logo 全系换成真彩色 WebP（logo_style=image，"
            "构建期内嵌、界面按原色显示、进入页面即显示）；IM 平台图标由 emoji 改为随平台"
            "清单下发的 WebP 路径，前端零按 id 映射，加载失败回退文字占位",
            "【功能】协作与头像体验：CEO 消息旁补工单更新卡片（两端样式补齐），决策卡"
            "引用推进（use_advance）落短标记；头像包追加卡通分类（pack-061~080），"
            "画廊按人物 / 卡通分组",
            "【修复】Claude Code 系统提示词快照失效：续接会话（--resume）时内核会重放"
            "第一次请求时拍下的旧快照、无视本轮传入的人格文本，改人格后不生效——注入人格"
            "时自动带 --system-prompt-snapshot off（append 与 replace 两种模式均覆盖），"
            "改人格下一轮立即生效",
            "【修复】CodeBuddy 登录态与站点选择：容器 / 无头环境没有系统密钥环，登录态"
            "随隔离目录丢失——凭据缓存文件（.credentials.json / credentials.json）改为"
            "随隔离目录携带；中国版用户不设站点时请求打到海外站 www.codebuddy.ai 鉴权失败"
            "——新增「官方网络环境」配置项；内核没有 login 子命令时界面仍提供「登录」"
            "按钮、点击必败——去掉假登录入口，只展示登录状态",
            "【修复】API 内核未读取 finish_reason：流式响应的结束原因此前全仓库完全没读、"
            "直接丢弃——补读并记录进轨迹，同时修正 usage 按步累加",
            "【修复】内置 MCP 平台令牌不及时：PAT 签发 / 吊销、改口令、管理员重置口令后"
            "平台令牌未同步更新，内置服务器随即不可用——凭据变更当场补发；编辑内置服务器"
            "改为整轮结算，避免共用令牌哈希互相顶掉",
            "【修复】数据目录判定：默认数据目录不可写时直接启动失败——改为回退到家目录"
            "（显式配置不回退）；.env 里已配置的 CODA_DATA_DIR 被误判为未配置，导致数据"
            "落到非预期位置——修复判定逻辑",
            "【修复】桌面端：Windows 托盘图标改为全彩品牌图，左键唤回窗口、右键菜单去重；"
            "修复 macOS 标题栏脚本因 classList.add 双 token 抛错而整体中断",
            "【修复】自更新检测把发布事故伪装成「没有新版」：最新 Release 是版本号却缺少 "
            "coda.tar.gz 时，界面只显示当前版本、既不报错也不提示——改为抛出明确的"
            "「发布尚未完成」错误，缺什么就说什么；桌面端版本号以后端 __version__ 为准"
            "由测试强制对齐，避免同号发布时 CI 在发布阶段才失败",
        ),
    },
    {
        "version": "V0.1.4",
        "date": "2026-11-21",
        "title": "更名 Coda · 新品牌图 · 协作波次并行 · CodeBuddy / 豆包 / DeepSeek 内核",
        "highlights": (
            "项目更名为 Coda：界面品牌、文档、环境变量前缀（CODA_*）、数据库"
            "（coda.db）、Docker 项目/服务/卷名与发布资产（coda.tar.gz）全部切换；"
            "GitHub 仓库同步更名为 Sustainedg/Coda",
            "新品牌图：网站左上品牌标、应用图标、桌面窗口/安装包/托盘图标同源；"
            "母版位图在 assets/brand/logo.png，适配器新增 logo_style（遮罩 / 原色）",
            "新增 CodeBuddy CLI：stream-json、会话续接、原生系统提示词（append/replace）、"
            "技能与 MCP、工具白/黑名单；自定义网关写入隔离目录的 models.json",
            "新增豆包 CLI：账号型内核，扫码登录；详情页直接显示二维码，登录态探测与"
            "连通性测试可用；HOME 隔离保证只加载分配到的技能",
            "新增 DeepSeek Harness：headless JSON 事件、沙箱权限、技能与 MCP、"
            "AGENTS.md 人格注入",
            "账号型内核登录：适配器声明 login_argv 与 auth_status()，框架按通用 QR_IMAGE "
            "约定推送二维码并在登录后复探；任务列表与重连接口只对管理员开放",
            "协作域：波次并行（默认串行，可按父工单/岗位并行）、节点级技能/MCP 覆盖"
            "（NodeSpec.skill_ids / mcp_ids）、split 支持一次拆多张子工单",
            "对话域：列表/详情带参与者头像并按最近活动排序；桌面端对话行收敛为"
            "重命名/删除，记忆清除统一走 /clear",
            "智能体头像：60 张内置 3D 黏土风头像包 + 头像画廊，展示优先级"
            "自定义上传 > 内置头像包 > emoji；移除旧吉祥物生成管线",
            "协作运行页由等距办公室改为分层流程图（两端共用 CollabFlowMap）；"
            "移动端补 --canvas-* 主题变量、修复抽屉底部安全区重复计算",
            "桌面端：更新统一为完整安装包、整包升级后物化新后端、venv 按 requirements "
            "指纹判断、Windows current 改 junction、构建期预装 Python 依赖、新增更新 IPC",
            "技能库按 slug 单实体 + 多内核引用（.mounts.json），旧布局自动迁移；"
            "修复豆包 Windows PATH、安装向导资源脚本、数据库文件迁移；"
            "PWA 外壳缓存版本 shell v128 / assets v127",
        ),
    },
    {
        "version": "V0.1.3",
        "date": "2026-11-19",
        "title": "@ 召唤临时智能体 · 换智能体不再失忆",
        "highlights": (
            "@ 召唤：在任意对话输入 @ 选择智能体，它只回答这一轮 —— 共享对话历史"
            "（最近几轮最终回复作为前置上下文），不共享主场的会话记忆、技能与 MCP；"
            "技能与 MCP 按召唤者自己的分配物化到一次性隔离目录，同内核也不互相覆盖",
            "召唤轮回复带「✦ 某某 的回答」徽章（消息表加 agent_profile_id 归属列，"
            "老库幂等迁移），桌面端与移动端同步支持；召唤自己 / 不存在 / 他人智能体"
            "分别返回 409 / 422，运行中召唤会明确提示不支持排队",
            "失忆修复：换智能体 / 工作目录、重置记忆或隔离目录重建后的第一轮，"
            "把库里最近几轮最终回复拼进 prompt 作前置上下文（不含工具调用与推理过程），"
            "新内核会话一建立自动恢复原生续接",
            "召唤轮忽略对话级模型（那是为主场网关挑的），用召唤者自己的默认模型",
            "PWA 外壳缓存版本 shell v123 / assets v122",
        ),
    },
    {
        "version": "V0.1.2",
        "date": "2026-11-19",
        "title": "用户技能库隔离 · 技能导入导出 · 容器加固",
        "highlights": (
            "技能库按用户隔离：内核自带 / 宿主机技能全平台共享，导入、市场安装与"
            "跨内核复制都落在各自的技能库，列表 / 详情 / 分配 / 用量 / 删除按归属过滤",
            "技能页支持把技能导出为 zip、导入压缩包、分配给智能体、复制到别的内核；"
            "桌面端与移动端同步支持，管理员可查看全部用户技能库并显示归属",
            "技能市场安装 / 卸载改为操作用户自己的技能库，同名技能互不覆盖",
            "Docker 镜像内直接构建前端，全新 clone 可直接 compose up --build；"
            "entrypoint 增加完整版本标志校验、安全解压、sha256 强校验与临时目录清理",
            "更新器版本比较修复：V0.44 与 V0.44.0 视为同一版本，不再反复提示更新",
            "生图 MCP 的必填参数提示统一为「MCP → 参数」口径",
            "PWA 外壳缓存版本 v121，技能库归属在移动端同样可见",
        ),
    },
    {
        "version": "V0.1.1",
        "date": "2026-11-18",
        "title": "PWA 安全区修复 · 部署加固",
        "highlights": (
            "修复移动端 PWA 顶部空白：theme-color 改用顶栏背景叠在页面底色上的实际色"
            "（深色 #11101b / 浅色 #fefeff），Android standalone 状态栏不再与顶栏色差断层",
            "修复移动端 PWA 底部用量条被 Home 指示条遮挡：.composer 底部 padding 补上 "
            "env(safe-area-inset-bottom)，消耗量统计重新可见",
            "Service Worker 外壳缓存版本 v87 → v88，老客户端下次打开自动更新",
            "版本号改为三段式 V主.次.修订（V0.11 → V0.1.1），此前的两位次版本号不再使用",
            "Docker 空卷首启改用镜像里构建进去的源码，做到「构建什么就运行什么」，"
            "不再用线上旧包覆盖新代码（需要旧行为可设 CODA_FETCH_RELEASE_ON_EMPTY=1）",
            "首启装 Python 依赖时 pip 也走安装期代理，并支持 CODA_PIP_INDEX_URL "
            "指向国内镜像；直连 PyPI 装完要二十多分钟，现在压到十几秒",
            "entrypoint 收紧 pip 重试与超时，网络不通时快速失败并给出可执行的提示，"
            "不再静默卡住启动",
            "内网地址（代理 / 图床 / 生图网关）从仓库模板移出，改用占位符与环境变量注入，"
            "真实地址只留在部署侧配置",
        ),
    },
    {
        "version": "V0.1",
        "date": "2026-11-17",
        "title": "首个公开版本",
        "highlights": (
            "多智能体对话与 SSE 流式运行：内置多种本地 CLI 与 OpenAI 兼容 API 内核适配器，"
            "智能体、对话、消息的完整闭环",
            "技能体系：统一技能编目、按智能体分配、技能市场安装与卸载（腾讯 SkillHub）",
            "协作编排：多智能体工单流、预算护栏、实况办公室视图与 CEO 决策卡",
            "多用户与鉴权：注册登录、owner_id 归属隔离、口令令牌吊销，多用户为默认形态",
            "图片生成与取回：文生图 / 图生图，生成结果回到对话工作目录",
            "用量与可观测：token 构成与排行、系统概览、实时架构视图",
            "版本级自更新：GitHub Release 检测、一键更新与回滚，execv 原地重启",
            "Docker 托管与源码两种部署形态，应用代码与发布目录分离",
        ),
    },
)
