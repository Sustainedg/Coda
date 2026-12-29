/**
 * 对外 MCP 客户端配置的纯函数工具：端点规整、回环判断、stdio 代理路径提取与
 * 三种客户端配置片段拼装。
 *
 * 输出格式必须与后端 ``backend/app/mcp_server/api.py:_client_config()`` 保持一致；
 * 这里只负责纯计算，不依赖 React，也不碰网络与剪贴板。
 */

/** 清理端点首尾空白与末尾多余斜杠。 */
function cleanEndpoint(raw: string): string {
  return (raw ?? '').trim().replace(/\/+$/, '')
}

/**
 * 规整外部 MCP 端点地址。
 *
 * - 去除首尾空白与末尾多余 ``/``；
 * - 为空时回退 ``fallback``；
 * - 已以 ``/api/mcp`` 结尾时直接返回；
 * - 不含 ``/api/mcp`` 且 URL 路径为空或 ``/`` 时自动补全 ``/api/mcp``；
 *   已有其他自定义反代路径则原样保留，不做错误篡改。
 */
export function normalizeMcpEndpoint(raw: string, fallback: string): string {
  const value = cleanEndpoint(raw) || cleanEndpoint(fallback)
  if (!value) return ''
  if (value.endsWith('/api/mcp')) return value
  if (value.includes('/api/mcp')) return value
  try {
    const parsed = new URL(value)
    if (parsed.pathname === '' || parsed.pathname === '/') {
      return `${value}/api/mcp`
    }
  } catch {
    // 非法 URL 原样返回，交给用户继续编辑
  }
  return value
}

/** 判断端点是否指向本机回环地址（解析失败按非回环处理）。 */
export function isLoopbackEndpoint(url: string): boolean {
  try {
    const hostname = new URL(url).hostname.toLowerCase()
    return (
      hostname === '127.0.0.1' ||
      hostname === 'localhost' ||
      hostname === '::1' ||
      hostname === '[::1]'
    )
  } catch {
    return false
  }
}

/** 从后端签发的 stdio 代理配置里提取 Python 脚本绝对路径；取不到返回 null。 */
export function extractProxyScriptPath(stdioProxyJson: string): string | null {
  try {
    const parsed = JSON.parse(stdioProxyJson) as {
      mcpServers?: { coda?: { args?: unknown } }
    }
    const args = parsed?.mcpServers?.coda?.args
    const first = Array.isArray(args) ? args[0] : undefined
    return typeof first === 'string' && first.trim() ? first : null
  } catch {
    return null
  }
}

/** 按目标端点与明文令牌拼装三种客户端配置片段（与后端格式一致）。 */
export function buildMcpClientConfig(
  endpoint: string,
  rawToken: string,
  proxyScriptPath?: string | null,
): { claude_code: string; mcp_json: string; stdio_proxy: string } {
  const claudeCode = `claude mcp add --transport http coda ${endpoint} --header "Authorization: Bearer ${rawToken}"`
  const mcpJson = JSON.stringify(
    {
      mcpServers: {
        coda: {
          url: endpoint,
          headers: { Authorization: `Bearer ${rawToken}` },
        },
      },
    },
    null,
    2,
  )
  const stdioProxy = JSON.stringify(
    {
      mcpServers: {
        coda: {
          command: 'python3',
          args: [proxyScriptPath || 'scripts/mcp/coda_mcp_proxy.py'],
          env: {
            CODA_MCP_URL: endpoint,
            CODA_MCP_TOKEN: rawToken,
          },
        },
      },
    },
    null,
    2,
  )
  return {
    claude_code: claudeCode,
    mcp_json: mcpJson,
    stdio_proxy: stdioProxy,
  }
}
