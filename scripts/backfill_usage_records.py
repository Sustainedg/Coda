#!/usr/bin/env python3
"""把历史消息里的 ``usage`` 回填进 ``usage_records``（默认 **dry-run**）。

背景见 ``docs/功能文档/usage-gateway.md`` 的「审计与回填」章节。

账本是新的权威源，但升级前的历史用量只存在于 ``messages.usage``。这个脚本与**启动期
自动回填**共用同一份实现（``app.runtime.usage_ledger.backfill_legacy_messages``），
把历史助手消息补成 ``source=legacy`` 的账本行。回填之后，用量页只读账本即可覆盖全历史，
数字不再依赖消息表，删对话也不会丢历史用量。

安全约定：

* **默认 dry-run**，只统计不写库；确认后加 ``--apply``；
* **无视完成标记**：启动回填写过 ``usage_ledger_legacy_backfilled`` 后，脚本仍以
  ``force=True`` 重新扫描，因此预览与 ``--apply`` 看到的是同一批消息（判重靠账本唯一键）；
* **幂等**：``run_id = message.run_id or legacy:<message.id>``、``request_id = message.id``，
  靠账本唯一键去重，重复执行不会多记；
* **防双记**：已被 gateway / native / harness 正常入账的 run 跳过；账本启用后没有 ``run_id``
  的老消息也跳过（它们已由账本段记账）；
* 回填行的时间用**消息创建时刻**，不是脚本运行时刻，保证按天统计正确。

用法（数据库由 ``CODA_DATA_DIR`` / ``CODA_DATABASE_URL`` 指向真实库）：

```bash
CODA_DATA_DIR=/app/data python scripts/backfill_usage_records.py          # 预览
CODA_DATA_DIR=/app/data python scripts/backfill_usage_records.py --apply  # 写入
```
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.db import SessionLocal  # noqa: E402
from app.runtime import usage_ledger  # noqa: E402


async def _run(*, apply: bool, verbose: bool) -> int:
    async with SessionLocal() as session:
        # 与启动期自动回填 100% 同逻辑；``force=True`` 让人工脚本无视完成标记重新扫描，
        # 保证预览（dry-run）与 --apply 行为一致（判重靠账本唯一键，重复执行不会多记）。
        stats = await usage_ledger.backfill_legacy_messages(
            session, dry_run=not apply, force=True
        )
        if apply:
            await session.commit()

        scanned = stats["scanned"]
        written = stats["written"]
        skipped = stats["skipped"]
        if scanned == 0:
            print("没有历史助手消息可回填（库为空或已全部覆盖）。")
            return 0
        if not apply:
            print(
                f"扫描历史助手消息：{scanned} 条；"
                f"将会写入 {written} 条，跳过 {skipped} 条（已入账 / 无数值）。"
            )
            print("dry-run：未写入。确认无误后加 --apply。")
            return 0

        print(f"回填完成：扫描 {scanned} 条，写入 {written} 条，跳过 {skipped} 条。")
        if verbose:
            print("逐条明细可在「用量 → 账本明细」或启动日志中查看。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="把历史 messages.usage 回填进 usage_records（默认 dry-run）"
    )
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只预览）")
    parser.add_argument("--verbose", action="store_true", help="打印更多说明")
    args = parser.parse_args()
    return asyncio.run(_run(apply=args.apply, verbose=args.verbose))


if __name__ == "__main__":
    raise SystemExit(main())
