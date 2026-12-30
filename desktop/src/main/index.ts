/**
 * 主进程入口：应用生命周期 + 窗口/托盘 + 后端编排。
 *
 * 流程（方案 C）：
 *   ready → 选端口 → 初始化 Python 运行时 → spawn 后端 → 健康检查 → 加载页面
 *
 * 窗口策略（桌面版价值点）：关窗 = 隐藏到托盘，后端继续跑
 * → IM 在线、工单协作、生成中的回复都不中断。
 */
import { app, BrowserWindow, Tray, Menu, dialog, ipcMain, shell, nativeTheme } from 'electron';
import { createHash } from 'node:crypto';
import * as fs from 'node:fs';
import * as path from 'node:path';
import { findFreePort, isPortInUse } from './ports';
import { waitForHealth } from './health';
import { spawnBackend, watchBackendRestart, type BackendHandle } from './backend';
import { ensurePythonRuntime } from './pythonRuntime';
import { bootstrapBundledBackend, cleanupLegacyReleases } from './bootstrap';
import {
  ensureLayout,
  dataDir,
  lanAccessEnabled,
  saveLanAccess,
  dataDirSource,
  defaultDataDir,
  prepareDataDir,
  saveDataDir,
  installLogPath,
  backendLogPath,
  startupLogPath,
  startupLastLogPath,
  prewarmLogPath,
  pythonRuntimeDir,
  legacyReleasesBootstrapEnabled,
} from './paths';
import {
  createLocalSessionToken,
  isTrustedAppSender,
  isTrustedLocalSender,
  registerSessionIpc,
} from './session';
import {
  activateProfile,
  connectionState,
  deactivateProfile,
  originOf,
  registerConnectionIpc,
  restoreActiveProfile,
  tokenForOrigin,
  type ConnectionProfile,
} from './connections';
import { lanAddresses } from './network';
import { bundledNodeBinDir, bundledNodeVersion } from './runtimeEnv';
import {
  checkForUpdatesManually,
  disposeAutoUpdate,
  registerUpdateIpc,
  setupAutoUpdate,
} from './updater';

/**
 * CI 冒烟模式（M3）：只跑「运行时 → 后端 → 健康检查」这条链路，不建窗口、不建托盘，
 * 就绪后打印一行标记并按退出码收工。npm 侧（Windows/macOS runner）用它验证安装包，
 * 因此这里刻意不碰任何 GUI 设施，避免无头环境里卡在窗口初始化上。
 */
const smokeMode = process.env.CODA_DESKTOP_SMOKE === '1';

/**
 * 安装期自检模式（保留给外部脚本调用）：NSIS 不再调用它（物化与预编译都已消失或前移到构建期），
 * 这里只做轻量检查：目录布局 + 方案 A，不再拷贝后端、也不 compileall。
 * 不建窗口 / 托盘、不起后端、不初始化数据库、绝不 pip。失败只写 prewarm.log 并退出 1。
 */
const prewarmMode = process.argv.includes('--prewarm');

/**
 * 是否以「后台静默启动」进入（开机自启带 `--hidden`，或 macOS 登录项以隐藏模式打开）。
 * 冒烟模式永远按常规启动，不受登录项设置影响。
 */
function resolveStartHidden(): boolean {
  if (smokeMode) return false;
  if (process.argv.includes('--hidden')) return true;
  if (process.platform === 'darwin') {
    try {
      return Boolean(app.getLoginItemSettings().wasOpenedAsHidden);
    } catch {
      return false;
    }
  }
  return false;
}

// ---- P0：启动阶段跟踪 + 耗时埋点（startup.log） ----

/** 启动阶段标识：失败弹窗按阶段给出可操作的建议（§5.3），日志按阶段落时间戳。 */
type StartupStage =
  | 'layout'    // 目录布局
  | 'bootstrap' // 物化后端代码
  | 'runtime'   // Python 运行时（含 venv / deps 兜底）
  | 'spawn'     // 起后端进程
  | 'health';   // 健康检查

/** 当前阶段（进入即更新）；失败弹窗据此选建议文案。 */
let startupStage: StartupStage = 'layout';

/** 进入某阶段：更新状态 + 打一行埋点。 */
function enterStage(stage: StartupStage): void {
  startupStage = stage;
  logStartupLine(`${stage} …`);
}

/**
 * 启动埋点日志（startup.log，每次启动覆盖写；上一轮轮转成 startup.last.log）。
 *
 * 行格式：`[ISO 时间] 消息`。写失败静默——埋点是观测，绝不能反过来拦住启动。
 */
function logStartupLine(message: string): void {
  try {
    fs.appendFileSync(startupLogPath(), `[${new Date().toISOString()}] ${message}\n`);
  } catch {
    /* userData 不可写等极端情况：埋点失败不影响启动 */
  }
}

/** 带耗时的埋点（计算相对 anchor 的毫秒数）。 */
function logStartupElapsed(message: string, anchor: number): void {
  logStartupLine(`${message} (${Date.now() - anchor}ms)`);
}

/** 新一轮启动：把上一轮 startup.log 轮转成 startup.last.log，自己从空白开始。 */
function rotateStartupLog(): void {
  try {
    const current = startupLogPath();
    if (fs.existsSync(current)) {
      try {
        fs.rmSync(startupLastLogPath());
      } catch {
        /* 旧 last 不存在：正常 */
      }
      fs.renameSync(current, startupLastLogPath());
    }
  } catch {
    /* 轮转失败不拦启动 */
  }
}

/** 启动页进度文案（含秒数回显；P0 的「等待可观测」落点）。 */
function sendProgressStage(message: string): void {
  sendProgress(message);
  logStartupLine(`progress: ${message}`);
}

/** 冒烟模式的总看门狗：卡住也要以非零退出，绝不让 CI 任务挂到超时。 */
const SMOKE_TIMEOUT_MS = 10 * 60 * 1000;

/**
 * 自绘标题栏高度（Windows 的 titleBarOverlay 与注入的 CSS 必须一致）。
 * 默认原生标题栏在深色界面顶上会留一条纯白的系统色条 —— 那正是「不像原生软件」的来源。
 */
const TITLEBAR_HEIGHT = 36;

/** macOS 系统红绿灯的单枚直径（HIG 尺寸），用于把它们垂直居中进标题栏。 */
const TRAFFIC_LIGHT_SIZE = 12;

/** Windows / macOS 使用自绘标题栏；Linux 没有 overlay 支持，保留系统边框。 */
const customTitlebar = process.platform === 'win32' || process.platform === 'darwin';

/**
 * 窗口底色（深 / 浅）：创建窗口与「系统深浅色切换」两处共用，避免同一对色值写两遍。
 * 真实配色以页面里的 `<html data-theme>` 为准，这里只兜住页面加载前的那一帧。
 */
const WINDOW_BG = { dark: '#0f1117', light: '#f4f3fa' } as const;

/** 按当前系统深浅色取窗口底色。 */
function windowBackgroundColor(): string {
  return nativeTheme.shouldUseDarkColors ? WINDOW_BG.dark : WINDOW_BG.light;
}

/** 桌面壳的图标目录（随 files 打进 app.asar）。 */
function iconsDir(): string {
  return path.join(__dirname, '..', 'resources', 'icons');
}

/**
 * 托盘图标：
 *   macOS 用模板图（系统按菜单栏明暗自动着色）；
 *   Windows 用全彩品牌图（系统不做模板着色，单色剪影缩放后辨识度差）；
 *   Linux 保持品牌色剪影。
 *
 * 三种图都由 ``desktop/scripts/gen-icons.py`` 生成并入库，随 ``files: resources/**``
 * 打进 app.asar；``__dirname`` 在 asar 内为 ``<app.asar>/dist-main``，故
 * ``../resources/icons`` 指向包内资源，``fs.existsSync`` 与 ``Tray`` 都能直接读。
 */
function trayIconPath(): string {
  const name =
    process.platform === 'darwin'
      ? 'trayTemplate.png'
      : process.platform === 'win32'
        ? 'tray-win.png'
        : 'tray.png';
  return path.join(iconsDir(), name);
}

/**
 * 给页面注入「桌面外壳」样式与拖拽条（只在 Electron 里执行，浏览器访问完全不受影响）。
 *
 * 为什么给 `.sidebar` / `.main` 分别加内边距、而不是给 `.app-shell` 加 margin：
 * 加 margin 会在顶部留下一条背景色带（侧栏渐变到那里断掉），看起来就是「一条横边」；
 * 改成各自内边距后，两块背景都铺到窗口最上沿，控制按钮浮在应用自己的背景上。
 * 拖拽条本身透明，露出的是页面背景渐变，明暗主题都自动对得上。
 */
