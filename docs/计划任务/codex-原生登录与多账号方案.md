# Codex 原生登录与多账号槽位方案

> 状态：**方案评审稿，尚未落地**。
> 适用对象：要接上 Codex 登录与多账号槽位的后端 / 前端工程师。
> 调研版本：**Codex CLI `0.178.0`**（npm 包 `@openai/codex`，2026-12）。
> 事实基线：Coda 当前工作区。**代码是唯一事实来源**；本文与代码冲突时以代码为准。
>
> 相关文档：`AGENTS.md`（铁律、§4.7 前端、§4.10 登录/多账号、§9 影响面矩阵）、
> `docs/架构/ai-coding-standard.md`（§2 分层、§4.1 事件协议、§6 扩展骨架、§8 前端规范）、
> `docs/架构/architecture.md`（`provision.*` 事件与账号型内核说明）、
> `docs/cli/codex.md`（Codex 适配器现状）、
> `docs/计划任务/统一凭据池与轮询层方案.md`（凭据处理口径）。

---

## 0. 一句话结论

**可以，不需要二维码。** 让 Codex 走官方自带的 `codex login --device-auth`：命令行会打印一个授权链接
（`https://auth.openai.com/codex/device`）和一个 15 分钟有效的一次性配对码；平台把这两样东西以
**方案 B（可点击授权链接 + 配对码卡片）** 交给界面，浏览器完成授权后命令自行退出并写入 Codex 的
`auth.json`。

落地分四块，都在既有分层内完成，**不改 API 形状、不改数据库、不加依赖、不加配置项**：

1. **通用登录协议**：在 `backend/app/runtime/provisioning.py` 增加两条登录输出约定行
   `AUTH_LINK=<url>` 与 `DEVICE_CODE=<code>`，分别翻成 `provision.link` / `provision.code` 事件；
   沿用 `QR_IMAGE=` / `INPUT_PROMPT=` 的消费方式——只认登录动作、消费后不落日志、断线可重放、
   收尾后不再重放。
2. **Codex 登录助手**：新增 `backend/app/agents/builtin/codex_login.py`。拉起
   `codex login --device-auth`，剥掉 ANSI 控制序列，提取授权链接与配对码，用协议行交给平台，
   **绝不把含链接 / 配对码的原始输出转发到日志**。
3. **Codex 多账号槽位**：新增 `backend/app/agents/builtin/codex_accounts.py`。存在 Codex 自己的
   `codex_home()` 目录下，`auth.json` 每次登录成功后快照成一个 0600 槽位文件；`codex.py` 实现
   `auth_status()`、`activate_account()`、`remove_account()`，界面复用已有的账号列表与切换 / 删除接口。
4. **前端方案 B 卡片**：桌面端 `KernelDetailPage.tsx` 与移动端 `MobileRuntimesPage.tsx` 消费新事件，
   共用一个新共享组件 `LoginDeviceCode.tsx`：中文引导 + 「打开授权页面」按钮（新窗口打开链接）+
   等宽大字配对码 + 复制按钮。原文案与桌面 / 移动账号列表不动，二维码登录路径原样保留。

---

## 1. 现状与事实基线（代码证据）

### 1.1 Codex 原生登录能力（本机实测）

- `codex login --device-auth` 输出（原文含 ANSI 颜色码，形如 `\x1b[90m`、`\x1b[94m`、`\x1b[0m`）：

  ```text
  Welcome to Codex [v0.178.0]
  OpenAI's command-line coding agent
  Follow these steps to sign in with ChatGPT using device code authorization:
  1. Open this link in your browser and sign in to your account
     https://auth.openai.com/codex/device
  2. Enter this one-time code (expires in 15 minutes)
     A1B2-C3D4E
  Continue only if you started this login in Codex. If a website or another person gave you this code, cancel.
  ```

- 配对码形如 `A1B2-C3D4E`（4 位字母数字 + `-` + 5 位字母数字），**15 分钟有效**；进程保持轮询直到
  浏览器确认授权，成功后写入 `~/.codex/auth.json` 并以退出码 0 结束。
- 不带 `--device-auth` 的 `codex login` 会起本机回环登录服务并打印 OAuth 链接；Coda 可能部署在远程机器上，
  回环地址在用户浏览器不可达，所以平台统一使用 `--device-auth`。
- `codex login status`：未登录输出 `Not logged in`，已登录输出 `Logged in using ChatGPT`；
  `codex logout` 清凭据；`--api-key` 旧旗标不支持。
- `~/.codex/auth.json` 结构：`auth_mode`、`OPENAI_API_KEY`（可能为 null）、`tokens`
  （`id_token`、`access_token`、`refresh_token`、`oauth_provenance`、`login_owner_id`、`account_id`）、
  `last_refresh`。文件里是**长期凭据**，不得进日志 / 数据库 / SSE / 响应体。
- 不要在临时目录下跑 Codex，否则会出现 WARNING；平台只为隔离运行准备隔离家，登录动作本身应落在
  真实的 `codex_home()`（`CODEX_HOME` 优先，否则 `~/.codex`）。

### 1.2 平台登录链路现状

- `RuntimeProvisioner(..., login_argv=...)`：声明登录命令是**适配器知识**；`definition.provisioning()`
  把命令暴露给界面，界面登录按钮的出现不再按 `type_id` 写死。
- `runtime/provisioning.py`：
  - `_QR_LINE = re.compile(r"^QR_IMAGE\s*=\s*(.+)$")`（line 52）、`_INPUT_PROMPT_LINE`（line 58）；
  - `_run_command(..., qr=False, login_input=None)` 中只有 `qr=(action=="login")` 时解析二维码行；
    命中协议行后 `continue`，**不产出普通 output 行**；`INPUT_PROMPT=` 命中后翻成 `provision.input`；
  - `stream_provision` 在登录结束时重测 `definition.auth_status()`（最多 2 次、每次等 1 秒），把
    `auth.to_dict()` 配上 `{"supported": True}` 随 `provision.finished` 回给界面；登录进程退出码 0 但
    `logged_in is False` 时判失败；
  - `ProvisionJob` 把日志行、二维码、输入提示放进同一个内存 `lines` 队列，`subscribe()` 先重放已有项、
    再推实时项；`snapshot()` 只出元信息，不出这些短期凭据；`_execute_provision` 把
    `provision.qr` / `provision.input` 分派到 job；`stream_job` 重连时按类型重放；
  - 总超时由 `get_settings().provision_timeout_seconds` 控制（默认 **900 秒**，与配对码 15 分钟一致）；
  - `_provision_env()` 注入 PATH / 代理环境，继承 `os.environ`。
- `api/runtimes.py` 已有、且都已经 `require_admin` 的接口：
  - `POST /api/runtimes/{type_id}/login`（流式 SSE）、`POST .../login/input`（写回 stdin）；
  - `GET /api/runtimes/{type_id}/auth`（账号清单只回管理员，`_auth_payload(include_accounts=...)`）；
  - `POST .../accounts/{account_id}/activate`、`DELETE .../accounts/{account_id}`；
  - `GET /provision/jobs`、`GET .../provision/stream`、`DELETE .../provision`。
- `agents/base.py`：
  - `AuthStatus(required, logged_in, detail, account, accounts)`；`RuntimeAccount(id, label, detail, active)`；
  - `supports_auth()`、`supports_accounts()`（由是否覆盖 `activate_account` 判定）；
  - `activate_account()` / `remove_account()` 是适配器钩子。
