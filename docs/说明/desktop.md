# 桌面版（Electron 壳）· 长期文档

> 目录 `desktop/` 是**物理隔离**的旁路模块：不 import 主项目代码、不进 `scripts/test.sh`、
> 构建 / 依赖 / CI 自成一体。`desktop/README.md` 保持自包含的入门说明；本文记录长期约定、
> CI/CD、壳更新通道、签名公证与内核安装通道的调研结论。

---

## 1. 运行形态

```
Electron 主进程（薄壳）
 ├─ 后端目录：打包态**直接只读运行**安装目录内的 resources/app-backend（bootstrap.ts）；
 │   不再拷贝到 userData/releases/<版本>/。历史遗留副本在启动 5s 后自动清理
 │   （先摘 current/.current.tmp 指针，再删版本目录）。回滚开关
 │   CODA_LEGACY_RELEASES_BOOTSTRAP=1 可恢复旧「物化 + current 指针」布局
 ├─ 选端口：8010 优先，被占退随机（ports.ts）
 ├─ Python 运行时：**依赖在构建期就装进内嵌解释器**（prepare-python-deps.mjs），
 │   运行时按 requirements 的 sha256 指纹直接选用 —— 首启不建 venv、不跑 pip、不联网；
 │   Windows 构建期会把纯 Python 标准库 / 依赖压进 python311.zip 与
 │   Lib/site-packages/_coda_deps.zip（_coda_deps.pth 引入），减少零散小文件 I/O；
 │   指纹对不上（开发模式 / 目录损坏）才回退：离线 wheelhouse → venv → 在线 pip
 │   （pythonRuntime.ts，方案 A + C）
 ├─ Node 运行时：内嵌 Node + npm，全局前缀钉在 userData（runtimeEnv.ts，M4）
 ├─ 构建期预编译后端字节码（afterPack 的 precompile-backend.cjs，checked-hash），
 │   打包态起后端时注入 PYTHONDONTWRITEBYTECODE=1，运行期不回写安装目录
 ├─ spawn 后端：uvicorn --host 127.0.0.1 --app-dir <运行目录>/backend
 │   （默认 resources/app-backend/backend；旧布局回滚时才走 releases/current/backend）
 ├─ 远程优先：上次连接的远程 Coda 在 2.5s 内探活通过 → 立即加载远端 UI，
 │   本机后端在后台异步启动（不阻塞远端界面）；无远程 / 不可达才走启动页等本机就绪
 ├─ 连接远程设备：地址 + 配对码 → 设备令牌加密落盘 → 主窗口直接 loadURL(远端)
 │   导航守卫只放行本机 origin 与当前远端 origin；令牌按 origin 由 preload 注入
 ├─ execv 看门狗：仅旧 releases 布局启用（默认只读直跑没有后端 execv 自更新）
 ├─ 壳自更新：electron-updater + 滚动 Release（updater.ts；托盘与「设置 → 关于」共用）
 ├─ 托盘常驻：关窗 = 隐藏，后端继续跑（IM / 协作 / 生成不中断）；托盘 / 标题栏「设备」入口可切换本机与远程
 ├─ 后台静默启动：开机自启（Windows Run 项 / macOS 登录项）带 `--hidden` 启动到托盘，
 │   不弹窗口；点托盘或再次启动实例时瞬间唤出已就绪主窗口；启动失败仍会弹错误提示
 └─ 「设置 → 桌面」：数据目录、开机自动启动（仅安装版支持）、局域网等相关开关在设置页管理
```

### 目录布局（userData，与 Docker 卷设计对齐）

| 目录 | 内容 | 删了会怎样 |
| --- | --- | --- |
| `data/` | `CODA_DATA_DIR`：SQLite、工作区、`secret.key`、内核隔离配置。可在「设置 → 桌面 → 数据目录」改到其他磁盘 | ⚠️ 数据全丢 |
| `desktop-settings.json` | 壳自己的本机设置（数据目录 / 局域网访问 / 备用更新源） | 回到默认数据目录，不丢对话 |
| `desktop-connections.json` | 远程连接配置（地址 / 名称 / 远端设备 id）；设备令牌用 `safeStorage` 加密，无密钥环时降级明文并保持 0600 | 需要重新配对远程设备，不影响本机数据 |
| `python/` | **仅兜底路径**：内嵌解释器副本 + venv（正常安装走内置运行时，这里可能不存在） | 下次启动自动重建（离线 wheelhouse 装着；实在没有才联网） |
| `node/global/` | npm 全局安装前缀（内核 CLI 装在这里）+ `node/cache/` | 内核需要重装，不影响对话数据 |
| `releases/` | 旧版物化布局（版本目录 + `current` 指针）；默认直跑只读 `resources/app-backend` 时不再创建，历史遗留会在启动后自动清理；仅回滚开关 `CODA_LEGACY_RELEASES_BOOTSTRAP=1` 时继续使用 | 历史回滚副本丢失，不影响运行 |

**诊断日志（userData 根目录，排障第一现场）**：

| 文件 | 内容 | 写入策略 |
| --- | --- | --- |
| `startup.log` | 启动埋点：各阶段时间戳与耗时（layout / bootstrap / runtime / spawn / health）、失败阶段 | 每次启动覆盖写；上一轮内容轮转进 `startup.last.log`（只保留最近一次） |
| `backend.log` | 后端 stdout / stderr 全量（uvicorn + FastAPI 启动日志、异常堆栈） | 追加写，每次启动带分隔头（时间 / 壳版本 / 端口 / python 路径）；5MB × 2 轮转（`.log.1`） |
| `install.log` | pip / venv 子进程完整输出 + 方案 A 未命中原因（`scheme A miss: reason=…` + expected/actual 指纹） | 依赖安装失败或 A 未命中时追加写 |
| `prewarm.log` | `--prewarm` 轻量自检日志（只校验布局与方案 A；安装器已不再调用它，物化与预编译均已前移到构建期） | 覆盖写；失败不影响安装 |

