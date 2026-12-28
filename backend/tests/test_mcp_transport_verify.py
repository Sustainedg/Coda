"""T07 · 传输互通验证脚本的自动化回归（默认只跑本地模拟服务）。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "verify_mcp_transports.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("verify_mcp_transports", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_default_local_clients_cover_all_transports_and_decoy_is_zero():
    module = _load_script()
    report = module.run_suite(kernels=[], timeout=8.0)
    assert report["all_passed"] is True, report
    assert report["decoy_count"] == 0
    assert report["old_sse_direct_post_status"] == 405
    assert report["old_sse_direct_post_rejected"] >= 1
    checks = {item["service"]: item for item in report["checks"]}
    assert set(checks) == {"stdio", "http-json", "http-sse", "sse"}
    for item in checks.values():
        assert item["passed"] is True, item
        assert item["handshake"] is True
        assert item["tools_count"] == 1
        assert item["residual"] == 0
        assert item["config"]["ok"] is True
        assert {
            "initialize",
            "notifications/initialized",
            "tools/list",
            "tools/call",
        }.issubset(set(item["server_methods"]))
        assert str(item["call_echo"]).startswith("echo:verify-")
    # 模拟端必须真的收到工具参数回显，而不是只看客户端返回值。
    assert all("tools/call" in item["server_methods"] for item in checks.values())


def test_kernel_without_cli_is_reported_unexecuted_not_passed():
    module = _load_script()
    report = module.run_suite(kernels=["nonexistent-kernel-id"], timeout=5.0)
    assert report["all_passed"] is False
    kernel = next(item for item in report["checks"] if item.get("mode") == "kernel")
    assert kernel["passed"] is False
    assert kernel["executed"] is False
    assert "未找到" in kernel["unexecuted_reason"] or "未知内核" in kernel["unexecuted_reason"]
