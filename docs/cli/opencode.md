# OpenCode V2（`opencode`）接入说明

> 实现：`backend/app/agents/builtin/opencode.py`  
> 目标版本：OpenCode V2（`@opencode/cli` `2.x`，不支持 V1 `opencode-ai` `1.x`）  
> 状态：**P0 适配器已落地，已于 Windows + `@opencode/cli@2.7.0` 完成本地 mock 端到端冒烟验证**

---

## 1. 运行形态

- 命令：`opencode run --standalone --format json --agent coda --title <单行标题> --archived --model coda/<model>`
- 提示词经 **stdin** 传递（避免 Windows 命令行长度与换行截断问题）。
- `--standalone` 每轮拉起私有 server，避免与宿主机后台实例端口冲突。
- `--title` 强制单行清洗后传入，避免 OpenCode 额外调用内部 title agent 消耗 token，也避免 `cmd.exe` 截断参数。
- 辅助运行（`ctx.auxiliary=True`）：跳过 `--session` / `--thinking` / `--auto`，`XDG_*` 指向 `{{RUN_DIR}}/aux-xdg/{config,data,state,cache}`，策略拒绝全部外部能力（`tool.use` / `mcp.use` / `skill.use` / `plugin.use`）。

## 2. 隔离与网关

- 隔离家：`opencode-home`（`skill_mount` 与 `mcp_mount` 共用）。
- `XDG_CONFIG_HOME` / `XDG_DATA_HOME` / `XDG_STATE_HOME` / `XDG_CACHE_HOME` 分别指向 `<home>/{config,data,state,cache}`。
- 自定义网关与策略通过 `OPENCODE_CONFIG_CONTENT`（零明文、最高优先级）注入：
  - 密钥仅通过环境变量 `CODA_GATEWAY_API_KEY` 交付；
  - `gateway_api` 支持 `openai-compatible` / `openai-compatible-responses` / `anthropic-compatible`；
  - 未绑定网关、缺少模型/密钥或开启 `gateway_passthrough` 时直接抛中文 `ValueError`。
- 人格正文写入 `<home>/persona.md`（权限 `0o600`），配置内以 `{file:<as_posix>}` 引用（统一正斜杠，防止 Windows 反斜杠破坏 JSON 转义）。禁止把 `{{RUN_DIR}}` 拼进已序列化的 `OPENCODE_CONFIG_CONTENT`。

## 3. 技能与 MCP

- **技能**：
  - `skill_roots()` 仅扫描 OpenCode 自有全局目录 `<config_dir>/skills`，不重复扫描 `~/.claude/skills`；
  - 运行期物化到 `config/opencode/skills`，并用 `OPENCODE_DISABLE_CLAUDE_CODE_SKILLS=1` + `policies.skill.use`（先 `deny *` 再逐项 `allow`）严格仅分配；
  - `skill_invocation_tool_names = ("skill",)` 支撑框架技能用量统计。
- **MCP**：
  - `discover_mcp_servers()` 只读扫描用户全局 `opencode.json` / `opencode.jsonc`；
  - `mcp_mount()` 物化到 `config/opencode/opencode.json`（固定 `codemode: false`、`oauth: false`）；
  - `mcp_mount()`、`McpMount.mounted_names` 与 `policies.mcp.use` 共用 `_server_key_map()` 清洗映射；
  - 必需的 HTTP MCP 使用 `{env:CODA_MCP_BEARER_*}` / `{env:CODA_MCP_HEADER_*}` 实现磁盘零明文，`secret_free_files=True`；
  - 旧 SSE 为 `unsupported`；`identity_supported = ("http",)`（已于 `@opencode/cli@2.7.0` Windows 真机验通 `{env:CODA_MCP_BEARER_0}` 零明文展开并收到受保护 HTTP MCP 工具列表）。

## 4. 用量与上下文窗口

- 协议：`PROTOCOL_OPENCODE`（`"opencode"`），`input` 不含缓存；原始 `output` 不含 `reasoning`，归一化时并回 `output_tokens` 且声明 `reasoning_in_output=True`。
- 多 step 累计：由于运行层对 `usage.raw` 是整字典覆盖，适配器在 `run.state["usage_totals"]` 中累计各步 `tokens` 并每步上报累计快照。
- 单步窗口：`context.usage` 仅用当前单步 `step_finish.part.tokens` 计算。
- 原生压缩：`compaction.auto` 与 `buffer` / `keep.tokens` 对齐平台 `context_limit_tokens` / `context_trigger_tokens`；但 `run --format json` 当前不发送 `session.compacted` 事件，也不上报真实上下文窗口。

## 5. 常见排障

- **x86 无 AVX2 宿主机 `Bus error (exit 135)`**：`@opencode/cli` 默认平台包为 AVX2 构建；`availability()` 会捕获退出码 `135` / `-7` 并提示改用同版本 baseline 二进制。
- **检测到 V1（`1.x`）**：`availability()` 与 `probe()` 会识别主版本 `< 2` 并提示卸载 `opencode-ai`、安装 `@opencode/cli@2.x`。
- **安装注意事项**：`npm install -g @opencode/cli` **禁止加 `--ignore-scripts`**（postinstall 负责复制/下载约 200–270 MB 平台原生二进制）。
## 6. 实测验证记录（`@opencode/cli@2.7.0` · Windows）

- **通过**：
  - `opencode debug paths`：`XDG_CONFIG_HOME` / `XDG_DATA_HOME` / `XDG_STATE_HOME` / `XDG_CACHE_HOME` 与 `OPENCODE_CONFIG_DIR` 均正确落入隔离目录；
  - `{file:<as_posix>}` 人格注入到达系统提示词，`--title` 单行清洗后无额外 title agent 请求；
  - `--model coda/<model>#<variant>` 替代已移除的 `--variant` 旗标；
  - `anthropic-compatible` + `auth_style="bearer"` 已补齐 `Authorization: Bearer {env:CODA_GATEWAY_API_KEY}`；
  - `{env:CODA_MCP_BEARER_0}` 零明文携带 Bearer 完成 `server/discover`、`initialize`、`tools/list`，磁盘与 `OPENCODE_CONFIG_CONTENT` 均不含明文；工作目录诱饵 `forbidden-mcp` 未被连接；
  - `step_finish.part.tokens` 与 `context.usage`（单步 100）实测一致，`--session ses_...` 跨轮续接正常。
- **待后续真实供应商验证**：
  - 真实多步工具循环 + 在线模型账本对账、取消杀进程树、以及 `part.text` 在更大流式响应中的增量形态。
