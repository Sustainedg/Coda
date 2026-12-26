# 四个 CLI 内核补齐 MCP 独立身份（Memora）支持方案（全平台零落盘版）

> **目标内核**：Claude Code（`claude-code`）、Codex CLI（`codex`）、DeepSeek Harness（`deepseek-harness`）、CodeBuddy CLI（`codebuddy-cli`）
> **状态**：已实施（`backend/tests/test_mcp_cli_identity.py` 55 项单测通过，`scripts/verify_cli_mcp_identity.py` 冒烟脚本就绪；真机端到端冒烟按 §5.3 / §5.3.1 逐内核实测，尚未执行，见 `docs/计划任务/memora-mcp-implementation.md` §16.4 状态表）
> **关联文档**：`docs/计划任务/memora-mcp-plan.md` · `docs/计划任务/memora-mcp-implementation.md` · `docs/功能文档/记忆系统.md` §7
>
> **已锁定产品决策**：
> 1. **不自动放行工具权限**：Claude Code / CodeBuddy 保持原有权限控制不变（用户选 `bypassPermissions`「跳过全部权限检查」即可自由使用 Memora，也可后续通过权限模式与 `allowed_tools` 精准控制）。
> 2. **全平台（含 Windows）开放**：四个内核**全部统一采用「子进程环境变量交付 + 磁盘零明文」**方案，不把明文令牌写入硬盘文件，彻底绕开 `backend/app/runtime/mcp_secrets.py` 的 POSIX 权限限制，macOS / Linux / Windows 均可开放。
> 3. **严格遵守 `AGENTS.md` 全部铁律**（框架层禁硬编码 `type_id`、适配器叶子层白名单、明文密钥禁入日志/事件/argv/trace、全中文文案与注释）。

---

## 1. 总体架构与方案总览

**结论：完全可行，前端与 API 层零改动，且四个内核共用同一套纯函数契约。**

### 为什么全员走「环境变量交付、磁盘零明文」是最优解？

1. **彻底打通 Windows**：`backend/app/runtime/mcp_secrets.py:write_managed_files` 因 Windows 缺乏 POSIX `0600` 权限位与 `fcntl.flock` 而禁止非 POSIX 落盘含密文件。改由子进程内存环境变量传递令牌后，落盘配置文件**不含任何明文密钥**，天然兼容 macOS / Linux / Windows。
2. **安全性更高**：即使进程被 `kill -9` 强杀、机器断电、或 CLI 自身转储配置日志，硬盘上连一个字符的明文令牌都没有；进程退出即销毁。
3. **彻底规避老对话 409 冲突与文件锁死**：无需维护 `mcp-managed.json` 等第二套受管文件名，也不会出现 Codex `skill_mount.carry` 提前复制 `config.toml` 或内核改写 `config.toml` 导致 SHA-256 校验失败的问题。
4. **框架零信任兜底不降级**：在 `McpMount` 新增 `secret_free_files: bool = False` 契约后，`backend/app/runtime/mcp.py` 既有的全量明文扫描依然会逐字节检查所有落盘文件——只要有任何一枚独立身份令牌（含裸 token）出现在磁盘文件里，立即 409 阻断写入。

### 四内核总览表

| 内核 (`type_id`) | 落盘配置文件（零明文） | 配置文件中对凭据的引用语法 | 环境变量注入位置 | 开放平台 | 权限控制 |
| --- | --- | --- | --- | --- | --- |
| **Claude Code** (`claude-code`) | `<home>/mcp.json` | `"Authorization": "Bearer ${CODA_MCP_BEARER_0}"` | `build_invocation` → `Invocation.env` | macOS / Linux / Windows | 保持原样（不自动放行） |
| **CodeBuddy CLI** (`codebuddy-cli`) | `<home>/mcp.json` | `"Authorization": "Bearer ${CODA_MCP_BEARER_0}"` | `build_invocation` → `Invocation.env` | macOS / Linux / Windows | 保持原样（不自动放行） |
| **DeepSeek Harness** (`deepseek-harness`) | `<home>/coda-mcp.patch.yml` | `Authorization: !!js '`Bearer ${process.env.CODA_MCP_BEARER_0}`'` | `build_invocation` → `Invocation.env` | macOS / Linux / Windows | 保持原样（`--approval-policy never`） |
| **Codex CLI** (`codex`) | `<home>/config.toml` | `bearer_token_env_var = "CODA_MCP_BEARER_0"` | `_exec_invocation` & `_app_server_invocation` → `Invocation.env` | macOS / Linux / Windows | 保持原样 |

---

## 2. 必须严守的 5 个关键技术约束

> 以下约束均来自源码实证，实施时逐条对照，禁止偏离。

