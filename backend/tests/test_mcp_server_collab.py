"""对外 MCP 的多智能体协作工具：启动、观测、回复、取消与白名单。"""
from __future__ import annotations

import json
from pathlib import Path

import httpx

from app.collab import graph as graph_service
from app.collab.schemas import Duty, EdgeKind, EdgeSpec, GraphSpec, NodeSpec
from app.db import SessionLocal
from app.models import AgentProfile, Gateway
from helpers import collab_options
from mcp_helpers import (
    auth_header,
    call_tool,
    create_token,
    register,
    wait_until,
)


async def _make_ceo_scenario(tmp_path: Path, *, script: dict, owner_id: str | None = None) -> dict:
    script_path = tmp_path / "script.json"
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    script_path.write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
    async with SessionLocal() as session:
        gateway = Gateway(
            name="协作网关",
            kind="custom",
            base_url="https://gw.example/v1",
            protocol="openai",
            auth_style="bearer",
            owner_id=owner_id,
            selected_models=["fake-model"],
        )
        session.add(gateway)
        await session.commit()
        await session.refresh(gateway)
        ceo = AgentProfile(
            name="CEO",
            type_id="custom-cli",
            gateway_id=gateway.id,
            model="fake-model",
            options=collab_options(script_path, state_dir),
            owner_id=owner_id,
        )
        session.add(ceo)
        await session.commit()
        await session.refresh(ceo)
        ceo_id = ceo.id
        se = AgentProfile(
            name="SE",
            type_id="custom-cli",
            gateway_id=gateway.id,
            model="fake-model",
            options=collab_options(script_path, state_dir),
            owner_id=owner_id,
        )
        session.add(se)
        await session.commit()
        await session.refresh(se)
        se_id = se.id
    spec = GraphSpec(
        nodes=[
            NodeSpec(
                key="ceo",
                agent_profile_id=ceo_id,
                label="CEO",
                duty=Duty.COORDINATOR,
            ),
            NodeSpec(
                key="se",
                agent_profile_id=se_id,
                label="SE",
                duty=Duty.ENGINEER,
            ),
        ],
        edges=[
            EdgeSpec(
                id="edge-ceo-se",
                from_key="ceo",
                to_key="se",
                kind=EdgeKind.ASSIGN,
            )
        ],
    )
    return {
        "ceo": ceo_id,
        "graph": graph_service.to_storable(spec),
        "state_dir": state_dir,
    }


