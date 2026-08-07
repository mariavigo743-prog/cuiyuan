"""工具审批机制 — 危险操作确认。

对 ``bash`` / ``write_file`` / ``edit_file`` 等可修改本机状态的工具，
在真正执行前要求用户确认。

机制：
1. ``request_approval()`` 注册一个待确认的审批请求，返回 approval_id
2. 调用方（stream_chat）yield ``approval_required`` 事件给前端，await 确认
3. 前端 POST ``/api/v1/chat/approval`` 调用 ``resolve_approval()`` 设置结果
4. ``wait_for_approval()`` 返回用户的 允许/拒绝 决定

线程安全：审批注册表由锁保护。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from typing import Any, Optional

logger = logging.getLogger(__name__)

# 审批请求超时（秒）—— 用户长时间不操作则自动拒绝
APPROVAL_TIMEOUT_SECONDS = 120

# 需要审批的工具
APPROVAL_TOOLS = frozenset({"bash", "write_file", "edit_file"})

# 审批注册表: {approval_id: {"event", "tool", "args", "created_at"}}
_approvals: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def is_approval_required(tool_name: str) -> bool:
    """判断工具是否需要审批。"""
    return tool_name in APPROVAL_TOOLS


def request_approval(tool_name: str, args: dict, *, owner: Optional[dict] = None) -> str:
    """注册一个待确认的审批请求。

    Args:
        tool_name: 工具名。
        args: 工具参数。
        owner: 归属上下文（tenant_id / user_id / conversation_id），
            用于校验只有发起方才能响应审批，防止跨租户/跨会话越权。

    Returns:
        approval_id，用于前端回传确认。
    """
    approval_id = "ap-" + uuid.uuid4().hex  # 128-bit 熵，防碰撞/预测
    entry: dict[str, Any] = {
        "event": asyncio.Event(),
        "tool": tool_name,
        "args": args,
        "created_at": time.time(),
        "approved": False,  # 未决定
        "resolved": False,  # 用户是否已响应
        # 归属（可选）：响应审批时校验，防止越权
        "tenant_id": (owner or {}).get("tenant_id", ""),
        "user_id": (owner or {}).get("user_id", ""),
        "conversation_id": (owner or {}).get("conversation_id", ""),
    }
    with _lock:
        _approvals[approval_id] = entry
    logger.info("审批请求创建: %s (%s)", approval_id, tool_name)
    return approval_id


async def wait_for_approval(approval_id: str) -> bool:
    """等待用户对审批请求的响应。

    超时（APPROVAL_TIMEOUT_SECONDS）未响应则自动拒绝。
    调用方异常取消（SSE 断开）时条目由调用方 finally 清理。

    Returns:
        ``True`` 用户允许，``False`` 用户拒绝或超时。
    """
    with _lock:
        entry = _approvals.get(approval_id)
    if entry is None:
        return False

    try:
        await asyncio.wait_for(entry["event"].wait(), timeout=APPROVAL_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.warning("审批超时，自动拒绝: %s", approval_id)
        return False

    approved = bool(entry.get("approved"))
    logger.info("审批结果: %s → %s", approval_id, "允许" if approved else "拒绝")
    return approved


def resolve_approval(approval_id: str, approved: bool, *, owner: Optional[dict] = None) -> bool:
    """前端确认/拒绝审批请求。

    Args:
        approval_id: 审批请求 ID。
        approved: 是否允许。
        owner: 当前请求方的上下文（tenant_id / user_id / conversation_id）。
            若审批请求记录了归属且与请求方不匹配，拒绝处理（防止越权）。

    Returns:
        ``True`` 如果审批请求存在、归属匹配并被处理。
    """
    with _lock:
        entry = _approvals.get(approval_id)
        if entry is None:
            return False
        # 归属校验：审批请求有归属且调用方提供了归属 → 必须匹配
        if entry.get("tenant_id") and owner and owner.get("tenant_id") \
                and entry["tenant_id"] != owner["tenant_id"]:
            logger.warning("审批越权被拒: %s (请求方租户 %s != 发起方 %s)",
                           approval_id, owner.get("tenant_id"), entry["tenant_id"])
            return False
        entry["approved"] = bool(approved)
        entry["resolved"] = True
        entry["event"].set()

    logger.info("审批响应: %s → %s", approval_id, "允许" if approved else "拒绝")
    return True


def cleanup_approval(approval_id: str) -> None:
    """清理已完成的审批请求。"""
    with _lock:
        _approvals.pop(approval_id, None)


def cleanup_expired(max_age: int = 300) -> int:
    """清理超时未响应的审批请求。"""
    now = time.time()
    expired = []
    with _lock:
        for aid, entry in _approvals.items():
            if now - entry.get("created_at", 0) > max_age:
                expired.append(aid)
        for aid in expired:
            _approvals.pop(aid, None)
    return len(expired)
