"""对话标题：用「设置」里指定的网关 + 模型，直接请求一次模型，把首条消息概括成短标题。

为什么不再启动智能体：起标题只需要一句正文，不需要人格、工具、技能、MCP 或内核会话。
按网关协议（OpenAI Chat / Anthropic Messages / Gemini generateContent）直接发一次非流式
请求，更轻、更快，也不会因为某个 CLI 内核没装 / 没登录而失败。

它是**尽力而为**的：任何一步失败都只记一条日志，保留 ``prepare_run`` 写的首行兜底标题 ——
起标题失败绝不该影响用户正常对话（铁律 11 的例外是「后台增强」，不是静默吞业务错误）。

配置（存在平台设置的键值表里，见 ``api/system.py``）：

* ``title_gateway_id``：用哪个网关；为空表示「默认网关」——默认智能体绑定的网关，
  一个智能体都没有时才退到第一个**该用户可用**的网关（本人 / 官方链路 / 自建内核网关，
  不跨用户）；
* ``title_model``：用哪个模型；为空表示该网关白名单里的第一个模型。

失败原因写进 ``title_last_error*``，界面在「设置 → 对话」里显示，成功一次就清掉。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..credentials import scrub
from ..db import SessionLocal
from ..models import AgentProfile, Conversation, CustomKernel, Gateway, PlatformSetting
from ..security import decrypt
from .gateway_probe import AUTH_STYLES, PROTOCOLS

logger = logging.getLogger(__name__)

#: 平台设置里存标题用哪个网关 / 哪个模型的键名。
AUTO_SETTING_KEY = "title_auto"
GATEWAY_SETTING_KEY = "title_gateway_id"
MODEL_SETTING_KEY = "title_model"
#: 旧版本用「智能体」起标题时留下的键：只在没存过 ``title_gateway_id`` 时用来推导网关，
#: 保存一次新设置后就清掉，避免「用户选了默认网关」又被旧配置拉回去。
LEGACY_AGENT_SETTING_KEY = "title_agent_profile_id"
#: 上一次自动起标题失败的原因与时间（诊断用：界面在「设置 → 对话」里显示，成功一次就清掉）。
ERROR_SETTING_KEY = "title_last_error"
ERROR_AT_SETTING_KEY = "title_last_error_at"

#: 标题上限：侧边栏与顶栏都是一行，超过就截断。
MAX_TITLE_CHARS = 24
#: 一次标题生成的时长上限；比一轮对话短得多，超时即放弃（保留兜底标题）。
TITLE_TIMEOUT_SECONDS = 60
#: 喂给模型的首次消息上限，避免把超长正文塞进这次调用。
MAX_PROMPT_CHARS = 2000
#: 标题是短文本，给模型一个够用的输出上限即可（Anthropic / Gemini 必填）。
MAX_COMPLETION_TOKENS = 512

#: 正在跑的标题任务：持有引用防止被 GC 提前回收（asyncio 的官方建议）。
_tasks: set[asyncio.Task] = set()


class TitleError(Exception):
    """起标题失败：消息面向用户，写进设置页的自查出口。"""


@dataclass(slots=True)
class TitleSettings:
    """标题生成：是否开启、用哪个网关、哪个模型（网关为空即「默认网关」）。"""

    enabled: bool = True
    gateway_id: str | None = None
    model: str | None = None


@dataclass(slots=True)
class _Target:
    """发请求所需的网关快照：关掉数据库会话后再用，避免一次网络请求占着连接。"""

    name: str
    base_url: str
    protocol: str
    auth_style: str
    api_key: str | None
    extra_headers: dict[str, str]


async def _read_setting(session: AsyncSession, key: str) -> str | None:
    row = (
        await session.execute(select(PlatformSetting).where(PlatformSetting.key == key))
    ).scalar_one_or_none()
    return row.value if row and row.value else None


async def _write_setting(session: AsyncSession, key: str, value: str | None) -> None:
    row = (
        await session.execute(select(PlatformSetting).where(PlatformSetting.key == key))
    ).scalar_one_or_none()
    if row is None:
        session.add(PlatformSetting(key=key, value=value))
    else:
        row.value = value
        row.updated_at = datetime.now(timezone.utc)
    await session.commit()


async def read_settings(session: AsyncSession) -> TitleSettings:
    auto = await _read_setting(session, AUTO_SETTING_KEY)
    gateway_id = await _read_setting(session, GATEWAY_SETTING_KEY)
    if not gateway_id:
        # 老库升级上来：曾用某个智能体起标题，就沿用它的网关（只读一次，不写回）。
        legacy_agent_id = await _read_setting(session, LEGACY_AGENT_SETTING_KEY)
        if legacy_agent_id:
            legacy = await session.get(AgentProfile, legacy_agent_id)
            if legacy is not None and legacy.deleted_at is None:
                gateway_id = legacy.gateway_id
    return TitleSettings(
        # 键不存在（或为空）= 默认开启：默认就按「默认网关 + 默认模型」自动起标题。
        enabled=(auto or "1") != "0",
        gateway_id=gateway_id,
        model=await _read_setting(session, MODEL_SETTING_KEY),
    )


async def write_settings(
    session: AsyncSession,
    enabled: bool,
    gateway_id: str | None,
    model: str | None,
) -> TitleSettings:
    settings = TitleSettings(
        enabled=bool(enabled),
        gateway_id=(gateway_id or "").strip() or None,
        model=(model or "").strip() or None,
    )
    await _write_setting(session, AUTO_SETTING_KEY, "1" if settings.enabled else "0")
    await _write_setting(session, GATEWAY_SETTING_KEY, settings.gateway_id)
    await _write_setting(session, MODEL_SETTING_KEY, settings.model)
    # 新设置已经落库，旧键清掉：否则用户选回「默认网关」时会被旧智能体又拉走。
    await _write_setting(session, LEGACY_AGENT_SETTING_KEY, None)
    return settings


def first_model(gateway: Gateway | None) -> str | None:
    """网关白名单里的第一个模型（「默认模型」）。"""
    for item in (gateway.selected_models if gateway else None) or []:
        text = str(item or "").strip()
        if text:
            return text
    return None


async def gateway_visible(
    session: AsyncSession, gateway: Gateway, owner_id: str | None
) -> bool:
    """这个网关对该用户是否可见（详见 ``api/gateways.py`` 的列表过滤）。

    ``owner_id is None`` = 管理员（看全场）；否则只认三种：本人的网关、官方链路
    （所有用户可选用），以及自建内核随行创建的网关（平台级资源）。
    起标题属于后台任务，**必须在选网关时也守这条线**：否则会把别人的密钥带进
    这次请求，甚至把用户的首条消息发给别人的网关。
    """
    if owner_id is None:
        return True
    if gateway.owner_id == owner_id or gateway.kind == "official":
        return True
    shared = select(CustomKernel.id).where(
        CustomKernel.gateway_id == gateway.id,
        CustomKernel.deleted_at.is_(None),
    )
    return (await session.execute(shared.limit(1))).first() is not None


async def resolve_default(
    session: AsyncSession, owner_id: str | None = None
) -> tuple[Gateway | None, str | None]:
    """「默认网关 + 默认模型」：默认智能体绑定的网关优先，否则第一个用户可用的网关。

    默认模型取该智能体的模型；智能体没设模型就取网关白名单的第一个。
    非管理员只在「本人 / 官方链路 / 自建内核网关」里挑，绝不跨用户；
    一个可用网关都没有时返回 ``(None, None)``。
    """
    from .service import pick_default_profile  # 局部导入：避免与 service 形成模块级循环

    profile = await pick_default_profile(session, owner_id)
    if profile is not None and profile.gateway_id:
        gateway = await session.get(Gateway, profile.gateway_id)
        if (
            gateway is not None
            and gateway.deleted_at is None
            and gateway.enabled
            and await gateway_visible(session, gateway, owner_id)
        ):
            return gateway, (profile.model or first_model(gateway))

    stmt = (
        select(Gateway)
        .where(Gateway.deleted_at.is_(None), Gateway.enabled == True)  # noqa: E712
        .order_by(Gateway.kind, Gateway.created_at)
    )
    if owner_id is not None:
        # 与 api/gateways.py 的 _owned_query 同一口径：本人的 + 官方链路 + 自建内核网关。
        stmt = stmt.where(
            (Gateway.owner_id == owner_id)
            | (Gateway.kind == "official")
            | Gateway.id.in_(
                select(CustomKernel.gateway_id).where(CustomKernel.deleted_at.is_(None))
            )
        )
    gateway = (await session.execute(stmt.limit(1))).scalars().first()
    return gateway, first_model(gateway) if gateway else None


@dataclass(slots=True)
class TitleDiagnostics:
    """上一次自动起标题的失败（界面上给用户一个自查的出口，见 `api/system.py`）。"""

    last_error: str | None = None
    last_error_at: str | None = None


async def read_diagnostics(session: AsyncSession) -> TitleDiagnostics:
    return TitleDiagnostics(
        last_error=await _read_setting(session, ERROR_SETTING_KEY),
        last_error_at=await _read_setting(session, ERROR_AT_SETTING_KEY),
    )


async def _record_error(message: str) -> None:
    """记下这次失败，让「设置 → 对话」能显示出来（尽力而为：记录本身失败只记日志）。"""
    try:
        async with SessionLocal() as session:
            await _write_setting(session, ERROR_SETTING_KEY, message[:500])
            await _write_setting(
                session, ERROR_AT_SETTING_KEY, datetime.now(timezone.utc).isoformat()
            )
    except Exception:  # noqa: BLE001 - 记录诊断失败不能反过来弄崩后台任务
        logger.warning("记录标题生成失败原因时出错", exc_info=True)


async def _clear_error(session: AsyncSession) -> None:
    await _write_setting(session, ERROR_SETTING_KEY, None)
    await _write_setting(session, ERROR_AT_SETTING_KEY, None)


def schedule(conversation_id: str, base_title: str, user_text: str) -> None:
    """把一次标题生成丢到后台（不阻塞发消息）。没有可用的网关时静默跳过。"""
    if not user_text.strip():
        return
    task = asyncio.create_task(generate(conversation_id, base_title, user_text))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def wait_for_pending() -> None:
    """等所有在跑的标题任务收尾（测试用；线上不需要——它们各自独立完成）。"""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)


async def cancel_pending() -> None:
    """取消所有在跑的标题任务（测试收尾用，避免后台任务跨用例占着数据库）。"""
    pending = list(_tasks)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def generate(conversation_id: str, base_title: str, user_text: str) -> None:
    """生成并写回一条对话的标题；失败一律保留兜底标题，不打扰用户。

    读配置的会话**在发请求之前就关掉**：一次网络请求可能跑十几秒，不能让一个数据库
    会话（及其事务）挂在那里，否则会把别的写入挡在门外（SQLite 会直接报 database is locked）。

    **失败不抛给用户，但必须留痕**（铁律 11）：原因写进平台设置，界面在「设置 → 对话」
    显示「上次起标题失败：…」，成功一次就清掉 —— 用户既能自查，也不会被打扰。
    """
    try:
        async with SessionLocal() as session:
            settings = await read_settings(session)
            if not settings.enabled:
                return
            conversation = await session.get(Conversation, conversation_id)
            if conversation is None:
                return
            resolved = await _resolve(session, settings, conversation.owner_id)
            if resolved is None:
                return
            gateway, model = resolved
            target = _snapshot(gateway)

        text = await _request_title(target, model, _prompt(user_text))
        title = _clean(text)
        if not title:
            # 跑通了却没吐标题（模型只回了思考 / 空串）：这是真失败，得让用户看见。
            await _record_error("模型没有返回可用的标题（回复为空或只有思考）")
            return

        async with SessionLocal() as session:
            # 只在标题仍是当初那一条时才写回：用户中途改过名 / 另一条路径已经生成过，就别覆盖。
            conversation = await session.get(Conversation, conversation_id)
            if conversation is None or (conversation.title or "") != base_title:
                # 这一轮其实**跑通了**，只是不该覆盖：上一次的失败记录也该清掉，别留着过期告警。
                await _clear_error(session)
                return
            # 只改标题，**不动 updated_at**：换名字不是一次「活动」，不该把这条对话顶到列表最前面
            # （列表按 updated_at 排序，标已读也不动它）。
            conversation.title = title
            session.add(conversation)
            await session.commit()
            # 这一次成功了：把上一次的失败记录清掉，界面上不再挂着过期的告警。
            await _clear_error(session)
    except Exception as exc:  # noqa: BLE001 - 后台增强：失败保留兜底标题，不打扰用户
        logger.warning("自动生成对话标题失败，保留兜底标题", exc_info=True)
        await _record_error(
            f"{exc.__class__.__name__}：{exc}" if str(exc) else exc.__class__.__name__
        )


async def _resolve(
    session: AsyncSession, settings: TitleSettings, owner_id: str | None = None
) -> tuple[Gateway, str] | None:
    """挑出这次用来起标题的网关 / 模型。

    配置里指定的网关被删了 / 停用了 / 不属于这条对话的主人（管理员配置了别人的
    自建网关时），就按「默认网关」回落；一个可用网关都没有则放弃。
    """
    gateway: Gateway | None = None
    if settings.gateway_id:
        candidate = await session.get(Gateway, settings.gateway_id)
        if (
            candidate is not None
            and candidate.deleted_at is None
            and candidate.enabled
            and await gateway_visible(session, candidate, owner_id)
        ):
            gateway = candidate
    default_model: str | None = None
    if gateway is None:
        gateway, default_model = await resolve_default(session, owner_id)
    if gateway is None:
        logger.info("没有可用的网关，跳过自动起标题")
        return None
    model = settings.model or default_model or first_model(gateway)
    if not model:
        raise TitleError(f"网关「{gateway.name}」没有可用模型：请在网关里勾选至少一个模型")
    return gateway, model


def _snapshot(gateway: Gateway) -> _Target:
    """把网关落成纯数据：解密密钥在这里完成，后续请求不再碰 ORM / 数据库会话。"""
    protocol = gateway.protocol if gateway.protocol in PROTOCOLS else "openai"
    auth_style = gateway.auth_style if gateway.auth_style in AUTH_STYLES else "bearer"
    extra = {str(key): str(value) for key, value in (gateway.extra_headers or {}).items()}
    return _Target(
        name=gateway.name,
        base_url=(gateway.base_url or "").strip(),
        protocol=protocol,
        auth_style=auth_style,
        api_key=decrypt(gateway.api_key_encrypted),
        extra_headers=extra,
    )


def _make_client() -> httpx.AsyncClient:
    """发标题请求的 HTTP 客户端（测试可替换成 MockTransport）。"""
    return httpx.AsyncClient(timeout=TITLE_TIMEOUT_SECONDS, follow_redirects=True)


def _completion_url(base_url: str, protocol: str, model: str) -> str:
    """按协议拼出「一次补全」的地址。"""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise TitleError("网关没有填写地址")
    if protocol == "openai":
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"
    if protocol == "anthropic":
        if base.endswith("/messages"):
            return base
        if base.endswith("/v1"):
            return f"{base}/messages"
        return f"{base}/v1/messages"
    # gemini：模型名可能写成 ``models/gemini-...``，路径里只要最后一段。
    name = model.removeprefix("models/")
    if ":generateContent" in base:
        return base
    if base.endswith("/v1") or base.endswith("/v1beta"):
        return f"{base}/models/{name}:generateContent"
    return f"{base}/v1beta/models/{name}:generateContent"


def _request_parts(
    target: _Target, model: str, prompt: str
) -> tuple[dict[str, str], dict[str, str], dict[str, Any]]:
    """按协议拼出请求头、查询参数与请求体。密钥只进请求，不进日志。"""
    headers: dict[str, str] = {"Accept": "application/json", "Content-Type": "application/json"}
    headers.update(target.extra_headers)
    params: dict[str, str] = {}
    if target.api_key:
        if target.auth_style == "bearer":
            headers.setdefault("Authorization", f"Bearer {target.api_key}")
        elif target.auth_style == "x-api-key":
            header = "x-goog-api-key" if target.protocol == "gemini" else "x-api-key"
            headers.setdefault(header, target.api_key)
        elif target.auth_style == "query":
            params["key"] = target.api_key

    if target.protocol == "openai":
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "temperature": 0.3,
        }
    elif target.protocol == "anthropic":
        headers.setdefault("anthropic-version", "2023-06-01")
        body = {
            "model": model,
            "max_tokens": MAX_COMPLETION_TOKENS,
            "temperature": 0.3,
            "messages": [{"role": "user", "content": prompt}],
        }
    else:  # gemini
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.3,
                "maxOutputTokens": MAX_COMPLETION_TOKENS,
            },
        }
    return headers, params, body


async def _request_title(target: _Target, model: str, prompt: str) -> str:
    """向网关发一次非流式补全，返回正文（失败抛 :class:`TitleError`）。"""
    # 网关主密钥为空时，允许用户在「额外请求头」里自己写鉴权头（少见但合法）。
    has_auth_header = any(
        key.lower() in ("authorization", "x-api-key", "x-goog-api-key", "anthropic-api-key")
        for key in target.extra_headers
    )
    if not target.api_key and target.auth_style != "none" and not has_auth_header:
        raise TitleError(f"网关「{target.name}」没有配置 API 密钥，无法直接生成标题")
    url = _completion_url(target.base_url, target.protocol, model)
    headers, params, body = _request_parts(target, model, prompt)
    try:
        async with _make_client() as client:
            response = await client.post(
                url, headers=headers, params=params or None, json=body
            )
    except httpx.HTTPError as exc:
        # 异常信息可能带请求 URL（query 鉴权时密钥就在 URL 里），先擦一遍再给用户看。
        reason = scrub(str(exc), [target.api_key]) or exc.__class__.__name__
        raise TitleError(f"无法连接网关「{target.name}」：{reason}") from exc
    if response.status_code >= 400:
        detail = (response.text or "").strip().replace("\n", " ")[:200]
        detail = (scrub(detail, [target.api_key]) or "").strip() or "无响应正文"
        raise TitleError(f"网关「{target.name}」返回 HTTP {response.status_code}：{detail}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise TitleError("网关返回的不是 JSON，无法解析标题") from exc
    return _extract_text(target.protocol, payload)


def _extract_text(protocol: str, payload: Any) -> str:
    """从三种协议的响应里取出正文。"""
    if not isinstance(payload, dict):
        return ""
    if protocol == "openai":
        choices = payload.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return ""
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict)
            )
        return str(content or "")
    if protocol == "anthropic":
        blocks = payload.get("content") or []
        return "".join(
            str(block.get("text") or "")
            for block in blocks
            if isinstance(block, dict) and block.get("type") in (None, "text")
        )
    # gemini
    candidates = payload.get("candidates") or []
    if not candidates or not isinstance(candidates[0], dict):
        return ""
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    return "".join(
        str(part.get("text") or "") for part in parts if isinstance(part, dict)
    )


def _prompt(user_text: str) -> str:
    excerpt = user_text.strip()[:MAX_PROMPT_CHARS]
    return (
        "请为下面这段对话起一个简洁的中文标题，用来在对话列表里一眼认出它说的是什么。\n"
        f"要求：不超过 {MAX_TITLE_CHARS} 个字；不要引号、书名号、句号；不要换行；"
        "只输出标题本身，不要任何解释或前后缀。\n\n"
        f"用户的第一句话：\n{excerpt}"
    )


def _clean(raw: str) -> str:
    """把模型输出收拾成一行标题：去句末标点 / 去包裹 / 去前缀 / 只留一行 / 超长截断。"""
    text = (raw or "").strip()
    if not text:
        return ""
    text = text.splitlines()[0].strip()
    # 先去掉句末标点，再去包裹 —— 先去的顺序反了会漏掉「"标题"。」这种带标点的包裹。
    text = text.strip("。.！!？?；;，,、 \t")
    for open_, close in (('"', '"'), ("'", "'"), ("“", "”"), ("「", "」"), ("《", "》"), ("『", "』")):
        if text.startswith(open_) and text.endswith(close) and len(text) > 2:
            text = text[1:-1].strip()
    text = text.lstrip("#").strip()
    # 去掉「标题：xxx」这类前缀
    for prefix in ("标题：", "标题:", "对话标题：", "对话标题:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    text = text.strip("。.！!？?；;，,、 \t")
    return text[:MAX_TITLE_CHARS]


__all__ = [
    "LEGACY_AGENT_SETTING_KEY",
    "GATEWAY_SETTING_KEY",
    "MODEL_SETTING_KEY",
    "AUTO_SETTING_KEY",
    "MAX_TITLE_CHARS",
    "TitleError",
    "TitleSettings",
    "read_settings",
    "write_settings",
    "first_model",
    "gateway_visible",
    "resolve_default",
    "schedule",
    "generate",
    "wait_for_pending",
    "cancel_pending",
]