1. **裸令牌剥离不能错**：
   - `backend/app/runtime/mcp.py:_read_identity_spec` 给到 `McpServerSpec.headers` 的值是 `{"Authorization": "Bearer <secret>"}`。
   - 四个内核的 Bearer 语法（Codex 的 `bearer_token_env_var`、CC/CodeBuddy 的 `Bearer ${CODA_MCP_BEARER_0}`、DSH 的 `` `Bearer ${process.env.CODA_MCP_BEARER_0}` ``）全部期望环境变量 `CODA_MCP_BEARER_0` 里存的是**裸令牌 `<secret>`（不含 `Bearer ` 前缀）**！如果忘了剥前缀，请求头会变成 `Authorization: Bearer Bearer <secret>` 导致 401。
   - 若未来某独立身份服务存在其他非 Bearer 请求头（或非 Bearer 形式的 `Authorization`），统一分配 `CODA_MCP_HEADER_<idx>_<hidx>` 存放完整值，同样绝不落盘。
2. **变量名必须确定性、且不能被用户 `options["env"]` 劫持**：
   - 仅遍历 `[spec for spec in specs if spec.required and spec.transport == "http"]` 按序编号 `0, 1, ...`（不要按整张 `ctx.mcp_servers` 的下标编号，防止 `coda-task-card` / `basic-memory` 增删时下标漂移）。
   - 在各适配器的 `build_invocation` 中，必须在 `env = self.effective_env(ctx)` **之后**执行 `env.update(plan.env_values)`，覆盖同名用户环境变量，防止用户配置劫持身份凭据。
3. **辅助运行（`ctx.auxiliary=True`）绝不挂载残留 MCP 配置**：
   - `auxiliary=True`（如自动起标题）会跳过 `prepare_mcp_home`，此时不会注入 `CODA_MCP_BEARER_0`。
   - 在 `claude_code.py`、`codebuddy_cli.py`、`deepseek_harness.py` 的 `build_invocation` 中，为传 `--mcp-config` / `--patch coda-mcp.patch.yml` 加上 `if not ctx.auxiliary:` 保护，确保辅助运行绝不会因读取上一轮留下的占位符配置而报错（特别是 DSH 在 `process.env.CODA_MCP_BEARER_0` 为空时可能校验失败）。
4. **不要放松 `prepare_mcp_home` 的任何其他安全检查**：
   - 仍然禁止 CLI 独立身份写入 `mount.workspace_files`；
   - 仍然对所有 `plain_files` 执行 `mcp_secret_values(spec.env, spec.headers, spec.url)` 全量扫描；
   - 仍然在 `home_guard` 下执行 `clear_leftovers(home)`；
   - 现有测试 `test_undeclared_required_cli_files_cannot_be_written` 必须 100% 保持通过。
5. **架构守卫与既有单测迁移**：
   - `backend/tests/test_architecture.py`：`api/` 与 `runtime/` 中严禁出现任何内核 id 字符串；`agents/builtin/*` 只能依赖叶子层白名单。
   - 既有测试中有 4 处拿 `"claude-code"` 当作「未验证 CLI 内核（`unknown`）」样本，放开后必须将它们的 `unknown` 样本改为仍然未开放且 `capabilities.mcp=True` 的 **`"qwen-cli"`**（不要用 `antigravity-cli`，其 `mcp=False` 返回的是 `unsupported`）。
   - **YAML 单测坑提醒**：DeepSeek Harness 含 `!!js` 标签的 YAML 不能直接用裸 `yaml.safe_load()` 解析（`PyYAML` 默认 `SafeLoader` 不认识 `!!js`，会抛 `ConstructorError`）。单测应验证精确文本/行结构，或使用注册了 `tag:yaml.org,2002:js` 的测试专用 `SafeLoader` 子类。

---

## 3. 逐文件详细改动设计

### 3.1 叶子层共享契约：`backend/app/agents/mcp.py`

1. **`McpMount` 新增字段 `secret_free_files: bool = False`**（约第 104 行）：
   ```python
   @dataclass(slots=True)
   class McpMount:
       home_name: str
       files: dict[str, str] = field(default_factory=dict)
       workspace_files: dict[str, str] = field(default_factory=dict)
       notes: list[str] = field(default_factory=list)
       sensitive_files: tuple[str, ...] = ()
       #: 适配器声明：所有独立身份凭据均通过子进程环境变量交付，
       #: 落盘文件（``files``）本身不含任何明文密钥。
       #: 框架仍会对落盘文件执行全量明文密钥扫描，发现泄露立刻 409 阻断。
       secret_free_files: bool = False
   ```

