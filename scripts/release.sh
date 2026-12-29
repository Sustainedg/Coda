#!/usr/bin/env bash
# 打包发布：构建前端 → 打 backend 源码 + 预构建 dist 的 tar.gz → 生成静态清单
# （coda-release.json / latest.json）→ 创建 GitHub Release → 可选同步 Cloudflare R2。
#
# 产物名固定 coda.tar.gz，随 Release 附 coda.tar.gz.sha256 与 coda-release.json；
# 「设置 → 关于 → 检测更新」与桌面端更新共用同一套 R2 布局（见 docs/计划任务/自更新多源架构与R2分发方案.md）。
#
# 用法：
#   bash scripts/release.sh            # 版本号取自 backend/app/__init__.py 的 __version__
#   bash scripts/release.sh v0.1.9      # 显式指定 tag（须与 __version__ 一致，V 前缀小写化）
#
# 前置：已安装 gh 并 gh auth login；工作区干净（避免把半成品发出去）。
# R2 同步需要发布机环境变量 CODA_R2_ENDPOINT / CODA_R2_BUCKET /
# CODA_R2_ACCESS_KEY_ID / CODA_R2_SECRET_ACCESS_KEY（只存在于发布侧 / CI Secrets）；
# 未配置时自动跳过，不影响原有 GitHub 发布。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ "$#" -gt 1 ]; then
  echo "✗ 最多只接受一个发布 tag 参数" >&2
  exit 1
fi

# ---- 版本号：唯一来源是 backend/app/__init__.py ----
APP_VERSION="$(grep -oP '(?<=^__version__ = ")[^"]+' backend/app/__init__.py)"
if [ -z "$APP_VERSION" ]; then
  echo "✗ 读不到 __version__（backend/app/__init__.py）" >&2
  exit 1
fi
TAG="${1:-v${APP_VERSION#V}}"
NORMALIZED="V${TAG#v}"
if [ "$NORMALIZED" != "$APP_VERSION" ]; then
  echo "✗ tag $TAG 与 __version__ $APP_VERSION 不一致：先改 backend/app/__init__.py 再发版" >&2
  exit 1
fi

# ---- 桌面端与后端/网页同版本发布：安装包会追加到同一个 Release ----
DESKTOP_VERSION="$(node -p "require('./desktop/package.json').version" 2>/dev/null || true)"
if [ "$DESKTOP_VERSION" != "${APP_VERSION#V}" ]; then
  echo "✗ 桌面端版本 ${DESKTOP_VERSION:-<读取失败>} 与后端 $APP_VERSION 不一致：先改 desktop/package.json" >&2
  exit 1
fi

# ---- 工作区必须干净（已提交的内容才构成一个版本）----
if [ -n "$(git status --porcelain)" ]; then
  echo "✗ 工作区不干净：先提交再发版" >&2
  git status --short >&2
  exit 1
fi
if ! git rev-parse "$TAG" >/dev/null 2>&1; then
  echo "→ 本地没有 tag $TAG，在 HEAD 上创建"
  git tag "$TAG"
fi
if ! git rev-parse "$TAG" >/dev/null 2>&1; then
  echo "✗ tag 创建失败" >&2
  exit 1
fi

echo "→ 发布 $TAG（对应 __version__ $APP_VERSION）"

# ---- 构建前端 ----
echo "→ 构建前端"
(
  cd frontend
  [ -d node_modules ] || npm install
  npm run build
)

# ---- 打包（backend 源码 + 预构建 dist + requirements；不带 .venv / data / node_modules）----
STAGE="$(mktemp -d)"
NOTES="$(mktemp)"
cleanup() {
  rm -rf "$STAGE"
  rm -f "$NOTES"
}
trap cleanup EXIT
OUT="$STAGE/coda.tar.gz"
echo "→ 打包 → $OUT"
tar -czf "$OUT" \
  --exclude='backend/.venv' \
  --exclude='backend/data' \
  --exclude='backend/__pycache__' \
  --exclude='backend/.pytest_cache' \
  --exclude='frontend/node_modules' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='*.pyo' \
  backend/app backend/requirements.txt backend/.env.example frontend/dist \
  scripts/serve.sh scripts/mcp
SHA256="$(sha256sum "$OUT" | cut -d' ' -f1)"
echo "$SHA256" > "$OUT.sha256"
echo "→ sha256: $SHA256"

# ---- 发布说明（正文里的 sha256 行也是校验值来源）----
{
  echo "Coda $APP_VERSION"
  echo ""
  echo "sha256: $SHA256"
  echo ""
  echo "（版本说明见仓库 VERSION_HISTORY / 关于页版本记录）"
} > "$NOTES"

# ---- 生成两份同 schema 静态清单（纯标准库，零新增依赖）----
#   coda-release.json：随 GitHub Release 上传，asset_url 指向同目录 coda.tar.gz；
#   latest.json      ：R2 根路径指针，asset_url 指向 V<版本>/coda.tar.gz。
echo "→ 生成静态清单 coda-release.json / latest.json"
APP_VERSION="$APP_VERSION" TAG="$TAG" NOTES_FILE="$NOTES" SHA256="$SHA256" \
  OUT_FILE="$OUT" STAGE_DIR="$STAGE" python3 - <<'PY'
import json
import os
from datetime import datetime, timezone

stage = os.environ["STAGE_DIR"]
version = os.environ["APP_VERSION"]
tag = os.environ["TAG"]
sha = os.environ["SHA256"]
out = os.environ["OUT_FILE"]
with open(os.environ["NOTES_FILE"], encoding="utf-8") as fh:
    notes = fh.read().strip()
published_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
base = {
    "schema": 1,
    "version": version,
    "tag": tag,
    "title": version,
    "notes": notes,
    "published_at": published_at,
    "asset_name": "coda.tar.gz",
    "asset_size": os.path.getsize(out),
    "sha256": sha,
}
release_doc = {
    **base,
    "asset_url": "coda.tar.gz",
    "sha256_url": "coda.tar.gz.sha256",
}
latest_doc = {
    **base,
    "asset_url": f"{version}/coda.tar.gz",
    "sha256_url": f"{version}/coda.tar.gz.sha256",
}
for name, doc in (("coda-release.json", release_doc), ("latest.json", latest_doc)):
    with open(os.path.join(stage, name), "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
PY

# ---- 创建 Release（coda-release.json 供 GitHub 免 API 通道读取元数据）----
echo "→ 创建 GitHub Release $TAG"
if gh release view "$TAG" >/dev/null 2>&1; then
  echo "→ Release $TAG 已存在，追加 / 覆盖产物"
  gh release upload "$TAG" "$OUT" "$OUT.sha256" "$STAGE/coda-release.json" --clobber
else
  gh release create "$TAG" "$OUT" "$OUT.sha256" "$STAGE/coda-release.json" \
    --title "$APP_VERSION" \
    --notes-file "$NOTES" \
    --target "$(git rev-parse --abbrev-ref HEAD)"
fi

# ---- 可选同步 Cloudflare R2：由 publish_r2.sh 统一判断「全空跳过 / 缺项报错 / 全齐上传」 ----
echo "→ 检查并同步发布产物到 Cloudflare R2"
bash scripts/publish_r2.sh server "$STAGE" "$APP_VERSION"

echo "✓ 发布完成：$TAG"
echo "  部署端在「设置 → 关于 → 检测更新」即可看到并一键更新。"
