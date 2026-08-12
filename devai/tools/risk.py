"""风险预算 — agent 的"行动额度"。

给工具分三个风险等级，对应不同执行策略：

- **low**（只读/查询，自动执行，不消耗预算）
    read_file, glob, grep, web_search, weather, translate, memory,
    session_search, knowledge_base, timer
- **medium**（有副作用但低危险，消耗预算；预算内自动执行，超预算需审批）
    cronjob, browser, clipboard, screenshot, send_message, delegate_task
- **high**（必须审批，不受预算影响）
    bash, write_file, edit_file, screen_click, screen_type, screen_move,
    screen_scroll, screen_key, screen_drag, open_webpage, screen_takeover

每日预算（``DEVAI_RISK_BUDGET_DAILY``，默认 10）：
medium 工具每次消耗 1 个预算点。预算用完后再调用 medium 工具需要用户确认。
预算每日零点自动重置。

存储：``<devai_home>/data/risk_budget/<tenant>.json``（按租户隔离，
租户 A 耗尽预算不影响租户 B）
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from devai.utils import get_data_dir

logger = logging.getLogger(__name__)

# 风险等级
RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"

# 默认每日预算
DEFAULT_DAILY_BUDGET = 10
# medium 工具每次消耗点数
MEDIUM_COST = 1

# 风险分级
LOW_RISK_TOOLS = frozenset({
    "read_file", "glob", "grep", "web_search", "weather", "translate",
    "memory", "memory_search", "memory_add", "session_search",
    "knowledge_base", "timer",
    "todo",  # 任务规划（纯内存状态，无副作用）
    "clock",  # 时钟查询（纯只读）
})
HIGH_RISK_TOOLS = frozenset({
    "bash", "write_file", "edit_file",
    "screen_click", "screen_type", "screen_move", "screen_scroll",
    "screen_key", "screen_drag",  # 屏幕自动操作（真实点击/输入/移动/按键，必须审批）
    "open_webpage",  # 打开真实浏览器窗口（占用前台，必须审批）
    "screen_takeover",  # 开启接管模式（授权期间免审批，开启本身需审批）
    "python_exec",  # 执行任意 Python 代码（与 bash 同级，需审批）
})

_budget_dir = None  # 惰性初始化


def _get_path(tenant_id: str = "default") -> Path:
    """按租户返回预算状态文件路径（租户隔离）。"""
    global _budget_dir
    if _budget_dir is None:
        _budget_dir = get_data_dir() / "risk_budget"
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in tenant_id)[:64] or "default"
    return _budget_dir / f"{safe}.json"


# ── MCP 工具名启发式风险 ─────────────────────────────────────────────────────
# MCP 工具名是动态的 "server__tool" 格式（如 cua-driver__click），无法预枚举。
# 用工具名关键词判断真实系统操作的风险：含以下动作词的 MCP 工具视为高危
# （真实移动鼠标/键盘/拖拽/滚轮），否则只读类（screenshot/capture）走 medium。
_MCP_HIGH_ACTION_WORDS = (
    "click", "move", "scroll", "drag", "type", "press", "key", "double",
    "write", "open", "launch", "execute", "install", "delete", "drop",
)
_MCP_LOW_ACTION_WORDS = (
    "screenshot", "capture", "list", "get", "read", "status", "info",
    "size", "position",
)


def tool_risk_level(tool_name: str) -> str:
    """返回工具的风险等级。未知工具默认 medium（不阻塞）。

    MCP 工具（含 ``__`` 分隔符，如 ``cua-driver__click``）无法精确枚举，
    用工具名关键词启发式判断：命中高危动作词 → HIGH；命中只读词 → medium；
    其余 medium。这保证 cua-driver 等真实系统操作默认进审批而不是只耗预算。
    """
    if tool_name in HIGH_RISK_TOOLS:
        return RISK_HIGH
    if tool_name in LOW_RISK_TOOLS:
        return RISK_LOW
    if "__" in tool_name:
        # MCP 工具：按工具名关键词启发式
        lower = tool_name.lower()
        if any(word in lower for word in _MCP_HIGH_ACTION_WORDS):
            return RISK_HIGH
        if any(word in lower for word in _MCP_LOW_ACTION_WORDS):
            return RISK_MEDIUM
        return RISK_MEDIUM
    return RISK_MEDIUM


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _read_state(tenant_id: str = "default") -> dict:
    path = _get_path(tenant_id)
    if not path.is_file():
        return {"date": _today(), "spent": 0}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("date") != _today():
            return {"date": _today(), "spent": 0}  # 跨天自动重置
        return {"date": data.get("date", _today()), "spent": int(data.get("spent", 0))}
    except (json.JSONDecodeError, OSError, TypeError):
        return {"date": _today(), "spent": 0}


_lock = threading.Lock()


def get_daily_budget() -> int:
    """返回每日预算上限。"""
    try:
        return max(0, int(os.environ.get("DEVAI_RISK_BUDGET_DAILY", str(DEFAULT_DAILY_BUDGET))))
    except (TypeError, ValueError):
        return DEFAULT_DAILY_BUDGET


def get_budget_status(tenant_id: str = "default") -> dict:
    """返回指定租户的预算状态：当日已用、上限、剩余、是否已透支。"""
    state = _read_state(tenant_id)
    limit = get_daily_budget()
    spent = state.get("spent", 0)
    return {
        "tenant_id": tenant_id,
        "date": state.get("date", _today()),
        "spent": spent,
        "limit": limit,
        "remaining": max(0, limit - spent),
        "exhausted": limit > 0 and spent >= limit,
    }


def consume_medium_cost(tool_name: str, tenant_id: str = "default") -> bool:
    """消耗一个 medium 工具的预算点（按租户独立计数）。

    Returns:
        ``True`` 消耗成功（预算内，自动执行）；
        ``False`` 预算已用完（需要审批）。
    """
    limit = get_daily_budget()
    if limit <= 0:
        # 预算为 0：所有 medium 工具都需审批
        return False

    with _lock:
        state = _read_state(tenant_id)
        spent = state.get("spent", 0)
        if spent >= limit:
            return False  # 已透支
        state["spent"] = spent + MEDIUM_COST
        _write_state(state, tenant_id)
        logger.info("风险预算: %s 消耗 1 点 (%d/%d)", tool_name, state["spent"], limit)
        return True


def reset_budget(tenant_id: str = "default") -> dict:
    """手动重置指定租户的当日预算（清零已用点数）。"""
    with _lock:
        state = {"date": _today(), "spent": 0}
        _write_state(state, tenant_id)
    logger.info("风险预算已手动重置 (tenant=%s)", tenant_id)
    return get_budget_status(tenant_id)


def _write_state(state: dict, tenant_id: str = "default") -> None:
    path = _get_path(tenant_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