- 现有登录助手模板：
  - `builtin/qwen_login.py`、`builtin/antigravity_login.py`：独立脚本，只依赖标准库（可选 segno），
    打印 `QR_IMAGE=` / `INPUT_PROMPT=` 协议行；`antigravity_login.py` 有成熟的 ANSI 剥离正则；
  - `builtin/codebuddy_login.py`：登录成功后按**文件路径**加载同目录 `codebuddy_accounts.py` 快照槽位；
  - `builtin/codebuddy_accounts.py`：多账号槽位参考实现（0600 原子写、索引容错、`snapshot_live` /
    `list_saved` / `activate` / `remove`，失败显式抛 `KeyError` / `RuntimeError`）。

### 1.3 Codex 适配器现状与缺口

`backend/app/agents/builtin/codex.py` 已经有：

- `_CARRY_FILES = ("config.toml", "auth.json")`；`codex_home()`（`CODEX_HOME` 优先，否则 `~/.codex`）；
- `RuntimeProvisioner(manager="npm", package="@openai/codex", install/update/uninstall/latest/prepare_argv...)`，
  **没有 `login_argv`**；
- **没有 `auth_status()`**，也没有 `activate_account()` / `remove_account()`；
- `skill_mount(ctx)` 的 `carry` 会带上真实 `codex_home()` 里存在的 `config.toml` 与 `auth.json`；
  `runtime/skills.py` 对 carry 不走快速路径、**每轮复制**，所以切换 `auth.json` 后下一轮 / 下一段对话生效。

缺口就是三件事：声明登录命令、提供登录状态与账号列表、实现槽位切换 / 删除。

### 1.4 规范约束摘要

- **铁律 1**：Codex 专属逻辑只能在 `codex.py` / `codex_login.py` / `codex_accounts.py`；
  `runtime/provisioning.py`、`api/runtimes.py`、前端都不得出现 `if type_id == "codex"`。
- **铁律 2**：适配器是叶子，禁止 import `app.api` / `runtime` / `db` / `models` / `settings` /
  `security` 等；登录助手没有包上下文，只依赖标准库与同目录模块。
- **铁律 3**：适配器无状态、不碰 DB；槽位是适配器自己目录里的文件。
- **铁律 4**：不加 `ConfigField`、不改配置表单。
- **铁律 5**：`provision.*` 是框架自有旁路信封（与 `collab.*` 同理），不是规范化智能体事件，不走
  `events.py` / `service.consume_run` 的四处同步；但新增类型仍须补前端 `ProvisionEvent` 与
  `docs/架构/architecture.md` 的事件表，并过 `test_docs_consistency.py`。
- **铁律 6**：长期凭据（token）只经文件留在本机，禁入库 / 日志 / SSE / 响应；登录链接、配对码、二维码是
  **短期凭据**，同样不落日志不落库，只在管理员可见的登录 SSE / 重连接口里短暂存在。
- **铁律 7**：界面文案、注释、docstring 一律中文（专有名词保留）。
- **铁律 8**：完成后 `bash scripts/test.sh` 全绿；前端 `npm run build` 并重启服务。
- **铁律 10**：取消 / 超时必须把子进程杀干净，不留下孤儿轮询进程。
- **铁律 11**：错误显式暴露（协议行非法、登录失败、槽位读写失败都给中文告警 / 报错），禁止静默吞。
- **铁律 12**：不新增依赖。
- **AGENTS §4.10**：有可编程入口的账号型内核写登录助手脚本，协议行交给平台；多账号槽位由适配器存档、
  在 `auth_status()` 的 `accounts` 列出、覆盖 `activate_account()` / `remove_account()`；切换只影响之后启动的
  对话，正在跑的不换号。
- **前端规范 §8 / AGENTS §4.7**：两端页面互不引用；新增共享组件必须登记 §8 白名单（并同步 AGENTS §4.7
  的指向与守卫）；共享组件样式两端样式表各写一份、共享段逐字一致；改移动端样式 / 外壳必须把
  `frontend/public/m/sw.js` 缓存名版本 +1。

---

## 2. 方案总览（方案 B + 多账号）

```text
浏览器 / 界面（桌面、移动共用 LoginDeviceCode）
        │  POST /api/runtimes/codex/login（管理员，SSE）
        ▼
runtime/provisioning.py  ── 拉起 login_argv ─▶  codex_login.py
                                                   │ subprocess
                                                   ▼
                                        codex login --device-auth
                                                   │ 打印链接 + 配对码，轮询授权
                                                   ▼
                         codex_login.py 剥 ANSI，输出协议行（各一次）：
                           AUTH_LINK=https://auth.openai.com/codex/device
                           DEVICE_CODE=A1B2-C3D4E
        │                                              │ 授权成功后退出码 0
        │ ◀── provision.link / provision.code ◀─────────┤
        │                                              ▼
        │                                  codex_accounts.snapshot_live()
        │                                  写 ~/.codex/platform-accounts/
        │                                              │
        ▼                                              ▼
provision.finished（重测 auth_status，带 accounts） ◀─ auth.json 已落盘
        │
        ▼
界面刷新登录态与账号槽位；后续对话的 skill_mount carry 复制当前 auth.json
```

关键选择：

- **不用二维码**：协议行直接传链接与文本配对码，前端不生成 / 不显示二维码；既有的二维码路径不动。
- **授权码不回写 stdin**：配对码是填在浏览器授权页面里的，不需要 `POST .../login/input`；`INPUT_PROMPT=`
  协议与接口原样保留给 antigravity 这类双向登录。
- **账号槽位由 Codex 适配器自己管**：平台框架继续只提供切换 / 删除接口和渲染 `accounts`，不认知 Codex
  的文件格式。
- **登录态失败不掩盖**：`provision.finished` 的 `ok` 仍按现有规则要求退出码 0 且重测 `auth_status()`
  为已登录；只写盘不算成功。

---

## 3. 通用登录协议扩展（`runtime/provisioning.py`）

### 3.1 新增两条协议行

| 协议行 | 命中条件 | 事件 | 载荷 | 消费后是否进日志 |
| --- | --- | --- | --- | --- |
| `AUTH_LINK=<url>` | 仅 `action=="login"` | `provision.link` | `runtime_id`、`url` | 否（`continue`） |
| `DEVICE_CODE=<code>` | 仅 `action=="login"` | `provision.code` | `runtime_id`、`code` | 否（`continue`） |

- 正则与现有两条并列：`_LINK_LINE = re.compile(r"^AUTH_LINK\s*=\s*(.+)$")`、
  `_DEVICE_CODE_LINE = re.compile(r"^DEVICE_CODE\s*=\s*(.+)$")`。
- 与 `_QR_LINE` 共用同一个「是否登录动作」开关（`_run_command` 的 `qr=(action=="login")`，实施时可把该参数
  改名 / 注释为「启用登录协议行」，行为不变）；安装 / 更新日志里出现同形文本时按普通输出处理，不翻事件。
- 事件统一由现有 `_event("link", ...)` / `_event("code", ...)` 构造，字段与 `provision.qr` 一致
  （`type` 为 `provision.link` / `provision.code`，带 `runtime_id`）。
- 协议行命中后 `continue`，**不产出 `provision.output`**；因此前端日志区不会出现链接和配对码。

### 3.2 校验与脱敏（在框架侧再做一次，不信任子进程输出）

