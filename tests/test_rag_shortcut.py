"""RAG 空库短路测试 — 知识库为空时 _rag_build 直接返回，不做检索。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def test_engine_is_empty(tmp_path):
    """is_empty：空库 True，有文档 False。"""
    from devai.rag.engine import RAGEngine

    eng = RAGEngine(tmp_path)
    assert eng.is_empty() is True, "新库应为空"
    eng.add_text("测试内容", title="测试文档")
    assert eng.is_empty() is False, "有文档后不应为空"


def test_rag_build_shortcuts_on_empty(monkeypatch, tmp_path):
    """空库时 _rag_build 短路，不调 search。"""
    monkeypatch.setenv("DEVAI_RAG_ENABLED", "1")
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))

    import importlib
    import devai.api.pool as pool_mod
    importlib.reload(pool_mod)

    searched = {"called": False}

    class FakeEngine:
        def is_empty(self):
            return True

        def list_documents(self):
            return [{"title": "x", "chunks": 1}]

        def search(self, *a, **k):
            searched["called"] = True
            return []

    monkeypatch.setattr("devai.rag.engine.get_rag_engine", lambda tid: FakeEngine())
    ctx, refs = pool_mod._rag_build("问题", "t1")
    assert ctx == "", f"空库应返回空上下文, got {ctx!r}"
    assert refs == []
    assert searched["called"] is False, "空库不应触发 search"


def test_rag_build_uses_search_when_nonempty(monkeypatch, tmp_path):
    """非空库走检索。"""
    monkeypatch.setenv("DEVAI_RAG_ENABLED", "1")
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))

    import importlib
    import devai.api.pool as pool_mod
    importlib.reload(pool_mod)

    class FakeEngine:
        def is_empty(self):
            return False

        def list_documents(self):
            return [{"title": "文档", "chunks": 2}]

        def search(self, query, top_k=5):
            return [{"title": "文档", "matched_chunks": ["相关知识 chunk"]}]

    monkeypatch.setattr("devai.rag.engine.get_rag_engine", lambda tid: FakeEngine())
    ctx, refs = pool_mod._rag_build("问题", "t1")
    assert "文档" in ctx, f"应注入知识库上下文, got {ctx!r}"
    assert "chunk" in ctx
    assert refs == ["文档"]


def test_rag_build_disabled_returns_empty(monkeypatch, tmp_path):
    """DEVAI_RAG_ENABLED=0 → 直接空。"""
    monkeypatch.setenv("DEVAI_RAG_ENABLED", "0")
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))

    import importlib
    import devai.api.pool as pool_mod
    importlib.reload(pool_mod)

    ctx, refs = pool_mod._rag_build("问题", "t1")
    assert ctx == "" and refs == []
