"""时区帮助模块 — cron 调度 / 记忆维护统一用本地时区。

背景：cron 表达式（"0 9 * * *"）的字段是**用户本地时间**语义。
之前全项目用 UTC，导致中国用户（UTC+8）设置"每天 9 点"实际在
本地 17 点触发；记忆维护"每日 2 点"实际在本地 10 点。

方案：用 ``DEVAI_TZ`` 环境变量指定时区（如 "Asia/Shanghai"），
默认系统本地时区（``datetime.now().astimezone()``）。所有调度
判定用本地时区；存储仍用 ISO 字符串（带 tzinfo，无歧义）。
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

# 缓存的本地时区对象
_local_tz = None


def get_local_tz():
    """返回本地时区对象（ZoneInfo）。

    优先级：``DEVAI_TZ`` env > 系统本地时区。
    解析失败回退 UTC（至少行为确定）。
    """
    global _local_tz
    if _local_tz is not None:
        return _local_tz

    env_tz = os.environ.get("DEVAI_TZ", "").strip()
    try:
        if env_tz:
            from zoneinfo import ZoneInfo
            _local_tz = ZoneInfo(env_tz)
            logger.info("定时任务时区: %s（DEVAI_TZ）", env_tz)
        else:
            _local_tz = datetime.now().astimezone().tzinfo
            logger.info("定时任务时区: 系统本地 %s", _local_tz)
    except Exception as e:
        logger.warning("时区解析失败 (%s)，回退 UTC: %s", env_tz, e)
        _local_tz = timezone.utc
    return _local_tz


def local_now() -> datetime:
    """返回当前本地时区时间（带 tzinfo）。"""
    return datetime.now(get_local_tz())


def local_fromtimestamp(ts: float) -> datetime:
    """时间戳 → 本地时区 datetime。"""
    from datetime import datetime as _dt
    return _dt.fromtimestamp(ts, tz=get_local_tz())
