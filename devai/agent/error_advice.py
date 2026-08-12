"""详细错误信息 — 工具失败时给模型 4 层可行动的信息。

取代原来的 ``{"error": str(e)}``：
1. **error_type** — 异常类型名（如 FileNotFoundError）
2. **error** — 原始错误文本
3. **tool / args** — 是哪个工具、传了什么参数（完整 JSON）
4. **suggestion** — 针对性的修复建议（帮助模型从盲目重试转向分析性解决）
5. **stack** — 最近几帧调用栈（截断，帮助模型判断错误发生在哪一层）

目标是让 Agent 遇到文件不存在时"先检查目录 → 列出可用文件 → 仍找不到就
在 TODO 标记 cancelled 并换方案"，而不是反复重试同一个失败操作。
"""

from __future__ import annotations

import logging
import traceback
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _suggest(exc: BaseException, tool: str) -> str:
    """根据异常类型 + 工具名返回针对性修复建议。"""
    exc_name = type(exc).__name__
    exc_lower = str(exc).lower()

    # 文件类错误（read_file / write_file / edit_file / 附件等）
    if exc_name == "FileNotFoundError" or "no such file" in exc_lower:
        return ("文件不存在：检查路径拼写、确认工作目录下存在该文件，"
                "或改用绝对路径（可先用 bash `ls` / `pwd` 确认当前目录）")
    if exc_name == "PermissionError" or "permission" in exc_lower:
        return "权限被拒：检查文件/目录权限，确认当前用户可读可写"
    if exc_name == "IsADirectoryError" or "is a directory" in exc_lower:
        return "路径是目录：该路径是目录不是文件（或反之），先确认路径类型"
    if exc_name == "NotADirectoryError":
        return "路径不是目录：期望一个目录，但路径是普通文件"

    # 网络/连接类
    if exc_name in ("TimeoutError", "ConnectError", "ConnectionError",
                    "ConnectionRefusedError", "RemoteProtocolError"):
        return ("连接超时/网络错误：检查网络、确认目标服务可达，"
                "稍后重试或改用其他数据源")
    if exc_name == "httpx.ConnectTimeout" or "connect timeout" in exc_lower:
        return "连接超时：目标不可达或网络慢，重试或换源"

    # 参数/解析类
    if exc_name in ("KeyError", "IndexError", "ValueError", "TypeError"):
        return "参数错误：检查工具参数格式与取值范围，重新构造参数"
    if exc_name == "json.JSONDecodeError":
        return "JSON 解析失败：传入的 JSON 不合法，重新构造"

    # 通用
    return ("操作失败：先确认前置条件是否满足（文件/网络/参数），"
            "换一种思路或工具尝试；连续失败 3 次应考虑停下并告知用户")

    # 避免 unreachable（保留工具名可选的提示）
    _ = tool


def build_detailed_error(
    exc: BaseException,
    *,
    tool: str = "",
    args: Optional[dict] = None,
    max_stack_frames: int = 3,
) -> dict:
    """构建给模型的详细错误信息。

    Args:
        exc: 捕获的异常。
        tool: 出错的工具名。
        args: 工具调用参数（完整 JSON 让模型看到"传了什么"）。
        max_stack_frames: 栈最多保留几帧（截断控制 token）。

    Returns:
        详细错误字典：error_type / error / tool / args / suggestion / stack。
    """
    try:
        stack = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__, limit=max_stack_frames + 1)
        ).strip()
        if len(stack) > 800:
            stack = stack[:800] + "\n…[栈已截断]"
    except Exception:
        stack = ""

    return {
        "error_type": type(exc).__name__,
        "error": str(exc),
        "tool": tool,
        "args": args or {},
        "suggestion": _suggest(exc, tool),
        "stack": stack,
    }
