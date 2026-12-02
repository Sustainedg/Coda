#!/usr/bin/env python3
"""把 4×4 职业角色拼图切成单人头像（与 pack-001~080 同一规格）。

用法：
    python3 scripts/gen_profession_pack.py <拼图.png> <分类标签> <起始编号> [--dry-run]

产出：
    frontend/public/avatars/pack-NNN.webp   192×192 透明 WebP（q88）

与 ``gen_avatar_pack.py`` 的差别：那边从**多宫格拼图**用连通域找角色；这边拼图是
严格 4×4 等分（每格一个半身像，格间只有一条细白线），等分裁切即可，不必跑连通域。
裁完按 alpha 包围盒收紧、居中裁方、留 12% 呼吸边 —— 与既有头像的构图一致。

透明化直接复用 ``make_avatars_transparent.flood_transparent``（同一套判据），
保证新旧头像在圆框里观感一致。
"""
from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = REPO_ROOT / "frontend" / "public" / "avatars"

#: 拼图网格
COLS = ROWS = 4
#: 裁切时向内躲开的像素（躲开格间白线）
INSET = 6
#: 输出边长（与既有头像一致）
TILE_SIZE = 192
#: WebP 质量（与既有头像一致）
WEBP_QUALITY = 88
#: 包围盒外扩比例（与既有头像一致）
PADDING = 1.12


