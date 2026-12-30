# 文档索引

> 本目录按「这份文档回答什么问题」分四类，而不是按写作时间堆平。
> 需要快速定位时先看这里；引用文档时优先用本页给出的路径。

---

## 1. 架构（`架构/`）

讲**系统为什么这样分层、一次运行怎么走、扩展点在哪**。改框架层、加事件、加适配器之前先读。

| 文档 | 回答什么 |
| --- | --- |
| [`architecture.md`](架构/architecture.md) | 一次运行的完整时序、事件协议、适配器契约、数据模型、扩展点、移动端与协作呈现层 |
| [SDK 化与 SaaS 多租户架构审查](架构/sdk-multitenancy-review.md) | 12 项原则的源码对照、身份与数据边界、模板复用、托管前提及验证清单 |
| [`ai-coding-standard.md`](架构/ai-coding-standard.md) | 分层铁律的理由、契约详解、扩展决策树、前端规范、评审清单 |
| [`usage-normalization.md`](架构/usage-normalization.md) | 各协议 token 用量如何归一化、原始留痕、双轨采集与跨来源幂等 |

---

## 2. 功能文档（`功能文档/`）

讲**这个功能是什么、用户看到什么、怎么用、边界在哪**。面向使用者与维护者。

| 文档 | 回答什么 |
| --- | --- |
| [`上下文窗口与自动压缩.md`](功能文档/上下文窗口与自动压缩.md) | 上下文按钮、计量口径、平台压缩、与内核原生压缩的协同 |
| [`usage-gateway.md`](功能文档/usage-gateway.md) | 记录网关、一手账本、外部模型 API、成本与审计 |
| [`任务进度卡.md`](功能文档/任务进度卡.md) | 多步骤任务的进度展示、围栏 / MCP / 内核任务三通道、存储与合并 |
| [`轨迹调试视图.md`](功能文档/轨迹调试视图.md) | 调试开关、五类轨迹事件、网关采集、脱敏、体积裁剪 |
| [`im.md`](功能文档/im.md) | 聊天软件接入：平台、配对、消息路由、出站与安全 |
| [`admin-mcp.md`](功能文档/admin-mcp.md) | 系统管理 MCP：零配置、权限、工具清单 |
| [`skills-mechanism.md`](功能文档/skills-mechanism.md) | 技能编目、分配、物化、用户技能库与技能市场 |
| [`collab-mechanism.md`](功能文档/collab-mechanism.md) | 多智能体协作：概念、工单协议、运行生命周期、API 与前端 |
| [`collab-parallel.md`](功能文档/collab-parallel.md) | 协作波次并行：调度规则、并发安全、失败恢复 |
| [`collab-guide.html`](功能文档/collab-guide.html) | 协作机制图文版（浏览器直接打开） |
| [`记忆系统.md`](功能文档/记忆系统.md) | 核心记忆 / 用户偏好、内置 Memora MCP 与声明式 `prompt_notice`、旧数据兼容 |
| [`device-entry.md`](功能文档/device-entry.md) | 设备入口（执行端）：新建对话先选设备、绑定与转移、配对、远程执行与审计 |
| [`external-mcp-server.md`](功能文档/external-mcp-server.md) | 对外 MCP Server：Streamable HTTP `/api/mcp`、独立 `cmcp_` 令牌、五视图可观测排障、只读 Resources、协作编排与前端令牌管理 |

---

## 3. CLI 接入（`cli/`）

讲**每个 CLI 内核怎么接、记忆与上下文怎么走、技能与 MCP 怎么隔离、边界在哪**。
新增或修改适配器之前先读总览；单个内核的实现细节以对应适配器文件为准。
尚未落地的调研 / 方案也放在这里，标题会明确标注状态。

