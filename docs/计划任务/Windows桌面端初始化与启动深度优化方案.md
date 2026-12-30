# Windows 桌面端初始化与启动深度优化方案

> **状态**：W1–W5 已实施（2026-12-30，代码与文档已落地；已通过 `win-unpacked` 打包冒烟与定向单测，待 NSIS 安装包真机复测与前后指标对比）
> **前置文档**：[桌面启动加速与安装期预热方案](桌面启动加速与安装期预热方案.md)（P0–P3 已落地，解决了 60 秒误报超时、僵尸进程、技能播种阻塞 `lifespan` 与 Scheme A 预装）  
> **关联长期文档**：[桌面版（Electron 壳）· 长期文档](../说明/desktop.md)  
> **核心目标**：根治 Windows 端「安装解压/收尾慢、装完首启极慢、每次启动都要干等 20+ 秒」的结构性问题，使安装收尾预热从 ~21.6 秒降至 **< 1 秒**，普通 Windows 机器冷启动压至 **3–6 秒**（机械盘显著改善），远程模式实现 **秒开**。

---

## 一、现场实测基线与根因账单

以下数据采集自真实 Windows 客户机（C 盘 SSD + D 盘 WDC 机械硬盘，Windows Defender 实时防护开启，Coda 安装于 `D:\software\coda`，数据目录 `D:\coda_data`，版本 V0.1.19 → V0.1.20，Scheme A 均正常命中、**未触发 pip**）：

### 1.1 实测耗时分布

| 阶段 | 日志来源 | 实测总耗时 | 关键分段耗时 |
| --- | --- | --- | --- |
| **安装收尾预热** | `prewarm.log`（V0.1.20） | **21.6 秒**（不含 NSIS 解压 ~9,370 个小文件） | `bootstrap` 拷贝 929 文件 / 55.6 MB：**16.6s**；`compileall`：**4.9s** |
| **安装后首次启动** | `startup.log` + `backend.log`（V0.1.20） | **60.6 秒** | Electron 壳：**0.23s**；**Python 启动 + import 834 模块：~53.1s**；`lifespan` 预初始化：**1.69s**；**`yield` 后到端口开放：~4.5s** |
| **日常冷启动** | `startup.last.log` + `backend.log`（V0.1.19） | **26.5 秒** | Electron 壳：**0.60s**；**Python 启动 + import 834 模块：~22.4s**；`lifespan` 预初始化：**0.80s**；**`yield` 后到端口开放：~2.1s** |
| **热缓存纯 import 基准** | `python -X importtime -c "import uvicorn, app.main"` | **12.7 秒** | 导入 834 个模块（stdlib 208、site-packages 394、app 140、`.pyd`/`.dll` 29） |

### 1.2 安装产物盘点（`resources/`）

| 目录 | 实测文件数 | 实测体积 | 暴露的工程问题 |
| --- | --- | --- | --- |
| `python-runtime/python` | **6,414** | 188.4 MB | ① 瘦身脚本路径按 POSIX 写死，Windows 几乎全漏（`tcl/` 1,265 文件、`Lib\idlelib`/`lib2to3`/`distutils`/`tkinter`/`turtledemo`、`include/` 190 文件、`DLLs/*.pdb` 调试符号数十 MB 全在）；② 几千零散 `.py`/`.pyc` 放大 NTFS 寻道与 Defender 扫描；③ `greenlet/tests` 带入 121 个测试文件 |
| `python-runtime/wheelhouse` | 30 | 9.8 MB | 保留（方案 C 离线兜底） |
| `node-runtime` | **1,995** | 102.4 MB | `fetch-node.mjs` 瘦身路径写 `lib/node_modules/npm`，Windows 实际是 `node_modules/npm`，npm 文档未裁剪 |
| `app-backend` | **929** | 55.6 MB | 其中 `frontend/dist/characters` 占 **572 文件 / 48.9 MB**；桌面端已不走 `os.execv` 自更新，却仍在每次安装时整份同步拷贝到 `%APPDATA%\Coda\releases\<版本>`，且旧版本从不清理（已堆积 6 份 ~330 MB） |

### 1.3 根因汇总

1. **大量零散小文件 × Windows NTFS + Defender**：每次拉起后端需要打开数百个 `.py`/`.pyc`/`.pyd`/`.dll`，安装期 NSIS 要解压近万个小文件。
2. **`lifespan` 在 `yield` 前启动的 8 个后台任务反向阻塞 Uvicorn 就绪**：`yield` 后事件循环立即调度这些任务，实测仅 `model_catalog.refresh_from_network()` 中的 `httpx.AsyncClient()` 初始化（加载 Windows 系统证书库）就同步卡主线程 **~1.5 秒**，叠加上 `availability_service.scheduler()` 首行同步 `from . import provisioning` 与 SQLite 争抢，拖慢 `/api/health` 就绪 **2.1s～4.5s**。
3. **废弃的 `releases/` 物化拷贝 + 安装期现场编译**：桌面端已统一走 `electron-updater` 整包更新，不再需要把 `app-backend` 复制到 `userData/releases/` 和维护 `current` junction，也不该在安装结束阶段跑 `compileall`。
4. **Windows 瘦身脚本路径 Bug**：`fetch-python.mjs` 和 `fetch-node.mjs` 只写了 POSIX 布局路径，Windows 产物白白多出 ~1,600+ 无用文件与几十 MB `.pdb` 调试符号。
5. **桌面体验与细节缺陷**：
   - 远程模式被本机后端启动流程阻塞（必须等本机 25～60s 就绪才加载远端 UI）；
   - 缺少「开机自启（后台静默驻留托盘）」开关；
   - `desktop/src/main/backend.ts` 漏传 `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`，Windows 上 `backend.log` 中文乱码；
   - `backend/app/backup.py` 未配置 WebDAV 地址时仍每 60 秒触发配置备份并输出 `WARNING`，导致 `backend.log` 持续刷屏膨胀。

