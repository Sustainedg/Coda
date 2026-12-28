export type FieldType =
  | 'string' | 'secret' | 'number' | 'boolean' | 'select' | 'textarea' | 'keyvalue' | 'string_list'

export interface ConfigField {
  key: string
  label: string
  type: FieldType
  required: boolean
  default: unknown
  placeholder?: string | null
  help?: string | null
  options?: { value: string; label: string }[] | null
  advanced: boolean
  /**
   * 所属分组（后端声明，前端只按它摆放字段，不认识任何具体智能体）。
   * `'env'` = 这是一条环境变量，界面把它单独放进「环境变量」那一页。
   */
  group?: string | null
  /** 键值对字段（`keyvalue`）里每个键对应的「值」占位提示（键 → 提示文字）。
   *  密钥类的值不下发到浏览器，只能把掩码当占位符，编辑时才分得清「空着」还是「已填好」。 */
  entryPlaceholders?: Record<string, string | null> | null
}

/** 平台知识库（Basic Memory）的两种归属方式。 */
export type KnowledgeBaseMode = 'shared' | 'private'

/** 知识库提供方：Basic Memory（旧库）或 Memora（外部知识库）。 */
export type KnowledgeBaseProvider = 'basic_memory' | 'memora'

/**
 * 凭据编辑器里的一行草稿。
 *
 * `id` 有值 = 引用了凭据库里已有的那条（值只读，改值去「设置 → 凭据库」）；
 * 没有 `id` 但 `name` 命中库里的名字时，保存时也会解析成引用那条；
 * 都不命中就是「新凭据」—— 保存时连同 `value` 一起写进凭据库。
 */
export interface CredentialDraft {
  id?: string
  name: string
  value: string
}

export interface Capabilities {
  streaming: boolean
  sessions: boolean
  native_system_prompt: boolean
  tools: boolean
  mcp: boolean
  permission_modes: boolean
  working_directory: boolean
  /** 该内核是否支持技能（技能来自各内核自己的技能目录，由平台统一编目） */
  skills: boolean
}

export interface Availability {
  installed: boolean
  version?: string | null
  detail?: string | null
  /** 这份结论的检测时间（框架缓存的，ISO 字符串；实时探测与从未检测时为 null） */
  checked_at?: string | null
}

/** 运行时维护动作：安装 / 更新 / 卸载。 */
export type RuntimeAction = 'install' | 'update' | 'uninstall' | 'login'

/** 适配器声明的维护命令（由后端原样执行，前端只负责展示与触发）。 */
export interface RuntimeCommands {
  install: string[]
  update: string[]
  uninstall: string[]
  latest: string[]
  /** 账号型内核的登录命令；空数组表示不支持登录动作。 */
  login: string[]
}

/** 多账号内核里的一份已保存登录（平台侧的账号槽位）。 */
export interface RuntimeAccount {
  id: string
  /** 展示名（昵称 / 邮箱 + 企业） */
  label: string
  detail?: string | null
  /** 是否是当前正在使用的账号 */
  active: boolean
}

/** 账号型内核的登录状态（二维码登录 / OAuth）。 */
export interface RuntimeAuth {
  /** 该内核是否由后端提供了登录状态探测 */
  supported: boolean
  required: boolean
  logged_in: boolean | null
  detail?: string | null
  account?: string | null
  /** 已保存的账号；null / 缺省表示该内核不支持多账号切换 */
  accounts?: RuntimeAccount[] | null
}

export interface RuntimeProvisioning {
  /** 该运行时是否由平台管理（进程内 API 内核、自定义 CLI 为 false） */
  supported: boolean
  manager?: string | null
  package?: string | null
  homepage?: string | null
  note?: string | null
  commands?: RuntimeCommands | null
  installed: boolean
  version?: string | null
  /** 已安装时的可执行文件路径 */
  path?: string | null
  /**
   * 这份安装状态的检测时间（ISO 字符串）。
   * 可用性由后端缓存并定时检测（每天定点 + 启动补齐 + 安装后重测），
   * 所以卡片上可以直接写「检测于 …」，而不是每次打开页面去跑一遍 `内核 --version`。
   */
  checked_at?: string | null
}

/** 一个智能体运行时（某个 CLI 内核在本机的那份可执行文件）。 */
export interface AgentRuntime {
  id: string
  name: string
  vendor: string
  description: string
  runtime: 'cli' | 'api'
  docs_url?: string | null
  /** 官方 Logo 的静态资源路径（后端按适配器声明给出，前端只负责显示） */
  logo?: string | null
  /** Logo 渲染方式：mask = 单色 SVG 遮罩染色；image = 真彩色位图按原色显示 */
  logo_style?: 'mask' | 'image' | null
  executable?: string | null
  /** 是否是用户在内核管理页添加的内核（可删除） */
  custom?: boolean
  /** 该内核自带的网关：创建智能体时默认绑定它 */
  preferred_gateway_id?: string | null
  /** 自建内核的网关地址（内置内核为空） */
  base_url?: string | null
  /** 有多少个智能体在用这个运行时 */
  agents: number
  /**
   * 该内核是否支持登录态探测。
   * 与 `provisioning.commands.login` 分开：有些内核只能在交互式终端里登录
   * （平台代跑不了），但登录状态照样值得展示。
   */
  auth_supported?: boolean
  provisioning: RuntimeProvisioning
  /**
   * 「检查更新」的缓存结果（后端定时补测写进 runtime_status 表）。
   * 还没查过 / 查询失败时 `latest` 为空 —— 界面按「已是最新」兜底显示；
   * 想立刻确认走详情页的「检查更新」按钮（强刷一次并回写缓存）。
   */
  latest?: RuntimeLatest | null
}

/** 内核级网络设置：跟随全局 / 使用代理 / 直连。 */
export interface KernelNetwork {
  mode: 'inherit' | 'proxy' | 'direct'
  /** proxy 模式下实际生效的代理地址（留空时回落到全局代理） */
  proxy_url?: string | null
  /** 全局代理地址（设置 → 网络），用于界面回显 */
  global_proxy_url?: string | null
}

/** 「检查更新」的结果。 */
export interface RuntimeLatest {
  supported: boolean
  latest?: string | null
  command?: string | null
  error?: string | null
}

/** 运行时维护动作的 SSE 事件（自有的 provision.* 信封，非适配器事件协议）。 */
export interface ProvisionEvent {
  type: string
  runtime_id?: string
  action?: RuntimeAction
  command?: string | null
  manager?: string | null
  text?: string
  level?: string
  ok?: boolean
  status?: 'ok' | 'error' | 'cancelled'
  exit_code?: number | null
  installed?: boolean
  version?: string | null
  path?: string | null
  error?: string | null
  /** 登录动作产出的二维码（data:image/...;base64,...） */
  data_url?: string | null
  /** 双向登录（OAuth 授权码）：登录进程请求用户输入时的提示文本 */
  prompt?: string | null
  /** 设备码登录：授权页面链接（短期凭据，仅在登录进行中的管理员 SSE 里出现） */
  url?: string | null
  /** 设备码登录：配对码（短期凭据，仅在登录进行中的管理员 SSE 里出现） */
  code?: string | null
  /** 登录动作结束时的登录状态 */
  auth?: RuntimeAuth | null
}

/** 后台安装 / 更新 / 卸载任务的摘要（刷新页面后恢复状态用）。 */
export interface ProvisionJobInfo {
  runtime_id: string
  name: string
  action: RuntimeAction
  status: 'running' | 'ok' | 'error'
  error?: string | null
  started_at: number
}

export interface SystemDefaults {
  gateway_url?: string | null
  model?: string | null
  api_key_set: boolean
  api_key_preview?: string | null
  options?: Record<string, unknown>
}

export interface AgentType {
  id: string
  name: string
  description: string
  vendor: string
  runtime: 'cli' | 'api'
  capabilities: Capabilities
  config_fields: ConfigField[]
  api_key_env?: string | null
  base_url_env?: string | null
  default_gateway?: string | null
  default_model?: string | null
  /** 该内核访问模型时使用的协议（openai / anthropic / gemini），用于匹配自定义网关 */
  protocol?: string | null
  /** 该内核默认的鉴权方式（bearer / x-api-key / query / none） */
  default_auth_style?: string | null
  /** 该内核官方链路的预置模型（网关「必须成功才能保存」时的兜底清单） */
  default_models?: string[]
  /** 是否支持向内核查询当前账号的模型清单（`GET /api/agent-types/{id}/models`） */
  supports_model_discovery?: boolean
  docs_url?: string | null
  executable?: string | null
  /** 是否出现在「新建智能体」的内核下拉里；false 的模板只保留给存量智能体 */
  selectable?: boolean
  /** 是否是用户在内核管理页添加的内核（可删除） */
  custom?: boolean
  /** 该内核自带的网关：创建智能体时默认绑定它（地址与密钥绑在一起） */
  preferred_gateway_id?: string | null
  /** 是否支持多账号切换（官方链路上可按智能体指定用哪个登录账号） */
  supports_accounts?: boolean
  /** 运行时的安装 / 更新方式（`/api/agent-types` 也带上，与「运行时」页同源） */
  provisioning?: RuntimeProvisioning
  availability: Availability
  system_defaults?: SystemDefaults
}

