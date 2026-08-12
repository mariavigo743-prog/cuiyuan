"""Goal 判官模式测试（C1 — Hermes goals.py 借鉴）。

覆盖：set/get/clear 持久化 / judge 判定 done/continue/wait / 坏输出 fail-open /
continuation 有界 / 解析 JSON。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.goals.manager import (  # noqa: E402
    GoalState,
    _parse_judge_output,
    clear_goal,
    get_goal,
    judge_goal,
    set_goal,
)


@pytest.fixture(autouse=True)
def _clean_goals(tmp_path, monkeypatch):
    """隔离 goals 目录 + 清内存注册表。"""
    monkeypatch.setattr("devai.goals.manager.get_data_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(
        "devai.goals.manager._registry", {}, raising=False,
    )
    yield
    from devai.goals import manager as gm
    gm._registry.clear()


# ── set/get/clear 持久化 ─────────────────────────────────────────────


def test_set_get_goal(tmp_path):
    g = set_goal("conv-1", "完成登录功能")
    assert g.status == "active"
    assert g.continuation_count == 0
    got = get_goal("conv-1")
    assert got is not None
    assert got.text == "完成登录功能"
    assert got.goal_id == g.goal_id


def test_goal_persisted_to_disk(tmp_path):
    set_goal("conv-2", "修复测试")
    path = tmp_path / "goals" / "conv-2.json"
    assert path.is_file()
    import json
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["text"] == "修复测试"


def test_clear_goal_abandons(tmp_path):
    set_goal("conv-3", "目标")
    clear_goal("conv-3")
    g = get_goal("conv-3")
    assert g is not None
    assert g.status == "abandoned"


def test_get_missing_goal_none(tmp_path):
    assert get_goal("no-such-conv") is None


# ── judge 解析 ───────────────────────────────────────────────────────


def test_parse_done():
    verdict, cont = _parse_judge_output('{"verdict": "done", "continuation": ""}')
    assert verdict == "done"
    assert cont == ""


def test_parse_continue():
    verdict, cont = _parse_judge_output('{"verdict": "continue", "continuation": "继续排查错误"}')
    assert verdict == "continue"
    assert cont == "继续排查错误"


def test_parse_wait():
    verdict, _ = _parse_judge_output('{"verdict": "wait", "reason": "需要用户输入"}')
    assert verdict == "wait"


def test_parse_fenced_json():
    verdict, cont = _parse_judge_output('```json\n{"verdict": "continue", "continuation": "x"}\n```')
    assert verdict == "continue"
    assert cont == "x"


def test_parse_invalid_fail_open_done():
    # 坏输出 → done（防死循环，对应 Hermes fail-open）
    assert _parse_judge_output("无法理解") == ("done", "")
    assert _parse_judge_output("") == ("done", "")


# ── judge_goal 决策（monkeypatch judge LLM） ─────────────────────────


def test_judge_done(tmp_path, monkeypatch):
    g = set_goal("conv-j1", "完成")
    monkeypatch.setattr(
        "devai.goals.manager._call_judge_llm",
        lambda prompt: '{"verdict": "done", "continuation": ""}',
    )
    verdict, cont = judge_goal(g, [{"role": "user", "content": "hi"}])
    assert verdict == "done"
    assert cont == ""
    assert g.status == "done"  # 标记完成并落盘


def test_judge_continue_returns_continuation(tmp_path, monkeypatch):
    g = set_goal("conv-j2", "继续")
    monkeypatch.setattr(
        "devai.goals.manager._call_judge_llm",
        lambda prompt: '{"verdict": "continue", "continuation": "下一步"}',
    )
    verdict, cont = judge_goal(g, [{"role": "user", "content": "hi"}])
    assert verdict == "continue"
    assert cont == "下一步"
    assert g.status == "active"  # 未完成，保持 active


def test_judge_failure_fail_open_done(tmp_path, monkeypatch):
    g = set_goal("conv-j3", "目标")
    monkeypatch.setattr(
        "devai.goals.manager._call_judge_llm",
        lambda prompt: None,  # LLM 失败
    )
    verdict, cont = judge_goal(g, [{"role": "user", "content": "hi"}])
    assert verdict == "done"  # fail-open：不循环


def test_judge_inactive_goal_done(tmp_path, monkeypatch):
    g = set_goal("conv-j4", "目标")
    clear_goal("conv-j4")
    verdict, cont = judge_goal(g, [{"role": "user", "content": "hi"}])
    assert verdict == "done"


def test_judge_continuation_bounded(tmp_path, monkeypatch):
    """continuation 有界：模拟续跑计数超过上限后不再续（judge 侧不强制）。"""
    g = set_goal("conv-j5", "目标")
    g.max_continuations = 3
    g.continuation_count = 3  # 已达上限
    monkeypatch.setattr(
        "devai.goals.manager._call_judge_llm",
        lambda prompt: '{"verdict": "continue", "continuation": "再来"}',
    )
    verdict, cont = judge_goal(g, [{"role": "user", "content": "hi"}])
    # judge 自身返回 continue；上限判断在调用方（chat.py _event_stream）
    assert verdict == "continue"
    assert g.continuation_count == 3  # judge 不自行递增，由调用方控制
