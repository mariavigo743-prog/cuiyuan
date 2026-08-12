"""熔断器测试 — 状态机 + 四类调用点接入。

验证：
- CircuitBreaker 状态机：CLOSED→OPEN→HALF_OPEN→CLOSED/重开
- HALF_OPEN 并发单探测（第二个快速失败）
- 环境变量覆盖阈值/冷却
- 接入点：LLM acompletion 熔断后快速失败（不真调）、web_search 链熔断、
  MCP 返回值形状判定、视觉熔断→None、状态栏熔断行
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.agent.circuit_breaker import (  # noqa: E402
    CircuitBreaker,
    CircuitOpenError,
    all_breakers_status,
    get_breaker,
)

# 接入点函数内是 `from devai.agent.circuit_breaker import get_breaker`（函数级 import，
# 每次执行读 circuit_breaker 模块属性），所以 monkeypatch 必须打在这个模块上。
CB_MOD = "devai.agent.circuit_breaker"


@pytest.fixture(autouse=True)
def _reset_global_breakers():
    """每个测试后清空全局熔断器，避免状态泄漏污染后续测试。"""
    yield
    import devai.agent.circuit_breaker as cb
    cb._breakers.clear()


# ── 状态机 ─────────────────────────────────────────────────────────────────────


def test_breaker_stays_closed_on_success():
    br = CircuitBreaker("test", failure_threshold=3, cooldown_seconds=30)
    for _ in range(10):
        br.before_call()
        br.record_success()
    assert br.state == "closed"
    assert br.status()["failures"] == 0


def test_breaker_opens_after_threshold():
    br = CircuitBreaker("test", failure_threshold=3, cooldown_seconds=30)
    br.record_failure()
    assert br.state == "closed"
    br.record_failure()
    assert br.state == "closed"
    br.record_failure()
    assert br.state == "open"


def test_breaker_open_rejects_before_cooldown():
    br = CircuitBreaker("test", failure_threshold=1, cooldown_seconds=30)
    br.record_failure()
    assert br.state == "open"
    with pytest.raises(CircuitOpenError):
        br.before_call()


def test_breaker_half_open_recovers_on_success():
    br = CircuitBreaker("test", failure_threshold=1, cooldown_seconds=0.1)
    br.record_failure()
    assert br.state == "open"
    time.sleep(0.15)
    br.before_call()  # 不抛
    assert br.state == "half_open"
    br.record_success()
    assert br.state == "closed"


def test_breaker_half_open_failure_reopens():
    br = CircuitBreaker("test", failure_threshold=2, cooldown_seconds=0.1)
    br.record_failure()
    br.record_failure()
    assert br.state == "open"
    time.sleep(0.15)
    br.before_call()
    assert br.state == "half_open"
    br.record_failure()
    assert br.state == "open"
    with pytest.raises(CircuitOpenError):
        br.before_call()


def test_breaker_half_open_single_trial():
    """半开只放行一个探测，其余快速失败（防雪崩）。"""
    br = CircuitBreaker("test", failure_threshold=1, cooldown_seconds=0.1)
    br.record_failure()
    time.sleep(0.15)
    br.before_call()  # 第一个探测放行
    assert br.state == "half_open"
    with pytest.raises(CircuitOpenError):  # 第二个探测被拒
        br.before_call()
    br.record_success()  # 探测成功


def test_breaker_env_overrides(monkeypatch):
    monkeypatch.setenv("DEVAI_CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("DEVAI_CIRCUIT_COOLDOWN_SECONDS", "5")
    br = get_breaker("env-test")
    assert br.failure_threshold == 2
    assert br.cooldown_seconds == 5


def test_get_breaker_isolated_buckets():
    llm = get_breaker("llm-iso-a")
    mcp = get_breaker("mcp-iso-a")
    llm.record_failure()
    llm.record_failure()
    llm.record_failure()
    assert llm.state == "open"
    assert mcp.state == "closed"
    st = all_breakers_status()
    assert st["llm-iso-a"]["state"] == "open"
    assert st["mcp-iso-a"]["state"] == "closed"


# ── LLM 主链路接入 ────────────────────────────────────────────────────────────


def _chunk(content=None, finish=False):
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
    c.usage = None
    c._hidden_params = {}
    return c


def test_stream_chat_breaker_fast_fail(monkeypatch, tmp_path):
    """LLM 熔断打开后 stream_chat 快速失败（不真调 acompletion）。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.api.pool import AgentPool

    # 先打开全局 llm 熔断
    llm_breaker = get_breaker("llm")
    llm_breaker.record_failure()
    llm_breaker.record_failure()
    llm_breaker.record_failure()
    assert llm_breaker.state == "open"

    calls = {"n": 0}

    async def fake_acompletion(**kwargs):
        calls["n"] += 1
        async def gen():
            yield _chunk(content="不该到这里")
            yield _chunk(finish=True)
        return gen()

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    pool = AgentPool()
    try:
        async def _collect():
            async for item in pool.stream_chat("t-br", "你好", conversation_id="br-c"):
                if isinstance(item, dict) and item.get("type") == "text":
                    return item["content"]
            return ""
        text = asyncio.run(_collect())
    finally:
        pool.shutdown()

    assert "熔断" in text
    assert calls["n"] == 0  # 未真调 acompletion


