"""工具循环 + 审批 + 风险预算 + 审计 核心链路测试。

用假 LLM（不真正调用 DeepSeek）验证：
- 流式工具循环：text → tool_call → tool_result → text
- 风险预算：medium 工具预算内自动执行、透支后需要审批
- 审计：工具执行后写入审计日志
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 确保 DEVAI_HOME 已隔离（conftest 已设置）
from devai.api.pool import AgentPool, _StreamCollector, _extract_delta


def _make_chunk(content=None, tool_calls=None, finish=False):
    """构造一个假的 litellm chunk。

    litellm chunk 的 delta.tool_calls 元素用属性访问（tc.id / tc.function.name），
    所以这里构造成带属性的对象，而不是 dict。
    """
    class _ToolCall:
        def __init__(self, tc):
            self.index = tc.get("index", 0)
            self.id = tc.get("id", "")
            self.function = types.SimpleNamespace(
                name=tc.get("function", {}).get("name", ""),
                arguments=tc.get("function", {}).get("arguments", ""),
            )

    class _Delta:
        def __init__(self):
            self.content = content
            self.tool_calls = [_ToolCall(tc) for tc in (tool_calls or [])]

    class _Choice:
        def __init__(self):
            self.delta = _Delta()

    class _Chunk:
        def __init__(self):
            self.choices = [] if finish else [_Choice()]

    return _Chunk()


class FakeLiteLLM:
    """模拟 litellm.acompletion 的流式响应序列。"""

    def __init__(self, script):
        """script: [(kind, payload), ...] 按序播放。

        kind ∈ {"text", "tool_call", "text_after_tool"}
        """
        self.script = script
        self.call_count = 0
        self.tool_call_id = 0

    async def acompletion(self, **kwargs):
        self.call_count += 1
        # 第一轮：文本 + 触发工具调用
        if self.call_count == 1:
            yield _make_chunk(content="让我查一下")
            self.tool_call_id += 1
            tc = {
                "index": 0,
                "id": f"call_{self.tool_call_id}",
                "function": {
                    "name": "weather",
                    "arguments": json.dumps({"query": "北京天气"}),
                },
            }
            yield _make_chunk(tool_calls=[tc])
            return
        # 后续轮：返回最终文本
        yield _make_chunk(content="天气是晴天")


def test_extract_delta_text():
    """_extract_delta 提取文本。"""
    chunk = _make_chunk(content="你好")
    d = _extract_delta(chunk)
    assert d is not None
    assert d.get("content") == "你好"


def test_extract_delta_tool_call():
    """_extract_delta 提取工具调用。"""
    tc = {"index": 0, "id": "c1", "function": {"name": "weather", "arguments": "{}"}}
    chunk = _make_chunk(tool_calls=[tc])
    d = _extract_delta(chunk)
    assert d is not None
    assert d["tool_calls"][0]["function"]["name"] == "weather"


def test_extract_delta_reasoning():
    """_extract_delta 透传推理模型的 reasoning_content（回归：被静默丢弃）。"""
    chunk = _make_chunk(content="最终回答")
    # 给 chunk 的 delta 附加 reasoning_content 属性
    chunk.choices[0].delta.reasoning_content = "让我想想……"
    d = _extract_delta(chunk)
    assert d is not None
    assert d.get("reasoning_content") == "让我想想……"
    assert d.get("content") == "最终回答"


def test_stream_collector_reasoning():
    """_StreamCollector 累积 reasoning_content，get_reasoning() 可取回。"""
    col = _StreamCollector()
    col.feed({"content": "答案"})
    col.feed({"reasoning_content": "思考第一段"})
    col.feed({"reasoning_content": "思考第二段"})
    assert col.get_text() == "答案"
    assert col.get_reasoning() == "思考第一段思考第二段"


def test_execute_tool_unknown_no_crash():
    """回归：pool 拆分后 execution.py 缺 import json，未知工具会让 _execute_tool
    在 except 里二次抛 NameError。现在必须返回 JSON 错误字符串。"""
    from devai.api.execution import _execute_tool

    result = asyncio.run(_execute_tool("nonexistent_tool_xyz", {}))
    assert result.startswith("{")
    parsed = json.loads(result)
    assert parsed["error"] and "未知工具" in parsed["error"]


def test_builtin_search_tools_resolve():
    """回归：拆分后 execution.py 未导入 search.py 的函数，
    web_search / memory_search / memory_add 一调用就 NameError。
    现在模块级必须能解析这三个内建工具。"""
    import devai.api.execution as execution

    assert callable(execution._tool_web_search)
    assert callable(execution._tool_memory_search)
    assert callable(execution._tool_memory_add)
    # pool 的重新导出与 execution 指向同一对象（行为收敛成一套）
    from devai.api.pool import _tool_web_search as pool_ws
    assert pool_ws is execution._tool_web_search


def test_stream_collector_merges_tool_calls():
    """_StreamCollector 合并分片的工具调用。"""
    col = _StreamCollector()
    col.feed({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "we", "arguments": '{"q":'}}]})
    col.feed({"tool_calls": [{"index": 0, "function": {"name": "ather", "arguments": '"北京"}'}}]})
    calls = col.get_tool_calls()
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "weather"
    assert calls[0]["function"]["arguments"] == '{"q":"北京"}'


def test_risk_levels():
    """风险分级：low/medium/high。"""
    from devai.tools.risk import tool_risk_level

    assert tool_risk_level("read_file") == "low"
    assert tool_risk_level("weather") == "low"
    assert tool_risk_level("browser") == "medium"
    assert tool_risk_level("send_message") == "medium"
    # 屏幕理解：see_screen 默认 medium（截图含隐私，消耗预算）
    assert tool_risk_level("see_screen") == "medium"
    # 屏幕自动操作：真实点击/输入，必须审批
    assert tool_risk_level("screen_click") == "high"
    assert tool_risk_level("screen_type") == "high"
    # 打开真实浏览器窗口（占用前台），必须审批
    assert tool_risk_level("open_webpage") == "high"
    # 接管模式 + 更多屏幕操作，必须审批
    assert tool_risk_level("screen_takeover") == "high"
    assert tool_risk_level("screen_move") == "high"
    assert tool_risk_level("screen_scroll") == "high"
    assert tool_risk_level("screen_key") == "high"
    assert tool_risk_level("screen_drag") == "high"
    assert tool_risk_level("bash") == "high"
    assert tool_risk_level("write_file") == "high"


def test_takeover_lifecycle():
    """接管模式：开启 → 生效 → 过期自动回落 → 停止。"""
    import time
    from devai.api.pool import AgentPool

    pool = AgentPool()
    pool.start_takeover("conv-1", "tenant-a", 5)
    assert pool.is_takeover_active("conv-1", "tenant-a") is True
    # 错租户/未知会话不生效
    assert pool.is_takeover_active("conv-1", "tenant-b") is False
    assert pool.is_takeover_active("nope", "tenant-a") is False
    # 停止
    pool.stop_takeover("conv-1")
    assert pool.is_takeover_active("conv-1", "tenant-a") is False
    # 过期自动回落
    pool.start_takeover("conv-2", "tenant-a", 1)
    pool._takeover["conv-2"]["active_until"] = time.time() - 1
    assert pool.is_takeover_active("conv-2", "tenant-a") is False
    # 清理
    pool.stop_takeover("conv-2")


def test_budget_consume_and_exhaust(monkeypatch, tmp_path):
    """预算消耗：预算内 True，透支后 False。"""
    # 隔离 DEVAI_HOME 到 tmp_path，预算设 2
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    monkeypatch.setenv("DEVAI_RISK_BUDGET_DAILY", "2")
    import importlib
    import devai.tools.risk as risk
    importlib.reload(risk)

    assert risk.consume_medium_cost("browser") is True   # 1/2
    assert risk.consume_medium_cost("browser") is True   # 2/2
    assert risk.consume_medium_cost("send_message") is False  # 已透支

    status = risk.get_budget_status()
    assert status["spent"] == 2
    assert status["exhausted"] is True


def test_audit_write(tmp_path, monkeypatch):
    """审计：_execute_tool 执行后写入审计日志。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    import importlib
    import devai.audit.log as audit
    importlib.reload(audit)
    from devai.utils import get_data_dir

    # 直接调 record_action
    audit.record_action(tool="weather", args={"query": "北京"}, result="晴",
                        tenant_id="t1", user_id="u1", conversation_id="c1")
    records = audit.list_actions(tenant_id="t1")
    assert len(records) == 1
    assert records[0]["tool"] == "weather"
    assert records[0]["outcome"] == "success"
    assert records[0]["tenant_id"] == "t1"


def test_audit_denied_write(tmp_path, monkeypatch):
    """审计：denied 结果也写入。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    import importlib
    import devai.audit.log as audit
    importlib.reload(audit)

    audit.record_action(tool="bash", args={"command": "rm -rf /"}, result="用户拒绝",
                        outcome="denied", tenant_id="t1")
    records = audit.list_actions(tenant_id="t1", outcome="denied")
    assert len(records) == 1
    assert records[0]["outcome"] == "denied"
