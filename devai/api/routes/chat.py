"""Chat API — SSE 流式对话。

核心对话端点，支持 Server-Sent Events 流式输出。
每个 chunk 以 ``data: {...}\n\n`` 格式推送，前端使用 EventSource API 消费。

Event 类型:
- ``text``: 文本内容块
- ``tool_call``: 工具调用开始
- ``tool_result``: 工具调用结果
- ``error``: 错误信息
- ``done``: 对话完成（包含 conversation_id）
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any, AsyncIterator, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from devai.api.deps import get_agent_pool, get_current_user, get_session_store
from devai.api.pool import AgentPool, _rag_build
from devai.api.store import APISessionStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["chat"])


# ── Pydantic 模型 ─────────────────────────────────────────────────────────────


class ChatRequest(BaseModel):
    """对话请求。"""

    message: str = Field(
        ...,
        min_length=1,
        max_length=4000,  # 限制消息长度，防止 DoS
        description="用户输入消息",
        pattern=r"^[\s\S]*$",  # 允许任何字符（包括换行）
    )
    conversation_id: Optional[str] = Field(
        None,
        description="已有会话 ID，不传则创建新会话",
        max_length=64,
    )
    model: Optional[str] = Field(
        None,
        description="指定模型（覆盖租户默认值）",
        max_length=100,
        pattern=r"^[a-zA-Z0-9_:/-]*$",  # 防止模型名注入
    )
    stream: bool = Field(True, description="是否使用 SSE 流式输出")

    class Config:
        json_schema_extra = {
            "example": {
                "message": "你好，帮我写一个 Python 函数",
                "conversation_id": None,
                "model": "qwen-plus",
                "stream": True,
            },
        }


class ChatResponse(BaseModel):
    """非流式对话响应（stream=False 时使用）。"""

    conversation_id: str = Field(..., description="会话 ID")
    response: str = Field(..., description="完整响应文本")
    model: str = Field("", description="使用的模型名称")
    tool_calls: list[dict] = Field(default_factory=list, description="工具调用列表")
    usage: Optional[dict] = Field(None, description="Token 使用统计")


class TitleRequest(BaseModel):
    """更新会话标题的请求。"""

    title: str = Field(..., min_length=1, max_length=200, description="新标题")


class SearchRequest(BaseModel):
    """会话搜索请求。"""

    query: str = Field(..., min_length=1, max_length=500, description="搜索关键词")
    limit: int = Field(20, ge=1, le=100, description="最大返回数")


# ── 核心对话端点 ──────────────────────────────────────────────────────────────


@router.post("/", response_model=None, summary="发起对话（SSE 流式）")
async def chat(
    request: ChatRequest,
    user: dict = Depends(get_current_user),
):
    """发起对话 — 默认使用 SSE 流式返回。

    请求体:
    - **message**: 用户输入消息（必填）
    - **conversation_id**: 已有会话 ID（可选，不传则创建新会话）
    - **model**: 指定模型（可选，覆盖默认值）
    - **stream**: 是否流式输出（默认 true）

    响应（SSE 流）:
    ```
    data: {"type":"text","content":"你好！..."}
    data: {"type":"tool_call","name":"read","input":{...}}
    data: {"type":"text","content":"..."}
    data: {"type":"done","conversation_id":"abc123"}
    ```

    响应（非流式）:
    ```json
    {
        "conversation_id": "abc123",
        "response": "完整响应文本",
        "model": "deepseek:deepseek-chat",
        "tool_calls": [],
        "usage": null
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    user_id: str = user["user_id"]
    pool: AgentPool = get_agent_pool()
    store: APISessionStore = get_session_store()

    # 已有会话：校验归属（防止跨租户写入）
    conv_id = request.conversation_id
    if conv_id:
        existing = store.get_conversation(conv_id)
        if not existing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="会话不存在",
            )
        conv_tenant = store._extract_tenant_from_conv(existing)
        if conv_tenant and conv_tenant != tenant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="无权访问该会话",
            )

    # 获取或创建会话
    if not conv_id:
        conv_id = store.create_conversation(
            tenant_id=tenant_id,
            user_id=user_id,
            model=request.model or "",
        )

    # 加载多轮上下文（在追加本条消息之前，避免把当前消息算进历史）
    history = _load_history(store, conv_id)

    # 保存用户消息
    msg_id = store.append_message(conv_id, "user", request.message)
    if msg_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="会话不存在",
        )

    # 非流式模式
    if not request.stream:
        return await _chat_sync(
            pool=pool,
            store=store,
            tenant_id=tenant_id,
            user_id=user_id,
            conv_id=conv_id,
            message=request.message,
            history=history,
            model=request.model,
        )

    # 流式模式
    return StreamingResponse(
        _event_stream(
            pool=pool,
            store=store,
            tenant_id=tenant_id,
            user_id=user_id,
            conv_id=conv_id,
            message=request.message,
            history=history,
            model=request.model,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # 禁用 Nginx 缓冲
            "X-Conversation-Id": conv_id,
        },
    )


# 最多回放的历史消息条数（控制上下文长度，兼顾 token 成本）
_MAX_HISTORY_MESSAGES = 20


def _load_history(store: APISessionStore, conv_id: str) -> list[dict[str, str]]:
    """加载会话历史，供模型多轮上下文使用。

    仅保留 ``user`` / ``assistant`` 角色的消息，并按时间升序截取最近
    ``_MAX_HISTORY_MESSAGES`` 条，避免超长会话撑爆上下文窗口。
    """
    if not conv_id:
        return []
    raw = store.get_messages(conv_id)
    history = [
        {"role": m["role"], "content": m["content"]}
        for m in raw
        if m.get("role") in ("user", "assistant") and m.get("content")
    ]
    return history[-_MAX_HISTORY_MESSAGES:]


# ── 内部: 流式事件生成器 ──────────────────────────────────────────────────────


async def _event_stream(
    pool: AgentPool,
    store: APISessionStore,
    tenant_id: str,
    user_id: str,
    conv_id: str,
    message: str,
    history: Optional[list[dict[str, str]]] = None,
    model: Optional[str] = None,
) -> AsyncIterator[str]:
    """SSE 事件流生成器。

    逐个 yield ``data: {...}\n\n`` 格式的 SSE 事件。
    错误通过 ``error`` 类型事件推送，连接不会因异常而断开。
    """
    accumulated: list[str] = []
    tool_calls_log: list[dict] = []  # 本轮工具调用记录

    try:
        # RAG 来源标注
        rag_context, rag_refs = await asyncio.to_thread(_rag_build, message, tenant_id)
        if rag_refs:
            yield _sse_event("rag_ref", {"documents": rag_refs})

        async for item in pool.stream_chat(
            tenant_id=tenant_id,
            user_message=message,
            user_id=user_id,
            conversation_id=conv_id,
            rag_context=rag_context,
            history=history,
            model=model,
        ):
            if not item:
                continue

            # stream_chat 现在 yield dict: {"type": "text"|"tool_call"|"tool_result", ...}
            if isinstance(item, dict):
                item_type = item.get("type", "text")
                if item_type == "text":
                    text = item.get("content", "")
                    if text:
                        accumulated.append(text)
                        yield _sse_event("text", {"content": text})
                elif item_type == "tool_call":
                    tool_calls_log.append(item)
                    yield _sse_event("tool_call", {
                        "name": item.get("name", ""),
                        "input": item.get("input", {}),
                    })
                elif item_type == "tool_result":
                    yield _sse_event("tool_result", {
                        "name": item.get("name", ""),
                        "summary": item.get("summary", ""),
                    })
            elif isinstance(item, str):
                # 兼容旧版纯文本
                accumulated.append(item)
                yield _sse_event("text", {"content": item})

        # 完成：保存助手消息
        full_response = "".join(accumulated)
        if full_response.strip():
            store.append_message(conv_id, "assistant", full_response)

        yield _sse_event("done", {"conversation_id": conv_id})

    except Exception as e:
        logger.error("SSE 流异常 (conv=%s): %s", conv_id, e)
        # 保存部分响应
        partial = "".join(accumulated)
        if partial.strip():
            store.append_message(conv_id, "assistant", partial + f"\n\n[错误: {e}]")
        yield _sse_event("error", {"message": str(e)})


def _sse_event(event_type: str, data: dict[str, Any]) -> str:
    """构建一个 SSE 事件字符串。

    Args:
        event_type: 事件类型。
        data: 事件数据字典。

    Returns:
        ``event: <type>\ndata: <json>\n\n`` 格式的字符串。
    """
    payload = json.dumps({"type": event_type, **data}, ensure_ascii=False)
    return f"data: {payload}\n\n"


# ── 内部: 同步对话 ────────────────────────────────────────────────────────────


async def _chat_sync(
    pool: AgentPool,
    store: APISessionStore,
    tenant_id: str,
    user_id: str,
    conv_id: str,
    message: str,
    history: Optional[list[dict[str, str]]] = None,
    model: Optional[str] = None,
) -> ChatResponse:
    """非流式对话处理。"""
    accumulated: list[str] = []

    try:
        rag_context, _ = await asyncio.to_thread(_rag_build, message, tenant_id)
        async for item in pool.stream_chat(
            tenant_id=tenant_id,
            user_message=message,
            user_id=user_id,
            conversation_id=conv_id,
            rag_context=rag_context,
            history=history,
            model=model,
        ):
            if not item:
                continue
            # stream_chat 现在 yield dict；非流式只收集文本
            if isinstance(item, dict):
                if item.get("type") == "text" and item.get("content"):
                    accumulated.append(item["content"])
            elif isinstance(item, str):
                accumulated.append(item)
    except Exception as e:
        logger.error("同步对话异常 (conv=%s): %s", conv_id, e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"对话处理失败: {e}",
        )

    full_response = "".join(accumulated)
    if full_response.strip():
        store.append_message(conv_id, "assistant", full_response)

    return ChatResponse(
        conversation_id=conv_id,
        response=full_response,
        model=model or "",
    )