---

## 二、硬性约束与不破坏的契约（执行前必读）

执行代理在实施任何批次时，必须严格遵守以下红线（见 `AGENTS.md` 与 `docs/说明/desktop.md`）：

1. **物理隔离**：`desktop/` 不 import 主项目代码，不进 `scripts/test.sh`；前端与后端改动必须通过 `bash scripts/test.sh`（后端 `pytest` + 前端 `tsc --noEmit`）以及前端 `npm run build`；`desktop/` 改动必须通过 `cd desktop && npm run typecheck && npm run compile`。
2. **保留 Docker / 网页端托管自更新**：绝不删除或破坏 `backend/app/selfupdate.py` 的 `releases/<版本> + current + os.execv` 机制；本方案取消 `releases/` 拷贝**仅针对桌面打包态（Electron）**。
3. **保留 Python 运行时方案 A + 方案 C 兜底**：
   - 严禁删除 `ensurepip`、`pip`、`setuptools`、`Lib/venv/`、`wheelhouse/`；
   - CI 冒烟断言（`.github/workflows/desktop.yml`）必须继续通过：`startup.log` 含 `runtime done mode=bundled`、无 `userData/python/venv`、无 `userData/install.log`。
4. **保留既有单测契约**：`backend/tests/test_backup.py` 直接调用 `backup._due(cfg, ...)` 且测试夹具不填 `base_url`；**修复备份刷屏必须在 `scheduler()` 中拦截空 `base_url`，严禁改动 `_due()` 行为**。
5. **安全删除 Windows Junction 铁律**：清理历史 `%APPDATA%\Coda\releases/` 时，必须先用 `bootstrap.ts` 现有的 `removePointer` 摘除 `current` junction，严禁直接对可能含 junction 的目录做递归删除。
6. **文案与注释规范**：所有新增界面文案、代码注释、docstring 一律使用中文；禁止静默 `except Exception: pass`；不新增不必要的第三方依赖。

---

## 三、分批次任务总览

| 批次 | 主题 | 风险 | 独立可交付价值 |
| --- | --- | --- | --- |
| **W1** | Windows 瘦身修复 + `yield` 后阻塞消除 + 日志乱码与备份刷屏修复 | 低 | 安装包立减 ~1,600+ 文件与几十 MB `.pdb`；每次启动立省 2–4.5s；日志恢复可读 |
| **W2** | 桌面端直跑只读 `app-backend` + 构建期预编译 `.pyc` + 移除安装期 `prewarm` 阻塞 + 清理旧 `releases/` | 中 | 安装收尾等待 21.6s → **0s**；消除 55.6 MB 重复拷贝；自动释放用户 C 盘历史副本 |
| **W3** | Windows 内嵌 Python 运行时 Zip 打包（`python311.zip` + `_coda_deps.zip`） | 中 | 消除数千零散小文件 I/O，显著压低冷启动与 Defender 扫描耗时 |
| **W4** | 后端启动路径减负与可观测性补强 | 低 | 启动拆分为 `import` 与 `lifespan` 两段精确计时；桌面模式关闭无用 OpenAPI 文档生成 |
| **W5** | 桌面端体感优化（远程模式先开不等待本机 + 开机静默启动到托盘） | 低 | 远程模式秒开；本机模式支持开机静默驻留托盘、日常秒唤窗口 |

---

## 四、批次详细设计

### 批次 W1：低风险高收益止血

#### T1.1 修复 `desktop/scripts/fetch-python.mjs` 的 Windows 瘦身路径并清理 `.pdb`

- **文件**：`desktop/scripts/fetch-python.mjs`、`desktop/scripts/prepare-python-deps.mjs`
- **现状缺陷**：`trimPythonRuntime(pythonRoot)` 全部使用 `lib/python3.11/...` 与 `lib/tcl8.6` 等 POSIX 路径，在 `win-x64`（目录布局为 `Lib/...`、`tcl/`、`DLLs/`）下命中数为 0；且未清理 `DLLs/*.pdb`、根/子目录 `*.pdb`、`include/`、`libs/` 及 `tcl86t.dll`/`tk86t.dll`/`_tkinter.pyd`。
- **改动要求**：
  1. 在 `trimPythonRuntime(pythonRoot, isWin)` 中按平台构造待删清单：
     - **Windows（`isWin === true`）**：
       - 目录：`tcl`、`include`、`libs`、`Lib/tkinter`、`Lib/idlelib`、`Lib/turtledemo`、`Lib/pydoc_data`、`Lib/lib2to3`、`Lib/distutils`、`Lib/test`、`Lib/unittest/test`、`Lib/ctypes/test`、`Lib/sqlite3/test`、`Lib/email/test`、`Lib/json/test`
       - 文件：`DLLs/tcl86t.dll`、`DLLs/tk86t.dll`、`DLLs/_tkinter.pyd`（⚠️ **不可删 `zlib1.dll` / `libcrypto` / `libssl` / `sqlite3` / `libffi` 等运行期 DLL，只删确定属于 Tk 的 `tcl*.dll` / `tk*.dll` / `_tkinter.pyd`**）
       - 递归删除整个 `pythonRoot` 下所有 `*.pdb` 调试符号文件（统计删除个数与释放 MB 数并打印日志）。
     - **POSIX（`isWin === false`）**：保留现有全部删除项，补充 `lib/python3.11/test`、`include`（如果存在）。
  2. **保留清单硬校验**：严禁删除 `Lib/ensurepip`、`Lib/venv`、`Lib/site-packages`、`Scripts`、`python311.dll`、`vcruntime*.dll`。
  3. 在 `desktop/scripts/prepare-python-deps.mjs` 安装完依赖后，顺带清理已知只包含单测的子目录：`site-packages/greenlet/tests`（如果存在）。

