"""KV 前缀缓存适配测试 — usage 提取 + 系统提示词缓存 + token 落库。

验证：
- _extract_usage 从流式 chunk 提取 DeepSeek 缓存命中/未命中 token
- stream_chat 跨轮累积 usage 并调用 _record_usage 落库
- 系统提示词按 (tenant, mode) 缓存，记忆变更后自动失效
- APISessionStore.update_tokens 透传 cache_read/cache_write 到 SQLite
"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.api.execution import _extract_usage  # noqa: E402
from devai.api.pool import AgentPool  # noqa: E402


# ── 假 chunk 工厂 ──────────────────────────────────────────────────────────────


def _chunk(content=None, usage=None, finish=False):
    """构造假 litellm chunk（支持 usage 属性）。

    真实 OpenAI 兼容流式末块：choices 为空 + usage 携带缓存统计。
    """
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
    return c


def _usage_obj(prompt=0, completion=0, hit=None, miss=None, details_cached=None):
    """litellm Usage 对象形态。

    - hit/miss 提供 → DeepSeek 原生字段
    - details_cached 提供 → OpenAI 风格 prompt_tokens_details.cached_tokens
    """
    attrs = {"prompt_tokens": prompt, "completion_tokens": completion}
    if hit is not None:
        attrs["prompt_cache_hit_tokens"] = hit
    if miss is not None:
        attrs["prompt_cache_miss_tokens"] = miss
    u = types.SimpleNamespace(**attrs)
    u.prompt_tokens_details = types.SimpleNamespace(
        cached_tokens=details_cached if details_cached is not None else hit,
    )
    return u


# ── _extract_usage 单元测试 ─────────────────────────────────────────────────────


def test_extract_usage_object_deepseek_fields():
    """对象形态 + DeepSeek 原生 hit/miss 字段。"""
    usage = _usage_obj(prompt=100, completion=20, hit=60, miss=40)
    chunk = _chunk(finish=True, usage=usage)
    u = _extract_usage(chunk)
    assert u == {
        "input_tokens": 100, "output_tokens": 20,
        "cache_read_tokens": 60, "cache_write_tokens": 40,
    }


def test_extract_usage_dict_form():
    """dict 形态（原生 OpenAI 响应）。"""
    chunk = _chunk(finish=True, usage={
        "prompt_tokens": 100, "completion_tokens": 20,
        "prompt_cache_hit_tokens": 60, "prompt_cache_miss_tokens": 40,
    })
    u = _extract_usage(chunk)
    assert u["cache_read_tokens"] == 60
    assert u["cache_write_tokens"] == 40


def test_extract_usage_openai_cached_tokens():
    """OpenAI 风格：仅 prompt_tokens_details.cached_tokens，miss 自动推算。"""
    usage = _usage_obj(prompt=100, completion=5, details_cached=60)
    chunk = _chunk(finish=True, usage=usage)
    u = _extract_usage(chunk)
    assert u["cache_read_tokens"] == 60
    assert u["cache_write_tokens"] == 40  # 100 - 60 推算
    assert u["cache_read_tokens"] + u["cache_write_tokens"] == u["input_tokens"]


def test_extract_usage_no_cache_fields():
    """无任何缓存字段 → read=0，write=全部输入（推算）。"""
    usage = _usage_obj(prompt=100, completion=5)
    chunk = _chunk(finish=True, usage=usage)
    u = _extract_usage(chunk)
    assert u["cache_read_tokens"] == 0
    assert u["cache_write_tokens"] == 100


def test_extract_usage_none():
    """非末块（无 usage）→ None。"""
    assert _extract_usage(_chunk(content="你好")) is None
    assert _extract_usage(_chunk(finish=True, usage=None)) is None


def test_extract_usage_prefers_hidden_raw_usage():
    """litellm 补丁存的 devai_raw_usage 优先（含 DeepSeek 缓存字段）。

    回归：litellm 流式路径会丢 prompt_cache_hit_tokens，补丁把原始 usage
    存到 _hidden_params["devai_raw_usage"]；即使 chunk.usage 被剥离，
    也必须从 hidden 里读到缓存命中。"""
    chunk = _chunk(finish=True, usage={
        # litellm 剥离后的 usage：只有基础字段
        "prompt_tokens": 139, "completion_tokens": 30,
    })
    # 补丁存下的原始 DeepSeek usage（含缓存字段）
    chunk._hidden_params = {"devai_raw_usage": {
        "prompt_tokens": 139, "completion_tokens": 30, "total_tokens": 169,
        "prompt_tokens_details": {"cached_tokens": 128},
        "prompt_cache_hit_tokens": 128, "prompt_cache_miss_tokens": 11,
    }}
    u = _extract_usage(chunk)
    assert u["input_tokens"] == 139
    assert u["cache_read_tokens"] == 128
    assert u["cache_write_tokens"] == 11
    assert u["cache_read_tokens"] + u["cache_write_tokens"] == u["input_tokens"]


# ── stream_chat 落库 ────────────────────────────────────────────────────────────


class FakeLiteLLM:
    """模拟 litellm.acompletion：文本 + 末块 usage（缓存命中统计）。"""

    def __init__(self):
        self.calls = 0

    async def acompletion(self, **kwargs):
        self.calls += 1
        # pool 代码是 `response = await acompletion(...)` 再 `async for chunk in response`，
        # 所以 acompletion 必须是协程，其返回值是 async generator。
        async def gen():
            yield _chunk(content="你好")
            yield _chunk(finish=True, usage={
                "prompt_tokens": 100, "completion_tokens": 20,
                "prompt_cache_hit_tokens": 60, "prompt_cache_miss_tokens": 40,
            })
        return gen()


async def _collect_stream(pool, tenant_id, message, conversation_id):
    """跑完 stream_chat 全部事件。"""
    async for _ in pool.stream_chat(
        tenant_id, message, conversation_id=conversation_id,
    ):
        pass


def test_stream_chat_records_cache_usage(monkeypatch):
    """stream_chat 从流式响应提取 usage → _record_usage 拿到缓存统计。"""
    import devai.api.pool as pool_mod

    recorded = {}

    def fake_record(conv_id, usage):
        recorded["conv_id"] = conv_id
        recorded["usage"] = dict(usage)

    monkeypatch.setattr(pool_mod, "_record_usage", fake_record)
    fake = FakeLiteLLM()
    monkeypatch.setattr("litellm.acompletion", fake.acompletion)

    pool = AgentPool()
    try:
        asyncio.run(_collect_stream(pool, "t-usage", "你好", "conv-usage"))
    finally:
        pool.shutdown()

    assert recorded.get("conv_id") == "conv-usage"
    assert recorded["usage"]["input_tokens"] == 100
    assert recorded["usage"]["output_tokens"] == 20
    assert recorded["usage"]["cache_read_tokens"] == 60
    assert recorded["usage"]["cache_write_tokens"] == 40


# ── 系统提示词缓存 ──────────────────────────────────────────────────────────────


def test_sysprompt_cache_reuses_within_key(monkeypatch, tmp_path):
    """同一 (tenant, mode) 缓存命中，builder 只执行一次。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    pool = AgentPool()
    try:
        calls = []
        cache = pool._sysprompt_cache("t-sys", "standard")
        cache.get_or_build(lambda: calls.append(1) or "SP")
        cache.get_or_build(lambda: calls.append(1) or "SP")
        assert len(calls) == 1  # 第二次命中缓存
    finally:
        pool.shutdown()


