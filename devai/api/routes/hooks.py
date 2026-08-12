"""Hooks API — 钩子管理。

提供钩子的 CRUD 接口，前端可配置：
- ``GET /api/v1/hooks/`` — 列出所有钩子 + 支持的事件/动作
- ``POST /api/v1/hooks/`` — 创建钩子
- ``PATCH /api/v1/hooks/{id}`` — 更新钩子
- ``DELETE /api/v1/hooks/{id}`` — 删除钩子
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from devai.api.deps import get_current_user
from devai.hooks.store import ACTIONS, EVENTS, get_hook_store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/hooks", tags=["hooks"])


# ── Pydantic 模型 ─────────────────────────────────────────────────────────────


class HookCreateRequest(BaseModel):
    """创建钩子请求。"""

    name: str = Field(..., min_length=1, max_length=100, description="钩子名称")
    event: str = Field(..., description=f"触发事件: {list(EVENTS)}")
    action: str = Field(..., description=f"执行动作: {list(ACTIONS)}")
    config: dict[str, Any] = Field(default_factory=dict, description="动作配置（url/command/path 等）")


class HookUpdateRequest(BaseModel):
    """更新钩子请求。"""

    name: Optional[str] = Field(None, min_length=1, max_length=100)
    event: Optional[str] = None
    action: Optional[str] = None
    config: Optional[dict[str, Any]] = None
    enabled: Optional[bool] = None


# ── 路由 ──────────────────────────────────────────────────────────────────────


@router.get("/", summary="列出钩子")
async def list_hooks(user: dict = Depends(get_current_user)):
    """列出当前租户的钩子，以及支持的事件和动作类型。"""
    store = get_hook_store()
    return {
        "hooks": store.list_hooks(tenant_id=user["tenant_id"]),
        "events": list(EVENTS),
        "actions": list(ACTIONS),
        "tenant_id": user["tenant_id"],
    }


@router.post("/", status_code=status.HTTP_201_CREATED, summary="创建钩子")
async def create_hook(body: HookCreateRequest, user: dict = Depends(get_current_user)):
    """创建新钩子（归属当前租户）。"""
    store = get_hook_store()
    try:
        hook = store.create_hook(
            body.name, body.event, body.action, body.config,
            tenant_id=user["tenant_id"],
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    logger.info("用户 %s 创建钩子 %s", user["user_id"], hook["id"])
    return {"success": True, "hook": hook}


@router.patch("/{hook_id}", summary="更新钩子")
async def update_hook(hook_id: str, body: HookUpdateRequest, user: dict = Depends(get_current_user)):
    """更新钩子（部分更新，仅限本租户）。"""
    store = get_hook_store()
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="没有要更新的字段")

    hook = store.update_hook(hook_id, updates, tenant_id=user["tenant_id"])
    if hook is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="钩子不存在")
    logger.info("用户 %s 更新钩子 %s", user["user_id"], hook_id)
    return {"success": True, "hook": hook}


@router.delete("/{hook_id}", summary="删除钩子")
async def delete_hook(hook_id: str, user: dict = Depends(get_current_user)):
    """删除钩子（仅限本租户）。"""
    store = get_hook_store()
    if not store.delete_hook(hook_id, tenant_id=user["tenant_id"]):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="钩子不存在")
    logger.info("用户 %s 删除钩子 %s", user["user_id"], hook_id)
    return {"success": True, "deleted": hook_id}


@router.get("/history", summary="钩子触发历史")
async def list_hook_history(
    limit: int = Query(50, ge=1, le=200),
    user: dict = Depends(get_current_user),
):
    """列出当前租户钩子的触发历史（成功/失败，时间倒序）。"""
    store = get_hook_store()
    return {
        "history": store.list_history(limit=limit, tenant_id=user["tenant_id"]),
        "tenant_id": user["tenant_id"],
    }