- 链接：
  - 去首尾空白；长度 1..4096 字节；不得含控制字符 / 换行；
  - 必须是绝对 URL；协议只接受 `https:`，以及仅指向本机回环的 `http:`（`127.0.0.1`、`localhost`、
    `::1`，为本地开发与回环登录留口）；拒绝 `javascript:`、`data:`、`file:` 等其它协议。
- 配对码：
  - 去首尾空白；长度 1..64；只接受可见 ASCII 字母数字与连字符（建议正则 `^[0-9A-Za-z][0-9A-Za-z-]{0,63}$`），
    不得含空白 / 控制字符 / 换行，防止把日志行或伪造内容灌进界面。
- 合法则产出事件并放进 job 队列；**非法则不产出事件、不回显原值**，只向任务加一条中文告警
  （`level="warn"`，走 `provision.output`），例如「登录命令输出了不合规的授权链接，已忽略」。
  不回显原值是为了不把可能是凭据的内容顺手写进日志（铁律 6），同时显式报告问题（铁律 11）。
- 同一条链接 / 配对码重复输出时允许覆盖（界面取最新值）；助手脚本自身只打印一次。

### 3.3 `ProvisionJob` 与事件分派

- 新增两个数据类（与 `_ProvisionQr` / `_ProvisionInput` 同风格）：
  - `_ProvisionLink(url: str)`，注释说明是短期凭据、不落日志不落库；
  - `_ProvisionCode(code: str)`，同上。
- `ProvisionJob.lines` 联合类型加入这两类；新增 `add_link(url)`、`add_code(code)`，逻辑与 `add_qr` 相同：
  追加到 `lines` 并推给所有在线订阅者。
- `_execute_provision` 增加分派：
  - `provision.link` → `job.add_link(str(event["url"]))`；
  - `provision.code` → `job.add_code(str(event["code"]))`。
- `stream_job` 重连重放增加映射：
  - `_ProvisionLink` → `_event("link", runtime_id=job.runtime_id, url=item.url)`；
  - `_ProvisionCode` → `_event("code", runtime_id=job.runtime_id, code=item.code)`。
- `snapshot()` **不输出**这些项（现状已只出元信息，保持）。

### 3.4 短期凭据生命周期、超时与取消

- **运行中重连**：管理员刷新页面后 `GET .../provision/stream` 会先重放 `provision.link` / `provision.code`，
  界面能接着显示卡片，不必重新发起登录（与 `provision.qr` 同策略）。
- **收尾清掉**：在 `ProvisionJob` 收尾方法（代码实际拼写 `finish`）里，任务结束时从 `lines` 中移除
  `_ProvisionLink` / `_ProvisionCode`（已连接客户端已拿到的事件由前端在 `provision.finished` 时隐藏 / 清空）。
  `subscribe()` 在 `_done` 已置位时先遍历当前 `lines` 再结束，因此收尾后的重连只会拿到日志和
  `provision.finished`，**不再重发链接与配对码**。`_ProvisionQr` 的既有重放行为本次不改，避免影响
  已上线的二维码登录；实现时若希望统一处理可另开条目并同步既有测试。
- **总超时**：沿用 `provision_timeout_seconds = 900`。超时由 `_run_command` 的 deadline 终止进程并产出
  `provision.finished(ok=False)`；登录助手自身另有 840 秒保护（见 §4.3），早于平台超时，能给出中文错因。
- **取消 / 断开**：客户端断线只是取消 SSE 订阅，后台任务按现有设计继续跑；真正的任务取消 / 超时仍走
  `_run_command` 的 `finally` 终止进程组。登录助手拉起的 `codex` 子进程**不得脱离进程组**
  （不新开会话组），助手自身 `finally` 也会在异常 / 超时 / 被杀前 `terminate` 子进程（铁律 10）。
- **不落盘的位置**：`lines` 仅在内存；协议行在 `_run_command` 消费后 `continue`，不会进入日志行；
  `provision.link` / `provision.code` 事件只出现在登录 SSE 和仅管理员可访问的任务重连里。

### 3.5 规范对照

| 条款 | 落实 |
| --- | --- |
| 铁律 1 | 框架只认通用协议行与通用事件，不认 Codex，不按 `type_id` 分支 |
| 铁律 5 | 旁路信封，不扩 `events.py`；更新前端 `ProvisionEvent` 与 `architecture.md` 事件表 |
| 铁律 6 | 短期凭据不落日志不落库；重连 / 列表接口已有 `require_admin`；收尾清除 |
| 铁律 10 | 沿用进程组终止，助手 finally 杀子进程 |
| 铁律 11 | 非法链接 / 配对码显式告警且不回显原值；超时显式失败 |
| 铁律 12 | 只用标准库 `re` / `urlparse` 等 |

---

## 4. Codex 登录助手（`backend/app/agents/builtin/codex_login.py`）

### 4.1 职责与边界

- 独立脚本，供 `login_argv` 以 `[sys.executable or "python3", str(_LOGIN_HELPER)]` 方式拉起；
  无包上下文，**只 import 标准库**，以及像 `codebuddy_login.py` 那样按文件路径加载同目录的
  `codex_accounts.py`（`Path(__file__).with_name("codex_accounts.py")` + `importlib.util.spec_from_file_location`，
  带模块级缓存；导入时不得有副作用，测试守卫同 `test_codebuddy_login.py`）。
- 不写 DB、不读平台配置、不改 `CODEX_HOME`；继承平台注入的环境（PATH、代理等）和真实家目录。
  不去临时目录跑 Codex（避免其 WARNING 与登录态落到隔离家）。
- 只负责：起进程 → 解析链接 / 配对码 → 打印协议行和中文进度 → 等授权成功 → 快照槽位 → 退出并给退出码。
- 不实现 `INPUT_PROMPT=`：Codex 的配对码由用户在浏览器里填，不需要写回子进程 stdin。

### 4.2 流程

1. 解析家目录：与 `codex.py` 的 `codex_home()` 一致，`CODEX_HOME` 优先，否则 `~/.codex`；得出
   `auth.json` 与 `platform-accounts/` 路径。
2. `subprocess.Popen(["codex", "login", "--device-auth"], stdOUT=PIPE, stdERR=STDOUT)`（二进制读、不脱离
   进程组；执行目录保持稳定目录，不切到 temp）。
3. 用与 `antigravity_login.py` 同风格的 ANSI 正则（`\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]`）
   剥掉颜色码，按 UTF-8 `errors="replace"` 解码。
4. 从输出中提取：
   - 授权链接：优先上下文里的 `https://auth.openai.com/codex/device`，通用做法是匹配 `https?://[^\s]+`
     并去掉尾随标点；只接受 `https:`（或本机回环 `http:`）；
   - 配对码：匹配 `\b[0-9A-Z]{4}-[0-9A-Z]{5}\b`（忽略大小写，原样输出），要求在前文出现
     `code` 语境附近，避免误抓版本号等；提取后立即用与框架一致的规则自校验。
5. 各提取到一次时打印（`flush`）：
   - `AUTH_LINK=<url>`
   - `DEVICE_CODE=<code>`
   - 中文进度提示（如「请打开授权页面并输入配对码完成登录（15 分钟内有效）。」），
     提示本身不含链接 / 配对码。
6. **其余输出转发前做脱敏**：凡包含已提取的链接 / 配对码（或符合链接 / 配对码形态）的行，跳过或把命中片段
   替换成「<授权链接>」/「<配对码>」，绝不原样打印——因为框架只消费协议行，其他 stdout 会进任务日志。
   清理后的非敏感进度行照常转发（给用户看轮询进展），错误行也转发。
