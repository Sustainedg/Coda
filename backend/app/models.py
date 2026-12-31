"""数据库结构。

产品的核心概念：

* :class:`Gateway`      —— 网关：一个 OpenAI / Anthropic / Gemini 兼容的端点。
  分「自定义网关」与「官方链路」两类，**是 API 密钥的唯一来源**。
* :class:`Credential`   —— 凭据：工具/服务要用的第三方密钥（全局一份，可被多个智能体引用）。
* :class:`CustomKernel` —— 用户添加的 OpenAI 兼容内核（直连 OpenAI 兼容网关）。
* :class:`AgentProfile` —— 智能体：人格 + 内核 + 网关 + 默认模型。
  用户配置与使用的最小单位（原「角色 + 智能体实例」合并而来）。
* :class:`Conversation` —— 对话，绑定某个智能体并记住内核侧的会话 ID。
* :class:`Skill`        —— 从各智能体内核扫描出来的技能（统一编目）。
* :class:`AgentSkill`   —— 智能体与技能的分配关系（智能体能用的技能只能来自这里）。
* :class:`McpServer`    —— 统一编目的 MCP 服务器（平台新建的「通用」服务器 + 从各内核配置扫出来的）。
* :class:`AgentMcpServer` —— 智能体与 MCP 服务器的分配关系（智能体能挂的 MCP 只能来自这里）。
* :class:`KernelNetworkSetting` —— 内核级网络设置（跟随全局 / 代理 / 直连）。
* :class:`RuntimeStatus` —— 各运行时的可用性检测结果（框架层缓存，不是领域实体）。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.types import TypeDecorator
from sqlmodel import Field, SQLModel


#: **后来新增的可选列**：SQLite 的 ``create_all`` 只建新表、不会给已存在的表补列，
#: 所以在这里登记一次，由 ``db.init_db`` 幂等补齐（见 ``db._add_missing_columns``）。
#: 只允许追加「带默认值、旧行可以留空」的列。
ADDITIVE_COLUMNS: dict[str, dict[str, str]] = {
    # 「默认智能体」这一列是后加的：老行一律按「不是默认」补上，由 bootstrap 在启动时补一颗星
    # 「分组名」也是后加的：老行一律按空串补上（智能体页把空串归到「未分组」）
    # owner_id 是多用户系统后加的：老行留空，由 bootstrap 回填给首任管理员
    "kernel_credential_members": {
        "auth_revision": "INTEGER NOT NULL DEFAULT 0",
    },
    "agent_profiles": {
        "is_default": "BOOLEAN NOT NULL DEFAULT 0",
        "group_name": "VARCHAR(60) NOT NULL DEFAULT ''",
        "owner_id": "VARCHAR(64)",
        # 「智能体自定义头像文件」是后加的：老行留空，界面回退到内置头像包。
        "avatar_file": "VARCHAR(120)",
        # 「内置头像包编号」是后加的：老行留空，界面按 id 稳定兜底一张头像包图。
        "avatar_preset": "VARCHAR(32)",
        # 「指定内核账号槽位」是后加的：老行留空 = 跟随内核当前登录的账号。
        "account_id": "VARCHAR(64)",
        # 「用户偏好 / 核心记忆」是后加的：老行一律按空串补上（= 没有记忆，行为与升级前一致）。
        "user_preferences": "TEXT NOT NULL DEFAULT ''",
        "core_memory": "TEXT NOT NULL DEFAULT ''",
        # ⚠️ 已废弃的历史兼容列：旧库建表时是 NOT NULL 且没有 SQL DEFAULT，删掉 ORM
        # 映射会让老库的 INSERT 直接 NOT NULL constraint failed。新逻辑不再读写这三列，
        # 仅保留列映射与默认值让旧行 / 新行都能写入（Basic Memory 捆绑功能已移除）。
        "memory_enabled": "BOOLEAN NOT NULL DEFAULT 0",
        "memory_mode": "VARCHAR(16) NOT NULL DEFAULT 'shared'",
        "memory_provider": "VARCHAR(24) NOT NULL DEFAULT 'basic_memory'",
        # 「MCP 分配的并发检测版本」是后加的：双向整表编辑（智能体页 / 服务页）
        # 用它做条件更新，避免两边同时保存时后提交者悄悄覆盖先提交者。
        # 它不参与模型路由快照。
        "mcp_revision": "INTEGER NOT NULL DEFAULT 0",
    },
    # 「技能市场页地址」这一列是后加的：老行一律按空串补上（来源仍复用已有的 source_kind）。
    # owner_id 是「按用户隔离技能库」后加的：老行留空 = 全平台共享（内核自带 / 宿主机技能）；
    # 平台导入、市场安装的技能都属于某个用户，按 owner_id 隔离。
    "skills": {
        "source_url": "VARCHAR(500) NOT NULL DEFAULT ''",
        "owner_id": "VARCHAR(64)",
    },
    # 「这条对话单独指定的模型」是后加的；为空表示跟随智能体的默认模型。
    # 老行留空即可，不需要回填。
    # 「最后已读时间」是后加的；为空表示升级前的旧对话，一律当已读（否则升级后满屏未读）。
    # owner_id 是多用户系统后加的：老行留空，由 bootstrap 回填给首任管理员
    # 上下文自动压缩是后加的：老行没有摘要、折叠条数为 0（= 整段历史都还在上下文里）。
    "conversations": {
        "model": "VARCHAR(160)",
        "last_read_at": "DATETIME",
        "owner_id": "VARCHAR(64)",
        "context_summary": "TEXT",
        "context_compacted_count": "INTEGER NOT NULL DEFAULT 0",
        "context_compacted_at": "DATETIME",
        # 「内核侧原生压缩的时间」是后加的（Claude Code auto-compact 等）：
        # 老行留空 = 内核从未压缩过。用于让压缩前的 context_tokens 快照失效。
        "context_kernel_compacted_at": "DATETIME",
        # 「内核上报的真实上下文窗口」是后加的：平台上限设为「自动」时跟随它。
        # 老行留空 = 内核没报过，回退到用户配置 / 默认值。
        "context_kernel_window_tokens": "INTEGER",
        # 「这条对话单独的上下文配置」是后加的：JSON 文本（与用户级配置同形状），
        # 为空 = 跟随用户级配置（默认 auto 跟随内核窗口）。
        "context_settings_json": "TEXT",
        # 「绑定的执行端」是后加的：老行留空 = 本机（行为与升级前一致）。
        "device_id": "VARCHAR(64)",
        # 「远端那条对话的 id」是后加的：老行留空 = 没在远端跑过。
        "device_session_id": "VARCHAR(64)",
        "route_snapshot": "JSON",
        # 「这条对话在**远端**用哪个智能体」：远端智能体的 id 属于**对面**的库，
        # 本地不存在，所以单独存一列（老行为留空 = 按内核类型让对端自己挑）。
        "device_agent_profile_id": "VARCHAR(64)",
        # 「同会话粘性绑定的内核账号成员 id」是后加的：老行留空 = 新会话从队首选号；
        # 同时用于检测跨账号切换，自动失效旧账号的服务端 session_id。
        "credential_member_id": "VARCHAR(64)",
    },
    # 会话令牌版本：改口令 / 管理员重置口令时 +1，让旧令牌立即失效（无状态 JWT 的吊销机制）。
    # 头像文件名是后加的：老行留空，界面回退到「显示名首字母」的渐变圆。
    # 个人访问令牌（PAT）是后加的：哈希与签发时间，老行留空表示还没生成过。
    "users": {
        "token_version": "INTEGER NOT NULL DEFAULT 0",
        "avatar_file": "VARCHAR(120)",
        "pat_hash": "VARCHAR(64)",
        "pat_issued_at": "DATETIME",
        # 系统管理 MCP 专用的长效令牌：与用户自己在「账号」页生成的 PAT 分开，
        # 避免自动配置时轮换掉用户已有的令牌。只存哈希。
        "builtin_mcp_pat_hash": "VARCHAR(64)",
        "builtin_mcp_pat_issued_at": "DATETIME",
        # 轨迹调试开关：用户级、默认关闭；老行补列后一律 False（采集默认不开启）。
        "trace_debug": "BOOLEAN NOT NULL DEFAULT 0",
    },
    # ---- 多用户系统：每张「用户资产」表加 owner_id（可空，老库由 bootstrap 回填给首任管理员）。
    # 运行时状态（runtime_status）、平台设置（platform_settings）是平台级共享数据，不加 owner_id。
    # 网关含 API 密钥，按用户私有；管理员可看全部。
    "gateways": {"owner_id": "VARCHAR(64)"},
    "credentials": {"owner_id": "VARCHAR(64)"},
    # builtin_key 是「平台内置服务器」后加的稳定标识（例如 image-gen）；普通服务器为空。
    # 老行留空即可，不需要回填；内置服务器由启动播种逐用户补齐。
    "mcp_servers": {
        "owner_id": "VARCHAR(64)",
        "builtin_key": "VARCHAR(64)",
        # 「认证模式」是后加的：老行一律按 shared（与升级前一致）。
        # shared = 共享材料（env / headers）；none = 不配鉴权；identity = 独立身份。
        "auth_mode": "VARCHAR(16) NOT NULL DEFAULT 'shared'",
        # 「该服务支持的认证形状」是后加的：由服务端生成（例如 {"kind":"http_bearer"}），
        # 请求方不得自定。老行一律是空对象。
        "auth_schema": "JSON NOT NULL DEFAULT '{}'",
        # 「绑定策略」是后加的：reusable（可复用）/ exclusive（独占身份）。
        # 老行一律按 reusable（与升级前一致：同一个服务可以分给多个智能体）。
        "binding_policy": "VARCHAR(16) NOT NULL DEFAULT 'reusable'",
        # 「端点版本」是后加的：换址一次 +1，凭据据此判断自己是否已因换址失效。
        "endpoint_revision": "INTEGER NOT NULL DEFAULT 1",
    },
    # 「绑定指向哪个身份」是后加的：老行留空 = 旧式共享分配（行为不变）。
    # 注意这一列**不能**加全局唯一约束：非独占服务允许同一个身份被多个智能体引用，
    # 独占与否由条件唯一索引（exclusive = 1 时才生效）承担。
    "agent_mcp_servers": {
        "identity_id": "VARCHAR(64) REFERENCES mcp_identities(id) ON DELETE RESTRICT",
        # 「独占标记」只由服务端按服务策略写入，供 SQLite 条件唯一索引使用。
        "exclusive": "BOOLEAN NOT NULL DEFAULT 0",
    },
    # 「这条回复由哪个智能体产出」是后加的：为空 = 对话归属的智能体（主场）；
    # 非空 = 用户 @ 召唤的智能体。老行留空即可，不需要回填。
    # 「最近一次请求的上下文 token 数」是后加的：会话型内核自己维护上下文，平台看不到
    # 其内部历史，只能由适配器上报。老行留空 = 没有快照，回退到按内容估算。
    # context_snapshot_at 是快照的**采集时刻**（不是消息创建时刻）：内核原生压缩可能发生在
    # 一轮中间，判断「快照是否早于压缩」必须比采集时刻，比 created_at 会把压缩后新上报的
    # 快照误判成压缩前的旧快照。老行留空 = 回退到 created_at（升级前的旧数据没有更好信息）。
    "messages": {
        "agent_profile_id": "VARCHAR(64)",
        "context_tokens": "INTEGER",
        "context_snapshot_at": "DATETIME",
        # 这条消息 usage 快照的协议：前端按同一协议归一化，避免 DeepSeek 等
        # “分离式”被当成 OpenAI 包含式。老行留空 = 前端按字段兜底。
        "usage_protocol": "VARCHAR(32)",
        # 产生这条助手回复的运行 id（外部 MCP 等场景结束后按 run_id 反查明细）。
        # 用户消息与升级前的历史助手消息为空。
        "run_id": "VARCHAR(64)",
    },
    # 历史兼容保留列：``api_key_id`` / ``origin`` 曾用于「外部模型 API」计量，该功能已下线；
    # 但旧库的 ``usage_records`` 表与老备份里仍有这两列，为向后兼容**保留不删**，新逻辑不再写。
    # 新库由 create_all 按最新结构建表，这里只在旧表上补列。
    "usage_records": {
        "api_key_id": "VARCHAR(64)",
        # 成本计算依据（手工价 / 目录价 + 费率 + 快照哈希）是后加的：老行留空 = 无价。
        "cost_pricing": "JSON",
        # 归一化与双轨采集是后加的：老行全部留空，不回填、不重算。
        "raw_usage": "JSON",
        "usage_protocol": "VARCHAR(32)",
        "normalizer_version": "VARCHAR(16)",
        "telemetry_source": "VARCHAR(24)",
        "response_shape": "VARCHAR(24)",
        "upstream_request_id": "VARCHAR(120)",
        # 「本次请求使用的内核账号成员 id」是后加的：老行留空 = 未归属到池成员。
        "credential_member_id": "VARCHAR(64)",
    },
    # 「检查更新」的远端版本缓存是后加的：老行留空 = 还没查过，由后台补测填上。
    # 请求路径只读缓存，绝不跑 ``npm view``（那会把内核管理页拖慢好几秒）。
    "runtime_status": {
        "latest_version": "VARCHAR(160)",
        "latest_checked_at": "DATETIME",
    },
}


def new_id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


#: 账本归属：internal（平台托管 / 原生） / external（外部 API Key）。
#: 放在叶子层，避免上层模块为了一个字符串反向依赖 runtime。
ORIGIN_INTERNAL = "internal"
ORIGIN_EXTERNAL = "external"


class UTCDateTime(TypeDecorator):
    """统一按 UTC 存取的 ``datetime`` 列。

    SQLite 没有原生时区类型：``DateTime(timezone=True)`` 在 SQLite 下**不会**保留
    ``tzinfo``，取出来是「裸 UTC 墙钟时间」。Pydantic 序列化裸时间时不带偏移量
    （``2026-11-18T15:45:41`` 而不是 ``...+00:00``），浏览器会按**本地时区**解析 ——
    东八区用户看到的时间整整少 8 小时。

    所以在这一层统一兜底：

    * **入库**：带时区的值先换算到 UTC 再抹掉 ``tzinfo``（库里的存储格式与历史数据完全一致，
      仍是 ``YYYY-MM-DD HH:MM:SS.ffffff`` 的裸 UTC，不需要迁移）；
    * **出库**：补回 ``tzinfo=UTC``，于是 ``isoformat()`` 一定带 ``+00:00``，
      前端 ``new Date(...)`` 能正确换算到用户本地时间。

    历史数据（本来就是裸 UTC）出库时同样被补上 UTC，无需回填。
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            # 裸时间按「已经是 UTC」处理：调用方忘了带时区时也绝不能当成本地时间存进去。
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class Gateway(SQLModel, table=True):
    """一个模型服务端点（自定义网关或内核官方链路）。

    密钥只存在这里：智能体不再持有密钥，运行时从网关解密后注入 ``AgentContext``。
    ``kind == "official"`` 的网关由启动播种按适配器声明生成（``type_id`` 记录它属于哪个内核）；
    ``kind == "custom"`` 的网关由用户在设置页创建，``type_id`` 为空。
    """

    __tablename__ = "gateways"

    id: str = Field(default_factory=new_id, primary_key=True)
    name: str = Field(sa_column=Column(String(120), nullable=False))
    #: 取值：official（内核官方链路）/ custom（用户自建）
    kind: str = Field(default="custom", sa_column=Column(String(16), nullable=False))
    #: official 网关绑定的内核 id；custom 网关为空
    type_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 取值：openai / anthropic / gemini —— 决定探测模型时的请求形状
    protocol: str = Field(default="openai", sa_column=Column(String(32), nullable=False))
    #: 取值：bearer / x-api-key / query / none
    auth_style: str = Field(default="bearer", sa_column=Column(String(32), nullable=False))
    base_url: str = Field(sa_column=Column(String(500), nullable=False))
    api_key_encrypted: str | None = Field(default=None, sa_column=Column(Text))
    #: 用户勾选的模型白名单：智能体只能从这里选模型
    selected_models: list[str] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, default=list)
    )
    #: 最近一次「获取模型」的完整结果（重新探测不会冲掉白名单）
    model_catalog: list[str] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, default=list)
    )
    extra_headers: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, default=dict)
    )
    last_probed_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    #: 软删除时间戳：仍被未删除的智能体引用时只打标记；历史对话照旧可解析到它。
    deleted_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    #: 所属用户 id；老库由 bootstrap 回填给首任管理员。官方网关（kind=official）也归属到
    #: 创建它的那次播种的用户，但所有用户都能选用官方链路（见 api/gateways 的过滤）。
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))


