"""会话搜索工具 — 跨会话记忆检索。

参考 Hermes tools/session_search_tool.py。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from devai.tools.registry import registry, tool_error
from devai.state import SessionDB
from devai.utils import get_data_dir

logger = logging.getLogger(__name__)

_db: Optional[SessionDB] = None


def _get_db() -> SessionDB:
    """获取/初始化全局 SessionDB 实例。"""
    global _db
    if _db is None:
        db_path = get_data_dir() / "sessions.db"
        _db = SessionDB(db_path)
        logger.debug("SessionDB 已初始化: %s", db_path)
    return _db


def set_session_db(db: SessionDB) -> None:
    """注入自定义 SessionDB 实例（用于测试或自定义路径）。

    应在应用启动时调用，早于任何搜索请求::

        from devai.state import SessionDB
        from devai.tools.search_tools import set_session_db

        db = SessionDB(Path("~/.devai/data/sessions.db"))
        set_session_db(db)
    """
    global _db
    _db = db
    logger.debug("SessionDB 已注入到 search_tools")


def register_session_search_tool() -> None:
    """注册 session_search 工具。"""
    registry.register(
        "session_search",
        "core",
        {
            "name": "session_search",
            "description": (
                "搜索历史会话内容。支持全文关键字搜索，返回匹配的会话和消息片段。\n\n"
                "可用于：\n"
                "- 回忆之前的讨论内容\n"
                "- 查找特定主题的历史对话\n"
                "- 在某个会话中搜索具体信息\n\n"
                "搜索结果按相关性排序，限制返回数量以控制上下文长度。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "搜索关键词。支持 FTS5 查询语法（短语用双引号包裹，AND/OR 连接）。",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最大返回数（默认 20，最大 50）",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "限定搜索特定会话（可选）。提供此参数时仅在指定会话内搜索。",
                    },
                },
                "required": ["query"],
            },
        },
        handle_session_search,
        description="搜索历史会话内容（全文检索）",
    )


def handle_session_search(args: dict, agent: Any = None) -> dict:
    """搜索会话——按关键词全文检索历史消息。

    Args:
        args: 工具参数字典。
            - query (str): 搜索关键词，必填。
            - limit (int): 最大返回数，默认 20。
            - session_id (str, optional): 限定搜索特定会话。
        agent: Agent 实例引用（可选，预留扩展）。

    Returns:
        {
            "success": bool,
            "query": str,
            "results": list[dict],
            "total": int,
            "searched_in": str  # "all_sessions" 或 session_id
        }
    """
    query = args.get("query", "")
    if not query or not query.strip():
        return tool_error("query 为必填项")

    limit = args.get("limit", 20)
    # 安全上限
    if not isinstance(limit, int) or limit < 1:
        limit = 20
    limit = min(limit, 50)

    session_id = args.get("session_id")

    try:
        db = _get_db()
    except Exception as e:
        logger.error("无法初始化 SessionDB: %s", e)
        return tool_error(f"搜索不可用：数据库初始化失败 ({e})")

    try:
        if session_id:
            results = db.search_messages(query, session_id=session_id, limit=limit)
            searched_in = session_id
        else:
            results = db.search_sessions(query, limit=limit)
            searched_in = "all_sessions"

        # 格式化结果为更友好的结构
        formatted: list[dict] = []
        for row in results:
            entry: dict[str, Any] = {
                "session_id": row.get("session_id", ""),
                "content": _truncate_content(row.get("content", ""), 500),
                "role": row.get("role", ""),
                "created_at": row.get("created_at", ""),
            }
            # 对 search_sessions 结果，包含会话级别信息
            if "title" in row:
                entry["title"] = row.get("title", "")
                entry["source_platform"] = row.get("source_platform", "")
                entry["message_count"] = row.get("message_count", 0)
            # 对 search_messages 结果，包含相关性排名
            if "rank" in row:
                entry["rank"] = row["rank"]

            formatted.append(entry)

        return {
            "success": True,
            "query": query.strip(),
            "results": formatted,
            "total": len(formatted),
            "searched_in": searched_in,
        }

    except Exception as e:
        logger.exception("会话搜索失败 (query=%r)", query)
        return tool_error(f"搜索失败: {e}")


def _truncate_content(content: str, max_chars: int) -> str:
    """截断内容到指定长度，末尾添加省略标记。

    Args:
        content: 原始文本。
        max_chars: 最大字符数。

    Returns:
        截断后的文本。若无需截断返回原文。
    """
    if len(content) <= max_chars:
        return content
    return content[:max_chars] + "…"  # …


# ── 自动注册 ──────────────────────────────────────────────

register_session_search_tool()
logger.debug("session_search 工具已注册")
