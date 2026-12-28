"""MCP 服务器：统一编目、智能体分配与运行时物化。

各内核已有的 MCP 配置由适配器的 :meth:`AgentDefinition.discover_mcp_servers` 只读扫描，
与用户在「MCP」页新建的**平台通用**服务器一起汇成统一目录（``mcp_servers`` 表）；
智能体能挂哪些只能通过 ``agent_mcp_servers`` 分配。运行时再由适配器声明「把分配到的
服务器写到哪」（:class:`~app.agents.mcp.McpMount`），框架按声明写进该对话的隔离目录。

密钥（``env`` / ``headers`` 的值）只经 :mod:`app.security` 加密保存：接口永远只回键名与
掩码，明文只存在于「解密后注入适配器」的那一瞬间，不得进日志、事件或对话记录。
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import knowledge_base
from ..agents import AgentContext, AgentDefinition, Runtime, all_agents
from ..agents.base import McpBridgeContext
from ..agents.mcp import (
    MCP_TRANSPORTS,
    PLATFORM_SOURCE,
    TASK_CARD_MCP_SLUG,
    McpMount,
    McpServerSpec,
    safe_slug,
)
from ..auth import issue_pat, pat_hash
from ..credentials import mcp_secret_values
from ..db import SessionLocal
from ..builtin_mcp import (
    BUILTIN_SERVERS,
    MANAGED_PLATFORM_TOKEN,
    MANAGED_PUBLIC_BASE_URL,
    TASK_CARD_SCRIPT,
    BuiltinServer,
    builtin_by_key,
)
from ..models import (
    AgentMcpServer,
    AgentProfile,
    McpIdentity,
    McpIdentityCredential,
    McpServer,
    User,
)
from ..security import decrypt, encrypt, mask
from ..settings import get_settings
from . import agent_memory, memory_settings
from .isolation import ensure_home, home_for, note_fresh_home, safe_relative
#: 异常类只有一份：定义在 :mod:`app.runtime.mcp_common`（门面与身份逻辑共用），
#: 这里重新导出，`from app.runtime.mcp import McpError` 照旧可用。
from .mcp_common import (
    Binding,
    McpError,
    normalize_declared_endpoint,
    normalize_endpoint,
    owner_key,
)
from . import mcp_routing
from . import mcp_secrets
from .mcp_execution import (
    AUTH_IDENTITY, AUTH_NONE, AUTH_SHARED,
    estimate_memory_notice,
    memory_turn_for_metadata,
    memory_turn_from_selections,
    McpScenario, McpScope, McpSelection, PrepareOne, PrepareReader, prepare_connections,
    prepare_connection_batch_plan, prepare_native, resolve_bindings,
)

logger = logging.getLogger("coda")

#: 任务进度卡的内部 server 标识：固定 slug，前端据此过滤工具轨迹。
#: 目录里的展示项（``BuiltinServer.assignable=False``）也用这个 slug，但只展示、
#: 不参与分配；真实运行配置由 ``prepare_mcp_home`` 按轮追加。
#: 常量来自 ``agents/mcp.py``（适配器预允许权限时也要用），避免三处字面量漂移。
INTERNAL_TASK_CARD_SLUG = TASK_CARD_MCP_SLUG

#: MCP 来源的中文标签
SOURCE_LABELS = {
    PLATFORM_SOURCE: "平台新建",
    "user": "内核配置",
}

#: 环境变量名与请求头名要能直接写进内核配置，否则内核读不到。
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_HEADER_KEY = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$")


# --- 密钥 -------------------------------------------------------------------


def _encrypt_pairs(pairs: Mapping[str, str] | None) -> dict[str, str]:
    return {str(key): encrypt(str(value)) or "" for key, value in (pairs or {}).items()}


def _decrypt_pairs(raw: Any) -> dict[str, str]:
    """解开「键 → 密文」；解不开或空值的键直接跳过（绝不抛错中断一次运行）。"""
    out: dict[str, str] = {}
    if not isinstance(raw, Mapping):
        return out
    for key, value in raw.items():
        plain = decrypt(str(value) if value else None)
        if plain:
            out[str(key)] = plain
    return out


def mask_pairs(raw: Any) -> dict[str, str | None]:
    """给界面的只读视图：键名照旧，值只给掩码。"""
    return {str(key): mask(decrypt(str(value) if value else None)) for key, value in (raw or {}).items()}


def _clean_pairs(raw: Any, *, kind: str) -> dict[str, str]:
    """校验并规整 ``env`` / ``headers`` 的键（值原样保留）。"""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, Mapping):
        raise McpError(f"{'环境变量' if kind == 'env' else '请求头'}必须是「名字 → 值」的键值对")
    pattern = _ENV_KEY if kind == "env" else _HEADER_KEY
    cleaned: dict[str, str] = {}
    for key, value in raw.items():
        name = str(key).strip()
        if not pattern.match(name):
            hint = (
                "环境变量名只能是字母、数字与下划线，且以字母或下划线开头（例如 API_KEY）"
                if kind == "env"
                else "请求头名只能由字母、数字与 !#$%&'*+.^_`|~- 组成（例如 Authorization）"
            )
            raise McpError(f"{'环境变量' if kind == 'env' else '请求头'}名不合法：{hint}")
        cleaned[name] = str(value)
    return cleaned


def _merge_pairs(
    stored: Any, incoming: Mapping[str, str], *, kind: str
) -> dict[str, str]:
    """把界面提交的键值对合并进已存的那份：留空的已有键保持原值，没列出的键删除。"""
    current = _decrypt_pairs(stored)
    cleaned = _clean_pairs(incoming, kind=kind)
    merged: dict[str, str] = {}
    for key, value in cleaned.items():
        text = str(value)
        if text:
            merged[key] = text
        elif key in current:
            merged[key] = current[key]
    return merged


# --- 校验 -------------------------------------------------------------------


def _normalize_transport(raw: Any) -> str:
    value = str(raw or "stdio").strip().lower()
    if value not in MCP_TRANSPORTS:
        raise McpError(f"传输方式「{raw}」不支持：只能是 stdio、http 或 sse")
    return value


def _normalize_connection(transport: str, command: Any, url: Any) -> tuple[str | None, str | None]:
    command = str(command).strip() if command else None
    url = str(url).strip() if url else None
    if transport == "stdio":
        if not command:
            raise McpError("stdio 传输必须填写启动命令（例如 npx）")
        return command, None
    if not url:
        raise McpError("http / sse 传输必须填写服务器地址")
    if not url.startswith(("http://", "https://")):
        raise McpError("服务器地址必须以 http:// 或 https:// 开头")
    return None, url


def _ensure_auth_mode_shape(
    auth_mode: str,
    *,
    transport: str,
    command: Any,
    args: Any,
    env: Any,
    headers: Any,
    url: Any,
) -> None:
    """按认证模式校验「服务行」本身。

    * ``identity``：只开放 **HTTP + Bearer**。服务行不接受 env / headers /
      command / args —— 凭据一律在「MCP」页按身份单独录入；
    * ``none``：不配置任何鉴权材料；
    * ``shared``：沿用升级前的形态（env / headers 都收）。
    """
    if auth_mode == AUTH_IDENTITY:
        if transport != "http":
            raise McpError("独立身份服务目前只支持 HTTP 传输", status_code=422)
        if command or args:
            raise McpError("独立身份服务不接受启动命令", status_code=422)
        if env:
            raise McpError(
                "独立身份服务不接受环境变量：凭据请在「MCP」页按身份单独录入",
                status_code=422,
            )
        if headers:
            raise McpError(
                "独立身份服务不接受请求头：凭据请在「MCP」页按身份单独录入",
                status_code=422,
            )
        if not str(url or "").strip():
            raise McpError("独立身份服务需要填写服务器地址", status_code=422)
    elif auth_mode == AUTH_NONE:
        if env or headers:
            raise McpError("无鉴权服务不能配置环境变量或请求头", status_code=422)


def _auth_schema_for(auth_mode: str) -> dict[str, Any]:
    """服务端生成认证形状：请求方不得自定。"""
    if auth_mode == AUTH_IDENTITY:
        return {"kind": "http_bearer"}
    if auth_mode == AUTH_NONE:
        return {"kind": "none"}
    return {}


async def _slug_conflict(
    session: AsyncSession, slug: str, *, keep_id: str | None = None, owner_id: str | None = None
) -> bool:
    """平台通用服务器之间不允许标识重名（重名写进内核配置会互相覆盖）。

    多用户下重名检查在「同一用户」范围内：不同用户各自叫 ``github`` 的服务器互不冲突。
    """
    statement = select(McpServer.id).where(
        McpServer.type_id.is_(None),
        McpServer.slug == slug,
        McpServer.deleted_at.is_(None),
    )
    if owner_id is not None:
        statement = statement.where(McpServer.owner_id == owner_id)
    for (mcp_id,) in (await session.execute(statement)).all():
        if mcp_id != keep_id:
            return True
    return False


# --- 编目 -------------------------------------------------------------------


# --- 内置服务器播种 ---------------------------------------------------------


async def _builtin_row(
    session: AsyncSession, owner_id: str | None, key: str
) -> McpServer | None:
    """取某个用户名下的内置服务器（软删除的不算）。"""
    statement = select(McpServer).where(
        McpServer.builtin_key == key,
        McpServer.deleted_at.is_(None),
    )
    if owner_id is None:
        statement = statement.where(McpServer.owner_id.is_(None))
    else:
        statement = statement.where(McpServer.owner_id == owner_id)
    return (await session.execute(statement)).scalars().first()


async def _builtin_slug(session: AsyncSession, base: str, owner_id: str | None) -> str:
    """给内置服务器挑一个不冲突的标识（用户可能已经建过同名服务器）。"""
    candidate = base
    index = 1
    while await _slug_conflict(session, candidate, owner_id=owner_id):
        index += 1
        candidate = f"{base}-{index}"
    return candidate


async def _managed_env(
    session: AsyncSession,
    preset: BuiltinServer,
    owner_id: str | None,
    existing_env: Mapping[str, str],
    token_cache: dict[str, str],
) -> tuple[dict[str, str], set[str]]:
    """按声明算出平台托管参数的当前值。

    哪些参数由平台托管、取什么值，全部来自 :attr:`BuiltinParam.managed_source`；
    框架层不认识具体的内置服务器，也不硬编码参数名。地址只在缺失时按部署配置补上；
    令牌只在「配置里没有 / 已不属于该用户」时签发一份新的，已有且仍有效的值原样保留
    （包括用户手工换成的自己的 PAT）。令牌只存哈希，明文只写进这份加密配置。

    返回 ``(要写入的参数值, 本次新签发的令牌参数键)``：后者只是给调用方报个数
    （「确实补发过令牌」），地址这类托管参数不算在内。

    ``token_cache`` 是**这一轮结算**里该用户当前生效的明文令牌：同一个用户的多个
    内置服务器共用一份平台令牌（哈希只存一列），谁先签发谁说了算，后面的直接复用 ——
    否则第二个服务器签发新令牌会顶掉哈希，把第一个服务器那份作废。
    """
    values: dict[str, str] = {}
    issued: set[str] = set()
    user: User | None = None
    issued_token: str | None = None
    for param in preset.params:
        if not param.managed:
            continue
        if param.managed_source == MANAGED_PUBLIC_BASE_URL:
            if not (existing_env.get(param.key) or "").strip():
                values[param.key] = get_settings().public_base_url_value
            continue
        if param.managed_source != MANAGED_PLATFORM_TOKEN:
            continue
        if owner_id is None:
            # 鉴权关闭：没有用户可归属，令牌留空；脚本会给出可操作的提示。
            continue
        if issued_token is not None:
            # 同一个服务器声明了多个令牌参数时共用一份平台令牌，别互相覆盖。
            values[param.key] = issued_token
            continue
        if user is None:
            user = await session.get(User, owner_id)
        if user is None:
            continue
        token = (existing_env.get(param.key) or "").strip()
        # 已有令牌仍属于这个用户（平台专用令牌，或用户手工换成的自己的 PAT）就保留。
        if token and pat_hash(token) in (user.builtin_mcp_pat_hash, user.pat_hash):
            issued_token = token
            token_cache.setdefault(owner_id, token)
            continue
        # 这一轮里已经给这个用户签发过令牌了：直接复用，别再签一份把哈希顶掉。
        cached = token_cache.get(owner_id)
        if cached:
            issued_token = cached
            values[param.key] = cached
            continue
        raw, digest = issue_pat()
        user.builtin_mcp_pat_hash = digest
        user.builtin_mcp_pat_issued_at = datetime.now(timezone.utc)
        user.updated_at = user.builtin_mcp_pat_issued_at
        session.add(user)
        values[param.key] = raw
        issued.add(param.key)
        issued_token = raw
        token_cache[owner_id] = raw
    return values, issued


async def _settle_builtin(
    session: AsyncSession,
    preset: BuiltinServer,
    owner_id: str | None,
    row: McpServer,
    token_cache: dict[str, str] | None = None,
) -> tuple[bool, int]:
    """结算一条内置服务器：重算平台托管参数并写回加密配置。

    返回 ``(这一行有没有改动, 本次补发了几份令牌)``。不自己提交 —— 提交时机由调用方
    决定（播种是批量提交；凭据联动是跟着用户的变更一起提交）。
    """
    cache = token_cache if token_cache is not None else {}
    existing_env = _decrypt_pairs(row.env_encrypted)
    managed, issued = await _managed_env(session, preset, owner_id, existing_env, cache)
    raw_env = dict(row.env_encrypted or {})
    changed = False
    # 用户没填过的参数先落成默认值（界面能看到要填哪些项）。
    for key, default in preset.env_defaults().items():
        if key not in raw_env:
            raw_env[key] = encrypt(default) or ""
            changed = True
    # 平台托管的参数由平台说了算，覆盖默认值。
    for key, value in managed.items():
        if value and value != existing_env.get(key):
            raw_env[key] = encrypt(value) or ""
            changed = True
    if raw_env != dict(row.env_encrypted or {}):
        row.env_encrypted = raw_env
        row.updated_at = datetime.now(timezone.utc)
        session.add(row)
        changed = True
    return changed, len(issued)


def _builtin_script_note(preset: BuiltinServer) -> str | None:
    """内置脚本缺失时给界面的提示；正常返回 ``None``。

    内置 MCP 的 ``command`` / ``args`` 由平台维护，脚本必须随安装包落在
    ``<版本目录>/scripts/mcp``。桌面端曾经漏打这一层：界面显示「可用」，真正
    spawn 时才因 ``ENOENT`` 失败。把缺失写进 ``note``，用户至少能一眼看到
    「是安装包不完整」，而不是在对话里猜 MCP 为什么不干活。

    只有 **stdio 形态**的内置项才依赖随包脚本；HTTP 形态（例如 Memora）没有脚本，
    它的「待配置」是用户还没填地址，不是安装包问题。
    """
    if not preset.is_stdio or preset.script is None:
        return None
    if preset.script.is_file():
        return None
    return (
        f"内置脚本缺失：{preset.script}；当前安装包不完整，"
        "请升级或重装桌面端（安装包需包含 scripts/mcp）"
    )


def _builtin_auth_schema(preset: BuiltinServer) -> dict[str, Any]:
    """按声明导出这条内置服务的认证形状（含主体核验方式）。

    形状仍由**服务端**生成：请求方不能自定 ``auth_schema``，核验方式只认声明里的
    稳定标识（后端据此查代码里写死的核验函数，不从数据库动态导入模块）。
    """
    schema = _auth_schema_for(preset.auth_mode)
    if preset.verification_kind:
        schema = {**schema, "verification": preset.verification_kind}
    return schema


async def ensure_builtin_servers(session: AsyncSession, owner_id: str | None) -> int:
    """确保某个用户名下有全部内置 MCP 服务器；返回本次新建的条数。

    幂等：已存在的那条只刷新「平台维护的连接方式」与新增的参数键，用户填过的参数值
    原样保留。因此版本升级（脚本路径 / 解释器变化）后调用一次就能对齐。
    """
    created = 0
    changed = False
    # 这一轮里每个用户当前生效的平台令牌（哈希只存一列，多个服务器共用一份）。
    token_cache: dict[str, str] = {}
    for preset in BUILTIN_SERVERS:
        row = await _builtin_row(session, owner_id, preset.key)
        if row is None:
            now = datetime.now(timezone.utc)
            is_stdio = preset.is_stdio
            row = McpServer(
                id=f"mcp-{os.urandom(8).hex()}",
                name=preset.name,
                slug=await _builtin_slug(session, preset.slug, owner_id),
                description=preset.description,
                type_id=None,
                source_kind=PLATFORM_SOURCE,
                transport=preset.transport,
                command=preset.command,
                args=list(preset.args),
                # 托管参数与业务参数都由下面的结算补齐：这里先留空，避免两处默认值打架。
                env_encrypted={},
                headers_encrypted={},
                # stdio 项开箱即用；HTTP 项（Memora）先处于「待配置」——地址为空、
                # 停用且不可用，由用户填好地址后显式启用。
                enabled=is_stdio,
                available=is_stdio,
                builtin_key=preset.key,
                auth_mode=preset.auth_mode,
                auth_schema=_builtin_auth_schema(preset),
                binding_policy=preset.binding_policy,
                endpoint_revision=1,
                discovered_at=now,
                updated_at=now,
                owner_id=owner_id,
            )
            session.add(row)
            created += 1
        else:
            # 连接方式由代码说了算：升级换了脚本位置 / 解释器时跟着更新。
            # HTTP 形态没有命令与脚本参数；用户填的地址、启用状态与凭据一律不动。
            if (row.transport or "stdio") != preset.transport:
                row.transport = preset.transport
                row.updated_at = datetime.now(timezone.utc)
                changed = True
            if (row.command or None) != preset.command or list(row.args or []) != list(preset.args):
                row.command = preset.command
                row.args = list(preset.args)
                row.updated_at = datetime.now(timezone.utc)
                changed = True
            # 认证形状与绑定策略同样由声明决定（服务端生成，用户不能自定）。
            schema = _builtin_auth_schema(preset)
            if (
                str(row.auth_mode or "shared") != preset.auth_mode
                or dict(row.auth_schema or {}) != schema
                or str(row.binding_policy or "reusable") != preset.binding_policy
            ):
                row.auth_mode = preset.auth_mode
                row.auth_schema = schema
                row.binding_policy = preset.binding_policy
                row.updated_at = datetime.now(timezone.utc)
                changed = True
        row_changed, _issued = await _settle_builtin(
            session, preset, owner_id, row, token_cache
        )
        changed = changed or row_changed
        # 脚本缺失不是用户配置问题，不能静默：写进 note，详情页直接展示。
        note = _builtin_script_note(preset)
        if (row.note or None) != note:
            row.note = note
            row.updated_at = datetime.now(timezone.utc)
            changed = True

    if created or changed:
        await session.commit()
    return created


async def refresh_builtin_tokens(session: AsyncSession, owner_id: str | None) -> int:
    """凭据变动后**立刻**给内置 MCP 补发平台令牌；返回本次补发的令牌份数。

    什么时候需要它：用户的凭据一变（重新生成 / 吊销 PAT、改口令、管理员重置口令），
    内置「系统管理」MCP 配置里那份 ``CODA_TOKEN`` 可能已经失效了。以前只能等下次启动
    播种时才补上，中间这段时间系统管理 MCP 会一直收到 401。这里把补发动作从「启动时」
    提前到「凭据一变时」，让它当场恢复。

    判定口径与启动播种完全一致（都走 :func:`_managed_env`）：

    * 配置里的令牌仍然属于这个用户（平台专用令牌 / 用户自己的 PAT）→ 原样保留，不轮换；
    * 令牌已经不属于这个用户（凭据刚被换掉）→ 补发一份新的并写回加密配置。

    鉴权关闭（``owner_id`` 为空）时没有可归属的令牌，直接跳过。
    """
    if owner_id is None:
        return 0
    issued = 0
    changed = False
    # 这一轮里每个用户当前生效的平台令牌（多个内置服务器共用一份）。
    token_cache: dict[str, str] = {}
    for preset in BUILTIN_SERVERS:
        row = await _builtin_row(session, owner_id, preset.key)
        if row is None:
            # 这一条内置服务器还没播种（用户刚建、还没跑过平台）：由播种负责补齐。
            continue
        row_changed, count = await _settle_builtin(
            session, preset, owner_id, row, token_cache
        )
        changed = changed or row_changed
        issued += count
    if changed:
        await session.commit()
    if issued:
        logger.info("内置 MCP 令牌已补发 %s 份（用户 %s）", issued, owner_id)
    return issued


async def retire_orphan_builtins(session: AsyncSession) -> int:
    """软删除已下线的内置 MCP 服务器（``builtin_key`` 不在当前预设里的历史行）。

    内置服务器会随版本改名 / 下线（ArkSwarm 更名 Coda 时 ``arkswarm-admin`` 改成了
    ``coda-admin``）。老库里留下的旧 key 行有三个麻烦：播种逻辑只按当前 key 精确查，
    永远认领不到它；列表接口只按归属过滤，照样把它列出来；而 ``builtin_key`` 非空
    又让删除接口拒绝删除。三者叠加，它就成了删不掉、也不更新的常驻幽灵。

    启动时统一收尾：先断开智能体分配，再软删除。幂等，老库升级上来跑一次即干净。
    """
    active_keys = {preset.key for preset in BUILTIN_SERVERS}
    rows = (
        await session.execute(
            select(McpServer).where(
                McpServer.builtin_key.is_not(None),
                McpServer.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    orphans = [row for row in rows if row.builtin_key not in active_keys]
    if not orphans:
        return 0
    now = datetime.now(timezone.utc)
    ids = [row.id for row in orphans]
    # 外键是 RESTRICT：先解除分配，否则软删除虽不删行，但残留分配会让界面显示断链。
    await session.execute(
        delete(AgentMcpServer).where(AgentMcpServer.mcp_server_id.in_(ids))
    )
    for row in orphans:
        row.deleted_at = now
        row.updated_at = now
        row.enabled = False
        session.add(row)
    await session.commit()
    logger.info("已下线 %s 个失效的内置 MCP 服务器：%s", len(ids), ", ".join(ids))
    return len(ids)


async def ensure_builtin_servers_for_all(session: AsyncSession) -> int:
    """启动时为所有启用中的用户补齐内置服务器；返回本次新建的条数。

    鉴权关闭时资产归属记 ``None``（与服务端的 ``owner_id_for`` 口径一致），
    只播种一条共享的内置服务器。
    """
    # 先清掉历史遗留的失效内置项，再按当前预设播种；两步都幂等。
    await retire_orphan_builtins(session)
    if not get_settings().auth_enabled:
        return await ensure_builtin_servers(session, None)
    user_ids = (
        await session.execute(select(User.id).where(User.is_active == True))  # noqa: E712
    ).scalars().all()
    created = 0
    for user_id in user_ids:
        created += await ensure_builtin_servers(session, str(user_id))
    return created


async def builtin_param_warnings(
    session: AsyncSession,
    profile: AgentProfile,
    *,
    override_ids: list[str] | None = None,
) -> list[str]:
    """运行前提示：已分配的内置服务器还有必填参数没填。

    只提示、不阻断运行 —— 用户可能只是想先聊两句；真正调用工具时脚本自己会给出
    可操作的中文错误。``override_ids`` 是协作域的节点级分配（None = 跟随智能体页面）。
    """
    ids = override_ids if override_ids is not None else await agent_mcp_ids(session, profile.id)
    if not ids:
        return []
    rows = (
        await session.execute(select(McpServer).where(McpServer.id.in_(ids)))
    ).scalars().all()
    warnings: list[str] = []
    for row in rows:
        preset = builtin_by_key(row.builtin_key)
        if preset is None:
            continue
        script_note = _builtin_script_note(preset)
        if script_note:
            warnings.append(f"内置 MCP「{row.name}」{script_note}")
        missing = preset.missing_required(_decrypt_pairs(row.env_encrypted))
        if missing:
            warnings.append(
                f"内置 MCP「{row.name}」还缺必填参数：{'、'.join(missing)}；"
                "请到「MCP」页编辑它并补全后再使用"
            )
    return warnings


def discover_catalog() -> dict[str, McpServerSpec]:
    """聚合所有适配器扫描到的 MCP 服务器；单个适配器出错不影响其余。"""
    catalog: dict[str, McpServerSpec] = {}
    for definition in all_agents():
        try:
            specs = definition.discover_mcp_servers() or []
        except Exception as exc:  # noqa: BLE001 - 扫描失败不能拖垮整个目录
            logger.warning("扫描智能体 %s 的 MCP 配置失败：%s", definition.id, exc)
            continue
        for spec in specs:
            mcp_id = spec.source_id
            if mcp_id and mcp_id not in catalog:
                catalog[mcp_id] = spec
    return catalog


async def rescan(session: AsyncSession, owner_id: str | None = None) -> dict[str, int]:
    """重新扫描各内核的 MCP 配置，并同步到统一目录。

    配置里不再存在的服务器只标记 ``available=False``，不删除记录，避免智能体分配断链。
    平台新建的服务器（``type_id`` 为空）不参与重扫。扫描到的服务器归属到发起扫描的用户。
    """
    discovered = discover_catalog()
    rows = {
        row.id: row
        for row in (
            await session.execute(select(McpServer).where(McpServer.type_id.is_not(None)))
        )
        .scalars()
        .all()
    }
    now = datetime.now(timezone.utc)
    added = updated = 0

    for mcp_id, spec in discovered.items():
        row = rows.get(mcp_id)
        if row is None:
            session.add(
                McpServer(
                    id=mcp_id,
                    name=spec.name,
                    slug=spec.slug,
                    description=spec.description or "",
                    type_id=spec.type_id,
                    source_kind=spec.source_kind,
                    transport=spec.transport,
                    command=spec.command,
                    args=list(spec.args),
                    url=spec.url,
                    env_encrypted=_encrypt_pairs(spec.env),
                    headers_encrypted=_encrypt_pairs(spec.headers),
                    available=True,
                    discovered_at=now,
                    updated_at=now,
                    owner_id=owner_id,
                )
            )
            added += 1
            continue
        changed = (
            row.name != spec.name
            or (row.description or "") != (spec.description or "")
            or row.transport != spec.transport
            or (row.command or "") != (spec.command or "")
            or list(row.args or []) != list(spec.args)
            or (row.url or "") != (spec.url or "")
            or _decrypt_pairs(row.env_encrypted) != dict(spec.env)
            or _decrypt_pairs(row.headers_encrypted) != dict(spec.headers)
        )
        if changed or not row.available:
            row.name = spec.name
            row.slug = spec.slug
            row.description = spec.description or ""
            row.source_kind = spec.source_kind
            row.transport = spec.transport
            row.command = spec.command
            row.args = list(spec.args)
            row.url = spec.url
            row.env_encrypted = _encrypt_pairs(spec.env)
            row.headers_encrypted = _encrypt_pairs(spec.headers)
            row.available = True
            row.updated_at = now
            updated += 1

    missing = 0
    for mcp_id, row in rows.items():
        if mcp_id not in discovered and row.available:
            row.available = False
            row.updated_at = now
            missing += 1

    await session.commit()
    return {"added": added, "updated": updated, "missing": missing, "total": len(discovered)}


async def create_row(
    session: AsyncSession,
    *,
    name: str,
    slug: str | None = None,
    description: str | None = None,
    transport: str = "stdio",
    command: str | None = None,
    args: Sequence[Any] | None = None,
    url: str | None = None,
    env: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
    enabled: bool = True,
    owner_id: str | None = None,
    auth_mode: str = AUTH_SHARED,
    commit: bool = True,
) -> McpServer:
    """新建一个「平台通用」的 MCP 服务器（可分配给任意内核的智能体）。

    ``auth_mode`` 决定这一行的**形状**：

    * ``shared``（默认）：与升级前完全一致；
    * ``none``：不配置任何鉴权材料；
    * ``identity``：只开放 HTTP + Bearer；``auth_schema`` 与绑定策略由**服务端**
      生成，请求方不能自定。

    ``commit=False`` 时只 flush，提交由 HTTP 入口统一做（跨表写入要在同一事务里）。
    """
    label = (name or "").strip()
    if not label:
        raise McpError("请给这个 MCP 服务器起个名字")
    mode = str(auth_mode or AUTH_SHARED).strip().lower()
    if mode not in (AUTH_SHARED, AUTH_NONE, AUTH_IDENTITY):
        raise McpError("认证方式无法识别，请重新选择", status_code=422)
    key = safe_slug(slug or label)
    if key is None:
        raise McpError("服务器标识不合法：请使用字母、数字、下划线、点或连字符")
    if await _slug_conflict(session, key, owner_id=owner_id):
        raise McpError(f"已经有一个叫「{key}」的 MCP 服务器了，请换一个名字", status_code=409)
    normalized_transport = _normalize_transport(transport)
    _ensure_auth_mode_shape(
        mode,
        transport=normalized_transport,
        command=command,
        args=args,
        env=env,
        headers=headers,
        url=url,
    )
    normalized_command, normalized_url = _normalize_connection(normalized_transport, command, url)
    if mode == AUTH_IDENTITY:
        # 独立身份的地址按「端点」规范化：拒绝 userinfo / query / fragment，
        # 只允许 https（回环地址可用 http）。
        normalized_url, _origin = normalize_endpoint(normalized_url)
    now = datetime.now(timezone.utc)
    row = McpServer(
        id=f"mcp-{os.urandom(8).hex()}",
        name=label,
        slug=key,
        description=(description or "").strip(),
        type_id=None,
        source_kind=PLATFORM_SOURCE,
        transport=normalized_transport,
        command=normalized_command,
        args=[str(item) for item in (args or [])],
        url=normalized_url,
        env_encrypted=_encrypt_pairs(_clean_pairs(env, kind="env")),
        headers_encrypted=_encrypt_pairs(_clean_pairs(headers, kind="headers")),
        enabled=bool(enabled),
        available=True,
        discovered_at=now,
        updated_at=now,
        owner_id=owner_id,
        auth_mode=mode,
        auth_schema=_auth_schema_for(mode),
        # 绑定策略由服务端按服务类型决定：手建的普通身份服务可复用。
        binding_policy="reusable",
        endpoint_revision=1,
    )
    session.add(row)
    if commit:
        await session.commit()
        await session.refresh(row)
    else:
        await session.flush()
    return row


async def update_row(
    session: AsyncSession,
    row: McpServer,
    *,
    name: str | None = None,
    slug: str | None = None,
    description: str | None = None,
    transport: str | None = None,
    command: str | None = None,
    args: Sequence[Any] | None = None,
    url: str | None = None,
    env: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
    enabled: bool | None = None,
    owner_id: str | None = None,
    commit: bool = True,
) -> McpServer:
    """更新一个平台通用的 MCP 服务器（扫描来的服务器不可改，调用方先拦）。

    ``commit=False`` 时只 flush —— 涉及身份的跨表写入（换址）要在同一事务里提交。
    """
    _ensure_editable(row)
    preset = builtin_by_key(row.builtin_key) if row.builtin_key else None
    if row.builtin_key:
        _ensure_builtin_connection(row, transport=transport, command=command, args=args, url=url)
    # 内置 HTTP 项（Memora）在用户填地址之前是「待配置」：地址为空是合法中间态，
    # 这时只允许改名称 / 说明 / 启用状态，不能要求它立即满足完整连接形状。
    effective_url = url if url is not None else row.url
    unconfigured_builtin = bool(
        preset is not None
        and preset.endpoint_editable
        and not (effective_url or "").strip()
    )
    if unconfigured_builtin and enabled:
        raise McpError("请先填写服务器地址再启用这个服务", status_code=422)
    if preset is not None:
        # 内置项只接受声明的业务参数与连接声明：请求头一律拒绝，env 只能是声明的参数键；
        # 未配置（还没有地址）时连参数也不落库，避免在「待配置」阶段写入秘密。
        if headers:
            raise McpError("内置 MCP 服务器不接受自定义请求头", status_code=403)
        if env is not None:
            if unconfigured_builtin and env:
                raise McpError(
                    "请先填写服务器地址，再填写这个内置服务器的参数", status_code=422
                )
            declared = {param.key for param in preset.params}
            unknown = [str(key) for key in env if str(key) not in declared]
            if unknown:
                raise McpError(
                    "内置 MCP 服务器只能填写声明的参数，不能写入自定义环境变量："
                    + "、".join(unknown),
                    status_code=403,
                )
    if not unconfigured_builtin and row.auth_mode in (AUTH_IDENTITY, AUTH_NONE):
        # 创建与编辑共用同一规则，避免无鉴权服务在编辑时写入秘密。
        _ensure_auth_mode_shape(
            row.auth_mode,
            transport=_normalize_transport(transport if transport is not None else row.transport),
            command=command if command is not None else row.command,
            args=args if args is not None else row.args,
            env=env,
            headers=headers,
            url=url if url is not None else row.url,
        )
    label = (name or row.name).strip()
    if not label:
        raise McpError("请给这个 MCP 服务器起个名字")
    if row.builtin_key:
        # 内置项的标识在播种时已经分配（含同名冲突后缀），改展示名称不能重算它。
        if slug is not None and str(slug).strip() and safe_slug(str(slug)) != row.slug:
            raise McpError("内置 MCP 服务器的标识由平台维护，不能修改", status_code=403)
        key = row.slug
    else:
        key = safe_slug(slug or label)
        if key is None:
            raise McpError("服务器标识不合法：请使用字母、数字、下划线、点或连字符")
        if await _slug_conflict(session, key, keep_id=row.id, owner_id=owner_id):
            raise McpError(f"已经有一个叫「{key}」的 MCP 服务器了，请换一个名字", status_code=409)
    normalized_transport = _normalize_transport(transport if transport is not None else row.transport)
    if unconfigured_builtin:
        # 还没有地址：连接形状先落成「HTTP + 无命令」，等用户填地址再补齐。
        normalized_command, normalized_url = None, None
    else:
        normalized_command, normalized_url = _normalize_connection(
            normalized_transport,
            command if command is not None else row.command,
            url if url is not None else row.url,
        )
        if preset is not None and preset.endpoint_path and normalized_url:
            # 内置 HTTP 项声明的路径约定在这里再兜一次底（首次配置与换址共用同一规则）。
            normalized_url, _origin = normalize_declared_endpoint(
                normalized_url,
                path=preset.endpoint_path,
                hint=preset.endpoint_hint,
                name=preset.name,
            )
    row.name = label
    row.slug = key
    if description is not None:
        row.description = description.strip()
    row.transport = normalized_transport
    row.command = normalized_command
    row.url = normalized_url
    if preset is not None:
        # 内置 HTTP 项（Memora）填好地址就算「配置就绪」；是否启用仍由用户自己决定。
        if preset.endpoint_editable:
            row.available = bool((row.url or "").strip())
    if args is not None:
        row.args = [str(item) for item in args]
    # 界面回显的是掩码，不能把掩码当新值写回去，所以约定：
    # 列出来的键保留、值留空＝保持原值不变、没列出来的键删除、新键必须给值。
    if env is not None:
        row.env_encrypted = _encrypt_pairs(_merge_pairs(row.env_encrypted, env, kind="env"))
    if headers is not None:
        row.headers_encrypted = _encrypt_pairs(
            _merge_pairs(row.headers_encrypted, headers, kind="headers")
        )
    if enabled is not None:
        row.enabled = bool(enabled)
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    if not commit:
        await session.flush()
        return row
    await session.commit()
    await session.refresh(row)
    if preset is not None:
        # 内置服务器：平台托管的参数（地址 / 令牌）由平台说了算。
        # 用户删掉令牌值想轮换时，当场补发一份新的 —— 不必等下次启动播种。
        #
        # 令牌哈希在用户上只有一列，同一用户的多个内置服务器共用一份平台令牌。
        # 只结算当前行会在换发新令牌时把别的服务器的令牌顶掉，所以有归属用户时
        # 整轮结算（共享一份 token_cache），与播种 / 凭据联动走同一条逻辑。
        if row.owner_id is not None:
            await refresh_builtin_tokens(session, row.owner_id)
        else:
            # 鉴权关闭：没有可归属的令牌，只需要补齐平台地址这类托管参数。
            changed, _issued = await _settle_builtin(session, preset, row.owner_id, row)
            if changed:
                await session.commit()
        await session.refresh(row)
    return row


async def delete_row(session: AsyncSession, row: McpServer) -> None:
    """软删除一个平台通用的 MCP 服务器（历史对话与协作历史照旧可读）。

    内置服务器不提供删除：它随平台分发，删了下次启动还会被播种回来。

    **有身份或被分配的服务不许删**：身份带着本人的授权（外键还是 RESTRICT），
    删服务会连带影响别人的占用。调用方应先解除分配、清理身份。
    """
    _ensure_editable(row)
    if row.builtin_key:
        raise McpError("内置 MCP 服务器不能删除；不需要时停用即可", status_code=403)
    identities = (
        await session.execute(
            select(McpIdentity.id)
            .where(McpIdentity.mcp_server_id == row.id, McpIdentity.deleted_at.is_(None))
            .limit(1)
        )
    ).first()
    if identities is not None:
        raise McpError(
            "这个服务下还有独立身份，请先在「MCP」页删除身份再删除服务",
            status_code=409,
        )
    links = (
        await session.execute(
            select(AgentMcpServer.agent_profile_id)
            .join(AgentProfile, AgentProfile.id == AgentMcpServer.agent_profile_id)
            .where(
                AgentMcpServer.mcp_server_id == row.id,
                AgentProfile.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).first()
    if links is not None:
        raise McpError("还有智能体挂着这个 MCP 服务器，请先解除分配再删除", status_code=409)
    row.deleted_at = datetime.now(timezone.utc)
    row.updated_at = row.deleted_at
    session.add(row)
    await session.commit()


def _ensure_editable(row: McpServer) -> None:
    preset = builtin_by_key(row.builtin_key)
    if preset is not None and not preset.assignable:
        raise McpError(
            f"「{row.name}」是平台内部能力，由运行层按轮自动挂载，不能修改",
            status_code=403,
        )
    if row.source_kind != PLATFORM_SOURCE or row.type_id is not None:
        raise McpError(
            f"「{row.name}」是从内核配置扫描出来的，平台不接管它的内容；"
            "请到该内核自己的配置里修改，或新建一个平台通用的服务器",
            status_code=403,
        )


def _ensure_builtin_connection(
    row: McpServer,
    *,
    transport: str | None,
    command: str | None,
    args: Sequence[Any] | None,
    url: str | None,
) -> None:
    """内置服务器的连接方式由平台维护，只允许改参数。

    界面上这些字段也是只读的；这里再挡一次，避免通过 API 把内置脚本替换成别的命令。
    **唯一例外**是声明了 ``endpoint_editable`` 的 HTTP 内置项（Memora）：它的地址
    由用户按自己的部署填写，但仍然不能改传输方式、不能塞命令或启动参数。
    """
    preset = builtin_by_key(row.builtin_key)
    editable_endpoint = bool(preset is not None and preset.endpoint_editable)
    if transport is not None and _normalize_transport(transport) != row.transport:
        raise McpError("内置 MCP 的连接方式由平台维护，不能修改传输方式", status_code=403)
    if command is not None and str(command).strip() != (row.command or ""):
        raise McpError("内置 MCP 的启动命令由平台维护，不能修改", status_code=403)
    if args is not None and [str(item) for item in args] != list(row.args or []):
        raise McpError("内置 MCP 的启动参数由平台维护，不能修改", status_code=403)
    if url is not None and not editable_endpoint:
        raise McpError("内置 MCP 的服务器地址由平台维护，不能修改", status_code=403)


def normalize_server_endpoint(row: McpServer, raw: object) -> tuple[str, str]:
    """按服务声明的路径约定规范化端点（普通服务没有路径限制）。

    首次配置、换址与内置编辑共用这一入口，避免在接口层按 ``builtin_key`` 写分支。
    """
    preset = builtin_by_key(row.builtin_key) if row.builtin_key else None
    return normalize_declared_endpoint(
        raw,
        path=preset.endpoint_path if preset is not None else "",
        hint=preset.endpoint_hint if preset is not None else "",
        name=preset.name if preset is not None else "",
    )


# --- 查询 -------------------------------------------------------------------


async def list_rows(
    session: AsyncSession,
    *,
    type_id: str | None = None,
    source_kind: str | None = None,
    available: bool | None = None,
    query: str | None = None,
    owner_id: str | None = None,
    include_shared: bool = True,
    builtin_owner_id: str | None = None,
    scope_builtins: bool = False,
) -> list[McpServer]:
    statement = (
        select(McpServer)
        .where(McpServer.deleted_at.is_(None))
        .order_by(McpServer.type_id, McpServer.name)
    )
    if owner_id is not None:
        if include_shared:
            # 自己的 + 扫描来的（type_id 非空，内核配置里的共享服务器）
            statement = statement.where(
                (McpServer.owner_id == owner_id) | (McpServer.type_id.is_not(None))
            )
        else:
            statement = statement.where(McpServer.owner_id == owner_id)
    if scope_builtins:
        # 内置项和独立身份服务均只归本人，管理员只在普通共享项上保留全局视图。
        statement = statement.where(
            ((McpServer.builtin_key.is_(None)) & (McpServer.auth_mode != AUTH_IDENTITY))
            | (McpServer.owner_id == builtin_owner_id)
        )
    if type_id:
        statement = statement.where(McpServer.type_id == type_id)
    if source_kind:
        statement = statement.where(McpServer.source_kind == source_kind)
    if available is not None:
        statement = statement.where(McpServer.available == available)  # noqa: E712
    rows = list((await session.execute(statement)).scalars().all())
    if query:
        needle = query.strip().lower()
        rows = [
            row
            for row in rows
            if needle in row.name.lower()
            or needle in row.slug.lower()
            or needle in (row.description or "").lower()
        ]
    return rows


async def get_row(session: AsyncSession, mcp_id: str) -> McpServer | None:
    row = await session.get(McpServer, mcp_id)
    if row is None or row.deleted_at is not None:
        return None
    return row


async def usage_counts(session: AsyncSession, owner_id: str | None = None) -> dict[str, int]:
    """每个 MCP 服务器被多少个**未删除**的智能体使用。

    ``owner_id`` 非空时只统计该用户的智能体（成员看自己的用量，管理员传 ``None`` 看全局）。
    """
    statement = (
        select(AgentMcpServer.mcp_server_id)
        .join(AgentProfile, AgentProfile.id == AgentMcpServer.agent_profile_id)
        .join(McpServer, McpServer.id == AgentMcpServer.mcp_server_id)
        .where(
            AgentProfile.deleted_at.is_(None),
            (McpServer.auth_mode != AUTH_IDENTITY)
            | AgentProfile.owner_id.is_not_distinct_from(McpServer.owner_id),
        )
    )
    if owner_id is not None:
        statement = statement.where(AgentProfile.owner_id == owner_id)
    rows = (await session.execute(statement)).scalars().all()
    counts: dict[str, int] = {}
    for mcp_id in rows:
        counts[mcp_id] = counts.get(mcp_id, 0) + 1
    return counts


async def agents_using(session: AsyncSession, mcp_id: str) -> list[AgentProfile]:
    statement = (
        select(AgentProfile)
        .join(AgentMcpServer, AgentMcpServer.agent_profile_id == AgentProfile.id)
        .where(AgentMcpServer.mcp_server_id == mcp_id, AgentProfile.deleted_at.is_(None))
        .order_by(AgentProfile.created_at)
    )
    return list((await session.execute(statement)).scalars().all())


# --- 分配 -------------------------------------------------------------------


async def involves_identity(
    session: AsyncSession, profile_id: str, requested: Sequence[str]
) -> bool:
    """跨用户整表写入时，原有或新选的独立授权都受严格归属保护。"""
    existing = select(AgentMcpServer).where(
        AgentMcpServer.agent_profile_id == profile_id,
        AgentMcpServer.identity_id.is_not(None),
    )
    target = select(McpServer).where(
        McpServer.id.in_(requested), McpServer.auth_mode == AUTH_IDENTITY,
    )
    return bool(await session.scalar(select(existing.exists() | target.exists())))


async def agent_mcp_ids(session: AsyncSession, profile_id: str) -> list[str]:
    rows = (
        await session.execute(
            select(AgentMcpServer)
            .where(AgentMcpServer.agent_profile_id == profile_id)
            .order_by(AgentMcpServer.position)
        )
    ).scalars().all()
    return [row.mcp_server_id for row in rows]


async def bindings_for_profile(session: AsyncSession, profile_id: str) -> list[Binding]:
    """智能体当前的**完整**绑定列表（按位置排序）。

    这里**不**从「界面上看得见的列表」反推：看不全的列表会让服务端误判成
    「用户要移除这一项」。
    """
    rows = (
        await session.execute(
            select(AgentMcpServer)
            .where(AgentMcpServer.agent_profile_id == profile_id)
            .order_by(AgentMcpServer.position)
        )
    ).scalars().all()
    return [Binding(row.mcp_server_id, row.identity_id) for row in rows]


def normalize_bindings(raw: Any) -> list[Binding]:
    """把请求里的绑定列表规整成 ``Binding`` 列表。

    区分两种形态：

    * **旧列表**（服务 id 字符串数组）：只表示服务，没有身份；
    * **新列表**（对象数组）：``{"mcp_server_id": ..., "identity_id": ...}``。

    两种形态混在一个列表里是不允许的（服务端统一报 422）。
    已经是 :class:`Binding` 的项原样放行（内部调用方不必来回转换）。
    """
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise McpError("MCP 绑定列表格式不正确")
    result: list[Binding] = []
    saw_object = False
    saw_string = False
    for item in raw:
        if isinstance(item, Binding):
            saw_object = True
            result.append(item)
            continue
        if isinstance(item, str):
            saw_string = True
            result.append(Binding(item))
            continue
        if isinstance(item, dict):
            saw_object = True
            server_id = str(item.get("mcp_server_id") or "").strip()
            if not server_id:
                raise McpError("绑定项缺少 mcp_server_id")
            identity_id = item.get("identity_id")
            identity_id = str(identity_id).strip() if identity_id else None
            result.append(Binding(server_id, identity_id))
            continue
        raise McpError("绑定项格式不正确")
    if saw_object and saw_string:
        raise McpError("绑定列表里不能混用服务 id 与绑定对象")
    return result


def identity_compatibility(type_id: str, transport: str) -> Any:
    """某个内核能不能用「传输方式 + 独立身份」这一组合。

    能力判断只有一处来源：适配器自己的 :meth:`AgentDefinition.mcp_compatibility`。
    内核不存在（历史数据里的旧 id）时按「不支持」处理，不让它悄悄通过。
    """
    from ..agents import get_agent

    try:
        definition = get_agent(type_id)
    except KeyError:
        from ..agents.base import McpCompatibility

        return McpCompatibility("unsupported", f"内核「{type_id}」已下线")
    return definition.mcp_compatibility(transport, "identity")


async def _existing_links(
    session: AsyncSession, profile_id: str
) -> list[AgentMcpServer]:
    return list(
        (
            await session.execute(
                select(AgentMcpServer)
                .where(AgentMcpServer.agent_profile_id == profile_id)
                .order_by(AgentMcpServer.position)
            )
        ).scalars().all()
    )


async def _binding_is_exclusive(session: AsyncSession, mcp_id: str) -> bool:
    """服务的绑定策略是不是「独占」；独占由服务端按服务声明写入。"""
    row = await get_row(session, mcp_id)
    if row is None:
        return False
    return str(row.binding_policy or "reusable").lower() == "exclusive"


async def _ensure_identity_usable(
    session: AsyncSession, identity: McpIdentity, server: McpServer
) -> None:
    """新分配的身份必须**现在就能用**：启用、有生效的凭据、地址没变。"""
    if not server.enabled or not server.available:
        raise McpError("这个服务已停用或不可用，请先检查服务配置", status_code=422)
    if not identity.enabled:
        raise McpError(f"身份「{identity.name}」已停用，不能分配", status_code=422)
    credential = (
        await session.execute(
            select(McpIdentityCredential).where(
                McpIdentityCredential.identity_id == identity.id,
                McpIdentityCredential.status == "active",
            )
        )
    ).scalars().first()
    if credential is None:
        raise McpError(f"身份「{identity.name}」还没有可用的凭据（待换钥）", status_code=422)
    if credential.expires_at is not None and credential.expires_at <= datetime.now(timezone.utc):
        raise McpError(f"身份「{identity.name}」的凭据已过期（待换钥）", status_code=422)
    if int(credential.verified_revision) != int(server.endpoint_revision or 1):
        raise McpError(
            f"身份「{identity.name}」的服务地址已变更，请重新验证后再分配", status_code=422
        )


async def _ensure_exclusive_free(
    session: AsyncSession, identity_id: str, profile_id: str
) -> None:
    """独占身份不能被两个智能体占用。

    **已软删的智能体也算占用**：占用要由本人显式解除，不能在查询时偷偷释放。
    """
    other = (
        await session.execute(
            select(AgentMcpServer)
            .where(
                AgentMcpServer.identity_id == identity_id,
                AgentMcpServer.agent_profile_id != profile_id,
            )
            .limit(1)
        )
    ).scalars().first()
    if other is not None:
        raise McpError("这个身份已经被另一个智能体占用了（独占服务）", status_code=409)


async def _resolve_bindings(
    session: AsyncSession,
    profile: AgentProfile,
    bindings: list[Binding],
    *,
    owner_id: str | None,
    builtin_owner_id: str | None,
    existing: list[AgentMcpServer],
) -> list[Binding]:
    """校验**完整**目标集合；任何一项不合法就整体失败（不写库）。"""
    existing_by_server = {link.mcp_server_id: link for link in existing}
    seen_slugs: dict[str, str] = {}
    seen_servers: set[str] = set()
    resolved: list[Binding] = []
    route_requests: list[mcp_routing.RouteRequest] = []
    route_meta: list[tuple[str, bool]] = []
    for binding in bindings:
        mcp_id = binding.mcp_server_id
        if mcp_id in seen_servers:
            raise McpError("同一次分配里同一个 MCP 服务器只能出现一次", status_code=422)
        seen_servers.add(mcp_id)
        row = await get_row(session, mcp_id)
        if row is None:
            raise McpError(f"MCP 服务器不存在：{mcp_id}", status_code=422)
        if row.auth_mode == AUTH_IDENTITY and (
            row.owner_id != profile.owner_id or (owner_id is not None and row.owner_id != owner_id)
        ):
            raise McpError("资源不存在或无权访问", status_code=404)
        preset = builtin_by_key(row.builtin_key)
        if preset is not None and not preset.assignable:
            raise McpError(
                f"「{row.name}」是平台内部能力，运行时会按轮自动挂载，无需分配",
                status_code=422,
            )
        # 平台通用服务器只能分配自己的；扫描来的（type_id 非空）是各内核配置的共享目录。
        if owner_id is not None and row.type_id is None and row.owner_id != owner_id:
            raise McpError(f"MCP 服务器不存在或无权使用：{mcp_id}", status_code=422)
        # 内置服务器（尤其「系统管理」）按用户各有一份：只能分配当前用户自己的。
        if row.builtin_key is not None and row.owner_id != builtin_owner_id:
            raise McpError(f"MCP 服务器不存在或无权使用：{mcp_id}", status_code=422)
        if row.type_id is not None and row.type_id != profile.type_id:
            raise McpError(
                f"MCP 服务器「{row.name}」来自 {row.type_id} 内核的配置，"
                f"与该智能体的内核（{profile.type_id}）不匹配",
                status_code=422,
            )
        if row.slug in seen_slugs:
            raise McpError(
                f"分配的服务器里有重名的标识「{row.slug}」"
                f"（{seen_slugs[row.slug]} 与 {row.name}），请只保留一个",
                status_code=422,
            )
        seen_slugs[row.slug] = row.name

        identity_id = binding.identity_id
        link = existing_by_server.get(mcp_id)
        if identity_id:
            if row.auth_mode != "identity":
                raise McpError(
                    f"「{row.name}」不是独立身份服务，不能指定身份", status_code=422
                )
            # 能力判断：内核不支持 / 尚未验证这个组合时，**不允许新增绑定**。
            compatibility = identity_compatibility(profile.type_id, row.transport)
            if not compatibility.ok:
                raise McpError(
                    f"「{row.name}」{compatibility.reason or '这个内核不支持它'}",
                    status_code=422,
                )
            identity = await session.get(McpIdentity, identity_id)
            if (
                identity is None
                or identity.deleted_at is not None
                or identity.mcp_server_id != mcp_id
            ):
                raise McpError("身份不存在或不属于这个 MCP 服务", status_code=404)
            if owner_key(identity.owner_id) != owner_key(profile.owner_id):
                raise McpError("身份不存在或不属于这个 MCP 服务", status_code=404)
            unchanged = link is not None and link.identity_id == identity_id
            if not unchanged:
                # 新分配：身份必须现在就能用。
                await _ensure_identity_usable(session, identity, row)
                if row.binding_policy == "exclusive":
                    await _ensure_exclusive_free(session, identity_id, profile.id)
        elif row.auth_mode == "identity":
            # 身份服务必须带身份：沿用原有的那一个，或由调用方显式拒绝。
            if link is None or not link.identity_id:
                raise McpError(
                    f"「{row.name}」是独立身份服务，请选择要使用的身份", status_code=422
                )
            identity_id = link.identity_id
        route_requests.append(
            mcp_routing.RouteRequest(
                ref=f"binding:{len(route_requests)}:{mcp_id}",
                slug=row.slug,
                source_kind=row.source_kind,
                transport=row.transport,
                auth_mode=str(row.auth_mode or AUTH_SHARED),
                required=bool(identity_id),
                capabilities=("tools",) if identity_id else (),
                source_type_id=row.type_id,
            )
        )
        existing_same = link is not None and (
            not identity_id or link.identity_id == identity_id
        )
        route_meta.append((row.name, existing_same))
        resolved.append(Binding(mcp_id, identity_id))
    if route_requests:
        from ..agents import get_agent

        try:
            definition = get_agent(profile.type_id)
        except KeyError:
            raise McpError(
                f"内核「{profile.type_id}」已下线，不能分配 MCP 服务器", status_code=422
            ) from None
        decisions = mcp_routing.plan_connections(definition, route_requests)
        for (name, existing_same), decision in zip(route_meta, decisions):
            action = mcp_routing.route_action(
                decision,
                operation=mcp_routing.OP_SAVE,
                existing=existing_same,
            )
            if action == mcp_routing.ACTION_REJECT:
                raise McpError(
                    f"「{name}」{decision.reason or '这个内核不支持它'}",
                    status_code=422,
                )
    return resolved


async def replace_bindings(
    session: AsyncSession,
    profile: AgentProfile,
    bindings: list[Binding],
    *,
    owner_id: str | None = None,
    builtin_owner_id: str | None = None,
    expected_revision: int | None = None,
    expected_type_id: str | None = None,
    allow_deleted: bool = False,
    profile_updates: Mapping[str, Any] | None = None,
    force_revision: bool = False,
) -> list[Binding]:
    """按目标集合**差量**替换智能体的 MCP 绑定；返回最终写入的绑定。

    * 先校验完整目标集合，再写；
    * 只删除被移除的关系、只改身份或位置变了的关系，再按输入顺序写位置；
    * 每次**有效**变更（绑定变化，或 ``profile_updates`` 里的知识库字段变化）
      只递增一次 ``mcp_revision``（用条件更新做并发保护）；
    * 本函数**不提交**：提交由入口统一做。

    ``allow_deleted=True`` 只给「解除**已软删**智能体的占用」用：那种情况下
    智能体本身已经删除，条件更新不能再要求 ``deleted_at IS NULL``。
    """
    existing = await _existing_links(session, profile.id)
    current_revision = int(profile.mcp_revision or 0)
    if expected_revision is not None and current_revision != int(expected_revision):
        raise McpError("这个智能体的 MCP 分配已被修改，请刷新后重试", status_code=409)
    if expected_type_id is not None and profile.type_id != expected_type_id:
        raise McpError("这个智能体的内核已变更，请刷新后重试", status_code=409)

    resolved = await _resolve_bindings(
        session,
        profile,
        bindings,
        owner_id=owner_id,
        builtin_owner_id=builtin_owner_id,
        existing=existing,
    )

    existing_by_server = {link.mcp_server_id: link for link in existing}
    target = {
        item.mcp_server_id: (
            item.identity_id, index, await _binding_is_exclusive(session, item.mcp_server_id)
        )
        for index, item in enumerate(resolved)
    }
    current = {
        link.mcp_server_id: (link.identity_id, link.position, link.exclusive)
        for link in existing
    }
    effective_profile_updates = {
        key: value
        for key, value in (profile_updates or {}).items()
        if getattr(profile, key, None) != value
    }
    if current == target and not effective_profile_updates and not force_revision:
        if expected_type_id is not None:
            # 即使绑定无变化，也要在同一条条件 UPDATE 里核对内核没有被并发换掉，
            # 避免前置 ORM 检查通过后、请求返回前内核已变更却仍宣称保存成功。
            checked = await session.execute(
                update(AgentProfile)
                .where(
                    AgentProfile.id == profile.id,
                    AgentProfile.owner_id == profile.owner_id,
                    AgentProfile.mcp_revision == current_revision,
                    AgentProfile.type_id == expected_type_id,
                    AgentProfile.deleted_at.is_not(None)
                    if allow_deleted
                    else AgentProfile.deleted_at.is_(None),
                )
                .values(type_id=expected_type_id)
            )
            if checked.rowcount != 1:
                raise McpError("这个智能体的内核已变更，请刷新后重试", status_code=409)
        return resolved

    # 先用分配版本抢占写入权，避免两个请求先插入相同行才发现版本冲突；
    # 带期望内核时把 type_id 也放进同一条件，覆盖「前置校验后、写入前被换核」的竞态。
    updated_at = datetime.now(timezone.utc)
    values: dict[str, Any] = {
        "mcp_revision": current_revision + 1,
        "updated_at": updated_at,
        **effective_profile_updates,
    }
    conditions = [
        AgentProfile.id == profile.id,
        AgentProfile.owner_id == profile.owner_id,
        AgentProfile.mcp_revision == current_revision,
        AgentProfile.deleted_at.is_not(None)
        if allow_deleted
        else AgentProfile.deleted_at.is_(None),
    ]
    if expected_type_id is not None:
        conditions.append(AgentProfile.type_id == expected_type_id)
    result = await session.execute(
        update(AgentProfile)
        .where(*conditions)
        .values(**values)
    )
    if result.rowcount != 1:
        raise McpError("这个智能体的 MCP 分配已被修改，请刷新后重试", status_code=409)
    # 把本次条件更新结果同步回 ORM 对象（同一事务内后续读取 / 返回都看到新值）。
    profile.mcp_revision = current_revision + 1
    profile.updated_at = updated_at
    for key, value in effective_profile_updates.items():
        setattr(profile, key, value)

    # 等待写锁期间身份也可能被删除、停用或换址。持锁复核新授权，保留失效旧项的解绑能力。
    for server_id, (identity_id, _, _) in target.items():
        old = existing_by_server.get(server_id)
        if not identity_id or (old is not None and old.identity_id == identity_id):
            continue
        identity = await session.get(McpIdentity, identity_id, populate_existing=True)
        server = await session.get(McpServer, server_id, populate_existing=True)
        if (
            identity is None or identity.deleted_at is not None or identity.owner_id != profile.owner_id
            or identity.mcp_server_id != server_id or server is None or server.deleted_at is not None
            or server.owner_id != profile.owner_id or server.auth_mode != AUTH_IDENTITY
        ):
            raise McpError("绑定的服务或身份已变更，请刷新后重试", status_code=409)
        await _ensure_identity_usable(session, identity, server)

    for server_id in current.keys() - target.keys():
        await session.delete(existing_by_server[server_id])
    await session.flush()
    for server_id, values in target.items():
        if current.get(server_id) == values:
            continue
        link = existing_by_server.get(server_id)
        if link is None:
            link = AgentMcpServer(agent_profile_id=profile.id, mcp_server_id=server_id)
        link.identity_id, link.position, link.exclusive = values
        session.add(link)
    try:
        await session.flush()
    except IntegrityError as exc:
        # 不同智能体并发抢同一身份时，由独占索引决定归属。其它约束异常不能伪装成占用。
        if "UNIQUE constraint failed: agent_mcp_servers.identity_id" not in str(exc.orig):
            raise
        await session.rollback()
        raise McpError("该身份已被其他智能体占用，请刷新后重试", status_code=409) from None
    return resolved


def _server_memory_provider(row: McpServer | None) -> str | None:
    """服务器声明的知识库提供方（只认 ``builtin_mcp`` 的声明，不按 slug 猜）。"""
    if row is None:
        return None
    preset = builtin_by_key(row.builtin_key)
    if preset is None:
        return None
    return preset.memory_provider or None


async def _load_server_rows(
    session: AsyncSession, ids: Sequence[str]
) -> dict[str, McpServer]:
    unique = list(dict.fromkeys(str(item) for item in ids if item))
    if not unique:
        return {}
    rows = (
        await session.execute(select(McpServer).where(McpServer.id.in_(unique)))
    ).scalars().all()
    return {row.id: row for row in rows}


def _memory_entries(
    bindings: Sequence[Binding], rows: Mapping[str, McpServer]
) -> list[tuple[Binding, McpServer]]:
    """绑定列表里指向「已声明为知识库提供方」的内置服务项（按原顺序）。"""
    out: list[tuple[Binding, McpServer]] = []
    for binding in bindings:
        row = rows.get(binding.mcp_server_id)
        if row is None or row.deleted_at is not None:
            continue
        if _server_memory_provider(row) == "memora":
            out.append((binding, row))
    return out


def _bindings_differ(left: Sequence[Binding], right: Sequence[Binding]) -> bool:
    if len(left) != len(right):
        return True
    return any(
        a.mcp_server_id != b.mcp_server_id or a.identity_id != b.identity_id
        for a, b in zip(left, right)
    )


def _replace_memory_binding(
    existing: Sequence[Binding],
    old_memora_server_ids: set[str],
    target: Binding | None,
) -> list[Binding]:
    """只替换知识库对应项，其余绑定的顺序原样保留。"""
    result: list[Binding] = []
    placed = False
    for binding in existing:
        if binding.mcp_server_id in old_memora_server_ids:
            if not placed and target is not None:
                result.append(target)
                placed = True
            continue
        if target is not None and binding.mcp_server_id == target.mcp_server_id:
            # 目标服务已经在列表里（例如旧数据没被识别成知识库项）：原位换身份。
            if not placed:
                result.append(target)
                placed = True
            continue
        result.append(binding)
    if target is not None and not placed:
        result.append(target)
    return result


def _validate_memory_provider(value: str) -> str:
    provider = str(value or "").strip().lower()
    if provider not in knowledge_base.MEMORY_PROVIDERS:
        raise McpError(
            "知识库提供方只能是 basic_memory（Basic Memory）或 memora（Memora）",
            status_code=422,
        )
    return provider


def _validate_memory_capability(profile: AgentProfile, provider: str) -> None:
    """知识库靠 MCP 挂载：内核不支持 MCP 时不能启用。"""
    from ..agents import get_agent

    try:
        definition = get_agent(profile.type_id)
    except KeyError as exc:
        raise McpError(str(exc), status_code=422) from None
    if not definition.capabilities.mcp:
        raise McpError(
            f"内核「{definition.name}」不支持 MCP，无法启用知识库；请换一个支持 MCP 的内核",
            status_code=422,
        )
    if provider == "memora":
        compatibility = identity_compatibility(profile.type_id, "http")
        if not compatibility.ok:
            raise McpError(
                f"内核「{definition.name}」{compatibility.reason or '不支持独立身份连接'}，"
                "无法启用 Memora 知识库",
                status_code=422,
            )


async def _ensure_basic_memory_project(profile: AgentProfile, mode: str) -> None:
    """旧提供方（Basic Memory）的项目准备；失败必须阻止本次写入。"""
    probe = AgentProfile(
        id=profile.id,
        name=profile.name,
        type_id=profile.type_id,
        memory_enabled=True,
        memory_mode=mode,
        memory_provider="basic_memory",
    )
    try:
        await agent_memory.ensure_project(probe)
    except memory_settings.MemoryNotInstalledError as exc:
        raise McpError(f"知识库尚未安装，无法启用：{exc}", status_code=422) from None
    except memory_settings.MemorySettingsError as exc:
        raise McpError(f"知识库项目准备失败：{exc}", status_code=422) from None


def _check_legacy_memory_conflict(
    profile: AgentProfile,
    bindings: Sequence[Binding],
    rows: Mapping[str, McpServer],
) -> None:
    """启用 Memora 时，不能再把旧式手工 Basic Memory 留在分配里（避免双挂载）。"""
    conflicts: list[str] = []
    for binding in bindings:
        row = rows.get(binding.mcp_server_id)
        if row is None or row.deleted_at is not None:
            continue
        if _server_memory_provider(row) is not None:
            continue
        if row.owner_id != profile.owner_id and row.type_id is None:
            continue
        if agent_memory.is_memory_row(row):
            conflicts.append(row.name)
    if conflicts:
        raise McpError(
            "当前还分配了旧式 Basic Memory 服务「"
            + "、".join(dict.fromkeys(conflicts))
            + "」，会与新知识库同时生效；请先移除这些冲突项再启用 Memora",
            status_code=409,
        )


async def save_agent_mcp_assignment(
    session: AsyncSession,
    profile: AgentProfile,
    bindings: Sequence[Binding],
    *,
    form: str,
    owner_id: str | None = None,
    builtin_owner_id: str | None = None,
    expected_revision: int | None = None,
    expected_type_id: str | None = None,
    confirm_memory_switch: bool = False,
    allow_deleted: bool = False,
) -> list[Binding]:
    """PUT 整表分配的统一入口：绑定变化与知识库提供方切换在同一次事务里完成。

    ``form`` 是 ``bindings``（新形态，服务 + 身份）或 ``mcp_ids``（旧形态）。
    旧形态不能启用 / 更换 / 关闭 Memora 知识库（需提示升级），但保留旧共享服务
    的原有行为。
    """
    existing_links = await _existing_links(session, profile.id)
    existing_bindings = [
        Binding(link.mcp_server_id, link.identity_id) for link in existing_links
    ]
    old_enabled = bool(profile.memory_enabled)
    old_provider = knowledge_base.memory_provider(profile)
    old_mode = knowledge_base.memory_mode(profile)
    all_ids = {item.mcp_server_id for item in bindings} | {
        item.mcp_server_id for item in existing_bindings
    }
    rows = await _load_server_rows(session, list(all_ids))
    final_memora = _memory_entries(bindings, rows)
    old_memora = _memory_entries(existing_bindings, rows)

    if len(final_memora) > 1:
        raise McpError("同一轮只能绑定一个 Memora 知识库服务", status_code=409)
    if final_memora:
        target_binding, target_row = final_memora[0]
        if not target_binding.identity_id:
            raise McpError("Memora 知识库必须选择要使用的身份", status_code=422)
        if target_row.owner_id != profile.owner_id:
            raise McpError("资源不存在或无权访问", status_code=404)
        target_provider = "memora"
        target_enabled = True
        target_mode = old_mode
        old_binding = old_memora[0][0] if old_memora else None
        switching = old_provider != "memora" or not old_enabled
        identity_changed = (
            (old_binding is not None and old_binding.identity_id != target_binding.identity_id)
            or (
                old_binding is not None
                and old_binding.mcp_server_id != target_binding.mcp_server_id
            )
            or (old_provider == "memora" and old_enabled and old_binding is None)
        )
        needs_confirm = (old_enabled and old_provider != "memora") or (
            old_enabled and old_provider == "memora" and identity_changed
        )
        if needs_confirm and not confirm_memory_switch:
            raise McpError(
                "切换知识库提供方或更换 Memora 身份会停用当前知识库，请确认后再保存",
                status_code=409,
            )
        # 旧形态没有显式身份语义：保留已存在的同一身份绑定可以，新建 / 换绑 / 启用不行。
        if form == "mcp_ids" and (switching or identity_changed or old_binding is None):
            raise McpError(
                "旧版 MCP 分配接口不能启用或更换 Memora 知识库，"
                "请在智能体设定的「记忆」页或新版页面选择身份",
                status_code=409,
            )
        if (switching or identity_changed) and expected_revision is None:
            raise McpError(
                "启用或更换 Memora 知识库需要带上分配版本（expected_revision），"
                "请刷新页面后重试",
                status_code=409,
            )
        _validate_memory_capability(profile, "memora")
        _check_legacy_memory_conflict(profile, bindings, rows)
        profile_updates = {
            "memory_enabled": target_enabled,
            "memory_provider": target_provider,
            "memory_mode": target_mode,
        }
    else:
        if old_memora:
            old_provider_is_memora = old_provider == "memora"
            target_provider = "memora" if old_provider_is_memora else old_provider
            target_enabled = False if old_provider_is_memora else old_enabled
            target_mode = old_mode
            if form == "mcp_ids":
                raise McpError(
                    "旧版 MCP 分配接口不能关闭 Memora 知识库，"
                    "请在智能体设定的「记忆」页操作或升级页面后重试",
                    status_code=409,
                )
            if old_provider_is_memora and old_enabled and expected_revision is None:
                raise McpError(
                    "关闭 Memora 知识库需要带上分配版本（expected_revision），"
                    "请刷新页面后重试",
                    status_code=409,
                )
        else:
            # 没有触及知识库：保持原配置原样。
            target_provider = old_provider
            target_enabled = old_enabled
            target_mode = old_mode
        profile_updates = {
            "memory_enabled": target_enabled,
            "memory_provider": target_provider,
            "memory_mode": target_mode,
        }
    return await replace_bindings(
        session,
        profile,
        list(bindings),
        owner_id=owner_id,
        builtin_owner_id=builtin_owner_id,
        expected_revision=expected_revision,
        expected_type_id=expected_type_id,
        allow_deleted=allow_deleted,
        profile_updates=profile_updates,
    )


async def save_agent_memory(
    session: AsyncSession,
    profile: AgentProfile,
    *,
    enabled: bool | None = None,
    provider: str | None = None,
    mode: str | None = None,
    binding: Binding | None = None,
    binding_provided: bool = False,
    new_protocol: bool = False,
    expected_revision: int | None = None,
    expected_revision_provided: bool = False,
    confirm: bool = False,
    owner_id: str | None = None,
    builtin_owner_id: str | None = None,
    force_revision: bool = False,
    allow_deleted: bool = False,
) -> list[Binding]:
    """PATCH 智能体时的知识库切换入口（与 PUT 共用同一写入逻辑）。

    * 从未改过提供方 / 开关的旧请求：沿用旧行为（只改 Basic Memory），不会隐式
      切换或关闭 Memora；试图用旧请求改动 Memora 时返回 409 提示升级；
    * 新请求可提交 ``memory_provider`` / ``memory_binding`` / ``expected_revision``
      / ``confirm_memory_switch``，与当前完整关系一起算出最终绑定后整笔校验写入。
    """
    existing_links = await _existing_links(session, profile.id)
    existing_bindings = [
        Binding(link.mcp_server_id, link.identity_id) for link in existing_links
    ]
    old_enabled = bool(profile.memory_enabled)
    old_provider = knowledge_base.memory_provider(profile)
    old_mode = knowledge_base.memory_mode(profile)
    all_ids = [item.mcp_server_id for item in existing_bindings]
    if binding is not None:
        all_ids.append(binding.mcp_server_id)
    rows = await _load_server_rows(session, all_ids)
    old_memora = _memory_entries(existing_bindings, rows)
    old_memora_ids = {row.id for _, row in old_memora}

    if provider is not None:
        provider = _validate_memory_provider(provider)
    if mode is not None and mode not in knowledge_base.MEMORY_MODES:
        raise McpError("知识库模式只能是 shared 或 private", status_code=422)

    # 旧客户端（没带任何新协议字段）的兼容路径。
    if old_provider == "memora" and not new_protocol:
        if enabled is not None and bool(enabled) != old_enabled:
            if old_enabled and not enabled:
                raise McpError(
                    "旧版保存接口不能关闭 Memora 知识库，请在智能体设定的「记忆」页操作，"
                    "或升级页面后重试",
                    status_code=409,
                )
            raise McpError(
                "旧版保存接口不能启用 Memora 知识库，请在智能体设定的「记忆」页选择身份，"
                "并带上分配版本后重试",
                status_code=409,
            )
        return await replace_bindings(
            session,
            profile,
            existing_bindings,
            owner_id=owner_id,
            builtin_owner_id=builtin_owner_id,
            expected_revision=expected_revision,
            allow_deleted=allow_deleted,
            profile_updates={
                "memory_enabled": old_enabled,
                "memory_provider": "memora",
                "memory_mode": old_mode,
            },
            force_revision=force_revision,
        )

    target_provider = provider or old_provider
    target_enabled = old_enabled if enabled is None else bool(enabled)
    final_bindings = list(existing_bindings)
    identity_changed = False
    switching_to_memora = False

    if target_provider == "memora":
        target_mode = old_mode  # 切走保留旧 Basic Memory 模式
        if target_enabled:
            target_row: McpServer | None = None
            if binding_provided and binding is not None:
                if not binding.identity_id:
                    raise McpError("Memora 知识库必须选择要使用的身份", status_code=422)
                target_binding = binding
                target_row = rows.get(binding.mcp_server_id)
                if target_row is None and binding.mcp_server_id not in rows:
                    loaded = await _load_server_rows(session, [binding.mcp_server_id])
                    rows.update(loaded)
                    target_row = rows.get(binding.mcp_server_id)
                if (
                    target_row is None
                    or target_row.deleted_at is not None
                    or _server_memory_provider(target_row) != "memora"
                ):
                    raise McpError("选择的不是可用的 Memora 知识库服务", status_code=422)
                if target_row.owner_id != profile.owner_id:
                    raise McpError("资源不存在或无权访问", status_code=404)
            elif old_enabled and old_provider == "memora" and old_memora:
                target_binding = old_memora[0][0]
                target_row = old_memora[0][1]
            elif not old_enabled and old_provider == "memora" and old_memora:
                # 关闭后绑定应已移除；历史脏数据仍有绑定也要求显式重新选择。
                raise McpError(
                    "重新启用 Memora 知识库前请先选择要使用的身份",
                    status_code=422,
                )
            elif old_enabled and old_provider == "memora" and not old_memora:
                raise McpError(
                    "智能体启用了 Memora 知识库但缺少身份绑定，请先选择身份",
                    status_code=409,
                )
            else:
                raise McpError(
                    "启用 Memora 知识库必须选择要使用的身份", status_code=422
                )
            old_binding = old_memora[0][0] if old_memora else None
            switching_to_memora = old_provider != "memora" or not old_enabled
            identity_changed = old_binding is not None and (
                old_binding.identity_id != target_binding.identity_id
                or old_binding.mcp_server_id != target_binding.mcp_server_id
            )
            if old_provider == "memora" and old_enabled and old_binding is None:
                identity_changed = True
            needs_confirm = (old_enabled and old_provider != "memora") or (
                old_enabled and old_provider == "memora" and identity_changed
            )
            if needs_confirm and not confirm:
                raise McpError(
                    "切换知识库提供方或更换 Memora 身份会停用当前知识库，请确认后再保存",
                    status_code=409,
                )
            if (switching_to_memora or identity_changed) and not expected_revision_provided:
                raise McpError(
                    "启用或更换 Memora 知识库需要带上分配版本（expected_revision），"
                    "请刷新页面后重试",
                    status_code=409,
                )
            _validate_memory_capability(profile, "memora")
            final_bindings = _replace_memory_binding(
                existing_bindings, old_memora_ids, target_binding
            )
            _check_legacy_memory_conflict(profile, final_bindings, rows)
        else:
            # 关闭 Memora（或选择 Memora 但保持关闭）：移除对应绑定，保留提供方。
            if old_enabled and old_provider == "memora" and old_memora and not expected_revision_provided:
                raise McpError(
                    "关闭 Memora 知识库需要带上分配版本（expected_revision），"
                    "请刷新页面后重试",
                    status_code=409,
                )
            if old_enabled and old_provider != target_provider and not confirm:
                raise McpError(
                    "切换知识库提供方会停用当前知识库，请确认后再保存",
                    status_code=409,
                )
            final_bindings = _replace_memory_binding(
                existing_bindings, old_memora_ids, None
            )
    else:
        target_provider = "basic_memory"
        if old_provider == "memora":
            # 从 Memora 切回 Basic Memory：保留旧 mode，先确认、再准备项目。
            target_mode = old_mode if mode is None else mode
            if old_enabled and not confirm:
                raise McpError(
                    "从 Memora 切换到 Basic Memory 会停用 Memora 知识库，请确认后再保存",
                    status_code=409,
                )
            if (
                (old_enabled or target_enabled)
                and old_provider != target_provider
                and old_enabled
                and not expected_revision_provided
            ):
                raise McpError(
                    "切换知识库提供方需要带上分配版本（expected_revision），"
                    "请刷新页面后重试",
                    status_code=409,
                )
            if target_enabled:
                _validate_memory_capability(profile, "basic_memory")
                await _ensure_basic_memory_project(profile, target_mode)
            final_bindings = _replace_memory_binding(
                existing_bindings, old_memora_ids, None
            )
        else:
            target_mode = old_mode if mode is None else mode
            if target_enabled and (not old_enabled or target_mode != old_mode):
                _validate_memory_capability(profile, "basic_memory")
                await _ensure_basic_memory_project(profile, target_mode)
            final_bindings = list(existing_bindings)

    state_or_binding_changed = (
        target_enabled != old_enabled
        or target_provider != old_provider
        or _bindings_differ(final_bindings, existing_bindings)
    )
    if (
        (old_provider == "memora" or target_provider == "memora")
        and state_or_binding_changed
        and not expected_revision_provided
    ):
        raise McpError(
            "修改 Memora 知识库配置需要带上分配版本（expected_revision），"
            "请刷新页面后重试",
            status_code=409,
        )

    return await replace_bindings(
        session,
        profile,
        final_bindings,
        owner_id=owner_id,
        builtin_owner_id=builtin_owner_id,
        expected_revision=expected_revision,
        allow_deleted=allow_deleted,
        profile_updates={
            "memory_enabled": target_enabled,
            "memory_provider": target_provider,
            "memory_mode": target_mode,
        },
        force_revision=force_revision,
    )


async def set_agent_mcp_servers(
    session: AsyncSession,
    profile: AgentProfile,
    mcp_ids: list[str],
    *,
    owner_id: str | None = None,
    builtin_owner_id: str | None = None,
    expected_revision: int | None = None,
    expected_type_id: str | None = None,
) -> list[str]:
    """（兼容）整表替换智能体的 MCP 分配；返回实际写入的 id 列表。

    旧接口只认**服务 id**：因此它**不得**新建、换绑或隐式删除身份。

    * 仍在列表里的服务：保留它原有的身份绑定；
    * 列表里少了某个已绑身份的服务 → 409（隐式删除身份）；
    * 列表里多了某个身份服务 → 409（旧接口没法指定身份）。

    本函数**不提交**：提交由 API 入口统一做。
    """
    wanted = list(dict.fromkeys(mcp_ids))
    existing = await _existing_links(session, profile.id)
    existing_by_server = {link.mcp_server_id: link for link in existing}
    for link in existing:
        if link.identity_id and link.mcp_server_id not in wanted:
            row = await session.get(McpServer, link.mcp_server_id)
            if _server_memory_provider(row) == "memora":
                raise McpError(
                    "旧版 MCP 分配接口不能关闭 Memora 知识库，"
                    "请在智能体设定的「记忆」页操作或升级页面后重试",
                    status_code=409,
                )
            raise McpError(
                "这个智能体绑定了独立身份，请先在「MCP」页显式解绑，再移除该服务",
                status_code=409,
            )
    for mcp_id in wanted:
        row = await get_row(session, mcp_id)
        if row is not None and row.auth_mode == "identity" and mcp_id not in existing_by_server:
            raise McpError(
                "独立身份服务需要选择身份，请使用新的绑定接口", status_code=409
            )
    bindings = normalize_bindings(
        [
            Binding(
                mcp_id,
                existing_by_server[mcp_id].identity_id if mcp_id in existing_by_server else None,
            )
            for mcp_id in wanted
        ]
    )
    await save_agent_mcp_assignment(
        session,
        profile,
        bindings,
        form="mcp_ids",
        owner_id=owner_id,
        builtin_owner_id=builtin_owner_id,
        expected_revision=expected_revision,
        expected_type_id=expected_type_id,
    )
    return wanted


async def set_agent_mcp_bindings(
    session: AsyncSession,
    profile: AgentProfile,
    bindings: Sequence[Binding],
    *,
    owner_id: str | None = None,
    builtin_owner_id: str | None = None,
    expected_revision: int | None = None,
    expected_type_id: str | None = None,
    confirm_memory_switch: bool = False,
    allow_deleted: bool = False,
) -> list[Binding]:
    """按**新形态**整表替换智能体的 MCP 绑定（服务 + 身份）。

    与旧接口（只认服务 id）的区别：

    * 能显式指定身份；
    * 空数组 = **明确清空**（旧接口的空数组在缺省时会被当成「没传」）；
    * ``expected_revision`` 不一致直接 409（并发编辑的乐观锁）。

    本函数**不提交**：提交由 API 入口统一做。
    """
    return await save_agent_mcp_assignment(
        session,
        profile,
        normalize_bindings(list(bindings)),
        form="bindings",
        owner_id=owner_id,
        builtin_owner_id=builtin_owner_id,
        expected_revision=expected_revision,
        expected_type_id=expected_type_id,
        confirm_memory_switch=confirm_memory_switch,
        allow_deleted=allow_deleted,
    )


def identity_support_for(type_id: str | None) -> tuple[str, str | None]:
    """某个内核能不能用「独立身份」；没有内核信息时按 ``unknown``。

    能力判断只有一处来源：适配器自己的 :meth:`AgentDefinition.mcp_compatibility`。
    """
    if not type_id:
        return "unknown", None
    compatibility = identity_compatibility(type_id, "http")
    return compatibility.status, compatibility.reason


async def identity_states(
    session: AsyncSession,
    pairs: Sequence[tuple[McpIdentity, McpServer]],
) -> dict[str, str]:
    """一批身份的状态（按身份 id 索引）；凭据表只查一次。

    状态口径与身份管理页一致：endpoint_changed / disabled / needs_key /
    unverified / ready。
    """
    from .mcp_identities import identity_state

    if not pairs:
        return {}
    ids = list({identity.id for identity, _ in pairs})
    rows = (
        await session.execute(
            select(McpIdentityCredential).where(McpIdentityCredential.identity_id.in_(ids))
        )
    ).scalars().all()
    by_identity: dict[str, list[McpIdentityCredential]] = {}
    for row in rows:
        by_identity.setdefault(row.identity_id, []).append(row)
    states: dict[str, str] = {}
    for identity, server in pairs:
        credentials = by_identity.get(identity.id, [])
        active = next((item for item in credentials if item.status == "active"), None)
        states[identity.id] = identity_state(
            identity, server, active=active, credentials=credentials
        )
    return states


async def mcp_servers_for_agent(
    session: AsyncSession,
    profile: AgentProfile,
    *,
    override_ids: list[str] | None = None,
) -> list[McpServerSpec]:
    """智能体在本轮运行中真正生效的 MCP 服务器（只取可分配、可用且启用中的）。

    ``override_ids``：协作域的节点级分配（None = 跟随智能体页面的分配；
    给了列表就以它为准）。安全边界与默认路径完全一致：可分配、可用、启用中、同内核、同归属。
    """
    ids = override_ids if override_ids is not None else await agent_mcp_ids(session, profile.id)
    if not ids:
        return []
    rows = (await session.execute(select(McpServer).where(McpServer.id.in_(ids)))).scalars().all()
    # 旧入口也必须在解密第一项之前检查整个选择集，避免把独立身份当匿名服务。
    if any(row.auth_mode == "identity" for row in rows):
        raise McpError("独立身份服务必须走新的连接准备流程", status_code=409)
    by_id = {row.id: row for row in rows}
    specs: list[McpServerSpec] = []
    for mcp_id in ids:
        row = by_id.get(mcp_id)
        if row is None or row.deleted_at is not None or not row.available or not row.enabled:
            continue
        preset = builtin_by_key(row.builtin_key)
        if preset is not None and not preset.assignable:
            # 平台内部能力由运行层按 context 注入，不经过普通分配（历史误分配也忽略）。
            continue
        if row.type_id is not None and row.type_id != profile.type_id:
            continue
        # 归属与「智能体分配」是同一套口径（见 set_agent_mcp_servers）：平台通用服务器
        # 只能引用自己的，内置服务器按用户各播种一份也只能引用自己那一份。节点级覆盖
        # 不能绕过它 —— 否则协作图能借别人的服务器（env / headers 含密钥）带进一次运行。
        if profile.owner_id is not None:
            if row.type_id is None and row.owner_id != profile.owner_id:
                continue
            if row.builtin_key is not None and row.owner_id != profile.owner_id:
                continue
        specs.append(spec_from_row(row))
    return specs


def spec_from_row(row: McpServer) -> McpServerSpec:
    """把库里的行翻译成适配器要的 :class:`McpServerSpec`（这里是唯一解密的地方）。"""
    if row.auth_mode == "identity":
        raise McpError("独立身份服务必须走受限读取流程", status_code=409)
    if row.auth_mode == "none" and (row.env_encrypted or row.headers_encrypted):
        raise McpError("无鉴权服务中仍有凭据，请检查服务配置", status_code=409)
    return McpServerSpec(
        name=row.name,
        slug=row.slug,
        description=row.description or "",
        transport=row.transport,
        command=row.command,
        args=list(row.args or []),
        url=row.url,
        env=_decrypt_pairs(row.env_encrypted),
        headers=_decrypt_pairs(row.headers_encrypted),
        type_id=row.type_id,
        source_kind=row.source_kind,
    )


def read_view(row: McpServer, *, used_by: int = 0, type_name: str | None = None) -> dict[str, Any]:
    """给界面的只读视图：密钥只给键名与掩码，永远没有明文。"""
    builtin = builtin_by_key(row.builtin_key)
    internal = builtin is not None and not builtin.assignable
    masked = mask_pairs(row.env_encrypted)
    note = row.note
    if internal and not note:
        note = "平台内部能力：运行时按轮自动挂载，无需分配或编辑。"
    # 普通服务器只回真正有值的键（空值键由 _decrypt_pairs 过滤掉，保持原有界面口径）；
    # 内置服务器的参数键即使还没填值也要回给界面：用户得先看到「平台地址 / 令牌」
    # 这些待填项，才知道该配什么。
    env_keys = set(_decrypt_pairs(row.env_encrypted).keys())
    if builtin is not None:
        env_keys.update(param.key for param in builtin.params)
    return {
        "id": row.id,
        "name": row.name,
        "slug": row.slug,
        "description": row.description or "",
        "type_id": row.type_id,
        "type_name": type_name,
        "source_kind": row.source_kind,
        "source_label": "平台内置" if builtin is not None else SOURCE_LABELS.get(
            row.source_kind, row.source_kind
        ),
        "transport": row.transport,
        "command": row.command,
        "args": list(row.args or []),
        "url": row.url,
        "env_keys": sorted(env_keys),
        "env_preview": masked,
        "header_keys": sorted(_decrypt_pairs(row.headers_encrypted).keys()),
        "header_preview": mask_pairs(row.headers_encrypted),
        "enabled": bool(row.enabled),
        "available": bool(row.available),
        "note": note,
        # 平台内部能力（任务进度卡）只在目录里展示：不能分配、不能编辑。
        "assignable": True if builtin is None else builtin.assignable,
        "editable": (
            row.source_kind == PLATFORM_SOURCE
            and row.type_id is None
            and not internal
        ),
        "used_by_agents": used_by,
        #: 内置服务器的稳定标识与参数说明；普通服务器为 None / 空数组。
        "builtin_key": row.builtin_key,
        "builtin_params": builtin.params_view(masked) if builtin is not None else [],
        # --- 独立身份相关；末四项由服务声明决定（普通服务为 false / null / 空串）---
        "auth_mode": str(row.auth_mode or AUTH_SHARED),
        "auth_schema": dict(row.auth_schema or {}),
        "binding_policy": str(row.binding_policy or "reusable"),
        "endpoint_revision": int(row.endpoint_revision or 1),
        # 换址：平台新建的服务由用户自己维护；内置 HTTP 项（Memora）由声明放开。
        # 扫描项与其余内置项的连接方式由它们自己说了算，一律不可换址。
        "endpoint_editable": (
            row.source_kind == PLATFORM_SOURCE and row.type_id is None and builtin is None
        ) or bool(builtin is not None and builtin.endpoint_editable),
        # 地址格式提示（只在声明过的内置项上有值，界面直接展示给用户）。
        "endpoint_hint": builtin.endpoint_hint if builtin is not None else "",
        "supports_verification": bool(
            builtin is not None and builtin.verification_kind
        ),
        "memory_provider": builtin.memory_provider if builtin is not None else None,
    }


def _bridge_context(
    definition: AgentDefinition | Any = None,
    scope: Any = None,
) -> McpBridgeContext:
    """按执行端**已有验证记录**生成无密上下文；无证据保持保守 unknown。

    * 不再把本机隔离 / 凭据交付 / 回环可达 / 续接刷新直接写成 True；
    * 执行端事实按设备、可执行文件指纹、启动模式与平台核对（见
      ``runtime/mcp_bridge_evidence.py``），失效即退回保守值；
    * 兼容旧的 ``_bridge_context(scope)`` 调用：首个参数不是适配器定义时按范围处理。
    """
    if scope is None and definition is not None and not isinstance(
        definition, AgentDefinition
    ):
        scope = definition
        definition = None
    from . import mcp_bridge_evidence

    return mcp_bridge_evidence.resolve_bridge_context(definition, scope)


def route_preview_for_row(
    row: McpServer,
    type_id: str,
    *,
    definition: AgentDefinition | None = None,
) -> dict[str, Any]:
    """把一行服务与一个内核投影成静态路由预览（只读、无密、不触发探测）。

    批量预览接口与 ``AgentMcpBrief.route_preview`` 共用这一份输出投影；
    不读凭据、不调用 ``availability()``、不启动任何子进程。
    """
    if definition is None:
        try:
            from ..agents import get_agent

            definition = get_agent(type_id)
        except KeyError:
            definition = None
    auth_mode = str(row.auth_mode or AUTH_SHARED)
    is_identity = auth_mode == AUTH_IDENTITY
    request = mcp_routing.RouteRequest(
        ref=f"preview:{type_id}:{row.id}",
        slug=row.slug,
        source_kind=row.source_kind,
        transport=row.transport,
        auth_mode=auth_mode,
        required=is_identity,
        capabilities=("tools",) if is_identity else (),
        source_type_id=row.type_id,
        available=bool(row.available),
        enabled=bool(row.enabled),
        builtin=row.builtin_key is not None,
    )
    preset = builtin_by_key(row.builtin_key)
    assignable = True if preset is None else bool(preset.assignable)
    preview = mcp_routing.route_preview(
        definition,
        request,
        available=bool(row.available),
        enabled=bool(row.enabled),
        assignable=assignable,
        source_ok=(row.type_id is None or row.type_id == type_id),
        sse_bridge_enabled=bool(get_settings().mcp_sse_bridge),
        bridge_context=_bridge_context(definition) if get_settings().mcp_sse_bridge else None,
    )
    return {
        "type_id": type_id,
        "mcp_server_id": row.id,
        "native_status": preview.native_status,
        "route": preview.route,
        "target_transport": preview.target_transport,
        "reason_code": preview.reason_code,
        "reason": preview.reason,
        "can_add": preview.can_add,
    }


# --- 物化 -------------------------------------------------------------------


def _task_card_endpoint() -> str:
    """内部写卡接口地址（stdio 子进程与服务同机）。"""
    base = get_settings().public_base_url_value.rstrip("/")
    if base.endswith("/api"):
        return f"{base}/internal/task-cards/update"
    return f"{base}/api/internal/task-cards/update"


def _task_card_spec() -> McpServerSpec:
    """平台内部的任务进度卡 server；令牌不在这里，靠家目录里的凭据文件。"""
    return McpServerSpec(
        name="任务进度卡",
        slug=INTERNAL_TASK_CARD_SLUG,
        description="平台内置：更新当前对话的任务进度卡",
        transport="stdio",
        command=sys.executable or "python3",
        args=[str(TASK_CARD_SCRIPT)],
        env={
            "CODA_TASK_CARD_API": _task_card_endpoint(),
            "CODA_TASK_CARD_TIMEOUT": "10",
        },
    )


async def _selection_reader(
    scope: McpScope, item: McpSelection
) -> McpServerSpec:
    """受限读取：重新核对归属、启用、版本、绑定与凭据，然后才解密。

    用**短读会话**：它能看到已提交的最新数据，不会拿旧快照里的凭据继续跑。
    """
    if not scope.same_run(item.scope):
        raise McpError("本轮选择的范围对不上，请重试", status_code=409)
    async with SessionLocal() as short:
        profile = await short.get(AgentProfile, scope.profile_id)
        # 历史对话可继续使用共享项，已软删智能体不能再用身份授权。
        if profile is None or (item.is_identity and profile.deleted_at is not None):
            raise McpError("这个智能体已不存在，请重新分配", status_code=409)
        if profile.owner_id != scope.owner_id:
            raise McpError("智能体归属已变化，请重新选择", status_code=403)
        if int(profile.mcp_revision or 0) != int(item.profile_revision):
            # 选择之后有人改了分配：这一轮的选择已经过期。
            raise McpError("这个智能体的 MCP 分配已经变了，请重试", status_code=409)
        server = await short.get(McpServer, item.service_id)
        if server is None or server.deleted_at is not None:
            raise McpError("这个 MCP 服务已不存在，请重新分配", status_code=409)
        if (
            server.auth_mode != item.auth_mode or server.type_id != item.source_type_id
            or server.source_kind != item.source_kind or server.slug != item.slug
            or server.transport != item.transport
        ):
            raise McpError("MCP 服务配置已变化，请重新准备", status_code=409)
        # 扫描项的共享边界是本轮已匹配的内核。平台服务和独立身份仍严格归属。
        shared_scan = (
            server.auth_mode == "shared" and server.type_id is not None
            and server.builtin_key is None
        )
        if not shared_scan and server.owner_id != scope.owner_id:
            raise McpError("这个 MCP 服务不再属于你，请重新分配", status_code=403)
        if not server.enabled or not server.available:
            raise McpError(f"「{server.name}」已停用，请先在「MCP」页启用", status_code=409)
        if int(server.endpoint_revision or 1) != int(item.endpoint_revision):
            raise McpError(f"「{server.name}」的地址已变更，请重新分配", status_code=409)
        if item.is_identity:
            return await _read_identity_spec(short, scope, item, server)
        # 共享 / 无鉴权：沿用旧的构造与解密语义。
        spec = spec_from_row(server)
        spec.required = bool(item.required)
        return spec


async def _read_identity_spec(
    session: AsyncSession, scope: McpScope, item: McpSelection, server: McpServer
) -> McpServerSpec:
    """身份级连接的受限读取：只解密**当前那一枚**凭据，绝不退回匿名。"""
    link = (
        await session.execute(
            select(AgentMcpServer).where(
                AgentMcpServer.agent_profile_id == scope.profile_id,
                AgentMcpServer.mcp_server_id == item.service_id,
                AgentMcpServer.identity_id == item.identity_id,
            )
        )
    ).scalars().first()
    if link is None or bool(link.exclusive) != (server.binding_policy == "exclusive"):
        raise McpError("这个身份的绑定已经变了，请重试", status_code=409)
    identity = await session.get(McpIdentity, item.identity_id)
    if identity is None or identity.deleted_at is not None:
        raise McpError("这个身份已不存在，请重新分配", status_code=409)
    if identity.owner_id != scope.owner_id or identity.mcp_server_id != server.id:
        raise McpError("这个身份不再属于你，请重新分配", status_code=403)
    if int(identity.version or 1) != int(item.identity_version):
        raise McpError("这个身份刚刚变更过，请重试", status_code=409)
    if not identity.enabled:
        raise McpError(f"身份「{identity.name}」已停用，请先在「MCP」页启用", status_code=409)
    credential = (
        await session.execute(
            select(McpIdentityCredential).where(
                McpIdentityCredential.identity_id == item.identity_id,
                McpIdentityCredential.status == "active",
            )
        )
    ).scalars().first()
    if credential is None:
        raise McpError(f"身份「{identity.name}」没有可用的凭据（待换钥）", status_code=409)
    if credential.id != item.credential_id:
        raise McpError(f"身份「{identity.name}」的凭据已经换了，请重试", status_code=409)
    if credential.expires_at is not None and credential.expires_at <= datetime.now(timezone.utc):
        raise McpError(f"身份「{identity.name}」的凭据已过期（待换钥）", status_code=409)
    if int(credential.verified_revision) != int(server.endpoint_revision or 1):
        raise McpError(f"「{server.name}」的地址已变更，请重新验证这个身份", status_code=409)
    url = (server.url or "").strip()
    normalize_endpoint(url)
    secret = decrypt(credential.secret_encrypted)
    if not secret:
        # 解不开就停：绝不退回匿名（那等于拿别人的服务在跑）。
        raise McpError(f"身份「{identity.name}」的凭据无法解密，请重新录入", status_code=422)
    return McpServerSpec(
        name=server.name,
        slug=server.slug,
        description=server.description or "",
        transport=server.transport,
        url=url,
        headers={"Authorization": f"Bearer {secret}"},
        source_kind=server.source_kind,
        required=True,
    )


def _reader_factory(scope: McpScope) -> Callable[[McpSelection], PrepareReader]:
    """读取闭包工厂：每一项都绑定自己的项与真实范围（不接受任意 id）。"""

    def _for(item: McpSelection) -> PrepareReader:
        async def _read() -> McpServerSpec:
            return await _selection_reader(scope, item)

        return _read

    return _for


def _task_card_request() -> mcp_routing.RouteRequest:
    return mcp_routing.RouteRequest(
        ref="internal:task-card",
        slug=INTERNAL_TASK_CARD_SLUG,
        source_kind="internal",
        transport="stdio",
        auth_mode=AUTH_NONE,
        required=False,
        capabilities=("tools",),
    )


def task_card_route_allowed(definition: AgentDefinition) -> bool:
    """内部任务进度卡（stdio）在本内核上是否有一条可走的路径。"""
    if not definition.capabilities.mcp:
        return False
    decision = mcp_routing.plan_connections(definition, [_task_card_request()])[0]
    return decision.route == mcp_routing.ROUTE_DIRECT


async def _prepare_legacy_specs(
    session: AsyncSession,
    definition: AgentDefinition,
    profile: AgentProfile,
    *,
    override_ids: list[str] | None,
) -> tuple[list[McpServerSpec], list[str]]:
    """旧路径（没有 scope / selections）的无密先选：只对有效项取密并构造规格。

    旧路径不开放独立身份或桥接：遇到身份服务明确拒绝；共享 / 无鉴权项先按
    元数据走同一套路由决策，再逐项解密。
    """
    ids = (
        list(dict.fromkeys(str(item) for item in override_ids))
        if override_ids is not None
        else await agent_mcp_ids(session, profile.id)
    )
    if not ids:
        return [], []
    rows = (
        await session.execute(select(McpServer).where(McpServer.id.in_(ids)))
    ).scalars().all()
    if any(str(row.auth_mode or AUTH_SHARED) == AUTH_IDENTITY for row in rows):
        raise McpError("独立身份服务必须走新的连接准备流程", status_code=409)
    by_id = {row.id: row for row in rows}
    candidates: list[McpServer] = []
    for mcp_id in ids:
        row = by_id.get(mcp_id)
        if row is None or row.deleted_at is not None or not row.available or not row.enabled:
            continue
        preset = builtin_by_key(row.builtin_key)
        if preset is not None and not preset.assignable:
            continue
        if row.type_id is not None and row.type_id != profile.type_id:
            continue
        if profile.owner_id is not None:
            if row.type_id is None and row.owner_id != profile.owner_id:
                continue
            if row.builtin_key is not None and row.owner_id != profile.owner_id:
                continue
        candidates.append(row)
    if not candidates:
        return [], []
    requests = [
        mcp_routing.RouteRequest(
            ref=f"legacy:{index}:{row.id}",
            slug=row.slug,
            source_kind=row.source_kind,
            transport=row.transport,
            auth_mode=str(row.auth_mode or AUTH_SHARED),
            required=False,
            source_type_id=row.type_id,
            available=bool(row.available),
            enabled=bool(row.enabled),
            builtin=row.builtin_key is not None,
        )
        for index, row in enumerate(candidates)
    ]
    decisions = mcp_routing.plan_connections(definition, requests)
    warnings: list[str] = []
    seen_warnings: set[str] = set()
    specs: list[McpServerSpec] = []
    for row, decision in zip(candidates, decisions):
        action = mcp_routing.route_action(decision, operation=mcp_routing.OP_RUN)
        if action == mcp_routing.ACTION_REJECT:
            raise McpError(
                f"「{row.name}」{decision.reason or '这个内核不支持它'}",
                status_code=422,
            )
        if action == mcp_routing.ACTION_SKIP:
            message = f"已跳过 MCP「{row.name}」：{decision.reason or '此内核无法使用它'}"
            if message not in seen_warnings:
                seen_warnings.add(message)
                warnings.append(message)
            continue
        if action == mcp_routing.ACTION_WARN and decision.reason:
            message = f"MCP「{row.name}」：{decision.reason}"
            if message not in seen_warnings:
                seen_warnings.add(message)
                warnings.append(message)
        spec = spec_from_row(row)
        spec.required = False
        specs.append(spec)
    return specs, warnings


def _audit_mount(
    expected: Sequence[McpServerSpec],
    mount: McpMount,
    *,
    label: str,
    must_mount: frozenset[str] = frozenset(),
) -> tuple[list[str], list[McpServerSpec]]:
    """对照计划核实适配器上报的挂载结果。

    返回 ``(告警, 被遗漏的可选项)``；必需项遗漏、多出服务、重复键或名称覆盖
    直接抛错。``mounted_names is None`` 表示适配器尚未上报，按过渡期兼容处理
    （不标成已核实，也不据此失败）。
    """
    names = mount.mounted_names
    if names is None:
        return [], []
    expected_by_slug: dict[str, McpServerSpec] = {}
    for spec in expected:
        if spec.slug in expected_by_slug:
            raise McpError(
                f"{label}里有两个同名的 MCP 服务「{spec.slug}」，请只保留一个",
                status_code=409,
            )
        expected_by_slug[spec.slug] = spec
    actual_keys: dict[str, str] = {}
    for slug, key in names.items():
        if key in actual_keys and actual_keys[key] != slug:
            raise McpError(
                f"{label}里「{actual_keys[key]}」与「{slug}」写成了同一个配置键「{key}」，"
                "请修改其中一个服务的标识",
                status_code=409,
            )
        actual_keys[key] = slug
    unexpected = [slug for slug in names if slug not in expected_by_slug]
    if unexpected:
        raise McpError(
            f"{label}多出了未分配的 MCP 服务：{'、'.join(unexpected[:5])}",
            status_code=409,
        )
    warnings: list[str] = []
    missing_optional: list[McpServerSpec] = []
    for spec in expected:
        if spec.slug in names:
            continue
        if spec.required or spec.slug in must_mount:
            raise McpError(
                f"{label}缺少必需的 MCP 服务「{spec.name}」（{spec.slug}）",
                status_code=409,
            )
        missing_optional.append(spec)
        warnings.append(
            f"内核没有写入可选的 MCP 服务「{spec.name}」（{spec.slug}），已从本轮剔除"
        )
    return warnings, missing_optional


def _audit_mount_and_rerender(
    expected: Sequence[McpServerSpec],
    mount: McpMount,
    *,
    label: str,
    render_mount: Callable[[Sequence[McpServerSpec]], McpMount | None],
    must_mount: frozenset[str] = frozenset(),
    has_old_files: bool = False,
) -> tuple[McpMount | None, list[McpServerSpec], list[str]]:
    """首轮核实；可选项遗漏时剔除后重渲染一次，仍不一致就停止。"""
    warnings, missing = _audit_mount(
        expected, mount, label=label, must_mount=must_mount
    )
    if not missing:
        return mount, list(expected), warnings
    missing_slugs = {spec.slug for spec in missing}
    remaining = [spec for spec in expected if spec.slug not in missing_slugs]
    # 关键：必须用**剔除后的剩余项**重渲染，而不是拿原 ctx.mcp_servers 再渲染一遍。
    refreshed = render_mount(remaining)
    if refreshed is None:
        if any(spec.required for spec in remaining) or must_mount:
            raise McpError(
                f"{label}重新生成失败，必需服务无法挂载", status_code=409
            )
        if has_old_files:
            # 第二次渲染失败但隔离目录里已有旧配置：不能假装剩余项已挂载并让内核
            # 读到上一轮的旧文件，否则清单与实际配置分叉（R3）。
            raise McpError(
                f"{label}重新生成失败且旧配置可能残留，已拒绝启动，请检查隔离目录",
                status_code=409,
            )
        # 没有旧文件可残留时也不把剩余项当成已挂载。
        return None, [], warnings
    second_warnings, still_missing = _audit_mount(
        remaining, refreshed, label=label, must_mount=must_mount
    )
    if still_missing:
        names = "、".join(spec.slug for spec in still_missing[:5])
        raise McpError(
            f"{label}重新生成后仍与挂载计划不一致（缺少：{names}），已停止启动",
            status_code=409,
        )
    return refreshed, remaining, [*warnings, *second_warnings]


def _check_bridge_kernel_spec(
    item: McpSelection,
    upstream: McpServerSpec,
    kernel: McpServerSpec,
    lease: Any,
) -> None:
    """第二次核对：计划引用、原始 slug、必需性、局部端点、租约与 scope。"""
    if (
        not isinstance(kernel, McpServerSpec)
        or kernel.slug != item.slug
        or kernel.slug != upstream.slug
        or kernel.required != bool(item.required)
        or kernel.required
        or kernel.transport != "http"
        or not kernel.managed_bridge
    ):
        raise McpError("本机桥接内核规格与计划不一致，已拒绝启动", status_code=409)
    if (
        lease.service_id != item.service_id
        or lease.slug != item.slug
        or not lease.scope.same_run(item.scope)
        or lease.profile_id != item.scope.profile_id
        or lease.owner_id != item.scope.owner_id
    ):
        raise McpError("本机桥接租约与执行范围不一致，已拒绝启动", status_code=409)
    base_url = "http://127.0.0.1:"
    if (
        not (kernel.url or "").startswith(base_url)
        or not (kernel.url or "").endswith("/mcp")
        or kernel.url == upstream.url
    ):
        raise McpError("本机桥接端点不合法，已拒绝启动", status_code=409)
    auth = (kernel.headers or {}).get("Authorization")
    if auth != f"Bearer {lease.ticket}":
        raise McpError("本机桥接票据与租约不一致，已拒绝启动", status_code=409)
    if upstream.url and upstream.url in (kernel.description or ""):
        raise McpError("本机桥接规格暴露了上游地址，已拒绝启动", status_code=409)


def _reject_bridge_secrets_in_files(
    specs: Sequence[McpServerSpec], mount: McpMount, *, label: str
) -> None:
    """桥接票据只允许经环境变量交付：任何落盘文件（含含密受管文件）都不许出现。"""
    values = [
        value
        for spec in specs
        if spec.managed_bridge
        for value in mcp_secret_values(spec.env, spec.headers, spec.url)
    ]
    if not values:
        return
    for content in (
        *(mount.files or {}).values(),
        *(mount.workspace_files or {}).values(),
    ):
        if any(value in content for value in values):
            raise McpError(
                f"{label}把本机桥接票据写进了配置文件，票据只能经环境变量交付，已阻止启动",
                status_code=409,
            )


def _bridge_failure_reason(exc: Exception) -> str:
    """把桥接初始化异常归类成可公开的短原因，绝不拼接任意异常原文（R9）。"""
    from . import mcp_bridge

    if isinstance(exc, mcp_bridge.BridgeError):
        # BridgeError 文案由框架固定生成，不含地址 / 令牌；仍做长度上限保护。
        return (str(exc) or "桥接初始化失败")[:160]
    return f"桥接初始化失败（{type(exc).__name__}）"


async def _apply_bridge_plan(
    batch: Any,
    *,
    scope: McpScope,
    ctx: AgentContext,
    cleanup: mcp_secrets.CleanupRecord | None,
    warnings: list[str],
) -> list[McpServerSpec]:
    """把桥接决策转换成内核侧规格与受管租约；失败的可选项告警并剔除。"""
    if not any(
        decision.route == mcp_routing.ROUTE_BRIDGE for decision in batch.decisions
    ):
        return list(batch.specs)
    from . import mcp_bridge

    if cleanup is None:
        raise McpError("本机桥接缺少本轮清理记录，已拒绝启动", status_code=409)
    timeout = getattr(ctx, "mcp_bridge_timeout_seconds", None)
    if timeout is None:
        timeout = get_settings().run_timeout_seconds
    operation_timeout = float(timeout) if timeout and timeout > 0 else None
    specs: list[McpServerSpec] = []
    created: list[str] = []
    try:
        for item, upstream, decision in zip(
            batch.selections, batch.specs, batch.decisions
        ):
            if decision.route != mcp_routing.ROUTE_BRIDGE:
                specs.append(upstream)
                continue
            try:
                lease = await mcp_bridge.create_lease(
                    upstream_spec=upstream,
                    selection=item,
                    scope=scope,
                    operation_timeout=operation_timeout,
                    network_mode=str(getattr(ctx, "network_mode", "inherit") or "inherit"),
                    network_proxy=getattr(ctx, "network_proxy", None),
                )
            except Exception as exc:  # noqa: BLE001 - 可选桥接失败只告警并剔除
                warnings.append(
                    f"本机桥接不可用，已跳过 MCP「{item.name}」："
                    f"{_bridge_failure_reason(exc)}"
                )
                continue
            created.append(lease.lease_id)
            cleanup.bridge_lease_ids.append(lease.lease_id)
            kernel = mcp_bridge.manager.kernel_spec(lease, upstream)
            _check_bridge_kernel_spec(item, upstream, kernel, lease)
            specs.append(kernel)
    except BaseException:
        await mcp_bridge.release_leases(created)
        for lease_id in created:
            with contextlib.suppress(ValueError):
                cleanup.bridge_lease_ids.remove(lease_id)
        raise
    return specs


async def prepare_mcp_home(
    session: AsyncSession,
    definition: AgentDefinition,
    profile: AgentProfile,
    conversation: Any,
    ctx: AgentContext,
    *,
    scope_id: str | None = None,
    override_ids: list[str] | None = None,
    task_card_context_id: str | None = None,
    include_memory: bool = True,
    scope: McpScope | None = None,
    selections: list[McpSelection] | None = None,
    prepare_one: PrepareOne | None = None,
    cleanup: mcp_secrets.CleanupRecord | None = None,
) -> list[str]:
    """把分配到的 MCP 服务器写进该内核的隔离目录，并把结果写回 ``ctx``。

    ``scope_id`` 是隔离目录的作用域（默认用对话 id；协作运行会传运行 id）。
    ``override_ids`` 是协作域的节点级 MCP 分配（None = 跟随智能体页面）。
    ``task_card_context_id`` 非空时追加平台内部的任务卡 server（只对声明了
    ``Capabilities.mcp`` 的内核生效）。运行配置只写进隔离目录；「MCP」页里那条
    只是不可分配的展示项，不参与这里的物化。
    ``include_memory=False`` 用于平台内部的一次性调用：不需要知识库，也不该为它
    起一个 bm 子进程 / 查项目。
    ``scope`` / ``selections`` 是本轮**已经选好**的 MCP 选择（见
    :mod:`app.runtime.mcp_execution`）：给了就直接用，不再重新查询分配。
    返回需要提示给用户的说明/告警（由运行层作为 ``log`` 事件暴露）。
    ``ctx.auxiliary=True``（平台内部一次性调用）直接不挂任何 MCP：既不查分配，
    也不写配置，避免 CLI 内核因读到配置而启动一堆子进程。
    """
    if ctx.auxiliary or (scope is not None and scope.scenario is McpScenario.AUXILIARY):
        ctx.mcp_servers = []
        return []
    if scope is not None:
        if (
            profile is None or scope.profile_id != profile.id
            or ctx.agent_id != scope.profile_id or scope.owner_id != profile.owner_id
        ):
            raise McpError("本轮智能体与执行范围不一致，请刷新重试", status_code=409)
        if selections is None:
            selections = await resolve_bindings(session, scope, profile, override_ids=override_ids)
    if (
        include_memory
        and profile is not None
        and knowledge_base.uses_memora(profile)
        and not ctx.auxiliary
    ):
        # 启用 Memora 却缺少可用绑定 / 身份 / 凭据时明确失败，绝不降级成无工具运行。
        # 节点级覆盖排除了 Memora 时该口径返回 None（只影响本轮，不写数据库）。
        if selections is not None and override_ids is None:
            # 调用方已经解析出无密选择（普通对话 / 召唤等）：直接复用，避免重复查库。
            memory_turn_from_selections(
                profile,
                selections,
                scenario=scope.scenario if scope is not None else McpScenario.CHAT,
                strict=True,
            )
        elif session is not None:
            await memory_turn_for_metadata(
                session,
                profile,
                override_ids=override_ids,
                scenario=scope.scenario if scope is not None else McpScenario.CHAT,
                strict=True,
            )
    warnings: list[str] = []
    task_card_allowed = task_card_route_allowed(definition)
    internal_task_card = bool(task_card_context_id) and task_card_allowed
    if task_card_context_id and definition.capabilities.mcp and not task_card_allowed:
        warnings.append(
            f"内核「{definition.name}」没有可用的任务进度卡 MCP 路径，本轮使用围栏协议"
        )
    add_memory = include_memory and profile is not None and knowledge_base.uses_basic_memory(profile)
    memory_candidates = (
        agent_memory.memory_transport_candidates(profile, definition)
        if add_memory and profile is not None
        else []
    )
    if selections is not None:
        # 传入的选择必须属于本轮：**每一项**都要核对范围（只看第一条不够）。
        for item in selections:
            if scope is None or not scope.same_run(item.scope):
                raise McpError("本轮选择的范围对不上，请重试", status_code=409)
            if not item.required:
                continue
            if internal_task_card and item.slug == INTERNAL_TASK_CARD_SLUG:
                raise McpError("必需服务与任务进度卡同名，请修改标识", status_code=409)
            if add_memory and agent_memory.is_memory_spec(
                McpServerSpec(name=item.name, slug=item.slug)
            ):
                raise McpError("必需服务与 Basic Memory 同名，请修改标识", status_code=409)
        if selections:
            assert scope is not None
            bridge_enabled = bool(get_settings().mcp_sse_bridge)
            batch = await prepare_connection_batch_plan(
                selections,
                definition=definition,
                reader_for=_reader_factory(scope),
                prepare_one=prepare_one or prepare_native,
                sse_bridge_enabled=bridge_enabled,
                bridge_context=_bridge_context(definition, scope) if bridge_enabled else None,
            )
            warnings.extend(batch.warnings)
            ctx.mcp_servers = await _apply_bridge_plan(
                batch, scope=scope, ctx=ctx, cleanup=cleanup, warnings=warnings
            )
        else:
            ctx.mcp_servers = []
    else:
        # 旧路径：共享服务照旧处理，但**独立身份服务必须走新的受限读取**。
        # 否则它会被当成没有鉴权材料的普通服务连出去（等于匿名访问）。
        if scope is None and session is not None and profile is not None:
            ctx.mcp_servers, legacy_warnings = await _prepare_legacy_specs(
                session, definition, profile, override_ids=override_ids
            )
            warnings.extend(legacy_warnings)
        else:
            # 不传 profile/session 的挂载单测：仍允许通过测试替身直接提供规格。
            ctx.mcp_servers = await mcp_servers_for_agent(
                session, profile, override_ids=override_ids
            )
    # 平台知识库：智能体开了就按模式自动挂一条 Basic Memory MCP，无需在 MCP 页分配。
    if add_memory:
        # 读取后才能识别的旧式手工 Basic Memory 形状也要在挂载前二次核对。
        if any(s.required and agent_memory.is_memory_spec(s) for s in ctx.mcp_servers):
            raise McpError("必需服务与 Basic Memory 冲突，请重新分配", status_code=409)
        # 旧部署可能手工分配过 Basic Memory；平台知识库启用时以平台这份为准，
        # 按 is_memory_spec（slug 或真实命令特征）过滤，不只按名字删除。
        ctx.mcp_servers = [
            spec for spec in ctx.mcp_servers if not agent_memory.is_memory_spec(spec)
        ]
        if not definition.capabilities.mcp:
            warnings.append(
                f"「{profile.name}」启用了知识库，但内核 {definition.name} 不支持 MCP，本轮未挂载。"
            )
        elif not memory_candidates:
            warnings.append(
                f"知识库未挂载：内核「{definition.name}」不支持 Basic Memory 所需的 MCP 传输方式。"
            )
        else:
            try:
                await agent_memory.ensure_project(profile)
                memory = await agent_memory.memory_spec(
                    profile, allowed_transports=memory_candidates
                )
            except memory_settings.MemoryNotInstalledError as exc:
                warnings.append(f"知识库未挂载：{exc}")
            except memory_settings.MemorySettingsError as exc:
                warnings.append(f"知识库项目准备失败，本轮未挂载：{exc}")
            else:
                if memory.transport not in memory_candidates:
                    raise McpError(
                        "知识库返回的 MCP 协议不在本轮允许的候选范围内", status_code=409
                    )
                ctx.mcp_servers.append(memory)
    if internal_task_card:
        # 用户若恰好建了同名服务器，内部能力优先（配置里的键会互相覆盖）。
        # 但**必需项**不能被内部能力挤掉：那会让这一轮悄悄少一个必用的服务。
        shadowed = [spec for spec in ctx.mcp_servers if spec.slug == INTERNAL_TASK_CARD_SLUG]
        if any(spec.required for spec in shadowed):
            raise McpError(
                "一个必需项与平台内部的任务进度卡同名，无法挂载，请改掉它的标识",
                status_code=409,
            )
        ctx.mcp_servers = [
            spec for spec in ctx.mcp_servers if spec.slug != INTERNAL_TASK_CARD_SLUG
        ]
        ctx.mcp_servers.append(_task_card_spec())
    def render_mount(specs: Sequence[McpServerSpec] | None = None) -> McpMount | None:
        # 剔除可选项后重渲染时，先按剩余项更新本轮清单，保证写入与计划一致；
        # 渲染返回 None 时清空清单，不能把剩余项当成已挂载。
        if specs is not None:
            ctx.mcp_servers = list(specs)
        try:
            result = definition.mcp_mount(ctx)
        except Exception:
            # 配置渲染可能在异常中携带整份含密配置，不能直接传给接口。
            raise McpError("生成内核 MCP 配置失败，请检查服务配置", status_code=409) from None
        if result is None and specs is not None:
            ctx.mcp_servers = []
        return result

    def home_may_hold_old_files(home_name: str) -> bool:
        """隔离目录里是否可能残留上一轮配置（无法安全读取时按可能残留处理）。"""
        if ctx.home_dir:
            candidate = Path(ctx.home_dir)
        else:
            previous_scope = scope_id or getattr(conversation, "id", None)
            if not previous_scope:
                return False
            candidate = home_for(previous_scope, home_name)
        try:
            if not candidate.exists() or candidate.is_symlink():
                return False
            return any(candidate.iterdir())
        except OSError:
            return True

    mount = render_mount()
    if mount is None:
        if internal_task_card:
            raise McpError(
                "内核没有可写入的 MCP 配置位置，任务进度卡无法挂载", status_code=409
            )
        if any(spec.required for spec in ctx.mcp_servers):
            # 必需项没有落点 = 这一轮的必用服务起不来：明确失败，不降级成告警。
            raise McpError(
                f"内核「{definition.name}」没有可写入的 MCP 配置位置，必需项无法挂载",
                status_code=409,
            )
        if add_memory and definition.capabilities.mcp:
            warnings.append("内核没有可写入的 MCP 配置位置，知识库本轮未挂载。")
        elif ctx.mcp_servers:
            warnings.append(f"内核「{definition.name}」没有 MCP 配置位置，本轮未挂载共享服务。")
        return warnings
    mount, ctx.mcp_servers, mount_warnings = _audit_mount_and_rerender(
        ctx.mcp_servers,
        mount,
        label="内核 MCP 配置",
        render_mount=render_mount,
        must_mount=frozenset({INTERNAL_TASK_CARD_SLUG}) if internal_task_card else frozenset(),
        has_old_files=home_may_hold_old_files(mount.home_name),
    )
    warnings.extend(mount_warnings)
    if mount is None:
        return warnings
    _reject_bridge_secrets_in_files(ctx.mcp_servers, mount, label="内核 MCP 配置")
    # 内置服务器已分配但参数没填：提前提示，别等模型调用工具时才撞墙。
    # 只有真的分配了服务器才查库（没分配时不必多一次 SELECT，运行链路保持轻）；
    # 单测会以 ``None`` 会话 / 资料直接调这个函数（只验证物化计划），这里也跳过提示。
    if ctx.mcp_servers and session is not None and profile is not None:
        warnings.extend(
            await builtin_param_warnings(session, profile, override_ids=override_ids)
        )
    # 只有当配置真的要写进「内核隔离配置目录」时才建这个家：技能与 MCP 共用同一个目录，
    # 技能物化（prepare_skill_home）已经定过目录时以它为准。只写工作目录的内核
    # （例如 Gemini CLI）不需要这个目录，凭空建一个空目录会被 note_fresh_home
    # 误判成「新家」而清掉会话。
    # 受管凭据包含必需独立身份与可选的本机桥接票据：即便本轮全是可选桥，
    # 也必须有隔离目录内的受管落点与写入保护（required 语义本身不变）。
    managed_cli = definition.runtime == Runtime.CLI and any(
        s.required or s.managed_bridge for s in ctx.mcp_servers
    )
    if managed_cli and (
        not mount.files
        or (not mount.sensitive_files and not mount.secret_free_files)
        or mount.workspace_files
    ):
        raise McpError("独立身份必须使用内核专用的受管配置，拒绝写入工作目录", status_code=409)
    # 空分配也要回收崩溃遗留，不能让本轮因清理而失去原有会话。
    if not mount.files and not ctx.home_dir:
        previous_scope = scope_id or getattr(conversation, "id", None)
        if previous_scope:
            previous = home_for(previous_scope, mount.home_name)
            if previous.exists():
                async with mcp_secrets.home_guard(previous):
                    mcp_secrets.clear_leftovers(previous)
    if mount.files or ctx.home_dir:
        home = (
            Path(ctx.home_dir)
            if ctx.home_dir
            else home_for(scope_id or conversation.id, mount.home_name)
        )
        if internal_task_card:
            # 内核启动 MCP 子进程时的 cwd 是对话工作目录，不是内核家目录；
            # 这里把「家目录」告诉 server，让它按固定相对路径找凭据。
            # 只暴露目录，不含令牌；令牌仍在 0600 的 auth.json 里。
            for spec in ctx.mcp_servers:
                if spec.slug == INTERNAL_TASK_CARD_SLUG:
                    spec.env["CODA_TASK_CARD_HOME"] = str(home)
            # 上面改了 env，配置内容需要按新值重新渲染一次。
            refreshed = render_mount()
            if refreshed is None:
                raise McpError("任务卡配置更新后无法重新生成配置", status_code=409)
            mount, ctx.mcp_servers, refresh_warnings = _audit_mount_and_rerender(
                ctx.mcp_servers,
                refreshed,
                label="任务进度卡配置",
                render_mount=render_mount,
                must_mount=frozenset({INTERNAL_TASK_CARD_SLUG}),
                has_old_files=home_may_hold_old_files(refreshed.home_name),
            )
            warnings.extend(refresh_warnings)
            if mount is None:
                raise McpError("任务卡配置更新后无法挂载", status_code=409)
            _reject_bridge_secrets_in_files(
                ctx.mcp_servers, mount, label="任务进度卡配置"
            )
        first_run = not home.exists()
        if home.is_symlink():
            raise McpError("隔离目录不能是软链接，请检查运行配置", status_code=409)
        # 与技能物化一致：在写入（可能失败）之前先记录新家导致的会话失效并落持久标记，
        # 确保物化中途失败、回滚或取消时不会恢复已经物理失效的旧会话（R4d）。
        ctx.home_dir = str(home)
        fresh_warnings = note_fresh_home(ctx, first_run=first_run)
        warnings += ensure_home(home)
        # 含密产物走**受管写入**：私有临时文件 + 校验 + 原子替换，并登记进本轮清理记录。
        # 普通配置照旧（写完改权限、失败只告警）。
        sensitive = {str(rel) for rel in (mount.sensitive_files or ())}
        plain_files = {
            rel: content for rel, content in mount.files.items() if rel not in sensitive
        }
        secret_files = {
            rel: content for rel, content in mount.files.items() if rel in sensitive
        }
        if managed_cli and (
            not mount.files
            or (not sensitive and not mount.secret_free_files)
            or mount.workspace_files
        ):
            raise McpError("重渲染后缺少安全的身份配置落点，拒绝启动", status_code=409)
        if plain_files and any(
            value in content
            for spec in ctx.mcp_servers if spec.required or spec.managed_bridge
            for value in mcp_secret_values(spec.env, spec.headers, spec.url)
            for content in plain_files.values()
        ):
            raise McpError("内核把独立身份凭据写入普通配置，已阻止写入", status_code=409)
        if sensitive and (
            cleanup is None or (scope is not None and scope.execution_id != cleanup.execution_id)
            or not sensitive.issubset(mount.files)
        ):
            raise McpError("含密 MCP 配置缺少文件或本轮清理记录，拒绝启动", status_code=409)
        async with mcp_secrets.home_guard(home, record=cleanup if sensitive else None):
            # 上一轮遗留的含密产物先清掉：清不掉就不许复用这个目录。
            warnings += mcp_secrets.clear_leftovers(home)
            warnings += _write_files(
                home,
                plain_files,
                label="内核配置",
                strict=bool(managed_cli and mount.secret_free_files),
                guard_existing=True,
            )
            if secret_files:
                assert cleanup is not None
                warnings += mcp_secrets.write_managed_files(
                    home, secret_files, record=cleanup
                )
        warnings += fresh_warnings
    elif internal_task_card:
        # 该内核只把 MCP 配置写进工作目录、没有隔离家目录：任务卡令牌无处安放。
        raise McpError(
            "任务进度卡需要内核隔离家目录，但当前内核没有可用的隔离配置目录",
            status_code=409,
        )
    if mount.workspace_files:
        if ctx.workspace_dir:
            warnings += _write_files(
                Path(ctx.workspace_dir),
                mount.workspace_files,
                label="项目配置",
                guard_existing=True,
            )
        else:
            warnings.append("这个内核的 MCP 配置要写进工作目录，但本轮没有工作目录，已跳过")
    return [*mount.notes, *warnings]


def _write_files(
    base: Path,
    files: Mapping[str, str],
    *,
    label: str,
    strict: bool = False,
    guard_existing: bool = False,
) -> list[str]:
    """把「相对路径 → 内容」写进某个目录（内容可能含密钥，一律收紧权限）。

    ``strict=True`` 用于「落盘文件承载必需独立身份配置」的场景：路径不安全、任一级
    包含软链接或写入失败时**直接抛错**（409 / 500），绝不静默降级成告警后带着缺失或
    旧配置启动。普通配置保持默认 ``strict=False``：写完改权限、失败只告警。
    ``guard_existing=True``：普通配置写失败时如果目标文件本来存在（可能残留旧服务配置），
    同样阻止启动，避免内核加载上一轮的旧 MCP 配置。
    """
    warnings: list[str] = []
    for relative, content in (files or {}).items():
        target_rel = safe_relative(relative)
        if target_rel is None:
            if strict:
                raise McpError(f"{label}的写入路径不安全，拒绝启动", status_code=409)
            warnings.append(f"{label}的写入路径不安全，已跳过：{relative}")
            continue
        target = base / target_rel
        # 先记录「写入前是否已存在」，不要放进 try 里靠 locals() 取：那样多文件循环时
        # 前一个文件的 existed=True 会串到后一个文件，把「新文件首写失败」误判成「旧配置残留」。
        existed = target.exists() or target.is_symlink()
        if strict:
            # 检查 base 到目标路径各级及目标文件本身是否存在软链接。
            current = base
            if current.is_symlink():
                raise McpError(f"{label}的写入路径包含软链接，拒绝启动", status_code=409)
            for part in target_rel.parts:
                current = current / part
                if current.is_symlink():
                    raise McpError(
                        f"{label}的写入路径包含软链接，拒绝启动", status_code=409
                    )
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            os.chmod(target, 0o600)
        except OSError as exc:
            if strict:
                raise McpError(
                    f"写入{label}失败，请检查隔离目录权限与磁盘空间", status_code=500
                ) from None
            if guard_existing and (
                existed or target.exists() or target.is_symlink()
            ):
                raise McpError(
                    f"写入{label}失败且旧配置可能残留，已阻止启动，请检查隔离目录权限与磁盘空间",
                    status_code=500,
                ) from None
            warnings.append(f"写入{label} {relative} 失败：{exc}")
    return warnings


__all__ = ["McpError", "McpMount", "McpServerSpec", "SOURCE_LABELS"]
