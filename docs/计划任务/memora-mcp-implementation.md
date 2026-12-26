# Coda MCP 多身份与 Memora 接入工程实施手册

**进度：T01–T16 已实施并完成验收（T16 结果见 §16.4）。** 基线为 Coda `7f21539` 与同一工作区的设计文档。本文只覆盖 [接入计划](memora-mcp-plan.md) 的 0、A、B、C 四批。先看 [交互演示](memora-mcp-demo.html) 理解用户操作，评审时对照 [SDK 与多租户边界](../架构/sdk-multitenancy-review.md) 和 [架构 §6](../架构/architecture.md)。

最终验收时，同一用户只填一次 Memora 地址，研究助手与写作助手同时运行且各用自己的身份。研究助手从 A1 切到 A2 后仍访问原来的私有项目，写作助手继续使用 B1。旧的共享鉴权、Basic Memory 和任务卡保持兼容。

## 0. 执行模型先读

### 0.1 一次只交付一个任务

可直接使用下面这段指令，把 NN 换成编号。

> 只执行《工程实施手册》TNN。先读仓库 AGENTS.md、手册 §0、目标任务和直接依赖的交接记录。核对现有代码与测试，先补失败用例，再实施，再按要求回归。只允许改本任务列出的文件和测试。不得通过删除旧断言、跳过测试或放宽权限来过关。报告实际改动、通过、失败、跳过、未执行、遗留限制及下一步，不要自行开始下一任务。

1. 在仓库根目录工作。`B/` 表示 `backend/app/`，`F/` 表示 `frontend/src/`，`Q/` 表示 `backend/tests/`。表中函数名优先于行号。标“新增”的文件和函数是拟定名，先搜索等价实现，有则复用。对照相邻 Memora 仓库只读检查接口，不改 Memora。
2. 开始先运行 `git status --short`、`git diff --stat` 和 `git rev-parse --short HEAD`。保留用户已有改动。设计文件可能尚未被 Git 跟踪，先确认文首链接的输入文档在磁盘上。代码有漂移时记录等价入口。若发现业务语义冲突、需要扩大权限、变更协议或增加依赖，停止相关部分并写出具体差异，不擅自改设计。
3. 推荐严格按编号执行。每项验收后把交接记录交给下一位执行者。不能只看任务号判断已完成。缺少直接依赖时先查实际代码和证据，不得伪造前置结果。若一次无法完成较大的 T07、T09、T12、T13 或 T14，可按小节依次实施并记录最后通过的用例。恢复时从该小节继续，整项通过之前不能标记完成。T03、T04 用验证替身，T08 用执行替身，T10、T11 用普通 HTTP 服务，T12 才接真实 Memora。中间版本只用于隔离开发，T16 前不发布。
4. 新代码的注释、异常文案、界面与测试说明用中文。继续使用 Python 3.11、SQLModel、Pydantic v2、httpx、React 18、TypeScript、手写 CSS 和现有测试设施。不改包版本，不引入 SDK、网关、跨轮连接池、分布式锁、租户数据库、自动开户、数据搬迁、协议桥、OAuth 或产品版本号。不修改桌面壳。
5. 只用合成数据、临时目录和明确的测试服务。不得操作 `backend/data/`、真实笔记、宿主机内核配置、真实账号和生产令牌。不提交测试凭据、生成的配置、截图中的秘密或实际用户数据。真实环境暂缺就标“未执行”，先完成其余可验证项。

### 0.2 任务地图

