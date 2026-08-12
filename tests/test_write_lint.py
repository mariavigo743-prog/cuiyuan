"""写后 lint 测试（C2 — Hermes LSP ast fallback 借鉴）。

覆盖：lint_python_source 语法检查 / write_file 阻止坏 .py 落盘 /
edit_file 阻止产生坏语法 / 非 .py 不受影响 / 开关可关。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.tools.lint import check_python_source, lint_python_source  # noqa: E402
from devai.tools.file_ops import edit_file, write_file  # noqa: E402


# ── lint_python_source ───────────────────────────────────────────────


def test_lint_valid_source():
    assert lint_python_source("x = 1\ndef f():\n    return x\n") == []


def test_lint_syntax_error_with_line():
    errs = lint_python_source("def f(:\n    pass\n")
    assert len(errs) == 1
    assert "SyntaxError" in errs[0]
    assert "line 1" in errs[0]


def test_lint_invalid_unicode_handled():
    # 极端输入也不崩
    errs = lint_python_source("\x00\xff\xfe")
    assert isinstance(errs, list)


def test_check_python_source_only_py():
    assert check_python_source("a.txt", "def f(:\n") == []  # 非 .py 放行
    assert check_python_source("a.py", "def f(:\n") != []  # .py 拦截


# ── write_file 阻止坏文件 ───────────────────────────────────────────


def test_write_file_blocks_bad_python(tmp_path):
    target = tmp_path / "bad.py"
    r = write_file(str(target), "def broken(:\n    pass\n")
    assert r["success"] is False
    assert "语法检查" in r["error"]
    assert not target.exists()  # 未落盘


def test_write_file_allows_good_python(tmp_path):
    target = tmp_path / "good.py"
    r = write_file(str(target), "def ok():\n    return 1\n")
    assert r["success"] is True
    assert target.exists()
    assert "return 1" in target.read_text(encoding="utf-8")


def test_write_file_non_py_unaffected(tmp_path):
    target = tmp_path / "note.txt"
    r = write_file(str(target), "普通文本")
    assert r["success"] is True
    assert target.read_text(encoding="utf-8") == "普通文本"


def test_write_file_lint_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVAI_WRITE_LINT", "0")
    target = tmp_path / "bad2.py"
    r = write_file(str(target), "def broken(:\n")
    assert r["success"] is True  # 开关关闭 → 放行


# ── edit_file 阻止产生坏语法 ───────────────────────────────────────


def test_edit_file_blocks_bad_result(tmp_path):
    target = tmp_path / "edit.py"
    write_file(str(target), "def ok():\n    return 1\n")
    r = edit_file(str(target), "def ok():", "def broken(:")
    assert r["success"] is False
    assert "语法检查" in r["error"]
    # 原文件未变（编辑被拦截）
    content = target.read_text(encoding="utf-8")
    assert "def ok():" in content


def test_edit_file_allows_good_result(tmp_path):
    target = tmp_path / "edit2.py"
    write_file(str(target), "def ok():\n    return 1\n")
    r = edit_file(str(target), "return 1", "return 2")
    assert r["success"] is True
    assert "return 2" in target.read_text(encoding="utf-8")
