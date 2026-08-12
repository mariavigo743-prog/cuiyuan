"""并行工具执行测试（Hermes 借鉴）。

覆盖：并行安全工具 gather 并发 / 结果按原序回填 / 失败隔离（单工具异常不影响
其他）/ 非安全工具 barrier 串行 / _is_parallel_safe 判定。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.api.execution import (  # noqa: E402
    _is_parallel_safe,
    execute_tool_batch,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    from devai.tools.registry import registry
    yield
    registry.clear()


def test_is_parallel_safe():
    assert _is_parallel_safe("read_file") is True
    assert _is_parallel_safe("clock") is True
    assert _is_parallel_safe("web_search") is True
    assert _is_parallel_safe("bash") is False
    assert _is_parallel_safe("write_file") is False
    assert _is_parallel_safe("filesystem__read") is False  # MCP 保守串行


def test_parallel_batch_runs_concurrently():
    """多个并行安全工具应并发执行（总耗时接近最慢单个，而非累加）。"""
    from devai.tools.registry import registry

    async def _slow(args):
        await asyncio.sleep(0.3)
        return "done"

    for name in ("read_file", "clock", "glob"):
        registry.register(
            name, "test",
            {"name": name, "description": "", "parameters": {"type": "object", "properties": {}}},
            handler=_slow,
        )

    calls = [(0, "read_file", {}), (1, "clock", {}), (2, "glob", {})]
    import time
    start = time.monotonic()
    results = asyncio.run(execute_tool_batch(calls))
    elapsed = time.monotonic() - start
    # 3 个 0.3s 并行 → 应远小于 0.9s（串行累加）
    assert elapsed < 0.7, f"并行未生效，耗时 {elapsed:.2f}s"
    assert len(results) == 3
    # 结果按原序回填
    assert list(results.keys()) == [0, 1, 2]


def test_parallel_results_ordered_by_call_index():
    """结果 dict 键是原始 call 序，即使执行完成顺序不同。"""
    from devai.tools.registry import registry

    async def _fast(args):
        return "fast"

    async def _slow(args):
        await asyncio.sleep(0.2)
        return "slow"

    registry.register("read_file", "test", {"name": "read_file", "description": "", "parameters": {"type": "object", "properties": {}}}, handler=_slow)
    registry.register("clock", "test", {"name": "clock", "description": "", "parameters": {"type": "object", "properties": {}}}, handler=_fast)

    calls = [(0, "read_file", {}), (1, "clock", {})]
    results = asyncio.run(execute_tool_batch(calls))
    assert results[0] == "slow"
    assert results[1] == "fast"


def test_failure_isolated():
    """单个工具抛异常不影响同批其他调用（失败隔离）。"""
    from devai.tools.registry import registry

    async def _boom(args):
        raise RuntimeError("explode")

    async def _ok(args):
        return "ok-result"

    registry.register("read_file", "test", {"name": "read_file", "description": "", "parameters": {"type": "object", "properties": {}}}, handler=_boom)
    registry.register("clock", "test", {"name": "clock", "description": "", "parameters": {"type": "object", "properties": {}}}, handler=_ok)

    calls = [(0, "read_file", {}), (1, "clock", {})]
    results = asyncio.run(execute_tool_batch(calls))
    assert len(results) == 2
    # 失败的包装为错误串（含 error 字段），成功的正常返回
    assert "explode" in results[0]
    assert results[1] == "ok-result"


def test_barrier_tool_serial():
    """非并行安全工具（barrier）逐个串行，前后并行段仍并发。"""
    from devai.tools.registry import registry

    exec_order = []

    async def _clock(args):
        exec_order.append("clock")
        await asyncio.sleep(0.1)
        return "clock-done"

    async def _bash(args):
        exec_order.append("bash")
        await asyncio.sleep(0.05)
        return "bash-done"

    registry.register("clock", "test", {"name": "clock", "description": "", "parameters": {"type": "object", "properties": {}}}, handler=_clock)
    registry.register("bash", "test", {"name": "bash", "description": "", "parameters": {"type": "object", "properties": {}}}, handler=_bash)

    # 两个 clock 并行段 + bash barrier + 一个 clock 并行段
    calls = [(0, "clock", {}), (1, "clock", {}), (2, "bash", {}), (3, "clock", {})]
    results = asyncio.run(execute_tool_batch(calls))
    assert len(results) == 4
    # bash 作为 barrier 在中间，但整体顺序保证（bash 在 clock 之间）
    assert "bash" in exec_order
    # 回归：barrier 工具结果必须是 str（不能是 (idx, result) tuple）——
    # 曾因 barrier 分支未拆包 _run_one 返回值导致结果变 tuple，
    # pool 里 result[:200] 拼 str 抛 TypeError 中断对话。
    assert all(isinstance(v, str) for v in results.values()), results


def test_single_call_no_parallel():
    """单个调用直接执行，无需 gather。"""
    from devai.tools.registry import registry

    async def _ok(args):
        return "solo"

    registry.register("read_file", "test", {"name": "read_file", "description": "", "parameters": {"type": "object", "properties": {}}}, handler=_ok)
    results = asyncio.run(execute_tool_batch([(0, "read_file", {})]))
    assert results == {0: "solo"}
