#!/usr/bin/env python3
"""给职业头像包（pack-081 ~ pack-144）生成「九宫格 + 高清照」角色三件套。

与 ``gen_mascot_pack.py`` 的离线思路一致：**模型只在离线阶段用一次**，运行时零模型
依赖。每个职业角色分两步生图：

1. 以 ``public/avatars/pack-NNN.webp`` 为参考图，出一张 **3×3 全身九宫格**
   （正面 / 四分之三 / 侧面 / 背面 / 走路 / 招手 / 叉腰……），浅灰摄影棚底；
2. 从九宫格左上格裁出正面全身照当参考，出 **1254px 透明底高清照**
   （白大褂、护士服与浅灰底太接近，抠图会吃掉衣服，所以让模型直接出透明底）。

再用 ``character_pipeline.py build-alpha`` 整理成：

    full-9grid.webp   完整九宫格（RGB，q92）
    hd.webp           高清照：透明版合成到摄影棚渐变底（RGB，q95）
    thumb.webp        384px 压缩版（RGB，q85）
    hd-alpha.webp     透明版高清照（RGBA，q82，空会话中央直接摆）

原图与中间产物落在 ``generated-images/profession-raw/``（该目录不进仓库），
可断点续跑：已有产物的编号默认跳过，``--force`` 才重做。

用法（生图网关需支持 OpenAI 兼容的 ``/v1/images/edits``）：

    IMAGE_GEN_API_KEY=... python3 scripts/gen_profession_characters.py \
        --gateway http://localhost:3425 --model gptfree-pool/gpt-image-2

    # 先跑一个分类验证观感
    python3 scripts/gen_profession_characters.py ... --only 81-96 --jobs 2
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PIL import Image

from character_pipeline import cmd_build_alpha
from gen_character_cutouts import CHARACTER_DIR, CUTOUT_NAME, render_manifest

REPO_ROOT = Path(__file__).resolve().parent.parent
AVATAR_DIR = REPO_ROOT / "frontend" / "public" / "avatars"
RAW_DIR = REPO_ROOT / "generated-images" / "profession-raw"
MANIFEST = REPO_ROOT / "frontend" / "src" / "lib" / "characterPortraits.ts"

#: 输出边长（与既有角色高清照一致）。
IMAGE_SIZE = "1254x1254"
#: 九宫格切正视图时向内躲开的像素（躲开格间细线）。
CELL_INSET = 6
#: 单次生图超时（秒）与失败重试次数。
TIMEOUT = 600.0
RETRIES = 2
#: 重试前歇脚，避免网关限流。
RETRY_DELAY = 10.0

#: 每个职业的英文描述：服装、发型、招牌道具都写清楚，生图才能和头像对上。
PROFESSIONS: dict[int, str] = {
    81: "a friendly male physician with brown wavy hair, white lab coat over a blue shirt and blue tie, "
    "stethoscope around the neck, dark blue trousers and black shoes",
    82: "a friendly female nurse with dark brown hair in a bun, teal scrubs, a teal nurse cap with a white "
    "cross, holding a clipboard, white shoes",
    83: "a male doctor with dark brown hair, white lab coat over a blue shirt, teal surgical mask, head "
    "loupes, holding a medical magnifier, dark trousers and black shoes",
    84: "a female veterinarian with long dark brown hair, white lab coat, stethoscope, holding a small brown "
    "puppy, dark trousers and shoes",
    85: "a male doctor with dark curly hair and round glasses, white lab coat over a blue shirt and green "
    "tie, holding two medicine bottles, dark trousers and black shoes",
    86: "a female doctor with wavy brown hair and round glasses, beige blazer over a white top, holding a "
    "blue clipboard, matching trousers and shoes",
    87: "a male surgeon with dark hair, blue surgical scrubs and a blue surgical cap, arms crossed, white "
    "surgical shoes",
    88: "a female traditional Chinese medicine doctor with dark hair in a bun, beige Tang-style jacket with "
    "frog buttons, holding a bundle of green herbs, dark trousers and cloth shoes",
    89: "a male radiologist with dark hair, white lab coat over a blue shirt, head mirror, holding an X-ray "
    "film, dark trousers and black shoes",
    90: "a male paramedic with brown hair, orange high-visibility vest over a blue shirt, carrying a red "
    "first-aid kit, dark trousers and boots",
    91: "a female dietitian with shoulder-length brown hair, white lab coat over a green top, holding a red "
    "apple and a green clipboard, dark trousers and shoes",
    92: "a male firefighter-paramedic with dark hair, orange rescue uniform with reflective stripes, radio "
    "on the chest, dark trousers and black boots",
    93: "a female pediatric nurse with brown hair, pink scrub top, gently holding a swaddled baby, matching "
    "trousers and white shoes",
    94: "a male optometrist with curly dark hair and round glasses, white lab coat over a blue shirt and "
    "blue tie, holding an eye chart, dark trousers and black shoes",
    95: "a female doctor with brown hair in a bun, white lab coat over a blue top, holding a large "
    "magnifying glass, dark trousers and shoes",
    96: "a male pharmacist with curly dark hair and round glasses, white lab coat over a blue shirt and blue "
    "tie, holding a medicine box, dark trousers and black shoes",
    97: "a male IT support engineer with brown curly hair, black hoodie, blue headset, holding a laptop, "
    "dark jeans and sneakers",
    98: "a female QA security engineer with brown hair in a ponytail and glasses, white lab coat over a blue "
    "top, holding a bug-catching net, dark trousers and shoes",
    99: "a male system administrator with dark curly hair and glasses, black hoodie with a lanyard, standing "
    "beside a small server rack, dark jeans and sneakers",
    100: "a female AI data scientist with shoulder-length brown hair, beige blazer, holding a board with a "
    "neural-network diagram, matching trousers and shoes",
    101: "a female software developer with dark shoulder-length hair, pink top, holding a tablet and stylus, "
    "dark trousers and sneakers",
    102: "a male data analyst with curly brown hair and glasses, green sweater over a white shirt, holding a "
    "bar-chart board, dark trousers and shoes",
    103: "a male nanotech chemist with dark hair, black hoodie, holding a colorful molecule model, dark "
    "jeans and sneakers",
    104: "a female cybersecurity specialist with dark hair, blue security cap with a shield logo, blue "
    "uniform, holding a large shield, dark trousers and boots",
    105: "a male software architect with curly brown hair and glasses, black blazer over a blue shirt, "
    "holding a rolled blueprint, dark trousers and black shoes",
    106: "a male hardware engineer with brown hair and clear safety glasses, white lab coat over a blue "
    "shirt, holding a green circuit board, dark trousers and shoes",
    107: "a female robotics engineer with dark hair in a bun, white lab coat over a blue top, holding a "
    "small friendly robot, dark trousers and shoes",
    108: "a male database engineer with brown curly hair and glasses, blue shirt, holding a stack of "
    "database cylinders, dark trousers and shoes",
    109: "a male repair technician with brown hair, blue cap, headset, blue work shirt, tool belt with a "
    "wrench, dark trousers and work boots",
    110: "a female project manager with brown hair and glasses, green blazer, holding a clipboard with "
    "check marks, matching trousers and shoes",
    111: "a male game developer with tousled brown hair, red hoodie, holding a game controller, dark jeans "
    "and sneakers",
    112: "a female frontend developer with long dark hair and glasses, purple hoodie, holding a code "
    "screen, dark jeans and sneakers",
    113: "a male banker with dark hair, navy suit, white shirt and red tie, arms crossed, black shoes",
    114: "a male lawyer-notary with gray hair and glasses, dark suit, white shirt and red tie, holding a "
    "gold pen, black shoes",
    115: "a male accountant with brown hair and glasses, dark green suit, white shirt and green tie, "
    "holding a calculator and ledgers, black shoes",
    116: "a female shop cashier with brown hair in a bun, white blouse, blue apron, standing beside a cash "
    "register, dark trousers and shoes",
    117: "a male healthcare administrator with dark hair and glasses, gray suit, white shirt and red tie, "
    "holding a red cross symbol, black shoes",
    118: "a male senior executive with gray hair, dark navy suit, white shirt and blue tie, holding a gold "
    "pocket watch, black shoes",
    119: "a female businesswoman with shoulder-length brown hair, beige blazer, holding teal folders, "
    "matching trousers and heels",
    120: "a male office worker with dark hair, white shirt and blue lanyard, holding a pen cup, dark "
    "trousers and black shoes",
    121: "a female secretary with brown hair in a bun, pink blazer, holding a pink planner, matching "
    "trousers and heels",
    122: "a male sales manager with dark brown hair, navy suit, white shirt and blue tie, holding a growth "
    "chart, black shoes",
    123: "a female marketing manager with wavy brown hair, yellow blazer, holding a megaphone, matching "
    "trousers and heels",
    124: "a male call-center agent with dark hair, blue headset, navy suit, white shirt and blue tie, black "
    "shoes",
    125: "a male logistics manager with curly brown hair and glasses, beige shirt and blue tie, holding a "
    "clipboard beside cardboard boxes, dark trousers and shoes",
    126: "a female judge-lawyer with shoulder-length dark hair, black judicial robe with a white collar, "
    "holding a red law book with scales of justice, black shoes",
    127: "a male business consultant with brown hair, gray suit, white shirt and blue tie, holding a "
    "briefcase, black shoes",
    128: "a female receptionist with brown hair in a bun, navy uniform with a blue bow, holding a green "
    "telephone, matching skirt and heels",
    129: "a female painter with brown hair in a bun, blue overalls over a white shirt, holding a paintbrush "
    "and palette, paint-stained shoes",
    130: "a male digital artist with curly dark hair and glasses, black hoodie, holding a drawing tablet "
    "and stylus, dark jeans and sneakers",
    131: "a female illustrator with reddish-brown hair, red beret, white shirt, holding a flower drawing "
    "and a pencil, dark skirt and shoes",
    132: "a male photographer with dark curly hair, green jacket, holding a camera, dark trousers and boots",
    133: "a male film director with brown hair, headset, black hoodie, holding a clapperboard, dark jeans "
    "and sneakers",
    134: "a female film editor with dark hair in a bun and glasses, purple hoodie, holding a film strip, "
    "dark jeans and sneakers",
    135: "a male architect with brown hair, yellow hard hat, beige shirt, holding blueprints and a yellow "
    "ruler, dark trousers and work boots",
    136: "a female interior designer with wavy brown hair, beige blazer, holding a fan of color swatches, "
    "matching trousers and heels",
    137: "a female fashion designer with dark hair in a bun, black top, measuring tape around the neck, "
    "dark trousers and shoes",
    138: "a male sculptor with curly brown hair, brown apron, holding a chisel beside a small bust "
    "sculpture, dark trousers and shoes",
    139: "a male musician with dark wavy hair, blue denim shirt, holding an acoustic guitar, dark jeans and "
    "boots",
    140: "a female flamenco dancer with dark hair in a bun and a red flower, red and black flamenco dress, "
    "dancing pose, red shoes",
    141: "a female writer with wavy brown hair and glasses, green sweater, standing beside a vintage "
    "typewriter, dark skirt and shoes",
    142: "a male writer-editor with brown hair, black leather jacket, holding a notebook and pen, dark "
    "jeans and boots",
    143: "a female calligrapher with dark hair in a bun, white and blue traditional Chinese robe, holding "
    "an ink brush and inkstone, cloth shoes",
    144: "a male painter with curly brown hair and glasses, brown jacket, holding a framed landscape "
    "painting, dark trousers and shoes",
}

GRID_PROMPT = (
    "Character turnaround sheet of 9 panels arranged in a 3x3 grid. Every panel shows the SAME single "
    "character as the reference image: {desc}. 3D clay style chibi, cute big head, FULL BODY, small and "
    "centered in each panel with generous empty margin around the character, consistent character design, "
    "outfit, hairstyle and props across all panels, soft studio lighting, plain light gray background, "
    "no text, no labels, no borders between panels. Views: top-left front standing; top-center "
    "three-quarter front; top-right side profile; middle-left three-quarter side; middle-center back "
    "view; middle-right three-quarter back; bottom-left walking; bottom-center waving hello; bottom-right "
    "hands on hips."
)

HD_PROMPT = (
    "Full body front view of the SAME character as the reference image, 3D clay style chibi, cute big "
    "head, {desc}. standing straight and facing the camera, natural friendly pose, signature prop "
    "visible, soft studio lighting, no text, no labels, no background, full body from head to shoes, "
    "centered with generous margin."
)


class GatewayError(RuntimeError):
    """生图网关返回了错误或没有给出图片。"""


def _api_base(gateway: str) -> str:
    base = gateway.rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


def _post_edit(
    gateway: str,
    api_key: str,
    model: str,
    prompt: str,
    reference: bytes,
    *,
    transparent: bool = False,
) -> bytes:
    """调 OpenAI 兼容的 /v1/images/edits，返回图片字节。"""
    payload: dict[str, object] = {
        "model": model,
        "prompt": prompt,
        "n": 1,
        "size": IMAGE_SIZE,
        "images": [
            {
                "image_url": "data:image/png;base64,"
                + base64.b64encode(reference).decode()
            }
        ],
    }
    if transparent:
        payload["background"] = "transparent"
        payload["output_format"] = "png"

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(
        f"{_api_base(gateway)}/images/edits",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            result = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = (exc.read() or b"").decode("utf-8", "replace").strip()[:400]
        raise GatewayError(f"HTTP {exc.code}：{detail or '无响应正文'}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise GatewayError(f"无法连接生图网关：{exc}") from exc

    if not isinstance(result, dict):
        raise GatewayError("生图网关返回的不是 JSON 对象")
    for item in result.get("data") or []:
        b64 = str(item.get("b64_json") or "")
        if b64:
            return base64.b64decode(b64)
        image_url = str(item.get("url") or "")
        if image_url:
            with urllib.request.urlopen(
                urllib.request.Request(image_url, headers={"Accept": "image/*"}),
                timeout=TIMEOUT,
            ) as response:
                return response.read()
    raise GatewayError("生图网关没有返回图片")


def _png_bytes(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _front_cell(grid_path: Path) -> Image.Image:
    """从 3×3 九宫格裁出左上格的正面全身照，作为高清照的参考。"""
    with Image.open(grid_path) as opened:
        grid = opened.convert("RGB")
    width, height = grid.size
    cell_w, cell_h = width // 3, height // 3
    return grid.crop((CELL_INSET, CELL_INSET, cell_w - CELL_INSET, cell_h - CELL_INSET))


def _generate_raw_assets(pack: str, gateway: str, api_key: str, model: str) -> tuple[Path, Path]:
    """生成并保存原始九宫格 / 透明高清照，返回两个文件路径（断点续跑直接复用）。"""
    number = int(pack.split("-")[1])
    description = PROFESSIONS.get(number)
    if not description:
        raise GatewayError(f"没有登记 {pack} 的职业描述")

    grid_path = RAW_DIR / f"{pack}-grid.png"
    alpha_path = RAW_DIR / f"{pack}-hd-alpha.png"
    if grid_path.is_file() and alpha_path.is_file():
        print(f"  {pack}: 复用中间产物")
        return grid_path, alpha_path

    avatar = AVATAR_DIR / f"{pack}.webp"
    if not avatar.is_file():
        raise GatewayError(f"缺少头像参考图：{avatar}")
    with Image.open(avatar) as opened:
        reference = _png_bytes(opened.convert("RGBA"))

    if not grid_path.is_file():
        print(f"  {pack}: 生成九宫格…")
        grid_raw = _post_edit(
            gateway, api_key, model, GRID_PROMPT.format(desc=description), reference
        )
        grid_path.write_bytes(grid_raw)
        with Image.open(grid_path) as opened:
            print(f"  {pack}: 九宫格 {opened.size} ✓")

    if not alpha_path.is_file():
        print(f"  {pack}: 生成透明高清照…")
        cell = _front_cell(grid_path)
        hd_raw = _post_edit(
            gateway,
            api_key,
            model,
            HD_PROMPT.format(desc=description),
            _png_bytes(cell),
            transparent=True,
        )
        alpha_path.write_bytes(hd_raw)
        with Image.open(alpha_path) as opened:
            print(f"  {pack}: 高清照 {opened.size} {opened.mode} ✓")
    return grid_path, alpha_path


def build_one(pack: str, args: argparse.Namespace) -> str:
    """处理一个编号：生图（可复用）→ 整理四件套；返回编号。"""
    out_dir = CHARACTER_DIR / pack
    done = out_dir / CUTOUT_NAME
    if done.is_file() and not args.force:
        print(f"  {pack}: 已有产物，跳过（--force 重生成）")
        return pack

    last_error: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        try:
            grid_path, alpha_path = _generate_raw_assets(
                pack, args.gateway, args.api_key, args.model
            )
            cmd_build_alpha(str(grid_path), str(alpha_path), str(out_dir))
            return pack
        except Exception as exc:  # noqa: BLE001 - 单个失败不拖垮整批
            last_error = exc
            if attempt < RETRIES:
                print(f"  {pack}: 失败（{exc}），{RETRY_DELAY:.0f} 秒后重试")
                time.sleep(RETRY_DELAY)
    raise GatewayError(f"{pack} 生成失败：{last_error}")


def _parse_only(value: str | None) -> set[str] | None:
    """支持 ``81-96,129`` 这种区间 / 编号混合写法。"""
    if not value:
        return None
    wanted: set[str] = set()
    try:
        for part in value.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                start, end = part.split("-", 1)
                wanted.update(
                    f"pack-{n:03d}" for n in range(int(start), int(end) + 1)
                )
            else:
                wanted.add(f"pack-{int(part):03d}")
    except ValueError as exc:
        raise SystemExit(
            f"--only 格式不对：{value!r}（示例：81-96,129）"
        ) from exc
    return wanted


def _rebuild_manifest() -> None:
    presets = [
        preset_dir.name
        for preset_dir in sorted(CHARACTER_DIR.iterdir())
        if (preset_dir / CUTOUT_NAME).exists()
    ]
    MANIFEST.write_text(render_manifest(presets), encoding="utf-8")
    print(f"透明版清单已更新：{len(presets)} 个角色 → {MANIFEST.relative_to(REPO_ROOT)}")


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(description="给职业头像包生成九宫格 + 高清角色三件套")
    parser.add_argument("--gateway", default=os.environ.get("IMAGE_GEN_GATEWAY", ""))
    parser.add_argument("--model", default=os.environ.get("IMAGE_GEN_MODEL", ""))
    parser.add_argument("--api-key", default=os.environ.get("IMAGE_GEN_API_KEY", ""), dest="api_key")
    parser.add_argument("--only", help="只处理这些编号，如 81-96,129")
    parser.add_argument("--jobs", type=int, default=1, help="并发生图数（默认 1，网关限流时保持 1）")
    parser.add_argument("--force", action="store_true", help="已有产物也重新生成")
    args = parser.parse_args(argv[1:])

    if not args.gateway or not args.model:
        raise SystemExit(
            "请提供生图网关与模型：--gateway http://.../v1 --model 名字 "
            "（或环境变量 IMAGE_GEN_GATEWAY / IMAGE_GEN_MODEL）"
        )
    if not PROFESSIONS:
        raise SystemExit("PROFESSIONS 为空，先登记职业描述")
    if args.jobs < 1:
        raise SystemExit("--jobs 至少为 1")

    wanted = _parse_only(args.only) or {f"pack-{n:03d}" for n in PROFESSIONS}
    packs = sorted(wanted)
    unknown = [pack for pack in packs if int(pack.split("-")[1]) not in PROFESSIONS]
    if unknown:
        raise SystemExit(
            f"未登记职业描述：{', '.join(unknown)}（先在 PROFESSIONS 里补上）"
        )
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    CHARACTER_DIR.mkdir(parents=True, exist_ok=True)

    print(f"职业角色：{len(packs)} 个 → {CHARACTER_DIR.relative_to(REPO_ROOT)}")
    failures: list[tuple[str, str]] = []
    if args.jobs <= 1:
        for pack in packs:
            try:
                build_one(pack, args)
            except Exception as exc:  # noqa: BLE001
                failures.append((pack, str(exc)))
                print(f"  {pack}: 放弃 —— {exc}")
    else:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = {pool.submit(build_one, pack, args): pack for pack in packs}
            for future in as_completed(futures):
                pack = futures[future]
                try:
                    future.result()
                except Exception as exc:  # noqa: BLE001
                    failures.append((pack, str(exc)))
                    print(f"  {pack}: 放弃 —— {exc}")

    _rebuild_manifest()
    if failures:
        detail = "；".join(f"{pack}（{reason}）" for pack, reason in failures)
        raise SystemExit(f"完成，但 {len(failures)} 个失败：{detail}（重跑可断点续齐）")
    print("全部完成 ✓")


if __name__ == "__main__":
    main(sys.argv)
