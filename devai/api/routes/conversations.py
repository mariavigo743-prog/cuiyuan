"""Conversations API — 会话 CRUD。

提供完整的多租户会话管理：
- 列出/获取/删除会话
- 获取会话消息历史
- 会话搜索（FTS5 全文搜索）
- 会话标题更新
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from devai.api.deps import get_current_user, get_session_store
from devai.api.store import APISessionStore
from devai.api.routes.chat import SearchRequest, TitleRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/conversations", tags=["conversations"])


# ── 列表 ──────────────────────────────────────────────────────────────────────


@router.get("/", summary="列出当前租户的所有会话")
async def list_conversations(
    limit: int = Query(50, ge=1, le=200, description="最大返回会话数"),
    user: dict = Depends(get_current_user),
):
    """获取当前租户的会话列表，按创建时间降序排列。

    每个会话包含:
    - id, title, model, provider
    - started_at, ended_at
    - input_tokens, output_tokens
    - source_platform
    - message_count (消息数)
    """
    tenant_id: str = user["tenant_id"]
    user_id: str = user["user_id"]
    store: APISessionStore = get_session_store()

    # 只返回当前用户自己的会话，避免多用户互相看到对方数据
    conversations = store.list_conversations(tenant_id, limit=limit, user_id=user_id)
    return {
        "conversations": conversations,
        "total": len(conversations),
        "tenant_id": tenant_id,
    }


# ── 详情 ──────────────────────────────────────────────────────────────────────


@router.get("/{conversation_id}", summary="获取会话详情（含消息历史）")
async def get_conversation(
    conversation_id: str,
    include_messages: bool = Query(True, description="是否包含消息历史"),
    message_limit: Optional[int] = Query(None, ge=0, description="消息数量限制"),
    user: dict = Depends(get_current_user),
):
    """获取指定会话的详情。

    包含:
    - 会话元数据 (标题、模型、创建时间等)
    - 消息历史列表（按时间升序）

    仅当会话属于当前租户时才能访问。
    """
    store: APISessionStore = get_session_store()

    conv = store.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="会话不存在",
        )

    # 租户隔离检查
    conv_tenant = store._extract_tenant_from_conv(conv)
    if conv_tenant and conv_tenant != user["tenant_id"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权访问该会话",
        )

    if include_messages:
        messages = store.get_messages(conversation_id, limit=message_limit)
        conv["messages"] = messages
        conv["message_count"] = len(messages)

    return conv


# ── 获取消息 ──────────────────────────────────────────────────────────────────


@router.get("/{conversation_id}/messages", summary="获取会话消息列表")
async def get_messages(
    conversation_id: str,
    limit: Optional[int] = Query(None, ge=1, le=1000, description="最大消息数"),
    offset: int = Query(0, ge=0, description="跳过的消息数"),
    user: dict = Depends(get_current_user),
):
    """获取指定会话的消息历史。

    消息按创建时间升序排列（先发先出）。
    """
    store: APISessionStore = get_session_store()

    conv = store.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="会话不存在",
        )

    # 租户隔离检查
    conv_tenant = store._extract_tenant_from_conv(conv)
    if conv_tenant and conv_tenant != user["tenant_id"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权访问该会话",
        )

    messages = store.get_messages(conversation_id, limit=limit, offset=offset)
    return {
        "messages": messages,
        "total": len(messages),
        "conversation_id": conversation_id,
    }


# ── 更新标题 ──────────────────────────────────────────────────────────────────


@router.patch("/{conversation_id}/title", summary="更新会话标题")
async def update_title(
    conversation_id: str,
    body: TitleRequest,
    user: dict = Depends(get_current_user),
):
    """更新会话标题。

    标题用于在 UI 中快速识别会话内容。
    """
    store: APISessionStore = get_session_store()

    conv = store.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="会话不存在",
        )

    # 租户隔离检查
    conv_tenant = store._extract_tenant_from_conv(conv)
    if conv_tenant and conv_tenant != user["tenant_id"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权修改该会话",
        )

    success = store.update_title(conversation_id, body.title)
    return {
        "success": success,
        "conversation_id": conversation_id,
        "title": body.title,
    }


# ── 删除 ──────────────────────────────────────────────────────────────────────


@router.delete("/{conversation_id}", summary="删除会话")
async def delete_conversation(
    conversation_id: str,
    user: dict = Depends(get_current_user),
):
    """删除指定会话及所有关联消息。

    删除是软删除：会话结束时间被设置，消息被移除，但会话记录保留用于审计。
    """
    store: APISessionStore = get_session_store()

    conv = store.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="会话不存在",
        )

    # 租户隔离检查
    conv_tenant = store._extract_tenant_from_conv(conv)
    if conv_tenant and conv_tenant != user["tenant_id"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权删除该会话",
        )

    if store.delete_conversation(conversation_id):
        logger.info("用户 %s 删除了会话 %s", user["user_id"], conversation_id)
        return {"success": True, "conversation_id": conversation_id}

    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="删除会话失败",
    )


# ── 搜索 ──────────────────────────────────────────────────────────────────────


@router.post("/search", summary="全文搜索会话")
async def search_conversations(
    body: SearchRequest,
    user: dict = Depends(get_current_user),
):
    """在当前租户的所有会话中进行全文搜索（FTS5）。

    搜索会话消息内容，返回匹配的会话列表。
    支持 FTS5 查询语法。
    """
    tenant_id: str = user["tenant_id"]
    store: APISessionStore = get_session_store()

    results = store.search_conversations(tenant_id, body.query, limit=body.limit)
    return {
        "results": results,
        "total": len(results),
        "query": body.query,
        "tenant_id": tenant_id,
    }


@router.post("/{conversation_id}/search", summary="搜索会话内消息")
async def search_messages(
    conversation_id: str,
    body: SearchRequest,
    user: dict = Depends(get_current_user),
):
    """在指定会话内进行全文搜索。

    仅当会话属于当前租户时才能搜索。
    """
    store: APISessionStore = get_session_store()

    conv = store.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="会话不存在",
        )

    conv_tenant = store._extract_tenant_from_conv(conv)
    if conv_tenant and conv_tenant != user["tenant_id"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权访问该会话",
        )

    tenant_id: str = user["tenant_id"]
    results = store.search_messages(
        tenant_id,
        body.query,
        conversation_id=conversation_id,
        limit=body.limit,
    )
    return {
        "results": results,
        "total": len(results),
        "query": body.query,
        "conversation_id": conversation_id,
    }