class CustomKernel(SQLModel, table=True):
    """用户在「内核管理」里添加的 OpenAI 兼容内核（直连 OpenAI 兼容网关）。

    这类内核没有可执行文件、也不由平台安装：它就是
    :class:`~app.agents.builtin.openai_harness.OpenAICompatibleHarness` 的一个命名实例，
    地址 / 密钥 / 模型白名单全部复用 :class:`Gateway`（**密钥仍然只存在网关表**）。
    行本身只保存「内核身份」与默认模型；``gateway_id`` 指向随内核一起创建的自定义网关。
    """

    __tablename__ = "custom_kernels"

    id: str = Field(
        default_factory=lambda: f"ck-{new_id()[:12]}", primary_key=True
    )
    name: str = Field(sa_column=Column(String(120), nullable=False))
    #: 展示用厂商名（默认「自定义」），与内置内核的 ``vendor`` 同一语义。
    vendor: str = Field(default="自定义", sa_column=Column(String(120), nullable=False))
    description: str = Field(default="", sa_column=Column(Text, nullable=False))
    #: 随内核创建的自定义网关（地址 / 密钥 / 模型白名单都在那边）。
    gateway_id: str = Field(
        sa_column=Column(String(64), ForeignKey("gateways.id", ondelete="RESTRICT"), index=True)
    )
    #: 默认模型；必须属于网关的 ``selected_models``（创建时校验）。
    default_model: str | None = Field(default=None, sa_column=Column(String(160)))
    #: 作用同 ``AgentDefinition.logo``；默认用 OpenAI 兼容模板的徽标。
    logo: str | None = Field(default=None, sa_column=Column(String(200)))
    enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    #: 软删除：历史智能体 / 对话仍能解析到它。
    deleted_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))


