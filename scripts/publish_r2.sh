#!/usr/bin/env bash
# 把发版产物同步到 Cloudflare R2（S3 兼容协议，零新增 Python 依赖）。
#
# 用法：
#   bash scripts/publish_r2.sh server <stage_dir> <version>
#   bash scripts/publish_r2.sh desktop <dist_dir>
#
# 环境变量（只存在于发布机 / CI Secrets，严禁进入运行时或回显）：
#   CODA_R2_ENDPOINT             https://<account_id>.r2.cloudflarestorage.com
#   CODA_R2_BUCKET               目标桶名
#   CODA_R2_PREFIX               对象前缀，默认 coda
#   CODA_R2_ACCESS_KEY_ID        R2 API Access Key ID
#   CODA_R2_SECRET_ACCESS_KEY    R2 API Secret Access Key
#
# 生产必守规则：
#   - 可变清单（latest.json / latest*.yml）no-cache, no-store, must-revalidate；
#   - 不可变版本产物 / 带版本号的安装包与 .blockmap 长缓存 immutable；
#   - 先传产物，全部成功后才覆盖清单；任一步失败立刻非零退出；
#   - 未配置 R2 时自动跳过，不影响既有 GitHub 发布。
set -euo pipefail

MODE="${1:-}"
TARGET="${2:-}"
SERVER_VERSION="${3:-}"

if [ -z "$MODE" ] || [ -z "$TARGET" ]; then
  echo "用法：bash scripts/publish_r2.sh server <stage_dir> <version> | desktop <dist_dir>" >&2
  exit 1
fi

ENDPOINT="${CODA_R2_ENDPOINT:-}"
BUCKET="${CODA_R2_BUCKET:-}"
PREFIX="${CODA_R2_PREFIX:-coda}"
ACCESS_KEY="${CODA_R2_ACCESS_KEY_ID:-}"
SECRET_KEY="${CODA_R2_SECRET_ACCESS_KEY:-}"

configured_count=0
for value in "$ENDPOINT" "$BUCKET" "$ACCESS_KEY" "$SECRET_KEY"; do
  if [ -n "$value" ]; then configured_count=$((configured_count + 1)); fi
done
if [ "$configured_count" -eq 0 ]; then
  echo "→ 未配置 Cloudflare R2，跳过同步（不影响 GitHub 发布）"
  exit 0
fi
if [ "$configured_count" -ne 4 ]; then
  missing=()
  [ -n "$ENDPOINT" ] || missing+=("CODA_R2_ENDPOINT")
  [ -n "$BUCKET" ] || missing+=("CODA_R2_BUCKET")
  [ -n "$ACCESS_KEY" ] || missing+=("CODA_R2_ACCESS_KEY_ID")
  [ -n "$SECRET_KEY" ] || missing+=("CODA_R2_SECRET_ACCESS_KEY")
  echo "✗ R2 发布配置不完整，缺少：${missing[*]}" >&2
  exit 1
fi
if ! command -v aws >/dev/null 2>&1; then
  echo "✗ 已配置 R2 但找不到 aws CLI（需要 AWS CLI v2）" >&2
  exit 1
fi

# 去掉前缀两端多余的 /，避免拼出双斜杠对象键。
PREFIX="${PREFIX#/}"
PREFIX="${PREFIX%/}"
if [ -n "$PREFIX" ]; then
  ROOT_S3="s3://$BUCKET/$PREFIX"
else
  ROOT_S3="s3://$BUCKET"
fi

export AWS_ACCESS_KEY_ID="$ACCESS_KEY"
export AWS_SECRET_ACCESS_KEY="$SECRET_KEY"
export AWS_DEFAULT_REGION="auto"
export AWS_EC2_METADATA_DISABLED="true"

IMMUTABLE_CACHE="public, max-age=31536000, immutable"
MANIFEST_CACHE="no-cache, no-store, must-revalidate"

put_file() {
  local local_path="$1"
  local s3_uri="$2"
  local content_type="$3"
  local cache_control="$4"
  echo "→ 上传 $(basename "$local_path")"
  aws s3 cp "$local_path" "$s3_uri" \
    --endpoint-url "$ENDPOINT" \
    --only-show-errors \
    --content-type "$content_type" \
    --cache-control "$cache_control"
}

put_server() {
  local stage="$1"
  local version="$2"
  if [ -z "$version" ]; then
    echo "✗ server 模式必须提供版本号" >&2
    exit 1
  fi
  local tar_file="$stage/coda.tar.gz"
  local sha_file="$stage/coda.tar.gz.sha256"
  local release_json="$stage/coda-release.json"
  local latest_json="$stage/latest.json"
  for file in "$tar_file" "$sha_file" "$release_json" "$latest_json"; do
    if [ ! -f "$file" ]; then
      echo "✗ 缺少发版产物：$file" >&2
      exit 1
    fi
  done
  local version_root="$ROOT_S3/$version"
  # 先传不可变版本目录的三件套，全部成功后再覆盖 latest.json。
  put_file "$tar_file" "$version_root/coda.tar.gz" "application/gzip" "$IMMUTABLE_CACHE"
  put_file "$sha_file" "$version_root/coda.tar.gz.sha256" "text/plain; charset=utf-8" "$IMMUTABLE_CACHE"
  put_file "$release_json" "$version_root/coda-release.json" "application/json; charset=utf-8" "$IMMUTABLE_CACHE"
  put_file "$latest_json" "$ROOT_S3/latest.json" "application/json; charset=utf-8" "$MANIFEST_CACHE"
}

put_desktop() {
  local dist="$1"
  if [ ! -d "$dist" ]; then
    echo "✗ 找不到桌面端产物目录：$dist" >&2
    exit 1
  fi
  shopt -s nullglob
  local manifests=("$dist"/latest*.yml)
  if [ "${#manifests[@]}" -eq 0 ]; then
    echo "✗ $dist 下没有 latest*.yml 更新清单" >&2
    exit 1
  fi
  local desktop_root="$ROOT_S3/desktop-latest"
  local file
  local base
  # 先传所有安装包 / 差分块（不可变长缓存），跳过清单文件。
  for file in "$dist"/*; do
    if [ ! -f "$file" ]; then
      continue
    fi
    base="$(basename "$file")"
    case "$base" in
      latest*.yml) continue ;;
    esac
    put_file "$file" "$desktop_root/$base" "application/octet-stream" "$IMMUTABLE_CACHE"
  done
  # 最后覆盖上传 latest.yml / latest-mac.yml（no-cache）。
  for file in "${manifests[@]}"; do
    base="$(basename "$file")"
    put_file "$file" "$desktop_root/$base" "text/yaml; charset=utf-8" "$MANIFEST_CACHE"
  done
}

case "$MODE" in
  server) put_server "$TARGET" "$SERVER_VERSION" ;;
  desktop) put_desktop "$TARGET" ;;
  *)
    echo "✗ 未知模式：$MODE（只支持 server / desktop）" >&2
    exit 1
    ;;
esac
echo "✓ R2 同步完成（$MODE）"