async def _create_team(
    client: httpx.AsyncClient,
    scenario: dict,
    *,
    name: str = "单节点协作组",
    headers: dict[str, str] | None = None,
) -> str:
    response = await client.post(
        "/api/collab/teams",
        json={"name": name, "entry_key": "ceo", "graph": scenario["graph"]},
        headers=headers or {},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def test_collab_tools_end_to_end_start_summary_timeline_detail_reply(
    client: httpx.AsyncClient, tmp_path: Path
):
    scenario = await _make_ceo_scenario(
        tmp_path,
        script={
            "ceo": [
                {
                    "action": "ask_user",
                    "question": "要继续吗？",
                    "options": [
                        {"label": "继续", "value": "继续"},
                        {"label": "停止", "value": "停止"},
                    ],
                },
                {"action": "done", "summary": "已完成"},
            ]
        },
    )
    team_id = await _create_team(client, scenario)

    is_error, teams, _ = await call_tool(client, "coda_list_teams", {})
    assert is_error is False
    assert [item["id"] for item in teams["items"]] == [team_id]

    is_error, started, _ = await call_tool(
        client,
        "coda_start_collab",
        {"team": team_id, "goal": "做一个任务"},
    )
    assert is_error is False
    run_id = started["collab_run_id"]
    assert started["status"] == "running"

    async def waiting():
        is_err, data, _ = await call_tool(
            client, "coda_get_collab_summary", {"collab_run_id": run_id}
        )
        return not is_err and data["status"] == "waiting_user"

    await wait_until(waiting, timeout=8)
    is_error, summary, _ = await call_tool(
        client, "coda_get_collab_summary", {"collab_run_id": run_id}
    )
    assert is_error is False
    assert summary["pending_question"]["question"] == "要继续吗？"
    assert [item["value"] for item in summary["pending_question"]["options"]] == [
        "继续",
        "停止",
    ]
    assert summary["tickets"][0]["state"] == "blocked"
    assert summary["team_id"] == team_id

    is_error, timeline, _ = await call_tool(
        client,
        "coda_read_collab_timeline",
        {"collab_run_id": run_id, "after_sequence": 0, "limit": 30},
    )
    assert is_error is False
    roles = [item["role_key"] for item in timeline["items"]]
    assert roles[0] == "user"
    assert "ceo" in roles
    ceo_step = next(item for item in timeline["items"] if item["role_key"] == "ceo")
    assert ceo_step["step_id"]

    is_error, detail, _ = await call_tool(
        client,
        "coda_get_collab_step_detail",
        {
            "collab_run_id": run_id,
            "step_id": ceo_step["step_id"],
            "channels": ["output", "tools", "logs", "errors"],
        },
    )
    assert is_error is False
    assert detail["step"]["step_id"] == ceo_step["step_id"]
    assert detail["entries"]
    assert detail["tool_calls"] == []

    is_error, replied, _ = await call_tool(
        client,
        "coda_reply_collab",
        {"collab_run_id": run_id, "message": "继续"},
    )
    assert is_error is False
    assert replied["status"] == "running"

    async def done():
        is_err, data, _ = await call_tool(
            client, "coda_get_collab_summary", {"collab_run_id": run_id}
        )
        return not is_err and data["status"] == "done"

    await wait_until(done, timeout=8)
    is_error, summary2, _ = await call_tool(
        client, "coda_get_collab_summary", {"collab_run_id": run_id}
    )
    assert is_error is False
    assert summary2["tickets"][0]["state"] == "done"
    assert summary2["pending_question"] is None

    is_error, timeline2, _ = await call_tool(
        client,
        "coda_read_collab_timeline",
        {
            "collab_run_id": run_id,
            "after_sequence": timeline["next_after_sequence"],
            "limit": 30,
        },
    )
    assert is_error is False
    assert any(
        item["role_key"] == "user" and item["content_preview"] == "继续"
        for item in timeline2["items"]
    )

    is_error, cancelled, _ = await call_tool(
        client, "coda_cancel_collab", {"collab_run_id": run_id}
    )
    assert is_error is False
    assert cancelled["ok"] is True
    assert cancelled["status"] == "done"


async def test_collab_cancel_interrupts_running_turn(
    client: httpx.AsyncClient, tmp_path: Path
):
    scenario = await _make_ceo_scenario(
        tmp_path,
        script={"ceo": [{"action": "done", "summary": "不该走到这里"}]},
    )
    gate_file = scenario["state_dir"] / "gate-ceo"
    gate_file.write_text("gate", encoding="utf-8")
    team_id = await _create_team(client, scenario, name="可取消组")
    is_error, started, _ = await call_tool(
        client,
        "coda_start_collab",
        {"team": team_id, "goal": "长任务"},
    )
    assert is_error is False
    run_id = started["collab_run_id"]

    async def running_step():
        is_err, data, _ = await call_tool(
            client, "coda_get_collab_summary", {"collab_run_id": run_id}
        )
        return not is_err and data["status"] == "running" and bool(data["active_steps"])

    await wait_until(running_step, timeout=8)
    is_error, cancelled, _ = await call_tool(
        client, "coda_cancel_collab", {"collab_run_id": run_id}
    )
    assert is_error is False
    assert cancelled["ok"] is True
    assert cancelled["cancelled"] is True
    assert cancelled["status"] in ("interrupted", "cancelled")
    gate_file.unlink(missing_ok=True)

    async def interrupted():
        is_err, data, _ = await call_tool(
            client, "coda_get_collab_summary", {"collab_run_id": run_id}
        )
        return not is_err and data["status"] in ("interrupted", "cancelled")

    await wait_until(interrupted, timeout=8)


async def test_collab_whitelist_and_cross_user_isolation(
    mcp_auth_client: httpx.AsyncClient, tmp_path: Path
):
    root = await register(mcp_auth_client, "root")
    alice = await register(mcp_auth_client, "alice")
    bob = await register(mcp_auth_client, "bob")
    alice_headers = auth_header(alice["access_token"])
    bob_headers = auth_header(bob["access_token"])
    scenario = await _make_ceo_scenario(
        tmp_path,
        script={"ceo": [{"action": "done", "summary": "完成"}]},
        owner_id=alice["user"]["id"],
    )
    team1 = await _create_team(
        mcp_auth_client, scenario, name="甲组", headers=alice_headers
    )
    team2 = await _create_team(
        mcp_auth_client, scenario, name="乙组", headers=alice_headers
    )
    alice_token = (
        await create_token(
            mcp_auth_client,
            headers=alice_headers,
            scopes=["collab"],
            allowed_team_ids=[team1],
        )
    )["token"]
    bob_token = (
        await create_token(
            mcp_auth_client,
            headers=bob_headers,
            scopes=["collab"],
        )
    )["token"]

    is_error, listed, _ = await call_tool(
        mcp_auth_client, "coda_list_teams", token=alice_token
    )
    assert is_error is False
    assert [item["id"] for item in listed["items"]] == [team1]

    is_error, denied, _ = await call_tool(
        mcp_auth_client,
        "coda_start_collab",
        {"team": team2, "goal": "越权"},
        token=alice_token,
    )
    assert is_error is True
    assert "白名单" in str(denied)

    is_error, denied_bob, _ = await call_tool(
        mcp_auth_client,
        "coda_start_collab",
        {"team": team1, "goal": "越权"},
        token=bob_token,
    )
    assert is_error is True
    assert "不存在或无权访问" in str(denied_bob)

    # 只有 agents 作用域的令牌看不到协作工具
    agents_only = (
        await create_token(
            mcp_auth_client,
            headers=alice_headers,
            scopes=["agents"],
        )
    )["token"]
    from mcp_helpers import rpc

    denied_scope = await rpc(
        mcp_auth_client,
        "tools/call",
        {"name": "coda_list_teams", "arguments": {}},
        token=agents_only,
        request_id=8,
    )
    assert denied_scope.json()["error"]["code"] == -32601
