"""原生压缩配置：把平台上限 / 阈值翻译成 Claude Code 环境变量、Codex -c 与 dsh patch。"""
from __future__ import annotations

import math

import pytest
import yaml

from app.agents import AgentContext, get_agent
from app.agents.builtin import deepseek_harness as dsh
from app.agents.builtin.util import (
    claude_compaction_env,
    codex_compaction_overrides,
    compaction_percent,
)
from app.models import Conversation
from app.runtime.context import ContextSettings
from app.runtime.service import apply_context_policy


def test_compaction_percent_clamps_to_integer_percent():
    assert compaction_percent(160_000, 200_000) == 80
    assert compaction_percent(1, 200_000) == 1
    assert compaction_percent(200_000, 200_000) == 100
    assert compaction_percent(0, 0) == 80  # 无效输入给保守默认


def test_claude_env_uses_native_window_clamp():
    env = claude_compaction_env(200_000, 160_000)
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"
    assert env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] == "80"

    # 小于 100K：百分比按 100K 算（Claude 会把窗口夹到 100K）。
    small = claude_compaction_env(50_000, 40_000)
    assert small["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "50000"
    assert small["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] == "40"

    # 大于 1M：按 1M 算，百分比封顶 100。
    large = claude_compaction_env(2_000_000, 1_500_000)
    assert large["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "2000000"
    assert large["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] == "100"


def test_claude_env_empty_without_window():
    assert claude_compaction_env(None, None) == {}
    assert claude_compaction_env(0, 100) == {}


def test_codex_overrides():
    overrides = codex_compaction_overrides(200_000, 160_000)
    assert overrides == {
        "model_context_window": "200000",
        "model_auto_compact_token_limit": "160000",
    }
    assert codex_compaction_overrides(None, None) == {}


def test_claude_adapter_injects_env_unless_autocompact_is_explicit():
    ctx = AgentContext(
        agent_id="a", agent_name="n", model="sonnet", prompt="hi",
        context_limit_tokens=200_000, context_trigger_tokens=160_000,
    )
    invocation = get_agent("claude-code").build_invocation(ctx)
    assert invocation.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"
    assert invocation.env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] == "80"

    # 用户显式设了 --autocompact：不叠加环境变量，尊重显式配置。
    ctx.options["autocompact"] = 120_000
    explicit = get_agent("claude-code").build_invocation(ctx)
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in explicit.env
    assert "--autocompact" in explicit.argv


def test_codex_adapter_injects_compaction_overrides():
    ctx = AgentContext(
        agent_id="a", agent_name="n", model="gpt-5-codex",
        context_limit_tokens=200_000, context_trigger_tokens=160_000,
    )
    overrides = get_agent("codex")._config_overrides(ctx)
    assert overrides["model_context_window"] == "200000"
    assert overrides["model_auto_compact_token_limit"] == "160000"


# --- DeepSeek Harness：compaction-basic patch -------------------------------------------


def _deepseek_compaction_config(
    tmp_path,
    limit: int | None,
    trigger: int | None,
    *,
    model: str = "deepseek-flash",
    auxiliary: bool = False,
) -> dict | None:
    """跑一次 ``build_invocation``，从真实 ``coda.patch.yml`` 里取 compaction-basic 配置。"""
    definition = get_agent("deepseek-harness")
    ctx = AgentContext(
        agent_id="a",
        agent_name="n",
        model=model,
        prompt="hi",
        workspace_dir=str(tmp_path / "ws"),
        home_dir=str(tmp_path / "home"),
        context_limit_tokens=limit,
        context_trigger_tokens=trigger,
        auxiliary=auxiliary,
    )
    definition.build_invocation(ctx)
    raw = yaml.safe_load((tmp_path / "home" / "coda.patch.yml").read_text(encoding="utf-8"))
    for item in raw:
        if isinstance(item, dict) and item.get("id") == "compaction-basic":
            return item["config"]
    return None


def _assert_compaction_config_valid(config: dict, *, window: int) -> None:
    """复刻 ``dsh-compaction-basic`` 的配置约束，防止 TargetPressureConfigError。"""
    ratio = config["thresholdRatio"]
    headroom = config["headroomTokens"]
    max_tokens = config["maxTokens"]
    min_summary = config["minSummaryTokens"]
    assert 0.05 <= ratio <= 0.95
    assert all(isinstance(v, int) and v > 0 for v in (headroom, max_tokens, min_summary))
    assert min_summary <= max_tokens
    pressure_budget = window - headroom
    assert pressure_budget > 0
    threshold_tokens = math.floor(min(window * ratio, window - headroom))
    assert min(max_tokens, window - threshold_tokens) >= min_summary


@pytest.mark.parametrize(
    ("limit", "trigger", "model"),
    [
        (1_048_576, 838_860, "deepseek-flash"),
        (200_000, 160_000, "deepseek-v4-pro"),
        (32_000, 25_600, "deepseek-flash"),
    ],
)
def test_deepseek_harness_injects_compaction_patch(tmp_path, limit, trigger, model):
    config = _deepseek_compaction_config(tmp_path, limit, trigger, model=model)
    assert config is not None
    assert config["auto"] is True
    window = dsh._OFFICIAL_MODEL_WINDOWS.get(model, dsh._DEFAULT_MODEL_WINDOW)
    _assert_compaction_config_valid(config, window=window)

    # 手动上限小于内核窗口时，把触发点折算成内核窗口比例（不改 llm-deepseek.models），
    # 再夹紧到 [0.05, 0.95] 并保留 4 位小数。
    if limit < window:
        raw_ratio = min(trigger / limit, trigger / window)
    else:
        raw_ratio = trigger / limit
    expected_ratio = round(min(0.95, max(0.05, raw_ratio)), 4)
    assert config["thresholdRatio"] == expected_ratio


@pytest.mark.parametrize(
    ("limit", "trigger"),
    [
        (None, 160_000),
        (200_000, None),
        (0, 0),
        (-1, 100),
        (200_000, -10),
    ],
)
def test_deepseek_harness_skips_compaction_for_invalid_tokens(tmp_path, limit, trigger):
    assert _deepseek_compaction_config(tmp_path, limit, trigger) is None


def test_deepseek_harness_auxiliary_skips_compaction_patch(tmp_path):
    config = _deepseek_compaction_config(
        tmp_path, 200_000, 160_000, auxiliary=True
    )
    assert config is None


def test_apply_context_policy_follows_auto_window_and_manual_override():
    conversation = Conversation(id="c1", title="t")
    conversation.context_kernel_window_tokens = 200_000

    auto = ContextSettings()  # 默认 auto
    ctx = AgentContext(agent_id="a", agent_name="n")
    apply_context_policy(ctx, auto, conversation)
    assert ctx.context_limit_tokens == 200_000
    assert ctx.context_trigger_tokens == 160_000  # 200k × 80%

    manual = ContextSettings(limit_tokens=100_000, threshold_ratio=0.5, limit_mode="manual")
    ctx2 = AgentContext(agent_id="a", agent_name="n")
    apply_context_policy(ctx2, manual, conversation)
    assert ctx2.context_limit_tokens == 100_000  # 用户显式上限优先
    assert ctx2.context_trigger_tokens == 50_000