/** 一个网关：自定义网关或内核的官方链路，是 API 密钥的唯一来源。 */
export interface Gateway {
  id: string
  name: string
  /** official = 内核官方链路（播种生成、不可删）；custom = 用户自建 */
  kind: 'official' | 'custom'
  /** 官方链路对应的内核 id；自定义网关为 null */
  type_id?: string | null
  /** openai / anthropic / gemini */
  protocol: string
  /** bearer / x-api-key / query / none */
  auth_style: string
  base_url: string
  /** 模型白名单（智能体只能从这里面选模型） */
  selected_models: string[]
  /** 最近一次「获取模型」探测到的完整清单 */
  model_catalog: string[]
  extra_headers: Record<string, unknown>
  enabled: boolean
  created_at: string
  updated_at: string
  last_probed_at?: string | null
  type_name?: string | null
  api_key_set: boolean
  api_key_preview?: string | null
  /** 有多少个未删除的智能体在用这个网关 */
  used_by_profiles: number
  /** 当前用户能否编辑 / 删除；自建内核随行创建的网关对成员只读 */
  can_edit?: boolean
}

/** 「获取模型」的探测结果（不落库）。 */
export interface GatewayProbeResult {
  ok: boolean
  message: string
  models: string[]
}

/** 下拉选项（协议 / 鉴权方式的候选值）。 */
export interface GatewayOption {
  value: string
  label: string
}

/** `GET /api/gateways` 的返回：网关列表 + 协议 / 鉴权的候选值。 */
export interface GatewayList {
  items: Gateway[]
  protocols: GatewayOption[]
  auth_styles: GatewayOption[]
}

export interface AgentSkillBrief {
  id: string
  name: string
  type_id: string
  source_kind: string
  available: boolean
}

/** 智能体挂着的 MCP 服务器摘要（密钥永不回传）。 */
export interface AgentMcpBrief {
  id: string
  name: string
  slug: string
  transport: string
  /** 来源内核 id；为空表示平台通用 */
  type_id?: string | null
  available: boolean
  enabled: boolean
  /** 这一项绑的是哪个独立身份（共享服务为空） */
  identity_id?: string | null
  identity_name?: string | null
  /** 身份状态：endpoint_changed / disabled / needs_key / unverified / ready */
  identity_state?: string | null
  /** 这个服务声明的知识库提供方（Memora 为 memora；普通服务为空） */
  memory_provider?: string | null
  /** 按该智能体当前内核计算的静态路由预览（只读、无密；旧后端可能没有该字段） */
  route_preview?: McpRoutePreviewItem | null
}

/** 一条「服务 + 独立身份」绑定（提交给 PUT /api/agents/{id}/mcp-servers 的 bindings 项）。 */
export interface AgentMcpBinding {
  mcp_server_id: string
  identity_id?: string | null
}

/** PUT /api/agents/{id}/mcp-servers 的请求体：整表替换绑定 + 版本 + 可选期望内核。 */
export interface AgentMcpBindingsPut {
  expected_revision: number
  bindings: AgentMcpBinding[]
  confirm_memory_switch: boolean
  /** 当前已保存的内核标识：后端事务中核对，防止另一页面换核后仍按旧内核落库（旧客户端可省略） */
  expected_type_id?: string
}

/** 静态路由预览的原因码（后端固定词表；未知值由界面回退为「无法判断」）。 */
export type McpRouteReasonCode =
  | 'native_supported'
  | 'native_unverified'
  | 'no_mcp'
  | 'transport_unsupported'
  | 'identity_unverified'
  | 'source_mismatch'
  | 'unavailable'
  | 'internal_only'
  | 'bridge_ready'

/** 批量路由预览的一对「内核 + 服务」输入。 */
export interface McpRoutePair {
  type_id: string
  mcp_server_id: string
}

/** 批量路由预览请求体（`POST /api/mcp-servers/route-preview`）。 */
export interface McpRoutePreviewRequest {
  pairs: McpRoutePair[]
}

/**
 * 一条静态路由预览结果（与后端 `McpRoutePreviewItem` 字段一致）。
 *
 * 只代表当前设备的静态判断：不取密、不写库、不探测，也不代表实际运行结果。
 */
export interface McpRoutePreviewItem {
  type_id: string
  mcp_server_id: string
  native_status: 'supported' | 'unsupported' | 'unknown'
  route: 'direct' | 'blocked' | 'bridge'
  target_transport: 'stdio' | 'http' | 'sse' | null
  /** 固定词表见 McpRouteReasonCode；未知值由界面回退为「无法判断」 */
  reason_code: McpRouteReasonCode | (string & {})
  reason: string | null
  can_add: boolean
}

/** 批量路由预览响应体。 */
export interface McpRoutePreviewRead {
  items: McpRoutePreviewItem[]
}

/** 响应类型的语义别名（与后端 Read 模型对应）。 */
export type McpRoutePreviewResponse = McpRoutePreviewRead

/** 智能体：人格 + 内核 + 网关 + 模型（原「角色」与「智能体实例」合并而来）。 */
/** 凭据库里的凭据：全局一份，智能体按引用使用。值永不回传，只有掩码。 */
export interface Credential {
  id: string
  /** 同时就是要注入的环境变量名 */
  name: string
  description?: string | null
  has_value: boolean
  masked?: string | null
  /** 有多少个智能体在引用它 */
  used_by_agents: number
  created_at: string
  updated_at: string
}

/** 智能体引用到的凭据摘要（卡片 / 弹窗上展示）。 */
export interface AgentCredentialBrief {
  id: string
  name: string
  description?: string | null
  has_value: boolean
  masked?: string | null
}

/**
 * 提交给后端的一条凭据引用。
 * `id` 有值＝挑凭据库里已有的那条；没有 `id` 时按 `name` 找同名凭据，
 * 再找不到就用 `value` 新建一条（于是「直接挑」和「顺手新建」都是一次保存搞定）。
 */
export interface AgentCredentialInput {
  id?: string | null
  name: string
  description?: string | null
  value?: string | null
}

export interface AgentProfile {
  id: string
  /** 所属用户 id（鉴权关闭时为空）；管理员在外部 MCP 白名单里按令牌归属用户过滤 */
  owner_id?: string | null
  name: string
  /** 老的 emoji 头像字段（已下线）：仅作兜底挑头像包的种子，界面不再展示 */
  avatar: string
  /** 内置头像包编号（pack-001 ~，清单见 lib/avatarPack.ts）；有值时渲染 /avatars/<它>.webp，优先级在 avatar_file 之后 */
  avatar_preset?: string | null
  /** 自定义头像文件名；有值时取 /api/agents/{id}/avatar 显示，优先于头像包 */
  avatar_file?: string | null
  tagline?: string | null
  description?: string | null
  system_prompt: string
  /** 用户偏好：跨对话记住的用户习惯与喜好（空串 = 没有；注入见后端 app.persona） */
  user_preferences: string
  /** 核心记忆：跨对话记住的重要事实（空串 = 没有；注入见后端 app.persona） */
  core_memory: string
  /** 是否启用平台知识库（Basic Memory MCP）：关闭 = 不挂载 */
  memory_enabled: boolean
  /** 知识库模式：shared = 共享项目；private = 本智能体独立项目 */
  memory_mode: 'shared' | 'private'
  /** 知识库提供方：默认 basic_memory；切到 memora 才使用外部知识库 */
  memory_provider?: KnowledgeBaseProvider
  type_id: string
  gateway_id?: string | null
  /** 指定的内核账号槽位（多账号内核、官方链路）；空 = 跟随内核当前登录的账号 */
  account_id?: string | null
  /** 新对话默认使用的模型（具体对话可以在对话里改） */
  model?: string | null
  options: Record<string, unknown>
  enabled: boolean
  /** 默认智能体：新建对话不再先问选谁，直接用这颗星标着的那个（全局唯一） */
  is_default: boolean
  /** 分组名：智能体页按它折叠分组展示（空串 = 未分组，排在最后） */
  group_name: string
  created_at: string
  updated_at: string
  type_name?: string | null
  runtime?: 'cli' | 'api' | null
  availability?: Availability | null
  gateway_name?: string | null
  gateway_base_url?: string | null
  gateway_kind?: string | null
  gateway_api_key_set: boolean
  /** 智能体引用到的凭据（本地加密保存，运行时按环境变量注入；值绝不回传） */
  credentials: AgentCredentialBrief[]
  /** 该智能体分配到的技能（技能只能通过分配获得） */
  skill_ids: string[]
  skills: AgentSkillBrief[]
  /** 该智能体挂着的 MCP 服务器（同样只能通过分配获得） */
  mcp_ids: string[]
  mcp_servers: AgentMcpBrief[]
  /** MCP 分配的并发检测版本：双向整表编辑用它做条件更新 */
  mcp_revision?: number
  /** 这个内核能不能用「独立身份」：supported / unsupported / unknown */
  mcp_identity_support?: string
  mcp_identity_reason?: string | null
}

/** 「设置 → 对话标题」：自动生成对话标题用哪个网关、哪个模型（留空即默认网关 + 默认模型）。 */
export interface TitleSettings {
  /** 开着才会自动起标题（默认开） */
  enabled: boolean
  gateway_id?: string | null
  model?: string | null
  /** 派生字段：解析后的「默认网关」与最终生效的网关 / 模型（界面只用来显示名字） */
  default_gateway_id?: string | null
  default_gateway_name?: string | null
  default_model?: string | null
  effective_gateway_id?: string | null
  effective_gateway_name?: string | null
  effective_model?: string | null
  /** 上一次自动起标题失败的原因与时间（成功一次就清掉）；用于界面上自查 */
  last_error?: string | null
  last_error_at?: string | null
}

