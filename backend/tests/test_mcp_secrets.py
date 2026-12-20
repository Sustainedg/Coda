"""T07 · 含密 MCP 产物的受管写入与清理。

按《工程实施手册》T07 §7.3 第 2、3 条验证：

* 权限：目录 0700、文件 0600（POSIX）；权限校验不过就拒绝；
* 原子替换：同目录私有临时文件 → 校验 → 原子替换（不留半截文件）；
* 清理记录：只有相对路径、执行 id 与文件指纹，**没有配置正文**；
* 异常清理：准备失败时当场清掉本轮产物；
* 遗留清理：下一轮复用前清掉上一轮的遗留；清不掉就不许复用；
* 并发隔离：同一个隔离目录不允许并发复用；
* 只清本轮产物：绝不动技能、会话或用户文件。

真实 CLI 内核继续保持 ``unknown``（不开放）——这里用**测试适配器**验证机制本身。
"""
from __future__ import annotations

import stat
from pathlib import Path

import pytest

from app.agents.base import AgentContext, AgentDefinition, Capabilities, Runtime
from app.agents.mcp import McpMount
from app.runtime import mcp as mcp_service
from app.runtime import mcp_secrets
from app.runtime.mcp_common import McpError

SECRET_TEXT = "合成令牌内容-不得出现在任何日志或响应里"


class _SecretAdapter(AgentDefinition):
    """声明了一个**含密**产物文件的测试适配器。

    真实 CLI 内核暂时不能声明这个（能力判断仍是 ``unknown``），这里只验证
    平台的受管写入与清理机制本身。
    """

    id = "secret-stub"
    name = "含密替身内核"
    runtime = Runtime.CLI
    executable = None
    provisioner = None
    capabilities = Capabilities(mcp=True)

    def build_invocation(self, ctx: AgentContext):  # pragma: no cover - 契约占位
        raise NotImplementedError

    def parse_line(self, line: str, run):  # pragma: no cover - 契约占位
        return ()

    def mcp_mount(self, ctx: AgentContext) -> McpMount | None:
        return McpMount(
            home_name="secret-home",
            files={
                "普通配置.json": '{"普通": true}',
                "mcp/secrets.json": '{"token": "' + SECRET_TEXT + '"}',
            },
            sensitive_files=("mcp/secrets.json",),
        )


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# --- 受管写入 -----------------------------------------------------------------


async def test_managed_files_use_private_permissions(tmp_path: Path):
    """目录 0700、文件 0600。"""
    home = tmp_path / "home"
    record = mcp_secrets.CleanupRecord(execution_id="exec-1")
    warnings = mcp_secrets.write_managed_files(
        home, {"mcp/secrets.json": SECRET_TEXT}, record=record
    )
    assert warnings == []
    target = home / "mcp" / "secrets.json"
    assert target.read_text(encoding="utf-8") == SECRET_TEXT
    assert _mode(home / "mcp") == 0o700
    assert _mode(target) == 0o600


async def test_managed_write_is_atomic_and_leaves_no_temp_file(tmp_path: Path):
    """同目录私有临时文件 → 校验 → 原子替换：目录里不留半截文件。"""
    home = tmp_path / "home"
    home.mkdir()
    record = mcp_secrets.CleanupRecord(execution_id="exec-1")
    mcp_secrets.write_managed_files(home, {"a.json": "第一版"}, record=record)
    # 第二轮：覆盖同一个文件。
    # 第二轮：先清掉上一轮的遗留（真实流程就是这样），再写。
    assert mcp_secrets.clear_leftovers(home) == []
    record2 = mcp_secrets.CleanupRecord(execution_id="exec-2")
    mcp_secrets.write_managed_files(home, {"a.json": "第二版"}, record=record2)
    assert (home / "a.json").read_text(encoding="utf-8") == "第二版"
    leftovers = [p.name for p in home.iterdir() if ".coda-tmp-" in p.name]
    assert leftovers == []


async def test_managed_write_rejects_unsafe_paths(tmp_path: Path):
    """绝对路径、越界路径、软链接 → 一律拒绝，不写。"""
    home = tmp_path / "home"
    home.mkdir()
    record = mcp_secrets.CleanupRecord(execution_id="exec-1")
    for path in ("/etc/passwd", "../外面.json", mcp_secrets.MANIFEST_NAME):
        with pytest.raises(McpError, match="不安全"):
            mcp_secrets.write_managed_files(home, {path: "越界"}, record=record)
    assert record.is_empty()