2. **新增通用纯数据结构与规划函数 `RequiredHttpEnvPlan` / `plan_required_http_env`**：
   ```python
   @dataclass(frozen=True, slots=True)
   class RequiredHttpEnvPlan:
       """必需 HTTP MCP 服务器的环境变量交付计划（磁盘零明文）。

       * ``bearer_vars``：``{slug: ENV_NAME}``，记录 ``Authorization: Bearer <token>``
         对应的裸令牌环境变量名（环境变量值不含 ``Bearer `` 前缀）；
       * ``header_vars``：``{slug: {HeaderName: ENV_NAME}}``，记录其它请求头（或非 Bearer
         形式的 Authorization）对应的完整值环境变量名；
       * ``env_values``：``{ENV_NAME: 明文值}``，仅注入子进程 ``Invocation.env``，绝不落盘。
       """

       bearer_vars: dict[str, str] = field(default_factory=dict)
       header_vars: dict[str, dict[str, str]] = field(default_factory=dict)
       env_values: dict[str, str] = field(default_factory=dict)

       @property
       def active(self) -> bool:
           return bool(self.bearer_vars or self.header_vars)


   def plan_required_http_env(specs: Iterable[McpServerSpec]) -> RequiredHttpEnvPlan:
       """为必需的 HTTP MCP 服务器生成确定性的环境变量映射（纯函数、无状态）。

       仅按 ``required=True`` 且 ``transport == "http"`` 的服务器顺序编号，
       不受可选服务（任务进度卡、Basic Memory、共享服务）增删的影响；
       ``mcp_mount`` 与 ``build_invocation`` 各自调用本函数可得到完全一致的变量名。
       """
       bearer_vars: dict[str, str] = {}
       header_vars: dict[str, dict[str, str]] = {}
       env_values: dict[str, str] = {}
       required_index = 0
       for spec in specs or ():
           if not spec.required or spec.transport != "http":
               continue
           header_index = 0
           for key, raw_value in (spec.headers or {}).items():
               value = str(raw_value or "").strip()
               if not value:
                   continue
               if key.lower() == "authorization":
                   scheme, sep, rest = value.partition(" ")
                   if sep and scheme.lower() == "bearer" and rest.strip():
                       var = f"CODA_MCP_BEARER_{required_index}"
                       bearer_vars[spec.slug] = var
                       env_values[var] = rest.strip()
                       continue
               var = f"CODA_MCP_HEADER_{required_index}_{header_index}"
               header_vars.setdefault(spec.slug, {})[key] = var
               env_values[var] = value
               header_index += 1
           required_index += 1
       return RequiredHttpEnvPlan(
           bearer_vars=bearer_vars,
           header_vars=header_vars,
           env_values=env_values,
       )
   ```

3. **扩展 `to_json_entry` / `to_json_servers` / `to_json_config` 支持 `env_plan`**（约第 216-239 行，全部 keyword-only 默认 `None`，向后完全兼容）：
   ```python
   def to_json_servers(
       specs: Iterable[McpServerSpec],
       *,
       env_plan: RequiredHttpEnvPlan | None = None,
   ) -> dict[str, dict[str, Any]]:
       return {spec.slug: to_json_entry(spec, env_plan=env_plan) for spec in specs}


   def to_json_entry(
       spec: McpServerSpec,
       *,
       env_plan: RequiredHttpEnvPlan | None = None,
   ) -> dict[str, Any]:
       if spec.transport == "stdio":
           entry: dict[str, Any] = {"command": spec.command or "", "args": list(spec.args)}
           if spec.env:
               entry["env"] = dict(spec.env)
           return entry
       entry = {"type": "sse" if spec.transport == "sse" else "http", "url": spec.url or ""}
       if spec.headers:
           bearer_var = env_plan.bearer_vars.get(spec.slug) if env_plan else None
           header_map = (env_plan.header_vars.get(spec.slug) or {}) if env_plan else {}
           rendered: dict[str, str] = {}
           for key, value in spec.headers.items():
               if bearer_var and key.lower() == "authorization":
                   rendered[key] = f"Bearer ${{{bearer_var}}}"
               elif key in header_map:
                   rendered[key] = f"${{{header_map[key]}}}"
               else:
                   rendered[key] = value
           entry["headers"] = rendered
       return entry


   def to_json_config(
       specs: Iterable[McpServerSpec],
       *,
       key: str = "mcpServers",
       env_plan: RequiredHttpEnvPlan | None = None,
   ) -> str:
       return (
           json.dumps(
               {key: to_json_servers(specs, env_plan=env_plan)},
               ensure_ascii=False,
               indent=2,
           )
           + "\n"
       )
   ```

