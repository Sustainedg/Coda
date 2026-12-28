/**
 * MCP 返工回归测试（R1 / R2 / R5）。
 *
 * 直接使用仓库内已有的 esbuild 编译 TS / TSX，不新增任何 npm 依赖、不改 package.json。
 * 运行：node frontend/tests/mcp-rework.test.mjs
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'

const here = path.dirname(fileURLToPath(import.meta.url))
const frontendRoot = path.resolve(here, '..')
const srcRoot = path.join(frontendRoot, 'src')
const req = createRequire(path.join(frontendRoot, 'package.json'))
const esbuild = req('esbuild')
const React = req('react')
const { renderToStaticMarkup } = req('react-dom/server')

/** 把 src 下的 TS / TSX 编译成 CJS 并注入依赖映射。 */
function compileSource(relativeFile, requireMap = {}) {
  const file = path.join(srcRoot, relativeFile)
  const source = fs.readFileSync(file, 'utf8')
  const loader = relativeFile.endsWith('.tsx') ? 'tsx' : 'ts'
  const code = esbuild.transformSync(source, {
    loader,
    format: 'cjs',
    jsx: 'automatic',
    target: 'node20',
  }).code
  const mod = { exports: {} }
  const localRequire = (name) => {
    if (Object.prototype.hasOwnProperty.call(requireMap, name)) return requireMap[name]
    return req(name)
  }
  Function('module', 'exports', 'require', code)(mod, mod.exports, localRequire)
  return mod.exports
}

const mcpHelpers = compileSource('lib/mcp.ts')
const mcpBindings = compileSource('lib/mcpBindings.ts', {
  './api': {
    api: {},
    ApiError: class ApiError extends Error {
      constructor(status, message) {
        super(message)
        this.status = status
      }
    },
  },
  './auth': { getAccessToken: () => null },
  './mcp': mcpHelpers,
})
const editor = compileSource('components/McpBindingEditor.tsx', {
  '../lib/types': {},
  '../lib/mcpBindings': mcpBindings,
  '../lib/mcp': mcpHelpers,
  './Icons': { CloseIcon: () => null, McpIcon: () => null },
  './McpPicker': { McpPicker: () => null, McpRoutePill: () => null },
})

const binding = (mcpServerId, identityId = null) => ({ mcpServerId, identityId })
const ids = (items) => items.map((item) => item.mcpServerId)

const results = []
function test(name, fn) {
  fn()
  results.push(name)
  console.log(`ok - ${name}`)
}

// ---------------------------------------------------------------------------
// R5：409 版本冲突的三方合并
// ---------------------------------------------------------------------------

test('R5 三方合并：基线 [A]、本地 []、最新 [A,C] 保留他人新增的 C 且保持本地删除 A', () => {
  const baseline = [binding('A')]
  const local = []
  const latest = [binding('A'), binding('C')]
  const merge = mcpBindings.threeWayMergeBindings(baseline, local, latest)
  assert.deepEqual(ids(merge.merged), ['C'])
  assert.equal(merge.merged.some((item) => item.mcpServerId === 'C'), true)
  assert.equal(merge.merged.some((item) => item.mcpServerId === 'A'), false)
  assert.equal(merge.ok, true)
  assert.equal(merge.unresolved, false)
  assert.deepEqual(merge.conflicts, [])
  // 别名入口保持同样语义
  const alias = mcpBindings.mergeBindingDraftOnConflict(baseline, local, latest)
  assert.deepEqual(alias.merged, merge.merged)
})

test('R5 三方合并：本地新增 B 与服务端新增 C 同时保留，顺序稳定', () => {
  const merge = mcpBindings.threeWayMergeBindings(
    [binding('A')],
    [binding('A'), binding('B')],
    [binding('A'), binding('C')],
  )
  assert.deepEqual(ids(merge.merged), ['A', 'B', 'C'])
  assert.equal(merge.ok, true)
  assert.equal(merge.unresolved, false)
})