async def test_managed_write_refuses_a_file_it_cannot_own(tmp_path: Path):
    """目标已存在且不在本轮记录里 → 无法确认归属，拒绝覆盖。"""
    home = tmp_path / "home"
    home.mkdir()
    (home / "a.json").write_text("别人的文件", encoding="utf-8")
    record = mcp_secrets.CleanupRecord(execution_id="exec-1")
    with pytest.raises(McpError, match="无法确认归属"):
        mcp_secrets.write_managed_files(home, {"a.json": "新的"}, record=record)
    assert (home / "a.json").read_text(encoding="utf-8") == "别人的文件"


async def test_managed_write_refuses_symlinked_targets(tmp_path: Path):
    """目标是软链接 → 拒绝（不能顺着链接写到别处）。"""
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("原样", encoding="utf-8")
    (home / "link.json").symlink_to(outside)
    record = mcp_secrets.CleanupRecord(execution_id="exec-1")
    with pytest.raises(McpError, match="不安全"):
        mcp_secrets.write_managed_files(home, {"link.json": "改写"}, record=record)
    assert outside.read_text(encoding="utf-8") == "原样"


# --- 清理记录与清理 -----------------------------------------------------------


async def test_cleanup_record_has_no_secrets(tmp_path: Path):
    """清理记录里只有相对路径、执行 id 与指纹 —— **没有配置正文**。"""
    home = tmp_path / "home"
    record = mcp_secrets.CleanupRecord(execution_id="exec-1")
    mcp_secrets.write_managed_files(home, {"a.json": SECRET_TEXT}, record=record)
    text = repr(record)
    assert SECRET_TEXT not in text
    assert record.execution_id == "exec-1"
    assert record.relatives() == ["a.json"]
    # 清单文件里同样没有正文。
    manifest = (home / mcp_secrets.MANIFEST_NAME).read_text(encoding="utf-8")
    assert SECRET_TEXT not in manifest


async def test_cleanup_removes_only_this_round(tmp_path: Path):
    """清理只针对本轮登记过的产物：别的文件（技能 / 会话）不动。"""
    home = tmp_path / "home"
    home.mkdir()
    (home / "技能.md").write_text("技能内容", encoding="utf-8")
    (home / "会话.json").write_text("会话内容", encoding="utf-8")
    record = mcp_secrets.CleanupRecord(execution_id="exec-1")
    mcp_secrets.write_managed_files(home, {"a.json": SECRET_TEXT}, record=record)
    warnings = mcp_secrets.cleanup_managed_files(home, record)
    assert warnings == []
    assert not (home / "a.json").exists()
    assert (home / "技能.md").exists()
    assert (home / "会话.json").exists()
    # 幂等：再清一次不报错。
    assert mcp_secrets.cleanup_managed_files(home, record) == []


async def test_cleanup_leaves_modified_files_alone(tmp_path: Path):
    """文件被改动过 → 不删，只给一条告警（不误删内核改过的内容）。"""
    home = tmp_path / "home"
    record = mcp_secrets.CleanupRecord(execution_id="exec-1")
    mcp_secrets.write_managed_files(home, {"a.json": "原内容"}, record=record)
    (home / "a.json").write_text("被改过了", encoding="utf-8")
    warnings = mcp_secrets.cleanup_managed_files(home, record)
    assert warnings and "已被改动" in warnings[0]
    assert (home / "a.json").exists()


async def test_leftovers_from_a_previous_round_are_cleared(tmp_path: Path):
    """上一轮遗留的产物：下一轮复用前清掉。"""
    home = tmp_path / "home"
    record = mcp_secrets.CleanupRecord(execution_id="exec-1")
    mcp_secrets.write_managed_files(home, {"a.json": SECRET_TEXT}, record=record)
    # 模拟进程崩溃：文件与清单都留在盘上。
    assert (home / "a.json").exists()
    assert (home / mcp_secrets.MANIFEST_NAME).exists()
    warnings = mcp_secrets.clear_leftovers(home)
    assert warnings == []
    assert not (home / "a.json").exists()
    assert not (home / mcp_secrets.MANIFEST_NAME).exists()


async def test_unreadable_manifest_blocks_reuse(tmp_path: Path):
    """清单读不出来 → 不许复用这个目录（不能盲删）。"""
    home = tmp_path / "home"
    home.mkdir()
    (home / mcp_secrets.MANIFEST_NAME).write_text("不是 JSON", encoding="utf-8")
    with pytest.raises(McpError) as excinfo:
        mcp_secrets.clear_leftovers(home)
    assert excinfo.value.status_code == 409