class AgentProfile(SQLModel, table=True):
    """一个配置好的智能体：人格 + 内核 + 网关 + 默认模型 + 适配器选项 + 凭据。"""

    __tablename__ = "agent_profiles"

    id: str = Field(default_factory=new_id, primary_key=True)
    name: str = Field(sa_column=Column(String(120), nullable=False))
    #: 老的 emoji 头像字段（**已下线**）：只为兼容历史数据保留，界面不再展示 / 可编辑。
    avatar: str = Field(default="", sa_column=Column(String(16), nullable=False))
    #: 内置头像包编号（``pack-001`` ~ ``pack-999``，实际清单见前端 `lib/avatarPack.ts`）：
    #: 随机生成 / 快选从这里选，前端渲染成 ``/avatars/pack-001.webp``。与 ``avatar_file``
    #: （自定义上传）并存，显示优先级：自定义上传 > 内置头像包 > 按 id 稳定兜底的头像包。
    avatar_preset: str | None = Field(default=None, sa_column=Column(String(32)))
    #: 自定义头像文件名（``<智能体id>-<内容摘要>.<png|jpg|webp>``，文件在 ``<数据目录>/avatars/``，
    #: 与用户头像同一个目录与校验管线）。有值时界面优先显示它，否则回退到内置头像包。
    avatar_file: str | None = Field(default=None, sa_column=Column(String(120)))
    #: 一句话简介（列表卡片用）
    tagline: str | None = Field(default=None, sa_column=Column(String(200)))
    #: 备注
    description: str | None = Field(default=None, sa_column=Column(Text))
    system_prompt: str = Field(default="", sa_column=Column(Text, nullable=False))
    #: 用户偏好：跨对话记住的用户习惯与喜好（手动维护）。运行时由 ``app.persona`` 拼进
    #: system prompt 的最前方（人格之前），该智能体的所有对话 / 协作工单 / IM 会话都带着它。
    #: 未来会有程序化写入方（后台提取器 / AI 自写，见方案 §5），UI 与 API 不要假设只能人工修改。
    user_preferences: str = Field(default="", sa_column=Column(Text, nullable=False))
    #: 核心记忆：跨对话记住的重要事实（手动维护；后续演进为 AI 自动总结）。与
    #: ``user_preferences`` 同一块注入，只是语义不同——「记事」与「记用户的习惯」。
    core_memory: str = Field(default="", sa_column=Column(Text, nullable=False))
    # ⚠️ 以下三列是已废弃的历史兼容列（Basic Memory 捆绑功能已移除，新逻辑不再读写）。
    # 旧库 create_all 建表时它们是 NOT NULL 且没有 SQL SERVER_DEFAULT：删掉映射会让
    # 老库新建智能体的 INSERT 报 NOT NULL constraint failed，因此只保留映射与默认值。
    #: 是否挂载平台记忆知识库（废弃：新逻辑不再读写，默认 False，仅兼容旧库 NOT NULL 约束）。
    memory_enabled: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))
    #: 知识库模式（废弃：新逻辑不再读写，默认 shared，仅兼容旧库 NOT NULL 约束）。
    memory_mode: str = Field(default="shared", sa_column=Column(String(16), nullable=False))
    #: 知识库提供方（废弃：新逻辑不再读写，默认 basic_memory，仅兼容旧库 NOT NULL 约束）。
    memory_provider: str = Field(
        default="basic_memory", sa_column=Column(String(24), nullable=False)
    )
    #: MCP 分配的并发检测版本：双向整表编辑（智能体页 / 服务页）用它做条件更新。
    #: 它不参与模型路由快照。
    mcp_revision: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    #: 适配器 id（claude-code / codex / antigravity-cli / deepseek-harness / openai-harness / custom-cli …）
    type_id: str = Field(sa_column=Column(String(64), nullable=False, index=True))
    #: 使用的自定义网关；为空（或指向官方链路）表示「官方默认」——平台不接管路由，
    #: 运行时回落到适配器读到的本机配置（见 ``runtime/gateway.py:bind_gateway``）
    gateway_id: str | None = Field(
        default=None,
        sa_column=Column(String(64), ForeignKey("gateways.id", ondelete="RESTRICT"), index=True),
    )
    model: str | None = Field(default=None, sa_column=Column(String(160)))
    #: 多账号内核的账号槽位 id（见 ``AgentDefinition.activate_account``）。
    #: 为空 = 跟随内核当前登录的账号；「官方默认」链路上运行时按它切换一次登录态。
    #: 自定义网关不依赖内核登录态，这一列只在官方链路下取值。
    account_id: str | None = Field(default=None, sa_column=Column(String(64)))
    #: 适配器声明的可配置项（键值对，形状由 ConfigField 决定）
    options: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, default=dict)
    )
    enabled: bool = Field(default=True)
    #: 默认智能体：新建对话不再先问「选谁」，直接用这颗星标着的那个（全局最多一个）。
    #: 老库由 `bootstrap.ensure_default_agent` 在启动时补一次；换星只走 `api/agents`。
    is_default: bool = Field(default=False)
    #: 分组名：智能体页按它折叠分组展示（空串 = 未分组，永远排在最后）。
    group_name: str = Field(default="", sa_column=Column(String(60), nullable=False))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    #: 软删除时间戳：删除智能体时只打标记（历史对话仍引用它）。打了标记的智能体从所有
    #: 可选列表里消失，但历史对话仍能显示当时的名字与头像、也仍可继续。
    deleted_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    #: 所属用户 id；老库由 bootstrap 回填给首任管理员。
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))


class Skill(SQLModel, table=True):
    """统一编目的技能。

    * 内核自带 / 宿主机上已有的技能：``owner_id`` 为空，全平台共享、只读；
    * 用户自己的技能库（导入、市场安装）**按 slug 只存一份**：
      ``<数据目录>/skill-libraries/<owner_id>/<slug>``，按 ``owner_id`` 隔离；编目为
      内核无关的唯一一行（``type_id=""``），可跨内核直接分配给智能体。

    ``id`` 是稳定标识：共享技能为 ``<type_id>:<slug>``，用户技能为
    ``lib:<owner_id 或 local>:<slug>``（同一 slug 在不同用户下互不冲突）。
    技能目录**确实消失**时重扫会解除 ``agent_skills`` 分配并删掉这一行；只有「目录还在、
    这一轮没扫到」才把 ``available`` 置为 False（保住分配），等下一轮恢复。技能根
    （父目录）本身也不在时按「这一轮无法判断」处理，同样只标失效、不动分配。
    """

    __tablename__ = "skills"

    id: str = Field(sa_column=Column(String(260), primary_key=True))
    type_id: str = Field(sa_column=Column(String(64), nullable=False, index=True))
    slug: str = Field(sa_column=Column(String(120), nullable=False))
    name: str = Field(sa_column=Column(String(160), nullable=False))
    description: str = Field(default="", sa_column=Column(Text, nullable=False))
    source_kind: str = Field(default="user", sa_column=Column(String(32), nullable=False))
    path: str = Field(default="", sa_column=Column(String(1000), nullable=False))
    fingerprint: str = Field(default="", sa_column=Column(String(64), nullable=False))
    version: str | None = Field(default=None, sa_column=Column(String(80)))
    author: str | None = Field(default=None, sa_column=Column(String(160)))
    when_to_use: str | None = Field(default=None, sa_column=Column(Text))
    allowed_tools: list[str] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, default=list)
    )
    files: list[dict[str, Any]] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, default=list)
    )
    total_bytes: int = Field(default=0)
    meta: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, default=dict)
    )
    available: bool = Field(default=True)
    note: str | None = Field(default=None, sa_column=Column(String(400)))
    #: 来源是「技能市场」时，市场技能页地址；其余来源为空
    source_url: str = Field(default="", sa_column=Column(String(500), nullable=False))
    #: 所属用户 id：用户技能库里的技能按它隔离；为空表示内核自带 / 宿主机共享技能。
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    discovered_at: datetime = Field(
        default_factory=utcnow, sa_column=Column(UTCDateTime)
    )
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))


