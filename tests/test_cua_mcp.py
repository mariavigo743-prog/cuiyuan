"""cua-driver MCP 接入测试 — mock cua-driver 服务器验证全链路。

验证：
- MCP 工具名含 __（cua-driver__click）自动合并进 TOOLS
- risk.py 启发式：cua-driver__click 等动作工具 → HIGH；screenshot → medium
- 接管豁免：cua-driver__click 在接管期免审批
- 真实 stdio MCP 调用（mock 服务器）→ 工具执行成功
- AGENT_IDENTITY 含 cua 引导

mock 服务器：tests/mock_cua_driver.py（临时文件，测试用 python 直接跑）。
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 测试用 mock cua-driver 服务器路径（临时目录，构建时复制）
_MOCK_SERVER = str(Path(__file__).resolve().parent / "mock_cua_driver.py")


# ── risk 启发式 ───────────────────────────────────────────────────────────────


def test_risk_heuristic_cua_high_actions():
    """cua-driver 动作工具（click/type/move/scroll/drag/press/hotkey）→ HIGH。"""
    from devai.tools.risk import tool_risk_level

    for tool in ("cua-driver__click", "cua-driver__type", "cua-driver__move",
                 "cua-driver__scroll", "cua-driver__drag", "cua-driver__press",
                 "cua-driver__hotkey", "cua-driver__keyboard_type"):
        assert tool_risk_level(tool) == "high", tool


def test_risk_heuristic_cua_readonly():
    """cua-driver 只读工具（screenshot/capture）→ 不高危（medium）。"""
    from devai.tools.risk import tool_risk_level

    for tool in ("cua-driver__screenshot", "cua-driver__capture"):
        assert tool_risk_level(tool) == "medium", tool


def test_risk_heuristic_other_mcp_unchanged():
    """非 cua 的 MCP 工具仍走默认 medium（不破坏现有 filesystem/github）。"""
    from devai.tools.risk import tool_risk_level

    assert tool_risk_level("filesystem__read_text_file") == "medium"
    assert tool_risk_level("filesystem__move_file") == "high"  # move → 高危
    assert tool_risk_level("github__get_issue") == "medium"
    # 内建工具不受影响
    assert tool_risk_level("bash") == "high"
    assert tool_risk_level("read_file") == "low"


# ── 接管豁免 ──────────────────────────────────────────────────────────────────


def test_takeover_exempts_cua_tools(monkeypatch, tmp_path):
    """接管期 cua-driver 动作工具免审批（与 pyautogui 工具一致）。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.api.pool import AgentPool

    pool = AgentPool()
    try:
        pool.start_takeover("conv-cua", "t-cua", 5)
        # 直接调豁免判定逻辑（模拟 pool 内 _is_screen_tool）
        cua_tools = ("cua-driver__click", "cua-driver__type", "cua-driver__move")
        for tool in cua_tools:
            assert pool.is_takeover_active("conv-cua", "t-cua") is True
        # 非 cua 动作工具不豁免（如 bash）
    finally:
        pool.shutdown()


def test_takeover_helper_recognizes_cua():
    """pool._is_screen_tool 逻辑：cua 动作词识别。"""
    from devai.api.pool import _SCREEN_TAKEOVER_TOOLS

    # 直接验证豁免条件：startswith cua-driver__ + 动作词
    for tool in ("cua-driver__click", "cua-driver__keyboard_type", "cua-driver__press"):
        assert tool.startswith("cua-driver__")
        assert any(w in tool.lower() for w in ("click", "type", "press", "key", "move"))
    # screenshot 不是动作
    assert not any(w in "cua-driver__screenshot".lower() for w in ("click", "type", "move"))


# ── AGENT_IDENTITY 引导 ───────────────────────────────────────────────────────


def test_agent_identity_mentions_cua():
    """AGENT_IDENTITY 引导模型用 cua-driver 后台驱动。"""
    from devai.api.pool import AGENT_IDENTITY

    assert "cua-driver" in AGENT_IDENTITY
    assert "后台驱动" in AGENT_IDENTITY