| 文档 | 回答什么 |
| --- | --- |
| [`cli/README.md`](cli/README.md) | CLI 接入总览：统一契约、记忆 / 上下文 / 技能 / MCP 的公共机制、全部内核对照表 |
| [`claude-code.md`](cli/claude-code.md) | Claude Code：原生人格、CLAUDE.md / 原生记忆、技能、MCP、原生压缩 |
| [`codex.md`](cli/codex.md) | Codex：app-server 常驻协议、AGENTS.md、CODEX_HOME、config.toml、上下文窗口 |
| [`deepseek-harness.md`](cli/deepseek-harness.md) | DeepSeek Harness：纯 `dsh sdk` 双向 JSON-RPC、三层插件治理、原生上下文压缩、AGENTS.md、技能与 MCP |
| [`openai-harness.md`](cli/openai-harness.md) | 进程内 OpenAI 兼容内核：工具循环、技能索引、自研 MCP 客户端、上下文计量 |
| [`antigravity-cli.md`](cli/antigravity-cli.md) | Antigravity CLI：OAuth 登录、会话续接、prompt 注入人格、MCP 边界 |
| [`codebuddy-cli.md`](cli/codebuddy-cli.md) | CodeBuddy CLI：Claude Code 同构协议、models.json 网关、多账号、技能与 MCP |
| [`doubao-cli.md`](cli/doubao-cli.md) | 豆包 CLI：扫码登录、HOME 隔离、设备身份、技能边界、无用量 |
| [`hermes-agent.md`](cli/hermes-agent.md) | Hermes：stream-json、HERMES_HOME、技能归属清单、上下文边界 |
| [`custom-cli.md`](cli/custom-cli.md) | 自定义 CLI：零代码声明命令 / 输出格式 / 会话续接，适合私有内核 |
| [`qwen-code-cli.md`](cli/qwen-code-cli.md) | Qwen Code CLI：HOME / USERPROFILE 隔离、设备码登录、Auto-Memory、技能与 MCP |
| [`pi.md`](cli/pi.md) | Pi Agent：JSON 事件流、`--session-id` 续接、隔离家配置、技能 / MCP、原生压缩 |
| [`minimax-code-cli-plan.md`](cli/minimax-code-cli-plan.md) | MiniMax Code CLI 接入方案（尚未落地）：mcode、数据目录、技能串味与 MCP 缺口 |

---

## 4. 说明（`说明/`）

讲**实现细节、长期约定、验证记录**。不是面向新用户的主线阅读材料。

| 文档 | 回答什么 |
| --- | --- |
| [`context-usage.md`](说明/context-usage.md) | 上下文计量与压缩的实现口径、逐内核对接细节 |
| [`agent-core-memory.md`](说明/agent-core-memory.md) | 平台侧核心记忆 / 用户偏好的实现与注入点 |
| [`desktop.md`](说明/desktop.md) | 桌面版（Electron 壳）的长期约定、更新通道、签名公证、内核安装通道 |
| [`kernel-icon-perf.md`](说明/kernel-icon-perf.md) | 内核图标加载耗时的验证记录与根因 |

---

## 5. 计划任务（`计划任务/`）

只放**尚未完成**的方案与调研。已完成的方案应改写进 `功能文档/` 或 `说明/`，不在这里留痕。

