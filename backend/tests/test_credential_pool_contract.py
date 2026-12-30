"""T02：适配器叶子契约（AccountProvider / AccountMount / AccountFailure）。

覆盖《统一凭据池与轮询层实施手册》T02 的必写测试：
1. 所有内置适配器默认 ``supports_account_pool()`` 返回 ``bool`` 且不抛异常；
2. 最小实现 ``AccountProvider`` 的假 ``AgentDefinition`` 验证 ``AgentContext`` 默认值与
   ``supports_account_pool() is True``。
"""
from __future__ import annotations

from pathlib import Path

from app.agents.base import (
    AccountFailure,
    AccountMount,
    AccountProvider,
    AgentContext,
    AgentDefinition,
    RuntimeAccount,
)
from app.agents.registry import all_agents


def test_all_builtin_adapters_support_pool_query_is_safe():
    """所有内置适配器都能安全查询账号池能力（返回 bool、不抛异常）。"""
    for definition in all_agents():
        result = definition.supports_account_pool()
        assert isinstance(result, bool), definition.id
        provider = definition.account_provider()
        # 不声明账号池时是 None；声明了的应实现隔离物化契约。
        assert provider is None or hasattr(provider, "materialize"), definition.id


class _FakeProvider:
    """最小实现 AccountProvider 的假适配器（仅用于验证契约可达）。"""

    def list_accounts(self) -> list[RuntimeAccount]:
        return [RuntimeAccount(id="a1", label="账号一", active=True)]

    def materialize(
        self, account_id: str, *, run_dir: Path, home_dir: Path | None
    ) -> AccountMount:
        return AccountMount(env={"FAKE_HOME": str(run_dir)}, base_sha256="deadbeef")

    def capture(
        self,
        account_id: str,
        *,
        run_dir: Path,
        home_dir: Path | None,
        base_sha256: str | None,
    ) -> None:
        return None

    def classify_failure(
        self, text: str, *, status_code: int | None = None
    ) -> AccountFailure | None:
        if status_code == 429:
            return AccountFailure(kind="quota", reason="限流")
        return None


class _FakeAgent(AgentDefinition):
    id = "fake-pool-agent"
    name = "假池内核"

    def build_invocation(self, ctx):  # type: ignore[override]
        raise NotImplementedError

    def parse_line(self, line, run):  # type: ignore[override]
        return iter(())

    def account_provider(self) -> AccountProvider | None:
        return _FakeProvider()


def test_minimal_provider_enables_pool_and_context_defaults():
    agent = _FakeAgent()
    assert agent.supports_account_pool() is True
    assert isinstance(agent.account_provider(), _FakeProvider)

    ctx = AgentContext(agent_id="x", agent_name="x")
    assert ctx.credential_env == {}
    assert ctx.credential_member_id is None
    assert ctx.credential_slot_ref is None
    assert ctx.credential_base_sha256 is None

    run_dir = Path("/tmp/x")
    mount = agent.account_provider().materialize("a1", run_dir=run_dir, home_dir=None)
    assert mount.base_sha256 == "deadbeef"
    assert mount.env == {"FAKE_HOME": str(run_dir)}
    assert mount.notes == []
