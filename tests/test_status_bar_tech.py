"""Agent 状态栏五种技术增强测试 — 详细错误 / TODO升级 / 系统状态 / 工具前缀 / cd跟踪 / mtime。

验证：
- build_detailed_error：错误类型 + 参数 JSON + 栈 ≤3 帧 + 针对性建议
- TaskPlanner：rewrite/status 动作、in_progress ⏳、cancelled 折叠
- StatusBar：tool_count getter、set_cwd 后 build 用会话 cwd、OS/Shell/Python 行
- 工具消息前缀：时间戳 + [工具调用 #N: name]
- read_file mtime 头
- bash cd 跟踪更新状态栏 cwd
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.agent.error_advice import build_detailed_error  # noqa: E402
from devai.agent.status_bar import StatusBar  # noqa: E402


# ── ④ 详细错误信息 ────────────────────────────────────────────────────────────


def test_build_detailed_error_file_not_found():
    exc = FileNotFoundError("[Errno 2] No such file or directory: 'nope.txt'")
    info = build_detailed_error(exc, tool="read_file", args={"path": "nope.txt"})
    assert info["error_type"] == "FileNotFoundError"
    assert "nope.txt" in info["error"]
    assert info["tool"] == "read_file"
    assert info["args"] == {"path": "nope.txt"}
    assert "绝对路径" in info["suggestion"]
    assert "FileNotFoundError" in info["stack"]  # 栈含异常类型


def test_build_detailed_error_network():
    from httpx import ConnectError
    info = build_detailed_error(ConnectError("connect failed"), tool="web_search")
    assert info["error_type"] == "ConnectError"
    assert "网络" in info["suggestion"] or "连接" in info["suggestion"]


def test_build_detailed_error_stack_limited():
    try:
        raise ValueError("boom")
    except ValueError as exc:
        info = build_detailed_error(exc, tool="x")
    assert info["error_type"] == "ValueError"
    # 栈 ≤ max_stack_frames + 1 帧（含帧行数远小于 20 行）
    assert len(info["stack"].splitlines()) <= 10


def test_build_detailed_error_generic():
    exc = RuntimeError("some unknown")
    info = build_detailed_error(exc, tool="bash", args={"command": "ls"})
    assert info["error_type"] == "RuntimeError"
    assert info["args"]["command"] == "ls"
    assert info["suggestion"]


def test_execute_tool_exception_returns_detailed_error(tmp_path, monkeypatch):
    """_execute_tool 遇到抛异常的 handler → 返回 build_detailed_error 详细错误。

    接线验证：read_file 的 FileNotFoundError 被 handler 内部捕获返回字符串，
    不触发详细错误；这里注册一个真抛异常的 handler 走 _execute_tool 的 except。
    """
    import json as _json

    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.tools.registry import registry

    def _boom(args):
        raise FileNotFoundError("[Errno 2] No such file: 'boom.txt'")

    registry.register(
        "test_boom_tool", "test", {"name": "test_boom_tool", "parameters": {"type": "object"}},
        _boom,
    )
    from devai.api.execution import _execute_tool

    result = asyncio.run(_execute_tool("test_boom_tool", {"path": "boom.txt"}))
    parsed = _json.loads(result)
    assert parsed["error_type"] == "FileNotFoundError"
    assert parsed["tool"] == "test_boom_tool"
    assert parsed["args"] == {"path": "boom.txt"}
    assert "绝对路径" in parsed["suggestion"]


# ── ③ TODO 升级 ───────────────────────────────────────────────────────────────


def test_planner_rewrite_keeps_ids():
    p = StatusBar().planner
    p.create("rewrite-c", ["A", "B"])
    p.rewrite("rewrite-c", [
        {"text": "A", "status": "completed"},
        {"text": "C"},
        {"text": "B", "status": "cancelled"},
    ])
    steps = p.list_steps("rewrite-c")
    assert len(steps) == 3
    assert steps[0]["status"] == "completed"
    assert steps[2]["status"] == "cancelled"
    # A 的 id 保留
    assert steps[0]["id"] == "t1"


def test_planner_set_status_in_progress():
    p = StatusBar().planner
    p.create("status-c", ["分析", "编码"])
    p.set_status("status-c", 1, "in_progress")
    steps = p.list_steps("status-c")
    assert steps[0]["status"] == "in_progress"
    block = p.build_block("status-c")
    assert "⏳ 1. 分析" in block
    # 非法状态
    assert p.set_status("status-c", 1, "bogus").startswith("Error")


def test_planner_cancelled_folded_in_build():
    p = StatusBar().planner
    p.create("cancel-c", ["A", "B", "C"])
    p.set_status("cancel-c", 2, "cancelled")
    block = p.build_block("cancel-c")
    assert "✕" not in block.split("\n\n")[0] or "B" not in block  # cancelled 步不显示
    assert "已取消 1" in block  # 折叠统计
    assert "☐ 1. A" in block
    assert "☐ 3. C" in block


# ── ⑤ 系统状态感知 ────────────────────────────────────────────────────────────


def test_statusbar_build_includes_sys_info():
    sb = StatusBar()
    block = sb.build("sys-c")
    assert "操作系统:" in block
    assert "Shell:" in block
    assert "Python:" in block


def test_statusbar_set_cwd_overrides():
    sb = StatusBar()
    sb.set_cwd("cd-c", r"C:\fake\dir")
    block = sb.build("cd-c")
    assert "工作目录: C:\\fake\\dir" in block


def test_tool_count_getter():
    sb = StatusBar()
    sb.note_tool_call("tc-c", "read_file")
    sb.note_tool_call("tc-c", "read_file")
    assert sb.tool_count("tc-c", "read_file") == 2
    assert sb.tool_count("tc-c", "other") == 0


# ── ①/② 工具消息前缀 ──────────────────────────────────────────────────────────


def _make_chunk(content=None, finish=False):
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


def test_tool_msg_content_prefix(monkeypatch, tmp_path):
    """工具消息前缀含 [时间戳] + [工具调用 #N: name]。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    import devai.api.pool as pool_mod

    from devai.api.execution import _tool_msg_content

    conv = "prefix-c"
    pool_mod.status_bar.note_tool_call(conv, "read_file")  # 第 1 次
    pool_mod.status_bar.note_tool_call(conv, "read_file")  # 第 2 次
    content = _tool_msg_content("内容", conversation_id=conv, tool_name="read_file")
    assert content.startswith("["), content
    assert "[工具调用 #2: read_file]" in content
    assert "内容" in content
    # 时间戳格式 [HH:MM:SS]
    import re
    m = re.match(r"\[(\d{2}:\d{2}:\d{2})\]\[工具调用 #2: read_file\]", content)
    assert m


def test_stream_chat_tool_msg_prefixed(monkeypatch, tmp_path):
    """stream_chat 工具结果带时间戳 + #N 前缀（捕获 messages）。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from types import SimpleNamespace

    import devai.api.pool as pool_mod

    captured = {}

    from types import SimpleNamespace

    class _ToolCall:
        def __init__(self):
            self.index = 0
            self.id = "call_x"
            self.function = SimpleNamespace(name="clock", arguments="{}")

    class FakeToolLLM:
        def __init__(self):
            self.calls = 0

        async def acompletion(self, **kwargs):
            captured["messages"] = kwargs.get("messages", [])
            self.calls += 1

            async def gen():
                # 仅第一轮触发工具调用（否则循环不停：clock 执行→再调→再执行）
                if self.calls == 1:
                    c = _make_chunk(content="")
                    c.choices[0].delta.tool_calls = [_ToolCall()]
                    yield c
                yield _make_chunk(content="好的")
                yield _make_chunk(finish=True)

            return gen()

    monkeypatch.setattr("litellm.acompletion", FakeToolLLM().acompletion)
    # clock 是内建工具（无网络），直接可执行
    from devai.api.pool import AgentPool

    pool = AgentPool()
    try:
        async def _collect():
            async for _ in pool.stream_chat(
                "t-prefix", "现在几点", conversation_id="prefix-stream",
            ):
                pass
        asyncio.run(_collect())
    finally:
        pool.shutdown()

    tool_msgs = [m for m in captured["messages"] if m.get("role") == "tool"]
    assert tool_msgs, "应有 tool 消息"
    content = tool_msgs[0]["content"]
    assert "[工具调用 #1: clock]" in content


# ── read_file mtime 头 ─────────────────────────────────────────────────────────


def test_read_file_mtime_header(tmp_path):
    f = tmp_path / "sample.txt"
    f.write_text("hello\nworld\n", encoding="utf-8")
    from devai.tools.file_ops import read_file
    result = read_file(str(f))
    assert "[file mtime:" in result.split("\n")[0]
    assert "hello" in result


# ── bash cd 跟踪 ──────────────────────────────────────────────────────────────


def test_track_bash_cwd_updates_status_bar(tmp_path):
    from devai.agent.status_bar import status_bar
    from devai.api.execution import _track_bash_cwd

    conv = "cwd-track"
    status_bar.set_cwd(conv, str(tmp_path))
    target = tmp_path / "sub"
    target.mkdir()
    _track_bash_cwd(f"cd sub && ls", conv)
    # 复合命令（含 &&）不跟踪（子 shell 语义）
    assert status_bar.get_cwd(conv) == str(tmp_path)
    _track_bash_cwd(f"cd {target}", conv)
    assert status_bar.get_cwd(conv) == str(target)


def test_track_bash_cwd_relative(tmp_path):
    from devai.agent.status_bar import status_bar
    from devai.api.execution import _track_bash_cwd

    conv = "cwd-rel"
    status_bar.set_cwd(conv, str(tmp_path))
    sub = tmp_path / "rel"
    sub.mkdir()
    _track_bash_cwd("cd rel", conv)
    assert status_bar.get_cwd(conv) == str(sub.resolve())