class AgentSkill(SQLModel, table=True):
    """智能体 → 技能的分配关系。智能体实际可用的技能只能来自这张表。"""

    __tablename__ = "agent_skills"

    agent_profile_id: str = Field(
        sa_column=Column(
            String(64), ForeignKey("agent_profiles.id", ondelete="CASCADE"), primary_key=True
        )
    )
    skill_id: str = Field(
        sa_column=Column(
            String(260), ForeignKey("skills.id", ondelete="RESTRICT"), primary_key=True
        )
    )
    position: int = Field(default=0)


class McpServer(SQLModel, table=True):
    """统一编目的一个 MCP 服务器。

    两类来源：

    * ``type_id is None``（``source_kind == "manual"``）—— 用户在「MCP」页新建的**平台通用**
      服务器，可以分配给任意内核的智能体；
    * ``type_id`` 非空 —— 从某个内核自己的配置里只读扫描出来的（来源是那个内核），
      只能分配给同内核的智能体，且不可在平台上编辑 / 删除。

    ``env`` / ``headers`` 的值可能含密钥，只经 :mod:`app.security` 加密保存
    （明文键有且只有一层：接口永远只回键名与掩码）。
    """

    __tablename__ = "mcp_servers"

    id: str = Field(sa_column=Column(String(200), primary_key=True))
    name: str = Field(sa_column=Column(String(160), nullable=False))
    #: 稳定标识：写进内核配置的键名（扫描来的就是配置里的原始键名）
    slug: str = Field(sa_column=Column(String(120), nullable=False))
    description: str = Field(default="", sa_column=Column(Text, nullable=False))
    #: 来源内核 id；None 表示平台通用（可分配给任意内核）
    type_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 取值：manual（平台新建）/ user（内核配置扫描）
    source_kind: str = Field(default="manual", sa_column=Column(String(32), nullable=False))
    #: 取值：stdio / http / sse
    transport: str = Field(default="stdio", sa_column=Column(String(16), nullable=False))
    command: str | None = Field(default=None, sa_column=Column(String(500)))
    args: list[str] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, default=list)
    )
    url: str | None = Field(default=None, sa_column=Column(String(1000)))
    #: 「环境变量名 → 密文」。键明文、值加密；运行时解密后按内核形状写出
    env_encrypted: dict[str, str] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, default=dict)
    )
    #: 「请求头名 → 密文」，同 env
    headers_encrypted: dict[str, str] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, default=dict)
    )
    #: 认证模式：shared（共享材料）/ none（不配鉴权）/ identity（独立身份）。
    #: 旧行一律 shared（与升级前一致）。
    auth_mode: str = Field(default="shared", sa_column=Column(String(16), nullable=False))
    #: 该服务支持的认证形状（由服务端生成，请求方不得自定），例如
    #: ``{"kind": "http_bearer"}``；普通老服务是空对象。
    auth_schema: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, default=dict)
    )
    #: 绑定策略：reusable（可复用）/ exclusive（独占身份）。老行一律 reusable。
    binding_policy: str = Field(default="reusable", sa_column=Column(String(16), nullable=False))
    #: 端点版本：换址一次 +1；凭据据此判断自己是否已因换址失效。
    endpoint_revision: int = Field(default=1, sa_column=Column(Integer, nullable=False))
    enabled: bool = Field(default=True)
    #: 扫描来的服务器在配置里是否仍存在；平台新建的恒为 True
    available: bool = Field(default=True)
    #: 平台内置服务器的稳定标识（例如 image-gen / coda-admin）；普通服务器为空。
    #: 内置服务器的启动命令 / 脚本参数由 ``app.builtin_mcp`` 声明、启动时自动维护，
    #: 用户只需要填写参数（平台地址、令牌、网关地址、模型名……）。
    builtin_key: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    note: str | None = Field(default=None, sa_column=Column(String(400)))
    discovered_at: datetime = Field(
        default_factory=utcnow, sa_column=Column(UTCDateTime)
    )
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    #: 软删除时间戳：仅平台新建的服务器可删；历史对话与协作历史照旧可读
    deleted_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    #: 所属用户 id；扫描来的（source_kind=user）也归属到那次扫描的用户。老库回填给首任管理员。
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))


class AgentMcpServer(SQLModel, table=True):
    """智能体 → MCP 服务器的分配关系。智能体实际能挂的 MCP 只能来自这张表。

    多身份接入后，这一行**可以**指向一个身份（``identity_id``）：绑定指向身份，
    绝不直接指向「当前那枚 Token」。旧行 ``identity_id`` 为空 = 旧式共享分配，
    行为与升级前完全一致。
    """

    __tablename__ = "agent_mcp_servers"

    __table_args__ = (
        # 独占身份只能被**一个**智能体占用：SQLite 的部分唯一索引承担这个约束
        # （非独占服务的 identity_id 不受限制）。
        Index(
            "uq_agent_mcp_exclusive_identity",
            "identity_id",
            unique=True,
            sqlite_where=text("exclusive = 1 AND identity_id IS NOT NULL"),
        ),
    )

    agent_profile_id: str = Field(
        sa_column=Column(
            String(64), ForeignKey("agent_profiles.id", ondelete="CASCADE"), primary_key=True
        )
    )
    mcp_server_id: str = Field(
        sa_column=Column(
            String(200), ForeignKey("mcp_servers.id", ondelete="RESTRICT"), primary_key=True
        )
    )
    position: int = Field(default=0)
    #: 绑定的身份（为空 = 旧式共享分配）。
    identity_id: str | None = Field(
        default=None,
        sa_column=Column(
            String(64), ForeignKey("mcp_identities.id", ondelete="RESTRICT"), index=True
        ),
    )
    #: 独占标记：只由服务端按服务的 binding_policy 写入。
    exclusive: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))


class McpIdentity(SQLModel, table=True):
    """一个 MCP 服务下的**独立身份**。

    「服务 / 身份 / 凭据 / 绑定」四者分离：

    * **服务**：连接方式（地址、传输方式、共享材料）；
    * **身份**：这台服务上的**哪一个主体**（例如 Memora 里的研究助手）；
    * **凭据**：用哪一把钥匙证明自己（密文保存，同时只有一枚生效）；
    * **绑定**：哪个智能体用哪个身份（``agent_mcp_servers.identity_id``）。

    身份行**不保存秘密**：密钥在 :class:`McpIdentityCredential` 里密文保存。
    ``owner_id`` 可空（鉴权关闭期间的老库行是 SQL NULL）；查询必须显式写
    ``IS NULL``，不能把 ``None`` 解释成「不加过滤」。
    """

    __tablename__ = "mcp_identities"

    __table_args__ = (
        # 同一个服务实例上，同一个主体只能有一个身份。
        # owner_id 为空（鉴权关闭的本地库）归一到保留键 __local__，
        # **不与真实用户 id 混用**。
        Index(
            "uq_mcp_verified_subject",
            text("coalesce(owner_id, '__local__')"),
            "instance_key",
            "subject_key",
            unique=True,
            sqlite_where=text("deleted_at IS NULL AND subject_key IS NOT NULL"),
        ),
    )

    id: str = Field(default_factory=new_id, sa_column=Column(String(64), primary_key=True))
    #: 所属用户；鉴权关闭期间创建的老行留空（SQL NULL）。
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 归属的 MCP 服务（外键 RESTRICT：先处理身份才能删服务）。
    mcp_server_id: str = Field(
        sa_column=Column(
            String(200),
            ForeignKey("mcp_servers.id", ondelete="RESTRICT"),
            nullable=False,
            index=True,
        )
    )
    #: 展示名（1–120 字）。
    name: str = Field(sa_column=Column(String(120), nullable=False))
    #: 规范化后的服务实例标识（规范化 origin / URL）。
    instance_key: str = Field(sa_column=Column(String(200), nullable=False, index=True))
    #: 外部主体标识（核验通过后才有；普通手建服务为空）。
    subject_key: str | None = Field(default=None, sa_column=Column(String(120), index=True))
    enabled: bool = Field(default=True, sa_column=Column(Boolean, nullable=False))
    #: 并发检测版本：每次有效变更 +1（更新 / 删除请求须带旧版本）。
    version: int = Field(default=1, sa_column=Column(Integer, nullable=False))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    #: 软删除时间戳：删除身份后历史对话与协作历史照旧可读。
    deleted_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))


