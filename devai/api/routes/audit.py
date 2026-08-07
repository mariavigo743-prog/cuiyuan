"""审计 API — 查看 agent 操作留痕。

提供审计日志的查询接口：
- ``GET /api/v1/audit/`` — 分页/过滤查询
- ``GET /api/v1/audit/{id}`` — 单条详情
- ``GET /api/v1/audit/stats`` — 统计
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from devai.api.deps import get_current_user
from devai.audit.log import count_actions, get_action, list_actions

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("/", summary="查询操作审计日志")
async def query_audit(
    tool: Optional[str] = Query(None, description="按工具名过滤"),
    outcome: Optional[str] = Query(None, description="按结果过滤: success/denied/error"),
    limit: int = Query(50, ge=1, le=200, description="最大返回数"),
    offset: int = Query(0, ge=0, description="跳过条数"),
    user: dict = Depends(get_current_user),
):
    """分页查询当前租户的操作审计日志，按时间倒序。"""
    tenant_id: str = user["tenant_id"]
    records = list_actions(
        tenant_id=tenant_id, tool=tool, outcome=outcome, limit=limit, offset=offset,
    )
    total = count_actions(tenant_id=tenant_id)
    return {
        "records": records,
        "total": total,
        "tenant_id": tenant_id,
        "limit": limit,
        "offset": offset,
    }


@router.get("/stats", summary="审计统计")
async def audit_stats(user: dict = Depends(get_current_user)):
    """返回审计日志的统计信息（总数、按结果分布）。"""
    tenant_id: str = user["tenant_id"]
    records = list_actions(tenant_id=tenant_id, limit=500, offset=0)
    total = count_actions(tenant_id=tenant_id)

    outcome_count: dict[str, int] = {}
    tool_count: dict[str, int] = {}
    for r in records:
        o = r.get("outcome", "success")
        outcome_count[o] = outcome_count.get(o, 0) + 1
        t = r.get("tool", "?")
        tool_count[t] = tool_count.get(t, 0) + 1

    return {
        "total": total,
        "sample_count": len(records),
        "by_outcome": outcome_count,
        "top_tools": sorted(tool_count.items(), key=lambda x: x[1], reverse=True)[:10],
    }


@router.get("/{action_id}", summary="审计记录详情")
async def audit_detail(action_id: str, user: dict = Depends(get_current_user)):
    """获取单条审计记录详情（含完整参数与结果）。"""
    rec = get_action(action_id)
    if not rec:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="审计记录不存在")
    if rec.get("tenant_id") != user["tenant_id"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问")
    return rec
