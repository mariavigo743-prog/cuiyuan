"""Memories API — 记忆管理。

管理 DevAI 的两级记忆系统：
- ``memory``: Agent 私人笔记（技能、偏好、上下文）
- ``user``: 用户画像（偏好、习惯、个人信息）

所有操作通过 MemoryStore 执行，包含注入扫描保护。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from devai.api.deps import get_current_user
from devai.memory.store import MemoryStore
from devai.utils import get_memories_dir

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/memories", tags=["memories"])


# ── Pydantic 模型 ─────────────────────────────────────────────────────────────


class MemoryEntry(BaseModel):
    """记忆条目。"""

    target: str = Field(..., pattern="^(memory|user)$", description="条目类型: memory 或 user")
    content: str = Field(..., min_length=1, max_length=10_000, description="内容文本")


class MemoryAddRequest(BaseModel):
    """添加记忆请求。"""

    target: str = Field(..., pattern="^(memory|user)$", description="条目类型")
    content: str = Field(..., min_length=1, max_length=10_000, description="内容文本")


class MemoryReplaceRequest(BaseModel):
    """替换记忆请求。"""

    target: str = Field(..., pattern="^(memory|user)$", description="条目类型")
    old_text: str = Field(..., min_length=1, max_length=10_000, description="要替换的原始文本")
    new_text: str = Field(..., min_length=1, max_length=10_000, description="新文本")


class MemoryRemoveRequest(BaseModel):
    """删除记忆请求。"""

    target: str = Field(..., pattern="^(memory|user)$", description="条目类型")
    old_text: str = Field(..., min_length=1, max_length=10_000, description="要删除的文本")


class MemoryBatchRequest(BaseModel):
    """批量操作请求。"""

    target: str = Field(..., pattern="^(memory|user)$", description="条目类型")
    operations: list[dict] = Field(..., min_length=1, max_length=50, description="操作列表")

    class Config:
        json_schema_extra = {
            "example": {
                "target": "memory",
                "operations": [
                    {"op": "add", "content": "用户偏好 Python"},
                    {"op": "replace", "old_text": "旧内容", "new_text": "新内容"},
                    {"op": "remove", "old_text": "要删除的内容"},
                ],
            },
        }


# ── 内部工具函数 ──────────────────────────────────────────────────────────────


def _get_memory_store(tenant_id: str) -> MemoryStore:
    """获取租户的 MemoryStore 实例。

    每个租户有独立的记忆目录: ``<memories_dir>/tenants/<tenant_id>/``

    Args:
        tenant_id: 租户 ID。

    Returns:
        MemoryStore 实例。
    """
    from devai.api.store import APISessionStore

    safe_tenant = APISessionStore._sanitize_tenant_id(tenant_id)
    tenant_memories_dir = get_memories_dir() / "tenants" / safe_tenant
    tenant_memories_dir.mkdir(parents=True, exist_ok=True)

    store = MemoryStore(home_dir=tenant_memories_dir)
    store.load_from_disk()
    return store


# ── 路由 ──────────────────────────────────────────────────────────────────────


@router.get("/", summary="列出记忆条目")
async def list_memories(
    target: Optional[str] = Query(None, pattern="^(memory|user)$", description="过滤类型"),
    user: dict = Depends(get_current_user),
):
    """获取当前租户的所有记忆条目。

    返回 ``memory_entries``（Agent 记忆）和 ``user_entries``（用户画像）。
    可通过 ``target`` 参数过滤。

    响应示例:
    ```json
    {
        "memory": ["用户偏好 Python", "项目使用 FastAPI"],
        "user": ["用户名: Alice", "角色: 后端开发者"],
        "tenant_id": "acme-corp"
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    memory_store = _get_memory_store(tenant_id)

    result: dict = {"tenant_id": tenant_id}

    if target is None or target == "memory":
        result["memory"] = list(memory_store.memory_entries)
    if target is None or target == "user":
        result["user"] = list(memory_store.user_entries)

    # 统计
    result["memory_count"] = len(memory_store.memory_entries)
    result["user_count"] = len(memory_store.user_entries)

    return result


@router.post("/", summary="添加记忆条目")
async def add_memory(
    body: MemoryAddRequest,
    user: dict = Depends(get_current_user),
):
    """向指定存储添加一条新笔记。

    自动扫描潜在的提示注入模式，危险内容将被拒绝写入。

    请求体:
    ```json
    {
        "target": "memory",
        "content": "用户偏好使用 FastAPI 框架"
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    memory_store = _get_memory_store(tenant_id)

    try:
        result_msg = memory_store.add(body.target, body.content)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    # 检查是否为错误响应
    if result_msg.startswith("Error:"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result_msg)

    # 持久化
    memory_store.save_to_disk()

    logger.info("用户 %s 在租户 %s 添加了 %s 记忆", user["user_id"], tenant_id, body.target)
    return {"success": True, "message": result_msg, "target": body.target}


@router.put("/", summary="替换记忆条目")
async def replace_memory(
    body: MemoryReplaceRequest,
    user: dict = Depends(get_current_user),
):
    """替换指定存储中的某条完整笔记。

    需要提供 old_text 以及完全匹配的所有文本（精确匹配）。
    新文本也会经过注入扫描。

    请求体:
    ```json
    {
        "target": "memory",
        "old_text": "用户偏好 Python",
        "new_text": "用户偏好 Python 3.11+"
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    memory_store = _get_memory_store(tenant_id)

    try:
        result_msg = memory_store.replace(body.target, body.old_text, body.new_text)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    if result_msg.startswith("Error:"):
        if "未找到" in result_msg:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=result_msg)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result_msg)

    memory_store.save_to_disk()

    logger.info("用户 %s 替换了租户 %s 的 %s 记忆", user["user_id"], tenant_id, body.target)
    return {"success": True, "message": result_msg, "target": body.target}


@router.delete("/", summary="删除记忆条目")
async def remove_memory(
    body: MemoryRemoveRequest,
    user: dict = Depends(get_current_user),
):
    """从指定存储中删除某条完整笔记。

    需要提供完全匹配的条目文本（精确匹配）。

    请求体:
    ```json
    {
        "target": "memory",
        "old_text": "用户偏好 Python"
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    memory_store = _get_memory_store(tenant_id)

    try:
        result_msg = memory_store.remove(body.target, body.old_text)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    if result_msg.startswith("Error:"):
        if "未找到" in result_msg:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=result_msg)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result_msg)

    memory_store.save_to_disk()

    logger.info("用户 %s 从租户 %s 删除了 %s 记忆", user["user_id"], tenant_id, body.target)
    return {"success": True, "message": result_msg, "target": body.target}


@router.post("/batch", summary="批量操作记忆")
async def batch_memory(
    body: MemoryBatchRequest,
    user: dict = Depends(get_current_user),
):
    """批量执行记忆操作，all-or-nothing 语义。

    所有操作要么全部成功，要么全部回滚（不写磁盘）。

    请求体:
    ```json
    {
        "target": "memory",
        "operations": [
            {"op": "add", "content": "新记忆 1"},
            {"op": "replace", "old_text": "旧记忆", "new_text": "新记忆"},
            {"op": "remove", "old_text": "要删除的记忆"}
        ]
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    memory_store = _get_memory_store(tenant_id)

    if not body.operations:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="operations 不能为空",
        )

    try:
        result_msg = memory_store.apply_batch(body.target, body.operations)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    if result_msg.startswith("Error:"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result_msg)

    memory_store.save_to_disk()

    logger.info(
        "用户 %s 在租户 %s 批量操作了 %d 条 %s 记忆",
        user["user_id"], tenant_id, len(body.operations), body.target,
    )
    return {
        "success": True,
        "message": result_msg,
        "target": body.target,
        "operations_count": len(body.operations),
    }
