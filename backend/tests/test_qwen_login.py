"""Qwen Code 设备码登录助手：PKCE、主链路与失败分支。"""
from __future__ import annotations

import json
import stat
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator

import app.agents.builtin.qwen_login as qwen_login


def test_pkce_challenge_matches_rfc7636_example():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert (
        qwen_login.code_challenge(verifier)
        == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )


def test_new_code_verifier_is_url_safe_and_long_enough():
    verifier = qwen_login.new_code_verifier()
    assert 43 <= len(verifier) <= 128
    assert "=" not in verifier
    assert all(ch.isalnum() or ch in "-_" for ch in verifier)


class _FakeQwen:
    """一个只实现 device/code 与 token 两个端点的假服务。"""

    def __init__(self, *, device: dict | None = None, tokens: list[tuple[int, str]]):
        self.device = device or {
            "device_code": "device-1",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://chat.qwen.ai/authorize",
            "verification_uri_complete": (
                "https://chat.qwen.ai/authorize?user_code=ABCD-EFGH"
            ),
            "expires_in": 900,
        }
        self.tokens = list(tokens)
        self.requests: list[tuple[str, str]] = []

    @contextmanager
    def server(self) -> Iterator[str]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: D102 - 测试里不需要访问日志
                pass

            def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length).decode("utf-8", "replace")
                fake.requests.append((self.path, body))
                if self.path == "/device":
                    _send_json(self, 200, fake.device)
                    return
                if self.path == "/token":
                    if not fake.tokens:
                        _send_json(self, 500, {"error": "test_exhausted"})
                        return
                    status, payload = fake.tokens.pop(0)
                    if payload.startswith("<"):
                        _send(self, status, "text/html", payload)
                    else:
                        _send_json(self, status, json.loads(payload))
                    return
                _send_json(self, 404, {"error": "not_found"})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


def _send(handler: BaseHTTPRequestHandler, status: int, content_type: str, body: str) -> None:
    data = body.encode("utf-8")
    handler.send_response(status)
    handler.send_header("content-type", content_type)
    handler.send_header("content-length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _send_json(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    _send(handler, status, "application/json", json.dumps(payload))


def _patch(monkeypatch, base: str) -> None:
    monkeypatch.setattr(qwen_login, "DEVICE_CODE_URL", f"{base}/device")
    monkeypatch.setattr(qwen_login, "TOKEN_URL", f"{base}/token")
    monkeypatch.setattr(qwen_login.time, "sleep", lambda _seconds: None)


def test_main_polls_until_token_and_writes_credentials(tmp_path, monkeypatch, capsys):
    fake = _FakeQwen(
        tokens=[
            (400, json.dumps({"error": "authorization_pending"})),
            (
                200,
                json.dumps(
                    {
                        "access_token": "token-abc",
                        "refresh_token": "refresh-abc",
                        "token_type": "Bearer",
                        "resource_url": "https://resource.example",
                        "expires_in": 3600,
                    }
                ),
            ),
        ]
    )
    qr = tmp_path / "login-qr.png"
    qr.write_bytes(b"png")
    monkeypatch.setenv("QWEN_HOME", str(tmp_path / "qwen-home"))
    monkeypatch.setattr(qwen_login, "render_qr", lambda _url: qr)

    with fake.server() as base:
        _patch(monkeypatch, base)
        assert qwen_login.main() == 0

    out = capsys.readouterr().out
    assert "QR_IMAGE=" in out
    assert "配对码：ABCD-EFGH" in out
    assert "登录成功" in out
    assert not qr.exists()

    target = tmp_path / "qwen-home" / "oauth_creds.json"
    credentials = json.loads(target.read_text(encoding="utf-8"))
    assert credentials["access_token"] == "token-abc"
    assert credentials["refresh_token"] == "refresh-abc"
    assert credentials["token_type"] == "Bearer"
    assert credentials["resource_url"] == "https://resource.example"
    assert isinstance(credentials["expiry_date"], int)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # 第二次轮询必须带 code_verifier 与 device_code。
    token_body = fake.requests[-1][1]
    assert "device_code=device-1" in token_body
    assert "code_verifier=" in token_body


def test_main_reports_access_denied(tmp_path, monkeypatch, capsys):
    fake = _FakeQwen(
        tokens=[(400, json.dumps({"error": "access_denied", "error_description": "no"}))]
    )
    monkeypatch.setenv("QWEN_HOME", str(tmp_path / "qwen-home"))
    monkeypatch.setattr(qwen_login, "render_qr", lambda _url: None)

    with fake.server() as base:
        _patch(monkeypatch, base)
        assert qwen_login.main() == 1

    out = capsys.readouterr().out
    assert "授权被拒绝" in out
    assert not (tmp_path / "qwen-home" / "oauth_creds.json").exists()


def test_main_reports_waf_html_instead_of_crashing(tmp_path, monkeypatch, capsys):
    """token 端点被 WAF 拦成 HTML 405 时，要给出可读的 HTTP 状态而不是堆栈。"""
    fake = _FakeQwen(tokens=[(405, "<html><title>405</title></html>")])
    monkeypatch.setenv("QWEN_HOME", str(tmp_path / "qwen-home"))
    monkeypatch.setattr(qwen_login, "render_qr", lambda _url: None)

    with fake.server() as base:
        _patch(monkeypatch, base)
        assert qwen_login.main() == 1

    out = capsys.readouterr().out
    assert "HTTP 405" in out


def test_device_code_response_missing_fields_is_rejected(tmp_path, monkeypatch):
    fake = _FakeQwen(device={"user_code": "ONLY-CODE"}, tokens=[])
    monkeypatch.setenv("QWEN_HOME", str(tmp_path / "qwen-home"))

    with fake.server() as base:
        _patch(monkeypatch, base)
        try:
            qwen_login.request_device_code("verifier")
        except RuntimeError as exc:
            assert "device_code" in str(exc)
        else:  # pragma: no cover - 失败分支
            raise AssertionError("缺少 device_code 时必须失败")