4. **扩展 `render_toml_servers` 支持 `env_plan`**（约第 242-265 行，向后完全兼容）：
   ```python
   def render_toml_servers(
       specs: Iterable[McpServerSpec],
       *,
       table: str = "mcp_servers",
       env_plan: RequiredHttpEnvPlan | None = None,
   ) -> str:
       chunks: list[str] = []
       for spec in specs:
           head = f"{table}.{_toml_string(spec.slug)}"
           lines = [f"[{head}]"]
           if spec.transport == "stdio":
               lines.append(f"command = {_toml_string(spec.command or '')}")
               if spec.args:
                   lines.append(f"args = [{', '.join(_toml_string(arg) for arg in spec.args)}]")
               if spec.env:
                   lines.append(f"[{head}.env]")
                   lines += [f"{_toml_string(k)} = {_toml_string(v)}" for k, v in spec.env.items()]
           else:
               lines.append(f"url = {_toml_string(spec.url or '')}")
               bearer_var = env_plan.bearer_vars.get(spec.slug) if env_plan else None
               header_map = dict((env_plan.header_vars.get(spec.slug) or {}) if env_plan else {})
               if bearer_var:
                   lines.append(f"bearer_token_env_var = {_toml_string(bearer_var)}")
               static_headers = {
                   k: v
                   for k, v in (spec.headers or {}).items()
                   if not (bearer_var and k.lower() == "authorization") and k not in header_map
               }
               if static_headers:
                   lines.append(f"[{head}.http_headers]")
                   lines += [
                       f"{_toml_string(k)} = {_toml_string(v)}"
                       for k, v in static_headers.items()
                   ]
               if header_map:
                   lines.append(f"[{head}.env_http_headers]")
                   lines += [
                       f"{_toml_string(k)} = {_toml_string(v)}"
                       for k, v in header_map.items()
                   ]
           chunks.append("\n".join(lines))
       return "\n\n".join(chunks) + ("\n" if chunks else "")
   ```

---

### 3.2 框架层最小扩展：`backend/app/runtime/mcp.py`

仅修改 `prepare_mcp_home` 中两处 `required_cli` 校验（约第 2606-2650 行）：

1. 第 2606-2608 行：
   ```python
   required_cli = definition.runtime == Runtime.CLI and any(s.required for s in ctx.mcp_servers)
   if required_cli and (
       not mount.files
       or (not mount.sensitive_files and not mount.secret_free_files)
       or mount.workspace_files
   ):
       raise McpError("独立身份必须使用内核专用的受管配置，拒绝写入工作目录", status_code=409)
   ```
2. 第 2648-2649 行（任务卡重渲染后的复核）：
   ```python
   if required_cli and (
       (not sensitive and not mount.secret_free_files) or mount.workspace_files
   ):
       raise McpError("重渲染后缺少安全的身份配置落点，拒绝启动", status_code=409)
   ```
3. **第 2650-2657 行的明文扫描完全保留不动**：
   - 当 `secret_free_files=True` 且 `sensitive_files=()` 时，所有 `mount.files` 全部落在 `plain_files` 中，必然经过 `mcp_secret_values(spec.env, spec.headers, spec.url)` 的逐项明文检查——一旦适配器误将令牌明文写进配置文件，立刻 409 拒绝写入。
4. **第 2662-2670 行的 `home_guard` + `clear_leftovers` + `_write_files` 完全保留不动**：
   - 在 Windows 上，`sensitive` 为空时不触发 `write_managed_files` 的 POSIX 拦截，`_write_files` 正常落盘无密文件。

---

### 3.3 Claude Code：`backend/app/agents/builtin/claude_code.py`

1. **导入补充**：从 `..base` 导入 `McpCompatibility`；从 `..mcp` 导入 `plan_required_http_env`。
2. **覆写 `mcp_compatibility`**（全平台开放 `http + identity`）：
   ```python
   def mcp_compatibility(self, transport: str, auth_mode: str) -> McpCompatibility:
       """Claude Code CLI 支持 HTTP + Bearer 独立身份（环境变量展开，磁盘零明文）。"""
       base = super().mcp_compatibility(transport, auth_mode)
       if base.status == "unsupported" or auth_mode in ("shared", "none"):
           return base
       if transport == "http":
           return McpCompatibility("supported")
       return McpCompatibility(
           "unknown",
           f"Claude Code 还没有验证过「{transport} + 独立身份」的组合",
       )
   ```
3. **更新 `mcp_mount(self, ctx: AgentContext) -> McpMount`**（约第 445-462 行）：
   ```python
   def mcp_mount(self, ctx: AgentContext) -> McpMount:
       notes: list[str] = []
       if ctx.workspace_dir:
           project = Path(ctx.workspace_dir) / ".mcp.json"
           if project.is_file():
               notes.append(
                   f"工作目录自带的 {project} 不会生效（本次运行只认平台分配到的 MCP 服务器）"
               )
       plan = plan_required_http_env(ctx.mcp_servers)
       has_required = any(spec.required for spec in ctx.mcp_servers)
       return McpMount(
           home_name="claude-home",
           files={_MCP_FILE: to_json_config(ctx.mcp_servers, env_plan=plan)},
           notes=notes,
           secret_free_files=has_required,
       )
   ```
4. **更新 `build_invocation(self, ctx: AgentContext) -> Invocation`**：
   - 在 `env = self.effective_env(ctx)` 与 `self._apply_auth_style(env, ctx)` 之后注入独立身份环境变量（覆盖同名用户变量防劫持）：
     ```python
     if not ctx.auxiliary:
         env.update(plan_required_http_env(ctx.mcp_servers or []).env_values)
     ```
   - 在传 `--mcp-config` 处（约第 556-559 行）加上 `not ctx.auxiliary` 保护：
     ```python
     if not ctx.auxiliary:
         mcp_file = Path(ctx.home_dir) / _MCP_FILE
         if mcp_file.is_file():
             argv += ["--mcp-config", str(mcp_file), "--strict-mcp-config"]
     ```
   - **权限参数保持原样不动**：不修改 `permission_mode`、`allowed_tools`、`disallowed_tools` 与 `skill_mount`。

