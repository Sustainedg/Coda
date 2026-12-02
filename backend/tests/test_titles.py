"""自动生成对话标题：净化规则、设置读写、协议拼装，以及真实发一次补全请求。

设计见 ``app/runtime/titles.py``：用设置里指定的网关 + 模型直接请求一次模型，
把正文当标题写回。它是尽力而为的增强 —— 失败保留 ``prepare_run`` 写的首行兜底标题。
"""
from __future__ import annotations

import json

import httpx
from sqlmodel import select

from app.db import SessionLocal
from app.models import Gateway
from app.runtime import titles
from helpers import make_gateway, make_profile


def mock_http(handler):
    """把标题请求换成本地 MockTransport（不碰真实网络）。"""

    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    return factory


def test_clean_normalizes_model_output():
    """标题净化：去包裹 / 去前缀 / 去句末标点 / 只留一行 / 超长截断。"""
    assert titles._clean('  "修一个 Python 的 bug"。  ') == "修一个 Python 的 bug"
    assert titles._clean("「登录页暗色主题」") == "登录页暗色主题"
    assert titles._clean("标题：固定打卡时间") == "固定打卡时间"
    assert titles._clean("## 帮我看看这个 bug\n第二行不要") == "帮我看看这个 bug"
    assert titles._clean("") == ""
    assert titles._clean("   ") == ""
    assert len(titles._clean("一" * 80)) == titles.MAX_TITLE_CHARS


def test_completion_url_follows_the_gateway_protocol():
    """三种协议的「一次补全」地址。"""
    assert (
        titles._completion_url("https://api.openai.com/v1", "openai", "gpt-4o")
        == "https://api.openai.com/v1/chat/completions"
    )
    assert (
        titles._completion_url("https://api.anthropic.com", "anthropic", "claude")
        == "https://api.anthropic.com/v1/messages"
    )
    assert (
        titles._completion_url("https://generativelanguage.googleapis.com", "gemini", "gemini-2.5-pro")
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent"
    )
    # 模型名带 ``models/`` 前缀时不要拼重。
    assert (
        titles._completion_url("https://gw.example/v1beta", "gemini", "models/gemini-2.5-pro")
        == "https://gw.example/v1beta/models/gemini-2.5-pro:generateContent"
    )


def test_extract_text_reads_each_protocols_reply():
    """OpenAI / Anthropic / Gemini 的响应形状不同，取正文的规则也不同。"""
    assert (
        titles._extract_text("openai", {"choices": [{"message": {"content": "你好"}}]})
        == "你好"
    )
    assert (
        titles._extract_text(
            "anthropic",
            {"content": [{"type": "text", "text": "你"}, {"type": "text", "text": "好"}]},
        )
        == "你好"
    )
    assert (
        titles._extract_text(
            "gemini",
            {"candidates": [{"content": {"parts": [{"text": "你好"}]}}]},
        )
        == "你好"
    )
    assert titles._extract_text("openai", {"choices": []}) == ""


async def test_default_gateway_never_crosses_users(client: httpx.AsyncClient):
    """默认网关兜底只在「本人 / 官方链路 / 自建内核」里挑，绝不拿别人的自建网关。

    回归点：起标题已改为网关直连，若兜底查询只看「第一个启用的网关」，普通成员
    （多个智能体但没点默认星时 `pick_default_profile` 返回 None）会把首条消息发到
    别人的网关、消耗别人的密钥。
    """
    async with SessionLocal() as session:
        session.add(
            Gateway(
                name="别人的网关",
                kind="custom",
                base_url="https://other.example/v1",
                owner_id="user-b",
                selected_models=["m"],
            )
        )
        session.add(
            Gateway(
                name="我的网关",
                kind="custom",
                base_url="https://mine.example/v1",
                owner_id="user-a",
                selected_models=["m"],
            )
        )
        session.add(
            Gateway(
                name="官方链路",
                kind="official",
                base_url="https://official.example/v1",
                owner_id="user-b",
                selected_models=["m"],
            )
        )
        await session.commit()

        gateway, _model = await titles.resolve_default(session, "user-a")
        assert gateway is not None and gateway.name == "我的网关"

        rows = {
            row.name: row
            for row in (await session.execute(select(Gateway))).scalars().all()
        }
        assert await titles.gateway_visible(session, rows["别人的网关"], "user-a") is False
        assert await titles.gateway_visible(session, rows["我的网关"], "user-a") is True
        # 官方链路所有用户可选用。
        assert await titles.gateway_visible(session, rows["官方链路"], "user-a") is True
        # 管理员看全场。
        assert await titles.gateway_visible(session, rows["别人的网关"], None) is True

        # 平台设置里若指向了别人的网关，成员这一侧回落到自己的默认网关。
        resolved = await titles._resolve(
            session,
            titles.TitleSettings(enabled=True, gateway_id=rows["别人的网关"].id),
            "user-a",
        )
        assert resolved is not None and resolved[0].name == "我的网关"


