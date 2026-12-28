# 对外 MCP Server 局域网与外部访问统一方案

> **状态**：待开工（方案已审定，可直接按本手册分步实施）。
>
> **背景**：对外 MCP Server（`backend/app/mcp_server/`）已完成协议、鉴权、工具、资源、观测与前端面板（见 `docs/功能文档/external-mcp-server.md`），但在实际使用中存在**桌面端默认被锁死在 `127.0.0.1`** 与 **跨机配置片段写死回环地址** 的问题。本方案统一**桌面端（Electron）、Docker、直接运行（`scripts/serve.sh` / `dev.sh` / `uvicorn`）**三种形态下的外部访问行为。

---

## 1. 现状根因分析

### 1.1 桌面端（Electron）的三层封锁

1. **监听地址**：`desktop/src/main/backend.ts` 启动 uvicorn 时，未开启「允许局域网访问」（`lanAccess`）默认传 `--host 127.0.0.1`。
2. **局域网闸门默认拦截 `/api/mcp`**：
   - `backend/app/settings.py` 中 `desktop_lan_mcp_enabled` 默认值为 `False`；
   - `backend/app/lan_guard.py` 在 `desktop_lan=True` 时，对非回环来源仅当 `desktop_lan_mcp_enabled=True` 才放行 `/api/mcp`，否则返回 `403`；
   - 桌面壳（`desktop/src/main/backend.ts`）与前端（`LanAccessCard.tsx` / `ExternalMcpPanel.tsx`）未暴露该开关，导致用户即便开启了「允许局域网访问」，外部调用 `/api/mcp` 仍稳定返回 `403`。
3. **配置片段永远显示 `127.0.0.1`**：
   - `desktop/src/main/backend.ts` 给后端注入了 `CODA_PUBLIC_BASE_URL=http://127.0.0.1:<port>`；
   - `backend/app/mcp_server/api.py:_endpoint_url()` 优先取 `settings.public_base_url`，因此前端「设置 → 外部 MCP」展示的端点与生成的三份客户端配置永远是 `http://127.0.0.1:<port>/api/mcp`。

### 1.2 Docker / 直接运行形态的现状与痛点

- 监听层与闸门层：**天然对外开放**（`scripts/serve.sh`、`scripts/dev.sh`、`docker/docker-compose.yml`、`docker/entrypoint.sh` 均默认监听 `0.0.0.0`，且 `desktop_lan=False`、`LanGuardMiddleware` 不介入）。
- 现存痛点：
  1. 未配置 `CODA_PUBLIC_BASE_URL` 且管理员在本机通过 `http://127.0.0.1:8010` 打开设置页时，`_endpoint_url()` 会回退到 `request.base_url`，生成出的配置片段为 `127.0.0.1`，直接复制到其他机器会连不上；
  2. `backend/app/main.py` 的 `CORSMiddleware` 未设置 `expose_headers=["Mcp-Session-Id"]`，浏览器类 MCP 客户端（如 MCP Inspector）跨域访问时无法读取服务端返回的会话头；
  3. `backend/.env.example` 与 `docker/docker-compose.yml` 缺少对外 MCP 关键环境变量注释。

---

## 2. 目标与安全模型

### 2.1 目标行为

> **无论桌面端、Docker 还是直接运行：只要服务允许局域网 / 外部访问，外部客户端即可通过 `POST` / `DELETE` `http(s)://<主机>:<端口>/api/mcp` 携带 `Authorization: Bearer cmcp_...` 调用对外 MCP Server；且设置页可直接拿到可复制给外部机器使用的端点与客户端配置。**

### 2.2 安全红线（必须严格保持，不得松动）

