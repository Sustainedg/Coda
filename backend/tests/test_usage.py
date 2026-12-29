"""用量接口：单一账本合账、token 归一化汇总、技能调用统计与时间范围过滤。"""
from __future__ import annotations

from datetime import datetime, timezone

import httpx

from app.db import SessionLocal
from app.models import Conversation, Message, Skill, UsageRecord
from app.runtime import usage_ledger
from helpers import make_gateway, make_profile


async def _seed_conversation(
    profile_id: str,
    entries: list[dict],
    *,
    materialize_ledger: bool = True,
) -> str:
    """直接落一条对话与若干条助手消息（不跑智能体，只造统计原料）。

    ``materialize_ledger=True`` 时同时把每条带 ``usage`` 的消息落成 ``source=legacy`` 的
    账本行（等价于启动期回填的结果），这样针对「用量总览」的接口断言就能验证「只读账本」
    的新口径；需要测真实回填逻辑的用例请传 ``materialize_ledger=False`` 再自行调用
    :func:`usage_ledger.backfill_legacy_messages`。
    """
    async with SessionLocal() as session:
        conversation = Conversation(agent_profile_id=profile_id, title="用量测试")
        session.add(conversation)
        await session.flush()
        conv_id = conversation.id
        for index, entry in enumerate(entries):
            created_at = entry.get(
                "created_at", datetime(2026, 11, 10 + index, 12, 0, tzinfo=timezone.utc)
            )
            agent_profile_id = entry.get("agent_profile_id", profile_id)
            session.add(
                Message(
                    conversation_id=conv_id,
                    role="assistant",
                    content=entry.get("content", f"回复 {index}"),
                    usage=entry.get("usage", {}),
                    usage_protocol=entry.get("usage_protocol"),
                    agent_profile_id=entry.get("agent_profile_id"),
                    parts=entry.get("parts", []),
                    created_at=created_at,
                )
            )
            usage = entry.get("usage")
            if materialize_ledger and usage:
                counts = usage_ledger.normalize_usage(usage, protocol=entry.get("usage_protocol"))
                if any(
                    counts.get(field) is not None
                    for field in (
                        "input_tokens",
                        "output_tokens",
                        "cache_read_tokens",
                        "cache_creation_tokens",
                    )
                ):
                    await usage_ledger.record(
                        session,
                        usage_ledger.build_record(
                            run_id=f"legacy:test-{conv_id}-{index}",
                            request_id=f"test-{conv_id}-{index}",
                            source=usage_ledger.SOURCE_LEGACY,
                            counts=counts,
                            conversation_id=conv_id,
                            agent_profile_id=agent_profile_id,
                            usage_protocol=entry.get("usage_protocol"),
                            created_at=created_at,
                            request_started_at=created_at,
                        ),
                    )
        await session.commit()
        return conv_id


def _skill_part(slug: str) -> dict:
    """一条「调用技能」的工具调用 part（Claude Code 的 ``Skill`` 工具）。"""
    return {"kind": "tool_call", "id": f"call-{slug}", "name": "Skill", "input": {"skill": slug}}


async def test_usage_overview_normalises_tokens_across_field_names(client: httpx.AsyncClient):
    """Claude Code 的分离式记法与 OpenAI 的包含式记法要汇到同一组字段。"""
    profile = await make_profile(client)
    await _seed_conversation(
        profile["id"],
        [
            # Claude Code：缓存与 input_tokens 分离
            {
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 40,
                    "cache_read_input_tokens": 900,
                    "cache_creation_input_tokens": 100,
                }
            },
            # OpenAI 兼容：prompt/completion + cached_tokens
            {
                "usage": {
                    "prompt_tokens": 200,
                    "completion_tokens": 50,
                    "total_tokens": 250,
                    "cached_tokens": 100,
                }
            },
        ],
    )

    data = (await client.get("/api/usage/overview")).json()
    tokens = data["tokens"]

    assert tokens["messages"] == 2
    # 统一口径后「输入」是普通输入（不含缓存）：
    #   Claude 分离式 = 100；OpenAI 包含式 = 200 - 100(缓存) = 100。
    assert tokens["input"] == 200
    assert tokens["output"] == 90
    assert tokens["cache_read"] == 1000
    assert tokens["cache_creation"] == 100
    assert tokens["total"] == 1140 + 250  # 分离式那条＝100+40+900+100
    # 分母：分离式 = 100+900+100 = 1100，包含式 = 200，合计 1300
    assert tokens["cache_ratio"] == 1000 / 1300

    assert data["conversations"] == 1
    assert len(data["by_agent"]) == 1
    assert data["by_agent"][0]["name"] == profile["name"]
    assert data["by_conversation"][0]["tokens"]["total"] == 1390
    assert [day["date"] for day in data["daily"]] == ["2026-11-10", "2026-11-11"]


