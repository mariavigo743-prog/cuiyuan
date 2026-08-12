"""每日日记提醒 — 后台守护线程。

每天到达提醒时刻（默认 20:00）后，若某租户当天还没写日记，就往
``<diary_dir>/reminders.jsonl`` 追加一条提醒记录；前端顶栏通知中心
（``/api/v1/notifications/summary``）读取该文件并显示未读角标。

跨天且过提醒时间只触发一次（按 tenant+date 去重），镜像记忆维护线程模式。

env:
- ``DEVAI_DIARY_REMIND_ENABLED``  truthy 集合，默认开启
- ``DEVAI_DIARY_REMIND_HOUR``     提醒小时（0-23），默认 20；空/off 则禁用
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Optional

from devai.utils import get_diary_dir

logger = logging.getLogger(__name__)

CHECK_INTERVAL = 300  # 检查间隔（秒）
_REMINDERS_FILE = "reminders.jsonl"

# 统一 truthy 集合（项目历史：env 解析坑）
_TRUTHY = ("1", "true", "yes", "on", "")


def _env_truthy(name: str, default: bool = False) -> bool:
    import os

    val = os.environ.get(name, "").strip().lower()
    if not val:
        return default
    return val in _TRUTHY


def _remind_hour() -> Optional[int]:
    import os

    raw = os.environ.get("DEVAI_DIARY_REMIND_HOUR", "20").strip().lower()
    if raw in ("off", "none", "disabled"):
        return None
    if not raw:
        return 20  # 空 = 未设置，用默认
    try:
        h = int(raw)
    except ValueError:
        return 20
    return h if 0 <= h <= 23 else 20


def _reminders_path() -> Path:
    return get_diary_dir() / _REMINDERS_FILE


def _load_reminders() -> list[dict]:
    p = _reminders_path()
    if not p.is_file():
        return []
    rows: list[dict] = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError:
        pass
    return rows


def _append_reminder(rec: dict) -> None:
    p = _reminders_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _tenant_dirs() -> list[Path]:
    root = get_diary_dir() / "tenants"
    if not root.is_dir():
        return []
    try:
        return [d for d in root.iterdir() if d.is_dir()]
    except OSError:
        return []


def list_reminders(tenant_id: str, limit: int = 5) -> list[dict]:
    """读取某租户最近日记提醒（供通知中心聚合）。"""
    rows = _load_reminders()
    out = [r for r in rows if r.get("tenant_id", "default") == tenant_id]
    out.sort(key=lambda r: r.get("ts", ""), reverse=True)
    return out[:limit]


class DiaryReminder:
    """每日日记提醒守护线程。"""

    def __init__(self) -> None:
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._last_date: Optional[str] = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._last_date = _today()
        self._thread = threading.Thread(
            target=self._loop, name="diary-reminder", daemon=True,
        )
        self._thread.start()
        logger.info("日记提醒线程已启动")

    def stop(self) -> None:
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)

    def _loop(self) -> None:
        while self._running:
            try:
                self._maybe_remind()
            except Exception:
                logger.exception("日记提醒 tick 异常")
            for _ in range(CHECK_INTERVAL // 5):
                if not self._running:
                    return
                time.sleep(5)

    def _maybe_remind(self) -> None:
        from devai.cron.tz import local_now

        if not _env_truthy("DEVAI_DIARY_REMIND_ENABLED", default=True):
            return
        hour = _remind_hour()
        if hour is None:
            return

        now = local_now()
        if now.hour < hour:
            return
        today = _today(now)
        if today == self._last_date:
            return  # 今天已检查过
        self._last_date = today

        # 当天已有提醒的 tenant 集合（去重）
        existing = {(r.get("tenant_id"), r.get("date")) for r in _load_reminders()}
        reminded_any = False
        for d in _tenant_dirs():
            try:
                tid = d.name
                if (tid, today) in existing:
                    continue
                if _diary_has_content(d, today):
                    continue
                _append_reminder({
                    "kind": "diary",
                    "tenant_id": tid,
                    "date": today,
                    "title": "📖 今天写日记了吗？",
                    "message": f"（{today}）写下今天做了什么，让 AI 帮你总结与建议。",
                    "ts": now.isoformat(),
                    "target_panel": "diary",
                })
                existing.add((tid, today))
                reminded_any = True
            except Exception:
                logger.exception("租户 %s 日记提醒失败", d.name)
        if reminded_any:
            logger.info("日记提醒已写入（%s）", today)


def _today(dt: Any = None) -> str:
    from devai.cron.tz import local_now

    return (dt or local_now()).strftime("%Y-%m-%d")


def _diary_has_content(tenant_dir: Path, date: str) -> bool:
    """某租户当天是否已写日记（有非空 content）。"""
    p = tenant_dir / f"{date}.json"
    if not p.is_file():
        return False
    try:
        import json as _json

        data = _json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(str(data.get("content") or "").strip())


# ── 全局单例 ──────────────────────────────────────────────────────────────

_reminder: Optional[DiaryReminder] = None
_reminder_lock = threading.Lock()


def get_diary_reminder() -> DiaryReminder:
    global _reminder
    if _reminder is None:
        with _reminder_lock:
            if _reminder is None:
                _reminder = DiaryReminder()
    return _reminder


def start_diary_reminder() -> None:
    """启动全局日记提醒线程（幂等）。"""
    get_diary_reminder().start()


def stop_diary_reminder() -> None:
    """停止全局日记提醒线程。"""
    if _reminder is not None:
        _reminder.stop()
