#!/usr/bin/env python3
"""MCP 返工 R1–R9 复现脚本（对照《审查与返工清单》的判定场景）。

用法：
    backend/.venv/bin/python scripts/repro_mcp_rework.py

逐项运行对应的回归用例并打印 PASS/FAIL；修复前这些用例应当失败（见输出里的
「修复前缺陷」说明），修复后应当全部 PASS。脚本不写数据库以外的持久状态，
测试库由 `backend/tests/conftest.py` 的隔离夹具提供。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"

#: R 编号 → (问题定义, 复现用例列表, 修复前缺陷特征)
SCENARIOS: dict[str, tuple[str, list[str], str]] = {
    "R1": (
        "必需独立身份服务停用/不可用须在任何 reader 取密前拒绝",
        ["tests/test_mcp_rework.py::test_r1_disabled_required_identity_is_rejected_before_any_read"],
        "修复前：resolve_bindings 照常返回身份项（DID NOT RAISE），失败拖到受限读取",
    ),
    "R2": (
        "可选遗漏后必须用剔除后的剩余项重渲染",
        ["tests/test_mcp_rework.py::test_r2_optional_drop_rerenders_with_pruned_specs"],
        "修复前：第二次 render_mount() 仍收到含被剔除项的 ctx.mcp_servers（seen==[None]）",
    ),
    "R3": (
        "_write_files 的 existed 不能跨文件循环串味",
        ["tests/test_mcp_rework.py::test_r3_write_files_existing_flag_does_not_leak_between_files"],
        "修复前：第二个新文件首写失败被误判为「旧配置残留」而抛 McpError 500",
    ),
    "R4": (
        "运行路由必须按真实 available/enabled 判定，不得恒 True",
        ["tests/test_mcp_rework.py::test_r4_run_path_honors_availability_before_reader"],
        "修复前：停用可选项仍进入准备且无告警；必需项不在 reader 前中止",
    ),
    "R5": (
        "鉴权失败关闭会话不能取消当前请求自身",
        ["tests/test_mcp_rework.py::test_r5_auth_failure_does_not_cancel_its_own_request"],
        "修复前：期望 403 实际抛 asyncio.CancelledError（上游流清理被中断）",
    ),
    "R6": (
        "两跳协议版本协商与 MCP-Protocol-Version 头；请求缺 id 不得被当通知吞掉；会话数受限",
        [
            "tests/test_mcp_rework.py::test_r6_bridge_echoes_requested_protocol_version",
            "tests/test_mcp_rework.py::test_r6b_raw_http_session_sends_negotiated_protocol_header",
            "tests/test_mcp_rework.py::test_r6c_request_without_id_is_not_swallowed_as_notification",
            "tests/test_mcp_rework.py::test_r6d_sessions_per_lease_are_capped",
            "tests/test_mcp_rework.py::test_preserve_old_protocol_version_negotiation",
        ],
        "修复前：回包照搬上游版本、http 会话不写协议头；无 id 的 tools/call 返回 202 且不执行；会话数无上限",
    ),
    "R7": (
        "过期/已释放租约必须从管理表剔除并清理会话",
        [
            "tests/test_mcp_rework.py::test_r7_expired_lease_is_pruned_and_not_counted",
            "tests/test_mcp_rework.py::test_r7b_prune_expired_removes_dead_leases",
        ],
        "修复前：active_lease_count 把过期租约算成活跃（1==0 失败），条目永不回收",
    ),
    "R8": (
        "旧 SSE 帧解析抽成共享叶子并由 harness 复用（架构复用）",
        ["tests/test_mcp_rework.py::test_r8_harness_reuses_the_shared_sse_frame_parser"],
        "修复前：mcp_wire 没有 iter_sse_frames，harness 自带第二份实现（AttributeError）",
    ),
    "R9": (
        "执行环境能力判断：无证据默认保守，远程执行不得用控制端本机事实",
        [
            "tests/test_mcp_rework.py::test_r9_bridge_context_defaults_are_conservative",
            "tests/test_mcp_rework.py::test_r9_bridge_context_demotes_remote_execution",
        ],
        "修复前：McpBridgeContext 四项默认 True；_bridge_context 不接受 scope 且恒 True",
    ),
}


def run_node(node: str) -> bool:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", node],
        cwd=str(BACKEND),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr)
    return proc.returncode == 0


def main() -> int:
    failed: list[str] = []
    for key in sorted(SCENARIOS):
        title, nodes, pre_defect = SCENARIOS[key]
        ok = all(run_node(node) for node in nodes)
        print(f"[{key}] {'PASS' if ok else 'FAIL'} — {title}")
        print(f"      复现用例：{', '.join(n.split('::')[-1] for n in nodes)}")
        if not ok:
            print(f"      {pre_defect}")
            failed.append(key)
    print(f"\n汇总：{len(SCENARIOS) - len(failed)}/{len(SCENARIOS)} PASS")
    if failed:
        print("未通过：" + "、".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
