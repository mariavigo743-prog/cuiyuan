"""工具执行器。

参考 Hermes tool_executor.py 和 tool_dispatch_helpers.py —
处理 LLM 发起的函数调用和并行工具调度。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from devai.agent.loop import AIAgent

logger = logging.getLogger(__name__)

# 永不并行执行的工具（交互式/面向用户）
_NEVER_PARALLEL_TOOLS: frozenset[str] = frozenset({"clarify", "ask_user"})

# 可以安全并行执行的只读工具
_PARALLEL_SAFE_TOOLS: frozenset[str] = frozenset({
    "read_file",
    "glob",
    "grep",
    "web_search",
    "web_fetch",
    "skills_list",
    "skill_view",
    "session_search",
})

# 文件作用域工具 — 找不同文件时可以并行
_PATH_SCOPED_TOOLS: frozenset[str] = frozenset({"read_file", "write_file", "edit_file"})


async def execute_tool_call(
    tool_name: str,
    args: dict[str, Any],
    agent: "AIAgent",
) -> str:
    """执行单个工具调用。

    Args:
        tool_name: 工具名称（如 "read_file"、"bash"）。
        args: 工具参数字典。
        agent: 当前 AIAgent 实例。

    Returns:
        工具执行结果字符串（或 JSON 字符串）。
    """
    from devai.tools.registry import registry

    entry = registry.get(tool_name)
    if entry is None:
        return json.dumps(
            {"success": False, "error": f"未知工具: {tool_name}"},
            ensure_ascii=False,
        )

    start = time.monotonic()
    try:
        handler = entry.handler
        if asyncio.iscoroutinefunction(handler):
            result = await handler(**args, agent=agent)
        else:
            result = handler(**args, agent=agent)

        elapsed_ms = int((time.monotonic() - start) * 1000)
        logger.debug(
            "Tool %s completed in %dms",
            tool_name,
            elapsed_ms,
        )
        return _normalize_result(result)

    except Exception as e:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        logger.error(
            "Tool %s failed in %dms: %s",
            tool_name,
            elapsed_ms,
            e,
        )
        return json.dumps(
            {"success": False, "error": str(e), "tool": tool_name},
            ensure_ascii=False,
        )


def _normalize_result(result: Any) -> str:
    """将工具返回值规范化为字符串。"""
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, (dict, list)):
        return json.dumps(result, ensure_ascii=False, indent=2)
    return str(result)


def _extract_path_from_args(args: dict[str, Any]) -> Optional[str]:
    """从工具参数中提取文件路径（用于路径重叠检测）。"""
    for key in ("path", "file_path", "filename"):
        val = args.get(key)
        if isinstance(val, str):
            return val
    return None


def _classes_overlap(self_paths: set[str], other_paths: set[str]) -> bool:
    """检查两组路径是否有重叠。"""
    if not self_paths or not other_paths:
        return True  # 保守：无法确定时不并行
    return bool(self_paths & other_paths)


def classify_result(tool_name: str, result: str) -> dict[str, Any]:
    """分类工具执行结果。

    Returns:
        {"tool": str, "success": bool, "chars": int, "error_type": Optional[str]}
    """
    success = True
    error_type = None

    if result.startswith("[ERROR]"):
        success = False
        error_type = "execution_error"
    elif "error" in result.lower()[:100]:
        try:
            parsed = json.loads(result)
            if isinstance(parsed, dict) and not parsed.get("success", True):
                success = False
                error_type = parsed.get("error_type", "tool_error")
        except (json.JSONDecodeError, TypeError):
            pass

    return {
        "tool": tool_name,
        "success": success,
        "chars": len(result),
        "error_type": error_type,
    }
