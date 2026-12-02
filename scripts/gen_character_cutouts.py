#!/usr/bin/env python3
"""给角色高清照生成透明版（空会话中央的「形象」专用）。

`characters/<编号>/hd.webp` 是带浅灰摄影棚背景的原图 —— 生成管线刻意不抠图，
避免人物边缘被抠出割裂感。但空会话中央要把这张图**直接摆在页面上**，浅灰方片
在深色主题下就是一块补丁（和当年头像包白底的问题一样），所以这里复用
`make_avatars_transparent.py` 的 flood-fill，从四边只清「与画布边缘连通」的灰底，
产出透明版 `hd-alpha.webp`；原图 `hd.webp` 保持不动，需要带背景的场合照旧可用。

有两类原图抠不出来，脚本会**主动跳过并删掉旧的透明版**，让前端回退到头像包小图：

* 九宫格原图（`pack-015` 的 hd.webp 其实是 3×3 姿势图）—— 按 3×3 每格是否都有内容判断；
* 白底白身角色（`pack-076` / `078` / `080` 的白团子、白毛怪、白幽灵）——
  身体和浅灰背景只差十几级亮度，flood-fill 会顺着软边灌进身体，
  抠完只剩眼睛和深色配件。
  用「不透明像素占比 < 10%」识别这类失败。

用法：
    python3 scripts/gen_character_cutouts.py            # 全部角色（已有透明版也重做）
    python3 scripts/gen_character_cutouts.py pack-001   # 只处理指定编号

只依赖 Pillow。本脚本可由 `gen_character_assets.py` / `character_pipeline.py build`
在生成原图后顺带调用，保证以后追加角色时不会漏掉透明版。
"""
from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image

from make_avatars_transparent import flood_transparent

REPO_ROOT = Path(__file__).resolve().parent.parent
CHARACTER_DIR = REPO_ROOT / "frontend" / "public" / "characters"
#: 前端清单：哪些编号真的有一张可用的透明版（避免对不存在的文件发 404）。
MANIFEST = REPO_ROOT / "frontend" / "src" / "lib" / "characterPortraits.ts"

#: 透明版文件名。前端 `lib/characterPack.ts` 里写死了这个约定，改名要同步。
CUTOUT_NAME = "hd-alpha.webp"
#: WebP 质量：透明版比原图小得多（1254px 约 30~70 KB），不必为体积再压。
QUALITY = 82
#: 不透明像素占比低于它就判定「白底白身抠失败」。正常角色 20%~38%；白团子只剩 2%~8%。
MIN_OPAQUE_RATIO = 0.10
#: 九宫格判据：把图切成 3×3，每格不透明像素都超过 10% 就不是单张角色照。
GRID_CELL_MIN = 0.10
GRID_CELLS = 8


def _opaque_ratio(image: Image.Image) -> float:
    """alpha ≥ 10 的像素占比（近似「角色还剩下多少」）。"""
    alpha = image.getchannel("A")
    return sum(alpha.histogram()[10:]) / (image.width * image.height)


def _grid_like(image: Image.Image) -> bool:
    """3×3 每一格都有明显内容 = 原图是九宫格，不是单个角色。"""
    hits = 0
    for row in range(3):
        for col in range(3):
            box = (
                col * image.width // 3,
                row * image.height // 3,
                (col + 1) * image.width // 3,
                (row + 1) * image.height // 3,
            )
            cell = image.crop(box).getchannel("A")
            ratio = sum(cell.histogram()[10:]) / (cell.width * cell.height)
            if ratio > GRID_CELL_MIN:
                hits += 1
    return hits >= GRID_CELLS


def build_cutout(preset_dir: Path) -> tuple[Path | None, str]:
    """把单个角色目录里的 hd.webp 抠成 hd-alpha.webp。

    返回 ``(产物路径, 跳过原因)``；跳过时会把旧的透明版删掉，免得留下坏图。
    """
    source = preset_dir / "hd.webp"
    target = preset_dir / CUTOUT_NAME
    if not source.exists():
        target.unlink(missing_ok=True)
        return None, "没有 hd.webp"

    with Image.open(source) as opened:
        image = flood_transparent(opened.convert("RGBA"))
    ratio = _opaque_ratio(image)
    if ratio < MIN_OPAQUE_RATIO:
        target.unlink(missing_ok=True)
        return None, f"白底白身，抠图不可靠（不透明仅 {ratio:.1%}）"
    if _grid_like(image):
        target.unlink(missing_ok=True)
        return None, "原图是九宫格，不是单张角色照"

    image.save(target, "WEBP", quality=QUALITY, method=6)
    return target, ""


def render_manifest(presets: list[str]) -> str:
    lines = [
        "/**",
        " * 角色全身照（透明版）清单（**由 `scripts/gen_character_cutouts.py` /",
        " * `scripts/gen_profession_characters.py` 生成，别手改**）。",
        " *",
        " * 只有这里列出的编号才有 `public/characters/<编号>/hd-alpha.webp`。",
        " * 九宫格原图与白底白身角色抠图不可靠，生成脚本会跳过；空会话中央据此",
        " * 回退到头像包小图（见 `lib/characterPack.ts`）。",
        " */",
        "export const CHARACTER_PORTRAITS = [",
    ]
    lines.extend(f"  '{name}'," for name in presets)
    lines.append("] as const")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> None:
    wanted = set(argv[1:])
    dirs = sorted(p for p in CHARACTER_DIR.iterdir() if p.is_dir())
    if wanted:
        unknown = wanted - {preset_dir.name for preset_dir in dirs}
        if unknown:
            raise SystemExit(f"未知角色编号：{', '.join(sorted(unknown))}")
        dirs = [p for p in dirs if p.name in wanted]
    built = 0
    for preset_dir in dirs:
        target, reason = build_cutout(preset_dir)
        if target is None:
            print(f"  跳过 {preset_dir.name}：{reason}")
            continue
        with Image.open(target) as opened:
            assert opened.mode == "RGBA", f"{target} 应该带透明通道"
            print(f"  {preset_dir.name}: {opened.size} {target.stat().st_size} B")
        built += 1

    # 清单按「磁盘上真实存在的透明版」重建，部分重跑（指定编号）也不会漏掉已有的。
    presets = [
        preset_dir.name
        for preset_dir in sorted(CHARACTER_DIR.iterdir())
        if (preset_dir / CUTOUT_NAME).exists()
    ]
    MANIFEST.write_text(render_manifest(presets), encoding="utf-8")
    print(f"完成：本次生成 {built} 张，清单共 {len(presets)} 个")


if __name__ == "__main__":
    main(sys.argv)