async def test_usage_overview_ignores_messages_without_usage(client: httpx.AsyncClient):
    """没有上报计数的助手消息（空 usage）不参与统计，也不虚增对话数。"""
    profile = await make_profile(client)
    await _seed_conversation(profile["id"], [{}])

    data = (await client.get("/api/usage/overview")).json()
    assert data["tokens"]["messages"] == 0
    assert data["tokens"]["cache_ratio"] is None
    assert data["conversations"] == 0
    assert data["by_agent"] == []


async def test_usage_overview_counts_skill_calls(client: httpx.AsyncClient):
    """技能用量＝调用次数：从消息 parts 里的 ``Skill`` 工具调用数出来（不是分配次数）。"""
    profile = await make_profile(client, type_id="claude-code", options={})
    async with SessionLocal() as session:
        session.add(Skill(id="claude-code:dev-god", type_id="claude-code", slug="dev-god", name="编程大神"))
        await session.commit()

    await _seed_conversation(
        profile["id"],
        [
            {"usage": {"input_tokens": 10, "output_tokens": 5},
             "parts": [_skill_part("dev-god"), _skill_part("dev-god")]},
            {"usage": {"input_tokens": 10, "output_tokens": 5},
             "parts": [{"kind": "tool_call", "id": "c", "name": "Bash", "input": {"command": "ls"}}]},
        ],
    )

    skills = (await client.get("/api/usage/overview")).json()["skills"]
    assert skills["calls"] == 2
    assert skills["skills_used"] == 1
    assert skills["top"][0]["id"] == "claude-code:dev-god"
    assert skills["top"][0]["name"] == "编程大神"
    assert skills["top"][0]["calls"] == 2


async def test_usage_overview_resolves_platform_library_skill(client: httpx.AsyncClient):
    """运行时调用 ``<内核>:<slug>`` 时，能匹配到统一技能中心里 type_id 为空的平台库技能。"""
    profile = await make_profile(client, type_id="claude-code", options={})
    async with SessionLocal() as session:
        session.add(
            Skill(
                id="claude-code:dev-god",
                type_id="claude-code",
                slug="dev-god",
                name="内核自带编程大神",
                source_kind="system",
            )
        )
        session.add(
            Skill(
                id="lib:local:dev-god",
                type_id="",
                slug="dev-god",
                name="平台里的编程大神",
                source_kind="user",
                owner_id=None,
            )
        )
        await session.commit()

    await _seed_conversation(
        profile["id"],
        [
            {
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "parts": [_skill_part("dev-god")],
            }
        ],
    )

    skills = (await client.get("/api/usage/overview")).json()["skills"]
    assert skills["calls"] == 1
    top = skills["top"][0]
    assert top["id"] == "lib:local:dev-god"
    assert top["name"] == "平台里的编程大神"
    assert top["source_label"] == "自制技能"


async def test_usage_overview_only_counts_declared_skill_invocations(client: httpx.AsyncClient):
    """未声明「技能调用」识别方式的内核不会被计入（默认 ``skill_invocation`` 返回 None）。"""
    profile = await make_profile(client)  # custom-cli：不识别技能调用
    await _seed_conversation(
        profile["id"],
        [{"usage": {"prompt_tokens": 1, "completion_tokens": 1}, "parts": [_skill_part("dev-god")]}],
    )

    skills = (await client.get("/api/usage/overview")).json()["skills"]
    assert skills["calls"] == 0
    assert skills["top"] == []


