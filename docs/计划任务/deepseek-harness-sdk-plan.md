# DeepSeek Harness 0.4（纯 SDK 模式）完整改造实施手册

> **用途**：本方案为可直接执行的详细工程规格，供编码代理按步骤落地实施。  
> **目标内核版本**：`@deepseek-ai/dsh` `0.4.0-rc.1` 及以上（要求 Node.js `>= 24.22` 或 `>= 26.13`）。  
> **已敲定产品决策**：
> 1. **只保留 `sdk` 模式**：彻底移除 `headless` 路径与 `transport` 选项，不再兼容旧版 `headless --json`。
> 2. **桌面插件分级治理**：硬隔离/冲突/无宿主 UI 插件强制禁用；实用扩展工具默认开启并允许用户经 `disabled_tools` 手动停用；`cordis`（插件开发自检工具）**默认关闭**。
> 3. **内置技能编目进 Coda 技能库**：将 `dsh 0.4` 安装包自带的 `office`、`dsh-doc`、`dsh-upgrade-plugin` 技能通过 `skill_roots()` 只读编目进 Coda 技能库，运行时仍严格仅分配（铁律 13）。

---

## 0. 必须遵守的仓库硬约束（执行前必读）

严格遵守根目录 `AGENTS.md`：

1. **禁止修改主干框架与前端**：不得修改 `backend/app/runtime/`、`backend/app/api/`、`backend/app/models.py`、`backend/app/schemas.py`、`backend/app/agents/events.py` 及 `frontend/`。
2. **适配器导入白名单**（由 `backend/tests/test_architecture.py` 强制校验）：
   * `backend/app/agents/builtin/deepseek_harness.py` 只能导入 Python 标准库、`app.agents.*`、`app.egress`、`app.credentials`、`httpx`、`yaml`。
   * 禁止导入 `app.runtime.*`、`app.api.*`、`app.models`、`app.db`、`app.settings` 等任何上层模块。
3. **无状态原则**：适配器类不保存运行期可变状态；单次运行的全部临时状态放进 `run.state`（字典）。
4. **所有可配置项走 `ConfigField`**：界面文案、注释、docstring 一律使用中文（专有名词与标识符保持原样）。
5. **技能严格仅分配（铁律 13）**：运行时必须禁用 `skill-office` 插件并锁定 `skill-filesystem` 仅读取 `<home>/skills`，严禁把本机 `~/.dsh/skills`、项目目录、`~/.agents` 或安装包内技能未经分配直接带入运行。
6. **凭据零落盘明文**：`coda-mcp.patch.yml` 的必需 HTTP 令牌继续保持 `!!js` 引用 `process.env.*`；明文密钥不得写入 `coda.patch.yml`、日志或事件。
7. **不得新增任何第三方依赖**。

---

## 1. 涉及修改的文件总览

| 文件路径 | 改动性质 | 核心内容 |
| --- | --- | --- |
| `backend/app/agents/builtin/deepseek_harness.py` | 核心重写 | 切为纯 `dsh sdk` 双向 JSON-RPC 状态机、三层插件 patch、内置技能根目录发现、上下文与原生压缩双向对接、`todo/write` 进度卡、错误透传、`auxiliary` 精简、Node 版本下限更新 |
| `backend/app/agents/metering.py` | 轻量补齐 | 在 `_SHAPE_BY_PROTOCOL` 补充 `PROTOCOL_DEEPSEEK: RESPONSE_SHAPE_ANTHROPIC` |
| `backend/tests/test_deepseek_harness.py` | 全面重构+新增 | 覆盖 SDK 启动参数/首帧、完整 JSON-RPC 握手与收尾、全量事件映射、插件裁剪与用户停用、内置技能编目、`/compact` 流程、错误处理 |
| `backend/tests/test_native_compaction.py` | 新增用例 | 验证 `deepseek-harness` 的 `context_limit_tokens` / `context_trigger_tokens` → `compaction-basic` patch 翻译与边界防呆 |
| `docs/cli/deepseek-harness.md` | 同步更新 | 更新为纯 `dsh sdk` 协议、上下文与压缩闭环、内置技能编目、工具组与 `disabled_tools` 配置说明 |

---

## 2. 模块一：`backend/app/agents/builtin/deepseek_harness.py` 精确规格

### 2.1 常量与元数据更新

1. **Node.js 版本下限**：
   * `_NODE_MIN = (24, 22)`（对齐 `@deepseek-ai/dsh@0.4.0-rc.1` `package.json` 的 `"engines": {"node": "^24.22.3 || >=26.13.1"}`）。
   * `provisioner.note = "需要 Node.js 24.22 或更高版本。"`
   * `provisioning_note()` 逻辑保持不变：探测不到或 `< _NODE_MIN` 返回 `provisioner.note`，否则返回 `None`。
2. **类描述**：
   * `description` 更新为：
     `"DeepSeek AI 开源的一体化智能体框架（dsh）。通过 SDK 模式（双向 JSON-RPC）运行，支持会话续接、真实上下文窗口、原生压缩、沙箱权限、技能与 MCP。"`
3. **保留不变的元数据**：
   * `id = "deepseek-harness"`、`name = "DeepSeek Harness"`、`vendor = "DeepSeek"`、`runtime = Runtime.CLI`、`executable = "dsh"`
   * `api_key_env = "DEEPSEEK_API_KEY"`、`base_url_env = "DEEPSEEK_BASE_URL"`
   * `default_gateway = "https://api.deepseek.com/anthropic"`、`default_model = "deepseek-flash"`、`protocol = "anthropic"`、`usage_protocol = PROTOCOL_DEEPSEEK`、`default_auth_style = "x-api-key"`、`default_models = ["deepseek-flash", "deepseek-v4-pro"]`
   * `capabilities` 全部保持 `True`（`streaming`、`sessions`、`native_system_prompt`、`tools`、`mcp`、`permission_modes`、`working_directory`、`skills`、`recording_gateway`）。