7. 等待子进程退出（轮询读线程 / 非阻塞读，避免管道缓冲卡死；参 `antigravity_login.py` 的 Popen 读法）。
8. 退出码 0 时：
   - 检查 `auth.json` 存在且可读；缺失则打印中文错误并以 1 退出（退出码 0 不等于登录成功，需显式报错）；
   - 调用 `codex_accounts.snapshot_live()` 把当前登录态存成槽位；
   - 快照失败（权限 / 磁盘等）**不把登录谎报成失败**：打印中文告警「登录成功，但账号槽位保存失败：…」，
     退出码仍为 0（界面登录态会由 `auth_status()` 读 `auth.json` 判为已登录，只是账号列表里暂时没有这条槽位）；
   - 正常退出 0。
9. 非 0 退出码：打印中文可读错误（剥离 ANSI、不带凭据），以 1 退出。
10. 模块结尾 `if __name__ == "__main__": sys.exit(main())`；导出 `strip_ansi`、`extract_link`、
    `extract_devise_code`、`main(max_seconds=840.0)` 等纯函数便于单测。

### 4.3 超时、异常与退出

- 助手自设 deadline **840 秒**（小于平台 900 秒，留 60 秒收尾 / 重测 `auth_status()` 的余量）：
  到点先 `terminate` 子进程（必要时 `kill`），打印中文「登录超时（15 分钟），已结束登录进程」，退出 1。
- 任何异常 / 中断都走 `finally`：若子进程还活着则终止，避免留下继续轮询的 `codex` 进程（铁律 10）。
- 若平台先到 900 秒杀进程组，助手与其 `codex` 子进程会同组被结束；助手不捕获并吞掉 `SystemExit` /
  `KeyInt` 后继续跑。
- `CODEX_EXECUTABLE` 之类不新加配置；`codex` 由平台注入的 PATH 找（与适配器 `executable="codex"` 一致）。

### 4.4 规范对照

| 条款 | 落实 |
| --- | --- |
| 铁律 1 / 2 | Codex 专属脚本只 import 标准库与同目录槽位模块；不 import 平台模块 |
| 铁律 6 | 协议行只走 stdout 管道；日志行先脱敏再转发；不写 token |
| 铁律 7 | 所有提示、告警、错误中文 |
| 铁律 10 | finally 终止子进程，不脱离进程组 |
| 铁律 11 | 退出码非 0、缺 `auth.json`、超时、快照失败都显式给出中文告警 / 错误 |

---

## 5. Codex 多账号槽位（`backend/app/agents/builtin/codex_accounts.py`）

### 5.1 存储位置与文件

- 目录：`codex_home() / "platform-accounts"`（真实 Codex 家目录之下；`CODEX_HOME` 覆盖时跟着走，
  与 `auth.json` 同源；绝不放临时目录）。目录创建为 0700。
- `index.json`（0600，原子写）只存元数据，不存任何 token：

  ```json
  {
    "version": 1,
    "live": {"uid": "...", "saved_at": 0, "sha256": "..."},
    "accounts": [
      {
        "id": "<16 位小写十六进>",
        "uid": "<稳定账号标识>",
        "label": "Codex 账号 …",
        "detail": "ChatGPT 登录",
        "saved_at": 0,
        "file": "<id>.json",
        "sha256": "<槽位文件内容摘要>"
      }
    ]
  }
  ```

  （示例里 `0` 只是占位；实现写 Unix 秒数。）
- 槽位文件：`<id>.json`（0600），内容是登录成功时 `auth.json` 的**原样字节**。
  这是长期凭据本体，只留在用户家目录；不进索引、不进日志、不进数据库、不暴露给非管理员。
- 原子写：临时文件放同目录，写完设置 0600，再 `os.replace(temp, target)`；
  索引同样处理。`load_index()` 文件缺失 / 解析失败 / 结构异常时返回空索引，不让展示被坏文件挡住；
  写入时以正常索引重写。

### 5.2 槽位标识与元数据

- 从 `auth.json` 读 `tokens`：
  - 稳定 uid 优先取 `tokens.account_id`，否则 `tokens.login_owner_id`；两者都没有时退化为
    `sha256(auth.json 原字节)[:16]`（此时轮换 token 后可能产生新槽位，但 Codex 现行版本两者都有，属兜底）。
  - 槽位 id = `sha256(uid.encode("utf-8"))[:16]`。同一账号重复登录命中同一个 id，**覆盖同一槽位**，不累加重复项。
  - `label` = `f"Codex 账号 {uid[:8]}"`（中文前缀 + 账号短标识；不放入 token）。
  - `detail`：能读到 `auth_mode`（如 `chatgpt`）时写「登录方式：…」，否则 `None`；不含 token。
  - `saved_at` = 当前 Unix 秒；`sha256` = 槽位 / live 文件原字节的 sha256 十六进。
- 索引 `live` 记当前实时登录态的 uid / sha256 / 保存时间，用于列表判断 `active`。

### 5.3 公开函数契约

与 `codebuddy_accounts.py` 同风格，返回普通 dict / 抛既有异常类型（助手脚本加载时没有平台包上下文，
本模块**不 import** `agents.base`；由 `codex.py` 映射成 `RuntimeAccount`）：

- `read_live_auth() -> bytes | None`：读 `codex_home()/auth.json`，缺失或空返回 `None`；不校验歧义内容，
  只不做静默异常（读权限错误可以显式让调用方知道，或在状态里标不可读）。
- `snapshot_live() -> dict | None`：
  - live `auth.json` 缺失 / 空 / 非对象或 `tokens` 非对象时返回 `None`（不写槽位）；
  - 否则算 id / uid / label / detail，原子写槽位文件，更新 index 的 `accounts`（按 id 覆盖）与 `live`，返回条目；
  - 写失败向上抛 `RuntimeError`（由助手转成告警）或由调用方捕获；不静默丢。
- `list_saved() -> list[dict]`：
  - 读索引；逐项跳过槽位文件缺失 / 空 / 不可读的条目（展示不因坏槽位崩）；
  - `active` 判定：live 可解析且 uid 与条目 uid 相等 → `True`；否则退化为槽位内容 sha256 与 live sha256 相等；
  - 排序：`active` 优先，其余按 `saved_at` 倒序；
  - 每项返回 `id`、`label`、`detail`、`active`、`saved_at`。
- `active_account() -> str | None`：首个 `active` 槽位的 label 或 None。
- `activate(account_id: str) -> None`：
  - 先校验 id 形态（只允许 16 位小写十六进，防路径穿越）；
  - 索引里找不到、槽位缺失 / 空 / 非 JSON 对象 → 抛 `KeyError`（中文可读信息）；
  - `codex_home()` 目录不可创建或 `auth.json` 写不了 → 抛 `RuntimeError`（中文操作建议，如检查目录权限）；
  - 原子把槽位字节写回 `codex_home()/auth.json`（0600）；若有旧临时文件清理；不写日志。
- `remove(account_id: str) -> None`：
  - id 形态非法 / 索引里找不到 → 抛 `KeyError`；
  - 删槽位文件：`FileNotFound` 幂等忽略（索引仍清掉该项）；其它 IO / 权限失败 → 抛 `RuntimeError`；
  - 更新索引移除该项；**不动 live `auth.json`**（API 文档字符串「删除一个已保存的账号槽位；当前正在用的登录态不受影响」）；
  - 当前槽位被删时 live 仍可登录，只是列表里不再有 active 槽位，界面显示已登录、无当前槽位。