**环境变量开关**（部署侧按需设置）：

| 变量 | 作用 |
| --- | --- |
| `CODA_OFFLINE=1` | 禁止在线 pip 兜底：依赖不就绪直接报错（离线部署防「静默联网超时挂住」） |
| `CODA_ALLOW_NO_WHEELHOUSE=1` | 构建期显式接受「wheelhouse 为空」（日志声明离线兜底不可用） |
| `CODA_LEGACY_RELEASES_BOOTSTRAP=1` | 回滚到旧的 `userData/releases/` 物化布局，并禁止自动清理历史 releases（排障用） |
| `CODA_SKIP_PY_ZIP=1` | 构建期跳过 Windows Python 运行时 Zip 打包（恢复散文件布局；排查打包问题时用） |
| `CODA_HEALTH_TIMEOUT_MS` | 健康检查总超时（默认 180000） |

**诊断信息**：`build/python-runtime/<arch>/runtime-manifest.json` 随包分发（Python 版本 / requirements sha256 / wheel 数 / 平台），客服核对安装包与现场环境用。

> **路径归属**：打包态默认直接只读运行安装目录内的 `resources/app-backend`（升级安装包
> 即同时更新壳与后端，不再拷贝 55MB 到 userData）；内置 MCP 脚本按
> `<运行目录>/scripts/mcp` 推导，打包清单必须包含 `scripts/mcp`。
> 数据目录设置只改 `CODA_DATA_DIR`（`data/`），`python/`、`node/` 不跟着搬家；
> 旧版遗留的 `releases/` 会在启动 5s 后安全清理（仅删 `V<版本>` 目录，先摘指针，
> 不误删用户文件）。需要回滚旧物化布局时设 `CODA_LEGACY_RELEASES_BOOTSTRAP=1`。

> **数据目录可迁移**：桌面本机模式隐藏登录 / 注册，数据归属固定为「最早创建的启用中管理员」。
> 「设置 → 桌面 → 数据目录」可选其他磁盘上的空目录；选择「迁移并重启」会先停后端、
> 复制整份 `data/`、写入 `desktop-settings.json`，再重启应用。环境变量 `CODA_DATA_DIR`
> 优先级最高，设置页只展示、不允许修改。C 盘空间不足时用这个入口即可。
> 「仅切换目录」不复制旧数据，新目录从空白开始。

> 应用图标与托盘图标由 `desktop/scripts/gen-icons.py` 生成，渲染直接复用网页
> `scripts/gen_icons.py`（母版是用户提供的品牌图 `assets/brand/logo.png`）—— 桌面端与网页的图标是同一张图。
> 改了品牌图形后跑 `npm run gen:icons` 重新生成；托盘图三分：macOS 模板图（纯黑 + alpha，
> 系统按菜单栏明暗自动着色）、Windows 全彩品牌图 `tray-win.png`（Windows 不做模板着色，
> 单色剪影缩放后辨识度差）、Linux 品牌色剪影 `tray.png`。母版位图在 `assets/brand/`。

> 安装包卸载时 `deleteAppDataOnUninstall: false`：对话数据与内核安装都在 userData，卸载应用不该带走。

### 1.0 连接远程设备（桌面壳）

与「设备 = 执行端」（`docs/功能文档/device-entry.md`）是两条互补链路：

| 链路 | 桌面壳做什么 | 数据在哪 |
| --- | --- | --- |
| **连接远程设备** | 配对后主窗口**整体加载远端 UI** | 数据全在远端 |
| **让远程设备连我** | 开放局域网访问 + 给配对码，远端把对话派发到本机执行 | 跑本机的内核与凭据 |

实现约定：

- **默认只监听 127.0.0.1**；「允许局域网访问」开关（连接管理器窗口 →「允许局域网访问」）
  打开后才额外监听 `0.0.0.0`，开关存在 `desktop-settings.json`，**重启应用生效**。
- 后端侧有一道闸门（`backend/app/lan_guard.py`）：非回环来源**只**放行设备域的少量接口
  （`/api/devices/info`、`/api/devices/pair`、`/api/devices/runs`、`/api/devices/agents`、
  探活）与对外 MCP 端点 `/api/mcp`（随局域网开关默认放行，端点自身强制 `cmcp_` 令牌鉴权，
  桌面端可用 `CODA_DESKTOP_LAN_MCP_ENABLED=false` 单独关闭），登录 / 对话 / 凭据与令牌管理
  （`/api/mcp-tokens`）这些接口一律 403 —— 「开着」≠「把整个平台暴露出去」。
- 令牌按 `senderFrame.url` 的 origin 发放：本机页面给一次性会话令牌，当前激活的
  远端 origin 给设备令牌，其它 origin 一律 `null`。
- 连接管理器是独立窗口（`/connect`，始终由**本机**后端提供）：桌面连上远端后主窗口
  显示的是远端界面，那时本机的设置页根本打不开。
- 远端撤销设备后，远端接口返回 401，AuthGate 显示「设备连接已失效」，可重新配对或切回本机。

### 1.0 连接远程设备（桌面壳）

与「设备 = 执行端」（`docs/功能文档/device-entry.md`）是两条互补链路：

| 链路 | 桌面壳做什么 | 数据在哪 |
| --- | --- | --- |
| **执行端** | 新建对话时选一台远程码机，把**这一轮**转发过去 | 对话仍在本机 |
| **连接远程设备** | 配对后主窗口**整体加载远端 Web UI** | 数据全在远端 |

实现约定：

- 配置与令牌在 `connections.ts`；设备令牌用 Electron `safeStorage` 加密，系统没有密钥环时
  降级 0600 明文并在设置页明确提示。
