#!/usr/bin/env python3
"""角色三件套批量管线的小工具（不抠图，保留原背景）。

子命令：

    ref      <头像webp> <输出.b64> [边长=128]
        把头像缩成小图并写成 data URL（喂给生图服务当参考图）。
    cellref  <九宫图png> <输出.b64> [边长=256]
        从 3x3 九宫图裁出正视图（左上格），缩成小图并写成 data URL，
        作为「高清照」的参考 —— 保证高清照与九宫图同一套设计。
    fetch    <url> <输出路径>
        下载生图服务返回的临时图片。
    build    <九宫图> <高清单图> <输出目录>
        产出 full-9grid.webp / hd.webp / thumb.webp（全部 RGB，无 alpha）。

用法示例：
    python3 scripts/character_pipeline.py ref frontend/public/avatars/pack-002.webp /tmp/w/ref.b64
    python3 scripts/character_pipeline.py cellref /tmp/w/grid.png /tmp/w/cell.b64
    python3 scripts/character_pipeline.py fetch "<url>" /tmp/w/hd.png
    python3 scripts/character_pipeline.py build /tmp/w/grid.png /tmp/w/hd.png frontend/public/characters/pack-002
"""
from __future__ import annotations

import base64
import io
import sys
import urllib.request
from pathlib import Path

from PIL import Image

THUMB_SIZE = 384
GRID_COLS = GRID_ROWS = 3
CELL_INSET = 4


def _write_data_url(image: Image.Image, out: Path, fmt: str, quality: int) -> None:
    buf = io.BytesIO()
    image.save(buf, fmt, quality=quality, method=6)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("data:image/%s;base64,%s" % (fmt, base64.b64encode(buf.getvalue()).decode()))


def cmd_ref(avatar: str, out: str, size: int | str = 128) -> None:
    # 命令行传进来的是字符串；不转 int 会在 thumbnail 里炸掉。
    size = int(size)
    im = Image.open(avatar).convert("RGBA")
    im.thumbnail((size, size), Image.LANCZOS)
    _write_data_url(im, Path(out), "webp", 80)
    print(f"ref -> {out} ({Path(out).stat().st_size} chars)")


def cmd_cellref(grid: str, out: str, size: int | str = 256) -> None:
    size = int(size)
    im = Image.open(grid).convert("RGB")
    w, h = im.size
    cw, ch = w // GRID_COLS, h // GRID_ROWS
    cell = im.crop((CELL_INSET, CELL_INSET, cw - CELL_INSET, ch - CELL_INSET))
    cell.thumbnail((size, size), Image.LANCZOS)
    _write_data_url(cell, Path(out), "webp", 82)
    print(f"cellref -> {out} ({Path(out).stat().st_size} chars)")


def cmd_fetch(url: str, out: str) -> None:
    target = Path(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"Accept": "image/*"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = resp.read()
    target.write_bytes(data)
    im = Image.open(target)
    print(f"fetch -> {out} ({len(data)} B, {im.size[0]}x{im.size[1]})")


def cmd_build(grid_src: str, hd_src: str, out_dir: str) -> None:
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
        opened = Image.open(path)
        assert opened.mode == "RGB", f"{name} 不应带透明通道"
        print(f"  {name}: {opened.size} {path.stat().st_size} B")


def main(argv: list[str]) -> None:
    if len(argv) < 2:
        raise SystemExit(__doc__)
    cmd, args = argv[1], argv[2:]
    if cmd == "ref":
        cmd_ref(*args)
    elif cmd == "cellref":
        cmd_cellref(*args)
    elif cmd == "fetch":
        cmd_fetch(*args)
    elif cmd == "build":
        cmd_build(*args)
    else:
        raise SystemExit(f"未知子命令：{cmd}\n{__doc__}")


if __name__ == "__main__":
    main(sys.argv)
