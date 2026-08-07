"""用量统计 API。

暴露后端 SessionDB.get_stats() 的完整数据（token 消耗、按模型/平台分组），
供前端用量统计面板展示。此前这些数据只在 state.py 内部，前端从未读取。
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, Query

from devai.api.deps import get_current_user, get_session_store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/stats", tags=["stats"])


@router.get("/", summary="用量统计（token / 会话 / 模型分布）")
async def get_stats(
    days: int = Query(30, ge=1, le=365, description="统计天数范围"),
    user: dict = Depends(get_current_user),
):
    """返回指定天数内的使用统计。

    - 总会话数 / 活跃会话数 / 总消息数
    - 总 token（input/output/cache）
    - 按平台分组 / 按模型分组的会话数
    """
    tenant_id: str = user["tenant_id"]
    store = get_session_store()

    # 租户隔离：当前租户的统计
    stats = store.get_tenant_stats(tenant_id, days=days)
    stats["tenant_id"] = tenant_id
    stats["days"] = days
    return stats
