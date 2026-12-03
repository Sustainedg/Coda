/**
 * 健康检查轮询：等本地 uvicorn 就绪再加载页面（M1 的就绪门控）。
 *
 * 后端 `/api/health` 免鉴权（system.py 里无 current_user 依赖），适合做探活。
 *
 * P0 起是「进程感知」的：
 *   - 后端进程还活着 → 慢初始化是合法的，按总超时（默认 180 秒）继续等；
 *   - 后端进程已退出 → 立即失败并带上退出码，不再空转 180 秒。
 * 总超时可用 CODA_HEALTH_TIMEOUT_MS 覆盖（慢机器 / 客户机现场调参用）。
 */
import * as http from 'node:http';

/** 默认总超时：慢机器 / 技能播种（内核子进程最长 120/300 秒）都合法，60 秒必然误报。 */
const DEFAULT_TIMEOUT_MS = 180_000;

export interface HealthInfo {
  version: string;
}

/** 单次探测 `/api/health`；成功返回版本信息，失败返回 null（不抛错，交给轮询重试）。 */
function probe(port: number, timeoutMs: number): Promise<HealthInfo | null> {
  return new Promise((resolve) => {
    const req = http.get(
      { host: '127.0.0.1', port, path: '/api/health', timeout: timeoutMs },
      (res) => {
        // 只要 200 才算就绪；其他状态码（含被代理劫持的响应）一律视为未就绪
        if (res.statusCode !== 200) {
          res.resume();
          resolve(null);
          return;
        }
        const chunks: Buffer[] = [];
        res.on('data', (c: Buffer) => chunks.push(c));
        res.on('end', () => {
          try {
            const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
            resolve({ version: String(body.version ?? '') });
          } catch {
            resolve(null);
          }
        });
      },
    );
    req.on('timeout', () => {
      req.destroy();
      resolve(null);
    });
    req.on('error', () => resolve(null));
  });
}

export interface WaitOptions {
  /** 轮询间隔（毫秒），默认 500。 */
  intervalMs?: number;
  /** 最长等待（毫秒），默认 180_000；优先读 CODA_HEALTH_TIMEOUT_MS 环境变量。 */
  timeoutMs?: number;
  /** 每次探测的超时（毫秒），默认 2_000。 */
  probeTimeoutMs?: number;
  /** 可选：后端进程是否还活着；活着才继续等，已退出立即失败。 */
  isAlive?: () => boolean;
  /** 可选：进程退出码非零时的补充信息（拼进错误，方便定位崩溃原因）。 */
  exitCode?: () => number | null;
  /** 可选：进度回调（已等待秒数，每轮询间隔触发一次），驱动启动页显示秒数。 */
  onProgress?: (waitedSeconds: number) => void;
  /** 可选：拿到版本号时回调一次（用于日志/启动页展示）。 */
  onVersion?: (info: HealthInfo) => void;
}

/** 解析总超时：显式传参 > CODA_HEALTH_TIMEOUT_MS > 默认 180 秒。 */
function resolveTimeoutMs(explicit?: number): number {
  if (typeof explicit === 'number' && explicit > 0) return explicit;
  const env = Number.parseInt(process.env.CODA_HEALTH_TIMEOUT_MS ?? '', 10);
  if (Number.isFinite(env) && env > 0) return env;
  return DEFAULT_TIMEOUT_MS;
}

/**
 * 轮询直到 `/api/health` 返回 200。
 * @throws Error 后端进程退出（带退出码）或总超时仍不就绪时抛出，由调用方显式展示（铁律 11）
 */
export async function waitForHealth(port: number, opts: WaitOptions = {}): Promise<HealthInfo> {
  const interval = opts.intervalMs ?? 500;
  const timeoutMs = resolveTimeoutMs(opts.timeoutMs);
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    // 进程感知：后端进程没了就没必要再等 —— 立即失败并带上退出码。
    if (opts.isAlive && !opts.isAlive()) {
      const code = opts.exitCode?.();
      const detail = code === null || code === undefined ? '退出码未知' : `退出码 ${code}`;
      throw new Error(`后端进程启动后即退出（${detail}），完整日志见 backend.log`);
    }
    const info = await probe(port, opts.probeTimeoutMs ?? 2_000);
    if (info) {
      opts.onVersion?.(info);
      return info;
    }
    opts.onProgress?.(Math.round((timeoutMs - (deadline - Date.now())) / 1000));
    await sleep(interval);
  }
  // 注意：这里拼的是「配置的秒数」，不是 deadline 时间戳（旧实现把绝对时间戳当秒数
  // 拼进文案，现场弹「后端 17xxxxxxxx s 内未就绪」，用户完全看不懂）。
  throw new Error(
    `后端 ${Math.round(timeoutMs / 1000)}s 内未就绪（127.0.0.1:${port}/api/health）。` +
      '后端可能仍在初始化，请查看 backend.log；如机器较慢可设置环境变量 CODA_HEALTH_TIMEOUT_MS 加宽',
  );
}

function sleep(ms: number): Promise<void> {
  return new Promise((r) => setTimeout(r, ms));
}