test('R5 三方合并：同一服务两边改成不同身份列为冲突，未确认时不可全量提交', () => {
  const baseline = [binding('I', 'id1')]
  const local = [binding('I', 'id2')]
  const latest = [binding('I', 'id3')]
  const merge = mcpBindings.threeWayMergeBindings(baseline, local, latest)
  assert.equal(merge.conflicts.length, 1)
  const conflict = merge.conflicts[0]
  assert.equal(conflict.mcpServerId, 'I')
  assert.equal(conflict.kind, 'identity_conflict')
  assert.equal(conflict.baseline.identityId, 'id1')
  assert.equal(conflict.local.identityId, 'id2')
  assert.equal(conflict.latest.identityId, 'id3')
  // 冲突未确认：ok=false / unresolved=true，调用方必须禁止未确认的全量保存
  assert.equal(merge.ok, false)
  assert.equal(merge.unresolved, true)
  assert.equal(merge.preference, null)

  const preferLocal = mcpBindings.threeWayMergeBindings(baseline, local, latest, {
    prefer: 'local',
  })
  assert.equal(preferLocal.ok, true)
  assert.equal(preferLocal.unresolved, false)
  assert.deepEqual(preferLocal.merged, [binding('I', 'id2')])

  const preferLatest = mcpBindings.threeWayMergeBindings(baseline, local, latest, {
    prefer: 'latest',
  })
  assert.equal(preferLatest.ok, true)
  assert.deepEqual(preferLatest.merged, [binding('I', 'id3')])
})

test('R5 三方合并：一边删除一边修改列为冲突，未确认时同样禁止提交', () => {
  const deleteModify = mcpBindings.threeWayMergeBindings(
    [binding('I', 'id1')],
    [],
    [binding('I', 'id2')],
  )
  assert.equal(deleteModify.ok, false)
  assert.equal(deleteModify.unresolved, true)
  assert.equal(deleteModify.conflicts.length, 1)
  assert.equal(deleteModify.conflicts[0].kind, 'delete_modify')
  // 无冲突的合并仍可正常消解
  const resolved = mcpBindings.threeWayMergeBindings(
    [binding('I', 'id1'), binding('A')],
    [binding('A')],
    [binding('I', 'id2'), binding('C')],
    { prefer: 'latest' },
  )
  assert.equal(resolved.ok, true)
  assert.deepEqual(ids(resolved.merged), ['I', 'C'])
})

test('R5 409 类型区分：版本号变化才算版本冲突，版本未变是普通业务 409', () => {
  assert.equal(mcpBindings.classifyMcpSaveConflict(1, 2), 'version')
  assert.equal(mcpBindings.classifyMcpSaveConflict(2, 1), 'version')
  assert.equal(mcpBindings.classifyMcpSaveConflict(1, 1), 'business')
  // 业务 409 不做变基合并：调用方看到该分类后只刷新并保留草稿
  const source = fs.readFileSync(path.join(srcRoot, 'lib/mcpBindings.ts'), 'utf8')
  assert.match(source, /classifyMcpSaveConflict\(baseRevision, freshRevision\) === 'version'/)
})

// ---------------------------------------------------------------------------
// R2：草稿换核的校验与 expected_type_id
// ---------------------------------------------------------------------------

const servers = [
  { id: 'A', name: 'A', auth_mode: 'none', transport: 'http', available: true, enabled: true },
  { id: 'B', name: 'B', auth_mode: 'none', transport: 'sse', available: true, enabled: true },
  {
    id: 'I',
    name: 'I',
    auth_mode: 'identity',
    transport: 'http',
    available: true,
    enabled: true,
    url: 'https://example.test/mcp',
    binding_policy: 'reusable',
  },
]
const routePreviewByServer = {
  A: { route: 'direct', reason_code: 'native_supported', can_add: true },
  B: { route: 'direct', reason_code: 'native_supported', can_add: true },
  I: { route: 'direct', reason_code: 'native_supported', can_add: true },
}
const identitiesByServer = {
  I: ['id1', 'id2'].map((id) => ({
    id,
    name: `身份 ${id}`,
    enabled: true,
    state: 'ready',
    active_credential: { id: `cred-${id}`, expires_at: null },
    bindings: [],
  })),
}
const baseContext = {
  servers,
  identitiesByServer,
  identityLoadingByServer: { I: false },
  routePreviewByServer,
  agentId: 'p1',
  agentIdentitySupport: 'supported',
  agentIdentityReason: null,
  completeCatalog: true,
}