async def test_usage_overview_filters_by_time_range(client: httpx.AsyncClient):
    """start / end 只保留窗口内的账本行（end 为开区间），token 与技能调用一起被过滤。"""
    profile = await make_profile(client, type_id="claude-code", options={})
    await _seed_conversation(
        profile["id"],
        [
            {"created_at": datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc),
             "usage": {"input_tokens": 100, "output_tokens": 0}, "parts": [_skill_part("dev-god")]},
            {"created_at": datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc),
             "usage": {"input_tokens": 200, "output_tokens": 0}, "parts": [_skill_part("dev-god")]},
            {"created_at": datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc),
             "usage": {"input_tokens": 400, "output_tokens": 0}},
        ],
    )

    query = "start=2026-11-11T00:00:00Z&end=2026-11-12T00:00:00Z"
    data = (await client.get(f"/api/usage/overview?{query}")).json()
    assert data["tokens"]["messages"] == 1
    assert data["tokens"]["input"] == 200
    assert data["skills"]["calls"] == 1
    assert data["daily"] == [{"date": "2026-11-11", "input": 200, "output": 0, "total": 200}]


async def test_usage_overview_rejects_a_bad_range(client: httpx.AsyncClient):
    """时间点解析不了就明确报 400，不静默当成「全部时间」。"""
    response = await client.get("/api/usage/overview?start=昨天")
    assert response.status_code == 400
    assert "昨天" in response.json()["detail"]


async def test_usage_overview_keeps_name_of_a_soft_deleted_agent(client: httpx.AsyncClient):
    """智能体被软删除后，历史账本仍归属它、并继续显示当时的名字。"""
    gateway = await make_gateway(client)
    profile = await make_profile(client, gateway_id=gateway["id"])
    await _seed_conversation(
        profile["id"], [{"usage": {"prompt_tokens": 10, "completion_tokens": 5}}]
    )
    assert (await client.delete(f"/api/agents/{profile['id']}")).status_code == 204

    data = (await client.get("/api/usage/overview")).json()
    assert data["tokens"]["total"] == 15
    assert data["by_agent"][0]["name"] == profile["name"]


async def test_usage_overview_filters_by_agent(client: httpx.AsyncClient):
    """agent_id 只统计这一个智能体：智能体设定页「统计」标签的数据源。"""
    profile_a = await make_profile(client, name="智能体A")
    profile_b = await make_profile(client, name="智能体B")
    await _seed_conversation(
        profile_a["id"], [{"usage": {"input_tokens": 30, "output_tokens": 10}}]
    )
    await _seed_conversation(
        profile_b["id"], [{"usage": {"input_tokens": 70, "output_tokens": 20}}]
    )

    data = (
        await client.get(f"/api/usage/overview?agent_id={profile_a['id']}")
    ).json()
    assert data["tokens"]["input"] == 30
    assert data["tokens"]["total"] == 40
    assert [item["id"] for item in data["by_agent"]] == [profile_a["id"]]
    assert data["conversations"] == 1

    # 不传 agent_id 仍是平台 / 用户全量口径（回归）。
    total = (await client.get("/api/usage/overview")).json()
    assert total["tokens"]["input"] == 100


async def test_usage_overview_agent_filter_rejects_unknown_agent(client: httpx.AsyncClient):
    """agent_id 不存在（或已软删除）时明确 422，不静默当成「没有用量」。"""
    response = await client.get("/api/usage/overview?agent_id=不存在的智能体")
    assert response.status_code == 422
    assert "不存在" in response.json()["detail"]


# ---------------------------------------------------------------------------
# M1：单一账本合账（历史回填 + 总览 = 明细求和）
# ---------------------------------------------------------------------------


def _record_total(row: dict) -> int:
    return (
        (row.get("input_tokens") or 0)
        + (row.get("output_tokens") or 0)
        + (row.get("cache_read_tokens") or 0)
        + (row.get("cache_creation_tokens") or 0)
    )


