#!/usr/bin/env python3
"""更新清单的可选签名工具：生成 Ed25519 密钥、签名 ``latest.json``、本地验签与组装清单。

私钥只应存在于发布侧 CI secret（``CODA_UPDATE_SIGNING_KEY``），绝不进仓库、
不进镜像、不进运行时容器；运行时只持有公钥（``CODA_UPDATE_PUBKEYS``）。

用法：
    python3 scripts/update_signing.py keygen \\
        --private-out coda-update.key --public-out coda-update.pub

    python3 scripts/update_signing.py build dist-publish/latest.json \\
        --version V0.44 --tag v0.44 --artifact dist-publish/V0.44/coda.tar.gz

    python3 scripts/update_signing.py sign dist-publish/latest.json
    （默认读取 CODA_UPDATE_SIGNING_KEY；本地临时联调可用 --key 指定）

    python3 scripts/update_signing.py verify dist-publish/latest.json \\
        --pubkey "$CODA_UPDATE_PUBKEYS"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app import update_manifest  # noqa: E402  （需先加入 backend 到 sys.path）


def _configure_stdio() -> None:
    """Windows 控制台默认 GBK：统一成 UTF-8，避免中文 / 符号提示直接崩溃。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def _read_text_or_value(value: str) -> str:
    """参数既可以是字符串本身（base64 / 逗号分隔串），也可以是文件路径。"""
    path = Path(value)
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return value


def cmd_keygen(args: argparse.Namespace) -> int:
    private_out = Path(args.private_out)
    public_out = Path(args.public_out)
    for path in (private_out, public_out):
        if path.exists() and not args.force:
            print(f"✗ 目标文件已存在：{path}（确认要覆盖请加 --force）", file=sys.stderr)
            return 1
    private_key, public_key = update_manifest.generate_key_pair()
    private_out.parent.mkdir(parents=True, exist_ok=True)
    public_out.parent.mkdir(parents=True, exist_ok=True)
    private_out.write_text(private_key + "\n", encoding="utf-8")
    public_out.write_text(public_key + "\n", encoding="utf-8")
    try:
        os.chmod(private_out, 0o600)
    except OSError as exc:
        print(
            f"→ 未能把私钥权限设为 0600（{exc}）；请自行确认文件仅发布侧可读",
            file=sys.stderr,
        )
    print(f"→ 私钥已写入 {private_out}（只放进 CI secret / 发布机，绝不入库）")
    print(f"→ 公钥已写入 {public_out}")
    print(f"   公钥（配置到 CODA_UPDATE_PUBKEYS 后运行时强制验签）：\n   {public_key}")
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    artifact = Path(args.artifact)
    if not artifact.is_file():
        print(f"✗ 找不到产物包：{artifact}", file=sys.stderr)
        return 1
    raw = artifact.read_bytes()
    notes = args.notes
    if args.notes_file:
        notes = Path(args.notes_file).read_text(encoding="utf-8").strip()
    published_at = args.published_at or datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    artifact_url = args.url or f"{args.version}/{artifact.name}"
    doc = update_manifest.build_document(
        version=args.version,
        tag=args.tag,
        notes=notes,
        published_at=published_at,
        size=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
        artifact_url=artifact_url,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"→ 已生成未签名清单 {out}（{args.version}，{len(raw)} 字节）")
    return 0


def cmd_sign(args: argparse.Namespace) -> int:
    manifest = Path(args.manifest)
    if not manifest.is_file():
        print(f"✗ 找不到清单：{manifest}", file=sys.stderr)
        return 1
    key_value = args.key or os.environ.get("CODA_UPDATE_SIGNING_KEY", "")
    if not key_value.strip():
        print(
            "✗ 缺少签名私钥：请传 --key 或设置 CODA_UPDATE_SIGNING_KEY", file=sys.stderr
        )
        return 1
    try:
        doc = json.loads(manifest.read_text(encoding="utf-8"))
    except ValueError as exc:
        print(f"✗ 清单不是有效 JSON：{exc}", file=sys.stderr)
        return 1
    if not isinstance(doc, dict):
        print("✗ 清单顶层必须是对象", file=sys.stderr)
        return 1
    try:
        signed = update_manifest.sign_document(doc, _read_text_or_value(key_value))
    except update_manifest.ManifestError as exc:
        print(f"✗ 签名失败：{exc}", file=sys.stderr)
        return 1
    manifest.write_text(
        json.dumps(signed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"→ 已写入签名：{manifest}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    manifest = Path(args.manifest)
    if not manifest.is_file():
        print(f"✗ 找不到清单：{manifest}", file=sys.stderr)
        return 1
    pubkeys_value = args.pubkey or os.environ.get("CODA_UPDATE_PUBKEYS", "")
    pubkeys = update_manifest.parse_public_keys(_read_text_or_value(pubkeys_value))
    if not pubkeys:
        print(
            "✗ 缺少验签公钥：请传 --pubkey 或设置 CODA_UPDATE_PUBKEYS", file=sys.stderr
        )
        return 1
    try:
        doc = json.loads(manifest.read_text(encoding="utf-8"))
    except ValueError as exc:
        print(f"✗ 清单不是有效 JSON：{exc}", file=sys.stderr)
        return 1
    if not isinstance(doc, dict):
        print("✗ 清单顶层必须是对象", file=sys.stderr)
        return 1
    if not update_manifest.verify_document(doc, pubkeys):
        print("✗ 清单签名校验失败", file=sys.stderr)
        return 1
    print("✓ 清单签名校验通过")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="更新清单签名工具（Ed25519）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    keygen = sub.add_parser("keygen", help="生成 Ed25519 密钥对")
    keygen.add_argument("--private-out", required=True, help="私钥输出路径")
    keygen.add_argument("--public-out", required=True, help="公钥输出路径")
    keygen.add_argument("--force", action="store_true", help="允许覆盖已有密钥文件")
    keygen.set_defaults(func=cmd_keygen)

    build = sub.add_parser("build", help="按产物包组装未签名 latest.json")
    build.add_argument("out", nargs="?", default="dist-publish/latest.json", help="输出清单路径")
    build.add_argument("--version", required=True, help="版本号（如 V0.44）")
    build.add_argument("--tag", required=True, help="发布 tag（如 v0.44）")
    build.add_argument("--artifact", required=True, help="产物包路径（coda.tar.gz）")
    build.add_argument("--url", default="", help="产物相对地址（默认 <版本>/<文件名>）")
    build.add_argument("--notes", default="", help="更新说明")
    build.add_argument("--notes-file", default="", help="更新说明文件")
    build.add_argument("--published-at", default="", help="发布时间（ISO8601，默认当前时间）")
    build.set_defaults(func=cmd_build)

    sign = sub.add_parser("sign", help="给 latest.json 写入 signature")
    sign.add_argument("manifest", help="latest.json 路径")
    sign.add_argument("--key", default="", help="私钥（base64 或文件路径，默认读 CODA_UPDATE_SIGNING_KEY）")
    sign.set_defaults(func=cmd_sign)

    verify = sub.add_parser("verify", help="本地验签 latest.json")
    verify.add_argument("manifest", help="latest.json 路径")
    verify.add_argument("--pubkey", default="", help="公钥（逗号分隔或文件路径，默认读 CODA_UPDATE_PUBKEYS）")
    verify.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = _parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