---

### 3.4 CodeBuddy CLI：`backend/app/agents/builtin/codebuddy_cli.py`

与 Claude Code 完全同构：

1. **导入补充**：从 `..base` 导入 `McpCompatibility`；从 `..mcp` 导入 `plan_required_http_env`。
2. **覆写 `mcp_compatibility`**：
   ```python
   def mcp_compatibility(self, transport: str, auth_mode: str) -> McpCompatibility:
       """CodeBuddy CLI 支持 HTTP + Bearer 独立身份（环境变量展开，磁盘零明文）。"""
       base = super().mcp_compatibility(transport, auth_mode)
       if base.status == "unsupported" or auth_mode in ("shared", "none"):
           return base
       if transport == "http":
           return McpCompatibility("supported")
       return McpCompatibility(
           "unknown",
           f"CodeBuddy CLI 还没有验证过「{transport} + 独立身份」的组合",
       )
   ```
3. **更新 `mcp_mount(self, ctx: AgentContext) -> McpMount`**（约第 665-680 行）：
   - 使用 `plan = plan_required_http_env(ctx.mcp_servers)` 与 `to_json_config(ctx.mcp_servers, env_plan=plan)`；
   - 返回 `McpMount(home_name="codebuddy-home", files={_MCP_FILE: ...}, notes=notes, secret_free_files=any(s.required for s in ctx.mcp_servers))`。
4. **更新 `build_invocation(self, ctx: AgentContext) -> Invocation`**：
   - 在 `env = self.effective_env(ctx)` 之后：
     ```python
     if not ctx.auxiliary:
         env.update(plan_required_http_env(ctx.mcp_servers or []).env_values)
     ```
   - 在传 `--mcp-config` 处（约第 745-747 行）加上 `if not ctx.auxiliary:` 保护。
   - **权限参数保持原样不动**：保留原有 `TASK_CARD_MCP_TOOL` 处理，不为独立身份 MCP 自动追加 `--allowedTools`。

---

### 3.5 DeepSeek Harness：`backend/app/agents/builtin/deepseek_harness.py`

1. **导入补充**：从 `..base` 导入 `McpCompatibility`；从 `..mcp` 导入 `plan_required_http_env`。
2. **覆写 `mcp_compatibility`**：
   ```python
   def mcp_compatibility(self, transport: str, auth_mode: str) -> McpCompatibility:
       """DeepSeek Harness 支持 HTTP + Bearer 独立身份（!!js 引用环境变量，磁盘零明文）。"""
       base = super().mcp_compatibility(transport, auth_mode)
       if base.status == "unsupported" or auth_mode in ("shared", "none"):
           return base
       if transport == "http":
           return McpCompatibility("supported")
       return McpCompatibility(
           "unknown",
           f"DeepSeek Harness 还没有验证过「{transport} + 独立身份」的组合",
       )
   ```
3. **更新 `mcp_mount(self, ctx: AgentContext) -> McpMount`**（约第 354-409 行）：
   - 调用 `plan = plan_required_http_env(ctx.mcp_servers)`；
   - 防御检查：若 `server.required` 但 `server.transport != "http"` 或 `not server.url`，`raise ValueError(f"必需的 MCP 服务「{server.name}」配置不完整")`（由外层 `render_mount()` 捕获转 409，绝不静默跳过）；
   - 渲染 `server.transport == "http"` 的 `headers` 时：
     ```python
     bearer_var = plan.bearer_vars.get(server.slug)
     header_map = plan.header_vars.get(server.slug) or {}
     if server.headers:
         rows.append("        headers:")
         for key, value in server.headers.items():
             if bearer_var and key.lower() == "authorization":
                 rows.append(
                     f"          {_scalar(key)}: !!js '`Bearer ${{process.env.{bearer_var}}}`'"
                 )
             elif key in header_map:
                 rows.append(
                     f"          {_scalar(key)}: !!js process.env.{header_map[key]}"
                 )
             else:
                 rows.append(f"          {_scalar(key)}: {_scalar(value)}")
     ```
   - 返回 `McpMount(home_name="dsh-home", files={_MCP_FILE: content}, notes=notes, secret_free_files=any(s.required for s in ctx.mcp_servers))`。
4. **更新 `build_invocation(self, ctx: AgentContext) -> Invocation`**：
   - 在传 `--patch` 处（约第 460-464 行）加上 `not ctx.auxiliary` 保护：
     ```python
     if not ctx.auxiliary:
         mcp_patch = home / _MCP_FILE
         if mcp_patch.is_file():
             argv += ["--patch", str(mcp_patch)]
     argv += ["--patch", str(overlay)]
     ```
     （确保所有 `--patch` 依然位于 `--json` 之前。）
   - 在 `env = self.effective_env(ctx)` 之后：
     ```python
     if not ctx.auxiliary:
         env.update(plan_required_http_env(ctx.mcp_servers or []).env_values)
     ```