export interface Skill {
  id: string
  type_id: string
  type_name?: string | null
  slug: string
  name: string
  description: string
  source_kind: string
  source_label: string
  version?: string | null
  author?: string | null
  when_to_use?: string | null
  available: boolean
  total_bytes: number
  file_count: number
  note?: string | null
  used_by_agents: number
  /** 由「技能市场」装入的技能为 true（可在市场页卸载），其余只读 */
  is_market: boolean
  /** 能否从技能页删除：自己的技能库、且不是内核自带 / 插件只读技能 */
  deletable: boolean
  /** 市场技能对应的市场页地址 */
  source_url?: string | null
  /** 归属用户 id；为空表示内核自带 / 宿主机共享技能 */
  owner_id?: string | null
  /** 归属用户展示名（管理员查看全量目录时用） */
  owner_name?: string | null
  /** 这条技能是否在当前用户自己的技能库里 */
  is_own: boolean
  /** 这份技能实体被哪些内核引用（用户技能库按 slug 只存一份；共享技能为空） */
  mounted_kernels?: string[]
}

export interface SkillDetail extends Skill {
  path: string
  fingerprint: string
  allowed_tools: string[]
  files: { path: string; size: number }[]
  meta: Record<string, unknown>
  body: string
  body_truncated: boolean
  /** 引用了这个技能的智能体 */
  agents: { id: string; name: string; avatar: string; avatar_preset?: string | null }[]
}

export interface SkillRescanResult {
  added: number
  updated: number
  /** 这一轮没扫到（目录还在，或技能根暂时不可用），被标记为失效的条目数（保留分配） */
  missing: number
  /** 目录已从磁盘消失、被重扫自动清掉的条目数 */
  removed: number
  /** 因技能消失而一并解除的智能体分配数 */
  unassigned: number
  total: number
}

/** 导入 / 挂载技能后的结果：新技能的标识与落点内核。 */
export interface SkillTransferResult {
  skill_id: string
  name: string
  slug: string
  type_id: string
}

/** 「挂载到全部内核」的结果：成功与被跳过的内核分开汇报。 */
export interface SkillCopyAllResult {
  name: string
  /** 本次成功挂载的内核 id 列表 */
  mounted: string[]
  /** 被跳过的内核（冲突 / 失败），每项带原因 */
  skipped: { type_id: string; reason: string }[]
  warnings: string[]
}

/** 内置 MCP 的一个业务参数（平台地址、令牌、网关地址、模型名…）；值只回掩码。 */
export interface McpBuiltinParam {
  key: string
  label: string
  help: string
  placeholder: string
  required: boolean
  secret: boolean
  default: string
  masked: string | null
  /** 由平台自动填写 / 刷新（系统管理 MCP 的平台地址与令牌），不需要用户输入 */
  managed: boolean
}

/**
 * 统一编目的一个 MCP 服务器。
 *
 * 两类来源：平台新建的「通用」服务器（`type_id` 为空，可分配给任意内核的智能体），
 * 以及从某个内核自己的配置里只读扫出来的（`type_id` 是那个内核，只能在同内核里分配）。
 * 平台内置的服务器也是平台通用的一类（`builtin_key` 非空），启动时自动播种。
 */
export interface McpServer {
  id: string
  name: string
  slug: string
  description: string
  type_id?: string | null
  type_name?: string | null
  source_kind: string
  source_label: string
  /** stdio / http / sse */
  transport: string
  command?: string | null
  args: string[]
  url?: string | null
  /** 只给键名与掩码，永远没有明文 */
  env_keys: string[]
  env_preview: Record<string, string | null>
  header_keys: string[]
  header_preview: Record<string, string | null>
  enabled: boolean
  available: boolean
  note?: string | null
  /** 平台是否接管它的内容（平台新建的为 true，从内核配置扫来的为 false） */
  editable: boolean
  /**
   * 能否分配给智能体。平台内部能力（任务进度卡）为 false：由运行层按轮自动挂载，
   * 只在目录里展示，不参与分配。
   */
  assignable: boolean
  used_by_agents: number
  /** 内置服务器的稳定标识（例如 image-gen / coda-admin）；普通服务器为空 */
  builtin_key?: string | null
  /** 内置服务器要用户填写的参数说明；普通服务器为空数组 */
  builtin_params?: McpBuiltinParam[]
  /** 认证模式：shared（共享材料）/ none（不配鉴权）/ identity（独立身份） */
  auth_mode: string
  /** 服务端生成的认证形状（例如 {"kind": "http_bearer"}） */
  auth_schema: Record<string, unknown>
  /** 绑定策略：reusable（可复用）/ exclusive（独占身份） */
  binding_policy: string
  /** 端点版本：换址一次 +1，凭据据此判断自己是否已失效 */
  endpoint_revision: number
  /** 能不能改地址（换址要带旧版本并明确确认） */
  endpoint_editable: boolean
  /** 地址格式提示（内置 HTTP 项声明；空串 = 没有特别约定） */
  endpoint_hint?: string
  /** 这个服务能不能核验外部主体（普通手建服务为 false） */
  supports_verification: boolean
  /** 这一项声明的知识库提供方；普通服务为空 */
  memory_provider?: string | null
}

export interface McpServerDetail extends McpServer {
  /** 挂着这个服务器的智能体 */
  agents: { id: string; name: string; avatar: string; avatar_preset?: string | null }[]
}

export interface McpRescanResult {
  added: number
  updated: number
  missing: number
  total: number
}

/** MCP 服务的认证模式。 */
export type McpAuthMode = 'shared' | 'none' | 'identity'

/** 身份下的一枚凭据（只读投影：固定掩码，绝不回显明文）。 */
export interface McpIdentityCredential {
  id: string
  label: string
  mask: string
  /** active（当前生效）/ standby（待用）/ retired（已停用） */
  status: string
  expires_at?: string | null
  verified_at?: string | null
  created_at: string
  retired_at?: string | null
}

/** 占用某个身份的本人智能体（含已软删的历史占用）。 */
export interface McpIdentityBinding {
  profile_id: string
  name: string
  deleted: boolean
  mcp_revision: number
}

/** 一个独立身份的对外投影（不含任何秘密）。 */
export interface McpIdentity {
  id: string
  mcp_server_id: string
  name: string
  enabled: boolean
  version: number
  /** endpoint_changed / disabled / needs_key / unverified / ready */
  state: string
  verified_at?: string | null
  updated_at: string
  active_credential?: McpIdentityCredential | null
  bindings: McpIdentityBinding[]
}

/** 某个服务下的身份列表。 */
export interface McpIdentityList {
  items: McpIdentity[]
}

/** 某个身份下的凭据列表（附当前身份版本）。 */
export interface McpCredentialList {
  version: number
  items: McpIdentityCredential[]
}

/** 新建身份并录入首枚凭据的一次性写请求（含明文令牌，绝不回显或持久化）。 */
export interface McpIdentityCreatePayload {
  /** 提交方看到的端点版本：换址后旧页面必须被拒绝 */
  expected_endpoint_revision: number
  name: string
  label: string
  token: string
  expires_at?: string | null
}

/** 改身份名称 / 启用状态（只允许这两项）。 */
export interface McpIdentityUpdatePayload {
  version: number
  name?: string
  enabled?: boolean
}

/** 补录一枚凭据的一次性写请求（含明文令牌，绝不回显或持久化）。 */
export interface McpCredentialCreatePayload {
  version: number
  label: string
  token: string
  expires_at?: string | null
}

/** 一次外部核验看到的项目摘要（只读，不落库）。 */
export interface McpIdentityProject {
  id: string
  name: string
  visibility: string
  access: string
}

/** 显式重验的结果：身份 + 本次看到的项目摘要。 */
export interface McpIdentityVerifyResult {
  identity: McpIdentity
  projects: McpIdentityProject[]
}

/** 记忆系统（Basic Memory）的一条配置（`bm config list` 的外壳视图）。 */
export interface MemoryConfigItem {
  key: string
  /** 敏感键只回掩码；null＝未设置 */
  value: string | null
  /** file＝可编辑；env＝由环境变量控制（只读）；default＝未设置 */
  source: string
}

/** 记忆系统健康检查 + 存储概览。bm 未安装时只回 installed/message/install_command。 */
export interface MemoryHealth {
  installed: boolean
  /** 本次是否跑了完整的 bm doctor（false = 轻量检查，doctor 字段为空） */
  deep?: boolean
  doctor?: string
  database_path?: string | null
  database_size?: number
  project_count?: number | null
  /** 未安装时的说明与安装命令 */
  message?: string
  install_command?: string
}

/** 知识库笔记存储位置：当前根目录 + 已有项目实际路径。 */
export interface MemoryStorageInfo {
  /** 当前生效的根目录（设置值或默认值） */
  notes_root: string
  /** 默认根目录（点「恢复默认」会回到这里） */
  default_notes_root: string
  /** 是否设置过自定义根目录 */
  customized: boolean
  /** 本体目录（config.json / memory.db / 模型缓存）当前生效位置 */
  state_root: string
  /** 默认本体目录（bm HOME 下的 .basic-memory） */
  default_state_root: string
  /** 是否设置过自定义本体目录 */
  state_customized: boolean
  /** 全部项目（保存笔记根目录时会整体迁移进布局内） */
  projects: { name: string; path: string; inside_root: boolean }[]
  /** 游离在根目录外的项目数（>0 时前端兜底展示） */
  outside_root_count: number
}

