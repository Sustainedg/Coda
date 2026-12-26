"""四个 CLI 内核补齐 MCP 独立身份（Memora）的回归用例。

覆盖《四个 CLI 内核补齐 MCP 独立身份（Memora）支持方案（全平台零落盘版）》§4.2
的 8 组用例：

1. 能力矩阵（含 Windows ``os.name == "nt"`` 模拟）：4 个内核统一对
   ``http + identity`` 返回 ``supported``，``sse / stdio + identity`` 仍是 ``unknown``；
2. 共享纯函数 ``plan_required_http_env``：裸令牌剥离、按必需 HTTP 服务器编号、
   其它请求头映射到 ``CODA_MCP_HEADER_<idx>_<hidx>``；
3. 四内核磁盘零明文 + 老对话升级 + 非 POSIX 物化（``prepare_mcp_home`` 不抛 409）；
4. 四内核 ``build_invocation`` 环境变量注入与防劫持；辅助运行不挂载残留配置；
5. 权限边界不越权放行（Claude Code / CodeBuddy 不自动追加 ``mcp__`` 白名单）；
6. 框架明文扫描兜底（零信任）与任务进度卡二次重渲染；
7. 普通共享服务回归（无必需项时 ``secret_free_files is False``，静态头原样写入）；
8. API 分配端到端集成（绑定 200、切换身份、独占冲突 409、响应不含明文令牌）；
9. 严格写盘失败阻断（``secret_free_files`` 不静默降级）与非必需共享服务的告警回归；
10. DeepSeek Harness 必需项配置不完整时的防御（经 ``prepare_mcp_home`` 转 409）；
11. 非 Bearer 附加请求头在四内核里的占位符渲染（``CODA_MCP_HEADER_<idx>_<hidx>``）；
12. 真实生产选择路径（``resolve_bindings`` → ``prepare_mcp_home`` 受限准备）物化与注入。

所有令牌都是随机合成值；不碰真实数据目录与真实内核配置。
"""
from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

import httpx
import pytest
import yaml

from app.agents import get_agent
from app.agents.base import AgentContext, AgentDefinition, Capabilities, Runtime
from app.agents.mcp import McpMount, McpServerSpec, plan_required_http_env
from app.db import SessionLocal
from app.models import AgentMcpServer, AgentProfile
from app.runtime import mcp as mcp_service
from app.runtime import mcp_execution
from app.runtime import mcp_identities as identities
from app.runtime import mcp_secrets
from app.runtime.mcp_common import McpError
import mcp_fixtures
from mcp_fixtures import (
    auth_headers,
    create_agent,
    identity_verifier,
    make_identity_service,
    register_user,
)

auth_client = mcp_fixtures.auth_client

#: 四个已开放 HTTP + 独立身份的 CLI 内核。
CLI_KERNELS = ("claude-code", "codex", "deepseek-harness", "codebuddy-cli")

#: 各内核在隔离目录里承载 MCP 配置的相对文件名。
CONFIG_FILES = {
    "claude-code": "mcp.json",
    "codebuddy-cli": "mcp.json",
    "deepseek-harness": "coda-mcp.patch.yml",
    "codex": "config.toml",
}

#: 合成身份令牌（随机生成，不指向任何真实账号）。
MEMORA_TOKEN = mcp_fixtures.random_token("cli-memora")
NEW_MEMORA_TOKEN = mcp_fixtures.random_token("cli-memora-new")
#: 独占服务用的第三个主体（同一实例上不同主体才能各建一个身份）。
EXCLUSIVE_TOKEN = mcp_fixtures.random_token("cli-memora-exclusive")
#: 附加请求头（非 Bearer）的合成值。
TRACE_SECRET = mcp_fixtures.random_token("cli-trace")
#: 假 Memora 服务地址（不存在的测试域名，不发真实请求）。
MEMORA_URL = "https://memora.example.test/mcp/agent"
#: 核验器替身认定的实例与主体。
INSTANCE = "https://memora.example.test"
SUBJECT = "PA"