| 文档 | 状态 |
| --- | --- |
| [多内核 MCP 连接路由设计](计划任务/mcp-runtime-routing.md) · [实施手册](计划任务/mcp-runtime-implementation.md) · [DeepSeek 返工入口与复现脚本](计划任务/mcp-recheck/README.md) | 多内核路由、分配与挂载已实现，独立复验通过。旧 SSE 桥接试点默认关闭，生产验证待完成 |
| [MCP 身份与 Memora 接入计划](计划任务/memora-mcp-plan.md) · [工程实施手册](计划任务/memora-mcp-implementation.md) · [零基础交互演示](计划任务/memora-mcp-demo.html) | 设计提案与实施手册（T01–T16 已实施并完成验收；进程内 HTTP 组合已实测，CLI 与远程设备组合未实测保持未开放），源码审查、独立身份与多 Token、原生执行边界及未来网关路径，含交互演练 |
| [`cli-mcp-identity-plan.md`](计划任务/cli-mcp-identity-plan.md) | Claude Code / Codex / DeepSeek Harness / CodeBuddy 四个 CLI 内核补齐 MCP 独立身份（全平台环境变量零落盘方案），已实施：单测通过（`tests/test_mcp_cli_identity.py`），真机端到端冒烟待逐内核实测 |
| [`agent-centric-memory-plan.md`](计划任务/agent-centric-memory-plan.md) | 智能体为核心的记忆方案（记忆目录按智能体切 + 跨内核），待决策 / 实施 |
| [`claude-native-memory-plan.md`](计划任务/claude-native-memory-plan.md) | Claude Code 原生记忆跨会话共享方案，待实施 |
| [`basic-memory-embedding-plan.md`](计划任务/basic-memory-embedding-plan.md) | 历史方案（Basic Memory 捆绑功能已移除，仅作记录）：中文语义检索失效与切换 embedding |
| [`basic-memory-layering-plan.md`](计划任务/basic-memory-layering-plan.md) | 历史方案（Basic Memory 捆绑功能已移除，仅作记录）：用户 / 智能体 / 项目三层隔离 |
| [`collaboration-design.md`](计划任务/collaboration-design.md) | 协作域设计基线；主体已实现，仍有少量打磨项 |
| [`conversation-members.md`](计划任务/conversation-members.md) | 对话成员（多用户共聊 + 成员智能体）方案，待开工 |
| [`desktop-remote-device.md`](计划任务/desktop-remote-device.md) | 桌面端免登录 + 连接远程设备方案：M1（本机免登录、数据目录可迁移）已实现，远程设备待开工 |
| [`skills-versioning-plan.md`](计划任务/skills-versioning-plan.md) | 技能版本管理方案，待开工 |
| [`技能市场多源接入方案.md`](计划任务/技能市场多源接入方案.md) | 技能市场多源（腾讯 SkillHub + ClawHub + GitHub 等）：Provider 抽象、复合身份、游标分页与兼容迁移，待拍板 / 开工 |
| [`openai-harness-mcp-skills-plan.md`](计划任务/openai-harness-mcp-skills-plan.md) | 进程内 OpenAI 兼容内核接入 MCP 与技能：P1–P4 已实现（2026-11-30），文档保留为设计记录 |
| [`openai-harness-architecture-upgrade-plan.md`](计划任务/openai-harness-architecture-upgrade-plan.md) | 进程内 OpenAI 兼容内核运行时升级：指令状态机、统一工具引擎、技能激活/执行、MCP 重试，P0–P3 待开工 |
| [`openclaw-接入方案.md`](计划任务/openclaw-接入方案.md) | OpenClaw 接入：P0 CLI 适配器已实现（隔离家 / 配置合成 / 技能 / MCP / `--json` 收尾解析，2026-12-05）；真实冒烟（M0 spike）与 P1 常驻 Gateway 流式待做 |
| [`统一内容存储设计方案.md`](计划任务/统一内容存储设计方案.md) | 内容库（按 owner 隔离 + 内容寻址）方案，待产品拍板「项目」边界 |
| [统一凭据池与轮询层方案](计划任务/统一凭据池与轮询层方案.md) · [实施手册](计划任务/统一凭据池与轮询层实施手册.md) | 内核级账号池 + 网关级密钥池：拖拽排序、同会话粘性环形 / 新会话队首选号、单账号并发溢出、24h 冻结与解冻回队列、per-run 隔离与 CAS 回写；Phase 1 拆分为 T01–T11 待开工 |
| [`自更新多源架构与R2分发方案.md`](计划任务/自更新多源架构与R2分发方案.md) | 平台自更新多源（GitHub 优先测速 + Cloudflare R2 自适应）：去 API 403、省钱选源、流式下载守卫、配置 API、桌面端/前端/CI 同步与可选签名；T1–T6 已落地，待填 R2 域名与 Secrets |
| [`weixin-ilink-im-plan.md`](计划任务/weixin-ilink-im-plan.md) | 微信个人号 iLink Bot 接入 IM 域：阶段 1（扫码登录 + 文本收发 + runtime_secret）与阶段 2（图片 / 文件 / 视频入站 AES-128-ECB）已落地，阶段 3（typing）待做 |
| [`桌面启动加速与安装期预热方案.md`](计划任务/桌面启动加速与安装期预热方案.md) | 桌面端首次启动慢 / 60 秒超时弹窗：P0 可观测与失败收尾、P1 后端就绪前移、P2 安装期预热、P3 打包加固均已交付（待客户机实测） |
| [`Windows桌面端初始化与启动深度优化方案.md`](计划任务/Windows桌面端初始化与启动深度优化方案.md) | Windows 端安装慢、首启 60s、日常启动 26s 深度治理：W1–W5 已实现（瘦身修复与 `yield` 后解阻塞、直跑只读后端与构建期预编译、Python 运行时 Zip 打包、启动减负埋点、远程优先与开机静默托盘），已通过 Windows 未打包目录冒烟，待 NSIS 安装包真机复测与指标对比 |
| [`可维护性改进方案.md`](计划任务/可维护性改进方案.md) | 大文件 · 胖 API · 双端逻辑 · 契约自动化：P0 立规矩、P1 收逻辑、P2 拆热点，待开工 |
| [`内核分级与跨内核委派治理方案.md`](计划任务/内核分级与跨内核委派治理方案.md) | 第二版提案，待决策。维护分级与召唤修复、网关计量与协作对账、本机单层委派、跨设备单跳准入条件及分批验收 |
| [`对话列表项目文件夹展示方案.md`](计划任务/对话列表项目文件夹展示方案.md) | 方案已拍板待实施：左侧对话列表按项目文件夹展示（普通对话归「默认」、默认仅展开当前夹与「默认」、支持手动拖拽排序、可切平铺视图、项目内直接新建）并剔除主导航「对话」右侧重复「＋」 |
| [`external-mcp-lan-access-plan.md`](计划任务/external-mcp-lan-access-plan.md) | 对外 MCP Server 局域网与外部访问统一方案（桌面端随「允许局域网访问」自动放行 `/api/mcp`、CORS 暴露 `Mcp-Session-Id`、前端多端点展示与配置切换），待开工 |
| [`saas-sdk-api-plan.md`](计划任务/saas-sdk-api-plan.md) | 对外 SaaS SDK 接口与运行时纯底层下沉方案（独立 `/api/v1/*` 旁路域 + `runtime/` 下沉观测投影 / 工作区文件 / 全局外部并发护栏 / 可信访问范围 + 薄 Client SDK，M0–M4），待拍板 / 开工 |
---