class McpIdentityCredential(SQLModel, table=True):
    """身份的一枚凭据（密钥密文）。

    * ``status``：active（当前生效）/ standby（待用）/ retired（已退役）；
    * 同一个身份**同时只能有一枚 active**（数据库条件唯一索引保证）；
    * 只有 retired 才清空密文；未核验的普通身份 ``verified_at`` 为空；
    * 这里**不重复存 owner**：查询必须经过父身份（``mcp_identities.owner_id``）。
    """

    __tablename__ = "mcp_identity_credentials"

    __table_args__ = (
        # 一个身份同时只有一枚 active 凭据。
        Index(
            "uq_mcp_active_credential",
            "identity_id",
            unique=True,
            sqlite_where=text("status = 'active'"),
        ),
    )

    id: str = Field(default_factory=new_id, sa_column=Column(String(64), primary_key=True))
    identity_id: str = Field(
        sa_column=Column(
            String(64),
            ForeignKey("mcp_identities.id", ondelete="RESTRICT"),
            nullable=False,
            index=True,
        )
    )
    #: 用户给这枚钥匙起的标签（1–80 字），界面靠它区分「第一把 / 第二把」。
    label: str = Field(sa_column=Column(String(80), nullable=False))
    #: 密钥密文（只经 :mod:`app.security` 加密；retired 时清空）。
    secret_encrypted: str | None = Field(default=None, sa_column=Column(Text))
    #: active / standby / retired
    status: str = Field(default="active", sa_column=Column(String(16), nullable=False))
    #: 过期时间（可空）。
    expires_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    #: 接受这枚钥匙时的**服务版本**（换址后版本递增，旧钥匙据此失效）。
    verified_revision: int = Field(default=1, sa_column=Column(Integer, nullable=False))
    #: 核验通过的时间；未核验的普通身份为空。
    verified_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    #: 退役时间（仅 retired 有值）。
    retired_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))


class Credential(SQLModel, table=True):
    """一条凭据：智能体干活要用的第三方密钥（GitHub token、数据库口令…）。

    与 :class:`Gateway` 的密钥不是一回事：网关密钥属于「模型提供方」，凭据属于
    「工具 / 服务」，是**全局一份**、可被多个智能体引用（``agent_credentials``）。
    值只经 :mod:`app.security` 加密保存，运行时解密后按环境变量注入（见 ``app.credentials``），
    接口永远只回掩码。
    """

    __tablename__ = "credentials"

    id: str = Field(default_factory=new_id, primary_key=True)
    #: 同时就是要注入的环境变量名（``^[A-Za-z_][A-Za-z0-9_]{0,63}$``）
    name: str = Field(sa_column=Column(String(64), nullable=False, index=True))
    #: 用途说明（给人和模型看的「名字清单」用）
    description: str | None = Field(default=None, sa_column=Column(String(200)))
    value_encrypted: str | None = Field(default=None, sa_column=Column(Text))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    #: 软删除：仍被未删除的智能体引用时只打标记（历史运行照旧可解析）
    deleted_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    #: 所属用户 id；老库由 bootstrap 回填给首任管理员。
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))


class AgentCredential(SQLModel, table=True):
    """智能体 → 凭据的引用关系。智能体运行时能拿到的凭据只能来自这张表。"""

    __tablename__ = "agent_credentials"

    agent_profile_id: str = Field(
        sa_column=Column(
            String(64), ForeignKey("agent_profiles.id", ondelete="CASCADE"), primary_key=True
        )
    )
    credential_id: str = Field(
        sa_column=Column(
            String(64), ForeignKey("credentials.id", ondelete="RESTRICT"), primary_key=True
        )
    )
    position: int = Field(default=0)


class Conversation(SQLModel, table=True):
    __tablename__ = "conversations"

    id: str = Field(default_factory=new_id, primary_key=True)
    title: str = Field(default="新对话", sa_column=Column(String(200), nullable=False))
    #: 未改过路由时读智能体原值，首次修改前冻结。空值必须写 SQL NULL。
    route_snapshot: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    #: 归属智能体的稳定引用
    agent_profile_id: str = Field(
        sa_column=Column(
            String(64), ForeignKey("agent_profiles.id", ondelete="RESTRICT"), nullable=False, index=True
        )
    )
    session_id: str | None = Field(default=None, sa_column=Column(String(160)))
    workspace_dir: str | None = Field(default=None, sa_column=Column(String(500)))
    #: 这条对话单独指定的模型；为空表示跟随智能体的默认模型（换模型不影响会话记忆）
    model: str | None = Field(default=None, sa_column=Column(String(160)))
    archived: bool = Field(default=False)
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    #: 用户最后一次看这条对话的时间；列表据此判断「AI 回复完了但还没读」。
    #: 为空表示升级前的旧对话 —— 一律当已读，避免升级后所有历史对话都亮未读。
    last_read_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    #: 上下文自动压缩：更早消息折叠成的摘要（原文仍完整保留在 messages 表里）。
    context_summary: str | None = Field(default=None, sa_column=Column(Text))
    #: 已折叠进摘要的消息条数（按 user / assistant 有正文的消息计数）。
    #: 0 = 还没有压缩过；历史消息一条都不删，靠这个偏移量跳过它们。
    context_compacted_count: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, default=0)
    )
    #: 最近一次压缩的时间（界面展示用）。
    context_compacted_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    #: 内核侧原生压缩（如 Claude Code auto-compact）最近一次发生的时间。
    #: 与 :attr:`context_compacted_at` 分开记：平台压缩会重开会话（快照随 session_id
    #: 失效），内核压缩不动会话，必须靠这个时间戳让压缩前的 context_tokens 快照失效。
    context_kernel_compacted_at: datetime | None = Field(
        default=None, sa_column=Column(UTCDateTime)
    )
    #: 内核上报的**真实上下文窗口**（tokens）：Claude Code 的
    #: ``autocompact_state.effective_window``、Codex 的 ``tokenUsage.modelContextWindow``。
    #: 平台上限设为「自动」时跟随它（见 ``runtime.context.ContextSettings.for_window``）；
    #: 为空 = 该内核没报过，回退到用户配置 / 默认值。
    context_kernel_window_tokens: int | None = Field(
        default=None, sa_column=Column(Integer)
    )
    #: 这条对话**单独的上下文配置**（JSON，与用户级配置同形状）：上限 / 阈值 / 模式。
    #: 为空 = 跟随用户级配置（`context_settings:<owner_id>`）；在某条对话里手动设过
    #: 上限只影响这条对话，其它对话照旧跟随全局（见 ``runtime.context``）。
    context_settings_json: str | None = Field(default=None, sa_column=Column(Text))
    #: 所属用户 id；老库由 bootstrap 回填给首任管理员。
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 这条对话绑定的**执行端**（设备 id，见 ``app/devices/``）。
    #: 为空 = 本机（升级前的对话一律按本机处理，行为与升级前完全一致）。
    device_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 远端设备上那条对话的 id：远程执行时用它续接远端的历史与内核会话。
    #: 本机对话不用这一列（内核会话 id 记在 ``session_id``）。
    device_session_id: str | None = Field(default=None, sa_column=Column(String(64)))
    #: 这条对话在**远端**用哪个智能体（远端智能体的 id，属于对面的库，本地没有这行）。
    #: 为空 = 老行为：按内核类型让对端自己挑一个。
    device_agent_profile_id: str | None = Field(default=None, sa_column=Column(String(64)))
    #: 同会话粘性绑定的内核账号成员 id（池模式）；为空 = 新会话从队首选号。
    #: 同时用于检测跨账号切换，自动失效旧账号的服务端 session_id。
    credential_member_id: str | None = Field(
        default=None, sa_column=Column(String(64), index=True)
    )


