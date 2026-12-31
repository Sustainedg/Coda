"""Google Antigravity CLI 的双向登录助手（OAuth 授权码模式 + 多账号槽位存档）。

``agy`` v1.6+ 原生提供 ``agy login --no-browser`` 子命令：无需伪终端（跨平台，
Windows / Linux / macOS 均可用），直接打印 Google OAuth 授权链接并从 stdin 读入
授权码或完整回调 URL。配合环境变量 ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1``，内核会
绕开系统密钥环，把凭据直接落盘到指定主目录的 ``~/.gemini/antigravity-cli/`` 下。

为了支持多账号（新增第 2 / 3 / N 个 Google 账号时不被本机已有登录态拦截），本助手把
登录过程放在**全新的临时隔离主目录**中执行：

1. **先探一次网络**：直连 / 代理都连不上 Google 的 token 端点时直接报错退出 ——
   授权码是一次性的，让用户白扫码再失败是最糟糕的体验；
2. 优先在隔离临时 HOME 下启动 ``agy login --no-browser``（旧版本不支持该子命令时，
   在 POSIX 平台自动回落到 ``ANTIGRAVITY_REMOTE_OOB_AUTH=1`` + 伪终端的 OOB 流程）；
3. 抓到授权链接后同时输出 ``AUTH_LINK=<url>`` 与 ``QR_IMAGE=<路径>``（若装了 ``segno``）；
4. 打印 ``INPUT_PROMPT=<提示>`` 声明「需要用户把授权码（或完整回调链接）贴回来」；
5. 从 **stdin** 读入界面提交的授权码，写回子进程（绝不回显进任务日志）；
6. 凭据落盘后调用同目录的 :mod:`antigravity_accounts` 把临时目录里的凭据存档为新槽位，
   并同步写回本机当前实时文件凭据；
7. 失败若是**网络问题**（token 交换时 EOF / 超时），自动重跑一轮。

注意：本脚本以 ``login_argv`` 方式执行时没有包上下文（``python <路径>``），
因此只依赖标准库、同目录的槽位模块与可选的 ``segno``，不要 import 本包的其它模块；
且顶层不得 import POSIX-only 的 ``pty`` / ``termios``（Windows 后端启动会失败）。
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

#: 授权等待窗口（新版本 ``agy login --no-browser`` 窗口更宽裕，旧版 OOB 约 60 秒）。
_AUTH_TIMEOUT_SECONDS = 300.0
#: 旧版 OOB 授权窗口。
_LEGACY_AUTH_TIMEOUT_SECONDS = 75.0
#: 等授权链接打印出来的上限（冷启动要加载配置）。
_URL_WAIT_SECONDS = 60.0
#: 提交授权码后等凭据落盘的上限。
_SUCCESS_WAIT_SECONDS = 60.0
#: 轮询输出 / 凭据的间隔。
_POLL_INTERVAL_SECONDS = 0.5
#: 网络类失败自动重跑一轮的上限（含首次）。授权码烧掉后只能重扫，
#: 但「Google 端点抽风一次就整轮作废」对用户太不友好，补一次很便宜。
_MAX_LOGIN_ATTEMPTS = 2

#: 登录前探测的 token 端点。授权码是**一次性**的，网络不通时必须挡在扫码之前。
_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
_PROBE_TIMEOUT_SECONDS = 8.0
#: 代理对 Google 域名的握手本身就会偶发 EOF / 超时，多试几次再下结论，
#: 别把「抖了一下」误判成「网络不通」。
_PROBE_ATTEMPTS = 3
#: 探测失败后的间隔：代理故障常常是一两秒的「连坐」，立刻重试没意义。
_PROBE_RETRY_DELAY_SECONDS = 1.0

#: 标准的代理环境变量（``agy`` 是 Go 程序，只认这几个名字）。
_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
#: 部署侧的「安装期代理」。手工在容器里执行登录助手时，环境里往往只有它。
_DEPLOY_PROXY_ENV = "CODA_INSTALL_PROXY"

#: 授权链接（Antigravity 用 Google 的 OAuth 授权端点）。
_AUTH_URL = re.compile(r"https://accounts\.google\.com/o/oauth2/\S+")

#: 需要用户输入的提示行（兼容新版 ``agy login --no-browser`` 与旧版 OOB）。
_CODE_HINT = "paste the authorization code"

#: 旧版 ``agy`` 没有 ``login --no-browser`` 时的特征输出。
_UNSUPPORTED_LOGIN_SUBCMD = re.compile(
    r"flag provided but not defined: -no-browser|unknown command.*login|unknown flag.*no-browser",
    re.IGNORECASE,
)

#: 内核把「换 token 时的网络失败」原样打在 stderr 上，据此判断要不要自动重跑一轮。
#: 注意别把 ``invalid_grant``（授权码本身的问题）算成网络失败 —— 那是重扫也救不回来的。
_NETWORK_FAILURE = re.compile(
    r"token exchange failed due to network error"
    r"|token exchange failed: Post \"https://oauth2\.googleapis\.com/token\":",
    re.IGNORECASE,
)

#: 终端控制序列：伪终端或彩色输出里会有光标 / 颜色控制码，直接回显会污染任务日志。
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]")

#: 凭据扫描：跳过的无关目录与大小上限。
_SKIP_DIRS = {
    "log",
    "crashes",
    "conversations",
    "brain",
    "cache",
    "updater",
    "builtin",
    "platform-accounts",
}
_MAX_CRED_BYTES = 512 * 1024

#: 账号槽位模块（按文件路径延迟加载，兼容独立脚本执行与包内导入）。
_ACCOUNTS_MODULE: Any = None


def _accounts() -> Any:
    global _ACCOUNTS_MODULE
    if _ACCOUNTS_MODULE is not None:
        return _ACCOUNTS_MODULE
    try:
        from . import antigravity_accounts as module
    except ImportError:
        import importlib.util

        path = Path(__file__).resolve().with_name("antigravity_accounts.py")
        spec = importlib.util.spec_from_file_location("antigravity_accounts", path)
        if spec is None or spec.loader is None:  # pragma: no cover - 文件缺失才会发生
            raise RuntimeError("无法加载 Antigravity 账号槽位模块") from None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    _ACCOUNTS_MODULE = module
    return module


def app_data_dir(home: str | Path | None = None) -> Path:
    return _accounts().app_data_dir(home)


def credentials_present(home: str | Path | None = None) -> bool:
    """指定主目录（默认真实主目录）里是否已有可用凭据文件（复用槽位模块逻辑）。"""
    return _accounts().find_live_token_file(home, include_legacy_json=True) is not None


def render_qr(url: str) -> Path | None:
    """把授权链接渲染成 PNG 二维码；``segno`` 缺失时返回 ``None``。"""
    try:
        import segno
    except ImportError:
        return None
    target = Path(tempfile.mkdtemp(prefix="antigravity-login-")) / "login-qr.png"
    try:
        segno.make(url, error="m").save(str(target), scale=8, border=3)
    except Exception:  # noqa: BLE001 - 二维码是增强项，失败不能中断登录
        return None
    return target


def _stdin_reader(target: "queue.Queue[str | None]") -> None:
    """把 stdin 的每一行都塞进队列；读到 EOF 时放一个 ``None`` 收尾。"""
    while True:
        try:
            line = sys.stdin.readline()
        except (OSError, ValueError) as exc:
            print(f"读取授权码输入失败：{exc}，请重新发起登录。", flush=True)
            target.put(None)
            return
        if not line:
            target.put(None)
            return
        target.put(line)


def _child_output_reader(stream: Any, target: "queue.Queue[str | None]") -> None:
    """按块读取子进程输出送入队列，支持无换行的交互式提示；EOF 时放 ``None`` 收尾。"""
    read1 = getattr(stream, "read1", None)
    try:
        while True:
            raw = read1(4096) if callable(read1) else stream.read(1024)
            if not raw:
                break
            text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            target.put(text)
    except (OSError, ValueError):
        pass
    finally:
        target.put(None)


def _wait_for_code(
    target: "queue.Queue[str | None]", proc: "subprocess.Popen[Any]", timeout: float
) -> str:
    """等用户提交授权码，最多 ``timeout`` 秒；内核先退出就立刻返回空串。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            pending = target.get(timeout=_POLL_INTERVAL_SECONDS)
        except queue.Empty:
            if proc.poll() is not None:
                return ""
            continue
        if pending is None:
            return ""
        code = pending.strip()
        if code:
            return code
    return ""