---

### 3.6 Codex CLI：`backend/app/agents/builtin/codex.py`

1. **导入补充**：从 `..base` 导入 `McpCompatibility`；从 `..mcp` 导入 `plan_required_http_env`。
2. **覆写 `mcp_compatibility`**（全平台开放 `http + identity`）：
   ```python
   def mcp_compatibility(self, transport: str, auth_mode: str) -> McpCompatibility:
       """Codex CLI 支持 HTTP + Bearer 独立身份（通过 bearer_token_env_var 环境变量交付，磁盘零明文）。"""
       base = super().mcp_compatibility(transport, auth_mode)
       if base.status == "unsupported" or auth_mode in ("shared", "none"):
           return base
       if transport == "http":
           return McpCompatibility("supported")
       return McpCompatibility(
           "unknown",
           f"Codex CLI 还没有验证过「{transport} + 独立身份」的组合",
       )
   ```
3. **更新 `mcp_mount(self, ctx: AgentContext) -> McpMount`**（约第 392-406 行）：
   ```python
   def mcp_mount(self, ctx: AgentContext) -> McpMount:
       try:
           base = (codex_home() / "config.toml").read_text(encoding="utf-8")
       except OSError:
           base = ""
       content = strip_toml_table(base, table=_MCP_TABLE)
       plan = plan_required_http_env(ctx.mcp_servers)
       sections = render_toml_servers(ctx.mcp_servers, table=_MCP_TABLE, env_plan=plan)
       if sections:
           content = f"{content}\n{sections}" if content else sections
       return McpMount(
           home_name="codex-home",
           files={"config.toml": content},
           secret_free_files=any(spec.required for spec in ctx.mcp_servers),
       )
   ```
   - `skill_mount` 保持原样不动（继续 carry `config.toml` 与 `auth.json`）。
4. **更新 `_exec_invocation` 与 `_app_server_invocation`**（约第 456 行、第 475 行）：
   - 两者均在 `env = self.effective_env(ctx)` 之后追加：
     ```python
     if not ctx.auxiliary:
         env.update(plan_required_http_env(ctx.mcp_servers or []).env_values)
     ```

---

## 4. 必须更新的既有测试与新增测试清单

### 4.1 既有测试调整（保持「未验证 CLI 拦截」语义不降）

将以下 4 处测试中的 `"claude-code"` 替换为仍保持 `unknown` 且 `capabilities.mcp=True` 的 **`"qwen-cli"`**，并补充 4 个新开放内核的断言：

1. `backend/tests/test_mcp_execution.py`（约 L107-L109）：`test_compatibility_is_declared_by_the_kernel`
2. `backend/tests/test_mcp_execution.py`（约 L140-L157）：`test_unknown_combination_is_rejected`
3. `backend/tests/test_mcp_execution_provider.py`（约 L822-L836）：`test_an_unknown_combination_reaches_neither_implementation`
4. `backend/tests/test_mcp_identity_api.py`（约 L322-L340）：`test_catalog_reports_identity_support`

### 4.2 新增专用测试文件：`backend/tests/test_mcp_cli_identity.py`

至少覆盖以下 8 组用例：

1. **能力矩阵测试（含 Windows `os.name == "nt"` 模拟）**：
   - `claude-code`、`codex`、`deepseek-harness`、`codebuddy-cli` 在 POSIX 和 `monkeypatch.setattr(os, "name", "nt")` 下对 `(http, identity)` **全部返回 `supported`**；
   - 对 `(sse, identity)` / `(stdio, identity)` 返回 `unknown`；
   - 对 `shared` / `none` 返回 `supported`。
2. **共享纯函数 `plan_required_http_env` 测试**：
   - 正确剥离 `Bearer `（含不同大小写如 `authorization` / `bearer `），`env_values["CODA_MCP_BEARER_0"] == SECRET`（严格断言不含 `"Bearer "` 前缀）；
   - 混合可选服务（`required=False`）与必需服务时，编号只计必需 HTTP 服务，不受前面插入 `coda-task-card` / `basic-memory` 影响；
   - 额外非 Bearer 头映射到 `header_vars`（`CODA_MCP_HEADER_0_0`）。
