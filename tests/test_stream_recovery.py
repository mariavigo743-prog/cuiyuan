"""流式恢复测试（P0① 输出触顶接续 + P0② 静默卡死 watchdog + P1③ 指纹 + P1④ 压缩熔断）。

覆盖：
- stream_recovery：is_truncated / build_continuation_messages / watchdog 超时抛错
- _tool_fingerprint：同参同指纹、异参异指纹
- compressor：LLM 摘要连续失败熔断 → 降级规则回退
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.agent.stream_recovery import (  # noqa: E402
    StreamIdleTimeoutError,
    build_continuation_messages,
    is_truncated,
    iter_chunks_with_timeout,
)


# ── P0① 输出触顶接续 helper ─────────────────────────────────────────


def test_is_truncated():
    assert is_truncated("length") is True
    assert is_truncated("stop") is False
    assert is_truncated(None) is False
    assert is_truncated("tool_calls") is False


def test_build_continuation_messages():
    msgs = [{"role": "user", "content": "hi"}]
    cont = build_continuation_messages(msgs, "部分文本")
    assert len(cont) == 3
    assert cont[1]["role"] == "assistant"
    assert cont[1]["content"] == "部分文本"
    assert cont[2]["role"] == "user"
    assert "无缝继续" in cont[2]["content"]


def test_build_continuation_empty_text_omits_assistant():
    msgs = [{"role": "user", "content": "hi"}]
    cont = build_continuation_messages(msgs, "   ")
    assert len(cont) == 2  # 无 assistant 行（空文本）
    assert cont[1]["role"] == "user"


# ── P0② 静默卡死 watchdog ──────────────────────────────────────────


def test_iter_chunks_with_timeout_normal():
    async def _gen():
        yield "a"
        yield "b"

    got = []
    async def _run():
        async for c in iter_chunks_with_timeout(_gen(), timeout=5):
            got.append(c)
    asyncio.run(_run())
    assert got == ["a", "b"]


def test_iter_chunks_with_timeout_idle_raises():
    async def _gen():
        yield "a"
        await asyncio.sleep(10)  # 超过 timeout 无新 chunk

    async def _run():
        with pytest.raises(StreamIdleTimeoutError):
            async for _ in iter_chunks_with_timeout(_gen(), timeout=1):
                pass
    asyncio.run(_run())


def test_stream_idle_timeout_env(monkeypatch):
    from devai.agent.stream_recovery import stream_idle_timeout
    assert stream_idle_timeout() == 180  # 默认
    monkeypatch.setenv("DEVAI_STREAM_IDLE_TIMEOUT", "30")
    assert stream_idle_timeout() == 30
    monkeypatch.setenv("DEVAI_STREAM_IDLE_TIMEOUT", "abc")
    assert stream_idle_timeout() == 180  # 非法回退


# ── P1③ 工具指纹 ────────────────────────────────────────────────────


def test_tool_fingerprint_same_and_diff():
    from devai.api.execution import _tool_fingerprint

    fp1 = _tool_fingerprint("bash", {"command": "ls -la"})
    fp2 = _tool_fingerprint("bash", {"command": "ls -la"})
    fp3 = _tool_fingerprint("bash", {"command": "ls -l"})
    fp4 = _tool_fingerprint("read_file", {"path": "/x"})
    assert fp1 == fp2  # 同工具同参 → 同指纹
    assert fp1 != fp3  # 参数变 → 指纹变
    assert fp1 != fp4  # 工具变 → 指纹变


def test_tool_fingerprint_args_order_independent():
    from devai.api.execution import _tool_fingerprint

    a = _tool_fingerprint("x", {"b": 1, "a": 2})
    b = _tool_fingerprint("x", {"a": 2, "b": 1})
    assert a == b  # 按键排序 → 顺序无关


# ── P1④ 压缩熔断 ────────────────────────────────────────────────────


def test_compressor_summary_failure_throttle():
    from devai.agent.compressor import ContextCompressor, _SUMMARY_FAILURE_LIMIT

    comp = ContextCompressor(protect_first_n=3, protect_last_n=6)
    calls = []

    async def _fake_llm(middle, *, previous_summary=None, query=None):
        calls.append(1)
        return ""  # 每次都失败

    comp._llm_summarize = _fake_llm
    msgs = [{"role": "user", "content": f"m{i}"} for i in range(25)]

    for _ in range(_SUMMARY_FAILURE_LIMIT + 2):
        asyncio.run(comp.compress(msgs))

    # 前 LIMIT 次尝试调 LLM；达阈值后不再尝试（调用次数 == LIMIT）
    assert len(calls) == _SUMMARY_FAILURE_LIMIT
    assert comp._consecutive_summary_failures >= _SUMMARY_FAILURE_LIMIT
    # 降级后规则回退仍产出（压缩仍可用）
    assert comp.compression_count >= _SUMMARY_FAILURE_LIMIT


def test_stream_chat_repeat_tool_loop_hard_terminates(monkeypatch, tmp_path):
    """P1③ 端到端：stream_chat 里同一工具同一参数连续调用达硬阈值 → 强制终止。"""
    import json as _json
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.api.pool import AgentPool

    # 每轮都返回相同 clock 工具调用（同一参数）→ 无进展循环
    def _repeat_tc_chunk():
        class _D:
            def __init__(self):
                self.content = None
                self.tool_calls = [
                    type("T", (), {
                        "index": 0, "id": "c1",
                        "function": type("F", (), {
                            "name": "clock", "arguments": _json.dumps({}),
                        })(),
                    })(),
                ]
        class _C:
            def __init__(self):
                self.delta = _D()
                self.finish_reason = None
        class _Chunk:
            choices = [_C()]
        return _Chunk()

    async def repeat_acompletion(**kwargs):
        async def gen():
            yield _repeat_tc_chunk()
        return gen()

    monkeypatch.setattr("litellm.acompletion", repeat_acompletion)

    pool = AgentPool()
    try:
        events = []
        async def _collect():
            async for item in pool.stream_chat("t-rpt", "现在几点了", conversation_id="rpt-c"):
                events.append(item)
        asyncio.run(_collect())
        # 硬阈值 5：第 5 次相同调用 → error 事件 + return
        err_events = [e for e in events if e.get("type") == "error"]
        assert err_events, "应有 error 事件"
        assert "终止" in err_events[0].get("message", "")
        # 未达最大工具轮次（30）就提前终止
        assert len(events) < 30
    finally:
        pool.shutdown()


def test_stream_chat_same_tool_high_frequency_terminates(monkeypatch, tmp_path):
    """P1③ 同工具高频（参数不同但无进展）也应触发硬终止。

    用 clock 工具（并行安全、非慢执行）替代 bash，参数变化但同工具连续
    5 次 → 同工具高频信号触发 error。避免真执行 bash 拖慢测试。
    """
    import json as _json
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.api.pool import AgentPool

    def _tc_chunk(arg):
        class _D:
            def __init__(self):
                self.content = None
                self.tool_calls = [
                    type("T", (), {
                        "index": 0, "id": "c1",
                        "function": type("F", (), {
                            "name": "clock",
                            "arguments": _json.dumps({"format": arg}),
                        })(),
                    })(),
                ]
        class _C:
            def __init__(self):
                self.delta = _D()
                self.finish_reason = None
        class _Chunk:
            choices = [_C()]
        return _Chunk()

    # 每轮同一工具 clock，但 format 参数变化 → 指纹不同，但同工具高频信号应触发
    seq = [{"format": "a"}, {"format": "b"}, {"format": "c"},
           {"format": "d"}, {"format": "e"}]

    async def varying_acompletion(**kwargs):
        idx = varying_acompletion.call
        varying_acompletion.call += 1
        async def gen():
            yield _tc_chunk(seq[idx % len(seq)]["format"])
        return gen()
    varying_acompletion.call = 0

    monkeypatch.setattr("litellm.acompletion", varying_acompletion)
    pool = AgentPool()
    try:
        events = []
        async def _collect():
            async for item in pool.stream_chat("t-hf", "查时间", conversation_id="hf-c"):
                events.append(item.get("type"))
        asyncio.run(_collect())
        assert "error" in events, "同工具高频循环应触发 error 事件"
    finally:
        pool.shutdown()


def test_compressor_success_resets_failure_count():
    from devai.agent.compressor import ContextCompressor

    comp = ContextCompressor(protect_first_n=3, protect_last_n=6)
    comp._consecutive_summary_failures = 2

    async def _fake_ok(middle, *, previous_summary=None, query=None):
        return "摘要成功"

    comp._llm_summarize = _fake_ok
    msgs = [{"role": "user", "content": f"m{i}"} for i in range(25)]
    asyncio.run(comp.compress(msgs))
    assert comp._consecutive_summary_failures == 0  # 成功清零
    assert comp._previous_summary == "摘要成功"


def test_model_context_window_resolution():
    """上下文窗口按模型名动态解析。

    DeepSeek 2026-07 停用 deepseek-chat/reasoner 别名（现为 v4-flash 1M），
    因此旧别名也按 1M 兜底。
    """
    from devai.api.pool import _model_context_window

    assert _model_context_window("deepseek-v4-flash") == 1048576
    assert _model_context_window("deepseek-v4-pro") == 1048576
    assert _model_context_window("deepseek-v4") == 1048576
    # 旧别名（已停用，按 v4-flash 语义 1M）
    assert _model_context_window("deepseek-chat") == 1048576
    assert _model_context_window("deepseek-reasoner") == 1048576
    # V3.x 128K
    assert _model_context_window("deepseek-v3.2") == 131072
    # 长 key 优先：deepseek-v3.2 命中 128K 而非 deepseek 兜底
    assert _model_context_window("deepseek-v3.2-turbo") == 131072
    # 其他模型
    assert _model_context_window("gpt-4o") == 128000
    # 未知/空回退 env 默认 1M
    assert _model_context_window("foo") == 1048576
    assert _model_context_window("") == 1048576