async def test_backfill_legacy_messages_and_overview_reads_single_ledger(
    client: httpx.AsyncClient,
):
    """回填后总览只读账本 = 明细求和；重复回填不双记；保留协议与 @ 召唤归属。"""
    profile = await make_profile(client, name="主场智能体")
    summoned = await make_profile(client, name="被召唤智能体")
    async with SessionLocal() as session:
        conv = Conversation(agent_profile_id=profile["id"], title="回填测试")
        session.add(conv)
        await session.flush()
        cid = conv.id
        # pi_camel 分离式：input / cacheRead / cacheWrite / output。
        session.add(
            Message(
                conversation_id=cid, role="assistant", content="一",
                usage={"input": 100, "output": 10, "cacheRead": 40, "cacheWrite": 0},
                usage_protocol="pi_camel",
                created_at=datetime(2026, 10, 1, 12, tzinfo=timezone.utc),
            )
        )
        # @ 召唤轮：agent_profile_id 指向被召唤的智能体。
        session.add(
            Message(
                conversation_id=cid, role="assistant", content="二",
                usage={"input_tokens": 5, "output_tokens": 2},
                agent_profile_id=summoned["id"],
                created_at=datetime(2026, 10, 2, 12, tzinfo=timezone.utc),
            )
        )
        await session.commit()

    async with SessionLocal() as session:
        stats = await usage_ledger.backfill_legacy_messages(session)
        await session.commit()
    assert stats["written"] == 2

    overview = (await client.get("/api/usage/overview")).json()
    records = (await client.get("/api/usage/records", params={"limit": 200})).json()["records"]
    assert len(records) == 2
    # 总览总 token 与明细逐行求和 100% 相等。
    assert overview["tokens"]["total"] == sum(_record_total(row) for row in records)
    # 修复「丢失 usage_protocol」：pi_camel 必须按分离式归一（cacheRead 单列，不并入输入）。
    pi_row = next(row for row in records if row["usage_protocol"] == "pi_camel")
    assert pi_row["input_tokens"] == 100
    assert pi_row["cache_read_tokens"] == 40
    # @ 召唤归属正确。
    assert summoned["id"] in {row["id"] for row in overview["by_agent"]}

    # 重复回填：完成标记已写，第二次毫秒短路，不再记忆。
    async with SessionLocal() as session:
        again = await usage_ledger.backfill_legacy_messages(session)
        await session.commit()
    assert again == {"scanned": 0, "written": 0, "skipped": 0}


async def test_overview_skips_empty_billing_rows_and_external_legacy_rows(
    client: httpx.AsyncClient,
):
    """仅窗口快照行与旧库残留 origin=external 行不计入总览（不虚增轮次 / 成本 / 榜单）。"""
    profile = await make_profile(client)
    conversation_id = await _seed_conversation(profile["id"], [])
    async with SessionLocal() as session:
        # 仅窗口快照：context_tokens 有值，计费列全 None。
        await usage_ledger.record(
            session,
            usage_ledger.build_record(
                run_id="ctx-only", request_id="ctx-only", source=usage_ledger.SOURCE_NATIVE,
                counts={**usage_ledger.normalize_usage({}), "context_tokens": 500},
                conversation_id=conversation_id,
            ),
        )
        # 旧库残留的外部 API 流量。
        await usage_ledger.record(
            session,
            usage_ledger.build_record(
                run_id="external-1", request_id="external-1", source=usage_ledger.SOURCE_GATEWAY,
                counts=usage_ledger.normalize_usage({"input_tokens": 999}),
                origin=usage_ledger.ORIGIN_EXTERNAL, api_key_id="k-1",
                conversation_id=conversation_id,
            ),
        )
        await session.commit()

    data = (await client.get("/api/usage/overview")).json()
    assert data["tokens"]["messages"] == 0
    assert data["tokens"]["total"] == 0
    assert data["cost_coverage"]["unknown"] == 0
    # 外部行不会以「（已移除的智能体）」冒出来。
    assert data["by_agent"] == []
    assert all("（已移除的智能体）" != (row["name"] or "") for row in data["by_agent"])

    # 明细默认也排除这两类；include_external / include_empty 才看得到。
    assert (await client.get("/api/usage/records")).json()["records"] == []
    external = (
        await client.get("/api/usage/records", params={"include_external": "true"})
    ).json()["records"]
    assert [row["run_id"] for row in external] == ["external-1"]
    empties = (
        await client.get("/api/usage/records", params={"include_empty": "true"})
    ).json()["records"]
    assert [row["run_id"] for row in empties] == ["ctx-only"]