#### T1.2 修复 `desktop/scripts/fetch-node.mjs` 的 Windows 瘦身路径

- **文件**：`desktop/scripts/fetch-node.mjs`
- **现状缺陷**：`trimNodeRuntime(dir)` 写死 `path.join(dir, 'lib', 'node_modules', 'npm')`，Windows 官方 zip 解压后位于 `path.join(dir, 'node_modules', 'npm')`。
- **改动要求**：
  - 同时兼容两种路径：`const npmRoots = [path.join(dir, 'lib', 'node_modules', 'npm'), path.join(dir, 'node_modules', 'npm')]`（`corepack` 同理）；
  - 删除 `docs`、`man`、`CHANGELOG.md`、`README.md`、`tap-snapshots`（如存在）；保留 npm 本体与 `node_modules` 运行代码，并打印实际剔除数量与释放体积。

#### T1.3 消除 `backend/app/main.py` 在 `yield` 后阻塞端口就绪的问题

- **文件**：`backend/app/main.py`、`backend/app/model_catalog.py`、`backend/app/runtime/availability.py`
- **根因**：`lifespan` 在 `yield` 前一口气创建 8 个后台任务，事件循环在 Uvicorn 真正绑定监听前即开始推进这些协程；其中 `model_catalog.refresh_from_network()` 同步执行 `httpx.AsyncClient()`（Windows 证书加载阻塞 ~1.5s），`availability.scheduler()` 首行同步 `from . import provisioning`，导致 `Uvicorn running` 和首包 `/api/health` 被拖慢 2.1s～4.5s。
- **改动要求**：
  1. **延迟拉起非关键后台任务**（`backend/app/main.py`）：
     - 在 `lifespan` 中定义一个轻量协调协程 `_start_deferred_tasks(...)`：先 `await asyncio.sleep(0.5)` 让事件循环优先完成 Uvicorn `Application startup complete` 与端口监听（让首包 `/api/health` 立即 200 返回），然后再拉起原本在 `yield` 前创建的后台任务（`warmup`、`availability`、`model_catalog`、`memory_settings`、`im`、`backup`、`agent_memory`、`device`），并把创建的任务句柄统一收拢进一个列表，在 `finally` 中按原有语义取消并 `await` 清理。
     - **注意测试兼容**：检查 `backend/tests/` 是否有测试依赖 `lifespan` 启动后立即存在某个后台任务副作用（如有则调整延迟或保证 `finally` 取消安全、不抛未捕获异常）。
  2. **避免 `httpx.AsyncClient()` 阻塞事件循环**（`backend/app/model_catalog.py`）：
     - `refresh_from_network()` 中创建 `ssl.create_default_context()`（或构造 `httpx.AsyncClient` 所需的 `ssl_context`）通过 `await asyncio.to_thread(ssl.create_default_context)` 在工作线程完成，再传入 `httpx.AsyncClient(verify=ssl_ctx, ...)`，彻底消除 Windows 加载系统证书库时冻住事件循环 ~1.5 秒的问题。
  3. **取消 `availability.scheduler()` 首帧同步 import**（`backend/app/runtime/availability.py`）：
     - `scheduler()` 启动时先 `await asyncio.sleep(1.0)` 再执行 `from . import provisioning` 与 `await refresh(only_stale=True)`，避免与首屏请求及 Uvicorn 启动争抢主线程与 SQLite。

#### T1.4 修复 Windows 后端日志中文乱码

- **文件**：`desktop/src/main/backend.ts`
- **现状缺陷**：`spawnBackend` 的 `env` 没设置 `PYTHONUTF8` 与 `PYTHONIOENCODING`（只在 `pythonRuntime.ts` 的 `pipEnv` 里设了），但 `backend.ts` 用 `child.stdout.setEncoding('utf8')` 解码，Windows 默认 GBK 输出直接全成乱码。
- **改动要求**：在 `spawnBackend` 传入子进程的 `env` 中增加：
  ```ts
  PYTHONUTF8: '1',
  PYTHONIOENCODING: 'utf-8',
  ```

#### T1.5 修复未配置 WebDAV 时定时备份每分钟刷屏

