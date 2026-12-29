"""技能：解析、统一编目、智能体分配与运行时物化。

技能的相关约定见 AGENTS.md §3（契约）与 §4（扩展手册）。
"""
from __future__ import annotations

import base64
import io
import json
import os
import shutil
import zipfile
from pathlib import Path

import httpx
import pytest

import app.runtime.skills as skill_service
from app.agents import AgentContext, get_agent
from app.agents.skills import (
    SkillMount,
    SkillSpec,
    canonical_library_skill_id,
    is_library_skill_id,
    library_skill_id,
    parse_skill_dir,
    safe_skill_dirname,
    scan_skill_root,
)
from app.db import SessionLocal
from app.models import Conversation, Skill
from app.settings import get_settings
from helpers import make_gateway, make_profile

SKILL_MD = """---
name: {name}
description: {description}
{extra}---

# {name}

正文第一段。
"""


def write_skill(
    root: Path,
    slug: str,
    *,
    name: str | None = None,
    extra: str = "",
    body_extra: str = "",
) -> Path:
    directory = root / slug
    (directory / "scripts").mkdir(parents=True, exist_ok=True)
    (directory / "references").mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(
        SKILL_MD.format(name=name or slug, description=f"{slug} 的说明", extra=extra) + body_extra,
        encoding="utf-8",
    )
    (directory / "scripts" / "run.sh").write_text("echo hi\n", encoding="utf-8")
    (directory / "references" / "note.md").write_text("note\n", encoding="utf-8")
    return directory


def spec_for(
    directory: Path, *, type_id: str = "custom-cli", source_kind: str = "user"
) -> SkillSpec:
    spec = parse_skill_dir(directory, type_id=type_id, source_kind=source_kind)
    assert spec is not None
    return spec


def context(**overrides) -> AgentContext:
    data: dict = {"agent_id": "a1", "agent_name": "测试智能体", "prompt": "hi"}
    data.update(overrides)
    return AgentContext(**data)


# --- 解析 -------------------------------------------------------------------


def test_parse_skill_dir_reads_metadata_and_files(tmp_path: Path):
    directory = write_skill(
        tmp_path,
        "demo-skill",
        extra=(
            "version: 1.2.0\nauthor: 张三\nallowed-tools:\n  - Read\n  - Bash(git *)\n"
            "metadata:\n  short-description: 简短说明\n"
        ),
    )
    spec = spec_for(directory)

    assert spec.id == "custom-cli:demo-skill"
    assert spec.name == "demo-skill"
    assert spec.description == "demo-skill 的说明"
    assert spec.version == "1.2.0"
    assert spec.author == "张三"
    assert spec.allowed_tools == ["Read", "Bash(git *)"]
    assert {item.path for item in spec.files} == {
        "SKILL.md", "scripts/run.sh", "references/note.md",
    }
    assert spec.total_bytes > 0
    assert spec.fingerprint


def test_parse_skill_dir_falls_back_when_frontmatter_is_broken(tmp_path: Path):
    directory = tmp_path / "broken"
    directory.mkdir()
    (directory / "SKILL.md").write_text(
        '---\nname: "未闭合\ndescription: 坏掉的\n---\n\n# 标题\n\n这是正文第一段。\n',
        encoding="utf-8",
    )
    spec = spec_for(directory)

    # frontmatter 解析失败时退化为「目录名 + 正文第一段」，不能让整个编目崩掉。
    assert spec.name == "broken"
    assert spec.description == "这是正文第一段。"


def test_parse_skill_dir_without_skill_file_returns_none(tmp_path: Path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert parse_skill_dir(empty, type_id="custom-cli") is None


def test_scan_skill_root_ignores_symlinks_and_missing_root(tmp_path: Path):
    write_skill(tmp_path, "real")
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(tmp_path / "real", target_is_directory=True)
    except OSError:  # 某些文件系统不支持符号链接
        linked = None  # type: ignore[assignment]

    slugs = {spec.slug for spec in scan_skill_root(tmp_path, type_id="custom-cli")}
    assert "real" in slugs
    if linked is not None:
        assert "linked" not in slugs
    assert scan_skill_root(tmp_path / "不存在", type_id="custom-cli") == []


@pytest.mark.parametrize("slug", ["..", ".", "a/b", "", "有中文", "a\\b"])
def test_safe_skill_dirname_rejects_unsafe_names(slug: str):
    assert safe_skill_dirname(slug) is None


def test_safe_skill_dirname_accepts_plain_names():
    assert safe_skill_dirname("demo-skill.v2") == "demo-skill.v2"


# --- 物化 -------------------------------------------------------------------


def test_materialize_copies_skills_and_drops_stale_ones(tmp_path: Path):
    source = tmp_path / "source"
    write_skill(source, "alpha")
    write_skill(source, "beta")
    specs = [spec_for(source / "alpha"), spec_for(source / "beta")]

    home = tmp_path / "home"
    warnings = skill_service.materialize(home, SkillMount(home_name="claude-home"), specs)
    assert warnings == []
    assert (home / "skills" / "alpha" / "scripts" / "run.sh").is_file()
    assert (home / "skills" / "beta" / "SKILL.md").is_file()
    assert (home.stat().st_mode & 0o777) == 0o700

    # 取消分配后，技能必须从隔离目录里消失。
    warnings = skill_service.materialize(home, SkillMount(home_name="claude-home"), specs[:1])
    assert warnings == []
    assert (home / "skills" / "alpha").is_dir()
    assert not (home / "skills" / "beta").exists()


def test_materialize_carries_and_patches_kernel_settings(tmp_path: Path):
    source = tmp_path / "source"
    write_skill(source, "alpha")
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(
            {"env": {"ANTHROPIC_AUTH_TOKEN": "sk-x"}, "enabledPlugins": {"keep@market": True}}
        ),
        encoding="utf-8",
    )
    mount = SkillMount(
        home_name="claude-home",
        carry=[(str(settings_file), "settings.json")],
        patch={
            "settings.json": {
                "enabledPlugins": {"builtin@market": False},
                "disableBundledSkills": True,
            }
        },
    )

    home = tmp_path / "home"
    assert skill_service.materialize(home, mount, [spec_for(source / "alpha")]) == []

    data = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert data["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-x"
    assert data["enabledPlugins"] == {"keep@market": True, "builtin@market": False}
    assert data["disableBundledSkills"] is True
    assert (home / "settings.json").stat().st_mode & 0o777 == 0o600


def test_materialize_patch_none_deletes_nested_keys(tmp_path: Path):
    """补丁里的 None 表示删除配置键，用于抹掉用户配置中覆盖平台注入的项。"""
    source = tmp_path / "source"
    write_skill(source, "alpha")
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:3425",
                    "ANTHROPIC_AUTH_TOKEN": "old-token",
                    "KEEP_ME": "1",
                }
            }
        ),
        encoding="utf-8",
    )
    mount = SkillMount(
        home_name="claude-home",
        carry=[(str(settings_file), "settings.json")],
        patch={"settings.json": {"env": {"ANTHROPIC_BASE_URL": None}}},
    )

    home = tmp_path / "home"
    assert skill_service.materialize(home, mount, [spec_for(source / "alpha")]) == []
    data = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert "ANTHROPIC_BASE_URL" not in data["env"]
    assert data["env"]["ANTHROPIC_AUTH_TOKEN"] == "old-token"
    assert data["env"]["KEEP_ME"] == "1"

    # 原配置里没有 env 一节、补丁又全是删除项时，不凭空创建空节。
    plain_file = tmp_path / "plain.json"
    plain_file.write_text(json.dumps({"theme": "light"}), encoding="utf-8")
    plain_mount = SkillMount(
        home_name="claude-home",
        carry=[(str(plain_file), "settings.json")],
        patch={"settings.json": {"env": {"ANTHROPIC_BASE_URL": None}}},
    )
    plain_home = tmp_path / "plain-home"
    assert skill_service.materialize(plain_home, plain_mount, []) == []
    plain = json.loads((plain_home / "settings.json").read_text(encoding="utf-8"))
    assert "env" not in plain
    assert plain["theme"] == "light"


def test_materialize_skips_unsafe_and_missing_skills(tmp_path: Path):
    source = tmp_path / "source"
    write_skill(source, "alpha")
    good = spec_for(source / "alpha")
    broken = SkillSpec(
        type_id="custom-cli", slug="../逃逸", name="危险技能", path=str(source / "alpha")
    )
    gone = SkillSpec(type_id="custom-cli", slug="gone", name="已删除", path=str(source / "不存在"))

    home = tmp_path / "home"
    warnings = skill_service.materialize(
        home, SkillMount(home_name="claude-home"), [good, broken, gone]
    )

    assert any("目录名不安全" in item for item in warnings)
    assert any("源目录已不存在" in item for item in warnings)
    assert sorted(path.name for path in (home / "skills").iterdir()) == ["alpha"]
    assert not (tmp_path / "逃逸").exists()


def test_materialize_skips_oversized_skill_with_limit_in_warning(tmp_path: Path):
    """超限技能被跳过时，告警应写明当前单技能上限（MB），且物化上限不得小于导入上限。"""
    from app import skillhub
    from app.agents.skills import MAX_SKILL_BYTES, MAX_SKILL_FILES

    assert MAX_SKILL_BYTES == 200 * 1024 * 1024
    assert skillhub.MAX_ARCHIVE_BYTES == 100 * 1024 * 1024
    assert MAX_SKILL_BYTES >= skillhub.MAX_ARCHIVE_BYTES
    assert MAX_SKILL_FILES == 1000
    assert skillhub.MAX_ARCHIVE_FILES == 1000

    source = tmp_path / "source"
    write_skill(source, "alpha")
    oversized = spec_for(source / "alpha")
    oversized.total_bytes = MAX_SKILL_BYTES + 1024

    home = tmp_path / "home"
    warnings = skill_service.materialize(home, SkillMount(home_name="claude-home"), [oversized])
    assert len(warnings) == 1
    assert "超过单技能上限（200 MB）" in warnings[0]
    assert not (home / "skills" / "alpha").exists()


