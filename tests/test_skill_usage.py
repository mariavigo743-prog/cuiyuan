"""技能 usage 追踪与 curator 测试（B2 — Hermes 借鉴）。

覆盖：bump_* 落盘 .usage.json / stale 检测 / curator 归档 stale 技能 /
mark_agent_created 标记。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.skills import usage as skill_usage  # noqa: E402
from devai.skills.manager import create_skill  # noqa: E402


def _mk_skill(root: Path, name: str, content: str) -> None:
    r = create_skill(name, "general", content, root, agent_created=True)
    assert r.get("success"), r


def _usage_path(root: Path) -> Path:
    return root / ".usage.json"


# ── bump 落盘 ───────────────────────────────────────────────────────


def test_bump_view_patch_edit_persist(tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    _mk_skill(root, "test-skill", "# Test\n\nbody")
    up = _usage_path(root)

    skill_usage.bump_view("test-skill", up)
    skill_usage.bump_patch("test-skill", up)
    skill_usage.bump_edit("test-skill", up)

    entry = skill_usage.get_usage_entry("test-skill", up)
    assert entry is not None
    assert entry["view_count"] == 1
    assert entry["patch_count"] == 1
    assert entry["edit_count"] == 1


def test_mark_agent_created(tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    _mk_skill(root, "agent-skill", "# Agent\n\nbody")
    up = _usage_path(root)
    skill_usage.mark_agent_created("agent-skill", up)
    assert skill_usage.is_agent_created("agent-skill", up) is True


def test_mark_archived(tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    _mk_skill(root, "arch-me", "# Arch\n\nbody")
    up = _usage_path(root)
    skill_usage.mark_archived("arch-me", up)
    entry = skill_usage.get_usage_entry("arch-me", up)
    assert entry["archived_at"] is not None


# ── stale 检测 ───────────────────────────────────────────────────────


def _write_usage(up: Path, name: str, days_old: int) -> None:
    """写一个 last_activity_at 在 days_old 天前的 usage 条目。"""
    old = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
    data = skill_usage.load_usage(up)
    data[name] = {
        "name": name, "view_count": 0, "use_count": 0, "patch_count": 0,
        "edit_count": 0, "last_activity_at": old, "created_at": old,
        "agent_created": True,
    }
    skill_usage.save_usage(up, data)


def test_list_stale_skills_detects_old_only(tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    _mk_skill(root, "old-skill", "# Old\n\nbody")
    _mk_skill(root, "fresh-skill", "# Fresh\n\nbody")
    up = _usage_path(root)
    _write_usage(up, "old-skill", days_old=40)   # 超 30 天 → stale
    _write_usage(up, "fresh-skill", days_old=2)  # 近期 → 不 stale

    stale = skill_usage.list_stale_skills(up, stale_days=30)
    assert "old-skill" in stale
    assert "fresh-skill" not in stale


# ── curator 归档 ─────────────────────────────────────────────────────


def test_curator_archives_stale_skill(tmp_path):
    from devai.skills.curator import _curate_root

    root = tmp_path / "skills"
    root.mkdir()
    _mk_skill(root, "stale-one", "# Stale\n\nbody")
    _mk_skill(root, "fresh-one", "# Fresh\n\nbody")
    up = _usage_path(root)
    _write_usage(up, "stale-one", days_old=60)
    _write_usage(up, "fresh-one", days_old=1)

    r = _curate_root(root, stale_days=30)
    assert r["archived"] == ["stale-one"]
    # stale 技能移到 .archive/，原目录消失
    assert not (root / "stale-one").is_dir()
    assert (root / ".archive").is_dir()
    assert any((root / ".archive").iterdir())
    # 近期技能保留
    assert (root / "fresh-one").is_dir()


def test_curator_archives_user_skills_too(tmp_path):
    """按用户决策：curator 归档所有 stale 技能（含非 agent_created）。"""
    from devai.skills.curator import _curate_root

    root = tmp_path / "skills"
    root.mkdir()
    # 用户手写技能（agent_created=False）
    r = create_skill("user-skill", "general", "# User\n\nbody", root, agent_created=False)
    assert r.get("success")
    up = _usage_path(root)
    _write_usage(up, "user-skill", days_old=90)

    rr = _curate_root(root, stale_days=30)
    assert "user-skill" in rr["archived"]
    assert not (root / "user-skill").is_dir()


def test_curator_skips_missing_skill_dir(tmp_path):
    """usage 有记录但技能目录已不存在 → 跳过不崩。"""
    from devai.skills.curator import _curate_root

    root = tmp_path / "skills"
    root.mkdir()
    up = _usage_path(root)
    _write_usage(up, "ghost-skill", days_old=60)
    r = _curate_root(root, stale_days=30)
    assert r["archived"] == []
    assert r["skipped"] == 1