`KeyError` / `RuntimeError` 使用平台既有异常类型（与 `codebuddy_accounts.py` 相同来源，按落地的 import
路径走；若本轮助手路径不可 import 平台异常，则沿用 `codebuddy_accounts.py` 的既有做法，确保
`api/runtimes.py` 的 `except KeyError` / `except RuntimeError` 能捕获）。

### 5.4 切换语义与生效时机

- 切换 = 把选中的槽位字节原子覆盖到真实的 `codex_home()/auth.json`。不改任何正在运行的进程环境。
- Codex 的 `skill_mount(ctx)` 已经把 `auth.json` 列入 `_CARRY_FILES`，`runtime/skills.py` 的 carry
  **每轮复制**到对话隔离家（`CODEX_HOME=ctx.home_dir`）：所以**已经启动、正在跑的那一轮不换号**；
  **下一轮 / 新对话**会复制新的 `auth.json`，用新账号。与 AGENTS §4.10「切换只影响之后启动的对话，
  正在跑的不换号」一致。
- 登录成功写回真实 `auth.json` 同理：当前所有之后启动的对话使用新登录态；进行中的那一轮不变。
- 不需要改 `skill_mount`，不需要动隔离家机制。

### 5.5 规范对照

| 条款 | 落实 |
| --- | --- |
| 铁律 1 / 2 | 只用 Codex 家目录，不碰 API / 运行层；独立模块只依赖标准库与异常 |
| 铁律 3 | 无状态适配器、不碰 DB；槽位是文件资产 |
| 铁律 6 | 槽位 0600、目录 0700、索引不含 token；不落日志；只回管理员标签 |
| 铁律 7 | 错误与 label / detail 中文 |
| 铁律 11 | 缺槽位 / 坏槽位 KeyError；写 / 删失败 RuntimeError；不静默吞 |

---

## 6. Codex 适配器增量（`backend/app/agents/builtin/codex.py`）

1. **常量与导入**：
   - `_LOGIN_HELPER = Path(__file__).resolve().with_name("codex_login.py")`（与 `codebuddy_cli.py` 同拼写风格）。
   - 从同目录槽位模块取 `list_saved`、`activate`、`remove` 等入口（导入方式对齐 `codebuddy_cli.py` 的
     相对导入 + 文件路径兜底；模块只允许标准库）。
2. **`provisioner` 增加登录命令**：
   ```python
   provisioner = RuntimeProvisioner(
       ...,
       login_argv=[sys.executable or "python3", str(_LOGIN_HELPER)],
   )
   ```
   这样 `_describe()` 的 `provisioning.commands.login` 非空，界面自动出现「登录」按钮。
3. **`auth_status(self) -> AuthStatus`**（不联网、不跑 CLI、只读文件）：
   - 先取 `saved = list_saved()` → `accounts = [RuntimeAccount(id=..., label=..., detail=..., active=...)]`；
   - 读 `codex_home()/auth.json`：
     - 不存在：`required=True, logged_in=False`，`detail` 中文指引——
       「未检测到 Codex 登录凭据。可在详情里点「登录」：平台会显示授权链接和配对码，在浏览器打开链接并填入
       配对码即可完成登录（登录态保存在本机，之后对话共用；已保存的账号可在这里切换）。」
       并带 `accounts=saved`；
     - 存在但无法解析 / 不是对象 / `tokens` 不完整：`logged_in=False`，`detail` 显式说明
       「检测到 Codex 凭据文件但内容不完整或无法读取，请重新登录」（不猜成已登录，也不静默）；
     - 有效：`logged_in=True`，`detail` 中文「检测到本机 Codex 登录凭据（以运行结果为准）」，
       有多个槽位时追加「；已保存 N 个账号，可在详情里切换」，`account` 取 `active_account()`；
   - `accounts` 无论登录与否都带上，方便未登录时直接切已存槽位；
   - 不返回任何 token / `id_token` / `refresh_token`，只出元信息。
4. **`activate_account(self, account_id: str) -> None`**：转发槽位 `activate(account_id)`；异常原样让 API
   层转 404 / 409（`KeyError` → 404，`RuntimeError` → 409）。
5. **`remove_account(self, account_id: str) -> None`**：转发槽位 `remove(account_id)`。
   因为覆盖了 `activate_account`，基类 `supports_accounts()` 自动为 True。
6. **不改**：`skill_mount` 的 `_CARRY_FILES` 已是 `("config.toml", "auth.json")`；`config_fields` 不加项；
   `build_invocation` / `_config_overrides` 不改；`docs/cli/codex.md` 同步（见 §12）。
7. **规范对照**：铁律 1（Codex 逻辑在适配器 / 同目录助手）、铁律 2（只 import 白名单模块与同目录助手）、
   铁律 3（无状态）、铁律 4（无新配置）、铁律 6（auth_status 不吐 token）、铁律 7（中文）、
   铁律 11（完整文件不可读显式说明）。

---

## 7. API 层（`backend/app/api/runtimes.py`）

- **不加接口，不改路径 / 返回结构**：
  - `POST /{type_id}/login` 的 SSE 自动带出 `provision.link` / `provision.code`（`stream_provision` 背后仍是
    同一套 `_execute_provision` / `stream_job`）。
  - `GET /{type_id}/provision/stream` 重连自动重放新事件（管理员限制已有）。
  - `GET /{type_id}/auth` 与 `POST .../accounts/{id}/activate`、`DELETE .../accounts/{id}` 已按
    `_auth_payload(include_accounts=...)` 在响应登录态后返回新 `accounts`（前端现有调用即生效）。
  - `POST /{type_id}/login/input` 不用于 Codex（配对码在浏览器填），Codex 不打印 `INPUT_PROMPT=` 即可。
- 仅**docstring / 注释**小改（铁律 7 中文化保持）：
  - `login_runtime` 的说明从「二维码走 SSE 的 `provision.qr`」补为「登录成功凭据走 `provision.qr` /
    `provision.link` / `provision.code`」；
  - `stream_provision_job` 的说明补「登录链接与配对码是短期凭据，因此重连接口只对管理员开放」。
- **管理员边界保持现状**：`list_provision_jobs`、`stream_provision_job`、`login`、`login/input`、
  `activate`、`remove` 已全部 `require_admin`；普通成员调 `GET .../auth` 拿到的 `accounts` 永远是 `None`。
- **规范对照**：铁律 1（不出现 Codex 分支）、铁律 6（不返回 token；admin 收紧）、铁律 11（409 / 404 显式）。

---

## 8. 前端：方案 B 卡片与账号槽位（桌面端 + 移动端）

### 8.1 类型与状态

- `frontend/src/lib/types.ts` 的 `ProvisionEvent` 增加：
  ```ts
  url?: string | null
  code?: string | null
  ```
  （位置在现有 `data_url` / `prompt` / `auth` 等登录字段旁；`ProvisionJobInfo` 不需要新字段，`snapshot` 不带凭据。）
- `frontend/src/lib/provision.ts` 的 `ProvisionJob` 增加：
  ```ts
  link?: string | null
  code?: string | null
  ```
- `frontend/src/lib/api.ts` **不改**：已有 `loginRuntime`、`streamProvisionJob`、`activateRuntimeAccount`、
  `removeRuntimeAccount`、`getRuntimeAuth`。