# --- 并发隔离 -----------------------------------------------------------------


async def test_concurrent_use_of_one_home_is_rejected(tmp_path: Path):
    """同一个隔离目录不允许并发复用。"""
    home = tmp_path / "home"
    async with mcp_secrets.home_guard(home):
        with pytest.raises(McpError) as excinfo:
            async with mcp_secrets.home_guard(home):
                pass
        assert excinfo.value.status_code == 409
    # 退出后可以再次使用。
    async with mcp_secrets.home_guard(home):
        pass


# --- 门面集成 -----------------------------------------------------------------


@pytest.fixture
def _no_mcp_assignment(monkeypatch):
    """旧路径会查智能体的分配；这里没有分配，直接短路成空。"""

    async def _fake(_session, _profile, **_kwargs):
        return []

    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", _fake)


async def test_prepare_mcp_home_writes_secret_files_as_managed(
    tmp_path: Path, _no_mcp_assignment
):
    """门面：含密文件走受管路径，普通文件照旧。"""
    home = tmp_path / "home"
    definition = _SecretAdapter()
    ctx = AgentContext(
        agent_id="a1", agent_name="含密替身", home_dir=str(home), options={}
    )
    record = mcp_secrets.CleanupRecord(execution_id="exec-1")
    warnings = await mcp_service.prepare_mcp_home(
        None, definition, None, None, ctx, cleanup=record
    )
    assert warnings == []
    secret = home / "mcp" / "secrets.json"
    assert secret.exists()
    assert _mode(secret) == 0o600
    assert _mode(home / "mcp") == 0o700
    # 普通文件按旧口径写（0600，但不在清理记录里）。
    plain = home / "普通配置.json"
    assert plain.exists()
    assert record.relatives() == ["mcp/secrets.json"]
    # 清理记录里没有正文。
    assert SECRET_TEXT not in repr(record)
    assert mcp_secrets.cleanup_managed_files(home, record) == []


async def test_prepare_mcp_home_refuses_secret_files_without_a_record(
    tmp_path: Path, _no_mcp_assignment
):
    """没有本轮清理记录 → 拒绝启动（不能留下无法清理的含密文件）。"""
    home = tmp_path / "home"
    definition = _SecretAdapter()
    ctx = AgentContext(
        agent_id="a1", agent_name="含密替身", home_dir=str(home), options={}
    )
    with pytest.raises(McpError) as excinfo:
        await mcp_service.prepare_mcp_home(None, definition, None, None, ctx)
    assert excinfo.value.status_code == 409
    assert not (home / "mcp" / "secrets.json").exists()


async def test_prepare_mcp_home_clears_leftovers_before_writing(
    tmp_path: Path, _no_mcp_assignment
):
    """复用目录时先清掉上一轮的遗留。"""
    home = tmp_path / "home"
    stale = mcp_secrets.CleanupRecord(execution_id="exec-old")
    mcp_secrets.write_managed_files(home, {"mcp/secrets.json": "旧内容"}, record=stale)
    definition = _SecretAdapter()
    ctx = AgentContext(
        agent_id="a1", agent_name="含密替身", home_dir=str(home), options={}
    )
    record = mcp_secrets.CleanupRecord(execution_id="exec-new")
    await mcp_service.prepare_mcp_home(
        None, definition, None, None, ctx, cleanup=record
    )
    # 遗留被清掉后重新写入本轮的内容。
    assert (home / "mcp" / "secrets.json").read_text(encoding="utf-8") != "旧内容"
    assert record.relatives() == ["mcp/secrets.json"]
    assert mcp_secrets.cleanup_managed_files(home, record) == []


async def test_rejected_guard_does_not_unlink_another_process_lock(tmp_path: Path):
    """没有拿到锁的进程不能删除占用者的锁。"""
    lock = tmp_path / mcp_secrets.LOCK_NAME
    lock.write_text("另一运行", encoding="utf-8")
    with pytest.raises(McpError):
        async with mcp_secrets.home_guard(tmp_path):
            pytest.fail("重复获得目录锁")
    assert lock.read_text(encoding="utf-8") == "另一运行"


async def test_home_stays_reserved_until_client_cleanup(tmp_path: Path):
    """准备完成后仍有内核在使用该目录，包括另一轮空分配的情况。"""
    context = AgentContext(agent_id="p", agent_name="测试", home_dir=str(tmp_path))
    record = mcp_secrets.CleanupRecord("first")
    await mcp_service.prepare_mcp_home(
        None, _SecretAdapter(), None, None, context, selections=[], cleanup=record
    )
    try:
        with pytest.raises(McpError):
            async with mcp_secrets.home_guard(tmp_path):
                pytest.fail("运行还没有结束就释放了锁")
    finally:
        mcp_secrets.cleanup_managed_files(tmp_path, record)
    async with mcp_secrets.home_guard(tmp_path):
        assert not (tmp_path / "mcp/secrets.json").exists()


