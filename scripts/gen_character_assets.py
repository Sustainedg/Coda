#!/usr/bin/env python3
"""把生图产物整理成角色三件套（不抠图，保留原背景）。

用法：
    python3 scripts/gen_character_assets.py <九宫图> <高清单图> <输出目录>

产出（全部 RGB，无 alpha —— 抠图会在人物边缘留下割裂感，这里明确不做）：
    full-9grid.webp   完整全身九宫图（原尺寸，q92）
    hd.webp           高清照（原尺寸，q95）
    thumb.webp        压缩版（384px，q85）
"""
from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image

THUMB_SIZE = 384


def process(grid_src: str, hd_src: str, out_dir: str) -> None:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    grid = Image.open(grid_src).convert("RGB")
    grid.save(out / "full-9grid.webp", "WEBP", quality=92, method=6)

    hd = Image.open(hd_src).convert("RGB")
    hd.save(out / "hd.webp", "WEBP", quality=95, method=6)

    thumb = hd.copy()
    thumb.thumbnail((THUMB_SIZE, THUMB_SIZE), Image.LANCZOS)
    thumb.save(out / "thumb.webp", "WEBP", quality=85, method=6)

    for name in ("full-9grid.webp", "hd.webp", "thumb.webp"):
        path = out / name
        im = Image.open(path)
        assert im.mode == "RGB", f"{name} 不应带透明通道"
        print(f"  {name}: {im.size} {path.stat().st_size} B")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    process(sys.argv[1], sys.argv[2], sys.argv[3])