async def test_overview_counts_runs_vs_requests_for_gateway(client: httpx.AsyncClient):
    """同一 run 下多条 gateway 行：轮次 = 1，请求数 = N，总量为各请求之和。"""
    profile = await make_profile(client)
    async with SessionLocal() as session:
        for index in range(3):
            await usage_ledger.record(
                session,
                usage_ledger.build_record(
                    run_id="multi-req-run", request_id=f"req-{index}",
                    source=usage_ledger.SOURCE_GATEWAY,
                    counts=usage_ledger.normalize_usage({"input_tokens": 10}),
                    agent_profile_id=profile["id"],
                ),
            )
        await session.commit()

    data = (await client.get("/api/usage/overview")).json()
    assert data["tokens"]["messages"] == 1
    assert data["tokens"]["requests"] == 3
    assert data["tokens"]["total"] == 30


async def test_usage_records_supports_time_range_and_agent_filter(client: httpx.AsyncClient):
    """账本明细支持 start/end/agent_id/include_empty，返回项包含 api_key_id。"""
    profile = await make_profile(client, name="甲")
    other = await make_profile(client, name="乙")
    conversation_id = await _seed_conversation(profile["id"], [])
    async with SessionLocal() as session:
        await usage_ledger.record(
            session,
            usage_ledger.build_record(
                run_id="rec-a", request_id="ra", source=usage_ledger.SOURCE_GATEWAY,
                counts=usage_ledger.normalize_usage({"input_tokens": 10}),
                conversation_id=conversation_id, agent_profile_id=profile["id"],
                created_at=datetime(2026, 11, 10, tzinfo=timezone.utc),
            ),
        )
        await usage_ledger.record(
            session,
            usage_ledger.build_record(
                run_id="rec-b", request_id="rb", source=usage_ledger.SOURCE_NATIVE,
                counts=usage_ledger.normalize_usage({"input_tokens": 20}),
                conversation_id=conversation_id, agent_profile_id=other["id"],
                created_at=datetime(2026, 11, 11, tzinfo=timezone.utc),
            ),
        )
        # 仅窗口行：默认被排除，include_empty 才看得到。
        await usage_ledger.record(
            session,
            usage_ledger.build_record(
                run_id="rec-ctx", request_id="rc", source=usage_ledger.SOURCE_NATIVE,
                counts={**usage_ledger.normalize_usage({}), "context_tokens": 300},
                conversation_id=conversation_id, agent_profile_id=profile["id"],
                created_at=datetime(2026, 11, 12, tzinfo=timezone.utc),
            ),
        )
        await session.commit()

    everything = (await client.get("/api/usage/records")).json()
    assert len(everything["records"]) == 2
    assert everything["has_more"] is False
    assert "api_key_id" in everything["records"][0]

    ranged = (
        await client.get(
            "/api/usage/records",
            params={"start": "2026-11-11T00:00:00Z", "end": "2026-11-12T00:00:00Z"},
        )
    ).json()["records"]
    assert [row["run_id"] for row in ranged] == ["rec-b"]

    by_agent = (
        await client.get("/api/usage/records", params={"agent_id": profile["id"]})
    ).json()["records"]
    assert [row["run_id"] for row in by_agent] == ["rec-a"]

    with_empty = (
        await client.get("/api/usage/records", params={"include_empty": "true"})
    ).json()["records"]
    assert {row["run_id"] for row in with_empty} == {"rec-a", "rec-b", "rec-ctx"}

    bad = await client.get("/api/usage/records", params={"source": "nope"})
    assert bad.status_code == 422


async def test_conversation_detail_returns_ledger_usage_summary(client: httpx.AsyncClient):
    """GET /api/conversations/{id} 返回 usage_summary，且与账本精确一致。"""
    profile = await make_profile(client)
    conversation_id = await _seed_conversation(
        profile["id"],
        [
            {"usage": {"input_tokens": 100, "output_tokens": 10}},
            {"usage": {"input_tokens": 50, "output_tokens": 5}},
        ],
    )

    detail = (await client.get(f"/api/conversations/{conversation_id}")).json()
    summary = detail["usage_summary"]
    assert summary is not None
    assert summary["input"] == 150
    assert summary["output"] == 15
    assert summary["total"] == 165
    assert summary["messages"] == 2
    assert summary["requests"] == 2