| 编号 | 最小产物 | 依赖与验收重点 |
| --- | --- | --- |
| [T01](#t01) | 基线和可重复的测试数据 | 先识别旧失败，记录兼容行为 |
| [T02](#t02) | 两张新表、增量列与唯一索引 | T01，空库与旧库一致 |
| [T03](#t03) | 身份管理和主体核验入口 | T02，归属与首枚凭据原子创建 |
| [T04](#t04) | 待用、激活、停用与换址 | T03，并发与失败可恢复 |
| [T05](#t05) | 差量绑定与旧接口适配 | T02–T04，原分配不会被误清空 |
| [T06](#t06) | 最小可信执行范围 | T05，只查授权与元数据 |
| [T07](#t07) | 原生准备、能力判断、物化 | T06，旧路径可用，新路径失败可见 |
| [T08](#t08) | 可替换性测试 | T07，相同业务数据替换准备函数 |
| [T09](#t09) | HTTP 契约与错误映射 | T03–T08，可独立按请求验收 |
| [T10](#t10) | 双端身份管理 | T09，先用通用服务验证 |
| [T11](#t11) | 双向绑定界面 | T10，保留其他绑定与顺序 |
| [T12](#t12) | 内置 HTTP 服务和项目核验 | T04、T07–T11，区分主体核验与工具联通 |
| [T13](#t13) | 知识库切换和提示词 | T12，单事务，无双挂载 |
| [T14](#t14) | 协作、IM、远程及召唤 | T06、T07、T11–T13，按实际执行者解析 |
| [T15](#t15) | 隔离、竞争与故障回归 | T01–T14，负例不能靠模拟授权通过 |
| [T16](#t16) | 全量验证、实机记录与回退演练 | T15，给出逐组合放行结论 |

**顺序与设计批次的关系**　T01 建立基线。T02–T11 完成通用能力，其中 T07、T08 提前把运行安全边界验清，T09 才开放新接口。T12、T13 在隔离环境接入 Memora，T14 补齐其余执行入口。这个顺序只规定编码依赖。设计计划要求的 B 批兼容性验收仍包括 T14。在 T14、T15 完成前不能将新入口放到用户环境。T16 汇总放行证据。

### 0.3 统一执行与验收规则

每项末尾的 `pytest` 命令都从仓库根执行，使用仓库虚拟环境。命令里的新测试文件要在本项先创建，不接受“文件不存在”或“收集 0 项”。本手册规定的测试名可用于交接定位。pytest 引导见 [backend/conftest.py](../../backend/conftest.py)，保留它对临时库的强制覆盖和 [db_reset](../../backend/tests/db_reset.py) 的安全检查。不要直接从普通脚本调用清库夹具。

**局部回归**用每项列出的命令。**完成验收**还须遵循 AGENTS.md。后端任务运行 `bash scripts/test.sh -rs`。涉及前端的 T10–T14 及 T16 先按下列顺序执行，任何涉及 dist 的测试都放在构建之后，不能并行改写构建目录。若实际触及前端的其他任务同样适用。

```bash
test -x backend/.venv/bin/python
test -d frontend/node_modules
(cd frontend && npm run typecheck && npm run build)
bash scripts/test.sh -rs
git diff --check
git status --short
```

依赖缺失时按仓库现有锁文件和开发环境说明恢复，不能把脚本因缺少 node_modules 跳过类型检查算通过。已有测试失败先用 T01 对比，新增失败必须修复。通过静态检查不能替代页面操作。修改页面后用新构建在隔离实例上启动或重启并检查 `/` 与 `/m/`。只在隔离测试账号和干净运行环境执行以下命令，确认端口空闲，避免继承生产凭据、自动连接或个人内核目录。

```bash
(
  set -eu
  demo_root="$(mktemp -d)"
  export CODA_DATA_DIR="$demo_root"
  export CODA_DATABASE_URL="sqlite+aiosqlite:///$demo_root/coda.db"
  export CODA_WORKSPACE_DIR="$demo_root/workspaces"
  export CODA_AUTH_ENABLED=true CODA_REGISTRATION_OPEN=true
  export CODA_DESKTOP_LOCAL=false
  backend/.venv/bin/python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 18010
)
```

另开终端执行 `curl -fsS http://127.0.0.1:18010/api/health`，等待后台内置播种结束。前端入口为 `http://127.0.0.1:18010/` 和 `http://127.0.0.1:18010/m/`。首次注册管理员，再建两个普通成员。脚本只隔离 Coda 数据，**不会隔离宿主登录态、外部命令或环境变量**。需要真实 CLI 时使用专门的测试系统账户。测试结束停止本次实例，按测试环境约定清理其临时目录。不要清理仓库真实数据。

**每项交接记录**写在任务回复或团队已有工单中，不要求新增状态文件。

```text
编号与结果  TNN / 通过、部分通过或阻塞
输入基线    提交号、直接依赖、已有失败
改动范围    文件、函数、接口或迁移的实际差异
验证证据    命令、通过数、失败数、跳过原因、未执行项、脱敏界面结果
失败恢复    注入的故障、回滚后独立会话或下一轮看到的状态
交接        下一项可使用的入口、未开放组合、需复核的限制
```

### 0.4 不再交给实现者决定的事项

| 问题 | 本轮约定 |
| --- | --- |
| 身份的粒度 | 一位用户的一条 MCP 服务可建多个身份。每个智能体对同一服务只选一个身份。服务、身份、凭据、绑定四者分离。绑定指向身份，绝不直接指向当前 Token |
| 认证范围 | 旧服务默认 `shared`，原有 env、headers、stdio、HTTP、SSE 全部保留。`none` 不配置鉴权材料。新增 `identity` 仅开放 HTTP Bearer，服务行不接受额外 env、headers、command、args 或 URL 中的秘密 |
| 通用身份与 Memora | 手建服务可建多个本地身份。每个未核实身份只接受首次录入的一枚凭据，界面明确“外部身份未核实”。需要换钥时先建新身份再改绑。Memora 可核验主体，允许同一身份多枚凭据、一次一枚、显式切换、禁止轮询或失败借用 |
| 本地归属 | 认证开启时取真实内部 owner。鉴权关闭的旧行保持 SQL NULL，用于身份唯一索引时归一到保留的本地键。查询必须显式 IS NULL，不能把 None 解释为不加过滤。管理员在新身份操作中没有跨用户豁免 |
| 接口兼容 | 旧 `mcp_ids` 保留。新 `bindings` 是完整有序列表。旧请求不得新建、换绑或隐式删除身份。知识库与 MCP 使用同一分配事实，T13 规定两条写入口的事务边界 |
| 模块依赖 | `api → runtime → agents`。保留 `runtime/mcp.py` 作为门面。新增的身份逻辑放 `runtime/mcp_identities.py`，执行准备放 `runtime/mcp_execution.py`。不要在二者回导门面。若需要共享 McpError 和数据校验，将原类原样移到 `runtime/mcp_common.py` 并从门面重新导出，不复制异常类。适配器只消费叶子契约 |
| 公开错误 | API 用 McpError.status_code 转 HTTPException，运行前转 ConfigurationError，协作转 StepError，运行中使用已有 error/log/工具结果。取消必须继续向上抛。禁止泄露第三方响应体、原始请求、SQL 参数、认证头或完整异常字符串 |
| 最小范围 | 本次直连。新能力只开放通过测试的内核组合。验证替身仅在测试注入。没有 SDK 入口、厂商路由表或额外的第二套运行流程 |

### 0.5 共用测试数据和失败断言

- 管理员 R、普通用户 U/V。U 拥有研究助手 P、写作助手 Q，V 拥有 X。成功用例使用 OpenAIHarnessBase。后端测试可直接构造 openai-harness，模型请求必须由本地桩接管。它的 selectable=False，双端操作通过现有自建 OpenAI 兼容内核选择测试网关。拒绝路径可用 custom-cli。不要照抄 `test_mcp.py:make_agent` 的默认内核来做成功用例。
- U 的旧服务 S 是共享配置，H 是手建 HTTP 身份服务，M 是模拟的独占 HTTP 服务，V 有同名不同 ID 的 Mv。A、B 是 M 下的两个主体。A1、A2 同属 A，B1 属 B。A/B 的唯一私有项目分别为 PA/PB，团队项目 G 对 A 可写、B 只读。编号只是用例代号，真实夹具采用格式合法的不同 ID。
- 失败断言使用**独立数据库会话**。记录修改前的字段、顺序、版本、默认项和引用，触发错误后 rollback，关闭原会话再用 SessionLocal 读取。返回 409 但部分行已改仍算失败。并发测试用独立会话和 asyncio.Event 明确暂停点，设置超时并在 finally 释放任务，不能用固定 sleep 猜顺序。
- 只用随机合成 Token，测试输出只写 A1、A2、B1 标签。专门检查秘密的断言失败只报泄露位置，不把原字符串、请求对象或含密配置打印出来。覆盖完整 Bearer、裸 Token、大小写不同的头名及序列化错误路径。

<a id="t01"></a>
## T01 · 冻结基线与夹具

**先读** [测试脚本](../../scripts/test.sh)、`Q/conftest.py`、`Q/helpers.py`、`Q/test_mcp.py`、`Q/test_ownership.py`、`Q/test_harness_mcp.py`、`Q/test_turn_integrity.py`。**允许改** `Q/mcp_fixtures.py` 和 `Q/test_mcp_baseline.py`（新增）。不改生产代码。

1. 确认当前源码、AGENTS.md、设计计划与 SDK 审查文档可读。记录 Python、Node、npm 版本及允许测试的 CLI 版本。先按 §0.3 构建并运行完整基线，记录已失败项目。不存在真实凭据时不要尝试从系统配置中提取。
2. 新夹具参照 test_ownership 的 client、_register、_member_pair 与 test_mcp 的 make_agent。对归属测试显式用 monkeypatch 开启 auth_enabled，复用原客户端对临时库的重置，每个用户分开发送 Authorization 头。不要以关闭鉴权时的虚拟管理员代替成员。按 §0.5 创建所需子集。新表未出现前只写旧数据。使用 httpx.MockTransport 合成 /api/agent/v1/projects、initialize、notifications/initialized、tools/list、tools/call 响应。记录方法、目标、请求次数和身份标签，禁止记录原头。
3. 写 `test_legacy_order_and_headers`，分配两个旧服务、重复 ID、交换顺序、编辑空值保持、清空。比较响应顺序、解析后语义和配置解析树，不对随机 ID、时间或密文做全量快照。
4. 写 `test_http_tools_baseline`，走真实 HttpConnection 与本地模拟传输，核对握手、列工具、读一篇测试笔记和关闭。保留另一个可选服务故障只告警的基线。记录当前 image-gen、coda-admin、task-card 三个内置项、任务卡不可分配、辅助调用不挂载、Basic Memory 默认路径。内置数量将在 T12 有意改变。

```bash
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_baseline.py tests/test_mcp.py tests/test_harness_mcp.py tests/test_ownership.py tests/test_turn_integrity.py tests/test_knowledge_base.py)
```

**通过**　能在无真实外网和账号的条件下重跑新增测试，输出一份旧行为清单。至少一条模拟 HTTP 工具链可用。若基线失败，先区分依赖缺失、旧失败、夹具错误，不以升级依赖或改业务行为解决夹具问题。

<a id="t02"></a>
## T02 · 数据模型、增量迁移与唯一性

**先读** [models.py](../../backend/app/models.py)、[db.py](../../backend/app/db.py)、`B/bootstrap.py:backfill_ownership`、`Q/test_migration.py`。**允许改** 上述三个后端文件及新增 `Q/test_mcp_identity_migration.py`。

1. 保持旧主键、外键、软删除字段原样。在现有类和 `models.ADDITIVE_COLUMNS` 同步加入下列列。用现有 UTCDateTime、utcnow、new_id、SQLModel/Column 风格。旧行不能依赖 Python 默认值。数据库默认值和模型默认值应一致。

| 表 | 追加列及 SQLite 旧库定义 |
| --- | --- |
| mcp_servers | `auth_mode VARCHAR(16) NOT NULL DEFAULT 'shared'`、`auth_schema JSON NOT NULL DEFAULT '{}'`、`binding_policy VARCHAR(16) NOT NULL DEFAULT 'reusable'`、`endpoint_revision INTEGER NOT NULL DEFAULT 1` |
| agent_mcp_servers | `identity_id VARCHAR(64) REFERENCES mcp_identities(id) ON DELETE RESTRICT` 可空，`exclusive BOOLEAN NOT NULL DEFAULT 0`。exclusive 仅由服务端按服务策略写入，供 SQLite 条件唯一索引使用 |
| agent_profiles | `memory_provider VARCHAR(24) NOT NULL DEFAULT 'basic_memory'`，`mcp_revision INTEGER NOT NULL DEFAULT 0`。后者用于双向整表编辑的并发检测，不参与模型路由快照 |

2. 新增 `McpIdentity / mcp_identities`。id 主键，owner_id 可空且与服务一致，mcp_server_id 为 VARCHAR(200) 非空外键 RESTRICT，name 1–120 字，instance_key 为规范化服务实例标识，subject_key 可空，enabled 默认真，version 从 1 开始，created_at、updated_at 非空，deleted_at 可空。身份行不保存秘密。
3. 新增 `McpIdentityCredential / mcp_identity_credentials`。id 主键，identity_id 非空外键 RESTRICT，label 1–80 字，secret_encrypted 为可空 Text，status 只允许 active、standby、retired，expires_at 可空，verified_revision 记录接受时的服务版本，verified_at 可空，created_at 非空，retired_at 可空。只有 retired 清空密文。未验证普通身份的 verified_at 为空。凭据不重复存 owner，查询必须经过父身份。
4. 两张新表 id 使用与现有模型相同的 new_id 和 VARCHAR(64)，owner_id 沿用父表类型。时间列用 UTCDateTime。instance_key 用规范化 URL 或 T12 声明的 origin，subject_key 存外部项目标识。verified_revision 为非空整数，首枚和后续凭据都写入当时的服务版本。未核验的普通服务同样要受换址失效约束。实例标识、项目 ID、验证版本和状态都由服务端填写。
5. 用 SQLAlchemy Index 和 sqlite_where 在新表声明 `uq_mcp_active_credential`，仅 status='active' 时 identity_id 唯一。`uq_mcp_verified_subject` 仅 deleted_at 为空且 subject_key 非空时对 `coalesce(owner_id,'__local__'), instance_key, subject_key` 唯一。禁止真实用户 ID 与本地保留值混用。停用或尚未换钥的身份仍占用主体。增加身份按 owner、服务查询以及凭据按 identity 查询的普通索引。
6. 在旧关联表声明 `uq_agent_mcp_exclusive_identity`，仅 exclusive=1 且 identity_id 非空时 identity_id 唯一。加入 `db._REQUIRED_INDEXES`，沿用先 create_all、再补列、后补索引。SQLite 的部分索引不能跨表判断策略，T05 写入和 T06 运行都要核对 exclusive 与服务策略一致。不得添加 identity_id 全局无条件唯一约束。
7. 在 backfill_ownership 写入 .ownership_backfilled 之前先按父服务校验旧身份的归属，仅在已有本地旧库回填路径同步处理新身份与其父服务，确保同事务、同归属，不改变共享技能与定价。已有回填标记时不得删除标记强跑。若发现服务归属与身份不一致，拒绝解析并报告，禁止把来源不明的主体转给管理员。

**先写迁移测试**　在 tmp_path 下建独立引擎，参照 test_migration 构造不含新列的原表及最小父记录，用显式列清单插入一条旧密文和两条有序绑定。只在测试范围替换 db.engine，走真实 init_db 两次后 dispose。检查一遍旧表补列，一遍新表建索引。每个约束负例单独事务，预期 IntegrityError 后 rollback。模拟中途失败后重跑验证幂等性，不假定所有 SQLite DDL 都会随事务回滚。

```bash
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_identity_migration.py tests/test_migration.py tests/test_ownership.py)
```

**通过**　分别用空库、含旧服务密文与有序绑定的旧结构、重复初始化两次、无鉴权切换四组测试。用 PRAGMA table_info、foreign_key_list、index_list、foreign_key_check 验证实际结构。临时引擎显式打开 foreign_keys。旧密文逐字节不变。重复 active、重复独占、重复有效主体分别被数据库拒绝。两个 standby、两个 reusable 绑定可共存。失败时回滚并独立读旧数据，不可删表重建。

<a id="t03"></a>
## T03 · 身份服务与首枚凭据

**先读** `B/security.py`、`B/runtime/mcp.py:McpError、_decrypt_pairs、read_view`、`B/auth_deps.py:owner_id_for、require_owned_strict`。**允许改** 新增 `B/runtime/mcp_identities.py`、必要的 `B/runtime/mcp_common.py`、原 `B/runtime/mcp.py` 的导入与兼容导出、`Q/mcp_fixtures.py`、新增 `Q/test_mcp_identities.py`。不增加 API 或接真实网络。

1. 建立按归属限定的内部操作。owner_id 没有默认值，调用者显式传入。`load_identity(session, owner_id, server_id, identity_id)` 必须同时校验用户、服务、身份、删除状态。`load_credential` 再校验 credential.identity_id。允许停用后查看与清理。只有启用、端点已配置的 identity 服务能接受新凭据。
2. 用简单不可变值记录 `IdentityProof(instance_key, subject_key, endpoint_revision, verified_at, projects)`。它只在后端生成。验证函数接收可信服务端点和临时秘密，返回主体依据或抛 McpError。projects 只供本次响应使用，不保存笔记或授权清单。无验证器的手建服务只验证配置格式，subject_key、verified_at 为空。声明需要主体核验却没有验证器必须失败。测试用显式函数参数注入，T12 再接声明。
3. `create_identity(session, *, owner_id, server_id, name, label, token, expires_at, ...)` 先做输入和服务检查。只接受一枚原始可用于 HTTP 头的 Token，拒绝空白、控制字符、带 Bearer 前缀、掩码及已过期时间。名称和标签去首尾空格，禁止空值。过期时间使用带时区的 UTC 时刻。不要把明文放到 dataclass 的默认 repr、异常或返回对象。
4. 外部核验放在写事务之前。先读取端点与版本快照，退出读会话再进行网络操作，最后在写事务重新限定 owner、服务、版本和可用性。新增身份并 flush，新增 active 凭据，secret_encrypted 只来自 security.encrypt，再 flush。内部不 commit。SQL 唯一冲突在入口回滚后映射为 409，不把 IntegrityError 的参数传给用户。
5. `list_identities`、`list_credentials`、`update_identity`、`delete_identity` 返回显式投影。列表只需名称、状态、版本、更新时间和归属内的绑定摘要。凭据用固定掩码 `••••••••` 和用户标签识别，不为展示解密。修改只允许 name、enabled。删除前检查所有绑定，包括已软删智能体。被占用返回 409，否则同事务清除全部凭据密文、退役凭据并软删身份。停用不释放独占，也不删除远端项目。

**先写测试**　`test_create_is_atomic` 在首次 flush 后注入失败。`test_wrong_parent_and_owner` 交叉替换服务/身份/凭据 ID，包括管理员。`test_distinct_tokens_same_subject` 让 A2 再建身份，必须 409。`test_no_secret_in_read_models` 在列表阶段让解密函数一旦被调用就失败。创建后仅在隔离测试中用 security.decrypt 比较正确性。

```bash
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_identities.py tests/test_mcp_identity_migration.py tests/test_ownership.py)
```

**通过**　首枚凭据和身份同存同失。普通身份不展示“已验证”。无效输入在写入前被拒。列表、详情及失败响应无明密文。若出现循环依赖，移动共享错误或纯校验到 common，不得从 runtime 导入 api。

<a id="t04"></a>
## T04 · 多 Token 生命周期与换址

**先读** T02 索引、T03 验证结果、`B/runtime/mcp.py:update_row、_normalize_connection、_ensure_builtin_connection`。**允许改** T03 的运行层文件和新增 `Q/test_mcp_rotation.py`。已有 shared 的编辑语义不变。

| 操作 | 前提 | 提交后状态 | 必须失败的情况 |
| --- | --- | --- | --- |
| 补录 A2 | 本人，服务与主体核验通过 | A1 active，A2 standby | B1 冒充 A2、重复有效值、未核实的普通身份新增第二枚 |
| 激活 A2 | 显式提交当前 version，重新核验 A2 | A1 standby，A2 active，version 加一 | 过期、退役、解密失败、版本或主体不符 |
| 停用 A2 | 与身份和服务匹配 | A2 retired，清密文，写 retired_at。若它原为 active，当前无可用钥匙 | 自动选择 A1、误删其他身份凭据 |
| 重新启用身份 | 尚未软删 | 允许重新选择有效 active，若没有则标“待换钥” | 将 retired 恢复为 active |
| 切回 A1 | A1 仍有效且重验同一主体 | A1 active，原 active 转待用 | 远端已撤销、尝试用旧端点验证新地址 |

1. 增加 `add_credential、activate_credential、retire_credential、verify_identity、current_credential`。身份改名、启停、软删、凭据变动均用条件更新确保 `id + owner + version + 未删除` 命中一行，同一次操作只递增一次。更新或删除请求须带旧版本。激活当前有效凭据若无变化直接返回当前结果，不重复签发。激活待用凭据时先更新旧 active，flush 后再改新 active，两个动作同一事务。
2. `current_credential` 只选 active，要求启用、未退役、未过期、verified_revision 匹配。无 active、命中数异常都明确失败。此函数只返回受限的凭据元数据，解密仅由实际核验或原生准备步骤完成，结果为空必须失败。普通读取不返回备用值。核验同一已验证身份重复 Token 时只在受控后端临时比较当前未退役值，不存明文索引。禁止自动轮询和在 401 后重试其他身份。
3. 验证时使用独立的只读快照，网络完成后在短写事务复核服务 revision、身份 version、归属、主体和凭据状态。写事务的条件更新包含服务版本条件或同等串行校验，不能只依赖先前 ORM 对象。失败时原 active 不变。显式重验确认当前钥匙主体不匹配时，入口在一个短事务中按原版本禁用身份、退役该枚凭据、清除对应密文并递增一次版本，提交后返回 409。不得仅重新启用就让错主体凭据恢复。若版本已变，返回冲突，不能误处理新钥。待用新钥匙不匹配仅拒绝本次操作。超时或 5xx 不能误删旧密钥。
4. 端点规范化只作用于新增身份模式。要求完整 HTTPS 地址，明确的 localhost、127.0.0.1、[::1] 回环可用 HTTP。拒绝 userinfo、query、fragment、非法端口、控制字符、含糊路径和跨主机重定向。规范化 scheme、主机和默认端口，保留有意义的路径。地址属于服务器，调用核验接口时不能覆盖。
5. `change_endpoint` 应要求旧 endpoint_revision 和明确的换址确认。规范化结果相同则不失效。不同则在同一事务递增端点版本，旧凭据失效。即使其所有凭据已退役，也按该身份下凭据最后的 verified_revision 判断是否因换址失效，禁止向新地址自动发送任何旧值。首版保留绑定并标“端点已变，请解绑后重新验证”，旧身份只能查看、停用、解绑和删除，不能把旧主体改名为新主体。用户解除受影响绑定、清理旧身份、在新端点重新提交凭据后再分配。版本不随改回原地址倒退。换址不代表笔记迁移。
6. 验证与激活发生并发时，只允许当前版本获胜。已知版本、占用冲突返回 409。数据库不可用要明确报错，不把所有数据库异常都归为重复身份。禁止长时间持写锁等待外部 HTTP。

**先写测试**　`test_rotate_same_subject`、`test_activation_failure_after_demote`、`test_two_activations_one_winner`、`test_retire_active_no_fallback`、`test_change_endpoint_never_replays_old_token`、`test_probe_race_with_endpoint_change`。两个请求带相同旧版本激活不同备用钥匙，验证只成功一个。对撤销、失败、过期分别断言远端调用次数和数据库状态。

```bash
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_rotation.py tests/test_mcp_identities.py tests/test_mcp.py)
```

**通过**　未过期且有效的旧钥匙可以显式切回，已撤销的不能恢复。权限未扩大。新地址捕获的旧 Token 数为零。密钥从本地移除不声称远端撤销成功。

<a id="t05"></a>
## T05 · 分配差量更新、独占与旧请求

**先读** `B/runtime/mcp.py:set_agent_mcp_servers、agent_mcp_ids、agents_using`，`B/api/agents.py:set_agent_mcp_servers、duplicate_agent、delete_agent、_drop_incompatible_mcp_servers`。**允许改** 上述两文件、T03 共用值类型及新增 `Q/test_mcp_bindings.py`。本项仍由原接口接收旧请求，新 bindings 的 HTTP 输入在 T09 开放。

1. 用简单值 `Binding(mcp_server_id, identity_id=None)` 表示一项。新增 `bindings_for_profile` 按 position 返回完整关联，`normalize_bindings` 区分旧列表和新列表，`replace_bindings` 完成一次校验与差量写入。不要用某个用户界面的可见列表反推已分配项。
2. 旧接口保留去重及先后顺序。先读取现有关系，保留仍在旧 mcp_ids 中每条身份绑定。缺少身份的新增或隐式移除已有身份服务一律 409。对旧 shared 仍保持原 422 语义，包括跨内核、任务卡和其他用户内置项。新接口要求每个服务只出现一次，空数组是明确清空，未提供字段不能当空数组。
3. 校验完整目标集后才写。保留旧来源、归属、内核、可分配与 slug 检查。identity 要求请求人、profile、服务、身份归属相同，身份属于此服务且有可用 active。拒绝管理员把他人身份分到自己或他人实例。禁用或换址的旧项允许原样保留或移除，不允许新分配，避免无法修改其他服务。非 identity 不得填 identity_id。运行时还要再次检查。
4. 分配策略从服务声明得出。exclusive 写 true，reusable 写 false。发现独占项已归其他智能体返回 409。写入前对 `AgentProfile.mcp_revision` 做比较更新。事务内只删除移除的关系，只改更换身份或位置的项，再新增，按输入顺序写 0 起的位置。每次有效变更递增一次，冲突回滚。禁止把移除后重建整表当作更新。新分配通过占用唯一索引兜底。旧绑定之间无变化时保持版本。
5. 将现有 `set_agent_mcp_servers` 收窄为兼容调用，去掉内部 commit。把提交移到 `api/agents.py` 对应入口，捕获 McpError 后再处理一般 ValueError，保留 status_code。检查其他调用点，确保返回 _to_read 时读取到新关联。换内核清掉扫描项也须更新分配版本。T07 起校验所选内核能力，换到不兼容内核时要求用户先显式解绑，不能静默删掉独立身份。
6. `duplicate_agent` 不复制任何身份级授权，原 shared 分配过滤逻辑照旧。复制相关新写入不得新增分段提交，若触及原先中途 commit，将创建、复制关联整理为 flush 后一次提交，保留原默认项和账号槽位约束。T13 加上知识库提供方处理。
7. 保留原智能体软删语义。被删智能体的旧对话可读，独占绑定保留占用但旧对话不得再使用该身份。本人可从身份管理显式解除已删除智能体的占用，不能在查询时偷偷释放。采用 T09 的受限解除入口。活跃智能体仍走整表分配接口。共享旧对话的继续运行不能被此规则整体禁用。

| 输入 | 原序列 | 预期 |
| --- | --- | --- |
| 旧 `[S,S]` | 无 | 只保留一条 S |
| 旧 `[M,S]` | S、M→A | 改序，M 仍为 A |
| 旧 `[S]` | M→A、S | 409，顺序和版本不动 |
| 新 `[S→空,M→B]` | M→A、S | B 可用才更新，否则全回滚 |
| 新 `[]` | M→A、S | 明确清空并释放 A，T13 同步关闭对应知识库 |
| P、Q 同时抢 A | 均未绑定 | 只有一个成功，另一个 409，失败方原绑定不变 |

**先写测试**　按表逐行参数化，再补重复 slug、已有停用项、伪造 exclusive、跨用户、旧客户端保留、错误后独立读、软删重用及复制。用 SQLAlchemy 事件或桩断言内部函数没有 commit。

```bash
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_bindings.py tests/test_mcp.py tests/test_ownership.py tests/test_turn_integrity.py)
```

**通过**　表内结果全部符合，保存失败后旧分配、引用、默认项和版本一致。不要让“管理员能管理一般配置”变成可以借用用户身份。

<a id="t06"></a>
## T06 · 最小可信执行范围与无密解析

**先读** [runtime/service.py](../../backend/app/runtime/service.py) 的 _prepare_turn、_prepare_reserved、build_context、prepare_remote_run，`B/api/conversations.py`、`B/runtime/mcp.py:mcp_servers_for_agent`、`B/runtime/manager.py:register`。**允许改** 新增 `B/runtime/mcp_execution.py`、`B/runtime/service.py`、`B/runtime/mcp.py`、`B/api/conversations.py`、`Q/test_mcp_scope.py`。不改用户表或新增宿主登录。

1. 在运行层定义只读 `McpScope`，场景枚举取 chat、regenerate、summon、collab_step、collab_chat、im、remote、auxiliary 其中之一。包含可信 owner_id、执行 profile_id、场景、可空 conversation_id、可空协作运行/步骤标识、实际设备标识、临时 execution_id。应用和租户本次仅有固定本地范围，无请求字段。用独立随机执行 ID 区分准备。正式 run_id 在消息提交后才可用，建立内存关联即可。不得用外部传来的 user_id、tenant_id、身份 ID、工作目录名或设备名字构造授权。
2. API 已经通过 _owned_conversation 和召唤检查。把已核验的用户归属传至运行入口，内部调用则由已授权父记录解析。保留旧调用签名兼容，显式“未传”与无鉴权的 SQL NULL 分开。新身份路径校验实际 profile、父对话与可信归属相同，召唤按被召唤者取授权。内部函数不能作为未经鉴权的公共 SDK 入口。T14 补 IM、目标设备、协作的调用点。
3. 保留 _prepare_turn 原占用与异常释放。先处理设备分流，远程请求不解析本机 MCP。仅在本机分支构造范围，在读取历史、解密工具凭据和物化前检查目标归属。不得把 profile 快照的旧内核和当前 profile.type_id 混淆，按本轮实际 definition 校验能力。
4. 定义 `McpSelection`，只含只读 scope 引用、service_id、slug、名称、来源、transport、auth_mode、必要能力、identity_id、credential_id、profile 分配版本、身份 version、endpoint_revision 和可选的知识库声明标记。无 ORM、URL、args、headers、env、密文或 Token。`resolve_bindings(session, scope, profile, *, override_ids=None)` 只投影需要的列，批量查询，再按输入恢复顺序。选择阶段禁用 spec_from_row、decrypt 与远端探测。
5. 无覆盖读取有序分配。覆盖空数组表示不选普通项。给列表时 shared 保持旧覆盖过滤，identity 必须有执行者本人的绑定。跨用户、失效、错服务、错误独占策略、无 active、过期、版本不符、未知身份模式明确报错且不取密。不能通过过滤无效行让必需项静默消失。已删除 profile 的身份级项禁止运行，提示联系所有者释放。辅助运行提前返回空，不能因缺少知识库配置阻断辅助任务。
6. 仅把本轮选择传给下一步，保持旧 `mcp_servers_for_agent` 与 `prepare_mcp_home` 对测试中空会话、空 profile 的兼容。T06 若尚未完成 T07，对 identity 显式报“连接准备尚未启用”，不让它落入旧 shared 解密路径。

**先写测试**　`test_scope_is_not_request_data`、`test_selection_never_decrypts`、`test_summon_uses_invited_profile`、`test_override_empty_and_unassigned`、`test_remote_skips_local_selection`、`test_prepare_failure_releases_reservation`。断言越权时取密、HOME 创建、用户消息提交和模型启动次数均为零，下一次合法发送可以重新占用对话。

```bash
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_scope.py tests/test_turn_integrity.py tests/test_collab_node_overrides.py tests/test_task_card_mcp.py)
```

**通过**　范围只在后端产生，选择结果可在没有真实密钥时独立测试。新失败不留下活动运行或已替换的旧回复。

<a id="t07"></a>
## T07 · 原生连接准备、能力判断和配置物化

**先读** [物化门面](../../backend/app/runtime/mcp.py)、[进程内客户端](../../backend/app/agents/builtin/harness_mcp.py)、`B/agents/builtin/openai_harness.py:OpenAIHarnessBase.stream`、`B/agents/builtin/claude_code.py:mcp_mount`、`B/runtime/skills.py`。**允许改** T06 运行层文件、`B/api/agents.py` 的兼容判断、`B/agents/base.py`、`B/agents/mcp.py`、以上三个内核文件、`B/runtime/runner.py` 与 `B/credentials.py` 的脱敏、`Q/test_mcp_execution.py`（新增）、`Q/test_harness_mcp.py`。本项不建执行器注册表。

### 7.1 先确定哪里可以发凭据

1. 在 AgentDefinition 加一个纯判断，例如 `mcp_compatibility(transport, auth_mode)`，返回状态与安全原因。`Capabilities.mcp=False` 返回 unsupported。其余未声明的 identity 组合默认 unknown。两者均阻止新增绑定和运行，提示具体缺少的能力。旧 shared 继续原行为。门面将同一次判断用于分配、换内核、运行和 T09 读模型，禁止多个地方各维护一份内核清单。
2. 首次目标为 OpenAIHarnessBase 的进程内 HTTP Bearer + tools。用测试确定协议、支持的头、工具注册和隔离条件，再声明 supported。Claude Code 是首个 CLI 验证目标，核对独立 mcp.json 与 `--mcp-config`、`--strict-mcp-config` 的实际组合。只有在隔离文件、清理、实机工具调用及版本范围有证据时才开放。执行本项时先按 7.1、7.2、7.3 顺序逐段验证。未开放 CLI 前只在测试中声明可用，T16 规定真实验证方式。未证实则保留 unknown，允许用测试适配器验写入。豆包 CLI 当前 mcp=False，返回 unsupported。DeepSeek Harness 和 CodeBuddy 即使能渲染部分配置，新身份组合未经验证也先返回 unknown，旧分配继续走原路径。不要只凭能生成 JSON 判成功。
3. 给 McpServerSpec 末尾加默认值为 False 的 `required` 标记，身份级连接设 True。不得序列化进内核协议。同文件在 McpMount 末尾加默认空的 `sensitive_files: tuple[str, ...]`，仅列出由适配器确认独占且应按私有方式处置的 files 相对路径。进程内清单不列入该字段，声明支持的 CLI 须列全含密文件。保留旧构造方式。进程内 mcp_mount 的 mcp-servers.json 只写名称、slug、transport。不要把身份 ID、验证结果、头和网址加进该清单。

### 7.2 唯一的替换点

| 顺序 | 输入与动作 | 失败时 |
| --- | --- | --- |
| 1 | prepare_mcp_home 接收 T06 有序选择，可由内部关键字传入本轮已解析结果。没有时只解析一次，辅助任务直接退出 | 不读密、不触碰工作区 |
| 2 | 核对完整集合、实际 definition、覆盖语义和 slug。必需项不能被内部任务卡或其他项覆盖。保留旧任务卡优先规则 | 说明哪一项不支持，整个集合取密次数为零 |
| 3 | `prepare_connections` 对每项调用 `await prepare_one(item, read_selected)`。默认 `prepare_native`，仅内部注入。read_selected 是无参数闭包，绑定当前项与真实 scope，不接受任意 ID | 不切换备用凭据，不返回部分结果 |
| 4 | 受限读取重新核对服务归属、启用、端点版本、profile 版本、当前绑定、身份版本、active ID、有效期。使用能看到已提交最新数据的短读会话，避免复用已载入对象或旧事务快照 | 任一不符即中止并提示重试。不得把旧选择改成新凭据继续 |
| 5 | shared 复用 spec_from_row 的构造和旧解密语义，none 不附带鉴权，identity 只解密当前一枚，生成唯一 `Authorization: Bearer <原始值>`。每次新建 args、headers、env | security.decrypt 失败或结果为空即终止。禁止退回匿名 |
| 6 | 公共检查返回类型、slug、transport、必需性与地址安全约束。精确目标校验属于所选准备函数，原生路径目标只能来自服务配置，替身只能返回它在测试内固定的受信任模拟目标。集齐后写入本轮 ctx.mcp_servers | 不把失败项送进 mount，不把规格存入 profile、缓存或快照 |

受限读的闭包由门面组装，可在闭包中调用现有 spec_from_row。原生函数只消费本项材料，不能拿到整个 Session。为避免 Python 闭包捕获最后一项，每项通过工厂参数绑定。身份路径只读取已提交授权。对话正在写入的消息不能作为取密依据。不要为了清空 ORM 缓存提交调用方事务。

**签名与依赖**　`prepare_mcp_home` 在原有关键字参数末尾加 `scope=None、selections=None、prepare_one=prepare_native、cleanup=None`。传入 selections 时仍核对其 scope 与本轮相等。`mcp_execution.py` 中的 `prepare_connections(selections, *, definition, reader_for, prepare_one=prepare_native)` 接收门面创建的读取闭包工厂，内部先遍历所有项做检查，再逐项 `await prepare_one(item, reader_for(item))`。旧调用方无 scope 仅能沿用非身份路径，遇到身份项必须报错。不要通过新增环境开关选择执行器。

### 7.3 接入已有生命周期

1. 复用原来的技能 HOME、Basic Memory 去重、内部任务卡追加、builtin_param_warnings 与 note_fresh_home。任务卡注入目录后可能第二次 mcp_mount，只重渲染，不重复取密。保留 `scope_id`、`override_ids`、`task_card_context_id`、`include_memory` 透传和原告警返回类型。必需项无可用 mount 直接报错。
2. 只允许身份凭据进入进程内连接或经验证的私有配置。禁止写入工作区、命令行、提示词或用户全局配置。`_write_files` 现有“写后改权限、失败只告警”不能用于含密产物。按适配器明确声明的独立受管文件处理，父目录受控，拒绝绝对路径、越界、软链接与无法确认归属的已有文件。同目录以私有权限建临时文件，写完校验后原子替换。POSIX 检查目录和文件分别为 0700、0600 或更严。无法保证等效保护的平台暂不开放该 CLI 组合。
3. 在运行层保留本轮清理记录，包含受管文件相对路径、执行 ID 与替换后文件标识，不含配置正文。由准备入口创建并贯穿 PreparedRun，协作由 PreparedStep 持有。门面接收可选的本轮记录，在临时文件创建前登记，失败时清除临时及已发布的含密文件。含密 CLI 配置与登录态混写、无法区分文件来源或缺少清理记录时拒绝启动。清理只针对本轮受管产物。空分配、切换智能体及进程崩溃后的下轮复用也检查上次遗留，无法安全清除则阻止复用。禁止整目录删除、改写技能、会话或用户文件。并发同目录未经互斥不可复用。
4. `_prepare_reserved` 准备后发生异常、`_execute_prepared` 未进入消费即失败、`consume_run` 正常/异常/取消均覆盖。先停止客户端或子进程，再幂等清理，最后释放占用。不得让晚到的旧清理删除新执行的文件。T14 在协作自己的入口做等价清理。运行前 McpError 转 ConfigurationError，保持旧对话的异常释放与重生成语义。
5. `McpPool.connect_all` 当前最多处理 MAX_SERVERS=16 个服务，_connect_one 可能返回带 warning 的 _Connected，_register_tools 还会按每服务 32 个、总量默认 64 个工具截断，后者可通过内核配置调整。测试分别放入第 17 个必需服务、33 个工具的必需服务及 max_tools=1 的双工具服务，断言显式失败。在这些位置按 spec.required 处理可观测失败，禁止解析中文告警字符串。必需项被截断、连接失败、协商到未验证版本、列工具失败、无可用工具或必需服务工具被截断时，发已有 error 并停止模型请求。关闭所有已打开连接，包括 gather 中部分成功项。可选服务仍可只告警。工具调用时区分上游拒绝、isError 和成功，不自动换钥。CLI 只知下发时显示“配置已下发，连接未确认”。
6. `HttpConnection.connect` 当前发送 PROTOCOL_VERSION=2024-11-05，接受服务器回传版本且缺失时使用默认值。先保持旧 shared 行为。必需项直接检查 initialize 的原始 result.protocolVersion，缺失或不在已通过完整用例的版本集合则报错。测试至少覆盖已有请求版本、缺字段和未知值。额外版本按实际 Memora 回应与工具回归加入。`_post` 检查 host_allowed，握手后带上协商版本，服务端分配会话时按连接回传 Mcp-Session-Id。禁止将不同身份的会话合并。
7. 检查 `credentials.mcp_secret_values`、`runner._run_secrets`、`_redact` 与工具结果擦除路径，同步覆盖组合头与裸值。握手、工具失败和 CLI stderr 不得暴露服务返回的凭据。挂载失败的报错在 runner 之前，必须自行只使用安全文案。

**先写测试**　同一批 H 加不支持项时 MCP 取密次数为零。选择后暂停并切换 A1→A2，再恢复，旧准备失败，新一轮只见 A2。注入写第二个文件失败、挂载为空、前一轮遗留、取消、握手失败、协议不符、工具上限和旧可选服务失败。解析 JSON 验证头只出现一次，断言模型启动次数、关闭次数、空分配后的文件状态和任务卡重渲染取密次数。

```bash
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_execution.py tests/test_harness_mcp.py tests/test_harness.py tests/test_mcp.py tests/test_task_card_mcp.py tests/test_architecture.py tests/test_turn_integrity.py)
```

**通过**　进程内成功走到一次工具调用。必需项的可见错误不会变成“模型正常回答但没有工具”。报告每种内核状态与证据。取密后仍可能遇到撤销，不能承诺已经发出的请求可撤回。

<a id="t08"></a>
## T08 · 用测试替身证明可替换性

**先读** T06、T07，`Q/test_architecture.py` 与 `Q/test_harness_mcp.py`。**允许改** 新增 `Q/test_mcp_execution_provider.py`、`Q/mcp_fixtures.py`。若需要为替身改生产注册、表结构或业务分支，退回 T07 修复参数传递。

1. 只创建一次 U、P、H 及绑定。通过同一门面、同一真实解析与能力检查跑两轮，每轮新建上下文。第一轮默认原生，第二轮传测试文件内的 `prepare_fake`。两轮数据库输入保持不变。记录服务顺序、逻辑身份引用和版本，禁止保存连接材料。
2. 替身按选中项返回相同 slug、transport 和 required 的新规格，用测试内固定的 `https://relay.example.test/mcp` 替代原有 `https://tools.example.test/mcp`，附无上游权限的合成测试票据。两者都由 MockTransport 截获，不做真实 DNS 查询。不调用 read_selected。模拟传输只识别票据并返回一条固定工具结果。把受限读取设为调用即失败。不要全局禁用所有解密，模型网关有独立路径。
3. 比较两轮的注册行、绑定、凭据状态、模型调用前的工具名、调用结果和关闭次数。断言两轮命中不同的预期目标，允许差别仅限临时连接材料、执行标识与时间。确认替身参数中没有 ORM、授权头、网关密钥或可按任意用户读密的函数。
4. 分别替换为错误 slug、丢 required、试图将目标改为未授权地址、抛超时的替身。地址用例分别让原生材料与受信配置不一致、让替身收到其固定目标以外的响应，检查各自的目标校验，同时覆盖公共层拒绝不安全 URL。检查无挂载、无残留、无静默重试。伪造归属、禁用身份、未知能力时两个实现都不能收到调用。测试正常返回也不得绕过公共授权检查。
5. 保留架构守卫。新测试可检查生产入口未引用测试替身、适配器未导入上层。不要在生产中增加 fake 开关、环境变量、网关数据库或独立服务。

```bash
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_execution_provider.py tests/test_mcp_execution.py tests/test_architecture.py tests/test_collab_architecture.py)
```

**通过**　复用一套数据库、绑定、授权与内核调用，替换准备函数即可改变下游凭据。只证明单条连接准备可替换，不声称已验证网关路由、凭据代发或多服务聚合。


<a id="t09"></a>
## T09 · 管理 API 与双向分配契约

**先读** [MCP 路由](../../backend/app/api/mcp.py)、[智能体路由](../../backend/app/api/agents.py)、`B/schemas.py`、`B/main.py`、`F/lib/api.ts:request`。**允许改** 上述后端文件、T03–T07 对应运行层文件、`Q/test_mcp_identity_api.py`（新增）、`Q/test_mcp.py` 和 `Q/test_ownership.py`。前端调用留 T10。

### 9.1 服务与读模型

1. 复用现有 router。扩展 McpServerCreate、McpServerUpdate、McpServerRead、McpServerDetail 和 read_view。创建缺省 shared。新建普通身份服务只需以下字段，服务端生成 `auth_schema={"kind":"http_bearer"}`、binding_policy=reusable。none 禁止附加 env、headers。扫描项仍只读。禁止请求自定独占、验证器、内置标记、归属和版本结果。新路径要明确拒绝这些输入，不能仅依赖 Pydantic 忽略额外字段。

```json
{"name":"独立测试工具","transport":"http","url":"https://tools.example.test/mcp","auth_mode":"identity"}
```

2. 已保存服务本期锁定 auth_mode。需要改变时新建通用项、明确重新录入凭据并改绑，旧项由用户自行清理。PATCH 可改名称、说明、启用状态。换址用 `url、expected_endpoint_revision、confirm_endpoint_change=true`，走 T04。存在有效身份或关联的服务拒绝删除。内置项仍不可删。旧 create_row、update_row、delete_row 已有内部提交，涉及身份的跨表写入要收回提交到 HTTP 入口，测试原有调用点。不得把旧内置 PAT 播种并入用户编辑的事务。
3. 返回现有字段加 `auth_mode、auth_schema、binding_policy、endpoint_revision、endpoint_editable、supports_verification、memory_provider`。后两者在 T12 由声明决定，普通服务分别为 false、null。目录请求已有 type_id 时由后端返回 `identity_support、support_reason`，无内核时状态 unknown。反向分配还需要每个候选智能体的兼容性，在 AgentProfileRead 按其 definition 返回 `mcp_identity_support、mcp_identity_reason`，本期只判断 HTTP Bearer tools。
4. 新身份服务的列表、详情、使用数量、agent 摘要和修改入口均按实际 owner_id_for(user) 过滤。保留 shared 原有管理员可见范围。优先复用 auth_deps.require_owned_strict。`_require_visible` 原先允许的管理员权限不足以代替新身份检查。跨 owner 访问智能体的现有管理员读模型也要隐藏身份摘要，禁止通过该读模型回写他人独立授权。

### 9.2 身份 API

下表 `I` 表示 `/api/mcp-servers/{sid}/identities`。路径示例中的 iid、cid、pid 依次是身份、凭据、智能体 ID。新写模型用 `extra="forbid"`，秘密用 SecretStr，在受控边界取原值。时间使用带时区的 ISO 8601。未传和显式 null 不等同。

| 方法与路径 | 请求字段 | 成功响应 |
| --- | --- | --- |
| GET I | 无 | 200，`{items: IdentityRead[]}` |
| POST I | expected_endpoint_revision、name、label、token，expires_at 可省略 | 201，IdentityRead；端点版本不一致或已换址时 409（核验前就拒绝，不把令牌发往新端点） |
| PATCH I/{iid} | version，至少一项 name、enabled | 200，更新后 IdentityRead |
| DELETE I/{iid}?version=N | 无正文 | 204，无正文 |
| GET I/{iid}/credentials | 无 | 200，`{version,items: CredentialRead[]}` |
| POST I/{iid}/credentials | version、label、token，可选 expires_at | 201，含新版本的 IdentityRead |
| POST I/{iid}/credentials/{cid}/activate | version | 200，IdentityRead |
| DELETE I/{iid}/credentials/{cid}?version=N | 无正文 | 204，前端重读 |
| POST I/{iid}/verify | version，只验服务中当前凭据 | 200，`{identity,projects}`，成功更新验证时间和版本 |
| DELETE I/{iid}/bindings/{pid}?version=N&expected_revision=K | 只允许本人已软删智能体且确实占用该身份 | 204，调用 T05 的同一写入逻辑，保留其他绑定，T13 同步知识库 |

- IdentityRead 固定为 `id、mcp_server_id、name、enabled、version、state、verified_at、updated_at、active_credential、bindings`。active_credential 可空。bindings 只含本人 `profile_id、name、deleted、mcp_revision`。state 按优先级取 endpoint_changed、disabled、needs_key、unverified、ready。服务关闭另由服务字段标识。脚本不得把 unverified 当作已核验主体。
- CredentialRead 只含 `id、label、mask、status、expires_at、verified_at、created_at、retired_at`。过期单独显示，不在 GET 中改库。projects 只含 `id、name、visibility、access`。无验证器的服务请求 verify 或多钥切换返回 422。首次创建完成后用户可显式重验获取权限摘要。
- 每个写入口校验当前用户、全部父级 ID、版本和状态。提交一次，刷新后再投影。软删占用解除校验身份版本及智能体版本，活跃智能体走 PUT，不能通过这个入口只删某一行绕过知识库同步。

### 9.3 智能体接口和错误

保留 `PUT /api/agents/{pid}/mcp-servers`。AgentMcpUpdate 用 model_fields_set 或等价校验确保 mcp_ids、bindings **恰有一项**，不能沿用缺省空列表把字段缺失当成清空。拒绝 null、双传、空对象和嵌套未知键。新请求支持 expected_revision，双端必须发送。仅传 bindings 仍按计划兼容，用读取时版本做条件更新，该形式无法识别客户端较早打开的旧草稿。成功 200 返回 AgentProfileRead。

```json
{"expected_revision":3,"bindings":[{"mcp_server_id":"S","identity_id":null},{"mcp_server_id":"H","identity_id":"A-local"}]}
```

扩展 AgentMcpBrief，在原 id 等字段上加可空 `identity_id、identity_name、identity_state`，保留 mcp_ids、mcp_servers 原顺序及旧键。`_mcp_briefs` 批量读关联再拼投影，不能只按服务 ID 重查丢掉身份。`_to_read` 返回 mcp_revision。T13 再加 confirm_memory_switch 与提供方同步。不要新增第二条反向分配写 API。

| HTTP | 处理规则 |
| --- | --- |
| 401 | 只保留 Coda 自身未认证。前端 request 会处理登录失效 |
| 404 | 未找到、越权、错父记录、已软删身份。不暴露他人的名称与占用信息 |
| 409 | 版本、占用、删除冲突、隐式解绑或未确认换址。给出刷新、解绑或确认的动作 |
| 422 | 输入、模式或能力错误，远端 401/403 转安全中文提示，不返回上游内容。旧 shared 分配校验沿用 T05 |
| 502 / 504 | 上游网络、格式或服务异常 / 验证超时。取消向上传播，不能包装成成功 |
| 500 | 未知内部故障仅返回通用错误。保留安全定位信息，禁止打印 SQL 参数、原始异常正文或 payload |

**系统工具回归**　`scripts/mcp/coda_admin_mcp_server.py` 的 agent_set_mcp 和创建后可选的分配仍发旧 mcp_ids。沿用旧 PAT、当前用户与相同的服务端检查。不得增加让模型选择用户、签发 Memora Token 或直接换绑身份的参数。测试尝试省略当前身份服务得到 409，保留已有项成功。本次保留既有 PAT 和设备令牌的授权范围。Coda 目前不能仅凭这些凭据区分宿主用户与代其操作的系统工具，更细粒度的委派授权留待后续评审。

**请求顺序示例**　先用 U 创建 H，取得 sid。POST I 用下方结构（`expected_endpoint_revision` 取当前服务的端点版本），示例字符串仅表示测试端运行时生成的值。拿到第一个响应的 id 和 version 后，GET 凭据列表取得 cid。PATCH 修改身份名，从返回值取最新 version。再用第一次的 version 调 DELETE 应得到 409，GET 应仍看到新名称。随后用新版本删除未绑定身份应得 204。若使用 M 夹具，再按补录 → 激活 → 旧钥退役的顺序测试，每次取最新版本，不假定从 1 连续递增的固定值。

```json
{"expected_endpoint_revision":1,"name":"研究助手","label":"首枚测试凭据","token":"REPLACE_WITH_SYNTHETIC_TEST_TOKEN"}
```

**先写测试**　按表逐个发成功请求和错用户/错父级请求。检查 FastAPI 在进入路由前的 RequestValidationError，特别是嵌套 input、错误 JSON 和多余字段。必要时在 main.py 给受影响路径加窄范围安全错误处理，其他路径沿用已有处理器。测试原值与 Bearer 均不在错误响应、访问日志及异常日志。覆盖旧 mcp_ids、新 bindings、空对象、两端同时提交同一版本、删除占用、先停用再解绑、上游 401 不退出登录。T09 在测试中用 monkeypatch 替换运行层选取验证函数的本地入口，M 用夹具插入并保留 exclusive，H 不注入验证器。禁止公开测试参数。

```bash
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_identity_api.py tests/test_mcp_bindings.py tests/test_ownership.py tests/test_pat.py tests/test_mcp.py)
```

**通过**　附一组已脱敏的创建、绑定、读取、版本冲突、停用、解绑响应。失败后用独立会话复查。任何响应包含 secret_encrypted、明文、额外可写权限字段均不通过。

<a id="t10"></a>
## T10 · 桌面与移动端身份管理

**先读并允许改** `F/lib/types.ts`、`F/lib/api.ts`、`F/lib/mcp.ts`、`F/components/McpServerForm.tsx`、`F/components/McpDetailBody.tsx`、`F/pages/McpPage.tsx`、`F/mobile/pages/MobileMcpPage.tsx`、`F/index.css`、`F/mobile/mobile.css`。新增共享 `F/components/McpIdentityPanel.tsx`。不改应用路由或引入表单框架。

1. 按 T09 加类型、请求和状态中文映射。读模型与含 token 的单次写请求分开。统一编码所有路径参数，204 不读 JSON。对切换服务或关闭页面后的旧请求丢弃响应，可用现有取消方式或请求序号。避免把旧身份结果渲染到新服务。
2. 补齐 McpServerForm 的 FormState、initialState、toPayload、toJsonText、fromJsonText 和保存分支。共享模式保留原高级编辑、键值与空值不改行为。新建时可选共享鉴权、无鉴权、独立身份。无鉴权不提供 env 和 headers。独立身份只允许 HTTP 与非秘密 URL。切换时明确提示并清掉不兼容字段，禁止把之前输入的头自动搬进身份。独立模式关闭任意 JSON 编辑和 env、headers、命令区域，已有服务不允许切模式。内置 URL 编辑看 endpoint_editable。
3. 两端使用同一详情组件。auth_mode=identity 时展示服务配置状态、添加身份、身份列表和选中详情。服务未配置时先引导保存地址。列表显示标签、当前凭据掩码、验证状态、绑定数和刷新入口。详情列出绑定影响、当前/待用/已停用、有效期、验证时间。supports_verification=false 时显示“外部身份未核实”，隐藏补录、重验和激活。
4. 添加、补录使用独立密码框和最短组件状态。关闭、切换、成功、失败均清空秘密，失败保留非秘密名称和标签。禁止 localStorage、URL、可复制 JSON、前端日志、通用 agent 草稿或自动填回掩码。初次提交后只读服务端摘要。变更期间禁双击，成功重读身份与凭据，保留选中 ID。
5. 激活、停用当前凭据、删除、换址列出受影响的本人智能体，明确远端撤销须另行操作。换址要展示新主机和旧验证失效后如何恢复。409 刷新后重新确认，禁止自动重放含密请求。无 active 时显示“待换钥”。项目权限只有只读展示，标“上次验证”，不得声称已通过实际工具调用。
6. 桌面可用分栏与已有弹窗。移动端采用现有全屏详情或抽屉，返回不泄露输入。输入有 label，状态有文字，键盘可完成提交与取消，焦点回到打开按钮。

**先验场景**　在隔离实例建 H，新增两个本地身份，刷新、关闭重开、改名、停用、删除无绑定者。打开两个标签页改同一条，后提交者看到冲突。用超长名称和空 Token 检查错误。选中 H 后快速切 S，H 响应不得覆盖 S。多钥按钮的真实成功操作留 T12。不要为演示搭生产假验证器。

```bash
(cd frontend && npm run typecheck && npm run build)
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mobile_web.py tests/test_mcp_identity_api.py)
```

**通过**　按 §0.3 补全量及双端操作。分别记录桌面和 390px 宽移动端的成功、冲突、失败清空、旧服务编辑结果。浏览器检查只确认字段有无，不复制带 Token 的网络请求。静态资源测试不能替代上述操作。

<a id="t11"></a>
## T11 · 智能体页与服务页双向分配

**先读** `F/components/McpPicker.tsx`、`F/components/NodeInspector.tsx` 和 T09。**允许改** T10 的前端文件、`F/components/McpAssignPanel.tsx`、`F/components/McpPicker.tsx`、`F/pages/AgentEditPage.tsx` 与 `F/mobile/pages/MobileAgentEditPage.tsx` 中的 AgentMcpPanel、新增 `F/lib/mcpBindings.ts` 和共享 `F/components/McpBindingEditor.tsx`。不要把协作图改成身份列表。

1. 保留 setAgentMcpServers 的旧字符串数组签名。新增 `setAgentMcpBindings(id, bindings, expectedRevision, ...)` 调同一 PUT。抽出 `fromAgent、setBinding、removeBinding、validateDraft` 纯函数。以完整 mcp_servers 和 mcp_ids 交叉核对顺序，不一致则重新读取并禁止覆盖。更换身份原位置更新，新增追加，删除只移除目标。用有序的服务 ID 和身份 ID 比较脏状态。
2. 桌面与移动端 AgentMcpPanel 当前只持有 mcpIds。改为共用编辑器，McpPicker 可继续负责勾选。勾选 H 展开身份选择，未选不允许保存。下拉只在选中服务后加载。占用、过期、停用、端点失效、能力未知均显示原因，保留已分配但失效项的解除入口。当前本人已有独占项允许原样保留。切换服务先清旧候选。
3. 服务页 McpAssignPanel 原点击即写字符串数组。身份服务先选智能体和身份，再读取该人的完整分配，按草稿基准版本验证，通过同一新 PUT 提交。共享服务也必须保留其他身份。若版本已变，先刷新让用户重新确认。禁用当前行避免二次提交，失败不伪造成功，成功刷新详情、占用、使用数、智能体与版本。
4. 只有已软删占用者提供“解除历史占用”二次确认，用 T09 专用 DELETE。其他解绑走完整 PUT。保存成功按返回重置本区基准，不覆盖其他未保存草稿。NodeInspector 和移动协作表单仍使用 string[]，不询问身份。
5. 禁止用搜索结果、可用列表或本页过滤后的智能体集合构造全量保存请求。409 只显示本人可操作原因。对删除或换内核前的受影响项给出先解绑指引。T13 增加打开或关闭知识库的确认。

| 操作 | 服务端应读到 | 双端确认 |
| --- | --- | --- |
| P 有 S，正向追加 H→甲 | S、H→甲 | 刷新仍保持次序，服务页显示 P |
| 服务页改 P 的 H→乙 | S、H→乙 | 没有第二条 H，甲占用数减少 |
| 给 Q 选可复用的乙 | P、Q 都有乙 | 不改变 P，乙展示两项影响 |
| 过滤隐藏 S 后改 H | S 仍在原位置 | 清空过滤可见 |
| 两端同时改 P | 一方成功，一方 409 | 失败方刷新后仍可人工重做 |
| 复制、删除与解除历史占用 | 副本无 H，原占用须显式解除 | 只影响指定占用 |

```bash
(cd frontend && npm run typecheck && npm run build)
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_bindings.py tests/test_mcp_identity_api.py tests/test_collab_node_overrides.py tests/test_mobile_web.py)
```

**通过**　上表逐行测桌面正向、移动反向，再互换入口。读取后端结果验证，不能用前端乐观更新作为证据。独占冲突在 T12–T13 用真实声明复测。


<a id="t12"></a>
## T12 · Memora 内置 HTTP 服务与主体核验

**先读** [内置声明](../../backend/app/builtin_mcp.py)、[播种与编辑](../../backend/app/runtime/mcp.py)、`B/egress.py`。对照相邻仓库 `../Memora/backend/memora/api/agent_memory.py` 的 identity、discover，`api/agent_mcp.py` 的 TOOLS、manager、agent_mcp，`application/agents.py` 的 discover。**允许改** `B/builtin_mcp.py`、`B/runtime/mcp.py`、`B/runtime/mcp_identities.py`、新增 `B/runtime/memora_verifier.py`、T09 的 MCP 路由与 schema、T10 的 URL 编辑及验证结果展示、`Q/test_memora_mcp.py`（新增）、`Q/test_mcp.py`、`Q/test_ownership.py`、`Q/test_mcp_baseline.py`、`Q/mcp_fixtures.py`。只读 Memora。不新建 stdio 脚本。

### 12.1 先让服务能被正确配置

1. BuiltinServer 目前有必填 script 和基于解释器的 command、args。把 script 类型改成可空，保持原字段顺序，旧声明仍显式提供路径。追加有兼容默认值的 transport、auth_mode、binding_policy、endpoint_editable、verification_kind、memory_provider。stdio 仍要求脚本，http 不接受脚本，command=None、args=()。验证器标识只用于后端分发已知验证函数，不能从数据库字符串动态导入模块。
2. 新声明 key、slug 为 `memora`，名称 Memora，transport=http、auth_mode=identity、binding_policy=exclusive、endpoint_editable=true、verification_kind=memora_projects、memory_provider=memora。无 managed 参数，无 PAT，无本地脚本。加入 BUILTIN_SERVERS，沿用 _BY_KEY 查找。由声明导出 T09 的 auth_schema 和读能力。运行框架不能写按 builtin_key 或 slug 选择厂商的判断。
3. 调整 ensure_builtin_servers 的创建和更新，_builtin_script_note 仅检查 stdio，_settle_builtin、refresh_builtin_tokens、builtin_param_warnings 避开没有托管参数的 HTTP 项。逐用户一条，保留 _builtin_slug 防重名。初始 url 为空、enabled=false、available=false，界面显示“待配置”，目录必须允许找到并编辑。保存合法地址后 available=true，用户显式启用。available 只表示配置就绪。重复播种、启动、重扫、停用再启动不覆盖用户地址、slug、版本、凭据或绑定。检查 retire_orphan_builtins 不会误退役新项。
4. _ensure_builtin_connection 只对声明允许的项放开 URL，保留旧脚本的保护。update_row 不因修改展示名称重算已分配的内置 slug。内置编辑请求只传允许字段，拒绝替换协议、脚本、参数、env、headers、授权策略。未配置时不得录入秘密。T13 之前先阻止该知识库声明的新绑定，避免进入双挂载中间状态。仅在测试中以已核验数据验证 T07 路径。

### 12.2 固定端点与核验算法

**输入约定**为完整 MCP URL，例如 `https://memora.example.test/mcp/agent`。首版只支持根路径部署，去掉单个末尾斜杠。UI 按服务端声明给出格式提示。拒绝其他路径、编码混淆、userinfo、query、fragment 与非回环明文 HTTP。按 T04 规范化，instance_key 取规范化 origin。通过该 origin 拼固定 `/api/agent/v1/projects`。不让用户另填验证 URL 或手工指定私有项目 ID。

1. 验证器只做一次 GET，携带单个 Authorization Bearer 和 Accept application/json。新建独立 httpx 客户端，不带人类 Cookie、管理 Token、模型网关认证或其他 MCP headers。先检查 host_allowed，再用 wrap_client，禁止把用户输入自行加入 extra_hosts。拒绝重定向，默认验证 TLS。一次操作总超时 10 秒，最多读取 1 MiB 解压后响应。取消必须中断并关客户端，不做候选主机探测。
2. 只接受 200 的 JSON 数组。每项校验非空平台 id、name、visibility、access。只接受 agent_private、workspace_shared 与 read、write、delete。ID 去重防歧义，重复视为失败。必须恰有一个 agent_private。用该私有项目的 id 作 subject_key。不可用 Agent ID 或显示名称代替项目 ID。共享授权只展示当前结果，不能借它判断两个身份相同。
3. 返回 T03 的 IdentityProof。T04 复核实例、主体、端点版本。新钥验证为其他主体时保留原 active。显式重验发现当前主体变化时按 T04 停用并提示核对反代配置。0 个或多个私有项目不建立身份。禁止在 REST 不可用时只按标签接受。401/403、超时及格式错误按 T09 映射。
4. 编写两个独立测试。一条直接测验证函数，另一条通过真实 HttpConnection、McpPool 和模拟传输跑初始化、通知、tools/list、tools/call 的 list_projects。两边模拟相同的私有项目，并注入反例证明不能把 REST 成功当作 MCP 成功。实机核对留 T16。两条链路不共用登录态。生产通用执行代码不解释项目字段。

最小合成返回样例，验证器应得到 PA 和两个项目的只读摘要。

```json
[
  {"id":"PA","name":"研究私有库","visibility":"agent_private","access":"delete"},
  {"id":"G","name":"团队库","visibility":"workspace_shared","access":"write"}
]
```

### 12.3 必须更新的旧断言

- `test_mcp.py:test_builtin_mcp_servers_are_seeded_editable_and_parameterized` 原断言首次为 3 且逐项有脚本。改成精确检查四项，以及原三项分别具有同样的脚本、启动参数和保护语义，第四项无脚本。第二次新增数为 0。保留缺脚本告警测试。
- `test_ownership.py:test_builtin_mcp_servers_are_scoped_to_their_owner` 按四项检查 R、U、V 互不可见且每人只有一份。调整 T01 计数时保留原三项的强断言。确认不引入第四个打包脚本或签发额外 PAT。
- `test_memora_mcp.py` 参数化首配、换址、重复播种、停用、同名冲突、私有项目缺失/重复、错误来源、恶意 Location、超大正文、错误 MIME、超时、取消、被出口阻断、A2 同主体、B1 异主体、A2 另建身份冲突、项目可见性更新及匿名请求。断言被拒目标收到请求数为 0。

```bash
(cd frontend && npm run typecheck && npm run build)
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_memora_mcp.py tests/test_mcp.py tests/test_ownership.py tests/test_pat.py tests/test_coda_admin_mcp.py tests/test_desktop_installer.py tests/test_harness_mcp.py)
```

**通过**　可从两端保存地址、核验 A1、补录 A2、激活 A2、读到相同私有项目并拒绝 B1 混入。若测试实例尚未提供，只报模拟结果。真实 MCP 协议有差异时记录请求阶段与版本，暂停该组合，禁止临时接入另一套 SDK 或代理。

<a id="t13"></a>
## T13 · 知识库提供方、绑定事务与提示词

**先读** [知识库规则](../../backend/app/knowledge_base.py)、[提示拼接](../../backend/app/persona.py)、[旧项目准备](../../backend/app/runtime/agent_memory.py)、`B/api/agents.py`。**允许改** 这些文件、`B/schemas.py`、`B/runtime/mcp.py`、`B/runtime/mcp_execution.py`、`B/runtime/service.py`、`B/main.py`、`B/bootstrap.py`、`B/api/conversations.py`、`B/api/system.py`、`B/collab/execution.py`、T10–T11 的双端文件、`F/lib/agentDraft.ts`、`F/components/MemoryFields.tsx`、`F/components/AgentCreateDialog.tsx`、新增 `Q/test_memora_knowledge_base.py` 和既有 `Q/test_knowledge_base.py`、`Q/test_persona.py`。不得改 Memora 权限或写迁移脚本。

### 13.1 只有一个保存事实

- memory_provider 只取 `basic_memory | memora`，缺失按 basic_memory。memory_mode 仅表示 Basic Memory 的 shared/private，切走保留旧值。人格和 core_memory 独立。Memora 身份从 agent_mcp_servers 读取，不能在 profile 再存一份身份或 Token。
- AgentProfileRead 增加 memory_provider。AgentProfileUpdate 增加可选 `memory_provider、memory_binding、expected_revision、confirm_memory_switch`。memory_binding 的结构同单条 Binding，只用于提交选择。先用 exclude_unset 区分缺省，取走临时字段后才进入原属性赋值与路由冻结逻辑。AgentMcpUpdate 增加 confirm_memory_switch。普通旧请求保持原字段。
- 创建智能体先保留原有关闭或 Basic Memory 流程，新增独立身份在创建完成后设置。创建请求试图直接启用 Memora 时明确拒绝并提示先创建。已有 Basic Memory 选项保留。副本若来源是 Memora，默认知识库关闭，无身份，保留旧 memory_mode。
- 删除 T12 临时绑定限制。两种接口复用一个运行层函数，先查原配置与顺序，计算最终完整绑定和提供方，执行权限、确认、能力、占用校验，再由同一个 replace_bindings 写关系与 profile。原 update_agent 对智能体字段有批量赋值，必须在赋值前记下旧提供方、开关、mode 和 mcp_revision，防止先改对象再比较导致切换检查失效。仅知识库状态改变也需做版本条件更新，**同一保存操作 mcp_revision 最多加一**。辅助函数只 flush，入口统一 commit。回滚后默认项、route_snapshot、人格和绑定都不应部分更新。

```json
{"memory_enabled":true,"memory_provider":"memora","memory_binding":{"mcp_server_id":"M","identity_id":"A"},"expected_revision":4,"confirm_memory_switch":true}
```

| 旧状态和操作 | 应写入 | 必须保护的行为 |
| --- | --- | --- |
| 关闭 → 从 MCP 页加 M→A | enabled=true，provider=memora | 唯一有效绑定，其他项顺序不变 |
| Basic 开启 → 从任一入口加 M | 确认后切到 memora | 未确认返回 409，原库不动 |
| Memora → 换 B | 原位置换身份 | 确认影响，B 已占用或不可用整笔回滚 |
| Memora → 关闭或从新 PUT 移除 M | enabled=false，保留 provider=memora 方便再次选择 | 移除绑定，保留身份、项目和笔记。不自动开旧库 |
| Memora → 开启 Basic | 明确确认后移除 M、启用 basic_memory | 保留旧 mode，旧项目准备失败则不改绑定 |
| 修改核心记忆、技能或其他服务 | 未显式变更的知识库和身份保持 | 旧请求重复传相同开关不隐式切库。旧请求试图关闭 Memora 须提示升级 |
| M 的凭据失效或服务暂停 | 保留绑定与配置，显示不可用 | 普通运行显式失败，允许解除，不退到 Basic |
| 节点排除 M 或辅助任务 | 只影响本轮运行 | 不写数据库，不追加 M 或其提示 |

启用或更换 Memora 必须带有效 memory_binding 与 expected_revision。当前已启用且没有换绑请求时可复用原绑定。跨提供方或换身份时要求 confirm_memory_switch=true。新 PUT 明确移除 M 即可关闭，前端先展示影响。知识库 PATCH 从已有完整关系中只替换对应项。禁止前端先 PATCH 再 PUT 造成半成功。由声明中的 memory_provider 识别内置项，手建同名 HTTP 服务永远不会自动变为知识库。

### 13.2 旧库和提示词必须一起检查

1. 在 knowledge_base 增加只判断“启用且使用 Basic Memory”的纯函数，保留对旧 profile 的默认。逐处检查 `api/agents.py:_validate_memory_capability、_ensure_memory_project、create_agent、update_agent、duplicate_agent`，`runtime/agent_memory.py:ensure_project、ensure_enabled_projects`，`main.py` 启动预热查询，`bootstrap.py:backfill_agent_memory`。仅旧提供方触发旧项目、warm_shared 或旧回填，旧回填不能覆盖已选新提供方。外部已创建但本地提交失败的旧项目允许后续幂等复用，不能自动删除用户数据。
2. 在 prepare_mcp_home 把原自动追加 Basic 的条件和无 mount 告警都限制为旧提供方。Memora 仅来自普通分配一次。检查手工分配的旧 Basic Memory，若会与新库同时生效，保存时明确提示先移除冲突项，禁止依靠 slug 猜测陌生服务。保留旧平台 Basic Memory 对历史手工项的去重。无效的已启用 Memora 缺少绑定时报告配置错误，不能无工具继续执行。
3. `persona.compose_system_prompt` 新增可选的本轮知识库提示参数。用未提供哨兵区分默认计算与显式不追加。默认仅沿用旧库提示。由 knowledge_base 根据已确认的选择生成纯文本，不能读数据库。无 Memora 选择时不生成新提示。提示中不要放身份 ID、Token、项目正文或自造的工具名称。
4. 五个调用点一起改。`runtime/service.py:_prepare_reserved` 在 _auto_compact_context 前拿到无密选择和提示，给估算与 build_context 传相同文本，物化复用选择。`collab/execution.py:_build_context` 依据 node.mcp_ids 的实际覆盖决定。`api/conversations.py`、`api/system.py` 的估算只用已授权元数据，不能取密、发 HTTP、创建目录或因单个未就绪服务导致整个概览失败。估算不可用时省略该提示并注明近似。新路径挂载失败终止，不发送错误提示给模型。
5. Memora 提示写清先 list_projects，以返回的 project_id 调 search_notes、read_note、create_note。默认只写私有项目。共享写需用户明确目标且有 write 或 delete。更新前读取 sha256，使用 expected_sha256，冲突重读。权限不足如实报告。只有旧提供方保留 bm_* 规则，消息历史、核心记忆和任务卡拼接顺序不变。

### 13.3 双端保存和回归

在 `F/lib/agentDraft.ts` 的 AgentDraft、draftFromAgent、memory 保存分支、isMemoryDirty、alignScope 同步提供方、身份选择和版本。两端 AgentMemoryPanel 共用 KnowledgeBaseFields，旧库显示 shared/private，新库复用 T11 身份选项。选择前显示会停用的旧库和“不会迁移已有笔记”。身份无效时可改绑或关闭。MCP 页保存后同一 agent.id 也要刷新未修改的知识库区。若该区已有草稿，保留并提示版本过期。反向刷新同理。禁止重置其他分区输入。

**先写测试**　按 13.1 表逐行覆盖两种 API 并对比最终行。强制在关系 flush 后、profile 写入后、commit 前失败，独立会话读回。禁用所有 Basic Memory 外部操作的测试桩，验证纯 Memora 场景不触发。断言每轮 M 数量为 1、Basic 为 0，切回相反。检查压缩估算与实际文本相同、辅助与排除均无提示、旧共享与私有、复制、软删除、重启与换内核。

```bash
(cd frontend && npm run typecheck && npm run build)
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_memora_knowledge_base.py tests/test_knowledge_base.py tests/test_memory_settings.py tests/test_persona.py tests/test_mcp.py tests/test_turn_integrity.py tests/test_collab_node_overrides.py)
```

**通过**　从任一入口保存后，另一个入口刷新能看到唯一一致的配置。双端完成“原共享库 → Memora → 关闭 → 原共享库”及私有模式各一次。旧数据能继续访问，未发生自动复制或双写。


<a id="t14"></a>
## T14 · 协作、IM、召唤与远程设备

**先读** [协作执行](../../backend/app/collab/execution.py)、[IM 桥](../../backend/app/im/bridge.py)、[设备转发](../../backend/app/devices/dispatch.py)、[设备接收](../../backend/app/api/devices.py)、`B/runtime/service.py`。**允许改** 这些文件、`B/collab/api.py`、`B/collab/engine.py`、`B/collab/schemas.py`、T06–T07 的范围与清理逻辑、`F/components/NodeInspector.tsx`、`F/mobile/components/CollabNodeForm.tsx`、`F/lib/mcpBindings.ts`、新增 `Q/test_mcp_execution_paths.py`、既有协作/IM/设备相关测试。协作仍只有 execution.py 能依赖 runtime，IM 仅经 bridge.py，设备叶子不导入运行层。

### 14.1 协作两条入口都要覆盖

1. `NodeSpec.mcp_ids` 保持可空字符串数组。节点不增加 identity_id、token、owner_id。拒绝新授权字段和对象型列表元素，不能把它们存进图或运行快照。桌面和移动只允许选择该节点智能体已绑定的身份服务，仍可选原允许的 shared。切换智能体后重新校验，显示失效项并提示移除，不自动指派其他身份。
2. `_assert_graph_refs_owned` 目前管理员会提前返回。把独立身份引用校验放到该返回之前，按当前用户、节点 profile 和已分配服务一起校验。保留原 shared 检查。不得为 API 校验增加 collab 到 runtime 的直接导入，可从 collab/api.py 做现有的表级引用检查，最终权限判断仍在 execution.py 调共享门面。创建、修改、复制、从旧图开始运行都要覆盖。快照只表示选择，不能视为持续有效的授权。
3. `_resolve_profile` 先核对 CollabRun.owner_id、实际 profile 及节点声明，再决定是否允许身份路径，放在 bind_gateway、decrypt_for_profile 与 _step_cwd 前。`prepare_step、prepare_chat` 把同一个范围传给 _build_context。继承或允许的覆盖先走 T06，再生成 T13 提示与 T07 挂载。异常转 StepError，含节点名称和安全原因，禁止只记日志后启动。
4. `_home_scope(run_id, profile_id, channel)` 在同一步骤通道并行使用同一 profile 时会碰撞。对可能写入独立凭据的运行追加每次准备唯一的 execution_id，在 prepare_skill_home 与 prepare_mcp_home 使用同一结果。不要改动协作共享工作区、审计目录或旧续聊路径。对不能保证隔离的组合直接拒绝。禁止把密钥带入工单文件。
5. 检查 engine.py 的聊天、串行、并行三个 prepare 调用位置。stream_step 退出在 finally 关闭资源并清理，准备后尚未进入流就失败也要释放。沿用 cancel_event、step_timeout_seconds 与原协作事件。一个节点失败不能清除另一节点的配置或替它关闭连接。

| 节点输入 | P 默认 S、M→A 时的结果 |
| --- | --- |
| null | S、M→A，提示可用 |
| [] | 无普通分配，M 不出现且无提示。保留与此无关的旧 Basic 自动注入规则 |
| [S] | 仅 S，无 M 提示 |
| [M] | 仅 M→A，不允许节点指定其他身份 |
| [未授权身份服务] 或运行前已解除 M 而图仍显式引用 | 拒绝，零取密。不得当成空列表 |
| 图保存后 A1 切为 A2 | 下一步解析为 A2，图数据未变 |

### 14.2 复用可信范围，禁止从消息推断身份

| 入口 | 必须做 | 复现与预期 |
| --- | --- | --- |
| 网页普通、重生成 | _prepare_turn 保持原对话占用。核对 profile 与 route_snapshot 的有效内核，MCP 实时取值 | 发一轮后换钥再生成，使用新钥。失败保留旧回复且释放锁 |
| 召唤 | _prepare_reserved 选被召唤者。build_context 当前将 session_id=None 回退到 conversation.session_id，改用独立未传哨兵，或在召唤分支显式清空构造后的会话 ID。保留正常续接和被召唤者的独立 HOME | P 主会话已有内核会话，召唤 Q。断言只用 B1、不续接 P 的内核会话，下一轮 P 仍用 A。原共享对话文本仍可能包含历史引用 |
| IM | ensure_conversation 核对 chat 属于当前连接、connection.owner_id、选定 profile 和已有 conversation 的归属。换绑沿用新开对话。prepare_run 从可信连接传范围 | 旧聊天换绑后使用新身份。伪造其他用户的 conversation_id 时禁止复用。消息文本中的租户、用户或身份字段无授权意义 |
| 设备发起方 | 保留 prepare_remote_run 的提前分流和 RemoteRequest 现有字段，使用设备协议自身的认证 | 检查出站 JSON 原字段，仅含原有业务参数。不携带本机身份、绑定、模型密钥、MCP 地址或 Token，本机解析调用为零 |
| 设备执行方 | 用 grant.device.owner_id 和目标记录重新授权，检查 _named_profile、_pick_profile、_owned_agents 对空归属的处理。身份路径要求精确归属，不能靠 None 选任意用户 | 目标选定 Q 就用目标 B1。本地同名智能体不产生影响。目标绑定缺失、失效或内核不兼容时拒绝需要该服务的运行，不向发起方取密 |
| 设备续聊 | _remote_conversation 已验 owner，还要在变更 model 或提交前校验明确指定的目标与旧 conversation.agent_profile_id 一致。未点名的旧客户端按原对话实际 profile 重新校验 | 同用户旧会话属于 P，显式点名 Q 返回 409，不能继续以 P 运行。跨归属 404。无目标且无配置要求的普通旧对话仍可使用 |

**限制**　现有设备报文没有“要求目标必须拥有某个本机服务”的字段。目标自身没有开启 Memora 且没有该项绑定时，不能推断发起方期望它自动获得 Memora。不要为此同步目录或授权。IM 当前以连接所有者为边界，群聊成员不会因此自动获得独立的 SaaS 租户。保持既有配对和聊天访问控制。

**先写测试**　逐行实现上表。额外让 P 的两个节点在相同 run 和 channel 并行，分别继承与排除 M，在两者挂载完成后取消其中一个。另一方工具调用和清理不受影响。复测同名不同 owner、旧远端请求、辅助任务、聊天与单步超时。

```bash
(cd frontend && npm run typecheck && npm run build)
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_execution_paths.py tests/test_collab_node_overrides.py tests/test_collab_parallel.py tests/test_collab_engine.py tests/test_collab_api.py tests/test_collab_architecture.py tests/test_im.py tests/test_im_architecture.py tests/test_devices.py tests/test_devices_bidirectional.py tests/test_devices_architecture.py tests/test_turn_integrity.py)
```

**通过**　记录每条路径上的执行设备、智能体代号、凭据标签、是否有知识库提示、清理结果。没有复用原身份、串用 HOME 或向远程下发源端 MCP 凭据。真实双设备尚未验证时单独列出。

<a id="t15"></a>
## T15 · 权限、并发、故障和泄露回归

**先读** T01 夹具及 T02–T14 每项失败断言。**允许改** 新增 `Q/test_mcp_isolation.py`、`Q/test_mcp_races.py`、`Q/test_mcp_redaction.py`、`Q/mcp_fixtures.py` 和本手册相关测试。此项以回归为主，发现业务缺陷先定位原任务，回到其允许范围做最小修复并重跑原验收。禁止 mock 掉被验证的授权、事务、加密或选择逻辑。

### 15.1 用同一份数据做负例

| 测试名建议 | 触发条件 | 必须观测到 |
| --- | --- | --- |
| test_owner_matrix | R、U、V 依次访问其他人的服务、身份、凭据、占用、验证、激活和绑定接口 | 404 或 T05 规定的旧错误，无他人名称、占用和请求副作用 |
| test_wrong_parent | U 的身份配 V 的服务、A 的 cid 配 B、P 绑定 Mv、同时伪造 owner_id/subject_key/exclusive | 404 或 422，未解密、未调用上游，原数据不变 |
| test_local_owner | 认证关闭时混合 NULL 行与有主行，打开认证后执行合法回填两次 | 只读本地范围，回填幂等，无跨归属占用 |
| test_disabled_history | 停用身份、撤销 active、软删智能体、复制、换内核、恢复旧 route_snapshot | 无借用、无身份授权快照，旧消息可读，原独占需显式释放 |
| test_legacy_clients | 老页面只传 mcp_ids、旧知识库字段、旧设备报文、旧协作图 | 能兼容的保留，可能丢授权的操作明确失败 |
| test_provider_parity | 用原生和 T08 替身跑相同无权请求 | 两种路径都在准备之前拒绝，数据库不变 |
| test_generic_bearer_parity | 同一内核依次消费 H 与 M，再用测试 CLI 适配器消费同一份 M 绑定 | 仅凭服务声明、选择和统一准备函数成功。通用连接代码无 Memora 工具名、私有项目解析或内核格式分支 |
| test_untrusted_tool_input | 在消息、工单、IM 和工具参数放入其他人的身份或项目 ID | 不改变 Coda 执行归属。Memora 拒绝未授权项目，禁止把错误当空结果 |
| test_old_services | 旧 stdio、HTTP、SSE、扫描项、内置项、技能、Basic、任务卡、模型网关 | 与 T01 等价，现有 PAT 归属规则未放宽 |

### 15.2 用明确暂停点复现竞争

所有任务共享同一临时数据库文件，各自独立 SessionLocal。用测试回调和 asyncio.Event 控制顺序，限制等待时间，finally 释放并回收任务。写事务中不能互等对方持有的锁。真实 SQLite 约束至少跑一次，不能用 Python 字典代替。

| 场景 | 暂停点和并发动作 | 再次读取与断言 |
| --- | --- | --- |
| 同一主体重复创建 | A1、A2 都完成外部验证后放行写入 | 一份有效身份、一枚首钥，另一请求 409，无孤儿凭据 |
| 独占抢占 | P、Q 同读空闲 A 再提交 | 一个成功、一个 409，失败者原 S 顺序不变，独占行唯一 |
| 同版本轮换 | A2、同主体 A3 持有相同 version 激活 | 仅一方生效，唯一 active，版本只加一 |
| 核验中换址 | 旧端点响应被阻塞时提交新端点，再返回旧成功 | 旧验证不能写入，旧凭据没有发往新端点 |
| 选择后撤销 | P 选中 A1，在受限读取前退役或改绑 | 本轮失败，不换 A2，下一轮按数据库重新决策 |
| 双向编辑 | 页面修改绑定与知识库页同时用 revision=N 保存 | 只有一套完整结果能提交，不会出现开关与关系相反 |
| 两个执行者并发 | P 和 Q 同服务同路径，交错初始化、列工具、读写、关连接。令 Q 比 P 先完成 | 按实际出站头标签统计，P 只用 A，Q 只用 B。权限、响应、工具路由和临时文件不交叉 |
| 清理竞态 | 上一轮延迟清理，下一轮准备或空列表复用，另一路异常退出 | 旧清理不删除新文件，客户端已关闭，无旧凭据可读 |
| 事务与取消 | 首次 flush、降级旧 active、写关系后、最终提交前分别抛错。握手或工具调用时发取消 | 失败写入全部回滚，取消向上层传播，运行表终结，可再次发送，旧回复保留 |

对外并发请求不能向用户暴露 SQL lock 文本。若 SQLite 锁竞争导致预期冲突返回 500，修复相应短事务的写入顺序和条件更新，再证明可重复。禁止捕获所有 OperationalError 伪装成 409，禁止自动重放上游请求。

### 15.3 检查秘密经过的每一层

1. 用随机合成标记让假上游分别回显裸值和完整 Bearer。另测非 JSON 错误、异常堆栈、换行、配置校验失败、CLI 输出和工具结果。检查 caplog、异常返回、REST、SSE、运行快照、工具轨迹、IM、协作事件、设备报文、落库的消息和选项、工作区、命令行和测试失败输出。日志检查要包含准备期与清理期。
2. 只允许原始值存在于正在提交的秘密字段、后端必要的短期内存、明确批准的受控连接/配置与目标请求。数据库凭据列必须是密文。按表逐列检查业务保存字段，结束后扫描临时 HOME。不得输出被命中的字符串。检查使用测试标记，不要扫描用户目录。
3. body、URL 或外部日志可能由用户主动写入历史敏感文本。本次保证平台不会主动注入或透传已知运行秘密，不承诺清理任意历史、用户输入或第三方已持有的副本。检查旧凭据撤销和切换后的新运行。存在残留风险立即阻止该组合放行。

```bash
(cd backend && .venv/bin/python -m pytest -q -rs tests/test_mcp_isolation.py tests/test_mcp_races.py tests/test_mcp_redaction.py tests/test_credentials.py tests/test_egress.py tests/test_runner.py tests/test_task_cards.py tests/test_auth.py tests/test_ownership.py)
(
  set -e
  cd backend
  for cycle in 1 2 3 4 5
  do
    .venv/bin/python -m pytest -q -rs -x tests/test_mcp_races.py
  done
)
```

**通过**　所有竞争用例连续五轮通过，无偶发超时，负例请求次数和回滚状态符合预期。附已检查的输出渠道与未覆盖的运行环境。出现一次串用、泄露、越权、残留或非原子保存即阻断发布。


<a id="t16"></a>
## T16 · 全量验证、真实联调与回退验收

**先读** [设计计划 §6–§9](memora-mcp-plan.md)、`../Memora/docs/agent-mcp.md`、全部前序交接记录。**允许改** 未来完成实施后的 `docs/架构/architecture.md` §6、`docs/架构/ai-coding-standard.md` 的 MCP 约定、`docs/功能文档/admin-mcp.md` 中受影响的内置说明、`docs/功能文档/记忆系统.md`、`docs/计划任务/collaboration-design.md`、`docs/README.md` 的状态及必要的相关测试。缺陷按所属任务修复，不能在验收阶段顺手扩展功能。此任务只验收，不自动发布、推送或动生产库。

### 16.1 重建与完整回归

1. 记录实际提交、工作区变更、平台、Python、Node、Coda、Memora 和内核版本。逐项核对 T01–T15 结果，确认没有测试参数流入生产，无新增运行依赖、无 Provider 注册系统、无第三方 Gateway，无 Coda 内核按厂商分支。核对新测试包含在 pytest 的收集目录。
2. 按顺序运行下列命令。若修复涉及前端，从构建开始重跑。依赖 dist 的测试不能复用旧构建。核对 typecheck、build、pytest 和架构守卫各自退出码。按 T01 对比失败和跳过，写出原因，不把未执行记作通过。

```bash
(
  set -e
  git status --short
  git diff --check
  (cd frontend && npm run typecheck && npm run build)
  (cd backend && .venv/bin/python -m pytest -q -rs tests/test_adapters.py tests/test_deepseek_harness.py tests/test_harness_mcp.py tests/test_mcp.py tests/test_architecture.py tests/test_docs_consistency.py tests/test_mobile_web.py)
  bash scripts/test.sh -rs
)
```

3. 在空库和脱敏旧库副本分别启动隔离实例。首次启动和再次启动后检查表、索引、外键、用户可见目录、原服务数与新增内置数。对比旧密文、原顺序和 Basic 项目选择。保留受控的测试加密材料，库文件单独复制不等于能恢复加密凭据。不得对在线写入的 SQLite 直接复制单一主文件作为一致性备份。
4. 以 §0.3 的实例测试桌面和移动，复查 T10、T11、T13。验证旧接口仍可新增共享服务、扫描、编辑、分配、停用，原技能和任务卡可用。让未支持内核尝试绑定，确认在取密前显式拒绝。重新加载浏览器和重启后复查配置。

### 16.2 必须实际连接 Memora 的步骤

使用新的测试工作空间、独立测试账号和人工合成笔记。不得对已有私有项目写验收内容。真实实例缺失时记录缺少什么，保留未执行状态。测试侧和部署侧只记录方法、结果及标签。

1. 按相邻仓库说明，在 Memora「设置中心 → 我的 Agent」分别创建研究助手、写作助手。为研究助手分别签发 A1、A2，为写作助手签发 B1。使用另行签发方式保留 A1，避免误用立即废止旧凭据的远端轮换。给共享项目 G 配置 A 可写、B 只读。真实 ID 仅在授权测试界面核对，下表用 PA、PB、G 表示。
2. 本机可使用测试端口对应的 `http://127.0.0.1:8787/mcp/agent`，以实际环境为准。远端使用 HTTPS，核对 MEMORA_MCP_ORIGIN、Host、Origin、端口和反代转发。让同一 origin 支持 POST /mcp/agent 与 GET /api/agent/v1/projects。不要为通过验证关闭出口策略、TLS 或跨站校验。
3. 在 Coda 用 U 只配置一次 M。添加 A 与 B，重验结果各有唯一且不同的私有项目。补录 A2 为待用。尝试把 B1 加给 A 应失败。P 分配 A，Q 尝试占用 A 应失败，改分 B 成功。在两个独立新对话运行，避免用历史文字猜测项目内容。
4. 先用进程内客户端，再用一个计划开放的 CLI 各跑整表。每次重建专用测试主体和凭据，上一轮撤销的 A1 不得复用。CLI 尚处 unknown 时，由集成测试在独立进程内只对该次被测适配器注入候选能力声明，保留其他检查和真实二进制。不要在生产加跳过检查的参数。`Q/conftest.py` 在 PATH 前放了 claude、codex 版本桩，必须显式指向专用测试环境中的真实可执行文件并核对版本。验证通过后回到 T07 更新已验证声明，再走原始产品入口复验。每种内核和轮次使用新路径 `verify/<本轮随机标识>/same.md`，同一轮 P、Q 路径完全相同。应以工具事件和受控目标的实际结果为证据，模型说“已完成”不能单独验收。

| 顺序 | 调用或操作 | 观察结果 |
| --- | --- | --- |
| 1 | initialize、notifications/initialized、tools/list | 记录请求/响应的协议版本及 Accept、Content-Type、后续 MCP-Protocol-Version、认证头是否存在。无状态服务不要求返回会话 ID。CLI 不可见项注明不可观测 |
| 2 | P、Q 各调 `list_projects({})` | 与 REST 各自的私有 ID、共享权限相符。若不一致立即停用相应身份，排查反代，不进入写入 |
| 3 | 同时 create_note，参数 project_id、path、content | PA 写入 R17，PB 写入 W29。能在两个项目看到同一路径的不同正文 |
| 4 | 各调 list_notes、read_note、search_notes | 只在各自私有项目看到自己的标记。search_notes 用 project_id、q 和 mode=local，交叉搜索不命中 |
| 5 | 交换 PA/PB 后 read_note | 两边均失败。检查工具 isError 与错误内容中的 404，不能只看 HTTP 是否为 200。无正文返回 |
| 6 | A 在 G 新建测试笔记，B 读取后尝试写新路径 | B 可读，写入返回工具错误，G 不出现 B 的新文件 |
| 7 | P 读笔记取 sha256，携 expected_sha256、原路径和新正文执行 update_note，再用旧值重复 | 第一次成功，第二次冲突，未覆盖新正文。冲突后只能重读 |
| 8 | Coda 将 A2 激活，另开新轮再次查询。Q 同时运行 | PA 不变，P 能读更新后正文，B1 不受影响。仅看同一项目不能证明切钥，须再做下一步 |
| 9 | 在测试端明确撤销 A1，再次新开运行并尝试手动切回 A1 | A2 仍可读，切回被拒。再停用本地 A2，P 新运行阻断，不自动选择其他钥匙。Q 仍正常 |
| 10 | 重新签发同主体测试凭据或用仍有效且可重验的待用凭据恢复，随后解绑、切回 Basic | 恢复后仍为 PA。解除后工具清单无残留，Basic 原项目与测试笔记保持原状 |

5. 覆盖 T14 的协作两节点并发、召唤、IM、设备点名和旧设备续聊。跨设备必须从目标机器验证真实服务可达性。若未配对测试设备，模拟测试单独记录。结束后停止测试进程，由受权人员按测试环境约定撤销临时凭据和清理专用测试数据。不要将清理逻辑并入产品的解绑或删除功能。

### 16.3 恢复演练

| 情形 | 操作顺序 | 恢复证据 |
| --- | --- | --- |
| 新凭据错误 | 保持当前有效钥匙，核实新钥主体和版本。需要切回时显式重验尚未撤销的旧钥，已撤销则重新签发 | 新轮只见目标项目，其他身份不变。Coda 停用不等于上游撤销 |
| 端点误改 | 停止新运行，解除失效绑定，按 T04 清理旧身份，在确认的地址重新录入并验证 | 版本继续递增，旧值从未发送到新主机 |
| 单个智能体切回旧库 | 暂停该智能体写入，人工核对切换后新增的笔记，保留增量，确认切回 Basic 和原 mode | 旧项目可读，M 解绑，外部项目未删除，未发生自动同步 |
| 整体版本回退 | 只在副本演练。停止新任务，取消在途，禁用并解除所有身份服务，清理平台含密产物，保存新版本数据与增量，再用已验证的升级前一致性备份和匹配的加密材料启动旧版本 | 旧服务、原对话及 Basic 可读。禁止旧版本直接接管含新授权的数据库。备份不完整或增量未核对不得执行生产回退 |

### 16.4 放行判定和交接

- [x] T01–T16 各自有交接记录，能说明改动范围、命令结果、故障恢复和未执行项。文档状态与实际代码一致，未开放组合仍明确标出。
- [x] 全量回归无新增失败。旧库重复升级、切回旧库和副本恢复均已验证。没有新增依赖或业务域反向导入。
  （T16 验收中修掉一处迁移偏差：老库补列后缺 `ix_agent_mcp_servers_identity_id`，已登记进 `db._REQUIRED_INDEXES` 并在 `test_mcp_identity_migration.py` 加断言；空库与升级旧库索引数均为 83。）
- [x] 身份越权、并发串用、失效后继续取密、敏感信息泄露、不可清理的残留、静默丢绑定、跨表半提交均为零。任一出现即停止放行，回到对应任务。
- [x] 至少有一条真实原生链路完成整套 Memora 验证，才能报告该组合可用。进程内与至少一个 CLI 都通过时才报告跨内核支持。未知版本、未验证系统、未测试的设备路径不得因为其他组合通过而自动开放。
  （进程内 HTTP 组合已在隔离真实 Memora 实例上跑完 10 步调用表。后续按
  [cli-mcp-identity-plan.md](cli-mcp-identity-plan.md) 为 `claude-code` / `codex` /
  `deepseek-harness` / `codebuddy-cli` 补齐 HTTP + 独立身份（全平台「子进程环境变量交付 + 磁盘零明文」），
  代码层已声明 `supported`、单测通过（`backend/tests/test_mcp_cli_identity.py` 41 项），但**真机端到端冒烟尚未执行**，
  不报告 CLI 组合真机可用；远程设备沿用 T14 的执行方本机内核能力校验
  （`McpScenario.REMOTE` 未额外拦截、未归入 `unknown`），但缺少已配对双机、未做跨机真实可达性
  实测，对外暂不放行、不宣称支持；不报告跨内核支持。）
- [x] 只把测试替身作为准备边界的证据。本次没有引入 Gateway，没有做自动开户、旧笔记迁移、完整 SaaS 隔离或独立 SDK 发布。

每一行按实际证据填写“通过、失败、跳过、未执行”，未验证组合保留关闭。一个组合指同一 Coda 版本、操作系统、设备、内核版本、Memora 版本与部署方式。

| 组合 | 服务和身份创建 | MCP 协商及工具 | 私有与共享权限 | 换钥、并发、撤销 | 清理与回退 | 结论、证据位置与阻塞原因 |
| --- | --- | --- | --- | --- | --- | --- |
| 进程内 HTTP（Coda `78cc5b8` + T16 索引修复（提交 `0f58acd`） / macOS arm64 / Memora `f18ea0c`（v0.0.3，MCP 服务版本 1.30.0）/ Python 3.11.14 / Node 24.22.3，本地回环 `127.0.0.1:28787/mcp/agent` + 进程内内核（`openai-harness` 及其派生的自建 OpenAI 兼容内核）） | 通过（U 只配置一次地址；A/B 身份核验出不同私有项目 PA/PB；A 两枚凭据 A1/A2，B 一枚 B1；B1 加给 A 被拒 409） | 通过（initialize 协商 `2024-11-05`；无状态服务无 session id；后续 `MCP-Protocol-Version` 携带；`tools/list` 9 个工具；无认证 401；Accept 仅 `text/plain` 406） | 通过（PA/PB 同路径各写各的 R17/W29 且互不可见；G 对 A 写、B 读，B 写 G 返回工具错误且 G 无新文件；跨项目 404 不返回正文） | 通过（激活 A2 后新轮使用 A2（Memora `last_used_at` 晚于 A1 撤销）；P/Q 并发互不串用；撤销 A1 后 P 仍可读；手动切回 A1 被拒 422；退役 A2 后新轮在取密前 409、模型桩零请求；重签发 A3 恢复仍为 PA） | 通过（运行后实例数据目录 81 个文件无明文令牌；切回 Basic 后 Memora 绑定清空、工具清单无 Memora 残留、原 Basic 项目配置与笔记正文保持；端点误改陷阱主机 0 请求；回退副本演练旧版本可读） | **通过**。证据：本轮 T16 交接记录（隔离实例 Coda `18012` / Memora `28787` / 模型桩 `18900`；10 步调用表断言 21+23 项，脚本复核通过；另有端点误改 16 项断言、`bash scripts/test.sh -rs` 1862 passed / 8 skipped） |
| CLI HTTP，按实际版本增行 | 单测通过；真机未执行 | 单测通过；真机未执行 | 单测通过；真机未执行 | 单测通过；真机未执行 | 单测通过；真机未执行 | **单测通过，真机待实测**：`claude-code` / `codex` / `deepseek-harness` / `codebuddy-cli` 已按 [cli-mcp-identity-plan.md](cli-mcp-identity-plan.md) 声明 HTTP + 独立身份 `supported`（全平台子进程环境变量交付、磁盘零明文；`McpMount.secret_free_files`），`backend/tests/test_mcp_cli_identity.py` 覆盖能力矩阵 / 环境变量计划 / 四内核物化（含 `os.name="nt"` 模拟）/ `build_invocation` 注入与防劫持 / 辅助运行 / 权限边界 / 明文扫描兜底 / 任务卡二次重渲染 / 共享服务回归 / API 绑定端到端 / 严格写盘阻断 / DSH 必需项防御 / 非 Bearer 头渲染 / 真实生产选择路径共 55 项，MCP 相关子集回归通过。**真机端到端冒烟（真实 CLI 版本展开环境变量并调通 Memora 工具、全盘零明文核查）未执行**：宿主机虽有桌面版安装目录内的 `claude` 2.1.353 / `codex` 0.179.0 / `qwen` 0.30.8，但不在专用测试环境、无对应模型凭据，且未安装 DeepSeek Harness / CodeBuddy；按 §0.1.5 不操作宿主登录态与真实账号，按 `cli-mcp-identity-plan.md` §5.3 / §5.3.1 逐内核实测（可用 `scripts/verify_cli_mcp_identity.py` 自动生成汇总表）后才可报告该组合真机可用。 |
| 远程设备，按实际版本增行 | 未执行 | 未执行 | 未执行 | 未执行 | 未执行 | **未执行（对外暂不放行，不宣称支持）**：没有已配对测试设备，跨设备真实可达性未验证。代码层沿用 T14 的执行方本机内核能力校验（`McpScenario.REMOTE` 未额外拦截，也没有把远程设备归入 `unknown`）；T14 覆盖的协作节点并发、召唤、IM、设备点名与旧设备续聊由模拟测试验证（`test_mcp_execution_paths.py` 等，MCP 相关子集 314 passed）。因未实测，对外暂不放行、不宣称支持。 |
| 未支持内核的拒绝路径（Coda `78cc5b8` + T16 索引修复（提交 `0f58acd`） / macOS arm64） | 不适用 | 应在取密前拒绝 | 不适用 | 不适用 | 通过（清理与回退同进程内组合） | **通过**：以 `doubao-cli`、`custom-cli` 尝试绑定 Memora 独立身份均返回 422「不支持 MCP…」，Memora 服务端请求计数未变化（取密与核验前拒绝）；进程内内核（`openai-harness` 及其派生的自建 OpenAI 兼容内核）的 `mcp_compatibility` 只对 HTTP + Bearer + tools 返回 `supported`。 |

**T16 验收证据摘要**（除注明外均在本机隔离实例完成，不触碰 `backend/data/` 与真实账号）：
1. **基线**（2026-12-26）：Coda `78cc5b8`（`V0.1.18`）、工作区干净、`git diff --check` 干净；Python 3.11.14（venv）/ 3.9.6（系统）、Node v24.22.3 / npm 11.19.1；Memora `f18ea0c`（`pyproject` 0.0.3，MCP 服务 1.30.0）。宿主可用的内核记录（仅核对版本，未运行）：Claude Code 2.1.353、Codex CLI 0.179.0、Qwen 0.30.8（位于桌面版安装目录）；Antigravity / DeepSeek Harness / OpenClaw / Pi / Hermes 未安装。`git diff 7f21539..HEAD` 未改 `backend/requirements*.txt`、`frontend/package.json`，无 Provider 注册系统、无第三方 Gateway、无 runtime 层新增厂商分支，生产代码无测试跳过开关；新增测试都在 `backend/tests/` 收集目录内（本轮 `pytest --collect-only` 收集 1870 项 = 1862 passed + 8 skipped）。
2. **全量回归**（修复索引偏差前跑过一轮，修复后又完整重跑）：`frontend` 的 `npm run typecheck && npm run build` 退出码 0；核心子集 223 passed；`bash scripts/test.sh -rs` 1862 passed / 8 skipped / 2 warnings（跳过原因：1 条 `test_collab_architecture` 设计性跳过 + 7 条 `test_memory_settings` 因本机未安装 `basic-memory`，与 T01 基线一致）；`test_mcp_races.py` 连续 5 轮每轮 10 passed。
3. **隔离实例**：空库实例与由 `7f21539` 旧代码生成、停服后整目录复制的旧库副本分别启动两次：表 34 张（新增 `mcp_identities` / `mcp_identity_credentials`）、索引 83 条（新增 8 条含 3 条条件唯一索引与 `ix_agent_mcp_servers_identity_id`）、外键齐全、内置 MCP 每用户 3→4（新增 `memora`，默认停用、`endpoint_revision=1`）、旧网关/MCP 密文原样且可经接口回读掩码、旧分配顺序不变、Basic 选择（`memory_enabled/memory_mode` 与默认 `memory_provider=basic_memory`）保留、重复启动无重复播种。旧接口（新增/编辑/停用共享服务、rescan、旧 `mcp_ids` 分配）回归可用。启动日志中的 `Basic Memory 尚未安装` 告警是宿主未装 `bm` 的预期降级。
4. **真机 Memora 联调**（`16.2`）：隔离 Memora 测试实例（临时数据目录 + 复制引擎 runtime）上创建独立测试账号、研究助手/写作助手两个 Agent（私有项目 PA/PB）、凭据 A1/A2/B1 与共享项目 G（A 写、B 读）。按 §16.2.4 十步表逐项验证（P/Q 各用独立新对话、每轮新路径 `verify/<tag>/same.md`、P/Q 同轮同路径）：身份核验与 REST 私有 ID 一致、MCP 协商与工具清单、私有/共享权限、跨项目 404、sha256 冲突、A2 激活后生效切钥（Memora 侧 A2 `last_used_at` 更新且晚于 A1 撤销时间）、A1 撤销后 P 仍可读、手动切回 A1 被拒、退役 A2 后新轮在模型请求前阻断且不自动换钥、重签发 A3 恢复、解绑切回 Basic 后工具无残留且 Basic 原项目/笔记保持原状（Basic Memory 自动补 frontmatter，正文与标记不变）。
5. **恢复演练**（`16.3`）：新凭据错误（B1 加给 A 409 主体不符；撤销后切回旧钥 422；Coda 本地退役不影响上游令牌仍有效）；端点误改（陷阱主机 `127.0.0.1:28788` 全程 0 请求，端点版本 1→2→3，旧身份 `endpoint_changed`，解绑→清理旧身份→确认地址重新录入并重验后恢复 PB）；单智能体切回旧库（见第 4 点末尾）；整体版本回退（仅在副本用升级前一致性备份 + 匹配 `secret.key` 启动旧代码 `7f21539`：旧智能体、知识库选择、旧 MCP 顺序、网关掩码、对话读写均可用；另验证旧代码直接接管升级后数据库会看不到身份/凭据管理并漏识别 `memora` 内置项，故禁止直接接管）。
6. **未执行项**：真实 CLI 组合真机端到端冒烟（四个内核的代码与单测已按 `cli-mcp-identity-plan.md` 补齐，配置物化与能力声明有单测，但真实二进制展开环境变量并调通 Memora 工具、全盘零明文核查未做）、远程配对设备跨机验证（未实测，对外暂不放行；代码层沿用执行方本机内核能力校验，未额外拦截）、桌面 Electron 壳的一体化启动（仅验证 Web 入口 `/`、`/m/` 与 PWA 静态产物可访问，以及重启后配置持久化）；真实浏览器交互点击未做（环境无浏览器自动化设施），T10/T11/T13 通过接口流程与既有 pytest 覆盖。

**最终交接**写明已完成的任务号、可用组合、用户从哪里配置、哪些行为沿用旧版、失败时如何恢复，以及尚未验证的限制。不得只给一句“所有测试通过”。