1. **默认不暴露**：桌面端未开启「允许局域网访问」时，后端仍仅监听 `127.0.0.1`，外部完全不可达。
2. **强制独立令牌鉴权**：`/api/mcp` 必须校验 `Authorization: Bearer cmcp_...`（256 位随机熵）。桌面本机回环都不豁免，局域网来源更绝不豁免；未签发 `cmcp_` 令牌前，任何外部请求均 `401`；JWT、`pat_`、`dev_` 令牌一律 `401`。
3. **管理面永不对外**：`/api/mcp-tokens`（令牌列表 / 签发 / 编辑 / 吊销 / 删除）在 `desktop_lan=True` 时**绝对不放行**给非回环来源，始终返回 `403`。
4. **精确路径匹配**：`LanGuardMiddleware` 仅精确放行 `path.rstrip("/") == "/api/mcp"`，绝不放行 `/api/mcp-tokens` 或任意 `/api/mcp/*` 子路径；其余普通接口（`/api/auth/*`、`/api/conversations` 等）继续返回 `403`。
5. **保留运维关闭逃生阀**：保留环境变量 `CODA_DESKTOP_LAN_MCP_ENABLED=false`（设为 `false` 时，即便开启了「允许局域网访问」，局域网访问 `/api/mcp` 仍返回 `403`）与总开关 `CODA_MCP_SERVER_ENABLED=false`（返回 `404`）。

---

## 3. ⚠️ 硬性约束与高危避坑清单（执行前必读）

> 以下 6 条是本仓库的架构守卫与隐蔽依赖红线，**违反任意一条都会导致测试失败或线上链路断裂**：

1. **【高危】严禁修改 `desktop/src/main/backend.ts` 中的 `CODA_PUBLIC_BASE_URL`**：
   - `CODA_PUBLIC_BASE_URL` 同时被平台内置「系统管理 MCP」（`backend/app/builtin_mcp.py`、`backend/app/runtime/mcp.py`）用作本机子进程回连地址。
   - 若将其改为局域网 IP，本机系统管理 MCP 访问 `/api/agents` 等管理接口时会走非回环地址，被 `LanGuardMiddleware` 以 `403` 拦断。
   - 桌面端局域网地址必须由前端通过已有桥接 `window.codaDesktop.lan.get()`（即 `desktop/src/main/network.ts`）读取，**不得**通过改写 `CODA_PUBLIC_BASE_URL` 解决。
2. **【高危】严禁在 `backend/app/mcp_server/api.py` 中新增白名单外的 `import`（如 `socket`、`ipaddress`、`os`）**：
   - `backend/tests/test_mcp_server_architecture.py` 对 `mcp_server/api.py` 有严格 AST 导入检查：仅允许 `auth_deps`、`db`、`models`、`settings`、`mcp_server`，且标准库判断 `_is_app_ref()` 的白名单集合是固定列表（不含 `socket` / `os` / `ipaddress`）。不要在该文件新增任何模块导入。
3. **【高危】不要在 `desktop/src/main/backend.ts` 里硬编码 `CODA_DESKTOP_LAN_MCP_ENABLED: '1'`**：
   - 后端默认值改为 `True` 后，不显式传该变量即可自动生效，同时保留用户通过外部进程环境变量设置 `CODA_DESKTOP_LAN_MCP_ENABLED=false` 关闭的能力（`spawnBackend` 会展开 `...process.env`）。
4. **【测试兼容】`LanGuardMiddleware` 的 403 `detail` 文案必须保留「局域网」关键词**：
   - `backend/tests/test_lan_guard.py` 明确断言 `assert "局域网" in response.json()["detail"]`。
5. **【工程规范】遵守 `AGENTS.md` 硬约束**：
   - 不新增第三方依赖（`requirements*.txt`、`package.json`）；
   - 不修改事件协议 `EventType`（`test_docs_consistency.py` 与 `test_mcp_server_architecture.py` 会校验数量为 14）；
   - 所有界面文案、代码注释、docstring 一律使用中文；
   - 前端纯业务逻辑（端点规整、客户端配置拼装）提取到 `frontend/src/lib/`，不引入新 UI 框架，复用既有 CSS 类名（`banner info/warn/err`、`card`、`stack`、`row`、`field`、`input`、`select`、`btn sm/primary/ghost`、`mono-sm`、`dim small`）。
6. **【构建要求】改动前端后必须执行 `npx tsc --noEmit && npm run build`**，并且运行 `bash scripts/test.sh` 与 `cd desktop && npm run typecheck`。

---

## 4. 详细实施步骤

### Step 1：后端改动（4 个文件）

