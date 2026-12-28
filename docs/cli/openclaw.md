# OpenClaw（`openclaw`）

> 状态：**适配器已实现，真实冒烟待做**。方案、外部事实核对与待实测项见
> [`docs/计划任务/openclaw-接入方案.md`](../计划任务/openclaw-接入方案.md)。

## 1. 运行形态

一轮一进程：`openclaw agent --local`（嵌入式运行时，不连 Gateway、不启动渠道）。

```text
openclaw agent --local --agent coda \
  --session-id <id> --message-file <家>/prompt.txt \
  --json --timeout 0 --thinking <级别> --verbose <on|off>
```

- `--message-file` 传提示词：不碰 argv 长度上限；
- `--timeout 0`：CLI 不做截止，取消 / 超时归运行层（铁律 10）；
- `--json` 只在回合结束给出结果 —— **P0 无流式、无工具事件**（P1 走常驻 Gateway 补）。

## 2. 隔离与配置

| 项 | 做法 |
| --- | --- |
| 隔离家 | `OPENCLAW_HOME` / `OPENCLAW_STATE_DIR` / `OPENCLAW_CONFIG_PATH` + `HOME` / `USERPROFILE` 全部指向 `<对话级家>/openclaw-home` |
| 网关 | `openclaw.json` 每轮重建 `models.providers.coda`（baseUrl 随记录网关变化）；密钥只经 `CODA_OPENCLAW_API_KEY` 环境变量，配置里 `${VAR}` 引用 |
| 人格 | 托管工作区 `SOUL.md`（核心记忆 + 用户偏好 + 人格）、`AGENTS.md`（运行约定）、`IDENTITY.md`；超长按段落截断（`soul_max_chars`） |
| 目录分工 | `agents.entries.coda.workspace` = 托管区（bootstrap / 技能），`cwd` = 对话工作目录（工具真正读写处） |
| 技能 | `SkillMount` 物化到 `<家>/workspace/skills`；`agents.entries.coda.skills` 白名单 + `skills.allowBundled=[]` + `extraDirs=[]`，严格仅分配 |
| MCP | 只写分配到的 `mcp.servers`（stdio / streamable-http / sse）；`mcp.json` 是审计副本，`ctx.mcp_servers` 才是事实；能力声明目前只有配置证据（标未验证），`mounted_names` 上报清洗后的实际键 |
| exec 策略 | `tools.exec.mode` 默认 `deny`（无头环境审批默认拒绝，必须显式选择）；`full` 仅沙箱 |
| 渠道 / 自更新 | `OPENCLAW_SKIP_CHANNELS` / `OPENCLAW_NO_AUTO_UPDATE`（未记录变量，best-effort）+ `OPENCLAW_OFFLINE=1`（官方记录） |

## 3. 会话

- 首轮：从隔离家路径派生稳定 id（`coda-<sha256[:16]>`），同一对话恒定；
- 之后：续接对话 `session_id`；OpenClaw 回报的 `sessionId` 与传入不同时以回报为准写回；
- 平台辅助运行（`auxiliary=True`）：一次性随机 id、无技能 / 无 MCP，不污染主场会话。

## 4. 输出解析

`parse_line` 只缓存 stdout；`AgentRun.finish()` 收尾解析最后一个 JSON 对象（先逐行、再按括号配平截取多行美化输出）。映射：

| OpenClaw | Coda 事件 |
| --- | --- |
| `result.payloads[*].text` / 顶层 `text` | `message.delta`（一次性全文） |
| `sessionId` / `session_id` | `session` |
| `ok:false` / `error`（**exit 0 也可能是失败**） | `error` |
| `media` | `log`（P0 不落盘） |
| `usage` / `meta.agentMeta.usage` | `usage.raw`（形状未确认，`usage_protocol=None`） |

解析失败产出 `error` + stdout 尾部（截断 400 字符），不把整段输出灌进 UI。

## 5. 已知边界（P0）

- 没有流式与工具事件（`capabilities.streaming=False, tools=False`）；
- 没有 `context.usage` / 原生压缩事件（窗口快照按 128k 默认值）；
- 用量账本依赖记录网关，OpenClaw 自身 usage 形状待真实样本；
- 待实测项（M0 spike）：`--local` 下 `--session-id` 不存在时是否自动建会话、`--json` 真实形状、
  `SOUL.md` 注入时机（每轮 vs 新会话首轮）、exec 审批无头行为。