- **不做 API 代理**：远端 UI 同源加载，SSE / 附件 / 图片 / 下载天然可用；壳只负责导航守卫。
- `session.ts` 按 `senderFrame.url` 的 origin 发令牌：本机页面给一次性会话令牌，当前激活的
  远端 origin 给设备令牌，其它 origin 一律 `null`。
- 连接管理器是独立窗口（本机后端的 `/connect`），远程模式下主窗口不被导航走。
- 远端页面能用 `openManager` / `switchLocal` 看状态并切回本机；读配置、配对、切换远程
  只接受**本机页面** IPC。
- 远端吊销设备后，远端接口返回 401，AuthGate 显示「设备连接已失效」，可重新配对或切回本机。

### 1.1 Windows 安装向导的品牌化

NSIS 的向导界面不是「配个主题」就能换皮肤的（MUI2 固定用系统对话框色），所以做法是
**只换 MUI 留出来的两张位图 + 补一页欢迎页**，剩下的交给系统：

| 资源 | 尺寸 | 出现位置 | 配置项 |
| --- | --- | --- | --- |
| `build/installerSidebar.bmp` | 164×314 | 欢迎页 / 完成页左侧竖图 | `nsis.installerSidebar` |
| `build/installerHeader.bmp` | 150×57 | 其余向导页右上角横幅 | `nsis.installerHeader` |
| `build/installer-branding.nsh` | — | 补一页 `MUI_PAGE_WELCOME` | `nsis.include` |
| 仓库根 `LICENSE` | — | 许可协议页（可滚动全文） | `nsis.license: ../LICENSE` |

三张资源由 `desktop/scripts/gen-installer-assets.py` 生成（复用
`scripts/gen_icons.py` 的品牌母版渲染，母版位图 + Pillow），产物已入库，CI 不跑该脚本。改了品牌色 / 品牌图形时：

```bash
cd desktop && npm run gen:installer   # 与 npm run gen:icons 一起跑
```

**硬约束（改尺寸会静默裁切，不是报错）**：

- 侧栏必须正好 164×314、横幅必须正好 150×57 —— MUI 按像素原样贴；
- 位深必须 **24 位 BMP**（BGR、无 alpha、扫描线自下而上、每行 4 字节对齐）。
  32 位 BMP 的 alpha 在不同 Windows 版本上表现不一致，24 位是最稳的公共子集；
- 横幅底色必须**纯白**：MUI 把它贴在白色页头右上角，底色不白就能看到一块色块边界。

**为什么额外补欢迎页**：electron-builder 的向导模式默认从「安装选项」开始，
`MUI_WELCOMEFINISHPAGE_BITMAP` 就只在最后一页「完成」出现一次，首屏反而是通用模板。
`build/installer-branding.nsh` 里的 `customWelcomePage` 宏补上欢迎页，品牌图成为**第一屏**；
宏内先 `!insertmacro skipPageIfUpdated`，自动更新（`--updated`）时这一页自动跳过，
不给升级流程凭空多一次点击。

> **许可协议页**：`nsis.license` 指向仓库根的 `LICENSE`（**MIT**），安装器会自动多出一页
> 可滚动全文。权威来源只有这一份 —— `desktop/package.json` 的 SPDX 字段同步为 `"MIT"`，
> 不在 `desktop/` 下再维护副本。路径写 `../LICENSE` 是因为 `getResource` 从
> `buildResources`（`desktop/build`）解析不到时会回退到 `projectDir`（`desktop/`）。
> 换协议时只改根 `LICENSE` + `desktop/package.json` 的 SPDX 字段，别再改配置。
> 同一份文件还通过 `extraResources` 落到 `resources/LICENSE.txt`，满足 MIT
> 「分发副本保留版权声明」的要求。

### 1.2 安装时选择数据目录（Windows NSIS）

`desktop/build/installer-branding.nsh` 的 `customPageAfterChangeDir` 在「选择安装位置」
之后插入一页「数据目录」：

- 用户可浏览 / 手填一个可写目录；留空则用默认 `userData\data`；
- 安装完成前由 `customInstall` 把选择写进 `%APPDATA%\<APP_FILENAME>\desktop-settings.json`
  （UTF-16LE + BOM，兼容中文用户名 / 中文目录）；
- 自动更新（`--updated`）、静默安装（`/S`）和「已有 desktop-settings.json」都会跳过这一页，
  避免升级 / 重装把用户已经改好的数据路径覆盖掉；
- 应用侧 `paths.ts` 同时读 UTF-8（应用自己写的）与 UTF-16LE + BOM（安装器写的）两种编码；
- 安装时选错或以后想换，仍可在「设置 → 桌面 → 数据目录」里修改并迁移。

> macOS DMG 是拖拽安装，没有向导页；macOS 用户首次启动后在应用设置里选择数据目录。

---

## 2. 两条版本线 · 两条更新通道（最容易踩的坑）

| | 后端 | 桌面壳 |
| --- | --- | --- |
| 版本源 | `backend/app/__init__.py` 的 `__version__`（V0.1.x） | `desktop/package.json` 的 `version`（0.1.x，**与后端同号**，发布时 CI 双向校验） |
| 产物 | `coda.tar.gz` + `.sha256` | NSIS / DMG / zip + `latest*.yml` |
| 发布 tag | `v0.1.3`（普通 Release，含网页/后端源码） | 安装包**追加到同一个 `v0.1.3` Release**；另有 `desktop-latest`（**滚动**，prerelease，壳自更新读它） |
| 更新器 | `backend/app/selfupdate.py`，读 `/releases/latest` | `electron-updater`，Generic Provider 直读滚动 tag 下的 `latest*.yml` |
| 生效方式 | 下载 → `releases/<版本>/` → 切 current → `os.execv` 同 PID 重启 | 下载**完整安装包** → 重启 App（NSIS / Squirrel.Mac）；默认直接运行新安装包内的 `resources/app-backend`（回滚开关才物化到 releases） |
| 界面入口 | Docker / 网页部署：「设置 → 关于」 | 桌面端：「设置 → 关于」**与托盘菜单共用** electron-updater（不再走后端 tar.gz 通道） |