class Message(SQLModel, table=True):
    __tablename__ = "messages"

    __table_args__ = (
        # 复合覆盖索引：对话列表要「每条对话的最后一条消息」（按 conversation_id 分组
        # 求 max(created_at)），单列索引只能靠回表把整行读出来 —— 而 Message.parts
        # 存着思考过程与工具调用轨迹，单条能到几 MB。有了这个复合索引，那两步都能
        # 走索引，不碰正文。
        Index("ix_messages_conv_created", "conversation_id", "created_at"),
        # 运行结束后按 run_id 反查助手消息（外部 MCP 观测投影的落库态入口）。
        Index("ix_messages_run_id", "run_id"),
        # 用量页旧消息段与技能回填按 (role, created_at) 范围扫描，避免全表扫 user 消息。
        Index("ix_messages_role_created", "role", "created_at"),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    conversation_id: str = Field(sa_column=Column(String(64), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True))
    role: str = Field(sa_column=Column(String(16), nullable=False))  # 取值：user / assistant / system
    content: str = Field(default="", sa_column=Column(Text, nullable=False))
    parts: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, default=list))
    usage: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False, default=dict))
    #: 这条 usage 快照的协议（如 ``anthropic_messages`` / ``deepseek_camel``）。
    #: 前端据此按同一口径归一化；老行留空 = 按字段兜底。
    usage_protocol: str | None = Field(default=None, sa_column=Column(String(32)))
    status: str = Field(default="complete", sa_column=Column(String(16), nullable=False))
    error: str | None = Field(default=None, sa_column=Column(Text))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime, index=True))
    #: 这条回复实际由哪个智能体产出。为空 = 对话归属的智能体（主场）；
    #: 非空 = 用户在对话里 @ 召唤的智能体（只回答这一轮，不改变对话归属）。
    agent_profile_id: str | None = Field(default=None, sa_column=Column(String(64)))
    #: 产生这条助手回复的运行 id（由 runtime/service.py 在准备阶段写入，供结束后反查明细）。
    #: 用户消息与升级前的历史助手消息为空。
    run_id: str | None = Field(default=None, sa_column=Column(String(64)))
    #: 本轮**最后一次模型请求**的输入 token 数（上下文窗口真实占用）。
    #: 由适配器通过 ``context.usage`` 事件上报；为空 = 没有快照，按内容估算。
    context_tokens: int | None = Field(default=None, sa_column=Column(Integer))
    #: 上面那个快照的**采集时刻**（UTC）。``created_at`` 是消息开始的时间，而快照产生于
    #: 本轮中间某次 API 调用——内核原生压缩后上报的 ``post_tokens`` 就发生在 ``created_at``
    #: 之后。失效判定必须比这个时间，否则压缩后的新快照会被自己的失效线误杀。
    #: 为空 = 升级前的旧行，判定时回退到 ``created_at``。
    context_snapshot_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))


class UsageRecord(SQLModel, table=True):
    """平台「一手账本」：**每一次模型请求**一行 token 计数。

    与 :class:`Message` 的分工（见 ``docs/功能文档/usage-gateway.md`` 的「数据模型」章节）：
    ``Message.usage`` 是**展示快照**，会随对话 / 消息删除而消失；本表是**权威账本**，
    用于用量页、审计、成本与外部 API 计量。删除对话时按 ``conversation_id`` 级联删除，
    但历史对账、成本与跨对话汇总仍以本表为准。

    **去重键**是 ``(run_id, source, request_id)``：同一请求的重复上报（重试 / 断线重连、
    流式响应多次 usage 快照）只入账一次，靠数据库唯一约束 + ``INSERT OR IGNORE`` 兜底。

    ``source`` 标明这笔数的**权威来源**：

    * ``gateway`` —— 记录网关在代理响应终态读到的上游 ``usage``（一手，最可信）；
    * ``native``  —— 适配器解析内核原生事件上报（二手兜底）；
    * ``harness`` —— 平台自己的进程内 HTTP 客户端（本身就是一手）；
    * ``legacy``  —— 历史数据回填（可选脚本，默认不跑）。

    **互斥不双记**：一次 run 只能有一个权威源（见 ``runtime.usage_ledger``）。
    """

    __tablename__ = "usage_records"
    __table_args__ = (
        # 去重键：同一 run 内、同一来源、同一请求 id 只允许一行。
        UniqueConstraint("run_id", "source", "request_id", name="uq_usage_records_run_source_request"),
        # 双轨去重：同一笔上游请求如果既被 Agent 自报、又过网关，按上游响应 ID 只留一行。
        # SQLite / PostgreSQL 的唯一索引允许多个 NULL，老行不受影响。
        Index(
            "uq_usage_records_upstream_request_id",
            "upstream_request_id",
            unique=True,
        ),
        Index("ix_usage_records_owner_created", "owner_id", "created_at"),
        Index("ix_usage_records_conversation_created", "conversation_id", "created_at"),
        Index("ix_usage_records_profile_created", "agent_profile_id", "created_at"),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    conversation_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    run_id: str = Field(sa_column=Column(String(64), nullable=False))
    #: 上游响应 id（Anthropic ``message.id`` / OpenAI ``response.id``）；没有就取生成的序号 id。
    request_id: str = Field(sa_column=Column(String(120), nullable=False))
    #: 上游返回的响应 ID（可选唯一键）：用于跨来源幂等去重。没有则为空。
    upstream_request_id: str | None = Field(
        default=None, sa_column=Column(String(120))
    )
    #: gateway / native / harness / legacy，见类 docstring。
    source: str = Field(sa_column=Column(String(16), nullable=False))
    #: 双轨采集标记：``agent_report``（Agent 自报） / ``gateway_proxy``（网关旁路抓取）。
    telemetry_source: str | None = Field(
        default=None, sa_column=Column(String(24))
    )
    #: internal（平台托管 / 原生） / external（外部 API Key）。
    origin: str = Field(default="internal", sa_column=Column(String(16), nullable=False))
    #: 外部流量用的 API Key id（internal 为空）；配额与审计按它归属。
    api_key_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 内核类型 id（如 ``claude-code``）；外部流量可为空串。
    agent_type_id: str = Field(default="", sa_column=Column(String(64), nullable=False, default=""))
    agent_profile_id: str | None = Field(default=None, sa_column=Column(String(64)))
    model: str = Field(default="", sa_column=Column(String(160), nullable=False, default=""))
    provider: str = Field(default="", sa_column=Column(String(64), nullable=False, default=""))
    #: 上游地址（脱敏后可存；不落密钥）。
    base_url: str = Field(default="", sa_column=Column(String(500), nullable=False, default=""))
    #: 归一化时使用的协议（如 ``anthropic_messages`` / ``openai_responses``）。
    usage_protocol: str | None = Field(default=None, sa_column=Column(String(32)))
    #: 归一化规则版本：老行 / 历史行为为 NULL 或 ``v0``，本模块首次落地为 ``v1``。
    normalizer_version: str | None = Field(default=None, sa_column=Column(String(16)))
    #: 上游响应形状：``chat`` / ``responses`` / ``anthropic_messages`` / ``gemini``。
    response_shape: str | None = Field(default=None, sa_column=Column(String(24)))
    #: 普通输入（不含缓存）。
    input_tokens: int | None = Field(default=None, sa_column=Column(Integer))
    output_tokens: int | None = Field(default=None, sa_column=Column(Integer))
    cache_read_tokens: int | None = Field(default=None, sa_column=Column(Integer))
    cache_creation_tokens: int | None = Field(default=None, sa_column=Column(Integer))
    reasoning_tokens: int | None = Field(default=None, sa_column=Column(Integer))
    #: 该请求的窗口占用（按协议归一化：输入侧含缓存）。
    context_tokens: int | None = Field(default=None, sa_column=Column(Integer))
    #: 原始 usage payload（截断后）；只做对账留痕，不参与计算。
    raw_usage: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    api_calls: int = Field(default=1, sa_column=Column(Integer, nullable=False, default=1))
    api_duration_ms: int | None = Field(default=None, sa_column=Column(Integer))
    cost_usd: float | None = Field(default=None, sa_column=Column(Float))
    cost_source: str = Field(default="unknown", sa_column=Column(String(16), nullable=False, default="unknown"))
    #: 成本计算依据：手工单价的 id / 目录价的模型与快照哈希 / 费率。为空 = 没有可用的价。
    cost_pricing: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    is_estimated: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, default=False))
    request_started_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    #: 请求完成（统计分桶用它，而不是请求开始）。
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime, index=True))
    #: 本次请求使用的内核账号成员 id（池模式）；为空 = 未归属到池成员。
    credential_member_id: str | None = Field(
        default=None, sa_column=Column(String(64), index=True)
    )


