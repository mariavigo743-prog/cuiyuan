"""记忆压缩与版本化测试 — P0 重要性淘汰 / P0 版本化 replace / P1 整理四字段。

验证：
- meta.access_count 自增 + compute_importance 综合评分
- _enforce_char_limit 按重要性淘汰（非 FIFO）+ 淘汰条目归档 archive.md
- replace 记录版本（keep_history=False 只留最新 / True 保留全链）+ rekey 保元数据
- archive_low_importance 低分超龄记忆降级
- MemoryStore.search 覆盖活跃 + 归档（冷记忆可召回）
- 整理 LLM 四字段解析 + 聚类摘要归档原文 + 泛化写入
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _make_stores(tmp_path, **kwargs):
    """创建隔离的 MemoryStore + MetaStore。"""
    from devai.memory.meta import MemoryMetaStore
    from devai.memory.store import MemoryStore

    meta = MemoryMetaStore(tmp_path)
    store = MemoryStore(tmp_path, meta_store=meta, **kwargs)
    store.load_from_disk()
    return store, meta


def _age_meta(meta_path: Path, content: str, iso: str) -> None:
    """把某条记忆的 last_accessed_at 改成指定时间（直接改 meta.json）。"""
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    data["entries"]["memory"][content]["last_accessed_at"] = iso
    meta_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ── P0 重要性评分 ────────────────────────────────────────────────────────────


def test_access_count_increments_on_touch(tmp_path):
    """touch 自增 access_count。"""
    from devai.memory.meta import MemoryMetaStore

    meta = MemoryMetaStore(tmp_path)
    meta.ensure("memory", "被频繁使用的记忆", source="manual")
    assert meta.get("memory", "被频繁使用的记忆")["access_count"] == 0

    for _ in range(3):
        meta.touch("memory", "被频繁使用的记忆")
    assert meta.get("memory", "被频繁使用的记忆")["access_count"] == 3


def test_importance_score_fresh_high_vs_stale_low(tmp_path):
    """评分：高频高权重新鲜 > 低频低权重久远。"""
    from devai.memory.meta import MemoryMetaStore

    meta = MemoryMetaStore(tmp_path)
    fresh = {
        "weight": 5, "access_count": 20, "pinned": False,
        "last_accessed_at": "2026-08-09T00:00:00+00:00",
        "created_at": "2026-08-09T00:00:00+00:00",
    }
    stale = {
        "weight": 1, "access_count": 0, "pinned": False,
        "last_accessed_at": "2026-01-01T00:00:00+00:00",
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    s_fresh = meta.compute_importance(fresh)
    s_stale = meta.compute_importance(stale)
    assert s_fresh > s_stale, f"新鲜高频记忆({s_fresh}) 应显著高于久远低频({s_stale})"
    assert s_fresh >= 0.95  # 1.0*0.4 + 1.0*0.35 + ~1.0*0.25
    assert s_stale <= 0.15  # 0.2*0.4 + 0 + 0


# ── P0 重要性驱动的淘汰（替代 FIFO） ─────────────────────────────────────────


def test_enforce_char_limit_evicts_low_score_and_archives(tmp_path):
    """超预算时低重要性先淘汰，且被淘汰条目标注归档到 archive.md。"""
    store, meta = _make_stores(tmp_path, memory_char_limit=60)
    low = "L" * 40
    high = "H" * 10

    store.add("memory", low)
    store.add("memory", high)
    # meta 必须在触发淘汰前就绪（否则新条目还没 ensure，走默认分）
    for c in (low, high):
        meta.ensure("memory", c, source="manual")
    meta.set_weight("memory", low, 1)
    meta.set_weight("memory", high, 5)

    filler = "F" * 30
    store.add("memory", filler)  # 触发淘汰（总量 80 > 60）

    assert low not in store.memory_entries, "低重要性记忆应先被淘汰（非 FIFO）"
    assert high in store.memory_entries, "高权重记忆应保留"
    assert low in store._read_archive(), "被淘汰记忆应归档到 archive.md（二级存储）"
    assert meta.get("memory", low)["archived"] is True


def test_enforce_char_limit_keeps_pinned_last(tmp_path):
    """pinned 记忆最后才被淘汰。"""
    store, meta = _make_stores(tmp_path, memory_char_limit=85)
    pin = "P" * 40
    other = "O" * 40
    store.add("memory", pin)
    store.add("memory", other)
    for c in (pin, other):
        meta.ensure("memory", c, source="manual")
    meta.set_pinned("memory", pin, True)
    meta.set_weight("memory", other, 1)

    store.add("memory", "Z" * 30)  # 触发淘汰（总量 110 > 85）

    assert pin in store.memory_entries, "pinned 记忆不应先被淘汰"
    assert other not in store.memory_entries, "未固定低分记忆应先被淘汰"
    assert other in store._read_archive()


# ── P0 版本化 replace ────────────────────────────────────────────────────────


def test_replace_records_only_latest_without_keep_history(tmp_path):
    """keep_history=False（默认）：只保留最近一次被替换的旧值。"""
    store, meta = _make_stores(tmp_path)
    store.add("memory", "当前地址: 北京")
    meta.ensure("memory", "当前地址: 北京", source="manual")

    store.replace("memory", "当前地址: 北京", "当前地址: 上海")
    store.replace("memory", "当前地址: 上海", "当前地址: 深圳")

    versions = store.get_versions("memory", "当前地址: 深圳")
    assert len(versions) == 1, "默认只留最近一次旧值"
    assert versions[0]["content"] == "当前地址: 上海"
    assert versions[0]["new_content"] == "当前地址: 深圳"


def test_replace_keeps_full_history_with_flag(tmp_path):
    """keep_history=True（如工作经历）：保留完整版本链。"""
    store, meta = _make_stores(tmp_path)
    store.add("memory", "工作经历: A")
    meta.ensure("memory", "工作经历: A", source="manual")
    meta.set_keep_history("memory", "工作经历: A", True)

    store.replace("memory", "工作经历: A", "工作经历: A+B")
    store.replace("memory", "工作经历: A+B", "工作经历: A+B+C")

    versions = store.get_versions("memory", "工作经历: A+B+C")
    assert [v["content"] for v in versions] == ["工作经历: A", "工作经历: A+B"]


def test_replace_rekeys_meta_preserving_weight_and_chain(tmp_path):
    """replace 后 meta 迁移到新内容：权重/固定/chain_id 保留，旧键清理。"""
    store, meta = _make_stores(tmp_path)
    store.add("memory", "偏好")
    meta.ensure("memory", "偏好", source="manual")
    meta.set_weight("memory", "偏好", 5)

    store.replace("memory", "偏好", "偏好 Python")

    new_meta = meta.get("memory", "偏好 Python")
    assert new_meta is not None, "新内容应有迁移后的元数据"
    assert new_meta["weight"] == 5
    assert meta.get("memory", "偏好") is None, "旧键元数据应被迁移清理"
    # 两次 replace 共享同一条 chain_id
    store.replace("memory", "偏好 Python", "偏好 Rust")
    versions = store.get_versions("memory", "偏好 Rust")
    assert [v["content"] for v in versions] == ["偏好 Python"], "chain_id 未中断"


# ── P0 低重要性压缩到 archive ────────────────────────────────────────────────


def test_archive_low_importance(tmp_path):
    """评分 < 阈值 且 超龄 → 降级 archive（不丢），pinned/新鲜记忆保留。"""
    store, meta = _make_stores(tmp_path)
    store.add("memory", "旧的低价值记忆")
    store.add("memory", "新鲜记忆")
    for c in ("旧的低价值记忆", "新鲜记忆"):
        meta.ensure("memory", c, source="manual")
    meta.set_weight("memory", "旧的低价值记忆", 1)
    _age_meta(tmp_path / "meta.json", "旧的低价值记忆", "2026-01-01T00:00:00+00:00")

    store, meta = _make_stores(tmp_path)  # 重新加载

    moved = store.archive_low_importance(min_score=0.5, min_age_days=30)
    assert any("旧的低价值记忆" in m for m in moved)
    assert "旧的低价值记忆" not in store.memory_entries
    assert "新鲜记忆" in store.memory_entries, "新鲜记忆不应被压缩"
    assert "旧的低价值记忆" in store._read_archive()
    # 归档后仍可召回
    results = store.search("低价值")
    assert any("旧的低价值记忆" in r["content"] for r in results)


# ── P1 冷记忆可召回 ──────────────────────────────────────────────────────────


def test_search_covers_active_and_archive(tmp_path):
    """MemoryStore.search 覆盖活跃 + 归档条目。"""
    store, meta = _make_stores(tmp_path)
    store.add("memory", "活跃记忆 XYZ")
    store.add("user", "用户偏好 ABC")
    meta.ensure("memory", "活跃记忆 XYZ", source="manual")
    meta.ensure("user", "用户偏好 ABC", source="manual")
    store.archive_exact("memory", "活跃记忆 XYZ")  # 归档后从活跃移除

    results = store.search("XYZ")
    assert any(r["content"] == "活跃记忆 XYZ" and r["target"] == "archive" for r in results)

    results = store.search("ABC")
    assert any(r["content"] == "用户偏好 ABC" and r["target"] == "user" for r in results)


def test_search_empty_query_returns_nothing(tmp_path):
    store, _ = _make_stores(tmp_path)
    store.add("memory", "内容")
    assert store.search("") == []
    assert store.search("  ") == []


# ── P1 整理四字段 ────────────────────────────────────────────────────────────


def test_parse_consolidation_four_fields():
    """_parse_consolidation 解析四字段（新事实/冲突/聚类摘要/泛化）。"""
    from devai.memory.maintenance import _parse_consolidation

    raw = (
        '```json\n{"new_facts": ["事实1"], "conflicts": [], '
        '"summaries": [{"summary": "摘要", "merged": ["原文1", "原文2"]}], '
        '"generalizations": ["规律1"]}\n```'
    )
    out = _parse_consolidation(raw)
    assert out["new_facts"] == ["事实1"]
    assert out["summaries"][0]["merged"] == ["原文1", "原文2"]
    assert out["generalizations"] == ["规律1"]


def test_parse_consolidation_fallback_empty():
    from devai.memory.maintenance import _parse_consolidation

    out = _parse_consolidation("")
    assert out == {"new_facts": [], "conflicts": [], "summaries": [], "generalizations": []}


def test_consolidate_processes_summaries_and_generalizations(tmp_path, monkeypatch):
    """consolidate_tenant：写摘要+泛化，归档被合并原文，触发低分压缩。"""
    import devai.memory.maintenance as maint
    from devai.memory.meta import MemoryMetaStore
    from devai.memory.store import MemoryStore

    meta = MemoryMetaStore(tmp_path)
    store = MemoryStore(tmp_path, meta_store=meta)
    store.load_from_disk()
    store.add("memory", "原文1")
    store.add("memory", "原文2")
    meta.ensure("memory", "原文1", source="manual")
    meta.ensure("memory", "原文2", source="manual")
    store.save_to_disk()

    monkeypatch.setattr(
        maint, "_get_tenant_memory",
        lambda tid: (store, meta, [{"role": "user", "content": "今天问了三次天气"}]),
    )
    monkeypatch.setattr(
        maint, "_call_llm",
        lambda prompt: json.dumps({
            "new_facts": ["新事实"],
            "conflicts": [],
            "summaries": [{"summary": "用户经常询问天气，特别关心降雨", "merged": ["原文1", "原文2"]}],
            "generalizations": ["用户偏好性价比高的产品"],
        }, ensure_ascii=False),
    )

    r = maint.consolidate_tenant("t1")
    assert r["new_facts_added"] == 3  # 新事实 + 聚类摘要 + 泛化
    assert "用户经常询问天气，特别关心降雨" in store.memory_entries
    assert "用户偏好性价比高的产品" in store.memory_entries
    assert "原文1" not in store.memory_entries, "被合并原文应归档"
    assert "原文1" in store._read_archive()
    assert "archived" in r