- **文件**：`backend/app/backup.py`、`backend/tests/test_backup.py`
- **现状缺陷**：`BackupConfig.backup_config_enabled` 默认为 `True`、`base_url` 默认为空串 `""`。`scheduler()` 每 60 秒轮询时，`_due()` 对空 `base_url` 也返回 `True`，导致每分钟触发一次 `_scheduled_backup("config")` 并记一条失败 `WARNING` 与失败 `BackupRun` 行，不断污染 `backend.log` 和数据库。
- **改动要求**：
  1. 在 `backend/app/backup.py` 的 `scheduler()` 循环中，读取 `cfg = await load_config(session)` 后增加守卫：
     ```python
     if not (cfg.base_url or "").strip():
         await asyncio.sleep(SCHEDULER_TICK_SECONDS)
         continue
     ```
     **绝对不要修改 `_due()` 的判断条件**，以保持 `test_backup.py` 中 `test_due_*` 单测语义完全不变。
  2. 在 `backend/tests/test_backup.py` 中补一条单测：验证 `base_url` 为空时，调度器检查轮次不会调用 `run_backup` 也不会写入失败日志/记录。

---

### 批次 W2：消除桌面端冗余拷贝与安装期预热阻塞

> **设计判断**：桌面端唯一更新通道是 `electron-updater`（下载完整安装包），后端 `coda.tar.gz` + `os.execv` 自更新仅服务 Docker / 网页版（见 `docs/说明/desktop.md` §2）。桌面端再把 55.6 MB / 929 文件复制到 `%APPDATA%\Coda\releases\<版本>` 既无业务价值，又是安装末尾 16.6s 卡顿与 C 盘 300+ MB 历史堆积的直接元凶。

#### T2.1 桌面端直接从 `resources/app-backend` 只读运行，并自动清理历史 `releases/`

- **文件**：`desktop/src/main/bootstrap.ts`、`desktop/src/main/paths.ts`、`desktop/src/main/backend.ts`、`desktop/src/main/index.ts`
- **改动要求**：
  1. **`bootstrap.ts`**：
     - 打包态（`app.isPackaged === true`）默认不再拷贝 `bundledBackendDir()` 到 `userData/releases/`，改为校验 `payloadComplete(bundledBackendDir())` 后直接返回 `{ ranDir: bundledBackendDir(), firstBoot: false }`（保留回滚开关 `CODA_LEGACY_RELEASES_BOOTSTRAP=1`：置 1 时走原有物化逻辑）。
     - 新增辅助函数 `cleanupLegacyReleases(): void`（异步或延迟执行，**不阻塞启动**，且失败只记日志不抛错）：
       - 检查 `releasesDir()` 是否存在；若存在：
         1. 先用现有的 `removePointer(path.join(releases, 'current'))` 和 `removePointer(path.join(releases, '.current.tmp'))` 安全摘除目录联接/软链；
         2. 仅删除符合 `/^V[\d.]+$/` 命名规则的历史版本子目录（不动任何用户可能手动放进去的其他文件）；
         3. 若 `releases/` 为空则一并删除，并在 `startup.log` 记录清理的版本数。
       - ⚠️ 当设置了 `CODA_LEGACY_RELEASES_BOOTSTRAP=1` 时禁止执行清理。
  2. **确认运行目录只读安全**：
     - `backend/app/main.py` 的 `FRONTEND_DIST` 与 `backend/app/builtin_mcp.py` 的 `_ROOT` 均基于 `Path(__file__).resolve().parent.parent.parent` 推导，直跑 `resources/app-backend` 天然指向 `resources/app-backend/frontend/dist` 与 `resources/app-backend/scripts/mcp`，**无需修改后端路径逻辑**。
     - `desktop/src/main/backend.ts`：在打包态下，若检测到 `backend/app/__pycache__` 已预编译就绪（见 T2.2），向后端子进程注入 `PYTHONDONTWRITEBYTECODE: '1'`，彻底避免运行期往安装目录写 `.pyc`（在权限受限目录或杀软严格拦截下更稳）。
  3. **`paths.ts`**：`ensureLayout()` 不再强制创建 `releasesDir()`（仅当 `CODA_LEGACY_RELEASES_BOOTSTRAP=1` 时创建）。
  4. **`index.ts`**：在 `startup complete` 之后（主界面已加载，不占启动关键路径）用 `setTimeout(() => cleanupLegacyReleases(), 5_000)` 清理历史 `releases/`；移除对 `watchBackendRestart` 无意义依赖前先核对：保留 `watchBackendRestart` 不会出错，或者在非 legacy 模式下跳过无意义的每 10 秒轮询 `/api/health`（减少后台噪声请求！推荐直接跳过，仅在 `CODA_LEGACY_RELEASES_BOOTSTRAP=1` 时开启）。

#### T2.2 构建期预编译后端字节码（取代安装期 `compileall`）

- **文件**：
  - 新增 `desktop/scripts/precompile-backend.cjs`
  - 修改 `desktop/scripts/pack-after-hooks.cjs`
  - 修改 `desktop/build/installer-branding.nsh`
  - 修改 `desktop/src/main/index.ts`
- **关键防坑设计**：
  - `electron-builder.yml` 对 `../backend` 配置了 `"!**/__pycache__/**"` 与 `"!**/*.py[cod]"`，因此不能在仓库 `backend/` 里预编译（既污染源码树又会被 filter 过滤掉）。
  - 必须在 **`afterPack` 阶段**对已经落盘到 `context.appOutDir/resources/app-backend/` 的副本进行编译，并串在 `pack-after-hooks.cjs` 的 **`trimRuntimes` 之后、`signRuntimes` 之前**（确保 macOS 签名时文件已定型）。
  - **必须使用 `--invalidation-mode unchecked-hash`（或 `checked-hash`）**：NSIS 安装解压时会重写文件 mtime，如果使用默认的 timestamp 模式，Python 启动时会认为 `.pyc` 过期而全部重编！推荐 **`--invalidation-mode checked-hash`**（校验源码哈希而非时间戳，既免疫 NSIS 解压改 mtime，又在万一源码被改动时能正确失效）。