function desktopChromeCss(): string {
  return `
body.coda-desktop { overflow: hidden; }
/* 内容**直接铺到窗口边缘**：顶部 36px 靠侧栏 / 主区各自的内边距让出来，
   背景（侧栏渐变、主区径向渐变）一路延伸到顶，不会出现一条横向色带。
   控制按钮浮在这块背景上，看起来就是应用自带的顶栏。 */
body.coda-desktop .sidebar {
  padding-top: calc(18px * var(--sbs) + ${TITLEBAR_HEIGHT}px);
}
body.coda-desktop .main { padding-top: ${TITLEBAR_HEIGHT}px; }
#coda-titlebar {
  position: fixed; top: 0; left: 0; right: 0; height: ${TITLEBAR_HEIGHT}px;
  -webkit-app-region: drag; z-index: 20; background: transparent;
  display: flex; align-items: stretch; justify-content: flex-end;
}
/* 「设备」入口：打开连接管理器（远程模式下也能从这里切回本机） */
.coda-device-btn {
  -webkit-app-region: no-drag; height: 100%; padding: 0 12px; margin-right: 2px;
  border: 0; background: transparent; color: var(--text-dim, #9aa0b0);
  font: inherit; font-size: 12px; cursor: pointer; letter-spacing: 0.02em;
}
.coda-device-btn:hover { background: rgba(255, 255, 255, 0.08); color: var(--text, #e8eaf0); }
/* Windows 自绘窗口按钮：颜色跟随页面主题变量，不再有系统浅色条 */
.coda-win-controls { display: flex; height: 100%; -webkit-app-region: no-drag; }
/* 可交互元素显式 no-drag（防御性声明）：品牌标 / 折叠按钮在 36px 拖拽带之下正常碰不到
   拖拽层，但万一布局变化把它们顶进带里，也不能被拖拽区域吞掉点击。 */
body.coda-desktop .brand-mark,
body.coda-desktop .sidebar-toggle { -webkit-app-region: no-drag; }
.coda-win-controls button {
  width: 46px; height: 100%; border: 0; padding: 0; background: transparent;
  color: var(--text-dim, #9aa0b0); display: grid; place-items: center; cursor: default;
}
.coda-win-controls button:hover { background: rgba(255, 255, 255, 0.08); color: var(--text, #e8eaf0); }
.coda-win-controls button.coda-close:hover { background: #e81123; color: #fff; }
.coda-win-controls svg { pointer-events: none; }
#coda-titlebar.is-maximized .coda-max-icon { display: none; }
#coda-titlebar:not(.is-maximized) .coda-restore-icon { display: none; }

/* macOS 折叠态：红绿灯由系统画在窗口左上角（x=14 起，三个按钮约 52px 宽），
   而折叠栏只有 68px —— 按钮正好顶到右边缘，看起来像溢出了侧栏。
   这里只给 macOS 壳的窄栏补 16px（68 → 84），让红绿灯完整落在侧栏里、右侧还留点余量。
   网页端和 Windows 壳没有系统红绿灯，不受影响。 */
body.coda-mac .app-shell.collapsed { grid-template-columns: 84px 1fr; }
/* 同上，兜住 index.css 里 < 980px 的 CSS 断点：JS 还没把 collapsed 类挂上时，
   窄窗依旧按 68px 渲染，这里同步放宽，避免首屏闪一下红绿灯被压住。 */
@media (max-width: 980px) {
  body.coda-mac .app-shell { grid-template-columns: 84px 1fr; }
}
`;
}

function desktopChromeScript(): string {
  const controls = process.platform === 'win32';
  // 平台标记：macOS 的系统红绿灯嵌在窗口左上角，样式要据此给折叠栏留出宽度。
  const platformClass = process.platform === 'darwin' ? 'coda-mac' : '';
  return `(() => {
  // classList.add 只接受单个 token：把 'coda-desktop coda-mac' 拼成一个字符串传入会在
  // macOS 上抛 InvalidCharacterError，整段脚本当场中断 —— 之前顶部拖不动、logo 压住
  // 红绿灯的根因就是这次抛错把后面 #coda-titlebar 的创建一并吞掉了。两个类必须分开加。
  document.body.classList.add('coda-desktop');
  ${platformClass ? `document.body.classList.add('${platformClass}');` : ''}
  if (document.getElementById('coda-titlebar')) return;
  const bar = document.createElement('div');
  bar.id = 'coda-titlebar';
  bar.setAttribute('aria-hidden', 'true');
  // 「设备」按钮：本机 / 远程两种模式下都能打开连接管理器（远程时也用来切回本机）。
  const deviceButton = document.createElement('button');
  deviceButton.type = 'button';
  deviceButton.className = 'coda-device-btn';
  deviceButton.textContent = '设备';
  deviceButton.title = '连接远程设备 / 切回本机';
  deviceButton.addEventListener('click', () => window.codaDesktop?.connection?.openManager?.());
  bar.appendChild(deviceButton);
  ${controls ? `
  const icons = {
    minimize: '<svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M1 5h8" stroke="currentColor" stroke-width="1"/></svg>',
    maximize: '<svg class="coda-max-icon" width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><rect x="1.5" y="1.5" width="7" height="7" fill="none" stroke="currentColor" stroke-width="1"/></svg><svg class="coda-restore-icon" width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><rect x="1" y="3.5" width="5.5" height="5.5" fill="none" stroke="currentColor" stroke-width="1"/><path d="M3 3.5V1.5h5.5V7" fill="none" stroke="currentColor" stroke-width="1"/></svg>',
    close: '<svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M1 1l8 8M9 1l-8 8" stroke="currentColor" stroke-width="1"/></svg>',
  };
  const box = document.createElement('div');
  box.className = 'coda-win-controls';
  for (const action of ['minimize', 'toggle-maximize', 'close']) {
    const button = document.createElement('button');
    button.type = 'button';
    if (action === 'close') button.className = 'coda-close';
    button.innerHTML = icons[action === 'toggle-maximize' ? 'maximize' : action];
    button.addEventListener('click', () => window.codaDesktop?.window?.run?.(action));
    box.appendChild(button);
  }
  bar.appendChild(box);
  window.codaDesktop?.window?.onMaximized?.((maximized) => {
    bar.classList.toggle('is-maximized', Boolean(maximized));
  });
  ` : ''}
  document.body.appendChild(bar);
})();`;
}

/** `child` 是否等于 `parent` 或位于其内部（用于拒绝「目录选进自己里面」）。 */
function isSameOrInside(parent: string, child: string): boolean {
  const rel = path.relative(path.resolve(parent), path.resolve(child));
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
}

/** 把旧数据目录的**内容**复制进一个已存在且为空的目录。 */
async function copyDirContents(source: string, target: string): Promise<void> {
  for (const entry of fs.readdirSync(source)) {
    await fs.promises.cp(path.join(source, entry), path.join(target, entry), {
      recursive: true,
      force: false,
      errorOnExist: true,
    });
  }
}

/**
 * 「允许局域网连接」的 IPC：让远端 Coda 能把对话派发到本机执行。
 *
 * 暴露面由后端收窄（``app/lan_guard.py``：只放行设备域的少量接口），这里只负责
 * 读状态 / 改开关。改开关要重启后端才生效（监听地址在 spawn 时定死），
 * 因此直接重启应用 —— 与「更改数据目录」同一套做法。
 */
function registerLanIpc(): void {
  ipcMain.handle('desktop-lan:get', (event) => {
    if (!isTrustedLocalSender(event, backendPort)) return { error: '不允许的页面' };
    return {
      enabled: lanAccessEnabled(),
      // 本机在局域网里可被访问的地址：远端填进「配对新设备」的就是它。
      addresses: backendPort ? lanAddresses(backendPort) : [],
    };
  });

  ipcMain.handle('desktop-lan:set', (event, enabled: unknown) => {
    if (!isTrustedLocalSender(event, backendPort)) return { error: '不允许的页面' };
    saveLanAccess(Boolean(enabled));
    // 监听地址变了要重启后端：与应用重启同一条路径（连接配置会保留，重启后自动重连）。
    // 延后一点再退：先把 IPC 响应送回页面，界面才能显示「正在重启」。
    setTimeout(() => {
      app.relaunch();
      app.exit(0);
    }, 200);
    return { ok: true, restarting: true };
  });
}

/** 开机自启只对安装版开放（开发模式把 electron.exe 注册进系统自启毫无意义）。 */
function autoStartSupported(): boolean {
  return app.isPackaged && (process.platform === 'win32' || process.platform === 'darwin');
}