### 8.2 桌面端 `frontend/src/pages/KernelDetailPage.tsx`

- 初始化 job 的地方（`start` 与 `attachJob`）加 `link: null, code: null`。
- **两处 `onEvent` 都要加**（`start` 与 `attachJob` 里现有重复分支按现状同时改）：
  - `event.type === 'provision.link'` → `setJob(prev => prev && {...prev, link: event.url ?? null})`；
  - `event.type === 'provision.code'` → `setJob(prev => prev && {...prev, code: event.code ?? null})`；
  - `provision.finished` 分支保持刷新 `auth`，并顺手把 `link` / `code` 清空（`status` 已非 `running` 时组件也不显示）。
- 渲染位置：现有 `job.qr` 卡片与 `job.inputPrompt` 输入框旁，**只在 `job.status === 'running'` 且存在
  `link` 或 `code`** 时渲染共享组件：
  ```tsx
  {job.status === 'running' && (job.link || job.code) && (
    <LoginDeviceCode link={job.link} code={job.code} />
  )}
  ```
  二维码分支、输入框分支原样保留（其他内核算继续走自己的登录形态）。
- 账号列表已有（`accounts.map` 渲染当前标记 / 切换 / 删除、`switchAccount(accountId, remove)` 调
  `activateRuntimeAccount` / `removeRuntimeAccount` 后 `setAuth`），本方案**不新增 / 不改写**；
  登录成功的 `provision.finished.auth` 与切换接口返回的 `_auth_payload` 已带 `accounts`。

### 8.3 移动端 `frontend/src/mobile/pages/MobileRuntimesPage.tsx`

- 移动端有自己的一份 `ProvisionJob` 本地类型（**不引用 `lib/provision.ts`**，这是既有约定），在本地类型加
  `link?: string | null`、`code?: string | null`。
- `start` / `attach` 两处 `onEvent` 同样加 `provision.link` / `provision.code` 分支，
  `provision.finished` 清空。
- 渲染同样引入共享组件（`../../components/LoginDeviceCode`），条件与桌面端一致；
  二维码与 `LoginInput` 分支原样保留。
- 账号列表渲染（现有 `accounts` / 切换 / 删除）不动；两端功能对齐由共享组件 + 同事件字段保证。

### 8.4 新共享组件 `frontend/src/components/LoginDeviceCode.tsx`

- props：`{ link?: string | null; code?: string | null }`。
- 只做展示与复制，不发请求（禁止组件裸 fetch，铁律 / §8）。
- 行为：
  1. 顶部中文引导（`banner info`）：「打开授权页面并输入配对码完成登录。配对码 15 分钟内有效；
     若页面提示应从自己发起的登录继续，请确认后操作。」
  2. 链接按钮：仅当 `link` 通过前端兜底校验（`https:`，或本机回环 `http:`；拒绝 `javascript:` 等）时渲染
     ```tsx
     <a className="btn sm primary" href={link} target="_blank" rel="noreferrer noopener">
       打开授权页面
     </a>
     ```
     不合法时不渲染可点击链接（后端已拦截一遍，这里是纵深防御）。
  3. 配对码块：等宽大字显示 `{code}`，旁边「复制」按钮调用 `copyText(code)`（`frontend/src/lib/clipboard.ts`），
     复制成功显示「已复制」，失败显示「复制失败」，不假装成功。
  4. 仅展示传入内容；不拼接、不改写链接或配对码。
- 样式沿用既有 `stack` / `row` / `banner info` / `mono` / `btn sm primary` / `btn sm ghost`，新增最小共享结构类
  （如 `.login-device`、`.login-device-code`）**在 `frontend/src/index.css` 与 `frontend/src/mobile/mobile.css`
  各写一份，共享段逐字一致**；在 `backend/tests/test_mobile_web.py` 加共享样式段守卫（参照现有
  `_shared_style_block(path, banner, cut)` 写法）。
- **共享白名单登记**：在 `docs/架构/ai-coding-standard.md` §8 的共享组件清单加入 `LoginDeviceCode`；
  在 `AGENTS.md` §4.7 的共享白名单指向处 / 守卫测试配合登记（以守卫测试为准）。
- **PWA 缓存版本**：本轮会改 `mobile.css` 及移动端构建产物，按 §4.7 必须把
  `frontend/public/m/sw.js` 的缓存名版本号 +1，确保已添加到主屏的独立应用能拿到新外壳；
  PWA 资产仍只在 `frontend/public/m/`。

### 8.5 规范对照

| 条款 | 落实 |
| --- | --- |
| 铁律 1 | 页面只按 `provision.link` / `provision.code` / `accounts` 通用数据渲染，不出现 `codex` 特判 |
| 铁律 5（前端侧） | 类型进 `types.ts`；`provision.*` 由详情页本地消费（不进 `agentStream` 的规范化事件归约） |
| 铁律 6 | 登录中仅管理员可见；任务结束隐藏 / 清空；不把链接 / 配对码写 localStorage / 日志 |
| 铁律 7 | 文案中文；专有名词保留 |
| 铁律 8 / §8 | 请求走 `api.ts`；类型集中；复用既有 class；两端共享组件白名单；共享样式段落逐字一致；过 tsc 与 build |
| 铁律 11 | 复制失败显示失败；链接不合规不渲染成可点击按钮 |
| AGENTS §4.7 | 两端功能对齐；移动端不引用桌面页面 / `index.css`；改外壳 bump `sw.js` 缓存名 |

---

## 9. 编码规范逐条对照总表

| 规范条款 | 方案落实点 | 涉及文件 |
| --- | --- | --- |
| 铁律 1 适配器专属 | 新事件是通用协议；Codex 解析 / 槽位 / auth 全在 Codex 文件；运行层 / API / 前端无按 `type_id` 分支 | `provisioning.py`、`codex*.py`、`runtimes.py`、两端页面 |
| 铁律 2 叶子依赖 | 登录 / 槽位助手只依赖标准库与同目录模块；`codex.py` 只 import 白名单与同目录模块 | `codex_login.py`、`codex_accounts.py`、`codex.py` |
| 铁律 3 无状态不碰 DB | 槽位放 Codex 家目录文件；未动 DB / 模型 | `codex_accounts.py` |
| 铁律 4 配置 | 不加 `ConfigField`，不改前端表单 | 无 |
| 铁律 5 事件同步 | `provision.*` 为旁路信封；补前端 `ProvisionEvent` 与 `architecture.md` 事件表并过文档一致性测试 | `types.ts`、`architecture.md` |
| 铁律 6 凭据 | 长期 token 只在 `auth.json` / 0600 槽位；不入库 / 日志 / SSE；短期链内 / 码只在管理员登录 SSE 内存队列，收尾清除；任务列表与重连已管理员收紧；索引不含 token | `provisioning.py`、`codex_accounts.py`、`codex_login.py`、`runtimes.py` |
| 铁律 7 中文 | 所有提示 / 错误 / 注释 / 文档中文（Codex、ChatGPT 等专有名词保留） | 全部新增 / 改动 |
| 铁律 8 验证 | `bash scripts/test.sh`；前端 `npm run build` 并重启 | §11 |
| 铁律 10 取消 / 超时 | 平台进程组终止 + 助手 finally 杀子进程；840 秒自超时早于平台 900 秒 | `codex_login.py`、`provisioning.py` 沿用 |
| 铁律 11 显式错误 | 非法协议行告警不回显；退出码 / 缺凭据文件 / 超时 / 快照失败 / 槽位写删失败均有中文报错；坏索引仅展示降级（文档化） | 全部新增点 |
| 铁律 12 依赖 | 仅标准库与现有前端库 | 无 `package.json` / 依赖改动 |
| AGENTS §4.10 | `login_argv` 声明；登录助手输出通用协议行；槽位 `accounts` + `activate_account()` / `remove_account()`；不把包管理写进 api/runtime | `codex.py`、`codex_login.py`、`codex_accounts.py` |
| AGENTS §4.7 / §8 | 两端页面各改本地事件分支、共用新共享组件并登记白名单；共享样式段落一致；PWA 缓存名 +1 | 前端清单、双端 CSS、`sw.js`、`test_mobile_web.py` |
| AGENTS §9 影响面矩阵 | 新加协议事件 / 重连 / 收尾清除回填到 `runtime/provisioning.py` 条目的说明；前端条目补 `LoginDeviceCode` / `provision.link`/`code` | `AGENTS.md` |
| §10 反模式 | 不按 `type_id` 写死界面；不在 API / runtime 写包管理；不把 token 写日志 / SSE；不造第二个移动页面；不静默吞错误 | 全部 |

