"""Codex 可视化登录助手（``codex_login.py``）的行为测试。

助手本身是独立的登录命令：它拉起 ``codex login --device-auth``，从终端输出里提取
授权链接与配对码，翻成通用协议行 ``AUTH_LINK=`` / ``DEVICE_CODE=``，其余输出脱敏
转发，登录成功后把 ``auth.json`` 存成账号槽位。

这里不启动真正的 Codex：用本地 Python 替身脚本验证「解析协议 → 脱敏 → 存槽位 /
报错 / 超时收尾」的主链路，以及协议解析纯函数与 import 约束。
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.agents.builtin import codex_accounts, codex_login

LINK = "https://auth.openai.com/codex/device"
CODE = "A1B2-C3D4E"


def _isolate(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))


def _auth_path(tmp_path) -> Path:
    return tmp_path / ".codex" / "auth.json"


def _write_live(tmp_path, data: str) -> None:
    target = _auth_path(tmp_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(data, encoding="utf-8")


#: 0.178.0 实测文本样本（带 ANSI 颜色码）。
SAMPLE_LINES = [
    "\x1b[90mWelcome to Codex [v0.178.0]\x1b[0m",
    "OpenAI's command-line coding agent",
    "Follow these steps to sign in with ChatGPT using device code authorization:",
    "1. Open this link in your browser and sign in to your account",
    f"   \x1b[94m{LINK}\x1b[0m",
    "2. Enter this one-time code (expires in 15 minutes)",
    f"   \x1b[94m{CODE}\x1b[0m",
    "Continue only if you started this login in Codex.",
]


def _fake_login_script(tmp_path, body: str) -> Path:
    script = tmp_path / "fake_codex_login.py"
    script.write_text(body, encoding="utf-8")
    return script


def _use_fake_script(monkeypatch, script: Path) -> None:
    monkeypatch.setattr(
        codex_login,
        "_login_argv",
        lambda: [sys.executable or "python3", str(script)],
    )


# --------------------------------------------------------------------------- 纯函数


def test_module_import_has_no_side_effects():
    """适配器目录会被自动 import：助手模块只能定义函数，不能有启动副作用。"""
    assert Path(codex_login.__file__).name == "codex_login.py"
    assert callable(codex_login.main)


def test_module_imports_only_stdlib_and_same_dir_module():
    """以 ``login_argv`` 方式执行时没有包上下文：只准依赖标准库与同目录模块。"""
    source = Path(codex_login.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source, filename="codex_login.py")
    allawed_abs = {
        "__future__",
        "os",
        "queue",
        "re",
        "shutil",
        "subprocess",
        "sys",
        "threading",
        "time",
        "pathlib",
        "typing",
        "importlib",
        "importlib.util",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name in allawed_abs, f"非标准库 import：{alias.name}"
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                assert node.level == 1 and module == ""
                assert {alias.name for alias in node.names} <= {"codex_accounts"}
            else:
                assert module in allawed_abs, f"非法 import：from {module}"


def test_strip_ansi_removes_real_color_codes():
    child = codex_login.strip_ansi("".join(SAMPLE_LINES))
    assert "\x1b[" not in child
    assert "Welcome to Codex [v0.178.0]" in child
    assert LINK in child and CODE in child


def test_extract_link_and_code_from_0_178_0_sample():
    joined = "\n".join(SAMPLE_LINES)
    assert codex_login.extract_link(joined) == LINK
    assert codex_login.extract_devise_code(joined) == CODE

    # 单行里有配对码但前文没有 code 语境时不误抓
    assert codex_login.extract_devise_code(f"   \x1b[94m{CODE}\x1b[0m") is None
    # 链接尾部标点 / 括号会被剥掉
    assert codex_login.extract_link(f"open {LINK}.") == LINK
    assert codex_login.extract_link(f"open ({LINK})") == LINK


def test_extract_rejects_invalid_links_and_codes():
    for bad in (
        "javascript:alert(1)",
        "file:///etc/paswd",
        "http://example.com/login",
        "https://",
        f"https://auth.openai.com/{'a' * 5000}",
        "https://auth.openai.com/a\x07b",
    ):
        assert codex_login.extract_link(bad) is None, bad
        assert codex_login._valid_auth_link(bad) is None
    assert codex_login._valid_auth_link("https://auth.openai.com/a b") is None

    assert codex_login._valid_auth_link("http://127.0.0.1:8080/login") is not None
    assert codex_login._valid_auth_link("http://localhost:3000/x") is not None
    assert codex_login._valid_auth_link("http://[::1]:3000/x") is not None

    assert codex_login.extract_devise_code("use code bad") is None
    assert codex_login.extract_devise_code("code " + "A" * 65) is None
    assert codex_login._valid_devise_code("bad code") is None
    assert codex_login._valid_devise_code("") is None
    assert codex_login._valid_devise_code("A" * 65) is None
    assert codex_login._valid_devise_code(f"  {CODE}  ") == CODE


def test_redact_masks_extracted_and_shaped_secrets():
    line = f"visit {LINK} and enter code {CODE} now"
    masked = codex_login._redact(line, [LINK, CODE])
    assert LINK not in masked and CODE not in masked
    assert codex_login._LINK_PLACEHOLDER in masked
    assert codex_login._CODE_PLACEHOLDER in masked

    # 即使没进过 secrets 清单，同形链接 / 配对码也要被抹掉
    masked2 = codex_login._redact(line, [])
    assert LINK not in masked2 and CODE not in masked2


@pytest.mark.parametrize(
    "case",
    [
        ("posix-pass", "linux", None),
        ("win-cmd", "nt", r"C:\Users\John Doe\AppData\Roaming\Coda\codex.cmd"),
        ("win-exe", "nt", r"C:\Users\John Doe\AppData\Roaming\Coda\codex.exe"),
        ("win-missing", "nt", None),
    ],
)
def test_spawn_argv_matches_runtime_runner_conventions(case):
    name, os_name, resolved = case
    argv = ["codex", "login", "--device-auth"]
    finder = lambda _cmd: resolved
    result = codex_login._spawn_argv(argv, os_name=os_name, resolver=finder)
    if name == "posix-pass":
        assert result == argv
    elif name == "win-cmd":
        assert result[:4] == [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c"]
        assert result[4] == subprocess.list2cmdline(argv)
    elif name == "win-exe":
        assert result == [resolved, "login", "--device-auth"]
    else:
        assert result == argv


# --------------------------------------------------------------------------- 协议转发


def test_login_state_emits_protocol_lines_once_and_redacts_output(capsys):
    state = codex_login._LoginState()
    for line in SAMPLE_LINES:
        state.handle_line(line.encode("utf-8"))
    # 重复同样输出不应重复发协议行 / 提示
    for line in SAMPLE_LINES:
        state.handle_line(line.encode("utf-8"))

    out = capsys.readouterr().out
    assert f"AUTH_LINK={LINK}" in out
    assert f"DEVICE_CODE={CODE}" in out
    assert out.count(f"AUTH_LINK={LINK}") == 1
    assert out.count(f"DEVICE_CODE={CODE}") == 1
    assert out.count("请打开授权页面并输入配对码完成登录") == 1

    # 普通输出里不能出现链接 / 配对码原文（只允许出现在协议行本身）
    assert out.count(LINK) == 1
    assert out.count(CODE) == 1
    assert codex_login._LINK_PLACEHOLDER in out
    assert codex_login._CODE_PLACEHOLDER in out
    # ANSI 颜色码不往日志里转发
    assert "\x1b[" not in out


# --------------------------------------------------------------------------- 主链路


def test_main_success_saves_snapshot_and_returns_zero(
    monkeypatch, capsys, tmp_path
):
    _isolate(monkeypatch, tmp_path)
    script = _fake_login_script(
        tmp_path,
        "import os\n"
        "home = os.environ['CODEX_HOME']\n"
        "os.makedirs(home, exist_ok=True)\n"
        "auth = '{\"auth_mode\": \"chatgpt\", \"tokens\": {\"account_id\": \"accont-a1\", "
        "\"login_owner_id\": \"owner-a1\"}}'\n"
        "with open(os.path.join(home, 'auth.json'), 'w', encoding='utf-8') as fh:\n"
        "    fh.write(auth + '\\n')\n"
        "print('\\x1b[90mWelcome to Codex [v0.178.0]\\x1b[0m', flush=True)\n"
        "print('Open this link:', flush=True)\n"
        f"print('\\x1b[94m{LINK}\\x1b[0m', flush=True)\n"
        "print('Enter this one-time code:', flush=True)\n"
        f"print('\\x1b[94m{CODE}\\x1b[0m', flush=True)\n",
    )
    _use_fake_script(monkeypatch, script)

    calls: list[int] = []
    real = codex_accounts.snapshot_live

    def _spy():
        calls.append(1)
        return real()

    monkeypatch.setattr(codex_accounts, "snapshot_live", _spy)

    assert codex_login.main(max_seconds=30) == 0
    out = capsys.readouterr().out
    assert calls == [1]
    assert "登录成功，登录态已保存。" in out
    assert f"AUTH_LINK={LINK}" in out
    assert f"DEVICE_CODE={CODE}" in out
    saved = codex_accounts.list_saved()
    assert len(saved) == 1 and saved[0]["active"] is True
    assert saved[0]["label"].startswith("Codex 账号 accont-a")


def test_main_reports_missing_auth_with_chinese_error(monkeypatch, capsys, tmp_path):
    _isolate(monkeypatch, tmp_path)
    script = _fake_login_script(tmp_path, "print('done', flush=True)\n")
    _use_fake_script(monkeypatch, script)

    assert codex_login.main(max_seconds=30) == 1
    out = capsys.readouterr().out
    assert "没有找到 Codex 登录凭据（auth.json）" in out
    assert "登录成功，登录态已保存。" not in out


def test_main_reports_incomplete_auth_with_chinese_error(monkeypatch, capsys, tmp_path):
    _isolate(monkeypatch, tmp_path)
    script = _fake_login_script(
        tmp_path,
        "import os\n"
        "home = os.environ['CODEX_HOME']\n"
        "os.makedirs(home, exist_ok=True)\n"
        "with open(os.path.join(home, 'auth.json'), 'w', encoding='utf-8') as fh:\n"
        "    fh.write('{\"auth_mode\": \"chatgpt\"}\\n')\n",
    )
    _use_fake_script(monkeypatch, script)

    assert codex_login.main(max_seconds=30) == 1
    assert "内容不完整" in capsys.readouterr().out


def test_main_reports_nonzero_exit_with_chinese_error(monkeypatch, capsys, tmp_path):
    _isolate(monkeypatch, tmp_path)
    script = _fake_login_script(
        tmp_path,
        "import sys\n"
        "print('login failed', flush=True)\n"
        "sys.exit(3)\n",
    )
    _use_fake_script(monkeypatch, script)

    assert codex_login.main(max_seconds=30) == 1
    out = capsys.readouterr().out
    assert "Codex 登录失败（退出码 3）" in out
    assert "登录成功" not in out


def test_main_warns_but_returns_zero_when_snapshot_raises(
    monkeypatch, capsys, tmp_path
):
    _isolate(monkeypatch, tmp_path)
    script = _fake_login_script(
        tmp_path,
        "import os\n"
        "home = os.environ['CODEX_HOME']\n"
        "os.makedirs(home, exist_ok=True)\n"
        "with open(os.path.join(home, 'auth.json'), 'w', encoding='utf-8') as fh:\n"
        "    fh.write('{\"tokens\": {\"account_id\": \"accont-a1\"}}\\n')\n",
    )
    _use_fake_script(monkeypatch, script)

    class _BrokenAccounts:
        def snapshot_live(self):
            raise RuntimeError("磁盘只读")

    monkeypatch.setattr(codex_login, "_accounts", lambda: _BrokenAccounts())

    assert codex_login.main(max_seconds=30) == 0
    out = capsys.readouterr().out
    assert "登录成功，但账号槽位保存失败" in out
    assert "磁盘只读" in out


def test_main_raises_no_oserror_when_spawn_fails(monkeypatch, capsys, tmp_path):
    _isolate(monkeypatch, tmp_path)

    def _boom(*args, **kwargs):
        raise OSError("找不到可执行文件")

    monkeypatch.setattr(codex_login.subprocess, "Popen", _boom)
    assert codex_login.main(max_seconds=5) == 1
    assert "无法启动 Codex 登录流程" in capsys.readouterr().out


def test_main_timeout_stops_child_process_and_returns_one(
    monkeypatch, capsys, tmp_path
):
    _isolate(monkeypatch, tmp_path)
    pid_path = tmp_path / "child.pid"
    script = _fake_login_script(
        tmp_path,
        "import os, time\n"
        "with open(" + repr(str(pid_path)) + ", 'w') as fh:\n"
        "    fh.write(str(os.getpid()))\n"
        "time.sleep(30)\n",
    )
    _use_fake_script(monkeypatch, script)

    started = time.time()
    assert codex_login.main(max_seconds=0.5) == 1
    elabsed = time.time() - started
    out = capsys.readouterr().out
    assert "登录超时" in out
    assert elabsed < 15

    pid = pid_path.read_text(encoding="utf-8").strip()
    assert pid
    # 子进程必须已被终止，不能留下继续轮询的进程
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        assert pid not in result.stdout.decode("gbk", "replace")
    else:
        # POSIX 上没有 tasklist：用 kill(pid, 0) 探测进程是否还在（已退出则抛 ProcessLookupError）。
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)