/**
 * 「设置 → 桌面 → 开机自动启动」的 IPC：仅本机页面可访问。
 * 安装版通过系统登录项（Windows Run 项 / macOS Login Item）以 `--hidden` 启动到托盘。
 */
function registerAutoStartIpc(): void {
  ipcMain.handle('desktop-autostart:get', (event) => {
    if (!isTrustedLocalSender(event, backendPort)) return { error: '不允许的页面' };
    if (!autoStartSupported()) return { supported: false, enabled: false };
    try {
      return {
        supported: true,
        enabled: Boolean(app.getLoginItemSettings({ args: ['--hidden'] }).openAtLogin),
      };
    } catch (err) {
      return { error: `读取开机自动启动设置失败：${(err as Error).message}` };
    }
  });

  ipcMain.handle('desktop-autostart:set', (event, enabled: unknown) => {
    if (!isTrustedLocalSender(event, backendPort)) return { error: '不允许的页面' };
    if (!autoStartSupported()) return { error: '仅安装版支持开机自动启动' };
    const on = Boolean(enabled);
    try {
      app.setLoginItemSettings({
        openAtLogin: on,
        ...(process.platform === 'win32' ? { args: ['--hidden'] } : { openAsHidden: true }),
      });
      return { ok: true, enabled: on };
    } catch (err) {
      return { error: `设置开机自动启动失败：${(err as Error).message}` };
    }
  });
}

/**
 * 「设置 → 桌面 → 数据目录」的 IPC。
 *
 * 只接受本机页面（远程 UI 即使跑在壳里也拿不到本机路径，更不能改它）。
 * `change` 会：选目录 → 校验空目录可写 → 停后端 → 按用户选择复制旧数据 →
 * 写 desktop-settings.json → 整个应用重启。复制失败则重启回旧目录，避免半途状态。
 */
function registerDataDirIpc(): void {
  ipcMain.handle('desktop-data-dir:get', (event) => {
    if (!isTrustedLocalSender(event, backendPort)) return { error: '不允许的页面' };
    return {
      current: dataDir(),
      default: defaultDataDir(),
      source: dataDirSource(),
      envOverride: Boolean((process.env.CODA_DATA_DIR ?? '').trim()),
    };
  });

  ipcMain.handle('desktop-data-dir:open', async (event) => {
    if (!isTrustedLocalSender(event, backendPort)) return { error: '不允许的页面' };
    const error = await shell.openPath(dataDir());
    return error ? { error } : { ok: true };
  });

  ipcMain.handle('desktop-data-dir:change', async (event) => {
    if (!isTrustedLocalSender(event, backendPort)) return { error: '不允许的页面' };
    if ((process.env.CODA_DATA_DIR ?? '').trim()) {
      return { error: '当前数据目录由环境变量 CODA_DATA_DIR 指定，请修改环境变量后再试。' };
    }
    const win = BrowserWindow.fromWebContents(event.sender) ?? mainWindow;
    const options = {
      title: '选择数据目录',
      buttonLabel: '使用此目录',
      properties: ['openDirectory', 'createDirectory'] as const,
    };
    const picked = win
      ? await dialog.showOpenDialog(win, { ...options, properties: [...options.properties] })
      : await dialog.showOpenDialog({ ...options, properties: [...options.properties] });
    if (picked.canceled || picked.filePaths.length === 0) return { canceled: true };

    const target = path.resolve(picked.filePaths[0]);
    const current = dataDir();
    if (target === current) return { error: '新目录与当前数据目录相同。' };
    if (isSameOrInside(current, target) || isSameOrInside(target, current)) {
      return { error: '新目录不能是当前数据目录的子目录或父目录。' };
    }
    try {
      prepareDataDir(target);
      const leftovers = fs
        .readdirSync(target)
        .filter((name) => !name.startsWith('.write-probe-'));
      if (leftovers.length > 0) {
        return { error: '请选择一个空目录，避免覆盖已有文件。' };
      }
    } catch (err) {
      return { error: (err as Error).message };
    }

    const message = {
      type: 'question' as const,
      title: '更改数据目录',
      message: '要把现有数据迁移到新目录吗？',
      detail:
        `当前目录：${current}\n新目录：${target}\n\n` +
        '迁移会复制数据库、工作区、附件和内核隔离配置，完成后应用自动重启。\n' +
        '如果选择「仅切换目录」，旧数据会留在原位置，新目录从空白开始。',
      buttons: ['迁移并重启', '仅切换目录', '取消'],
      defaultId: 0,
      cancelId: 2,
      noLink: true,
    };
    const choice = win
      ? await dialog.showMessageBox(win, message)
      : await dialog.showMessageBox(message);
    if (choice.response === 2) return { canceled: true };
    const migrate = choice.response === 0;

    try {
      // 先停后端：SQLite / 工作区在运行中复制可能拿到半写状态。
      await backend?.stop(8_000);
      backend = null;
      if (migrate) await copyDirContents(current, target);
      saveDataDir(target);
      app.relaunch();
      app.exit(0);
      return { ok: true };
    } catch (err) {
      await dialog.showMessageBox({
        type: 'error',
        title: '更改数据目录失败',
        message: '无法切换数据目录',
        detail: `${(err as Error).message}\n\n应用将重新启动并继续使用原目录。`,
      });
      app.relaunch();
      app.exit(1);
      return { error: (err as Error).message };
    }
  });
}

/** Windows 自绘窗口按钮的 IPC 入口（监听一次即可）。 */
function registerWindowControls(): void {
  if (process.platform !== 'win32') return;
  ipcMain.on('desktop-window', (event, action: unknown) => {
    const win = BrowserWindow.fromWebContents(event.sender);
    if (!win || win.isDestroyed()) return;
    if (action === 'minimize') {
      win.minimize();
    } else if (action === 'toggle-maximize') {
      if (win.isMaximized()) win.unmaximize();
      else win.maximize();
    } else if (action === 'close') {
      win.close(); // 主进程的 close 处理 = 隐藏到托盘
    }
  });
}

/**
 * 每次页面加载（含后端自更新后的重载）都把桌面外壳装回去。
 *
 * 用 dom-ready 而不是 did-finish-load：后者要等 React 与静态资源全部加载完，
 * 页面会先按 100vh 渲染、再往下跳 36px；dom-ready 在挂载前就位，不会看到跳动。
 */
function installDesktopChrome(win: BrowserWindow): void {
  if (!customTitlebar) return;
  win.webContents.on('dom-ready', () => {
    if (win.isDestroyed()) return;
    void win.webContents.insertCSS(desktopChromeCss()).catch(() => undefined);
    // 脚本注入失败要留日志线索（此前 macOS 的 InvalidCharacterError 就是被这里静默吞掉的）
    void win.webContents
      .executeJavaScript(desktopChromeScript())
      .catch((err: Error) => {
        process.stdout.write(`[desktop] 标题栏脚本注入失败：${err?.message ?? err}\n`);
      });
  });
}

let mainWindow: BrowserWindow | null = null;
let tray: Tray | null = null;
let backend: BackendHandle | null = null;
let backendPort: number | null = null;
/** 是否后台静默启动（不显示主窗口，只驻留托盘）。 */
let startHidden = false;
/** 本机会话令牌：main() 启动时生成一次，startLocalBackend 与 preload 共用。 */
let localSessionToken = '';
/** 后台启动本机后端的 Promise（远程优先模式）；失败信息留在 localBackendError。 */
let localBackendReady: Promise<string> | null = null;
let localBackendError: string | null = null;
let localBackendVersion: string | null = null;
let localReady = false;
/** 壳自更新只初始化一次（远程优先与本机路径都会走到 ensureAutoUpdate）。 */
let autoUpdateStarted = false;
/** 连接管理器窗口（本机 `/connect` 页面；远程模式下主窗口是远端 UI，管理入口不能占它）。 */
let connectWindow: BrowserWindow | null = null;
/** 当前激活的远程连接；null = 本机模式。 */
let activeProfile: ConnectionProfile | null = null;
/** 启动失败时显示错误，不再自动重启循环（避免用户面对无限弹窗）。 */
let startupError: string | null = null;
/** execv 自更新看门狗（退出时清掉，防止句柄挂住进程）。 */
let restartWatcher: NodeJS.Timeout | null = null;

// ---- 单实例锁：两个后端抢同一个 SQLite 文件是不可接受的 ----
if (!app.requestSingleInstanceLock()) {
  app.quit();
} else if (prewarmMode) {
  // prewarm 不走 main()：不建窗口 / 托盘 / IPC，最小依赖跑完就退。
  // 单实例锁已在上面拿过——拿不到说明应用正在运行，上面 app.quit() 兜底退出 0。
  void runPrewarm();
} else {
  app.on('second-instance', () => {
    // 有人想开第二个实例 → 把现有窗口唤到前台
    showMainWindow();
  });
  void main();
}

