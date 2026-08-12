"""写后 lint — 文件写入前的轻量语法检查（LSP-lite）。

参考 Hermes agent/lsp/：Hermes 用真实语言服务器（pyright/gopls...）做写后
诊断，任何 LSP 失败都静默回退到进程内 ``ast.parse``。DevAI 是轻量单用户
agent，v1 直接采用这个"回退层"——零依赖、跨平台的 Python 语法检查
（``ast.parse``），阻止语法错误的文件落盘。

后续若需更强（类型/未定义名等 lint），可在 lint_python_source 里探测
PATH 上的 pyright/mypy 并调用，ast 仍作兜底。
"""

from __future__ import annotations

import ast
import os
from typing import List


def lint_enabled() -> bool:
    """写后 lint 总开关（DEVAI_WRITE_LINT，默认开）。"""
    return os.environ.get("DEVAI_WRITE_LINT", "1").strip().lower() in (
        "1", "true", "yes", "on", "",
    )


def lint_python_source(source: str) -> List[str]:
    """用 ast.parse 检查 Python 源码语法错误。

    Returns:
        错误列表（形如 ``SyntaxError line 3: invalid syntax (col 5)``）；
        无错误返回空列表。
    """
    try:
        ast.parse(source)
        return []
    except SyntaxError as e:
        col = f" (col {e.offset})" if e.offset else ""
        return [f"SyntaxError line {e.lineno}: {e.msg}{col}"]
    except Exception:
        # 防御：任何意外解析失败也视为错误（fail-safe）
        return ["SyntaxError: 无法解析该 Python 源码"]


def check_python_source(path: str, content: str) -> List[str]:
    """对 .py 文件执行写前语法检查（非 .py 直接放行）。

    Returns:
        错误列表；无错误或非 .py 返回空列表。
    """
    if not lint_enabled():
        return []
    suffix = os.path.splitext(path)[1].lower()
    if suffix != ".py":
        return []
    return lint_python_source(content)