/** 向量模型当前配置（密钥只给掩码预览）。 */
export interface MemoryEmbeddingConfig {
  provider?: string | null
  model?: string | null
  /** 提供商不是 fastembed/openai/litellm 时的可读错误 */
  error?: string | null
  api_base?: string | null
  api_key_preview?: string | null
  api_key_set: boolean
  dimensions?: number | null
  document_prefix_set?: boolean
  query_prefix_set?: boolean
  batch_size?: number | null
  request_concurrency?: number | null
}

/** 某个项目当前的向量索引状态。 */
export interface MemoryEmbeddingProject {
  name: string
  provider?: string | null
  model?: string | null
  dimensions?: number | null
  total_embeddings?: number | null
  total_chunks?: number | null
  /** true = 当前配置与已存向量不一致，需要重建索引 */
  reindex_recommended?: boolean
  reindex_reason?: string | null
  semantic_search_enabled?: boolean
  vector_runtime_available?: boolean
  error?: string
}

export interface MemoryEmbeddingStatus {
  config: MemoryEmbeddingConfig
  projects: MemoryEmbeddingProject[]
}

/** 真实向量化探测结果。 */
export interface MemoryEmbeddingTest {
  ok: boolean
  provider?: string
  model?: string
  dimensions?: number
  identity?: string
  api_base?: string | null
  /** 实际请求的 embeddings 地址（已去掉 query / 凭据信息） */
  endpoint?: string | null
  elapsed_ms?: number
  error?: string
  /** 针对常见错误（如 404）给出的排查提示 */
  hint?: string
}

/** 一键安装 Basic Memory 的流式事件（output=安装输出一行，finished=收尾成败）。 */
export interface MemoryInstallEvent {
  type: 'output' | 'finished'
  /** output 事件的输出行 */
  text?: string
  /** 输出行的级别：error 时界面标红 */
  level?: string
  /** finished 事件：是否成功 */
  ok?: boolean
  /** finished 事件的失败原因 */
  error?: string
}

/** MCP 服务器的「新建 / 编辑」载荷（与后端 McpServerCreate/Update 字段一致）。 */
export interface McpServerPayload {
  name: string
  slug?: string | null
  description?: string | null
  /** stdio / http / sse（新建必填；编辑内置服务器时由平台维护，不提交） */
  transport?: string
  command?: string | null
  url?: string | null
  args?: string[]
  /** 值加密保存；编辑时留空＝保持原值，删掉整行＝删除 */
  env?: Record<string, string>
  headers?: Record<string, string>
  enabled?: boolean
  /** 认证模式：新建时可选；已保存的服务不可切换（服务端会以 409 拒绝） */
  auth_mode?: McpAuthMode
  /** 独立身份服务换址：必须带上旧的端点版本并明确确认 */
  expected_endpoint_revision?: number
  confirm_endpoint_change?: boolean
}

/** 技能市场（SkillHub）里的一个技能。 */
export interface MarketSkill {
  slug: string
  name: string
  description: string
  version?: string | null
  author?: string | null
  category?: string | null
  downloads: number
  stars: number
  score: number
  owner?: string | null
  source?: string | null
  verified: boolean
  requires_api_key: boolean
  security?: string | null
  icon_url?: string | null
  updated_at?: number | null
  url: string
}

export interface MarketSkillList {
  items: MarketSkill[]
  page: number
  page_size: number
  total: number
  has_more: boolean
}

/** 可安装技能的内核（声明了可写技能根的适配器）。 */
export interface MarketKernel {
  type_id: string
  name: string
  path?: string | null
}

/** 安装市场技能的请求体（装进技能中心，不指定内核）。 */
export interface MarketInstallInput {
  slug: string
  version?: string | null
}

/** 安装市场技能的结果。 */
export interface MarketInstallResult {
  skill_id: string
  skill_ids: string[]
  name: string
  slug: string
  version?: string | null
  requires_api_key: boolean
  warnings: string[]
}

/** 正在跑的那一次运行（`GET /conversations/{id}` 的 `active_run`）。 */
export interface ActiveRunInfo {
  id: string
  conversation_id: string
  agent_name: string
  /** 本轮作答的智能体 id：@ 召唤轮是被召唤者，普通轮是对话归属者 */
  agent_profile_id?: string | null
  /** 本轮作答智能体的老 emoji 字段（已下线，仅作兜底种子）；真要画头像看 agent_avatar_preset */
  agent_avatar?: string | null
  /** 本轮作答智能体的内置头像包编号（与 agent_avatar 对应） */
  agent_avatar_preset?: string | null
  status: string
  elapsed_seconds: number
  /** 本轮助手消息 id：界面据此隐藏数据库里那条空占位，改用实时卡片渲染 */
  assistant_message_id?: string | null
  user_message_id?: string | null
}

/** 任务进度卡片里的一个任务项（后端只读返回）。 */
export type TaskCardStatus = 'pending' | 'in_progress' | 'completed'

export interface TaskCardItem {
  id: string
  text: string
  /** 三态主字段；旧卡片行没有时按 done 推导 */
  status?: TaskCardStatus
  /** 兼容旧数据 / 旧调用方：completed 时恒为 true */
  done: boolean
  done_at?: string | null
  updated_at?: string | null
}

/**
 * 一条对话的任务进度卡片（`GET /conversations/{id}` 的 `task_card`）。
 * 一个对话最多一张；没有卡时为 null。
 */
export interface TaskCard {
  id: string
  conversation_id: string
  /** 建卡那一轮的助手消息 id：卡片渲染在这条消息之后 */
  anchor_message_id?: string | null
  title: string
  items: TaskCardItem[]
  /** 乐观锁版本号：前端据此判断要不要重渲染 */
  version: number
  created_at: string
  updated_at: string
}

/** 单条对话的完整读取结果：对话本身 + 全部消息 + 正在跑的那次运行（若有）。 */
export interface ConversationDetail {
  conversation: Conversation
  messages: Message[]
  active_run: ActiveRunInfo | null
  /** 任务进度卡片；null 表示这条对话没有卡片 */
  task_card?: TaskCard | null
}

/**
 * 上下文自动压缩的最近一次状态（进程内记录；重启后回到「尚未压缩」）。
 * 展示在输入框上方的上下文按钮 / 详情面板里。
 */
export interface ContextCompactionState {
  /** compacting = 进行中；ok = 成功；error = 失败（原上下文保留） */
  status: 'compacting' | 'ok' | 'error'
  at: string
  before_tokens?: number
  after_tokens?: number
  dropped?: number
  error?: string | null
}

/**
 * 一条对话的上下文窗口用量（`GET /api/conversations/{id}/context`）。
 *
 * 数字全部由后端 `runtime.context` 估算：展示、阈值判断、压缩决策共用同一口径，
 * 前端不另算一套。`percent` 是真实百分比（可能超过 100，说明已超限；
 * 进度条宽度由界面自己截断）。
 */
export interface ContextUsage {
  used_tokens: number
  limit_tokens: number
  threshold_tokens: number
  /** 触发阈值占上限的比例（0~1） */
  threshold_ratio: number
  percent: number
  /** 已用数是否以内核上报的真实请求 token 为准（false = 按内容估算） */
  measured: boolean
  /** 上限模式：auto = 跟随内核真实窗口；manual = 用户显式设定 */
  limit_mode: 'auto' | 'manual'
  /** 上限来源：kernel（内核窗口）/ user（用户设定）/ default（平台默认） */
  limit_source: 'kernel' | 'user' | 'default'
  /** 用户配置里的上限（自动模式下只是兜底值，不一定等于 limit_tokens） */
  configured_limit_tokens: number
  /** 配置挂在哪一层：conversation = 这条对话单独设过；global = 跟随用户级配置 */
  scope: 'conversation' | 'global'
  /** 内核上报的真实上下文窗口；为空 = 该内核没报过 */
  kernel_window_tokens: number | null
  /** 已折叠进摘要的消息条数（原文仍保留在消息表里） */
  compacted_count: number
  compacted_at: string | null
  /** 压缩策略简述：给详情面板直出 */
  strategy: string
  /** 估算口径说明 */
  estimation: string
  compaction: ContextCompactionState | null
}

/** 上下文窗口配置（`GET/PUT /api/system/context`，按用户持久化）。 */
export interface ContextSettings {
  limit_tokens: number
  threshold_ratio: number
  threshold_tokens: number
  /** 上限模式：auto = 跟随内核真实窗口；manual = 用户显式设定 */
  limit_mode: 'auto' | 'manual'
  defaults: { limit_tokens: number; threshold_ratio: number }
  /** 上限的合理下限；低于它不落盘 */
  min_limit_tokens: number
}

/** 这条对话可选的模型（`GET /conversations/{id}/models`）。 */
export interface ConversationModelOptions {
  /** 当前对话单独指定的模型；为空表示跟随智能体默认 */
  current?: string | null
  /** 智能体的默认模型 / 内核默认 */
  default?: string | null
  /** 自定义网关名；为空表示官方默认链路 */
  gateway?: string | null
  /** 网关白名单里的模型；官方默认时为空，前端允许直接填写模型名 */
  models: string[]
  /** 官方默认链路下内核声明的预置模型（不支持自动发现时当候选） */
  suggested_models?: string[]
  /** 官方默认链路下是否支持向内核获取模型清单（自定义网关不需要） */
  supports_model_discovery?: boolean
}

/* ---------- 轨迹调试视图（`GET /api/conversations/{id}/trace`，只读）---------- */

/** 轨迹事件的五类（后端权威定义见 `docs/功能文档/轨迹调试视图.md` §4.1）。 */
export type TraceEventType =
  | 'request'
  | 'response'
  | 'tool_call'
  | 'tool_result'
  | 'context_snapshot'

