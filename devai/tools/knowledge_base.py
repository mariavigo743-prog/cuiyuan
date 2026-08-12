"""知识库工具 — RAG 检索增强生成。

支持：
- 添加文档到知识库
- 搜索知识库内容
- 管理知识库文档
"""

from __future__ import annotations

import logging
import os
from typing import Any

from devai.tools.registry import registry, tool_error
from devai.rag.engine import get_rag_engine

logger = logging.getLogger(__name__)


def _check_rag_enabled() -> bool:
    """check_fn：RAG 功能开关（DEVAI_RAG_ENABLED，默认开）。

    关闭时 knowledge_base 不进 schema（模型看不到），运行时也 fail-closed。
    参考 Hermes tools/registry.py 的 check_fn 门控。
    """
    return os.environ.get("DEVAI_RAG_ENABLED", "1").strip().lower() in (
        "1", "true", "yes", "on", "",
    )


def register_knowledge_base_tool() -> None:
    """注册 knowledge_base 工具。"""
    registry.register(
        "knowledge_base",
        "rag",
        {
            "name": "knowledge_base",
            "description": (
                "知识库管理工具。支持添加文档、搜索内容、管理知识库。\n\n"
                "**适用场景：**\n"
                "- 添加技术文档、项目资料到知识库\n"
                "- 搜索知识库中的相关内容\n"
                "- 管理知识库文档列表\n\n"
                "**支持格式：**\n"
                "Markdown (.md), 文本 (.txt), 代码文件 (.py/.js/.ts)\n\n"
                "参数：\n"
                "- `action`: 操作类型\n"
                "- `path`: 文件路径（add 时需要）\n"
                "- `query`: 搜索关键词（search 时需要）\n"
                "- `doc_id`: 文档 ID（remove 时需要）"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型",
                        "enum": ["add", "search", "list", "remove", "stats"],
                    },
                    "path": {
                        "type": "string",
                        "description": "文件路径（add 操作时需要）",
                    },
                    "title": {
                        "type": "string",
                        "description": "文档标题（add 操作时可选）",
                    },
                    "query": {
                        "type": "string",
                        "description": "搜索关键词（search 操作时需要）",
                    },
                    "doc_id": {
                        "type": "string",
                        "description": "文档 ID（remove 操作时需要）",
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "返回结果数量（search 操作时，默认 5）",
                        "default": 5,
                    },
                },
                "required": ["action"],
            },
        },
        handle_knowledge_base,
        check_fn=_check_rag_enabled,
        description="知识库管理与检索",
    )


def handle_knowledge_base(args: dict, agent: Any = None) -> str:
    """操作知识库。

    Args:
        args: 工具参数字典。
        agent: Agent 实例（未使用）。

    Returns:
        操作结果字符串。
    """
    engine = get_rag_engine()
    action = args.get("action", "").lower()

    if action == "add":
        path = args.get("path", "")
        title = args.get("title", "")

        if not path:
            return tool_error("add 操作需要 path 参数（文件路径）")

        result = engine.add_document(path, title if title else None)

        if result.get("success"):
            return (
                f"✅ **文档已添加**\n\n"
                f"**标题**: {result.get('title')}\n"
                f"**ID**: {result.get('doc_id')}\n"
                f"**分块数**: {result.get('chunks')}\n"
                f"**消息**: {result.get('message')}"
            )
        else:
            return tool_error(result.get("error", "添加失败"))

    elif action == "search":
        query = args.get("query", "")
        top_k = args.get("top_k", 5)

        if not query:
            return tool_error("search 操作需要 query 参数（搜索关键词）")

        return engine.search_enhanced(query, top_k)

    elif action == "list":
        docs = engine.list_documents()

        if not docs:
            return "📚 知识库为空\n\n使用 `knowledge_base(action='add', path='...')` 添加文档"

        lines = ["📚 **知识库文档列表**\n"]
        for doc in docs:
            lines.append(f"• **{doc['title']}**")
            lines.append(f"  - ID: `{doc['id']}`")
            lines.append(f"  - 分块：{doc['chunks']} | 更新于：{doc['updated_at'][:10]}")
            lines.append("")

        return "\n".join(lines)

    elif action == "remove":
        doc_id = args.get("doc_id", "")

        if not doc_id:
            return tool_error("remove 操作需要 doc_id 参数")

        result = engine.remove_document(doc_id)

        if result.get("success"):
            return f"✅ **文档已移除**\n\n标题：{result.get('title')}"
        else:
            return tool_error(result.get("error", "移除失败"))

    elif action == "stats":
        stats = engine.get_stats()

        return (
            f"📚 **知识库统计**\n\n"
            f"**文档数**: {stats['document_count']}\n"
            f"**总分块**: {stats['total_chunks']}\n"
            f"**总大小**: {stats['total_size_kb']} KB\n"
            f"**存储位置**: {stats['kb_dir']}"
        )

    else:
        return tool_error(f"未知操作：{action}，支持 add/search/list/remove/stats")


# ── 自动注册 ──────────────────────────────────────────────

register_knowledge_base_tool()
logger.debug("knowledge_base 工具已注册")
