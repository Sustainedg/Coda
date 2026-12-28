# 多内核 MCP 增量复审

本次在基于 `db6c9be` 的未提交工作区复核。沿用原编号，字母后缀区分补充场景。先修 R4a、R4b、R2a、R7a，再处理试点 R7b。已经通过的原场景继续保留。

## 复验命令

在项目根目录运行以下命令。脚本复用仓库测试隔离引导，只创建临时数据库，无需真实模型或桥接开关。当前五项均能复现，退出码为 1。修复后预期为 0。

```bash
backend/.venv/bin/python docs/计划任务/mcp-recheck/followup.py
```

测试使用受控时序和技能分配替身。将场景移入正式测试时，保留实际准备、API 读回和终态断言。代码分层变化后允许调整测试注入位置。

## P1　默认路径

### R4a　重建知识库提示时丢失技能索引

- [技能物化](../../../backend/app/runtime/skills.py#L770) 会调用适配器的 skill_prompt，把索引追加到 ctx.system_prompt。[聊天准备](../../../backend/app/runtime/service.py#L870) 随后重新赋值，覆盖了前面的索引。[协作准备](../../../backend/app/collab/execution.py#L486) 也有相同赋值顺序。
- 实测 OpenAI Harness 已有 1 个技能，物化后能看到 available_skills，最终系统提示中的索引数为 0。即便未启用知识库也会发生。
- 建议把技能物化与提示拼装分开，拿到最终知识库结果后统一组合基础提示和适配器提供的技能块。不要把具体内核或标签写进运行层。压缩估算和实际发送使用同一份最终文本。双测普通聊天与协作，覆盖知识库关闭、回落、失败、成功，索引出现一次，辅助运行不出现。

### R4b　新建隔离目录后恢复了无效会话

- [隔离目录处理](../../../backend/app/runtime/isolation.py) 发现目录为新建时主动清空 ctx.session_id。[压缩后的同步](../../../backend/app/runtime/service.py#L892) 无条件将 conversation.session_id 写回。
- 实测 Claude Code 对话存有 stale-session，目录尚不存在。提示用户已改为新会话，最终上下文却仍携带 stale-session。这样还会错过后续的历史回放分支。
- 保留物化和压缩任一阶段做出的会话失效决定。测试新建目录、已有目录正常续接、压缩清会话、重生成与召唤，检查最终 ID 及历史回放。

### R2a　期望内核校验与最终写入之间仍能换核

- [replace_bindings](../../../backend/app/runtime/mcp.py#L1482) 在读取 ORM 对象时检查 expected_type_id。[条件更新](../../../backend/app/runtime/mcp.py#L1521) 只比较归属、版本和删除状态。
- 两个真实 API 请求使用独立数据库会话。Claude Code 分配旧 SSE 的 PUT 通过前置检查后暂停。PATCH 换成 Codex，返回 200 且 mcp_revision 仍为 0。恢复旧 PUT，返回 200。新 GET 读到 Codex 已绑定该服务。
- 写请求带期望内核时在同一条条件 UPDATE 中核对 type_id，未命中返回 409，事务回滚。无该字段的旧请求保持兼容。分别覆盖换核先完成和两次提交交错的情况。独立 GET 断言已换成 Codex、未增加旧绑定。

### R7a　准备完成后、启动前中止仍有消息停在 streaming

- [prepare_run 的本地准备](../../../backend/app/runtime/service.py#L926) 已提交助手占位消息。[abort_prepared](../../../backend/app/runtime/service.py#L658) 释放了登记和受管资源，未补写数据库终态。OpenAI Harness 和 Claude Code 两组均在独立会话读到 streaming。
- 建议复用后台执行失败时的终态处理，按本轮消息及运行标识限定更新，避免覆盖已经完成的回复。区分失败和取消，重生成保留原回复。同步核对记录网关 revoke_run 的回收，重复中止应幂等。覆盖 IM 提交失败、调度失败和用户取消。

## P2　桥接试点

### R7b　已关闭租约标识长期累积

[BridgeProtocolState](../../../backend/app/runtime/mcp_bridge_protocol.py#L197) 每次 close_lease 都将标识放入 _closed_leases，close_all 也没有释放这些标识。隔离测试关闭 1000 个不同 ID 后，会话与在途任务均为 0，标识仍有 1000 个。建议将拒绝新请求的状态绑定到租约对象，等在途任务和会话释放后回收状态。保留握手与发布互斥，避免旧请求重新发布。此问题只影响使用桥接的长驻进程。

## 已有进展与验证边界

- R1、R2、R5 原 React 场景通过。双端空草稿仍有保存按钮，换核草稿新增被阻止，409 后重试保留新增 C。临时库单独验证解绑最后一项后 GET 为空。尚未实机走查移动端离线与更新。
- R3 正常重渲染与旧文件残留保护通过。R4 原始的知识库未挂载时提示消失。R7 握手期间释放后返回 403，上游关闭且无会话。R8 等待响应头超时有效。
- R6 本机 macOS 的 codex-cli 0.180.0-alpha.5.1 用 2025-06-18 握手，直连和桥接都枚举到 echo。另用临时 HOME、测试租约、真实 RawSseSession 和本地旧 SSE 样例，通过 app-server 建立临时线程调用 mcpServer/tool/call，两条路径均返回 echo:audit-echo。原 check.py 仅负责枚举。尚缺 Coda 真实模型对话、生产租约、续接与真机取消证据。
- R9 共享底层 HTTP、旧 SSE 会话及出口策略已有进展。当前生产未见登记桥接实测结果的调用点。保持真实适配器 unknown，试点暂不放行。
