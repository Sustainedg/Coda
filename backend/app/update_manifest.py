"""更新清单（``latest.json``）的规范化与 Ed25519 签名校验。

发布侧脚本（``scripts/update_signing.py``）与运行时消费侧
（:mod:`app.update_sources` 的 ``ManifestSource``）共用本模块，保证
canonical JSON 逐字节一致；私钥只在发布侧出现，运行时只持有公钥。
本模块是叶子：只依赖标准库与 ``cryptography``，不读配置、不碰数据库。
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Iterable, Mapping
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

#: 清单格式版本（与 ``latest.json`` 的 ``schema`` 字段对应）。
MANIFEST_SCHEMA = 1

#: 清单文件名（唯一入口）。
MANIFEST_NAME = "latest.json"

#: 产物包文件名（与 ``release.sh`` 打包名一致）。
ARTIFACT_NAME = "coda.tar.gz"


class ManifestError(ValueError):
    """清单或签名格式问题：消息面向维护者，不携带任何源地址。"""


def canonical_payload(doc: Mapping[str, Any]) -> bytes:
    """去掉 ``signature`` 后的 canonical JSON 字节（签名对象）。

    生产端与消费端必须只走这一个函数，避免字段顺序 / 空白差异导致验签失败。
    """
    payload = {key: value for key, value in doc.items() if key != "signature"}
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def generate_key_pair() -> tuple[str, str]:
    """生成一对 Ed25519 密钥，返回 ``(私钥 seed, 公钥 raw)`` 的 base64 串。"""
    private = Ed25519PrivateKey.generate()
    private_raw = private.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_raw = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return (
        base64.b64encode(private_raw).decode("ascii"),
        base64.b64encode(public_raw).decode("ascii"),
    )


def _decode_base64(value: str, *, label: str, expected_len: int) -> bytes:
    text = (value or "").strip()
    if not text:
        raise ManifestError(f"{label}为空")
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ManifestError(f"{label}不是有效的 base64") from None
    if len(raw) != expected_len:
        raise ManifestError(f"{label}长度不正确（应为 {expected_len} 字节）")
    return raw


def decode_private_key(value: str) -> Ed25519PrivateKey:
    """解析 32 字节 Ed25519 seed 的 base64 私钥。"""
    return Ed25519PrivateKey.from_private_bytes(
        _decode_base64(value, label="签名私钥", expected_len=32)
    )


def decode_public_key(value: str) -> Ed25519PublicKey:
    """解析 32 字节 raw 公钥的 base64。"""
    return Ed25519PublicKey.from_public_bytes(
        _decode_base64(value, label="验签公钥", expected_len=32)
    )


def parse_public_keys(values: str | Iterable[str] | None) -> tuple[str, ...]:
    """把逗号分隔（或可迭代）的公钥配置归一为非空字符串元组。"""
    if values is None:
        return ()
    items: Iterable[str]
    if isinstance(values, str):
        items = values.split(",")
    else:
        items = values
    return tuple(
        item.strip() for item in items if isinstance(item, str) and item.strip()
    )


def sign_document(doc: Mapping[str, Any], private_key: str) -> dict[str, Any]:
    """给清单文档写入 ``signature`` 字段并返回新字典（不改入参）。"""
    key = decode_private_key(private_key)
    payload = {key_: value for key_, value in doc.items() if key_ != "signature"}
    signature = key.sign(canonical_payload(payload))
    signed = dict(payload)
    signed["signature"] = base64.b64encode(signature).decode("ascii")
    return signed


def verify_document(doc: Mapping[str, Any], public_keys: Iterable[str]) -> bool:
    """用任意一把可用公钥验签；没有合法公钥或签名不符时返回 False。"""
    signature = doc.get("signature")
    if not isinstance(signature, str) or not signature.strip():
        return False
    try:
        raw_signature = base64.b64decode(signature.strip(), validate=True)
    except (binascii.Error, ValueError):
        return False
    if len(raw_signature) != 64:
        return False
    payload = canonical_payload(doc)
    for raw_key in public_keys:
        try:
            key = decode_public_key(raw_key)
        except (ManifestError, ValueError):
            continue
        try:
            key.verify(raw_signature, payload)
            return True
        except InvalidSignature:
            continue
    return False


def build_document(
    *,
    version: str,
    tag: str,
    notes: str,
    published_at: str,
    size: int,
    sha256: str,
    artifact_url: str,
    title: str | None = None,
    asset_name: str = ARTIFACT_NAME,
    sha256_url: str = "",
) -> dict[str, Any]:
    """按静态清单 v1 扁平结构组装未签名清单（与 ``latest.json`` 同 schema）。"""
    if not sha256_url:
        sha256_url = f"{artifact_url}.sha256"
    return {
        "schema": MANIFEST_SCHEMA,
        "version": version,
        "tag": tag,
        "title": title or version,
        "notes": notes,
        "published_at": published_at,
        "asset_name": asset_name,
        "asset_size": size,
        "sha256": sha256,
        "asset_url": artifact_url,
        "sha256_url": sha256_url,
    }
