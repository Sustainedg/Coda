import { useId } from 'react'
import type { KnowledgeBaseMode } from '../lib/types'

export type { KnowledgeBaseMode } from '../lib/types'

/**
 * 记忆字段编辑框：核心记忆 + 用户偏好（两端共用这一份）。
 *
 * 这两段文本由后端 `app.persona` 拼进该智能体所有对话 system prompt 的最前方
 * （协作与 IM 同样生效）。字段有软上限（后端 `MAX_MEMORY_CHARS`）：这里只做
 * 纯前端的字符计数提示（超限变色），不叫 tokens——真实占用以「上下文用量」面板的
 * 后端口径为准，不在前端另起一套估算。
 *
 * 知识库（Basic Memory）开关另立一块：它管的是「挂不挂那个 MCP」，与「记住什么」
 * 是两件事，拆开后各自说得清。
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
  /**
   * 字段下方的说明。两个记忆字段的说明本来是同一句，整段贴两遍反而啰嗦 ——
   * 分区里已经讲过一次，这里可以只留第一条（`null` = 不显示）。
   */
  hint?: string | null
}

/** 单个记忆字段：多行输入 + 字符数（超过软上限变色提醒，不拦截输入）。 */
export function MemoryField({
  label,
  value,
  placeholder,
  onChange,
  flat = false,
  hint = MEMORY_HINT,
}: MemoryFieldProps) {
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
      {hint ? <span className="field-help">{hint}</span> : null}
    </div>
  )
}

type KnowledgeBaseFieldsProps = {
  enabled: boolean
  mode: KnowledgeBaseMode
  onEnabledChange: (value: boolean) => void
  onModeChange: (value: KnowledgeBaseMode) => void
  /** 当前内核是否声明了 MCP 能力；false 时不能启用 */
  mcpSupported: boolean
  /** 移动端表单：不占 span-2 */
  flat?: boolean
  /**
   * 字段标题。放在「知识库」分区里时传 `null` —— 标题已经写过分区名，
   * 再重复一遍「知识库（Basic Memory）」只是噪音。
   */
  label?: string | null
}

/** 知识库启用 + 共享 / 独立模式（新建 / 编辑两处表单共用）。 */
export function KnowledgeBaseFields({
  enabled,
  mode,
  onEnabledChange,
  onModeChange,
  mcpSupported,
  flat = false,
  label = '知识库（Basic Memory）',
}: KnowledgeBaseFieldsProps) {
  return (
    <div className={`field${flat ? '' : ' span-2'}`}>
      {label ? (
        <label className="field-label">
          {label}
          {!mcpSupported && <span className="pill" style={{ marginLeft: 6 }}>当前内核不支持 MCP</span>}
        </label>
      ) : (
        !mcpSupported && (
          <span className="field-label">
            <span className="pill">当前内核不支持 MCP</span>
          </span>
        )
      )}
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
