"""T01–T02 · 多内核 MCP 连接路由的纯决策、能力与挂载契约。"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.agents import AgentContext, all_agents, get_agent
from app.agents.base import AgentDefinition, Capabilities, McpCompatibility, Runtime
from app.agents.mcp import McpMount, McpServerSpec
from app.runtime import mcp as mcp_service
from app.runtime import mcp_routing
from app.runtime.mcp_common import McpError


class _CountingDefinition(AgentDefinition):
    """可计数的假适配器：按传入矩阵返回三态。"""

    id = "routing-counting"
    name = "计数内核"
    runtime = Runtime.API
    provisioner = None
    capabilities = Capabilities(mcp=True)

    def __init__(self, matrix: dict[tuple[str, str], str]) -> None:
        self.matrix = matrix
        self.calls: list[tuple[str, str]] = []

    def mcp_compatibility(self, transport: str, auth_mode: str) -> McpCompatibility:
        self.calls.append((transport, auth_mode))
        status = self.matrix.get((transport, auth_mode), "unknown")
        reason = None if status == "supported" else f"{status}:{transport}:{auth_mode}"
        return McpCompatibility(status, reason)

    def build_invocation(self, ctx: AgentContext):  # pragma: no cover
        raise NotImplementedError

    def parse_line(self, line: str, run):  # pragma: no cover
        return ()


def _request(
    ref: str,
    *,
    transport: str = "http",
    auth_mode: str = "none",
    required: bool = False,
    slug: str | None = None,
    source_kind: str = "manual",
    source_type_id: str | None = None,
) -> mcp_routing.RouteRequest:
    return mcp_routing.RouteRequest(
        ref=ref,
        slug=slug or ref,
        source_kind=source_kind,
        transport=transport,
        auth_mode=auth_mode,
        required=required,
        source_type_id=source_type_id,
    )


def test_plan_connections_covers_three_transports_and_three_auth_modes():
    matrix = {
        (transport, auth): (
            "unknown"
            if auth == "identity" and transport == "sse"
            else "supported"
            if (transport, auth) != ("sse", "shared")
            else "unsupported"
        )
        for transport in ("stdio", "http", "sse")
        for auth in ("shared", "none", "identity")
    }
    definition = _CountingDefinition(matrix)
    requests = [
        _request(f"{transport}-{auth}", transport=transport, auth_mode=auth)
        for transport in ("stdio", "http", "sse")
        for auth in ("shared", "none", "identity")
    ]
    decisions = mcp_routing.plan_connections(definition, requests)
    assert len(decisions) == 9
    assert [item.ref for item in decisions] == [item.ref for item in requests]
    # 同一批内按组合复用，恰好 9 次能力查询；不跨请求缓存。
    assert len(definition.calls) == 9
    by_ref = {item.ref: item for item in decisions}
    assert by_ref["http-shared"].route == mcp_routing.ROUTE_DIRECT
    assert by_ref["http-shared"].reason_code == mcp_routing.REASON_NATIVE_SUPPORTED
    assert by_ref["sse-shared"].route == mcp_routing.ROUTE_BLOCKED
    assert by_ref["sse-shared"].reason_code == mcp_routing.REASON_TRANSPORT_UNSUPPORTED
    assert by_ref["sse-shared"].target_transport is None
    # 身份项在 supported 时直连，其它组合保持 blocked。
    assert by_ref["http-identity"].route == mcp_routing.ROUTE_DIRECT
    assert by_ref["sse-identity"].route == mcp_routing.ROUTE_BLOCKED

    # 重复组合复用批内缓存。
    definition.calls.clear()
    mcp_routing.plan_connections(
        definition,
        [_request("a", transport="http"), _request("b", transport="http")],
    )
    assert definition.calls == [("http", "none")]


def test_unknown_shared_is_direct_with_warning_but_identity_and_required_block():
    definition = _CountingDefinition({})
    shared = mcp_routing.plan_connections(definition, [_request("shared", auth_mode="shared")])[0]
    assert shared.route == mcp_routing.ROUTE_DIRECT
    assert shared.native_status == "unknown"
    assert shared.reason_code == mcp_routing.REASON_NATIVE_UNVERIFIED
    assert mcp_routing.route_action(shared, operation=mcp_routing.OP_RUN) == "warn"
    assert mcp_routing.route_action(shared, operation=mcp_routing.OP_ADD) == "warn"

    identity = mcp_routing.plan_connections(
        definition, [_request("identity", auth_mode="identity", required=True)]
    )[0]
    assert identity.route == mcp_routing.ROUTE_BLOCKED
    assert identity.reason_code == mcp_routing.REASON_IDENTITY_UNVERIFIED
    assert mcp_routing.route_action(identity, operation=mcp_routing.OP_RUN) == "reject"
    assert mcp_routing.route_action(identity, operation=mcp_routing.OP_SAVE) == "reject"

    required = mcp_routing.plan_connections(
        definition, [_request("required", auth_mode="shared", required=True)]
    )[0]
    assert required.route == mcp_routing.ROUTE_BLOCKED
    assert mcp_routing.route_action(required, operation=mcp_routing.OP_RUN) == "reject"


def test_blocked_optional_policy_keeps_storage_compat_but_skips_run():
    definition = _CountingDefinition({("sse", "shared"): "unsupported"})
    decision = mcp_routing.plan_connections(
        definition, [_request("sse", transport="sse", auth_mode="shared")]
    )[0]
    assert mcp_routing.route_action(decision, operation=mcp_routing.OP_ADD) == "reject"
    assert mcp_routing.route_action(decision, operation=mcp_routing.OP_SAVE) == "warn"
    assert mcp_routing.route_action(decision, operation=mcp_routing.OP_KEEP) == "warn"
    assert mcp_routing.route_action(decision, operation=mcp_routing.OP_RUN) == "skip"
    assert (
        mcp_routing.route_action(
            decision, operation=mcp_routing.OP_SAVE, existing=True
        )
        == "warn"
    )


def test_no_mcp_kernel_is_unsupported_and_preview_distinguishes_shape_from_unknown():
    doubao = get_agent("doubao-cli")
    assert doubao.mcp_compatibility("http", "none").status == "unsupported"
    decision = mcp_routing.plan_connections(
        doubao, [_request("none", auth_mode="none")]
    )[0]
    assert decision.route == mcp_routing.ROUTE_BLOCKED
    assert decision.reason_code == mcp_routing.REASON_NO_MCP

    unknown = _CountingDefinition({})
    preview = mcp_routing.route_preview(
        unknown,
        _request("unknown", transport="http", auth_mode="shared"),
        available=True,
        enabled=True,
        assignable=True,
        source_ok=True,
    )
    assert preview.route == mcp_routing.ROUTE_DIRECT
    assert preview.reason_code == mcp_routing.REASON_NATIVE_UNVERIFIED
    assert preview.can_add is True

    unavailable = mcp_routing.route_preview(
        unknown,
        _request("unavailable", transport="sse", auth_mode="shared"),
        available=False,
    )
    # 不可用优先于传输判断，但原生能力结果保持独立。
    assert unavailable.reason_code == mcp_routing.REASON_UNAVAILABLE
    assert unavailable.route == mcp_routing.ROUTE_BLOCKED
    assert unavailable.can_add is False
    assert unavailable.native_status == "unknown"


def test_required_unknown_fails_before_any_reader_call_and_reversed_order_is_same():
    from app.runtime import mcp_execution

    definition = _CountingDefinition({})
    scope = mcp_execution.McpScope(
        owner_id=None,
        profile_id="p",
        scenario=mcp_execution.McpScenario.CHAT,
    )
    required = mcp_execution.McpSelection(
        scope=scope,
        service_id="svc-required",
        slug="required",
        name="必需服务",
        source_kind="manual",
        transport="http",
        auth_mode="identity",
        required=True,
    )
    optional = mcp_execution.McpSelection(
        scope=scope,
        service_id="svc-optional",
        slug="optional",
        name="可选服务",
        source_kind="manual",
        transport="http",
        auth_mode="shared",
    )
    reads: list[str] = []

    def reader_for(item):
        async def _read():
            reads.append(item.slug)
            return McpServerSpec(
                name=item.name,
                slug=item.slug,
                transport="http",
                url="https://x.test",
            )

        return _read

    for selections in ([required, optional], [optional, required]):
        reads.clear()
        with pytest.raises(McpError) as excinfo:
            import asyncio

            # 直接走批处理：必需项失败发生在任何 reader 调用之前。
            asyncio.run(
                mcp_execution.prepare_connection_batch(
                    selections,
                    definition=definition,
                    reader_for=reader_for,
                )
            )
        assert excinfo.value.status_code == 422
        assert reads == []


def test_codex_http_and_sse_with_same_url_are_not_the_same_config(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    definition = get_agent("codex")
    url = "https://tools.example.test/mcp"
    http_spec = McpServerSpec(name="检索", slug="search", transport="http", url=url)
    sse_spec = McpServerSpec(name="检索", slug="search", transport="sse", url=url)
    http_ctx = AgentContext(
        agent_id="a", agent_name="a", workspace_dir=str(tmp_path), home_dir=str(tmp_path / "h1"),
        mcp_servers=[http_spec],
    )
    sse_ctx = AgentContext(
        agent_id="a", agent_name="a", workspace_dir=str(tmp_path), home_dir=str(tmp_path / "h2"),
        mcp_servers=[sse_spec],
    )
    http_mount = definition.mcp_mount(http_ctx)
    sse_mount = definition.mcp_mount(sse_ctx)
    assert http_mount is not None and sse_mount is not None
    assert "tools.example.test" in http_mount.files["config.toml"]
    assert http_mount.mounted_names == {"search": "search"}
    # 旧 SSE 不再被当作普通 URL 下发；跳过并给出说明。
    assert "tools.example.test" not in sse_mount.files["config.toml"]
    assert sse_mount.mounted_names == {}
    assert any("旧 SSE" in note for note in sse_mount.notes)
    assert definition.mcp_compatibility("http", "shared").status == "supported"
    assert definition.mcp_compatibility("sse", "shared").status == "unsupported"


@pytest.mark.parametrize("type_id", ["deepseek-harness", "pi"])
def test_dsh_and_pi_query_sse_unsupported_and_mount_still_skips_with_note(
    type_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("HOME", str(tmp_path / "host-home"))
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh-host"))
    definition = get_agent(type_id)
    assert definition.mcp_compatibility("sse", "shared").status == "unsupported"
    assert definition.mcp_compatibility("sse", "none").status == "unsupported"
    assert definition.mcp_compatibility("stdio", "shared").status == "supported"
    assert definition.mcp_compatibility("http", "shared").status == "supported"
    assert definition.mcp_compatibility("sse", "identity").status == "unknown"
    spec = McpServerSpec(
        name="旧式检索",
        slug="old-search",
        transport="sse",
        url="https://sse.example.test/mcp",
    )
    ctx = AgentContext(
        agent_id="a", agent_name="a", workspace_dir=str(tmp_path),
        home_dir=str(tmp_path / "home"), mcp_servers=[spec],
    )
    mount = definition.mcp_mount(ctx)
    assert mount is not None
    assert mount.mounted_names == {}
    assert any("SSE" in note or "旧 SSE" in note for note in mount.notes)
    rendered = "\n".join([*mount.files.values(), *mount.workspace_files.values()])
    assert "sse.example.test" not in rendered


def _sample_specs() -> list[McpServerSpec]:
    return [
        McpServerSpec(
            name="本地", slug="local", transport="stdio", command="npx", args=["-y", "srv"]
        ),
        McpServerSpec(
            name="远程",
            slug="remote",
            transport="http",
            url="https://tools.example.test/mcp",
        ),
        McpServerSpec(
            name="旧式",
            slug="legacy",
            transport="sse",
            url="https://sse.example.test/mcp",
        ),
    ]


def test_all_builtin_mcp_adapters_report_mount_mapping_and_match_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """动态枚举注册表：能力声明、计划与真实挂载映射必须一致。"""
    monkeypatch.setenv("HOME", str(tmp_path / "host-home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-host"))
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh-host"))
    mcp_adapters = [item for item in all_agents() if item.capabilities.mcp]
    assert mcp_adapters, "注册表里至少应有一个声明 MCP 的适配器"
    for definition in mcp_adapters:
        workspace = tmp_path / f"ws-{definition.id}"
        workspace.mkdir(parents=True, exist_ok=True)
        home = tmp_path / f"home-{definition.id}"
        specs = _sample_specs()
        ctx = AgentContext(
            agent_id="a",
            agent_name="契约",
            workspace_dir=str(workspace),
            home_dir=str(home),
            mcp_servers=specs,
        )
        mount = definition.mcp_mount(ctx)
        assert mount is not None, definition.id
        assert mount.mounted_names is not None, f"{definition.id} 必须上报 mounted_names"
        # 上报的每个原始 slug 都必须确实来自本轮输入；且只包含能力声明允许的组合。
        for spec in specs:
            decision = mcp_routing.plan_connections(
                definition,
                [
                    mcp_routing.RouteRequest(
                        ref=spec.slug,
                        slug=spec.slug,
                        source_kind="manual",
                        transport=spec.transport,
                        auth_mode="shared",
                    )
                ],
            )[0]
            mounted = spec.slug in mount.mounted_names
            if decision.route == mcp_routing.ROUTE_DIRECT:
                assert mounted, f"{definition.id} 声明可用但未挂载 {spec.slug}"
            else:
                assert not mounted, f"{definition.id} 声明不可用却仍挂载 {spec.slug}"
        # 映射的实际键不得互相覆盖。
        keys = list(mount.mounted_names.values())
        assert len(keys) == len(set(keys)), definition.id


def test_audit_mount_rejects_required_missing_extra_and_duplicate_key():
    optional = McpServerSpec(name="可选", slug="opt", transport="http", url="https://x.test")
    required = McpServerSpec(
        name="必需", slug="req", transport="http", url="https://x.test", required=True
    )
    with pytest.raises(McpError):
        mcp_service._audit_mount(
            [required],
            McpMount(home_name="h", mounted_names={}),
            label="测试配置",
        )
    warnings, missing = mcp_service._audit_mount(
        [optional],
        McpMount(home_name="h", mounted_names={}),
        label="测试配置",
    )
    assert warnings and [item.slug for item in missing] == ["opt"]
    with pytest.raises(McpError):
        mcp_service._audit_mount(
            [optional],
            McpMount(home_name="h", mounted_names={"opt": "opt", "extra": "extra"}),
            label="测试配置",
        )
    with pytest.raises(McpError):
        mcp_service._audit_mount(
            [
                optional,
                McpServerSpec(
                    name="另一个", slug="other", transport="http", url="https://x.test"
                ),
            ],
            McpMount(home_name="h", mounted_names={"opt": "same", "other": "same"}),
            label="测试配置",
        )


def test_audit_rerenders_once_and_stops_on_second_mismatch():
    optional = McpServerSpec(name="可选", slug="opt", transport="http", url="https://x.test")
    other = McpServerSpec(name="另一个", slug="other", transport="http", url="https://x.test")
    renders = 0

    def render_once(specs=None):
        nonlocal renders
        renders += 1
        return McpMount(home_name="h", mounted_names={})

    # 只剩可选项时：剔除后重渲染，剩余计划为空且配置为空 → 告警通过。
    mount, expected, warnings = mcp_service._audit_mount_and_rerender(
        [optional],
        render_once(),
        label="测试配置",
        render_mount=render_once,
    )
    assert renders == 2
    assert mount is not None and expected == []
    assert warnings and "opt" in warnings[0]

    # 第二次仍漏掉另一个可选项 → 与剩余计划不一致，停止。
    renders = 0

    def render_drop_after_rerender(specs=None):
        nonlocal renders
        renders += 1
        if renders == 1:
            return McpMount(home_name="h", mounted_names={"other": "other"})
        return McpMount(home_name="h", mounted_names={})

    with pytest.raises(McpError):
        mcp_service._audit_mount_and_rerender(
            [optional, other],
            render_drop_after_rerender(),
            label="测试配置",
            render_mount=render_drop_after_rerender,
        )
    assert renders == 2
