"""MCP 的**独立身份**与它的凭据。

「服务 / 身份 / 凭据 / 绑定」四者分离（见《工程实施手册》§0.4）：

* **服务**（``mcp_servers``）：连接方式 —— 地址、传输方式、共享材料；
* **身份**（``mcp_identities``）：这台服务上的**哪一个主体**；
* **凭据**（``mcp_identity_credentials``）：用哪一把钥匙证明自己，同时只有一枚生效；
* **绑定**（``agent_mcp_servers.identity_id``）：哪个智能体用哪个身份。

本模块只做运行层的**内部操作**：按归属限定地读写身份与凭据、校验输入、
以及「先核验、后落库」的创建流程。它**不接 API、不发网络请求**（核验器由调用方
注入，真实核验在 T12 接上）、**不提交事务**（提交由入口统一做）。

关键约定：

* ``owner_id`` **没有默认值**：调用方必须显式传入，不允许「忘了传就当不限归属」。
* 归属比较用**显式**语义：``None``（鉴权关闭的老库行）只与 ``None`` 相等，
  绝不把 ``None`` 解释成「不加过滤」。
* 身份行**不保存秘密**：密钥只在凭据行里密文保存；列表与详情**不解密**，
  凭据一律用固定掩码展示。
* 外部核验发生在**写事务之前**：先读端点与版本快照 → 结束读事务 → 做网络操作 →
  在写事务里重新限定归属、服务、版本与可用性。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol, Sequence

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..builtin_mcp import builtin_by_key
from ..models import AgentMcpServer, McpIdentity, McpIdentityCredential, McpServer
from ..security import decrypt, encrypt
from .mcp_common import (
    CREDENTIAL_MASK,
    McpError,
    normalize_declared_endpoint,
    normalize_endpoint,
    normalize_expiry,
    normalize_name,
    normalize_secret,
    owner_key,
)

logger = logging.getLogger("coda")

#: 身份状态（按优先级取第一个命中的）。
STATE_ENDPOINT_CHANGED = "endpoint_changed"
STATE_DISABLED = "disabled"
STATE_NEEDS_KEY = "needs_key"
STATE_UNVERIFIED = "unverified"
STATE_READY = "ready"

#: 凭据状态。
CREDENTIAL_ACTIVE = "active"
CREDENTIAL_STANDBY = "standby"
CREDENTIAL_RETIRED = "retired"


@dataclass(frozen=True, slots=True)
class IdentityProject:
    """一次核验里看到的**只读**项目摘要（只用于本次响应，不落库）。"""

    id: str
    name: str
    visibility: str
    access: str

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "name": self.name,
            "visibility": self.visibility,
            "access": self.access,
        }


@dataclass(frozen=True, slots=True)
class IdentityProof:
    """一次核验的结论：**只在后端生成**。

    * ``instance_key``：被核验的服务实例（规范化 origin）；
    * ``subject_key``：外部主体标识（例如私有项目 id）；
    * ``endpoint_revision``：核验时服务的服务版本；
    * ``verified_at``：核验时间；
    * ``projects``：本次看到的项目摘要（**不落库**：不存笔记，也不存授权清单）。
    """

    instance_key: str
    subject_key: str
    endpoint_revision: int
    verified_at: datetime
    projects: tuple[IdentityProject, ...] = ()


class IdentityVerifier(Protocol):
    """核验器：拿「可信端点 + 临时秘密」换一个主体依据。

    实现必须只发**一次**请求、只认**一个**主体，并在失败时抛
    :class:`~app.runtime.mcp_common.McpError`（消息面向用户）。
    """

    async def __call__(
        self,
        *,
        endpoint: str,
        secret: str,
        instance_key: str,
        endpoint_revision: int,
    ) -> IdentityProof: ...


def _memora_verifier() -> IdentityVerifier:
    """Memora 的项目列表核验器。

    **延迟导入**：核验器与本模块共用 :class:`IdentityProof` / :class:`IdentityProject`，
    模块顶部互相 import 会成环。这里只依赖函数调用时机，不在导入期建立依赖。
    """
    from .memora_verifier import MemoraProjectsVerifier

    return MemoraProjectsVerifier()


#: 只读工厂表：内置服务在这里**显式**声明核验方式，不接受运行时覆盖、环境开关、
#: 数据库里的模块路径 —— 数据库只存稳定标识，认不出来的标识一律拒绝操作。
_VERIFIERS: Mapping[str, Callable[[], IdentityVerifier]] = MappingProxyType(
    {"memora_projects": _memora_verifier}
)


def _verification_kind(server: McpServer) -> str:
    """未声明核验的手建服务才可以只录入首枚本地凭据。"""
    schema = server.auth_schema if isinstance(server.auth_schema, dict) else {}
    return str(schema.get("verification") or "").strip()


def verifier_for(server: McpServer) -> IdentityVerifier | None:
    """查找核验器；声明需要核验但工厂缺失时拒绝操作。"""
    kind = _verification_kind(server)
    if not kind:
        return None
    factory = _VERIFIERS.get(kind)
    if factory is None:
        raise McpError("这个服务需要核验外部身份，但当前没有可用的核验方式")
    return factory()


# --- 归属与载入 ---------------------------------------------------------------


async def _load_server(
    session: AsyncSession, owner_id: str | None, server_id: str
) -> McpServer:
    """按归属取一个 MCP 服务；不在归属内一律 404（不泄露「存在但无权」）。"""
    server = await session.get(McpServer, server_id)
    if server is None or server.deleted_at is not None:
        raise McpError("MCP 服务不存在", status_code=404)
    if owner_key(server.owner_id) != owner_key(owner_id):
        raise McpError("MCP 服务不存在", status_code=404)
    return server


async def load_identity(
    session: AsyncSession,
    owner_id: str | None,
    server_id: str,
    identity_id: str,
) -> McpIdentity:
    """按「用户 + 服务 + 身份」三重限定取一个身份。

    停用（``enabled=False``）的身份**仍然可以查看与清理**，因此这里只排除软删除。
    任何一项对不上都返回 404，且不透露别人的名称与占用信息。
    """
    await _load_server(session, owner_id, server_id)
    identity = await session.get(McpIdentity, identity_id)
    if identity is None or identity.deleted_at is not None:
        raise McpError("身份不存在", status_code=404)
    if identity.mcp_server_id != server_id:
        raise McpError("身份不存在", status_code=404)
    if owner_key(identity.owner_id) != owner_key(owner_id):
        raise McpError("身份不存在", status_code=404)
    return identity


async def load_credential(
    session: AsyncSession, identity: McpIdentity, credential_id: str
) -> McpIdentityCredential:
    """取一枚凭据，并核对它确实属于这个身份。"""
    credential = await session.get(McpIdentityCredential, credential_id)
    if credential is None:
        raise McpError("凭据不存在", status_code=404)
    if credential.identity_id != identity.id:
        raise McpError("凭据不存在", status_code=404)
    return credential


async def _end_read_transaction(session: AsyncSession) -> None:
    """结束只读事务。

    外部核验要在网络请求前**释放读快照**：否则核验期间服务被换址 / 停用，
    后面那次「复核」读到的还是旧快照。当前没有未提交写入时才回滚。
    """
    if session.new or session.dirty or session.deleted:
        return
    await session.rollback()


# --- 读模型 -------------------------------------------------------------------


def credential_view(credential: McpIdentityCredential) -> dict[str, Any]:
    """凭据的对外投影：**固定掩码**，绝不为展示解密。"""
    return {
        "id": credential.id,
        "label": credential.label,
        "mask": CREDENTIAL_MASK,
        "status": credential.status,
        "expires_at": credential.expires_at,
        "verified_at": credential.verified_at,
        "created_at": credential.created_at,
        "retired_at": credential.retired_at,
    }


def identity_state(
    identity: McpIdentity,
    server: McpServer,
    *,
    active: McpIdentityCredential | None,
    credentials: Sequence[McpIdentityCredential] = (),
) -> str:
    """身份的状态（按优先级）。

    ``endpoint_changed``：服务换过地址，当前身份手上的钥匙是旧地址核验的；
    ``disabled``：身份被停用；``needs_key``：没有可用的当前钥匙；
    ``unverified``：没有核验过主体（普通手建服务）；``ready``：一切就绪。

    ``credentials`` 用于「所有凭据都已退役」的情形：此时按**最后一枚**凭据的
    ``verified_revision`` 判断是否因换址失效。
    """
    revisions = [credential.verified_revision for credential in credentials]
    if active is not None:
        revisions.append(active.verified_revision)
    latest = max(revisions) if revisions else None
    if latest is not None and latest != int(server.endpoint_revision or 1):
        return STATE_ENDPOINT_CHANGED
    if not identity.enabled:
        return STATE_DISABLED
    if active is None:
        return STATE_NEEDS_KEY
    return STATE_UNVERIFIED if not identity.subject_key else STATE_READY


async def list_identities(
    session: AsyncSession, owner_id: str | None, server_id: str
) -> list[McpIdentity]:
    """列出某个服务下的身份（按归属限定，按创建顺序）。"""
    await _load_server(session, owner_id, server_id)
    statement = (
        select(McpIdentity)
        .where(
            McpIdentity.mcp_server_id == server_id,
            McpIdentity.deleted_at.is_(None),
        )
        .order_by(McpIdentity.created_at, McpIdentity.id)
    )
    if owner_id is None:
        statement = statement.where(McpIdentity.owner_id.is_(None))
    else:
        statement = statement.where(McpIdentity.owner_id == owner_id)
    return list((await session.execute(statement)).scalars().all())


async def list_credentials(
    session: AsyncSession, identity: McpIdentity
) -> list[McpIdentityCredential]:
    """列出某个身份下的凭据（新→旧）。"""
    statement = (
        select(McpIdentityCredential)
        .where(McpIdentityCredential.identity_id == identity.id)
        .order_by(McpIdentityCredential.created_at.desc(), McpIdentityCredential.id)
    )
    return list((await session.execute(statement)).scalars().all())


async def active_credential(
    session: AsyncSession, identity: McpIdentity
) -> McpIdentityCredential | None:
    """取身份当前生效的那枚凭据（没有就是 ``None``）。"""
    statement = select(McpIdentityCredential).where(
        McpIdentityCredential.identity_id == identity.id,
        McpIdentityCredential.status == CREDENTIAL_ACTIVE,
    )
    return (await session.execute(statement)).scalars().first()


async def identity_bindings(
    session: AsyncSession, identity: McpIdentity
) -> list[AgentMcpServer]:
    """占用这个身份的分配行（**含已软删的智能体**）。"""
    statement = select(AgentMcpServer).where(
        AgentMcpServer.identity_id == identity.id
    )
    return list((await session.execute(statement)).scalars().all())


# --- 输入校验 -----------------------------------------------------------------


def _validate_token(token: object) -> str:
    return normalize_secret(token)


async def _guard_endpoint(
    session: AsyncSession, owner_id: str | None, server_id: str, revision: int
) -> None:
    """外部核验结束后才取得 SQLite 写锁，同时确认端点未被换址、停用或删除。"""
    result = await session.execute(
        update(McpServer)
        .where(
            McpServer.id == server_id,
            McpServer.owner_id == owner_id,
            McpServer.deleted_at.is_(None),
            McpServer.enabled.is_(True),
            McpServer.auth_mode == "identity",
            McpServer.endpoint_revision == revision,
        )
        .values(endpoint_revision=revision)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        raise McpError("服务地址或状态已变更，请刷新后重试", status_code=409)


async def _ensure_endpoint_current(
    session: AsyncSession, identity: McpIdentity, server: McpServer
) -> None:
    """即使凭据已全部退役，也不能把旧身份转接到新地址。"""
    credentials = await list_credentials(session, identity)
    if any(item.verified_revision != server.endpoint_revision for item in credentials):
        raise McpError("服务地址已变更，请解绑旧身份并在新地址重新创建", status_code=409)


def _ensure_identity_service(server: McpServer) -> None:
    """只有「启用、端点已配置」的 identity 服务能接受新凭据。"""
    if server.auth_mode != "identity":
        raise McpError("这个 MCP 服务不是独立身份服务", status_code=422)
    if not server.enabled:
        raise McpError("这个 MCP 服务已停用，请先启用再添加身份", status_code=409)
    if not (server.url or "").strip():
        raise McpError("请先给这个 MCP 服务填写地址", status_code=409)


def _endpoint_rule(server: McpServer) -> tuple[str, str, str]:
    """取内置声明里的路径约定（普通服务没有限制）。"""
    preset = builtin_by_key(server.builtin_key) if server.builtin_key else None
    if preset is None:
        return "", "", ""
    return preset.endpoint_path, preset.endpoint_hint, preset.name


# --- 创建 ---------------------------------------------------------------------


async def create_identity(
    session: AsyncSession,
    *,
    owner_id: str | None,
    server_id: str,
    expected_endpoint_revision: int,
    name: str,
    label: str,
    token: str,
    expires_at: datetime | None = None,
    verifier: IdentityVerifier | None = None,
) -> McpIdentity:
    """建一个身份并录入它的**第一枚**凭据。

    顺序（很重要）：

    1. 输入与服务检查（先做完，非法输入不该碰数据库）；
    2. 读取端点与版本快照，**结束读事务**；
    3. 外部核验（网络操作在写事务之外）；
    4. 在写事务里重新限定归属、服务、版本与可用性；
    5. 新增身份 → flush；新增 active 凭据 → flush。

    本函数**不提交**：提交由入口统一做。唯一约束冲突在这里映射成 409
    （先回滚，错误消息里不带任何 SQL 参数）。
    """
    identity_name = normalize_name(name, label="身份名称", max_length=120)
    credential_label = normalize_name(label, label="凭据标签", max_length=80)
    secret = _validate_token(token)
    expiry = normalize_expiry(expires_at)
    if expiry is not None and expiry <= datetime.now(timezone.utc):
        raise McpError("过期时间必须晚于当前时间", status_code=422)

    server = await _load_server(session, owner_id, server_id)
    _ensure_identity_service(server)
    snapshot_revision = int(server.endpoint_revision or 1)
    if snapshot_revision != int(expected_endpoint_revision):
        # 旧页面提交的令牌不能落到新地址：在核验之前就拒绝，避免把秘密发给新端点。
        raise McpError("服务地址已变更，请刷新后重新填写令牌", status_code=409)
    endpoint, instance_key = normalize_endpoint(server.url)
    requires_verification = bool(_verification_kind(server))

    # --- 快照：核验前记下服务版本 ---
    await _end_read_transaction(session)

    # --- 外部核验（写事务之外）---
    proof: IdentityProof | None = None
    if verifier is not None:
        proof = await _verify_secret(
            verifier=verifier,
            endpoint=endpoint,
            secret=secret,
            instance_key=instance_key,
            endpoint_revision=snapshot_revision,
        )
    elif requires_verification:
        # 声明了必须核验却没有核验器：直接失败，不建「未核实」的身份。
        raise McpError(
            "这个服务需要核验外部身份，但当前没有可用的核验方式", status_code=422
        )

    # --- 写事务：重新限定归属 / 服务 / 版本 / 可用性 ---
    await _guard_endpoint(session, owner_id, server_id, snapshot_revision)
    server = await _load_server(session, owner_id, server_id)
    _ensure_identity_service(server)
    if int(server.endpoint_revision or 1) != snapshot_revision:
        raise McpError("服务地址已变更，请重新提交", status_code=409)
    if proof is not None and proof.instance_key:
        _, current_instance = normalize_endpoint(server.url)
        if current_instance != instance_key:
            raise McpError("服务地址已变更，请重新提交", status_code=409)

    now = datetime.now(timezone.utc)
    identity = McpIdentity(
        owner_id=owner_id,
        mcp_server_id=server_id,
        name=identity_name,
        instance_key=instance_key,
        subject_key=proof.subject_key if proof is not None else None,
        enabled=True,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(identity)
    try:
        await session.flush()
        credential = McpIdentityCredential(
            identity_id=identity.id,
            label=credential_label,
            secret_encrypted=encrypt(secret),
            status=CREDENTIAL_ACTIVE,
            expires_at=expiry,
            verified_revision=snapshot_revision,
            verified_at=proof.verified_at if proof is not None else None,
            created_at=now,
        )
        session.add(credential)
        await session.flush()
    except IntegrityError as exc:
        if "uq_mcp_verified_subject" not in str(exc.orig):
            raise
        # 唯一约束冲突（同一服务实例上的同一主体已经有身份了）：
        # 回滚后用一句安全的中文映射成 409，不把 SQL 参数带给用户。
        await session.rollback()
        raise McpError(
            "这个服务上已经有一个同主体（同一个私有项目）的身份了", status_code=409
        ) from None
    return identity


# --- 更新与删除 ---------------------------------------------------------------


async def update_identity(
    session: AsyncSession,
    owner_id: str | None,
    server_id: str,
    identity_id: str,
    *,
    version: int,
    name: str | None = None,
    enabled: bool | None = None,
) -> McpIdentity:
    """改身份的名字或启用状态（**只允许这两项**）。

    条件更新保证「id + 归属 + 版本 + 未删除」命中一行；同一次操作只递增一次版本。
    """
    identity = await load_identity(session, owner_id, server_id, identity_id)
    if int(identity.version) != int(version):
        raise McpError("身份已被修改，请刷新后重试", status_code=409)
    if name is None and enabled is None:
        raise McpError("请指定身份名称或启用状态")
    if name is not None or enabled:
        server = await _load_server(session, owner_id, server_id)
        await _ensure_endpoint_current(session, identity, server)
    label = normalize_name(name, label="身份名称", max_length=120) if name is not None else None
    await _bump_identity_version(session, identity, version)
    if label is not None:
        identity.name = label
    if enabled is not None:
        identity.enabled = enabled
    await session.flush()
    return identity


async def delete_identity(
    session: AsyncSession,
    owner_id: str | None,
    server_id: str,
    identity_id: str,
    *,
    version: int,
) -> None:
    """软删一个身份。

    被任何智能体占用（含**已软删**的智能体）时返回 409：占用必须由本人显式解除，
    不能在删除时偷偷释放。没被占用时在同一事务里清空全部凭据密文、退役凭据。
    """
    identity = await load_identity(session, owner_id, server_id, identity_id)
    if int(identity.version) != int(version):
        raise McpError("身份已被修改，请刷新后重试", status_code=409)
    await _bump_identity_version(session, identity, version)
    bindings = await identity_bindings(session, identity)
    if bindings:
        raise McpError(
            "这个身份还被智能体占用，请先解除分配再删除", status_code=409
        )
    now = datetime.now(timezone.utc)
    for credential in await list_credentials(session, identity):
        credential.status = CREDENTIAL_RETIRED
        credential.secret_encrypted = None
        credential.retired_at = now
        session.add(credential)
    identity.deleted_at = now
    identity.updated_at = now
    session.add(identity)
    await session.flush()


# --- 多凭据生命周期 -----------------------------------------------------------


async def _verify_secret(
    *,
    verifier: IdentityVerifier | None,
    endpoint: str,
    secret: str,
    instance_key: str,
    endpoint_revision: int,
) -> IdentityProof:
    """校验外部主体与端点，核验器缺失时拒绝执行。

    核验器抛出的 :class:`McpError` 原样上抛：超时 / 5xx **不能**被当成
    「主体变了」，更不能因此删掉旧密钥。
    """
    if verifier is None:
        raise McpError("这个服务不支持核验外部身份")
    proof = await verifier(
        endpoint=endpoint,
        secret=secret,
        instance_key=instance_key,
        endpoint_revision=endpoint_revision,
    )
    if proof is None or not proof.subject_key or proof.subject_key != proof.subject_key.strip():
        raise McpError("核验没有确认外部身份", status_code=502)
    if proof.instance_key != instance_key or proof.endpoint_revision != endpoint_revision:
        raise McpError("核验结果与当前服务地址或版本不匹配，请刷新重试", status_code=409)
    return proof


async def add_credential(
    session: AsyncSession,
    *,
    owner_id: str | None,
    server_id: str,
    identity_id: str,
    version: int,
    label: str,
    token: str,
    expires_at: datetime | None = None,
    verifier: IdentityVerifier | None = None,
) -> McpIdentityCredential:
    """补录一枚凭据（同主体的新钥匙），状态为**待用**。

    前置条件：本人；服务与主体核验通过；身份已核验过外部主体。

    必须失败的情况：冒充别的主体、重复有效值、未核实的普通身份新增第二枚。
    """
    identity = await load_identity(session, owner_id, server_id, identity_id)
    server = await _load_server(session, owner_id, server_id)
    if int(identity.version) != int(version):
        raise McpError("身份已被修改，请刷新后重试", status_code=409)
    if not identity.enabled:
        raise McpError("这个身份已停用，请先启用再添加凭据", status_code=409)
    if not server.enabled:
        raise McpError("这个 MCP 服务已停用，请先启用再添加凭据", status_code=409)
    if not identity.subject_key:
        raise McpError(
            "这个身份还没有核验过外部主体，不能添加第二枚凭据", status_code=422
        )
    await _ensure_endpoint_current(session, identity, server)
    credential_label = normalize_name(label, label="凭据标签", max_length=80)
    secret = _validate_token(token)
    expiry = normalize_expiry(expires_at)
    if expiry is not None and expiry <= datetime.now(timezone.utc):
        raise McpError("过期时间必须晚于当前时间", status_code=422)

    endpoint, instance_key = normalize_endpoint(server.url)
    snapshot_revision = int(server.endpoint_revision or 1)
    # 结束读事务会让 ORM 对象过期：先把要用的值取成普通值。
    expected_subject = identity.subject_key
    await _end_read_transaction(session)

    proof = await _verify_secret(
        verifier=verifier,
        endpoint=endpoint,
        secret=secret,
        instance_key=instance_key,
        endpoint_revision=snapshot_revision,
    )
    if proof.subject_key != expected_subject:
        raise McpError("这枚凭据属于另一个主体，不能加到这个身份上", status_code=409)

    # 写事务：重新限定归属 / 服务 / 版本 / 端点版本。
    await _guard_endpoint(session, owner_id, server_id, snapshot_revision)
    identity = await load_identity(session, owner_id, server_id, identity_id)
    server = await _load_server(session, owner_id, server_id)
    if int(identity.version) != int(version):
        raise McpError("身份已被修改，请刷新后重试", status_code=409)
    if int(server.endpoint_revision or 1) != snapshot_revision:
        raise McpError("服务地址已变更，请重新提交", status_code=409)

    # 重复有效值：只在受控后端临时比较当前**未退役**的密文，不存明文索引。
    for existing in await list_credentials(session, identity):
        if existing.status == CREDENTIAL_RETIRED:
            continue
        if decrypt(existing.secret_encrypted) == secret:
            raise McpError("这枚凭据已经录入过了", status_code=409)

    now = datetime.now(timezone.utc)
    credential = McpIdentityCredential(
        identity_id=identity_id,
        label=credential_label,
        secret_encrypted=encrypt(secret),
        status=CREDENTIAL_STANDBY,
        expires_at=expiry,
        verified_revision=snapshot_revision,
        verified_at=proof.verified_at,
        created_at=now,
    )
    session.add(credential)
    await session.flush()
    await _bump_identity_version(session, identity, version)
    return credential


async def _bump_identity_version(
    session: AsyncSession, identity: McpIdentity, expected_version: int
) -> None:
    """条件递增身份版本：命中不到就是别人抢先改了 → 409。"""
    now = datetime.now(timezone.utc)
    result = await session.execute(
        update(McpIdentity)
        .where(
            McpIdentity.id == identity.id,
            McpIdentity.owner_id == identity.owner_id,
            McpIdentity.mcp_server_id == identity.mcp_server_id,
            McpIdentity.version == expected_version,
            McpIdentity.deleted_at.is_(None),
        )
        .values(version=expected_version + 1, updated_at=now)
    )
    if result.rowcount != 1:
        await session.rollback()
        raise McpError("身份已被修改，请刷新后重试", status_code=409)


async def current_credential(
    session: AsyncSession,
    identity: McpIdentity,
    *,
    server: McpServer | None = None,
) -> McpIdentityCredential:
    """取身份**当前生效**的那枚凭据。

    必须是：唯一一枚 active；身份启用；未过期；``verified_revision`` 与服务当前
    端点版本一致。任何一项不满足都明确失败 —— 这里**不返回备用值**，
    也不做「换个身份试试」。

    返回的是凭据元数据；解密只发生在真正的核验 / 原生准备步骤里。
    """
    if server is None:
        server = await session.get(McpServer, identity.mcp_server_id)
        if server is None:
            raise McpError("MCP 服务不存在", status_code=404)
    rows = (
        await session.execute(
            select(McpIdentityCredential).where(
                McpIdentityCredential.identity_id == identity.id,
                McpIdentityCredential.status == CREDENTIAL_ACTIVE,
            )
        )
    ).scalars().all()
    if not rows:
        raise McpError("这个身份当前没有可用的凭据（待换钥）", status_code=409)
    if len(rows) > 1:
        raise McpError("这个身份的凭据状态异常，请联系管理员", status_code=500)
    credential = rows[0]
    if not identity.enabled:
        raise McpError("这个身份已停用", status_code=409)
    if credential.retired_at is not None or credential.status == CREDENTIAL_RETIRED:
        raise McpError("这个身份当前没有可用的凭据（待换钥）", status_code=409)
    if credential.expires_at is not None and credential.expires_at <= datetime.now(timezone.utc):
        raise McpError("这个身份的凭据已过期（待换钥）", status_code=409)
    if int(credential.verified_revision) != int(server.endpoint_revision or 1):
        raise McpError("服务地址已变更，这个身份的凭据需要重新验证", status_code=409)
    return credential


async def activate_credential(
    session: AsyncSession,
    *,
    owner_id: str | None,
    server_id: str,
    identity_id: str,
    version: int,
    credential_id: str,
    verifier: IdentityVerifier | None = None,
) -> McpIdentity:
    """把一枚**待用**凭据切成当前生效的那一枚。

    前置条件：显式提交当前版本号；凭据未退役、未过期；解密成功；主体一致。
    提交后：原 active 转待用，新凭据转 active，身份版本 +1（只加一次）。

    激活当前已经生效的凭据时**直接返回当前结果**，不重复签发、不加版本。
    """
    identity = await load_identity(session, owner_id, server_id, identity_id)
    server = await _load_server(session, owner_id, server_id)
    if int(identity.version) != int(version):
        raise McpError("身份已被修改，请刷新后重试", status_code=409)
    credential = await load_credential(session, identity, credential_id)
    if credential.status == CREDENTIAL_RETIRED or credential.retired_at is not None:
        raise McpError("这枚凭据已经退役，不能激活", status_code=422)
    if credential.expires_at is not None and credential.expires_at <= datetime.now(timezone.utc):
        raise McpError("这枚凭据已过期，不能激活", status_code=422)
    _ensure_identity_service(server)
    if not identity.enabled:
        raise McpError("这个身份已停用，请先启用再激活凭据", status_code=409)
    if credential.verified_revision != server.endpoint_revision:
        raise McpError("服务地址已变更，请解绑旧身份并在新地址重新创建", status_code=409)
    if credential.status == CREDENTIAL_ACTIVE:
        return identity  # 无变化：直接返回当前结果

    if verifier is None or not identity.subject_key:
        raise McpError("这个服务不支持核验外部身份")
    endpoint, instance_key = normalize_endpoint(server.url)
    snapshot_revision = int(server.endpoint_revision or 1)
    secret = decrypt(credential.secret_encrypted)
    if not secret:
        raise McpError("这枚凭据无法解密，请重新录入", status_code=422)
    expected_subject = identity.subject_key
    await _end_read_transaction(session)

    proof = await _verify_secret(
        verifier=verifier,
        endpoint=endpoint,
        secret=secret,
        instance_key=instance_key,
        endpoint_revision=snapshot_revision,
    )
    if proof.subject_key != expected_subject:
        raise McpError("这枚凭据属于另一个主体，不能激活", status_code=409)

    # 写事务：条件更新保证「同一时刻只有一个赢家」。
    await _guard_endpoint(session, owner_id, server_id, snapshot_revision)
    identity = await load_identity(session, owner_id, server_id, identity_id)
    server = await _load_server(session, owner_id, server_id)
    if int(identity.version) != int(version):
        raise McpError("身份已被修改，请刷新后重试", status_code=409)
    if int(server.endpoint_revision or 1) != snapshot_revision:
        raise McpError("服务地址已变更，请重新提交", status_code=409)
    now = datetime.now(timezone.utc)
    try:
        # 先把旧的 active 降级（flush 后）再提升新的：两个动作同一事务。
        await session.execute(
            update(McpIdentityCredential)
            .where(
                McpIdentityCredential.identity_id == identity_id,
                McpIdentityCredential.status == CREDENTIAL_ACTIVE,
            )
            .values(status=CREDENTIAL_STANDBY)
        )
        await session.flush()
        promoted = await session.execute(
            update(McpIdentityCredential)
            .where(
                McpIdentityCredential.id == credential_id,
                McpIdentityCredential.identity_id == identity_id,
                McpIdentityCredential.status != CREDENTIAL_RETIRED,
            )
            .values(status=CREDENTIAL_ACTIVE)
        )
        if promoted.rowcount != 1:
            raise McpError("身份已被修改，请刷新后重试", status_code=409)
        await session.flush()
        await _bump_identity_version(session, identity, version)
    except McpError:
        await session.rollback()
        raise
    return await session.get(McpIdentity, identity_id)


async def retire_credential(
    session: AsyncSession,
    *,
    owner_id: str | None,
    server_id: str,
    identity_id: str,
    version: int,
    credential_id: str,
) -> McpIdentity:
    """停用（退役）一枚凭据：清密文、写退役时间。

    退役**当前生效**的那枚后，这个身份就没有可用钥匙了（状态变成「待换钥」）。
    这里**不会**自动挑另一枚顶上，也**不会**动别的身份的凭据。
    """
    identity = await load_identity(session, owner_id, server_id, identity_id)
    if int(identity.version) != int(version):
        raise McpError("身份已被修改，请刷新后重试", status_code=409)
    credential = await load_credential(session, identity, credential_id)
    if credential.status == CREDENTIAL_RETIRED:
        raise McpError("这枚凭据已经退役", status_code=409)
    now = datetime.now(timezone.utc)
    credential.status = CREDENTIAL_RETIRED
    credential.secret_encrypted = None
    credential.retired_at = now
    session.add(credential)
    await session.flush()
    await _bump_identity_version(session, identity, version)
    return await session.get(McpIdentity, identity_id)


async def verify_identity(
    session: AsyncSession,
    *,
    owner_id: str | None,
    server_id: str,
    identity_id: str,
    version: int,
    verifier: IdentityVerifier | None = None,
) -> tuple[McpIdentity, tuple[IdentityProject, ...]]:
    """显式重验：这个身份**当前那枚**凭据现在还是不是同一个主体。

    成功：更新核验时间与服务版本，身份版本 +1，返回身份与项目摘要。

    确认主体已经变了（当前钥匙指向了别的私有项目）：在一个短事务里按**原版本**
    停用身份、退役这枚凭据、清掉它的密文，版本只加一次；提交后返回 409。
    仅仅「重新启用」不能让错主体的凭据恢复。

    超时 / 5xx 原样上抛：**绝不**误删旧密钥。
    """
    identity = await load_identity(session, owner_id, server_id, identity_id)
    server = await _load_server(session, owner_id, server_id)
    if int(identity.version) != int(version):
        raise McpError("身份已被修改，请刷新后重试", status_code=409)
    credential = await current_credential(session, identity, server=server)
    if verifier is None or not identity.subject_key:
        raise McpError("这个服务不支持核验外部身份")
    _ensure_identity_service(server)
    endpoint, instance_key = normalize_endpoint(server.url)
    snapshot_revision = int(server.endpoint_revision or 1)
    secret = decrypt(credential.secret_encrypted)
    if not secret:
        raise McpError("这枚凭据无法解密，请重新录入", status_code=422)
    expected_subject = identity.subject_key
    credential_id = credential.id
    await _end_read_transaction(session)

    proof = await _verify_secret(
        verifier=verifier,
        endpoint=endpoint,
        secret=secret,
        instance_key=instance_key,
        endpoint_revision=snapshot_revision,
    )
    projects = tuple(proof.projects)

    now = datetime.now(timezone.utc)
    # 写事务：重新限定归属 / 服务 / 版本 / 端点版本。
    await _guard_endpoint(session, owner_id, server_id, snapshot_revision)
    identity = await load_identity(session, owner_id, server_id, identity_id)
    server = await _load_server(session, owner_id, server_id)
    if int(identity.version) != int(version):
        raise McpError("身份已被修改，请刷新后重试", status_code=409)
    if int(server.endpoint_revision or 1) != snapshot_revision:
        raise McpError("服务地址已变更，请重新提交", status_code=409)
    if proof.subject_key != expected_subject:
        # 主体变了：按原版本停用身份 + 退役这枚凭据 + 清密文，版本只加一次。
        try:
            await session.execute(
                update(McpIdentityCredential)
                .where(
                    McpIdentityCredential.id == credential_id,
                    McpIdentityCredential.identity_id == identity_id,
                )
                .values(
                    status=CREDENTIAL_RETIRED,
                    secret_encrypted=None,
                    retired_at=now,
                )
            )
            await session.flush()
            disabled = await session.execute(
                update(McpIdentity)
                .where(
                    McpIdentity.id == identity_id,
                    McpIdentity.owner_id == owner_id,
                    McpIdentity.mcp_server_id == server_id,
                    McpIdentity.version == version,
                    McpIdentity.deleted_at.is_(None),
                )
                .values(enabled=False, version=version + 1, updated_at=now)
            )
            if disabled.rowcount != 1:
                await session.rollback()
                raise McpError("身份已被修改，请刷新后重试", status_code=409)
            await session.flush()
        except McpError:
            await session.rollback()
            raise
        await session.commit()
        raise McpError(
            "核验发现这把钥匙已经指向了另一个主体，该身份已停用，请重新录入凭据",
            status_code=409,
        )

    credential.verified_at = proof.verified_at
    credential.verified_revision = snapshot_revision
    session.add(credential)
    await session.flush()
    await _bump_identity_version(session, identity, version)
    return await session.get(McpIdentity, identity_id), projects


async def change_endpoint(
    session: AsyncSession,
    *,
    owner_id: str | None,
    server_id: str,
    expected_endpoint_revision: int,
    url: str,
    confirm: bool = False,
) -> McpServer:
    """换一个服务地址。

    * 必须带上旧的端点版本，并**明确确认**；
    * 规范化结果与现在相同 → 不失效、不加版本；
    * 不同 → 同一事务里端点版本 +1，旧凭据据此失效。

    换址**不代表**笔记迁移，也**不会**把任何旧值发到新地址。
    """
    server = await _load_server(session, owner_id, server_id)
    if server.auth_mode != "identity":
        raise McpError("只有独立身份服务支持换址", status_code=422)
    if not confirm:
        raise McpError("换址需要明确确认", status_code=409)
    if int(server.endpoint_revision or 1) != int(expected_endpoint_revision):
        raise McpError("服务地址已被修改，请刷新后重试", status_code=409)
    path, hint, name = _endpoint_rule(server)
    normalized, _origin = normalize_declared_endpoint(
        url, path=path, hint=hint, name=name
    )
    current = (server.url or "").strip()
    if current:
        try:
            current, _ = normalize_endpoint(current)
        except McpError:
            pass
    if normalized == current:
        return server  # 规范化结果相同：不必失效
    result = await session.execute(
        update(McpServer)
        .where(
            McpServer.id == server_id,
            McpServer.owner_id == owner_id,
            McpServer.deleted_at.is_(None),
            McpServer.endpoint_revision == expected_endpoint_revision,
        )
        .values(
            url=normalized, endpoint_revision=expected_endpoint_revision + 1,
            updated_at=datetime.now(timezone.utc),
        )
    )
    if result.rowcount != 1:
        raise McpError("服务地址已被修改，请刷新后重试", status_code=409)
    return server


__all__ = [
    "CREDENTIAL_ACTIVE",
    "CREDENTIAL_RETIRED",
    "CREDENTIAL_STANDBY",
    "IdentityProof",
    "IdentityProject",
    "IdentityVerifier",
    "McpError",
    "STATE_DISABLED",
    "STATE_ENDPOINT_CHANGED",
    "STATE_NEEDS_KEY",
    "STATE_READY",
    "STATE_UNVERIFIED",
    "activate_credential",
    "active_credential",
    "add_credential",
    "change_endpoint",
    "create_identity",
    "credential_view",
    "current_credential",
    "delete_identity",
    "identity_bindings",
    "identity_state",
    "list_credentials",
    "list_identities",
    "load_credential",
    "load_identity",
    "retire_credential",
    "update_identity",
    "verify_identity",
]