/**
 * 一条轨迹事件（只读响应，字段与方案 §4.1 / `TraceEventRead` 对齐）。
 *
 * `session_id` 是**平台对话 id**（= `Conversation.id`），不是内核会话 id；
 * 内核会话 id 在 `payload.kernel_session_id`。`payload` 原样返回（入库前已统一脱敏）。
 */
export interface TraceEvent {
  id: string
  session_id: string
  owner_id?: string | null
  run_id?: string | null
  /** 该对话第几轮用户消息（0 起） */
  turn_index: number
  /** 会话内严格递增：时间线排序与分页的稳定键 */
  seq: number
  /** 采集时刻（UTC ISO8601，带 +00:00） */
  timestamp: string
  type: TraceEventType
  payload: Record<string, unknown>
  duration_ms?: number | null
  error?: string | null
  /** payload 是否因体积上限被截断（截断前大小看 `bytes`） */
  truncated: boolean
  bytes: number
}

/** 轨迹分页响应：`next_after_seq` 为空表示没有下一页。 */
export interface TracePage {
  items: TraceEvent[]
  next_after_seq: number | null
}

/** 一条对话里出现过的智能体（主场 + 被 @ 召唤过的），列表行画头像用。 */
export interface ConversationParticipant {
  id: string
  name?: string | null
  avatar?: string | null
  avatar_preset?: string | null
  avatar_file?: string | null
}

/**
 * 一台**执行端**（设备）。方案 07「新建会话先选设备」：
 * 新建对话的第一步就是选它，选好后这条对话只在这台设备上跑。
 *
 * `kind`：`local` = 本机（永远在线）；`remote` = 远程设备（配对登记，探活得出在线状态）；
 * `client` = 已授权的客户端（这台机器允许对面来发起执行）。
 */
/**
 * 一台设备上的智能体（只读视图）。
 *
 * 远端设备上的智能体 id 属于**对面那台机器**的库，本地没有这一行 ——
 * 所以它不能当本地智能体用，只能作为「转发时告诉对面用哪一个」的凭据。
 */
export interface DeviceAgent {
  id: string
  name: string
  /** 内核类型 id（claude-code / codex / …）。 */
  type_id: string
  avatar_preset?: string | null
  avatar_file?: string | null
  tagline?: string | null
  model?: string | null
}

/**
 * 挑选器里的智能体条目（本地智能体与**远端**设备上的智能体共用一个形状）。
 *
 * 远端设备上的智能体 id 属于对面那台机器（本地没有那一行），但挑选器只关心
 * 「显示哪个名字、画哪个头像」，所以两边能共用这一份最小字段。
 */
export interface PickerAgent {
  id: string
  name: string
  avatar?: string
  avatar_preset?: string | null
  avatar_file?: string | null
  tagline?: string | null
  type_id: string
  type_name?: string | null
  is_default?: boolean
}

export interface Device {
  id: string
  name: string
  kind: 'local' | 'remote' | 'client'
  /** 操作系统标识：windows / macos / linux / unknown（只展示） */
  platform: string
  status: 'online' | 'offline'
  /** 远程设备的地址；本机设备为空 */
  endpoint?: string | null
  /** 设备自报的能力：内核清单等 */
  capabilities: Record<string, unknown>
  workspace_dir?: string | null
  /** 「新建对话」默认选中它 */
  pinned?: boolean
  last_seen_at?: string | null
  created_at?: string
  revoked?: boolean
}

/** 设备列表（执行端 + 已授权客户端）。 */
export interface DeviceList {
  devices: Device[]
  /** 本机设备的固定 id */
  local_id: string
}

/** 配对码：明文只在生成那一次出现。 */
export interface DevicePairingCode {
  code: string
  expires_at: string
  hint: string
}

/** 设备审计流水的一行。 */
export interface DeviceAuditEvent {
  id: string
  action: string
  detail: string
  conversation_id?: string | null
  device_id?: string | null
  created_at: string
}

export interface Conversation {
  id: string
  title: string
  agent_profile_id: string
  session_id?: string | null
  workspace_dir?: string | null
  /** 这条对话单独指定的模型；为空表示跟随智能体默认 */
  model?: string | null
  archived: boolean
  created_at: string
  updated_at: string
  agent_name?: string | null
  agent_avatar?: string | null
  /** 智能体的内置头像包编号（快照）；有值时渲染 /avatars/<它>.webp */
  agent_avatar_preset?: string | null
  /** 智能体的自定义头像文件名（快照）；有值时取 /api/agents/{agent_profile_id}/avatar */
  agent_avatar_file?: string | null
  agent_type_id?: string | null
  /** 智能体配置的默认模型（对话未单独指定时，输入框上显示它 + 「默认」标签） */
  agent_model?: string | null
  /** 绑定的执行端（设备 id）；为空 = 本机。顶栏据此显示「绑定：…」胶囊 */
  device_id?: string | null
  /**
   * 这条对话在**远端**用哪个智能体（远端智能体的 id，属于对面那台机器，本地没有这行）；
   * 为空 = 按内核类型让对端自己挑一个。
   */
  device_agent_profile_id?: string | null
  message_count: number
  /** 最后一条是已完成的 AI 回复、且晚于用户最后一次打开它的时间（列表接口算出来） */
  unread?: boolean
  /**
   * 在这条对话里出现过的智能体，第一个是对话归属者。
   * 只有一个 = 单聊；两个及以上 = 用过 @ 召唤，列表行画成群聊式堆叠头像。
   */
  participants?: ConversationParticipant[]
}

/** `GET /conversations` 的返回：对话列表 + 当前正在跑的那些运行。 */
export interface ConversationListSnapshot {
  items: Conversation[]
  /** 有运行在进行中的对话：列表据此显示「正在回复」的动画 */
  active_runs: ActiveRunInfo[]
}

/**
 * `GET /conversations/reusable` 的返回项：一条「从未被使用」的空对话。
 *
 * 只有「复用空对话」这件事用得上的字段 —— 没有消息、标题还是兜底值，
 * 所以不必带整条对话的那些字段。
 */
export interface ReusableConversation {
  id: string
  title: string
  /** 恒为 0：能被列进来的对话必然一条消息都没发过 */
  message_count: number
  /** 绑定的执行端（设备 id）；为空 = 本机。复用前要确认它与新选的一致 */
  device_id?: string | null
}

/**
 * 上传到对话工作目录的附件（`POST /api/conversations/{id}/attachments` 的返回）。
 * 发送消息时把 `rel_path` 放进 `attachments`，框架会连同路径一起写进提示词。
 */
export interface AttachmentRef {
  /** 落盘后的文件名（已去掉目录成分） */
  name: string
  /** 相对工作目录的路径，发送消息时用这个值 */
  rel_path: string
  /** 绝对路径（只在界面上展示，供用户复制） */
  path: string
  size: number
}

export interface MessagePart {
  /**
   * text 为正文片段；与 thinking / 工具事件一起按真实发生顺序排列。
   * log / error 是外部 MCP 观测落库的补充块（网页气泡只忽略展示，不影响过程流水）。
   */
  kind: 'thinking' | 'text' | 'tool_call' | 'tool_result' | 'log' | 'error'
  text?: string
  name?: string
  id?: string | null
  input?: Record<string, unknown>
  output?: string
  is_error?: boolean
  level?: string
  ts?: string
  duration_ms?: number
}

export interface Message {
  id: string
  conversation_id: string
  role: 'user' | 'assistant' | 'system'
  content: string
  parts: MessagePart[]
  usage: Record<string, unknown>
  /** usage 快照的协议（老行为空）；前端据此按同一口径归一化 */
  usage_protocol?: string | null
  status: string
  error?: string | null
  created_at: string
  /** 这条回复由哪个智能体产出；为空 = 对话归属的智能体，非空 = @ 召唤的 */
  agent_profile_id?: string | null
}

/**
 * 流事件类型：`run.*` / `message.*` / `tool.*` 等是适配器协议；
 * `turn.started` / `task_card` / `stream.closed` 是框架自有的传输层事件。
 */
export type AgentEventType =
  | 'turn.started' | 'task_card' | 'run.started' | 'message.delta' | 'thinking.delta' | 'tool.call'
  | 'tool.result' | 'usage' | 'usage.raw' | 'context.usage' | 'context.window' | 'context.compacted'
  | 'session' | 'log' | 'error' | 'run.finished' | 'stream.closed'

export interface AgentEvent {
  type: AgentEventType
  text?: string
  name?: string
  call_id?: string
  payload?: Record<string, unknown>
  run_id?: string
  conversation_id?: string
  assistant_message_id?: string
  agent?: string
}

export interface Overview {
  version: string
  version_history: VersionRecord[]
  app_name: string
  data_dir: string
  workspaces_root: string
  agent_types: number
  installed_types: number
  active_runs: { id: string; conversation_id: string; agent_name: string; status: string; elapsed_seconds: number }[]
}

export interface VersionRecord {
  version: string
  date: string
  title: string
  highlights: string[]
}

/* ---------- 用量页（后端 app/api/usage.py）---------- */

/** 一组归一化后的 token 计数（不同适配器的字段名在后端已统一）。 */
export interface UsageTokens {
  input: number
  output: number
  total: number
  cache_read: number
  cache_creation: number
  /** 缓存命中率（0~1）；没有可用的分母时为 null */
  cache_ratio: number | null
  /** 参与统计的消息条数 */
  messages: number
}