3. **四内核磁盘零明文 + 老对话升级 + 非 POSIX 物化测试**：
   - 预先在各隔离目录放好老对话残留文件（`mcp.json` / `coda-mcp.patch.yml` / `config.toml`）；
   - 带 `required=True` HTTP+Bearer 服务器执行 `prepare_mcp_home(..., cleanup=record)`（并在 POSIX 与模拟 `os.name == "nt"` 两种环境下验证）；
   - 断言全部成功不抛 409；
   - 断言落盘文件正文**完全不包含** `SECRET`：
     - Claude Code / CodeBuddy：`mcp.json` 可被 `json.loads` 解析，`"Authorization" == "Bearer ${CODA_MCP_BEARER_0}"`；
     - Codex：`config.toml` 可被 `tomllib.loads` 解析，`bearer_token_env_var == "CODA_MCP_BEARER_0"` 且无 `http_headers.Authorization`；
     - DeepSeek Harness：`coda-mcp.patch.yml` 包含 `transport: streamable-http` 与 ``"Authorization": !!js '`Bearer ${process.env.CODA_MCP_BEARER_0}`'``（注意不要直接裸跑 `yaml.safe_load`）。
4. **四内核 `build_invocation` 环境变量注入与防劫持测试**：
   - 四个内核（Codex 需同时测 `app-server` 和 `exec` 两种 `transport`）的 `Invocation.env["CODA_MCP_BEARER_0"] == SECRET`；
   - `options["env"]` 中预先写入同名 `CODA_MCP_BEARER_0: "evil"` 时，被真实身份令牌覆盖；
   - `Invocation.argv` 与 `Invocation.stdin` 均不包含 `SECRET`；
   - `ctx.auxiliary=True` 时，不注入 `CODA_MCP_BEARER_0`，且 CC / CodeBuddy / DSH 不传 `--mcp-config` / `--patch coda-mcp.patch.yml`。
5. **权限边界不越权放行测试（Claude Code & CodeBuddy）**：
   - `permission_mode="acceptEdits"` 下，`build_invocation().argv` **不会**自动注入 `mcp__memora__*`；
   - `permission_mode="bypassPermissions"` 下，正常携带 `--dangerously-skip-permissions`。
6. **框架明文扫描兜底与二次重渲染测试**：
   - 若恶意适配器声明 `secret_free_files=True` 却将 `SECRET` 写进 `mount.files`，`prepare_mcp_home` 必须抛出 409 且不写盘；
   - 四个内核在带 `task_card_context_id="tc-1"` 的二次重渲染下均正常通过，且同时包含任务进度卡与 Memora 配置（仍零明文）。
7. **普通共享服务回归测试**：
   - 无 `required` 服务器时，四个内核 `secret_free_files is False`，普通 HTTP 共享服务的静态 `headers` 仍按原样写入，零破坏。
8. **API 分配端到端集成测试**：
   - 通过 `/api/agents/{id}/mcp-servers` 分别给 4 个内核的智能体绑定 Memora 独立身份，验证 200 成功、切换身份正常、独占冲突 409、响应体不含明文令牌。

---

## 5. 文档同步与验证清单

### 5.1 需同步更新的文档（诚实区分「单测通过」与「真机已实测」）
- `docs/功能文档/记忆系统.md` §7.3：更新四个已开放 CLI 内核清单与环境变量零落盘机制。
- `docs/架构/architecture.md` §6：补充 `McpMount.secret_free_files` 契约说明。
- `docs/计划任务/memora-mcp-implementation.md`：更新状态表（明确标注单测通过与待真机实测项）。

### 5.2 自动化验证（交付前必跑）
```bash
bash scripts/test.sh
```
确认 `test_architecture.py`、`test_docs_consistency.py`、全部 `test_mcp_*.py` 及前端 `tsc --noEmit` 全部通过。

### 5.3 真机端到端冒烟 Checklist（代码完成后逐内核实测）

对 `claude-code`、`codex`、`deepseek-harness`、`codebuddy-cli`（建议同时覆盖 macOS 与 Windows）逐一验证：

1. **绑定成功**：智能体设定页成功选择 Memora 独立身份并保存。
2. **环境变量真实展开与工具调通**（重点验证项）：
   - **Claude Code**（选 `bypassPermissions`）：确认 `--mcp-config <home>/mcp.json` 中 `"Authorization": "Bearer ${CODA_MCP_BEARER_0}"` 被正确展开，成功调用 `list_projects` / `search_notes`；
   - **CodeBuddy**（默认 `bypassPermissions`）：同上，确认 `${CODA_MCP_BEARER_0}` 正常展开并调通工具；
   - **DeepSeek Harness**（默认 `headless`）：确认 `--patch <home>/coda-mcp.patch.yml` 中的 ``!!js '`Bearer ${process.env.CODA_MCP_BEARER_0}`'`` 被正确求值并调通工具；
   - **Codex**（默认 `app-server` + `workspace-write`）：确认 `bearer_token_env_var = "CODA_MCP_BEARER_0"` 成功鉴权并调通工具。
   - *排错兜底*：若实机测试发现某个具体 CLI 版本不支持上述环境变量展开语法（例如某老版本 `--mcp-config` 未展开 `${VAR}`，或 DSH 某版本禁用了 `!!js`），报错会直观表现为上游 Memora 返回 `401 Unauthorized` 或启动期配置解析失败；届时只需针对该单个内核退回 POSIX 受管文件（`sensitive_files`）即可，其余内核不受影响。