## 6. 阅读顺序建议

- **第一次接手**：`AGENTS.md` → `架构/architecture.md` → `架构/ai-coding-standard.md`；
- **改一个功能**：先读对应的 `功能文档/`，再看 `架构/` 里的事件表与扩展点；
- **接一个内核 / 排查 CLI 行为**：先读 `cli/README.md` 的公共机制与能力表，再进对应内核文档；
- **排障**：`功能文档/轨迹调试视图.md` → 对应功能的「排错」章节；
- **写新方案**：放 `计划任务/`；完成后改写并迁入 `功能文档/` 或 `架构/`。

---

## 7. 维护约定

1. **代码是唯一事实来源**。文档与代码冲突时，先改代码或先改文档，别让两边长期不一致。
2. **已完成的计划不留痕**：不写「已实施」「P1 / M2 / S3」「本轮」「待验收」这类过程话术，
   直接按功能 / 架构 / 说明的口吻描述现状。
3. **路径跟着文档走**：移动文档时同步更新 `AGENTS.md`、`README.md`、代码注释与测试
   docstring 里的引用。
4. **新文档先归类**：CLI / 内核接入进 `cli/`（总览 + 每内核一篇），功能进 `功能文档/`，
   架构进 `架构/`，实现细节与长期约定进 `说明/`，未完成方案进 `计划任务/`。
5. **HTML 说明页**（如 `collab-guide.html`）保持单文件、无外部依赖，浏览器直接打开。
