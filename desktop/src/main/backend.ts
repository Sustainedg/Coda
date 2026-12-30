/**
 * 后端子进程管理：spawn uvicorn、追踪、优雅退出、Windows 进程树清理。
 *
 * 铁律 10：子进程要能优雅退出（SIGTERM + 超时强杀）；
 * Windows 上 uvicorn 不会自己杀孙子进程（CLI 内核），必须杀整棵树。
 *
 * P0 起 stdout / stderr 除了转发主进程，还落盘到 userData/backend.log
 * （追加写、每次启动带分隔头、5MB×2 轮转）—— GUI 启动时主进程 stdout 不可见，
 * 失败只能靠日志文件定位（铁律 11）。
 *
 * ⚠ execv 陷阱（selfupdate.py 的 schedule_restart 用 os.execv 原地重启）：
 * execv 保持同一个 PID —— 后端进程**不会退出**，Electron 看不到 exit 事件。
 * 因此本模块还提供 `watchRestart`：让主进程能感知「后端自己换了」
 * （靠轮询版本号变化，而不是等 exit 事件，那个永远不会来）。
 */
import { spawn, type ChildProcess } from 'node:child_process';
import * as fs from 'node:fs';
import * as path from 'node:path';
import { dataDir, backendLogPath } from './paths';
import { desktopRuntimeEnv } from './runtimeEnv';

export interface SpawnOptions {
  port: number;
  /** 后端应用根（releases/current 的 backend；源码模式 = 仓库 backend/）。 */
  backendRoot: string;
  /**
   * 跑后端的解释器：内置运行时（依赖已预装）或 userData 里的 venv python。
   * 由 pythonRuntime.ensurePythonRuntime 决定，别在这里自己猜。
   */
  python: string;
  /** 桌面本机会话令牌：后端据此放行本机页面，不关闭鉴权。 */
  localSessionToken: string;
  /**
   * 允许局域网访问：后端额外监听 0.0.0.0，让远端 Coda 能把对话派发到本机执行。
   *
   * 关（默认）时后端**只**监听 127.0.0.1，别的机器连不上。开了之后后端侧还有
   * 一道闸门（``app/lan_guard.py``）：对局域网放行设备域接口与对外 MCP 端点
   * ``/api/mcp``（均需各自令牌鉴权；``/api/mcp-tokens`` 与其余接口一律 403）。
   */
  lanAccess?: boolean;
  /** 桌面壳版本（写进日志分隔头，方便对着 startup.log 找同一轮启动）。 */
  shellVersion?: string;
  /** 是否打包态（打包态直跑只读 app-backend 时据预编译字节码禁止运行期回写）。 */
  packaged?: boolean;
}

export interface BackendHandle {
  child: ChildProcess;
  /**
   * 后端进程是否还在运行：spawn 成功且未退出。
   * spawn 失败（AV 拦截等）不触发 exit 事件、exitCode 保持 null，必须单独跟踪，
   * 否则健康检查会把「从没起来过的进程」当成「还在慢慢初始化」干等到总超时。
   */
  isAlive: () => boolean;
  /** 优雅停止：SIGTERM/杀树 + 宽限期后强杀（Windows 直接 taskkill /T /F，无优雅期）。 */
  stop: (graceMs?: number) => Promise<void>;
}

/** 后端日志的单文件大小上限；超过就轮转（backend.log → backend.log.1，只保两份）。 */
const LOG_ROTATE_BYTES = 5 * 1024 * 1024;

/**
 * 检查后端目录是否已带构建期预编译的字节码（app/__pycache__）。
 * 打包态据此注入 PYTHONDONTWRITEBYTECODE，避免运行期往安装目录写 .pyc。
 */
function precompiledBytecodeReady(backendRoot: string): boolean {
  try {
    return fs.statSync(path.join(backendRoot, 'app', '__pycache__')).isDirectory();
  } catch {
    return false;
  }
}

/**
 * 按大小轮转：`backend.log` 超过 5MB 时把旧的挪成 `backend.log.1`（原 .1 丢弃）。
 * 尽力而为——轮转失败绝不能影响启动，只打一行主进程日志。
 */
function rotateLogIfNeeded(file: string): void {
  try {
    const stat = fs.statSync(file);
    if (stat.size < LOG_ROTATE_BYTES) return;
    try {
      fs.rmSync(`${file}.1`);
    } catch {
      /* 旧 .1 不存在：正常 */
    }
    fs.renameSync(file, `${file}.1`);
  } catch {
    /* 文件不存在（首启）：无需轮转 */
  }
}

/**
 * 打开后端日志写入流：先轮转，再追加一行分隔头（时间 / 壳版本 / 端口 / python）。
 * 打不开就返回 null（启动页还能看，主进程 stdout 在 CI / 开发模式仍可见）。
 */