/**
 * 安装期预热（P2/M3，方案 §7.1）：各步超时之和 = NSIS ExecWait 的实际等待上限
 * （ExecWait 没有超时参数，只能靠本进程自律退出）。失败不抛——写 prewarm.log、
 * 退出 1，首启会补做同样的工作。
 */
async function runPrewarm(): Promise<void> {
  await app.whenReady();
  const logPath = prewarmLogPath();
  const lines: string[] = [];
  const log = (message: string): void => {
    const line = `[${new Date().toISOString()}] ${message}`;
    lines.push(line);
    process.stdout.write(`[prewarm] ${message}\n`);
  };
  let exitCode = 0;
  let ranDir: string | null = null;
  const totalAnchor = Date.now();
  log(`开始 prewarm shell=${app.getVersion()}`);

  const withTimeout = async (
    name: string,
    ms: number,
    job: () => void | Promise<void>,
  ): Promise<void> => {
    const anchor = Date.now();
    let timer: NodeJS.Timeout | null = null;
    try {
      await Promise.race([
        Promise.resolve().then(job),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error(`${name} 超时（${ms}ms）`)), ms);
          timer.unref();
        }),
      ]);
      log(`${name} 完成（${Date.now() - anchor}ms）`);
    } catch (err) {
      exitCode = 1;
      log(`${name} 失败：${(err as Error).message}`);
    } finally {
      if (timer) clearTimeout(timer);
    }
  };

  try {
    // ① 目录布局（5s）：建 data / python / node 目录（打包态默认不再建 releases/）
    await withTimeout('layout', 5_000, () => ensureLayout());
    // ② 定位后端目录（10s）：打包态直接使用安装目录内的只读 app-backend；
    //    回滚开关打开时才物化到 releases/。字节码已在构建期（afterPack）预编译。
    await withTimeout('bootstrap', 10_000, () => {
      const boot = bootstrapBundledBackend();
      log(`后端目录就绪 ${boot.ranDir} firstBoot=${boot.firstBoot}`);
      ranDir = boot.ranDir;
    });
  } catch (err) {
    log(`prewarm 前置步骤异常：${(err as Error).message}`);
    exitCode = 1;
  }

  const materialized = ranDir;
  if (materialized) {
    // ③ 方案 A 校验（5s）：内置解释器 + 关键依赖 + 指纹。
    //    失败不 pip，只写日志给首启兜底提示。
    await withTimeout('scheme-a-check', 5_000, () => checkSchemeA(materialized, log));
  }

  log(`prewarm 结束 exit=${exitCode}（总耗时 ${Date.now() - totalAnchor}ms）`);
  try {
    fs.mkdirSync(path.dirname(logPath), { recursive: true });
    fs.writeFileSync(logPath, `${lines.join('\n')}\n`);
  } catch {
    /* prewarm.log 写不进去不能改变退出码——安装器只关心进程退出码 */
  }
  app.exit(exitCode);
}

/**
 * 方案 A 三要素校验（§7.1）：解释器在、关键包在、指纹一致。
 * 任何一项不满足都只记日志：安装期绝不 pip（可能无网），首启会走 venv + wheelhouse 兜底。
 */
function checkSchemeA(ranDir: string, log: (message: string) => void): void {
  const bundledRoot = path.join(process.resourcesPath, 'python-runtime', 'python');
  if (!fs.existsSync(pythonRuntimeExe(bundledRoot))) {
    log(`方案 A 校验：内置解释器缺失 ${bundledRoot}（首启将走 venv 兜底，预计多花 1–3 分钟）`);
    return;
  }
  const sitePackages = process.platform === 'win32'
    ? path.join(bundledRoot, 'Lib', 'site-packages')
    : path.join(bundledRoot, 'lib', 'python3.11', 'site-packages');
  const depsZip = path.join(sitePackages, '_coda_deps.zip');
  const zipped = fs.existsSync(depsZip);
  if (zipped && !fs.existsSync(path.join(sitePackages, '_coda_deps.pth'))) {
    log('方案 A 校验：存在 _coda_deps.zip 但缺少 _coda_deps.pth（首启将走 venv 兜底）');
    return;
  }
  // 纯 Python 依赖打进 _coda_deps.zip 后磁盘上不再有散目录；原生扩展（pydantic_core）仍留在磁盘。
  const required = zipped
    ? ['pydantic_core']
    : ['fastapi', 'uvicorn', 'sqlalchemy', 'aiosqlite', 'pydantic', 'httpx'];
  const missing = required.filter((name) => !fs.existsSync(path.join(sitePackages, name)));
  if (missing.length > 0) {
    log(`方案 A 校验：site-packages 缺 ${missing.join(' / ')}（首启将走 venv 兜底）`);
    return;
  }
  const stampFile = path.join(bundledRoot, '.requirements-stamp');
  const stamp = (() => {
    try {
      return fs.readFileSync(stampFile, 'utf8').trim();
    } catch {
      return '';
    }
  })();
  const requirements = path.join(ranDir, 'backend', 'requirements.txt');
  const wanted = requirementsSha256(requirements);
  if (!stamp || !wanted || stamp !== wanted) {
    log(
      `方案 A 校验：指纹不匹配 stamp=${stamp.slice(0, 12) || '缺失'} ` +
        `expected=${wanted.slice(0, 12) || '不可读'}（首启将走 venv 兜底）`,
    );
    return;
  }
  log('方案 A 校验：通过（首启零 pip 零联网）');
}

/** Windows / unix 各自的解释器可执行文件相对路径。 */
function pythonRuntimeExe(bundledRoot: string): string {
  return process.platform === 'win32'
    ? path.join(bundledRoot, 'python.exe')
    : path.join(bundledRoot, 'bin', 'python3.11');
}

/** requirements.txt 的 sha256（与 pythonRuntime.ts 的判据一致）。 */
function requirementsSha256(file: string): string {
  try {
    return createHash('sha256').update(fs.readFileSync(file)).digest('hex');
  } catch {
    return '';
  }
}

