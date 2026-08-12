"""Goal 判官模式（参考 Hermes hermes_cli/goals.py）。"""

from devai.goals.manager import (
    GoalState,
    clear_goal,
    get_goal,
    judge_goal,
    set_goal,
)

__all__ = ["GoalState", "set_goal", "get_goal", "clear_goal", "judge_goal"]
