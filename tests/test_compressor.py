"""上下文压缩增强测试（A1+A2 — Hermes 借鉴）。

覆盖：Phase-1 无 LLM 剪枝 / 迭代再压缩 / role 交替保护 / 孤儿工具对清理 /
压缩保留 head/tail 边界。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.agent.compressor import (  # noqa: E402
    ContextCompressor,
    SUMMARY_PREFIX,
)


def _c(**kw) -> ContextCompressor:
    return ContextCompressor(**kw)


def _msg(role: str, content: str, **extra) -> dict:
    m = {"role": role, "content": content}
    m.update(extra)
    return m


def _tool_msg(content: str, tool_call_id: str = "call_1") -> dict:
    return {"role": "tool", "content": content, "tool_call_id": tool_call_id}


# ── Phase-1 无 LLM 剪枝 ─────────────────────────────────────────────


def test_prune_long_tool_results():
    comp = _c(prune_min_chars=100)
    msgs = [
        _msg("assistant", "using tool", tool_calls=[{"id": "c1", "function": {"name": "bash", "arguments": "{}"}}]),
        _tool_msg("[09:00:00][工具调用 #1: bash] " + "x" * 500),
        _tool_msg("[09:00:01][工具调用 #2: bash] short"),
    ]
    pruned = comp._prune_tool_results(msgs)
    assert "x" * 500 not in pruned[1]["content"]
    assert comp.PRUNED_TOOL_PLACEHOLDER in pruned[1]["content"]
    # 短结果不动
    assert pruned[2]["content"] == msgs[2]["content"]
    # 非 tool 消息不动
    assert pruned[0] is msgs[0] or pruned[0] == msgs[0]


def test_prune_keeps_prefix():
    comp = _c(prune_min_chars=50)
    content = "[09:00:00][工具调用 #3: read_file] " + "y" * 300
    pruned = comp._prune_tool_results([_tool_msg(content)])
    # 前缀（时间戳 + 工具名）保留，供模型知道调了什么
    assert "[工具调用 #3: read_file]" in pruned[0]["content"]


# ── compress() 边界与计数 ───────────────────────────────────────────


def test_compress_preserves_head_tail_and_counts():
    comp = _c(protect_first_n=3, protect_last_n=6, prune_min_chars=999999)

    async def _fake_llm(*args, **kwargs):
        return ""  # 强制规则回退

    comp._llm_summarize = _fake_llm
    msgs = [_msg("user", f"msg {i}") for i in range(30)]
    result = asyncio.run(comp.compress(msgs))
    assert len(result) == 3 + 1 + 6
    assert result[0]["content"] == "msg 0"
    assert result[-1]["content"] == "msg 29"
    assert result[3]["metadata"].get("compaction") is True
    assert comp.compression_count == 1


def test_compress_too_few_noop():
    comp = _c(protect_first_n=3, protect_last_n=6)
    msgs = [_msg("user", f"m{i}") for i in range(5)]
    assert asyncio.run(comp.compress(msgs)) == msgs


# ── 迭代再压缩 ──────────────────────────────────────────────────────


def test_query_forwarded_to_summary_prompt():
    """上下文感知：query 传入摘要 LLM（书 2.7 上下文感知压缩）。"""
    comp = _c()
    comp._previous_summary = None
    captured = {}

    async def _fake_llm(middle, *, previous_summary=None, query=None):
        captured["query"] = query
        return "摘要"

    comp._llm_summarize = _fake_llm
    msgs = [_msg("user", f"m{i}") for i in range(25)]
    asyncio.run(comp.compress(msgs, query="修复登录 bug"))
    assert captured.get("query") == "修复登录 bug", captured


def test_query_in_summary_prompt_text():
    """query 出现在 _build_summary_prompt 里（引导摘要针对性）。"""
    comp = _c()
    prompt = comp._build_summary_prompt(
        [{"role": "user", "content": "你好"}], query="我的手机13812345678",
    )
    assert "当前用户查询/任务意图" in prompt
    assert "13812345678" in prompt  # prompt 是 LLM 输入，非存储，不需脱敏


def test_iterative_summary_forwarded_and_updated():
    comp = _c()
    comp._previous_summary = "之前摘要"
    captured = {}

    async def _fake_llm(middle, *, previous_summary=None, query=None):
        captured["previous_summary"] = previous_summary
        return "新摘要内容"

    comp._llm_summarize = _fake_llm
    msgs = [_msg("user", f"m{i}") for i in range(25)]
    asyncio.run(comp.compress(msgs))
    assert captured["previous_summary"] == "之前摘要"
    assert comp._previous_summary == "新摘要内容"


def test_iterative_rule_fallback_keeps_previous():
    """规则回退不更新 _previous_summary（避免污染迭代锚点）。"""
    comp = _c()
    comp._previous_summary = "保持不动"

    async def _fake_llm(middle, *, previous_summary=None, query=None):
        return ""

    comp._llm_summarize = _fake_llm
    msgs = [_msg("user", f"m{i}") for i in range(25)]
    asyncio.run(comp.compress(msgs))
    assert comp._previous_summary == "保持不动"


# ── role 交替保护 ───────────────────────────────────────────────────


def test_role_flip_when_head_user():
    comp = _c()
    head = [_msg("system", "sys"), _msg("user", "u1")]
    summary = {"role": "user", "content": f"{SUMMARY_PREFIX}sum", "metadata": {"compaction": True}}
    tail = [_msg("user", "u2")]  # tail 首 user → 翻转成 assistant 不撞
    _, s, _ = comp._fix_role_alternation(head, summary, tail)
    assert s["role"] == "assistant"  # head 末 user → summary 翻转
    assert s["metadata"]["compaction"] is True


def test_role_merge_when_flip_collides_with_tail():
    """head 末 user → summary 翻转 assistant → 又撞 tail 首 assistant → 合并 drop tail[0]。"""
    comp = _c()
    head = [_msg("user", "u1")]
    summary = {"role": "user", "content": f"{SUMMARY_PREFIX}sum", "metadata": {"compaction": True}}
    tail = [_msg("assistant", "tail_a1"), _msg("user", "u2")]
    _, s, new_tail = comp._fix_role_alternation(head, summary, tail)
    assert len(new_tail) == 1  # tail[0] 被吸收
    assert "tail_a1" in s["content"]  # 内容并入摘要


# ── 孤儿工具对清理 ──────────────────────────────────────────────────


def test_cleanup_orphaned_tool_result_dropped():
    comp = _c()
    msgs = [
        _msg("user", "u"),
        _tool_msg("孤儿结果", tool_call_id="call_ghost"),  # 前面无 assistant tool_calls
        _msg("assistant", "done"),
    ]
    cleaned = comp._cleanup_orphaned_pairs(msgs)
    assert all(m["role"] != "tool" for m in cleaned)


def test_cleanup_strips_unanswered_tool_calls():
    comp = _c()
    msgs = [
        _msg("assistant", "我要调工具", tool_calls=[{"id": "call_x", "function": {"name": "bash", "arguments": "{}"}}]),
        _msg("user", "结果呢"),  # 无对应 tool 结果
    ]
    cleaned = comp._cleanup_orphaned_pairs(msgs)
    assert cleaned[0]["tool_calls"] == []


def test_cleanup_keeps_matched_pairs():
    comp = _c()
    msgs = [
        _msg("assistant", "调", tool_calls=[{"id": "call_y", "function": {"name": "bash", "arguments": "{}"}}]),
        _tool_msg("结果", tool_call_id="call_y"),
    ]
    cleaned = comp._cleanup_orphaned_pairs(msgs)
    assert len(cleaned) == 2
    assert cleaned[1]["role"] == "tool"
