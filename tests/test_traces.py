"""可观测性追踪测试。

覆盖（隔离 DEVAI_HOME，mock litellm.acompletion 不打网络）：
- SessionDB trace 方法 CRUD（create/finish/add_span/get/list/stats）
- 成本估算（token × 单价）
- Tracer contextvars 嵌套（llm 下挂 tool span）、异常 span、开关关闭
- 埋点回归：pool.stream_chat 产生完整 trace + llm/tool span
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import pytest

_TMP_HOME = tempfile.mkdtemp(prefix="devai-trace-test-")
os.environ["DEVAI_HOME"] = _TMP_HOME
os.environ.setdefault("DEVAI_RAG_ENABLED", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _new_db():
    """建一个隔离的 SessionDB（唯一临时文件，避免跨测试污染）。"""
    import uuid

    from devai.state import SessionDB

    return SessionDB(Path(_TMP_HOME) / f"trace-{uuid.uuid4().hex[:8]}.db")


# ── SessionDB trace 方法 CRUD ─────────────────────────────────────────────


def test_trace_crud():
    db = _new_db()
    try:
        db.create_trace("tr-1", tenant_id="t1", conversation_id="c1",
                        user_message="你好", platform="web", model="deepseek-v4-flash",
                        started_at="2026-08-12T10:00:00")
        # get
        t = db.get_trace("tr-1")
        assert t and t["trace_id"] == "tr-1" and t["status"] == "running"
        # finish
        db.finish_trace("tr-1", status="success", ended_at="2026-08-12T10:00:05",
                        duration_ms=5000, total_input=100, total_output=20,
                        cache_read=50, est_cost=0.01)
        t = db.get_trace("tr-1")
        assert t["status"] == "success" and t["duration_ms"] == 5000
        assert t["total_input"] == 100 and t["est_cost"] == 0.01
        # list（租户过滤）
        db.create_trace("tr-2", tenant_id="t2", user_message="x", started_at="2026-08-12T09:00:00")
        rows = db.list_traces(tenant_id="t1")
        assert len(rows) == 1 and rows[0]["trace_id"] == "tr-1"
        # status 过滤
        rows = db.list_traces(tenant_id="t1", status="success")
        assert len(rows) == 1
        rows = db.list_traces(tenant_id="t1", status="error")
        assert len(rows) == 0
    finally:
        db.close()


def test_trace_spans():
    db = _new_db()
    try:
        db.create_trace("tr-s", tenant_id="t1", started_at="2026-08-12T10:00:00")
        db.add_span("sp-1", trace_id="tr-s", kind="llm", name="completion",
                    started_at="2026-08-12T10:00:00", duration_ms=100,
                    tokens_in=50, tokens_out=10)
        db.add_span("sp-2", trace_id="tr-s", parent_span_id="sp-1", kind="tool",
                    name="read_file", started_at="2026-08-12T10:00:01",
                    duration_ms=20, status="success")
        spans = db.get_spans("tr-s")
        assert len(spans) == 2
        assert spans[0]["kind"] == "llm" and spans[0]["parent_span_id"] is None
        assert spans[1]["parent_span_id"] == "sp-1"
    finally:
        db.close()


def test_trace_stats():
    db = _new_db()
    try:
        db.create_trace("tr-1", tenant_id="t1", started_at="2026-08-12T10:00:00")
        db.finish_trace("tr-1", status="success", duration_ms=1000, est_cost=0.01)
        db.create_trace("tr-2", tenant_id="t1", started_at="2026-08-12T10:01:00")
        db.finish_trace("tr-2", status="error", duration_ms=500, est_cost=0.02)
        db.add_span("sp-a", trace_id="tr-1", kind="tool", name="read_file",
                    duration_ms=10, status="success")
        db.add_span("sp-b", trace_id="tr-1", kind="tool", name="bash",
                    duration_ms=20, status="error")
        s = db.trace_stats(tenant_id="t1")
        assert s["total_traces"] == 2 and s["success_rate"] == 50.0
        assert s["error_count"] == 1
        assert s["total_cost"] == pytest.approx(0.03, abs=0.001)
        # 工具成功率
        tool = {x["name"]: x for x in s["tool_breakdown"]}
        assert tool["read_file"]["success_rate"] == 100.0
        assert tool["bash"]["success_rate"] == 0.0
        # kind 平均耗时
        kinds = {x["kind"]: x for x in s["kind_breakdown"]}
        assert "tool" in kinds and kinds["tool"]["avg_duration_ms"] == 15
    finally:
        db.close()


# ── 成本估算 ───────────────────────────────────────────────────────────────


def test_estimate_cost(monkeypatch):
    from devai.trace.tracer import estimate_cost

    # 默认 DeepSeek 定价
    cost = estimate_cost(1_000_000, 1_000_000, 500_000)
    # 1M*0.5 + 1M*1.5 + 0.5M*0.1 = 0.5 + 1.5 + 0.05 = 2.05
    assert cost == pytest.approx(2.05, abs=0.001)
    # env 覆盖
    monkeypatch.setenv("DEVAI_PRICE_INPUT", "1.0")
    assert estimate_cost(1_000_000, 0, 0) == pytest.approx(1.0, abs=0.001)


# ── Tracer ─────────────────────────────────────────────────────────────────


def test_tracer_nested_spans(tmp_path, monkeypatch):
    """llm span 下挂 tool span（contextvars 父子关系）。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.trace.tracer import Tracer, get_tracer

    tr = Tracer()
    # 用 get_session_store 会连真实 store，这里直接测 store 方法层面
    # 先建 trace 到 db
    from devai.state import SessionDB

    db = SessionDB(tmp_path / "t.db")
    try:
        tr._store = type("S", (), {"_get_db": lambda self, t: db})()
        tr.start_trace(tenant_id="t1", conversation_id="c1", user_message="hi")

        async def _run():
            async with tr.span("llm", "completion", model="m") as llm_sp:
                llm_sp["tokens_in"] = 10
                async with tr.span("tool", "read_file") as tool_sp:
                    tool_sp["tokens_out"] = 0
                return llm_sp

        llm_span = asyncio.run(_run())
        tr.finish_trace("success")
        # 读库验证父子关系
        spans = db.get_spans("tr-" if False else next(
            r["trace_id"] for r in db.list_traces(tenant_id="t1") if r["trace_id"]))
        kinds = {s["name"]: s for s in spans}
        assert "completion" in kinds and "read_file" in kinds
        assert kinds["read_file"]["parent_span_id"] == kinds["completion"]["span_id"]
    finally:
        db.close()