4. **已知官方模型默认上下文窗口**（用于手动上限换算，**不用于替代实时上报**）：
   ```python
   _OFFICIAL_MODEL_WINDOWS: dict[str, int] = {
       "deepseek-flash": 1_048_576,
       "deepseek-v4-pro": 1_048_576,
   }
   _DEFAULT_MODEL_WINDOW = 1_000_000
   ```

### 2.2 `config_fields` 声明

将 `DeepSeekHarnessAgent.config_fields` 更新为以下 6 项（移除 `headless` 专属说明，保留 `extra_args` 传 launcher 参数如 `--patch`）：

```python
config_fields = (
    ConfigField(
        "permission_mode",
        "权限模式",
        FieldType.SELECT,
        default="workspace-write",
        options=[
            {"value": "read-only", "label": "read-only · 只读"},
            {"value": "workspace-write", "label": "workspace-write · 可写工作目录（推荐）"},
            {"value": "danger-full-access", "label": "danger-full-access · 完全访问（危险）"},
        ],
        help="非交互运行没有审批通道，工具调用统一按「从不询问」执行。",
    ),
    ConfigField(
        "reasoning_effort",
        "推理强度",
        FieldType.SELECT,
        default="",
        options=[
            {"value": "", "label": "内核默认"},
            {"value": "off", "label": "off · 关闭"},
            {"value": "low", "label": "low · 低"},
            {"value": "high", "label": "high · 高"},
            {"value": "max", "label": "max · 最高"},
        ],
        advanced=True,
    ),
    ConfigField(
        "disabled_tools",
        "停用的内置工具组",
        FieldType.STRING_LIST,
        default=["cordis"],
        placeholder="例如：document、web、subagent、goal、present、todo、cordis",
        help=(
            "按工具组名（document / present / web / subagent / goal / todo / cordis）"
            "或 Cordis 插件行 id 在启动阶段禁用，停用后不向模型暴露工具定义。"
            "默认关闭 cordis（DSH 插件开发只读自检工具）。"
        ),
        advanced=True,
    ),
    ConfigField(
        "add_dirs",
        "额外可写目录",
        FieldType.STRING_LIST,
        advanced=True,
        help="在 workspace-write 权限模式下额外允许写入的绝对路径（如共享 Git 元数据目录）。",
    ),
    ConfigField(
        "extra_args",
        "额外启动器参数",
        FieldType.STRING_LIST,
        advanced=True,
        help="追加到 dsh sdk 命令后的 launcher 参数（例如额外的 --patch 文件路径）。",
    ),
    ConfigField("env", "环境变量", FieldType.KEYVALUE, advanced=True, group="env"),
)
```

> **重要实现细节**：`AgentContext.option(key, default)` 在值为空列表 `[]` 时会返回 `default`（见 `backend/app/agents/base.py:517`）。如果用户显式清空了 `disabled_tools`（想要启用 `cordis`），不能直接 `ctx.option("disabled_tools", ["cordis"])`，而必须判断键是否存在：
> * `"disabled_tools" not in ctx.options`（未配置过，沿用默认）→ `["cordis"]`；
> * `"disabled_tools" in ctx.options`（用户显式设为空列表 `[]` 或其他列表）→ `as_list(ctx.options.get("disabled_tools"))`。

---

### 2.3 内置技能编目进 Coda 技能库（`skill_roots()`）

新增辅助函数 `_dsh_package_dir() -> Path | None` 与 `_bundled_skill_roots(pkg_dir: Path) -> list[Path]`（**纯文件系统操作，不启子进程**，避免阻塞请求路径）：

1. **定位 `@deepseek-ai/dsh` 安装目录**（`_dsh_package_dir()`）：
   * 调用 `found = shutil.which(_BINARY)`；不存在则返回 `None`。
   * 按以下顺序检查候选路径，命中 `(cand / "package.json").is_file()` 即返回 `cand`：
     1. `Path(found).resolve().parent.parent`（POSIX 全局安装软链 `<prefix>/bin/dsh -> .../node_modules/@deepseek-ai/dsh/lib/bin.js`）；
     2. `Path(found).parent / "node_modules" / "@deepseek-ai" / "dsh"`（Windows npm 全局垫片 `<prefix>/dsh.cmd`，Coda 桌面版实测路径为 `...\Coda\node\global\dsh.cmd` → `...\global\node_modules\@deepseek-ai\dsh`）；
     3. `Path(found).parent.parent / "lib" / "node_modules" / "@deepseek-ai" / "dsh"`（POSIX 非软链壳脚本）。
2. **定位内置技能根目录**（`_bundled_skill_roots(pkg_dir: Path)`）：
   * 对以下两组相对路径，依次检查嵌套依赖 `pkg_dir / "node_modules" / "@deepseek-ai" / pkg / subdir` 与提升依赖 `pkg_dir.parent / pkg / subdir`（前者优先，目录存在即收集并去重）：
     * `("dsh-skill-office", "assets")` → 目录内含 `office/SKILL.md`；
     * `("dsh-agent-preset", "skills")` → 目录内含 `dsh-doc/SKILL.md` 与 `dsh-upgrade-plugin/SKILL.md`。
3. **更新 `skill_roots(self)`**：
   ```python
   def skill_roots(self) -> list[SkillRoot]:
       roots = [
           SkillRoot(
               str(dsh_home() / _SKILLS_SUBDIR),
               source_kind="user",
               installable=True,
               max_depth=1,
           )
       ]
       pkg_dir = _dsh_package_dir()
       if pkg_dir is not None:
           for path in _bundled_skill_roots(pkg_dir):
               roots.append(
                   SkillRoot(
                       str(path),
                       source_kind="system",
                       installable=False,
                       max_depth=1,
                   )
               )
       return roots
   ```
4. **与 `tool-document` 的天然联动**：
   * `dsh-tool-document` 的默认配置 `activationSkills: ['office']` 会在模型调用 `skill(name="office")` 后自动解锁 `document_render`、`document_convert`、`document_recalculate` 三个工具。
   * 运行时我们禁用 `skill-office` 插件（保证未分配时模型看不到 `office`）；当用户在 Coda「技能」页把已编目的 `office` 技能分配给智能体后，Coda 会把 `office/SKILL.md` 物化到 `<home>/skills/office/SKILL.md`，由 `skill-filesystem` 加载，模型调用 `skill(name="office")` 即可无缝启用 Office 文档工具，完全不违背铁律 13。