export interface UsageAgentRow {
  id: string
  name: string
  avatar: string
  avatar_preset?: string | null
  type_id?: string | null
  type_name?: string | null
  tokens: UsageTokens
}

export interface UsageConversationRow {
  id: string
  title: string
  agent_name?: string | null
  agent_avatar?: string | null
  updated_at?: string | null
  tokens: UsageTokens
}

export interface UsageDayRow {
  date: string
  input: number
  output: number
  total: number
}

export interface UsageSkillRow {
  id: string
  name: string
  type_id: string
  type_name?: string | null
  source_label: string
  /** 所选时间范围内这个技能被调用的次数 */
  calls: number
}

export interface UsageSkills {
  /** 所选范围内的技能调用总次数 */
  calls: number
  /** 所选范围内被调用过的技能数 */
  skills_used: number
  /** 被调用最多的技能（只含所选范围内调用过至少一次的） */
  top: UsageSkillRow[]
}

export interface UsageOverview {
  tokens: UsageTokens
  /** 产生过 token 消耗的对话数 */
  conversations: number
  by_agent: UsageAgentRow[]
  by_conversation: UsageConversationRow[]
  daily: UsageDayRow[]
  /** 按权威源拆分的 token 汇总（gateway / native / harness / legacy）；旧后端可能不返回 */
  by_source?: Record<string, UsageTokens>
  /** 已定价账本行的成本合计（美元）；没有任何已定价行时为 null（未知，不是 0） */
  cost_usd?: number | null
  /** 成本覆盖率：各来源的账本行数（reported / estimated / unknown） */
  cost_coverage?: { reported: number; estimated: number; unknown: number }
  skills: UsageSkills
}

/* ---------- 外部模型 API（后端 app/api/api_keys.py · model_gateway.py）---------- */

/** 一把外部 API Key（**只有掩码**，明文只在签发时返回一次）。 */
export interface ApiKeyRow {
  id: string
  name: string
  gateway_id: string
  gateway_name?: string | null
  key_mask: string
  enabled: boolean
  revoked_at?: string | null
  last_used_at?: string | null
  daily_request_limit?: number | null
  daily_token_limit?: number | null
  monthly_request_limit?: number | null
  monthly_token_limit?: number | null
  created_at?: string | null
}

/** 签发响应：比列表多一个一次性明文 `key`。 */
export interface ApiKeyCreateResult extends ApiKeyRow {
  key: string
  key_warning: string
}

/* 对外 MCP Server（后端 app/mcp_server/） */

/** 一枚对外 MCP 令牌（只有掩码；明文只在签发响应里出现一次）。 */
export interface McpAccessTokenRow {
  id: string
  owner_id?: string | null
  name: string
  key_mask: string
  scopes: string[]
  allowed_agent_ids: string[] | null
  allowed_team_ids: string[] | null
  max_concurrent_runs: number
  enabled: boolean
  expires_at?: string | null
  expired: boolean
  last_used_at?: string | null
  revoked_at?: string | null
  created_at?: string | null
  updated_at?: string | null
}

/** 一个可勾选的 MCP 作用域说明。 */
export interface McpScopeMeta {
  id: string
  label: string
  description: string
  default: boolean
}

/** 令牌列表响应：包含端点地址与作用域元数据。 */
export interface McpTokenListResult {
  tokens: McpAccessTokenRow[]
  endpoint_url: string
  available_scopes: McpScopeMeta[]
  server_enabled: boolean
}

/** 签发响应：含一次性明文令牌与客户端配置片段。 */
export interface McpTokenCreateResult extends McpAccessTokenRow {
  token: string
  key_warning: string
  endpoint_url: string
  client_config: {
    claude_code: string
    mcp_json: string
    stdio_proxy: string
  }
}

/** 手工模型单价（美元 / 每百万 token）。 */
export interface UsagePricingRow {
  id: string
  model_pattern: string
  input_per_million: number
  output_per_million: number
  cache_read_per_million: number
  cache_creation_per_million: number
  owner_global: boolean
  enabled: boolean
  created_at?: string | null
}

/** 一行账本明细（审计视图用）。 */
export interface UsageRecordRow {
  id: string
  run_id: string
  request_id: string
  source: string
  /** 双轨采集标记：agent_report / gateway_proxy（老行为 null） */
  telemetry_source?: string | null
  origin: string
  api_key_id?: string | null
  conversation_id?: string | null
  agent_type_id?: string
  agent_profile_id?: string | null
  model: string
  provider: string
  usage_protocol?: string | null
  normalizer_version?: string | null
  response_shape?: string | null
  upstream_request_id?: string | null
  raw_usage?: Record<string, unknown> | null
  input_tokens?: number | null
  output_tokens?: number | null
  cache_read_tokens?: number | null
  cache_creation_tokens?: number | null
  reasoning_tokens?: number | null
  context_tokens?: number | null
  api_calls: number
  api_duration_ms?: number | null
  cost_usd?: number | null
  cost_source: string
  cost_pricing?: Record<string, unknown> | null
  is_estimated: boolean
  created_at: string
}

export interface UsageRecordPage {
  records: UsageRecordRow[]
  has_more: boolean
  limit: number
  offset: number
}

/** 「设置 → 关于 → 检测更新」的状态（GET /api/update/check 与 /api/update/status 同形）。 */
export interface UpdateStatus {
  /** 部署形态：managed（托管，可一键更新）/ source（源码模式，只能提示走 git） */
  mode: 'managed' | 'source'
  current_version: string
  /** GitHub 最新 Release（检测失败 / 没有 Release 时为 null） */
  latest: {
    tag: string
    version: string
    title: string
    notes: string
    published_at: string
    asset_size: number
  } | null
  update_available: boolean
  /** 托管模式才允许安装；源码模式界面只提示「用 git 更新」 */
  can_install: boolean
  /** releases/ 里已装好的版本（降序） */
  installed_versions: string[]
  rollback_available: boolean
  /** 上一次「更新 / 回滚 → 重启」的记录（重启完成后读一次，用于展示结果横幅） */
  pending_restart: { action: string; version: string; from_version: string; at: number } | null
}

/** 一键更新 / 回滚的 SSE 事件（`update.*` 信封，见 `api/update.py`）。 */
export type UpdateEvent =
  | { type: 'update.started'; current: string }
  | { type: 'update.downloading'; version: string; size: number; published_at: string; notes: string }
  | { type: 'update.restarting'; action: 'update' | 'rollback'; version: string; restarting: boolean }
  | { type: 'update.error'; message: string }

/**
 * 桌面端更新状态机的阶段（与 `desktop/src/main/updater.ts` 保持同形）。
 * 桌面端只有「下载完整安装包」这一种更新形态，没有后端自更新的轻量通道。
 */
export type DesktopUpdatePhase =
  | 'idle'
  | 'checking'
  | 'downloading'
  | 'downloaded'
  | 'up-to-date'
  | 'error'
  | 'unsupported'

/** 桌面壳更新状态（preload 的 `desktop-update:status` 返回形状）。 */
export interface DesktopUpdateState {
  /** 当前构建是否具备自动更新能力（开发模式 / macOS 未签名 / 不支持的平台为 false）。 */
  supported: boolean
  /** 壳自身版本（desktop/package.json 的 version，形如 0.1.3）。 */
  current_version: string
  phase: DesktopUpdatePhase
  /** 远端可用的新版本；没发现 / 已是最新时为 null。 */
  available_version: string | null
  /** 下载进度（0-100）。 */
  percent: number
  /** 失败原因（phase 为 error / unsupported 时给出）。 */
  error: string | null
}

/** preload 暴露的壳更新 API（`window.codaDesktop.updates`）。 */
export interface DesktopUpdateBridge {
  status: () => Promise<DesktopUpdateState>
  check: () => Promise<DesktopUpdateState>
  install: () => Promise<void>
  onState: (callback: (state: DesktopUpdateState) => void) => () => void
}

/** 数据目录是谁定的：默认 / 设置页自选 / 环境变量 / 默认位置不可写后的回退。 */
export type DesktopDataDirSource = 'default' | 'custom' | 'env' | 'fallback'

/** `window.codaDesktop.dataDir.get()` 的返回形状。 */
export interface DesktopDataDirInfo {
  current: string
  default: string
  source: DesktopDataDirSource
  /** 是否被 `CODA_DATA_DIR` 环境变量接管（此时设置页不让改）。 */
  envOverride: boolean
}

/** 更改数据目录的结果；成功切换时应用会自动重启，通常等不到返回值。 */
export interface DesktopDataDirChangeResult {
  ok?: boolean
  canceled?: boolean
  error?: string
}

/** preload 暴露的数据目录桥（`window.codaDesktop.dataDir`）。 */
export interface DesktopDataDirBridge {
  get: () => Promise<DesktopDataDirInfo | { error: string }>
  open: () => Promise<{ ok?: boolean; error?: string }>
  change: () => Promise<DesktopDataDirChangeResult>
}

/* ============================================================
   桌面壳「连接远程设备」——与 desktop/src/main/connections.ts 同形
   ============================================================ */

/** 一条已保存的远程连接（令牌不出现在这个形状里）。 */
export interface DesktopConnectionProfile {
  id: string
  name: string
  endpoint: string
  platform: string
  version: string
  /** 远端 `devices` 表里这条客户端授权的 id（删除时远端会顺手吊销）。 */
  device_id: string
  created_at: string
  last_connected_at: string | null
}

