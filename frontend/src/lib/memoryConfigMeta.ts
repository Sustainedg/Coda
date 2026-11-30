/**
 * 记忆系统（Basic Memory）配置项的中文说明。
 *
 * 只做「展示层」的翻译与建议，不改变配置键本身：后端仍然按
 * `bm config list` 动态返回字段，这里查不到的新字段会落到「其它配置」，
 * 自动出现且仍可编辑 —— 升级 Basic Memory 不会因为这张表失配而丢字段。
 */

export type MemoryConfigGroupId =
  | 'basic'
  | 'embedding'
  | 'reranker'
  | 'index'
  | 'database'
  | 'cloud'
  | 'logging'
  | 'other'

export type MemoryConfigFieldType = 'text' | 'boolean' | 'enum'

export interface MemoryConfigOption {
  value: string
  label: string
}

export interface MemoryConfigMeta {
  label: string
  description: string
  /** 推荐值 / 调整建议（展示在说明下面）。 */
  suggestion?: string
  group: MemoryConfigGroupId
  /** 高级项默认折叠，点「显示高级配置」才出现。 */
  advanced?: boolean
  type?: MemoryConfigFieldType
  options?: MemoryConfigOption[]
}

export interface MemoryConfigGroupMeta {
  id: MemoryConfigGroupId
  label: string
  description: string
  /** 整组都是高级项：默认折叠。 */
  advanced?: boolean
}

const BOOLEAN_OPTIONS: MemoryConfigOption[] = [
  { value: 'True', label: '开启' },
  { value: 'False', label: '关闭' },
]

export const MEMORY_GROUPS: MemoryConfigGroupMeta[] = [
  {
    id: 'basic',
    label: '基础设置',
    description: '默认项目、写入与导入等日常选项，多数保持默认即可。',
  },
  {
    id: 'embedding',
    label: '语义检索（embedding）',
    description: '把笔记变成向量，支持「按意思搜索」。换模型或维度后需要重建索引。',
  },
  {
    id: 'reranker',
    label: '重排序（reranker）',
    description: '在向量召回后再排一次序，结果更准但更慢；默认关闭。',
  },
  {
    id: 'index',
    label: '索引与性能',
    description: '文件监听、索引并发与批大小；不确定就保持默认。',
  },
  {
    id: 'database',
    label: '数据库（高级）',
    description: 'SQLite / Postgres / Redis / Milvus 的连接与调优，改错会导致记忆库不可用。',
    advanced: true,
  },
  {
    id: 'cloud',
    label: '云同步与账号（高级）',
    description: 'Basic Memory 云服务账号与推广开关；不用云同步就保持默认。',
    advanced: true,
  },
  {
    id: 'logging',
    label: '日志与诊断（高级）',
    description: '日志级别、命令行输出与 Logfire 上报，日常不需要改动。',
    advanced: true,
  },
  {
    id: 'other',
    label: '其它配置（未收录）',
    description: '上游新增、尚未收录中文说明的配置项；不确定时保持默认。',
    advanced: true,
  },
]

const BOOL = (
  label: string,
  description: string,
  suggestion: string,
  group: MemoryConfigGroupId = 'basic',
  advanced = false,
): MemoryConfigMeta => ({
  label,
  description,
  suggestion,
  group,
  advanced,
  type: 'boolean',
  options: BOOLEAN_OPTIONS,
})