---

### 2.4 三层插件治理与 `coda.patch.yml` 精确生成规范（`_overlay()`）

#### 插件分组表

```python
#: A 类：安全 / 隔离 / 无宿主 UI / 与 Coda 平台冲突，必须始终禁用。
_HARD_DISABLED_PLUGINS: tuple[str, ...] = (
    # 认证与凭据隔离（凭据仅经 Coda 网关环境变量交付）
    "credentials",
    "authorization",
    "deepseek-account",
    "llm-deepseek-account",
    # MCP 严格仅分配（禁止读本机全局 MCP 清单，改由 coda-mcp.patch.yml 逐条挂载 dsh-mcp-client）
    "mcp-manager",
    # 技能严格仅分配（禁用无条件注入的内置 Office 技能；改由 skill_roots 编目、用户按需分配）
    "skill-office",
    # 禁止模型运行期篡改全局 npm 插件
    "tool-plugin-manager",
    # DSH Desktop 专属前端 UI 卡片与插件推荐（Coda 不渲染）
    "action-cards",
    "creation-recommendations",
    "plugin-recommendations",
    # DSH Desktop 前端连接基础设施
    "connection",
    "file-upload",
    "workspace",
    # 短生命周期子进程退出即停，定时任务会假成功（定时任务由 Coda 平台托管）
    "schedule",
    "tool-schedule",
    # Coda 当前无 user-question/ask 交互弹窗通道，开启会导致工具调用报错
    "tool-ask-user",
    # 保持会话无 preset，确保与存量 headless 会话双向可续接
    "agent-preset-registry",
    # 关闭 DSH 官方反馈命令与隐藏标题 LLM
    "command-feedback",
    "session-title-llm",
)

#: B 类：实用工具组映射（用户可通过 disabled_tools 按组名或原始 id 停用）。
_TOOL_GROUPS: dict[str, tuple[str, ...]] = {
    "document": ("office-kit", "tool-document"),
    "present": ("present", "file-reference-local", "deliverable-file-references"),
    "web": ("tool-web",),
    "subagent": ("tool-subagent", "tool-subagent-fork", "tool-subagent-control", "tool-agent-team"),
    "goal": ("tool-goal", "command-goal"),
    "todo": ("tool-todo",),
    "cordis": ("cordis-host-runner", "tool-cordis"),
}

#: 默认关闭的工具组（cordis 默认关闭）。
_DEFAULT_DISABLED_TOOL_GROUPS: tuple[str, ...] = ("cordis",)

#: 平台内部辅助运行（ctx.auxiliary=True）额外禁用的全部核心工具与技能加载，只做轻量化单次补全。
_AUXILIARY_DISABLED_PLUGINS: tuple[str, ...] = (
    "tool-bash",
    "tool-pwsh",
    "tool-jobs",
    "tool-fs",
    "tool-fs-search",
    "tool-skill",
    "skill-filesystem",
    "mcp-resources",
    "plan-mode",
    "office-kit",
    "tool-document",
    "present",
    "file-reference-local",
    "deliverable-file-references",
    "tool-web",
    "tool-subagent",
    "tool-subagent-fork",
    "tool-subagent-control",
    "tool-agent-team",
    "tool-goal",
    "command-goal",
    "tool-todo",
    "cordis-host-runner",
    "tool-cordis",
)
```

> **已核实**：以上全部插件 `id` 均已在本地 `dsh 0.4.0-rc.1` 上通过 `dsh sdk --dump-default-config` 逐一验证存在。
> * 对用户填在 `disabled_tools` 里的自定义 Cordis id，需用 `re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token)` 校验，非法项忽略，避免注入非法 YAML。

#### 上下文与原生压缩配置换算函数（`_compaction_patch(ctx: AgentContext) -> dict[str, Any] | None`）

当 `ctx.context_limit_tokens` 与 `ctx.context_trigger_tokens` 均有效（正整数）且 `not ctx.auxiliary` 时，生成 `compaction-basic` 的 `config` 覆盖：

1. **已知模型窗口**：
   ```python
   model = ctx.model or self.default_model
   known_window = _OFFICIAL_MODEL_WINDOWS.get(model, _DEFAULT_MODEL_WINDOW)
   ```
2. **推导 `thresholdRatio`**：
   * 设 `limit = int(ctx.context_limit_tokens)`，`trigger = int(ctx.context_trigger_tokens)`。
   * 取比例：`policy_ratio = trigger / limit`。
   * 若用户手动设置了小于内核真实窗口的上限（`limit < known_window`），为保留官方 `/models` 动态目录能力而不修改 `llm-deepseek.models`，把触发点折算到内核窗口比例：`effective_ratio = min(policy_ratio, trigger / known_window)`。
   * 将 `threshold_ratio` 夹紧到 `[0.05, 0.95]`，保留 4 位小数（`round(val, 4)`）。
3. **计算安全 `headroomTokens`、`maxTokens`、`minSummaryTokens`**（防止触发 `dsh-compaction-basic/src/config.ts` 的 `TargetPressureConfigError`）：
   * `dsh-compaction-basic` 的硬约束：
     * `pressureBudget = contextWindow - headroomTokens > 0`
     * `thresholdTokens = floor(min(contextWindow * thresholdRatio, contextWindow - headroomTokens))`
     * `min(maxTokens, contextWindow - thresholdTokens) >= minSummaryTokens`
     * `minSummaryTokens <= maxTokens` 且均为正整数。
   * 安全计算公式：
     * `available_after_trigger = max(1024, known_window - int(known_window * threshold_ratio))`
     * `headroom = min(32_768, max(1024, available_after_trigger // 2))`
     * `summary_max = min(65_536, max(1024, available_after_trigger))`
     * `min_summary = min(16_384, summary_max, max(1024, available_after_trigger // 2))`
   * 产出配置：
     ```yaml
     - id: compaction-basic
       config:
         auto: true
         thresholdRatio: <threshold_ratio>
         headroomTokens: <headroom>
         maxTokens: <summary_max>
         minSummaryTokens: <min_summary>
     ```