def test_sysprompt_cache_tenant_isolated(monkeypatch, tmp_path):
    """不同租户不同键，互不串缓存。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    pool = AgentPool()
    try:
        pool._sysprompt_cache("t-a", "standard").get_or_build(lambda: "A")
        pool._sysprompt_cache("t-b", "standard").get_or_build(lambda: "B")
        assert pool._sysprompt_caches[("t-a", "standard")].get_or_build(lambda: "A") == "A"
        assert pool._sysprompt_caches[("t-b", "standard")].get_or_build(lambda: "B") == "B"
    finally:
        pool.shutdown()


def test_sysprompt_cache_invalidated_on_memory_change(monkeypatch, tmp_path):
    """记忆变更（经 MemoryStore 回调）→ 该租户系统提示词缓存失效。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    pool = AgentPool()
    try:
        cache = pool._sysprompt_cache("t-inv", "standard")
        cache.get_or_build(lambda: "SP")
        assert ("t-inv", "standard") in pool._sysprompt_caches

        # 通过 pool 创建记忆存储（挂变更回调），写入 → 自动失效
        mem = pool._get_memory_store("t-inv")
        assert ("t-inv", "standard") in pool._sysprompt_caches
        mem.add("memory", "新记忆条目")
        assert ("t-inv", "standard") not in pool._sysprompt_caches
    finally:
        pool.shutdown()


# ── update_tokens 缓存列透传 ────────────────────────────────────────────────────


def test_update_tokens_cache_passthrough(tmp_path):
    """APISessionStore.update_tokens 把 cache_read/cache_write 写入 SQLite。"""
    from devai.api.store import APISessionStore

    store = APISessionStore(data_dir=tmp_path / "data")
    try:
        conv_id = store.create_conversation(
            tenant_id="t-tok", user_id="u1", title="t", model="deepseek-chat",
        )
        store.update_tokens(
            conv_id,
            input_tokens=100, output_tokens=20,
            cache_read_tokens=60, cache_write_tokens=40,
        )
        stats = store.get_tenant_stats("t-tok")
        assert stats["total_input_tokens"] == 100
        assert stats["total_output_tokens"] == 20
        assert stats["total_cache_read_tokens"] == 60
        assert stats["total_cache_write_tokens"] == 40
    finally:
        store.close_all()
