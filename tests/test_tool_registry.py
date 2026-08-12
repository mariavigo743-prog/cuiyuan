"""check_fn 工具门控测试（A3 — Hermes 借鉴）。

覆盖：get_definitions 按 check_fn 过滤 / check_fn 异常视为不可用 /
_build_tool_definitions 排除门控工具 / _execute_tool 运行时拦截 /
MCP 工具按已连接 server 过滤。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.tools.registry import check_fn_available, registry  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_registry():
    """每个测试后清理 registry，防污染其他测试。"""
    yield
    registry.clear()


def _register(name: str, toolset: str, check_fn=None) -> None:
    registry.register(
        name, toolset,
        {
            "name": name,
            "description": f"test {name}",
            "parameters": {"type": "object", "properties": {}},
        },
        handler=lambda args: "ok",
        check_fn=check_fn,
    )


def test_check_fn_none_always_available():
    """check_fn 为 None → 恒可用。"""
    _register("plain", "test")
    entry = registry.get("plain")
    assert check_fn_available(entry) is True


def test_check_fn_false_excluded():
    """check_fn 返回 False → get_definitions 排除。"""
    _register("gated_off", "test", check_fn=lambda: False)
    _register("always_on", "test", check_fn=lambda: True)
    names = {d["name"] for d in registry.get_definitions()}
    assert "always_on" in names
    assert "gated_off" not in names


def test_check_fn_raising_excluded():
    """check_fn 抛异常 → 视为不可用（fail-safe）。"""
    def _boom():
        raise RuntimeError("probe failed")

    _register("gated_boom", "test", check_fn=_boom)
    names = {d["name"] for d in registry.get_definitions()}
    assert "gated_boom" not in names


def test_get_definitions_toolset_filter_preserved():
    """get_definitions 的 toolset 过滤仍生效（与 check_fn 叠加）。"""
    _register("in_a", "a", check_fn=lambda: True)
    _register("in_b", "b", check_fn=lambda: False)
    names = {d["name"] for d in registry.get_definitions(enabled_toolsets=["a", "b"])}
    assert "in_a" in names
    assert "in_b" not in names


def test_build_tool_definitions_excludes_gated():
    """_build_tool_definitions 走 get_definitions → 门控工具不进 TOOLS。"""
    from devai.api import execution

    _register("gated_in_build", "test", check_fn=lambda: False)
    _register("open_in_build", "test", check_fn=lambda: True)
    defs = execution._build_tool_definitions()
    names = {d.get("function", {}).get("name") for d in defs}
    assert "open_in_build" in names
    assert "gated_in_build" not in names


def test_execute_tool_runtime_gate():
    """_execute_tool 运行时也拦 check_fn 不可用的工具（fail-closed）。"""
    from devai.api import execution

    called = []

    def _handler(args):
        called.append(args)
        return "ok"

    registry.register(
        "gated_runtime", "test",
        {"name": "gated_runtime", "description": "", "parameters": {"type": "object", "properties": {}}},
        handler=_handler,
        check_fn=lambda: False,
    )

    import asyncio

    result = asyncio.run(execution._execute_tool("gated_runtime", {}))
    parsed = json.loads(result)
    assert "error" in parsed
    assert called == []  # handler 未被调用


def test_mcp_full_name_conversion():
    """server__tool → server.tool 还原。"""
    from devai.api.execution import _mcp_full_name

    assert _mcp_full_name({"function": {"name": "filesystem__read_file"}}) == "filesystem.read_file"
    assert _mcp_full_name({"function": {"name": "plain"}}) == "plain"


def test_refresh_tools_with_mcp_filters_disconnected():
    """refresh_tools_with_mcp 只合并 active map 里的 server 工具。"""
    from devai.api import execution
    import devai.tools.mcp_manager as mm

    mcp_defs = [
        {"type": "function", "function": {"name": "filesystem__read_file", "description": "", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "memory__search", "description": "", "parameters": {"type": "object"}}},
    ]

    async def _fake_get_defs():
        return mcp_defs

    def _fake_active_map():  # get_active_tool_map 是同步函数
        return {"filesystem.read_file": ("filesystem", mcp_defs[0]["function"])}

    import asyncio
    import builtins

    # monkeypatch get_mcp_tool_definitions / get_active_tool_map
    mm.get_mcp_tool_definitions = _fake_get_defs
    mm.get_active_tool_map = _fake_active_map

    execution.TOOLS.clear()  # 清空避免既有工具干扰断言
    asyncio.run(execution.refresh_tools_with_mcp())
    names = {d.get("function", {}).get("name") for d in execution.TOOLS}
    assert "filesystem__read_file" in names
    assert "memory__search" not in names  # 未连接 server 的工具被过滤
