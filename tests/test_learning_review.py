"""学习复盘技能动作测试（A4 — Hermes 借鉴）。

覆盖：review 决策能 create/patch/edit/archive 技能；
四动作解析；API 侧 _apply_skill_decision 分派；CLI 侧 _execute_skill_decision。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# ── API 侧 _apply_skill_decision ────────────────────────────────────


def _skill_md(skills_dir: Path, name: str) -> Path:
    return skills_dir / name / "SKILL.md"


def test_apply_create_skill(tmp_path):
    from devai.api.learning import _apply_skill_decision

    skills = tmp_path / "skills"
    applied, label = _apply_skill_decision(
        {"action": "create_skill", "name": "test-skill", "category": "general",
         "content": "# Test Skill\n\nHow to do X"},
        skills,
    )
    assert applied is True
    assert "test-skill" in label
    md = _skill_md(skills, "test-skill")
    assert md.is_file()
    assert "agent_created: true" in md.read_text(encoding="utf-8")


def test_apply_patch_skill(tmp_path):
    from devai.api.learning import _apply_skill_decision

    skills = tmp_path / "skills"
    _apply_skill_decision(
        {"action": "create_skill", "name": "patch-me", "category": "general",
         "content": "# Patch Me\n\n这是描述句\n\n## 原内容段\n\n细节"},
        skills,
    )
    applied, label = _apply_skill_decision(
        {"action": "patch_skill", "name": "patch-me",
         "old_text": "## 原内容段", "new_text": "## 新内容段"},
        skills,
    )
    assert applied is True
    assert "已完善" in label
    md = _skill_md(skills, "patch-me").read_text(encoding="utf-8")
    assert "## 新内容段" in md
    assert "## 原内容段" not in md


def test_apply_edit_skill(tmp_path):
    from devai.api.learning import _apply_skill_decision

    skills = tmp_path / "skills"
    _apply_skill_decision(
        {"action": "create_skill", "name": "edit-me", "category": "general",
         "content": "# Edit Me\n\n旧全文"},
        skills,
    )
    applied, label = _apply_skill_decision(
        {"action": "edit_skill", "name": "edit-me", "content": "# Edit Me\n\n全新全文"},
        skills,
    )
    assert applied is True
    assert "已修正" in label
    md = _skill_md(skills, "edit-me").read_text(encoding="utf-8")
    assert "全新全文" in md
    assert "旧全文" not in md


def test_apply_archive_skill(tmp_path):
    from devai.api.learning import _apply_skill_decision

    skills = tmp_path / "skills"
    _apply_skill_decision(
        {"action": "create_skill", "name": "archive-me", "category": "general",
         "content": "# Archive Me\n\nbody"},
        skills,
    )
    applied, label = _apply_skill_decision(
        {"action": "archive_skill", "name": "archive-me"},
        skills,
    )
    assert applied is True
    assert "已归档" in label
    assert not (skills / "archive-me").exists()
    # 归档到 .archive/（对 skills_list 自动隐藏）
    assert (skills / ".archive").is_dir()
    assert any((skills / ".archive").iterdir())


def test_apply_unknown_action_noop(tmp_path):
    from devai.api.learning import _apply_skill_decision

    skills = tmp_path / "skills"
    applied, _ = _apply_skill_decision(
        {"action": "xxx", "name": "whatever", "content": "x"},
        skills,
    )
    assert applied is False


# ── CLI 侧 _execute_skill_decision（review.py）───────────────────────


class _DummyAgent:
    def __init__(self, skills_dir: Path):
        self.skills_dir = skills_dir


def test_execute_skill_decision_patch(tmp_path):
    from devai.learning.review import BackgroundReviewer

    skills = tmp_path / "skills"
    agent = _DummyAgent(skills)
    reviewer = BackgroundReviewer(agent)

    from devai.skills.manager import create_skill

    create_skill(
        "cli-skill", "general",
        "# Cli Skill\n\n描述句\n\n## 旧段\n\n细节", skills, agent_created=True,
    )

    result = reviewer._execute_skill_decision(
        {"action": "patch_skill", "name": "cli-skill",
         "old_text": "## 旧段", "new_text": "## 新段"},
    )
    assert result.get("patched") is True
    md = (skills / "cli-skill" / "SKILL.md").read_text(encoding="utf-8")
    assert "## 新段" in md
    assert "## 旧段" not in md


def test_execute_skill_decision_archive(tmp_path):
    from devai.learning.review import BackgroundReviewer

    skills = tmp_path / "skills"
    agent = _DummyAgent(skills)
    reviewer = BackgroundReviewer(agent)

    from devai.skills.manager import create_skill

    create_skill("old-skill", "general", "# Old\n\nbody", skills, agent_created=True)

    result = reviewer._execute_skill_decision(
        {"action": "archive_skill", "name": "old-skill"},
    )
    assert result.get("archived") is True
    assert not (skills / "old-skill").exists()


# ── 决策 JSON 解析（COMBINED 响应格式）───────────────────────────────


def test_parse_patch_skill_response():
    from devai.api.learning import _parse_response

    parsed = _parse_response(
        '{"memory": null, "skill": {"action": "patch_skill", "name": "x", '
        '"old_text": "a", "new_text": "b"}}'
    )
    assert parsed["skill"]["action"] == "patch_skill"


def test_parse_review_response_actions():
    from devai.learning.review import BackgroundReviewer

    reviewer = BackgroundReviewer(_DummyAgent(Path(".")))
    for action in ("create_skill", "patch_skill", "edit_skill", "archive_skill"):
        parsed = reviewer._parse_review_response(
            '{"memory": null, "skill": {"action": "%s", "name": "n"}}' % action
        )
        assert parsed["skill"]["action"] == action
