# 进程内 OpenAI 兼容内核 · 运行时架构升级方案

> 状态：**待开工（方案）**。
> 基线：Coda `main` 当前工作区，2026-12-03；LobeHub 参考版本 `c6d0a091`（2026-12-03，v2.3.6）。
> 代码是唯一事实来源；本文与代码冲突时以代码为准。
>
> 前置文档：
> - `docs/计划任务/openai-harness-mcp-skills-plan.md`（P1–P4 已实现：最小 MCP 客户端、技能索引、`read_skill`）
> - `docs/cli/openai-harness.md`（当前内核说明）
> - `docs/架构/architecture.md`（分层、事件协议、扩展点）
> - `docs/功能文档/skills-mechanism.md`（技能编目 / 分配 / 物化）
> - `AGENTS.md` §1 铁律、§2 分层、§3.5 `AgentContext`、§3.8 技能契约、§3.9 MCP 契约
>
> 参考实现（只读，不复制代码）：
> - LobeHub `packages/agent-runtime`（指令 + 执行器状态机）
> - LobeHub `packages/context-engine`（工具集、技能索引、上下文压缩）
> - LobeHub `apps/server/src/services/toolExecution`、`services/mcp`（工具派发、MCP 连接池）

---

## 0. 背景与结论

### 0.1 为什么要升级

当前 `openai-harness` 的内核是一个**单进程线性循环**：

```
stream()
  └─ for step in range(max_steps):
       ├─ POST /chat/completions（手写 SSE）
       ├─ 收集 tool_calls
       ├─ read_skill / McpPool / WorkspaceTools
       └─ 拼 messages，继续
```

它已经能工作，但和 LobeHub 这类成熟实现相比，缺少四类机制：

1. **决策与执行没有分层**：循环、模型调用、工具派发、技能读取、MCP 连接揉在一个函数里，难以单测、难以扩展。
2. **工具集没有统一清单**：内置工具、技能工具、MCP 工具各自拼 `tools: list[dict]`，命名、长度、allow-list、审批标记都没有统一入口。
3. **技能只能“读”，不能“激活 + 执行”**：模型拿到 `SKILL.md` 后只能靠通用 `run_shell` 猜路径。
4. **MCP 只有最小客户端**：没有会话失效重试、工具清单刷新、交互（elicitation）兜底。

### 0.2 为什么不直接抄 LobeHub 代码

| 约束 | 结论 |
| --- | --- |
| 许可 | LobeHub 根 `LICENSE` 是 **LobeHub Community License**（Apache 2.0 + 商用衍生需授权），与 Coda 的 MIT 不兼容；不能直接并入再商用分发 |
| 技术栈 | LobeHub 是 TS/Next.js monorepo；运行时最小闭包约 19.5 万行（`agent-runtime` 3.6 万 + `context-engine` 5 万 + 类型/提示词/工具等） |
| 平台耦合 | 服务端 `AgentRuntime` / `toolExecution` / `aiAgent` 约 15 万行，依赖 PostgreSQL、Redis、设备网关、QStash |
| 维护 | LobeHub canary 高速迭代，整仓 fork 会持续落后 |

### 0.3 结论

**抄架构契约，不抄代码。** 在 `agents/harness/` 新建纯逻辑叶子包，把“指令状态机 + 统一工具引擎 + 技能激活/执行 + MCP 连接池”拆出来；适配器只实现 I/O，框架层保持持久化职责。

分阶段落地，MVP（P0–P4）**不动数据库、不动前端、不新增依赖、不改事件协议**。

---

## 1. 目标与非目标

### 1.1 目标

1. 把 `openai-harness` 的循环改成**指令状态机**：
   - `call_llm` / `call_tool` / `call_tools_batch` / `finish` 为基础指令；
   - 预留 `request_human_approve` / `compress_context`。
2. 建立**统一工具引擎**：
   - 内置工具、技能工具、MCP 工具统一注册；
   - 线上函数名统一规范化（非法字符、64 字符上限）；
   - 支持 allow-list 与 `human_intervention` 标记。
