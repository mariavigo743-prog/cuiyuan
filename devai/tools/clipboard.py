"""剪贴板工具 — 读写系统剪贴板。

支持：
- 读取剪贴板当前内容
- 写入内容到剪贴板
- 追加内容到剪贴板
"""

from __future__ import annotations

import logging
from typing import Any

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)


def register_clipboard_tool() -> None:
    """注册 clipboard 工具。"""
    registry.register(
        "clipboard",
        "system",
        {
            "name": "clipboard",
            "description": (
                "读写系统剪贴板。支持读取当前内容、写入新内容、追加内容。\n\n"
                "**适用场景：**\n"
                "- 复制代码片段到剪贴板\n"
                "- 从剪贴板读取内容进行处理\n"
                "- 将格式化后的内容复制到剪贴板\n\n"
                "参数：\n"
                "- `action`: 操作类型，`read`=读取，`write`=写入，`append`=追加\n"
                "- `content`: 写入或追加的内容（read 时不需要）"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型",
                        "enum": ["read", "write", "append"],
                    },
                    "content": {
                        "type": "string",
                        "description": "写入或追加的内容（read 时不需要）",
                    },
                },
                "required": ["action"],
            },
        },
        handle_clipboard,
        description="读写系统剪贴板",
    )


def handle_clipboard(args: dict, agent: Any = None) -> str:
    """操作剪贴板。

    Args:
        args: 工具参数字典。
            - action (str): read/write/append
            - content (str, optional): 写入的内容
        agent: Agent 实例（未使用）。

    Returns:
        操作结果字符串。
    """
    import pyperclip

    action = args.get("action", "").lower()

    if action == "read":
        content = pyperclip.paste()
        return f"剪贴板内容:\n{content}" if content else "剪贴板为空"

    elif action == "write":
        content = args.get("content", "")
        if not content:
            return tool_error("write 操作需要 content 参数")
        pyperclip.copy(content)
        return f"✅ 已将 {len(content)} 字符复制到剪贴板"

    elif action == "append":
        content = args.get("content", "")
        if not content:
            return tool_error("append 操作需要 content 参数")
        current = pyperclip.paste()
        pyperclip.copy(current + content)
        return f"✅ 已追加 {len(content)} 字符到剪贴板（原 {len(current)} 字符）"

    else:
        return tool_error(f"未知操作：{action}，支持 read/write/append")


# ── 自动注册 ──────────────────────────────────────────────

register_clipboard_tool()
logger.debug("clipboard 工具已注册")