def _flood_transparent_tuned(image: Image.Image, tolerance: int) -> Image.Image:
    """按「全局背景色」灌水抠图（比相邻像素比对更适合带纹理的纸底）。

    原实现用**相邻像素**做参考色，好处是抗渐变，坏处是会沿着深色衣服一路
    蔓延：职业拼图里深灰西装与浅灰纸纹只差十几级，局部比对判不出边界，
    西装下摆会被吃掉。而白色衬衫又与背景色差足够大，旧实现的色度限制
    反而会把带色偏的纸纹留下（预览里的一圈灰雾）。

    这里改成：先用四角采样估出整格背景中位色，灌水时只跟**这个固定色**比距离，
    不再看色度。衣服比背景深/更饱和 → 距离够大 → 不会被删；
    纸纹色偏 11 级 → 距离仍在容差内 → 被清掉。

    ``tolerance`` 默认 14；纸纹更脏时可调到 22~30（颗粒 ±15，再加安全余量）。
    """
    from collections import deque

    rgba = image.convert("RGB")
    width, height = rgba.size
    # 四角 8×8 采样，取中位数当背景色（避开个别脏点）
    probe = 8
    samples: list[tuple[int, int, int]] = []
    raw = rgba.load()
    for ox in range(probe):
        for oy in range(probe):
            samples.append(raw[ox, oy])
            samples.append(raw[width - 1 - ox, oy])
            samples.append(raw[ox, height - 1 - oy])
            samples.append(raw[width - 1 - ox, height - 1 - oy])
    bg = tuple(sorted(s[i] for s in samples)[len(samples) // 2] for i in range(3))

    rgba = rgba.convert("RGBA")
    px = rgba.load()
    seen = [[False] * width for _ in range(height)]
    queue: deque[tuple[int, int]] = deque()
    for x in range(width):
        for y in (0, height - 1):
            if not seen[y][x]:
                seen[y][x] = True
                queue.append((x, y))
    for y in range(height):
        for x in (0, width - 1):
            if not seen[y][x]:
                seen[y][x] = True
                queue.append((x, y))
    while queue:
        x, y = queue.popleft()
        r, g, b = px[x, y][:3]
        distance = ((r - bg[0]) ** 2 + (g - bg[1]) ** 2 + (b - bg[2]) ** 2) ** 0.5
        if distance > tolerance:
            continue
        px[x, y] = (r, g, b, 0)
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = x + dx, y + dy
            if 0 <= nx < width and 0 <= ny < height and not seen[ny][nx]:
                seen[ny][nx] = True
                queue.append((nx, ny))
    return rgba


def _alpha_bbox(image: Image.Image) -> tuple[int, int, int, int] | None:
    """透明化之后，用 alpha 通道求角色真实包围盒。"""
    alpha = image.getchannel("A")
    bbox = alpha.getbbox()
    return bbox


def _drop_small_blobs(rgba: Image.Image, min_ratio: float = 0.003) -> Image.Image:
    """丢掉 alpha 里的小连通域（纸纹噪点），但保留角色身上的道具。

    ``flood_transparent`` 只能清掉与画布边缘连通的背景；拼图的纸纹有颗粒，
    人物轮廓附近会漏下一些孤立的小块（白底预览里就是淡淡的灰斑，深色主题下更显眼）。

    **不能只留最大连通域** —— 职业角色常带道具（眼视图表、试管、听诊器），
    它们是独立的小连通域，一并删掉会把道具切没。所以按面积阈值过滤：
    小于格子面积 ``min_ratio`` 的才算噪点。
    """
    from collections import deque

    width, height = rgba.size
    px = rgba.load()
    seen = [[False] * width for _ in range(height)]
    keep: set[tuple[int, int]] = set()
    min_area = max(1, round(width * height * min_ratio))

    for y in range(height):
        for x in range(width):
            if seen[y][x] or px[x, y][3] == 0:
                continue
            queue = deque([(x, y)])
            seen[y][x] = True
            points: list[tuple[int, int]] = []
            while queue:
                cx, cy = queue.popleft()
                points.append((cx, cy))
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, ny = cx + dx, cy + dy
                    if 0 <= nx < width and 0 <= ny < height and not seen[ny][nx] and px[nx, ny][3] > 0:
                        seen[ny][nx] = True
                        queue.append((nx, ny))
            if len(points) >= min_area:
                keep.update(points)

    for y in range(height):
        for x in range(width):
            if px[x, y][3] > 0 and (x, y) not in keep:
                px[x, y] = (px[x, y][0], px[x, y][1], px[x, y][2], 0)
    return rgba


def _cell_to_avatar(
    cell: Image.Image, transparent: Callable[[Image.Image], Image.Image]
) -> Image.Image:
    rgba = transparent(cell.convert("RGB"))
    rgba = _drop_small_blobs(rgba)
    box = _alpha_bbox(rgba)
    if box is None:
        raise RuntimeError("格子里找不到角色")
    x0, y0, x1, y1 = box
    # 把包围盒外的残留（邻格衣角 / 噪点）清干净
    px = rgba.load()
    for y in range(rgba.height):
        for x in range(rgba.width):
            if not (x0 <= x < x1 and y0 <= y < y1) and px[x, y][3] > 0:
                px[x, y] = (px[x, y][0], px[x, y][1], px[x, y][2], 0)

    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    half = max(x1 - x0, y1 - y0) * PADDING / 2
    size = round(half * 2)
    left, top = round(cx - half), round(cy - half)

    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    crop = rgba.crop((max(0, left), max(0, top), max(0, left) + size, max(0, top) + size))
    canvas.paste(crop, (0, 0))
    return canvas.resize((TILE_SIZE, TILE_SIZE), Image.LANCZOS)


def main(argv: list[str]) -> None:
    if len(argv) < 4:
        raise SystemExit(__doc__)
    source = Path(argv[1])
    category = argv[2]
    start = int(argv[3])
    dry_run = "--dry-run" in argv
    tolerance = 14
    for arg in argv:
        if arg.startswith("--tolerance="):
            tolerance = int(arg.split("=", 1)[1])

    def transparent(img: Image.Image) -> Image.Image:
        return _flood_transparent_tuned(img, tolerance)

    grid = Image.open(source).convert("RGB")
    width, height = grid.size
    cell_w, cell_h = width // COLS, height // ROWS

    written: list[tuple[int, str]] = []
    index = start
    for row in range(ROWS):
        for col in range(COLS):
            box = (
                col * cell_w + INSET,
                row * cell_h + INSET,
                (col + 1) * cell_w - INSET,
                (row + 1) * cell_h - INSET,
            )
            avatar = _cell_to_avatar(grid.crop(box), transparent)
            target = OUT_DIR / f"pack-{index:03d}.webp"
            if not dry_run:
                OUT_DIR.mkdir(parents=True, exist_ok=True)
                avatar.save(target, "WEBP", quality=WEBP_QUALITY, method=6)
            written.append((index, category))
            print(f"  pack-{index:03d}.webp  {avatar.size}  {category}")
            index += 1

    print(f"共 {len(written)} 张，编号 {start}~{index - 1}")


if __name__ == "__main__":
    main(sys.argv)
