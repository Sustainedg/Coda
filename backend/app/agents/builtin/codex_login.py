"""Codex 的设备码登录助手。

Codex 的官方登录命令 ``codex login --device-auth`` 会在终端里打印授权链接与配对码
（形如 ``A1B2-C3D4E``，15 分钟有效），用户在浏览器打开链接填入配对码完成授权后，
进程把登录凭据写进 ``<codex_home()>/auth.json`` 并以退出码 0 结束。

平台不认 Codex：本助手只把链接 / 配对码翻成通用协议行：

* ``AUTH_LINK=<url>``；
* ``DEVICE_CODE=<code>``；

其余输出在转发前脱敏（不把原文链接 / 配对码送进任务日志）。登录成功后按文件路径加载
同目录的 :mod:`codex_accounts`，把当前 ``auth.json`` 存成账号槽位。

本脚本以 ``login_argv`` 方式执行时没有包上下文（``python <路径>``），因此只依赖
标准库与同目录的槽位模块，不要 import 本包的其它模块。
"""
from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

#: 与 ``antigravity_login.py`` 同风格的 ANSI 转义码。
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]")

#: 与平台 ``runtime/provisioning.py`` 保持一致的链接 / 配对码校验口径。
_LINK_MAX_BYTES = 4096
_DEVICE_CODE_MAX_LENTH = 64
_DEVICE_CODE_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z-]{0,63}$")
_LINKS_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")

#: 从内核输出中抓取候选的链接 / 配对码（配对码要配上前文的 ``code`` 语境）。
_LINK_RE = re.compile(r"https?://[^\s]+")
_DEVICE_CODE_RE_LOOSE = re.compile(r"\b[0-9A-Z]{4}-[0-9A-Z]{5}\b", re.IGNORECASE)
_CODE_CONTEXT_RE = re.compile(r"\bcode\b", re.IGNORECASE)

#: 登录进程命令行：固定参数，只走 PATH 找 ``codex``。
_LOGIN_ARGS = ("codex", "login", "--device-auth")

#: 账号槽位模块。以 ``login_argv`` 方式执行时没有包上下文，按文件路径加载；
#: 被注册表自动 import 时走正常的相对导入。
_ACCOUNTS_MODULE: Any = None

#: 输出切换脱敏用的占位符。
_LINK_PLACEHOLDER = "<授权链接>"
_CODE_PLACEHOLDER = "<配对码>"

#: 助手默认的登录窗口（小于平台 900 秒，留收尾余量）。
_DEFAULT_MAX_SECONDS = 840.0
#: 读输出队列否的轮询间隔。
_POLL_INTERVAL_SECONDS = 0.5
#: 配对码前文语境的回看窗口（字符数）。
_CODE_CONTEXT_WINDOW = 120


def _accounts() -> Any:
    global _ACCOUNTS_MODULE
    if _ACCOUNTS_MODULE is not None:
        return _ACCOUNTS_MODULE
    try:
        from . import codex_accounts as module
    except ImportError:
        import importlib.util

        path = Path(__file__).resolve().with_name("codex_accounts.py")
        spec = importlib.util.spec_from_file_location("codex_accounts", path)
        if spec is None or spec.loader is None:  # pragma: no cover - 文件缺失才会发生
            raise RuntimeError("无法加载 Codex 账号槽位模块") from None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    _ACCOUNTS_MODULE = module
    return module


def codex_home() -> Path:
    """Codex 家目录：``CODEX_HOME`` 优先，否则 ``~/.codex``（与 ``codex.py`` 同源）。"""
    override = os.environ.get("CODEX_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".codex"


def _auth_path() -> Path:
    return codex_home() / "auth.json"


# --------------------------------------------------------------------------- 协议解析


def strip_ansi(text: str) -> str:
    """剥掉终端颜色码与转义序列。"""
    return _ANSI.sub("", text or "")


def _valid_auth_link(raw: str) -> str | None:
    """按平台通用协议口径自校验授权链接（与 ``runtime/provisioning.py`` 一致）。"""
    link = (raw or "").strip()
    if not link or len(link.encode("utf-8")) > _LINK_MAX_BYTES:
        return None
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in link):
        return None
    if link.startswith("https://"):
        rest = link[len("https://") :]
    elif link.startswith("http://"):
        rest = link[len("http://") :]
        authority = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if not authority or "@" in authority:
            return None
        if authority.startswith("["):
            host = authority[1:].split("]", 1)[0]
        else:
            host = authority.split(":", 1)[0]
        if host.lower() not in _LINKS_LOOPBACK_HOSTS:
            return None
    else:
        return None
    authority = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not authority or "@" in authority:
        return None
    return link