#### `coda.patch.yml` 完整结构（由 `_overlay(ctx, home)` 生成）

按顺序输出以下 Cordis patch 块（所有标量字符串经 `_scalar()` 用 `json.dumps` 转义）：

1. **SDK 服务器配置**：
   ```yaml
   - id: sdk-jsonrpc-server
     config:
       maxTokensAsSuccess: false
       startupWaitMs: 0
   ```
2. **默认模型与推理强度**（有 `ctx.model` 或 `reasoning_effort` 时写入）：
   ```yaml
   - id: agent-default-model
     config:
       provider: "deepseek-official"
       model: "<ctx.model or deepseek-flash>"
       # 若有 reasoning_effort：
       reasoningEffort: "<effort>"
   ```
3. **权限与沙箱（永不卡死在审批）**：
   * `perm_mode = str(ctx.option("permission_mode") or "workspace-write")`
   * `cwd_val = ctx.workspace_dir or str(home)`
   * `add_dirs = [str(d) for d in as_list(ctx.option("add_dirs") or [])]`
   ```yaml
   - id: sandbox-policy
     config:
       mode: "<perm_mode>"
       workspaceRoot: "<cwd_val>"
       # 若 add_dirs 非空：
       additionalWritableRoots:
         - "<dir1>"
   - id: approval
     config:
       policy: "never"
   - id: permission
     config:
       presets:
         read-only:
           sandbox: "read-only"
           approval: "never"
         workspace-write:
           sandbox: "workspace-write"
           approval: "never"
         danger-full-access:
           sandbox: "danger-full-access"
           approval: "never"
   ```
4. **技能严格隔离**（非 `auxiliary` 时写入；`auxiliary` 时 `skill-filesystem` 已被禁用）：
   ```yaml
   - id: skill-filesystem
     config:
       includeDefaultRoots: false
       watch: false
       customSkillDirs:
         - "<home>/skills"
   ```
5. **原生压缩配置**（`_compaction_patch(ctx)` 非空时写入）。
6. **插件禁用列表**（去重保序逐条输出）：
   * 合并 `_HARD_DISABLED_PLUGINS` + 用户 `disabled_tools` 展开后的插件 id（`auxiliary=True` 时再合并 `_AUXILIARY_DISABLED_PLUGINS`）：
   ```yaml
   - id: "<plugin_id>"
     disabled: true
   ```

---

### 2.5 `resume_supported()` 与 `build_invocation()`

#### `resume_supported(self, ctx: AgentContext) -> bool`
```python
def resume_supported(self, ctx: AgentContext) -> bool:
    """dsh 只接受自己生成的 ``session-*`` 会话 id；切内核带来的外来 id 不能续接。"""
    return bool(ctx.session_id and str(ctx.session_id).startswith("session-"))
```

#### `build_invocation(self, ctx: AgentContext) -> Invocation`

1. **构造 `argv`**（launcher 参数 `--patch` 必须位于所有 app 参数之前；`sdk` 无 app 参数）：
   ```python
   argv = [self.executable or _BINARY, "sdk"]
   home = Path(ctx.home_dir) if ctx.home_dir else None

   if home is not None:
       home.mkdir(parents=True, exist_ok=True)
       overlay = home / _OVERLAY_FILE
       overlay.write_text(self._overlay(ctx, home), encoding="utf-8")
       if not ctx.auxiliary:
           mcp_patch = home / _MCP_FILE
           if mcp_patch.is_file():
               argv += ["--patch", str(mcp_patch)]
       argv += ["--patch", str(overlay)]

   argv += [str(item) for item in as_list(ctx.option("extra_args") or [])]
   ```
2. **环境变量 `env` 与 `AGENTS.md`**：
   ```python
   env = self.effective_env(ctx)
   env["DSH_PERMISSION_MODE"] = str(ctx.option("permission_mode") or "workspace-write")
   if not ctx.auxiliary:
       env.update(plan_required_http_env(ctx.mcp_servers or []).env_values)
   if home is not None:
       env["DSH_HOME"] = str(home)
       env["DSH_AGENTS_HOME"] = str(home / "agents")
       self._write_instructions(home, ctx.system_prompt)
   ```
   > 无 `home_dir` 且 `ctx.system_prompt` 非空时，通过 `_effective_prompt(ctx)` 返回 `f"{ctx.system_prompt}\n\n---\n\n{ctx.prompt}"`，避免修改 `ctx` 字段。
3. **首帧 `stdin`（`initialize` JSON-RPC 请求）与 `stdin_hold=True`**：
   ```python
   init_params: dict[str, Any] = {
       "cwd": ctx.workspace_dir or (str(home) if home is not None else os.getcwd()),
       "provider": "deepseek-official",
       "model": ctx.model or self.default_model,
       "approvalRequests": False,
       "capabilities": {"userQuestions": False},
   }
   effort = ctx.option("reasoning_effort")
   if effort:
       init_params["reasoningEffort"] = str(effort)

   init_frame = json.dumps(
       {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init_params},
       ensure_ascii=False,
   ) + "\n"

   return Invocation(
       argv=argv,
       env=env,
       cwd=ctx.workspace_dir,
       stdin=init_frame,
       stdin_hold=True,
   )
   ```

---

### 2.6 SDK 双向 JSON-RPC 状态机（`parse_line` 与 `finish`）

#### 请求 ID 约定

| Request ID | JSON-RPC Method | 触发时机 |
| --- | --- | --- |
| `1` | `initialize` | 随 `Invocation.stdin` 首帧发出 |
| `2` | `session/resume` | 收到 `id=1` 成功响应，且 `resume_supported(ctx)` 为真时发出 |
| `3` | `session/prompt` 或 `session/query` | 无旧会话时在 `id=1` 后立即发出；有旧会话时在 `id=2` 成功后发出 |
| `4` | `session/wait` | 收到 `id=3` 成功响应后发出 |
| `5` | `shutdown` | 收到 `id=4` 响应（或任意前置步骤报错）后发出 |

#### `run.state["sdk"]` 状态结构

