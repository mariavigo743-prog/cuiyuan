"""定时任务存储与管理。

参考 Hermes cron/jobs.py:
  - 任务存储在 ~/.devai/cron/jobs.json
  - 输出保存到 ~/.devai/cron/output/{job_id}/{timestamp}.md
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from devai.cron.tz import get_local_tz, local_now
from devai.utils import atomic_replace, load_json, save_json

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

_JOBS_FILE = "jobs.json"
_HEARTBEAT_FILE = "heartbeat"
_OUTPUT_DIR = "output"

# 下次运行时间计算的最大迭代次数（约 2 年，防止死循环）
_MAX_CRON_ITERATIONS = 366 * 24 * 60 * 2
# 默认重试次数
_DEFAULT_MAX_RETRIES = 2


# ---------------------------------------------------------------------------
# Cron 表达式解析
# ---------------------------------------------------------------------------


def _match_cron_field(value: str, target: int) -> bool:
    """检查 cron 字段是否匹配目标值。

    支持格式：
    - ``*`` — 匹配所有
    - ``N`` — 精确值
    - ``N-M`` — 范围
    - ``*/N`` — 每隔 N
    - ``N/M`` — 从 N 开始每隔 M
    - ``A,B,C`` — 逗号分隔的多个值

    Args:
        value: Cron 字段字符串。
        target: 要匹配的目标整数值。

    Returns:
        ``True`` 如果匹配。
    """
    if value == "*":
        return True

    for part in value.split(","):
        part = part.strip()
        step: Optional[int] = None

        if "/" in part:
            range_part, step_str = part.split("/", 1)
            step = int(step_str)
            part = range_part

        if part == "*":
            if step is not None and target % step == 0:
                return True
            continue
        elif "-" in part:
            low_str, high_str = part.split("-", 1)
            low = int(low_str)
            high = int(high_str)
        else:
            low = int(part)
            high = low

        if low <= target <= high:
            if step is not None:
                if (target - low) % step == 0:
                    return True
            else:
                return True

    return False


def _next_cron_time(cron_expr: str, from_time: Optional[datetime] = None) -> datetime:
    """计算下次 cron 触发时间。

    从 from_time 的下一秒开始，逐分钟向前搜索匹配时间。

    字段顺序：分 时 日 月 星期
    星期：0=周日, 1=周一, ..., 6=周六

    Args:
        cron_expr: 标准 5 字段 cron 表达式。
        from_time: 计算的起始时间。默认为当前 UTC。

    Returns:
        下次触发的 datetime（带 UTC 时区）。

    Raises:
        ValueError: 表达式格式错误或无法找到下次触发时间。
    """
    parts = cron_expr.strip().split()
    if len(parts) != 5:
        raise ValueError(
            f"cron 表达式必须包含 5 个字段，收到 {len(parts)} 个: {cron_expr!r}"
        )

    minute_field, hour_field, dom_field, month_field, dow_field = parts

    current = from_time if from_time else local_now()
    current = current + timedelta(minutes=1)
    current = current.replace(second=0, microsecond=0)

    for _ in range(_MAX_CRON_ITERATIONS):
        # Python isoweekday(): 1=周一 ... 7=周日
        # Cron dow: 0=周日, 1=周一 ... 6=周六
        cron_dow = current.isoweekday() % 7

        if (
            _match_cron_field(minute_field, current.minute)
            and _match_cron_field(hour_field, current.hour)
            and _match_cron_field(dom_field, current.day)
            and _match_cron_field(month_field, current.month)
            and _match_cron_field(dow_field, cron_dow)
        ):
            return current

        current += timedelta(minutes=1)

    raise ValueError(f"无法为 cron 表达式找到下次执行时间: {cron_expr!r}")


def _next_interval_time(interval_seconds: int, from_time: Optional[datetime] = None) -> datetime:
    """计算下次间隔触发时间。

    Args:
        interval_seconds: 秒数间隔。
        from_time: 起始时间。默认为当前本地时间。

    Returns:
        下次触发的 datetime（保持 from_time 的时区）。
    """
    if from_time is not None:
        return from_time + timedelta(seconds=interval_seconds)
    return local_now() + timedelta(seconds=interval_seconds)


# ---------------------------------------------------------------------------
# CronJobStore
# ---------------------------------------------------------------------------


class CronJobStore:
    """定时任务持久化存储。

    任务存储于 JSON 文件中，支持 cron 表达式和固定间隔两种调度模式。
    输出保存到 ``<cron_dir>/output/<job_id>/<timestamp>.md``。

    线程安全：所有写入操作由内部锁保护。

    Usage::

        store = CronJobStore(Path("~/.devai/cron"))
        job = store.create_job(
            name="日报",
            description="每日生成工作总结",
            prompt="总结今天的代码提交...",
            schedule={"type": "cron", "value": "0 18 * * 1-5"},
        )
    """

    def __init__(self, cron_dir: Path) -> None:
        """初始化 CronJobStore。

        Args:
            cron_dir: 存储任务数据和输出的根目录。
        """
        self._cron_dir = Path(cron_dir)
        self._cron_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

        self._jobs_path = self._cron_dir / _JOBS_FILE
        self._heartbeat_path = self._cron_dir / _HEARTBEAT_FILE
        self._output_dir = self._cron_dir / _OUTPUT_DIR

        logger.debug("CronJobStore 已初始化: %s", self._cron_dir)

    # ── 内部读写 ──

    def _load_jobs(self) -> dict[str, dict]:
        """从 JSON 文件加载所有任务。

        Returns:
            ``{job_id: job_dict, ...}`` 格式的字典。
        """
        data = load_json(self._jobs_path, default={})
        if not isinstance(data, dict):
            return {}
        return data

    def _save_jobs(self, jobs: dict[str, dict]) -> None:
        """保存所有任务到 JSON 文件。"""
        save_json(self._jobs_path, jobs)

    # ── 计算下次运行时间 ──

    @staticmethod
    def _parse_interval_seconds(value: Any) -> int:
        """解析 interval 值（秒数 int 或 "30m"/"2h"/"1d" 字符串）→ 秒。"""
        if isinstance(value, int):
            return value
        s = str(value).strip().lower()
        if not s:
            raise ValueError(f"无效的 interval: {value!r}")
        # 纯数字 = 秒（兼容旧数据）
        if s.isdigit():
            return int(s)
        # 带单位：m/h/d
        unit_map = {"m": 60, "h": 3600, "d": 86400, "s": 1}
        unit = s[-1]
        if unit not in unit_map:
            raise ValueError(f"无效的 interval 单位: {value!r}（支持 s/m/h/d）")
        num = s[:-1]
        if not num.isdigit():
            raise ValueError(f"无效的 interval: {value!r}")
        return int(num) * unit_map[unit]

    @staticmethod
    def _parse_oneshot(value: Any, from_time: Optional[datetime] = None) -> datetime:
        """解析 one-shot 调度：ISO 时间戳或相对时长（"30m"/"2h"/"1d"）。"""
        base = from_time or local_now()
        s = str(value).strip()
        if not s:
            raise ValueError("one-shot 调度值为空")
        # 相对时长：数字+单位（30m/2h/1d）
        if s[-1].lower() in ("m", "h", "d", "s") and s[:-1].isdigit():
            secs = CronJobStore._parse_interval_seconds(s)
            return base + timedelta(seconds=secs)
        # ISO 时间戳
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            raise ValueError(f"无效的 one-shot 时间: {s!r}（用 ISO 时间或 30m/2h/1d）")

    @staticmethod
    def _compute_next_run(schedule: dict, from_time: Optional[datetime] = None) -> datetime:
        """根据调度配置计算下次运行时间。

        Args:
            schedule: ``{"type": "cron"|"interval"|"oneshot", "value": ...}``。
                - cron: 5 字段表达式，如 "0 9 * * *"
                - interval: 秒数 int 或 "30m"/"2h"/"1d"（支持每隔 N 天）
                - oneshot: ISO 时间戳或相对时长 "30m"/"2h"/"1d"
            from_time: 计算起点。默认为当前 UTC。

        Returns:
            下次触发的 datetime。

        Raises:
            ValueError: 调度类型未知或值无效。
        """
        schedule_type = schedule.get("type", "cron")
        value = schedule.get("value", "")

        if schedule_type == "cron":
            return _next_cron_time(str(value), from_time)
        elif schedule_type == "interval":
            return _next_interval_time(CronJobStore._parse_interval_seconds(value), from_time)
        elif schedule_type == "oneshot":
            return CronJobStore._parse_oneshot(value, from_time)
        else:
            raise ValueError(f"不支持的调度类型: {schedule_type!r}")

    # ── 公共 API ──

    def create_job(
        self,
        name: str,
        description: str,
        prompt: str,
        schedule: dict,
        *,
        delivery: str = "origin",
        enabled: bool = True,
        repeat_times: Optional[int] = None,
    ) -> dict:
        """创建定时任务。

        Args:
            name: 任务名称。
            description: 任务描述。
            repeat_times: 可选，最多执行 N 次后自动停用（0/None = 无限）。
            prompt: 要执行的提示词。
            schedule: 调度配置，
                      格式：``{"type": "cron", "value": "0 9 * * *"}``
                      或 ``{"type": "interval", "value": 3600}``。
            delivery: 输出交付目标
                      （如 ``"origin"``, ``"local"``, ``"wecom:home"``）。
            enabled: 是否默认启用。

        Returns:
            创建的任务字典。

        Raises:
            ValueError: 调度类型不支持。
        """
        now = local_now()
        job_id = uuid.uuid4().hex[:12]

        # 计算首次运行时间
        next_run = self._compute_next_run(schedule)

        job: dict[str, Any] = {
            "id": job_id,
            "name": name,
            "description": description,
            "prompt": prompt,
            "schedule": schedule,
            "delivery": delivery,
            "enabled": enabled,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "last_run_at": None,
            "next_run_at": next_run.isoformat(),
            "run_count": 0,
            "success_count": 0,
            "fail_count": 0,
            "last_error": None,
            "max_retries": _DEFAULT_MAX_RETRIES,
            "repeat_times": repeat_times,
            "runs": [],
        }

        with self._lock:
            jobs = self._load_jobs()
            jobs[job_id] = job
            self._save_jobs(jobs)

        logger.info("创建定时任务 %s (%s): %s", job_id, name, schedule)
        return dict(job)

    def get_job(self, job_id: str) -> Optional[dict]:
        """按 ID 获取任务。

        Args:
            job_id: 任务 ID。

        Returns:
            任务字典，不存在时返回 None。
        """
        jobs = self._load_jobs()
        job = jobs.get(job_id)
        return dict(job) if job else None

    def list_jobs(self, enabled_only: bool = False) -> list[dict]:
        """列出所有任务。

        Args:
            enabled_only: 若为 True，仅返回已启用的任务。

        Returns:
            任务字典列表，按创建时间降序排列。
        """
        jobs = self._load_jobs()
        result = [dict(j) for j in jobs.values()]

        if enabled_only:
            result = [j for j in result if j.get("enabled", True)]

        result.sort(key=lambda j: j.get("created_at", ""), reverse=True)
        return result

    def update_job(self, job_id: str, updates: dict) -> dict:
        """更新任务的部分字段。

        可更新的字段：name, description, prompt, schedule, delivery, enabled。

        Args:
            job_id: 任务 ID。
            updates: 要更新的字段字典。

        Returns:
            更新后的任务字典。

        Raises:
            KeyError: 任务 ID 不存在。
        """
        updateable = {
            "name", "description", "prompt", "schedule",
            "delivery", "enabled", "max_retries", "repeat_times",
        }
        now = local_now()

        with self._lock:
            jobs = self._load_jobs()
            if job_id not in jobs:
                raise KeyError(f"任务不存在: {job_id}")

            job = jobs[job_id]
            for key, value in updates.items():
                if key in updateable:
                    job[key] = value

            # 如果 schedule 更新了，重新计算下次运行时间
            if "schedule" in updates:
                try:
                    next_run = self._compute_next_run(job["schedule"])
                    job["next_run_at"] = next_run.isoformat()
                except ValueError:
                    pass

            job["updated_at"] = now.isoformat()
            self._save_jobs(jobs)

        logger.info("已更新定时任务 %s: %s", job_id, list(updates.keys()))
        return dict(job)

    def delete_job(self, job_id: str) -> bool:
        """删除任务。

        Args:
            job_id: 任务 ID。

        Returns:
            ``True`` 如果任务存在并被删除，``False`` 如果不存在。
        """
        with self._lock:
            jobs = self._load_jobs()
            if job_id not in jobs:
                return False
            del jobs[job_id]
            self._save_jobs(jobs)

        logger.info("已删除定时任务 %s", job_id)
        return True

    def get_due_jobs(self) -> list[dict]:
        """获取所有到期的任务（next_run <= now 且已启用）。

        Returns:
            到期任务字典列表。
        """
        now = local_now()
        jobs = self._load_jobs()
        due: list[dict] = []

        for job in jobs.values():
            if not job.get("enabled", True):
                continue

            next_run_str = job.get("next_run_at")
            if not next_run_str:
                continue

            try:
                next_run = datetime.fromisoformat(next_run_str)
                # 确保时区感知：无 tzinfo 的旧数据（历史 UTC 存储）补本地时区
                if next_run.tzinfo is None:
                    next_run = next_run.replace(tzinfo=get_local_tz())
            except (ValueError, TypeError):
                logger.warning(
                    "任务 %s 的 next_run_at 无效: %s",
                    job.get("id"), next_run_str,
                )
                continue

            if next_run <= now:
                due.append(dict(job))

        return due

    def mark_completed(
        self,
        job_id: str,
        success: bool,
        output: str = "",
        error: str = "",
    ) -> None:
        """标记任务完成并计算下次运行时间。

        根据任务的 schedule 计算 next_run_at。
        如果任务执行失败，增加失败计数并记录错误。

        Args:
            job_id: 任务 ID。
            success: 执行是否成功。
            output: 输出文本。
            error: 错误信息（失败时）。
        """
        now = local_now()

        with self._lock:
            jobs = self._load_jobs()
            if job_id not in jobs:
                logger.warning("mark_completed: 任务不存在 %s", job_id)
                return

            job = jobs[job_id]

            # 记录执行
            job["last_run_at"] = now.isoformat()
            job["run_count"] = job.get("run_count", 0) + 1

            if success:
                job["success_count"] = job.get("success_count", 0) + 1
                job["last_error"] = None
            else:
                job["fail_count"] = job.get("fail_count", 0) + 1
                job["last_error"] = error[:2000] if error else "Unknown error"

            # 记录执行历史（Hermes runs 台账）
            run_rec = {
                "ts": now.isoformat(),
                "success": bool(success),
                "output": (output or "")[:2000],
                "error": (error or "")[:500],
            }
            runs = job.get("runs") or []
            runs.insert(0, run_rec)
            job["runs"] = runs[:50]  # 最多保留 50 条

            # 计算下次运行时间（oneshot 跑完自动停用；repeat.times 跑满自动停）
            should_disable = False
            schedule_type = job.get("schedule", {}).get("type", "cron")
            if schedule_type == "oneshot":
                should_disable = True  # 一次性任务跑完即止
            else:
                repeat_times = job.get("repeat_times")
                if repeat_times and int(repeat_times) > 0:
                    if job.get("run_count", 0) >= int(repeat_times):
                        should_disable = True  # 跑满指定次数

            if should_disable:
                job["enabled"] = False
                job["next_run_at"] = None
                logger.info("定时任务 %s 已完成（%s），自动停用", job_id,
                            "一次性" if schedule_type == "oneshot" else f"跑满 {repeat_times} 次")
            else:
                try:
                    next_run = self._compute_next_run(job["schedule"], from_time=now)
                    job["next_run_at"] = next_run.isoformat()
                except ValueError as exc:
                    logger.error(
                        "无法计算任务 %s 的下次运行时间: %s", job_id, exc,
                    )
                    # 保持当前 next_run_at 不变

            job["updated_at"] = now.isoformat()
            self._save_jobs(jobs)

        # 保存输出
        if output:
            self.save_output(job_id, now.isoformat(), output, success, error)

        status = "成功" if success else "失败"
        logger.info("定时任务 %s 已完成 (%s)", job_id, status)

    def save_output(
        self,
        job_id: str,
        timestamp: str,
        output: str,
        success: bool,
        error: str = "",
    ) -> Path:
        """保存任务输出到文件。

        输出路径：``<cron_dir>/output/<job_id>/<timestamp>.md``

        Args:
            job_id: 任务 ID。
            timestamp: 时间戳字符串（用作文件名）。
            success: 执行是否成功。
            output: 输出文本。
            error: 错误信息。

        Returns:
            输出文件的 Path。
        """
        output_dir = self._output_dir / job_id
        output_dir.mkdir(parents=True, exist_ok=True)

        # 将时间戳转换为安全的文件名
        safe_ts = timestamp.replace(":", "-").replace(".", "-")
        output_path = output_dir / f"{safe_ts}.md"

        # 构建 Markdown 内容
        status = "SUCCESS" if success else "FAILED"
        lines = [
            f"# 任务输出 — {job_id}",
            "",
            f"- **状态**: {status}",
            f"- **时间**: {timestamp}",
        ]
        if error:
            lines.append(f"- **错误**: {error}")
        lines.append("")
        lines.append("---")
        lines.append("")
        lines.append(output)

        content = "\n".join(lines)
        atomic_replace(output_path, content)

        logger.debug("任务输出已保存: %s", output_path)
        return output_path

    # ── Heartbeat ──

    def touch_heartbeat(self) -> None:
        """更新心跳时间戳，表明 Cron 调度器正在运行。"""
        now_ts = str(time.time())
        try:
            self._heartbeat_path.write_text(now_ts, encoding="utf-8")
        except OSError as exc:
            logger.warning("无法写入心跳文件: %s", exc)

    def get_heartbeat_age(self) -> float:
        """返回最近心跳距今的秒数。

        Returns:
            秒数。若从未有心跳记录，返回一个很大的值。
        """
        if not self._heartbeat_path.is_file():
            return float("inf")

        try:
            heartbeat_ts = float(
                self._heartbeat_path.read_text(encoding="utf-8").strip()
            )
            return time.time() - heartbeat_ts
        except (ValueError, OSError):
            return float("inf")

    def is_heartbeat_alive(self, max_age_seconds: float = 120.0) -> bool:
        """检查心跳是否在最近 N 秒内更新过。

        Args:
            max_age_seconds: 最大允许的心跳间隔（默认 120 秒）。

        Returns:
            ``True`` 如果心跳在有效期内。
        """
        return self.get_heartbeat_age() <= max_age_seconds

    # ── 输出管理 ──

    def get_output_files(self, job_id: str) -> list[Path]:
        """获取任务的所有输出文件路径。

        Args:
            job_id: 任务 ID。

        Returns:
            Path 列表，按文件名降序排列（最新的在前）。
        """
        output_dir = self._output_dir / job_id
        if not output_dir.is_dir():
            return []
        files = sorted(output_dir.glob("*.md"), reverse=True)
        return files

    def read_output(self, job_id: str, filename: str) -> Optional[str]:
        """读取任务的某次输出内容。

        Args:
            job_id: 任务 ID。
            filename: 输出文件名
                      （如 ``2026-07-26T09-00-00+00-00.md``）。

        Returns:
            输出文件内容，不存在时返回 None。
        """
        path = self._output_dir / job_id / filename
        if not path.is_file():
            return None
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return None

    def prune_outputs(self, job_id: str, keep: int = 50) -> int:
        """清理旧输出，仅保留最近 N 个文件。

        Args:
            job_id: 任务 ID。
            keep: 保留的文件数。

        Returns:
            删除的文件数。
        """
        files = self.get_output_files(job_id)
        if len(files) <= keep:
            return 0

        removed = 0
        for f in files[keep:]:
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass

        if removed > 0:
            logger.info(
                "已清理 %s 任务的 %d 个旧输出文件", job_id, removed,
            )

        return removed

    @property
    def cron_dir(self) -> Path:
        """返回 cron 数据根目录。"""
        return self._cron_dir
