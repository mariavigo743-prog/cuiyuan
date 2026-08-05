"""Cron 工具 — Agent 可调用的定时任务管理工具。

参考 Hermes tools/cronjob_tools.py。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from devai.tools.registry import registry, tool_error
from devai.cron.jobs import CronJobStore
from devai.utils import get_cron_dir

logger = logging.getLogger(__name__)

_cron_store = CronJobStore(get_cron_dir())


def register_cron_tools() -> None:
    """Register cron management tools."""
    registry.register(
        "cronjob",
        "core",
        {
            "name": "cronjob",
            "description": (
                "管理定时任务：创建、查看、启用/禁用、删除计划任务。"
                "支持间隔和 cron 表达式。\n\n"
                "调度方式：\n"
                "- every: 间隔式，如 '5min', '1h', '1d'\n"
                "- cron: 标准 5 字段 cron 表达式，如 '0 9 * * 1-5'（工作日早 9 点）\n"
                "- at: 一次性任务，ISO 时间戳\n\n"
                "交付目标 (delivery):\n"
                "- origin: 返回原聊天窗口\n"
                "- local: 保存到本地文件\n"
                "- wecom:<chat_id>: 发送到企业微信\n"
                "- feishu:<chat_id>: 发送到飞书\n\n"
                "操作：\n"
                "- create: 创建新定时任务\n"
                "- list: 列出所有任务\n"
                "- get: 获取单个任务详情\n"
                "- update: 更新任务\n"
                "- delete: 删除任务\n"
                "- enable/disable: 启用/禁用任务\n"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "create", "list", "get", "update",
                            "delete", "enable", "disable",
                        ],
                        "description": "操作类型",
                    },
                    "job_id": {
                        "type": "string",
                        "description": "任务 ID（用于 get/update/delete/enable/disable）",
                    },
                    "name": {
                        "type": "string",
                        "description": "任务名称（用于 create/update）",
                    },
                    "description": {
                        "type": "string",
                        "description": "任务描述（用于 create/update）",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "要执行的提示词（用于 create/update）",
                    },
                    "schedule": {
                        "type": "object",
                        "properties": {
                            "every": {
                                "type": "string",
                                "description": "间隔式调度，如 '5min', '1h', '1d'",
                            },
                            "cron": {
                                "type": "string",
                                "description": "标准 5 字段 cron 表达式，如 '0 9 * * *'",
                            },
                            "at": {
                                "type": "string",
                                "description": "一次性 ISO 时间戳",
                            },
                        },
                        "description": "调度配置（create/update 时使用）",
                    },
                    "delivery": {
                        "type": "string",
                        "description": "交付目标: origin / local / wecom:<chat_id> / feishu:<chat_id>",
                    },
                    "enabled": {
                        "type": "boolean",
                        "description": "是否启用（用于 create/update/enable/disable）",
                    },
                },
                "required": ["action"],
            },
        },
        handle_cron_tool,
        description="管理定时任务（创建/查看/更新/删除/启用/禁用）",
    )


# ---------------------------------------------------------------------------
# 调度格式转换
# ---------------------------------------------------------------------------

# 间隔字符串到秒数的映射
_INTERVAL_MAP: dict[str, int] = {
    "s": 1,
    "sec": 1,
    "second": 1,
    "m": 60,
    "min": 60,
    "minute": 60,
    "h": 3600,
    "hour": 3600,
    "d": 86400,
    "day": 86400,
    "w": 604800,
    "week": 604800,
}


def _parse_every_string(every: str) -> int:
    """将 '5min', '1h', '2d' 等间隔字符串解析为秒数。

    Args:
        every: 间隔字符串，如 '5min', '30m', '1h', '1d'。

    Returns:
        秒数。

    Raises:
        ValueError: 格式无法解析。
    """
    every = every.strip().lower()
    if not every:
        raise ValueError("every 字符串不能为空")

    # 纯数字 → 当作秒
    if every.isdigit():
        return int(every)

    # 分离数字和单位
    num_part = ""
    unit_part = ""
    for i, ch in enumerate(every):
        if ch.isdigit() or ch == ".":
            num_part += ch
        else:
            unit_part = every[i:].strip()
            break

    if not num_part:
        raise ValueError(f"无法从 '{every}' 中解析数值部分")

    try:
        num = float(num_part)
    except ValueError:
        raise ValueError(f"无效的数值: {num_part!r}")

    # 查找单位
    multiplier = _INTERVAL_MAP.get(unit_part)
    if multiplier is None:
        # 尝试复数形式（如 'minutes', 'hours', 'days'）
        if unit_part.endswith("s") and len(unit_part) > 1:
            multiplier = _INTERVAL_MAP.get(unit_part[:-1])
        if multiplier is None:
            raise ValueError(
                f"不支持的间隔单位: {unit_part!r}。"
                f"支持: {', '.join(sorted(_INTERVAL_MAP.keys()))}"
            )

    return int(num * multiplier)


def _schedule_from_args(args: dict) -> dict:
    """从工具参数中提取并规范化 schedule 配置。

    支持三种输入格式：
    - {"every": "5min"} → {"type": "interval", "value": 300}
    - {"cron": "0 9 * * *"} → {"type": "cron", "value": "0 9 * * *"}
    - {"at": "2026-07-26T09:00:00Z"} → {"type": "at", "value": "2026-07-26T09:00:00Z"}

    Returns:
        标准化的 schedule 字典。

    Raises:
        ValueError: 无法解析调度规则。
    """
    schedule_raw = args.get("schedule")
    if isinstance(schedule_raw, dict):
        if "every" in schedule_raw:
            every_str = schedule_raw["every"]
            seconds = _parse_every_string(every_str)
            return {"type": "interval", "value": seconds}
        elif "cron" in schedule_raw:
            return {"type": "cron", "value": schedule_raw["cron"]}
        elif "at" in schedule_raw:
            return {"type": "at", "value": schedule_raw["at"]}
        else:
            raise ValueError(
                f"schedule 字典需包含 'every', 'cron' 或 'at' 字段，"
                f"收到: {list(schedule_raw.keys())}"
            )
    elif isinstance(schedule_raw, str):
        # 字符串简写：尝试作为 cron 表达式，否则作为 every 字符串
        parts = schedule_raw.strip().split()
        if len(parts) == 5:
            return {"type": "cron", "value": schedule_raw.strip()}
        else:
            seconds = _parse_every_string(schedule_raw)
            return {"type": "interval", "value": seconds}
    else:
        raise ValueError(
            f"schedule 格式无效，应为 dict 或 str，收到: {type(schedule_raw).__name__}"
        )


# ---------------------------------------------------------------------------
# 工具处理器
# ---------------------------------------------------------------------------


def handle_cron_tool(args: dict, agent: Any = None) -> dict:
    """Dispatch cron tool calls to CronJobStore.

    Args:
        args: 工具参数字典，至少包含 "action" 键。
        agent: Agent 实例引用（可选，预留扩展）。

    Returns:
        操作结果字典。
    """
    action = args.get("action", "")

    try:
        if action == "create":
            return _handle_create(args)
        elif action == "list":
            return _handle_list(args)
        elif action == "get":
            return _handle_get(args)
        elif action == "update":
            return _handle_update(args)
        elif action == "delete":
            return _handle_delete(args)
        elif action == "enable":
            return _handle_enable(args)
        elif action == "disable":
            return _handle_disable(args)
        else:
            return tool_error(f"不支持的 cron 操作: {action!r}")
    except ValueError as e:
        logger.warning("Cron tool 参数错误 (action=%s): %s", action, e)
        return tool_error(str(e))
    except KeyError as e:
        logger.warning("Cron tool 任务不存在 (action=%s): %s", action, e)
        return tool_error(str(e))
    except Exception as e:
        logger.error("Cron tool 错误 (action=%s): %s", action, e, exc_info=True)
        return tool_error(f"定时任务操作失败: {e}")


def _handle_create(args: dict) -> dict:
    """创建定时任务。"""
    name = args.get("name", "")
    if not name:
        return tool_error("name 为必填项")

    prompt = args.get("prompt", "")
    if not prompt:
        return tool_error("prompt 为必填项（任务执行的提示词）")

    description = args.get("description", "")
    delivery = args.get("delivery", "origin")
    enabled = args.get("enabled", True)

    schedule = _schedule_from_args(args)

    job = _cron_store.create_job(
        name=name,
        description=description,
        prompt=prompt,
        schedule=schedule,
        delivery=delivery,
        enabled=enabled,
    )

    return {
        "success": True,
        "message": f"已创建定时任务: {name}",
        "job": job,
    }


def _handle_list(args: dict) -> dict:
    """列出定时任务。"""
    enabled_only = args.get("enabled_only", False)
    jobs = _cron_store.list_jobs(enabled_only=enabled_only)
    return {
        "success": True,
        "jobs": jobs,
        "total": len(jobs),
    }


def _handle_get(args: dict) -> dict:
    """获取单个任务详情。"""
    job_id = args.get("job_id", "")
    if not job_id:
        return tool_error("job_id 为必填项")

    job = _cron_store.get_job(job_id)
    if job is None:
        return tool_error(f"任务不存在: {job_id}")

    # 同时获取输出文件列表
    outputs = _cron_store.get_output_files(job_id)
    output_names = [f.name for f in outputs[:10]]  # 最近 10 个

    return {
        "success": True,
        "job": job,
        "recent_outputs": output_names,
    }


def _handle_update(args: dict) -> dict:
    """更新定时任务。"""
    job_id = args.get("job_id", "")
    if not job_id:
        return tool_error("job_id 为必填项")

    updates: dict[str, Any] = {}

    for field in ("name", "description", "prompt", "delivery", "enabled"):
        if field in args:
            updates[field] = args[field]

    # schedule 特殊处理
    if "schedule" in args:
        try:
            schedule = _schedule_from_args(args)
            updates["schedule"] = schedule
        except ValueError as e:
            return tool_error(f"schedule 解析失败: {e}")

    if not updates:
        return tool_error("未提供任何更新字段")

    job = _cron_store.update_job(job_id, updates)
    return {
        "success": True,
        "message": f"已更新定时任务: {job.get('name', job_id)}",
        "job": job,
    }


def _handle_delete(args: dict) -> dict:
    """删除定时任务。"""
    job_id = args.get("job_id", "")
    if not job_id:
        return tool_error("job_id 为必填项")

    deleted = _cron_store.delete_job(job_id)
    if not deleted:
        return tool_error(f"任务不存在: {job_id}")

    return {
        "success": True,
        "message": f"已删除定时任务: {job_id}",
    }


def _handle_enable(args: dict) -> dict:
    """启用定时任务。"""
    job_id = args.get("job_id", "")
    if not job_id:
        return tool_error("job_id 为必填项")

    job = _cron_store.update_job(job_id, {"enabled": True})
    return {
        "success": True,
        "message": f"已启用定时任务: {job.get('name', job_id)}",
        "job": job,
    }


def _handle_disable(args: dict) -> dict:
    """禁用定时任务。"""
    job_id = args.get("job_id", "")
    if not job_id:
        return tool_error("job_id 为必填项")

    job = _cron_store.update_job(job_id, {"enabled": False})
    return {
        "success": True,
        "message": f"已禁用定时任务: {job.get('name', job_id)}",
        "job": job,
    }


# ── 自动注册 ──────────────────────────────────────────────

register_cron_tools()
logger.debug("Cron 工具已注册")