#### 1.1 `backend/app/settings.py`
- 将 `desktop_lan_mcp_enabled` 默认值改为 `True`：
  ```python
  #: 桌面端「允许局域网连接」时是否一并放行对外 MCP 端点 ``/api/mcp``；默认开启。
  #: 该端点自身强制校验 ``cmcp_`` 令牌（回环亦不豁免）；如需仅开放设备配对、关闭局域网 MCP，
  #: 可显式设为 false。管理接口 ``/api/mcp-tokens`` 永远不随局域网放行。
  desktop_lan_mcp_enabled: bool = True
  ```
- 同步更新 `desktop_lan` 字段注释：说明置 `1` 时对局域网放行设备域接口（`/api/devices/*`）与（未显式禁用时的）对外 MCP 端点（`/api/mcp`），其余接口一律 `403`。

#### 1.2 `backend/app/lan_guard.py`
- 更新顶部模块 docstring：在允许路径说明中补充 `/api/mcp`（受 `desktop_lan_mcp_enabled` 控制，默认随 `desktop_lan` 放行，自身强制 `cmcp_` 鉴权；`/api/mcp-tokens` 永远不放行）。
- 保持 `allows_lan_path(path)` 精确匹配逻辑不变：
  ```python
  def allows_lan_path(path: str) -> bool:
      """局域网来源能不能碰这个路径。"""
      if get_settings().desktop_lan_mcp_enabled and path.rstrip("/") == "/api/mcp":
          return True
      if path in ALLOWED_PATHS:
          return True
      return any(pattern.match(path) for pattern in ALLOWED_PATTERNS)
  ```
- 更新 `LanGuardMiddleware.__call__` 的 `403` 提示文案（保留「局域网」关键词）：
  ```python
  settings = get_settings()
  if scope.get("type") == "http" and settings.desktop_lan:
      client = scope.get("client")
      host = client[0] if client else None
      if not is_loopback(host) and not allows_lan_path(scope.get("path", "")):
          detail = (
              "本机只对局域网开放设备配对接口（/api/devices/*）与外部 MCP 端点（/api/mcp），"
              "其余接口不对外。"
              if settings.desktop_lan_mcp_enabled
              else "本机只对局域网开放设备配对接口（/api/devices/*），其余接口不对外。"
          )
          response = JSONResponse(status_code=403, content={"detail": detail})
          await response(scope, receive, send)
          return
  ```

#### 1.3 `backend/app/main.py`
- 在 `CORSMiddleware` 注册处增加 `expose_headers=["Mcp-Session-Id"]`：
  ```python
  app.add_middleware(
      CORSMiddleware,
      allow_origins=_settings.cors_origin_list,
      allow_credentials=True,
      allow_methods=["*"],
      allow_headers=["*"],
      expose_headers=["Mcp-Session-Id"],
  )
  ```
  说明：`CORSMiddleware` 位于 `LanGuardMiddleware` 外层，浏览器跨域 `OPTIONS` 预检会先由 `CORSMiddleware` 处理；暴露 `Mcp-Session-Id` 后，Web 版 MCP Inspector 等客户端跨机/跨域也能拿到会话头。

#### 1.4 `backend/app/mcp_server/api.py`
- **不新增任何 `import`**，保持 `_endpoint_url(request)` 与 `_client_config(endpoint, raw_token)` 原行为完全不变。
- 在 `GET /api/mcp-tokens`（`list_mcp_tokens`）响应中追加 4 个只读状态字段（向后兼容，只增不改）：
  ```python
  settings = get_settings()
  lan_mcp_accessible = bool(
      settings.mcp_server_enabled
      and (
          not settings.desktop_local
          or (settings.desktop_lan and settings.desktop_lan_mcp_enabled)
      )
  )
  return {
      "tokens": [_token_view(row) for row in rows],
      "endpoint_url": _endpoint_url(request),
      "available_scopes": [
          {
              "id": scope,
              "label": meta["label"],
              "description": meta["description"],
              "default": bool(meta["default"]),
          }
          for scope, meta in KNOWN_SCOPES.items()
      ],
      "server_enabled": bool(settings.mcp_server_enabled),
      "desktop_local": bool(settings.desktop_local),
      "desktop_lan_enabled": bool(settings.desktop_lan),
      "desktop_lan_mcp_enabled": bool(settings.desktop_lan_mcp_enabled),
      "lan_mcp_accessible": lan_mcp_accessible,
  }
  ```

