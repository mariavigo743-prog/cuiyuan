"""守护 API — 事件驱动守护规则管理。

- ``GET /api/v1/guardian/`` — 规则列表 + 状态
- ``POST /api/v1/guardian/`` — 创建规则
- ``PATCH /api/v1/guardian/{id}`` — 更新规则
- ``DELETE /api/v1/guardian/{id}`` — 删除规则
- ``POST /api/v1/guardian/{id}/check`` — 手动立即检查
- ``GET /api/v1/guardian/alerts`` — 触发历史
- ``GET /api/v1/guardian/check-types`` — 支持的检查类型
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from devai.api.deps import get_current_user
from devai.guardian.engine import get_guardian, list_check_types

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/guardian", tags=["guardian"])


# ── Pydantic 模型 ─────────────────────────────────────────────────────────────


class GuardianCreateRequest(BaseModel):
    """创建守护规则请求。"""

    name: str = Field(..., min_length=1, max_length=100, description="规则名")
    check_type: str = Field(..., description="检查类型: disk/process/url_health/keyword_web/port/cert_expiry")
    params: dict[str, Any] = Field(default_factory=dict, description="检查参数")
    action: str = Field("hook", description="触发动作: hook（触发钩子）/ log")
    cooldown_minutes: int = Field(30, ge=0, le=1440, description="冷却时间（分钟）")
    window_start: str = Field("", description="可选检查时段开始（HH:MM，如 09:00）")
    window_end: str = Field("", description="可选检查时段结束（HH:MM，如 18:00）")


class GuardianUpdateRequest(BaseModel):
    """更新守护规则请求。"""

    name: Optional[str] = Field(None, min_length=1, max_length=100)
    check_type: Optional[str] = None
    params: Optional[dict[str, Any]] = None
    enabled: Optional[bool] = None
    action: Optional[str] = None
    cooldown_minutes: Optional[int] = Field(None, ge=0, le=1440)
    window_start: Optional[str] = None
    window_end: Optional[str] = None


# ── 路由 ──────────────────────────────────────────────────────────────────────


@router.get("/", summary="守护规则列表")
async def list_rules(user: dict = Depends(get_current_user)):
    """列出当前租户的守护规则 + 监控状态。"""
    engine = get_guardian()
    return {
        "rules": engine.list_rules(tenant_id=user["tenant_id"]),
        "status": engine.get_status(),
        "tenant_id": user["tenant_id"],
    }


@router.post("/", status_code=status.HTTP_201_CREATED, summary="创建守护规则")
async def create_rule(body: GuardianCreateRequest, user: dict = Depends(get_current_user)):
    """创建一条事件驱动守护规则（归属当前租户）。"""
    engine = get_guardian()
    try:
        rule = engine.create_rule(
            body.name, body.check_type, body.params,
            action=body.action, cooldown_minutes=body.cooldown_minutes,
            tenant_id=user["tenant_id"],
            window_start=body.window_start, window_end=body.window_end,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    logger.info("用户 %s 创建守护规则 %s", user["user_id"], rule["id"])
    return {"success": True, "rule": rule}


@router.patch("/{rule_id}", summary="更新守护规则")
async def update_rule(rule_id: str, body: GuardianUpdateRequest, user: dict = Depends(get_current_user)):
    """部分更新守护规则（仅限本租户）。"""
    engine = get_guardian()
    updates = body.model_dump(exclude_none=True)
    try:
        rule = engine.update_rule(rule_id, updates, tenant_id=user["tenant_id"])
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    if rule is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="规则不存在")
    logger.info("用户 %s 更新守护规则 %s", user["user_id"], rule_id)
    return {"success": True, "rule": rule}


@router.delete("/{rule_id}", summary="删除守护规则")
async def delete_rule(rule_id: str, user: dict = Depends(get_current_user)):
    """删除守护规则（仅限本租户）。"""
    engine = get_guardian()
    if not engine.delete_rule(rule_id, tenant_id=user["tenant_id"]):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="规则不存在")
    logger.info("用户 %s 删除守护规则 %s", user["user_id"], rule_id)
    return {"success": True, "deleted": rule_id}


@router.post("/{rule_id}/check", summary="手动检查守护规则")
async def manual_check(rule_id: str, user: dict = Depends(get_current_user)):
    """立即手动检查一条规则（忽略冷却时间）。"""
    engine = get_guardian()
    result = engine.run_check(rule_id, tenant_id=user["tenant_id"])
    if not result.get("success"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=result.get("error", "规则不存在"))
    logger.info("用户 %s 手动检查守护规则 %s: %s", user["user_id"], rule_id, result.get("message", ""))
    return result


@router.get("/alerts", summary="守护触发历史")
async def list_alerts(
    limit: int = Query(50, ge=1, le=200),
    user: dict = Depends(get_current_user),
):
    """列出当前租户守护触发的告警历史（时间倒序）。"""
    engine = get_guardian()
    return {"alerts": engine.list_alerts(limit=limit, tenant_id=user["tenant_id"]), "tenant_id": user["tenant_id"]}


@router.get("/check-types", summary="支持的检查类型")
async def check_types(user: dict = Depends(get_current_user)):
    """列出守护引擎支持的所有检查类型及参数说明。"""
    return {"check_types": list_check_types(), "tenant_id": user["tenant_id"]}


@router.get("/unread", summary="最近的守护告警（前端轮询新告警用）")
async def unread_alerts(
    since_minutes: int = Query(5, ge=1, le=1440),
    user: dict = Depends(get_current_user),
):
    """返回最近 ``since_minutes`` 分钟内触发的告警。

    前端定时轮询此接口，发现新告警即主动推送桌面/浏览器通知——
    解决"守护在后台触发但用户不开面板看不到"的问题。
    """
    engine = get_guardian()
    recent = engine.list_alerts(limit=20, tenant_id=user["tenant_id"])
    # 过滤最近 N 分钟内（告警按 ts 倒序，找到边界即可）
    from datetime import datetime, timezone, timedelta

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=since_minutes)
    fresh = []
    for a in recent:
        try:
            ts = datetime.fromisoformat(a.get("ts", "").replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        if ts >= cutoff:
            fresh.append(a)
    return {"alerts": fresh, "tenant_id": user["tenant_id"]}