3. **全盘零明文核查**：
   - 对话运行中与结束后，在 `backend/data/` 与本机 `~/.claude` / `~/.codex` / `~/.dsh` / `~/.codebuddy` 搜索令牌前 12 位，确认 **0 命中**。
4. **老对话升级 & 解绑验证**：
   - 挑一条历史老对话绑定 Memora 后继续发消息不报 409；
   - 解绑后再发一轮，确认不再挂载 Memora 工具、不再出现 Memora 提示词。

#### 5.3.1 跨平台真机冒烟脚本（`scripts/verify_cli_mcp_identity.py`）

脚本只依赖标准库与仓库现有后端依赖，不修改任何生产代码；所有数据目录、工作目录与
内核隔离目录都创建在临时目录里（默认结束自动清理，`--keep-dir` 可保留排错），
**绝不修改** `backend/data/` 或宿主已有真实配置；任何输出里的令牌一律脱敏。
本机未安装的 CLI 自动标记为「跳过（未安装）」，结束时打印可直接复制到
[`memora-mcp-implementation.md`](memora-mcp-implementation.md) §16.4 的 Markdown 汇总表。

**模式 A（默认：本地回环 MCP 桩，无需真实 Memora）**——脚本在 `127.0.0.1:<随机端口>`
起最小 Streamable HTTP MCP 服务（`initialize` / `notifications/initialized` / `tools/list` /
`tools/call` 的 `smoke_ping`），生成本轮一次性随机令牌，逐请求校验 `Authorization` 头并记录
脱敏诊断状态（`OK` / `UNEXPANDED_PLACEHOLDER` / `DOUBLE_BEARER` / `MISSING_AUTH` / `MISMATCH`）；
经真实 `prepare_skill_home` → `prepare_mcp_home`（受限准备路径）物化后，用 `stream_cli_run`
启动真实 CLI 二进制，要求模型调用 `smoke_ping`。模型网关可用参数指定；不传则走各内核本机默认配置
（Claude Code 默认 `permission_mode=bypassPermissions`，可用 `--permission-mode` 覆盖）。

macOS / Linux：

```bash
# 先在当前 shell 里准备模型网关密钥（不要写进命令行）
export CODA_SMOKE_MODEL_API_KEY='<模型网关密钥>'

backend/.venv/bin/python scripts/verify_cli_mcp_identity.py \
  --kernels claude-code,codex,deepseek-harness,codebuddy-cli \
  --gateway-url https://<模型网关>/v1 \
  --api-key-env CODA_SMOKE_MODEL_API_KEY \
  --model <模型名>
```

Windows PowerShell：

```powershell
# 先在当前会话里准备模型网关密钥（不要写进命令行）
$env:CODA_SMOKE_MODEL_API_KEY = "<模型网关密钥>"

backend\.venv\Scripts\python.exe scripts\verify_cli_mcp_identity.py `
  --kernels claude-code,codex,deepseek-harness,codebuddy-cli `
  --gateway-url https://<模型网关>/v1 `
  --api-key-env CODA_SMOKE_MODEL_API_KEY `
  --model <模型名>
```

**模式 B（对接真实 Memora，只读 `list_projects`）**——令牌只从环境变量读取，**禁止**
命令行明文令牌参数（脚本会在参数解析前拦截 `--memora-token` 一类写法，避免进入 shell 历史与进程列表）：

```bash
# macOS / Linux
export MEMORA_SMOKE_TOKEN='<Memora Agent 令牌>'
backend/.venv/bin/python scripts/verify_cli_mcp_identity.py \
  --kernels claude-code,codex,deepseek-harness,codebuddy-cli \
  --memora-url https://<Memora 主机>/mcp/agent \
  --memora-token-env MEMORA_SMOKE_TOKEN
```

```powershell
# Windows PowerShell
$env:MEMORA_SMOKE_TOKEN = "<Memora Agent 令牌>"
backend\.venv\Scripts\python.exe scripts\verify_cli_mcp_identity.py `
  --kernels claude-code,codex,deepseek-harness,codebuddy-cli `
  --memora-url https://<Memora 主机>/mcp/agent `
  --memora-token-env MEMORA_SMOKE_TOKEN
```

补充说明：

- `--help` 可用系统 `python3` 直接查看（只加载标准库）；真正执行验证请用仓库虚拟环境
  `backend/.venv/bin/python`（Windows 为 `backend\.venv\Scripts\python.exe`）；
- 每个内核依次验证：物化落盘零明文 → 真实 CLI 启动 → 鉴权头精确匹配且工具调用成功 →
  扫描整个临时目录 0 命中明文令牌 → 老对话残留文件覆盖不报 409 → 取消分配后复测不挂 Memora；
- 排错时可加 `--keep-dir` 保留临时目录（目录里可能含加密凭据与内核会话记录，排查后请手动删除）；
- 状态分「通过 / 失败 / 跳过」，诊断原因均已脱敏；真实执行前不要跳过宿主机专用测试账号与凭据隔离约定。
