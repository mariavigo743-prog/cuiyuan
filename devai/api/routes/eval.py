"""评估资产 API — 从 trace 沉淀回归用例 + 查看评估集 + LLM judge。

- ``POST /api/v1/eval/collect``   手动触发：扫描 trace 失败案例 → 脱敏 → 入评估集
- ``GET  /api/v1/eval/regression`` 查看评估集回归用例
- ``POST /api/v1/eval/judge``     LLM-as-judge 给失败用例分类 + 修复建议
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends

from devai.api.deps import get_current_user, get_session_store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/eval", tags=["eval"])


@router.post("/collect", summary="从 trace 沉淀评估回归用例")
async def eval_collect(user: dict = Depends(get_current_user)):
    """扫描最近失败 trace → 脱敏 → 写入评估集（活资产闭环）。"""
    from devai.eval import collect_from_traces

    store = get_session_store()
    added = collect_from_traces(store, user["tenant_id"])
    return {"collected": added, "tenant_id": user["tenant_id"]}


@router.get("/regression", summary="评估集回归用例列表")
async def eval_regression(user: dict = Depends(get_current_user)):
    """列出评估集回归用例（脱敏后，供前端/后续评估用）。"""
    from devai.eval import list_regression

    cases = list_regression(limit=100)
    return {"cases": cases, "total": len(cases)}


@router.post("/judge", summary="LLM-as-judge 评估失败用例")
async def eval_judge(user: dict = Depends(get_current_user)):
    """用独立 LLM 对评估集失败用例打分（失败根因分类 + 修复建议）。"""
    from devai.eval import judge_regression, list_regression

    cases = list_regression(limit=20)
    result = judge_regression(cases)
    return result


@router.post("/run-regression", summary="重放评估集算回归通过率")
async def eval_run_regression(user: dict = Depends(get_current_user)):
    """重放评估集用例（Pass^k），算回归通过率——修复是否生效。"""
    from devai.eval import list_regression, run_regression

    cases = list_regression(limit=20)
    result = await run_regression(cases, tenant_id=user["tenant_id"])
    return result