function openBackendLog(opts: SpawnOptions): fs.WriteStream | null {
  const file = backendLogPath();
  try {
    rotateLogIfNeeded(file);
    const stream = fs.createWriteStream(file, { flags: 'a' });
    // 写流错误是**异步 'error' 事件**，try/catch 抓不到；没有监听器时 Node 会
    // 把它当未处理异常抛出，直接带走主进程。埋点绝不能反过来拦住启动。
    stream.on('error', (err) => {
      process.stdout.write(
        `[backend] 后端日志写入失败（${err.message}），后续仅转发主进程 stdout\n`,
      );
    });
    stream.write(
      [
        `\n===== ${new Date().toISOString()} 后端启动 port=${opts.port} ` +
          `shell=${opts.shellVersion ?? 'dev'} python=${opts.python} =====\n`,
      ].join(''),
    );
    return stream;
  } catch (err) {
    process.stdout.write(`[backend] 日志文件打不开（${(err as Error).message}），仅转发主进程 stdout\n`);
    return null;
  }
}

/**
 * 感知后端 execv 自更新（界面里点「安装更新」后发生）。
 *
 * execv 保持同一个 PID：进程不退出，Electron 永远等不到 exit 事件。
 * 所以改用「版本号轮询」：/api/health 的 version 变了 = 后端换了新版本，
 * 此时应重新加载窗口页面（前端静态资源已换血）。
 */
export function watchBackendRestart(
  port: number,
  initialVersion: string,
  onRestarted: () => void,
): NodeJS.Timeout {
  let lastVersion = initialVersion;
  // 10 秒一拍：execv 后服务最多几秒恢复，页面刷新晚几秒无伤大雅
  return setInterval(() => {
    void fetch(`http://127.0.0.1:${port}/api/health`)
      .then((res) => (res.ok ? (res.json() as Promise<{ version?: string }>) : null))
      .then((body) => {
        const version = body?.version;
        if (version && version !== lastVersion) {
          lastVersion = version;
          onRestarted();
        }
      })
      .catch(() => undefined); // 服务重启窗口期探测失败很正常，静默重试
  }, 10_000);
}

/** Windows 下杀整棵进程树（taskkill /T /F），否则会留孤儿 uvicorn。 */
function killTree(pid: number, force: boolean): void {
  if (process.platform === 'win32') {
    spawn('taskkill', ['/PID', String(pid), '/T', '/F'], { stdio: 'ignore' });
    return;
  }
  try {
    // detached:true 时负 pid = 整个进程组，一锅端；进程不在组里再退化为直杀
    process.kill(-pid, force ? 'SIGKILL' : 'SIGTERM');
  } catch {
    try {
      process.kill(pid, force ? 'SIGKILL' : 'SIGTERM');
    } catch {
      /* 已退出：无事可做 */
    }
  }
}

