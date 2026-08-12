"""上下文进度条用真实 usage 累计的测试。

覆盖（mock litellm.acompletion，不打网络）：
- 首轮进度条用 tiktoken 估算兜底
- 第二轮起进度条用上一轮真实 input_tokens（LLM 返回），与估算解耦
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import pytest

_TMP_HOME = tempfile.mkdtemp(prefix="devai-ctx-real-test-")
os.environ["DEVAI_HOME"] = _TMP_HOME
os.environ.setdefault("DEVAI_RAG_ENABLED", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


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


def _usage_chunk(input_tokens, output_tokens, cached=0, write=0):
    """带真实 usage 的 chunk（模拟 DeepSeek 流式末块）。"""
    return _chunk(finish=True, usage={
        "prompt_tokens": input_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "prompt_tokens_details": {"cached_tokens": cached},
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": write,
    })


def _collect_context_and_usage(pool, msg, conv):
    """收集一轮 stream_chat 的 context_usage + usage 事件。

    返回 (ctx_used, ctx_max, real_in, real_out)。
    ctx_used 取最后一次 context_usage（工具循环可能多次；最后一条是处理完的占用）。
    real_in 取最后一次 usage 的累计 input。
    """
    ctx_used = ctx_max = None
    real_in = real_out = None
    async def _run():
        nonlocal ctx_used, ctx_max, real_in, real_out
        async for item in pool.stream_chat("t", msg, conversation_id=conv):
            if isinstance(item, dict):
                if item.get("type") == "context_usage":
                    ctx_used = item["used"]
                    ctx_max = item["max"]
                elif item.get("type") == "usage":
                    real_in = item.get("input_tokens")
                    real_out = item.get("output_tokens")
    asyncio.run(_run())
    return ctx_used, ctx_max, real_in, real_out


def test_progress_uses_real_usage_from_second_round(monkeypatch, tmp_path):
    """第二轮进度条用上一轮真实 input（而非 tiktoken 估算）。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.api.pool import AgentPool

    calls = {"n": 0}
    REAL_INPUTS = [1000, 2000]  # 每轮 acompletion 返回的真实 input

    async def fake_acompletion(**kwargs):
        idx = calls["n"]
        calls["n"] += 1
        real_in = REAL_INPUTS[idx] if idx < len(REAL_INPUTS) else 3000

        async def gen():
            yield _chunk(content="你好" if idx == 0 else "继续")
            yield _usage_chunk(real_in, 50)
            yield _chunk(finish=True)

        return gen()

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    pool = AgentPool()
    try:
        conv = "ctx-progress-test"
        # 第 1 轮：进度条首轮无真实值 → 用估算兜底（应远小于真实 input）
        c1, m1, r1_in, r1_out = _collect_context_and_usage(pool, "你好", conv)
        assert r1_in == 1000, f"R1 真实 input 应为 1000, got {r1_in}"
        # 首轮 ctx 是估算兜底：可能 < 真实 input（估算低估）或接近，但必须 >0 且 <max
        assert c1 and c1 > 0 and m1 and c1 < m1
        # 记录首轮估算，验证第二轮变成真实值
        first_estimate = c1

        # 第 2 轮：进度条应用上一轮真实 input（1000），而非估算
        c2, m2, r2_in, r2_out = _collect_context_and_usage(pool, "继续", conv)
        assert r2_in == 2000, f"R2 真实 input 应为 2000, got {r2_in}"
        # 关键断言：R2 进度条 = R1 真实 input = 1000（对齐真实计费，而非估算 first_estimate）
        assert c2 == 1000, f"R2 进度条应为上一轮真实 input 1000, got {c2} (估算为 {first_estimate})"
    finally:
        pool.shutdown()


def test_progress_first_round_falls_back_to_estimate(monkeypatch, tmp_path):
    """首轮无真实 usage 时进度条用 tiktoken 估算兜底（不崩）。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.api.pool import AgentPool

    calls = {"n": 0}

    async def fake_acompletion(**kwargs):
        calls["n"] += 1

        async def gen():
            yield _chunk(content="ok")
            yield _usage_chunk(500, 20)
            yield _chunk(finish=True)

        return gen()

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    pool = AgentPool()
    try:
        c1, m1, r1_in, _ = _collect_context_and_usage(pool, "测试", "fallback-conv")
        assert r1_in == 500
        assert c1 and c1 > 0, "首轮进度条应有估算值"
        assert m1 and c1 < m1, "进度条不应超窗口"
    finally:
        pool.shutdown()


def test_progress_cross_message_uses_real(monkeypatch, tmp_path):
    """两条消息：第二条进度条用第一条的真实 input（跨消息保留）。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.api.pool import AgentPool

    calls = {"n": 0}
    REAL_INPUTS = {1: 900, 2: 1100}  # 两次 acompletion 各自真实 input

    async def fake_acompletion(**kwargs):
        calls["n"] += 1
        real_in = REAL_INPUTS.get(calls["n"], 1200)

        async def gen():
            yield _chunk(content="x")
            yield _usage_chunk(real_in, 20)
            yield _chunk(finish=True)

        return gen()

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    pool = AgentPool()
    try:
        conv = "cross-msg-conv"
        # 消息1：进度条首轮估算兜底，真实 input=900
        c1, _, r1_in, _ = _collect_context_and_usage(pool, "第一条", conv)
        assert r1_in == 900
        assert c1 and c1 > 0  # 首轮估算
        # 消息2：进度条 = 上一条真实 input 900（跨消息保留）
        c2, _, r2_in, _ = _collect_context_and_usage(pool, "第二条", conv)
        assert r2_in == 1100
        assert c2 == 900, f"第二条进度条应=第一条真实 input 900, got {c2}"
    finally:
        pool.shutdown()