async def test_title_settings_default_and_roundtrip(client: httpx.AsyncClient):
    """默认开、跟随默认网关；保存后能读回；指定不存在的网关报 422。"""
    gateway = await make_gateway(client)
    agent = await make_profile(client, gateway_id=gateway["id"], model="fake-model")

    initial = (await client.get("/api/system/title")).json()
    assert initial["enabled"] is True
    assert initial["gateway_id"] is None
    # 没配置就跟随「默认网关」——默认智能体绑定的网关；只有一个运行时它会被自动设成默认。
    assert initial["default_gateway_id"] == gateway["id"]
    assert initial["default_gateway_name"] == gateway["name"]
    assert initial["effective_gateway_id"] == gateway["id"]
    assert initial["effective_model"] == agent["model"]

    saved = await client.put(
        "/api/system/title",
        json={"enabled": True, "gateway_id": gateway["id"], "model": "other-model"},
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["gateway_id"] == gateway["id"] and body["model"] == "other-model"
    assert body["effective_gateway_id"] == gateway["id"]
    assert body["effective_model"] == "other-model"

    reread = (await client.get("/api/system/title")).json()
    assert reread["gateway_id"] == gateway["id"] and reread["model"] == "other-model"

    off = await client.put("/api/system/title", json={"enabled": False, "model": ""})
    assert off.json()["enabled"] is False
    assert (await client.get("/api/system/title")).json()["enabled"] is False

    bad = await client.put("/api/system/title", json={"gateway_id": "not-a-real-gateway"})
    assert bad.status_code == 422


async def test_generate_writes_a_title_via_the_gateway(client: httpx.AsyncClient, monkeypatch):
    """端到端：向网关发一次非流式补全，把正文净化后写成对话标题。"""
    gateway = await make_gateway(client)
    agent = await make_profile(client, gateway_id=gateway["id"], model="fake-model")
    conversation = (
        await client.post("/api/conversations", json={"agent_profile_id": agent["id"]})
    ).json()
    assert conversation["title"] == "新对话"

    seen: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "修 Python 的 bug"}}]}
        )

    monkeypatch.setattr(titles, "_make_client", mock_http(handler))
    await titles.generate(conversation["id"], "新对话", "帮我修一下这个 Python 的 bug")

    detail = (await client.get(f"/api/conversations/{conversation['id']}")).json()
    assert detail["conversation"]["title"] == "修 Python 的 bug"
    # 走的是网关地址，没有启动任何内核。
    assert seen["url"] == "https://gw.example/v1/chat/completions"
    assert seen["body"]["model"] == "fake-model"
    assert seen["body"]["stream"] is False


async def test_generate_keeps_a_renamed_title(client: httpx.AsyncClient, monkeypatch):
    """用户/兜底已经把标题定下了（与生成时的基准不一致）就不覆盖。"""
    gateway = await make_gateway(client)
    agent = await make_profile(client, gateway_id=gateway["id"], model="fake-model")
    conversation = (
        await client.post("/api/conversations", json={"agent_profile_id": agent["id"]})
    ).json()

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "模型起的标题"}}]})

    monkeypatch.setattr(titles, "_make_client", mock_http(handler))
    # 基准标题与库里当前的不同 —— 相当于用户在生成期间改过名。
    await titles.generate(conversation["id"], "用户改过的标题", "帮我修一下这个 bug")

    detail = (await client.get(f"/api/conversations/{conversation['id']}")).json()
    assert detail["conversation"]["title"] == "新对话"


