/**
 * 本机的局域网地址（远端要连本机时填的就是它）。
 *
 * 为什么放在这里而不是后端：地址取决于**这台机器的网络环境**，桌面壳最清楚；
 * 后端自己看到的 source address 不能代表「别人该怎么连我」。
 */
import { networkInterfaces } from 'node:os';

/**
 * 列出本机可被局域网访问的 IPv4 地址（`http://<ip>:<port>`）。
 *
 * 只取 IPv4 且跳过回环 / 内部网卡（docker0、veth 这类虚拟网卡对用户没意义，
 * 还会把一串没用的地址塞进界面）。虚拟网卡（VPN / Tailscale）同样可能出现，
 * 这里一并列出 —— 用户自己知道哪个能用。
 */
export function lanAddresses(port: number): string[] {
  const result: string[] = [];
  const interfaces = networkInterfaces();
  for (const entries of Object.values(interfaces)) {
    for (const entry of entries ?? []) {
      // Node 18+ 的 family 是字符串 'IPv4'；老版本是数字 4。
      const isIpv4 = entry.family === 'IPv4' || (entry.family as unknown) === 4;
      if (!isIpv4 || entry.internal) continue;
      result.push(`http://${entry.address}:${port}`);
    }
  }
  return result.sort();
}
