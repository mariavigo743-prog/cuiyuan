"""知识库 API 路由 — RAG 检索增强生成。"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from devai.api.deps import get_current_user
from devai.rag.engine import get_rag_engine

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


@router.get("/", summary="获取知识库文档列表")
async def list_knowledge(
    user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    """获取当前租户知识库的所有文档列表。"""
    engine = get_rag_engine(user["tenant_id"])
    return {"documents": engine.list_documents()}


class KnowledgeRequest(BaseModel):
    """知识库请求。"""
    action: str = Field(..., description="操作类型：add/search/list/remove/stats/add_content")
    path: str | None = Field(None, description="文件路径（add 时需要）")
    title: str | None = Field(None, description="文档标题（add/add_content 时可选）")
    content: str | None = Field(None, description="文本内容（add_content 时需要）")
    query: str | None = Field(None, description="搜索关键词（search 时需要）")
    doc_id: str | None = Field(None, description="文档 ID（remove 时需要）")
    top_k: int = Field(5, ge=1, le=20, description="返回结果数量")


@router.post("/", summary="知识库操作")
async def knowledge_base(
    request: KnowledgeRequest,
    user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    """执行知识库操作。

    支持的操作：
    - add: 添加文档到知识库（本地路径）
    - add_content: 添加文本内容到知识库（前端上传/粘贴）
    - search: 搜索知识库内容
    - list: 列出所有文档
    - remove: 删除文档
    - stats: 获取统计信息
    """
    engine = get_rag_engine(user["tenant_id"])
    args = request.model_dump()

    action = args.pop("action", "").lower()

    if action == "add":
        path = args.get("path", "")
        title = args.get("title", "")

        if not path:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="add 操作需要 path 参数（文件路径）"
            )

        result = engine.add_document(path, title if title else None)

        if result.get("success"):
            return result
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=result.get("error", "添加失败")
            )

    elif action == "add_content":
        content = args.get("content", "")
        title = args.get("title", "")

        if not content:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="add_content 操作需要 content 参数（文本内容）"
            )

        result = engine.add_text(content, title)

        if result.get("success"):
            return result
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=result.get("error", "添加失败")
            )

    elif action == "search":
        query = args.get("query", "")
        top_k = args.get("top_k", 5)

        if not query:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="search 操作需要 query 参数（搜索关键词）"
            )

        return {"result": engine.search_enhanced(query, top_k)}

    elif action == "list":
        docs = engine.list_documents()
        return {"documents": docs}

    elif action == "remove":
        doc_id = args.get("doc_id", "")

        if not doc_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="remove 操作需要 doc_id 参数"
            )

        result = engine.remove_document(doc_id)

        if result.get("success"):
            return result
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=result.get("error", "删除失败")
            )

    elif action == "stats":
        return {"stats": engine.get_stats()}

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"未知操作：{action}，支持 add/add_content/search/list/remove/stats"
        )