/** 拉起后端（uvicorn）。要求 venv 已就绪（pythonRuntime.ts 负责）。 */
export function spawnBackend(opts: SpawnOptions): BackendHandle {
  const child = spawn(
    opts.python,
    [
      '-m', 'uvicorn', 'app.main:app',
      // 默认只听本机；开了「允许局域网访问」才额外对外（后端有 lan_guard 收窄暴露面）。
      '--host', opts.lanAccess ? '0.0.0.0' : '127.0.0.1',
      '--port', String(opts.port),
      '--app-dir', opts.backendRoot,
    ],
    {
      // detached + unix 进程组：退出时 kill(-pid) 一次带走全组
      detached: process.platform !== 'win32',
      windowsHide: true,
      env: {
        ...process.env,
        // 内置 Node / npm 全局前缀 / PATH 前置（M4：内核安装与运行不依赖系统 Node）。
        // 后端进程继承这份环境，`runtime/provisioning` 起 npm、执行层 spawn 内核时都用它。
        ...desktopRuntimeEnv(),
        CODA_PORT: String(opts.port),
        CODA_DATA_DIR: dataDir(),
        // 启动分段计时：后端模块加载完成时据此打印「距 spawn 耗时」，便于定位慢启动。
        CODA_SPAWN_TS_MS: String(Date.now()),
        // 平台本机回连地址（内置「系统管理 MCP」子进程用它访问管理接口）。
        // 严禁改成局域网 IP：否则本机子进程会以非回环来源访问管理接口，被 lan_guard 403 拦截。
        CODA_PUBLIC_BASE_URL: `http://127.0.0.1:${opts.port}`,
        // 本机免登录：不关鉴权，只把「本机会话令牌」交给后端。
        CODA_DESKTOP_LOCAL: '1',
        CODA_DESKTOP_SESSION_TOKEN: opts.localSessionToken,
        // 局域网暴露面闸门：只在允许局域网访问时打开（后端据此放行设备域接口与
        // 对外 MCP 端点 /api/mcp；/api/mcp-tokens 与其余接口仍一律 403）。
        // 不硬编码 CODA_DESKTOP_LAN_MCP_ENABLED，保留外部环境变量设为 false 的关闭能力。
        CODA_DESKTOP_LAN: opts.lanAccess ? '1' : '0',
        CODA_REGISTRATION_OPEN: 'false',
        PYTHONUNBUFFERED: '1',
        // Windows 默认按系统代码页（GBK）输出，主进程按 UTF-8 解码；
        // 不设置会让 backend.log 里的中文全部乱码。
        PYTHONUTF8: '1',
        PYTHONIOENCODING: 'utf-8',
        // 打包态直跑只读 app-backend：安装目录里已有构建期预编译的 .pyc，
        // 禁止运行期回写 __pycache__（安装目录可能只读或被安全软件拦截）。
        ...(opts.packaged && precompiledBytecodeReady(opts.backendRoot)
          ? { PYTHONDONTWRITEBYTECODE: '1' }
          : {}),
        // 内置解释器的依赖版本必须自成一体：用户目录的 site-packages
        // （%APPDATA%\Python\Python311\site-packages）默认排在内置 site-packages
        // **之前**，客户机上残留的旧 typing_extensions 曾把打包的 4.16 遮蔽掉
        // （anyio import sentinel 失败、后端秒退）。PYTHONNOUSERSITE=1 禁用该目录；
        // PYTHONHOME/PYTHONPATH 一并清空，防外部注入破坏解释器的路径推导。
        PYTHONNOUSERSITE: '1',
        PYTHONHOME: '',
        PYTHONPATH: '',
        // 继承用户 PATH：内核（claude / codex / gemini）与 node 要能被 provisioning 找到
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    },
  );
  if (!child.stdout || !child.stderr) {
    // stdio 配置决定了这两个流必在；防御性检查
    throw new Error('后端子进程的 stdio 流缺失（内部错误）');
  }
  child.stdout.setEncoding('utf8');
  child.stderr.setEncoding('utf8');
  // 落盘 + 转发：GUI 启动时主进程 stdout 用户看不到，backend.log 是唯一现场。
  // CI 冒烟（CODA_DESKTOP_SMOKE=1）与开发模式保持纯转发，日志照写不误。
  const logStream = openBackendLog(opts);
  const log = (line: string): void => {
    process.stdout.write(`[backend] ${line}`);
    if (logStream && !logStream.destroyed) {
      logStream.write(`[backend] ${line}`);
    }
  };
  child.stdout.on('data', log);
  child.stderr.on('data', log);
  // spawn 失败（ENOENT / EACCES / AV 拦截）：没有 exit 事件，exitCode 也不会被置位。
  // 单独跟踪「确实起过」，让健康检查能立即失败而不是干等总超时。
  let spawnFailed = false;
  child.on('error', (err) => {
    spawnFailed = true;
    log(`后端进程启动失败：${err.message}\n`);
    if (logStream && !logStream.destroyed) {
      logStream.end();
    }
  });
  child.on('exit', (code, signal) => {
    log(`后端进程退出 code=${code} signal=${signal}\n`);
    if (logStream && !logStream.destroyed) {
      logStream.end();
    }
  });
  const isAlive = (): boolean =>
    !spawnFailed && child.exitCode === null && child.signalCode === null;

  /** 等子进程真正退出（或超时）；迁移数据目录前必须确保 SQLite 已释放文件。 */
  const waitExit = (ms: number): Promise<void> =>
    new Promise<void>((resolve) => {
      if (child.exitCode !== null || child.signalCode !== null) {
        resolve();
        return;
      }
      const timer = setTimeout(resolve, ms);
      child.once('exit', () => {
        clearTimeout(timer);
        resolve();
      });
    });

  const stop = async (graceMs = 5_000): Promise<void> => {
    if (child.exitCode !== null || child.signalCode !== null) return; // 已退出
    const pid = child.pid;
    if (pid === undefined) return;
    if (process.platform === 'win32') {
      killTree(pid, true); // taskkill /T 连树带杀（/F 无优雅概念）
      await waitExit(5_000);
      return;
    }
    killTree(pid, false);
    await new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        killTree(pid, true);
        // SIGKILL 后再等一小段：迁移数据目录要复制 SQLite，句柄没释放会拿到半写文件。
        void waitExit(2_000).then(resolve);
      }, graceMs);
      child.once('exit', () => {
        clearTimeout(timer);
        resolve();
      });
    });
  };
  return { child, isAlive, stop };
}