async function main(): Promise<void> {
  await app.whenReady();
  startHidden = resolveStartHidden();
  registerWindowControls();
  // 本机免登录：令牌每次启动重新生成；preload 用同步 IPC 取它并写进 localStorage。
  // 远程模式下，远端 origin 取的是配对换来的设备令牌（按 origin 严格比对）。
  localSessionToken = createLocalSessionToken();
  registerSessionIpc(() => backendPort, (origin) => tokenForOrigin(origin));
  // 「设置 → 桌面 → 数据目录」的 IPC：读取 / 打开 / 迁移并重启。
  registerDataDirIpc();
  // 「允许局域网连接」：让远端 Coda 把对话派发到本机执行。
  registerLanIpc();
  // 「设置 → 桌面 → 开机自动启动」的 IPC（仅安装版）。
  registerAutoStartIpc();
  registerConnectionIpc({
    isLocalSender: (event) => isTrustedLocalSender(event, backendPort),
    isAppSender: (event) =>
      isTrustedAppSender(event, backendPort, activeProfile ? originOf(activeProfile.endpoint) : null),
    openManager: openConnectionManager,
    onConnect: connectToProfile,
    onSwitchLocal: switchToLocal,
  });
  // 「设置 → 关于」的更新入口：与托盘菜单共用 electron-updater（下载完整安装包）
  registerUpdateIpc(() => backendPort);

  if (smokeMode) {
    // 不建窗口；只给整条链路一个总时限（依赖安装 + 首启可能花几分钟）
    setTimeout(() => {
      process.stderr.write('[desktop] smoke 超时：链路没有在时限内走完\n');
      app.exit(2);
    }, SMOKE_TIMEOUT_MS).unref?.();
  } else {
    createWindow();
  }

  // 新一轮启动的埋点从空白开始（上一轮已在 rotateStartupLog 里轮转成 startup.last.log）
  rotateStartupLog();
  const bootAnchor = Date.now();
  logStartupLine(`app.ready shell=${app.getVersion()} platform=${process.platform}`);
  // 进度文案统一走埋点（sendProgressStage），各阶段都用这个入口
  const progress = sendProgressStage;
  progress('正在初始化…');

  try {
    // 目录布局：数据目录 / Python 运行时 / 版本目录都要在起后端之前建好。
    // 放进 try 里：创建失败要弹「启动失败」并带上具体路径与原因，不能静默卡在启动页。
    const stageAnchor = Date.now();
    enterStage('layout');
    ensureLayout();
    logStartupElapsed('layout done', stageAnchor);
    // 启动自检：内核安装（npm）与内核本身都靠内置 Node，缺了要在日志里一眼看到，
    // 否则用户只会拿到「未找到命令 node」这种没有指向的报错。
    // 注意打印的是**可执行文件目录**，与 PATH 里实际前置的目录保持一致。
    const nodeVersion = bundledNodeVersion();
    process.stdout.write(
      `[desktop] 内置 Node：${bundledNodeBinDir() ?? '未找到（回退到系统 PATH）'}` +
        `${nodeVersion ? ` / ${nodeVersion}` : ''}\n`,
    );
    // ① 端口探测：放在远程优先判断之前，远端模式也要给后台启动的本机后端留好端口。
    const port = await pickPort();
    backendPort = port;

    // 远程优先：非冒烟模式且存在已激活的远程设备且 2.5 秒内可达 → 立即进入远端 UI；
    // 本机后端在后台异步启动，不阻塞远端页面交互（远程模式秒开）。
    if (!smokeMode) {
      const restored = await restoreActiveProfile(2_500);
      if (restored) {
        activeProfile = restored;
        createTray();
        startLocalBackendInBackground(port);
        await loadRemoteApp(restored);
        // 远端加载失败且本机后端也没起来：不能留在启动页死等，走致命失败收尾（含日志路径）后退出。
        if (!activeProfile && !localReady) {
          await backend?.stop(2_000);
          backend = null;
          showFatal(`无法连接远程设备，且本机服务启动失败：${localBackendError ?? '未知错误'}`);
          return;
        }
        logStartupLine(`startup complete (${Date.now() - bootAnchor}ms)`);
        ensureAutoUpdate();
        // 延迟清理历史上堆积的 userData/releases/ 副本（不占启动关键路径）
        setTimeout(() => cleanupLegacyReleases(), 5_000).unref?.();
        return;
      }
    }

    // 本机启动路径：启动页显示进度，后端就绪后加载本机 UI。
    const version = await startLocalBackend(port, true);
    logStartupLine(`startup complete (${Date.now() - bootAnchor}ms)`);
    if (smokeMode) {
      // 本机免登录链路也纳入冒烟：桌面本机模式下，回环地址（127.0.0.1）带不带
      // 令牌都应按本机 owner 放行（200）—— 这是 0.1.13 起「浏览器直开本机地址
      // 免登录」的既定语义；局域网仍 401 由后端 test_auth 覆盖，不在这里重复断言。
      const base = `http://127.0.0.1:${backendPort}`;
      const authed = await fetch(`${base}/api/auth/me`, {
        headers: { Authorization: `Bearer ${localSessionToken}` },
      });
      const anonymous = await fetch(`${base}/api/auth/me`);
      if (!authed.ok || !anonymous.ok) {
        process.stderr.write(
          `[desktop] smoke failed: 本机会话校验异常（带令牌 ${authed.status}，匿名 ${anonymous.status}）\n`,
        );
        await backend?.stop();
        app.exit(1);
        return;
      }
      // 链路全部走通：打印机器可读的一行，CI 用退出码判定成败
      process.stdout.write(
        `[desktop] smoke ok version=${version} port=${backendPort} pid=${process.pid}\n`,
      );
      await backend?.stop();
      app.exit(0);
      return;
    }
    // ⑤ 托盘（关窗=隐藏到托盘的前提；图标缺失时降级跳过）
    createTray();
    // ⑥ 加载本机主界面（远程配置已在上方确认不可达 / 未配置）
    await loadLocalApp();
    onLocalBackendReady(version);
    // ⑦ 壳自身更新（electron-updater）：启动 20 秒后自动检查一次，之后每 6 小时一次
    ensureAutoUpdate();
    // ⑧ 延迟清理历史上堆积的 userData/releases/ 副本（主界面已加载，不占启动关键路径）
    setTimeout(() => cleanupLegacyReleases(), 5_000).unref?.();
  } catch (err) {
    startupError = `${(err as Error).message ?? err}`;
    logStartupLine(`startup failed at stage=${startupStage}: ${startupError}`);
    if (smokeMode) {
      process.stderr.write(`[desktop] smoke failed: ${startupError}\n`);
      await backend?.stop();
      app.exit(1);
      return;
    }
    // 失败收尾：先把后端进程停掉再弹窗，绝不留「弹窗了但 python.exe 还在写文件」的僵尸
    // （V0.1.9 现场的「弹窗后 %APPDATA%\Coda 仍在持续写文件」就是这个问题）。
    await backend?.stop(2_000);
    backend = null;
    showFatal(`启动失败：${startupError}`);
  }
}

/**
 * 后台启动本机后端（远程优先路径）：不阻塞远端界面加载。
 * 失败只记录，不自动弹致命弹窗；切回本机 / 打开连接管理器时再明确提示。
 */
function startLocalBackendInBackground(port: number): void {
  const ready = startLocalBackend(port, false).then((version) => {
    onLocalBackendReady(version);
    return version;
  });
  // 挂一个拒绝处理，避免后台失败变成未处理的 Promise 拒绝；await 方仍能拿到原始错误
  ready.catch((err) => {
    void (async () => {
      // 后台启动失败也要收掉子进程，绝不留僵尸 uvicorn（铁律 10）
      await backend?.stop(2_000);
      backend = null;
    })();
    localBackendError = (err as Error).message ?? String(err);
    logStartupLine(`local backend startup failed at stage=${startupStage}: ${localBackendError}`);
    process.stdout.write(`[desktop] 本机后端后台启动失败：${localBackendError}\n`);
  });
  localBackendReady = ready;
}

/**
 * 启动本机后端：bootstrap → Python 运行时 → spawn → 健康检查。
 * 供「本机优先」前台路径与「远程优先」后台路径复用。
 */
async function startLocalBackend(port: number, showProgress: boolean): Promise<string> {
  const progress = showProgress ? sendProgressStage : (_message: string): void => undefined;
  // ⓪ 定位 / 物化后端代码（默认直跑安装目录只读 app-backend；回滚开关才走 releases/）
  const bootstrapAnchor = Date.now();
  enterStage('bootstrap');
  const { ranDir, firstBoot } = bootstrapBundledBackend();
  // 直跑只读 resources/app-backend 时 basename 是 app-backend，日志改用壳版本便于核对；
  // 旧 releases 布局仍记录实际版本目录名（可能回滚到比壳更旧的版本）。
  const ranVersion =
    path.basename(ranDir) === 'app-backend' ? app.getVersion() : path.basename(ranDir);
  logStartupElapsed(`bootstrap done version=${ranVersion} firstBoot=${firstBoot}`, bootstrapAnchor);
  // ① Python 运行时：打包版优先用内置解释器（依赖已预装，零网络、零拷贝）；
  // 只有指纹对不上 / 开发模式才回退到 venv + 离线 wheelhouse / 在线 pip。
  const runtimeAnchor = Date.now();
  enterStage('runtime');
  const runtime = await ensurePythonRuntime(ranDir, (p) => progress(p.message));
  logStartupElapsed(`runtime done mode=${runtime.mode}`, runtimeAnchor);
  process.stdout.write(`[desktop] Python 运行时：${runtime.mode}\n`);
  // ② 起后端（cwd 留在 ranDir，保持与 entrypoint.sh 的 exec 行为一致）
  progress('启动后端服务…');
  enterStage('spawn');
  backend = spawnBackend({
    port,
    backendRoot: path.join(ranDir, 'backend'),
    python: runtime.python,
    localSessionToken,
    // 「允许局域网连接」：远端 Coda 要把对话派发到本机执行时，本机必须对外可达。
    lanAccess: lanAccessEnabled(),
    shellVersion: app.getVersion(),
    packaged: app.isPackaged,
  });
  logStartupLine(`backend spawned pid=${backend.child.pid ?? 'unknown'} port=${port}`);
  // ③ 健康检查门控（进程感知：进程活着就等，退出立即失败；默认 180s / 环境变量可调）
  progress('等待服务就绪…');
  enterStage('health');
  const healthAnchor = Date.now();
  let lastWaitedReport = 0;
  const { version } = await waitForHealth(port, {
    isAlive: () => backend?.isAlive() ?? false,
    exitCode: () => backend?.child.exitCode ?? null,
    onProgress: (waited) => {
      // 每秒把等待时长回显到启动页（「等待服务就绪… 12s」），日志 5 秒一行
      if (waited !== lastWaitedReport) {
        lastWaitedReport = waited;
        progress(`等待服务就绪… ${waited}s`);
        if (waited % 5 === 0) {
          logStartupLine(`health waiting (${waited}s)`);
        }
      }
    },
  });
  logStartupElapsed(`health ok version=${version}`, healthAnchor);
  localBackendVersion = version;
  localReady = true;
  if (showProgress) progress('就绪');
  return version;
}

