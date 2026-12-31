"""Google Antigravity CLI（``agy``）适配器。

Antigravity CLI 是 Google 的终端智能体，底层沿用 Gemini CLI 的代码谱系
（配置落在 ``~/.gemini/antigravity-cli/``、``-p`` / ``--output-format stream-json``
等旗标与 Gemini 同形）。它是**账号登录型**内核：

* 没有可注入的 API Key，平台不接管模型路由（不声明 ``api_key_env`` /
  ``base_url_env`` / ``default_gateway``，启动播种会跳过）；
* 登录态靠 Google OAuth 授权落盘；设置 ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`` 后
  内核完全绕开系统密钥环，只读写 ``~/.gemini/antigravity-cli/`` 下的文件型凭据，
  从而支持平台侧多账号槽位存档、手动切号与账号池 per-run 隔离并发（见
  ``antigravity_accounts.py`` / ``antigravity_login.py``）；
* 人格拼进提示词：内核只读工作目录的 ``AGENTS.md``，写进去会污染用户项目。

平台与适配器的边界不变：这里只描述「怎么装、怎么启动、怎么解析、配置落在哪」。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Iterable

from ..base import (
    AccountFailure,
    AccountMount,
    AgentContext,
    AgentDefinition,
    AgentRun,
    AuthStatus,
    Availability,
    Capabilities,
    ConfigField,
    FieldType,
    Invocation,
    Runtime,
    RuntimeAccount,
    RuntimeProvisioner,
)
from ..events import (
    AgentEvent,
    error,
    log,
    session,
    text_delta,
    tool_call,
    tool_result,
    usage,
)
from ..metering import PROTOCOL_UNKNOWN
from ..registry import register_agent
from .antigravity_accounts import (
    account_of,
    activate as _activate_saved_account,
    active_account,
    app_data_dir,
    capture_slot_bytes,
    find_live_token_file,
    list_saved,
    read_credentials,
    read_slot_bytes,
    remove as _remove_saved_account,
    resolve_home,
    write_live_token_files,
)
from .util import as_list, flatten_content

logger = logging.getLogger("coda")

#: 官方安装脚本（下载并校验签名的原生产物）。``agy`` 会随后台自更新。
_INSTALL_URL = "https://antigravity.google/cli/install.sh"

#: 登录助手：用 ``agy login --no-browser`` 拿到「授权链接 + 二维码 + 授权码输入框」并存档槽位。
_LOGIN_HELPER = Path(__file__).resolve().with_name("antigravity_login.py")

#: 隔离 fake HOME 时可安全软链的真实主目录开发工具配置白名单。
#: **绝不链** ``.gemini`` 整棵目录：那里存放登录态与统一会话标记。
_FAKE_HOME_WHITELIST = (
    ".gitconfig",
    ".gitignore_global",
    ".ssh",
    ".npmrc",
    ".yarnrc",
    ".cargo",
    ".rustup",
    ".nvm",
    ".pyenv",
    ".local/bin",
    ".config/git",
)

#: 隔离 fake HOME 里 ``.gemini/antigravity-cli/`` 下可安全继承的只读配置文件。
#: 不链 ``conversations`` / ``conversation_summaries.db``，避免多账号并发踩 SQLite 写锁。
_APP_CONFIG_WHITELIST = (
    "settings.json",
    "keybindings.json",
)


def _populate_fake_home(real_home: Path, fake_home: Path) -> None:
    """在 fake HOME 下为常见开发工具与只读配置建符号链接；单个失败不影响凭据隔离。"""
    for relative in _FAKE_HOME_WHITELIST:
        source = real_home / relative
        try:
            if not source.exists():
                continue
            target = fake_home / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                continue
            os.symlink(source, target, target_is_directory=source.is_dir())
        except OSError:  # noqa: PERF203 - 单个链接失败不影响 auth 隔离
            continue

    real_app_dir = app_data_dir(real_home)
    fake_app_dir = app_data_dir(fake_home)
    for name in _APP_CONFIG_WHITELIST:
        source = real_app_dir / name
        try:
            if not source.is_file():
                continue
            target = fake_app_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                continue
            os.symlink(source, target, target_is_directory=False)
        except OSError:  # noqa: PERF203
            continue


class AntigravityAccountProvider:
    """Antigravity 的账号池隔离挂载：per-run fake HOME + 文件存储强制开关 + CAS 回写。"""

    def list_accounts(self) -> list[RuntimeAccount]:
        try:
            saved = list_saved()
        except (RuntimeError, OSError):
            return []
        return [
            RuntimeAccount(
                id=str(item["id"]),
                label=str(item.get("label") or item["id"]),
                detail=item.get("detail"),
                active=bool(item.get("active")),
            )
            for item in saved
        ]

    def materialize(
        self, account_id: str, *, run_dir: Path, home_dir: Path | None
    ) -> AccountMount:
        del home_dir  # Antigravity 暂未接入 skill/mcp 隔离家，始终用本次运行独立 fake HOME。
        blob, base_sha, token_file, unified = read_slot_bytes(account_id)
        fake_home = Path(run_dir) / "fake-home"
        fake_home.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(fake_home, 0o700)
        except OSError:
            pass
        _populate_fake_home(resolve_home(), fake_home)
        write_live_token_files(
            app_data_dir(fake_home), blob, token_file=token_file, unified=unified
        )

        env: dict[str, str] = {
            "HOME": str(fake_home),
            #: 强制走文件型凭据存储，完全绕开宿主机系统密钥环（实测 agy v1.6.6 确认）。
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
            #: 按槽位形态精确对齐统一 / 非统一加载路径。
            "AGY_UNIFIED_LOGIN": "1" if unified else "0",
            #: 隔离运行目录内关闭后台自更新，避免残留 updater/update.lock 阻塞清理。
            "AGY_CLI_DISABLE_AUTO_UPDATE": "1",
        }
        if sys.platform == "win32":
            local_app_data = fake_home / "AppData" / "Local"
            roaming_app_data = fake_home / "AppData" / "Roaming"
            local_app_data.mkdir(parents=True, exist_ok=True)
            roaming_app_data.mkdir(parents=True, exist_ok=True)
            env["USERPROFILE"] = str(fake_home)
            env["LOCALAPPDATA"] = str(local_app_data)
            env["APPDATA"] = str(roaming_app_data)
        return AccountMount(env=env, base_sha256=base_sha)

    def capture(
        self,
        account_id: str,
        *,
        run_dir: Path,
        home_dir: Path | None,
        base_sha256: str | None,
    ) -> None:
        del home_dir
        try:
            _, _, token_file, _ = read_slot_bytes(account_id)
        except KeyError:
            return
        candidate = app_data_dir(Path(run_dir) / "fake-home") / token_file
        try:
            capture_slot_bytes(account_id, candidate, base_sha256)
        except Exception:  # noqa: BLE001 - 回写失败只告警，绝不打断用户响应
            logger.warning("Antigravity 账号凭据回写失败（不影响本次运行结果）", exc_info=True)

    def classify_failure(
        self, text: str, *, status_code: int | None = None
    ) -> AccountFailure | None:
        detail = text if isinstance(text, str) else str(text or "")
        if status_code == 429 or re.search(
            r"resource_exhausted|quota_exhausted|quotaresetdelay"
            r"|exhausted your capacity|rate_limit_exceeded|quota.?exceeded"
            r"|no capacity available|too many requests|usage.?limit"
            r"|额度|配额|限流",
            detail,
            re.IGNORECASE,
        ):
            return AccountFailure(kind="quota", reason="额度已用尽或触发限流")
        if status_code in (401, 403) or re.search(
            r"unauthenticated|authentication required|authentication failed"
            r"|auth_revoked|expired or revoked|not signed in"
            r"|not logged into antigravity|invalid_grant|invalid.?token"
            r"|unauthorized|未登录|登录.*过期",
            detail,
            re.IGNORECASE,
        ):
            return AccountFailure(kind="auth", reason="登录态失效，请重新登录")
        return None


_ANTIGRAVITY_ACCOUNT_PROVIDER = AntigravityAccountProvider()


@register_agent
class AntigravityCliAgent(AgentDefinition):
    id = "antigravity-cli"
    name = "Antigravity CLI"
    #: 取代已下线的 Gemini CLI：启动时框架把存量智能体迁到这里（框架不硬编码这个映射）。
    legacy_ids = ("gemini-cli",)
    vendor = "Google"
    description = (
        "Google 的终端智能体（Antigravity CLI）。账号登录后可直接分析代码、"
        "读写文件、执行命令，输出逐行 JSON，支持多轮会话续接与多账号池轮询。"
    )
    runtime = Runtime.CLI
    executable = "agy"
    provisioner = RuntimeProvisioner(
        manager="官方脚本",
        package="antigravity-cli",
        #: 官方安装脚本会下载并按 SHA512 校验原生产物，装到 ``~/.local/bin/agy``。
        #: 代理由框架注入（``_provision_env``），Google 域名在国内必须走代理。
        install_argv=["bash", "-c", f"curl -fsSL {_INSTALL_URL} | bash"],
        #: ``agy update`` 自带增量自更新；日常运行也会后台自更新。
        update_argv=["agy", "update"],
        uninstall_argv=[
            sys.executable or "python3",
            "-c",
            "import pathlib; (pathlib.Path.home()/'.local'/'bin'/'agy').unlink(missing_ok=True)",
        ],
        #: 没有「查询最新版本」子命令（自更新），保持空列表：界面不显示「检查更新」。
        latest_argv=[],
        #: 通用登录助手：隔离临时 HOME + 文件存储登录，成功后自动存档账号槽位。
        login_argv=[sys.executable or "python3", str(_LOGIN_HELPER)],
        homepage="https://antigravity.google/docs/cli-getting-started",
        note=(
            "登录：在「内核管理」点「登录」会发起一次 Google OAuth，显示授权链接与"
            "二维码；用浏览器登录后把页面上的授权码（或完整回调链接）粘回界面即可。"
            "重复登录不同 Google 账号会自动存档为多账号槽位，可在详情里切换或启用账号池自动轮询。"
            "Google 域名在国内需要代理，请先在「设置 · 网络代理」里配好，否则安装、登录与调用都会超时。"
        ),
    )
    #: 账号型内核：平台没有可注入的密钥，也不接管模型路由。
    api_key_env = None
    base_url_env = None
    default_gateway = None
    #: 模型的真实取值由内核按账号能力决定；平台不填默认值，避免传一个内核不认的名字。
    default_model = None
    protocol = "openai"
    #: 真实 usage 协议尚未用样本确认：显式 unknown，账本保持 unknown 而不是猜。
    usage_protocol = PROTOCOL_UNKNOWN
    default_auth_style = "bearer"
    docs_url = "https://antigravity.google/docs/cli-getting-started"
    #: Antigravity 官方图标（蓝底 A 形 + 彩色光晕）。
    logo = "/icons/kernels/antigravity.webp"
    logo_style = "image"
    capabilities = Capabilities(
        streaming=True,
        sessions=True,
        #: 只认工作目录的 AGENTS.md；写进去会改用户项目，所以人格拼提示词。
        native_system_prompt=False,
        tools=True,
        #: 本地 MCP 配置面尚未确认（``agy mcp`` 的落盘格式未知），先不声明假 mount。
        mcp=False,
        permission_modes=True,
        working_directory=True,
    )
    config_fields = (
        ConfigField(
            "approval_mode",
            "审批模式",
            FieldType.SELECT,
            default="yolo",
            options=[
                {"value": "yolo", "label": "yolo · 自动批准所有操作"},
                {"value": "auto_edit", "label": "auto_edit · 自动应用文件编辑"},
                {"value": "default", "label": "default · 每次询问"},
                {"value": "plan", "label": "plan · 只读规划模式"},
            ],
        ),
        ConfigField(
            "sandbox",
            "启用沙箱",
            FieldType.BOOLEAN,
            default=False,
            advanced=True,
            help="用内核自带的沙箱限制终端操作；需要本机支持沙箱运行环境。",
        ),
        ConfigField("extra_args", "额外命令行参数", FieldType.STRING_LIST, advanced=True),
        ConfigField("env", "环境变量", FieldType.KEYVALUE, advanced=True, group="env"),
    )

    # -- 可用性（兼容 Windows 官方安装位置 %LOCALAPPDATA%\agy\bin\agy.exe） --

    def availability(self) -> Availability:
        result = super().availability()
        if result.installed or sys.platform != "win32":
            return result
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidate = Path(local_app_data) / "agy" / "bin" / "agy.exe"
            if candidate.is_file():
                return Availability(
                    True, version=self._probe_version(str(candidate)), detail=str(candidate)
                )
        return result

    # -- 登录状态与多账号槽位 ------------------------------------------------

    def auth_status(self) -> AuthStatus:
        """尽力而为地判断本机是否已有可用登录态与已保存账号槽位（不联网、不启动内核）。"""
        try:
            saved = list_saved()
        except (RuntimeError, OSError) as exc:
            return AuthStatus(
                required=True,
                logged_in=None,
                detail=f"无法读取 Antigravity 账号槽位（{exc}），请检查配置目录权限",
            )
        accounts = [
            RuntimeAccount(
                id=str(item["id"]),
                label=str(item.get("label") or item["id"]),
                detail=item.get("detail"),
                active=bool(item.get("active")),
            )
            for item in saved
        ]

        credentials = read_credentials()
        if credentials is None:
            detail = "尚未登录 Google 账号"
            if saved:
                detail = f"当前未激活登录态；已保存 {len(saved)} 个账号槽位，可在详情里切换或启用账号池"
            return AuthStatus(
                required=True,
                logged_in=False,
                detail=detail,
                accounts=accounts,
            )

        account = account_of(credentials) or active_account()
        detail = f"已登录：{account}" if account else "已登录"
        if len(saved) > 1:
            detail += f"；已保存 {len(saved)} 个账号，可在详情里切换"
        return AuthStatus(
            required=True,
            logged_in=True,
            detail=detail,
            account=account,
            accounts=accounts,
        )

    def activate_account(self, account_id: str) -> None:
        """把一个已保存的 Antigravity 账号槽位切换到当前登录态。"""
        _activate_saved_account(account_id)

    def remove_account(self, account_id: str) -> None:
        """删除一个已保存的 Antigravity 账号槽位（不影响当前正在用的登录态）。"""
        _remove_saved_account(account_id)

    def account_provider(self) -> AntigravityAccountProvider:
        """返回 Antigravity 的账号池隔离挂载实现。"""
        return _ANTIGRAVITY_ACCOUNT_PROVIDER

    def resume_supported(self, ctx: AgentContext) -> bool:
        """账号池模式使用每轮独立的临时 fake HOME（不持久化 conversations），
        因此暂不支持原生 ``--conversation`` 续接，交给框架做平台历史回放。"""
        return not bool(ctx.credential_member_id)

    # -- 构造启动命令 --------------------------------------------------------

    def build_invocation(self, ctx: AgentContext) -> Invocation:
        exe = self.executable or "agy"
        if sys.platform == "win32" and not shutil.which(exe):
            local_app_data = os.environ.get("LOCALAPPDATA")
            if local_app_data:
                candidate = Path(local_app_data) / "agy" / "bin" / "agy.exe"
                if candidate.is_file():
                    exe = str(candidate)

        argv: list[str] = [exe, "--output-format", "stream-json"]

        # 账号池 / 多账号文件槽位模式下使用独立嵌入式语言服务（--no-server），
        # 避免不同账号的并发或切号后的首轮误连到旧账号的共享 local CLI server。
        live_file = find_live_token_file(include_legacy_json=False)
        use_file_slot = bool(ctx.credential_member_id or ctx.account_id or live_file is not None)
        if use_file_slot:
            argv.append("--no-server")

        mode = ctx.option("approval_mode") or "yolo"
        if mode == "yolo":
            argv.append("--dangerously-skip-permissions")
        elif mode == "auto_edit":
            argv += ["--mode", "accept-edits"]
        elif mode == "plan":
            argv += ["--mode", "plan"]
        # default：不带任何自动批准旗标，交给内核逐次询问。

        # ``default_model`` 是平台哨兵；传下去会被内核当成非法模型名，跳过硬编码值。
        if ctx.model and ctx.model != self.default_model:
            argv += ["--model", ctx.model]
        if ctx.session_id:
            argv += ["--conversation", ctx.session_id]
        if ctx.option("sandbox"):
            argv.append("--sandbox")
        for arg in as_list(ctx.option("extra_args") or []):
            argv.append(str(arg))

        prompt = ctx.prompt or ""
        if ctx.system_prompt:
            # 内核没有系统提示词旗标，AGENTS.md 又属于用户项目：拼在最前面最安全。
            prompt = f"{ctx.system_prompt}\n\n---\n\n{prompt}"

        env = self.effective_env(ctx)
        env.setdefault("CI", "1")
        env.setdefault("NO_COLOR", "1")
        # 非账号池路径下若本机存在平台写出的文件型凭据，强制覆盖凭据目录与登录模式变量，
        # 避免用户自定义 env（如 HOME / USERPROFILE）覆盖导致手动切号失效。
        if not ctx.credential_member_id and live_file is not None:
            _, is_unified = live_file
            real_home = str(resolve_home())
            env["HOME"] = real_home
            if sys.platform == "win32":
                env["USERPROFILE"] = real_home
            env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
            env["AGY_UNIFIED_LOGIN"] = "1" if is_unified else "0"

        # 提示词走 stdin（``-p ""`` 在打印模式下读取 stdin）：规避命令行长度与引号问题。
        argv += ["-p", ""]
        return Invocation(argv=argv, env=env, cwd=ctx.workspace_dir, stdin=prompt)

    # -- 解析输出 ------------------------------------------------------------

    def parse_line(self, line: str, run: AgentRun) -> Iterable[AgentEvent]:
        line = line.strip()
        if not line:
            return
        if not line.startswith("{"):
            yield log(line, "debug")
            return
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            yield log(line, "debug")
            return
        if not isinstance(payload, dict):
            yield log(line, "debug")
            return
        yield from self._dispatch(payload, run)

    def _dispatch(self, payload: dict[str, Any], run: AgentRun) -> Iterable[AgentEvent]:
        kind = str(payload.get("type") or payload.get("event") or "").lower()
        subtype = str(payload.get("subtype") or "").lower()
        result_obj = payload.get("result") if isinstance(payload.get("result"), dict) else None

        # 会话建立：Gemini 谱系用 init，Claude Code 谱系用 system + subtype=init，
        # agy v1.6+ 的 result 事件也可能把 conversation_id 嵌套在 result 对象里。
        sid = (
            payload.get("session_id")
            or payload.get("conversation_id")
            or (result_obj.get("conversation_id") if result_obj else None)
        )
        if sid and not run.state.get("session"):
            run.state["session"] = sid
            # 账号池模式使用每轮独立的临时 fake HOME，产出的会话 id 不可复用，
            # 不向上发出 session 事件，避免污染对话持久化状态或影响其他内核的框架逻辑。
            if not run.ctx.credential_member_id:
                yield session(str(sid))
        if kind in ("init", "start", "session") or (kind == "system" and subtype == "init"):
            if payload.get("model"):
                yield log(f"Antigravity 已就绪 · 模型 {payload['model']}")
            return
        if kind == "system":
            return

        if kind == "error":
            run.state["is_error"] = True
            yield error(flatten_content(payload.get("message") or payload))
            return

        # Claude Code 风格的嵌套消息：assistant / user 的 message.content 是块列表。
        message = payload.get("message")
        if isinstance(message, dict):
            produced = False
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = str(block.get("type") or "").lower()
                    if btype in ("text", "output_text") and block.get("text"):
                        if kind == "assistant":
                            run.state["emitted_text"] = True
                            yield text_delta(str(block["text"]))
                            produced = True
                    elif btype in ("tool_use", "tool_call"):
                        args = block.get("input")
                        yield tool_call(
                            str(block.get("name") or "tool"),
                            block.get("id"),
                            **(args if isinstance(args, dict) else {}),
                        )
                        produced = True
                    elif btype == "tool_result":
                        yield tool_result(
                            block.get("tool_use_id") or block.get("id"),
                            flatten_content(block.get("content")),
                            bool(block.get("is_error")),
                        )
                        produced = True
            elif isinstance(content, str) and kind == "assistant":
                run.state["emitted_text"] = True
                yield text_delta(content)
                produced = True
            if produced:
                return

        if kind in ("tool_call", "tool_use", "tool"):
            name = payload.get("tool_name") or payload.get("name") or "tool"
            args = payload.get("parameters") or payload.get("args") or payload.get("input") or {}
            yield tool_call(
                str(name),
                payload.get("tool_id") or payload.get("id"),
                **(args if isinstance(args, dict) else {"input": args}),
            )
            return

        if kind in ("tool_result", "tool_output"):
            yield tool_result(
                payload.get("tool_id") or payload.get("id"),
                flatten_content(payload.get("output") or payload.get("result")),
                bool(payload.get("is_error") or payload.get("error")),
            )
            return

        if kind in ("result", "done", "complete", "finish"):
            stats = (
                payload.get("stats")
                or payload.get("usage")
                or (result_obj.get("usage") if result_obj else None)
                or {}
            )
            if isinstance(stats, dict):
                counters = {
                    k: v
                    for k, v in stats.items()
                    if str(k).endswith("_tokens") or k in ("duration_ms", "total_tokens")
                }
                if counters:
                    yield usage(**counters)
            nested_error = result_obj.get("error") if result_obj else None
            nested_status = str(result_obj.get("status") or "").upper() if result_obj else ""
            if (
                payload.get("error")
                or payload.get("is_error")
                or nested_error
                or nested_status == "ERROR"
            ):
                run.state["is_error"] = True
                yield error(
                    flatten_content(
                        payload.get("error") or nested_error or payload.get("result")
                    )
                )
                return
            # 有些实现只在 result 里给最终文本（没有流式片段）：补发一次，避免空白回复。
            final_text = (
                result_obj.get("response") if result_obj else payload.get("result")
            )
            if (
                isinstance(final_text, str)
                and final_text.strip()
                and not run.state.get("emitted_text")
            ):
                run.state["emitted_text"] = True
                yield text_delta(final_text)
            return

        # 文本：兼容 message / assistant / response / delta 等平铺形状。
        if kind in ("message", "assistant", "response", "delta", "text", ""):
            role = payload.get("role")
            text = (
                payload.get("content")
                or payload.get("text")
                or payload.get("delta")
                or payload.get("message")
            )
            if isinstance(text, (dict, list)):
                text = flatten_content(text)
            if text and role in (None, "assistant", "model"):
                run.state["emitted_text"] = True
                yield text_delta(str(text))
                return

        yield log(line_of(payload), "debug")


def line_of(payload: dict[str, Any]) -> str:
    """未知事件降级成一行调试日志（不静默吞掉）。"""
    try:
        return json.dumps(payload, ensure_ascii=False)[:500]
    except (TypeError, ValueError):
        return str(payload)[:500]