@pytest.fixture
def isolated_kernel_homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把宿主的内核家目录全部指到临时目录，避免读到本机真实配置。"""
    home = tmp_path / "host-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "host-claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "host-codex"))
    monkeypatch.setenv("CODEBUDDY_CONFIG_DIR", str(tmp_path / "host-codebuddy"))
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "host-dsh"))
    return tmp_path


def _identity_spec(secret: str = MEMORA_TOKEN) -> McpServerSpec:
    """一条必需 HTTP + Bearer 的独立身份连接（形状与运行层一致）。"""
    return McpServerSpec(
        name="Memora",
        slug="memora",
        transport="http",
        url=MEMORA_URL,
        headers={"Authorization": f"Bearer {secret}"},
        required=True,
    )


def _shared_spec() -> McpServerSpec:
    """一条普通共享 HTTP 服务（非必需，静态头保留明文）。"""
    return McpServerSpec(
        name="共享工具",
        slug="shared-tool",
        transport="http",
        url="https://tools.example.test/mcp",
        headers={"Authorization": "Bearer shared-static-token", "X-Api": "shared-value"},
    )


async def _prepare(
    definition: AgentDefinition,
    specs: list[McpServerSpec],
    tmp_path: Path,
    *,
    auxiliary: bool = False,
    task_card_context_id: str | None = None,
    non_posix: bool = False,
    residual: bool = False,
) -> AgentContext:
    """用假服务器清单跑一遍 ``prepare_mcp_home``（真实渲染与写盘）。"""

    async def fake_servers(_session, _profile, **_kwargs) -> list[McpServerSpec]:
        return list(specs)

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    if residual:
        # 模拟老对话残留：旧版本落盘的含明文 / 占位符配置。
        (home / CONFIG_FILES[definition.id]).write_text(
            "旧版本残留：Authorization: Bearer old-residual-value\n", encoding="utf-8"
        )
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    ctx = AgentContext(
        agent_id="profile-cli",
        agent_name="CLI 身份测试",
        workspace_dir=str(workspace),
        home_dir=str(home),
        mcp_servers=list(specs),
        auxiliary=auxiliary,
    )
    # 用 monkeypatch 上下文临时替换，退出即还原，不影响其它用例。
    managed_calls: list[list[str]] = []

    def forbidden_managed_write(*_args, **_kwargs) -> list[str]:
        managed_calls.append(["called"])
        raise AssertionError("secret_free_files 路径不该调用 POSIX 受管写入")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mcp_service, "mcp_servers_for_agent", fake_servers)
        if non_posix:
            # 只让 mcp_secrets 把平台判定成非 POSIX（Windows）：真实 PATH 类构造仍跑在
            # 当前 POSIX 主机上；含密受管写入在该平台会被直接拒绝，本路径必须走不到。
            mp.setattr(mcp_secrets, "os", _ForeignOs())
            mp.setattr(mcp_secrets, "write_managed_files", forbidden_managed_write)
        await mcp_service.prepare_mcp_home(
            None,
            definition,
            None,
            None,
            ctx,
            cleanup=mcp_secrets.CleanupRecord(execution_id="cli-identity-test"),
            task_card_context_id=task_card_context_id,
        )
    assert managed_calls == [], "非 POSIX 平台上不能走含密受管写入"
    return ctx


class _ForeignOs:
    """把 ``os.name`` 报告成 ``nt``，其余属性透传真实 ``os``（模拟非 POSIX 平台）。"""

    name = "nt"

    def __getattr__(self, item: str) -> object:
        return getattr(os, item)


def _parsed_config(definition: AgentDefinition, home: Path) -> dict:
    """按内核自己的配置形状解析落盘的 MCP 配置。"""
    relative = CONFIG_FILES[definition.id]
    text = (home / relative).read_text(encoding="utf-8")
    if definition.id in ("claude-code", "codebuddy-cli"):
        return json.loads(text)
    if definition.id == "codex":
        return tomllib.loads(text)
    # DeepSeek Harness：带 ``!!js`` 标签的 YAML；这里只按行检查，不裸跑 safe_load。
    return {"text": text}


def _dsh_js_loader() -> type:
    """带 ``!!js`` 构造器的测试专用加载器（验证语法可解析）。"""

    class _JsLoader(yaml.SafeLoader):
        pass

    def _js(loader, node):
        return ("!!js", loader.construct_scalar(node))

    _JsLoader.add_constructor("tag:yaml.org,2002:js", _js)
    return _JsLoader


def _bearer_var(plan, slug: str = "memora") -> str:
    """取某个身份服务对应的环境变量名（避免在用例里硬编码变量编号）。"""
    return plan.bearer_vars[slug]


_BOGUS_VAR = "CODA_MCP_BEARER_0"


# --- 1. 能力矩阵（含 Windows 模拟）----------------------------------------


@pytest.mark.parametrize("type_id", CLI_KERNELS)
def test_cli_kernels_support_http_identity_on_every_platform(
    type_id: str, monkeypatch: pytest.MonkeyPatch
):
    """能力判断与平台无关：POSIX 与 Windows 模拟下都声明 supported。"""
    definition = get_agent(type_id)
    for os_name in ("posix", "nt"):
        monkeypatch.setattr(os, "name", os_name)
        assert definition.mcp_compatibility("http", "identity").status == "supported"
        assert definition.mcp_compatibility("sse", "identity").status == "unknown"
        assert definition.mcp_compatibility("stdio", "identity").status == "unknown"
        assert definition.mcp_compatibility("http", "shared").status == "supported"
        assert definition.mcp_compatibility("http", "none").status == "supported"


# --- 2. 共享纯函数 ``plan_required_http_env`` --------------------------------


def test_plan_strips_bearer_prefix_and_keeps_bare_token():
    """``Authorization: Bearer <token>`` → 裸令牌环境变量（不带 ``Bearer `` 前缀）。"""
    specs = [
        McpServerSpec(
            name="小写头",
            slug="memora",
            transport="http",
            url=MEMORA_URL,
            headers={"authorization": f"bearer {MEMORA_TOKEN}"},
            required=True,
        )
    ]
    plan = plan_required_http_env(specs)
    var = _bearer_var(plan)
    assert var == "CODA_MCP_BEARER_0"
    assert plan.env_values[var] == MEMORA_TOKEN
    assert not plan.env_values[var].lower().startswith("bearer ")
    assert plan.header_vars == {}
    assert plan.active is True


def test_plan_numbers_only_required_http_servers():
    """可选服务（任务进度卡 / Basic Memory / 共享服务）不参与编号。"""
    specs = [
        McpServerSpec(
            name="任务进度卡",
            slug="coda-task-card",
            transport="http",
            url="https://card.example.test/mcp",
            headers={"Authorization": "Bearer card-token"},
        ),
        McpServerSpec(
            name="Basic Memory",
            slug="basic-memory",
            transport="http",
            url="https://bm.example.test/mcp",
        ),
        McpServerSpec(
            name="Memora",
            slug="memora",
            transport="http",
            url=MEMORA_URL,
            headers={"Authorization": f"Bearer {MEMORA_TOKEN}"},
            required=True,
        ),
    ]
    plan = plan_required_http_env(specs)
    assert set(plan.env_values) == {"CODA_MCP_BEARER_0"}
    assert plan.env_values["CODA_MCP_BEARER_0"] == MEMORA_TOKEN
    assert plan.bearer_vars == {"memora": "CODA_MCP_BEARER_0"}


def test_plan_maps_other_headers_to_full_value_vars():
    """非 Bearer 请求头（含非 Bearer 形式的 Authorization）走完整值环境变量。"""
    specs = [
        McpServerSpec(
            name="Memora",
            slug="memora",
            transport="http",
            url=MEMORA_URL,
            headers={
                "Authorization": f"Bearer {MEMORA_TOKEN}",
                "X-Trace": "trace-value",
            },
            required=True,
        )
    ]
    plan = plan_required_http_env(specs)
    assert plan.header_vars == {"memora": {"X-Trace": "CODA_MCP_HEADER_0_0"}}
    assert plan.env_values["CODA_MCP_HEADER_0_0"] == "trace-value"

    basic = [
        McpServerSpec(
            name="Basic 鉴权",
            slug="memora",
            transport="http",
            url=MEMORA_URL,
            headers={"Authorization": f"Basic {MEMORA_TOKEN}"},
            required=True,
        )
    ]
    plan = plan_required_http_env(basic)
    assert plan.bearer_vars == {}
    assert plan.header_vars == {"memora": {"Authorization": "CODA_MCP_HEADER_0_0"}}
    assert plan.env_values["CODA_MCP_HEADER_0_0"] == f"Basic {MEMORA_TOKEN}"


def test_plan_is_inactive_without_required_servers():
    """没有必需 HTTP 服务器时计划为空（普通共享服务的静态头照旧）。"""
    plan = plan_required_http_env([_shared_spec()])
    assert plan.active is False
    assert plan.bearer_vars == {}
    assert plan.header_vars == {}
    assert plan.env_values == {}
    assert plan_required_http_env([]).active is False


# --- 3. 四内核磁盘零明文 + 老对话升级 + 非 POSIX 物化 -----------------------


@pytest.mark.parametrize("platform", ["posix", "nt"])
@pytest.mark.parametrize("type_id", CLI_KERNELS)
async def test_cli_kernels_materialize_secret_free_configs(
    type_id: str,
    platform: str,
    tmp_path: Path,
    isolated_kernel_homes: Path,
):
    """带必需的 HTTP + Bearer 身份连接物化：无明文落盘、老对话残留可覆盖、非 POSIX 不 409。"""
    definition = get_agent(type_id)
    spec = _identity_spec()
    ctx = await _prepare(
        definition, [spec], tmp_path, non_posix=(platform == "nt"), residual=True
    )
    home = Path(ctx.home_dir)
    relative = CONFIG_FILES[type_id]
    written = (home / relative).read_text(encoding="utf-8")
    # 旧版本残留被新配置覆盖：磁盘上不包含任何一枚令牌字符。
    assert MEMORA_TOKEN not in written
    assert "old-residual-value" not in written

    plan = plan_required_http_env([spec])
    var = _bearer_var(plan)
    parsed = _parsed_config(definition, home)

    if type_id in ("claude-code", "codebuddy-cli"):
        entry = parsed["mcpServers"]["memora"]
        assert entry["type"] == "http"
        assert entry["url"] == MEMORA_URL
        assert entry["headers"]["Authorization"] == f"Bearer ${{{var}}}"
    elif type_id == "codex":
        entry = parsed["mcp_servers"]["memora"]
        assert entry["url"] == MEMORA_URL
        assert entry["bearer_token_env_var"] == var
        assert "Authorization" not in entry.get("http_headers", {})
    else:
        text = parsed["text"]
        assert "transport: streamable-http" in text
        expected_line = (
            f'          {json.dumps("Authorization")}: !!js '
            f"'`Bearer ${{process.env.{var}}}`'"
        )
        assert expected_line in text
        loaded = yaml.load(text, Loader=_dsh_js_loader())
        headers = loaded[0]["insert"][0]["config"]["headers"]
        assert headers["Authorization"] == (
            "!!js",
            f"`Bearer ${{process.env.{var}}}`",
        )

    # 扫描整个隔离目录：任何一个文件都不含令牌明文。
    for path in home.rglob("*"):
        if path.is_file():
            assert MEMORA_TOKEN not in path.read_text(encoding="utf-8", errors="ignore")


# --- 4. ``build_invocation`` 环境变量注入与防劫持 ---------------------------


@pytest.mark.parametrize("type_id", CLI_KERNELS)
async def test_build_invocation_injects_identity_env_and_resists_hijack(
    type_id: str,
    tmp_path: Path,
    isolated_kernel_homes: Path,
):
    """环境变量交付身份凭据；用户同名环境变量不能劫持；argv / stdin 不含令牌。"""
    definition = get_agent(type_id)
    spec = _identity_spec()
    ctx = await _prepare(definition, [spec], tmp_path)
    # 用户配置里预先写入同名变量（试图劫持身份凭据）。
    ctx.options = {
        "env": {_BOGUS_VAR: "evil", "SOME_USER_VAR": "kept"},
        "permission_mode": (
            "acceptEdits" if type_id in ("claude-code", "codebuddy-cli") else ""
        ),
    }
    invocation = definition.build_invocation(ctx)
    assert invocation.env[_BOGUS_VAR] == MEMORA_TOKEN
    assert invocation.env[_BOGUS_VAR] != "evil"
    assert invocation.env["SOME_USER_VAR"] == "kept"
    assert MEMORA_TOKEN not in json.dumps(invocation.argv, ensure_ascii=False)
    assert MEMORA_TOKEN not in (invocation.stdin or "")


@pytest.mark.parametrize("transport", ["app-server", "exec"])
async def test_codex_injects_identity_env_for_both_transports(
    transport: str,
    tmp_path: Path,
    isolated_kernel_homes: Path,
):
    """Codex 的 app-server 与 exec 两种接口模式都注入身份环境变量。"""
    definition = get_agent("codex")
    spec = _identity_spec()
    ctx = await _prepare(definition, [spec], tmp_path)
    ctx.options = {"env": {_BOGUS_VAR: "evil"}, "transport": transport}
    invocation = definition.build_invocation(ctx)
    assert invocation.env[_BOGUS_VAR] == MEMORA_TOKEN
    assert MEMORA_TOKEN not in json.dumps(invocation.argv, ensure_ascii=False)
    assert MEMORA_TOKEN not in (invocation.stdin or "")


@pytest.mark.parametrize("type_id", CLI_KERNELS)
async def test_auxiliary_runs_do_not_mount_identity_config(
    type_id: str,
    tmp_path: Path,
    isolated_kernel_homes: Path,
):
    """辅助运行（如自动起标题）：不注入身份环境变量，也不读取上一轮残留的占位符配置。"""
    definition = get_agent(type_id)
    spec = _identity_spec()
    ctx = await _prepare(definition, [spec], tmp_path)
    # 模拟上一轮留下的占位符配置仍在隔离目录里。
    assert (Path(ctx.home_dir) / CONFIG_FILES[type_id]).is_file()
    ctx.auxiliary = True
    ctx.options = {}
    invocation = definition.build_invocation(ctx)
    assert _BOGUS_VAR not in invocation.env
    argv_text = " ".join(invocation.argv)
    if type_id in ("claude-code", "codebuddy-cli"):
        assert "--mcp-config" not in invocation.argv
        assert "mcp.json" not in argv_text
    if type_id == "deepseek-harness":
        assert "coda-mcp.patch.yml" not in argv_text


# --- 5. 权限边界不越权放行（Claude Code / CodeBuddy）-------------------------


@pytest.mark.parametrize("type_id", ["claude-code", "codebuddy-cli"])
async def test_permission_mode_is_not_widened_for_identity_mcp(
    type_id: str,
    tmp_path: Path,
    isolated_kernel_homes: Path,
):
    """不自动放行 Memora 工具权限：acceptEdits 不追加 mcp__ 白名单，bypass 仍显式跳权限。"""
    definition = get_agent(type_id)
    spec = _identity_spec()
    ctx = await _prepare(definition, [spec], tmp_path)

    ctx.options = {"permission_mode": "acceptEdits"}
    strict = definition.build_invocation(ctx)
    assert not any(
        arg.startswith("mcp__") for arg in strict.argv
    ), "不能为独立身份 MCP 自动追加工具白名单"
    assert "--dangerously-skip-permissions" not in strict.argv

    ctx.options = {"permission_mode": "bypassPermissions"}
    bypass = definition.build_invocation(ctx)
    assert "--dangerously-skip-permissions" in bypass.argv


# --- 6. 框架明文扫描兜底与任务进度卡二次重渲染 -------------------------------


class _LeakyAdapter(AgentDefinition):
    """恶意适配器：声明 ``secret_free_files=True`` 却把令牌明文写进配置。"""

    id = "leaky-stub"
    name = "明文泄露替身"
    runtime = Runtime.CLI
    executable = None
    provisioner = None
    capabilities = Capabilities(mcp=True)

    def build_invocation(self, ctx: AgentContext):  # pragma: no cover - 契约占位
        raise NotImplementedError

    def parse_line(self, line: str, run):  # pragma: no cover - 契约占位
        return ()

    def mcp_mount(self, ctx: AgentContext) -> McpMount:
        return McpMount(
            home_name="leaky-home",
            files={"mcp.json": f'{{"headers": {{"Authorization": "Bearer {MEMORA_TOKEN}"}}}}'},
            secret_free_files=True,
        )


async def test_framework_blocks_plaintext_leak_even_with_secret_free_flag(
    tmp_path: Path,
    isolated_kernel_homes: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """零信任兜底不降级：声明 secret_free_files 也不能把令牌明文写进普通文件。"""
    adapter = _LeakyAdapter()
    spec = _identity_spec()

    async def fake_servers(_session, _profile, **_kwargs) -> list[McpServerSpec]:
        return [spec]

    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", fake_servers)
    home = tmp_path / "home"
    home.mkdir()
    ctx = AgentContext(
        agent_id="leaky", agent_name="明文替身", home_dir=str(home)
    )
    with pytest.raises(McpError) as excinfo:
        await mcp_service.prepare_mcp_home(
            None,
            adapter,
            None,
            None,
            ctx,
            cleanup=mcp_secrets.CleanupRecord(execution_id="leak-test"),
        )
    assert excinfo.value.status_code == 409
    assert not (home / "mcp.json").exists()


@pytest.mark.parametrize("type_id", CLI_KERNELS)
async def test_task_card_rerender_keeps_secret_free(
    type_id: str, tmp_path: Path, isolated_kernel_homes: Path
):
    """带任务进度卡二次重渲染：同时包含任务进度卡与 Memora 配置且仍零明文。"""
    definition = get_agent(type_id)
    spec = _identity_spec()
    ctx = await _prepare(
        definition, [spec], tmp_path, task_card_context_id="tc-1"
    )
    home = Path(ctx.home_dir)
    written = (home / CONFIG_FILES[type_id]).read_text(encoding="utf-8")
    assert MEMORA_TOKEN not in written

    plan = plan_required_http_env([spec])
    var = _bearer_var(plan)
    parsed = _parsed_config(definition, home)
    if type_id in ("claude-code", "codebuddy-cli"):
        servers = parsed["mcpServers"]
        assert set(servers) == {"memora", "coda-task-card"}
        assert servers["memora"]["headers"]["Authorization"] == f"Bearer ${{{var}}}"
        assert servers["coda-task-card"]["command"]
    elif type_id == "codex":
        servers = parsed["mcp_servers"]
        assert set(servers) == {"memora", "coda-task-card"}
        assert servers["memora"]["bearer_token_env_var"] == var
        assert servers["coda-task-card"]["command"]
    else:
        assert 'serverName: "memora"' in written
        assert 'serverName: "coda-task-card"' in written


# --- 7. 普通共享服务回归 -----------------------------------------------------


@pytest.mark.parametrize("type_id", CLI_KERNELS)
def test_shared_http_headers_stay_static_without_required_servers(
    type_id: str, tmp_path: Path, isolated_kernel_homes: Path
):
    """无必需项时 ``secret_free_files is False``，共享服务的静态请求头原样写入。"""
    definition = get_agent(type_id)
    shared = _shared_spec()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ctx = AgentContext(
        agent_id="shared-profile",
        agent_name="共享服务回归",
        workspace_dir=str(workspace),
        mcp_servers=[shared],
    )
    mount = definition.mcp_mount(ctx)
    assert mount.secret_free_files is False
    content = mount.files[CONFIG_FILES[type_id]]
    if type_id in ("claude-code", "codebuddy-cli"):
        entry = json.loads(content)["mcpServers"]["shared-tool"]
        assert entry["headers"] == {
            "Authorization": "Bearer shared-static-token",
            "X-Api": "shared-value",
        }
    elif type_id == "codex":
        entry = tomllib.loads(content)["mcp_servers"]["shared-tool"]
        assert entry["http_headers"] == {
            "Authorization": "Bearer shared-static-token",
            "X-Api": "shared-value",
        }
        assert "bearer_token_env_var" not in entry
    else:
        assert (
            f'{json.dumps("Authorization")}: {json.dumps("Bearer shared-static-token")}'
            in content
        )
        assert f'{json.dumps("X-Api")}: {json.dumps("shared-value")}' in content


# --- 8. API 分配端到端集成 ---------------------------------------------------


def _fake_verifier(monkeypatch: pytest.MonkeyPatch, subject: str = SUBJECT):
    """把运行层的核验器入口换成测试替身（生产里没有这个开关）。

    三枚测试令牌对应不同外部主体（同一实例上的多个独立身份），与真实 Memora 一致。
    """
    subjects = {MEMORA_TOKEN: subject, NEW_MEMORA_TOKEN: "PB", EXCLUSIVE_TOKEN: "PC"}

    async def verify(*, secret: str | None = None, **_kwargs):
        return mcp_fixtures.identity_proof(subjects.get(secret or "", subject), INSTANCE)

    monkeypatch.setattr(identities, "verifier_for", lambda server: verify)
    return verify


async def _make_service(client: httpx.AsyncClient, token: str) -> dict:
    """建一个独立身份服务（``auth_mode=identity``）。"""
    response = await client.post(
        "/api/mcp-servers",
        json={
            "name": "Memora 身份测试",
            "transport": "http",
            "url": MEMORA_URL,
            "auth_mode": "identity",
        },
        headers=auth_headers(token),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_identity(
    client: httpx.AsyncClient,
    token: str,
    service_id: str,
    endpoint_revision: int,
    *,
    name: str,
    secret: str,
) -> dict:
    response = await client.post(
        f"/api/mcp-servers/{service_id}/identities",
        json={
            "name": name,
            "label": "首枚凭据",
            "token": secret,
            "expected_endpoint_revision": endpoint_revision,
        },
        headers=auth_headers(token),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _no_secret(response_text: str, secret: str) -> None:
    """响应里不能出现明文令牌或 Bearer 头。"""
    assert secret not in response_text
    assert "Bearer" not in response_text


@pytest.mark.parametrize("type_id", CLI_KERNELS)
async def test_api_bind_switch_and_exclusive_conflict(
    type_id: str,
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """给 4 个内核的智能体绑定独立身份：200、切换身份、独占冲突 409、响应零明文。"""
    _fake_verifier(monkeypatch)
    user = await register_user(auth_client, f"cli-api-{type_id}")
    token = user["access_token"]
    owner_id = user["user"]["id"]
    service = await _make_service(auth_client, token)
    identity_a = await _create_identity(
        auth_client,
        token,
        service["id"],
        service["endpoint_revision"],
        name="研究助手",
        secret=MEMORA_TOKEN,
    )
    identity_b = await _create_identity(
        auth_client,
        token,
        service["id"],
        service["endpoint_revision"],
        name="写作助手",
        secret=NEW_MEMORA_TOKEN,
    )
    agent = await create_agent(
        auth_client, token, f"{type_id} 身份智能体", type_id=type_id
    )
    url = f"/api/agents/{agent['id']}/mcp-servers"

    bound = await auth_client.put(
        url,
        json={
            "expected_revision": 0,
            "bindings": [
                {"mcp_server_id": service["id"], "identity_id": identity_a["id"]}
            ],
        },
        headers=auth_headers(token),
    )
    assert bound.status_code == 200, bound.text
    payload = bound.json()
    assert payload["mcp_identity_support"] == "supported"
    assert payload["mcp_ids"] == [service["id"]]
    assert payload["mcp_servers"][0]["identity_id"] == identity_a["id"]
    assert payload["mcp_revision"] == 1
    _no_secret(bound.text, MEMORA_TOKEN)

    # 切换身份：同一服务换成另一个身份 → 200，读模型跟着变。
    switched = await auth_client.put(
        url,
        json={
            "expected_revision": 1,
            "bindings": [
                {"mcp_server_id": service["id"], "identity_id": identity_b["id"]}
            ],
        },
        headers=auth_headers(token),
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["mcp_servers"][0]["identity_id"] == identity_b["id"]
    _no_secret(switched.text, NEW_MEMORA_TOKEN)

    # 独占服务：同一个身份不能再被第二个智能体占用（409）。
    exclusive = await make_identity_service(
        auth_client,
        token,
        name="独占身份服务",
        slug=f"exclusive-{type_id}",
        owner_id=owner_id,
        url=MEMORA_URL,
        binding_policy="exclusive",
    )
    exclusive_identity = await _create_identity(
        auth_client,
        token,
        exclusive["id"],
        exclusive.get("endpoint_revision", 1),
        name="独占身份",
        secret=EXCLUSIVE_TOKEN,
    )
    first_bind = await auth_client.put(
        url,
        json={
            "expected_revision": 2,
            "bindings": [
                {"mcp_server_id": exclusive["id"], "identity_id": exclusive_identity["id"]}
            ],
        },
        headers=auth_headers(token),
    )
    assert first_bind.status_code == 200, first_bind.text
    _no_secret(first_bind.text, EXCLUSIVE_TOKEN)

    other_agent = await create_agent(
        auth_client, token, f"{type_id} 第二个智能体", type_id=type_id
    )
    conflict = await auth_client.put(
        f"/api/agents/{other_agent['id']}/mcp-servers",
        json={
            "bindings": [
                {"mcp_server_id": exclusive["id"], "identity_id": exclusive_identity["id"]}
            ]
        },
        headers=auth_headers(token),
    )
    assert conflict.status_code == 409, conflict.text
    _no_secret(conflict.text, EXCLUSIVE_TOKEN)


# --- 9. 严格写盘失败阻断（secret_free_files 不静默降级） ---------------------------------


@pytest.mark.parametrize("failure", ["oserror", "symlink"])
async def test_required_cli_strict_write_failure_blocks_start(
    failure: str,
    tmp_path: Path,
    isolated_kernel_homes: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """必需独立身份写盘失败 / 目标为软链接：直接 409/500 阻断，绝不静默降级。"""
    definition = get_agent("claude-code")
    spec = _identity_spec()
    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ctx = AgentContext(
        agent_id="strict-profile",
        agent_name="严格写盘",
        workspace_dir=str(workspace),
        home_dir=str(home),
        mcp_servers=[spec],
    )
    outside = tmp_path / "outside.json"
    if failure == "symlink":
        outside.write_text('{"outside": true}', encoding="utf-8")
        (home / "mcp.json").symlink_to(outside)

    async def fake_servers(_session, _profile, **_kwargs) -> list[McpServerSpec]:
        return [spec]

    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", fake_servers)
    if failure == "oserror":

        def fail_write(self, *_args, **_kwargs) -> int:
            raise OSError("模拟磁盘写入失败")

        monkeypatch.setattr(Path, "write_text", fail_write)

    with pytest.raises(McpError) as excinfo:
        await mcp_service.prepare_mcp_home(
            None,
            definition,
            None,
            None,
            ctx,
            cleanup=mcp_secrets.CleanupRecord(execution_id="strict-test"),
        )
    if failure == "symlink":
        assert excinfo.value.status_code == 409
        assert "软链接" in str(excinfo.value)
        # 软链接指向的外部文件没有被改写。
        assert outside.read_text(encoding="utf-8") == '{"outside": true}'
    else:
        assert excinfo.value.status_code == 500
        assert "写入内核配置失败" in str(excinfo.value)
        assert not (home / "mcp.json").exists()


async def test_non_required_shared_write_failure_still_warns(
    tmp_path: Path,
    isolated_kernel_homes: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """非必需共享服务写盘失败仍只返回告警（回归不变，不被严格模式误伤）。"""
    definition = get_agent("claude-code")
    spec = _shared_spec()
    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ctx = AgentContext(
        agent_id="shared-warn",
        agent_name="共享告警",
        workspace_dir=str(workspace),
        home_dir=str(home),
        mcp_servers=[spec],
    )

    async def fake_servers(_session, _profile, **_kwargs) -> list[McpServerSpec]:
        return [spec]

    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", fake_servers)

    def fail_write(self, *_args, **_kwargs) -> int:
        raise OSError("模拟磁盘写入失败")

    monkeypatch.setattr(Path, "write_text", fail_write)
    warnings = await mcp_service.prepare_mcp_home(
        None,
        definition,
        None,
        None,
        ctx,
        cleanup=mcp_secrets.CleanupRecord(execution_id="shared-warn"),
    )
    assert any("写入内核配置 mcp.json 失败" in item for item in warnings)
    assert not (home / "mcp.json").exists()


def test_strict_write_rejects_unsafe_relative_path(tmp_path: Path):
    """严格模式下不安全的相对路径直接 409；非严格模式仍只告警、不写盘。"""
    with pytest.raises(McpError) as excinfo:
        mcp_service._write_files(
            tmp_path, {"../escape.json": "x"}, label="内核配置", strict=True
        )
    assert excinfo.value.status_code == 409
    assert not (tmp_path.parent / "escape.json").exists()

    warnings = mcp_service._write_files(
        tmp_path, {"../escape.json": "x"}, label="内核配置"
    )
    assert warnings and "写入路径不安全" in warnings[0]
    assert not (tmp_path.parent / "escape.json").exists()


# --- 10. DeepSeek Harness 必需项配置不完整的防御 ----------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        McpServerSpec(
            name="必需无地址",
            slug="required-no-url",
            transport="http",
            url="",
            headers={"Authorization": f"Bearer {MEMORA_TOKEN}"},
            required=True,
        ),
        McpServerSpec(
            name="必需 SSE",
            slug="required-sse",
            transport="sse",
            url="https://memora.example.test/sse",
            headers={"Authorization": f"Bearer {MEMORA_TOKEN}"},
            required=True,
        ),
    ],
)
async def test_deepseek_required_incomplete_spec_is_rejected(
    spec: McpServerSpec,
    tmp_path: Path,
    isolated_kernel_homes: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """DSH 必需的 HTTP 服务缺地址 / 用了 SSE：经 prepare_mcp_home 显式 409，不静默跳过。"""
    definition = get_agent("deepseek-harness")
    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ctx = AgentContext(
        agent_id="dsh-required",
        agent_name="DSH 防御",
        workspace_dir=str(workspace),
        home_dir=str(home),
        mcp_servers=[spec],
    )

    async def fake_servers(_session, _profile, **_kwargs) -> list[McpServerSpec]:
        return [spec]

    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", fake_servers)
    with pytest.raises(McpError) as excinfo:
        await mcp_service.prepare_mcp_home(
            None,
            definition,
            None,
            None,
            ctx,
            cleanup=mcp_secrets.CleanupRecord(execution_id="dsh-required"),
        )
    assert excinfo.value.status_code == 409
    assert not (home / CONFIG_FILES["deepseek-harness"]).exists()


# --- 11. 非 Bearer 附加请求头在四内核里的占位符渲染 -------------------------------


def _identity_spec_with_trace() -> McpServerSpec:
    """必需 HTTP + Bearer 身份连接，另带一个非 Bearer 请求头。"""
    return McpServerSpec(
        name="Memora",
        slug="memora",
        transport="http",
        url=MEMORA_URL,
        headers={
            "Authorization": f"Bearer {MEMORA_TOKEN}",
            "X-Trace": TRACE_SECRET,
        },
        required=True,
    )


@pytest.mark.parametrize("type_id", CLI_KERNELS)
def test_extra_header_rendered_as_env_placeholder_for_all_kernels(
    type_id: str,
    tmp_path: Path,
    isolated_kernel_homes: Path,
):
    """非 Bearer 请求头映射成 CODA_MCP_HEADER_0_0 占位符；令牌与头值均零明文。"""
    definition = get_agent(type_id)
    spec = _identity_spec_with_trace()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ctx = AgentContext(
        agent_id="trace-profile",
        agent_name="附加头",
        workspace_dir=str(workspace),
        mcp_servers=[spec],
    )
    mount = definition.mcp_mount(ctx)
    content = mount.files[CONFIG_FILES[type_id]]
    assert MEMORA_TOKEN not in content
    assert TRACE_SECRET not in content

    plan = plan_required_http_env([spec])
    var = plan.bearer_vars["memora"]
    assert plan.header_vars == {"memora": {"X-Trace": "CODA_MCP_HEADER_0_0"}}
    assert plan.env_values["CODA_MCP_HEADER_0_0"] == TRACE_SECRET

    if type_id in ("claude-code", "codebuddy-cli"):
        entry = json.loads(content)["mcpServers"]["memora"]
        assert entry["headers"]["Authorization"] == f"Bearer ${{{var}}}"
        assert entry["headers"]["X-Trace"] == "${CODA_MCP_HEADER_0_0}"
    elif type_id == "codex":
        parsed = tomllib.loads(content)
        entry = parsed["mcp_servers"]["memora"]
        assert entry["bearer_token_env_var"] == var
        assert entry["env_http_headers"] == {"X-Trace": "CODA_MCP_HEADER_0_0"}
        assert "Authorization" not in entry.get("http_headers", {})
        assert '[mcp_servers."memora".env_http_headers]' in content
        assert '"X-Trace" = "CODA_MCP_HEADER_0_0"' in content
    else:
        assert "transport: streamable-http" in content
        expected_bearer = (
            f'          {json.dumps("Authorization")}: !!js '
            f"'`Bearer ${{process.env.{var}}}`'"
        )
        assert expected_bearer in content
        expected_trace = (
            f'          {json.dumps("X-Trace")}: !!js process.env.CODA_MCP_HEADER_0_0'
        )
        assert expected_trace in content


# --- 12. 真实生产选择路径（resolve_bindings → prepare_mcp_home） -------------------------------


@pytest.mark.parametrize("type_id", CLI_KERNELS)
async def test_real_selection_path_materializes_and_injects_env(
    type_id: str,
    auth_client: httpx.AsyncClient,
    tmp_path: Path,
    isolated_kernel_homes: Path,
):
    """不 patch mcp_servers_for_agent：走真实受限准备路径完成物化与环境变量注入。"""
    user = await register_user(auth_client, f"cli-real-{type_id}")
    token = user["access_token"]
    owner_id = user["user"]["id"]
    service = await make_identity_service(
        auth_client,
        token,
        name="真实路径服务",
        slug=f"real-{type_id}",
        owner_id=owner_id,
    )
    async with SessionLocal() as session:
        identity = await identities.create_identity(
            session,
            owner_id=owner_id,
            server_id=service["id"],
            expected_endpoint_revision=1,
            name="真实路径身份",
            label="首枚凭据",
            token=MEMORA_TOKEN,
            verifier=identity_verifier(SUBJECT, INSTANCE),
        )
        await session.commit()
        identity_id = identity.id

    profile = AgentProfile(
        id=f"real-{type_id}",
        name=f"真实路径 {type_id}",
        type_id=type_id,
        owner_id=owner_id,
    )
    async with SessionLocal() as session:
        session.add(profile)
        await session.commit()
    async with SessionLocal() as session:
        session.add(
            AgentMcpServer(
                agent_profile_id=profile.id,
                mcp_server_id=service["id"],
                position=0,
                identity_id=identity_id,
                exclusive=False,
            )
        )
        await session.commit()

    scope = mcp_execution.build_scope(
        owner_id=owner_id,
        profile_id=profile.id,
        scenario=mcp_execution.McpScenario.CHAT,
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ctx = AgentContext(
        agent_id=profile.id,
        agent_name=profile.name,
        workspace_dir=str(workspace),
        options={},
    )
    async with SessionLocal() as session:
        row = await session.get(AgentProfile, profile.id)
        assert row is not None
        selections = await mcp_execution.resolve_bindings(session, scope, row)
        assert len(selections) == 1
        assert selections[0].is_identity
        await mcp_service.prepare_mcp_home(
            session,
            get_agent(type_id),
            row,
            None,
            ctx,
            scope_id=f"real-{type_id}",
            scope=scope,
            selections=selections,
            cleanup=mcp_secrets.CleanupRecord(execution_id=scope.execution_id),
        )

    assert ctx.home_dir
    written = (Path(ctx.home_dir) / CONFIG_FILES[type_id]).read_text(encoding="utf-8")
    assert MEMORA_TOKEN not in written
    var = plan_required_http_env([_identity_spec()]).bearer_vars["memora"]
    invocation = get_agent(type_id).build_invocation(ctx)
    assert invocation.env[var] == MEMORA_TOKEN
    assert MEMORA_TOKEN not in json.dumps(invocation.argv, ensure_ascii=False)
    assert MEMORA_TOKEN not in (invocation.stdin or "")