- **改动要求**：
  1. 新增 `desktop/scripts/precompile-backend.cjs`：
     - 根据平台定位用于编译的 Python 3.11 解释器：
       - Windows：`path.join(resourcesDir, 'python-runtime', 'python', 'python.exe')`
       - macOS / Linux：优先使用宿主可执行架构对应的 `resources/python-runtime/python/bin/python3.11`；在 macOS `arm64` runner 打包 `x64` 目标（跨架构）时，改用 `desktop/build/python-runtime/arm64/python/bin/python3.11`（CPython 3.11 的 `.pyc` 字节码格式与 CPU 架构无关，同为 3.11 即可通用）。
     - 对 `resources/app-backend/backend` 与 `resources/app-backend/scripts/mcp` 执行：
       ```text
       python -m compileall -q --invalidation-mode checked-hash <backend> <scripts/mcp>
       ```
     - 校验退出码必须为 0，否则抛错中断打包（铁律 11）。
  2. 在 `desktop/scripts/pack-after-hooks.cjs` 中按顺序串联：`trimRuntimes` → `precompileBackend` → `signRuntimes`。
  3. 修改 `desktop/build/installer-branding.nsh`：
     - 移除 `customInstall` 末尾耗时 ~21.6s 的 `ExecWait '"$INSTDIR\${PRODUCT_FILENAME}.exe" --prewarm'` 阻塞调用（静态物化与字节码预编译均已彻底消失或前移到构建期，安装器不再需要拉起 Electron 预热）。
     - `index.ts` 中的 `--prewarm` 分支可保留为轻量自检（仅校验布局与方案 A，不再拷贝也不再 `compileall`），避免外部脚本调用时报错。

---

### 批次 W3：Windows 内嵌 Python 运行时 Zip 打包（消除零散小文件 I/O）

> **为什么这是 Windows 核心提速项**：本机实测 `python-runtime/python` 有 **6,414 个文件**，冷启动加载 **208 个 stdlib 模块 + 394 个 site-packages 模块**。Windows NTFS 打开单文件开销远高于 Linux，且 Windows Defender 对未签名目录的新/冷 `.pyc` 逐个做实时扫描。把纯 Python 模块合并成 2 个 `ZIP_STORED` 归档文件（`python311.zip` + `_coda_deps.zip`），可将文件打开次数与扫描对象压低一个数量级，且完全使用 CPython 官方原生 `zipimport` 机制（与 python.org Windows Embeddable Package 同源）。

#### T3.1 标准库打包进 `python311.zip`（`win-x64`）

- **文件**：
  - 新增 `desktop/scripts/zip-python-runtime.py`（由 `prepare-python-deps.mjs` 调用目标 `python.exe` 执行，直接利用 CPython 自身的 `py_compile` + `zipfile` 保证 `.pyc` magic 与版本 100% 一致）
  - 修改 `desktop/scripts/prepare-python-deps.mjs`
- **关键技术细节**：
  - 已验证 `python-build-standalone` Windows 版的默认 `sys.path` 第 0 项就是 `<pythonRoot>\python311.zip`（**无需创建 `python311._pth`**，保留 `site.py` 和 `Lib/site-packages` 的默认发现机制）。
  - `zipimport` 要求归档内路径为规范模块路径（例如 `os.pyc`、`json/__init__.pyc`、`encodings/utf_8.pyc`），**不是** `__pycache__/os.cpython-311.pyc`！
  - 压缩方式必须使用 **`zipfile.ZIP_STORED`（不压缩）**：运行期导入零 CPU 解压开销；NSIS 打包阶段用 LZMA 统一压缩安装包，安装包体积不会变大反而更紧凑。
  - 编译参数使用 `invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH`（或在 zip 内时间戳不敏感，使用固定确定性时间戳 `1980-01-01` 还能保证构建可复现，利于 `.blockmap` 差分更新！）。
  - **严禁打包进 `python311.zip` 的 `Lib/` 子目录（必须留在磁盘）**：
    - `site-packages/`（含 `.pyd` 与 `.dist-info`）
    - `venv/`（含 `scripts/nt/python.exe` 等二进制 launcher，创建 venv 时需要直接从磁盘复制）
    - `ensurepip/`（含 `_bundled/*.whl`，Scheme C 兜底建 venv 需要）
    - 任何含 `.pyd` / `.dll` / `.exe` 或非 `.py`/`.pyc` 运行期数据文件的目录（脚本自动扫描判定，只要目录内存在此类文件，整个顶层包保留在磁盘不入 zip）。
  - 打包校验：把 stdlib 写入 `python311.zip` 并删除已入包的原始 `.py`/`.pyc`/空目录后，立刻用 `targetPython -I -c "import encodings, asyncio, ssl, sqlite3, json, urllib.request, logging, zoneinfo"` 自检。

#### T3.2 纯 Python 第三方依赖打包进 `Lib/site-packages/_coda_deps.zip` + `_coda_deps.pth`（`win-x64`）