```python
state = run.state.setdefault("sdk", {
    "session_id": None,            # 本轮实际使用的 session-* id
    "session_emitted": False,      # 是否已产出 session 事件
    "window_emitted": None,        # 已上报的 context.window（去重）
    "step_usage": None,            # 当前 step 累计的 usage dict
    "step_usage_complete": True,   # 是否有 attempt 缺 usage（对齐 dsh-headless 语义）
    "compaction": {},              # 暂存当前 compaction/start|summary 信息
    "query_command_id": None,      # 若执行了 /compact 等命令，记录其 commandId
    "command_response": None,      # session.query.completed 返回的 finalResponse
    "shutting_down": False,        # 是否已发出 shutdown
    "finished": False,             # 是否已收到 shutdown 响应并完成
    "turn_ended": False,           # 是否已收到本轮 turn/end
})
```

#### 状态流转规则（逐帧精确行为）

1. **发送辅助函数 `_send_rpc(run, req_id, method, params=None)`**：
   * 构造 `{"jsonrpc": "2.0", "id": req_id, "method": method}`（`params is not None` 时才附带 `"params": params`），序列化后追加 `"\n"` 调 `run.send(...)`。
2. **收尾辅助函数 `_begin_shutdown(run, state)`**：
   * 若 `state["shutting_down"]` 已为 `True`，直接返回；
   * 置 `state["shutting_down"] = True`，调 `_send_rpc(run, 5, "shutdown")`；
   * **严禁在此处立刻调用 `run.mark_done()`**，必须等待 `id=5` 的 `shutdown` 响应到达后再调用 `run.mark_done()`（确保 `dsh` 完成会话持久化刷盘再退出）。
3. **服务端反向请求（同时含 `"id"` 与 `"method"`）**：
   * 防御性应答，防止意外挂死：
     * `method == "approval/request"` → 回写 `{"jsonrpc": "2.0", "id": req_id, "result": {"outcome": "rejected"}}\n`；
     * `method == "user-question/ask"` → 回写 `{"jsonrpc": "2.0", "id": req_id, "result": {"cancelled": True}}\n`；
     * 其余未知方法 → 回写 `{"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not supported"}}\n`。
4. **JSON-RPC 响应处理（含 `"id"`、无 `"method"`）**：
   * **若存在 `"error"` 对象**：
     * `msg = err.get("message") or "DeepSeek Harness SDK 返回错误"`
     * 若 `rid == 5`（`shutdown` 自身出错）：直接 `state["finished"] = True; run.mark_done()`，不覆盖前面已有错误。
     * 否则：`run.state["is_error"] = True`，`yield error(f"DeepSeek Harness 错误：{msg}")`，调用 `_begin_shutdown(run, state)`。
   * **`rid == 1`（`initialize` 成功）**：
     * 若 `self.resume_supported(run.ctx)`：
       * `sid = str(run.ctx.session_id)`，`state["session_id"] = sid`
       * 发 `id=2`：`session/resume`，参数 `{"sessionId": sid, "permissionMode": str(run.ctx.option("permission_mode") or "workspace-write")}`
     * 否则（新会话）：
       * `sid = f"session-{uuid.uuid4()}"`，`state["session_id"] = sid`
       * 立即 `yield session(sid)`，`state["session_emitted"] = True`
       * 直接调用 `_send_prompt_or_query(run, state)`（发 `id=3`）。
   * **`rid == 2`（`session/resume` 成功）**：
     * 若尚未发 `session` 事件且 `run.session_id != state["session_id"]`：`yield session(state["session_id"])`，`state["session_emitted"] = True`；
     * 调用 `_send_prompt_or_query(run, state)`（发 `id=3`）。
   * **`_send_prompt_or_query(run, state)` 规则**：
     * `prompt_text = self._effective_prompt(run.ctx)`
     * `stripped = prompt_text.lstrip()`
     * `is_compact_cmd = stripped.startswith("/compact") and (len(stripped) == 8 or stripped[8].isspace())`
     * 若 `is_compact_cmd`：发 `id=3` `session/query`，参数 `{"sessionId": sid, "contentBlocks": [{"type": "text", "text": prompt_text.strip()}]}`；
     * 否则：发 `id=3` `session/prompt`，参数 `{"sessionId": sid, "contentBlocks": [{"type": "text", "text": prompt_text}]}`。
   * **`rid == 3`（`session/prompt` 或 `session/query` 成功）**：
     * 若 `result.get("kind") == "command"`：记录 `cmd_id = (result.get("execution") or {}).get("commandId")` 到 `state["query_command_id"]`；
     * 统一发 `id=4` `session/wait`（`{"sessionId": sid}`）。
   * **`rid == 4`（`session/wait` 成功）**：
     * 若 `state.get("query_command_id")` 非空且 `not run.emitted_text`：`yield text_delta(state.get("command_response") or "已完成内核上下文压缩。")`；
     * 调用 `_begin_shutdown(run, state)`（发 `id=5`）。
   * **`rid == 5`（`shutdown` 成功）**：
     * `state["finished"] = True`
     * `run.mark_done()`

5. **通知处理（含 `"method"`、无 `"id"`）**：
   * **`method == "session.event"`**：
     * **过滤子代理事件**：只处理 `params.get("sessionId") == state.get("session_id")` 的主会话事件；不同 `sessionId` 的子代理事件直接忽略（避免污染主会话的正文、用量与工具列表）。
     * 分发给 `_dispatch_session_event(params.get("event") or {}, run, state)`。
   * **`method == "session.query.completed"`**：
     * 若 `params.get("sessionId") == state.get("session_id")`：记录 `params.get("finalResponse")` 到 `state["command_response"]`。
   * **`method == "subagent.started"`**：
     * `yield log(f"子代理已启动（{params.get('childSessionId') or ''}）", "info")`
   * **`method == "subagent.finished"`**：
     * `status = params.get("status") or "ok"`
     * `yield log(f"子代理已结束（{params.get('agentId') or ''} · {status}）", "info")`
   * **`method == "session.status"`**：忽略。

---

### 2.7 全量 `SessionEvent` 映射规格（`_dispatch_session_event`）

