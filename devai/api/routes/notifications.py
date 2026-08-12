"""通知聚合 API — 主页顶栏通知中心的数据源。

聚合三类系统通知：
- ``guardian``: 守护告警（最近触发，未读）
- ``cron``: 定时任务失败（last_error 非空，未读）
- ``hooks``: 钩子（已启用数量，作"待办"提示）

前端顶栏铃铛图标轮询此端点，显示总未读角标 + 下拉通知面板。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends

from devai.api.deps import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("/summary", summary="通知聚合摘要（顶栏通知中心）")
async def notifications_summary(user: dict = Depends(get_current_user)):
    """返回顶栏通知中心的聚合数据：守护告警 / 定时任务失败 / 钩子。

    Returns:
        {
          "total": 5,                     # 总未读数
          "items": [                       # 具体通知条目（时间倒序）
            {"kind": "guardian|cron|hooks", "title": str, "detail": str,
             "ts": str, "target_panel": "guardian|cron|hooks"}
          ]
        }
    """
    tenant_id: str = user["tenant_id"]
    items: list[dict[str, Any]] = []

    # ── 守护告警（最近触发）──
    try:
        from devai.guardian.engine import get_guardian

        alerts = get_guardian().list_alerts(limit=10, tenant_id=tenant_id)
        for a in alerts:
            items.append({
                "kind": "guardian",
                "title": f"守护告警：{a.get('rule_name', '规则')}",
                "detail": a.get("message", ""),
                "ts": a.get("ts", ""),
                "target_panel": "guardian",
            })
    except Exception:
        logger.debug("聚合守护告警失败", exc_info=True)

    # ── 定时任务：失败（last_error）+ 最近完成（runs 首条 success）──
    try:
        from devai.api.routes.cron import _get_tenant_cron_store

        jobs = _get_tenant_cron_store(tenant_id).list_jobs()
        for j in jobs:
            err = j.get("last_error")
            runs = j.get("runs") or []
            if err:
                items.append({
                    "kind": "cron",
                    "title": f"定时任务失败：{j.get('name', '任务')}",
                    "detail": str(err)[:200],
                    "ts": j.get("last_run_at", ""),
                    "target_panel": "cron",
                })
            elif runs and runs[0].get("success") and j.get("last_run_at"):
                # 最近一次成功运行 → 完成通知
                items.append({
                    "kind": "cron",
                    "title": f"定时任务完成：{j.get('name', '任务')}",
                    "detail": (runs[0].get("output") or "")[:150],
                    "ts": j.get("last_run_at", ""),
                    "target_panel": "cron",
                })
    except Exception:
        logger.debug("聚合 cron 失败", exc_info=True)

    # ── 每日日记提醒（当天未写日记，达提醒时刻后触发）──
    try:
        from devai.diary.reminder import list_reminders

        for rec in list_reminders(tenant_id, limit=3):
            items.append({
                "kind": "diary",
                "title": rec.get("title") or "📖 今天写日记了吗？",
                "detail": rec.get("message", ""),
                "ts": rec.get("ts", ""),
                "target_panel": "diary",
            })
    except Exception:
        logger.debug("聚合日记提醒失败", exc_info=True)

    # ── 钩子（已启用数量 + notify 动作产生的通知）──
    try:
        from devai.hooks.store import get_hook_store
        from pathlib import Path

        store = get_hook_store()
        hooks = store.list_hooks(tenant_id=tenant_id)
        enabled = [h for h in hooks if h.get("enabled", True)]
        if enabled:
            items.append({
                "kind": "hooks",
                "title": f"已启用 {len(enabled)} 个钩子",
                "detail": "、".join(h.get("name", "?") for h in enabled[:3])
                           + ("…" if len(enabled) > 3 else ""),
                "ts": "",
                "target_panel": "hooks",
            })
        # notify 动作产生的通知（hooks_notifications.jsonl 最近 5 条）
        notify_path = Path(store._path).with_name("hooks_notifications.jsonl")
        if notify_path.is_file():
            notify_rows = []
            with open(notify_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("tenant_id", "default") != tenant_id:
                        continue
                    notify_rows.append(rec)
            notify_rows.sort(key=lambda r: r.get("ts", ""), reverse=True)
            for rec in notify_rows[:5]:
                items.append({
                    "kind": "hooks",
                    "title": rec.get("title") or f"钩子：{rec.get('hook_name', '')}",
                    "detail": rec.get("message", ""),
                    "ts": rec.get("ts", ""),
                    "target_panel": "hooks",
                })
    except Exception:
        logger.debug("聚合钩子失败", exc_info=True)

    # 时间倒序（无时间戳的钩子排最后）
    items.sort(key=lambda it: it.get("ts") or "", reverse=True)
    return {
        "total": len(items),
        "items": items,
        "tenant_id": tenant_id,
    }
