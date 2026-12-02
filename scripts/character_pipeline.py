#!/usr/bin/env python3
"""角色三件套批量管线的小工具（原图保留背景，另出空会话用的透明版）。

子命令：

    ref      <头像webp> <输出.b64> [边长=128]
        把头像缩成小图并写成 data URL（喂给生图服务当参考图）。
    cellref  <九宫图png> <输出.b64> [边长=256]
        从 3x3 九宫图裁出正视图（左上格），缩成小图并写成 data URL，
        作为「高清照」的参考 —— 保证高清照与九宫图同一套设计。
    fetch    <url> <输出路径>
        下载生图服务返回的临时图片。
    build    <九宫图> <高清单图> <输出目录>
        产出 full-9grid.webp / hd.webp / thumb.webp（RGB，保留背景），
        以及空会话中央用的透明版 hd-alpha.webp（RGBA）。
    build-alpha <九宫图> <透明高清照> <输出目录>
        与 build 同样产出四件套，但透明版来自生图结果而不是抠图 —— 白大褂等
        浅色职业装与浅灰背景太接近，掺 flood-fill 会把衣服吃掉。

用法示例：
    python3 scripts/character_pipeline.py ref frontend/public/avatars/pack-002.webp /tmp/w/ref.b64
    python3 scripts/character_pipeline.py cellref /tmp/w/grid.png /tmp/w/cell.b64
    python3 scripts/character_pipeline.py fetch "<url>" /tmp/w/hd.png
    python3 scripts/character_pipeline.py build /tmp/w/grid.png /tmp/w/hd.png frontend/public/characters/pack-002
"""
from __future__ import annotations

import base64
import io
import statistics
import sys
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from gen_character_cutouts import build_cutout

THUMB_SIZE = 384
GRID_COLS = GRID_ROWS = 3
CELL_INSET = 4
#: 透明版高清照直接合成摄影棚背景时，背景上下两端的明暗偏移（围绕九宫格底色）。
STUDIO_LIGHT_OFFSET = 9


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

    cutout, reason = build_cutout(out)
    if cutout is not None:
        print(f"  {cutout.name}: {cutout.stat().st_size} B")
    else:
        print(f"  跳过透明版：{reason}")


def _border_color(image: Image.Image) -> tuple[int, int, int]:
    """取九宫格四条边上的中位色：生图背景的基色，合成高清背景时跟它对齐。"""
    width, height = image.size
    step = max(1, min(width, height) // 64)
    samples: list[tuple[int, int, int]] = []
    for x in range(0, width, step):
        samples.append(image.getpixel((x, 0)))
        samples.append(image.getpixel((x, height - 1)))
    for y in range(0, height, step):
        samples.append(image.getpixel((0, y)))
        samples.append(image.getpixel((width - 1, y)))
    return tuple(round(statistics.median(c[i] for c in samples)) for i in range(3))


def _studio_background(size: tuple[int, int], grid: Image.Image) -> Image.Image:
    """按九宫格底色生成一张轻微竖向渐变的摄影棚背景（与既有 hd.webp 观感一致）。"""
    width, height = size
    base = _border_color(grid)
    top = tuple(min(255, c + STUDIO_LIGHT_OFFSET) for c in base)
    bottom = tuple(max(0, c - STUDIO_LIGHT_OFFSET) for c in base)
    column = Image.new("RGB", (1, height))
    for y in range(height):
        t = y / max(1, height - 1)
        column.putpixel(
            (0, y),
            tuple(round(top[i] * (1 - t) + bottom[i] * t) for i in range(3)),
        )
    return column.resize((width, height), Image.BILINEAR)


def _add_ground_shadow(background: Image.Image, character: Image.Image) -> None:
    """在角色脚下补一团柔和投影，让透明形象「站」在背景上而不是贴上去。"""
    bbox = character.getchannel("A").getbbox()
    if bbox is None:
        return
    left, top, right, bottom = bbox
    body_width = right - left
    body_height = bottom - top
    cx = (left + right) // 2
    half_w = max(12, int(body_width * 0.31))
    half_h = max(5, int(body_height * 0.028))
    cy = bottom - max(2, int(body_height * 0.012))

    mask = Image.new("L", background.size, 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((cx - half_w, cy - half_h, cx + half_w, cy + half_h), fill=64)
    mask = mask.filter(ImageFilter.GaussianBlur(max(4, int(body_height * 0.018))))
    background.paste((116, 114, 118), (0, 0), mask)


def cmd_build_alpha(grid_src: str, hd_alpha_src: str, out_dir: str) -> None:
    """用「带背景九宫格 + 透明高清照」整理三件套。

    职业角色是让生图模型直接出**透明背景**的高清照（白大褂/白护士服与浅灰摄影棚
    背景太接近，flood-fill 会顺着软边把衣服吃掉）。因此这里不走 ``build_cutout``：
    透明版直接用生图结果，带背景的 ``hd.webp`` 由透明版合成到摄影棚渐变底上。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    grid = Image.open(grid_src).convert("RGB")
    grid.save(out / "full-9grid.webp", "WEBP", quality=92, method=6)

    character = Image.open(hd_alpha_src).convert("RGBA")
    character.save(out / "hd-alpha.webp", "WEBP", quality=82, method=6)

    background = _studio_background(character.size, grid)
    _add_ground_shadow(background, character)
    composed = background.convert("RGBA")
    composed.alpha_composite(character)
    hd = composed.convert("RGB")
    hd.save(out / "hd.webp", "WEBP", quality=95, method=6)

    thumb = hd.copy()
    thumb.thumbnail((THUMB_SIZE, THUMB_SIZE), Image.LANCZOS)
    thumb.save(out / "thumb.webp", "WEBP", quality=85, method=6)

    for name, mode in (
        ("full-9grid.webp", "RGB"),
        ("hd.webp", "RGB"),
        ("thumb.webp", "RGB"),
        ("hd-alpha.webp", "RGBA"),
    ):
        path = out / name
        opened = Image.open(path)
        assert opened.mode == mode, f"{name} 应为 {mode}，实际 {opened.mode}"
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
    elif cmd == "build-alpha":
        cmd_build_alpha(*args)
    else:
        raise SystemExit(f"未知子命令：{cmd}\n{__doc__}")


if __name__ == "__main__":
    main(sys.argv)