`event = params["event"]`，`etype = event.get("type")`，`data = event.get("data") or {}`：

1. **`request/context`**：
   * 取 `cw = data.get("contextWindow")`；
   * 若 `isinstance(cw, (int, float)) and not isinstance(cw, bool) and cw >= 1` 且 `int(cw) != state["window_emitted"]`：
     * `state["window_emitted"] = int(cw)`
     * `yield context_window(int(cw))`
2. **`compaction/start`**：
   * `is_manual = data.get("sourceCommandId") is not None`
   * `state["compaction"] = {"trigger": "manual" if is_manual else "auto", "pre_tokens": None}`
   * `yield log("内核正在手动压缩上下文…" if is_manual else "内核正在自动压缩上下文…", "info")`
3. **`compaction/summary`**：
   * `comp = state.setdefault("compaction", {"trigger": "auto"})`
   * `shadowed = data.get("shadowedTokenCount")`
   * 若 `isinstance(shadowed, (int, float)) and not isinstance(shadowed, bool) and shadowed > 0`：`comp["pre_tokens"] = int(shadowed)`
   * `seqs = data.get("shadowedSeqs")`
   * 若 `isinstance(seqs, list) and seqs`：`comp["messages_summarized"] = len(seqs)`
   * 若 `isinstance(data.get("usage"), dict) and data["usage"]`：`yield usage_raw(data["usage"])`（**不发 `context_usage`**，摘要请求的上下文不代表主对话窗口）。
4. **`compaction/end`**：
   * `err = data.get("error")`
   * `comp = state.pop("compaction", None) or {}`
   * 若 `err`：`yield log(f"内核上下文压缩失败：{err}", "warn")`
   * 否则：过滤 `None` 后 `yield context_compacted(**meta)`。
5. **`compaction/prune`**：
   * `yield log(f"内核已剪枝历史工具输出（约 {data.get('shadowedTokenCount') or 0} tokens）", "debug")`
6. **`assistant/attempt`**：
   * 从 `data.get("stream")` 中提取最后一个 `type == "usage"` 记录的 `usage` dict（与 `dsh-headless/src/json-stream.ts:streamUsage` 一致），调用 `_accumulate_step_usage(state, attempt_usage)`。
7. **`assistant/message`**：
   * 先累加 usage：`msg_usage = data.get("usage") or _extract_stream_usage(data.get("stream"))`，调用 `_accumulate_step_usage(state, msg_usage)`。
   * 遍历 `(data.get("message") or {}).get("content") or []`：
     * `block.get("type") == "reasoning"` 且 `block.get("text")` → `yield thinking_delta(str(block["text"]))`
     * `block.get("type") == "text"` 且 `block.get("text")` → `yield text_delta(str(block["text"]))`
8. **`step/end`**：
   * 取出 `raw_usage = state["step_usage"]` 与 `complete = state["step_usage_complete"]`，并立即重置 `state["step_usage"] = None; state["step_usage_complete"] = True`；
   * 若 `complete and isinstance(raw_usage, dict) and raw_usage`：
     * `yield usage_raw(raw_usage)`
     * `window = context_tokens(raw_usage, protocol=PROTOCOL_DEEPSEEK)`
     * 若 `window`：`yield context_usage(window)`
9. **`tool/call`**：
   * `name = str(data.get("name") or "tool")`
   * `call_id = data.get("callId")`
   * `raw_args = data.get("arguments")`：若是 `str` 尝试 `json.loads`（空字符串视为 `{}`，解析失败或非 `dict` 包装为 `{"input": raw_args}`）；若本就是 `dict` 直接用。
   * `yield tool_call(name, call_id, **arguments)`
10. **`tool/result`**：
    * **关键过滤**：`if event.get("surfaceOp") != "append": return`（跳过压缩替换产生的历史回放节点，防止重复 `callId`）。
    * `message = data.get("message") or {}`
    * `call_id = message.get("toolCallId")`
    * `is_error = bool(message.get("isError"))`
    * 从 `message.get("content") or []` 抽取文本块（`block.get("type") == "text"` 拼接 `block.get("text")`，否则回落 `flatten_content`）；
    * 若 `is_error` 且抽取文本为空、但 `data.get("error")` 存在（`{name, code, reason}`）：拼装 `[code] reason` 或 `flatten_content(data["error"])` 作为错误输出。
    * `yield tool_result(call_id, output, is_error)`
11. **`todo/write`**：
    * 读取 `todos = data.get("todos")`（列表，每项 `{content: str, status: "pending"|"in_progress"|"completed"}`）；
    * 归一到 `run.task_card_block`（与 `backend/app/agents/builtin/codebuddy_cli.py:948-968` 格式完全一致）：
      * 过滤空 `content`，有效项不足 2 条时置 `run.task_card_block = None`；
      * 否则：
        ```python
        run.task_card_block = {
            "action": "create",
            "title": items[0]["text"][:200] or "任务进度",
            "items": [
                {
                    "id": f"todo-{idx + 1}",
                    "text": item["text"][:120],
                    "status": item["status"],
                    "done": item["status"] == "completed",
                }
                for idx, item in enumerate(items)
            ],
        }
        ```
12. **`turn/end`**：
    * `state["turn_ended"] = True`
    * `reason = data.get("reason") or {}`
    * `kind = str(reason.get("kind") or "")`
    * `kind in ("", "completed")`：正常；
    * `kind == "error"`：
      * 提取 `err = reason.get("error") or {}`，`code = err.get("code")`，`msg = err.get("message")`；
      * 组装明确错误信息（如 `f"DeepSeek Harness 执行失败（{code}）：{msg}"` 或回落 `f"DeepSeek Harness 以「{kind}」结束"`）；
      * `run.state["is_error"] = True`，`yield error(...)`；
    * `kind == "max-tokens"`：
      * `run.state["is_error"] = True`，`yield error("DeepSeek Harness 达到单步输出上限（max-tokens）")`；
    * 其他非 `completed`（`aborted` / `blocked` / `interrupted` 等）：
      * `run.state["is_error"] = True`，`yield error(f"DeepSeek Harness 以「{kind}」结束")`。