async def test_late_cleanup_does_not_remove_identical_new_generation(tmp_path: Path):
    first = mcp_secrets.CleanupRecord("old")
    second = mcp_secrets.CleanupRecord("new")
    for record in (first, second):
        mcp_secrets.clear_leftovers(tmp_path)
        mcp_secrets.write_managed_files(tmp_path, {"a": SECRET_TEXT}, record=record)
    mcp_secrets.cleanup_managed_files(tmp_path, first)
    assert (tmp_path / "a").exists()
    assert mcp_secrets.load_manifest(tmp_path)["execution_id"] == "new"
    assert mcp_secrets.cleanup_managed_files(tmp_path, second) == []


@pytest.mark.parametrize("failure", ["second", "manifest"])
async def test_publish_failure_rolls_back_the_whole_mount(tmp_path: Path, monkeypatch, failure):
    """第二个文件或清单发布失败，门面必须阻止启动。"""
    import os

    mount = McpMount(
        home_name="test", files={"a": SECRET_TEXT, "b": SECRET_TEXT}, sensitive_files=("a", "b")
    )
    adapter = _SecretAdapter()
    monkeypatch.setattr(adapter, "mcp_mount", lambda ctx: mount)
    replace = os.replace

    def fail_replace(src, dest):
        if Path(dest).name == ("b" if failure == "second" else mcp_secrets.MANIFEST_NAME):
            raise OSError("模拟写入故障")
        return replace(src, dest)

    monkeypatch.setattr(os, "replace", fail_replace)
    record = mcp_secrets.CleanupRecord("fail")
    ctx = AgentContext(agent_id="p", agent_name="测试", home_dir=str(tmp_path))
    with pytest.raises(McpError):
        await mcp_service.prepare_mcp_home(
            None, adapter, None, None, ctx, selections=[], cleanup=record
        )
    assert not list(tmp_path.iterdir())
    assert record.is_empty()
    async with mcp_secrets.home_guard(tmp_path):
        pass


async def test_modified_managed_file_blocks_next_run(tmp_path: Path):
    record = mcp_secrets.CleanupRecord("modified")
    mcp_secrets.write_managed_files(tmp_path, {"a": SECRET_TEXT}, record=record)
    (tmp_path / "a").write_text("内核修改过的文件", encoding="utf-8")
    assert mcp_secrets.cleanup_managed_files(tmp_path, record)
    with pytest.raises(McpError):
        mcp_secrets.clear_leftovers(tmp_path)
    assert (tmp_path / "a").exists()
    assert (tmp_path / mcp_secrets.MANIFEST_NAME).exists()


@pytest.mark.parametrize("cancel", [False, True])
async def test_background_failure_before_consume_cleans_first(tmp_path: Path, monkeypatch, cancel):
    """第一次读取对话前失败或取消，先清目录，再解占用。"""
    import asyncio
    from types import SimpleNamespace
    from app.runtime import service
    from app.runtime.manager import ActiveRun

    record = mcp_secrets.CleanupRecord("before-stream", home=str(tmp_path))
    mcp_secrets.write_managed_files(tmp_path, {"a": SECRET_TEXT}, record=record)
    run = ActiveRun("test-run", "test-conversation", "测试")
    prepared = SimpleNamespace(run=run, trace=None, mcp_cleanup=record)
    states = []

    def fail_session():
        if cancel:
            raise asyncio.CancelledError
        raise RuntimeError("模拟读取失败")

    monkeypatch.setattr(service, "SessionLocal", fail_session)
    monkeypatch.setattr(service.registry, "finish", lambda *_: states.append(record.is_empty()))
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await service._execute_prepared(prepared)
    else:
        await service._execute_prepared(prepared)
    assert states == [True]
    assert not (tmp_path / "a").exists()