**为什么必须隔离**：两条通道都跑在 `Sustainedg/Coda`，而 GitHub 的 `/releases/latest`
是「全仓库最新一个非 prerelease 非 draft 的 Release」。如果壳的版本 Release 成了 latest：

- 后端更新器会去那个 Release 里找 `coda.tar.gz` → 落空（「没有可安装的版本」）；
- 壳更新器（GitHub Provider 模式）会去后端 Release 里找 `latest.yml` → 404。

因此约定：

1. **壳的所有 Release 都是 prerelease**（`gh release create --prerelease`），GitHub 的
   `/releases/latest` 永远指向最后发的后端版本；
2. 壳更新用 **Generic Provider**（`electron-builder.yml` 的 `publish`），地址固定为
   `https://github.com/Sustainedg/Coda/releases/download/desktop-latest/`，与 latest 语义无关；
3. 滚动 tag `desktop-latest` 的资产由 CI **覆盖上传**（`gh release upload --clobber`）；
4. fork / 私有部署可用 `CODA_DESKTOP_UPDATE_URL` 覆盖更新源。

**桌面端只有一条更新通道**：托盘「检查桌面端更新…」与「设置 → 关于 → 检测更新」共用
`updater.ts` 的同一套状态机，下载的都是**完整安装包**（Windows 走 `.blockmap` 差分，
只传变化的数据块，但拼出来的仍是完整安装包）。新安装包自带的后端代码默认由 `bootstrap.ts`
直接只读运行（旧版会物化成 `releases/<新版本>`，仅回滚开关保留）；若 `requirements.txt` 内容变了
（sha256 指纹不同），`pythonRuntime.ts` 会重装 venv 依赖。后端的「一键更新」
（`coda.tar.gz` + `os.execv`）只服务 Docker / 网页部署，桌面端界面不再暴露。

**macOS 前提**：Squirrel.Mac 只接受已签名应用。未签名构建里 `updater.ts` 会识别
（优先 `app.getCodeSigningInfo()`，Electron 33 没有该 API 时用 `codesign -dv` 探测
`Authority=Developer ID Application`）并降级为「请到发布页手动下载」，不会弹错误或崩溃。
Windows 的 NSIS 未签名也能更新（仅 SmartScreen 提示）。

---

## 3. CI/CD（`.github/workflows/desktop.yml`）

| 触发 | 行为 |
| --- | --- |
| PR / push（`desktop/**`、`backend/**`、`frontend/**` 有改动） | 双平台构建 + 打包版冒烟，不发布 |
| push tag `v*`（后端/网页发版） | 构建 + 冒烟，安装包追加到同一个 `v<版本>` Release，并刷新 `desktop-latest` |
| `workflow_dispatch` + 勾选 publish | 同上（不发 tag 也能发布） |

矩阵：

- `windows-latest`：`--win --x64`，下载 `win-x64` 的 Python / Node；
- `macos-latest`（arm64）：`--mac --arm64 --x64` 一次构建双架构。**必须放在同一次
  electron-builder 调用里**：`latest-mac.yml` 只有在同一次构建内才会合并两个架构的 zip
  条目（app-builder-lib 按同名 update-info 文件合并 `files`）；拆开调用会互相覆盖。
  因此 mac 任务要下载 `mac-arm64` 与 `mac-x64` 两份 Python / Node。

### 发版（与网页/后端同一个版本号、同一个 Release）

```bash
# 1) 改 backend/app/__init__.py 的 __version__（唯一版本源）与
#    desktop/package.json 的 version（去掉 V，例如 V0.1.3 ↔ 0.1.3）
# 2) 提交后跑 release.sh —— 它会校验两个版本号一致，并创建 v<版本> Release
bash scripts/release.sh
# 3) 推送 tag；桌面端 CI 会自动构建，把 Win/mac 安装包追加到同一个 Release，
#    并刷新滚动 Release desktop-latest（壳自更新用）
git push origin v0.1.3
```

### 冒烟（smoke）

打包产物以 `CODA_DESKTOP_SMOKE=1` 启动：主进程只跑「运行时 → 后端 → `/api/health` → 本机会话」，
不建窗口 / 托盘。就绪后额外校验：带壳注入令牌与匿名请求 `/api/auth/me` 都必须 200
（`desktop_local` 下回环地址按本机 owner 免登录，这是 V0.1.13 起的既定语义；局域网 401
的鉴权边界由后端 `test_auth` 覆盖，不在冒烟里重复断言）；通过后打印
`[desktop] smoke ok version=… port=…` 并退出 0；失败退出 1，
10 分钟总看门狗退出 2。它验证的是**真实安装包**里的整条链路（内置运行时直接起 uvicorn，
依赖已预装、不联网），而不是源码模式 —— 首启慢 / 依赖缺失会在这一步暴露。

### 本地打包

```bash
cd desktop
node scripts/fetch-python.mjs        # 按当前平台下载（产物进 build/python-runtime/<arch>/）
node scripts/prepare-python-deps.mjs # 依赖预装进该解释器 + 下载离线 wheelhouse（需联网）
node scripts/fetch-node.mjs          # 同上（build/node-runtime/<arch>/）
node scripts/prepare-backend.mjs
npm run build                        # = check:runtimes → compile → electron-builder
```

`npm run build` 会先跑 `check:runtimes`：内置 Python / Node 缺失时直接失败并给出补跑命令。
这一步不能省 —— electron-builder 遇到 `extraResources` 源目录不存在只打警告、照样出包，
得到的安装包「能装能开、一装内核就报未找到命令」。mac 默认核对 arm64 + x64 两份
（与 `electron-builder.yml` 的 `arch: [arm64, x64]` 对齐）。

发版只在 CI 做（覆盖上传滚动 Release），不要本地 `--publish always`。

