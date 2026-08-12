"""可观测性追踪 API — 前端"追踪"面板的数据源。

trace = 一次 Agent 任务执行（LLM/工具/RAG 调用组成 span 树）。

- ``GET  /api/v1/traces/``         trace 列表（含成本/耗时/状态，倒序）
- ``GET  /api/v1/traces/stats``    聚合统计（成功率/总成本/高成本 top/工具成功率）
- ``GET  /api/v1/traces/{id}``     trace 详情 + spans 数组（前端组树）

存储：每租户 sessions.db 的 traces / trace_spans 表（state.SessionDB 方法）。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query

from devai.api.deps import get_current_user, get_session_store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/traces", tags=["traces"])


def _db(tenant_id: str):
    return get_session_store()._get_db(tenant_id or "default")


@router.get("/", summary="trace 列表")
async def list_traces(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status: str = Query("", description="过滤状态 success/error/truncated"),
    conversation_id: str = Query("", description="按会话过滤"),
    user: dict = Depends(get_current_user),
):
    """最近 trace（含 est_cost/duration_ms/status，倒序）。"""
    try:
        rows = _db(user["tenant_id"]).list_traces(
            tenant_id=user["tenant_id"],
            limit=limit,
            offset=offset,
            status=status,
            conversation_id=conversation_id,
        )
    except Exception as e:
        logger.exception("查询 trace 列表失败 (tenant=%s)", user["tenant_id"])
        raise HTTPException(status_code=500, detail=f"查询 trace 失败: {e}")
    return {"traces": rows, "total": len(rows), "tenant_id": user["tenant_id"]}


@router.get("/stats", summary="trace 聚合统计")
async def traces_stats(user: dict = Depends(get_current_user)):
    """聚合：总数/成功率/总成本/高成本 top/工具成功率/按 kind 平均耗时。"""
    try:
        return _db(user["tenant_id"]).trace_stats(tenant_id=user["tenant_id"])
    except Exception as e:
        logger.exception("trace 统计失败 (tenant=%s)", user["tenant_id"])
        raise HTTPException(status_code=500, detail=f"trace 统计失败: {e}")


@router.get("/{trace_id}", summary="trace 详情 + spans 树")
async def trace_detail(trace_id: str, user: dict = Depends(get_current_user)):
    """单条 trace 详情 + 全部 spans（前端按 parent_span_id 组树）。"""
    db = _db(user["tenant_id"])
    trace = db.get_trace(trace_id)
    if trace is None:
        raise HTTPException(status_code=404, detail="trace 不存在")
    # 租户隔离：只允许访问本租户的 trace
    if trace.get("tenant_id") and trace["tenant_id"] != user["tenant_id"]:
        raise HTTPException(status_code=403, detail="无权访问该 trace")
    spans = db.get_spans(trace_id)
    return {"trace": trace, "spans": spans}
