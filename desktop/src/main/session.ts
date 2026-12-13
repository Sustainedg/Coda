/**
 * 桌面本机模式的一次性会话令牌。
 *
 * 为什么不用「关闭鉴权」：桌面库里的对话 / 智能体都按 `owner_id` 归属，关掉鉴权会
 * 让老用户的数据变成无主；127.0.0.1 对同机其他进程也可达，裸接口不安全。这里每次
 * 启动生成一个新令牌，只有壳自己知道，并通过 preload 注入给本机页面。
 *
 * 令牌不落盘：重启即换新，进程退出后旧令牌自然失效。
 */
import { ipcMain, type IpcMainEvent, type IpcMainInvokeEvent } from 'electron';
import { randomBytes } from 'node:crypto';

let localSessionToken = '';

/** 生成并记住本次启动的本机会话令牌（必须在 spawn 后端之前调用）。 */
export function createLocalSessionToken(): string {
  localSessionToken = randomBytes(32).toString('hex');
  return localSessionToken;
}

/**
 * 判断 URL 是否是**本次启动的**本机后端页面。
 *
 * 只认指定端口，不认「任意 127.0.0.1:xxxx」：同机其他进程也可能在回环上起服务，
 * 不能因为 URL 长得像本机就把令牌交出去。`port` 为空（启动早期）时一律返回 false。
 */
function isLocalAppUrl(url: string, port: number | null): boolean {
  if (!port) return false;
  try {
    const parsed = new URL(url);
    return (
      parsed.protocol === 'http:' &&
      (parsed.hostname === '127.0.0.1' || parsed.hostname === 'localhost') &&
      parsed.port === String(port)
    );
  } catch {
    return false;
  }
}

/** 取发起 IPC 的页面 URL（不同 Electron 版本里 senderFrame 可能为空）。 */
function senderUrl(event: IpcMainEvent | IpcMainInvokeEvent): string {
  return event.senderFrame?.url ?? event.sender.getURL();
}

/** 判断 IPC 是否来自本机后端页面；远程页面 / splash / 其他回环端口一律拒绝。 */
export function isTrustedLocalSender(
  event: IpcMainEvent | IpcMainInvokeEvent,
  port: number | null,
): boolean {
  // 只按 origin + 端口判断：Electron 不同版本里 senderFrame 与 mainFrame 的对象身份
  // 不保证可比较，硬比会误伤正常页面。
  return isLocalAppUrl(senderUrl(event), port);
}

/** 判断 IPC 是否来自当前**激活的远程页面**（导航守卫 / 连接管理入口用）。 */
export function isTrustedRemoteSender(
  event: IpcMainEvent | IpcMainInvokeEvent,
  remoteOrigin: string | null,
): boolean {
  if (!remoteOrigin) return false;
  try {
    return new URL(senderUrl(event)).origin === remoteOrigin;
  } catch {
    return false;
  }
}

/** 判断 IPC 是否来自本机页面或当前远程页面。 */
export function isTrustedAppSender(
  event: IpcMainEvent | IpcMainInvokeEvent,
  port: number | null,
  remoteOrigin: string | null,
): boolean {
  return isTrustedLocalSender(event, port) || isTrustedRemoteSender(event, remoteOrigin);
}

/**
 * 注册会话令牌 IPC。
 *
 * 两种页面各拿各的令牌：
 * - 本机页面 → 本次启动的一次性会话令牌；
 * - 当前激活的远程页面 → 配对换来的设备令牌（其它 origin 一律 null）。
 *
 * 用 `sendSync` 而不是异步：preload 需要在页面脚本执行前把令牌写进 localStorage，
 * AuthGate 首屏才会直接拿到登录态，不会闪一下登录页。
 */
export function registerSessionIpc(
  currentPort: () => number | null,
  remoteTokenForOrigin?: (origin: string) => string | null,
): void {
  ipcMain.on('desktop-session:token', (event) => {
    const url = senderUrl(event);
    if (isLocalAppUrl(url, currentPort())) {
      event.returnValue = localSessionToken;
      return;
    }
    if (remoteTokenForOrigin) {
      try {
        event.returnValue = remoteTokenForOrigin(new URL(url).origin);
        return;
      } catch {
        // 畸形 URL：当不可信页面处理。
      }
    }
    event.returnValue = null;
  });
}
