"""鼠标键盘接管模式工具 — 授权一次，期间屏幕操作免审批。

用户说"接管我的电脑""你来操作"时，agent 调 screen_takeover 开启接管：
- 该会话在 X 分钟内，screen_click/screen_type/screen_move/screen_scroll/
  screen_key/screen_drag 等屏幕操作工具免审批直接执行
- 超时自动退出；用户可调 screen_stop_takeover 或甩鼠标到左上角急停

**screen_takeover 是 HIGH_RISK**（首次开启需一次审批，授权后生效）。
接管状态存 AgentPool 进程内内存（重启即失效，安全特性）。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)


def _get_pool():
    """获取 AgentPool 单例（懒导入避免循环）。"""
    from devai.api.deps import get_agent_pool
    return get_agent_pool()


def _conversation_id() -> str:
    """获取当前执行的 conversation_id（pool 设置在 _execute_tool 函数属性上）。"""
    from devai.api.execution import _execute_tool
    return str(getattr(_execute_tool, "_conversation_id", "") or "")


def _tenant_id() -> str:
    from devai.api.execution import _execute_tool
    return str(getattr(_execute_tool, "_tenant_id", "") or "default")


def handle_screen_takeover(args: dict, agent: Any = None) -> str:
    """开启鼠标键盘接管模式。

    Args:
        minutes: 接管时长（分钟，默认 5，最大 30）。
    """
    conv_id = _conversation_id()
    if not conv_id:
        return tool_error("接管模式需要会话上下文（当前无 conversation_id）")

    try:
        minutes = max(1, min(int(args.get("minutes", 5)), 30))
    except (TypeError, ValueError):
        minutes = 5

    pool = _get_pool()
    pool.start_takeover(conv_id, _tenant_id(), minutes)

    return (
        f"✅ 已进入**鼠标键盘接管模式**（{minutes} 分钟）\n\n"
        f"接下来我可以连续用屏幕操作工具（点击/移动/输入/按键/滚轮）协助你，无需每次确认。\n\n"
        f"**安全出口：**\n"
        f"- 超时 {minutes} 分钟后自动退出\n"
        f"- 甩鼠标到屏幕**左上角**可立即急停\n"
        f"- 说停止接管或让我调 screen_stop_takeover 可提前退出"
    )


def handle_screen_stop_takeover(args: dict, agent: Any = None) -> str:
    """停止鼠标键盘接管模式。"""
    conv_id = _conversation_id()
    pool = _get_pool()
    if conv_id:
        pool.stop_takeover(conv_id)
    return "✅ 已停止接管模式。之后的屏幕操作将恢复逐次确认。"


# 注册
registry.register(
    "screen_takeover",
    "system",
    {
        "name": "screen_takeover",
        "description": (
            "开启鼠标键盘接管模式：授权一次后，在指定分钟数内连续操作屏幕而无需每次确认。\n\n"
            "**适用场景：**\n"
            "- 用户说\"接管我的电脑\"\"你来操作\"\"帮我搞定这个\"\n"
            "- 需要连续点击/输入/移动/按键完成一个完整操作流程\n\n"
            "**注意：这是高危操作（首次开启需用户确认），开启后自动操作会占用用户鼠标键盘。**\n"
            "安全：默认 5 分钟后自动退出；用户可随时停止。\n\n"
            "参数：\n"
            "- `minutes`: 接管时长分钟数（可选，默认 5，最大 30）"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "minutes": {
                    "type": "integer",
                    "description": "接管时长（分钟，1-30，默认 5）",
                    "minimum": 1,
                    "maximum": 30,
                },
            },
        },
    },
    handle_screen_takeover,
    description="开启鼠标键盘接管模式",
)

registry.register(
    "screen_stop_takeover",
    "system",
    {
        "name": "screen_stop_takeover",
        "description": "停止鼠标键盘接管模式，恢复逐次确认。",
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
    handle_screen_stop_takeover,
    description="停止鼠标键盘接管模式",
)