- **文件**：`desktop/scripts/zip-python-runtime.py`、`desktop/scripts/prepare-python-deps.mjs`、`desktop/scripts/check-runtimes.mjs`、`desktop/src/main/index.ts`
- **打包白/黑名单规则**（脚本自动检测 + 显式保护列表双保险）：
  - **绝对保留在 `site-packages/` 磁盘（不入 zip）**：
    1. 所有 `*.dist-info` / `*.egg-info` 目录（确保 `importlib.metadata.version()` / `packages_distributions()` 100% 正常）；
    2. 显式保护包：`pip`、`setuptools`、`pkg_resources`、`_distutils_hack`、`wheel`、`certifi`（含 `cacert.pem`）、`distutils-precedence.pth`、`__pycache__`；
    3. 自动检测：任何顶层包/模块目录内只要包含 `.pyd` / `.dll` / `.so` / `.pem` / `.crt` / `.key` / `.json` / `.toml` / `.yaml` / `.txt` / `.bin` / `.dat`（即除 `.py` / `.pyc` / `.pyi` / `py.typed` 以外的任意文件），**整包保留在磁盘**！（本机实测 `cryptography`、`greenlet`、`httptools`、`pydantic_core`、`sqlalchemy`、`watchfiles`、`websockets`、`yaml`、`_cffi_backend` 会被自动保留在磁盘，而 `fastapi`、`starlette`、`pydantic`、`sqlmodel`、`httpx`、`httpcore`、`h11`、`anyio`、`sniffio`、`uvicorn`、`click`、`idna`、`dotenv`、`aiosqlite`、`typing_extensions`、`annotated_types`、`pydantic_settings`、`segno`、`colorama`、`pycparser` 等纯 Python 包会被打包进 `_coda_deps.zip`）。
  - 在 `Lib/site-packages/` 写入 `_coda_deps.pth`，内容为单行 `_coda_deps.zip`。
  - **回滚开关**：环境变量 `CODA_SKIP_PY_ZIP=1` 时跳过 T3.1 与 T3.2，恢复为散文件布局。
- **同步更新运行时校验（关键，否则 `check-runtimes.mjs` 会误报红）**：
  1. `desktop/scripts/check-runtimes.mjs`：
     - 原逻辑用 `fs.existsSync(path.join(sitePackages, name))` 检查 `fastapi` 等 8 个包；打进 `_coda_deps.zip` 后，磁盘上不再有 `site-packages/fastapi` 目录！
     - 改为：
       - 对于原生平台（例如 Windows runner 检查 `win-x64`），直接执行 `execFileSync(targetPython, ['-c', 'import fastapi, uvicorn, starlette, sqlalchemy, aiosqlite, pydantic, pydantic_core, httpx, cryptography, yaml, websockets, segno'])`（带 `PYTHONNOUSERSITE: '1', PYTHONHOME: '', PYTHONPATH: ''`）——真实验证导入链路（包含 `python311.zip` 和 `_coda_deps.zip`）！
       - 对于跨架构目标（如 mac arm64 runner 检查 `mac-x64`），仍走目录存在性检查（或同时检查 `_coda_deps.zip` 目录项）。
  2. `desktop/src/main/index.ts` 中的 `checkSchemeA`：
     - 若 `site-packages/_coda_deps.zip` 存在，则不要求 `fastapi`/`uvicorn` 等纯 Python 包以散目录形式存在于 `site-packages/`（或仅校验解释器 + 指纹 + `pydantic_core` / `_coda_deps.zip` 存在）。
  3. **Scheme C（`venv` 兜底）兼容性验证**：
     - 当 `python311.zip` 打包完成后，手工验证用该 `python.exe -m venv <tmp>` 能正常建 venv 并调用 `pip --version`，确保兜底路径不断裂。

---

### 批次 W4：后端启动路径减负与精细埋点

#### T4.1 增加 `import` 与 `lifespan` 分段启动计时

- **文件**：`desktop/src/main/backend.ts`、`backend/app/main.py`
- **改动要求**：
  - `backend.ts` 在 `spawnBackend` 传入 `CODA_SPAWN_TS_MS: String(Date.now())`；
  - `backend/app/main.py` 模块底部（`app.include_router(api_router)` 之后）读取 `CODA_SPAWN_TS_MS`（如有），打印一行：
    `logger.info("后端模块加载完成（距 spawn %.2fs）", elapsed)`
  - 以后 `backend.log` 里可以直接看到三段精确耗时：`spawn → 模块加载完成`、`lifespan yield 前初始化`、`yield → /api/health 首包`，排查任何客户机慢启动不再盲猜。

#### T4.2 桌面本机模式默认关闭 OpenAPI 文档端点

- **文件**：`backend/app/settings.py`、`backend/app/main.py`
- **改动要求**：
  - 在 `Settings` 新增可选开关 `enable_openapi: bool | None = None`（环境变量 `CODA_ENABLE_OPENAPI`）。
  - 在 `main.py` 构造 `FastAPI(...)` 时：
    - 当 `enable_openapi` 显式设置时服从该值；
    - 否则当 `desktop_local` 为真时关闭 `docs_url=None, redoc_url=None, openapi_url=None`，网页/Docker/开发模式保持默认开启。
  - 说明：此项减少桌面模式不必要的路由注册与暴露面，不影响任何 `/api/*` 业务接口或既有测试（测试默认 `desktop_local=False`）。

#### T4.3 后端依赖侧清理评估（保守，不破依赖）

