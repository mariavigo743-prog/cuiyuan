"""Cron API — 定时任务管理。

提供定时任务的完整 CRUD + 输出查看：
- 基于 cron 表达式或固定间隔的调度
- 任务输出查看和历史清理
- 调度器状态监控
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from devai.api.deps import get_current_user
from devai.cron.jobs import CronJobStore
from devai.cron.scheduler import get_scheduler
from devai.utils import get_cron_dir

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/cron", tags=["cron"])


# ── Pydantic 模型 ─────────────────────────────────────────────────────────────


class CronSchedule(BaseModel):
    """调度配置。

    支持三种模式:
    - cron: 标准 5 字段 cron 表达式（分 时 日 月 星期）
    - interval: 秒数 或 "30m"/"2h"/"1d"（支持每隔 N 天）
    - oneshot: ISO 时间戳 或 相对时长 "30m"/"2h"/"1d"（一次性，跑完自动停用）
    """

    type: str = Field(..., pattern="^(cron|interval|oneshot)$", description="调度类型: cron/interval/oneshot")
    value: str = Field(..., min_length=1, description="调度值: cron 表达式、秒数/单位、或时间")

    class Config:
        json_schema_extra = {
            "examples": [
                {"type": "cron", "value": "0 9 * * 1-5"},
                {"type": "interval", "value": "1d"},
                {"type": "oneshot", "value": "30m"},
            ],
        }


class CronCreateRequest(BaseModel):
    """创建定时任务的请求。"""

    name: str = Field(..., min_length=1, max_length=200, description="任务名称")
    description: str = Field("", max_length=1000, description="任务描述")
    prompt: str = Field(..., min_length=1, max_length=50_000, description="要执行的提示词")
    schedule: CronSchedule = Field(..., description="调度配置")
    delivery: str = Field("origin", max_length=100, description="输出交付目标")
    enabled: bool = Field(True, description="是否启用")
    repeat_times: Optional[int] = Field(None, ge=0, le=10000, description="最多执行 N 次后自动停用（0/None=无限）")

    class Config:
        json_schema_extra = {
            "example": {
                "name": "每日工作日报",
                "description": "每工作日 18:00 生成工作总结",
                "prompt": "总结今天的代码提交和开发进展...",
                "schedule": {"type": "cron", "value": "0 18 * * 1-5"},
                "delivery": "origin",
                "enabled": True,
            },
        }


class CronUpdateRequest(BaseModel):
    """更新定时任务的请求（所有字段可选）。"""

    name: Optional[str] = Field(None, max_length=200)
    description: Optional[str] = Field(None, max_length=1000)
    prompt: Optional[str] = Field(None, max_length=50_000)
    schedule: Optional[CronSchedule] = None
    delivery: Optional[str] = Field(None, max_length=100)
    enabled: Optional[bool] = None


# ── 内部工具 ──────────────────────────────────────────────────────────────────


def _get_tenant_cron_store(tenant_id: str) -> CronJobStore:
    """获取租户的 CronJobStore 实例。

    每个租户有独立的定时任务目录: ``<cron_dir>/tenants/<tenant_id>/``
    """
    from devai.api.store import APISessionStore

    safe_tenant = APISessionStore._sanitize_tenant_id(tenant_id)
    tenant_cron_dir = get_cron_dir() / "tenants" / safe_tenant
    tenant_cron_dir.mkdir(parents=True, exist_ok=True)
    return CronJobStore(tenant_cron_dir)


# ── 路由 ──────────────────────────────────────────────────────────────────────


@router.get("/", summary="列出定时任务")
async def list_jobs(
    enabled_only: bool = Query(False, description="仅返回已启用的任务"),
    user: dict = Depends(get_current_user),
):
    """获取当前租户的所有定时任务。

    返回示例:
    ```json
    {
        "jobs": [
            {
                "id": "abc123",
                "name": "日报",
                "schedule": {"type": "cron", "value": "0 18 * * 1-5"},
                "enabled": true,
                "next_run_at": "2026-07-26T18:00:00+00:00",
                ...
            }
        ],
        "total": 3,
        "tenant_id": "acme-corp"
    }
    ```
    """
    tenant_id: str = user["tenant_id"]
    store = _get_tenant_cron_store(tenant_id)

    try:
        jobs = store.list_jobs(enabled_only=enabled_only)
    except Exception as e:
        logger.exception("列出定时任务失败 (tenant=%s)", tenant_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"列出定时任务失败: {e}",
        )

    return {
        "jobs": jobs,
        "total": len(jobs),
        "tenant_id": tenant_id,
    }


@router.get("/{job_id}", summary="获取定时任务详情")
async def get_job(
    job_id: str,
    user: dict = Depends(get_current_user),
):
    """获取指定定时任务的详细信息。"""
    tenant_id: str = user["tenant_id"]
    store = _get_tenant_cron_store(tenant_id)

    job = store.get_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="定时任务不存在",
        )

    return job


@router.post("/", status_code=status.HTTP_201_CREATED, summary="创建定时任务")
async def create_job(
    body: CronCreateRequest,
    user: dict = Depends(get_current_user),
):
    """创建新的定时任务。

    schedule.type:
    - ``"cron"``: 使用标准 5 字段 cron 表达式
      - ``"0 9 * * *"`` — 每天 9:00 (UTC)
      - ``"0 18 * * 1-5"`` — 工作日 18:00 (UTC)
      - ``"*/30 * * * *"`` — 每 30 分钟
    - ``"interval"``: value 为秒数
      - ``"3600"`` — 每小时
      - ``"86400"`` — 每天
    """
    tenant_id: str = user["tenant_id"]
    store = _get_tenant_cron_store(tenant_id)

    schedule_dict: dict[str, Any] = {
        "type": body.schedule.type,
        "value": body.schedule.value,
    }

    try:
        job = store.create_job(
            name=body.name,
            description=body.description,
            prompt=body.prompt,
            schedule=schedule_dict,
            delivery=body.delivery,
            enabled=body.enabled,
            repeat_times=body.repeat_times,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except Exception as e:
        logger.exception("创建定时任务失败 (tenant=%s)", tenant_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"创建定时任务失败: {e}",
        )

    logger.info(
        "用户 %s 在租户 %s 创建了定时任务 %s (%s)",
        user["user_id"], tenant_id, job.get("id"), body.name,
    )
    return job


@router.patch("/{job_id}", summary="更新定时任务")
async def update_job(
    job_id: str,
    body: CronUpdateRequest,
    user: dict = Depends(get_current_user),
):
    """更新定时任务的部分字段。

    所有字段均为可选，仅传入需要修改的字段。
    """
    tenant_id: str = user["tenant_id"]
    store = _get_tenant_cron_store(tenant_id)

    # 检查任务是否存在
    job = store.get_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="定时任务不存在",
        )

    # 构建更新字典（仅非 None 字段）
    updates: dict[str, Any] = {}
    if body.name is not None:
        updates["name"] = body.name
    if body.description is not None:
        updates["description"] = body.description
    if body.prompt is not None:
        updates["prompt"] = body.prompt
    if body.schedule is not None:
        updates["schedule"] = {
            "type": body.schedule.type,
            "value": body.schedule.value,
        }
    if body.delivery is not None:
        updates["delivery"] = body.delivery
    if body.enabled is not None:
        updates["enabled"] = body.enabled

    if not updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="未提供任何待更新的字段",
        )

    try:
        updated_job = store.update_job(job_id, updates)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="定时任务不存在",
        )
    except Exception as e:
        logger.exception("更新定时任务失败 (tenant=%s, job=%s)", tenant_id, job_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"更新定时任务失败: {e}",
        )

    return updated_job


@router.delete("/{job_id}", summary="删除定时任务")
async def delete_job(
    job_id: str,
    user: dict = Depends(get_current_user),
):
    """删除定时任务。

    删除后任务将不再触发。已产生的输出文件保留。
    """
    tenant_id: str = user["tenant_id"]
    store = _get_tenant_cron_store(tenant_id)

    try:
        deleted = store.delete_job(job_id)
    except Exception as e:
        logger.exception("删除定时任务失败 (tenant=%s, job=%s)", tenant_id, job_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"删除定时任务失败: {e}",
        )

    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="定时任务不存在",
        )

    logger.info("用户 %s 删除了租户 %s 的定时任务 %s", user["user_id"], tenant_id, job_id)
    return {"success": True, "job_id": job_id}


@router.post("/{job_id}/run", summary="手动立即运行定时任务")
async def run_job_now(
    job_id: str,
    user: dict = Depends(get_current_user),
):
    """手动立即运行一个定时任务（前端"立即运行"按钮）。

    复用调度器的执行管线（注入的 executor），任务在请求内同步执行。
    """
    tenant_id: str = user["tenant_id"]
    store = _get_tenant_cron_store(tenant_id)
    job = store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="定时任务不存在")

    scheduler = get_scheduler()
    if scheduler is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="调度器未启动")

    try:
        result = scheduler.run_job_now(job, store=store)
    except Exception as e:
        logger.exception("手动运行定时任务失败 (tenant=%s, job=%s)", tenant_id, job_id)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"运行失败: {e}")

    logger.info("用户 %s 手动运行定时任务 %s (success=%s)", user["user_id"], job_id, result.get("success"))
    return {
        "success": result.get("success", False),
        "output": result.get("output", ""),
        "error": result.get("error", ""),
        "silent": result.get("silent", False),
    }


@router.get("/{job_id}/runs", summary="任务执行历史")
async def list_job_runs(
    job_id: str,
    limit: int = Query(20, ge=1, le=50),
    user: dict = Depends(get_current_user),
):
    """列出单个定时任务的执行历史（最近 N 次，时间倒序）。"""
    tenant_id: str = user["tenant_id"]
    store = _get_tenant_cron_store(tenant_id)
    job = store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="定时任务不存在")
    runs = job.get("runs") or []
    return {"runs": runs[:limit], "tenant_id": tenant_id}


# ── 任务输出 ──────────────────────────────────────────────────────────────────


@router.get("/{job_id}/outputs", summary="列出任务输出文件")
async def list_outputs(
    job_id: str,
    limit: int = Query(20, ge=1, le=100, description="最大返回数"),
    user: dict = Depends(get_current_user),
):
    """列出指定定时任务的输出文件。

    输出文件存储在 ``<cron_dir>/tenants/<tenant_id>/output/<job_id>/``。
    按时间降序排列（最新的在前）。
    """
    tenant_id: str = user["tenant_id"]
    store = _get_tenant_cron_store(tenant_id)

    job = store.get_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="定时任务不存在",
        )

    files = store.get_output_files(job_id)
    file_list = [
        {
            "filename": f.name,
            "path": str(f),
        }
        for f in files[:limit]
    ]

    return {
        "outputs": file_list,
        "total": len(files),
        "job_id": job_id,
        "job_name": job.get("name", ""),
    }


@router.get("/{job_id}/outputs/{filename}", summary="读取任务输出内容")
async def read_output(
    job_id: str,
    filename: str,
    user: dict = Depends(get_current_user),
):
    """读取定时任务的某次输出文件内容。

    输出文件为 Markdown 格式，包含状态、时间和执行结果。
    """
    tenant_id: str = user["tenant_id"]
    store = _get_tenant_cron_store(tenant_id)

    job = store.get_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="定时任务不存在",
        )

    # 路径穿越防御：filename 只取 basename，杜绝 ".." 逃逸到任务输出目录外
    filename = Path(filename).name
    if not filename:
        raise HTTPException(status_code=404, detail="输出文件不存在")

    content = store.read_output(job_id, filename)
    if content is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="输出文件不存在",
        )

    return {
        "content": content,
        "filename": filename,
        "job_id": job_id,
    }


@router.post("/{job_id}/outputs/prune", summary="清理旧输出")
async def prune_outputs(
    job_id: str,
    keep: int = Query(50, ge=1, le=1000, description="保留的文件数"),
    user: dict = Depends(get_current_user),
):
    """清理任务的旧输出文件，仅保留最近 N 个。"""
    tenant_id: str = user["tenant_id"]
    store = _get_tenant_cron_store(tenant_id)

    job = store.get_job(job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="定时任务不存在",
        )

    removed = store.prune_outputs(job_id, keep=keep)
    logger.info("用户 %s 清理了任务 %s 的 %d 个旧输出", user["user_id"], job_id, removed)

    return {
        "success": True,
        "removed": removed,
        "kept": keep,
        "job_id": job_id,
    }


# ── 调度器状态 ────────────────────────────────────────────────────────────────


@router.get("/scheduler/status", summary="获取调度器状态")
async def scheduler_status(
    user: dict = Depends(get_current_user),
):
    """获取全局定时任务调度器的运行状态。

    包含:
    - running: 是否正在运行
    - tick_count: 已执行的 tick 次数
    - heartbeat_alive: 心跳是否正常
    - total_jobs: 当前租户的总任务数
    """
    tenant_id: str = user["tenant_id"]
    scheduler = get_scheduler()

    result = {
        "tenant_id": tenant_id,
    }

    if scheduler is not None:
        result["scheduler"] = scheduler.get_status()
    else:
        result["scheduler"] = {
            "running": False,
            "status": "未启动",
            "note": "调度器未运行，任务不会自动触发。启动服务端 CronScheduler 以启用定时任务。",
        }

    # 租户任务数
    store = _get_tenant_cron_store(tenant_id)
    result["tenant_jobs_total"] = len(store.list_jobs())
    result["tenant_jobs_enabled"] = len(store.list_jobs(enabled_only=True))

    return result