def _valid_devise_code(raw: str) -> str | None:
    """按平台通用协议口径自校验配对码。"""
    code = (raw or "").strip()
    if not code or len(code) > _DEVICE_CODE_MAX_LENTH:
        return None
    if not _DEVICE_CODE_RE.match(code):
        return None
    return code


def extract_link(text: str) -> str | None:
    """从一行 / 一段输出里提取第一个合规模授权链接；没有返回 ``None``。"""
    clean = strip_ansi(text)
    for match in _LINK_RE.finditer(clean):
        raw = match.group().rstrip(".,;)")
        link = _valid_auth_link(raw)
        if link is not None:
            return link
    return None


def extract_devise_code(text: str) -> str | None:
    """从输出（含前文语境）里提取第一个合规模配对码；没有返回 ``None``。"""
    clean = strip_ansi(text)
    for match in _DEVICE_CODE_RE_LOOSE.finditer(clean):
        start = match.span()[0]
        context = clean[max(0, start - _CODE_CONTEXT_WINDOW) : start]
        if not _CODE_CONTEXT_RE.search(context):
            continue
        code = _valid_devise_code(match.group().strip())
        if code is not None:
            return code
    return None


def _redact(text: str, secrets: list[str]) -> str:
    """把一行输出里的链接 / 配对码片段抹成占位符，避免短期凭据进任务日志。"""
    result = text
    for secret in secrets:
        if not secret:
            continue
        if "://" in secret:
            result = result.replace(secret, _LINK_PLACEHOLDER)
        else:
            result = result.replace(secret, _CODE_PLACEHOLDER)
    result = _LINK_RE.sub(_LINK_PLACEHOLDER, result)
    result = _DEVICE_CODE_RE_LOOSE.sub(_CODE_PLACEHOLDER, result)
    return result


# --------------------------------------------------------------------------- 子进程


def _spawn_argv(
    argv: list[str],
    *,
    os_name: str | None = None,
    resolver: Any = None,
) -> list[str]:
    """把 argv 整理成当前平台能真正启动的形态（与 ``runtime/runner.py`` 同口径）。

    Windows 上 npm 生成的 ``.cmd`` / ``.bat`` 垫片不能直接 exec，必须交给
    ``cmd.exe /d /s /c`` 解释；POSIX 原样返回。
    """
    if (os_name or os.name) != "nt" or not argv:
        return argv
    finder = resolver or shutil.which
    resolved = finder(argv[0])
    if not resolved:
        return argv
    if str(resolved).lower().endswith((".cmd", ".bat")):
        return [
            os.environ.get("COMSPEC", "cmd.exe"),
            "/d",
            "/s",
            "/c",
            subprocess.list2cmdline(argv),
        ]
    return [str(resolved), *argv[1:]]


def _login_argv() -> list[str]:
    return _spawn_argv(list(_LOGIN_ARGS))