def _mask_proxy(url: str) -> str:
    """代理地址去掉账号口令：登录日志会进任务日志与 SSE，凭据不能跟着跑。"""
    try:
        parts = urllib.parse.urlsplit(url if "://" in url else f"http://{url}")
    except ValueError:
        return "（地址无法解析）"
    scheme = parts.scheme or "http"
    host = parts.hostname or ""
    return f"{scheme}://{host}:{parts.port}" if parts.port else f"{scheme}://{host}"


def _effective_env() -> dict[str, str]:
    """本次登录用的基础环境：没有标准代理变量时，沿用部署侧注入的安装期代理。"""
    env = dict(os.environ)
    if any(env.get(key) for key in _PROXY_ENV_KEYS):
        return env
    proxy = (env.get(_DEPLOY_PROXY_ENV) or "").strip()
    if proxy:
        for key in _PROXY_ENV_KEYS:
            env[key] = proxy
    return env


def _proxy_of(env: dict[str, str]) -> str | None:
    """环境里生效的代理地址；没配返回 ``None``。"""
    for key in _PROXY_ENV_KEYS:
        value = (env.get(key) or "").strip()
        if value:
            return value
    return None


def _isolated_login_env(base: dict[str, str], temp_home: Path, *, legacy_oob: bool = False) -> dict[str, str]:
    """构造隔离登录子进程的环境变量：强制文件存储 + 隔离临时主目录。"""
    env = dict(base)
    env["HOME"] = str(temp_home)
    env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
    env["NO_COLOR"] = "1"
    env.pop("CI", None)
    if sys.platform == "win32":
        local_app_data = temp_home / "AppData" / "Local"
        roaming_app_data = temp_home / "AppData" / "Roaming"
        local_app_data.mkdir(parents=True, exist_ok=True)
        roaming_app_data.mkdir(parents=True, exist_ok=True)
        env["USERPROFILE"] = str(temp_home)
        env["LOCALAPPDATA"] = str(local_app_data)
        env["APPDATA"] = str(roaming_app_data)
    if legacy_oob:
        env["ANTIGRAVITY_REMOTE_OOB_AUTH"] = "1"
        env["TERM"] = "xterm-256color"
    return env


