from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.agents.builtin.harness_skills import (
    MAX_INDEX_BYTES,
    SkillReadError,
    SkillReader,
    render_skill_index,
)
from app.agents.skills import SkillSpec, safe_skill_dirname


def _skill(root, slug: str = "demo", **kwargs) -> SkillSpec:
    directory = root / (safe_skill_dirname(slug) or slug)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(
        f"# {slug}\n\n这是 {slug} 的说明。", encoding="utf-8"
    )
    return SkillSpec(
        type_id="openai-harness",
        slug=slug,
        name=kwargs.pop("name", slug.title()),
        description=kwargs.pop("description", "演示技能"),
        path=str(directory),
        **kwargs,
    )


def test_render_skill_index_points_at_materialised_copy(tmp_path):
    spec = _skill(
        tmp_path,
        name="演示技能",
        description="演示技能描述",
        when_to_use="当用户提到演示时",
    )
    text = render_skill_index(tmp_path, [spec])
    assert text is not None
    assert text.startswith("<available_skills>")
    assert "- name: 演示技能" in text
    assert "description: 演示技能描述" in text
    assert "when_to_use: 当用户提到演示时" in text
    assert str(tmp_path / "demo") in text


def test_render_skill_index_skips_missing_and_truncates_details(tmp_path):
    assert render_skill_index(tmp_path, []) is None
    missing = SkillSpec(
        type_id="openai-harness", slug="gone", name="已消失", path=str(tmp_path / "gone")
    )
    assert render_skill_index(tmp_path, [missing]) is None

    specs = [
        _skill(tmp_path, slug=f"skill-{index}", description="长描述" * 200)
        for index in range(40)
    ]
    text = render_skill_index(tmp_path, specs)
    assert text is not None
    assert len(text.encode("utf-8")) <= MAX_INDEX_BYTES + 100  # 允许末尾截断提示
    assert "skill-39" in text


def test_skill_reader_reads_default_and_nested_files(tmp_path):
    spec = _skill(tmp_path)
    references = tmp_path / "demo" / "references"
    references.mkdir()
    (references / "guide.md").write_text("详细指南", encoding="utf-8")
    reader = SkillReader(tmp_path, [spec])

    default = reader.call("Demo")
    assert "这是 demo 的说明" in default
    assert "可用文件：" in default and "references/guide.md" in default

    nested = reader.call("demo", "references/guide.md")
    assert "详细指南" in nested

    with pytest.raises(SkillReadError):
        reader.call("nope")
    assert "Demo" in reader.available_names()


def test_skill_reader_rejects_path_escapes(tmp_path):
    spec = _skill(tmp_path)
    outside = tmp_path / "secret.txt"
    outside.write_text("绝密", encoding="utf-8")
    reader = SkillReader(tmp_path, [spec])

    for bad in ("../secret.txt", "/etc/passwd", "a/../../secret.txt", "C:/windows/win.ini"):
        with pytest.raises(SkillReadError):
            reader.call("demo", bad)


def test_skill_reader_rejects_non_string_and_nul_arguments(tmp_path):
    """模型可能把 name/path 传成数字或带 \\x00；必须转成可读错误，不能崩整轮。"""
    spec = _skill(tmp_path)
    reader = SkillReader(tmp_path, [spec])

    for bad_name in (123, None, {"a": 1}):
        with pytest.raises(SkillReadError):
            reader.call(bad_name)  # type: ignore[arg-type]
    for bad_path in (123, {"a": 1}, "a\x00b"):
        with pytest.raises(SkillReadError):
            reader.call("demo", bad_path)  # type: ignore[arg-type]


def test_skill_reader_reads_only_up_to_limit(tmp_path, monkeypatch):
    """大文件不能先整块读入内存；实现应只读 limit+1 字节。"""
    spec = _skill(tmp_path)
    target = tmp_path / "demo" / "big.txt"
    target.write_bytes(b"x" * (200 * 1024 + 10))
    reader = SkillReader(tmp_path, [spec])

    def fail_read_bytes(_self):
        raise AssertionError("不应该整文件 read_bytes")

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)
    output = reader.call("demo", "big.txt")
    assert "已截断" in output


def test_skill_reader_rejects_symlink_escape(tmp_path):
    spec = _skill(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("绝密", encoding="utf-8")
    link = tmp_path / "demo" / "leak.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台不支持符号链接")
    reader = SkillReader(tmp_path, [spec])
    with pytest.raises(SkillReadError):
        reader.call("demo", "leak.txt")


def test_skill_reader_reports_binary(tmp_path):
    spec = _skill(tmp_path)
    (tmp_path / "demo" / "image.bin").write_bytes(b"\xff\xfe\x00\x01")
    reader = SkillReader(tmp_path, [spec])
    assert "二进制文件，未读取" in reader.call("demo", "image.bin")


def test_process_kernel_is_skill_capable_without_native_roots():
    """能力判定看声明，不看技能根：进程内内核没有根也能挂技能。"""
    from app.agents import get_agent
    from app.runtime import skills as skill_service

    definition = get_agent("openai-harness")
    assert definition.skill_roots() == []
    skill_service._ensure_skill_capable("openai-harness")
    assert "openai-harness" in skill_service._skill_capable_type_ids()