---

## 4. 签名与公证

> 当前公开构建仍是 **unsigned**：Windows SmartScreen 会拦（README 引导「仍要运行」）。
> macOS 走 **ad-hoc 签名兜底**（见 4.1）：用户首次打开会在「隐私与安全性」里点「仍要打开」，
> 不会再看到「已损坏」。配置证书后下面的接线自动生效，不需要改代码。

### 4.1 ad-hoc 兜底（没有证书时的 macOS 行为）

`scripts/sign-runtimes.cjs` 在 `afterPack` 阶段判断：找不到 Developer ID Application 身份时，
对整包执行 `codesign --force --deep --sign -` 并 `--verify --deep --strict` 自检。

原因：electron-builder 打包时会改名应用、改 `Info.plist`、换图标，**Electron 自带签名随之失效**。
不重签的 `.app` 下载后带 quarantine，Gatekeeper 判的是「**已损坏**」——这个状态在
系统设置里**没有**「仍要打开」的入口（macOS 15 起连右键「打开」的绕过也没了），
用户只能靠终端自救。ad-hoc 签名让包重新自洽，Gatekeeper 降级为「**未识别开发者**」，
「仍要打开」按钮就会出现。

> 注意：ad-hoc 签名**不解决**"双击直接打开"。那仍然需要 Developer ID + 公证（4.3）。
> 签名自检失败会让构建**失败**（而不是静默发出一份坏包），这是故意的。

### 4.2 CI Secrets 清单

| Secret | 平台 | 用途 |
| --- | --- | --- |
| `CSC_LINK` | Win + mac | 证书文件（`.pfx` / `.p12` 的 base64，或可访问的路径）。electron-builder 通用约定 |
| `CSC_KEY_PASSWORD` | Win + mac | 证书密码 |
| `APPLE_ID` | mac | Apple 开发者账号 |
| `APPLE_APP_SPECIFIC_PASSWORD` | mac | App 专用密码（不是登录密码） |
| `APPLE_TEAM_ID` | mac | 团队 ID |

另可用 `CSC_NAME` 显式指定钥匙串里的签名身份（默认取第一个 `Developer ID Application`）。

### 4.3 Windows

拿到代码签名证书（OV/EV）→ 导出 `.pfx` → base64 后放进 `CSC_LINK`，密码进
`CSC_KEY_PASSWORD`。electron-builder 自动签 `Coda-<版本>-win-x64.exe`。
Azure Trusted Signing 属于另一条路（`win.azureSignOptions`），本文不展开。

> NSIS 固定为「仅当前用户」安装：`perMachine: false` + `allowElevation: false`，
> 并由 `installer-branding.nsh` 的 `customInstallMode` 跳过「安装范围」页。
> 原因有两条：① electron-updater 的静默更新要求安装目录对当前用户可写，
> 装到 `Program Files`（machine 级）会需要提权、静默更新直接失败；
> ② 向导里若允许再选「所有用户」，会触发 UAC 二次启动 —— 第一个安装窗口关闭、
> 提权后的新窗口从头再走一遍欢迎页与许可协议页，用户会误以为安装器重开了。

### 4.4 macOS

1. Apple Developer Program → 创建 **Developer ID Application** 证书 → 导出 `.p12`；
2. `.p12` base64 → `CSC_LINK`，密码 → `CSC_KEY_PASSWORD`；再配 `APPLE_ID` /
   `APPLE_APP_SPECIFIC_PASSWORD` / `APPLE_TEAM_ID`；
3. 构建时的顺序（配置见 `electron-builder.yml`）：
   - `hardenedRuntime: true` + `build/entitlements.mac.plist`（JIT / 可执行内存 /
     禁用库校验 / 本机网络服务 —— 内嵌 Python、Node 作为子进程运行的既定组合）；
   - `afterPack: scripts/sign-runtimes.cjs`：**逐个签名内嵌 Python / Node 里的 Mach-O**。
     electron-builder 虽然会扫包内二进制，但按「内容像不像二进制」启发式判定（会把 `.pyc`
     之类也当二进制丢给 `codesign`），所以用 `mac.signIgnore` 把两份运行时交给专用脚本：
     只签 `file` 认定的 Mach-O，并统一套 runtime entitlements。漏签一个 dylib，公证就整包失败。
     **没有证书时同一钩子改走整包 ad-hoc 签名**（见 4.1），两条分支互斥；
   - 正常签名（electron-builder，已跳过上面两个目录）；
   - `afterSign: scripts/notarize.cjs`：提交 Apple 公证（未配置凭据时直接跳过）。
4. 验证：

```bash
codesign --verify --deep --strict --verbose=2 "Coda.app"
spctl --assess --type execute --verbose "Coda.app"   # 应显示 accepted / notarized
xcrun stapler validate "Coda.app"                    # 确认已装订
```

签名生效后，macOS 自动更新随之可用（`updater.ts` 会自动识别签名状态）。

### 4.5 安装包瘦身（构建期，三平台通用）

桌面端业务代码只占安装包 ~1%，大头是随身携带的三个运行时（Electron / 内嵌 Python /
内嵌 Node）。瘦身分三层，全部发生在构建期，用户侧无感知、无运行时开销：

