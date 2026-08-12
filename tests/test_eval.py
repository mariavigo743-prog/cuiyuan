"""评估资产闭环测试（书 6.8：生产轨迹 → 评估资产）。

覆盖（隔离 DEVAI_HOME）：
- 从 trace 筛失败案例 → 脱敏 → 入评估集
- 去重（同一失败 trace 不重复收集）
- 成功 trace 跳过
- 含错误 span 的成功 trace 也收集（可疑）
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

_TMP_HOME = tempfile.mkdtemp(prefix="devai-eval-test-")
os.environ["DEVAI_HOME"] = _TMP_HOME
os.environ.setdefault("DEVAI_RAG_ENABLED", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.state import SessionDB  # noqa: E402


def _db():
    return SessionDB(Path(_TMP_HOME) / "eval-test.db")


class _Store:
    def __init__(self, db):
        self._db = db

    def _get_db(self, tenant_id):
        return self._db


def test_collect_failed_trace_redacts():
    """失败 trace 被收集，手机号脱敏。"""
    db = _db()
    try:
        db.create_trace("tr-fail", tenant_id="t1", user_message="手机13812345678 帮我删",
                        started_at="2026-08-12T10:00:00")
        db.finish_trace("tr-fail", status="error", error="权限不足")
        db.add_span("sp1", trace_id="tr-fail", kind="tool", name="bash",
                    status="error", error="Permission denied", started_at="2026-08-12T10:00:00")

        from devai.eval import collect_from_traces, list_regression

        added = collect_from_traces(_Store(db), "t1")
        assert added == 1
        cases = list_regression()
        assert len(cases) == 1
        c = cases[0]
        assert "13812345678" not in c["user_message"]
        assert "138****5678" in c["user_message"]
        assert c["failed_tool"] == "bash"
        assert c["status"] == "error"
    finally:
        db.close()


def test_collect_dedup():
    """同一失败 trace 重复收集 → 去重。"""
    db = _db()
    try:
        db.create_trace("tr1", tenant_id="t1", user_message="问题A",
                        started_at="2026-08-12T10:00:00")
        db.finish_trace("tr1", status="error", error="e1")
        db.create_trace("tr2", tenant_id="t1", user_message="问题B",
                        started_at="2026-08-12T10:01:00")
        db.finish_trace("tr2", status="error", error="e2")

        from devai.eval import collect_from_traces

        assert collect_from_traces(_Store(db), "t1") == 2
        assert collect_from_traces(_Store(db), "t1") == 0  # 去重
    finally:
        db.close()


def test_collect_skips_success():
    """成功 trace（无错误 span）不收集。"""
    db = _db()
    try:
        db.create_trace("tr-ok", tenant_id="t1", user_message="你好",
                        started_at="2026-08-12T10:00:00")
        db.finish_trace("tr-ok", status="success")
        db.add_span("sp1", trace_id="tr-ok", kind="llm", name="completion",
                    status="success", started_at="2026-08-12T10:00:00")

        from devai.eval import collect_from_traces

        assert collect_from_traces(_Store(db), "t1") == 0
    finally:
        db.close()


def test_collect_success_with_error_span(monkeypatch, tmp_path):
    """成功 trace 但含错误 span（某工具反复失败）→ 可疑，收集。

    用独立 DEVAI_HOME 隔离回归文件（避免与其他测试共享污染）。
    """
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    db = SessionDB(tmp_path / "t.db")
    try:
        db.create_trace("tr-susp", tenant_id="t1", user_message="再试一次",
                        started_at="2026-08-12T10:00:00")
        db.finish_trace("tr-susp", status="success")
        db.add_span("sp1", trace_id="tr-susp", kind="tool", name="bash",
                    status="error", error="Permission denied", started_at="2026-08-12T10:00:00")
        db.add_span("sp2", trace_id="tr-susp", kind="llm", name="completion",
                    status="success", started_at="2026-08-12T10:00:01")

        from devai.eval import collect_from_traces, list_regression

        assert collect_from_traces(_Store(db), "t1") == 1
        assert list_regression()[0]["failed_tool"] == "bash"
    finally:
        db.close()