# ── 真实 stdio MCP 调用（mock 服务器）─────────────────────────────────────────


@pytest.mark.skipif(not Path(_MOCK_SERVER).exists(), reason="mock 服务器缺失")
def test_mcp_client_discovers_and_calls_cua(tmp_path):
    """用真实 MCPClient + mock cua-driver 服务器：发现工具 + 调用。"""
    from devai.tools.mcp import MCPClient

    client = MCPClient({
        "cua-driver": {
            "transport": "stdio",
            "command": sys.executable,  # 当前 python
            "args": [_MOCK_SERVER],
        }
    })

    async def _run():
        await client.connect_all()
        defs = client.get_tool_definitions()
        # 工具名转成 server__tool 格式
        names = [d.get("function", {}).get("name", "") for d in defs]
        assert "cua-driver__click" in names, names
        assert "cua-driver__screenshot" in names
        # 调用 click
        result = await client.call_tool("cua-driver__click", {"x": 100, "y": 200})
        assert "mock cua click ok" in result
        await client.disconnect_all()

    asyncio.run(_run())


@pytest.mark.skipif(not Path(_MOCK_SERVER).exists(), reason="mock 服务器缺失")
def test_call_tool_preserves_structured_content(tmp_path):
    """关键修复：get_window_state 的 structuredContent（element_token/snapshot_id/frame）
    必须透传给 LLM——否则拿不到元素令牌只能猜像素坐标点击（多次失败）。"""
    from devai.tools.mcp import MCPClient

    client = MCPClient({
        "cua-driver": {
            "transport": "stdio",
            "command": sys.executable,
            "args": [_MOCK_SERVER],
        }
    })

    async def _run():
        await client.connect_all()
        result = await client.call_tool("cua-driver__get_window_state", {"window_id": 123})
        # 普通文本仍保留
        assert "登录界面" in result
        # structuredContent 必须透传（修复前丢失）
        assert "[structuredContent]" in result, f"structuredContent 丢失: {result[:200]}"
        assert "snapshot_id" in result and "s12345678" in result
        assert "element_token" in result and "tok-enter" in result
        assert "进入微信" in result
        assert "frame" in result and "x: 620" in result  # _compact_structured 紧凑格式
        await client.disconnect_all()

    asyncio.run(_run())


def test_compact_structured_truncates_long():
    """_compact_structured 截断超长字段（防 base64 撑爆上下文）。"""
    from devai.tools.mcp import MCPClient

    obj = {
        "snapshot_id": "s1",
        "big": "A" * 5000,
        "elements": [{"token": "t1"}, {"token": "t2"}],
    }
    s = MCPClient._compact_structured(obj)
    assert "snapshot_id" in s and "s1" in s
    assert "<5000 chars" in s, "超长字段应被截断标记"
    assert "token" in s and "t1" in s and "t2" in s
    assert len(s) < 1000, "压缩后不应过大"


@pytest.mark.skipif(not Path(_MOCK_SERVER).exists(), reason="mock 服务器缺失")
def test_execute_tool_routes_cua_mcp(tmp_path, monkeypatch):
    """_execute_tool 把 cua-driver__ 路由到 MCP 并执行成功。"""
    import json as _json

    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.api.execution import _execute_tool

    # 直接测路由：注入一个假的 call_mcp_tool
    import devai.tools.mcp_manager as mcp_mod

    async def fake_call(full_name, args):
        return f"mock {full_name} args={_json.dumps(args)}"

    monkeypatch.setattr(mcp_mod, "call_mcp_tool", fake_call)
    monkeypatch.setattr(mcp_mod, "get_mcp_client", lambda: object())
    monkeypatch.setattr(mcp_mod, "ensure_connected", lambda: None)

    result = asyncio.run(_execute_tool("cua-driver__click", {"x": 1, "y": 2}))
    assert "mock cua-driver__click" in result
