#!/usr/bin/env python3
"""把生图产物整理成角色三件套（原图保留背景，另出一张透明版给空会话中央用）。

用法：
    python3 scripts/gen_character_assets.py <九宫图> <高清单图> <输出目录>

产出：
    full-9grid.webp   完整全身九宫图（原尺寸，q92，RGB）
    hd.webp           高清照（原尺寸，q95，RGB）
    thumb.webp        压缩版（384px，q85，RGB）
    hd-alpha.webp     高清照透明版（由 gen_character_cutouts.py 抠底，RGBA）

前三张保留摄影棚背景 —— 生图人物的边缘常有半透明高光，强行抠图会留下割裂感；
空会话中央那一张例外：它直接摆在页面背景上，必须透明，所以单独出一版。
"""
from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image

from gen_character_cutouts import build_cutout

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

    cutout, reason = build_cutout(out)
    if cutout is not None:
        print(f"  {cutout.name}: {cutout.stat().st_size} B")
    else:
        print(f"  跳过透明版：{reason}")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    process(sys.argv[1], sys.argv[2], sys.argv[3])
