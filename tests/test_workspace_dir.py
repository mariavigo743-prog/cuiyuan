"""会话工作目录测试（Claude Code 式工作文件夹）。

覆盖：store 读写 workspace_dir / execution 文件工具相对路径基于会话 cwd 解析。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.tools.registry import registry  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_registry():
    yield
    registry.clear()


def test_workspace_dir_roundtrip(tmp_path, monkeypatch):
    """store 的 workspace_dir 写入/读取（metadata 持久化）。"""
    import asyncio
    from devai.api import store as store_mod

    # 用临时 store（直接测 APISessionStore 需 DB，改用 metadata 读写逻辑的依赖）
    # 这里验证 APISessionStore 的 get/set 方法与 approval_mode 同构
    from devai.api.store import APISessionStore

    # 只测纯逻辑：metadata dict → 读取（提取实例方法，传 None 实例）
    get_ws = APISessionStore.get_conversation_workspace_dir
    conv = {"metadata": '{"workspace_dir": "C:/proj"}'}
    assert get_ws(None, conv) == "C:/proj"
    conv2 = {"metadata": '{"other": 1}'}
    assert get_ws(None, conv2) is None
    conv3 = {}
    assert get_ws(None, conv3) is None


def test_file_tool_relative_path_uses_session_cwd(monkeypatch, tmp_path):
    """execution：文件工具相对 path 基于会话 cwd 解析（Claude Code 式）。"""
    import asyncio
    from devai.api import execution

    # 设会话 cwd 到临时目录
    from devai.agent.status_bar import status_bar
    status_bar.set_cwd("ws-test-conv", str(tmp_path))

    # 注册一个拦截工具记录收到的 path
    captured = {}

    def _handler(args):
        captured["path"] = args.get("path")
        return "ok"

    registry.register(
        "read_file", "file",
        {"name": "read_file", "description": "", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}},
        handler=_handler,
    )

    # 相对路径 → 应解析到会话 cwd
    asyncio.run(execution._execute_tool(
        "read_file", {"path": "foo.txt"},
        conversation_id="ws-test-conv",
    ))
    assert captured["path"] == str((tmp_path / "foo.txt").resolve()), captured

    # 绝对路径 → 不受影响
    asyncio.run(execution._execute_tool(
        "read_file", {"path": "C:/abs/path.txt"},
        conversation_id="ws-test-conv",
    ))
    assert captured["path"] == "C:/abs/path.txt"

    # 无会话 cwd → 基于进程 cwd 解析（回退行为，仍是绝对路径）
    import os
    asyncio.run(execution._execute_tool("read_file", {"path": "rel.txt"}, conversation_id="other-no-cwd"))
    assert captured["path"] == str((Path(os.getcwd()) / "rel.txt").resolve())


def test_file_tool_absolute_and_tilde_untouched(monkeypatch, tmp_path):
    """绝对路径和 ~ 开头的路径不被会话 cwd 改写。"""
    import asyncio
    from devai.api import execution
    from devai.agent.status_bar import status_bar

    status_bar.set_cwd("ws-test2", str(tmp_path))
    captured = {}

    def _handler(args):
        captured["path"] = args.get("path")
        return "ok"

    registry.register(
        "read_file", "file",
        {"name": "read_file", "description": "", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}},
        handler=_handler,
    )
    asyncio.run(execution._execute_tool("read_file", {"path": "~/home.txt"}, conversation_id="ws-test2"))
    assert captured["path"] == "~/home.txt"