---

### Step 2：桌面壳注释同步（2 个文件，零运行时破坏）

#### 2.1 `desktop/src/main/backend.ts`
- **不改任何环境变量注入逻辑**（尤其严禁修改 `CODA_PUBLIC_BASE_URL`）。
- 更新 `SpawnOptions.lanAccess` 与 `CODA_DESKTOP_LAN` 上方注释：说明开启 `lanAccess` 后，后端监听 `0.0.0.0`，`app/lan_guard.py` 放行设备域接口与对外 MCP 端点 `/api/mcp`（均需各自令牌鉴权；`/api/mcp-tokens` 与其余接口一律 `403`）。

#### 2.2 `desktop/src/main/paths.ts`
- 同步更新 `lanAccessEnabled()` 注释，与 `backend.ts` / `lan_guard.py` 保持一致。

---

### Step 3：前端改动（4 个文件）

#### 3.1 `frontend/src/lib/types.ts`
- 扩展 `McpTokenListResult`（新增字段均为可选布尔，保证向后兼容）：
  ```ts
  export interface McpTokenListResult {
    tokens: McpAccessTokenRow[]
    endpoint_url: string
    available_scopes: McpScopeMeta[]
    server_enabled: boolean
    desktop_local?: boolean
    desktop_lan_enabled?: boolean
    desktop_lan_mcp_enabled?: boolean
    lan_mcp_accessible?: boolean
  }
  ```

#### 3.2 新建 `frontend/src/lib/mcpClientConfig.ts`
编写纯函数工具（无 React 依赖，便于复用与维护），导出以下 4 个函数：

1. `normalizeMcpEndpoint(raw: string, fallback: string): string`
   - 去除首尾空白与末尾多余 `/`；
   - 为空时回退 `fallback`；
   - 若以 `/api/mcp` 结尾直接返回；
   - 若不包含 `/api/mcp`（例如用户只粘贴了 `http://192.168.1.10:8010` 或 `https://coda.example.com`），若路径为空或 `/` 则自动补全 `/api/mcp`；若已有其他自定义反代路径则原样保留，不做错误篡改。
2. `isLoopbackEndpoint(url: string): boolean`
   - 用 `new URL(url)` 解析 `hostname`（兼容大小写与方括号 `[::1]`），判断是否属于 `127.0.0.1`、`localhost`、`::1`、`[::1]`；解析失败时返回 `false`。
3. `extractProxyScriptPath(stdioProxyJson: string): string | null`
   - `JSON.parse(stdioProxyJson)`，安全读取 `parsed?.mcpServers?.coda?.args?.[0]`；为非空字符串则返回，否则返回 `null`。
4. `buildMcpClientConfig(endpoint: string, rawToken: string, proxyScriptPath?: string | null): { claude_code: string; mcp_json: string; stdio_proxy: string }`
   - 输出格式与后端 `backend/app/mcp_server/api.py:_client_config()` 保持完全一致：
     - `claude_code`：`` `claude mcp add --transport http coda ${endpoint} --header "Authorization: Bearer ${rawToken}"` ``
     - `mcp_json`：`JSON.stringify({ mcpServers: { coda: { url: endpoint, headers: { Authorization: `Bearer ${rawToken}` } } } }, null, 2)`
     - `stdio_proxy`：`JSON.stringify({ mcpServers: { coda: { command: 'python3', args: [proxyScriptPath || 'scripts/mcp/coda_mcp_proxy.py'], env: { CODA_MCP_URL: endpoint, CODA_MCP_TOKEN: rawToken } } } }, null, 2)`

#### 3.3 `frontend/src/components/LanAccessCard.tsx`
- 更新卡片说明文案：
  - 明确说明开启「允许局域网访问」后，本机在局域网里开放**设备配对与执行接口（`/api/devices/*`）及外部 MCP 端点（`/api/mcp`，需 `cmcp_` 令牌）**，登录 / 对话 / 凭据 / 令牌管理（`/api/mcp-tokens`）等其余接口一律不对外。
- 开启状态下的地址标题文案更新为：
  - `本机地址（填到远端的「配对新设备」，或拼接 /api/mcp 供局域网客户端调用外部 MCP）`

