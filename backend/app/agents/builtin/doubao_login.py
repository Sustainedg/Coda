"""豆包 CLI（``doubao``）登录降权助手。

以 ``login_argv`` 方式执行时没有包上下文（``python <路径>``），只依赖标准库。

背景：豆包原生的 BDMS 安全 SDK 拒绝以 root（euid=0）注册设备身份，root 里跑
``doubao login`` 会报 ``auth_unavailable: 设备注册服务返回了无效结果``。
平台后端通常以 root 运行，这里把登录（以及登录前的状态探测）整体切到
非 root 的 ``doubao`` 用户执行；非 root 环境原样直跑，不改变任何行为。

登录态落在 ``doubao`` 用户的 ``~/.local/share/doubao_cli`` 下。同一台机器上
root 侧的适配器要看到同一份登录态，需要让 ``doubao auth status`` 也以同一
用户（或同一 ``XDG_DATA_HOME``）运行 —— ``doubao_cli.py`` 的 auth_status 会
复用本助手的降权逻辑。

用法（与豆包原生 CLI 对齐）::

    python doubao_login.py [login|--qr=png|auth status|logout|...] [额外参数]

退出码透传真实 CLI 的结果。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

#: 降权目标用户。本机由部署方提前建好（useradd）；不存在时回退直跑。
_RUNAS_USER = "doubao"

#: 该用户的 CLI 垫片路径（su 登录 shell 里 PATH 可能不含 ~/.local/bin）。
_RUNAS_BIN = "/home/doubao/.local/bin/doubao"


def _find_cli() -> str | None:
    """优先按 PATH 找 ``doubao``；找不到再看降权用户的固定安装路径。"""
    exe = shutil.which("doubao")
    if exe:
        return exe
    if os.path.isfile(_RUNAS_BIN):
        return _RUNAS_BIN
    return None


def _build_argv(args: list[str]) -> list[str] | None:
    """把本助手收到的参数拼到真实 CLI 上（首个参数是 CLI 子命令）。"""
    exe = _find_cli()
    if not exe:
        return None
    if args and not args[0].startswith("-") and args[0] in {"login", "logout"}:
        return [exe, *args]
    # 其余形态（auth status / --help …）原样透传。
    return [exe, *args]


def main() -> int:
    args = sys.argv[1:]
    if os.name != "posix":
        # Windows 没有降权概念（平台本身跑在用户会话里）：原样直跑。
        argv = _build_argv(args)
        if argv is None:
            print("doubao CLI 未安装", file=sys.stderr)
            return 127
        proc = subprocess.run(argv)
        return proc.returncode

    if os.geteuid() == 0 and _runas_available():
        argv = _build_argv(args)
        if argv is None:
            print("doubao CLI 未安装", file=sys.stderr)
            return 127
        return _run_as_doubao(argv)

    argv = _build_argv(args)
    if argv is None:
        print("doubao CLI 未安装", file=sys.stderr)
        return 127
    proc = subprocess.run(argv)
    return proc.returncode


def _runas_available() -> bool:  # 单测注入点由模块级常量覆盖，这里保持简单。
    try:
        import pwd

        pwd.getpwnam(_RUNAS_USER)
        return True
    except (KeyError, ImportError):
        return False


def _run_as_doubao(argv: list[str]) -> int:
    """以 ``doubao`` 用户执行真实 CLI，退出码原样透传。

    ``su - ... -c 'exec "$0" "$@"' -- argv`` 里的 ``--`` 分隔符必不可少：
    ``login --qr=png`` 这类以 ``-`` 开头的参数会被 ``su`` 认成自己的选项。
    """
    quoted = " ".join(_shell_quote(part) for part in argv)
    result = subprocess.run(
        ["su", "-", _RUNAS_USER, "-s", "/bin/bash", "-c", f'exec {quoted}', "--"],
        stdin=subprocess.DEVNULL,
    )
    return result.returncode


def _shell_quote(value: str) -> str:
    """POSIX shell 引用：保守起见一律单引号包裹（内部单引号转义）。"""
    return "'" + value.replace("'", "'\\''") + "'"


if __name__ == "__main__":
    sys.exit(main())