3. 技能升级为**激活 + 参考文件 + 技能内执行**：
   - `activate_skill(name)`；
   - `read_reference(name, path)`；
   - `exec_skill(command)`（在已激活技能目录内执行）。
4. MCP 补齐三个工程能力：
   - 会话失效自动重建一次；
   - 工具清单按需刷新；
   - elicitation 请求的安全兜底（v1 拒绝并告警）。
5. 保持现有外部行为不变：
   - 事件序列、配置项、技能 / MCP 物化路径、取消 / 超时 / 凭据擦除全部保留；
   - 不新增第三方依赖；
   - MVP 不改前端、不改数据库。

### 1.2 非目标（本方案不做）

- 不移植 LobeHub `model-runtime`（多供应商统一层）；继续使用现有 OpenAI 兼容 `/chat/completions`。
- 不移植 LobeHub `context-engine` 全量；只借鉴“工具集 / 技能索引 / 压缩”三个机制。
- 不引入 Redis、QStash、PostgreSQL、设备隧道、MCP Apps / UI 资源。
- 不做 MCP 的 `sampling` / `roots` / `prompts` / `resources`；仍只做 `tools`。
- 不做跨进程 Node sidecar；保持单 Python 进程。
- P5 之前不做跨轮状态持久化与人工审批。

---

## 2. 现状与目标形态

### 2.1 现状

| 层 | 位置 | 现状 |
| --- | --- | --- |
| 循环 | `agents/builtin/openai_harness.py` | `for step in range(max_steps)`，直接调 HTTP |
| 内置工具 | `agents/builtin/harness_tools.py` | `TOOL_SPECS` + `WorkspaceTools` |
| 技能 | `agents/builtin/harness_skills.py` | `<available_skills>` 索引 + 只读 `read_skill` |
| MCP | `agents/builtin/harness_mcp.py` | 最小客户端：stdio/http/sse，只做 `tools` |
| 事件 | `agents/events.py` | 统一协议；运行层消费并落库 |

### 2.2 目标形态

```
openai_harness.stream()
  └─ run_harness_loop(brain, host, state)
       ├─ brain.plan(state) → Instruction[]
       ├─ executors：
       │    call_llm / call_tool / call_tools_batch
       │    / request_human_approve / compress_context / finish
       ├─ host.call_llm()        （OpenAI 兼容，手写 SSE 保留）
       ├─ host.execute_tool()    （ToolsEngine 统一派发）
       └─ host.save_state()      （P0–P4：内存；P5：SQLite）
```

### 2.3 目录落点

```
backend/app/agents/harness/
├── __init__.py
├── protocols.py      # HarnessHost / StateSink / LLMResult / ToolResult
├── state.py          # HarnessState / HarnessStatus
├── instructions.py   # Instruction 联合类型 + ToolCall
├── brain.py          # HarnessBrain 协议 + GeneralHarnessBrain
├── loop.py           # run_harness_loop
├── executors.py      # 各指令执行器
├── tools.py          # ToolManifest / ToolsEngine / ToolNameResolver
├── skills.py         # 技能索引 / activate_skill / read_reference / exec_skill
├── mcp_client.py     # 由 builtin/harness_mcp.py 迁移
└── workspace.py      # 由 builtin/harness_tools.py 迁移

backend/app/agents/builtin/openai_harness.py   # 变薄：只做 Host 实现 + 注册
backend/app/runtime/harness_store.py           # P5 才新增：SQLite 状态存储
```

> `agents/harness/` 是**叶子包**：只允许依赖 `agents/base.py`、`agents/events.py`、
> `agents/skills.py`、`agents/mcp.py`、`app.egress`、`app.credentials`、标准库与 `httpx`。
> 需要同步更新 `AGENTS.md` §1.2 白名单，并新增架构守卫测试。

---

## 3. 核心契约

### 3.1 `HarnessState`