- 现状：`uvicorn[standard]==0.34.0` 自动引入 `watchfiles`（仅 `--reload` 开发模式使用），导入阶段顺带加载了 5 个模块。
- 处理原则：不擅自改写 `backend/requirements.txt` 破坏 Docker/开发机 `--reload` 体验；如果需要在 `desktop/src/main/backend.ts` 显式优化 uvicorn 启动参数，可保持现有命令不变，仅确认未误传 `--reload`。

---

### 批次 W5：Windows 桌面端交互体感优化

#### T5.1 远程模式优先加载远端 UI，不等待本机后端就绪

- **文件**：`desktop/src/main/index.ts`
- **现状缺陷**：用户配置了远程 Coda 设备后，下次打开桌面端仍必须先苦等本机 Python 后端 25～60 秒通过 `/api/health`，才会调用 `restoreActiveProfile()` 加载远端 UI。
- **改动要求**：
  1. 在 `main()` 中完成 `ensureLayout()` 与端口探测后，先检查是否有已保存的激活远程配置（调用 `restoreActiveProfile()`，超时控制在 2–3 秒内，避免远端离线时久等）：
     - **若远端可达**：
       - 立即设置 `activeProfile = restored`，调用 `createTray()` 与 `await loadRemoteApp(restored)`，**用户 1–2 秒内直接进入远端界面**；
       - 同时将本机后端的启动链路（`ensurePythonRuntime → spawnBackend → waitForHealth`）封装为 `localBackendReadyPromise`，在后台异步执行（不阻塞远端页面交互）。
     - **若无远程配置或远端不可达**：维持原有本机启动流程，显示启动页直到本机后端就绪。
  2. **关键边界修复（必须同步改）**：
     - `isAllowedNavigation(url)` 目前首行是 `if (!backendPort) return false;`——远程优先加载时 `backendPort` 可能还未就绪，必须改为**先判断当前激活的远程 origin，命中即放行**，再判断本机 `backendPort`！
     - `switchToLocal()` / `openConnectionManager()`：若点击时本机后端仍在后台启动中，先切回启动页（或提示「正在等待本机服务就绪…」）并 `await localBackendReadyPromise`，就绪后再加载 `localAppUrl()` / `/connect`；若后台本机启动失败，在切换回本机时弹出明确的失败提示，不影响用户继续使用远程模式。
     - `smokeMode` 下永远走本机启动路径，不受远程配置影响。

#### T5.2 新增「开机自启（后台静默驻留托盘）」功能

- **文件**：
  - 桌面主进程：`desktop/src/main/index.ts`
  - Preload：`desktop/src/preload/index.ts`
  - 前端：`frontend/src/lib/types.ts`、`frontend/src/lib/desktop.ts`、`frontend/src/components/DesktopSettingsPanel.tsx`
- **改动要求**：
  1. **启动参数与窗口可见性（`desktop/src/main/index.ts`）**：
     - 识别静默启动标志：`const startHidden = !smokeMode && (process.argv.includes('--hidden') || (process.platform === 'darwin' && Boolean(app.getLoginItemSettings().wasOpenedAsHidden)));`
     - `createWindow()` 中 `mainWindow.once('ready-to-show', ...)`：当 `startHidden` 为真时**不调用 `mainWindow.show()`**（后端照常启动、就绪后创建托盘并后台加载页面）；用户之后单击托盘图标或双击桌面快捷方式（触发 `second-instance`）时，`showMainWindow()` 瞬间把已就绪的主窗口弹出到前台。
     - **异常兜底**：若静默启动过程中后端启动失败，弹窗报错仍正常弹出（不能静默死掉让用户无从察觉）。
  2. **IPC（仅本机页面可访问，`isTrustedLocalSender` 校验）**：
     - `desktop-autostart:get`：返回 `{ supported: boolean; enabled: boolean }`。
       - 仅 `app.isPackaged && (process.platform === 'win32' || process.platform === 'darwin')` 时 `supported = true`（开发模式禁止把 `electron.exe` 注册进系统自启）。
       - 读取 `app.getLoginItemSettings({ args: ['--hidden'] }).openAtLogin`（Windows 需传入匹配 `args` 或读 `openAtLogin`）。
     - `desktop-autostart:set`（入参 `enabled: boolean`）：
       - 校验 `supported`；调用：
         ```ts
         app.setLoginItemSettings({
           openAtLogin: Boolean(enabled),
           ...(process.platform === 'win32' ? { args: ['--hidden'] } : { openAsHidden: true }),
         });
         ```
       - 返回 `{ ok: true, enabled: Boolean(enabled) }`（异常返回 `{ error: string }`）。
  3. **Preload 与前端设置页**：
     - `desktop/src/preload/index.ts`：在 `localPage` 分支暴露 `autoStart: { get, set }`；
     - `frontend/src/lib/types.ts` 新增 `DesktopAutoStartInfo` / `DesktopAutoStartBridge`，`frontend/src/lib/desktop.ts` 新增 `desktopAutoStart()`；
     - `frontend/src/components/DesktopSettingsPanel.tsx`：在「设置 → 桌面」增加「开机自动启动」卡片（展示开关 + 说明文案「开机后自动在后台启动 Coda 并驻留系统托盘，打开主界面无需等待初始化」；`!info.supported` 时置灰并说明仅安装版支持）。

---

## 五、给执行代理（DeepSeek）的实施顺序与自检清单

建议严格按 **W1 → W2 → W3 → W4 → W5** 顺序分批提交，每完成一批必须跑完该批全部验证再进入下一批：

### 5.1 每批验证命令