async def test_ledger_survives_conversation_deletion(client: httpx.AsyncClient):
    """账本是权威源：删对话 / 删消息后，已记的用量仍要能看到。"""
    profile = await make_profile(client)
    conversation_id = await _seed_conversation(profile["id"], [])
    async with SessionLocal() as session:
        await usage_ledger.mark_ledger_started(
            session, when=datetime(2026, 11, 1, tzinfo=timezone.utc)
        )
        await usage_ledger.record(
            session,
            usage_ledger.build_record(
                run_id="del-run", request_id="req-del",
                source=usage_ledger.SOURCE_GATEWAY,
                counts=usage_ledger.normalize_usage({"input_tokens": 77}),
                conversation_id=conversation_id,
                created_at=datetime(2026, 11, 10, tzinfo=timezone.utc),
            ),
        )
        await session.commit()

    async with SessionLocal() as session:
        await session.delete(await session.get(Conversation, conversation_id))
        await session.commit()

    data = (await client.get("/api/usage/overview")).json()
    assert data["tokens"]["input"] == 77
    # 对话已删除：标题不可见，但账本行仍按归属进入榜单。
    assert data["by_conversation"][0]["title"] == "（已删除的对话）"


async def test_pricing_crud_and_csv_export(client: httpx.AsyncClient):
    profile = await make_profile(client)
    conversation_id = await _seed_conversation(profile["id"], [])
    created = await client.post(
        "/api/usage/pricing",
        json={"model_pattern": "claude-x", "input_per_million": 3, "output_per_million": 15},
    )
    assert created.status_code == 200, created.text
    listed = (await client.get("/api/usage/pricing")).json()["pricing"]
    assert len(listed) == 1 and listed[0]["model_pattern"] == "claude-x"

    async with SessionLocal() as session:
        await usage_ledger.mark_ledger_started(
            session, when=datetime(2026, 11, 1, tzinfo=timezone.utc)
        )
        await usage_ledger.record(
            session,
            usage_ledger.build_record(
                run_id="csv-run", request_id="r1",
                source=usage_ledger.SOURCE_GATEWAY,
                counts=usage_ledger.normalize_usage({"input_tokens": 12, "output_tokens": 3}),
                conversation_id=conversation_id,
                model="claude-x",
                created_at=datetime(2026, 11, 10, tzinfo=timezone.utc),
            ),
        )
        await session.commit()

    export = await client.get("/api/usage/records/export.csv")
    assert export.status_code == 200
    assert "text/csv" in export.headers["content-type"]
    body = export.text.lstrip("\ufeff")
    assert body.startswith("created_at,source,origin")
    assert "csv-run" in body

    deleted = await client.delete(f"/api/usage/pricing/{created.json()['id']}")
    assert deleted.status_code == 200
    assert (await client.get("/api/usage/pricing")).json()["pricing"] == []


async def test_overview_reports_cost_and_coverage(client: httpx.AsyncClient):
    """成本只累加已定价行；覆盖率区分 estimated / unknown（历史行算 unknown）。"""
    profile = await make_profile(client)
    conversation_id = await _seed_conversation(
        profile["id"],
        [
            {
                "usage": {"input_tokens": 100},
                "created_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
            }
        ],
    )
    async with SessionLocal() as session:
        await usage_ledger.record(
            session,
            usage_ledger.build_record(
                run_id="cost-a", request_id="a",
                source=usage_ledger.SOURCE_GATEWAY,
                counts=usage_ledger.normalize_usage({"input_tokens": 10}),
                conversation_id=conversation_id,
                cost_usd=0.25,
                cost_source=usage_ledger.COST_ESTIMATED,
                created_at=datetime(2026, 11, 10, tzinfo=timezone.utc),
            ),
        )
        await usage_ledger.record(
            session,
            usage_ledger.build_record(
                run_id="cost-b", request_id="b",
                source=usage_ledger.SOURCE_NATIVE,
                counts=usage_ledger.normalize_usage({"input_tokens": 20}),
                conversation_id=conversation_id,
                created_at=datetime(2026, 11, 11, tzinfo=timezone.utc),
            ),
        )
        await session.commit()

    data = (await client.get("/api/usage/overview")).json()
    assert data["cost_usd"] == 0.25
    assert data["cost_coverage"]["estimated"] == 1
    assert data["cost_coverage"]["unknown"] == 2  # 历史回填 1 + 未定价账本行 1