---

## 10. 改动文件清单（预计）

**后端**

- 改：`backend/app/runtime/provisioning.py`（`_LINK_LINE`、`_DEVICE_CODE_LINE`、校验函数、`_ProvisionLink`、
  `_ProvisionCode`、`ProvisionJob.add_link/add_code`、`finish` 收尾清除、`_execute_provision` 分派、
  `stream_job` 重放）
- 改：`backend/app/agents/builtin/codex.py`（`_LOGIN_HELPER`、`login_argv`、`auth_status()`、
  `activate_account()`、`remove_account()`、槽位模块入口）
- 新：`backend/app/agents/builtin/codex_login.py`
- 新：`backend/app/agents/builtin/codex_accounts.py`
- 改（仅注释 / docstring）：`backend/app/api/runtimes.py`

**前端**

- 改：`frontend/src/lib/types.ts`
- 改：`frontend/src/lib/provision.ts`
- 新：`frontend/src/components/LoginDeviceCode.tsx`
- 改：`frontend/src/pages/KernelDetailPage.tsx`
- 改：`frontend/src/mobile/pages/MobileRuntimesPage.tsx`
- 改：`frontend/src/index.css`、`frontend/src/mobile/mobile.css`（共享段落）
- 改：`frontend/public/m/sw.js`（缓存名版本 +1）

**测试 / 文档**

- 新：`backend/tests/test_provisioning_login_links.py`
- 改：`backend/tests/test_adapters.py`（Codex 登录 / 账号声明与状态用例）
- 新：`backend/tests/test_codex_login.py`
- 新：`backend/tests/test_codex_accounts.py`
- 改：`backend/tests/test_mobile_web.py`（共享组件 / 共享样式段 / 两端分支守卫）
- 文档同步：`docs/架构/architecture.md`、`AGENTS.md`、`docs/架构/ai-coding-standard.md`、
  `docs/cli/codex.md`（并检查其余 CLI 文档中「平台只认 `QR_IMAGE=`」类表述）

---

## 11. 测试计划与验收

### 11.1 后端测试

1. `backend/tests/test_provisioning_login_links.py`（新）
   - 假 `login_argv` 进程打印 `AUTH_LINK=https://...` 与 `DEVICE_CODE=A1B2-C3D4E`：
     断言依次产出 `provision.link`（`url` 精确）/ `provision.code`（`code` 精确），
     `provision.output` 中**没有**链接 / 配对码原文；
   - 非法链接（`javascript:`、`file:`、超长、含换行）与非法配对码（空白 / 控制符 / 过长）：
     不产出对应事件，产出中文 `level="warn"`，告警文本不含原值；
   - 仅登录动作认协议行：同样文本在 `install` 动作作为普通输出出现；
   - 运行中重连（`stream_job` / `subscribe`）重放 link / code；收尾后重连不再重放，
     `provision.finished` 上的 `auth` 正常带出；
   - `snapshot()` / `GET provision/jobs` 的返回项不含 link / code / token；
   - 登录进程以非零退出 / 超时时 `provision.finished.ok is False`（沿用既有超时测试风格）。
2. `backend/tests/test_adapters.py`（追加）
   - `CodexAgent.provisioning.commands.login` 非空且 argv 指向 `codex_login.py`；
     `supports_auth() is True`；`supports_accounts() is True`；
   - 在临时 `CODEX_HOME` 下：无 `auth.json` → `auth_status().logged_in is False`、`accounts` 仍列出已存槽位；
     `auth.json` 不完整 → `logged_in is False` 且 `detail` 显式提示重新登录；
     有效 `auth.json` → `logged_in is True`、`account` 指向 active 槽位、`accounts` 元素是 `RuntimeAccount`；
   - `activate_account` 覆盖 live `auth.json` 后重读 `auth_status` active 改变；`remove_account` 只删槽位不改 live；
     `KeyError` / `RuntimeError` 向上传递。
3. `backend/tests/test_codex_login.py`（新）
   - 模块 import 无副作用（同 `test_codebuddy_login.py` 的 `test_module_import_has_no_side_effects`）；
   - `strip_ansi` 去除实测 `\x1b[90m` 等颜色码；`extract_link` / `extract_devise_code` 从 0.178.0 文本样本
     提取正确；敏感行转发被脱敏 / 跳过，协议行各一次；
   - 退出码 0 + `auth.json` 存在 → 调 `snapshot_live` 并退出 0；`auth.json` 缺失 → 中文错误退出 1；
     退出码非 0 → 中文错误退出 1；快照抛错 → 中文告警但退出 0；
   - 超过 `max_seconds`（单测传小值）→ 终止子进程并退出 1；
   - AST 检查模块只 import 标准库 / 同目录模块。
4. `backend/tests/test_codex_accounts.py`（新）
   - `snapshot_live` 创建 `platform-accounts/index.json` 与 `<id>.json`，权限 0600；同 uid 重复登录覆盖不累加；
   - `index.json` 文本不含 `id_token` / `access_token` / `refresh_token` / token 值；
   - `list_saved` active 优先、`saved_at` 倒序；live 与槽位 sha256 兜底判定；
   - `activate` 原子写回 `auth.json`（0600）并保字节一致；缺失 / 损坏槽位 KeyError；不可写目录 RuntimeError；
     路径穿越形 id 被拒绝；
   - `remove` 删槽位后索引不含该项、live 不动；文件缺失幂等；删不掉 RuntimeError；
   - 索引损坏时 `list_saved` 返回空列表而非抛错崩溃。
5. `backend/tests/test_architecture.py`：跑既有适配器 AST 白名单；新模块若引入白名单外 import 会直接失败。
6. `backend/tests/test_docs_consistency.py`：同步文档后跑，保证事件表 / 文档一致。
7. `backend/tests/test_mobile_web.py`（追加）：
   - 两端页面都引用 `LoginDeviceCode`；
   - `index.css` 与 `mobile.css` 的新共享样式段逐字一致（`_shared_style_block` 守卫）；
   - `mobile.css` 改动伴随 `public/m/sw.js` 缓存版本变化（按现有守卫 / 人工核对）。

### 11.2 前端与全量命令