def test_tracer_disabled(monkeypatch, tmp_path):
    """开关关闭时不记录。"""
    monkeypatch.setenv("DEVAI_TRACE_ENABLED", "0")
    from devai.trace.tracer import Tracer

    tr = Tracer()
    assert tr.enabled is False
    assert tr.start_trace(tenant_id="t", user_message="x") is None


# ── 埋点回归：pool.stream_chat 产生完整 trace ──────────────────────────────


def _chunk(content=None, finish=False, usage=None):
    class _Delta:
        def __init__(self):
            self.content = content
            self.tool_calls = []
            self.reasoning_content = None

    class _Choice:
        def __init__(self):
            self.delta = _Delta()

    class _Chunk:
        pass

    c = _Chunk()
    c.choices = [] if finish else [_Choice()]
    c.usage = usage
    c._hidden_params = {}
    return c


def test_stream_chat_produces_trace(monkeypatch, tmp_path):
    """一次 stream_chat（无工具）→ 产生 1 条 trace + 1 个 llm span。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.api.pool import AgentPool

    async def fake_acompletion(**kwargs):
        async def gen():
            yield _chunk(content="你好")
            yield _chunk(finish=True, usage={
                "prompt_tokens": 500, "completion_tokens": 20,
                "total_tokens": 520, "prompt_tokens_details": {"cached_tokens": 100},
                "cache_read_input_tokens": 100, "cache_creation_input_tokens": 50,
            })
        return gen()

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    pool = AgentPool()
    try:
        async def _collect():
            async for _item in pool.stream_chat("t-trace", "你好", conversation_id="tc-1"):
                pass
        asyncio.run(_collect())
        # 读 trace 库验证
        from devai.api.deps import get_session_store

        store = get_session_store()
        db = store._get_db("t-trace")
        rows = db.list_traces(tenant_id="t-trace")
        assert len(rows) == 1, rows
        assert rows[0]["status"] == "success"
        assert rows[0]["total_input"] == 500 and rows[0]["total_output"] == 20
        spans = db.get_spans(rows[0]["trace_id"])
        # 可能含 rag span（_rag_build 即使未启用也 begin/end 一个"RAG 未启用" span）+ llm span
        kinds = {s["kind"] for s in spans}
        assert "llm" in kinds, spans
        llm_spans = [s for s in spans if s["kind"] == "llm"]
        assert len(llm_spans) >= 1
    finally:
        pool.shutdown()
