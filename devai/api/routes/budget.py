"""风险预算 API — 查看/重置 agent 的行动额度。

- ``GET /api/v1/budget/`` — 预算状态（已用/上限/剩余/是否透支）
- ``POST /api/v1/budget/reset`` — 重置当日预算
- ``GET /api/v1/budget/tools`` — 工具风险分级表
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends

from devai.api.deps import get_current_user
from devai.tools.risk import (
    HIGH_RISK_TOOLS,
    LOW_RISK_TOOLS,
    get_budget_status,
    reset_budget,
    tool_risk_level,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/budget", tags=["budget"])


@router.get("/", summary="风险预算状态")
async def budget_status(user: dict = Depends(get_current_user)):
    """返回当前租户的风险预算状态。"""
    status = get_budget_status(tenant_id=user["tenant_id"])
    return status


@router.post("/reset", summary="重置当日风险预算")
async def budget_reset(user: dict = Depends(get_current_user)):
    """重置当前租户当日已消耗的预算点数。"""
    status = reset_budget(tenant_id=user["tenant_id"])
    logger.info("用户 %s 重置风险预算", user["user_id"])
    return {"success": True, "budget": status}


@router.get("/tools", summary="工具风险分级")
async def budget_tools(user: dict = Depends(get_current_user)):
    """返回所有工具的风险等级分类。"""
    return {
        "low": sorted(LOW_RISK_TOOLS),
        "high": sorted(HIGH_RISK_TOOLS),
        # medium = 其余工具
        "medium": sorted({
            "browser", "clipboard", "cronjob", "delegate_task",
            "screenshot", "send_message",
        }),
        "tenant_id": user["tenant_id"],
    }