| 层 | 时机 | 内容 | 收益（解压态） |
| --- | --- | --- | --- |
| 目录剔除 | fetch 脚本（`fetch-node.mjs` / `fetch-python.mjs`） | Node 的 `include/`（C/C++ 头文件，桌面端不编译原生扩展）、npm 文档（兼容 Windows `node_modules/npm` 与 POSIX `lib/node_modules/npm`）；Python 的 tcl/tk（含 Tk DLL）、terminfo、idlelib/turtledemo/lib2to3/distutils/各标准库自测、`*.pdb` 调试符号等（Windows / POSIX 两套路径布局） | ~80 MB + Windows `.pdb` 数十 MB |
| Zip 打包 | `zip-python-runtime.py`（Windows 构建期，prepare-python-deps 调用） | 纯 Python 标准库 → `python311.zip`，纯 Python 第三方依赖 → `Lib/site-packages/_coda_deps.zip` + `_coda_deps.pth`（`ZIP_STORED`、checked-hash、固定时间戳；含二进制或非 `.py` 数据的包留在磁盘）；清理打包工具（pip/setuptools 等）的 `__pycache__` | Windows 解压态文件数 6,414 → ~2,300 |
| 字节码预编译 | `precompile-backend.cjs`（afterPack 钩子） | 对产物 `resources/app-backend/backend` 与 `scripts/mcp` 执行 `compileall --invalidation-mode checked-hash`，取代安装期 `compileall`；打包态起后端注入 `PYTHONDONTWRITEBYTECODE=1` | 首启不再现场编译 `.pyc` |
| 符号剥离 | `trim-runtimes.cjs`（afterPack 钩子，仅 Linux） | 官方 Node 二进制与 libpython 携带的 `.symtab` / DWARF 调试段（运行时不加载；崩溃符号化用构建机上的原始发行包） | ~35 MB |
| 语言包裁剪 | `electron-builder.yml` 顶层 `electronLanguages` | Chromium 界面语言包 55 种 → 中英两种。注意 mac 目录名是下划线（`zh_CN.lproj`）而 Linux/Windows 是连字符（`zh-CN.pak`），两种写法都要配 | ~38 MB |

**不能删的东西**（删了会破坏既定链路）：

- `ensurepip` / `pip` / `setuptools`：兜底路径（`pythonRuntime.ts` 方案 C）靠
  `python -m venv` 建环境，venv 默认经 ensurepip 装 pip；
- npm 本体：内核 provision 走 `npm i -g`（§5 的既定通道）；
- `wheelhouse/`：方案 C 的离线兜底依赖（mac 启用公证后如有未签名 Mach-O 报错，
  见 §6 的处理口径）。

**接线顺序**（`electron-builder.yml` 的 `afterPack` 只接受单个函数，多钩子由
`pack-after-hooks.cjs` 串联）：先 `trim-runtimes`（改文件内容）→ 再
`precompile-backend`（生成 `.pyc`）→ 最后 `sign-runtimes`（macOS 逐个签 Mach-O）。
先签后改会让签名失效，顺序是硬约束。

---

## 5. 内核安装通道（M4 调研结论）

### 5.1 问题

「设置 → 内核管理」安装 CLI 内核时跑的是 `npm install -g`，内核本身也是 Node 程序。
桌面用户机器上**可能没有 Node**；而且：

- macOS 上全局 npm 前缀默认是 `/usr/local` / 只读的 `.app` 内部 → `EACCES`；
- Windows 上没有 `sh`，原来的包装命令 `["sh", "-c", …]` 直接「未找到命令 sh」；
- Windows 上 npm 是 `npm.cmd`，`CreateProcess` 不认识 `.cmd`，直连也会失败；
- 裸 `claude` / `codex` 在 Windows 上是 `.cmd` 垫片，执行层 `create_subprocess_exec` 同样跑不起来。

### 5.2 原生二进制通道调研（2026-11 实测 GitHub Releases）

| 内核 | 存在的原生资产 | 体积（单平台） | Windows 覆盖 |
| --- | --- | --- | --- |
| Claude Code | `claude-win32-x64.zip`、`claude-darwin-arm64.tar.gz`、`claude-darwin-x64.tar.gz`、linux 四份 | 158–173 MB | ✅ |
| Codex | `codex-x86_64-pc-windows-msvc.exe.zip`、`codex-*-apple-darwin.tar.gz`、linux musl | 115–215 MB | ✅ |
| Gemini CLI（已下线，由 Antigravity CLI 取代，不再作为内置内核） | 只有 `gemini-darwin-{arm64,x64}-unsigned.zip` + `gemini-cli-bundle.zip` | 21–38 MB | ❌ 没有 Windows 版 |

结论：

- 三个内核的 npm 包里装的**就是同一份原生二进制**（体积大头一致），直接走原生通道不省空间；
- Gemini CLI 缺 Windows 原生资产，原生通道无法覆盖全部内核；
- 官方自更新口径仍是 `npm i -g` / 内核自己的 update 命令，绕开 npm 会丢这条升级路径。

**因此选型：内嵌 Node + npm**（与内嵌 Python 同一思路），既有 provisioner 声明原样工作，
一个通道覆盖三个内核；原生二进制通道留作后续（若将来 Gemini 补齐 Windows 资产，可在
适配器里为个别内核声明下载源，框架侧只执行声明）。

### 5.3 落地内容

- `scripts/fetch-node.mjs`：下载官方 Node 24 LTS（与 `docker/Dockerfile` 同版本）、
  校验 `SHASUMS256.txt`、按架构落到 `build/node-runtime/<arch>/`；
- `src/main/runtimeEnv.ts`：把「内置 Node 的**可执行文件目录** + 托管 npm 全局 bin」前置进 PATH
  （Windows 是运行时根目录，POSIX 是 `<root>/bin` —— 两种发行包布局不同，混用会得到
  「未找到命令 node」），并把 `npm_config_prefix` / `npm_config_cache` 钉到 userData；
  后端进程继承这份环境，provisioning 与内核执行自动生效；
- `backend/app/agents/builtin/util.py`：npm 包装脚本改用 **Node 内联脚本**（三平台同一套
  逻辑）；`npm_cli()` 负责卸载 / 查询版本（Windows 经 `cmd.exe /c npm`）；
- `backend/app/runtime/runner.py`：Windows 上把 `.cmd` / `.bat` 垫片交给 `cmd.exe /d /s /c`
  启动，真正的 `.exe` 换成解析后的绝对路径；