13. **其他 `SessionEvent`**：按 debug 日志记录或静默忽略，不中断运行。

#### `_accumulate_step_usage` 规则（对齐 `dsh-headless/src/json-stream.ts:addUsage`）

* 若 `next_usage` 不是非空 `dict`：`state["step_usage_complete"] = False`，返回。
* 若 `state["step_usage"] is None`：拷贝一份 `next_usage` 存下。
* 否则：
  * 必选累加：`inputTokens`、`outputTokens`；
  * 可选桶（`totalTokens`、`cacheReadTokens`、`cacheWriteTokens`、`reasoningTokens`）：仅当两边都存在且为数值（非 bool）时相加，否则省略该键。

#### `AgentRun.finish()` 兜底

定义私有子类 `_DeepSeekHarnessRun(AgentRun)` 覆写 `finish()`，并在 `DeepSeekHarnessAgent.create_run(ctx)` 返回：
* 如果进程提前 EOF（`not state.get("finished")` 且 `not self.state.get("is_error")` 且 `not state.get("turn_ended")` 且 `not self.emitted_text`）：
  * `self.state["is_error"] = True`
  * `yield error("DeepSeek Harness SDK 进程在完成前意外退出")`

---

## 3. 模块二：`backend/app/agents/metering.py` 轻量补齐

* 在 `backend/app/agents/metering.py` 的 `_SHAPE_BY_PROTOCOL` 中补充：
  ```python
  PROTOCOL_DEEPSEEK: RESPONSE_SHAPE_ANTHROPIC,
  ```
* **兼容性注意**：`backend/tests/test_usage_normalize.py:255` 显式断言了 `m.rules_for(m.PROTOCOL_DEEPSEEK).reasoning_in_output is False`。本次改造**不要**改动 `PROTOCOL_DEEPSEEK` 的 `reasoning_in_output` 字段，保持现有计费单测完全通过。

---

## 4. 模块三：测试用例更新与新增

### 4.1 重构 `backend/tests/test_deepseek_harness.py`

覆盖以下完整测试矩阵：

1. **启动与首帧**：
   * `argv[:2] == ["dsh", "sdk"]`、`--patch` 含 `coda-mcp.patch.yml`（存在时）与 `coda.patch.yml`、`invocation.stdin_hold is True`；
   * `stdin` 首帧是合法 JSON-RPC 2.0 `initialize` 请求（含 `cwd`、`provider: "deepseek-official"`、`model`、`reasoningEffort`、`approvalRequests: false`、`capabilities: {"userQuestions": false}`）；
   * `env` 含 `DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL`、`DSH_HOME`、`DSH_AGENTS_HOME`、`DSH_PERMISSION_MODE`；
   * `$DSH_HOME/AGENTS.md` 写入人格，人格为空时删除旧文件；无 `home_dir` 时人格拼入后续 `session/prompt` 文本。
2. **三层插件 patch 验证**：
   * `_HARD_DISABLED_PLUGINS` 全部写入 `disabled: true`；
   * 默认 `disabled_tools` 关闭 `cordis`（`cordis-host-runner`、`tool-cordis` 为 `disabled: true`），但 `office-kit`、`tool-document`、`tool-web`、`tool-todo` 等默认启用；
   * 用户设 `disabled_tools: ["document", "web"]` 时对应插件行均写入 `disabled: true`；用户显式设 `disabled_tools: []` 时 `cordis` 不再被禁用；
   * `add_dirs` 正确写入 `sandbox-policy.config.additionalWritableRoots`；
   * `permission` 三档 preset 的 `approval` 全部覆写为 `"never"`；
   * `auxiliary=True` 时不挂载 `coda-mcp.patch.yml`、禁用全部 `_AUXILIARY_DISABLED_PLUGINS`、不注入 MCP 身份环境变量。
3. **内置技能编目验证**：
   * 用 `tmp_path` 构造模拟 `@deepseek-ai/dsh` 包目录结构（含 `dsh-skill-office/assets/office/SKILL.md` 与 `dsh-agent-preset/skills/dsh-doc/SKILL.md`、`dsh-upgrade-plugin/SKILL.md`），monkeypatch `shutil.which`（分别测 Windows `.cmd` 与 POSIX 软链）；
   * 断言 `skill_roots()` 返回用户根（`source_kind="user"`, `installable=True`）+ 两个内置根（`source_kind="system"`, `installable=False`）；
   * 断言 `discover_skills()` 扫出 `office`、`dsh-doc`、`dsh-upgrade-plugin` 三个技能，且运行时 `coda.patch.yml` 仍禁用 `skill-office` 并锁定 `skill-filesystem` 仅扫描 `<home>/skills`。
4. **会话续接与 `resume_supported()`**：
   * `session_id="session-abc"` → `resume_supported(ctx)` 为 `True`，`initialize` 响应后先发 `session/resume`（带 `permissionMode`），再发 `session/prompt`；
   * `session_id="sess-42"`（外来 id）或 `None` → `resume_supported(ctx)` 为 `False`，`initialize` 响应后生成 `session-*`、产出 `session` 事件、跳过 `session/resume` 直接发 `session/prompt`。
5. **完整 SDK JSON-RPC 事件流**：
   * 端到端喂入：`initialize` 响应 → `session/prompt` 响应 → `session.event`（`request/context` → `assistant/attempt` → `assistant/message` 含 `reasoning`+`text` → `tool/call` → `tool/result(surfaceOp="append")` → `tool/result(surfaceOp={"op":"replace",...})` 被过滤 → `todo/write` → `step/end` → `compaction/start` → `compaction/summary` → `compaction/end` → `turn/end`）→ `session/wait` 响应 → `shutdown` 响应；
   * 断言：
     * `run.take_outbound()` 依次发出 `session/prompt`、`session/wait`、`shutdown`，且只在 `shutdown` 响应后 `run.done is True`；
     * 产出 `context.window`（`1_048_576`）、`thinking.delta`、`message.delta`、`tool.call`、`tool.result`（仅一条，无重复）、`usage.raw`（含跨 attempt 累加）、`context.usage`、`context.compacted`（含 `trigger="auto"` 与 `pre_tokens`）；
     * `run.task_card_block` 正确生成（>= 2 项建卡，1 项为 `None`）；
     * 子代理 `session.event`（不同 `sessionId`）不会污染主会话事件流，`subagent.started` / `subagent.finished` 记入 info 日志。
