"""HTTP 接口的请求体与响应体模型。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)


# --- 网关 -------------------------------------------------------------------


class GatewayCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    base_url: str = Field(min_length=1, max_length=500)
    #: openai / anthropic / gemini
    protocol: str = "openai"
    #: bearer / x-api-key / query / none
    auth_style: str = "bearer"
    api_key: str | None = None
    extra_headers: dict[str, Any] = Field(default_factory=dict)
    #: 模型白名单，必须至少有一个（这就是「必须成功才能保存」的服务端不变量）
    selected_models: list[str] = Field(min_length=1)
    enabled: bool = True


class GatewayUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    base_url: str | None = Field(default=None, min_length=1, max_length=500)
    protocol: str | None = None
    auth_style: str | None = None
    #: 省略表示保留已存密钥，传 "" 表示清除
    api_key: str | None = None
    extra_headers: dict[str, Any] | None = None
    selected_models: list[str] | None = Field(default=None, min_length=1)
    enabled: bool | None = None


class GatewayRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    kind: str
    type_id: str | None = None
    protocol: str
    auth_style: str
    base_url: str
    selected_models: list[str] = Field(default_factory=list)
    model_catalog: list[str] = Field(default_factory=list)
    extra_headers: dict[str, Any] = Field(default_factory=dict)
    enabled: bool
    created_at: datetime
    updated_at: datetime
    last_probed_at: datetime | None = None
    #: 派生字段
    type_name: str | None = None
    api_key_set: bool = False
    api_key_preview: str | None = None
    #: 有多少个未删除的智能体在用这个网关
    used_by_profiles: int = 0
    #: 当前用户能否编辑 / 删除。自建内核随行创建的网关是平台级资源：成员可选用、只读。
    can_edit: bool = True


class GatewayProbeRequest(BaseModel):
    """「获取模型」按钮的请求体：不落库，只探测一次。"""

    base_url: str = Field(min_length=1, max_length=500)
    protocol: str = "openai"
    auth_style: str = "bearer"
    api_key: str | None = None
    extra_headers: dict[str, Any] = Field(default_factory=dict)
    #: 重新探测已存网关时带上 id：密钥留空即复用已存密钥
    gateway_id: str | None = None


class GatewayProbeResult(BaseModel):
    ok: bool
    message: str
    models: list[str] = Field(default_factory=list)


# --- 智能体 -----------------------------------------------------------------


class CredentialCreate(BaseModel):
    """在凭据库里新建一条凭据。"""

    name: str = Field(min_length=1, max_length=64)
    description: str | None = None
    value: str = Field(min_length=1)


class CredentialUpdate(BaseModel):
    """改名 / 改说明 / 换值；没给的字段一律不改（``value`` 留空＝不换值）。"""

    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = None
    value: str | None = None


class CredentialRead(BaseModel):
    """凭据的只读视图：只有名字、说明与掩码，永远不回传明文。"""

    id: str
    name: str
    description: str | None = None
    has_value: bool = False
    masked: str | None = None
    used_by_agents: int = 0
    created_at: datetime
    updated_at: datetime


class AgentCredentialInput(BaseModel):
    """智能体配置里提交的一条凭据引用。

    ``id`` 有值＝引用凭据库里已有的那条；没有 ``id`` 时按 ``name`` 找同名凭据，
    再找不到就用 ``value`` 新建一条（于是「直接挑」和「顺手新建」都是一次保存搞定）。
    """

    id: str | None = None
    name: str = Field(min_length=1, max_length=64)
    description: str | None = None
    value: str | None = None


class AvatarUpload(BaseModel):
    """上传头像（用户头像与智能体头像共用）：base64 图片（前端 `FileReader` 读出来直接发）。"""

    content_base64: str = Field(min_length=1)
    #: 客户端给的原始文件名，只用于报错信息，不参与落盘命名
    name: str | None = Field(default=None, max_length=200)


class AgentCredentialBrief(BaseModel):
    """智能体卡片 / 弹窗上展示的凭据摘要。"""

    id: str
    name: str
    description: str | None = None
    has_value: bool = False
    masked: str | None = None


class AgentMcpBinding(BaseModel):
    """一项绑定：一个 MCP 服务 + 可选的**独立身份**。

    绑定指向**身份**，绝不指向「当前那枚 Token」——换钥只改身份里的凭据。
    共享服务的 ``identity_id`` 必须为空。
    """

    model_config = ConfigDict(extra="forbid")

    mcp_server_id: str = Field(min_length=1, max_length=200)
    identity_id: str | None = Field(default=None, max_length=64)


class AgentProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    type_id: str
    #: 老的 emoji 头像字段（已下线，仅兼容历史数据）；新智能体请直接用 `avatar_preset`。
    avatar: str = ""
    #: 内置头像包编号（``pack-001`` ~ ``pack-999``）；合法值由前端 `lib/avatarPack.ts` 的清单定义
    avatar_preset: str | None = None
    tagline: str | None = None
    description: str | None = None
    system_prompt: str = ""
    #: 用户偏好 / 核心记忆：跨对话注入该智能体所有对话最前方的两块文本（见 app.persona）。
    #: 软上限由保存接口警告，不在 schema 上拦截（与「只提醒不代办」的决策一致）。
    user_preferences: str = ""
    core_memory: str = ""
    #: 平台知识库：关闭 = 不挂 Basic Memory；shared = 共享项目，private = 独立项目。
    memory_enabled: bool = False
    memory_mode: Literal["shared", "private"] = "shared"
    #: 知识库提供方：basic_memory（默认，旧库）/ memora（创建完成后在设定页配置身份）。
    memory_provider: Literal["basic_memory", "memora"] = "basic_memory"
    gateway_id: str | None = None
    #: 多账号内核的账号槽位；只在「官方默认」链路生效（自定义网关不依赖内核登录态）
    account_id: str | None = None
    model: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    credentials: list[AgentCredentialInput] | None = None
    enabled: bool = True
    #: 创建时就设为默认智能体（第一个智能体不传也会自动成为默认）
    is_default: bool = False
    #: 分组名（智能体页按它折叠分组；空串 = 未分组）
    group_name: str = Field(default="", max_length=60)


class AgentProfileUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    #: 设为 / 取消「默认智能体」（智能体卡片右上角那颗五角星）
    is_default: bool | None = None
    type_id: str | None = None
    avatar: str | None = None
    #: 内置头像包编号；传 null 表示不用（界面按 id 稳定兜底一张头像包图）
    avatar_preset: str | None = None
    tagline: str | None = None
    description: str | None = None
    system_prompt: str | None = None
    #: 用户偏好 / 核心记忆。语义与其它字段一致：``None`` = 不改，``""`` = 清空。
    #: 不加 ``max_length``：软上限由保存接口打警告，schema 拦截会 422、与决策矛盾。
    user_preferences: str | None = None
    core_memory: str | None = None
    #: 平台知识库开关与模式；``None`` = 不改。
    memory_enabled: bool | None = None
    memory_mode: Literal["shared", "private"] | None = None
    #: 知识库提供方与显式身份选择（新协议；缺省沿用原配置，旧请求不会隐式切库）。
    memory_provider: Literal["basic_memory", "memora"] | None = None
    memory_binding: AgentMcpBinding | None = None
    expected_revision: int | None = Field(default=None, ge=0, strict=True)
    confirm_memory_switch: bool | None = None
    gateway_id: str | None = None
    #: 多账号内核的账号槽位；传 null 表示跟随内核当前登录的账号
    account_id: str | None = None
    model: str | None = None
    options: dict[str, Any] | None = None
    credentials: list[AgentCredentialInput] | None = None
    enabled: bool | None = None
    #: 分组名；空串表示移出分组（归入「未分组」）
    group_name: str | None = Field(default=None, max_length=60)

    @model_validator(mode="after")
    def _validate_memory_wire_fields(self) -> "AgentProfileUpdate":
        if "expected_revision" in self.model_fields_set and self.expected_revision is None:
            raise ValueError("分配版本不能为 null")
        if "memory_provider" in self.model_fields_set and self.memory_provider is None:
            raise ValueError("知识库提供方不能为 null")
        if "confirm_memory_switch" in self.model_fields_set and self.confirm_memory_switch is None:
            raise ValueError("切换确认标记不能为 null")
        return self


class AgentSkillBrief(BaseModel):
    """智能体卡片上展示的技能摘要。"""

    id: str
    name: str
    type_id: str
    source_kind: str
    available: bool = True


class AgentMcpBrief(BaseModel):
    """智能体卡片上展示的 MCP 服务器摘要（永远没有密钥明文）。"""

    id: str
    name: str
    slug: str
    transport: str
    type_id: str | None = None
    available: bool = True
    enabled: bool = True
    #: 这一项绑的是哪个**独立身份**（共享服务为空）。
    identity_id: str | None = None
    identity_name: str | None = None
    #: 身份状态：endpoint_changed / disabled / needs_key / unverified / ready
    identity_state: str | None = None
    #: 这个服务声明的知识库提供方（Memora 为 memora；普通服务为空）。
    memory_provider: str | None = None
    #: 静态路由预览（只读、无密；复用批量预览接口的同一输出投影）。
    route_preview: "McpRoutePreviewItem | None" = None


class AgentProfileRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    #: 所属用户 id（鉴权关闭时为空）；管理员在令牌白名单里只应选择令牌归属用户的资产。
    owner_id: str | None = None
    name: str
    avatar: str
    #: 内置头像包编号；有值时前端渲染 ``/avatars/<它>.webp``，优先级在 avatar_file 之后
    avatar_preset: str | None = None
    #: 自定义头像文件名；有值时前端拼 ``/api/agents/{id}/avatar?v=<它>`` 取图，优先于头像包
    avatar_file: str | None = None
    tagline: str | None = None
    description: str | None = None
    system_prompt: str
    #: 用户偏好 / 核心记忆：跨对话注入的文本（见 app.persona），空串 = 没有。
    user_preferences: str = ""
    core_memory: str = ""
    #: 平台知识库：是否启用，以及共享 / 独立模式（见 app.knowledge_base）。
    memory_enabled: bool = False
    memory_mode: Literal["shared", "private"] = "shared"
    memory_provider: Literal["basic_memory", "memora"] = "basic_memory"
    type_id: str
    gateway_id: str | None = None
    #: 指定使用的内核账号槽位；空 = 跟随内核当前登录的账号
    account_id: str | None = None
    model: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    enabled: bool
    #: 默认智能体：新建对话时不问就用它（全局唯一）
    is_default: bool = False
    #: 分组名（空串 = 未分组）
    group_name: str = ""
    created_at: datetime
    updated_at: datetime
    #: 派生字段
    type_name: str | None = None
    runtime: str | None = None
    availability: dict[str, Any] | None = None
    gateway_name: str | None = None
    gateway_base_url: str | None = None
    gateway_kind: str | None = None
    gateway_api_key_set: bool = False
    credentials: list[AgentCredentialBrief] = Field(default_factory=list)
    skill_ids: list[str] = Field(default_factory=list)
    skills: list[AgentSkillBrief] = Field(default_factory=list)
    mcp_ids: list[str] = Field(default_factory=list)
    mcp_servers: list[AgentMcpBrief] = Field(default_factory=list)
    #: MCP 分配的并发检测版本：双向整表编辑用它做条件更新。
    mcp_revision: int = 0
    #: 这个内核能不能用「独立身份」：supported / unsupported / unknown
    mcp_identity_support: str = "unknown"
    mcp_identity_reason: str | None = None


class AgentTestResult(BaseModel):
    ok: bool
    message: str
    checks: list[dict[str, Any]] = Field(default_factory=list)


class AgentSkillsUpdate(BaseModel):
    """整表替换智能体的技能分配。"""

    skill_ids: list[str] = Field(default_factory=list)


class AgentMcpUpdate(BaseModel):
    """整表替换智能体的 MCP 分配。

    ``mcp_ids``（旧形态：服务 id 数组）与 ``bindings``（新形态：服务 + 身份）
    **必须且只能传一项**：两个都传、都不传、或传 ``null`` 都算非法 ——
    缺省绝不能被当成「清空分配」。
    """

    model_config = ConfigDict(extra="forbid")

    mcp_ids: list[str] | None = None
    bindings: list[AgentMcpBinding] | None = None
    #: 分配版本（并发检测）；新客户端必须带上，旧客户端可不带。
    expected_revision: int | None = Field(default=None, ge=0, strict=True)
    #: 本次写请求所基于的目标内核（可选；新版客户端在改分配时带上，服务端在同一
    #: 事务里核对；另一页面已切换内核但 mcp_revision 未变时返回 409）。
    expected_type_id: str | None = Field(default=None, min_length=1, max_length=64)
    #: 切换知识库提供方 / 更换 Memora 身份时的显式确认（MCP 入口也可能连带切换）。
    confirm_memory_switch: bool = False

    @model_validator(mode="after")
    def _exactly_one_form(self) -> "AgentMcpUpdate":
        if "expected_revision" in self.model_fields_set and self.expected_revision is None:
            raise ValueError("分配版本不能为 null")
        has_ids = "mcp_ids" in self.model_fields_set
        has_bindings = "bindings" in self.model_fields_set
        if has_ids == has_bindings:
            raise ValueError("mcp_ids 与 bindings 必须且只能传一项")
        if has_ids and self.mcp_ids is None:
            raise ValueError("mcp_ids 不能是 null")
        if has_bindings and self.bindings is None:
            raise ValueError("bindings 不能是 null")
        return self


class McpRoutePair(BaseModel):
    """批量路由预览的一对「内核 + 服务」。"""

    model_config = ConfigDict(extra="forbid")

    type_id: str = Field(min_length=1, max_length=64)
    mcp_server_id: str = Field(min_length=1, max_length=200)

    @field_validator("type_id", "mcp_server_id")
    @classmethod
    def _reject_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("不能为空字符串")
        return stripped


class McpRoutePreviewRequest(BaseModel):
    """批量只读路由预览请求：1–200 对，拒绝重复对。"""

    model_config = ConfigDict(extra="forbid")

    pairs: list[McpRoutePair] = Field(min_length=1, max_length=200)

    @field_validator("pairs")
    @classmethod
    def _reject_duplicates(cls, value: list[McpRoutePair]) -> list[McpRoutePair]:
        seen: set[tuple[str, str]] = set()
        for pair in value:
            key = (pair.type_id, pair.mcp_server_id)
            if key in seen:
                raise ValueError("同一批预览里不能出现重复的（内核, 服务）组合")
            seen.add(key)
        return value


class McpRoutePreviewItem(BaseModel):
    """一条静态路由预览结果（不含任何密钥、地址或配置）。"""

    type_id: str
    mcp_server_id: str
    native_status: str
    route: str
    target_transport: str | None = None
    reason_code: str
    reason: str | None = None
    can_add: bool


class McpRoutePreviewRead(BaseModel):
    """批量路由预览响应。"""

    items: list[McpRoutePreviewItem]


class RuntimeAction(BaseModel):
    """卸载请求体：破坏性操作必须显式确认。

    只有 ``/uninstall`` 读这个模型；安装与更新不改动已有配置，不需要确认，也不声明请求体。
    """

    confirm: bool = False


class CustomKernelCreate(BaseModel):
    """在内核管理页添加一个 OpenAI 兼容内核（直连 OpenAI 兼容网关）。

    只接受 OpenAI 协议 / Bearer 鉴权：这是「添加内核」唯一开放的类型，
    其他字段（地址 / 密钥 / 模型）与自定义网关完全同源。
    """

    name: str = Field(min_length=1, max_length=120)
    base_url: str = Field(min_length=1, max_length=500)
    api_key: str | None = None
    #: 至少一个模型；第一个（或显式 default_model）作为内核默认模型
    selected_models: list[str] = Field(min_length=1)
    default_model: str | None = Field(default=None, max_length=160)


class KernelNetworkSettings(BaseModel):
    """内核级网络设置：``inherit`` / ``proxy`` / ``direct``。"""

    mode: str = "inherit"
    #: 仅 proxy 模式使用；留空表示使用全局代理
    proxy_url: str | None = Field(default=None, max_length=500)


class RuntimeLoginInput(BaseModel):
    """双向登录（OAuth 授权码这类）时，界面提交给登录进程的一段输入。

    只有登录命令用 ``INPUT_PROMPT=`` 声明了要读输入时才有意义；文本按单行写入，
    长度上限由框架层裁剪。授权码是短期凭据，不落库、不进日志。
    """

    text: str = Field(min_length=1, max_length=8192)


# --- 技能 -------------------------------------------------------------------


class SkillRead(BaseModel):
    """技能列表项。"""

    id: str
    type_id: str
    type_name: str | None = None
    slug: str
    name: str
    description: str = ""
    source_kind: str
    source_label: str = ""
    version: str | None = None
    author: str | None = None
    when_to_use: str | None = None
    available: bool = True
    total_bytes: int = 0
    file_count: int = 0
    note: str | None = None
    used_by_agents: int = 0
    #: 由「技能市场」装入的技能为 True（可在市场页卸载），其余只读
    is_market: bool = False
    #: 能否从技能页删除：内核自带（system）之外，还要是自己库里的技能（管理员不限）
    deletable: bool = False
    #: 市场技能对应的市场页地址
    source_url: str | None = None
    #: 归属用户 id；为空表示内核自带 / 宿主机共享技能
    owner_id: str | None = None
    #: 归属用户的展示名（管理员查看全量目录时用）
    owner_name: str | None = None
    #: 这条技能是否在当前用户自己的技能库里
    is_own: bool = False
    #: 这份技能实体被哪些内核引用（用户技能库按 slug 只存一份；共享技能为空列表）
    mounted_kernels: list[str] = Field(default_factory=list)


class SkillDetail(SkillRead):
    """技能详情：完整描述、元数据、文件清单，以及引用了它的智能体。"""

    path: str = ""
    fingerprint: str = ""
    allowed_tools: list[str] = Field(default_factory=list)
    files: list[dict[str, Any]] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)
    body: str = ""
    body_truncated: bool = False
    #: 引用它的智能体摘要；`avatar_preset` 可能为空（没用内置头像包），所以值是 `str | None`
    agents: list[dict[str, str | None]] = Field(default_factory=list)


class SkillRescanResult(BaseModel):
    added: int = 0
    updated: int = 0
    #: 这一轮没扫到（目录还在，或技能根暂时不可用），被标记为失效的行数（保留分配）
    missing: int = 0
    #: 目录已从磁盘消失、被重扫自动清掉的编目行数
    removed: int = 0
    #: 因技能消失而一并解除的智能体分配数
    unassigned: int = 0
    total: int = 0


class SkillImportIn(BaseModel):
    """把一个技能压缩包导入指定内核。

    内容走 base64 而不是 multipart：与附件上传同一套做法，不必引入
    ``python-multipart`` 依赖（见 AGENTS.md「不要新增依赖」）。
    """

    #: 目标内核 id（如 claude-code / codex）；导入到该内核的用户技能根
    type_id: str
    #: zip 的原始文件名；压缩包没有顶层目录时用它推导技能目录名
    name: str | None = Field(default=None, max_length=200)
    #: zip 的字节内容（base64，不带 data: 前缀）
    content_base64: str = Field(min_length=1)


class SkillCopyIn(BaseModel):
    """把一份技能挂载到另一个内核（技能库按 slug 只存一份，不复制文件）。"""

    #: 目标内核 id；与技能所属内核相同时接口会拒绝
    type_id: str


class SkillCopyAllResult(BaseModel):
    """「挂载到全部内核」的结果：成功与被跳过的内核分开汇报。"""

    name: str
    #: 本次成功挂载的内核 id 列表
    mounted: list[str] = Field(default_factory=list)
    #: 被跳过的内核（冲突 / 失败），每项带原因
    skipped: list[dict[str, str]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


# --- 技能市场（SkillHub）-----------------------------------------------------


class SkillHubInstallIn(BaseModel):
    """把一个市场技能装进当前用户的技能中心（默认全部支持技能的内核共用）。"""

    #: 市场里的技能标识（slug）
    slug: str
    #: 指定版本；留空装最新版
    version: str | None = None


class SkillHubUninstallIn(BaseModel):
    """从技能中心整体卸载一个市场技能（``skill_id`` 是任一内核的编目行 id）。"""

    skill_id: str


# --- MCP 服务器 -------------------------------------------------------------


class McpServerCreate(BaseModel):
    """新建一个「平台通用」的 MCP 服务器（可分配给任意内核的智能体）。"""

    #: 多余字段一律拒绝：请求方不得自定绑定策略、核验方式、内置标记、归属或版本。
    model_config = ConfigDict(extra="forbid")

    name: str
    slug: str | None = None
    description: str | None = None
    #: stdio / http / sse
    transport: str = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    #: 启动命令的环境变量 / 请求头；值会加密保存，接口只回掩码
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    #: 认证模式：shared（共享材料）/ none（不配鉴权）/ identity（独立身份）。
    #: 服务端据此生成 ``auth_schema`` 与绑定策略，请求方不能自定别的东西。
    auth_mode: Literal["shared", "none", "identity"] = "shared"


class McpServerUpdate(BaseModel):
    """更新一个平台通用的 MCP 服务器；留空的值表示不改（界面回显的是掩码）。"""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    slug: str | None = None
    description: str | None = None
    transport: str | None = None
    command: str | None = None
    args: list[str] | None = None
    url: str | None = None
    env: dict[str, str] | None = None
    headers: dict[str, str] | None = None
    enabled: bool | None = None
    #: 认证模式**已保存后锁定**：要换认证方式请新建一个服务并改绑（旧项自行清理）。
    auth_mode: Literal["shared", "none", "identity"] | None = None
    #: 换址要带的旧端点版本（不一致返回 409）。
    expected_endpoint_revision: int | None = None
    #: 换址必须明确确认（否则 409）。
    confirm_endpoint_change: bool = False


class McpBuiltinParamRead(BaseModel):
    """内置 MCP 的一个业务参数（平台地址、令牌、网关地址、模型名…）；值只回掩码。"""

    key: str
    label: str
    help: str = ""
    placeholder: str = ""
    required: bool = False
    secret: bool = False
    default: str = ""
    masked: str | None = None
    #: 由平台自动填写 / 刷新（系统管理 MCP 的平台地址与令牌），不需要用户输入
    managed: bool = False


class McpServerRead(BaseModel):
    """MCP 目录项：只回键名与掩码，永远没有明文密钥。"""

    id: str
    name: str
    slug: str
    description: str = ""
    #: 来源内核 id；为空表示平台通用（可分配给任意内核）
    type_id: str | None = None
    type_name: str | None = None
    source_kind: str
    source_label: str = ""
    transport: str
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    env_keys: list[str] = Field(default_factory=list)
    env_preview: dict[str, str | None] = Field(default_factory=dict)
    header_keys: list[str] = Field(default_factory=list)
    header_preview: dict[str, str | None] = Field(default_factory=dict)
    enabled: bool = True
    available: bool = True
    note: str | None = None
    #: 平台是否接管它的内容（平台新建的为 True；扫描来的为 False）
    editable: bool = False
    #: 能否分配给智能体。平台内部能力（任务进度卡）为 False：按轮自动挂载，不参与分配。
    assignable: bool = True
    used_by_agents: int = 0
    #: 内置服务器的稳定标识（例如 image-gen / coda-admin）；普通服务器为空
    builtin_key: str | None = None
    #: 内置服务器要用户填写的参数说明；普通服务器为空数组
    builtin_params: list[McpBuiltinParamRead] = Field(default_factory=list)
    #: 认证模式：shared（共享材料）/ none（不配鉴权）/ identity（独立身份）
    auth_mode: str = "shared"
    #: 服务端生成的认证形状（例如 ``{"kind": "http_bearer"}``）；请求方不得自定
    auth_schema: dict[str, Any] = Field(default_factory=dict)
    #: 绑定策略：reusable（可复用）/ exclusive（独占身份）
    binding_policy: str = "reusable"
    #: 端点版本：换址一次 +1，凭据据此判断自己是否已失效
    endpoint_revision: int = 1
    #: 能不能改地址（换址要带旧版本并明确确认）
    endpoint_editable: bool = False
    #: 地址格式提示（内置 HTTP 项按声明给出；空串 = 没有特别约定）
    endpoint_hint: str = ""
    #: 这个服务能不能核验外部主体（普通手建服务为 False）
    supports_verification: bool = False
    #: 这一项声明的知识库提供方；普通服务为空
    memory_provider: str | None = None


class McpServerDetail(McpServerRead):
    """MCP 服务器详情：附上引用了它的智能体。"""

    #: 引用它的智能体摘要；`avatar_preset` 可能为空（没用内置头像包），所以值是 `str | None`
    agents: list[dict[str, str | None]] = Field(default_factory=list)


class McpRescanResult(BaseModel):
    added: int = 0
    updated: int = 0
    missing: int = 0
    total: int = 0


# --- MCP 独立身份 ------------------------------------------------------------
#
# 「服务 / 身份 / 凭据 / 绑定」四者分离：这里只描述**接口形状**，
# 秘密一律用 SecretStr，只在受控边界（运行层）取原值。


class McpIdentityCreate(BaseModel):
    """新建一个身份，并录入它的**第一枚**凭据。"""

    model_config = ConfigDict(extra="forbid")

    #: 提交方看到的端点版本；换址后旧页面不能用旧版本继续提交令牌。
    expected_endpoint_revision: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=120)
    label: str = Field(min_length=1, max_length=80)
    #: 原始令牌：只用于这一次提交，绝不回显。
    token: SecretStr
    #: 过期时间（带时区的时刻）。
    expires_at: datetime | None = None


class McpIdentityUpdate(BaseModel):
    """改身份的名字或启用状态（只允许这两项）。"""

    model_config = ConfigDict(extra="forbid")

    #: 当前身份版本；不一致返回 409。
    version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    enabled: bool | None = None

    @model_validator(mode="after")
    def _at_least_one_field(self) -> "McpIdentityUpdate":
        for key in ("name", "enabled"):
            if key in self.model_fields_set and getattr(self, key) is None:
                raise ValueError("身份名称和启用状态不能为 null")
        if "name" not in self.model_fields_set and "enabled" not in self.model_fields_set:
            raise ValueError("至少要改一项（name 或 enabled）")
        return self


class McpCredentialCreate(BaseModel):
    """补录一枚凭据（同主体的新钥匙；提交后为「待用」）。"""

    model_config = ConfigDict(extra="forbid")

    #: 当前身份版本；不一致返回 409。
    version: int = Field(ge=1)
    label: str = Field(min_length=1, max_length=80)
    token: SecretStr
    expires_at: datetime | None = None


class McpVersionRequest(BaseModel):
    """只带版本号的请求（激活凭据 / 显式重验）。"""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)


class McpCredentialRead(BaseModel):
    """一枚凭据的对外投影：固定掩码，绝不为展示解密。"""

    id: str
    label: str
    mask: str = "••••••••"
    #: active（当前生效）/ standby（待用）/ retired（已退役）
    status: str
    expires_at: datetime | None = None
    verified_at: datetime | None = None
    created_at: datetime
    retired_at: datetime | None = None


class McpIdentityBindingRead(BaseModel):
    """占用这个身份的智能体（只含本人的）。"""

    profile_id: str
    name: str
    #: 智能体是否已软删（占用仍要本人显式解除）
    deleted: bool = False
    mcp_revision: int = 0


class McpIdentityRead(BaseModel):
    """一个身份的对外投影。"""

    id: str
    mcp_server_id: str
    name: str
    enabled: bool = True
    version: int = 1
    #: endpoint_changed / disabled / needs_key / unverified / ready
    state: str
    verified_at: datetime | None = None
    updated_at: datetime
    active_credential: McpCredentialRead | None = None
    bindings: list[McpIdentityBindingRead] = Field(default_factory=list)


class McpIdentityListRead(BaseModel):
    """某个服务下的身份列表。"""

    items: list[McpIdentityRead] = Field(default_factory=list)


class McpCredentialListRead(BaseModel):
    """某个身份下的凭据列表（附当前身份版本）。"""

    version: int
    items: list[McpCredentialRead] = Field(default_factory=list)


class McpIdentityProjectRead(BaseModel):
    """一次核验里看到的项目摘要（只读，不落库）。"""

    id: str
    name: str
    visibility: str
    access: str


class McpIdentityVerifyRead(BaseModel):
    """显式重验的结果：身份 + 本次看到的项目摘要。"""

    identity: McpIdentityRead
    projects: list[McpIdentityProjectRead] = Field(default_factory=list)


# --- 对话 -------------------------------------------------------------------


class ConversationCreate(BaseModel):
    title: str | None = None
    #: 不传就用「默认智能体」（见 `runtime.service.pick_default_profile`）
    agent_profile_id: str | None = None
    workspace_dir: str | None = None
    #: 绑定的执行端（设备 id，见 `app/devices/`）。方案 07：新建对话的第一步就是选它。
    #: 不传 = 本机；``"auto"`` = 自动路由（运行时按能力与负载挑一台）。
    device_id: str | None = None
    #: 选设备的同时挑那台设备上的智能体（远端智能体的 id，属于对面那台机器）。
    device_agent_profile_id: str | None = None


class ConversationDeviceUpdate(BaseModel):
    """转移执行端：把这条对话交给哪台设备（方案 07 的「转移」动作）。"""

    #: 目标设备 id；``"auto"`` = 自动路由（运行时按能力与负载挑一台）。
    device_id: str = Field(min_length=1, max_length=64)


class ConversationUpdate(BaseModel):
    title: str | None = None
    archived: bool | None = None
    #: 对话中途换智能体 / 换工作目录（聊天页输入框上方那两个小图标）；
    #: 两者都会清空会话记忆，见 `api/conversations.update_conversation`
    agent_profile_id: str | None = None
    workspace_dir: str | None = None
    #: 这条对话单独使用的模型；传 null / 空串表示回到智能体的默认模型。
    #: 与换智能体不同，换模型不清空会话记忆。
    model: str | None = Field(default=None, max_length=160)
    #: 换**远端**智能体：绑在远程设备上的对话换一个「那边」的智能体来跑。
    #: 这个 id 属于对面那台机器（本地没有这行），本地只存着转发给对端。
    device_agent_profile_id: str | None = Field(default=None, max_length=64)


class ConversationParticipant(BaseModel):
    """一条对话里出现过的智能体（主场 + 被 @ 召唤过的）。

    列表行据此画头像：只有一个参与者 = 单聊头像；两个及以上 = 群聊式的堆叠头像。
    ``id`` 就是智能体 id，前端取自定义头像时要用。
    """

    id: str
    name: str | None = None
    avatar: str | None = None
    avatar_preset: str | None = None
    avatar_file: str | None = None


class ConversationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    agent_profile_id: str
    session_id: str | None = None
    workspace_dir: str | None = None
    #: 这条对话单独指定的模型；为空表示跟随智能体默认
    model: str | None = None
    archived: bool
    created_at: datetime
    updated_at: datetime
    agent_name: str | None = None
    agent_avatar: str | None = None
    #: 内置头像包编号（快照；有值时前端渲染 /avatars/<它>.webp）
    agent_avatar_preset: str | None = None
    #: 智能体自定义头像文件名（快照；有值时前端取 /api/agents/{agent_profile_id}/avatar 显示）
    agent_avatar_file: str | None = None
    agent_type_id: str | None = None
    #: 智能体配置的默认模型（对话未单独指定时，输入框上显示它 + 「默认」标签）
    agent_model: str | None = None
    #: 绑定的执行端（设备 id）；为空 = 本机。界面据此显示顶栏的「绑定：…」胶囊。
    device_id: str | None = None
    #: 这条对话在**远端**用哪个智能体（远端智能体的 id，属于对面那台机器，本地没有这行）；
    #: 为空 = 按内核类型让对端自己挑一个。
    device_agent_profile_id: str | None = None
    message_count: int = 0
    #: 最后一条是**已完成**的助手回复、且晚于用户最后一次打开这条对话的时间
    unread: bool = False
    #: 出现过在这条对话里的智能体（第一个永远是对话归属者）；被 @ 召唤过时会有多个。
    participants: list[ConversationParticipant] = Field(default_factory=list)


class MessageRead(BaseModel):
    """消息的只读响应模型。

    ``context_tokens``（上下文窗口快照）是服务端估算内部字段，不对外暴露；
    前端需要的是聚合后的 ``/conversations/{id}/context`` 视图。
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    conversation_id: str
    role: str
    content: str
    parts: list[dict[str, Any]] = Field(default_factory=list)
    usage: dict[str, Any] = Field(default_factory=dict)
    #: usage 快照的协议；前端按同一口径归一化（老行为空 = 字段兜底）。
    usage_protocol: str | None = None
    status: str
    error: str | None = None
    created_at: datetime
    #: 这条回复由哪个智能体产出；为空 = 对话归属的智能体（主场），非空 = @ 召唤的
    agent_profile_id: str | None = None