/** 本机后端就绪后的收尾（幂等）：托盘 + 旧 releases 布局的 execv 看门狗 + 刷新托盘菜单。 */
function onLocalBackendReady(version: string): void {
  localBackendVersion = version;
  localReady = true;
  createTray();
  if (legacyReleasesBootstrapEnabled() && !restartWatcher && backendPort) {
    restartWatcher = watchBackendRestart(backendPort, version, () => {
      if (activeProfile) {
        process.stdout.write('[desktop] 后端已自更新（远程模式，不刷新窗口）\n');
        return;
      }
      process.stdout.write(`[desktop] 后端已自更新 → 刷新窗口\n`);
      if (mainWindow && !mainWindow.isDestroyed()) {
        void mainWindow.loadURL(localAppUrl());
      }
    });
  }
  rebuildTrayMenu();
}

/** 壳自更新只初始化一次。 */
function ensureAutoUpdate(): void {
  if (autoUpdateStarted) return;
  autoUpdateStarted = true;
  setupAutoUpdate();
}

/**
 * 等待本机后端就绪；showWaiting 为真时先把主窗口切到启动页并提示等待文案。
 * 失败返回明确错误，由调用方决定弹窗与恢复远程界面。
 */
async function waitForLocalBackendReady(
  showWaiting = true,
): Promise<{ ok: true; version: string } | { ok: false; error: string }> {
  if (localReady) return { ok: true, version: localBackendVersion ?? '' };
  if (localBackendError) return { ok: false, error: localBackendError };
  if (!localBackendReady) {
    return { ok: false, error: '本机服务尚未就绪，请重启应用后重试' };
  }
  if (showWaiting && mainWindow && !mainWindow.isDestroyed()) {
    await loadSplash();
    sendProgress('正在等待本机服务就绪…');
  }
  try {
    const version = await localBackendReady;
    return { ok: true, version };
  } catch (err) {
    return {
      ok: false,
      error: localBackendError ?? ((err as Error).message ?? String(err)),
    };
  }
}

/** 切回本机失败：明确弹窗提示，并恢复远程界面（不影响用户继续使用远程模式）。 */
async function notifyLocalSwitchFailure(error: string): Promise<{ ok: false; error: string }> {
  const hasRemote = Boolean(activeProfile);
  await dialog.showMessageBox({
    type: 'error',
    title: '本机服务启动失败',
    message: '无法切回本机模式',
    detail: hasRemote
      ? `${error}\n\n当前仍可使用远程模式；如需本机模式，请查看日志后重启应用。`
      : `${error}\n\n请查看日志后重启应用。`,
  });
  if (activeProfile && mainWindow && !mainWindow.isDestroyed()) {
    try {
      await mainWindow.loadURL(`${activeProfile.endpoint}/`);
    } catch (err) {
      process.stdout.write(`[desktop] 恢复远程界面失败：${(err as Error).message}\n`);
    }
  }
  return { ok: false, error };
}

/** 本机后端的根地址（端口为空时返回 127.0.0.1:8010 仅为兜底）。 */
function localAppUrl(): string {
  return `http://127.0.0.1:${backendPort ?? 8010}/`;
}

/** 当前允许在壳内导航的 origin：本机后端 + 当前激活的远程设备。 */
function isAllowedNavigation(url: string): boolean {
  try {
    const parsed = new URL(url);
    // 先判断当前激活的远程 origin：远程优先加载时本机后端可能还没就绪（backendPort 尚未有进程）。
    const remote = activeProfile ? originOf(activeProfile.endpoint) : null;
    if (remote && parsed.origin === remote) return true;
    if (!backendPort) return false;
    return (
      parsed.protocol === 'http:' &&
      (parsed.hostname === '127.0.0.1' || parsed.hostname === 'localhost') &&
      parsed.port === String(backendPort)
    );
  } catch {
    return false;
  }
}

/** 把连接状态推给主窗口与连接管理器（AuthGate 据此显示「连接已失效」）。 */
function broadcastConnectionState(): void {
  const full = connectionState();
  // 远程主窗口只拿「当前是哪台」，本机保存的其它配置不外泄（与 IPC state 同口径）。
  const remoteSafe = { ...full, profiles: [] };
  const targets: Array<[BrowserWindow | null, typeof full]> = [
    [mainWindow, activeProfile ? remoteSafe : full],
    [connectWindow, full],
  ];
  for (const [win, state] of targets) {
    if (win && !win.isDestroyed()) {
      win.webContents.send('desktop-connection-state', state);
    }
  }
}

/** 主窗口加载本机 UI。 */
async function loadLocalApp(): Promise<void> {
  activeProfile = null;
  if (mainWindow && !mainWindow.isDestroyed()) {
    await mainWindow.loadURL(localAppUrl());
  }
  rebuildTrayMenu();
  broadcastConnectionState();
}

/** 主窗口加载远端 UI；失败就显式提示并切回本机（不把用户留在错误页）。 */
async function loadRemoteApp(profile: ConnectionProfile): Promise<void> {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  activeProfile = profile;
  try {
    await mainWindow.loadURL(`${profile.endpoint}/`);
  } catch (err) {
    process.stdout.write(`[desktop] 加载远程设备失败：${(err as Error).message}\n`);
    deactivateProfile();
    activeProfile = null;
    // 远程优先加载时本机后端可能还在后台启动：等它就绪再切回本机，避免加载到空端口。
    const local = await waitForLocalBackendReady(true);
    if (local.ok && mainWindow && !mainWindow.isDestroyed()) {
      await mainWindow.loadURL(localAppUrl());
    }
    if (local.ok) {
      await dialog.showMessageBox({
        type: 'warning',
        title: '连接远程设备失败',
        message: `连不上「${profile.name}」，已切回本机。`,
        detail: (err as Error).message,
      });
    } else {
      // 本机也不可用：交由 main() 的致命失败收尾统一提示并退出，避免连续弹两个对话框。
      process.stdout.write(`[desktop] 远程与本机均不可用：${local.error}\n`);
    }
  }
  rebuildTrayMenu();
  broadcastConnectionState();
}

/** 切到某条远程配置：先探活，再加载远端 UI（失败时留在本机）。 */
async function connectToProfile(id: string): Promise<{ ok: boolean; error?: string }> {
  const result = await activateProfile(id);
  if (!result.ok) return result;
  const profile = connectionState().profile;
  if (!profile) return { ok: false, error: '找不到这条连接配置' };
  if (connectWindow && !connectWindow.isDestroyed()) connectWindow.close();
  await loadRemoteApp(profile);
  return { ok: true };
}

/** 切回本机。 */
async function switchToLocal(): Promise<{ ok: boolean; error?: string }> {
  // 远程优先模式下本机后端可能仍在后台启动：先把启动页提示出来并等它就绪；
  // 失败时明确弹窗，并恢复远程界面，不把用户留在失败页。
  const ready = await waitForLocalBackendReady(true);
  if (!ready.ok) return notifyLocalSwitchFailure(ready.error);
  deactivateProfile();
  if (connectWindow && !connectWindow.isDestroyed()) connectWindow.close();
  await loadLocalApp();
  return { ok: true };
}

/**
 * 打开「连接远程设备」管理器。
 *
 * 独立窗口而不是复用主窗口：远程模式下主窗口正在显示远端 UI，把它导航到本机的
 * `/connect` 会把远端页面整个踢掉。连接管理器始终由**本机后端**提供。
 */
async function openConnectionManager(): Promise<void> {
  try {
    if (localReady) {
      if (!backendPort) return;
      const win = ensureConnectWindow();
      win.show();
      win.focus();
      const target = `${localAppUrl()}connect`;
      if (win.webContents.getURL() !== target) await win.loadURL(target);
      return;
    }
    // 本机后端还在后台启动：等待提示放独立窗口，**绝不覆盖正在使用的远端主界面**。
    const win = ensureConnectWindow();
    await win.loadURL(connectWaitingPage('正在等待本机服务就绪…'));
    const ready = await waitForLocalBackendReady(false);
    if (!ready.ok) {
      if (!win.isDestroyed()) win.close();
      await dialog.showMessageBox({
        type: 'error',
        title: '本机服务启动失败',
        message: '暂时无法打开连接管理器',
        detail: `${ready.error}\n\n当前仍可使用远程模式；如需本机模式，请查看日志后重启应用。`,
      });
      return;
    }
    if (!backendPort) {
      if (!win.isDestroyed()) win.close();
      return;
    }
    if (!win.isDestroyed()) await win.loadURL(`${localAppUrl()}connect`);
  } catch (err) {
    // 调用方（IPC / 托盘）不 await 这个 Promise，必须在这里收口，避免未处理的拒绝
    process.stdout.write(`[desktop] 打开连接管理器失败：${(err as Error).message}\n`);
  }
}

