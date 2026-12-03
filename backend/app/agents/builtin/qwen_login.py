"""Qwen Code 的设备码登录助手。

Qwen Code 的官方登录是标准 OAuth **设备码流程**（PKCE S256），平台不需要拉起
内核进程，直接调公开端点就能完成：

1. ``POST /api/v1/oauth2/device/code`` → ``device_code`` / ``user_code`` /
   ``verification_uri_complete`` / ``expires_in``；
2. 把 ``verification_uri_complete`` 渲染成二维码并打印 ``QR_IMAGE=<路径>``；
3. 每 2 秒轮询 ``POST /api/v1/oauth2/token``，直到拿到 ``access_token``；
4. 把凭据写进宿主机真实的 ``<配置目录>/oauth_creds.json``（0600）。

平台只认 ``QR_IMAGE=`` 这一行，不认识 Qwen —— 内核相关的知识都留在适配器目录里。

两个实测细节（2026-12-02，Qwen Code 0.29.2）：

* ``verification_uri_complete`` 之外没有 ``interval`` 字段，默认轮询 2 秒；
  收到 ``429 slow_down`` 时按包内实现把间隔 ×1.5（上限 10 秒）。
* ``chat.qwen.ai`` 前面的 WAF 会拦截 Python 默认的 ``Python-urllib/x.y`` UA，
  请求必须带一个非默认 UA，否则设备码端点会返回 HTML 验证页。
* token 端点在部分出口网络仍会被 WAF 拦成 HTTP 405（HTML 页面），助手会把
  响应摘要原样回显，便于用户判断是网络问题还是授权问题。

二维码依赖纯 Python 的 ``segno``（不依赖 Pillow）。没装时只打印授权链接，
登录流程照常可用。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

#: 公开的设备码与 token 端点（与包内 ``QWEN_OAUTH_*`` 常量一致）。
DEVICE_CODE_URL = "https://chat.qwen.ai/api/v1/oauth2/device/code"
TOKEN_URL = "https://chat.qwen.ai/api/v1/oauth2/token"
CLIENT_ID = "f0304373b74a44d2b584a3fb70ca9e56"
SCOPE = "openid profile email model.completion"
GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"

#: 非默认 UA：WAF 会拦截 ``Python-urllib/x.y``，请求会变成 HTML 验证页。
#: 版本号只是标识来源，不参与鉴权；内核升级后无需同步。
USER_AGENT = "QwenCode/0.28.4 (login-helper)"

#: 单次 HTTP 请求超时。
_HTTP_TIMEOUT = 30.0
#: 设备码轮询的默认间隔（包内实现：2 秒）。
_POLL_INTERVAL = 2.0
#: ``slow_down`` 后的最大轮询间隔。
_MAX_POLL_INTERVAL = 10.0
#: 设备码响应没有 ``expires_in`` 时的兜底有效期。
_DEFAULT_EXPIRES_SECONDS = 900

#: 设备码响应的字段校验：缺了它们就无法完成登录。
_REQUIRED_DEVICE_FIELDS = ("device_code", "user_code")


class _HttpError(RuntimeError):
    """HTTP 非 2xx：保留状态码与响应正文，供轮询层区分 pending / 真失败。"""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.body = body


def config_dir() -> Path:
    """宿主机真实的 Qwen 配置目录（尊重 ``QWEN_HOME``，默认 ``~/.qwen``）。"""
    override = os.environ.get("QWEN_HOME", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".qwen"


def credentials_path() -> Path:
    """登录凭据的落盘位置。"""
    return config_dir() / "oauth_creds.json"


def _headers() -> dict[str, str]:
    return {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }


def _post_form(url: str, fields: dict[str, str]) -> dict[str, Any]:
    """提交一份表单并解析 JSON；非 2xx 抛 :class:`_HttpError`。"""
    data = urllib.parse.urlencode(fields).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=_headers(), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise _HttpError(exc.code, body) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接 {url}：{exc.reason}") from exc
    except OSError as exc:
        # 超时 / 连接被重置等不一定被 URLError 包住，统一转成可读错误。
        raise RuntimeError(f"无法连接 {url}：{exc}") from exc
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"{url} 返回了非 JSON 响应：{raw[:200]}") from exc
    return payload if isinstance(payload, dict) else {}


def b64url(raw: bytes) -> str:
    """base64url 无填充编码（PKCE 要求）。"""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def new_code_verifier() -> str:
    """生成 PKCE code_verifier（32 字节随机数）。"""
    return b64url(os.urandom(32))


def code_challenge(verifier: str) -> str:
    """按 PKCE S256 计算 code_challenge。"""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return b64url(digest)


def request_device_code(verifier: str) -> dict[str, Any]:
    """发起设备码授权；返回字段已做基本校验。"""
    payload = _post_form(
        DEVICE_CODE_URL,
        {
            "client_id": CLIENT_ID,
            "scope": SCOPE,
            "code_challenge": code_challenge(verifier),
            "code_challenge_method": "S256",
        },
    )
    missing = [key for key in _REQUIRED_DEVICE_FIELDS if not payload.get(key)]
    if missing:
        raise RuntimeError(f"设备码响应缺少字段：{', '.join(missing)}")
    return payload


def _error_fields(body: str) -> dict[str, Any]:
    """从错误响应里尽量解析 JSON；HTML / 空正文按空字典处理。"""
    try:
        data = json.loads(body)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def poll_device_token(device_code: str, verifier: str) -> tuple[str, dict[str, Any] | None]:
    """轮询一次 token 端点。

    返回 ``("pending", None)`` / ``("slow_down", None)`` 或
    ``("ok", token_payload)``；其它失败抛 :class:`RuntimeError`。
    """
    try:
        payload = _post_form(
            TOKEN_URL,
            {
                "grant_type": GRANT_TYPE,
                "client_id": CLIENT_ID,
                "device_code": device_code,
                "code_verifier": verifier,
            },
        )
    except _HttpError as exc:
        error = _error_fields(exc.body)
        code = str(error.get("error") or "").strip()
        if exc.status == 400 and code == "authorization_pending":
            return "pending", None
        if exc.status == 429 and code == "slow_down":
            return "slow_down", None
        if code in {"access_denied", "authorization_denied"}:
            raise RuntimeError("授权被拒绝：请在浏览器里确认配对码后再试") from exc
        if code in {"expired_token", "expired"}:
            raise RuntimeError("设备码已过期，请重新发起登录") from exc
        if exc.body.lstrip().startswith("<"):
            raise RuntimeError(
                f"登录轮询失败（HTTP {exc.status}）：端点返回了 HTML 页面，"
                "可能是网络 / WAF 拦截，请换一个网络环境后重试"
            ) from exc
        description = str(error.get("error_description") or "").strip()
        detail = description or exc.body.strip()[:200] or "无响应正文"
        raise RuntimeError(f"登录轮询失败（HTTP {exc.status}）：{detail}") from exc

    if not payload.get("access_token"):
        raise RuntimeError("token 端点没有返回 access_token，登录未完成")
    return "ok", payload


def _expiry_ms(token: dict[str, Any]) -> int:
    """内核期望的毫秒时间戳；``expires_in`` 缺失时按已过期处理。"""
    try:
        expires_in = int(token.get("expires_in") or 0)
    except (TypeError, ValueError):
        expires_in = 0
    return int(time.time() * 1000) + max(0, expires_in) * 1000


def write_credentials(token: dict[str, Any]) -> Path:
    """把 token 落成内核认识的 ``oauth_creds.json``（0600，原子替换）。"""
    target = credentials_path()
    credentials = {
        "access_token": str(token.get("access_token") or ""),
        "token_type": str(token.get("token_type") or "Bearer"),
        "refresh_token": str(token.get("refresh_token") or ""),
        "resource_url": str(token.get("resource_url") or ""),
        "expiry_date": _expiry_ms(token),
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(
        json.dumps(credentials, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.chmod(temporary, 0o600)
    os.replace(temporary, target)
    return target


def render_qr(url: str) -> Path | None:
    """把授权链接渲染成 PNG 二维码；``segno`` 缺失时返回 ``None``。"""
    try:
        import segno
    except ImportError:
        return None
    target = Path(tempfile.mkdtemp(prefix="qwen-login-")) / "login-qr.png"
    try:
        segno.make(url, error="m").save(str(target), scale=8, border=3)
    except Exception as exc:  # noqa: BLE001 - 二维码是增强项，渲染失败不能中断登录
        # 不静默：告诉用户二维码没出来，但登录链接仍然可用。
        print(f"二维码生成失败：{exc}", flush=True)
        return None
    return target


def _authorization_url(device: dict[str, Any]) -> str:
    """优先用 ``verification_uri_complete``；缺失时退回 ``verification_uri``。"""
    complete = str(device.get("verification_uri_complete") or "").strip()
    if complete:
        return complete
    base = str(device.get("verification_uri") or "").strip()
    user_code = str(device.get("user_code") or "").strip()
    if not base:
        raise RuntimeError("设备码响应没有返回授权地址")
    if not user_code:
        return base
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}user_code={urllib.parse.quote(user_code)}"


def main() -> int:
    verifier = new_code_verifier()
    print("正在向 Qwen 申请设备码…", flush=True)
    try:
        device = request_device_code(verifier)
        authorization_url = _authorization_url(device)
    except RuntimeError as exc:
        print(f"获取设备码失败：{exc}", flush=True)
        return 1

    user_code = str(device.get("user_code") or "").strip()
    print(f"配对码：{user_code}", flush=True)
    print(f"授权链接：{authorization_url}", flush=True)

    qr_target: Path | None = None
    try:
        qr_target = render_qr(authorization_url)
        if qr_target is not None:
            # 框架的通用登录协议：读取这个 PNG，嵌成 data URL 推给界面。
            print(f"QR_IMAGE={qr_target}", flush=True)
            print("请用手机扫描二维码，在浏览器里登录并确认配对码。", flush=True)
        else:
            print(
                "无法生成二维码（未安装 segno 或渲染失败）；"
                "请在浏览器中打开上面的授权链接并确认配对码。",
                flush=True,
            )

        try:
            expires_in = int(device.get("expires_in") or _DEFAULT_EXPIRES_SECONDS)
        except (TypeError, ValueError):
            expires_in = _DEFAULT_EXPIRES_SECONDS
        # 设备码有效期通常 15 分钟；夹在 30 秒到 1 小时之间，防脏数据。
        deadline = time.monotonic() + max(30.0, min(float(expires_in), 3600.0))
        interval = _POLL_INTERVAL

        while time.monotonic() < deadline:
            try:
                status, token = poll_device_token(device["device_code"], verifier)
            except RuntimeError as exc:
                print(f"登录失败：{exc}", flush=True)
                return 1
            if status == "ok" and token is not None:
                try:
                    target = write_credentials(token)
                except OSError as exc:
                    print(f"登录成功，但凭据写入失败：{exc}", flush=True)
                    return 1
                print(f"登录成功，凭据已保存到 {target}。", flush=True)
                return 0
            if status == "slow_down":
                interval = min(interval * 1.5, _MAX_POLL_INTERVAL)
            time.sleep(interval)

        print(
            "登录超时：没有在设备码有效期内检测到授权，请重新发起登录。",
            flush=True,
        )
        return 1
    finally:
        # 二维码里是短期授权链接：登录结束就删掉。
        if qr_target is not None:
            try:
                qr_target.unlink()
            except OSError:
                pass
            try:
                qr_target.parent.rmdir()
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