/** 连接管理器当前状态：本机 / 远程 + 全部配置。 */
export interface DesktopConnectionState {
  mode: 'local' | 'remote'
  profile: DesktopConnectionProfile | null
  profiles: DesktopConnectionProfile[]
  /** 令牌保存方式：safe = 系统密钥环加密；plain = 无密钥环时降级明文（0600）。 */
  encryption: 'safe' | 'plain'
}

/** 远端 `/api/devices/info` 的返回（配对前先确认「这确实是个 Coda」）。 */
export interface RemoteDeviceInfo {
  app: string
  version: string
  auth_enabled: boolean
  pairing_supported: boolean
  /** 远端支持把设备令牌当登录态（桌面直接加载远端 UI 的前提）。 */
  remote_ui_supported?: boolean
  device?: { id?: string; name?: string; platform?: string }
}

export type DesktopConnectionTestResult =
  | { ok: true; info: RemoteDeviceInfo }
  | { ok: false; error: string }

export type DesktopConnectionPairResult =
  | { ok: true; profile: DesktopConnectionProfile }
  | { ok: false; error: string }

/** 「允许局域网访问」的状态（`window.codaDesktop.lan.get()`）。 */
export interface DesktopLanInfo {
  /** 是否已开启。开启后局域网可连本机的设备配对 / 执行接口。 */
  enabled: boolean
  /** 本机在局域网里可被访问的地址（`http://<ip>:<port>`），填到远端即可。 */
  addresses: string[]
}

/** preload 暴露的局域网开关桥（`window.codaDesktop.lan`）。 */
export interface DesktopLanBridge {
  get: () => Promise<DesktopLanInfo | { error: string }>
  /** 开关；改动要重启应用才生效。 */
  set: (enabled: boolean) => Promise<{ ok?: boolean; error?: string }>
}

/** preload 暴露的连接管理桥（`window.codaDesktop.connection`）。 */
export interface DesktopConnectionBridge {
  /** 当前页面是不是远端 UI（决定 401 时显示登录页还是「连接已失效」）。 */
  isRemote: boolean
  state: () => Promise<DesktopConnectionState>
  test: (endpoint: string) => Promise<DesktopConnectionTestResult>
  pair: (input: { endpoint: string; code: string; name?: string }) =>
    Promise<DesktopConnectionPairResult>
  /** 高级兜底：直接粘贴远端生成的设备令牌（dev_ 开头）。 */
  manual: (input: { endpoint: string; token: string; name?: string }) =>
    Promise<DesktopConnectionPairResult>
  connect: (id: string) => Promise<{ ok: boolean; error?: string }>
  switchLocal: () => Promise<{ ok: boolean; error?: string }>
  remove: (id: string) => Promise<{ ok: boolean; error?: string }>
  openManager: () => void
  onState: (callback: (state: DesktopConnectionState) => void) => () => void
}

export interface TestResult {
  ok: boolean
  message: string
  checks: { name: string; ok: boolean; detail: string }[]
}

/* ============================================================
   协作域（多智能体工单协作）—— 与后端 app/collab/schemas.py 一一对应
   ============================================================ */

/** 节点在协作里的岗位 */
export type CollabDuty = 'coordinator' | 'engineer' | 'reviewer'
/** 有向边的类型：派发 / 审查 / 打回 */
export type CollabEdgeKind = 'assign' | 'review' | 'rework'
/** 节点端口：输入在左/上，输出在右/下。 */
export type CollabEdgePort = 'left' | 'right' | 'top' | 'bottom'
export type CollabWorkspaceScope = 'none' | 'read' | 'write'
/** 一个节点在一轮里能发起的动作 */
export type CollabTicketAction =
  | 'delegate' | 'submit' | 'review' | 'done' | 'ask_user' | 'escalate' | 'reject'

/** `ask_user` 的一条可点选项；`freeform` 表示点它只是把焦点交给输入框。 */
export interface CollabChoice {
  label: string
  value: string
  description?: string | null
  freeform?: boolean
}

export interface CollabNode {
  key: string
  agent_profile_id: string
  label: string
  duty: CollabDuty
  instructions: string
  capability_scope: string
  /** null 表示按 duty 取默认值 */
  workspace_scope: CollabWorkspaceScope | null
  /** 空数组表示按 duty 取默认动作集合 */
  output_contract: CollabTicketAction[]
  max_rounds: number
  /** 协作专属技能分配：null = 跟随智能体页面的分配；给了列表以它为准（不写回智能体） */
  skill_ids?: string[] | null
  /** 协作专属 MCP 分配：语义同 skill_ids */
  mcp_ids?: string[] | null
  x: number
  y: number
}

export interface CollabEdge {
  id: string
  from_key: string
  to_key: string
  kind: CollabEdgeKind
  label: string
  /** 这条边额外的返工轮次上限（0 = 不额外限制）：实际上限取「边 / 节点 / 运行时预算」三者最小 */
  max_rounds: number
  /** 画布端口方向；旧数据为空时由画布按节点相对位置自动推断。 */
  from_side?: CollabEdgePort | null
  to_side?: CollabEdgePort | null
}

export interface CollabGraph {
  nodes: CollabNode[]
  edges: CollabEdge[]
}

export interface CollabBudget {
  max_steps: number
  max_tickets: number
  max_rounds_per_ticket: number
  max_tokens: number
  timeout_seconds: number
  /** 单步限时（秒，0 = 不限）：一个工单步骤 / 聊天回复的执行上限 */
  step_timeout_seconds?: number
  /** 同一波最多并行推进几个工单步骤；1 = 完全串行（默认），上限 8 */
  max_parallel?: number
}

/**
 * `POST /api/collab/runs/{id}/budget` 的请求体：预算超限挂起后只允许调高，
 * 新值必须大于当前已用量（`max_tokens=0` 表示不限）。
 */
export interface CollabBudgetPatch {
  max_steps?: number
  max_tickets?: number
  max_tokens?: number
  timeout_seconds?: number
  step_timeout_seconds?: number
  max_parallel?: number
}

export interface CollabIssue {
  code: string
  message: string
  node_key?: string | null
  edge_id?: string | null
  /** 前端归一化后写入的严重级别；服务端已分别放在 errors / warnings 两个数组里 */
  severity?: 'error' | 'warning'
}

export interface CollabValidation {
  ok: boolean
  errors: CollabIssue[]
  warnings: CollabIssue[]
}

export interface CollabTeam {
  id: string
  /** 所属用户 id（鉴权关闭时为空） */
  owner_id?: string | null
  name: string
  description?: string | null
  /** 唯一能与用户对话的节点 key */
  entry_key?: string | null
  workspace_dir?: string | null
  graph: CollabGraph
  budget: CollabBudget
  node_count: number
  created_at: string
  updated_at: string
  validation: CollabValidation
}

/** `PUT /api/collab/teams/{id}` 的请求体（对应后端 `TeamUpdate`：整图替换）。 */
export interface CollabTeamUpdate {
  name?: string
  description?: string | null
  entry_key?: string | null
  workspace_dir?: string | null
  graph?: CollabGraph
  budget?: CollabBudget
}

/** `POST /api/collab/teams/{id}/validate` 的请求体（对应后端 `TeamValidateIn`）。 */
export interface CollabTeamValidateIn {
  graph?: CollabGraph
  entry_key?: string | null
}

export type CollabRunStatus = 'running' | 'waiting_user' | 'done' | 'error' | 'cancelled' | 'interrupted'

export type CollabTicketState =
  | 'open' | 'working' | 'waiting_children' | 'review' | 'rework'
  | 'escalated' | 'done' | 'rejected' | 'blocked'

/** 一次上报：`from` 谁上报的、`reason` 卡在哪、`need` 需要上层做什么、`hops` 已经过谁 */
export interface CollabEscalation {
  from?: string
  reason?: string
  need?: string
  hops?: string[]
}

export interface CollabTicket {
  id: string
  run_id: string
  /** 非空表示这是拆解出来的子工单 */
  parent_ticket_id?: string | null
  from_agent_profile_id?: string | null
  to_agent_profile_id: string
  /** 谁拆的谁汇总（子工单完成后回到这里） */
  owner_key: string
  /** 现在谁握着 */
  holder_key: string
  /** 最近一次提交待审的节点（打回时默认退回给它） */
  submitter_key: string
  title: string
  brief: { goal?: string; requirements?: string[]; acceptance?: string[]; constraints?: string[]; deliverables?: string[] }
  state: CollabTicketState
  round: number
  max_rounds: number
  verdict?: string | null
  review_comment?: string | null
  result: Record<string, unknown>
  /** 最近一次上报记录；非空表示这张工单曾被上报过 */
  escalation?: CollabEscalation
  created_at: string
  updated_at: string
  closed_at?: string | null
}

export interface CollabStep {
  id: string
  run_id: string
  ticket_id?: string | null
  /** 用户自己的发言没有智能体 */
  agent_profile_id?: string | null
  profile_name?: string | null
  /** 节点 key；用户自己的发言是 "user" */
  role_key: string
  duty: string
  sequence: number
  action: string
  /** delegate 把活交给了哪个节点 key；空串表示不是派发（用于还原交接链） */
  target_key?: string
  status: string
  content: string
  /** 引擎派生的结构化摘要（下游看到的是它，而不是 content） */
  gist: string
  /**
   * 详情接口不再携带完整过程（长跑一次能积累几十 MB 的工具流水）：
   * `parts` 恒为空数组，`parts_count` 说明这一步有多少过程片段；
   * 点开「过程」折叠块时用 `api.getCollabStepParts` 按需加载。
   */
  parts: MessagePart[]
  parts_count?: number
  /** 这一步调用过的工具名（后端从 parts 提取、去重限量；看板/进度展示用） */
  tool_names?: string[]
  usage: Record<string, unknown>
  error?: string | null
  audit: Record<string, unknown>
  started_at: string
  finished_at?: string | null
}