/** 创建 / 复用独立的连接管理器窗口（本机 `/connect` 页面）。 */
function ensureConnectWindow(): BrowserWindow {
  if (connectWindow && !connectWindow.isDestroyed()) {
    connectWindow.show();
    connectWindow.focus();
    return connectWindow;
  }
  connectWindow = new BrowserWindow({
    width: 820,
    height: 780,
    minWidth: 640,
    minHeight: 520,
    title: '连接远程设备',
    show: false,
    autoHideMenuBar: true,
    backgroundColor: windowBackgroundColor(),
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      preload: path.join(__dirname, '..', 'dist-preload', 'index.js'),
    },
  });
  connectWindow.once('ready-to-show', () => connectWindow?.show());
  connectWindow.on('closed', () => {
    connectWindow = null;
  });
  return connectWindow;
}

/** 连接管理器窗口的等待页（data URL）：不覆盖主窗口，远程界面仍保持原样。 */
function connectWaitingPage(message: string): string {
  const html = `<!doctype html><html><head><meta charset="utf-8"><style>
    html, body { height: 100%; margin: 0; }
    body { display: grid; place-items: center; background: ${windowBackgroundColor()};
      color: ${nativeTheme.shouldUseDarkColors ? '#e8eaf0' : '#1f1b33'};
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif; }
    div { font-size: 13px; letter-spacing: 0.02em; }
  </style></head><body><div>${message}</div></body></html>`;
  return `data:text/html;charset=utf-8,${encodeURIComponent(html)}`;
}

/** 选端口：8010 被占（很可能是残留进程）则随机；两者都失败则报错。 */
async function pickPort(): Promise<number> {
  const defaultPort = 8010;
  if (!(await isPortInUse(defaultPort))) return defaultPort;
  process.stdout.write('[desktop] 8010 被占用（残留进程或并行实例），改用随机端口\n');
  return findFreePort();
}

function createWindow(): void {
  // 窗口底色跟随系统深浅色：默认外观是「跟随系统」，浅色系统下窗口不该先露一块深色，
  // 否则页面加载前会闪一下深色。真实配色仍以页面里的 <html data-theme> 为准。
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 840,
    minWidth: 960,
    minHeight: 640,
    show: false,
    backgroundColor: windowBackgroundColor(),
    title: 'Coda',
    icon: process.platform === 'darwin' ? undefined : path.join(iconsDir(), 'icon.png'),
    autoHideMenuBar: true,
    // 深色自绘标题栏：Windows 用 titleBarOverlay 保留系统的最小化/最大化/关闭，
    // macOS 用 hiddenInset 把红绿灯嵌进内容；两者都不再出现系统浅色条。
    // macOS 红绿灯垂直居中在 TITLEBAR_HEIGHT 内（y = (36 - 12) / 2 = 12），
    // 随标题栏高度联动而不是写死，改高度不会把按钮挤到带外。
    ...(process.platform === 'win32'
      ? { titleBarStyle: 'hidden' as const }
      : process.platform === 'darwin'
        ? {
            titleBarStyle: 'hiddenInset' as const,
            trafficLightPosition: {
              x: 14,
              y: Math.round((TITLEBAR_HEIGHT - TRAFFIC_LIGHT_SIZE) / 2),
            },
          }
        : {}),
    webPreferences: {
      // 壳内页面就是普通 Web 页面：不开 nodeIntegration、不关 webSecurity
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      preload: path.join(__dirname, '..', 'dist-preload', 'index.js'),
    },
  });
  installDesktopChrome(mainWindow);
  // 系统切换深浅色时窗口底色跟上（页面内部由 theme.ts 的 matchMedia 监听负责换肤，
  // 这里只管窗口加载中 / 页面外的那些边缘，避免浅色系统下露一条深色边）。
  nativeTheme.on('updated', () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.setBackgroundColor(windowBackgroundColor());
    }
  });
  // 最大化状态同步给自绘标题栏（Windows 的还原图标）
  const syncMaximized = (): void => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('desktop-window-state', mainWindow.isMaximized());
    }
  };
  mainWindow.on('maximize', syncMaximized);
  mainWindow.on('unmaximize', syncMaximized);
  // 就绪前先显示启动页（内联 HTML，无网络依赖）
  void loadSplash();
  mainWindow.once('ready-to-show', () => {
    // 后台静默启动（开机自启）：不显示窗口，后端照常启动并等用户点托盘 / 再次启动时唤出
    if (!startHidden) mainWindow?.show();
  });
  // 关窗 = 隐藏到托盘（后端继续跑）
  mainWindow.on('close', (event) => {
    if (isQuitting) return; // 真退出走 will-quit
    event.preventDefault();
    mainWindow?.hide();
  });
}

/** 把应用图标读成 data URI（启动页是 data: 页面，不能直接引用本地文件）。 */
function splashIconDataUri(): string {
  try {
    const png = fs.readFileSync(path.join(iconsDir(), 'icon.png'));
    return `data:image/png;base64,${png.toString('base64')}`;
  } catch {
    return '';
  }
}

