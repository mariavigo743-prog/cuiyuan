"""定时器/提醒工具 — 设置倒计时和提醒。

支持：
- 设置倒计时
- 设置定时提醒
- 查看当前活跃的定时器
- 取消定时器
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

# 全局定时器存储
_timers: Dict[str, dict] = {}
_timers_lock = threading.Lock()


def _generate_timer_id() -> str:
    """生成唯一计时器 ID。"""
    return f"timer_{int(time.time() * 1000)}"


def _check_timers():
    """后台检查到期的定时器。"""
    while True:
        time.sleep(5)  # 每 5 秒检查一次

        now = datetime.now()
        expired = []

        with _timers_lock:
            for tid, timer in list(_timers.items()):
                if timer["end_time"] <= now:
                    expired.append((tid, timer))

        # 处理到期的定时器
        for tid, timer in expired:
            logger.info(f"定时器到期：{timer['message']}")
            # 可以在这里添加通知逻辑（如系统通知、声音等）
            with _timers_lock:
                _timers[tid]["status"] = "expired"


# 启动后台检查线程
_timer_thread = threading.Thread(target=_check_timers, daemon=True)
_timer_thread.start()


def register_timer_tool() -> None:
    """注册 timer 工具。"""
    registry.register(
        "timer",
        "system",
        {
            "name": "timer",
            "description": (
                "设置倒计时、定时提醒。支持查看和管理计时器。\n\n"
                "**适用场景：**\n"
                "- 设置工作倒计时（如番茄钟）\n"
                "- 设置会议提醒\n"
                "- 设置定时任务提醒\n\n"
                "参数：\n"
                "- `action`: 操作类型\n"
                "- `minutes`: 倒计时分钟数（action=set_timer 时）\n"
                "- `message`: 提醒消息内容\n"
                "- `timer_id`: 计时器 ID（action=cancel/status 时）"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型",
                        "enum": ["set_timer", "list", "cancel", "status"],
                    },
                    "minutes": {
                        "type": "integer",
                        "description": "倒计时分钟数",
                    },
                    "message": {
                        "type": "string",
                        "description": "提醒消息内容",
                    },
                    "timer_id": {
                        "type": "string",
                        "description": "计时器 ID",
                    },
                },
                "required": ["action"],
            },
        },
        handle_timer,
        description="设置倒计时和提醒",
    )


def handle_timer(args: dict, agent: Any = None) -> str:
    """操作定时器。

    Args:
        args: 工具参数字典。
        agent: Agent 实例（未使用）。

    Returns:
        操作结果字符串。
    """
    action = args.get("action", "").lower()

    if action == "set_timer":
        minutes = args.get("minutes", 0)
        message = args.get("message", "时间到！")

        if not minutes or minutes <= 0:
            return tool_error("set_timer 需要正的 minutes 参数")

        timer_id = _generate_timer_id()
        end_time = datetime.now() + timedelta(minutes=minutes)

        with _timers_lock:
            _timers[timer_id] = {
                "id": timer_id,
                "end_time": end_time,
                "message": message,
                "status": "active",
                "created_at": datetime.now(),
            }

        end_time_str = end_time.strftime("%H:%M:%S")
        return (
            f"⏰ 计时器已设置\n"
            f"ID: {timer_id}\n"
            f"时长：{minutes} 分钟\n"
            f"到期时间：{end_time_str}\n"
            f"提醒：{message}"
        )

    elif action == "list":
        with _timers_lock:
            active = [t for t in _timers.values() if t["status"] == "active"]
            expired = [t for t in _timers.values() if t["status"] == "expired"]

        if not active:
            return "当前没有活跃的计时器"

        lines = ["⏰ 活跃的计时器:"]
        for t in active:
            remaining = (t["end_time"] - datetime.now()).total_seconds()
            if remaining > 0:
                mins, secs = divmod(int(remaining), 60)
                lines.append(f"  • {t['id']}: 剩余 {mins}分{secs}秒 - {t['message']}")

        return "\n".join(lines)

    elif action == "cancel":
        timer_id = args.get("timer_id", "")
        if not timer_id:
            return tool_error("cancel 需要 timer_id 参数")

        with _timers_lock:
            if timer_id in _timers:
                _timers[timer_id]["status"] = "cancelled"
                return f"✅ 计时器 {timer_id} 已取消"
            else:
                return tool_error(f"未找到计时器：{timer_id}")

    elif action == "status":
        timer_id = args.get("timer_id", "")
        if not timer_id:
            return tool_error("status 需要 timer_id 参数")

        with _timers_lock:
            if timer_id not in _timers:
                return tool_error(f"未找到计时器：{timer_id}")

            timer = _timers[timer_id]
            if timer["status"] == "expired":
                return f"⏰ 计时器已到期：{timer['message']}"
            elif timer["status"] == "cancelled":
                return f"❌ 计时器已取消：{timer['message']}"
            else:
                remaining = (timer["end_time"] - datetime.now()).total_seconds()
                if remaining > 0:
                    mins, secs = divmod(int(remaining), 60)
                    return f"⏰ 计时器进行中：剩余 {mins}分{secs}秒 - {timer['message']}"
                else:
                    return f"⏰ 计时器已到期：{timer['message']}"

    else:
        return tool_error(f"未知操作：{action}，支持 set_timer/list/cancel/status")


# ── 自动注册 ──────────────────────────────────────────────

register_timer_tool()
logger.debug("timer 工具已注册")