/** key → 中文说明。未收录的 key 走 fallback（仍可编辑）。 */
export const MEMORY_CONFIG_META: Record<string, MemoryConfigMeta> = {
  // ---- 基础设置 --------------------------------------------------------------
  auto_update: BOOL(
    '自动更新',
    '启动时自动检查 Basic Memory 的新版本。',
    '建议开启，升级更省心。',
  ),
  update_check_interval: {
    label: '更新检查间隔（秒）',
    description: '自动检查新版本的时间间隔。',
    suggestion: '建议 86400（1 天）。',
    group: 'basic',
  },
  default_project: {
    label: '默认项目',
    description: '新笔记没有指定项目时写入这里。',
    suggestion: '建议 main；想按业务分库再改。',
    group: 'basic',
  },
  default_workspace: {
    label: '默认工作区',
    description: '多工作区部署时的默认工作区。',
    suggestion: '一般留空，由 bm 使用默认工作区。',
    group: 'basic',
    advanced: true,
  },
  default_search_type: {
    label: '默认搜索方式',
    description: '语义 / 关键词 / 混合搜索的默认值。',
    suggestion: '建议留空，由 bm 自动选择最合适的方式。',
    group: 'basic',
  },
  date_order: {
    label: '日期解析顺序',
    description: '从文件名或内容里解析日期时采用的顺序。',
    suggestion: '中文环境建议 YMD（年-月-日）。',
    group: 'basic',
    type: 'enum',
    options: [
      { value: 'YMD', label: 'YMD（年-月-日）' },
      { value: 'DMY', label: 'DMY（日-月-年）' },
      { value: 'MDY', label: 'MDY（月-日-年）' },
    ],
  },
  enable_project_delete: BOOL(
    '允许删除项目',
    '打开后可以在 bm 中删除整个项目（连同其中的笔记）。',
    '建议关闭，避免误删整库。',
  ),
  write_note_overwrite_default: BOOL(
    '写笔记默认覆盖',
    '遇到同名笔记时是否默认允许覆盖。',
    '建议关闭：默认拒绝覆盖，防止误盖内容。',
  ),
  update_permalinks_on_move: BOOL(
    '移动笔记时更新链接',
    '笔记改名或移动后，自动修正其它笔记里指向它的链接。',
    '经常整理笔记建议开启，避免链接失效。',
  ),
  watch_project_reload_interval: {
    label: '文件监听重载间隔（秒）',
    description: '外部改动笔记文件后，隔多久重新加载。',
    suggestion: '默认 300 秒即可。',
    group: 'basic',
    advanced: true,
  },
  project_root: {
    label: '项目根目录',
    description: '笔记项目在磁盘上的存放根目录。',
    suggestion: '建议留空，使用 bm 默认位置。',
    group: 'basic',
    advanced: true,
  },
  skip_initialization_sync: BOOL(
    '跳过初始化同步',
    '启动时跳过第一次全量同步。',
    '建议关闭，否则首次启动可能读不到已有笔记。',
    'basic',
    true,
  ),
  ensure_frontmatter_on_sync: BOOL(
    '同步时补齐 frontmatter',
    '自动给缺少元数据的笔记补上 frontmatter。',
    '建议开启，索引更稳定。',
  ),
  enable_posix_tools: BOOL(
    '启用 POSIX 工具',
    '允许 bm 使用文件系统相关的工具能力。',
    '建议开启（Linux / macOS 部署）。',
    'basic',
    true,
  ),
  kebab_filenames: BOOL(
    '文件名使用短横线',
    '新建笔记用 kebab-case 文件名，而不是原标题。',
    '中文笔记建议关闭，保持中文标题更易读。',
    'basic',
    true,
  ),
  permalinks_include_project: BOOL(
    '永久链接包含项目名',
    '笔记的永久链接带上项目前缀，避免不同项目重名冲突。',
    '建议开启。',
    'basic',
    true,
  ),

  // ---- 索引与性能 ------------------------------------------------------------
  index_changes: BOOL(
    '自动索引变更',
    '笔记内容变化后自动更新索引。',
    '建议开启，否则搜索会漏掉新内容。',
    'index',
  ),
  index_delay: {
    label: '索引延迟（毫秒）',
    description: '文件变化后稍等一小会儿再索引，避免频繁写盘。',
    suggestion: '默认 1000 毫秒即可。',
    group: 'index',
  },
  index_batch_size: {
    label: '索引批大小',
    description: '每批处理的笔记数量。',
    suggestion: '默认 32；内存充足可调大，速度更快。',
    group: 'index',
    advanced: true,
  },
  index_batch_max_bytes: {
    label: '单批最大字节',
    description: '一批索引允许处理的最大数据量。',
    suggestion: '默认 8388608（约 8 MB）。',
    group: 'index',
    advanced: true,
  },
  index_entity_max_concurrent: {
    label: '实体索引并发',
    description: '同时处理实体抽取的数量。',
    suggestion: '默认 4；CPU 充足可适当调大。',
    group: 'index',
    advanced: true,
  },
  index_metadata_update_max_concurrent: {
    label: '元数据更新并发',
    description: '同时更新笔记元数据的数量。',
    suggestion: '默认 4。',
    group: 'index',
    advanced: true,
  },
  index_parse_max_concurrent: {
    label: '解析并发',
    description: '同时解析笔记文件的数量。',
    suggestion: '默认 8。',
    group: 'index',
    advanced: true,
  },
  materialization_workers: {
    label: '物化工作线程',
    description: '后台把变更真正写进索引的线程数。',
    suggestion: '默认 4。',
    group: 'index',
    advanced: true,
  },
  import_upload_max_bytes: {
    label: '导入大小上限（字节）',
    description: '单次导入 / 上传允许的最大体积。',
    suggestion: '默认 104857600（约 100 MB）。',
    group: 'index',
    advanced: true,
  },

  // ---- 语义检索 --------------------------------------------------------------
  semantic_embedding_provider: {
    label: '嵌入提供商',
    description: '生成向量的方式；这是代码枚举值，不是中文描述。',
    suggestion: '本地用 fastembed；云端 API 选 openai 或 litellm，并填写 API 地址与密钥。',
    group: 'embedding',
    type: 'enum',
    options: [
      { value: 'fastembed', label: 'fastembed（本地模型，免 API Key）' },
      { value: 'openai', label: 'openai（OpenAI 兼容接口）' },
      { value: 'litellm', label: 'litellm（多提供商统一接口）' },
    ],
  },
  semantic_embedding_model: {
    label: '嵌入模型',
    description: '把文字转成向量的模型。',
    suggestion: '默认 bge-small-en-v1.5（英文、快）；中文内容可换 fastembed 支持的中文模型。',
    group: 'embedding',
  },
  semantic_embedding_api_base: {
    label: '嵌入 API 地址',
    description: '使用 API 提供商时的接口地址。',
    suggestion:
      'fastembed 留空；云端填 OpenAI 兼容前缀，不要带 /embeddings。例如 https://api.openai.com/v1；' +
      '阿里云百炼 / 千问 MaaS 用 https://<region>.maas.qianwenaiapi.com/compatible-mode/v1。',
    group: 'embedding',
  },
  semantic_embedding_api_key: {
    label: '嵌入 API 密钥',
    description: '使用 API 提供商时的访问密钥。',
    suggestion: '首次填写直接输入密钥；已配置时只显示掩码，留空＝保持原值。',
    group: 'embedding',
  },
  semantic_embedding_batch_size: {
    label: '嵌入批大小',
    description: '一次编码多少条文本。',
    suggestion: '默认 2；内存 / 显存充足可调大，改后建议重建索引。',
    group: 'embedding',
    advanced: true,
  },
  semantic_embedding_sync_batch_size: {
    label: '同步批大小',
    description: '同步索引时一次编码多少条文本。',
    suggestion: '默认 2。',
    group: 'embedding',
    advanced: true,
  },
  semantic_embedding_cache_dir: {
    label: '模型缓存目录',
    description: '本地模型下载后存放的位置。',
    suggestion: '建议留空，使用默认缓存目录。',
    group: 'embedding',
    advanced: true,
  },
  semantic_embedding_dimensions: {
    label: '向量维度',
    description: '输出向量的维度。',
    suggestion: '留空用模型默认值；litellm 的非默认模型必须填（如 1536 / 1024）；修改后需重建索引。',
    group: 'embedding',
  },
  semantic_embedding_query_prefix: {
    label: '查询前缀',
    description: '部分模型要求给查询文本加的前缀。',
    suggestion: '不确定就留空。',
    group: 'embedding',
    advanced: true,
  },
  semantic_embedding_document_prefix: {
    label: '文档前缀',
    description: '部分模型要求给文档文本加的前缀。',
    suggestion: '不确定就留空。',
    group: 'embedding',
    advanced: true,
  },
  semantic_embedding_query_input_type: {
    label: '查询输入类型',
    description: '部分 API 提供商需要的查询类型标记。',
    suggestion: '不确定就留空。',
    group: 'embedding',
    advanced: true,
  },
  semantic_embedding_document_input_type: {
    label: '文档输入类型',
    description: '部分 API 提供商需要的文档类型标记。',
    suggestion: '不确定就留空。',
    group: 'embedding',
    advanced: true,
  },
  semantic_embedding_forward_dimensions: {
    label: '输出维度压缩',
    description: '把模型输出截断到指定维度，节省空间。',
    suggestion: '留空使用模型默认值；修改后需重建索引。',
    group: 'embedding',
    advanced: true,
  },
  semantic_embedding_parallel: {
    label: '本地并行数',
    description: '本地嵌入的并行度。',
    suggestion: '留空自动。',
    group: 'embedding',
    advanced: true,
  },
  semantic_embedding_threads: {
    label: '本地线程数',
    description: '本地模型使用的线程数。',
    suggestion: '留空自动。',
    group: 'embedding',
    advanced: true,
  },
  semantic_embedding_request_concurrency: {
    label: 'API 请求并发',
    description: '调用远端嵌入接口的并发数。',
    suggestion: '默认 4；按服务商限流调整。',
    group: 'embedding',
    advanced: true,
  },
  semantic_min_similarity: {
    label: '最低相似度',
    description: '低于这个分数的搜索结果会被丢弃。',
    suggestion: '0～1，越大越严格；建议 0.55。',
    group: 'embedding',
  },
  semantic_vector_k: {
    label: '向量召回数量',
    description: '语义搜索先取回多少条候选结果。',
    suggestion: '越大召回越多但更慢；建议 100。',
    group: 'embedding',
  },
  semantic_vector_index: {
    label: '向量索引类型',
    description: '向量检索使用的索引后端。',
    suggestion: 'SQLite 部署无需修改。',
    group: 'embedding',
    advanced: true,
  },
  semantic_postgres_prepare_concurrency: {
    label: 'Postgres 准备并发',
    description: 'Postgres 向量索引的预处理并发数。',
    suggestion: '仅 Postgres 部署使用，保持默认。',
    group: 'embedding',
    advanced: true,
  },

  // ---- 重排序 ----------------------------------------------------------------
  reranker_enabled: BOOL(
    '启用重排序',
    '在向量召回后做二次排序，结果更准但更慢。',
    '默认关闭；检索不够准时再开启。',
    'reranker',
  ),
  reranker_provider: {
    label: '重排序提供商',
    description: '重排序模型从哪里运行。',
    suggestion: '默认 fastembed（本地）。',
    group: 'reranker',
    advanced: true,
  },
  reranker_model: {
    label: '重排序模型',
    description: '二次排序使用的模型。',
    suggestion: '默认 jina-reranker-v1-tiny-en（英文、快）。',
    group: 'reranker',
    advanced: true,
  },
  reranker_candidates: {
    label: '重排序候选数',
    description: '送入重排序的候选条数。',
    suggestion: '默认 20；越大越准也越慢。',
    group: 'reranker',
    advanced: true,
  },
  reranker_max_document_chars: {
    label: '单文档最大字符',
    description: '每条候选参与重排序的最大长度。',
    suggestion: '默认 2000。',
    group: 'reranker',
    advanced: true,
  },
  reranker_timeout: {
    label: '重排序超时（秒）',
    description: '单次重排序的最长等待时间。',
    suggestion: '默认 30。',
    group: 'reranker',
    advanced: true,
  },
  reranker_api_base: {
    label: '重排序 API 地址',
    description: '使用 API 方式时的接口地址。',
    suggestion: 'fastembed 本地模式留空。',
    group: 'reranker',
    advanced: true,
  },
  reranker_api_key: {
    label: '重排序 API 密钥',
    description: '使用 API 方式时的访问密钥。',
    suggestion: '不用 API 就留空。',
    group: 'reranker',
    advanced: true,
  },

  // ---- 数据库 ----------------------------------------------------------------
  database_backend: {
    label: '数据库类型',
    description: '记忆库使用哪种数据库。',
    suggestion: '单人 / 小团队用 sqlite；多人并发再考虑 postgres。',
    group: 'database',
  },
  database_url: {
    label: '数据库连接串',
    description: 'Postgres 等数据库的连接地址。',
    suggestion: 'sqlite 模式留空。',
    group: 'database',
  },
  db_pool_size: {
    label: '连接池大小',
    description: '数据库常驻连接数。',
    suggestion: '默认 20。',
    group: 'database',
  },
  db_pool_overflow: {
    label: '连接池溢出上限',
    description: '常驻连接用满后允许临时增加的连接数。',
    suggestion: '默认 40。',
    group: 'database',
  },
  db_pool_recycle: {
    label: '连接回收时间（秒）',
    description: '连接使用多久后回收重建。',
    suggestion: '默认 180。',
    group: 'database',
  },
  sqlite_mmap_size: {
    label: 'SQLite 内存映射大小（字节）',
    description: '用 mmap 加速读写的上限。',
    suggestion: '默认 268435456（约 256 MB）。',
    group: 'database',
  },
  sqlite_page_size: {
    label: 'SQLite 页大小',
    description: '数据库页大小。',
    suggestion: '默认 4096；已有库不要改。',
    group: 'database',
  },
  sqlite_synchronous: {
    label: 'SQLite 同步级别',
    description: '写入磁盘的保守程度。',
    suggestion: '默认 NORMAL，性能与安全平衡。',
    group: 'database',
  },
  sqlite_wal_autocheckpoint: {
    label: 'WAL 自动检查点',
    description: 'WAL 日志累积多少页后自动合并。',
    suggestion: '默认 1000。',
    group: 'database',
  },
  redis_url: {
    label: 'Redis 地址',
    description: '可选的缓存 / 任务队列地址。',
    suggestion: '不用 Redis 就留空。',
    group: 'database',
  },
  redis_max_connections: {
    label: 'Redis 最大连接数',
    description: '同时连接 Redis 的上限。',
    suggestion: '默认 20。',
    group: 'database',
  },
  milvus_uri: {
    label: 'Milvus 地址',
    description: '可选的外部向量库地址。',
    suggestion: '用 SQLite 向量库就留空。',
    group: 'database',
  },
  milvus_token: {
    label: 'Milvus 令牌',
    description: '连接 Milvus 的凭据。',
    suggestion: '按部署填写；界面只显示掩码。',
    group: 'database',
  },
  milvus_database: {
    label: 'Milvus 数据库',
    description: 'Milvus 中的库名。',
    suggestion: '默认 default。',
    group: 'database',
  },
  milvus_collection_prefix: {
    label: 'Milvus 集合前缀',
    description: '向量集合的名称前缀。',
    suggestion: '默认 basic_memory。',
    group: 'database',
  },
  milvus_timeout_seconds: {
    label: 'Milvus 超时（秒）',
    description: '访问 Milvus 的最长等待时间。',
    suggestion: '默认 30。',
    group: 'database',
  },

  // ---- 云同步 ----------------------------------------------------------------
  cloud_api_key: {
    label: '云服务 API Key',
    description: '连接 Basic Memory 云服务的密钥。',
    suggestion: '不用云同步就留空；界面只显示掩码。',
    group: 'cloud',
  },
  cloud_client_id: {
    label: '云客户端 ID',
    description: '本机在云服务里的客户端标识。',
    suggestion: '自动生成，一般不改。',
    group: 'cloud',
  },
  cloud_domain: {
    label: '云登录域名',
    description: '云服务登录授权使用的域名。',
    suggestion: '保持默认。',
    group: 'cloud',
  },
  cloud_host: {
    label: '云服务地址',
    description: 'Basic Memory 云服务的接口地址。',
    suggestion: '保持默认。',
    group: 'cloud',
  },
  cloud_promo_first_run_shown: {
    label: '首次推广提示已显示',
    description: '记录云服务推广提示是否展示过。',
    suggestion: '自动维护，不用改。',
    group: 'cloud',
  },
  cloud_promo_last_version_shown: {
    label: '推广提示版本',
    description: '上次展示推广提示的版本号。',
    suggestion: '自动维护，不用改。',
    group: 'cloud',
  },
  cloud_promo_opt_out: BOOL(
    '关闭云服务推广',
    '不再展示云服务推广提示。',
    '不想看推广可以开启。',
    'cloud',
  ),

  // ---- 日志与诊断 ------------------------------------------------------------
  log_level: {
    label: '日志级别',
    description: '输出日志的详细程度。',
    suggestion: '平时 INFO；排查问题再改 DEBUG。',
    group: 'logging',
    type: 'enum',
    options: [
      { value: 'DEBUG', label: 'DEBUG（最详细）' },
      { value: 'INFO', label: 'INFO（推荐）' },
      { value: 'WARNING', label: 'WARNING' },
      { value: 'ERROR', label: 'ERROR（只记错误）' },
    ],
  },
  cli_output_style: {
    label: '命令行输出样式',
    description: 'bm 命令行的输出格式。',
    suggestion: '默认 rich；平台内影响不大。',
    group: 'logging',
  },
  env: {
    label: '运行环境标识',
    description: '标记当前运行环境（dev / prod 等）。',
    suggestion: '一般不用改。',
    group: 'logging',
  },
  format_on_save: BOOL(
    '保存时格式化',
    '保存笔记时调用外部格式化命令。',
    '建议关闭，避免误改笔记内容。',
    'logging',
    true,
  ),
  formatter_command: {
    label: '格式化命令',
    description: '保存时执行的外部命令。',
    suggestion: '仅在开启「保存时格式化」时填写。',
    group: 'logging',
    advanced: true,
  },
  formatter_timeout: {
    label: '格式化超时（秒）',
    description: '外部格式化命令的最长执行时间。',
    suggestion: '默认 5。',
    group: 'logging',
    advanced: true,
  },
  logfire_enabled: BOOL(
    '启用 Logfire',
    '是否把诊断日志上报到 Logfire。',
    '建议关闭，除非你正在排查问题并接入了 Logfire。',
    'logging',
    true,
  ),
  logfire_environment: {
    label: 'Logfire 环境',
    description: '上报时标记的环境名。',
    suggestion: '留空。',
    group: 'logging',
    advanced: true,
  },
  logfire_send_to_logfire: BOOL(
    '发送日志到 Logfire',
    '是否真正把日志上传到 Logfire。',
    '建议关闭。',
    'logging',
    true,
  ),
  logfire_service_name: {
    label: 'Logfire 服务名',
    description: '上报时使用的服务名。',
    suggestion: '默认 basic-memory。',
    group: 'logging',
    advanced: true,
  },
}

/** 查一条配置的展示元数据；未收录的 key 走兜底（仍可编辑）。 */
export function memoryMetaFor(key: string): MemoryConfigMeta {
  return (
    MEMORY_CONFIG_META[key] ?? {
      label: key,
      description: '上游新增的配置项，暂无中文说明。',
      suggestion: '不确定时保持默认，或点「恢复默认」。',
      group: 'other',
      advanced: true,
    }
  )
}

/** 把 bm 的 True/False 值翻成中文；其它值原样返回。 */
export function memoryValueLabel(meta: MemoryConfigMeta, value: string | null): string | null {
  if (value == null || value === '') return null
  if (meta.type === 'boolean') {
    return /^(true|1|yes|on)$/i.test(value.trim()) ? '开启' : '关闭'
  }
  return value
}

/** 编辑框里用的标准值（True / False）；未设置时返回空串。 */
export function memoryDraftValue(meta: MemoryConfigMeta, value: string | null): string {
  if (value == null || value === '') return ''
  if (meta.type === 'boolean') {
    return /^(true|1|yes|on)$/i.test(value.trim()) ? 'True' : 'False'
  }
  return value
}
