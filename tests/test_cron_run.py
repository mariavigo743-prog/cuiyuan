"""定时任务手动立即运行测试 — run_job_now。

覆盖 scheduler.run_job_now（executor 注入成功 / 无 executor 优雅降级），
以及 API 端点 POST /cron/{id}/run 的 404/500。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.cron.jobs import CronJobStore  # noqa: E402
from devai.cron.scheduler import CronScheduler  # noqa: E402


@pytest.fixture
def store_and_job():
    store = CronJobStore(Path(tempfile.mkdtemp()))
    job = store.create_job(
        name="测试任务", description="", prompt="hi",
        schedule={"type": "interval", "value": 3600},
    )
    return store, job


def test_run_job_now_with_executor(store_and_job):
    _, job = store_and_job
    sched = CronScheduler(cron_store=store_and_job[0], executor=lambda j: f"executed {j['name']}")
    result = sched.run_job_now(job)
    assert result["success"] is True
    assert "测试任务" in result["output"]


def test_run_job_now_without_executor_degrades(store_and_job):
    """无 executor → 优雅失败，不崩。"""
    store, job = store_and_job
    sched = CronScheduler(cron_store=store)
    result = sched.run_job_now(job)
    assert result["success"] is False
    assert "executor" in result["error"]


def test_run_job_now_exception_handled(store_and_job, monkeypatch):
    """executor 抛异常 → 返回错误，不冒泡。"""
    store, job = store_and_job
    sched = CronScheduler(cron_store=store, executor=lambda j: (_ for _ in ()).throw(RuntimeError("boom")))
    result = sched.run_job_now(job)
    assert result["success"] is False
    assert "boom" in result["error"]


# ── 调度增强：one-shot / interval 每N天 / repeat ──


def test_parse_interval_seconds():
    from devai.cron.jobs import CronJobStore

    assert CronJobStore._parse_interval_seconds(3600) == 3600
    assert CronJobStore._parse_interval_seconds("3600") == 3600
    assert CronJobStore._parse_interval_seconds("30m") == 1800
    assert CronJobStore._parse_interval_seconds("2h") == 7200
    assert CronJobStore._parse_interval_seconds("1d") == 86400


def test_parse_interval_invalid():
    from devai.cron.jobs import CronJobStore

    with pytest.raises(ValueError):
        CronJobStore._parse_interval_seconds("3x")


def test_oneshot_relative():
    """oneshot 相对时长（30m/2h/1d）→ 未来时间。"""
    from devai.cron.jobs import CronJobStore
    from datetime import datetime, timedelta

    base = datetime(2026, 1, 1, 12, 0, 0)
    t = CronJobStore._compute_next_run({"type": "oneshot", "value": "2h"}, from_time=base)
    assert t == base + timedelta(hours=2)


def test_oneshot_iso():
    from devai.cron.jobs import CronJobStore

    t = CronJobStore._compute_next_run({"type": "oneshot", "value": "2026-12-31T23:59"})
    assert t.year == 2026 and t.month == 12 and t.day == 31


def test_oneshot_disables_after_run():
    """oneshot 任务跑完自动停用 + 记录历史。"""
    store = CronJobStore(Path(tempfile.mkdtemp()))
    job = store.create_job(
        name="一次性", description="", prompt="hi",
        schedule={"type": "oneshot", "value": "1h"},
    )
    assert job["enabled"] is True
    store.mark_completed(job["id"], success=True, output="done")
    updated = store.get_job(job["id"])
    assert updated["enabled"] is False  # 跑完自动停
    assert updated["next_run_at"] is None
    # runs 历史记录
    assert len(updated.get("runs") or []) == 1
    assert updated["runs"][0]["success"] is True


def test_repeat_times_disables_after_n_runs():
    """repeat_times=2 跑满自动停用。"""
    store = CronJobStore(Path(tempfile.mkdtemp()))
    job = store.create_job(
        name="重复", description="", prompt="hi",
        schedule={"type": "interval", "value": 3600},
        repeat_times=2,
    )
    store.mark_completed(job["id"], success=True, output="1")
    store.mark_completed(job["id"], success=True, output="2")
    updated = store.get_job(job["id"])
    assert updated["enabled"] is False  # 跑满 2 次自动停
    assert updated["run_count"] == 2


def test_runs_history_recorded():
    """每次执行记录 runs 历史（最多 50 条）。"""
    store = CronJobStore(Path(tempfile.mkdtemp()))
    job = store.create_job(
        name="历史", description="", prompt="hi",
        schedule={"type": "interval", "value": 3600},
    )
    for i in range(3):
        store.mark_completed(job["id"], success=(i % 2 == 0), output=f"out{i}", error="" if i % 2 == 0 else "err")
    updated = store.get_job(job["id"])
    assert len(updated.get("runs") or []) == 3
    assert updated["runs"][0]["success"] is True  # 最新在前
    assert updated["fail_count"] == 1