6. **原生 `/compact` 流程**：
   * `prompt="/compact"` → `id=3` 发出 `session/query`（而非 `session/prompt`），收到 `kind="command"` 响应 + `compaction/*` + `session.query.completed` + `session/wait` → 产出 `context.compacted(trigger="manual", ...)` 及非空回复，正常 `shutdown`。
7. **错误处理与边界场景**：
   * `turn/end` 为 `reason={"kind": "error", "error": {"code": "RATE_LIMIT", "message": "too many requests"}}` → 错误事件包含 `RATE_LIMIT` 和 `too many requests`，`run.state["is_error"] is True`；
   * `tool/result` 正文为空但 `data.error` 非空 → `tool.result` 输出包含错误码与原因；
   * JSON-RPC 请求返回 `error` 帧 → 立即发 `error` 事件并触发 `shutdown`；
   * 收到意外服务端反向请求 `approval/request` → 自动回写 `rejected` 不死锁；
   * 进程意外提前 EOF → `run.finish()` 产出 `error` 事件；
   * Node 版本校验：`24.22` / `25.0` / `26.13` 隐藏提示，`24.12` / `22.14` / `None` 保留提示。
8. **既有测试保留**：
   * MCP 挂载（`coda-mcp.patch.yml`、`stdio` / `streamable-http` / 跳过 `sse` / 空列表）、本机 MCP 扫描、`selectable`、`descriptor` 等测试全部保留并通过。

### 4.2 更新 `backend/tests/test_native_compaction.py`

新增 2 个测试用例：
1. `test_deepseek_harness_injects_compaction_patch`：验证 `context_limit_tokens=1_048_576, context_trigger_tokens=838_860`、`context_limit_tokens=200_000, context_trigger_tokens=160_000` 及 `context_limit_tokens=32_000, context_trigger_tokens=25_600` 生成的 `compaction-basic` patch 数值合法，且满足 `thresholdRatio`、`headroomTokens`、`maxTokens`、`minSummaryTokens` 全部约束；
2. `test_deepseek_harness_auxiliary_skips_compaction_patch`：验证 `auxiliary=True` 时不写入 `compaction-basic` 覆盖。

---

## 5. 模块四：文档同步（`docs/cli/deepseek-harness.md`）

需同步更新以下章节：
* **§1 元数据与能力**：Node.js 要求更新为 `≥ 24.22`；描述更新为 `dsh sdk` 双向 JSON-RPC。
* **§3 运行协议**：重写为 `dsh sdk --patch ...`、`stdin_hold=True` 与 JSON-RPC 2.0 握手流程、`coda.patch.yml` 三层插件治理与权限覆写。
* **§4 事件解析**：重写为全量 `SessionEvent` 映射表（含 `request/context`、`compaction/*`、`todo/write`、`subagent.*`、`turn/end`）。
* **§6 上下文与压缩**：更新为 ✅ 真实窗口（`context.window`）、✅ 原生压缩双向同步（`compaction-basic` + `context.compacted` + `/compact`）、✅ `resume_supported()` 消除切内核首轮失忆。
* **§7 技能**：补充 `skill_roots()` 扫描 `@deepseek-ai/dsh` 内置技能（`office`、`dsh-doc`、`dsh-upgrade-plugin`，来源 `system`，只读编目、按需分配）及 `office` 技能与 `tool-document` 的联动机制。
* **§11 配置项**：补充 `disabled_tools`（默认 `["cordis"]`）与 `add_dirs`，更新 `extra_args` 说明。
* **§12 已知限制**：移除已解决的「无原生压缩」「不报真实窗口」「切内核失忆」「无 `--model`」旧限制，补充「依赖 dsh 0.4+ SDK profile」「仍为步级输出非逐 token 流式」。

---

## 6. 验证与验收清单（执行完必须全部跑通）

### 6.1 自动化回归测试

```powershell
# 1. 目标单测与守卫
pytest backend/tests/test_deepseek_harness.py backend/tests/test_native_compaction.py backend/tests/test_usage_wiring.py backend/tests/test_usage_normalize.py backend/tests/test_mcp_cli_identity.py backend/tests/test_context.py backend/tests/test_architecture.py backend/tests/test_docs_consistency.py -v

# 2. 完整后端测试套件
pytest backend/tests -q
```

### 6.2 本机 `dsh 0.4.0-rc.1` 真机冒烟（零 API 费用验证）

1. **Patch Schema 与裁剪校验**：
   * 用 Python 调 `DeepSeekHarnessAgent().build_invocation(ctx)` 生成真实 `coda.patch.yml` 到临时目录；
   * 运行 `dsh sdk --patch <coda.patch.yml> --dump-config`；
   * **必须确认**：退出码为 `0`（无任何 Schemastery 报错）；A 类插件全部 `disabled: true`；`cordis-host-runner` / `tool-cordis` 默认 `disabled: true`；`office-kit` / `tool-document` 默认启用；`skill-filesystem.config.customSkillDirs` 仅包含 `<home>/skills`（不含 `dsh-agent-preset`）；`permission` 三档 preset 均为 `approval: never`；`compaction-basic` 数值正确。
2. **SDK JSON-RPC 握手与退出校验**：
   * 启 `dsh sdk --patch <coda.patch.yml>` 子进程，往 stdin 写入 `initialize` 帧 → 断言收到 `{"jsonrpc":"2.0","id":1,"result":{"serverInfo":{"name":"deepseek-harness-sdk-runtime",...}}}` → 再写入 `shutdown` 帧 → 断言收到 `id=5` 空 result 响应且进程以退出码 `0` 干净退出、无残留进程。
3. **内置技能编目实测**：
   * 在含本机 `dsh` 的 `PATH` 环境下调用 `get_agent("deepseek-harness").discover_skills()`，断言能扫到 `office`、`dsh-doc`、`dsh-upgrade-plugin` 三个技能，且 `source_kind == "system"`。