```python
# agents/harness/state.py
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class HarnessStatus(str, Enum):
    RUNNING = "running"
    WAITING_FOR_HUMAN = "waiting_for_human"
    DONE = "done"
    ERROR = "error"


@dataclass(slots=True)
class HarnessState:
    status: HarnessStatus = HarnessStatus.RUNNING
    step: int = 0
    max_steps: int = 12
    #: 只存“决策所需”的消息；完整 transcript 在消息表里。
    messages: list[dict[str, Any]] = field(default_factory=list)
    pending: list["ToolCall"] = field(default_factory=list)
    activated_skills: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    #: 连续「工具名不存在」的轮数；命中后注入纠正提示，超过阈值终止。
    unresolved_rounds: int = 0
    #: P5 审批决定：approve / reject。
    decision: str | None = None
    last_error: str | None = None

    def to_json(self) -> dict[str, Any]: ...

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "HarnessState": ...
```

### 3.2 指令与工具调用

```python
# agents/harness/instructions.py
@dataclass(slots=True)
class ToolCall:
    id: str
    name: str          # 线上函数名
    arguments: str     # 原始 JSON 字符串
    identifier: str    # 归属：builtin / skill / mcp slug
    api_name: str


@dataclass(slots=True)
class CallLLM:
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    allowed: set[str] | None = None


@dataclass(slots=True)
class CallTool:
    call: ToolCall


@dataclass(slots=True)
class CallToolsBatch:
    calls: list[ToolCall]


@dataclass(slots=True)
class RequestHumanApprove:
    call: ToolCall


@dataclass(slots=True)
class CompressContext:
    reason: str


@dataclass(slots=True)
class Finish:
    reason: str


Instruction = (
    CallLLM
    | CallTool
    | CallToolsBatch
    | RequestHumanApprove
    | CompressContext
    | Finish
)
```

### 3.3 `HarnessHost`（适配器实现，I/O 都在这里）

```python
# agents/harness/protocols.py
class HarnessHost(Protocol):
    ctx: AgentContext

    async def call_llm(self, payload: dict[str, Any]) -> "LLMResult": ...
    async def execute_tool(self, call: "ToolCall") -> "ToolResult": ...
    def emit(self, event: AgentEvent) -> None: ...
    async def save_state(self, state: HarnessState) -> None: ...
    def cancelled(self) -> bool: ...
    def remaining_seconds(self) -> float | None: ...
```

### 3.4 `HarnessBrain`

```python
# agents/harness/brain.py
class HarnessBrain(Protocol):
    async def plan(self, state: HarnessState) -> list[Instruction]: ...


class GeneralHarnessBrain:
    """对应 LobeHub 的 GeneralChatAgent：

    - 有待执行工具 → CallToolsBatch
    - 有审批决定 → CallTool / Finish
    - 否则 → CallLLM
    """

    async def plan(self, state: HarnessState) -> list[Instruction]:
        if state.status is HarnessStatus.WAITING_FOR_HUMAN:
            return self._plan_decision(state)
        if state.pending:
            return [CallToolsBatch(state.pending)]
        if state.step >= state.max_steps:
            return [Finish("max_steps")]
        return [CallLLM(state.messages, self.tools.generate())]
```

### 3.5 循环

```python
# agents/harness/loop.py
async def run_harness_loop(brain, host, state) -> HarnessState:
    while state.status is HarnessStatus.RUNNING:
        if host.cancelled():
            state.status = HarnessStatus.ERROR
            state.last_error = "cancelled"
            break
        for instr in await brain.plan(state):
            state = await EXECUTORS[type(instr)](instr, state, host)
            state.step += 1
            await host.save_state(state)
            if state.status is not HarnessStatus.RUNNING:
                break
    return state
```

> 与 LobeHub 的差异：不搞 10 个 transport、不做每步分布式锁；`save_state` 在 MVP 是
> 内存实现，P5 才换成 SQLite。

---

## 4. 统一工具引擎

