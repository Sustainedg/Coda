import { useId } from 'react'

/**
 * 记忆字段编辑框：核心记忆 + 用户偏好（两端共用这一份）。
 *
 * 这两段文本由后端 `app.persona` 拼进该智能体所有对话 system prompt 的最前方
 * （协作与 IM 同样生效）。字段有软上限（后端 `MAX_MEMORY_CHARS`）：这里只做
 * 纯前端的字符计数提示（超限变色），不叫 tokens——真实占用以「上下文用量」面板的
 * 后端口径为准，不在前端另起一套估算。
 */
const MEMORY_HINT =
  '这段记忆会注入该智能体所有对话的最前方（协作与 IM 同样生效）。建议记长期有效的事实，临时内容放对话里说。'

/** 与后端 persona.MAX_MEMORY_CHARS 一致的软上限（字符数）。 */
export const MAX_MEMORY_CHARS = 4000

type MemoryFieldProps = {
  label: string
  value: string
  placeholder: string
  onChange: (value: string) => void
  /** 移动端表单不用 form-grid 栅格：传 true 时不加 span-2（宽度交给外层） */
  flat?: boolean
}

/** 单个记忆字段：多行输入 + 字符数（超过软上限变色提醒，不拦截输入）。 */
function MemoryField({ label, value, placeholder, onChange, flat = false }: MemoryFieldProps) {
  const inputId = useId()
  const over = value.length > MAX_MEMORY_CHARS
  return (
    <div className={`field${flat ? '' : ' span-2'} memory-field`}>
      <label className="field-label" htmlFor={inputId}>
        {label}
        <span className={`memory-count${over ? ' over' : ''}`}>
          {value.length} / {MAX_MEMORY_CHARS} 字
        </span>
      </label>
      <textarea
        id={inputId}
        className="textarea"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
      />
      <span className="field-help">{MEMORY_HINT}</span>
    </div>
  )
}

export type KnowledgeBaseMode = 'shared' | 'private'

type KnowledgeBaseFieldsProps = {
  enabled: boolean
  mode: KnowledgeBaseMode
  onEnabledChange: (value: boolean) => void
  onModeChange: (value: KnowledgeBaseMode) => void
  /** 当前内核是否声明了 MCP 能力；false 时不能启用 */
  mcpSupported: boolean
  /** 移动端表单：不占 span-2 */
  flat?: boolean
}

/** 知识库启用 + 共享 / 独立模式（新建 / 编辑两处表单共用）。 */
function KnowledgeBaseFields({
  enabled,
  mode,
  onEnabledChange,
  onModeChange,
  mcpSupported,
  flat = false,
}: KnowledgeBaseFieldsProps) {
  return (
    <div className={`field${flat ? '' : ' span-2'}`}>
      <label className="field-label">
        知识库（Basic Memory）
        {!mcpSupported && <span className="pill" style={{ marginLeft: 6 }}>当前内核不支持 MCP</span>}
      </label>
      <label className="row" style={{ gap: 8, alignItems: 'center' }}>
        <input
          type="checkbox"
          checked={enabled}
          disabled={!mcpSupported}
          onChange={(e) => onEnabledChange(e.target.checked)}
        />
        <span>启用平台知识库</span>
      </label>
      <span className="field-help">
        开启后平台会自动把 Basic Memory 的 MCP 工具挂到该智能体（无需再去 MCP 页手动添加）：
        跨对话保存事实、偏好与资料，回答历史问题前先检索。关闭则完全不挂载。
      </span>
      {enabled && (
        <div className="stack" style={{ gap: 6, marginTop: 8 }}>
          <label className="row" style={{ gap: 8, alignItems: 'flex-start' }}>
            <input
              type="radio"
              name="kb-mode"
              checked={mode === 'shared'}
              onChange={() => onModeChange('shared')}
            />
            <span>
              共享记忆
              <span className="dim small" style={{ display: 'block' }}>
                所有开启共享的智能体读写同一个知识库（agent-shared），适合团队约定与共享资料。
              </span>
            </span>
          </label>
          <label className="row" style={{ gap: 8, alignItems: 'flex-start' }}>
            <input
              type="radio"
              name="kb-mode"
              checked={mode === 'private'}
              onChange={() => onModeChange('private')}
            />
            <span>
              独立记忆
              <span className="dim small" style={{ display: 'block' }}>
                该智能体单独一个知识库，别的智能体看不到，适合分工隔离与私有上下文。
              </span>
            </span>
          </label>
        </div>
      )}
    </div>
  )
}

type MemoryFieldsProps = {
  coreMemory: string
  userPreferences: string
  onCoreMemoryChange: (value: string) => void
  onUserPreferencesChange: (value: string) => void
  /** 知识库：不传则不展示这一块（保持旧调用方兼容）。 */
  memoryEnabled?: boolean
  memoryMode?: KnowledgeBaseMode
  onMemoryEnabledChange?: (value: boolean) => void
  onMemoryModeChange?: (value: KnowledgeBaseMode) => void
  mcpSupported?: boolean
  /** 移动端表单不用 form-grid 栅格：传 true 时字段不占 span-2 */
  flat?: boolean
}

/** 核心记忆 + 用户偏好 + 知识库（新建 / 编辑两处表单共用）。 */
export function MemoryFields({
  coreMemory,
  userPreferences,
  onCoreMemoryChange,
  onUserPreferencesChange,
  memoryEnabled = false,
  memoryMode = 'shared',
  onMemoryEnabledChange,
  onMemoryModeChange,
  mcpSupported = true,
  flat = false,
}: MemoryFieldsProps) {
  return (
    <>
      <MemoryField
        label="核心记忆"
        value={coreMemory}
        placeholder="这个智能体要长期记住的重要事实：比如项目背景、约定、术语…"
        onChange={onCoreMemoryChange}
        flat={flat}
      />
      <MemoryField
        label="用户偏好"
        value={userPreferences}
        placeholder="跨对话记住的用户习惯与喜好：比如称呼、语言偏好、输出风格…"
        onChange={onUserPreferencesChange}
        flat={flat}
      />
      {onMemoryEnabledChange && onMemoryModeChange && (
        <KnowledgeBaseFields
          enabled={memoryEnabled}
          mode={memoryMode}
          onEnabledChange={onMemoryEnabledChange}
          onModeChange={onMemoryModeChange}
          mcpSupported={mcpSupported}
          flat={flat}
        />
      )}
    </>
  )
}
