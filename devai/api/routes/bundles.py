"""Bundles API — 技能分组管理。

提供技能 bundle 的 CRUD 接口：
- ``GET /api/v1/bundles/`` — 列出所有 bundle（含技能详情）
- ``POST /api/v1/bundles/`` — 创建 bundle
- ``PATCH /api/v1/bundles/{name}`` — 更新 bundle
- ``DELETE /api/v1/bundles/{name}`` — 删除 bundle
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from devai.api.deps import get_current_user
from devai.skills.bundles import get_bundle_store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/bundles", tags=["bundles"])


# ── Pydantic 模型 ─────────────────────────────────────────────────────────────


class BundleCreateRequest(BaseModel):
    """创建 bundle 请求。"""

    name: str = Field(..., min_length=1, max_length=64, description="bundle 名称")
    description: str = Field("", max_length=200, description="描述")
    skills: list[str] = Field(..., min_length=1, max_length=20, description="技能名列表")
    enabled: bool = Field(True, description="是否启用")


class BundleUpdateRequest(BaseModel):
    """更新 bundle 请求。"""

    description: Optional[str] = Field(None, max_length=200)
    skills: Optional[list[str]] = Field(None, min_length=1, max_length=20)
    enabled: Optional[bool] = None


# ── 路由 ──────────────────────────────────────────────────────────────────────


@router.get("/", summary="列出技能 bundles")
async def list_bundles(user: dict = Depends(get_current_user)):
    """列出所有技能 bundle，并附带每个 bundle 的技能详情。"""
    store = get_bundle_store()
    bundles = store.list_bundles()
    return {
        "bundles": bundles,
        "total": len(bundles),
        "tenant_id": user["tenant_id"],
    }


@router.post("/", status_code=status.HTTP_201_CREATED, summary="创建 bundle")
async def create_bundle(body: BundleCreateRequest, user: dict = Depends(get_current_user)):
    """创建新技能 bundle。"""
    store = get_bundle_store()
    try:
        bundle = store.create_bundle(
            body.name, body.description, body.skills, enabled=body.enabled,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    logger.info("用户 %s 创建 bundle %s", user["user_id"], bundle["name"])
    return {"success": True, "bundle": bundle}


@router.patch("/{name}", summary="更新 bundle")
async def update_bundle(name: str, body: BundleUpdateRequest, user: dict = Depends(get_current_user)):
    """更新技能 bundle。"""
    store = get_bundle_store()
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="没有要更新的字段")

    bundle = store.update_bundle(name, updates)
    if bundle is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="bundle 不存在")
    logger.info("用户 %s 更新 bundle %s", user["user_id"], name)
    return {"success": True, "bundle": bundle}


@router.delete("/{name}", summary="删除 bundle")
async def delete_bundle(name: str, user: dict = Depends(get_current_user)):
    """删除技能 bundle（不删除技能本身）。"""
    store = get_bundle_store()
    if not store.delete_bundle(name):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="bundle 不存在")
    logger.info("用户 %s 删除 bundle %s", user["user_id"], name)
    return {"success": True, "deleted": name}