def test_materialize_rejects_carry_path_traversal(tmp_path: Path):
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    mount = SkillMount(home_name="claude-home", carry=[(str(outside), "../逃逸.json")])

    home = tmp_path / "home"
    warnings = skill_service.materialize(home, mount, [])
    assert any("携带路径不安全" in item for item in warnings)
    assert not (tmp_path / "逃逸.json").exists()


def test_materialize_skips_rebuild_when_nothing_changed(tmp_path: Path):
    """快速路径：分配与源内容都没变化时，不再整棵重建（mtime 保持不变）。"""
    source = tmp_path / "source"
    write_skill(source, "alpha")
    write_skill(source, "beta")
    specs = [spec_for(source / "alpha"), spec_for(source / "beta")]
    mount = SkillMount(home_name="claude-home")

    home = tmp_path / "home"
    assert skill_service.materialize(home, mount, specs) == []
    marker = (home / "skills" / "alpha" / "SKILL.md")
    first_copy = marker.read_text(encoding="utf-8")
    before = marker.stat().st_mtime_ns
    # 隔离目录里已经有别的内容（内核会话记录等）：快速路径不能把整个家拆掉。
    (home / "session.jsonl").write_text("[]\n", encoding="utf-8")

    assert skill_service.materialize(home, mount, specs) == []
    assert marker.stat().st_mtime_ns == before, "无变化时不应重抄文件"
    assert marker.read_text(encoding="utf-8") == first_copy
    assert (home / "session.jsonl").is_file(), "快速路径不得动家目录里的其它内容"
    # 清单文件存在且结构正确。
    manifest = json.loads((home / ".skills-manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == 1
    assert sorted(manifest["entries"]) == ["alpha", "beta"]


def test_materialize_rebuilds_when_assignment_or_content_changes(tmp_path: Path):
    """变更后必须重建：取消分配的技能立刻消失、更新的技能立刻生效。"""
    source = tmp_path / "source"
    write_skill(source, "alpha")
    write_skill(source, "beta")
    mount = SkillMount(home_name="claude-home")
    home = tmp_path / "home"

    # 取消分配：集合变了 → 重建，beta 必须立刻消失。
    assert skill_service.materialize(home, mount, [spec_for(source / "beta")]) == []
    assert (home / "skills" / "beta" / "SKILL.md").is_file()
    assert skill_service.materialize(home, mount, [spec_for(source / "alpha")]) == []
    assert not (home / "skills" / "beta").exists()
    assert (home / "skills" / "alpha" / "SKILL.md").is_file()

    # 重新分配回去但内容更新（原地改写，size 不变）：mtime 变化必须触发重建。
    assert skill_service.materialize(home, mount, [spec_for(source / "alpha")]) == []
    target = home / "skills" / "alpha" / "SKILL.md"
    old_text = target.read_text(encoding="utf-8")
    (source / "alpha" / "SKILL.md").write_text(old_text, encoding="utf-8")
    specs = [spec_for(source / "alpha")]
    assert skill_service.materialize(home, mount, specs) == []
    # 源被原地改写后 mtime 更新，下一轮必然走全量重建路径。
    assert skill_service.materialize(home, mount, specs) == []
    assert target.is_file()


def test_materialize_rebuilds_when_manifest_is_broken(tmp_path: Path):
    """清单损坏（读不出 / 结构不对）时当「变了」处理，走全量重建兜底。"""
    source = tmp_path / "source"
    write_skill(source, "alpha")
    specs = [spec_for(source / "alpha")]
    mount = SkillMount(home_name="claude-home")
    home = tmp_path / "home"

    assert skill_service.materialize(home, mount, specs) == []
    # 在物化结果里塞一个源目录没有的文件：只有全量重建（rmtree + copytree）
    # 才会把它清掉——用它观测「这一轮到底走没走重建」。mtime 观测不可靠：
    # 重建后 mtime 可能与重建前相同（本机文件系统时间粒度粗）。
    stale = home / "skills" / "alpha" / "stale.txt"
    stale.write_text("残留\n", encoding="utf-8")

    # 坏 JSON：必须当作「变了」处理，走全量重建（残留文件被清掉）。
    (home / ".skills-manifest.json").write_text("{ not json", encoding="utf-8")
    assert skill_service.materialize(home, mount, specs) == []
    assert not stale.exists()

    # 清单被删 + 目标目录被外部删除：也必须重建。
    (home / ".skills-manifest.json").unlink()
    skill_service.shutil.rmtree(home / "skills")
    assert skill_service.materialize(home, mount, specs) == []
    assert (home / "skills" / "alpha" / "SKILL.md").is_file()

    # 清单结构对但版本号不认识：同样必须重建。
    payload = json.loads((home / ".skills-manifest.json").read_text(encoding="utf-8"))
    payload["version"] = 99
    (home / ".skills-manifest.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    stale.write_text("残留\n", encoding="utf-8")
    assert skill_service.materialize(home, mount, specs) == []
    assert not stale.exists()


def test_materialize_fast_path_still_runs_carry_and_patch(tmp_path: Path):
    """快速路径复用技能目录，但 carry / patch 每轮照做（内核配置可能在轮外被改）。"""
    source = tmp_path / "source"
    write_skill(source, "alpha")
    specs = [spec_for(source / "alpha")]
    settings_file = tmp_path / "settings.json"
    settings_file.write_text("{}", encoding="utf-8")
    mount = SkillMount(
        home_name="claude-home",
        carry=[(str(settings_file), "settings.json")],
        patch={"settings.json": {"disableBundledSkills": True}},
    )
    home = tmp_path / "home"

    assert skill_service.materialize(home, mount, specs) == []
    # 轮外改了源 settings / 删了目标：下一轮即使走快速路径也要重写配置。
    (home / "settings.json").unlink()
    settings_file.write_text('{"env": {}}', encoding="utf-8")

    assert skill_service.materialize(home, mount, specs) == []
    data = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert data["env"] == {}
    assert data["disableBundledSkills"] is True


def test_materialize_rewrites_frontmatter_after_rebuild(tmp_path: Path):
    """重建后的副本仍然同步 frontmatter name（快速路径不掺和，行为与慢路径一致）。"""
    source = write_skill(tmp_path / "src", "access")
    spec = spec_for(source, source_kind="plugin")
    spec.slug = "telegram-access"
    mount = SkillMount(home_name="h")
    home = tmp_path / "home"

    assert skill_service.materialize(home, mount, [spec]) == []
    copied = home / "skills" / "telegram-access" / "SKILL.md"
    assert "name: telegram-access" in copied.read_text(encoding="utf-8")

    # 触发一次全量重建（改源内容）：frontmatter 同步必须照常执行。
    (source / "SKILL.md").write_text(
        copied.read_text(encoding="utf-8"), encoding="utf-8"
    )
    spec = spec_for(source, source_kind="plugin")
    spec.slug = "telegram-access"
    assert skill_service.materialize(home, mount, [spec]) == []
    assert "name: telegram-access" in copied.read_text(encoding="utf-8")


def test_materialize_hard_links_and_breaks_link_before_rewrite(tmp_path: Path):
    """P3 硬链接物化：同盘时副本与源共享 inode；改写副本前断链，源目录只读。"""
    source = tmp_path / "source"
    directory = write_skill(source, "alpha")
    original = (directory / "SKILL.md").read_text(encoding="utf-8")
    mount = SkillMount(home_name="claude-home")
    home = tmp_path / "home"

    assert skill_service.materialize(home, mount, [spec_for(directory)]) == []
    copied = home / "skills" / "alpha" / "SKILL.md"

    if hasattr(os, "link"):
        # 同一盘（tmp_path 内）硬链接应当成立：两个路径指向同一 inode。
        assert copied.stat().st_ino == (directory / "SKILL.md").stat().st_ino
        assert (directory / "SKILL.md").stat().st_nlink == 2

    # frontmatter 名字一致时不会改写：源内容保持原样（链接也保持共享）。
    assert (directory / "SKILL.md").read_text(encoding="utf-8") == original

    # 触发 frontmatter 同步（命名空间前缀）：改写副本必须先断链，
    # 否则共享 inode 会把「只读的源目录」一起改掉。
    spec = spec_for(directory)
    spec.slug = "renamed-alpha"
    assert skill_service.materialize(home, mount, [spec]) == []
    rewritten = home / "skills" / "renamed-alpha" / "SKILL.md"
    assert "name: renamed-alpha" in rewritten.read_text(encoding="utf-8")
    # 源目录绝不能被顺带改写。
    assert (directory / "SKILL.md").read_text(encoding="utf-8") == original
    if hasattr(os, "link"):
        # 断链后副本拥有独立 inode；源文件的引用计数回到 1。
        assert rewritten.stat().st_ino != (directory / "SKILL.md").stat().st_ino
        assert (directory / "SKILL.md").stat().st_nlink == 1


def test_materialize_follows_directory_symlinks_like_copytree(tmp_path: Path):
    """目录符号链接按指向复制（copytree symlinks=False 的语义），不能整棵丢弃。

    回归：链接优先复制曾用 followlinks=False 走目录树，目录符号链接下的
    文件全部丢失；而签名统计（followlinks=True）把它们算在内——签名与
    产物不一致，还悄悄改变原语义。
    """
    source = tmp_path / "source"
    write_skill(source, "alpha")
    linked_tree = tmp_path / "linked-tree"
    try:
        linked_tree.symlink_to(source / "alpha", target_is_directory=True)
    except OSError:  # 某些文件系统不支持符号链接
        pytest.skip("文件系统不支持符号链接")
    # specs 是同一个技能的两个名字：一个真目录、一个目录符号链接。
    specs = [spec_for(source / "alpha"), spec_for(linked_tree)]
    mount = SkillMount(home_name="claude-home")
    home = tmp_path / "home"

    assert skill_service.materialize(home, mount, specs) == []
    copied = home / "skills" / "linked-tree" / "SKILL.md"
    assert copied.is_file(), "目录符号链接下的内容必须按指向复制，不能整棵丢弃"
    assert copied.read_text(encoding="utf-8") == (source / "alpha" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert (home / "skills" / "linked-tree" / "scripts" / "run.sh").is_file()


def test_materialize_hard_link_falls_back_to_copy_when_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """os.link 不可用（跨盘 / Windows 拒绝）时降级普通复制，产物内容一致。"""
    source = tmp_path / "source"
    directory = write_skill(source, "alpha")
    mount = SkillMount(home_name="claude-home")
    home = tmp_path / "home"

    def refuse(src, dst, *, follow_symlinks=False):
        raise OSError("模拟跨盘 / 平台不支持硬链接")

    monkeypatch.setattr(skill_service.os, "link", refuse)
    assert skill_service.materialize(home, mount, [spec_for(directory)]) == []
    copied = home / "skills" / "alpha" / "SKILL.md"
    assert copied.read_text(encoding="utf-8") == (directory / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert (home / "skills" / "alpha" / "scripts" / "run.sh").read_text(
        encoding="utf-8"
    ) == (directory / "scripts" / "run.sh").read_text(encoding="utf-8")


def test_materialize_hard_link_survives_market_update(tmp_path: Path):
    """市场更新（rmtree 源 + 重写）后：旧 inode 被副本链接持有而不消失，
    下一轮签名比对发现 mtime 变化，走全量重建拿到新内容。"""
    source = tmp_path / "source"
    directory = write_skill(source, "alpha")
    mount = SkillMount(home_name="claude-home")
    home = tmp_path / "home"

    assert skill_service.materialize(home, mount, [spec_for(directory)]) == []
    copied = home / "skills" / "alpha" / "SKILL.md"
    old_text = copied.read_text(encoding="utf-8")

    # 模拟市场更新：删掉源目录重写（extract_skill_archive 的做法）。
    shutil.rmtree(directory)
    # 源目录已经没了，但副本是硬链接：旧 inode 仍被持有、仍可读（不会崩溃）。
    assert not directory.exists()
    assert copied.read_text(encoding="utf-8") == old_text

    write_skill(source, "alpha", body_extra="\n新版本内容。\n")
    assert skill_service.materialize(home, mount, [spec_for(directory)]) == []
    # 新一轮物化后副本拿到的是新内容。
    assert "新版本内容" in copied.read_text(encoding="utf-8")


# --- 适配器声明 --------------------------------------------------------------


def test_claude_isolates_skills_strictly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    definition = get_agent("claude-code")

    plain = definition.build_invocation(context())
    assert "CLAUDE_CONFIG_DIR" not in plain.env

    home = tmp_path / "home" / "claude-home"
    ctx = context(home_dir=str(home), workspace_dir=str(tmp_path / "ws"))
    invocation = definition.build_invocation(ctx)
    assert invocation.env["CLAUDE_CONFIG_DIR"] == str(home)
    assert invocation.env["CLAUDE_CODE_DISABLE_BUNDLED_SKILLS"] == "1"

    mount = definition.skill_mount(ctx)
    assert mount.home_name == "claude-home"
    assert [name for _, name in mount.carry] == ["settings.json", "settings.local.json"]
    patch = mount.patch["settings.json"]
    assert patch["disableBundledSkills"] is True
    assert patch["skillOverrides"]["doctor"] == "off"
    assert set(patch["enabledPlugins"].values()) == {False}


def test_claude_platform_gateway_overrides_user_settings_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """本机 ~/.claude/settings*.json 里的网关与环境变量不能压住平台绑定的网关。

    Claude Code 读配置文件的优先级高于子进程环境变量：隔离配置里留着旧的
    ANTHROPIC_BASE_URL / 鉴权变量，会让请求打到旧地址（常见症状是 ECONNREFUSED
    一直重试）。平台注入网关时要把这些键从携带进去的配置里删掉。
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / ".claude"
    cfg.mkdir(parents=True)
    (cfg / "settings.json").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:3425",
                    "ANTHROPIC_AUTH_TOKEN": "old-token",
                    "KEEP_ME": "1",
                },
                "theme": "light",
            }
        ),
        encoding="utf-8",
    )
    (cfg / "settings.local.json").write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:3425"}}),
        encoding="utf-8",
    )

    definition = get_agent("claude-code")
    agent_ctx = context(
        gateway_url="https://gateway.example/v1",
        api_key="sk-secret",
        model="auto/deepseek-v4.1-flash",
    )
    mount = definition.skill_mount(agent_ctx)
    assert mount.patch["settings.json"]["env"] == {
        "ANTHROPIC_BASE_URL": None,
        "ANTHROPIC_AUTH_TOKEN": None,
        "ANTHROPIC_API_KEY": None,
    }
    assert mount.patch["settings.local.json"]["env"] == {
        "ANTHROPIC_BASE_URL": None,
        "ANTHROPIC_AUTH_TOKEN": None,
        "ANTHROPIC_API_KEY": None,
    }

    home = tmp_path / "agent-home"
    assert skill_service.materialize(Path(home), mount, []) == []
    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert "ANTHROPIC_BASE_URL" not in settings["env"]
    assert "ANTHROPIC_AUTH_TOKEN" not in settings["env"]
    assert settings["env"]["KEEP_ME"] == "1"
    assert settings["theme"] == "light"
    local = json.loads((home / "settings.local.json").read_text(encoding="utf-8"))
    assert "ANTHROPIC_BASE_URL" not in local["env"]

    # 平台注入的网关与密钥仍由运行层环境变量提供。
    invocation = definition.build_invocation(
        AgentContext(
            agent_id=agent_ctx.agent_id,
            agent_name=agent_ctx.agent_name,
            gateway_url=agent_ctx.gateway_url,
            api_key=agent_ctx.api_key,
            model=agent_ctx.model,
            prompt="hi",
            home_dir=str(home),
        )
    )
    assert invocation.env["ANTHROPIC_BASE_URL"] == "https://gateway.example/v1"
    assert invocation.env["ANTHROPIC_AUTH_TOKEN"] == "sk-secret"

    # 不绑定平台网关时保留本机配置（官方默认链路语义不变）。
    plain_mount = definition.skill_mount(context())
    assert not plain_mount.patch["settings.json"].get("env")


def test_claude_warns_about_workspace_skills(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    workspace = tmp_path / "ws"
    (workspace / ".claude" / "skills" / "自带").mkdir(parents=True)
    (workspace / ".claude" / "skills" / "自带" / "SKILL.md").write_text(
        "---\nname: 自带\n---\n", encoding="utf-8"
    )

    mount = get_agent("claude-code").skill_mount(context(workspace_dir=str(workspace)))
    assert any(".claude/skills" in note for note in mount.notes)


def test_claude_discovers_personal_and_installed_plugin_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """插件技能只认「已安装清单」里的安装目录，不看市场目录的克隆。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    write_skill(tmp_path / ".claude" / "skills", "personal")

    plugins = tmp_path / ".claude" / "plugins"
    # 市场目录的克隆：可浏览、未安装 —— 编目时绝不能出现。
    write_skill(plugins / "marketplaces" / "mp" / "plugins" / "p" / "skills", "catalog-only")
    # 真正装上的插件：清单登记在 cache/<市场>/<插件>/<版本>/ 下。
    installed = write_skill(plugins / "cache" / "mp" / "p" / "1.0.0" / "skills", "plugin-skill")
    (plugins / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "p@mp": [
                        {"scope": "user", "installPath": str(installed.parent), "version": "1.0.0"}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    found = {spec.id: spec for spec in get_agent("claude-code").discover_skills()}
    assert found["claude-code:personal"].source_kind == "user"
    # 插件技能带插件名前缀，避免与其它插件的同名技能互相覆盖。
    assert found["claude-code:p-plugin-skill"].source_kind == "plugin"
    assert "claude-code:catalog-only" not in found, "市场目录的克隆不该被编目"


def test_claude_same_name_skills_from_different_plugins_coexist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """两个插件各带一个 access：必须都在，且能被分别调用（目录名不同）。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    plugins = tmp_path / ".claude" / "plugins"
    entries = {}
    for channel in ("discord", "telegram"):
        install = plugins / "cache" / "mp" / channel / "1.0.0"
        write_skill(install / "skills", "access")
        entries[f"{channel}@mp"] = [
            {"scope": "user", "installPath": str(install), "version": "1.0.0"}
        ]
    (plugins / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": entries}), encoding="utf-8"
    )

    found = {spec.id: spec for spec in get_agent("claude-code").discover_skills()}
    assert "claude-code:discord-access" in found
    assert "claude-code:telegram-access" in found
    # 原始目录名留档，展示名带上来源，列表里不会出现两个一模一样的「access」。
    assert found["claude-code:telegram-access"].extra["original_slug"] == "access"
    assert found["claude-code:discord-access"].name == "access · discord"
    assert found["claude-code:telegram-access"].name == "access · telegram"


def test_plugin_namespace_keeps_unsafe_slugs_and_is_idempotent():
    """前缀不会让不安全的目录名消失，重复应用也不会叠加前缀。"""
    from app.agents.skills import _apply_namespace

    spec = SkillSpec(type_id="t", slug="access", name="access")
    _apply_namespace(spec, "telegram")
    assert spec.slug == "telegram-access"
    _apply_namespace(spec, "telegram")
    assert spec.slug == "telegram-access", "重复应用不能变成 telegram-telegram-access"

    unsafe = SkillSpec(type_id="t", slug="技能 名", name="x")
    _apply_namespace(unsafe, "telegram")
    assert unsafe.slug == "技能 名", "无法安全加前缀时保留原名，不能丢技能"


def test_claude_plugin_catalog_clone_is_never_a_skill_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """没有任何已安装插件时，技能根也不能指向 plugins/（市场克隆所在处）。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    plugins = tmp_path / ".claude" / "plugins"
    write_skill(plugins / "marketplaces" / "mp" / "plugins" / "p" / "skills", "catalog-only")

    roots = get_agent("claude-code").skill_roots()
    assert all(Path(root.path) != plugins for root in roots)
    assert all("marketplaces" not in root.path for root in roots)
    assert get_agent("claude-code").discover_skills() == []


def test_claude_empty_manifest_does_not_fall_back_to_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """清单存在但说「没装插件」时，缓存里的残留不能被当成已安装。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    plugins = tmp_path / ".claude" / "plugins"
    # 已卸载插件留在缓存里的目录
    write_skill(plugins / "cache" / "mp" / "leftover" / "1.0.0" / "skills", "ghost-skill")
    (plugins / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {}}), encoding="utf-8"
    )

    assert get_agent("claude-code").discover_skills() == []


def test_claude_plugin_cache_fallback_without_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """旧版本内核没有 installed_plugins.json 时，按 cache 布局兜底扫描（同样加前缀）。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    cache = tmp_path / ".claude" / "plugins" / "cache"
    write_skill(cache / "mp" / "p" / "1.0.0" / "skills", "plugin-skill")

    found = {spec.id: spec for spec in get_agent("claude-code").discover_skills()}
    assert found["claude-code:p-plugin-skill"].source_kind == "plugin"


def test_claude_plugin_manifest_survives_broken_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """清单损坏不能让技能页整体失败：退回空列表，个人技能照常编目。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    write_skill(tmp_path / ".claude" / "skills", "personal")
    state = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
    state.parent.mkdir(parents=True)
    state.write_text("{ not json", encoding="utf-8")

    found = {spec.id: spec for spec in get_agent("claude-code").discover_skills()}
    assert found["claude-code:personal"].source_kind == "user"


def test_hermes_marks_bundled_skills_as_system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Hermes 的内置技能与用户技能同目录，靠 .bundled_manifest 区分归属。"""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    skills = tmp_path / "hermes" / "skills"
    write_skill(skills / "apple", "apple-notes")
    write_skill(skills / "mine", "my-own-skill")
    (skills / ".bundled_manifest").write_text("apple-notes:abc123\n", encoding="utf-8")

    found = {spec.id: spec for spec in get_agent("hermes-agent").discover_skills()}
    assert found["hermes-agent:apple-notes"].source_kind == "system"
    assert found["hermes-agent:my-own-skill"].source_kind == "user"


def test_hermes_manifest_ignores_market_and_curator_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """市场技能不能因为名字撞上清单就被标成自带；curator 抑制表也算自带。"""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    skills = tmp_path / "hermes" / "skills"
    write_skill(skills / ".skillhub", "hub-skill")
    write_skill(skills / "p", "pruned-builtin")
    (skills / ".bundled_manifest").write_text("hub-skill:aaa\n", encoding="utf-8")
    (skills / ".curator_suppressed").write_text("pruned-builtin\n", encoding="utf-8")

    found = {spec.id: spec for spec in get_agent("hermes-agent").discover_skills()}
    assert found["hermes-agent:hub-skill"].source_kind == "market"
    assert found["hermes-agent:pruned-builtin"].source_kind == "system"


def test_hermes_without_manifest_keeps_skills_deletable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """没有清单（旧内核）时退回旧行为：全部当用户技能，至少不会把用户技能锁死。"""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    write_skill(tmp_path / "hermes" / "skills" / "x", "some-skill")

    found = {spec.id: spec for spec in get_agent("hermes-agent").discover_skills()}
    assert found["hermes-agent:some-skill"].source_kind == "user"


def test_codex_uses_isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    root = tmp_path / "codex"
    write_skill(root / "skills", "user-skill")
    write_skill(root / "skills" / ".system", "sys-skill")
    (root / "config.toml").write_text('model = "gpt-5-codex"\n', encoding="utf-8")
    (root / "auth.json").write_text("{}\n", encoding="utf-8")

    definition = get_agent("codex")
    found = {spec.id: spec for spec in definition.discover_skills()}
    assert found["codex:user-skill"].source_kind == "user"
    assert found["codex:sys-skill"].source_kind == "system"

    home = tmp_path / "home" / "codex-home"
    ctx = context(home_dir=str(home))
    assert definition.build_invocation(ctx).env["CODEX_HOME"] == str(home)
    mount = definition.skill_mount(ctx)
    assert sorted(name for _, name in mount.carry) == ["auth.json", "config.toml"]


# --- 接口与端到端 ------------------------------------------------------------


async def make_agent(client: httpx.AsyncClient, type_id: str = "custom-cli") -> dict:
    gateway = await make_gateway(client)
    return await make_profile(
        client,
        name=f"{type_id} 智能体",
        type_id=type_id,
        gateway_id=gateway["id"],
        model=None,
        options={"command": "echo"} if type_id == "custom-cli" else {},
    )


async def make_role(client: httpx.AsyncClient, agent: dict) -> dict:
    return await make_profile(
        client,
        name="审查员",
        type_id=agent["type_id"],
        gateway_id=agent["gateway_id"],
        system_prompt="你是审查员",
        options={"command": "echo"} if agent["type_id"] == "custom-cli" else {},
    )


async def read_sse(response: httpx.Response) -> list[dict]:
    events: list[dict] = []
    async for line in response.aiter_lines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """把编目结果替换成临时目录里的技能，避免依赖开发机上的真实技能。"""
    from dataclasses import replace

    root = tmp_path / "catalog"
    write_skill(root, "alpha")
    write_skill(root, "beta")

    def fake() -> dict[str, SkillSpec]:
        # 与真实适配器一致：每次都重新扫描磁盘，目录消失时技能随之失效。
        return {spec.id: spec for spec in scan_skill_root(root, type_id="custom-cli")}

    monkeypatch.setattr(skill_service, "discover_catalog", fake)
    # custom-cli 在真实注册表里不支持技能；这里用临时根模拟一个支持技能的内核。
    custom = get_agent("custom-cli")
    monkeypatch.setattr(
        custom, "capabilities", replace(custom.capabilities, skills=True)
    )
    return root


async def test_skills_api_lists_rescans_and_shows_detail(client: httpx.AsyncClient, catalog: Path):
    assert (await client.get("/api/skills")).json()["items"] == []

    result = (await client.post("/api/skills/rescan")).json()
    assert result == {
        "added": 2,
        "updated": 0,
        "missing": 0,
        "removed": 0,
        "unassigned": 0,
        "total": 2,
    }

    items = (await client.get("/api/skills")).json()["items"]
    assert [item["slug"] for item in items] == ["alpha", "beta"]
    assert items[0]["source_label"] == "个人技能（共享）"
    assert items[0]["file_count"] == 3
    assert items[0]["used_by_agents"] == 0

    filtered = (await client.get("/api/skills", params={"q": "beta"})).json()["items"]
    assert [item["slug"] for item in filtered] == ["beta"]

    detail = (await client.get("/api/skills/custom-cli:alpha")).json()
    assert detail["body"].startswith("---")
    assert detail["path"].startswith(str(catalog))
    assert {item["path"] for item in detail["files"]} == {
        "SKILL.md", "scripts/run.sh", "references/note.md",
    }
    assert detail["agents"] == []

    assert (await client.get("/api/skills/nope")).status_code == 404

    # 目录消失后：没有任何分配的技能直接从编目清理（无分配可断链，
    # 不在列表里堆「未扫描到」的死条目）；目录恢复时重扫会重新登记。
    skill_service.shutil.rmtree(catalog / "alpha")
    result = (await client.post("/api/skills/rescan")).json()
    assert result["removed"] == 1
    assert result["missing"] == 0
    items = (await client.get("/api/skills")).json()["items"]
    assert [item["slug"] for item in items] == ["beta"]
    assert (await client.get("/api/skills/custom-cli:alpha")).status_code == 404


async def test_gone_skill_assignment_is_removed_with_it(
    client: httpx.AsyncClient, catalog: Path
):
    """技能目录消失时，指向它的智能体分配也随之解除（不留幽灵引用）。"""
    await client.post("/api/skills/rescan")
    agent = await make_agent(client)
    await client.put(f"/api/agents/{agent['id']}/skills", json={"skill_ids": ["custom-cli:alpha"]})

    skill_service.shutil.rmtree(catalog / "alpha")
    result = (await client.post("/api/skills/rescan")).json()
    assert result["removed"] == 1
    assert result["unassigned"] == 1
    assert result["missing"] == 0

    # 编目行没了，智能体的技能列表里也不再出现它。
    assert (await client.get("/api/skills/custom-cli:alpha")).status_code == 404
    listed = (await client.get(f"/api/agents/{agent['id']}")).json()
    assert "custom-cli:alpha" not in listed["skill_ids"]


async def test_scan_miss_keeps_assignments(
    client: httpx.AsyncClient, catalog: Path, monkeypatch: pytest.MonkeyPatch
):
    """适配器这一轮没扫到（目录还在）时只标失效，不能把分配清掉。"""
    await client.post("/api/skills/rescan")
    agent = await make_agent(client)
    await client.put(f"/api/agents/{agent['id']}/skills", json={"skill_ids": ["custom-cli:alpha"]})

    # 模拟扫描落空：目录仍然存在，但没有 discover 出任何技能。
    monkeypatch.setattr(skill_service, "discover_catalog", lambda: {})
    result = (await client.post("/api/skills/rescan")).json()
    assert result["missing"] == 2
    assert result["removed"] == 0
    assert result["unassigned"] == 0

    items = (await client.get("/api/skills")).json()["items"]
    assert all(item["available"] is False for item in items)
    listed = (await client.get(f"/api/agents/{agent['id']}")).json()
    assert "custom-cli:alpha" in listed["skill_ids"]


async def test_missing_skill_root_keeps_assignments(
    client: httpx.AsyncClient, catalog: Path
):
    """技能根整个不在（数据卷没挂上）时，这一轮无法判断，不能清掉分配。"""
    await client.post("/api/skills/rescan")
    agent = await make_agent(client)
    await client.put(f"/api/agents/{agent['id']}/skills", json={"skill_ids": ["custom-cli:alpha"]})

    # 连同技能根一起消失：不能把「根不可用」当成「技能被删」。
    skill_service.shutil.rmtree(catalog)
    result = (await client.post("/api/skills/rescan")).json()
    assert result["removed"] == 0
    assert result["unassigned"] == 0
    assert result["missing"] == 2

    listed = (await client.get(f"/api/agents/{agent['id']}")).json()
    assert "custom-cli:alpha" in listed["skill_ids"]


async def test_corrupt_library_owner_does_not_break_rescan(client: httpx.AsyncClient):
    """库里的归属被改坏时，重扫要跳过引用登记清理，不能让整个编目 500。"""
    from app.models import Skill

    async with SessionLocal() as session:
        session.add(
            Skill(
                id="custom-cli:lib:bad/id:alpha",
                type_id="custom-cli",
                slug="alpha",
                name="归属损坏的技能",
                source_kind="user",
                owner_id="bad/id",
                path="/nonexistent",
                available=False,
            )
        )
        await session.commit()

    response = await client.post("/api/skills/rescan")
    assert response.status_code == 200
    assert response.json()["removed"] >= 1


async def test_gone_library_skill_is_pruned_with_its_assignments(
    client: httpx.AsyncClient, transfer_home: Path
):
    """用户技能库实体目录消失：唯一编目行与智能体分配一起清掉。"""
    library = skill_service.get_settings().skill_libraries_root / "local"
    write_skill(library, "alpha")
    await client.post("/api/skills/rescan")

    agent = await make_agent(client)
    await client.put(
        f"/api/agents/{agent['id']}/skills",
        json={"skill_ids": ["lib:local:alpha"]},
    )
    skill_service.shutil.rmtree(library / "alpha")
    result = (await client.post("/api/skills/rescan")).json()
    assert result["removed"] == 1
    assert result["unassigned"] == 1
    assert (await client.get("/api/skills/lib:local:alpha")).status_code == 404
    listed = (await client.get(f"/api/agents/{agent['id']}")).json()
    assert "lib:local:alpha" not in listed["skill_ids"]


async def test_removed_market_skills_are_hidden_from_list(client: httpx.AsyncClient):
    """市场技能卸载后（旧数据里可能只标了 available=False）不该继续出现在列表里。"""
    from app.models import Skill

    async with SessionLocal() as session:
        session.add(
            Skill(
                id="custom-cli:gone-market",
                type_id="custom-cli",
                slug="gone-market",
                name="已卸载的市场技能",
                source_kind="market",
                path="/nonexistent",
                available=False,
            )
        )
        await session.commit()

    items = (await client.get("/api/skills")).json()["items"]
    assert all(item["slug"] != "gone-market" for item in items)
    assert (await client.get("/api/skills", params={"source_kind": "market"})).json()["items"] == []
    # 显式查询失效技能时仍能看到，方便排查历史分配。
    assert [
        item["slug"]
        for item in (await client.get("/api/skills", params={"available": False})).json()["items"]
    ] == ["gone-market"]
    # 重扫时没有任何分配的失效行会被直接清理，不再永远躺在表里。
    assert (await client.post("/api/skills/rescan")).json()["removed"] >= 1
    assert (await client.get("/api/skills", params={"available": False})).json()["items"] == []


async def test_delete_non_system_skill_removes_dir_and_assignment(
    client: httpx.AsyncClient, catalog: Path, monkeypatch: pytest.MonkeyPatch
):
    """个人技能可以从技能页删除：目录、编目行与智能体分配一起消失。"""
    monkeypatch.setattr(
        skill_service, "skill_roots_for_type", lambda _type_id: [skill_service.SkillRoot(str(catalog))]
    )
    await client.post("/api/skills/rescan")
    agent = await make_agent(client)
    role = await make_role(client, agent)
    assigned = await client.put(
        f"/api/agents/{role['id']}/skills", json={"skill_ids": ["custom-cli:alpha"]}
    )
    assert assigned.status_code == 200, assigned.text
    assert (catalog / "alpha").is_dir()

    response = await client.delete("/api/skills/custom-cli:alpha")
    assert response.status_code == 200, response.text
    assert response.json()["name"] == "alpha"
    assert not (catalog / "alpha").exists()
    assert (await client.get("/api/skills/custom-cli:alpha")).status_code == 404
    roles = (await client.get("/api/agents")).json()["items"]
    assert next(item for item in roles if item["id"] == role["id"])["skill_ids"] == []


async def test_delete_refuses_system_skill_and_outside_path(
    client: httpx.AsyncClient, catalog: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """内核自带技能不能删；数据库里的路径越出技能根时也拒绝删除。"""
    from app.models import Skill

    monkeypatch.setattr(
        skill_service, "skill_roots_for_type", lambda _type_id: [skill_service.SkillRoot(str(catalog))]
    )
    outside = tmp_path / "outside-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text("# 越界技能\n", encoding="utf-8")

    async with SessionLocal() as session:
        session.add(
            Skill(
                id="custom-cli:builtin",
                type_id="custom-cli",
                slug="builtin",
                name="内核技能",
                source_kind="system",
                path=str(catalog / "alpha"),
            )
        )
        session.add(
            Skill(
                id="custom-cli:outside",
                type_id="custom-cli",
                slug="outside",
                name="越界技能",
                source_kind="user",
                path=str(outside),
            )
        )
        await session.commit()

    response = await client.delete("/api/skills/custom-cli:builtin")
    assert response.status_code == 422
    assert "内核自带" in response.json()["detail"]

    response = await client.delete("/api/skills/custom-cli:outside")
    assert response.status_code == 422
    assert "不在" in response.json()["detail"]
    assert outside.is_dir()


async def test_delete_refuses_installed_plugin_skill(
    client: httpx.AsyncClient, catalog: Path, monkeypatch: pytest.MonkeyPatch
):
    """已安装插件里的技能不能单独删：删了插件就残缺，重扫还会加回来。"""
    from app.models import Skill

    monkeypatch.setattr(
        skill_service, "skill_roots_for_type", lambda _type_id: [skill_service.SkillRoot(str(catalog))]
    )
    async with SessionLocal() as session:
        session.add(
            Skill(
                id="custom-cli:plugin-skill",
                type_id="custom-cli",
                slug="plugin-skill",
                name="插件里的技能",
                source_kind="plugin",
                path=str(catalog / "alpha"),
            )
        )
        await session.commit()

    items = (await client.get("/api/skills")).json()["items"]
    listed = next(item for item in items if item["slug"] == "plugin-skill")
    assert listed["deletable"] is False

    response = await client.delete("/api/skills/custom-cli:plugin-skill")
    assert response.status_code == 422
    assert "插件" in response.json()["detail"]
    assert (catalog / "alpha").is_dir()


async def test_delete_missing_skill_returns_404(client: httpx.AsyncClient):
    """不存在的技能返回 404（不靠中文字符串匹配状态码）。"""
    response = await client.delete("/api/skills/custom-cli:missing")
    assert response.status_code == 404
    assert "不存在" in response.json()["detail"]


async def test_delete_reports_directory_failure(
    client: httpx.AsyncClient, catalog: Path, monkeypatch: pytest.MonkeyPatch
):
    """磁盘删不掉时要显式报错，不能假装成功（否则重扫会把技能加回来）。"""
    monkeypatch.setattr(
        skill_service, "skill_roots_for_type", lambda _type_id: [skill_service.SkillRoot(str(catalog))]
    )
    await client.post("/api/skills/rescan")

    def refuse(_path, *_args, **_kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr(skill_service.shutil, "rmtree", refuse)
    response = await client.delete("/api/skills/custom-cli:alpha")
    assert response.status_code == 422
    assert "删除" in response.json()["detail"]
    assert (catalog / "alpha").is_dir()
    # 编目行还在：失败不能留下「数据库已删、目录还在」的半截状态。
    assert (await client.get("/api/skills/custom-cli:alpha")).status_code == 200


async def test_agent_skills_come_only_from_assignment(client: httpx.AsyncClient, catalog: Path):
    await client.post("/api/skills/rescan")
    agent = await make_agent(client)
    role = await make_role(client, agent)
    assert role["skill_ids"] == []

    response = await client.put(
        f"/api/agents/{role['id']}/skills", json={"skill_ids": ["custom-cli:alpha"]}
    )
    assert response.status_code == 200, response.text
    assert response.json()["skill_ids"] == ["custom-cli:alpha"]
    assert [brief["name"] for brief in response.json()["skills"]] == ["alpha"]
    assert response.json()["skills"][0]["origin_kind"] == "host_shared"
    assert response.json()["skills"][0]["origin_label"].endswith("宿主机")

    roles = (await client.get("/api/agents")).json()["items"]
    listed = next(item for item in roles if item["id"] == role["id"])
    assert listed["skill_ids"] == ["custom-cli:alpha"]

    detail = (await client.get("/api/skills/custom-cli:alpha")).json()
    assert [entry["name"] for entry in detail["agents"]] == ["审查员"]

    # 跨内核技能可以直接分配（不再限制技能来源内核与智能体内核一致）。
    codex_agent = await make_agent(client, "codex")
    codex_role = await make_role(client, codex_agent)
    cross = await client.put(
        f"/api/agents/{codex_role['id']}/skills", json={"skill_ids": ["custom-cli:alpha"]}
    )
    assert cross.status_code == 200, cross.text
    assert cross.json()["skill_ids"] == ["custom-cli:alpha"]

    unknown = await client.put(
        f"/api/agents/{role['id']}/skills", json={"skill_ids": ["custom-cli:不存在"]}
    )
    assert unknown.status_code == 422
    assert "不存在" in unknown.json()["detail"]

    # 整表替换：清空分配
    cleared = await client.put(f"/api/agents/{role['id']}/skills", json={"skill_ids": []})
    assert cleared.json()["skill_ids"] == []


async def test_deleted_agent_stops_counting_as_a_skill_user(client: httpx.AsyncClient, catalog: Path):
    """软删除的智能体不再算技能的"使用中"智能体，但分配关系保留，历史对话仍能复现技能。"""
    await client.post("/api/skills/rescan")
    agent = await make_agent(client)
    role = await make_role(client, agent)
    await client.put(f"/api/agents/{role['id']}/skills", json={"skill_ids": ["custom-cli:alpha"]})
    assert (await client.get("/api/skills/custom-cli:alpha")).json()["used_by_agents"] == 1

    assert (await client.delete(f"/api/agents/{role['id']}")).status_code == 204

    detail = (await client.get("/api/skills/custom-cli:alpha")).json()
    assert detail["agents"] == []
    assert detail["used_by_agents"] == 0
    async with SessionLocal() as session:
        assert await skill_service.agent_skill_ids(session, role["id"]) == ["custom-cli:alpha"]


async def test_agent_keeps_skills_on_supported_retype_and_clears_on_unsupported(
    client: httpx.AsyncClient, catalog: Path
):
    await client.post("/api/skills/rescan")
    agent = await make_agent(client)
    other = await make_agent(client)
    role = await make_role(client, agent)
    await client.put(f"/api/agents/{role['id']}/skills", json={"skill_ids": ["custom-cli:alpha"]})

    clone = (await client.post(f"/api/agents/{role['id']}/duplicate")).json()
    assert clone["skill_ids"] == ["custom-cli:alpha"]

    # 换网关（内核不变）时保留；换到另一个支持技能的内核也保留。
    same = (
        await client.patch(f"/api/agents/{role['id']}", json={"gateway_id": other["gateway_id"]})
    ).json()
    assert same["skill_ids"] == ["custom-cli:alpha"]

    supported = (
        await client.patch(f"/api/agents/{role['id']}", json={"type_id": "codex"})
    ).json()
    assert supported["skill_ids"] == ["custom-cli:alpha"]

    # 换到不支持技能的内核时清空分配。
    unsupported = (
        await client.patch(f"/api/agents/{role['id']}", json={"type_id": "antigravity-cli"})
    ).json()
    assert unsupported["skill_ids"] == []


async def test_run_materializes_assigned_skills_into_isolated_home(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    # 本用例只验证「启动子进程之前已经物化」，不需要真实内核跑完一轮；
    # 给它一个很短的运行上限，免得本机装了 codex 时把测试拖成无限等待。
    monkeypatch.setattr(get_settings(), "run_timeout_seconds", 5)
    root = tmp_path / "codex"
    write_skill(root / "skills", "user-skill")
    write_skill(root / "skills" / ".system", "sys-skill")
    (root / "config.toml").write_text('model = "gpt-5-codex"\n', encoding="utf-8")
    (root / "auth.json").write_text("{}\n", encoding="utf-8")

    specs = get_agent("codex").discover_skills()
    monkeypatch.setattr(
        skill_service, "discover_catalog", lambda: {spec.id: spec for spec in specs}
    )
    await client.post("/api/skills/rescan")

    agent = await make_agent(client, "codex")
    role = await make_role(client, agent)
    await client.put(f"/api/agents/{role['id']}/skills", json={"skill_ids": ["codex:user-skill"]})
    conversation = (
        await client.post("/api/conversations", json={"agent_profile_id": role["id"], "title": "技能验证"})
    ).json()

    # 模拟「隔离之前就存在的旧会话」：隔离目录里没有它的记录，必须改成新会话，否则续接必然失败。
    async with SessionLocal() as session:
        stored = await session.get(Conversation, conversation["id"])
        stored.session_id = "旧会话-id"
        await session.commit()

    response = await client.post(
        f"/api/conversations/{conversation['id']}/messages", json={"content": "你好"}
    )
    # 不管本机是否装了 codex，技能物化都发生在启动子进程之前，必须已经完成。
    events = await read_sse(response)
    logs = [event.get("text") or "" for event in events if event["type"] == "log"]
    assert any("已改为新会话" in line for line in logs), logs

    home = get_settings().agent_homes_root / conversation["id"] / "codex-home"
    assert (home / "skills" / "user-skill" / "SKILL.md").is_file()
    names = {path.name for path in (home / "skills").iterdir()}
    # 装了 Codex CLI 的机器上，内核启动时会自己预置 ``skills/.system`` 系统技能目录，
    # 那不是智能体分配带进去的，所以允许它存在；除此之外必须只有分配到的那个技能。
    assert "user-skill" in names, names
    assert names - {"user-skill", ".system"} == set(), names
    # 源目录里故意放在 ``.system`` 下的未分配技能，绝不能连目录一起被带进来
    # （整目录复制会把它塞进隔离目录，等于「未分配的技能悄悄生效」）。
    assert not (home / "skills" / ".system" / "sys-skill").exists()
    assert (home / "config.toml").is_file()
    assert (home / "auth.json").stat().st_mode & 0o777 == 0o600

    # 删除对话时隔离目录一并回收。
    assert (await client.delete(f"/api/conversations/{conversation['id']}")).status_code == 204
    assert not home.exists()


def test_materialize_syncs_frontmatter_name_to_directory(tmp_path: Path):
    """物化副本的 frontmatter name 要与目录名一致，否则按名字找技能的内核会找不到。"""
    from app.runtime.skills import materialize

    source = write_skill(tmp_path / "src", "access")
    spec = spec_for(source, source_kind="plugin")
    spec.slug = "telegram-access"  # 模拟命名空间前缀后的目录名

    home = tmp_path / "home"
    warnings = materialize(home, SkillMount(home_name="h"), [spec])

    assert warnings == []
    copied = (home / "skills" / "telegram-access" / "SKILL.md").read_text(encoding="utf-8")
    assert "name: telegram-access" in copied
    # 只改副本：源目录必须原样保留。
    assert "name: access" in (source / "SKILL.md").read_text(encoding="utf-8")
    # 其它元数据不能被顺手改掉。
    assert "description: access 的说明" in copied


def test_materialize_leaves_matching_name_untouched(tmp_path: Path):
    """目录名与 frontmatter 一致时不该改写文件（避免无谓地动别人的技能）。"""
    from app.runtime.skills import materialize

    source = write_skill(tmp_path / "src", "plain")
    original = (source / "SKILL.md").read_text(encoding="utf-8")
    home = tmp_path / "home"

    assert materialize(home, SkillMount(home_name="h"), [spec_for(source)]) == []
    assert (home / "skills" / "plain" / "SKILL.md").read_text(encoding="utf-8") == original


def test_seed_skills_is_idempotent_and_skips_when_present(tmp_path: Path, monkeypatch):
    """内核自带技能播种：已存在就跳过，绝不重复执行子进程。"""
    from app.agents.builtin import codex as codex_mod

    home = tmp_path / "codex-home"
    monkeypatch.setattr(codex_mod, "codex_home", lambda: home)

    called: list[list[str]] = []

    def fake_run(argv, **kwargs):
        called.append(argv)

        class Result:
            returncode = 0
            stdout = b""
            stderr = b""

        return Result()

    monkeypatch.setattr(codex_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(codex_mod.shutil, "which", lambda _: "/usr/bin/codex")

    agent = get_agent("codex")

    # 目录不存在 → 会跑一次子进程播种
    (home / "skills").mkdir(parents=True)
    actions = agent.seed_skills()
    assert len(called) == 1, called
    assert called[0][:3] == ["codex", "debug", "prompt-input"]
    # 假子进程没真的写目录，所以这里不产生动作描述
    assert actions == []

    # 目录已存在 → 直接跳过，不再起子进程
    (home / "skills" / ".system").mkdir()
    called.clear()
    assert agent.seed_skills() == []
    assert called == [], "已有 .system 时不应再执行播种命令"


def test_seed_skills_never_raises_when_binary_missing(tmp_path: Path, monkeypatch):
    """没装内核时播种必须静默返回空列表，不能把启动或安装搞挂。"""
    from app.agents.builtin import codex as codex_mod

    monkeypatch.setattr(codex_mod, "codex_home", lambda: tmp_path / "h")
    monkeypatch.setattr(codex_mod.shutil, "which", lambda _: None)

    assert get_agent("codex").seed_skills() == []


# --- 导出 / 导入 / 跨内核挂载 -------------------------------------------------


def _make_zip(files: dict[str, str], *, top: str | None = "demo") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, body in files.items():
            zf.writestr(f"{top}/{name}" if top else name, body)
    return buffer.getvalue()


@pytest.fixture
def transfer_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """两个内核各有一个临时技能根；编目直接扫这两个根，不碰开发机上的真实技能。"""
    from app.agents.skills import SkillRoot, scan_skill_roots

    roots = {
        "custom-cli": [SkillRoot(str(tmp_path / "custom" / "skills"), source_kind="user")],
        "claude-code": [SkillRoot(str(tmp_path / "claude" / "skills"), source_kind="user")],
    }

    def fake_roots(type_id: str) -> list[SkillRoot]:
        return roots[type_id]

    def fake_catalog() -> dict[str, SkillSpec]:
        catalog: dict[str, SkillSpec] = {}
        for type_id, items in roots.items():
            for spec in scan_skill_roots(items, type_id=type_id):
                catalog[spec.id] = spec
        return catalog

    monkeypatch.setattr(skill_service, "skill_roots_for_type", fake_roots)
    monkeypatch.setattr(skill_service, "discover_catalog", fake_catalog)
    # 能力判定看 Capabilities.skills（不再从「有没有技能根」推断）。这里的
    # custom-cli 是测试替身，用临时根模拟「支持技能的内核」，所以显式打开能力，
    # 并把能力内核集合收紧到这两个，避免真实注册表里的其它内核混进来。
    from dataclasses import replace

    from app.agents import get_agent

    custom = get_agent("custom-cli")
    monkeypatch.setattr(
        custom, "capabilities", replace(custom.capabilities, skills=True)
    )
    monkeypatch.setattr(
        skill_service,
        "_skill_capable_type_ids",
        lambda: ["custom-cli", "claude-code"],
    )
    return tmp_path


async def test_export_skill_returns_zip(client: httpx.AsyncClient, transfer_home: Path):
    """导出是只读的：把源目录原样打包，顶层目录名用技能 slug。"""
    write_skill(transfer_home / "custom" / "skills", "alpha")
    await client.post("/api/skills/rescan")

    response = await client.get("/api/skills/custom-cli:alpha/export")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    assert 'filename="alpha.zip"' in response.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
        names = set(zf.namelist())
        assert "alpha/SKILL.md" in names
        assert "alpha/scripts/run.sh" in names
        assert "alpha/references/note.md" in names

    # 导出不删除源目录
    assert (transfer_home / "custom" / "skills" / "alpha" / "SKILL.md").is_file()


async def test_export_missing_directory_is_reported(client: httpx.AsyncClient, catalog: Path):
    await client.post("/api/skills/rescan")
    # 目录在两次重扫之间被外部删掉：编目行还在，导出时按「目录已不存在」报错。
    skill_service.shutil.rmtree(catalog / "alpha")

    response = await client.get("/api/skills/custom-cli:alpha/export")
    assert response.status_code == 422
    assert "目录已不存在" in response.json()["detail"]


async def test_import_skill_extracts_into_user_root(
    client: httpx.AsyncClient, transfer_home: Path
):
    """导入的 zip 落在当前用户的技能中心，并立刻进入统一编目。"""
    archive = _make_zip(
        {
            "SKILL.md": SKILL_MD.format(name="导入技能", description="导入的示例", extra=""),
            "scripts/run.sh": "echo hi\n",
        },
        top="imported-skill",
    )
    response = await client.post(
        "/api/skills/import",
        json={
            "name": "随便起的名字.zip",
            "content_base64": base64.b64encode(archive).decode(),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    # 目录名取压缩包里的顶层目录，而不是上传时的文件名；落点是当前用户的技能库。
    assert body["skill_id"] == "lib:local:imported-skill"
    assert body["slug"] == "imported-skill"
    # 技能库按 slug 只存一份：路径里不再有内核子目录。
    library = skill_service.get_settings().skill_libraries_root / "local"
    assert (library / "imported-skill" / "SKILL.md").is_file()

    items = (await client.get("/api/skills")).json()["items"]
    assert [item["slug"] for item in items] == ["imported-skill"]
    assert items[0]["available"] is True
    assert items[0]["is_own"] is True
    assert items[0]["type_id"] is None
    assert items[0]["origin_kind"] == "custom"
    assert items[0]["origin_label"] == "自制技能"


async def test_import_flat_archive_uses_filename_as_slug(
    client: httpx.AsyncClient, transfer_home: Path
):
    """压缩包没有顶层目录（SKILL.md 就在根部）时，用上传文件名推导目录名。"""
    archive = _make_zip(
        {"SKILL.md": SKILL_MD.format(name="扁平技能", description="扁平", extra="")}, top=None
    )
    response = await client.post(
        "/api/skills/import",
        json={
            "name": "flat-skill.zip",
            "content_base64": base64.b64encode(archive).decode(),
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["slug"] == "flat-skill"
    library = skill_service.get_settings().skill_libraries_root / "local"
    assert (library / "flat-skill" / "SKILL.md").is_file()


async def test_import_rejects_bad_archive_and_missing_skill_md(
    client: httpx.AsyncClient, transfer_home: Path
):
    bad = await client.post(
        "/api/skills/import",
        json={
            "content_base64": base64.b64encode(b"not a zip").decode(),
        },
    )
    assert bad.status_code == 422

    no_skill = await client.post(
        "/api/skills/import",
        json={
            "content_base64": base64.b64encode(_make_zip({"readme.md": "hi"}, top="pkg")).decode(),
        },
    )
    assert no_skill.status_code == 422
    assert "SKILL.md" in no_skill.json()["detail"]

    not_base64 = await client.post(
        "/api/skills/import", json={"content_base64": "!!!"}
    )
    assert not_base64.status_code == 422


async def test_import_refuses_same_name_without_overwriting(
    client: httpx.AsyncClient, transfer_home: Path
):
    """同名技能不会覆盖：共享技能同名不拦截导入，但技能库内已有同名实体则拒绝。"""
    write_skill(transfer_home / "custom" / "skills", "alpha")
    await client.post("/api/skills/rescan")
    original = (transfer_home / "custom" / "skills" / "alpha" / "SKILL.md").read_text(
        encoding="utf-8"
    )

    archive = _make_zip(
        {"SKILL.md": SKILL_MD.format(name="覆盖版", description="覆盖", extra="")}, top="alpha"
    )
    response = await client.post(
        "/api/skills/import",
        json={"content_base64": base64.b64encode(archive).decode()},
    )
    # 内核共享的同名技能不再挡住导入（冲突在分配时校验）。
    assert response.status_code == 200, response.text
    assert response.json()["skill_id"] == "lib:local:alpha"
    # 共享技能原样保留
    assert (transfer_home / "custom" / "skills" / "alpha" / "SKILL.md").read_text(
        encoding="utf-8"
    ) == original

    # 再导一次同名技能到技能库：拒绝覆盖已有实体。
    again = await client.post(
        "/api/skills/import",
        json={"content_base64": base64.b64encode(archive).decode()},
    )
    assert again.status_code == 422
    assert "同名技能" in again.json()["detail"]


async def test_platform_and_other_kernel_skills_can_be_assigned_and_materialized(
    client: httpx.AsyncClient, transfer_home: Path
):
    """平台技能与内核自带技能都能跨内核分配给智能体，并物化进目标内核隔离目录。"""
    write_skill(transfer_home / "custom" / "skills", "kernel-skill")
    library = skill_service.get_settings().skill_libraries_root / "local"
    write_skill(library, "platform-skill")
    await client.post("/api/skills/rescan")

    codex_agent = await make_agent(client, "codex")
    role = await make_role(client, codex_agent)
    platform_id = "lib:local:platform-skill"
    kernel_id = "custom-cli:kernel-skill"
    response = await client.put(
        f"/api/agents/{role['id']}/skills",
        json={"skill_ids": [platform_id, kernel_id]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["skill_ids"] == [platform_id, kernel_id]

    async with SessionLocal() as session:
        from app.models import AgentProfile

        profile = await session.get(AgentProfile, role["id"])
        specs = await skill_service.skills_for_agent(session, profile)
        assert {spec.slug for spec in specs} == {"platform-skill", "kernel-skill"}
        home = transfer_home / "materialized"
        warnings = skill_service.materialize(
            home, SkillMount(home_name="codex-home"), specs
        )
        assert warnings == []
        assert (home / "skills" / "platform-skill" / "SKILL.md").is_file()
        assert (home / "skills" / "kernel-skill" / "SKILL.md").is_file()


async def test_set_agent_skills_rejects_same_slug_conflict(
    client: httpx.AsyncClient, transfer_home: Path
):
    """同一智能体不能同时分配目录名相同的两个技能；失败时原分配不变。"""
    write_skill(transfer_home / "custom" / "skills", "pdf")
    library = skill_service.get_settings().skill_libraries_root / "local"
    write_skill(library, "pdf")
    await client.post("/api/skills/rescan")

    agent = await make_agent(client, "codex")
    role = await make_role(client, agent)
    first = await client.put(
        f"/api/agents/{role['id']}/skills",
        json={"skill_ids": ["custom-cli:pdf"]},
    )
    assert first.status_code == 200, first.text

    conflict = await client.put(
        f"/api/agents/{role['id']}/skills",
        json={"skill_ids": ["custom-cli:pdf", "lib:local:pdf"]},
    )
    assert conflict.status_code == 422
    detail = conflict.json()["detail"]
    assert "目录名同为「pdf」" in detail
    assert "同一个智能体不能同时分配" in detail
    after = await client.get(f"/api/agents/{role['id']}")
    assert after.json()["skill_ids"] == ["custom-cli:pdf"]


async def test_append_skill_to_agents_is_idempotent_and_reports_conflict(
    client: httpx.AsyncClient, transfer_home: Path
):
    """直装追加：不覆盖已有技能、重复调用幂等、同 slug 冲突跳过并告警、越权拦截。"""
    from app.models import AgentProfile

    write_skill(transfer_home / "custom" / "skills", "alpha")
    write_skill(transfer_home / "custom" / "skills", "beta")
    library = skill_service.get_settings().skill_libraries_root / "local"
    write_skill(library, "alpha")
    await client.post("/api/skills/rescan")

    agent_a = await make_agent(client, "codex")
    agent_b = await make_agent(client, "codex")
    agent_c = await make_agent(client, "codex")
    await client.put(
        f"/api/agents/{agent_a['id']}/skills",
        json={"skill_ids": ["custom-cli:alpha"]},
    )
    await client.put(
        f"/api/agents/{agent_b['id']}/skills",
        json={"skill_ids": ["custom-cli:beta"]},
    )
    async with SessionLocal() as session:
        profile_c = await session.get(AgentProfile, agent_c["id"])
        profile_c.owner_id = "other-owner"
        await session.commit()
        first = await skill_service.append_skill_to_agents(
            session,
            skill_id="lib:local:alpha",
            agent_profile_ids=[agent_a["id"], agent_b["id"], agent_c["id"]],
            owner_id=None,
        )
    assert first["assigned_agent_ids"] == [agent_b["id"]]
    reasons = {item["agent_id"]: item["reason"] for item in first["assign_warnings"]}
    assert "已分配同名技能" in reasons[agent_a["id"]]
    assert reasons[agent_c["id"]] == "无权操作该智能体"
    warning_c = next(item for item in first["assign_warnings"] if item["agent_id"] == agent_c["id"])
    assert warning_c["agent_name"] == ""
    detail_b = await client.get(f"/api/agents/{agent_b['id']}")
    assert detail_b.json()["skill_ids"] == ["custom-cli:beta", "lib:local:alpha"]

    # 重复调用幂等：不重复插绑定，已绑定视为成功。
    async with SessionLocal() as session:
        second = await skill_service.append_skill_to_agents(
            session,
            skill_id="lib:local:alpha",
            agent_profile_ids=[agent_a["id"], agent_b["id"]],
            owner_id=None,
        )
    assert second["assigned_agent_ids"] == [agent_b["id"]]
    assert any(item["agent_id"] == agent_a["id"] for item in second["assign_warnings"])
    async with SessionLocal() as session:
        ids = await skill_service.agent_skill_ids(session, agent_b["id"])
    assert ids == ["custom-cli:beta", "lib:local:alpha"]

    # 不存在的智能体与越权智能体回报同一口径，避免探测存在性。
    async with SessionLocal() as session:
        missing = await skill_service.append_skill_to_agents(
            session,
            skill_id="lib:local:alpha",
            agent_profile_ids=["missing-agent-id"],
            owner_id=None,
        )
    assert missing["assigned_agent_ids"] == []
    assert missing["assign_warnings"][0]["reason"] == "无权操作该智能体"
    assert missing["assign_warnings"][0]["agent_name"] == ""

    # 管理员也不能把某用户技能库里的技能绑定到别人名下的智能体（运行时会被过滤成幽灵绑定）。
    async with SessionLocal() as session:
        skill_row = await session.get(Skill, "lib:local:alpha")
        skill_row.owner_id = "owner-a"
        profile_c = await session.get(AgentProfile, agent_c["id"])
        profile_c.owner_id = "owner-b"
        await session.commit()
        cross_owner = await skill_service.append_skill_to_agents(
            session,
            skill_id="lib:local:alpha",
            agent_profile_ids=[agent_c["id"]],
            owner_id="owner-a",
            is_admin=True,
        )
    assert cross_owner["assigned_agent_ids"] == []
    assert "不在该智能体的技能库里" in cross_owner["assign_warnings"][0]["reason"]


def test_uninstall_legacy_native_market_skill_with_missing_dir_is_safe(tmp_path: Path):
    """旧布局原生目录里的市场技能目录已消失时，卸载保持安全幂等。"""
    row = Skill(
        id="claude-code:ghost",
        type_id="claude-code",
        slug="ghost",
        name="幽灵技能",
        source_kind=skill_service.MARKET_SOURCE,
        path=str(tmp_path / "gone"),
    )
    assert skill_service._remove_installed_skill(row) is None


async def test_export_refuses_paths_outside_declared_roots(
    client: httpx.AsyncClient, catalog: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """数据库里的路径越出适配器声明的技能根时，导出要拒绝（与删除同一道护栏）。"""
    from app.models import Skill

    monkeypatch.setattr(
        skill_service,
        "skill_roots_for_type",
        lambda _type_id: [skill_service.SkillRoot(str(catalog))],
    )
    outside = write_skill(tmp_path / "outside-root", "outside")
    async with SessionLocal() as session:
        session.add(
            Skill(
                id="custom-cli:outside",
                type_id="custom-cli",
                slug="outside",
                name="越界技能",
                source_kind="user",
                path=str(outside),
            )
        )
        await session.commit()

    exported = await client.get("/api/skills/custom-cli:outside/export")
    assert exported.status_code == 422
    assert "不在它所属的技能目录内" in exported.json()["detail"]


async def test_rescan_migrates_legacy_per_kernel_library(
    client: httpx.AsyncClient, transfer_home: Path
):
    """旧的「每内核一份」布局自动迁成「按 slug 一份」，每个技能只生成唯一一行。"""
    library = skill_service.get_settings().skill_libraries_root / "local"
    write_skill(library / "claude-code", "alpha")
    write_skill(library / "custom-cli", "alpha")  # 内容一致：应合并成一份
    write_skill(library / "claude-code", "beta")

    await client.post("/api/skills/rescan")

    assert (library / "alpha" / "SKILL.md").is_file()
    assert (library / "beta" / "SKILL.md").is_file()
    assert not (library / "claude-code").exists()
    assert not (library / "custom-cli").exists()

    items = (await client.get("/api/skills")).json()["items"]
    assert {item["id"] for item in items} == {"lib:local:alpha", "lib:local:beta"}
    assert {item["type_id"] for item in items} == {None}
    detail = (await client.get("/api/skills/lib:local:alpha")).json()
    assert detail["path"] == str(library / "alpha")


async def test_delete_platform_library_skill_removes_dir_and_all_assignments(
    client: httpx.AsyncClient, transfer_home: Path
):
    """删除平台技能直接移除唯一目录和所有智能体绑定。"""
    library = skill_service.get_settings().skill_libraries_root / "local"
    write_skill(library, "alpha")
    await client.post("/api/skills/rescan")
    agent = await make_agent(client)
    assigned = await client.put(
        f"/api/agents/{agent['id']}/skills",
        json={"skill_ids": ["lib:local:alpha"]},
    )
    assert assigned.status_code == 200, assigned.text

    removed = await client.delete("/api/skills/lib:local:alpha")
    assert removed.status_code == 200, removed.text
    assert removed.json()["remaining_kernels"] == []
    assert not (library / "alpha").exists()
    assert (await client.get("/api/skills/lib:local:alpha")).status_code == 404
    read = await client.get(f"/api/agents/{agent['id']}")
    assert read.json()["skill_ids"] == []


async def test_deprecated_mount_endpoints_are_removed(
    client: httpx.AsyncClient, transfer_home: Path
):
    """废弃的内核挂载端点与技能市场内核列表已清理。"""
    write_skill(transfer_home / "custom" / "skills", "alpha")
    await client.post("/api/skills/rescan")
    copied = await client.post(
        "/api/skills/custom-cli:alpha/copy", json={"type_id": "claude-code"}
    )
    assert copied.status_code in (404, 405)
    copied_all = await client.post("/api/skills/custom-cli:alpha/copy-all")
    assert copied_all.status_code in (404, 405)
    kernels = await client.get("/api/skillhub/kernels")
    assert kernels.status_code == 404


def test_library_skill_id_is_kernel_agnostic():
    """平台技能库标识与内核无关：``lib:<owner 或 local>:<slug>``。"""
    assert library_skill_id("pdf", "u1") == "lib:u1:pdf"
    assert library_skill_id("pdf", None) == "lib:local:pdf"


def test_is_library_skill_id_recognizes_new_and_legacy_formats():
    """新旧两种库标识都能识别，共享技能标识不误判。"""
    assert is_library_skill_id("lib:u1:pdf")
    assert is_library_skill_id("kernel-a:lib:u1:pdf")
    assert not is_library_skill_id("kernel-a:pdf")


def test_canonical_library_skill_id_normalizes_only_legacy_ids():
    """旧格式转换为新格式；新格式与共享技能返回 None。"""
    assert canonical_library_skill_id("kernel-a:lib:u1:pdf") == "lib:u1:pdf"
    assert canonical_library_skill_id("lib:u1:pdf") is None
    assert canonical_library_skill_id("kernel-a:pdf") is None


def test_skill_spec_library_id_is_kernel_agnostic():
    """库技能规格的 id 不携带内核 id，即使 type_id 为空也稳定。"""
    spec = SkillSpec(slug="pdf", name="PDF", library=True, owner_id="u1")
    assert spec.id == "lib:u1:pdf"