```python
# agents/harness/tools.py
@dataclass(slots=True)
class ToolManifest:
    identifier: str
    api_name: str
    description: str
    parameters: dict[str, Any]
    type: str = "builtin"             # builtin | skill | mcp
    human_intervention: str = "never" # never | required
    ordered: bool = False
    serialize_by: str | None = None   # 例如 "path"：同文件串行

    def wire_name(self) -> str: ...


class ToolsEngine:
    def register(self, manifest: ToolManifest) -> None: ...
    def tools(self) -> list[dict[str, Any]]: ...       # OpenAI function schema
    def resolve(self, wire_name: str) -> ToolManifest | None: ...
    def allowed(self, names: set[str] | None) -> list[dict[str, Any]]: ...
```

### 4.1 命名策略（保持现有名字，避免模型行为漂移）

| 类型 | 线上名 |
| --- | --- |
| 内置 | `run_shell` / `read_file` / `write_file` / `list_dir` |
| 技能 | `activate_skill` / `read_reference` / `exec_skill` |
| MCP | `mcp__<slug>__<tool>`（沿用现状） |

统一规范化：

```python
def normalize(name: str) -> str:
    """非法字符替换为下划线；超过 64 字符时保留前 55 位 + 8 位摘要。"""
```

> 保留现有 MCP 前缀，不做 LobeHub 的 `identifier____api` 迁移，降低回归风险。

---

## 5. 技能：从“只读”到“激活 + 执行”

### 5.1 提示词

保留现有 `<available_skills>` 渲染（`render_skill_index`），只改使用说明：

```text
当任务与某个技能描述匹配时，先调用 activate_skill 读取完整说明，
再按说明执行；需要参考文件时调用 read_reference。
```

### 5.2 三个工具

```python
ACTIVATE_SKILL = ToolManifest(
    identifier="skill",
    api_name="activate_skill",
    type="skill",
    description="激活一个技能，返回 SKILL.md 正文与资源清单。",
    parameters={"name": {"type": "string"}},
)

READ_REFERENCE = ToolManifest(
    identifier="skill",
    api_name="read_reference",
    type="skill",
    description="读取已激活技能中的参考文件。",
    parameters={"name": {"type": "string"}, "path": {"type": "string"}},
)

EXEC_SKILL = ToolManifest(
    identifier="skill",
    api_name="exec_skill",
    type="skill",
    description="在已激活技能目录中执行命令（技能自带脚本 / 依赖）。",
    parameters={"command": {"type": "string"}, "description": {"type": "string"}},
)
```

### 5.3 实现要点

- `activate_skill(name)`：
  - 按 `slug` / `name` / 目录名做大小写不敏感匹配；
  - 读 `SKILL.md`，追加资源树（`files` 列表）；
  - 把技能记进 `state.activated_skills`；
  - 路径限制在技能根内，禁止 `..`、绝对路径、隐藏文件。
- `read_reference(name, path)`：复用现有 `SkillReader`，只允许已激活技能。
- `exec_skill(command)`：
  - `cwd` = 最近一次 `activate_skill` 的目录（没有则 workspace）；
  - 复用 `WorkspaceTools` 的超时、8 KiB 截断、凭据注入与 scrub；
  - 不新增依赖，使用 `asyncio.create_subprocess_shell`。
- 保留 `read_skill` 作为**不对外声明**的兼容别名（仅用于回放旧 transcript），
  新提示词只出现 `activate_skill`。

---

## 6. MCP：补三个工程能力

现有 `harness_mcp.py` 已覆盖 `stdio` / `http` / `sse`，保留传输实现，只补：

### 6.1 会话失效重试

```python
_STALE_HINTS = ("No valid session ID", "session not found", "-32000")


async def call_with_retry(conn, name, args):
    try:
        return await conn.call_tool(name, args, timeout)
    except McpError as exc:
        if not _is_stale(exc):
            raise
        await conn.reconnect()
        return await conn.call_tool(name, args, timeout)
```

### 6.2 工具清单刷新

- `McpPool.connect_all()` 后缓存 `list_tools()`；
- 新增 `refresh(server_slug)`，在工具名解析失败时尝试一次；
- 保持 32 / 64 上限与描述、schema 截断。

### 6.3 Elicitation（两版）