#### 3.4 `frontend/src/components/ExternalMcpPanel.tsx`
在现有组件基础上做以下增强（复用既有 CSS 样式与 `copyText`、`desktopLan`、`useNavigate`）：

1. **状态加载**：
   - 在 `reload()` 中，除现有并行请求外，如果 `desktopLan()` 存在，额外并行拉取 `desktopLan()?.get().catch(() => null)`；
   - 保存后端返回的 `desktopLocal`、`desktopLanEnabled`、`desktopLanMcpEnabled`、`lanMcpAccessible`；
   - 若 `lanInfo` 有效且 `lanInfo.enabled === true`，将 `lanInfo.addresses` 映射为局域网 MCP 端点列表：
     `lanEndpoints = lanInfo.addresses.map((addr) => `${addr.replace(/\/+$/, '')}/api/mcp`)`（去重）。
2. **顶部访问状态展示（覆盖 4 种场景）**：
   - **场景 A（桌面端且未开局域网访问：`desktopLocal && !desktopLanEnabled`）**：
     渲染一条 `banner warn`，提示：「当前桌面端仅允许本机（`127.0.0.1`）访问外部 MCP，局域网与外部设备无法连接。如需对外开放，请先开启「允许局域网访问」（重启生效）。」
     同时提供一个按钮「前往开启局域网访问」，点击执行 `navigate('/settings?tab=devices')`。
   - **场景 B（桌面端已开局域网访问，但 `desktopLanMcpEnabled === false`）**：
     渲染一条 `banner warn`，提示：「局域网访问已开启，但当前环境变量 `CODA_DESKTOP_LAN_MCP_ENABLED=false` 禁止了局域网访问 `/api/mcp`，外部设备会收到 403，仅本机可用。」
   - **场景 C（桌面端已开局域网访问且 `lanMcpAccessible === true`）**：
     在 `banner info` 中清晰展示：
     - 本机端点：`endpoint`（如 `http://127.0.0.1:8010/api/mcp`）
     - 局域网端点：列出 `lanEndpoints` 中的每一个地址并提供一键复制按钮（复用 `copy('lan:' + url, url)`）；若 `lanEndpoints.length === 0` 则提示「未检测到可用局域网网卡地址，请检查网络连接」。
     - 附注一句：首次对外开放时，请确保系统防火墙放行专用网络端口；管理接口 `/api/mcp-tokens` 仍仅限本机访问。
   - **场景 D（非桌面端：Docker / 网页 / 直接运行，`!desktopLocal`）**：
     - 正常在 `banner info` 展示 `endpoint`。
     - 若 `isLoopbackEndpoint(endpoint)` 为真，附一行说明：「当前页面通过本机地址访问；跨机器调用请将下方配置中的地址替换为服务器局域网 IP / 域名（或设置环境变量 `CODA_PUBLIC_BASE_URL`），并确认服务以 `--host 0.0.0.0` 启动。」
3. **新令牌配置卡片支持切换 / 编辑目标端点**：
   - 新增状态 `configEndpoint: string`：
     - 签发成功（`createMcpToken` 返回 `result`）时，初始化 `configEndpoint`：
       - 若 `lanMcpAccessible && lanEndpoints.length > 0`，默认选 `lanEndpoints[0]`（跨机直接可用）；
       - 否则默认选 `result.endpoint_url`。
   - 在配置卡片内、三个配置标签（Claude Code / Cursor / stdio）上方增加「目标端点地址」控件：
     - 候选地址（`endpointCandidates`）= 去重后的 `[...lanEndpoints, newToken.endpoint_url]`；
     - 若候选地址超过 1 个，提供快捷切换按钮（例如标出「局域网」与「本机」）+ 一个可编辑的 `<input className="input mono-sm" />`（允许用户手动输入域名/反代地址，例如 `https://coda.example.com/api/mcp`）；
     - 即使只有 1 个候选地址（例如 Docker / 直接运行），也提供可编辑输入框，方便用户把 `127.0.0.1` 改成服务器 IP 或域名后直接点「复制配置」。
   - 使用 `useMemo` 经 `normalizeMcpEndpoint` + `extractProxyScriptPath(newToken.client_config.stdio_proxy)` + `buildMcpClientConfig` 实时生成当前 `configText`。
   - 当 `configTab === 'stdio'` 且 `!isLoopbackEndpoint(effectiveConfigEndpoint)` 时，展示一行柔和提示（`<div className="dim small">`）：
     「纯 stdio 代理依赖本机 Python 脚本路径；跨机器调用推荐直接使用上方的 Claude Code CLI 或 Cursor / 通用 `mcp.json`（Streamable HTTP）。」

