"""MCP 的**执行范围**（scope）与**选择**（selection）。

这一层只回答两个问题：

1. 这一轮**是谁**在跑 —— :class:`McpScope`（可信范围，只在后端生成）；
2. 这一轮**能用哪些** MCP 服务器 / 身份 —— :class:`McpSelection`。

它**不取密**、不解密、不做网络探测、不碰工作目录。选择阶段拿到的只有元数据：
服务 id、标识、传输方式、认证模式、身份 id、凭据 id 与几个版本号。

安全边界（AGENTS.md 铁律与《工程实施手册》§0.4）：

* 范围**只由后端产生**：绝不用请求里的 user_id / tenant_id / 身份 id /
  工作目录名 / 设备名去构造授权；
* 显式「未传」与「鉴权关闭所以没有归属」是**两件事**：前者退回父记录的归属，
  后者就是本机范围；
* 选择阶段一旦发现跨用户、失效、过期、版本不符等异常，**明确报错**，
  绝不靠「过滤掉无效行」让必需项静默消失。
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Sequence

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import knowledge_base
from ..agents.base import AgentDefinition
from ..agents.mcp import McpServerSpec
from ..builtin_mcp import builtin_by_key
from ..models import AgentMcpServer, AgentProfile, McpIdentity, McpIdentityCredential, McpServer
from .mcp_common import McpError, normalize_endpoint, owner_key
from . import mcp_routing

logger = logging.getLogger("coda")

#: 服务支持的认证模式。出现别的值就是「未知身份模式」，必须报错。
AUTH_SHARED = "shared"
AUTH_NONE = "none"
AUTH_IDENTITY = "identity"
KNOWN_AUTH_MODES = (AUTH_SHARED, AUTH_NONE, AUTH_IDENTITY)


class McpScenario(str, Enum):
    """一次执行的场景。范围里带上它，是为了让下游知道「这次是谁在跑」。"""

    CHAT = "chat"
    REGENERATE = "regenerate"
    SUMMON = "summon"
    COLLAB_STEP = "collab_step"
    COLLAB_CHAT = "collab_chat"
    IM = "im"
    REMOTE = "remote"
    AUXILIARY = "auxiliary"
    EXTERNAL_MCP = "external_mcp"


@dataclass(frozen=True, slots=True)
class McpScope:
    """一次执行的**可信范围**。

    * ``owner_id``：可信归属（``None`` = 本机 / 鉴权关闭）；
    * ``profile_id``：本轮**实际**执行的智能体（召唤时是被召唤者）；
    * ``scenario``：场景；
    * ``conversation_id`` / ``collab_run_id`` / ``collab_step_id``：可空；
    * ``device_id``：实际执行端（本机为空）；
    * ``execution_id``：本次准备的随机标识 —— 与正式 ``run_id`` 分开，
      因为 ``run_id`` 要等消息提交之后才有。
    """

    owner_id: str | None
    profile_id: str
    scenario: McpScenario
    conversation_id: str | None = None
    collab_run_id: str | None = None
    collab_step_id: str | None = None
    device_id: str | None = None
    execution_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def same_run(self, other: "McpScope | None") -> bool:
        """是不是同一次准备（用于核对传入的选择确实属于本轮）。"""
        return self == other


@dataclass(frozen=True, slots=True)
class McpSelection:
    """本轮选中的**一项**。

    只有元数据：没有 ORM 对象、没有 URL、没有 args / headers / env、
    没有密文、也没有 Token。
    """

    scope: McpScope
    service_id: str
    slug: str
    name: str
    source_kind: str
    transport: str
    auth_mode: str
    #: 这一项是不是「必需」（必需项失败要报错，不能只告警）。
    required: bool = False
    #: 本轮需要的能力（声明式，不含具体内核实现）。
    capabilities: tuple[str, ...] = ()
    identity_id: str | None = None
    credential_id: str | None = None
    #: 智能体分配版本、身份版本、服务端点版本 —— 供受限读取时复核。
    profile_revision: int = 0
    identity_version: int = 0
    endpoint_revision: int = 1
    #: 这一项声明的知识库提供方（内置项才有；普通服务为空）。
    memory_provider: str | None = None
    #: 扫描项须匹配本轮实际内核，历史对话可能使用路由快照。
    source_type_id: str | None = None
    #: 平台内置服务（图片生成 / 系统管理 / Memora 等）：不参与本机桥接试点。
    builtin: bool = False
    #: 服务的真实可用 / 启用状态。选择元数据保留它，运行期路由据此在**任何 reader
    #: 取密之前**拒绝必需项、跳过可选项，而不是把可用性判断拖到受限读取阶段。
    available: bool = True
    enabled: bool = True

    @property
    def is_identity(self) -> bool:
        return self.auth_mode == AUTH_IDENTITY


def build_scope(
    *,
    owner_id: str | None,
    profile_id: str,
    scenario: McpScenario,
    conversation_id: str | None = None,
    collab_run_id: str | None = None,
    collab_step_id: str | None = None,
    device_id: str | None = None,
) -> McpScope:
    """构造一个范围。所有参数都必须由**后端**给出。"""
    return McpScope(
        owner_id=owner_id,
        profile_id=profile_id,
        scenario=scenario,
        conversation_id=conversation_id,
        collab_run_id=collab_run_id,
        collab_step_id=collab_step_id,
        device_id=device_id,
    )


# --- 选择 ---------------------------------------------------------------------


async def _active_credentials(
    session: AsyncSession, identity_ids: Sequence[str]
) -> dict[str, McpIdentityCredential]:
    if not identity_ids:
        return {}
    rows = (
        await session.execute(
            select(McpIdentityCredential).where(
                McpIdentityCredential.identity_id.in_(list(identity_ids)),
                McpIdentityCredential.status == "active",
            )
        )
    ).scalars().all()
    return {row.identity_id: row for row in rows}


async def _identity_bindings(
    session: AsyncSession, profile_id: str
) -> dict[str, AgentMcpServer]:
    rows = (
        await session.execute(
            select(AgentMcpServer).where(AgentMcpServer.agent_profile_id == profile_id)
        )
    ).scalars().all()
    return {row.mcp_server_id: row for row in rows}


async def resolve_bindings(
    session: AsyncSession,
    scope: McpScope,
    profile: AgentProfile,
    *,
    override_ids: list[str] | None = None,
) -> list[McpSelection]:
    """本轮实际生效的 MCP 选择（**不含任何秘密**）。

    ``override_ids`` 是协作域的节点级分配：

    * ``None`` —— 跟随智能体自己的分配（按位置）；
    * ``[]`` —— 明确不选任何普通项；
    * 列表 —— 以它为准：共享服务沿用旧的过滤口径；身份服务必须是
      **执行者本人**的绑定，否则明确报错。
    """
    if scope.scenario is McpScenario.AUXILIARY:
        # 辅助运行（起标题等）不挂 MCP：不查分配、不写配置、不起连接。
        return []
    if scope.profile_id != profile.id or scope.owner_id != profile.owner_id:
        raise McpError("本轮智能体与执行范围不一致，请刷新重试", status_code=409)

    links = list(
        (
            await session.execute(
                select(AgentMcpServer)
                .where(AgentMcpServer.agent_profile_id == profile.id)
                .order_by(AgentMcpServer.position)
            )
        ).scalars().all()
    )
    own_by_server = {link.mcp_server_id: link for link in links}

    if override_ids is None:
        wanted_ids = [link.mcp_server_id for link in links]
    elif not override_ids:
        return []
    else:
        wanted_ids = list(dict.fromkeys(override_ids))

    if not wanted_ids:
        return []

    servers = {
        row.id: row
        for row in (
            await session.execute(select(McpServer).where(McpServer.id.in_(wanted_ids)))
        ).scalars().all()
    }
    identity_ids = [
        link.identity_id for link in links if link.identity_id and link.mcp_server_id in wanted_ids
    ]
    identities = {
        row.id: row
        for row in (
            await session.execute(
                select(McpIdentity).where(McpIdentity.id.in_(list(set(identity_ids))))
            )
        ).scalars().all()
    } if identity_ids else {}
    credentials = await _active_credentials(session, list(identities))

    # 已删除的智能体：它的身份级绑定**不能**再被运行（占用要由所有者显式解除）。
    if profile.deleted_at is not None and identities:
        raise McpError(
            "这个智能体已被删除，它绑定的独立身份不能继续使用，请联系所有者解除占用",
            status_code=409,
        )

    selections: list[McpSelection] = []
    for mcp_id in wanted_ids:
        server = servers.get(mcp_id)
        if server is None or server.deleted_at is not None:
            # 服务已经没了：共享项沿用旧口径跳过；身份项要报错（不能静默消失）。
            link = own_by_server.get(mcp_id)
            if link is not None and link.identity_id:
                raise McpError(
                    "绑定的 MCP 服务已被删除，请先在「MCP」页重新分配", status_code=409
                )
            continue
        auth_mode = str(server.auth_mode or AUTH_SHARED)
        if auth_mode not in KNOWN_AUTH_MODES:
            raise McpError(
                f"「{server.name}」的认证方式无法识别，请重新配置", status_code=409
            )
        link = own_by_server.get(mcp_id)
        identity_id = link.identity_id if link is not None else None
        if auth_mode == AUTH_IDENTITY:
            # 身份服务必须由**执行者本人**绑定；节点级覆盖也不能借用别人的。
            if server.owner_id != scope.owner_id:
                raise McpError("这个 MCP 服务不属于当前用户", status_code=403)
            if not server.available or not server.enabled:
                # 必需项（身份级一律必需）停用/不可用：必须在任何 reader 取密前中止，
                # 不能拖到受限读取阶段（那时排在前面的项可能已经解密）。
                raise McpError(
                    f"「{server.name}」已停用或不可用，必需项无法运行", status_code=409
                )
            if link is None or not link.identity_id:
                raise McpError(
                    f"「{server.name}」是独立身份服务，这个智能体没有绑定它", status_code=409
                )
            selection = await _identity_selection(
                scope=scope,
                profile=profile,
                server=server,
                link=link,
                identity=identities.get(identity_id),
                credential=credentials.get(identity_id),
            )
            selections.append(selection)
            continue
        # 共享服务：沿用旧口径过滤（可用、启用、同内核、同归属）。
        preset = builtin_by_key(server.builtin_key)
        if preset is not None and not preset.assignable:
            continue
        if not server.available or not server.enabled:
            continue
        if server.type_id is not None and server.type_id != profile.type_id:
            continue
        if profile.owner_id is not None:
            if server.type_id is None and server.owner_id != profile.owner_id:
                continue
            if server.builtin_key is not None and server.owner_id != profile.owner_id:
                continue
        selections.append(
            McpSelection(
                scope=scope,
                service_id=server.id,
                slug=server.slug,
                name=server.name,
                source_kind=server.source_kind,
                source_type_id=server.type_id,
                transport=server.transport,
                auth_mode=auth_mode,
                required=False,
                profile_revision=int(profile.mcp_revision or 0),
                endpoint_revision=int(server.endpoint_revision or 1),
                memory_provider=_memory_provider(server),
                builtin=server.builtin_key is not None,
                available=bool(server.available),
                enabled=bool(server.enabled),
            )
        )
    return selections


async def _identity_selection(
    *,
    scope: McpScope,
    profile: AgentProfile,
    server: McpServer,
    link: AgentMcpServer,
    identity: McpIdentity | None,
    credential: McpIdentityCredential | None,
) -> McpSelection:
    """校验一个身份级绑定，返回它的选择项。任何不对都**明确报错**。"""
    if identity is None or identity.deleted_at is not None:
        raise McpError("绑定的身份已不存在，请先在「MCP」页重新选择身份", status_code=409)
    if identity.mcp_server_id != server.id:
        raise McpError("绑定的身份不属于这个 MCP 服务，请重新选择身份", status_code=409)
    if owner_key(identity.owner_id) != owner_key(profile.owner_id):
        raise McpError("绑定的身份不属于这个智能体，请重新选择身份", status_code=403)
    expected_exclusive = str(server.binding_policy or "reusable").lower() == "exclusive"
    if bool(link.exclusive) != expected_exclusive:
        raise McpError(
            f"「{server.name}」的绑定策略已变更，请重新分配这个身份", status_code=409
        )
    if not identity.enabled:
        raise McpError(f"身份「{identity.name}」已停用，请先在「MCP」页启用", status_code=409)
    if credential is None:
        raise McpError(f"身份「{identity.name}」没有可用的凭据（待换钥）", status_code=409)
    if credential.expires_at is not None:
        if credential.expires_at <= datetime.now(timezone.utc):
            raise McpError(f"身份「{identity.name}」的凭据已过期（待换钥）", status_code=409)
    if int(credential.verified_revision) != int(server.endpoint_revision or 1):
        raise McpError(
            f"「{server.name}」的地址已变更，请重新验证这个身份", status_code=409
        )
    return McpSelection(
        scope=scope,
        service_id=server.id,
        slug=server.slug,
        name=server.name,
        source_kind=server.source_kind,
        transport=server.transport,
        auth_mode=AUTH_IDENTITY,
        required=True,
        capabilities=("tools",),
        identity_id=identity.id,
        credential_id=credential.id,
        profile_revision=int(profile.mcp_revision or 0),
        identity_version=int(identity.version or 1),
        endpoint_revision=int(server.endpoint_revision or 1),
        memory_provider=_memory_provider(server),
        builtin=server.builtin_key is not None,
        available=bool(server.available),
        enabled=bool(server.enabled),
    )


def _memory_provider(server: McpServer) -> str | None:
    """服务声明的知识库提供方（仅平台内置声明，手建同名服务永远为空）。"""
    preset = builtin_by_key(server.builtin_key)
    if preset is None:
        return None
    return preset.memory_provider or None


def memory_turn_from_selections(
    profile: AgentProfile | None,
    selections: Sequence[McpSelection],
    *,
    scenario: McpScenario = McpScenario.CHAT,
    strict: bool = True,
    definition: AgentDefinition | None = None,
    basic_memory_mounted: bool = False,
) -> knowledge_base.MemoryTurn | None:
    """按本轮**已选好**的 MCP 选择算出知识库提示选择（纯函数，不读数据库）。

    * 辅助运行 / 未启用：不追加；
    * Basic Memory：**只有显式确认本轮已实际挂载**（``basic_memory_mounted=True``）
      才返回提示；候选存在不等于准备成功，不能凭元数据承诺工具可用（R4）；
    * Memora：必须恰好选中一个声明为 Memora 的服务，否则视为配置错误
      （``strict=False`` 时返回 ``None``，供估算点降级省略提示）。
    """
    if scenario is McpScenario.AUXILIARY or profile is None:
        return None
    if knowledge_base.uses_basic_memory(profile):
        if definition is not None:
            from . import agent_memory

            if not agent_memory.memory_transport_candidates(profile, definition):
                return None
        if not basic_memory_mounted:
            return None
        return knowledge_base.MemoryTurn(provider="basic_memory")
    if not knowledge_base.uses_memora(profile):
        return None
    found = [item for item in (selections or ()) if item.memory_provider == "memora"]
    if not found:
        if strict:
            raise McpError(
                "智能体启用了 Memora 知识库，但本轮没有可用的身份绑定；"
                "请先在智能体设定的「记忆」页选择身份",
                status_code=409,
            )
        return None
    if len(found) > 1:
        if strict:
            raise McpError("同一轮只能绑定一个 Memora 知识库服务", status_code=409)
        return None
    return knowledge_base.MemoryTurn(provider="memora", server_name=found[0].name)


async def memory_turn_for_metadata(
    session: AsyncSession,
    profile: AgentProfile | None,
    *,
    override_ids: Sequence[str] | None = None,
    scenario: McpScenario = McpScenario.COLLAB_STEP,
    strict: bool = True,
) -> knowledge_base.MemoryTurn | None:
    """只用**已授权元数据**解析本轮知识库选择（不取密、不发 HTTP、不建目录）。

    协作节点覆盖与估算点都用这一份口径：

    * ``override_ids is None``：跟随智能体自己的完整分配；
    * 给了列表：以它为准（列表里没有 Memora 即本轮排除，不报错）；
    * 启用了 Memora 却缺少可用绑定 / 身份 / 凭据元数据时，``strict=True`` 明确
      报配置错误；``strict=False`` 返回 ``None`` 让估算点省略提示并注明近似。
    """
    if scenario is McpScenario.AUXILIARY or profile is None:
        return None
    if knowledge_base.uses_basic_memory(profile):
        return knowledge_base.MemoryTurn(provider="basic_memory")
    if not knowledge_base.uses_memora(profile):
        return None

    def _reject(message: str, status_code: int = 409) -> None:
        """严格模式抛配置错误；估算降级模式返回 None（调用方直接 return）。"""
        if strict:
            raise McpError(message, status_code=status_code)
        return None

    if profile.deleted_at is not None:
        return _reject("这个智能体已被删除，它绑定的 Memora 身份不能继续使用")
    if session is None:
        return _reject("无法读取 Memora 知识库绑定")

    links = list(
        (
            await session.execute(
                select(AgentMcpServer)
                .where(AgentMcpServer.agent_profile_id == profile.id)
                .order_by(AgentMcpServer.position)
            )
        )
        .scalars()
        .all()
    )
    links_by_server = {link.mcp_server_id: link for link in links}
    if override_ids is None:
        candidate_ids = list(links_by_server)
    else:
        candidate_ids = list(dict.fromkeys(str(item) for item in override_ids))
    if not candidate_ids:
        if override_ids is not None:
            # 节点明确排除了全部普通 MCP（例如 mcp_ids=[]）：本轮不追加 Memora。
            return None
        return _reject("智能体启用了 Memora 知识库，但没有绑定可用的身份")

    rows = {
        row.id: row
        for row in (
            await session.execute(select(McpServer).where(McpServer.id.in_(candidate_ids)))
        )
        .scalars()
        .all()
    }
    memora_rows = [
        row
        for row in rows.values()
        if row.deleted_at is None and _memory_provider(row) == "memora"
    ]
    if not memora_rows:
        if override_ids is not None:
            # 节点明确排除了 Memora：本轮不追加任何 Memora 提示，不报错。
            return None
        return _reject("智能体启用了 Memora 知识库，但没有绑定可用的身份")
    if len(memora_rows) > 1:
        return _reject("同一轮只能绑定一个 Memora 知识库服务")
    server = memora_rows[0]
    if owner_key(server.owner_id) != owner_key(profile.owner_id):
        # 先校验归属再谈绑定：不向调用方泄露他人服务名称或是否存在身份。
        return _reject("资源不存在或无权访问", status_code=404)
    link = links_by_server.get(server.id)
    if link is None or not link.identity_id:
        return _reject(
            f"「{server.name}」还没有绑定身份，请先在智能体设定的「记忆」页选择身份"
        )
    if not server.enabled or not server.available:
        return _reject(f"「{server.name}」已停用或不可用，请先在「MCP」页检查服务配置")
    identity = await session.get(McpIdentity, link.identity_id)
    if (
        identity is None
        or identity.deleted_at is not None
        or not identity.enabled
        or identity.mcp_server_id != server.id
        or owner_key(identity.owner_id) != owner_key(profile.owner_id)
    ):
        return _reject(f"「{server.name}」绑定的身份不可用，请重新选择身份或关闭知识库")
    credential = (
        await session.execute(
            select(McpIdentityCredential).where(
                McpIdentityCredential.identity_id == identity.id,
                McpIdentityCredential.status == "active",
            )
        )
    ).scalars().first()
    if credential is None:
        return _reject(f"身份「{identity.name}」没有可用的凭据（待换钥）")
    if credential.expires_at is not None and credential.expires_at <= datetime.now(timezone.utc):
        return _reject(f"身份「{identity.name}」的凭据已过期（待换钥）")
    if int(credential.verified_revision) != int(server.endpoint_revision or 1):
        return _reject(f"「{server.name}」的地址已变更，请重新验证身份后再使用")
    return knowledge_base.MemoryTurn(provider="memora", server_name=server.name)


def mounted_memory_turn(
    profile: AgentProfile | None,
    mcp_servers: Sequence[Any],
    memory_turn: knowledge_base.MemoryTurn | None = None,
) -> knowledge_base.MemoryTurn | None:
    """按**最终实际挂载**的 MCP 规格判定本轮知识库提示（R4，无外部副作用）。

    * Basic Memory：只有 ``basic-memory`` 规格确实在本轮上下文中才返回提示；
    * Memora：元数据选择必须是 Memora 且对应服务器规格仍在最终挂载集合里。
    """
    if profile is None:
        return None
    if knowledge_base.uses_basic_memory(profile):
        from .agent_memory import MEMORY_SERVER_SLUG

        mounted = any(
            getattr(spec, "slug", None) == MEMORY_SERVER_SLUG for spec in mcp_servers
        )
        return (
            knowledge_base.MemoryTurn(provider="basic_memory") if mounted else None
        )
    if knowledge_base.uses_memora(profile):
        if memory_turn is None or memory_turn.provider != "memora":
            return None
        name = memory_turn.server_name
        if name:
            mounted = any(
                getattr(spec, "name", None) == name for spec in mcp_servers
            )
        else:
            mounted = bool(mcp_servers)
        return memory_turn if mounted else None
    return None


async def estimate_memory_notice(
    session: AsyncSession, profile: AgentProfile | None
) -> tuple[str | None, bool]:
    """估算点用的知识库提示：返回 ``(提示文本或 None, 是否近似)``。

    只读已授权元数据，不取密、不发 HTTP、不建目录；不可用时省略提示并标记近似，
    绝不让单个未就绪服务拖垮整个上下文概览。
    """
    if profile is None:
        return None, False
    try:
        if knowledge_base.uses_basic_memory(profile):
            definition = None
            try:
                from ..agents import get_agent

                definition = get_agent(profile.type_id)
            except Exception:  # noqa: BLE001 - 内核已下线时沿用旧提示口径
                definition = None
            if definition is not None:
                from . import agent_memory

                if not agent_memory.memory_transport_candidates(profile, definition):
                    return None, False
            return knowledge_base.notice(profile), False
        if not knowledge_base.uses_memora(profile):
            return None, False
        turn = await memory_turn_for_metadata(
            session, profile, scenario=McpScenario.CHAT, strict=False
        )
        text = knowledge_base.turn_notice(profile, turn)
        return text, text is None
    except Exception as exc:  # noqa: BLE001 - 估算辅助降级不能拖垮概览
        logger.warning("知识库提示估算降级：%s", type(exc).__name__)
        return None, True


# --- 连接准备 -----------------------------------------------------------------

#: 受限读取闭包：无参数，绑定「当前项 + 真实范围」。不接受任意 id。
PrepareReader = Callable[[], Awaitable["McpServerSpec"]]
#: 准备一个连接的函数：拿到选择项与受限读取闭包，返回最终的规格。
PrepareOne = Callable[["McpSelection", PrepareReader], Awaitable["McpServerSpec"]]


async def prepare_native(item: McpSelection, read_selected: PrepareReader) -> McpServerSpec:
    """**原生**准备：受限读取 → 规格。

    这是默认实现。替换它只能由**内部注入**（测试替身），不允许用环境开关、
    配置文件或数据库来选 —— 那会让生产路径出现「测试分支」。
    """
    return await read_selected()


def check_selections(definition: AgentDefinition, selections: list[McpSelection]) -> None:
    """公共检查：能力、slug 唯一、必需性与地址安全。

    在**任何取密之前**跑完：任何一项不通过，整个集合的取密次数为 0。

    能力判断统一走 :mod:`app.runtime.mcp_routing` 的纯决策：独立身份或必需项
    不支持 / 未验证时直接拒绝；共享 / 无鉴权的未验证组合保留兼容尝试，
    明确不支持的可选项在运行批处理里跳过并告警。
    """
    _validate_unique_slugs(selections)
    _route_selections(definition, selections)


def _validate_unique_slugs(selections: Sequence[McpSelection]) -> None:
    slugs: dict[str, str] = {}
    for item in selections:
        if item.slug in slugs:
            raise McpError(
                f"同一轮分配里有两个叫「{item.slug}」的 MCP 服务器，请只保留一个",
                status_code=422,
            )
        slugs[item.slug] = item.name


def _selection_requests(
    selections: Sequence[McpSelection],
) -> list[mcp_routing.RouteRequest]:
    return [
        mcp_routing.RouteRequest(
            ref=f"selection:{index}:{item.service_id}",
            slug=item.slug,
            source_kind=item.source_kind,
            transport=item.transport,
            auth_mode=item.auth_mode,
            required=bool(item.required),
            capabilities=tuple(item.capabilities or ()),
            source_type_id=item.source_type_id,
            available=bool(item.available),
            enabled=bool(item.enabled),
            builtin=bool(item.builtin),
        )
        for index, item in enumerate(selections)
    ]


def _route_selections(
    definition: AgentDefinition,
    selections: Sequence[McpSelection],
    *,
    sse_bridge_enabled: bool = False,
    bridge_context: Any = None,
) -> tuple[list[McpSelection], list[str], list[mcp_routing.RouteDecision]]:
    """按纯决策筛选出本轮真正准备的项，并收集去重后的告警。"""
    decisions = mcp_routing.plan_connections(
        definition,
        _selection_requests(selections),
        sse_bridge_enabled=sse_bridge_enabled,
        bridge_context=bridge_context,
    )
    kept: list[McpSelection] = []
    kept_decisions: list[mcp_routing.RouteDecision] = []
    warnings: list[str] = []
    seen_warnings: set[str] = set()
    for item, decision in zip(selections, decisions):
        if not item.available or not item.enabled:
            # 真实可用性优先于能力判断：必需项（含身份级）停用/不可用必须在任何 reader
            # 取密前中止；可选项跳过并告警，不能让「工具悄悄消失」。
            if item.required:
                raise McpError(
                    f"「{item.name}」已停用或不可用，必需项无法运行", status_code=409
                )
            message = f"已跳过 MCP「{item.name}」：服务已停用或不可用"
            if message not in seen_warnings:
                seen_warnings.add(message)
                warnings.append(message)
            continue
        action = mcp_routing.route_action(decision, operation=mcp_routing.OP_RUN)
        if action == mcp_routing.ACTION_REJECT:
            raise McpError(
                f"「{item.name}」{decision.reason or '这个内核不支持它'}",
                status_code=422,
            )
        if action == mcp_routing.ACTION_SKIP:
            message = f"已跳过 MCP「{item.name}」：{decision.reason or '此内核无法使用它'}"
            if message not in seen_warnings:
                seen_warnings.add(message)
                warnings.append(message)
            continue
        if action == mcp_routing.ACTION_WARN and decision.reason:
            message = f"MCP「{item.name}」：{decision.reason}"
            if message not in seen_warnings:
                seen_warnings.add(message)
                warnings.append(message)
        kept.append(item)
        kept_decisions.append(decision)
    return kept, warnings, kept_decisions


def check_prepared_spec(item: McpSelection, spec: Any) -> None:
    """校验准备函数返回的规格：类型 / slug / transport / 必需性 / 地址安全。

    替身（测试用）与原生实现走**同一份**检查：返回的东西必须与选中的那项对得上，
    否则就是「准备阶段偷偷换了个目标」。
    """
    if not isinstance(spec, McpServerSpec):
        raise McpError(f"「{item.name}」的连接准备没有返回可用的规格", status_code=502)
    if spec.slug != item.slug:
        raise McpError(f"「{item.name}」的连接准备换了目标服务器", status_code=502)
    if spec.transport != item.transport:
        raise McpError(f"「{item.name}」的连接准备换了传输方式", status_code=502)
    if bool(spec.required) != bool(item.required):
        raise McpError(f"「{item.name}」的连接准备没有按必需项处理", status_code=502)
    if item.is_identity and spec.transport in ("http", "sse"):
        # 地址安全：必须是完整地址（HTTPS，或明确的回环 HTTP）。
        normalize_endpoint(spec.url or "")


async def prepare_connections(
    selections: list[McpSelection],
    *,
    definition: AgentDefinition,
    reader_for: Callable[[McpSelection], PrepareReader],
    prepare_one: PrepareOne = prepare_native,
) -> list[McpServerSpec]:
    """把本轮选中的每一项准备成适配器要的规格。

    * 先跑公共检查（能力 / slug / 必需性）；
    * 再逐项 ``await prepare_one(item, reader_for(item))``；
    * **不返回部分结果**：任何一项失败就整体失败，
      不切换备用凭据，也不把失败项送进 mount。
    """
    specs, _warnings = await prepare_connection_batch(
        selections,
        definition=definition,
        reader_for=reader_for,
        prepare_one=prepare_one,
    )
    return specs


async def prepare_connection_batch(
    selections: list[McpSelection],
    *,
    definition: AgentDefinition,
    reader_for: Callable[[McpSelection], PrepareReader],
    prepare_one: PrepareOne = prepare_native,
) -> tuple[list[McpServerSpec], list[str]]:
    """批处理版本：返回真正准备的规格与运行告警（可选项跳过 / 未验证提示）。

    与 :func:`prepare_connections` 共享同一份检查与准备实现；**不返回部分结果**：
    任何必需项失败或准备失败都整批失败，且失败发生在任一 reader 调用之前。
    """
    batch = await prepare_connection_batch_plan(
        selections,
        definition=definition,
        reader_for=reader_for,
        prepare_one=prepare_one,
    )
    return batch.specs, batch.warnings


@dataclass(slots=True)
class PreparedConnectionBatch:
    specs: list[McpServerSpec]
    warnings: list[str]
    selections: list[McpSelection]
    decisions: list[mcp_routing.RouteDecision]


async def prepare_connection_batch_plan(
    selections: list[McpSelection],
    *,
    definition: AgentDefinition,
    reader_for: Callable[[McpSelection], PrepareReader],
    prepare_one: PrepareOne = prepare_native,
    sse_bridge_enabled: bool = False,
    bridge_context: Any = None,
) -> PreparedConnectionBatch:
    """批处理并保留每项的路径决策（供准备阶段创建受管桥租约 / 内核侧规格）。"""
    _validate_unique_slugs(selections)
    kept, warnings, decisions = _route_selections(
        definition,
        selections,
        sse_bridge_enabled=sse_bridge_enabled,
        bridge_context=bridge_context,
    )
    specs: list[McpServerSpec] = []
    for item in kept:
        reader = reader_for(item)
        spec = await prepare_one(item, reader)
        if spec is None:
            raise McpError(f"「{item.name}」没有准备好连接", status_code=502)
        check_prepared_spec(item, spec)
        specs.append(spec)
    return PreparedConnectionBatch(
        specs=specs,
        warnings=warnings,
        selections=kept,
        decisions=decisions,
    )


__all__ = [
    "AUTH_IDENTITY",
    "AUTH_NONE",
    "AUTH_SHARED",
    "KNOWN_AUTH_MODES",
    "McpScenario",
    "McpScope",
    "McpSelection",
    "build_scope",
    "check_prepared_spec",
    "check_selections",
    "prepare_connections",
    "prepare_connection_batch",
    "prepare_connection_batch_plan",
    "PreparedConnectionBatch",
    "prepare_native",
    "resolve_bindings",
]
