/**
 * 构建前准备：把 backend/ + frontend/dist/ 组装成「主项目同构」的源码包。
 *
 * electron-builder 的 extraResources 只会做目录拷贝，这里负责确保：
 *   1. frontend/dist 存在（没构建过就先跑一次前端 build）
 *   2. backend/ 干净（剔除 data/ .venv/ __pycache__/ tests/，和 release.sh 的排除清单对齐）
 */
import { execSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const root = path.resolve(import.meta.dirname, '..', '..');
const dist = path.join(root, 'frontend', 'dist');
const mcpScripts = path.join(root, 'scripts', 'mcp');

// 内置 MCP 脚本必须随后端源码包一起分发：builtin_mcp.py 的 _ROOT 指向版本目录，
// 脚本落在 <版本目录>/scripts/mcp。少拷这一层，桌面端的内置 MCP 会全部起不来。
if (!fs.existsSync(mcpScripts)) {
  throw new Error(`缺少内置 MCP 脚本目录：${mcpScripts}`);
}
for (const name of [
  'image_mcp_server.py',
  'coda_admin_mcp_server.py',
  'task_card_mcp_server.py',
  'coda_mcp_proxy.py',
]) {
  if (!fs.existsSync(path.join(mcpScripts, name))) {
    throw new Error(`内置 MCP 脚本缺失：${path.join(mcpScripts, name)}`);
  }
}

if (!fs.existsSync(dist)) {
  console.log('→ frontend/dist 不存在，先构建前端');
  execSync('npm run build', { cwd: path.join(root, 'frontend'), stdio: 'inherit' });
} else {
  console.log('→ frontend/dist 已存在（如需更新请先 npm run build）');
}
console.log('✓ 后端源码包就绪（electron-builder extraResources 负责拷贝与过滤）');