/** 启动页（等待后端就绪时显示）：品牌图标 + 呼吸光晕 + 环形进度。 */
async function loadSplash(): Promise<void> {
  const icon = splashIconDataUri();
  // 启动页也跟随系统深浅色，避免浅色系统下先闪一块深色再跳到浅色页面。
  const dark = nativeTheme.shouldUseDarkColors;
  const pageBg = dark ? '#0b0a12' : '#f4f3fa';
  const textColor = dark ? '#e8eaf0' : '#1f1b33';
  const subColor = dark ? '#7d7899' : '#8a85a6';
  const msgColor = dark ? '#9aa0b0' : '#5f5a78';
  const ringBorder = dark ? 'rgba(255, 255, 255, 0.09)' : 'rgba(35, 32, 58, 0.12)';
  const logoShadow = dark
    ? '0 18px 44px rgba(0, 0, 0, 0.45), 0 0 0 1px rgba(255, 255, 255, 0.08) inset'
    : '0 18px 44px rgba(35, 32, 58, 0.18), 0 0 0 1px rgba(35, 32, 58, 0.06) inset';
  const html = `<!doctype html><html><head><meta charset="utf-8"><style>
    html, body { height: 100%; margin: 0; }
    body {
      background:
        radial-gradient(620px 420px at 50% 16%, rgba(224, 83, 214, 0.16), transparent 70%),
        radial-gradient(520px 380px at 82% 88%, rgba(107, 76, 240, 0.12), transparent 72%),
        ${pageBg};
      color: ${textColor};
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
                   "Microsoft YaHei", sans-serif;
      display: flex; align-items: center; justify-content: center;
      -webkit-font-smoothing: antialiased; user-select: none; overflow: hidden;
    }
    .wrap {
      display: flex; flex-direction: column; align-items: center; gap: 14px;
      padding-bottom: 36px; animation: rise 0.5s cubic-bezier(0.22, 1, 0.36, 1) both;
    }
    .logo-ring { position: relative; display: grid; place-items: center; }
    .logo-ring::before {
      content: ""; position: absolute; inset: -14px; border-radius: 34px;
      background: radial-gradient(closest-side, rgba(217, 79, 208, 0.28), transparent 78%);
      filter: blur(6px); animation: breathe 3.2s ease-in-out infinite;
    }
    .logo { width: 84px; height: 84px; border-radius: 22px; display: block; position: relative;
      box-shadow: ${logoShadow}; }
    .name { margin-top: 6px; font-size: 17px; font-weight: 600; letter-spacing: 0.06em; }
    .sub { font-size: 10.5px; letter-spacing: 0.22em; color: ${subColor}; text-transform: uppercase; }
    .spinner {
      width: 22px; height: 22px; margin-top: 10px; border-radius: 50%;
      border: 2px solid ${ringBorder}; border-top-color: #e053d6;
      animation: spin 0.85s linear infinite;
    }
    #msg { font-size: 12.5px; color: ${msgColor}; min-height: 18px; letter-spacing: 0.02em; }
    @keyframes spin { to { transform: rotate(360deg); } }
    @keyframes breathe { 0%, 100% { opacity: 0.55; transform: scale(0.96); } 50% { opacity: 1; transform: scale(1.04); } }
    @keyframes rise { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: none; } }
  </style></head><body>
    <div class="wrap">
      <div class="logo-ring"><img class="logo" src="${icon}" alt="" /></div>
      <div class="name">Coda</div>
      <div class="sub">多智能体控制台</div>
      <div class="spinner"></div>
      <div id="msg">正在初始化…</div>
    </div>
  </body></html>`;
  await mainWindow?.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(html)}`);
}

/** 启动进度文案推给启动页。 */
function sendProgress(message: string): void {
  if (mainWindow && !mainWindow.isDestroyed() && mainWindow.webContents) {
    void mainWindow.webContents
      .executeJavaScript(
        `document.getElementById('msg')?.textContent = ${JSON.stringify(message)}; undefined`,
      )
      .catch(() => undefined);
  }
}

function showMainWindow(): void {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  if (process.platform === 'win32') {
    // Windows 托盘左键单击唤回：最小化先还原，隐藏再显示，最后聚焦置前。
    if (mainWindow.isMinimized()) mainWindow.restore();
    if (!mainWindow.isVisible()) mainWindow.show();
    mainWindow.focus();
    return;
  }
  mainWindow.show();
  mainWindow.focus();
}

/**
 * 按启动阶段给出可操作建议（P0 §5.3）：不同阶段失败的处理方式完全不同，
 * 「一律建议删 Python 运行时」会把 health 阶段的用户带偏（问题根本不在依赖）。
 */
function stageAdvice(stage: StartupStage): { label: string; advice: string } {
  switch (stage) {
    case 'layout':
    case 'bootstrap':
      return {
        label: '安装目录 / 数据目录阶段',
        advice: '请检查磁盘空间、目录写权限（或安全软件拦截）；也可设置环境变量 CODA_DATA_DIR 指向可写目录。',
      };
    case 'runtime':
      return {
        label: 'Python 运行时阶段',
        advice: '依赖安装失败时才需要删除 Python 运行时目录重建（对话数据不受影响）；完整输出见安装日志。',
      };
    case 'spawn':
    case 'health':
      return {
        label: '后端服务阶段',
        advice: '请查看后端日志定位具体报错；此阶段与 Python 依赖无关，删除运行时目录通常没有帮助。',
      };
    default:
      return { label: '未知阶段', advice: '请把下方日志文件提供给支持人员。' };
  }
}

/** 致命错误：弹窗告知失败阶段与日志路径，关闭后退出（铁律 11：显式暴露）。 */
function showFatal(message: string): void {
  const stage = stageAdvice(startupStage);
  void dialog
    .showMessageBox({
      type: 'error',
      title: 'Coda 启动失败',
      message,
      detail: [
        `失败阶段：${stage.label}`,
        `数据目录：${dataDir()}`,
        `Python 运行时：${pythonRuntimeDir()}`,
        `后端日志：${backendLogPath()}`,
        `启动日志：${startupLogPath()}`,
        `安装日志：${installLogPath()}`,
        '',
        stage.advice,
      ].join('\n'),
    })
    .finally(() => {
      // 弹窗关闭后彻底退出：此时无托盘、窗口不可用，留着只是隐藏进程占端口
      app.quit();
    });
}

// ---- 托盘 ----
/**
 * 真正退出（单一入口）：置 isQuitting → 容错销毁托盘 → app.quit()。
 * 「退出」菜单项单击一次就走到这里：托盘图标当场摘掉（进程收尾前的几百毫秒里
 * 用户不会再看到/点到它），窗口 close 处理器据此放行关闭，will-quit 再优雅停后端。
 */
function quitApp(): void {
  isQuitting = true; // 让窗口 close 放行（不再隐藏到托盘），再走正常退出流程
  try {
    tray?.destroy();
  } catch {
    /* 托盘可能已销毁（重复触发退出）：忽略，不能挡住退出 */
  }
  tray = null;
  app.quit();
}

/** 托盘菜单：当前模式 + 连接远程设备 / 切回本机。每次右键重建（Windows 路径）。 */
function buildTrayMenu(): Menu {
  const mode = activeProfile ? `远程：${activeProfile.name}` : '本机';
  return Menu.buildFromTemplate([
    { label: `Coda ${app.getVersion()}（${mode}）`, enabled: false },
    { label: '打开主界面', click: () => showMainWindow() },
    { type: 'separator' },
    { label: '连接远程设备…', click: () => openConnectionManager() },
    {
      label: '切回本机',
      enabled: Boolean(activeProfile),
      click: () => void switchToLocal(),
    },
    { type: 'separator' },
    { label: '检查桌面端更新…', click: () => void checkForUpdatesManually() },
    { type: 'separator' },
    { label: '退出', click: () => quitApp() },
  ]);
}

/** 模式变化后刷新托盘（macOS / Linux 的常驻菜单；Windows 右键时重建）。 */
function rebuildTrayMenu(): void {
  if (!tray) return;
  const mode = activeProfile ? activeProfile.name : '本机';
  tray.setToolTip(`Coda 正在运行 · ${mode}（桌面端 ${app.getVersion()}）`);
  if (process.platform !== 'win32') tray.setContextMenu(buildTrayMenu());
}

function createTray(): void {
  if (tray) return;
  // 与网页同源的品牌图：macOS 模板图 / Windows 全彩 / Linux 品牌色剪影（见 trayIconPath）
  const iconPath = trayIconPath();
  if (!fs.existsSync(iconPath)) {
    // 图标缺失时宁可不出托盘也不能崩（后面还有 Dock/任务栏兜底）；但必须留下日志线索
    process.stdout.write('[desktop] 托盘图标缺失，跳过托盘创建\n');
    return;
  }
  const trayIcon = new Tray(iconPath);
  tray = trayIcon;
  trayIcon.setToolTip(`Coda 正在运行（桌面端 ${app.getVersion()}）`);

  if (process.platform === 'win32') {
    // Windows：左键单击 = 唤回/聚焦主窗口（最小化还原、隐藏显示、聚焦置前），绝不退出；
    // 右键 = 弹出同一份菜单，菜单项「退出」单击一次即彻底退出（quitApp）。
    //
    // 「退出需点两次」的根因在这里：Windows 对一次托盘右键会先后投递 WM_RBUTTONDOWN 与
    // WM_CONTEXTMENU 两条回调消息，Electron 把两者都按"右键"派发（notify_icon_host.cc
    // 的 case 列表共用）→ 'right-click' 事件触发两次；而 popUpContextMenu 的第一步就是
    // CloseContextMenu() 取消正在显示的菜单，Chromium 的 RunMenuAt 发现已有活动的
    // MenuController 时直接 Cancel 并返回、不再弹新菜单（menu_runner_impl.cc）→ 用户
    // 第一次点「退出」时菜单正在被拆掉，点击只把菜单关掉。这里对同一手势内的重复派发
    // 做去重（时间窗 250ms，自愈式，不依赖菜单关闭事件）保证一次右键只弹一次菜单。
    let menuShownAt = 0;
    trayIcon.on('right-click', () => {
      const now = Date.now();
      if (now - menuShownAt < 250) return;
      menuShownAt = now;
      trayIcon.popUpContextMenu(buildTrayMenu());
    });
    trayIcon.on('click', () => showMainWindow());
  } else {
    trayIcon.setContextMenu(buildTrayMenu());
    trayIcon.on('click', () => showMainWindow());
  }
}

let isQuitting = false;
app.on('before-quit', () => {
  isQuitting = true;
});

// ---- 退出清理：优雅停后端（只拦一次，stop 完成后放行） ----
let quitPending = false;
app.on('will-quit', (event) => {
  disposeAutoUpdate();
  if (restartWatcher) {
    clearInterval(restartWatcher);
    restartWatcher = null;
  }
  if (!backend || quitPending) return;
  quitPending = true;
  event.preventDefault();
  const handle = backend;
  backend = null; // 防重入：第二次 will-quit 直接放行
  void handle.stop().finally(() => app.quit());
});

// ---- macOS 惯例 ----
app.on('activate', () => {
  showMainWindow();
});

// ---- 开发快捷键 ----
app.on('web-contents-created', (_e, contents) => {
  contents.on('before-input-event', (event, input) => {
    // 打包版禁用 DevTools 快捷键；开发模式保留（isPackaged 判断）
    if (app.isPackaged && input.key === 'F12') event.preventDefault();
  });
});

// 导航守卫：壳内只允许本机后端与当前激活的远程 origin，其余一律交给系统浏览器。
// 远程 UI 由远端服务器提供自己的前端；壳不代理、不改路径，但也不让任意页面把窗口带走。
app.on('web-contents-created', (_e, contents) => {
  contents.setWindowOpenHandler(({ url }) => {
    if (isAllowedNavigation(url)) return { action: 'allow' };
    void shell.openExternal(url);
    return { action: 'deny' };
  });
  contents.on('will-navigate', (event, url) => {
    if (isAllowedNavigation(url)) return;
    event.preventDefault();
    void shell.openExternal(url);
  });
});