- `backend/app/runtime/processes.py`：结束内核统一走这里 —— Windows 上用
  `taskkill /T /F` 连进程树一起杀（`.cmd` 垫片的 pid 是 cmd.exe，只杀它会留下孤儿 node）；
- 桌面版 npm 全局前缀是**App 私有的**（`userData/node/global`），不与用户自己
  `%APPDATA%\npm` / `/usr/local` 里的同名命令抢位置。

> Hermes Agent 走官方 `curl | bash` 安装脚本，Windows 天然不可用（上游也不提供 Windows
> 安装方式）；在 Windows 上点安装会明确报「未找到命令 sh」，不会静默失败。

---

## 6. 已知限制

- **未签名构建**：Windows SmartScreen 拦截；macOS 走 ad-hoc 兜底，首次打开需在
  「隐私与安全性」点「仍要打开」，且 macOS 自动更新不可用（Squirrel.Mac 只认正式签名）；
- **mac Intel**：构建双架构，但 CI 冒烟只跑 arm64（`macos-latest` 是 arm64 runner）；
- **Windows npm 内核**：`.cmd` 垫片已处理；若某个内核的 Windows 包不是 Node 程序
  （未来变化），需要按新通道重新评估；
- **内嵌运行时签名**：有证书时逐个签（公证要求）；无证书时整包 ad-hoc 签，二者不会同时发生；
- **安装包体积**：为换取首启零联网，Python 依赖与离线 wheelhouse 随包分发（压缩后约
  +20–30MB）；后续整包升级走 `.blockmap` 差分，只传变化块，不会每次都全量下发；
  另有构建期瘦身（详见 §4.5）：剔除 Node 头文件 / tcl·tk / terminfo 等运行时用不到的
  内容、剥离 Linux 二进制调试段、Chromium 语言包只留中英，解压态约省 150MB；
- **wheelhouse 与公证**：wheel 里含 Mach-O（`.so`），当前构建未签名；将来启用 Developer ID
  公证时，如果 notarytool 报「whl 内有未签名二进制」，把 Mac 包的 wheelhouse 去掉即可
  （方案 A 已覆盖正常路径，C 只是兜底）；
- 桌面版**不承诺 Linux**（electron-builder 的 AppImage 只是顺带产物）。

## 7. 排障

正常安装**首启不联网**：依赖在构建期已装进内嵌解释器（方案 A），指纹对不上才回退到
离线 wheelhouse（方案 C），最后才是在线 pip。真走到在线这一步时，桌面版也认
`CODA_PIP_INDEX_URL`（镜像源）与 `CODA_INSTALL_PROXY`（安装期代理），
语义与 Docker 一致、只作用于 pip 子进程。