---

### Step 4：自动化测试补齐（3 个文件）

> 注意：`get_settings()` 是 `@lru_cache` 单例，测试中均使用 `monkeypatch.setattr(get_settings(), ...)`，确保用例结束后自动还原，不污染后续测试。

#### 4.1 `backend/tests/test_mcp_server_auth.py`
1. 更新 `test_lan_guard_blocks_mcp_by_default_and_management_always`（可重命名为 `test_lan_guard_allows_mcp_by_default_and_blocks_management_always`）：
   - 先验证默认行为：仅设置 `desktop_lan=True`（**不改动** `desktop_lan_mcp_enabled`，断言其默认就是 `True`）：
     - 局域网请求 `POST /api/mcp` 无令牌 → `401`（过了闸门，进入 MCP 鉴权，而不是 `403`）；
     - 局域网请求 `POST /api/mcp` 带合法 `cmcp_` 令牌 → `200`；
     - 局域网请求 `POST /api/mcp/`（带尾斜杠）带合法 `cmcp_` 令牌 → 不返回 `403`（`200` 或 `307`）；
     - 局域网请求 `GET /api/mcp-tokens` → `403`；
     - 局域网请求 `GET /api/auth/me` → `403`，且 `detail` 包含 `"局域网"`；
     - 局域网请求 `GET /api/health` → `200`。
   - 再验证显式关闭逃生阀：设置 `desktop_lan_mcp_enabled=False`：
     - 局域网请求 `POST /api/mcp` 带合法 `cmcp_` 令牌 → `403`。
   - 再验证总开关关闭：设置 `desktop_lan_mcp_enabled=True` 且 `mcp_server_enabled=False`：
     - 局域网请求 `POST /api/mcp` 带合法 `cmcp_` 令牌 → `404`。
2. 新增 `test_list_mcp_tokens_reports_lan_accessibility_flags`：
   - 分别覆盖 4 种组合：
     1. 非桌面模式（`desktop_local=False`）：`desktop_local is False`、`lan_mcp_accessible is True`；
     2. 桌面模式未开局域网（`desktop_local=True, desktop_lan=False`）：`lan_mcp_accessible is False`；
     3. 桌面模式开启局域网（`desktop_local=True, desktop_lan=True, desktop_lan_mcp_enabled=True`）：`lan_mcp_accessible is True`；
     4. 桌面模式开启局域网但禁用 LAN MCP（`desktop_local=True, desktop_lan=True, desktop_lan_mcp_enabled=False`）：`lan_mcp_accessible is False`。

#### 4.2 `backend/tests/test_lan_guard.py`
- 保持原有全部断言通过；
- 新增一条用例 `test_lan_guard_allows_mcp_endpoint_but_blocks_token_management`：在 `lan_enabled` 下，验证局域网请求 `POST /api/mcp` 不被闸门 `403` 拦截（鉴权关闭时为 `200`，鉴权开启无令牌时为 `401`），而 `GET /api/mcp-tokens` 返回 `403`。

#### 4.3 `backend/tests/test_mcp_server_protocol.py`
- 新增用例 `test_mcp_cors_exposes_session_header`：带 `Origin: http://192.168.1.50:3000` 发送 `initialize` 请求，断言响应头 `access-control-expose-headers` 包含 `Mcp-Session-Id`（大小写不敏感比对）。

---

### Step 5：文档与配置示例同步（4 个文件）

1. **`docs/功能文档/external-mcp-server.md`**：
   - 更新 §3.3 与 §8 配置表：`CODA_DESKTOP_LAN_MCP_ENABLED` / `desktop_lan_mcp_enabled` 默认值改为 `true`，说明开启桌面端「允许局域网访问」时默认一并放行 `/api/mcp`（强制 `cmcp_` 令牌鉴权，`/api/mcp-tokens` 永不放行），设为 `false` 可单独关闭；
   - 在 §3 新增「跨机器 / Docker / 直接运行接入说明」小节：注明 `--host 0.0.0.0`、`CODA_PUBLIC_BASE_URL`、反向代理关闭缓冲与透传 `Mcp-Session-Id`、系统防火墙放行专用网络。