/** 入口智能体聊天的一条消息（对应后端 `collab_messages`）。 */
export interface CollabChatMessage {
  id: string
  run_id: string
  /** user = 你；leader = 入口智能体 */
  sender: 'user' | 'leader'
  role_key: string
  agent_profile_id?: string | null
  sequence: number
  status: string
  content: string
  parts: MessagePart[]
  usage: Record<string, unknown>
  error?: string | null
  /** 需求细化与同步结果 */
  meta: Record<string, unknown>
  created_at: string
  finished_at?: string | null
}

export interface CollabRun {
  id: string
  team_id: string
  team_name?: string | null
  title: string
  goal: string
  status: CollabRunStatus
  entry_key?: string | null
  workspace_dir?: string | null
  /** 本次运行的预算（界面显示「已用 / 上限」） */
  budget: CollabBudget
  steps_used: number
  tickets_used: number
  usage: Record<string, unknown>
  error?: string | null
  created_at: string
  updated_at: string
  ticket_count: number
  open_tickets: number
}

/**
 * 正在跑的协作智能体（`GET /api/collab/active-runs`）。
 *
 * 协作的运行登记在**协作域自己**那份运行表里，所以对话域的 `/api/system/overview` 看不到它们 ——
 * 设置页的「正在运行的智能体」要两处都取。
 */
export interface ActiveCollabRun {
  /** 协作运行 id（点进去看这条运行） */
  run_id: string
  /** 这条运行的名字（后端补上的，界面好认） */
  title?: string | null
  agent_name: string
  /** step＝工单步骤，chat＝入口智能体与用户的对话回复 */
  kind: 'step' | 'chat'
  node_key?: string | null
  elapsed_seconds: number
}

export interface CollabRunDetail extends CollabRun {
  /**
   * 这次运行实际使用的那张编排图（第一次推进时冻结；还没开跑 / 升级前的老运行是协作组现图）。
   * 进度图与岗位名都按它渲染：之后改协作组，老运行也不会张冠李戴。
   */
  graph: CollabGraph
  tickets: CollabTicket[]
  steps: CollabStep[]
  chat_messages: CollabChatMessage[]
  /** 刷新时是否有一条 CEO 回复仍在生成 */
  chat_active: boolean
}

/* ---------- 协作信封事件（app/collab/protocol.py）---------- */

export type CollabEventType =
  | 'collab.run.started' | 'collab.step.started' | 'collab.step.event' | 'collab.step.finished'
  | 'collab.ticket.created' | 'collab.ticket.updated' | 'collab.run.status' | 'collab.notice'
  | 'collab.chat.started' | 'collab.chat.event' | 'collab.chat.finished'

/** 传输层在 SSE 收尾时补发的事件（不属于协作信封）：用来区分「正常结束」与「连接被切断」。 */
export interface StreamClosedEvent {
  type: 'stream.closed'
}

export interface CollabEvent {
  type: CollabEventType
  run_id?: string
  team_id?: string
  title?: string
  entry_key?: string | null
  step_id?: string
  ticket_id?: string | null
  /** 岗位 key（对应图上的节点） */
  node_key?: string
  role_key?: string
  duty?: string
  agent_name?: string
  /** collab.step.event 里内嵌的原始智能体事件 */
  event?: AgentEvent
  status?: string
  reason?: string | null
  action?: string
  usage?: Record<string, unknown>
  error?: string | null
  ticket?: CollabTicket
  text?: string
  /** notice 级别：info / warn / error / ask */
  level?: string
  /** `collab.notice` 且 level=ask 时一并带上，便于即时渲染决策卡 */
  question?: string
  options?: CollabChoice[]
  /** 聊天事件：这一条回复的消息 ID */
  message_id?: string
  /** 聊天结束时的解析/同步告警 */
  warning?: string | null
  /** 聊天里识别到并同步进工单的需求更新 */
  applied?: {
    ticket_ids?: string[]
    ticket_count?: number
    fields?: string[]
    update?: Record<string, unknown>
  }
  /** CEO 判断这条消息需要推进任务时携带的决策卡数据（chat_finished） */
  advance?: {
    reason?: string
    order?: string
    options?: CollabChoice[]
  } | null
}


/* ---------- 多用户系统（后端 app/api/auth.py）---------- */

/** 当前登录用户（不含口令哈希；接口从不回密钥）。 */
export interface AuthUser {
  id: string
  username: string
  display_name?: string | null
  email?: string | null
  role: 'admin' | 'member'
  is_active: boolean
  created_at: string
  /**
   * 头像标识（文件名摘要）：有值时由 `lib/avatar.ts` 带令牌 fetch 成 blob 渲染；
   * 为空回退到首字母圆。它同时是本地缓存键 —— 换头像就换值。
   */
  avatar?: string | null
  /**
   * 轨迹调试开关（用户级，权威真值在 `users.trace_debug`，默认关闭）。
   * 前端只读它决定调试按钮显隐，改开关必须走 `api.updateMe`，不能只存本地。
   */
  trace_debug?: boolean
}

/** 登录 / 注册成功的响应。 */
export interface AuthSession {
  access_token: string
  token_type: string
  user: AuthUser
}

/** 登录页需要的公开配置（不需要令牌）。 */
export interface AuthConfig {
  auth_enabled: boolean
  registration_open: boolean
  has_users: boolean
  /**
   * 桌面本机模式：壳已注入本机会话令牌，界面不显示登录 / 注册与账号入口。
   * 网页、Docker、移动端恒为 false —— 不要用 `window.codaDesktop.isDesktop` 代替它
   * （将来在壳里加载远程 Coda 时那个值同样是 true）。
   */
  desktop_local: boolean
}

// --- IM（智能体设定页的「IM」标签：在聊天软件里和智能体说话）--------------------

/** 一个平台字段；`secret` 的值加密落库，界面只显示「已填」。 */
export interface ImPlatformField {
  key: string
  label: string
  secret: boolean
  /** 没有值就必须填；可选字段（逃生门）为 false */
  required: boolean
  hint?: string | null
  options: { value: string; label: string }[]
}

/** 可连接的平台（添加表单由它生成）。 */
export interface ImPlatform {
  id: string
  name: string
  /** 界面上的小图标（后端元数据给，前端不按 id 写映射） */
  icon: string
  fields: ImPlatformField[]
  groups: boolean
  buttons: boolean
  available: boolean
  /** 支持扫码登录：添加弹窗会出现扫码入口 */
  qr: boolean
  note?: string | null
  docs?: string | null
  steps: string[]
}

/** 连接级「发什么」的开关：过程内容默认全部关闭，聊天里只有正文。 */
export interface ImConnectionOptions {
  show_thinking: boolean
  show_tools: boolean
  show_logs: boolean
}

/** 一条 IM 连接：一个平台账号 + 绑定的智能体。 */
export interface ImConnection {
  id: string
  platform: string
  platform_name: string
  account_name: string
  account_id: string
  agent_profile_id?: string | null
  agent_name?: string | null
  agent_avatar?: string | null
  enabled: boolean
  /** ready / connecting / retrying / error / off */
  state: string
  error?: string | null
  /** 已填的密钥字段名（值永不回传） */
  secret_fields: string[]
  /** 发什么：过程内容（思考 / 工具 / 日志），默认都不发 */
  options: ImConnectionOptions
  created_at: string
  updated_at: string
  peers: number
  pending: number
  chats: number
}

/** 发起扫码登录的响应：会话 id + 二维码 PNG 的 data URL + 轮询参数。 */
export interface ImQrStart {
  session: string
  image: string
  interval: number
  expires_in: number
}

/** 一次扫码轮询：confirmed 时连接已由服务端创建。 */
export interface ImQrPoll {
  status: 'wait' | 'scaned' | 'expired' | 'confirmed'
  connection?: ImConnection
}

/** 配对过的账号 / 等待允许的连接请求。 */
export interface ImPeer {
  id: string
  connection_id: string
  sender_id: string
  sender_name: string
  /** pending / allowed / denied */
  state: string
  chat_key: string
  chat_kind: string
  chat_title: string
  created_at: string
}

/** 连接见过的一个聊天。 */
export interface ImChat {
  id: string
  connection_id: string
  chat_key: string
  kind: string
  title: string
  agent_profile_id?: string | null
  agent_name?: string | null
  conversation_id?: string | null
  updated_at: string
}

/** WebDAV 备份配置（GET/PUT /api/backup/config；口令只回掩码，写入留空 = 不改动）。 */
export interface BackupConfigView {
  base_url: string
  username: string
  password_set: boolean
  password_preview: string | null
  remote_dir: string
  keep_count: number
  backup_config_enabled: boolean
  backup_full_enabled: boolean
  schedule_mode: 'interval' | 'daily'
  interval_hours: number
  daily_time: string
}

/** 一次备份 / 恢复动作的历史记录。 */
export interface BackupRunView {
  id: string
  kind: 'config' | 'full'
  status: 'running' | 'success' | 'failed' | 'staged'
  remote_name: string | null
  size: number
  error: string | null
  trigger: 'manual' | 'scheduled'
  started_at: string
  finished_at: string | null
}

/** 当前暂存待重启生效的恢复内容。 */
export interface BackupRestorePending {
  pending: { kind: 'config' | 'full'; file: string; size: number; staged_at: string }[]
}