- **v1（本方案 MVP）**：服务端发来 `elicitation/create` 时返回
  `{"action": "decline"}`，同时产出 `log("该 MCP 需要交互，已拒绝", "warn")`。
  不阻塞主循环，行为可预期。
- **v2（P5 可选）**：把 `HarnessState` 置为 `WAITING_FOR_HUMAN`，
  事件中带 `payload.elicitation`，前端弹表单，API 回填后恢复。
  依赖状态持久化，不与 MVP 混做。

---

## 7. 分阶段实施

### P0（第 1 周）：地基 + 工具引擎

| 任务 | 产出 | 验收 |
| --- | --- | --- |
| 建 `agents/harness/` 叶子包 | `state.py` / `instructions.py` / `protocols.py` / `loop.py` | 纯单测：状态流转、max_steps、取消 |
| 抽 `GeneralHarnessBrain` | 三指令闭环：`call_llm → call_tools_batch → call_llm → finish` | 假模型回放，事件序列与旧实现一致 |
| 建 `ToolsEngine` | 统一注册内置 / 技能 / MCP 工具 | 名字解析、64 字符、非法字符单测 |
| 迁移 `harness_tools.py` | `agents/harness/workspace.py` + 兼容 shim | 旧导入路径仍可用 |
| 架构守卫 | `tests/test_harness_architecture.py` | `agents/harness` 不得 import `app.runtime/db/api/models` |

**P0 结束：`openai_harness` 内部已是状态机，外部行为不变。**

### P1（第 2 周）：技能激活

| 任务 | 产出 |
| --- | --- |
| `agents/harness/skills.py` | `activate_skill` / `read_reference` / `exec_skill` |
| 提示词改造 | `<available_skills>` 指向 `activate_skill` |
| 技能执行沙箱 | cwd 限制、超时、8 KiB、scrub |
| 回归测试 | 旧 `read_skill` transcript 仍能回放 |

**验收**：模型能在一次运行里 `activate_skill → read_reference → exec_skill`，
越权路径被拒绝。

### P2（第 3 周）：MCP 加固

| 任务 | 产出 |
| --- | --- |
| `mcp_client.py` 迁移 | `McpPool` + `ToolManifest` 适配 |
| 会话重试 | `NoValidSessionId` 自动重建一次 |
| 工具刷新 | 解析失败时 refresh |
| Elicitation v1 | 拒绝 + 告警，不阻塞 |

### P3（第 4 周）：压缩 / 预算 / 并行

| 任务 | 产出 |
| --- | --- |
| `CompressContext` | 超阈值时压缩历史，发 `context.compacted` |
| 预算 | `max_steps`、`max_tool_calls`、`max_wall_time` |
| 工具批次分 lane | `ordered` / `serialize_by`，其余 `asyncio.gather` |
| 重复调用 guard | 同 `(name, args)` 连续 N 次 → 注入警告结果 |

**MVP 到此为止：4 周，不动数据库、不动前端、不新增依赖。**

### P4（可选，2 周）：状态持久化 + 人工审批

| 任务 | 产出 |
| --- | --- |
| `harness_operations` 新表 | `id / conversation_id / status / state_json / updated_at` |
| `HarnessStateSink` 协议 | 加在 `agents/base.py`，与 `TraceSink` 同款 |
| `runtime/harness_store.py` | 用 `SessionLocal` 落库 |
| `AgentContext.operation_id` | 框架注入 |
| `request_human_approve` | 保存状态 → `waiting_for_human` → API 恢复 |
| 前端审批卡 | `tool.call` payload `requires_approval`，不新增事件类型 |

> P4 是唯一会碰框架契约和数据库的部分，单独排期、单独回滚。
> 若产品暂时不需要长任务 / 审批，可长期停在 P3。

### P5（可选）：Elicitation v2

在 P4 之上，把 MCP `elicitation/create` 接到审批 / 表单恢复链路。
不做也不影响 P0–P4。

---

## 8. 测试与验收