2. **`docs/说明/desktop.md`**：
   - 更新 §1.0 局域网闸门说明，补充 `/api/mcp` 随局域网开关默认放行（强制 `cmcp_` 令牌鉴权；`/api/mcp-tokens` 与其余接口仍 `403`）。
3. **`backend/.env.example`**：
   - 更新 `CODA_PUBLIC_BASE_URL` 注释，补充「对外 MCP 端点展示与配置片段同样读取该地址」；
   - 新增「对外 MCP Server」环境变量注释块：`CODA_MCP_SERVER_ENABLED=true`、`CODA_DESKTOP_LAN_MCP_ENABLED=true`、`CODA_MCP_SERVER_MAX_HOP_DEPTH=2`。
4. **`docker/docker-compose.yml`**：
   - 在 `environment` 注释中补充可选变量说明：`# CODA_PUBLIC_BASE_URL: "https://coda.example.com"`、`# CODA_MCP_SERVER_ENABLED: "true"`。

---

## 5. 验收矩阵与验证命令

### 5.1 三种形态端到端验收矩阵

| 部署形态 | 条件 | 监听地址 | 外部 `POST /api/mcp`（无令牌） | 外部 `POST /api/mcp`（带 `cmcp_`） | 外部 `GET /api/mcp-tokens` | 前端「外部 MCP」面板 |
| --- | --- | --- | --- | --- | --- | --- |
| 桌面端 | 未开「允许局域网访问」（默认） | `127.0.0.1` | 不可达 | 不可达 | 不可达 | 提示仅本机可用 + 「前往开启局域网访问」按钮 |
| 桌面端 | 开启「允许局域网访问」 | `0.0.0.0` | `401` | `200` | `403` | 展示本机 + 全部局域网端点；新令牌配置默认填局域网地址且可切换/编辑 |
| 桌面端 | 开启局域网 + `CODA_DESKTOP_LAN_MCP_ENABLED=false` | `0.0.0.0` | `403` | `403` | `403` | 提示已被环境变量禁止局域网 MCP |
| Docker | 默认 `docker-compose.yml` | `0.0.0.0:8010` | `401` | `200` | 按用户鉴权 | 展示 `CODA_PUBLIC_BASE_URL` 或当前访问源；支持自定义地址重算配置 |
| 直接运行 | `scripts/serve.sh` / `uvicorn --host 0.0.0.0` | `0.0.0.0:8010` | `401` | `200` | 按用户鉴权 | 回环访问时提示替换为服务器 IP/域名，并支持在配置卡片内直接修改 |

### 5.2 必须执行的自动化验证命令

执行完成后按顺序跑完并逐项报告结果（明确区分通过 / 跳过 / 未执行）：

```bash
# 1. 前端类型检查与生产构建（先构建，确保 dist 最新且无并行写冲突）
cd frontend && npx tsc --noEmit && npm run build

# 2. 后端全量测试 + 架构守卫 + 文档一致性 + 前端类型检查
bash scripts/test.sh

# 3. 桌面壳类型检查（desktop 物理隔离，不进 scripts/test.sh）
cd desktop && npm run typecheck
```

### 5.3 实机跨机验证命令（桌面端开启「允许局域网访问」重启后，从另一台设备执行）

```bash
# 无令牌 → 必须 401（不是 403，不是连接拒绝）
curl -i -X POST http://<桌面机局域网IP>:8010/api/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"ping"}'

# 带 cmcp_ 令牌 → 必须 200 且返回 {"jsonrpc":"2.0","id":1,"result":{}}
curl -i -X POST http://<桌面机局域网IP>:8010/api/mcp \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer cmcp_<你的令牌>" \
  -d '{"jsonrpc":"2.0","id":1,"method":"ping"}'

# 管理接口 → 必须 403
curl -i http://<桌面机局域网IP>:8010/api/mcp-tokens
```