class SkillUsageRecord(SQLModel, table=True):
    """技能调用轻量索引表：与 ``Message.parts`` 物理隔离，供用量页直接聚合。

    每条助手消息里调用的每个技能记一行（同条消息多次调用同一技能合并进 ``calls``）。
    外键挂在 ``messages.id`` / ``conversations.id`` 上并开启 ``ON DELETE CASCADE``：
    删对话、重生成替换旧回复时自动级联清理，口径与直接扫 ``Message.parts`` 完全一致。
    """

    __tablename__ = "skill_usage_records"
    __table_args__ = (
        UniqueConstraint(
            "message_id", "type_id", "skill_slug", name="uq_skill_usage_msg_type_slug"
        ),
        Index("ix_skill_usage_owner_created", "owner_id", "created_at"),
        Index("ix_skill_usage_profile_created", "agent_profile_id", "created_at"),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    message_id: str = Field(
        sa_column=Column(
            String(64),
            ForeignKey("messages.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    conversation_id: str = Field(
        sa_column=Column(
            String(64),
            ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    agent_profile_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    type_id: str = Field(sa_column=Column(String(64), nullable=False))
    skill_slug: str = Field(sa_column=Column(String(120), nullable=False))
    calls: int = Field(default=1, sa_column=Column(Integer, nullable=False, default=1))
    created_at: datetime = Field(
        default_factory=utcnow, sa_column=Column(UTCDateTime, nullable=False, index=True)
    )


class UsagePricing(SQLModel, table=True):
    """模型单价（手工价）。只对**写入之后**的新账本行生效，不重算历史。

    ``model_pattern`` 匹配规则：精确等于，或以它开头的模型名都命中（越长越优先）。
    价格单位是「美元 / 每百万 token」。没有单价时账本行保持 ``cost_usd=None``、
    ``cost_source=unknown``，界面显示「未记录」，**不假装是 0**。
    """

    __tablename__ = "usage_pricing"

    id: str = Field(default_factory=new_id, primary_key=True)
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    model_pattern: str = Field(sa_column=Column(String(160), nullable=False))
    input_per_million: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))
    output_per_million: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))
    cache_read_per_million: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))
    cache_creation_per_million: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))
    enabled: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, default=True))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))


class TaskCard(SQLModel, table=True):
    """一条对话的「任务进度卡片」（一个对话最多一张）。

    卡片是**对话级对象**，不是消息的一部分：消息是不可变的历史原文，进度会反复变化，
    写回旧消息既语义错误、也会和消息落库路径抢同一行。任务项存 JSON 列，
    ``conversation_id`` 唯一约束从根上杜绝同一对话出现多张卡。

    卡片没有任何**面向浏览器**的写入口：写入方只有运行收尾时对模型输出的围栏解析
    （见 ``runtime/task_cards.py``）与内部 MCP 接口（运行级令牌，见
    ``runtime/task_card_mcp.py``）。界面只读，勾选状态只能由服务端按模型声明变更。
    """

    __tablename__ = "task_cards"

    id: str = Field(default_factory=new_id, primary_key=True)
    #: 所属对话：唯一 + 级联删除（删对话时卡片随之消失，不留孤儿）
    conversation_id: str = Field(
        sa_column=Column(
            String(64),
            ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
            index=True,
        )
    )
    #: 建卡那一轮的助手消息 id：决定卡片在对话流中的位置（重规划时更新到最新一轮）
    anchor_message_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 卡片标题；为空时界面显示「任务进度」
    title: str = Field(default="", sa_column=Column(String(200), nullable=False, default=""))
    #: 任务项数组：``{id, text, done, done_at, updated_at}``
    items: list[dict[str, Any]] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, default=list)
    )
    #: 乐观锁版本号：每次成功写入 +1，前端据此判断要不要重渲染
    version: int = Field(default=1, sa_column=Column(Integer, nullable=False, default=1))
    #: 最近一次写入它的运行 id：同一运行重复应用时幂等跳过
    last_run_id: str | None = Field(default=None, sa_column=Column(String(64)))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))


class TraceEvent(SQLModel, table=True):
    """一轮对话的调试轨迹（旁路采集，不参与消息表与业务逻辑）。

    ``conversation_id`` 指向平台对话（``Conversation.id``），**不是**内核侧的
    ``Conversation.session_id``；内核会话 id 记录在 ``context_snapshot.payload`` 的
    ``kernel_session_id`` 里。轨迹写入来自独立会话，任何采集失败都不得影响正常回复。
    """

    __tablename__ = "trace_events"
    __table_args__ = (
        # 时间线读取按 (conversation_id, created_at)；单轮查看按 (conversation_id, run_id)。
        Index("ix_trace_events_conv_created", "conversation_id", "created_at"),
        Index("ix_trace_events_conv_run", "conversation_id", "run_id"),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    conversation_id: str = Field(
        sa_column=Column(
            String(64), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True
        )
    )
    owner_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    run_id: str | None = Field(default=None, sa_column=Column(String(64), index=True))
    #: 该对话第几轮用户消息（0 起），不写进 Message 表
    turn_index: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    #: 同一会话内严格递增（跨轮也不回退），时间线排序与 after_seq 分页的稳定键
    seq: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    type: str = Field(sa_column=Column(String(24), nullable=False, index=True))
    payload: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, default=dict)
    )
    duration_ms: int | None = Field(default=None, sa_column=Column(Integer))
    error: str | None = Field(default=None, sa_column=Column(Text))
    truncated: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, default=False))
    #: payload 序列化后的 UTF-8 字节数（截断前），用于单会话体积裁剪
    bytes: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime, index=True))


class KernelNetworkSetting(SQLModel, table=True):
    """内核级网络设置：跟随全局 / 使用代理 / 直连。

    与全局代理（``PlatformSetting.proxy_url``）分开：有些内核需要走代理下载 /
    访问上游，有些模型网关只允许内网直连。设置对**该内核的安装 / 更新 / 查询版本**
    与**运行时子进程 / API 客户端**同时生效（见 ``runtime/kernel_network.py``）。
    """

    __tablename__ = "kernel_network_settings"

    type_id: str = Field(sa_column=Column(String(64), primary_key=True))
    #: inherit（跟随全局）/ proxy（使用代理）/ direct（直连，不用代理）
    mode: str = Field(default="inherit", sa_column=Column(String(16), nullable=False))
    #: 仅 proxy 模式使用；空 = 回落到全局代理地址
    proxy_url: str | None = Field(default=None, sa_column=Column(String(500)))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))


class KernelCredentialPool(SQLModel, table=True):
    """内核级账号轮询策略（按 type_id 唯一，一台机器每个内核一份）。"""

    __tablename__ = "kernel_credential_pools"

    type_id: str = Field(sa_column=Column(String(64), primary_key=True))
    enabled: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, default=False))
    #: 选号策略：sequential_sticky（队首顺序填充 + 同会话粘性环形顺延）；预留扩展
    strategy: str = Field(
        default="sequential_sticky",
        sa_column=Column(String(32), nullable=False, default="sequential_sticky"),
    )
    #: 同会话是否粘性保持当前账号（不因前序账号解冻而回跳，最大化缓存）
    sticky: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, default=True))
    #: 单账号最大并发会话数（>= 1）；超出自动溢出至下一可用账号
    max_concurrent_per_member: int = Field(
        default=3, sa_column=Column(Integer, nullable=False, default=3)
    )
    #: 额度用尽后的冻结时长（秒，默认 24 小时 = 86400）
    freeze_seconds: int = Field(
        default=86400, sa_column=Column(Integer, nullable=False, default=86400)
    )
    #: 首响应前遇额度不足是否自动切换下一账号重试
    auto_retry_on_quota: bool = Field(
        default=True, sa_column=Column(Boolean, nullable=False, default=True)
    )
    #: 单轮最多自动切换次数（受可用成员数封顶）
    max_retries: int = Field(default=2, sa_column=Column(Integer, nullable=False, default=2))
    updated_by: str | None = Field(default=None, sa_column=Column(String(64)))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))