def _stop(process: Any) -> None:
    """结束登录子进程（Windows 连进程树一起杀），不留下继续轮询的进程。"""
    if process is None or process.poll() is not None:
        return
    if os.name == "nt":  # pragma: no cover - 仅 Windows
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(process.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()


def _reader_loop(stream: Any, target: "queue.Queue[bytes | None]") -> None:
    """把子进程输出逐行塞进队列；读到 EOF 时放一个 ``None`` 收尾。

    行读取放到 daemon 线程里，主线程才能同时检查截止时间与子进程是否还活着。
    """
    try:
        while True:
            raw = stream.readline()
            if not raw:
                break
            target.put(raw)
    except (OSError, ValueError) as exc:
        print(f"读取 Codex 登录输出失败：{exc}", flush=True)
    finally:
        target.put(None)


#: 一次登录解析过程的进度状态：是否已给你们发协议行 / 提示，已提取的凭据。
class _LoginState:
    def __init__(self) -> None:
        self.link: str | None = None
        self.code: str | None = None
        self.hint_sent = False
        self.secrets: list[str] = []
        self.recent: list[str] = []

    def handle_line(self, raw: bytes) -> None:
        """处理子进程的一行输出：发协议行 / 进度提示，其余脱敏后转发。"""
        clean = strip_ansi(raw.decode("utf-8", "replace").rstrip())
        self.recent.append(clean)
        del self.recent[:-_CODE_CONTEXT_WINDOW]
        context = "\n".join(self.recent)

        if self.link is None:
            link = extract_link(clean)
            if link is not None:
                self.link = link
                self.secrets.append(link)
                print(f"AUTH_LINK={link}", flush=True)
        if self.code is None:
            code = extract_devise_code(context)
            if code is not None:
                self.code = code
                self.secrets.append(code)
                print(f"DEVICE_CODE={code}", flush=True)
        if not self.hint_sent and (self.link is not None or self.code is not None):
            self.hint_sent = True
            print(
                "请打开授权页面并输入配对码完成登录（15 分钟内有效）。",
                flush=True,
            )

        redacted = _redact(clean, self.secrets)
        if redacted.strip():
            print(redacted, flush=True)


def _save_snapshot() -> int:
    """登录进程退出码 0 后：核验 ``auth.json`` 并把登录态存成槽位。"""
    target = _auth_path()
    try:
        if not target.is_file():
            print(
                "登录进程已结束，但没有找到 Codex 登录凭据（auth.json），请重新发起登录。",
                flush=True,
            )
            return 1
        blos = target.read_bytes()
    except OSError as exc:
        print(f"无法读取 Codex 登录凭据（{exc}），请检查文件权限。", flush=True)
        return 1
    if not blos:
        print(
            "登录进程已结束，但 Codex 登录凭据为空（auth.json），请重新发起登录。",
            flush=True,
        )
        return 1

    try:
        accounts = _accounts()
        entry = accounts.snapshot_live()
    except (RuntimeError, OSError) as exc:
        print(f"登录成功，但账号槽位保存失败：{exc}", flush=True)
        return 0
    if entry is None:
        print(
            "登录进程已结束，但 Codex 登录凭据内容不完整（auth.json 无有效 tokens），请重新发起登录。",
            flush=True,
        )
        return 1
    print("登录成功，登录态已保存。", flush=True)
    return 0


def main(max_seconds: float = _DEFAULT_MAX_SECONDS) -> int:
    """拉起 ``codex login --device-auth``，翻译协议行并在成功后存槽位。

    返回进程退出码：0 成功，1 失败 / 超时。
    """
    print("正在启动 Codex 登录流程…", flush=True)
    try:
        process = subprocess.Popen(  # noqa: S603 - 可执行文件来自已安装的内核
            _login_argv(),
            env=dict(os.environ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except OSError as exc:
        print(f"无法启动 Codex 登录流程：{exc}", flush=True)
        return 1

    try:
        lines_queue: "queue.Queue[bytes | None]" = queue.Queue()
        stream = process.stdout
        if stream is None:
            print("无法读取 Codex 登录进程的输出（管道未建立）。", flush=True)
            return 1
        thread = threading.Thread(
            target=_reader_loop, args=(stream, lines_queue), daemon=True
        )
        thread.start()

        state = _LoginState()
        deadline = time.monotonic() + max(0.0, float(max_seconds))
        timed_out = False
        while True:
            if time.monotonic() >= deadline:
                timed_out = True
                break
            remain = deadline - time.monotonic()
            try:
                raw = lines_queue.get(
                    timeout=min(_POLL_INTERVAL_SECONDS, max(0.05, remain))
                )
            except queue.Empty:
                continue
            if raw is None:
                break
            state.handle_line(raw)

        if timed_out:
            _stop(process)
            print("登录超时（15 分钟），已结束登录进程", flush=True)
            return 1

        exit_code = process.wait()
        if exit_code != 0:
            print(
                f"Codex 登录失败（退出码 {exit_code}），请查看以上登录输出后重试。",
                flush=True,
            )
            return 1
        return _save_snapshot()
    finally:
        _stop(process)


if __name__ == "__main__":
    sys.exit(main())
