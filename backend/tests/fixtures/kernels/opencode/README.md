# OpenCode V2 事件样本

本目录存放根据设计稿（`@opencode/cli@2.4.4` 实测字段结构）整理的最小脱敏 NDJSON 样本，供 `test_opencode_adapter.py` 验证解析与多步用量累计。

- `run_events.jsonl`：覆盖 `step_start` / `reasoning`（累积增量） / `tool_use`（成功与失败） / `text`（累积增量） / 双步 `step_finish`（含嵌套 `cache.{read,write}` 与 `cost`）。
- 目标版本真机采集后，请补充采集版本、平台与脱敏元数据。