test('R2 换核草稿：新增服务被 blocking，纯移除/解绑不被阻断', () => {
  const added = mcpBindings.validateDraft([binding('A'), binding('B')], {
    ...baseContext,
    baseline: [binding('A')],
    targetTypeId: 'claude-code',
    savedTypeId: 'codex',
  })
  assert.equal(added.ok, false)
  const blocking = added.issues.filter((issue) => issue.blocking)
  assert.equal(blocking.some((issue) => issue.mcpServerId === 'B'), true)
  assert.equal(blocking.some((issue) => issue.mcpServerId === 'A'), false)
  assert.match(blocking.find((issue) => issue.mcpServerId === 'B').message, /先保存内核切换/)

  // 纯移除 / 身份解绑：草稿为空，允许保存
  const removed = mcpBindings.validateDraft([], {
    ...baseContext,
    baseline: [binding('A'), binding('I', 'id1')],
    targetTypeId: 'claude-code',
    savedTypeId: 'codex',
  })
  assert.equal(removed.ok, true)
  assert.equal(removed.issues.some((issue) => issue.blocking), false)

  // 只移除身份项、保留已有共享项也允许
  const unbound = mcpBindings.validateDraft([binding('A')], {
    ...baseContext,
    baseline: [binding('A'), binding('I', 'id1')],
    targetTypeId: 'claude-code',
    savedTypeId: 'codex',
  })
  assert.equal(unbound.ok, true)
})

test('R2 换核草稿：已有项改身份被 blocking', () => {
  const changed = mcpBindings.validateDraft([binding('I', 'id2')], {
    ...baseContext,
    baseline: [binding('I', 'id1')],
    targetTypeId: 'claude-code',
    savedTypeId: 'codex',
  })
  assert.equal(changed.ok, false)
  const blocking = changed.issues.filter((issue) => issue.blocking)
  assert.equal(blocking.length > 0, true)
  assert.equal(blocking[0].mcpServerId, 'I')
  assert.match(blocking[0].message, /先保存内核切换/)
})

test('R2 同内核时：新增与改身份按原校验规则正常通过', () => {
  const added = mcpBindings.validateDraft([binding('A'), binding('B')], {
    ...baseContext,
    baseline: [binding('A')],
    targetTypeId: 'codex',
    savedTypeId: 'codex',
  })
  assert.equal(added.ok, true)
  const identityChanged = mcpBindings.validateDraft([binding('I', 'id2')], {
    ...baseContext,
    baseline: [binding('I', 'id1')],
    targetTypeId: 'codex',
    savedTypeId: 'codex',
  })
  assert.equal(identityChanged.ok, true)
})

test('R2 反向换核（claude-code → codex）与取消换核同样被阻断/恢复', () => {
  const reverse = mcpBindings.validateDraft([binding('A'), binding('B')], {
    ...baseContext,
    baseline: [binding('A')],
    targetTypeId: 'codex',
    savedTypeId: 'claude-code',
  })
  assert.equal(reverse.ok, false)
  assert.equal(
    reverse.issues.some((issue) => issue.blocking && issue.mcpServerId === 'B'),
    true,
  )
  // 取消换核：目标内核回到已保存内核后，新增项恢复正常校验
  const cancelled = mcpBindings.validateDraft([binding('A'), binding('B')], {
    ...baseContext,
    baseline: [binding('A')],
    targetTypeId: 'claude-code',
    savedTypeId: 'claude-code',
  })
  assert.equal(cancelled.ok, true)
})