class KernelCredentialMember(SQLModel, table=True):
    """内核账号池成员的排序与冻结元数据（绝不存凭据明文或 blob）。"""

    __tablename__ = "kernel_credential_members"
    __table_args__ = (
        UniqueConstraint("type_id", "slot_ref", name="uq_kernel_credential_member_slot"),
        Index("ix_kernel_credential_members_order", "type_id", "sort_order"),
        Index("ix_kernel_credential_members_health", "type_id", "enabled", "state", "frozen_until"),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    type_id: str = Field(sa_column=Column(String(64), nullable=False, index=True))
    #: 对应适配器槽位 id（RuntimeAccount.id）
    slot_ref: str = Field(sa_column=Column(String(64), nullable=False))
    label: str = Field(default="", sa_column=Column(String(120), nullable=False, default=""))
    #: 管理员拖拽排序结果（0, 1, 2, ...；越小越靠前）
    sort_order: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    weight: int = Field(default=1, sa_column=Column(Integer, nullable=False, default=1))
    enabled: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, default=True))
    #: ready | frozen | disabled（frozen 配合 frozen_until 惰性判定到期）
    state: str = Field(default="ready", sa_column=Column(String(16), nullable=False, default="ready"))
    frozen_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    frozen_until: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    freeze_reason: str | None = Field(default=None, sa_column=Column(Text))
    last_used_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    success_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    failure_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    last_error: str | None = Field(default=None, sa_column=Column(Text))
    #: 认证凭据版本号：每次成功重新授权递增，用于阻止旧任务的迟到认证错误停用新凭据。
    auth_revision: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))


class KernelCredentialLease(SQLModel, table=True):
    """单次运行对账号成员的并发租约（支持单账号 max_concurrent_per_member >= 1）。"""

    __tablename__ = "kernel_credential_leases"
    __table_args__ = (
        Index("ix_kernel_credential_leases_member_exp", "member_id", "expires_at"),
        Index("ix_kernel_credential_leases_type_exp", "type_id", "expires_at"),
    )

    run_id: str = Field(sa_column=Column(String(96), primary_key=True))
    type_id: str = Field(sa_column=Column(String(64), nullable=False, index=True))
    member_id: str = Field(sa_column=Column(String(64), nullable=False, index=True))
    conversation_id: str | None = Field(default=None, sa_column=Column(String(64)))
    leased_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    expires_at: datetime = Field(sa_column=Column(UTCDateTime, nullable=False))


class RuntimeStatus(SQLModel, table=True):
    """某个运行时（CLI 内核）在本机的一次可用性检测结果。

    这是框架层的**缓存**，不是领域实体：内核装没装、是什么版本，只有跑一次
    ``内核 --version`` 才知道，而 Node 系 CLI 的冷启动接近 2 秒 —— 这种同步子进程
    放在请求路径上会冻住整个事件循环（详见 ``runtime/availability.py``）。
    因此由框架定时检测后写在这里，接口只读这张表。``type_id`` 就是适配器的 id。
    """

    __tablename__ = "runtime_status"

    type_id: str = Field(sa_column=Column(String(64), primary_key=True))
    installed: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, default=False))
    version: str | None = Field(default=None, sa_column=Column(String(160)))
    #: 已安装时是可执行文件路径，未安装时是原因（与 ``Availability.detail`` 同义）。
    detail: str | None = Field(default=None, sa_column=Column(Text))
    #: 本次检测的时间（UTC）。超过 ``runtime.availability.CHECK_INTERVAL`` 即视为过期。
    checked_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    #: 「检查更新」的远端版本缓存：``npm view`` 这类查询很慢，结果由框架定时补测后
    #: 写在这里，接口只读缓存。``None`` = 还没查过或上次查询失败。
    latest_version: str | None = Field(default=None, sa_column=Column(String(160)))
    #: 最近一次远端版本查询的时间（UTC）。超过有效期由后台补测，请求路径绝不等它。
    latest_checked_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))


class PlatformSetting(SQLModel, table=True):
    """平台级设置的键值存储（代理地址等）。

    与网关 / 凭据不同：这里存的是平台自身的行为参数，不绑定某个智能体。
    代理地址要注入子进程环境变量，必须以明文取出，因此不加密——
    代理地址不是 API 密钥，泄露风险低。
    """

    __tablename__ = "platform_settings"

    key: str = Field(sa_column=Column(String(64), primary_key=True))
    value: str | None = Field(default=None, sa_column=Column(Text))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))


class User(SQLModel, table=True):
    """一个注册用户。

    多用户系统的核心实体：智能体、对话、网关、凭据、MCP 服务器、协作组都按 ``owner_id``
    归属到某个用户。口令只存哈希（见 :mod:`app.auth`），永不存明文。

    首任管理员由 ``bootstrap.seed_initial_admin`` 在启动时按环境变量
    ``CODA_ADMIN_USERNAME`` / ``CODA_ADMIN_PASSWORD`` 创建；老库（原本单用户、
    所有数据无归属）升级时，存量数据会被回填给这个首任管理员。
    """

    __tablename__ = "users"

    id: str = Field(default_factory=new_id, primary_key=True)
    #: 登录名，唯一（大小写敏感，注册时校验唯一性）
    username: str = Field(sa_column=Column(String(60), nullable=False, unique=True, index=True))
    #: 显示名（给界面用）；为空时回退到 username
    display_name: str | None = Field(default=None, sa_column=Column(String(120)))
    #: 邮箱（可选，预留：将来发通知 / 找回口令用）
    email: str | None = Field(default=None, sa_column=Column(String(200)))
    #: 口令哈希（``pbkdf2$<迭代>$<盐>$<哈希>``，见 :mod:`app.auth`）；永不存明文
    password_hash: str = Field(sa_column=Column(String(200), nullable=False))
    #: 会话令牌版本：改口令 / 重置口令时 +1，旧 JWT 立即失效（无状态会话的吊销机制）
    token_version: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    #: 角色：admin（可管理用户、可看全部用户的网关）/ member（只能看自己的）
    role: str = Field(default="member", sa_column=Column(String(16), nullable=False))
    #: 是否启用；禁用的用户无法登录、其历史数据照旧可读
    is_active: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, default=True))
    #: 头像文件名（``<用户id>-<内容摘要>.<png|jpg|webp>``，文件在 ``<数据目录>/avatars/``）。
    #: 为空表示没上传过，界面回退到「显示名首字母」的渐变圆。
    avatar_file: str | None = Field(default=None, sa_column=Column(String(120)))
    #: 个人访问令牌（PAT）的哈希：给 MCP 服务器等程序化调用用的长效凭据。
    #: 只存 sha256 哈希（明文仅在签发时返回一次，平台不再能看到）；为空表示还没生成过。
    pat_hash: str | None = Field(default=None, sa_column=Column(String(64)))
    #: PAT 的签发时间（给界面展示「生成于 …」用）；为空表示还没生成过。
    pat_issued_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
    #: 系统管理 MCP 专用的 PAT 哈希：平台自动生成并写进该用户的内置 MCP 配置，
    #: 与用户手动生成的 ``pat_hash`` 互不影响。只存哈希，明文只在配置里加密保存。
    builtin_mcp_pat_hash: str | None = Field(default=None, sa_column=Column(String(64)))
    #: 系统管理 MCP 专用 PAT 的签发时间。
    builtin_mcp_pat_issued_at: datetime | None = Field(
        default=None, sa_column=Column(UTCDateTime)
    )
    #: 轨迹调试开关（用户级，默认关闭）。只有它为 True 时运行层才采集轨迹；
    #: 判定点唯一在 ``runtime.service.prepare_run`` / ``regenerate_last``。
    trace_debug: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, default=False))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))


class BackupRun(SQLModel, table=True):
    """一次备份 / 恢复动作的历史记录。

    备份配置（WebDAV 地址、口令、定时策略）存在 ``platform_settings`` 键值表里
    （键 ``webdav_backup``，口令经 :mod:`app.security` 加密落库）；这张表只记
    「每次跑得怎么样」：状态、体积、远端文件名与失败原因，供设置页展示历史。
    """

    __tablename__ = "backup_runs"

    id: str = Field(default_factory=new_id, primary_key=True)
    #: 备份类型：``config``（数据库快照）/ ``full``（数据库快照 + 数据目录文件）
    kind: str = Field(sa_column=Column(String(16), nullable=False))
    #: 状态：``running`` / ``success`` / ``failed`` / ``staged``（已下载到本地待重启恢复）
    status: str = Field(sa_column=Column(String(16), nullable=False))
    #: 远端文件名（WebDAV 上相对路径前缀的文件名）；为空表示还没上传成功
    remote_name: str | None = Field(default=None, sa_column=Column(String(300)))
    #: 压缩后的备份体积（字节）
    size: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    #: 失败 / 中断原因（面向管理员，中文）
    error: str | None = Field(default=None, sa_column=Column(Text))
    #: 触发方式：``manual``（管理员手动）/ ``scheduled``（定时）
    trigger: str = Field(default="manual", sa_column=Column(String(16), nullable=False))
    started_at: datetime = Field(default_factory=utcnow, sa_column=Column(UTCDateTime))
    finished_at: datetime | None = Field(default=None, sa_column=Column(UTCDateTime))