async def test_generate_does_nothing_when_disabled(client: httpx.AsyncClient, monkeypatch):
    """关掉开关后不发任何请求，标题保持兜底值。"""
    gateway = await make_gateway(client)
    agent = await make_profile(client, gateway_id=gateway["id"], model="fake-model")
    conversation = (
        await client.post("/api/conversations", json={"agent_profile_id": agent["id"]})
    ).json()
    await client.put("/api/system/title", json={"enabled": False})

    called = {"value": False}

    def factory() -> httpx.AsyncClient:
        called["value"] = True
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(500)))

    monkeypatch.setattr(titles, "_make_client", factory)
    await titles.generate(conversation["id"], "新对话", "帮我修一下这个 bug")

    assert called["value"] is False
    detail = (await client.get(f"/api/conversations/{conversation['id']}")).json()
    assert detail["conversation"]["title"] == "新对话"


async def test_agent_group_name_roundtrip(client: httpx.AsyncClient):
    """智能体分组名：创建可带、可读回、可改、可清空，复制时跟随。"""
    group = await make_profile(client, name="分组内", group_name=" 工作 ")
    assert group["group_name"] == "工作"  # 两端空格会去掉

    plain = await make_profile(client, name="未分组")
    assert plain["group_name"] == ""

    updated = await client.patch(f"/api/agents/{group['id']}", json={"group_name": "生活"})
    assert updated.status_code == 200 and updated.json()["group_name"] == "生活"

    cleared = await client.patch(f"/api/agents/{group['id']}", json={"group_name": ""})
    assert cleared.json()["group_name"] == ""

    clone = await client.post(f"/api/agents/{plain['id']}/duplicate")
    assert clone.status_code == 201
    assert clone.json()["group_name"] == plain["group_name"]

    listed = {item["name"]: item["group_name"] for item in (await client.get("/api/agents")).json()["items"]}
    assert listed["分组内"] == ""


async def test_failed_generation_is_visible_in_the_settings(
    client: httpx.AsyncClient, monkeypatch
):
    """起标题失败不打扰用户，但必须**留痕**：设置页能读到「上次失败原因」，成功一次就清掉。

    这是铁律 11 的落地方式：后台增强不抛异常给用户，但原因写进平台设置，
    界面（设置 → 对话）显示出来，用户可自查。
    """
    gateway = await make_gateway(client)
    agent = await make_profile(client, gateway_id=gateway["id"], model="fake-model")
    conversation = (
        await client.post("/api/conversations", json={"agent_profile_id": agent["id"]})
    ).json()

    state = {"ok": False}

    async def handler(_request: httpx.Request) -> httpx.Response:
        if not state["ok"]:
            return httpx.Response(500, text="upstream exploded")
        return httpx.Response(200, json={"choices": [{"message": {"content": "修 Python 的 bug"}}]})

    monkeypatch.setattr(titles, "_make_client", mock_http(handler))
    await titles.generate(conversation["id"], "新对话", "帮我修一下这个 bug")

    # 对话本身不受影响：标题仍是兜底值。
    detail = (await client.get(f"/api/conversations/{conversation['id']}")).json()
    assert detail["conversation"]["title"] == "新对话"
    # 失败原因落在设置里，界面能读到。
    settings = (await client.get("/api/system/title")).json()
    assert settings["last_error"], "起标题失败必须留下原因（铁律 11）"
    assert settings["last_error_at"]

    # 网关恢复后再生成一次：标题写回，过期的失败记录被清掉。
    state["ok"] = True
    await titles.generate(conversation["id"], "新对话", "帮我修一下这个 bug")

    after = (await client.get("/api/system/title")).json()
    assert after["last_error"] is None and after["last_error_at"] is None
    retitled = (await client.get(f"/api/conversations/{conversation['id']}")).json()
    assert retitled["conversation"]["title"] == "修 Python 的 bug"