```bash
bash scripts/test.sh          # 铁律 8：pytest + tsc
cd frontend && npm run build  # 构建；之后重启服务
```

（如仓库把构建 / 重启封装在脚本里，按现有脚本执行；不新增依赖。）

### 11.3 人工验收清单

1. 管理员打开 Codex 详情页点「登录」：出现中文引导 + 可点击「打开授权页面」+ 配对码；**不显示二维码**；
   日志区没有链接和配对码原文。
2. 浏览器打开链接填配对码授权：页面显示成功；平台先显示进程退出，随后登录态自动刷新为「已登录」，
   账号列表出现一条 active 槽位。
3. 再登录另一个 Codex 账号：槽位列表增至两条，可切换；切换接口返回新 `accounts`，active 标记移动。
4. 切换后新开对话 / 下一轮对话使用新账号；切换时正在执行的那一轮对话不换号。
5. 删除一个非当前槽位：列表减少、live 登录态不变；删除当前槽位：仍显示已登录但不标 active，
   不影响当前 `auth.json`；删除失败时界面显示中文原因。
6. 非管理员看不到 `provision/link/code`、任务列表、重连流与账号列表（接口 403 / `accounts=null`）。
7. 登录中断线重连：管理员重新打开页面能恢复登录任务并继续看到链接 / 配对码卡片；
   任务结束后的重连只看到日志与 finished，不再出现链接 / 配对码。
8. 超时 / 取消：验证 840 秒辅助超时与 900 秒平台超时路径都把 `codex login` 进程杀干净（无残留进程）；
   不出现孤立的轮询进程。
9. 日志 / 数据库 / 非管理员脚本里搜不到 `id_token`、`refresh_token`、`access_token` 原文或配对码持久化记录。
10. `bash scripts/test.sh` 全绿，`cd frontend && npm run build` 通过并已重启。

---

## 12. 文档同步清单

- `docs/架构/architecture.md`：
  - `provision.*` 事件表加 `provision.link`（`url`）/ `provision.code`（`code`），说明仅登录动作、
    仅在内存队列、管理员可见重连、收尾清除；
  - 账号型内核登录 / 多账号说明补 `AUTH_LINK=` / `DEVICE_CODE=` 协议行与 Codex 槽位示例；
  - Codex 段落更新为已支持原生登录、登录状态与多账号槽位。
- `AGENTS.md`：
  - §4.10 登录 / 多账号扩展手册补两条协议行（可不落日志、仅管理员、收尾清除）与 Codex 槽位样例；
  - §4.7 / 白名单指向同步新增 `LoginDeviceCode`；
  - §9 影响面矩阵：`runtime/provisioning.py` 条目补 `provision.link` / `provision.code`、重连与收尾清除；
    前端条目补共享组件与样式 / PWA 缓存要求（若已有条目则补字）。
- `docs/架构/ai-coding-standard.md`：
  - §8 共享组件白名单加 `LoginDeviceCode`；
  - 若事件协议描述处列出 `provision.*` 特例，补新事件名称。
- `docs/cli/codex.md`：
  - §1 能力 / §2 安装更新与登录：登录表格改为 `codex login --device-auth` 经 `codex_login.py` 输出链接 +
    配对码；说明 15 分钟有效、成功写 `auth.json`；
  - §7.2 技能物化：说明 `auth.json` 每轮 carry 复制、切换账号的生效时机；
  - §10 模型与鉴权：补多账号槽位与平台切换；
  - §12 已知限制第 8 条：删去「没有登录状态 / 多账号」，保留仍缺的 `system_defaults` / 模型发现；
  - §13 代码与测试：加 `codex_login.py`、`codex_accounts.py` 与对应测试；
  - 检查其他 CLI 文档（`antigravity-cli.md`、`codebuddy-cli.md`、`doubao-cli.md`、`qwen-code-cli.md` 等）里
    「平台只认 `QR_IMAGE=`」类表述，补成「`QR_IMAGE=` / `AUTH_LINK=` / `DEVICE_CODE=` / `INPUT_PROMPT=`」的
    通用约定（不改变其它内核自身行为）。
- 跑 `test_docs_consistency.py` 确认事件表与文档一致。

---

## 13. 风险与未决点

1. **Codex 输出格式随版本变化**：本方案按 `0.178.0` 的文本解析链接与 `4-5` 配对码。若新版换文案 / 换码形，
   解析不到时助手仍会转发脱敏后的进度行（用户能看到输出），但界面出不了按钮；需把新版本样例作为 fixture
   补进 `test_codex_login.py` 并更新正则。错误不会被吞：非零退出 / 缺凭据会显式中文报错。
2. **登录时长与平台 900 秒**：配对码 15 分钟有效，助手自设 840 秒早于平台；若未来调大平台超时，应同步调整
   助手 deadline，避免平台先杀、拿不到中文错因。
3. **槽位稳定性依赖 `tokens.account_id` / `login_owner_id`**：若未来某版本两字段都缺失，兜底按文件 sha256 生成
   id，同一账号重登可能新增槽位；届时需更新提取规则或迁移索引。
4. **Windows 权限位**：0600 / 0700 在 POSIX 上生效，Windows 上靠用户家目录 ACL；代码仍统一设置模式位，
   测试按仓库既有 `stat` 判定方式（与 `test_codebuddy_accounts.py` 同风格）。
5. **当前槽位被删除**：`auth.json` 保持登录态，列表不再有 active 项——界面应接受「已登录但无当前槽位」这个
   状态（`auth_status.account` 返回 None，详情仍可登录新号或重新登录存档）；若产品希望删除即登出，属于后续需求，
   不在本方案静默改语义。
6. **二维码的收尾重放**：本方案只清链接 / 配对码，二维码维持现状；若后续要统一按短期凭据收尾清除，
   另开条目改 `_ProvisionQr` 并同步既有登录测试。
7. **移动端 PWA 旧缓存**：改 `mobile.css` / 构建产物后必须 bump `public/m/sw.js` 缓存名；忘记会让主屏应用吃旧
   样式并看不到新卡片，已写入验收与测试守卫。

---

## 14. 非目标

- 不改 `codex login` 的默认回环 OAuth 流程，也不在界面上重建 OAuth 输入框。
- 不接 `codex login status` 子进程探测（`auth_status()` 只读文件，不联网、不跑 CLI）。
- 不把 Codex token 同步到平台凭据池（`统一凭据池与轮询层方案` 是另一主题）。
- 不重做账号管理 UI、不动现有账号列表接口字段、不改其他内核的二维码 / 输入框登录路径。
- 不新增依赖、不加配置项、不加数据库表。
- 不修 Codex 适配器其他既有问题（如 `config.toml` 等相关路径），只做本方案列出的增量。

---

## 15. 建议实施顺序

1. 先落 `runtime/provisioning.py` 协议扩展 + `test_provisioning_login_links.py`（通用能力先稳定）。
2. 再写 `codex_accounts.py` + `test_codex_accounts.py`（槽位可独立验证）。
3. 再写 `codex_login.py` + `test_codex_login.py`。
4. 再改 `codex.py` 并补 `test_adapters.py`。
5. 前端类型 / 事件分支 / `LoginDeviceCode` / 双端 CSS / 白名单 / `sw.js` 缓存版本 + `test_mobile_web.py`。
6. 同步 §12 全部文档，跑 `bash scripts/test.sh` 与 `npm run build`，按 §11.3 人工验收并重启。
