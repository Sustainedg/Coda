"""二维码渲染：任意字符串 → PNG data URL。

只这一件事，单独成模块是为了不给平台适配器引入第三方依赖：适配器只产出
「要编码的字符串」，渲染由框架统一做。缺 ``segno`` 时返回空串（调用方据此降级成
只展示链接文本，而不是让整个扫码入口崩掉）。
"""
from __future__ import annotations

import base64
import io

__all__ = ["qr_data_url"]


def qr_data_url(content: str) -> str:
    """把一段文本渲染成二维码 PNG 的 ``data:image/png;base64,...``。

    缺依赖 / 渲染失败返回空串：调用方降级展示原文，扫码功能不可用但不报 500。
    """
    try:
        import segno
    except ImportError:  # pragma: no cover - requirements 里已锁定，正常不会走到
        return ""
    buffer = io.BytesIO()
    segno.make(str(content or ""), error="m").save(buffer, kind="png", scale=6, border=2)
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