def test_stream_chat_breaker_records_failure_on_error(monkeypatch, tmp_path):
    """LLM 调用抛异常 → 熔断记录失败。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.api.pool import AgentPool

    # 用独立 bucket 隔离，monkeypatch 打到 circuit_breaker 模块
    monkeypatch.setattr(CB_MOD + ".get_breaker", lambda b: get_breaker("llm-test-solo"))
    breaker = get_breaker("llm-test-solo")

    async def failing_acompletion(**kwargs):
        async def gen():
            raise RuntimeError("connection refused")
            yield  # pragma: no cover
        return gen()

    monkeypatch.setattr("litellm.acompletion", failing_acompletion)

    pool = AgentPool()
    try:
        async def _collect():
            async for _ in pool.stream_chat("t-br2", "你好", conversation_id="br-c2"):
                pass
        with pytest.raises(RuntimeError):
            asyncio.run(_collect())
    finally:
        pool.shutdown()

    assert breaker.state == "closed"  # 1 次失败未达阈值 3
    assert breaker.status()["failures"] == 1


# ── web_search 链接入 ─────────────────────────────────────────────────────────


def test_web_search_breaker_fast_fail(monkeypatch):
    """搜索熔断打开后快速返回错误串。"""
    from devai.api import search as search_mod

    breaker = get_breaker("search-iso")
    monkeypatch.setattr(CB_MOD + ".get_breaker", lambda b: breaker)
    breaker.record_failure()
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == "open"

    result = asyncio.run(search_mod._tool_web_search("测试"))
    assert "熔断" in result


def test_web_search_breaker_records_on_all_fail(monkeypatch):
    """回退链全失败 → 熔断记录失败。"""
    from devai.api import search as search_mod

    breaker = get_breaker("search-iso2")
    monkeypatch.setattr(CB_MOD + ".get_breaker", lambda b: breaker)

    async def _fail(*a, **k):
        raise RuntimeError("down")

    async def _none(*a, **k):
        return None

    monkeypatch.setattr(search_mod, "_search_bocha", _none)
    monkeypatch.setattr(search_mod, "_search_serpapi", _none)
    monkeypatch.setattr(search_mod, "_search_bing", _fail)
    monkeypatch.setattr(search_mod, "_search_duckduckgo", _fail)

    result = asyncio.run(search_mod._tool_web_search("测试"))
    assert "搜索服务暂时无法连接" in result
    assert breaker.status()["failures"] == 1


# ── MCP 接入 ──────────────────────────────────────────────────────────────────


def test_mcp_is_failure_marker():
    from devai.tools.mcp_manager import _is_mcp_failure
    assert _is_mcp_failure("Error calling MCP tool filesystem.read: boom") is True
    assert _is_mcp_failure('{"isError": true, "content": []}') is True
    assert _is_mcp_failure("ok result") is False
    assert _is_mcp_failure("") is True


def test_mcp_breaker_records_on_failure(monkeypatch):
    """MCP 返回失败形状 → 熔断失败计数；正常返回 → 成功。"""
    from devai.tools import mcp_manager as mcp_mod

    breaker = get_breaker("mcp-iso")
    monkeypatch.setattr(CB_MOD + ".get_breaker", lambda b: breaker)

    class FakeFailClient:
        async def call_tool(self, *a, **k):
            return "Error calling MCP tool: boom"

    class FakeOkClient:
        async def call_tool(self, *a, **k):
            return "file content"

    async def _noop_connect():
        return None

    monkeypatch.setattr(mcp_mod, "get_mcp_client", lambda: FakeFailClient())
    monkeypatch.setattr(mcp_mod, "ensure_connected", _noop_connect)

    result = asyncio.run(mcp_mod.call_mcp_tool("filesystem.read", {}))
    assert "Error calling" in result
    assert breaker.status()["failures"] == 1

    monkeypatch.setattr(mcp_mod, "get_mcp_client", lambda: FakeOkClient())
    asyncio.run(mcp_mod.call_mcp_tool("filesystem.read", {}))
    assert breaker.status()["failures"] == 0
    assert breaker.state == "closed"


def test_mcp_breaker_fast_fail(monkeypatch):
    """MCP 熔断打开后快速返回错误，不调客户端。"""
    from devai.tools import mcp_manager as mcp_mod

    breaker = get_breaker("mcp-iso2")
    monkeypatch.setattr(CB_MOD + ".get_breaker", lambda b: breaker)
    calls = {"n": 0}

    class FakeClient:
        async def call_tool(self, *a, **k):
            calls["n"] += 1
            return "ok"

    async def _noop_connect():
        return None

    monkeypatch.setattr(mcp_mod, "get_mcp_client", lambda: FakeClient())
    monkeypatch.setattr(mcp_mod, "ensure_connected", _noop_connect)

    for _ in range(3):
        breaker.record_failure()
    assert breaker.state == "open"

    result = asyncio.run(mcp_mod.call_mcp_tool("x.y", {}))
    assert "熔断" in result
    assert calls["n"] == 0


# ── 视觉接入 ──────────────────────────────────────────────────────────────────


def test_vision_breaker_returns_none_when_open(monkeypatch, tmp_path):
    """视觉熔断打开 → describe_image 返回 None（优雅降级）。"""
    import devai.tools.vision as vision_mod

    breaker = get_breaker("vision-iso")
    monkeypatch.setattr(CB_MOD + ".get_breaker", lambda b: breaker)
    monkeypatch.setenv("DEVAI_VISION_MODEL", "glm-4v-flash")
    monkeypatch.setenv("DEVAI_VISION_API_KEY", "key")

    for _ in range(3):
        breaker.record_failure()
    assert breaker.state == "open"

    img = tmp_path / "x.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    assert vision_mod.describe_image(img) is None


def test_vision_breaker_records_on_failure(monkeypatch, tmp_path):
    """视觉调用抛异常 → 熔断失败计数。"""
    import devai.tools.vision as vision_mod

    breaker = get_breaker("vision-iso2")
    monkeypatch.setattr(CB_MOD + ".get_breaker", lambda b: breaker)
    monkeypatch.setenv("DEVAI_VISION_MODEL", "glm-4v-flash")
    monkeypatch.setenv("DEVAI_VISION_API_KEY", "key")

    def fake_completion(**kwargs):
        raise ConnectionError("refused")

    monkeypatch.setattr("litellm.completion", fake_completion)

    img = tmp_path / "x.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    assert vision_mod.describe_image(img) is None
    assert breaker.status()["failures"] == 1


# ── 状态栏熔断行 ──────────────────────────────────────────────────────────────


def test_status_bar_shows_breaker_line_when_open():
    from devai.agent.status_bar import StatusBar

    breaker = get_breaker("sb-open")
    breaker.record_failure()
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == "open"
    block = StatusBar().build("sb-c")
    assert "熔断器:" in block
    assert "sb-open=open" in block
    breaker.record_success()
    block2 = StatusBar().build("sb-c2")
    assert "熔断器:" not in block2