### 8.1 必须新增的测试

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_harness_loop.py` | 三指令闭环、max_steps、取消、错误状态 |
| `tests/test_harness_tools.py` | 名字解析、64 字符、非法字符、allow-list |
| `tests/test_harness_skills.py` | activate / read / exec、路径越权、来源优先级 |
| `tests/test_harness_mcp.py` | 假 MCP 服务、会话重试、上限、失败降级 |
| `tests/test_harness_architecture.py` | `agents/harness` 不 import 禁止模块 |
| `tests/test_openai_harness_regression.py` | 假 SSE 服务，旧 / 新实现事件序列一致 |

### 8.2 Definition of Done（每个阶段）

- `bash scripts/test.sh` 全绿；
- 旧对话回放事件序列不变（golden test）；
- 取消、超时、凭据 scrub 三条铁律仍有测试覆盖；
- 没有新增 `requirements*.txt` 依赖；
- 文档与 `AGENTS.md` 同步：新增 §3.10「Harness 契约」、更新 §1.2 白名单。

---

## 9. 风险与对策

| 风险 | 对策 |
| --- | --- |
| 抄成“半成品”，两套逻辑并存 | 每个阶段可独立上线；P0 用 golden test 保证行为不变 |
| 工具名变化让模型懵 | 内置 / MCP 名字**不变**，只新增 `activate_skill` / `read_reference` / `exec_skill` |
| 状态序列化膨胀 | 只存决策态；`messages` 由 `build_messages` 重建，不整段落库 |
| 适配器越界 import | 新增架构守卫测试 + `AGENTS.md` 白名单 |
| MCP Elicitation 把循环搞复杂 | MVP v1 只拒绝；v2 与 P4 一起做 |
| 每步写库拖慢 | P0–P3 只内存；P4 改为每步 upsert 一张小表 |
| 技能执行安全 | cwd 限制 + 路径校验 + 超时 + 输出截断 + secret scrub |
| 未来与 LobeHub 脱节 | 不追代码，只维护自己的契约；每季度对照一次机制即可 |

---

## 10. 兼容与回滚

- **事件协议**：P0–P4 不新增 `EventType`；审批复用 `tool.call` 的 payload，
  压缩复用现有 `context.compacted`。
- **配置项**：`max_steps`、`allow_shell`、`shell_timeout`、MCP 超时 / 上限全部保留；
  新增配置一律用 `ConfigField` 声明，不硬编码前端。
- **数据**：P0–P3 无数据库变更；P4 只新增表，不改老表。
- **回滚**：每个阶段一个独立提交；P4 的新表可保留不用，回滚代码即可。
- **兼容 shim**：`builtin/harness_tools.py` 与 `builtin/harness_skills.py` 在迁移期
  保留 re-export，避免一次性改所有导入。

---

## 11. 参考（只读）

- LobeHub `packages/agent-runtime/src/loop/index.ts`：停止条件与下一步上下文。
- LobeHub `packages/agent-runtime/src/core/runtime.ts`：单步 = `agent.runner()` + 执行器。
- LobeHub `packages/agent-runtime/src/executors/registry.ts`：10 种指令执行器。
- LobeHub `packages/context-engine/src/engine/tools/ToolsEngine.ts`：manifest → tool schema。
- LobeHub `packages/context-engine/src/engine/tools/ToolNameResolver.ts`：64 字符 / 非法字符处理。
- LobeHub `packages/builtin-tool-skills/src/ExecutionRuntime/index.ts`：技能激活 / 引用 / 执行。
- LobeHub `apps/server/src/services/toolExecution/index.ts`：工具派发与 MCP 分支。
- LobeHub `src/libs/mcp/client.ts`：MCP 客户端与会话重试。

---

## 12. 一句话总结

**P0–P3（4 周）**：把 `openai-harness` 换成“三指令状态机 + 统一工具引擎 + 技能激活/执行 + MCP 重试”，
外部行为不变，收益立刻可见。

**P4–P5（可选，2 周）**：再加“状态持久化 + 人工审批 + Elicitation”，
才真正拿到 LobeHub 的 park / resume 能力。
