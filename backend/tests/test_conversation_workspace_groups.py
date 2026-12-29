"""对话工作目录归属（项目文件夹）的后端契约测试。

覆盖三件事：
1. 新建对话时空白工作目录统一存 ``None``（与 PATCH 口径一致）；
2. 首尾空白会被清洗掉；
3. 可复用空对话接口返回 ``workspace_dir``，前端才能按项目目录精确复用。
"""
from __future__ import annotations

import httpx
import pytest_asyncio

from app.main import app
from db_reset import reset_database
from helpers import make_agent


@pytest_asyncio.fixture
async def client():
    await reset_database()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_new_conversation_stores_blank_workspace_as_none(client: httpx.AsyncClient):
    """空白工作目录（空串 / 纯空格）落库为 ``None``，归入「默认」文件夹。"""
    agent = await make_agent(client)
    for blank in ("", "   ", "\t\n"):
        response = await client.post(
            "/api/conversations",
            json={"agent_profile_id": agent["id"], "workspace_dir": blank},
        )
        assert response.status_code == 201, response.text
        assert response.json()["workspace_dir"] is None


async def test_new_conversation_trims_workspace_whitespace(client: httpx.AsyncClient):
    """工作目录首尾空白在新建时就被清洗，不把带空格的路径写进库。"""
    agent = await make_agent(client)
    response = await client.post(
        "/api/conversations",
        json={"agent_profile_id": agent["id"], "workspace_dir": "  /tmp/项目目录  "},
    )
    assert response.status_code == 201, response.text
    assert response.json()["workspace_dir"] == "/tmp/项目目录"


async def test_reusable_conversations_return_workspace_dir(client: httpx.AsyncClient):
    """可复用空对话候选带出 ``workspace_dir``，前端据此区分默认夹与项目夹。"""
    agent = await make_agent(client)
    project = (
        await client.post(
            "/api/conversations",
            json={"agent_profile_id": agent["id"], "workspace_dir": "  /tmp/项目A  "},
        )
    ).json()
    default = (
        await client.post("/api/conversations", json={"agent_profile_id": agent["id"]})
    ).json()

    response = await client.get("/api/conversations/reusable")
    assert response.status_code == 200, response.text
    items = {item["id"]: item for item in response.json()["items"]}
    assert items[project["id"]]["workspace_dir"] == "/tmp/项目A"
    assert items[default["id"]]["workspace_dir"] is None
