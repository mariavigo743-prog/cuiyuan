"""事件驱动守护 — 条件触发提醒。

区别于 cron（时间驱动），守护是**条件驱动**：
- "当磁盘剩余 < 10% 时提醒"
- "当 GitHub PR 有 review 时通知你"
- "当某进程不在运行时提醒"

规则存储在 ``<devai_home>/data/guardian/rules.json``，
触发历史在 ``<devai_home>/data/guardian/alerts.jsonl``。
监控线程周期性检查所有启用的规则，条件满足时触发钩子并记录告警。
"""

from .engine import (
    GuardianEngine,
    get_guardian,
    start_guardian,
    stop_guardian,
)

__all__ = ["GuardianEngine", "get_guardian", "start_guardian", "stop_guardian"]
