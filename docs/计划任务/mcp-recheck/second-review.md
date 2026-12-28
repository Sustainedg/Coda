# Coda MCP 第二次复审与复现说明

基于 db6c9be 的本地工作区，含尚未跟踪的文件。编号沿用首次《MCP 实施审查与返工清单》。请按场景逐项验收。backend/tests/test_mcp_rework.py 新增的 11 个用例用了另一套编号。保留有用的新增覆盖并更正映射，避免再将不同缺陷归为同一项。

## 当前用户路径

| 原编号 | 本轮结论及位置 | 后续测试必须验证的结果 |
|---|---|---|
| R1 高 | 双端复现。frontend/src/pages/AgentEditPage.tsx:1084、frontend/src/mobile/pages/MobileAgentEditPage.tsx:929 的非空判断仍包裹保存按钮 | 无 MCP 内核移除唯一绑定后，空草稿仍能保存并持久化。测试从点击移除直到刷新 |
| R2 高 | 复现。frontend/src/lib/mcpBindings.ts:1041、1269、1361 与 backend/app/runtime/mcp.py:1366、1434。Codex 切换 Claude Code 尚未保存，预览允许添加旧 SSE，分配写请求未携带或验证目标内核，后端按已保存内核处理 | 新增和改身份要等换核保存成功并重算。保留先解绑入口。并发换核且 mcp_revision 不变时也要复核。继续兼容旧 PUT |
| R3 高 | 主路径通过，失败分支未过。backend/app/runtime/mcp.py:2742–2749、3048、3075–3085。第二次渲染收到 [keep]。当第二次返回 None，测试适配器下旧文件内容仍为 old，ctx 仍有 keep，未阻止启动。当前内置适配器实际触发情况未证实 | 清单和文件一致才允许启动。重渲染失败且存在旧文件应阻止启动，全部剔除也要生成空配置。测试要有预置旧文件、返回 None 和正常渲染对照 |
| R4 中 | 复现。backend/app/runtime/service.py:741–746、818 和 runtime/mcp.py:3021。仅支持 HTTP 的内核，shared_url 返回 None，挂载数 0，提示仍含 bm_search | 准备结果同时决定知识库提示和有效挂载，压缩估算与发送口径一致。对失败及 stdio 回落分别断言 |
| R5 高 | 复现请求。frontend/src/lib/mcpBindings.ts:1303–1327。基线 [A]，本地清空，另一页变更为 [A,C]。409 后再次点保存发出空集合及新版本 2。未实际写用户数据库 | 保留原基线做三方合并，或在明确核对差异前禁止再次全量保存。未确认时不得移除 C。区分业务 409 与版本冲突 |

## 桥接试点

| 原编号 | 本轮结论及位置 | 放行条件 |
|---|---|---|
| R6 高 | 部分修正。backend/app/runtime/mcp_bridge_protocol.py:26、337–375、460–471。2025-03-26 测试客户端经桥调用本地旧 SSE 得到 echo:复审，DELETE 后零会话。本机 codex-cli 0.180.0-alpha.5.1 请求 2025-06-18，仍被拒绝，上游调用数为 0。同进程 HTTP 对照能枚举到 echo | 上下游各自协商版本，未知但格式正确的请求版本按协议协商可用版本。保留不兼容拒绝。实际 CLI 确认发现、调用、续接及取消，未验证保持关闭 |
| R7 高 | 复现。backend/app/runtime/mcp_bridge_protocol.py:102、344、468–471。握手阻塞期间关闭租约，恢复后仍有一个会话且上游未关闭。新测试的过期清理不覆盖这条时序 | 登记在途初始化、原子复核后发布会话，失败或取消时关闭未移交的上游。测试在 connect、初始化通知、发布前分别释放，断言全部清空 |
| R8 高 | 复现。backend/app/agents/builtin/mcp_wire.py:139–155。上游收到了 GET 后迟迟不回响应头，0.1 秒建连期限在 0.55 秒时仍未生效 | 截止时间包含建连、响应头、endpoint 和握手。超时取消后零遗留任务，不影响正常长连接 |
| R9 中 | 部分修正。无参上下文默认保守，远端降级。backend/app/runtime/mcp.py:2338–2359 本地仍用 local 代替四项事实，版本和启动模式均为空。harness_mcp.py:177、638 与 mcp_wire.py:110 仅共享帧解析。mcp_bridge.py:248 未传内核网络模式和代理。mcp.py:2862 直接拼异常原文，3097 的受管路径判断只看 required | 缺失版本、续接、回环等证据保持 unknown，验证代理和受管落点，错误统一脱敏，旧 SSE 会话复用同一底层实现。没有观察到真实凭据泄露 |

补充检查发现 backend/app/runtime/mcp_execution.py:298 在 resolve_bindings 阶段过滤掉了停用的共享项，665 行新增的告警逻辑收不到它。使用模拟查询结果经过两个函数后选择数为零且无告警。新测试 test_mcp_rework.py:138 直接构造 McpSelection 跳过了真实筛选。若保留停用项不提示的既有约定，应修正测试和注释的覆盖声明。若要告警，需在归属和可见性确认之后提供诊断。

## 重跑方式

复现文件已随报告放入仓库。请从仓库根目录执行[返工入口的复跑命令](README.md#在仓库根目录复跑)。下方的全量测试统计属于第二轮历史记录。

- observations.txt 记录本次实测。脚本输出观测值，退出 0 仅表示执行完成。下一轮请将上表预期转为仓库的自动断言。
- review.cjs 使用真实 React 面板、标签和 useAgentMcpAssignment，使用 jsdom、模拟 API 和简化的布局组件。R1 点击移除，R2 通过 hook 增加草稿项，R5 通过 hook 清空后点击保存两次。没有使用真实用户数据。独立页面、移动真机和 Service Worker 仍需验收。
- mountcheck.py、edges.py 使用测试适配器核对清单与实际临时文件。reproduce.py 使用知识库夹具和受控握手时序。positive.py 通过 ASGI 测试客户端和模拟租约连接本地旧 SSE 服务。check.py 通过隔离的真机 Codex app-server、回环桥和测试租约核对初始化及枚举。两项对照都未通过真实模型发送 Coda 对话。
- 这些脚本针对本次文件结构。若改名或拆分组件，请同步更新夹具。复审没有改业务代码、配置或实际分配。

本轮独立复跑 bash scripts/test.sh 共 2075 项通过，8 项跳过，2 条警告，前端类型检查通过。前端源码在单独临时目录运行 npm run build 通过，仓库的 dist 未被重写。四项本地传输检查及 git diff --check 通过。