test('R2 保存流程发出 expected_type_id（纯函数载荷 + api 请求体）', () => {
  const request = mcpBindings.buildAgentMcpBindingsSaveRequest({
    agentId: 'p1',
    draft: [binding('A'), binding('B')],
    expectedRevision: 4,
    expectedTypeId: 'codex',
    confirmMemorySwitch: true,
  })
  assert.deepEqual(request, {
    agentId: 'p1',
    bindings: [
      { mcp_server_id: 'A', identity_id: null },
      { mcp_server_id: 'B', identity_id: null },
    ],
    expectedRevision: 4,
    expectedTypeId: 'codex',
    confirmMemorySwitch: true,
  })

  const bindingSource = fs.readFileSync(path.join(srcRoot, 'lib/mcpBindings.ts'), 'utf8')
  assert.match(bindingSource, /buildAgentMcpBindingsSaveRequest\(/)
  assert.match(bindingSource, /request\.expectedTypeId/)

  const apiSource = fs.readFileSync(path.join(srcRoot, 'lib/api.ts'), 'utf8')
  const methodStart = apiSource.indexOf('setAgentMcpBindings:')
  assert.equal(methodStart >= 0, true)
  const methodBlock = apiSource.slice(methodStart, methodStart + 900)
  assert.match(methodBlock, /expectedTypeId\?: string \| null/)
  assert.match(methodBlock, /expected_type_id: expectedTypeId/)
})

// ---------------------------------------------------------------------------
// R1：空草稿 / 不支持 MCP 仍渲染共享保存按钮
// ---------------------------------------------------------------------------

test('R1 共享保存按钮：draft 为空、不支持 MCP、canSave=true 时仍渲染“保存 MCP 分配”', () => {
  assert.equal(editor.McpBindingPills.SaveBar, editor.McpBindingSaveBar)
  assert.equal(typeof editor.McpBindingPills.ConflictNotice, 'function')
  const html = renderToStaticMarkup(
    React.createElement(editor.McpBindingSaveBar, {
      draftLength: 0,
      supportsMcp: false,
      saving: false,
      canSave: true,
      onSave: () => {},
    }),
  )
  assert.match(html, /<button/)
  assert.match(html, /保存 MCP 分配/)
  assert.match(html, /已挂 0/)
  assert.equal(html.includes('disabled'), false)

  const disabledHtml = renderToStaticMarkup(
    React.createElement(editor.McpBindingSaveBar, {
      draftLength: 0,
      supportsMcp: false,
      saving: false,
      canSave: false,
      onSave: () => {},
    }),
  )
  assert.match(disabledHtml, /disabled/)
})

test('R1 两端页面都使用共享保存按钮，且不再处于 draft.length > 0 分支内', () => {
  for (const relativeFile of [
    'pages/AgentEditPage.tsx',
    'mobile/pages/MobileAgentEditPage.tsx',
  ]) {
    const source = fs.readFileSync(path.join(srcRoot, relativeFile), 'utf8')
    assert.match(
      source,
      /import \{ McpBindingEditor, McpBindingPills \} from '[^']*components\/McpBindingEditor'/,
      `${relativeFile} 应从共享 McpBindingEditor 导出引入`,
    )
    assert.equal(
      source.includes('McpBindingPills.SaveBar'),
      true,
      `${relativeFile} 应使用共享保存按钮组件`,
    )
    assert.equal(
      source.includes('draft.length > 0 &&'),
      false,
      `${relativeFile} 不应再用 draft.length > 0 包裹保存入口`,
    )
    assert.equal(
      source.includes('保存 MCP 分配（已挂'),
      false,
      `${relativeFile} 不应内联保存按钮（交给共享组件）`,
    )
    // 抽出 AgentMcpPanel 部分，确认不支持 MCP 的分支不再包含非空列表判断
    const panelStart = source.indexOf('function AgentMcpPanel(')
    assert.equal(panelStart >= 0, true)
    const panelSource = source.slice(panelStart)
    const unsupportedStart = panelSource.indexOf('!supportsMcp ? (')
    const unsupportedEnd = panelSource.indexOf(') : (', unsupportedStart)
    assert.equal(unsupportedStart >= 0 && unsupportedEnd > unsupportedStart, true)
    const unsupportedBranch = panelSource.slice(unsupportedStart, unsupportedEnd)
    assert.equal(unsupportedBranch.includes('draft.length > 0'), false)
    assert.equal(unsupportedBranch.includes('保存 MCP 分配'), false)
  }
})

console.log(`\n${results.length} 项 MCP 返工前端回归测试通过`)