| 症状 | 先看 |
| --- | --- |
| 启动弹「启动失败」弹窗 | 弹窗里已带**失败阶段**与全部日志路径；按阶段对号入座：`runtime` 阶段才考虑删 `python/venv` 重建，`health` / `spawn` 阶段看 `backend.log` 堆栈（与 Python 依赖无关，删运行时没用）。详细埋点看 `startup.log`，上一轮看 `startup.last.log` |
| 启动卡「等待服务就绪」超过 1 分钟后成功 | 慢机器 / 内核技能播种慢属**正常等待**（健康检查默认 180 秒，期间启动页显示已等待秒数）；要放宽设 `CODA_HEALTH_TIMEOUT_MS`。若最终失败，`backend.log` 里有具体原因 |
| 安装后**首次**启动仍偏慢 | 杀软实时扫描对 `.pyd`/`.dll`/`.py` 首次读取的逐个检查（2026-12-03 实测定案）；Windows 版已把纯 Python 模块打进 `python311.zip` / `_coda_deps.zip`、并在构建期预编译 `.pyc`，若仍慢可给杀软加排除目录 `%APPDATA%\Coda` 与安装目录；属一次性成本，二启自然恢复 |
| `backend.log` 报 `cannot import name ... from 'typing_extensions'`（路径是 `AppData\Roaming\Python\Python311\...`） | **用户级 Python 包污染**：客户机 `pip install --user` 装过的旧包会排在内置 site-packages 之前遮蔽打包依赖（2026-12-03 实战案例）。0.1.12 修复版已给后端子进程加 `PYTHONNOUSERSITE=1` 并清空 `PYTHONHOME/PYTHONPATH`，升级即愈；老版本应急可删 `%APPDATA%\Python\Python311\site-packages` 里冲突的包（对话数据不受影响） |
| 启动报 `EPERM: operation not permitted, symlink 'V…' -> …\current` | **旧壳的 bug**（v0.1.3 及以前用 `fs.symlinkSync(..., 'dir')`，Windows 普通用户没权限）：升级到改用 junction 的修复版即可。旧包自救：开启「开发者模式」或以管理员启动一次，也可手动<br>`mklink /J "%APPDATA%\Coda\releases\current" "%APPDATA%\Coda\releases\V0.1.3"` |
| 首启仍停在「安装后端依赖」（正常应秒开）/ 报 `ProxyError ... Cannot connect to proxy`（10053/10060） | 先看启动日志里的 `Python 运行时：bundled` 还是 `venv`：`venv` 说明内置依赖指纹没对上（开发模式 / resources 被改），走了兜底。若在在线安装阶段失败：Windows 系统代理残留（代理软件退出后注册表设置还在），关闭「设置 → 网络和 Internet → 代理」或启动代理软件；应用会自动绕过连不上的系统代理重试一次。仍失败看 `%APPDATA%\Coda\install.log`，按上面两个环境变量配镜像 / 代理。`userData/python/venv` 可整目录删掉重建（对话数据不受影响） |
| 启动日志出现 `无法创建 current 目录链接` | 文件系统不支持重解析点（FAT/exFAT、部分网络盘）或被安全软件拦截：应用会降级为直接从版本目录运行（后端一键更新不可用，桌面端本来走整包更新），不影响使用 |
| 升级后 `%APPDATA%\Coda\releases\` 历史副本被清理 / 或希望保留旧布局 | 默认直跑只读 `resources/app-backend`，启动 5s 后自动清理历史 `releases/`（只删 `V<版本>` 目录并先摘指针）；需要回滚布局时设 `CODA_LEGACY_RELEASES_BOOTSTRAP=1`（此时不清理） |
| 内核装了但启动报「未安装或不在 PATH」 | 是否用的是打包版（`resources/node-runtime` 是否存在）；`userData/node/global/bin` 是否在 PATH |
| 装内核报「未找到命令 `node`」 | 壳没有把内置 Node 接进 PATH。启动日志里的 `[desktop] 内置 Node：…` 会直接写出实际目录：<br>· 显示「未找到（回退到系统 PATH）」→ 安装包里没有运行时（本地打包漏跑 `fetch:node`；`npm run build` 会先自检拦下）；<br>· 显示 `…/Resources/node-runtime` 而不是 `…/node-runtime/bin` → 是旧版壳的 PATH 布局 bug，升级壳即可。临时应急：`brew install node` |
| 壳更新提示 404 / 找不到 latest.yml | 滚动 Release `desktop-latest` 是否还在、是否被误设成非 prerelease；`CODA_DESKTOP_UPDATE_URL` 是否被覆盖 |
| macOS 公证失败 | 日志里搜 `sign-runtimes`；确认内嵌运行时里没有漏签的 Mach-O；检查 entitlements |
| macOS 打开报「已损坏」 | 先看构建日志有没有 `[sign-runtimes] ad-hoc 签名完成`。旧包自救：<br>`sudo xattr -rd com.apple.quarantine /Applications/Coda.app`<br>仍报损坏再 `sudo codesign --force --deep --sign - /Applications/Coda.app` |

---

## 8. Windows 托盘实机验证清单

> 托盘左键唤回 / 右键退出的交互依赖真实 Windows 系统托盘，CI 与 Linux 环境都无法取证：
> 仓库对桌面壳只有静态检查（`npm run typecheck` / `npm run compile`），CI 的打包版冒烟
> 以 `CODA_DESKTOP_SMOKE=1` 运行、**不建窗口也不建托盘**（见 `desktop/src/main/index.ts`
> 的 `smokeMode` 分支）。下面这份清单**逐条待实机执行**，每条给出「操作步骤 → 期望现象 →
> 判定标准」，在 Windows 上装好最新构建（或 `cd desktop && npm run dev`）后照单打勾；
> 任何一条不过，按 §7 排障。托盘图标可能折叠在任务栏右下角「^」里。

### 8.1 左键唤回（绝不退出）

| # | 操作步骤 | 期望现象 | 判定标准 |
| --- | --- | --- | --- |
| 1 | 主窗口正常显示且在最前时，左键单击托盘图标 | 窗口保持打开，仍置前并获得焦点 | 连续快速单击 5 次：始终只有一个主窗口、无新增进程（单实例锁生效），窗口不闪退、不退出 |
| 2 | 主窗口已显示但被其他窗口完全遮挡时，左键单击托盘图标 | 主窗口跳到所有窗口之上并聚焦 | 能直接用键盘输入（输入框有光标）；不需要再点任务栏 |
| 3 | 最小化主窗口后，左键单击托盘图标 | 窗口从最小化**还原**并聚焦 | 窗口恢复原尺寸/最大化状态；任务栏按钮恢复非按下态 |
| 4 | 点窗口 ×（隐藏到托盘）后，左键单击托盘图标 | 窗口重新**显示**并聚焦 | 托盘图标仍在（关窗 ≠ 退出）；后端仍在跑（见 8.3 #2） |

### 8.2 右键菜单与「退出」（单击一次即完全退出）

| # | 操作步骤 | 期望现象 | 判定标准 |
| --- | --- | --- | --- |
| 5 | 右键单击托盘图标 | 弹出菜单：`Coda <版本>`（置灰）/ 打开主界面 / 检查桌面端更新… / 退出 | 一次右键只弹**一个**菜单（不闪两次）；右键不会唤回/隐藏主窗口 |
| 6 | 快速连续右键两次（间隔 <250ms） | 第二次不重复弹菜单；等 >250ms 再右键，菜单照常弹出 | 去重是自愈式的：不出现「菜单再也不弹」或菜单卡住 |
| 7 | 菜单里左键单击「退出」**一次** | 菜单关闭，托盘图标**立即**消失，应用开始退出 | 只点一次就生效（不需要点第二次）；窗口随之关闭 |
| 8 | 退出完成后检查进程与端口 | 任务管理器无 `Coda.exe`（含后端 python 子进程）；`netstat -ano` 中无 8010 端口的 LISTEN 行 | 进程不驻留；再次启动应用一切正常 |

### 8.3 关窗 ≠ 退出的既有语义（回归检查）

| # | 操作步骤 | 期望现象 | 判定标准 |
| --- | --- | --- | --- |
| 1 | 点窗口 × | 窗口隐藏，托盘图标仍在 | 不弹退出确认、进程不退出 |
| 2 | 关窗后浏览器访问 `http://127.0.0.1:8010/api/health` | 返回 200 | 后端随托盘常驻继续运行 |
| 3 | 右键菜单「打开主界面」 | 窗口重新显示并聚焦 | 与左键唤回一致（同走 `showMainWindow()`） |

### 8.4 托盘图标（全彩修复的回归检查）

| # | 操作步骤 | 期望现象 | 判定标准 |
| --- | --- | --- | --- |
| 1 | 100% 缩放观察托盘图标 | 全彩品牌图，与网页 / 应用图标同色系 | 不是单色剪影、不是一团纯色 |
| 2 | 系统缩放分别设为 125% / 150% / 200% 各观察一次 | 图标边缘清晰、可辨认 | 高分屏下不糊边（`tray-win@2x.png` 生效的直观证据） |