def _child_env(base: dict[str, str]) -> dict[str, str]:
    """保留给旧 OOB 路径与单测的环境构造器。"""
    env = dict(base)
    env["ANTIGRAVITY_REMOTE_OOB_AUTH"] = "1"
    env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
    env["TERM"] = "xterm-256color"
    env["NO_COLOR"] = "1"
    env.pop("CI", None)
    return env


def _token_endpoint_opener(env: dict[str, str]) -> "urllib.request.OpenerDirector":
    """按给定环境构造 opener：代理从 ``env`` 取，不去读全局 ``os.environ``。"""
    proxy = _proxy_of(env)
    handler = (
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        if proxy
        else urllib.request.ProxyHandler({})
    )
    return urllib.request.build_opener(handler)


def _probe_token_endpoint(env: dict[str, str]) -> str | None:
    """扫码之前先探一次 Google 的 token 端点：通了返回 ``None``，否则返回可读原因。"""
    opener = _token_endpoint_opener(env)
    last = "未知网络错误"
    for _ in range(_PROBE_ATTEMPTS):
        request = urllib.request.Request(
            _TOKEN_ENDPOINT,
            data=b"",
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with opener.open(request, timeout=_PROBE_TIMEOUT_SECONDS) as response:
                response.read(1)
            return None
        except urllib.error.HTTPError:
            return None
        except Exception as exc:  # noqa: BLE001 - 探测失败只用于提示，不往外抛
            last = str(exc) or type(exc).__name__
            time.sleep(_PROBE_RETRY_DELAY_SECONDS)
    return last


def _find_agy_executable() -> str | None:
    exe = shutil.which("agy")
    if exe:
        return exe
    candidates: list[Path] = [Path.home() / ".local" / "bin" / "agy"]
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.insert(0, Path(local_app_data) / "agy" / "bin" / "agy.exe")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _save_slot_from_temp_home(temp_home: Path) -> int:
    """把临时隔离 HOME 里刚落盘的凭据存档为平台槽位。

    **不直接改写本机当前实时登录态**（``sync_live=False``）：切换账号必须统一走
    框架的账号占用保护机制，避免在另一个账号运行期间产生冲突切号。
    """
    try:
        accounts = _accounts()
        entry = accounts.snapshot_from_dir(temp_home, sync_live=False)
    except (RuntimeError, OSError) as exc:
        print(f"登录已完成，但保存账号槽位失败：{exc}", flush=True)
        return 1
    if entry is None:
        print("登录进程已结束，但没有在隔离目录里检测到有效凭据文件。", flush=True)
        return 1
    slot_id = str(entry.get("id") or "").strip()
    label = entry.get("label") or slot_id
    if slot_id:
        print(f"SAVED_ACCOUNT={slot_id}", flush=True)
    print(f"登录成功，已保存账号槽位：{label}（如需设为当前账号，请在「内核管理」中切换）。", flush=True)
    return 0


def _stop_proc(proc: "subprocess.Popen[Any]") -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":  # pragma: no cover - 仅 Windows
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except OSError:
            pass


def _redact_line(line: str, secrets: list[str]) -> str:
    result = line
    for secret in secrets:
        if secret and secret in result:
            result = result.replace(secret, "***")
    return result


def _run_cli_login_once(
    exe: str, base_env: dict[str, str], code_queue: "queue.Queue[str | None]"
) -> tuple[int, bool, bool]:
    """首选跨平台路径：在隔离临时 HOME 下跑 ``agy login --no-browser``。

    返回 ``(退出码, 是否网络类失败, 是否需要回落旧版 OOB)``。
    """
    print("正在启动 Antigravity 登录流程（隔离槽位模式）…", flush=True)
    with tempfile.TemporaryDirectory(
        prefix="antigravity-login-home-", ignore_cleanup_errors=True
    ) as tmp:
        temp_home = Path(tmp)
        exec_env = _isolated_login_env(base_env, temp_home, legacy_oob=False)
        try:
            proc = subprocess.Popen(  # noqa: S603 - 可执行文件来自已安装的内核
                [exe, "login", "--no-browser"],
                env=exec_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        except OSError as exc:
            print(f"无法启动 Antigravity CLI：{exc}", flush=True)
            return 1, False, False

        out_queue: "queue.Queue[str | None]" = queue.Queue()
        assert proc.stdout is not None
        threading.Thread(
            target=_child_output_reader, args=(proc.stdout, out_queue), daemon=True
        ).start()

        buffer = ""
        url_sent = False
        code_sent = False
        network_failed = False
        unsupported_subcmd = False
        qr_target: Path | None = None
        secrets: list[str] = []
        exit_code = 1

        def _consume_line(raw_line: str) -> list[str]:
            clean = _ANSI.sub("", raw_line).rstrip("\r\n")
            return [clean] if clean.strip() else []

        def _next_lines(chunk: str | None) -> list[str]:
            nonlocal buffer
            if chunk is None:
                lines = _consume_line(buffer) if buffer else []
                buffer = ""
                return lines
            buffer += chunk.replace("\r\n", "\n").replace("\r", "\n")
            lines: list[str] = []
            while "\n" in buffer:
                part, buffer = buffer.split("\n", 1)
                lines.extend(_consume_line(part))
            # 交互式提示可能不带换行符：提前冲刷，避免与等待授权码互相阻塞。
            if buffer and _CODE_HINT in buffer.lower():
                lines.extend(_consume_line(buffer))
                buffer = ""
            return lines

        def _handle_line(clean: str) -> tuple[bool, bool]:
            """处理单行输出，返回 ``(是否已发送授权码, 是否需要中止)``。"""
            nonlocal unsupported_subcmd, network_failed, url_sent, qr_target, code_sent, deadline
            if _UNSUPPORTED_LOGIN_SUBCMD.search(clean):
                unsupported_subcmd = True
            if _NETWORK_FAILURE.search(clean):
                network_failed = True

            match = _AUTH_URL.search(clean) if not url_sent else None
            if match:
                url = match.group(0).rstrip(".,)")
                secrets.append(url)
                print(f"AUTH_LINK={url}", flush=True)
                qr_target = render_qr(url)
                if qr_target is not None:
                    print(f"QR_IMAGE={qr_target}", flush=True)
                url_sent = True
            else:
                print(_redact_line(clean, secrets), flush=True)

            if url_sent and not code_sent and _CODE_HINT in clean.lower():
                print(
                    "INPUT_PROMPT=请把浏览器里显示的授权码（或完整回调链接）粘贴到这里",
                    flush=True,
                )
                code = _wait_for_code(code_queue, proc, _AUTH_TIMEOUT_SECONDS)
                if not code:
                    if proc.poll() is not None:
                        print("登录进程已退出，登录中止；请重新发起登录。", flush=True)
                    else:
                        print("没有收到授权码，登录中止。", flush=True)
                    return False, True
                secrets.append(code)
                try:
                    assert proc.stdin is not None
                    proc.stdin.write((code + "\n").encode("utf-8"))
                    proc.stdin.flush()
                except OSError as exc:
                    print(f"无法把授权码写回内核：{exc}，请重新发起登录。", flush=True)
                    return False, True
                code_sent = True
                deadline = time.monotonic() + _SUCCESS_WAIT_SECONDS
                return True, False
            return False, False

        try:
            deadline = time.monotonic() + _URL_WAIT_SECONDS
            eof = False
            while time.monotonic() < deadline:
                try:
                    chunk = out_queue.get(timeout=_POLL_INTERVAL_SECONDS)
                except queue.Empty:
                    if proc.poll() is not None and eof:
                        break
                    continue

                if chunk is None:
                    for clean in _next_lines(None):
                        _, abort = _handle_line(clean)
                        if abort:
                            return 1, False, False
                    eof = True
                    break

                for clean in _next_lines(chunk):
                    _, abort = _handle_line(clean)
                    if abort:
                        return 1, False, False

            # 等待进程结束并把剩余输出排空
            if proc.poll() is None:
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    _stop_proc(proc)
            while not eof:
                try:
                    chunk = out_queue.get(timeout=0.3)
                except queue.Empty:
                    for clean in _next_lines(None):
                        if _UNSUPPORTED_LOGIN_SUBCMD.search(clean):
                            unsupported_subcmd = True
                        if _NETWORK_FAILURE.search(clean):
                            network_failed = True
                        print(_redact_line(clean, secrets), flush=True)
                    break
                if chunk is None:
                    for clean in _next_lines(None):
                        if _UNSUPPORTED_LOGIN_SUBCMD.search(clean):
                            unsupported_subcmd = True
                        if _NETWORK_FAILURE.search(clean):
                            network_failed = True
                        print(_redact_line(clean, secrets), flush=True)
                    break
                for clean in _next_lines(chunk):
                    if _UNSUPPORTED_LOGIN_SUBCMD.search(clean):
                        unsupported_subcmd = True
                    if _NETWORK_FAILURE.search(clean):
                        network_failed = True
                    print(_redact_line(clean, secrets), flush=True)

            if unsupported_subcmd and not url_sent:
                return 1, False, True

            if code_sent and credentials_present(temp_home):
                exit_code = _save_slot_from_temp_home(temp_home)
            elif proc.returncode == 0 and credentials_present(temp_home):
                exit_code = _save_slot_from_temp_home(temp_home)
            else:
                if not url_sent:
                    print(
                        "等待授权链接超时：可能是内核版本变化或代理不可达"
                        "（Google 域名需要 HTTPS_PROXY）。",
                        flush=True,
                    )
                elif network_failed:
                    print(
                        "登录未完成：与 Google 换取 token 时连接被中断"
                        "（EOF / TLS 握手超时 / i/o timeout）。",
                        flush=True,
                    )
                else:
                    print(
                        "登录未完成：没有检测到凭据落盘（授权码可能无效或已超时）。",
                        flush=True,
                    )
        finally:
            _stop_proc(proc)
            if qr_target is not None:
                try:
                    qr_target.unlink()
                except OSError:
                    pass
                shutil.rmtree(qr_target.parent, ignore_errors=True)

        return exit_code, network_failed, False


def _run_once(
    exe: str, base_env: dict[str, str], code_queue: "queue.Queue[str | None]"
) -> tuple[int, bool]:
    """旧版内核回落路径（仅 POSIX）：伪终端 + ``ANTIGRAVITY_REMOTE_OOB_AUTH=1``。"""
    import pty
    import select
    import termios

    started = time.monotonic()
    print("当前内核不支持 `login --no-browser`，回落到 OOB 伪终端登录流程…", flush=True)

    with tempfile.TemporaryDirectory(
        prefix="antigravity-oob-home-", ignore_cleanup_errors=True
    ) as tmp:
        temp_home = Path(tmp)
        exec_env = _isolated_login_env(base_env, temp_home, legacy_oob=True)

        master: int | None = None
        slave: int | None = None
        try:
            master, slave = pty.openpty()
            try:
                attrs = termios.tcgetattr(slave)
                attrs[3] &= ~termios.ECHO
                termios.tcsetattr(slave, termios.TCSANOW, attrs)
            except OSError as exc:
                print(f"警告：无法关闭终端回显（{exc}），将按提交内容脱敏日志。", flush=True)
            proc = subprocess.Popen(  # noqa: S603
                [exe, "-p", "hi"],
                env=exec_env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                close_fds=True,
            )
        except OSError as exc:
            print(f"无法启动 Antigravity CLI：{exc}", flush=True)
            for fd in (master, slave):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            return 1, False
        assert slave is not None
        os.close(slave)
        assert master is not None

        buffer = ""
        url_sent = False
        code_sent = False
        network_failed = False
        qr_target: Path | None = None
        exit_code = 1
        secrets: list[str] = []

        def drain_lines() -> list[str]:
            nonlocal buffer
            ready, _, _ = select.select([master], [], [], _POLL_INTERVAL_SECONDS)
            if ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    data = b""
                if data:
                    buffer += (
                        _ANSI.sub("", data.decode("utf-8", "replace"))
                        .replace("\r\n", "\n")
                        .replace("\r", "\n")
                    )
            lines: list[str] = []
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                if not line.strip():
                    continue
                lines.append(_redact_line(line, secrets))
            if buffer and _CODE_HINT in buffer.lower():
                lines.append(_redact_line(buffer, secrets))
                buffer = ""
            return lines

        try:
            deadline = started + _URL_WAIT_SECONDS
            while time.monotonic() < deadline:
                for line in drain_lines():
                    if _NETWORK_FAILURE.search(line):
                        network_failed = True
                    match = _AUTH_URL.search(line) if not url_sent else None
                    if match:
                        url = match.group(0).rstrip(".,)")
                        secrets.append(url)
                        print(f"AUTH_LINK={url}", flush=True)
                        qr_target = render_qr(url)
                        if qr_target is not None:
                            print(f"QR_IMAGE={qr_target}", flush=True)
                        url_sent = True
                    else:
                        print(line, flush=True)
                    if url_sent and not code_sent and _CODE_HINT in line.lower():
                        print(
                            "INPUT_PROMPT=请把浏览器里显示的授权码粘贴到这里（授权窗口约 60 秒）",
                            flush=True,
                        )
                        code = _wait_for_code(
                            code_queue, proc, max(1.0, _LEGACY_AUTH_TIMEOUT_SECONDS)
                        )
                        if not code:
                            if proc.poll() is not None:
                                print(
                                    "内核在授权窗口（约 60 秒）内已经退出，登录中止；"
                                    "请重新发起登录，先把浏览器打开好再扫码。",
                                    flush=True,
                                )
                            else:
                                print("没有收到授权码，登录中止。", flush=True)
                            return 1, False
                        secrets.append(code)
                        try:
                            os.write(master, (code + "\n").encode("utf-8"))
                        except OSError as exc:
                            print(
                                f"无法把授权码写回内核：{exc}。内核可能已经退出，请重新发起登录。",
                                flush=True,
                            )
                            return 1, False
                        code_sent = True
                        deadline = time.monotonic() + _SUCCESS_WAIT_SECONDS
                        break
                if code_sent and credentials_present(temp_home):
                    exit_code = _save_slot_from_temp_home(temp_home)
                    break
                if proc.poll() is not None:
                    for line in drain_lines():
                        print(line, flush=True)
                        if _NETWORK_FAILURE.search(line):
                            network_failed = True
                    if code_sent and credentials_present(temp_home):
                        exit_code = _save_slot_from_temp_home(temp_home)
                    break

            if exit_code != 0:
                if not url_sent:
                    print(
                        "等待授权链接超时：可能是内核版本变化或代理不可达"
                        "（Google 域名需要 HTTPS_PROXY）。",
                        flush=True,
                    )
                elif network_failed:
                    print(
                        "登录未完成：与 Google 换取 token 时连接被中断"
                        "（EOF / TLS 握手超时 / i/o timeout）。",
                        flush=True,
                    )
                else:
                    print(
                        "登录未完成：没有检测到凭据落盘（授权码可能无效或已超时）。",
                        flush=True,
                    )
        finally:
            try:
                os.close(master)
            except OSError:
                pass
            _stop_proc(proc)
            if qr_target is not None:
                try:
                    qr_target.unlink()
                except OSError:
                    pass
                shutil.rmtree(qr_target.parent, ignore_errors=True)

        return exit_code, network_failed


def main() -> int:
    exe = _find_agy_executable()
    if not exe:
        print("未找到命令 `agy`，请先在内核管理里安装 Antigravity CLI。", flush=True)
        return 2

    if credentials_present():
        print("检测到已有登录态，本次将在隔离环境中登录并存档为新账号槽位。", flush=True)

    env = _effective_env()
    proxy = _proxy_of(env)
    print(f"网络代理：{_mask_proxy(proxy) if proxy else '未配置'}", flush=True)

    print("正在检查 Google 授权端点是否可达…", flush=True)
    unreachable = _probe_token_endpoint(env)
    if unreachable is not None:
        print(f"无法连接 Google 授权端点：{unreachable}", flush=True)
        print(
            "请先配好代理再登录：界面「设置 · 网络代理」填好代理地址；"
            "直接在本机执行时请设置 HTTPS_PROXY / HTTP_PROXY 环境变量。",
            flush=True,
        )
        print("本次未消耗任何授权码，扫码前就中止了。", flush=True)
        return 1

    code_queue: "queue.Queue[str | None]" = queue.Queue()
    threading.Thread(target=_stdin_reader, args=(code_queue,), daemon=True).start()

    exit_code = 1
    network_failed = False
    for attempt in range(1, _MAX_LOGIN_ATTEMPTS + 1):
        if attempt > 1:
            print("网络抖动导致上一轮失败，正在重新发起授权（授权码已作废，需要重新扫码）…", flush=True)
        exit_code, network_failed, need_fallback = _run_cli_login_once(exe, env, code_queue)
        if need_fallback:
            try:
                import pty  # noqa: F401
                import termios  # noqa: F401
            except ImportError:
                print(
                    "当前 Antigravity CLI 版本过旧且 Windows 不支持伪终端回落，请先更新 `agy`。",
                    flush=True,
                )
                return 2
            exit_code, network_failed = _run_once(exe, env, code_queue)
        if exit_code == 0:
            return 0
        if not network_failed or attempt >= _MAX_LOGIN_ATTEMPTS:
            break

    if exit_code != 0 and network_failed:
        print(
            "登录失败：换 token 这一步始终连不上 oauth2.googleapis.com。"
            "请检查代理节点是否稳定（同一代理对 Google 各个域名的可用性可能不同），"
            "换一个节点后再试；授权码是一次性的，每次重试都需要重新扫码。",
            flush=True,
        )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