async def test_empty_mount_clears_orphan_without_creating_fresh_home(tmp_path: Path, monkeypatch):
    """没有新配置也要收回旧凭据，不能顺手新建隔离目录。"""
    home = tmp_path / "home"
    monkeypatch.setattr(mcp_service, "home_for", lambda *_: home)
    adapter = _SecretAdapter()
    monkeypatch.setattr(adapter, "mcp_mount", lambda ctx: McpMount(home_name="empty"))
    ctx = AgentContext(agent_id="p", agent_name="测试")
    for existing in (False, True):
        if existing:
            mcp_secrets.write_managed_files(
                home, {"a": SECRET_TEXT}, record=mcp_secrets.CleanupRecord("old")
            )
        await mcp_service.prepare_mcp_home(
            None, adapter, None, None, ctx, selections=[], scope_id="scope"
        )
        assert not (home / "a").exists()
        assert not (home / mcp_secrets.MANIFEST_NAME).exists()
        assert home.exists() == existing
        assert not ctx.home_dir


async def test_cleanup_rejects_replaced_file_with_same_content(tmp_path: Path):
    """即使内容一样，其他进程换过的文件也不能删除。"""
    record = mcp_secrets.CleanupRecord("file-identity")
    mcp_secrets.write_managed_files(tmp_path, {"a": SECRET_TEXT}, record=record)
    fresh = tmp_path / "new"
    fresh.write_text(SECRET_TEXT, encoding="utf-8")
    fresh.replace(tmp_path / "a")
    assert mcp_secrets.cleanup_managed_files(tmp_path, record)
    assert (tmp_path / "a").exists()
    with pytest.raises(McpError):
        mcp_secrets.clear_leftovers(tmp_path)


async def test_undeclared_required_cli_files_cannot_be_written(tmp_path: Path, monkeypatch):
    """测试内核误声明支持时，仍不能靠普通写入器把身份配置落到磁盘。"""
    from app.agents.mcp import McpServerSpec

    async def required(*args, **kwargs):
        return [McpServerSpec(
            name="必需", slug="required", required=True,
            headers={"Authorization": f"Bearer {SECRET_TEXT}"},
        )]

    monkeypatch.setattr(mcp_service, "mcp_servers_for_agent", required)
    adapter = _SecretAdapter()
    ctx = AgentContext(
        agent_id="p", agent_name="测试", home_dir=str(tmp_path), workspace_dir=str(tmp_path)
    )
    for mount in (
        McpMount(home_name="test", files={"a": SECRET_TEXT}),
        McpMount(home_name="test", workspace_files={"b": SECRET_TEXT}),
        McpMount(home_name="test", files={"a": SECRET_TEXT, "b": "{}"}, sensitive_files=("b",)),
    ):
        monkeypatch.setattr(adapter, "mcp_mount", lambda ctx: mount)
        with pytest.raises(McpError):
            await mcp_service.prepare_mcp_home(
                None, adapter, None, None, ctx, cleanup=mcp_secrets.CleanupRecord("missing")
            )
    assert not (tmp_path / "a").exists()
    assert not (tmp_path / "b").exists()


@pytest.mark.parametrize("limit", [800, 4000])
async def test_cli_stderr_redacted_before_tail(tmp_path: Path, limit: int):
    """子进程回显的令牌恰好跨过错误或日志截断边界时，不能留下半枚令牌。"""
    import secrets
    import sys

    from app.agents.base import Invocation
    from app.agents.mcp import McpServerSpec
    from app.runtime.manager import ActiveRun
    from app.runtime.runner import stream_cli_run

    value = secrets.token_hex(24)
    record = mcp_secrets.CleanupRecord("stderr")
    home = tmp_path / "home"
    mcp_secrets.write_managed_files(home, {"private": value}, record=record)
    spec = McpServerSpec(
        name="测试", slug="test", transport="http", required=True,
        headers={"authorization": f"Bearer {value}"},
    )

    class EchoAdapter(_SecretAdapter):
        def build_invocation(self, ctx):
            code = (
                "import sys, pathlib; value=pathlib.Path(sys.argv[1]).read_text(); "
                f"sys.stderr.write('Bearer '+value+' '+value+'x'*{limit - 24}); sys.exit(1)"
            )
            return Invocation(argv=[sys.executable, "-c", code, str(home / "private")])

    ctx = AgentContext(
        agent_id="p", agent_name="测试", workspace_dir=str(tmp_path / "workspace"),
        home_dir=str(home), mcp_servers=[spec],
    )
    run = ActiveRun("stderr", "conversation", "测试")
    try:
        events = [
            event.to_dict() async for event in stream_cli_run(EchoAdapter(), ctx, run, timeout_seconds=5)
        ]
        assert events[-1]["payload"]["status"] == "error"
        if value[-20:] in str(events):
            pytest.fail("stderr 截断后仍有部分令牌")
    finally:
        mcp_secrets.cleanup_managed_files(home, record)