| 批次 | 必跑命令 | 关键断言 |
| --- | --- | --- |
| **W1** | `bash scripts/test.sh`；`cd desktop && npm run typecheck && npm run compile`；Windows 本地运行 `node desktop/scripts/fetch-python.mjs win-x64 && node desktop/scripts/prepare-python-deps.mjs win-x64 && node desktop/scripts/fetch-node.mjs win-x64` | ① `backend/tests/test_backup.py` 全绿且新增空 `base_url` 测试通过；② `build/python-runtime/x64/python` 下无 `tcl/`、`Lib/idlelib`、`*.pdb`、`greenlet/tests`；③ `build/node-runtime/x64/node_modules/npm/docs` 不存在；④ Windows 下 `backend.log` 中文正常显示无乱码 |
| **W2** | `cd desktop && npm run typecheck && npm run compile && npm run build`（或 `npx electron-builder --win --x64 --dir`）；执行 `CODA_DESKTOP_SMOKE=1` 冒烟 | ① `win-unpacked/resources/app-backend/backend/app/__pycache__` 存在预编译 `.pyc`；② 冒烟通过且 `%APPDATA%\Coda\releases\` 未新建新版本目录；③ 人为放置模拟 `releases/V0.0.1` + `current` junction 后启动，确认 junction 被安全摘除、模拟目录被清理且目标数据无损 |
| **W3** | `cd desktop && node scripts/prepare-python-deps.mjs win-x64 && node scripts/check-runtimes.mjs win-x64`；验证 `python.exe -m venv <tmp>`；执行 `win-unpacked` 冒烟 | ① `python311.zip` 与 `Lib/site-packages/_coda_deps.zip` + `_coda_deps.pth` 均生成；② `python-runtime/python` 总文件数降至 **< 2,500**（原 6,414）；③ `check-runtimes.mjs` 真实 import 校验通过；④ `venv` 创建与 `pip --version` 正常；⑤ `CODA_DESKTOP_SMOKE=1` 冒烟通过（`mode=bundled`、无 `venv`、无 `install.log`） |
| **W4** | `bash scripts/test.sh`；`cd desktop && npm run typecheck && npm run compile` | ① `backend.log` 出现 `后端模块加载完成（距 spawn …s）`；② `CODA_DESKTOP_LOCAL=1` 下 `/docs` 返回 404，常规模式 `/docs` 仍可用 |
| **W5** | `bash scripts/test.sh`；`cd frontend && npm run build`；`cd desktop && npm run typecheck && npm run compile`；Windows 真机手测 | ① `--hidden` 启动不弹窗口、托盘就绪、点击托盘秒显；② 设置页「开机自动启动」开关可正常读写注册表 Run 项；③ 远程模式启动优先进入远端 UI，切回本机衔接正常 |

### 5.2 实机前后对比验收脚本（Windows）

全部批次完成后，在 Windows 机器打包安装并对比记录以下指标（建议附在最终交付报告里）：

1. **文件数对比**：统计安装目录 `resources/` 下 `python-runtime`、`node-runtime`、`app-backend` 文件总数与总大小；
2. **安装末尾耗时**：观察 NSIS 解压后是否立即完成（无 20+ 秒预热卡死）；
3. **启动时间对比**：分别记录「安装后首次启动」与「重启系统/冷缓存日常启动」的 `startup.log`（`startup complete` 总毫秒数）与 `backend.log`（`模块加载完成` + `yield 前初始化` + `Application startup complete`）；
4. **日志健康检查**：运行 5 分钟后检查 `backend.log`：无中文乱码、无 WebDAV 未配置刷屏。

---

## 六、预期收益目标

| 指标 | 优化前（本机实测） | 优化后目标 | 主要贡献批次 |
| --- | --- | --- | --- |
| 安装目录 `resources/` 文件数 | ~9,370 | **≤ 4,000**（Python 运行时 6,414 → < 2,500） | W1 + W3 |
| 安装收尾预热卡顿 | **21.6 秒** | **0 秒** | W2 |
| C 盘 `%APPDATA%\Coda\releases\` 冗余占用 | ~330 MB（持续增长） | **0 MB**（老版本自动清理） | W2 |
| `yield` 后到 `/api/health` 阻塞 | 2.1s～4.5s | **< 0.3s** | W1 |
| 日常冷启动总耗时（SSD / HDD） | 7s / **26.5s** | **≤ 3–4s**（SSD）/ **大幅压降**（HDD） | W1 + W2 + W3 + W4 |
| 安装后首次启动（HDD + Defender） | **60.6 秒** | **大幅压降**（消除 16.6s 拷贝、减少数千文件扫描） | W1 + W2 + W3 |
| 远程模式启动到可用 | 26s～60s（被本机阻塞） | **1–3 秒** | W5 |
| 开机后日常点开主界面 | 26.5 秒 | **< 0.5 秒**（开启静默驻留托盘时） | W5 |

---

## 七、文档同步收尾

所有批次落地并经真机实测验收后，按 `docs/README.md` §7 维护约定同步更新：

1. [docs/说明/desktop.md](../说明/desktop.md)：更新运行形态图（直跑只读 `app-backend`、移除安装期 `prewarm`、补充 `python311.zip` / `_coda_deps.zip` 打包说明、开机静默启动与远程优先加载说明）；
2. [docs/README.md](../README.md)：更新本方案在「计划任务」表中的状态，完全交付后归档移出。
