"""内置时钟工具 — 获取当前时间、日期、时区。

agent 问"现在几点""今天几号"时调用此工具。
LLM 本身不知道实时时间，必须有工具提供当前时刻。

支持：
- 当前完整时间（本地时区）
- 当前日期
- 时区信息
- UTC 时间
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict

from devai.tools.registry import registry, tool_ok, tool_error

logger = logging.getLogger(__name__)


def _clock(zone: str = "local") -> dict:
    """获取当前时间。zone: local（本地时区）或 utc。"""
    if zone == "utc":
        now = datetime.now(timezone.utc)
        tz_label = "UTC"
    else:
        now = datetime.now()  # 本地时区
        tz_label = "本地时区"

    return {
        "datetime": now.isoformat(timespec="seconds"),
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S"),
        "weekday": now.strftime("%A"),
        "weekday_cn": {
            0: "星期一", 1: "星期二", 2: "星期三", 3: "星期四",
            4: "星期五", 5: "星期六", 6: "星期日",
        }[now.weekday()],
        "timezone": tz_label,
        "timestamp": int(now.timestamp()),
    }


def clock_handler(args: dict) -> dict:
    """时钟工具处理函数。

    Args:
        zone: "local"（默认，本地时区）或 "utc"。
        format: 可选，指定输出格式（"full" 默认 / "date" / "time"）。
    """
    try:
        zone = (args.get("zone") or "local").lower()
        if zone not in ("local", "utc"):
            return tool_error(f"不支持的时区: {zone}，仅支持 local/utc")

        result = _clock(zone)

        fmt = (args.get("format") or "full").lower()
        if fmt == "date":
            return tool_ok(**{
                "date": result["date"],
                "weekday": result["weekday"],
                "weekday_cn": result["weekday_cn"],
            })
        elif fmt == "time":
            return tool_ok(**{
                "time": result["time"],
                "timezone": result["timezone"],
            })

        return tool_ok(**result)
    except Exception as e:
        logger.exception("时钟工具失败")
        return tool_error(f"获取时间失败: {e}")


# 注册
registry.register(
    "clock",
    "system",
    {
        "name": "clock",
        "description": (
            "获取当前时间、日期、星期和时区。\n\n"
            "**适用场景：**\n"
            "- 用户问现在几点、今天几号、今天是星期几时\n"
            "- 需要时间戳/日期的任务\n"
            "- 计算时间差、判断是否过期\n\n"
            "参数：\n"
            "- `zone`: 时区（可选，`local`=本地时区 / `utc`=UTC，默认 local）\n"
            "- `format`: 输出格式（可选，`full`=完整 / `date`=仅日期 / `time`=仅时间，默认 full）"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "zone": {
                    "type": "string",
                    "description": "时区：local（本地时区）或 utc",
                    "enum": ["local", "utc"],
                },
                "format": {
                    "type": "string",
                    "description": "输出格式：full（完整）/ date（仅日期）/ time（仅时间）",
                    "enum": ["full", "date", "time"],
                },
            },
        },
    },
    clock_handler,
    description="获取当前时间、日期和时区",
)