class TaskCardItemRead(BaseModel):
    """任务进度卡片里的一个任务项（只读）。

    ``status`` 是三态主字段；``done`` 保留给旧前端 / 旧数据，始终由 status 派生。
    旧卡片行只有 ``done``，下面的 before 校验器会在读取时补上 status。
    """

    id: str
    text: str
    status: str = "pending"
    done: bool = False
    done_at: str | None = None
    updated_at: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _derive_status(cls, value):
        if isinstance(value, dict):
            status = str(value.get("status") or "").strip().lower()
            if status not in ("pending", "in_progress", "completed"):
                status = "completed" if value.get("done") else "pending"
            return {**value, "status": status}
        return value

    @model_validator(mode="after")
    def _sync_done(self):
        self.done = self.status == "completed"
        return self


class TaskCardRead(BaseModel):
    """一条对话的任务进度卡片（只读响应模型）。

    卡片只随对话详情返回，没有任何写接口；界面上常驻在输入框上方。
    ``anchor_message_id`` 仅为接口兼容 / 历史数据保留（建卡那一轮），不再参与排版。
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    conversation_id: str
    anchor_message_id: str | None = None
    title: str = ""
    items: list[TaskCardItemRead] = Field(default_factory=list)
    version: int = 1
    created_at: datetime
    updated_at: datetime


class TraceEventRead(BaseModel):
    """一条轨迹事件的只读响应模型（字段与方案 §4.1 对齐）。

    ``session_id`` = 平台对话 id（``trace_events.conversation_id``），不是内核会话；
    ``timestamp`` = 采集时刻（``trace_events.created_at``）。``payload`` 原样返回，
    入库前已经过统一脱敏。
    """

    id: str
    session_id: str
    owner_id: str | None = None
    run_id: str | None = None
    turn_index: int
    seq: int
    timestamp: datetime
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    duration_ms: int | None = None
    error: str | None = None
    truncated: bool = False
    bytes: int = 0


class AttachmentUpload(BaseModel):
    """上传一个附件。

    内容走 base64 而不是 multipart：一次上传本来就只有几百 KB，这样不必为它引入
    `python-multipart` 依赖（见 AGENTS.md「不要新增依赖」）。
    """

    name: str = Field(min_length=1, max_length=200)
    content_base64: str = Field(min_length=1)


class SendMessage(BaseModel):
    #: 只发附件时正文可以为空
    content: str = ""
    #: 已上传附件的相对路径（相对对话工作目录，由 `/attachments` 接口返回）
    attachments: list[str] = Field(default_factory=list)
    #: 可选的单轮覆盖项
    workspace_dir: str | None = None
    #: 只在主场运行生效：要求本轮起新会话。与 ``summon_profile_id`` 同时出现时
    #: 召唤轮按既有隔离约定忽略它，绝不修改 / 清除主场智能体的会话（R4e）。
    reset_session: bool = False
    #: @ 召唤：让指定的智能体只回答这一轮（共享对话历史，但不共享主场智能体的
    #: 会话记忆 / 技能 / MCP —— 它用自己的配置独立作答）。不改变对话归属。
    summon_profile_id: str | None = None

    @field_validator("content")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value

    @model_validator(mode="after")
    def _require_something(self) -> SendMessage:
        if not self.content.strip() and not self.attachments:
            raise ValueError("消息内容不能为空")
        return self
