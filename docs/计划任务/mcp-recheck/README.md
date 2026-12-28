# 多内核 MCP 返工与复验入口

> **最新复验**　[followup.py](followup.py)、[lifecycle.py](lifecycle.py)、[transaction.py](transaction.py)（13/13）和 [settlement.py](settlement.py)（9/9）均已通过。[回复保存与跨内核召唤复审](settlement.md)保留修复前的输出。实现和测试入口见[实施手册第 5 节](../mcp-runtime-implementation.md#5-复审增量实现记录)。

**给 DeepSeek 的任务**　按[第一轮原始清单](first-review.md)和[第二轮复审报告](second-review.md)修复下表列出的场景。所有复现文件都在本目录，无需寻找聊天附件、个人目录、会话存储或真实数据库。继续遵循[仓库约定](../../../AGENTS.md)与[实施手册](../mcp-runtime-implementation.md)。

## 如何判断完成

本轮对照基于 `db6c9be` 及工作区未提交的实现。两套用例使用了相同的编号。下文的 **R1–R9** 始终指首轮审查编号。将 [scripts/repro_mcp_rework.py](../../../scripts/repro_mcp_rework.py) 的同名分组记为 **脚本组**。保留这些补充测试。脚本组 9/9 通过时，原始场景的[观测输出](observations.txt)仍与第二轮逐字一致。

| 原编号 | 复现入口与本轮证据 | 交付前必须验证 |
|---|---|---|
| R1 | [review.cjs](review.cjs) 桌面与移动端均出现 `after: false, len: 0, canSave: true` | 不支持 MCP 的内核下移除最后一项仍能保存。实际提交空集合，刷新后仍为空 |
| R2 | [review.cjs](review.cjs) 已保存 Codex，草稿切换 Claude Code 后允许提交旧 SSE | 新增或改身份时，预览与落库使用同一内核。保留先解绑入口，测试并发换核和取消换核 |
| R3 | [mountcheck.py](mountcheck.py) 正常剪枝已通过。脚本组 R2 覆盖此部分。[edges.py](edges.py) 重渲染返回 None 时仍有旧文件和 keep 上下文 | 旧配置可能残留时拒绝启动。正常重渲染、空配置、任务卡二次渲染分别断言实际文件与上下文 |
| R4 | [reproduce.py](reproduce.py) 仅 HTTP 内核在共享知识库不可用时，挂载数为 0，提示仍含 bm_search | 对失败、可回落和正常路径分别检查发送提示、估算及真实挂载。脚本组 R4 只测服务可用性判断 |
| R5 | [review.cjs](review.cjs) 409 后第二次手动保存向版本 2 发送空集合，可能移除他人新增的 C | 保留原基线并合并无冲突修改，或先显示差异让用户确认。验证冲突下不会无意删除 C |
| R6 | [positive.py](positive.py) 使用 2025-03-26 经桥回显成功。[check.py](check.py) 本机 Codex 请求 2025-06-18 被拒，同进程直连可以枚举 echo | 双向协商并检验协议头。用真实 CLI 验证发现、调用、续接与取消。保留脚本组 R6 的旧版兼容和请求校验 |
| R7 | [reproduce.py](reproduce.py) 在握手期间释放租约后仍有一个会话。脚本组 R7 覆盖已过期租约 | 将在途初始化纳入释放范围。取消、关闭、超时后无遗留连接或会话，另一租约不受影响 |
| R8 | [edges.py](edges.py) 接收 GET 后不回响应头，0.1 秒超时到 0.55 秒仍未结束。脚本组 R8 只验证帧解析复用 | 建连、响应头、endpoint 和握手受截止时间约束。正常长连接可持续，超时后释放资源 |
| R9 | 静态审查。默认值和远端判断已改，本地仍以 local 同时设置四项事实。仅共享 SSE 帧解析 | 按执行设备、版本、启动模式核实能力，检查网络代理、受管路径、告警脱敏及底层旧 SSE 会话复用。逐项附证据 |

## 在仓库根目录复跑

先核对已有实现与工作区。以下第一条使用临时目录、测试夹具及本地回环服务。`--codex` 仅为已安装的本地 CLI 添加隔离枚举对照，无需模型账号。缺少 CLI 时记录跳过。第二条独立运行补充测试。

```bash
D=docs/计划任务/mcp-recheck
backend/.venv/bin/python "$D/run.py" --codex
backend/.venv/bin/python scripts/repro_mcp_rework.py
```

前端复现从仓库读取 React、esbuild 和面板源码，使用 jsdom 与模拟 API。若本地没有 jsdom，在临时目录安装测试依赖即可，保持项目依赖文件不变。

```bash
D=docs/计划任务/mcp-recheck
deps="$(mktemp -d)"
npm install --prefix "$deps" --ignore-scripts --no-audit --no-fund --no-save jsdom@30.0.1
NODE_PATH="$deps/node_modules" node "$D/review.cjs"
```

**原始脚本只打印观测值，退出码 0 仅表示脚本跑完。** [observations.txt](observations.txt) 记录缺陷和成功对照，不可用作全部通过的预期快照。修复后若实现改变了组件结构或调用顺序，请把原场景移入正式回归测试，保留业务断言。模拟 API 的请求记录无法证明数据库实际写入，需另做临时库集成验证。

## 提交顺序

1. 先按 R1–R5 修复当前用户路径，再处理 R6–R9。保留现有已通过用例。暂不开放未验证的真实内核，不改用户真实配置。
2. 对每项给出原编号、失败证据、改动位置、正式测试名、复跑结果和未执行原因。脚本组独立汇报。无法复现的并发失败保留首次报错和环境信息，待查明根因再判断关联。
3. 按仓库约定先构建前端，再跑完整回归。分别报告组件测试、双端页面、真实 CLI 和 Coda 实际对话。试点放行仍遵循实施手册 A1–A5 与 B1–B3。

## 本轮补充线索

执行报告还列出了准备完成到启动之间提交失败时的资源释放、框架告警脱敏、桥接配置字段校验、上游业务错误映射、HTTP 取消通知和远端预览。请分别核对实际行为，关联 R7 或 R9，或作为单独问题记录。尤其要检查 IM 等入口准备成功后提交失败的路径。避免将未独立复现的线索直接计为已证实缺陷。

本轮独立运行脚本组得到 9/9。执行下列命令得到 35 项通过，前端类型检查通过。其中包含并发测试文件，本次未复现执行报告所述的偶发失败。该结果不能确定首次失败的根因。

```bash
bash scripts/test.sh -rs --tb=short tests/test_mcp_rework.py tests/test_mcp_bridge_protocol.py tests/test_mcp_races.py tests/test_docs_consistency.py
```
