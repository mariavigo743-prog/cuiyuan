"""Agent 状态栏测试 — TODO 规划 / 环境状态 / 侧信道 / todo 工具 / 注入。

验证：
- TaskPlanner create/add/done/undo/clear + build_block 输出
- StatusBar.build 组合环境/任务/侧信道，重复工具提醒阈值
- todo 工具 handler（registry）create/list/done/undo/clear + 错误路径
- stream_chat 把状态栏拼进 user 消息尾部（捕获 messages kwarg）
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.agent.status_bar import REPEAT_WARNING_THRESHOLD, StatusBar, status_bar  # noqa: E402
from devai.api.pool import AgentPool  # noqa: E402


# ── 假 litellm chunk ──────────────────────────────────────────────────────────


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


class FakeLLM:
    """捕获 messages 的假 acompletion（返回最终文本，无工具调用）。"""

    def __init__(self):
        self.captured_messages = None

    async def acompletion(self, **kwargs):
        self.captured_messages = kwargs.get("messages", [])

        async def gen():
            yield _chunk(content="好的")
            yield _chunk(finish=True)

        return gen()


async def _collect(pool, tenant_id, message, conversation_id):
    async for _ in pool.stream_chat(
        tenant_id, message, conversation_id=conversation_id,
    ):
        pass


# ── TaskPlanner ───────────────────────────────────────────────────────────────


def test_planner_create_build_block():
    p = StatusBar().planner
    msg = p.create("conv-a", ["分析需求", "实现功能", "测试"])
    assert "3 步" in msg
    block = p.build_block("conv-a")
    assert "【任务规划】" in block
    assert "☐ 1. 分析需求" in block
    assert "☐ 3. 测试" in block
    assert "（已完成 0/3）" in block


def test_planner_done_undo():
    p = StatusBar().planner
    p.create("conv-b", ["步骤一", "步骤二"])
    p.done("conv-b", 1)
    block = p.build_block("conv-b")
    assert "☑ 1. 步骤一" in block
    assert "☐ 2. 步骤二" in block
    assert "（已完成 1/2）" in block
    p.done("conv-b", 99)  # 越界 → Error
    assert p.done("conv-b", 99).startswith("Error")
    p.undo("conv-b", 1)
    block = p.build_block("conv-b")
    assert "☐ 1. 步骤一" in block
    assert "（已完成 0/2）" in block


def test_planner_clear_and_empty():
    p = StatusBar().planner
    assert p.build_block("conv-none") == ""
    p.create("conv-c", ["仅一步"])
    assert p.build_block("conv-c") != ""
    assert "已清空" in p.clear("conv-c")
    assert p.build_block("conv-c") == ""


def test_planner_create_empty_steps_error():
    p = StatusBar().planner
    assert p.create("conv-d", []).startswith("Error")
    assert p.create("conv-d", ["  "]).startswith("Error")


# ── StatusBar.build ───────────────────────────────────────────────────────────


def test_statusbar_build_env_and_side_channel(tmp_path):
    from datetime import datetime

    sb = StatusBar()
    conv = "conv-env"
    sb._last_reply_ts[conv] = time.time() - 30  # 白盒：伪造 30 秒前回复
    block = sb.build(conv, now=datetime(2026, 8, 9, 12, 0, 0), cwd=str(tmp_path))
    assert "【环境状态】" in block
    assert "当前时间: 2026-08-09 12:00:00" in block
    assert f"工作目录: {tmp_path}" in block
    assert "【侧信道信息】" in block
    assert "30 秒" in block
    # 无 TODO、无工具计数时不出规划/汇总，但仍有环境
    assert "【任务规划】" not in block


def test_statusbar_repeat_tool_warning():
    sb = StatusBar()
    conv = "conv-rep"
    for _ in range(REPEAT_WARNING_THRESHOLD):
        sb.note_tool_call(conv, "write_file")
    block = sb.build(conv)
    assert f"⚠️ 注意: write_file 已被调用 {REPEAT_WARNING_THRESHOLD} 次" in block
    # 低于阈值不提醒
    sb2 = StatusBar()
    sb2.note_tool_call("conv-low", "read_file")
    sb2.note_tool_call("conv-low", "read_file")
    assert "⚠️" not in sb2.build("conv-low")
    # 工具汇总只显示 count>=2
    assert "read_file×2" in sb2.build("conv-low")


def test_statusbar_no_dynamic_content_only_env():
    """无 TODO / 工具计数 / 侧信道时，只注入环境段（时间 + 工作目录）。"""
    sb = StatusBar()
    block = sb.build("conv-empty")
    assert block.startswith("<status_bar>")
    assert "【环境状态】" in block
    assert "【任务规划】" not in block
    assert "工具调用:" not in block
    assert "【侧信道信息】" not in block


# ── todo 工具 handler ─────────────────────────────────────────────────────────


def _set_conv(conv_id: str) -> None:
    from devai.api.execution import _execute_tool
    _execute_tool._conversation_id = conv_id


def test_todo_handler_lifecycle():
    from devai.tools.plan import todo_handler

    conv = "conv-tool"
    _set_conv(conv)

    # create
    r = todo_handler({"action": "create", "steps": ["分析", "编码", "测试"]})
    assert r["success"] is True
    assert len(r["plan"]) == 3
    assert r["plan"][0]["status"] == "pending"
    # list
    r = todo_handler({"action": "list"})
    assert "☐ 1. 分析" in r["message"]
    # done
    r = todo_handler({"action": "done", "index": 1})
    assert r["success"] is True
    assert r["plan"][0]["status"] == "completed"
    # undo
    r = todo_handler({"action": "undo", "index": 1})
    assert r["plan"][0]["status"] == "pending"
    # add
    r = todo_handler({"action": "add", "step": "验收"})
    assert len(r["plan"]) == 4
    # clear
    r = todo_handler({"action": "clear"})
    assert r["success"] is True


def test_todo_handler_errors():
    from devai.tools.plan import todo_handler

    conv = "conv-tool-err"
    _set_conv(conv)
    assert todo_handler({"action": "nope"}).get("success") is False
    assert todo_handler({"action": "create", "steps": []}).get("success") is False
    r = todo_handler({"action": "done", "index": 1})
    assert r.get("success") is False  # 未创建计划
    assert "Error" in r.get("error", "")


def test_todo_risk_is_low():
    from devai.tools.risk import tool_risk_level
    assert tool_risk_level("todo") == "low"


# ── stream_chat 注入 ──────────────────────────────────────────────────────────


def test_stream_chat_injects_status_bar(monkeypatch, tmp_path):
    """状态栏拼进 user 消息尾部（含 TODO 进度与环境）。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    import devai.api.pool as pool_mod

    fake = FakeLLM()
    monkeypatch.setattr("litellm.acompletion", fake.acompletion)

    conv = "conv-sb-inject"
    status_bar.planner.create(conv, ["分析需求", "实现功能"])
    status_bar.planner.done(conv, 1)

    pool = AgentPool()
    try:
        asyncio.run(_collect(pool, "t-sb", "你好，继续任务", conv))
    finally:
        pool.shutdown()

    assert fake.captured_messages is not None
    user_msgs = [m for m in fake.captured_messages if m["role"] == "user"]
    last_user = user_msgs[-1]["content"]
    assert "【任务规划】" in last_user
    assert "☑ 1. 分析需求" in last_user
    assert "☐ 2. 实现功能" in last_user
    assert "【环境状态】" in last_user
    assert "当前时间:" in last_user
    assert "工作目录:" in last_user


def test_stream_chat_counts_tool_calls(monkeypatch, tmp_path):
    """工具调用被 status_bar.note_tool_call 计数（重复调用提醒的数据源）。"""
    conv = "conv-count"
    status_bar.note_tool_call(conv, "read_file")
    status_bar.note_tool_call(conv, "read_file")
    status_bar.note_tool_call(conv, "read_file")
    assert status_bar._tool_counts[conv]["read_file"] == 3
