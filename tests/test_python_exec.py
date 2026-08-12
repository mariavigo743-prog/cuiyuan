"""Python 代码执行工具（python_exec）测试 — 沙盒 Code Interpreter。

覆盖：基本执行 / 错误捕获 / 超时 / 输出截断 / 临时目录隔离 / 空代码。
同步测试风格（与项目其他测试一致），用 asyncio.run 跑异步工具——
不用 asyncio.get_event_loop()（pytest 无 pytest-asyncio 配置时 loop 可能被关）。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.tools.python_exec import MAX_OUTPUT_CHARS, python_exec  # noqa: E402


def _run(code, **kw):
    return asyncio.run(python_exec(code, **kw))


def test_basic_execution():
    r = _run('print("hello")\nprint(1 + 1)')
    assert r["success"] is True
    assert "hello" in r["stdout"]
    assert "2" in r["stdout"]
    assert r["exit_code"] == 0


def test_error_captured():
    r = _run('raise ValueError("boom")')
    assert r["success"] is False
    assert "ValueError" in r["stderr"]


def test_timeout_kills():
    r = _run('import time; time.sleep(5)', timeout_ms=500)
    assert r["success"] is False
    assert "超时" in r["stderr"]


def test_output_truncated():
    r = _run('print("x" * 100000)')
    assert r["success"] is True
    assert "截断" in r["stdout"]
    assert len(r["stdout"]) < MAX_OUTPUT_CHARS + 200


def test_sandbox_isolated_dir():
    """代码在临时目录运行（含 pysandbox），不污染工作区。"""
    r = _run('import os; print(os.getcwd())')
    assert "pysandbox" in r["stdout"]


def test_empty_code_error():
    r = _run('   ')
    assert r["success"] is False
    assert "不能为空" in r["error"]


def test_import_project_module():
    """代码能 import 项目模块（PYTHONPATH 注入）。"""
    r = _run('import devai.tools.registry; print("ok")')
    assert r["success"] is True
    assert "ok" in r["stdout"]


def test_registered_in_registry():
    """工具注册进 registry。

    其他测试（test_plugins 的 registry.clear()）可能已清空，用
    importlib.reload 强制重跑模块顶层注册，不依赖全局状态。
    """
    import importlib

    from devai.tools.registry import registry

    if registry.get("python_exec") is None:
        importlib.reload(sys.modules["devai.tools.python_exec"])
    meta = registry.get("python_exec")
    assert meta is not None
    assert meta.name == "python_exec"


def test_high_risk():
    from devai.tools.risk import RISK_HIGH, tool_risk_level

    assert tool_risk_level("python_exec") == RISK_HIGH
