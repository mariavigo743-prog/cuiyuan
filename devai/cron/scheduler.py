"""定时任务调度器 — 后台 Ticker。

参考 Hermes cron/scheduler.py：
  - 每 60 秒 tick 一次
  - 检查到期任务
  - 在后台线程/进程中执行任务
  - 文件锁保证只有一个 ticker 在运行
  - 心跳文件用于健康监测
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from devai.cron.tz import local_fromtimestamp, local_now

from devai.cron.jobs import CronJobStore
from devai.utils import get_cron_dir

logger = logging.getLogger(__name__)

TICK_INTERVAL_SECONDS = 60
TICKER_TIMEOUT_SECONDS = 600  # 单个任务超时（秒）
LOCK_POLL_INTERVAL = 5  # 等待锁时的轮询间隔（秒）
LOCK_ACQUIRE_TIMEOUT = 15  # 获取锁的最大等待时间（秒）—— 防止卡死实例阻塞启动


# ---------------------------------------------------------------------------
# 跨进程文件锁
# ---------------------------------------------------------------------------

def _acquire_file_lock(lock_path: Path) -> Optional[Any]:
    """获取跨进程文件锁。

    在 Windows 上使用 msvcrt 锁定，Unix 上使用 fcntl 锁定。
    返回一个不透明锁对象，释放时传入 release_file_lock。

    Returns:
        锁对象，若无法立即获取则返回 None。
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except (OSError, IOError):
        try:
            os.close(fd)
        except Exception:
            pass
        return None


def _release_file_lock(fd: Any) -> None:
    """释放跨进程文件锁。"""
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass
    finally:
        try:
            os.close(fd)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# CronScheduler
# ---------------------------------------------------------------------------


class CronScheduler:
    """定时任务调度器。

    作为 daemon 线程运行，周期性检查并触发到期任务。

    用法::

        store = CronJobStore(get_cron_dir())
        scheduler = CronScheduler(cron_store=store)
        scheduler.start()

        # ... 应用运行中 ...

        status = scheduler.get_status()
        scheduler.stop()
    """

    def __init__(
        self,
        cron_store: Optional[CronJobStore] = None,
        *,
        tick_interval: int = TICK_INTERVAL_SECONDS,
        job_timeout: int = TICKER_TIMEOUT_SECONDS,
        executor: Optional[Callable[[dict], Any]] = None,
    ) -> None:
        """初始化 CronScheduler。

        Args:
            cron_store: CronJobStore 实例。若为 None，使用默认路径创建。
            tick_interval: tick 间隔秒数（默认 60）。
            job_timeout: 单个任务超时秒数（默认 600）。
            executor: 可选的任务执行回调。
                      签名为 ``def executor(job: dict) -> Any``。
                      若为 None，默认记录警告并标记失败。
        """
        self._store = cron_store or CronJobStore(get_cron_dir())
        self._tick_interval = tick_interval
        self._job_timeout = job_timeout
        self._executor = executor

        # 运行时状态
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._tick_count = 0
        self._last_tick_at: float = 0.0
        self._last_error: Optional[str] = None
        self._lock_fd: Optional[Any] = None
        self._lock_path = self._store.cron_dir / "scheduler.lock"

        # 保护状态字段的线程锁
        self._state_lock = threading.Lock()

        logger.debug("CronScheduler 已创建 (tick_interval=%ds, timeout=%ds)",
                     tick_interval, job_timeout)

    # ── 生命周期 ──────────────────────────────────────────

    def start(self) -> None:
        """启动调度器后台线程。

        尝试获取文件锁。若锁已被其他进程持有，则阻塞等待。
        首次获取锁后立即更新心跳文件。

        Raises:
            RuntimeError: 调度器已在运行。
        """
        if self._running:
            raise RuntimeError("CronScheduler 已在运行中")

        # 获取跨进程文件锁
        logger.info("CronScheduler 正在获取文件锁: %s", self._lock_path)
        deadline = time.time() + LOCK_ACQUIRE_TIMEOUT
        while True:
            fd = _acquire_file_lock(self._lock_path)
            if fd is not None:
                self._lock_fd = fd
                logger.info("CronScheduler 已获取文件锁")
                break
            if time.time() > deadline:
                # 其他实例持有锁（可能已卡死）。放弃锁让服务照常启动，
                # 但记录警告 —— 本实例的 cron 调度器不运行。
                logger.warning(
                    "等待 cron 锁超时（>%ds），本实例调度器不运行（其他实例持有锁）",
                    LOCK_ACQUIRE_TIMEOUT,
                )
                self._lock_fd = None
                return
            logger.debug("文件锁被其他进程持有，%ds 后重试...", LOCK_POLL_INTERVAL)
            time.sleep(LOCK_POLL_INTERVAL)

        self._running = True
        self._thread = threading.Thread(
            target=self._tick_loop,
            name="cron-ticker",
            daemon=True,
        )
        self._thread.start()

        # 初始心跳
        self._store.touch_heartbeat()
        logger.info("CronScheduler 已启动 (tick_interval=%ds)", self._tick_interval)

    def stop(self, timeout: float = 5.0) -> None:
        """停止调度器。

        设置运行标志，等待后台线程结束，然后释放文件锁。

        Args:
            timeout: 等待线程结束的最大秒数。
        """
        if not self._running:
            return

        logger.info("CronScheduler 正在停止...")
        self._running = False

        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                logger.warning("CronScheduler 线程在 %.1fs 内未结束", timeout)

        # 释放文件锁
        if self._lock_fd is not None:
            _release_file_lock(self._lock_fd)
            self._lock_fd = None
            logger.debug("CronScheduler 已释放文件锁")

        self._thread = None
        logger.info("CronScheduler 已停止 (共 %d 次 tick)", self._tick_count)

    # ── Tick 循环 ─────────────────────────────────────────

    def _tick_loop(self) -> None:
        """主 tick 循环 — 在 daemon 线程中运行。

        每个周期：
        1. 等待 tick_interval 秒（可被 stop 打断）
        2. 更新心跳文件
        3. 查询到期任务
        4. 逐个执行到期任务
        """
        logger.debug("CronScheduler tick 循环已开始")

        while self._running:
            try:
                # 分段睡眠以便快速响应 stop
                elapsed = 0.0
                while elapsed < self._tick_interval and self._running:
                    time.sleep(1.0)
                    elapsed += 1.0

                if not self._running:
                    break

                self._perform_tick()

            except Exception:
                logger.exception("CronScheduler tick 循环异常")
                self._last_error = f"tick_loop 异常: {sys.exc_info()[1]}"
                # 短暂等待后继续
                time.sleep(5.0)

        logger.debug("CronScheduler tick 循环已退出")

    def _perform_tick(self) -> None:
        """执行一次 tick：检查并触发到期任务。"""
        self._tick_count += 1
        self._last_tick_at = time.time()

        # 更新心跳
        self._store.touch_heartbeat()

        # 获取到期任务
        try:
            due_jobs = self._store.get_due_jobs()
        except Exception:
            logger.exception("获取到期任务失败")
            self._last_error = f"获取到期任务失败: {sys.exc_info()[1]}"
            return

        if not due_jobs:
            return

        logger.info("Tick #%d: 发现 %d 个到期任务", self._tick_count, len(due_jobs))

        for job in due_jobs:
            if not self._running:
                break
            job_id = job.get("id", "?")
            job_name = job.get("name", "?")
            try:
                logger.info("正在执行定时任务: %s (%s)", job_id, job_name)
                self._execute_job_sync(job)
            except Exception:
                logger.exception("执行定时任务 %s 时发生未捕获异常", job_id)
                try:
                    self._store.mark_completed(
                        job_id,
                        success=False,
                        error=f"未捕获异常: {sys.exc_info()[1]}",
                    )
                except Exception:
                    logger.exception("标记任务 %s 失败时出错", job_id)

    # ── 任务执行 ──────────────────────────────────────────

    def _execute_job_sync(self, job: dict) -> None:
        """同步执行单个定时任务的包装。

        在新线程中异步执行任务，带超时保护。
        任务完成后调用 mark_completed。

        Args:
            job: 任务字典。
        """
        job_id = job.get("id", "?")
        job_name = job.get("name", "")
        result_container: dict[str, Any] = {"success": False, "output": "", "error": ""}

        def _target() -> None:
            try:
                self._run_job(job, result_container)
            except Exception as exc:
                result_container["success"] = False
                result_container["error"] = str(exc)

        thread = threading.Thread(
            target=_target,
            name=f"cron-job-{job_id}",
            daemon=True,
        )
        thread.start()
        thread.join(timeout=self._job_timeout)

        if thread.is_alive():
            # 超时 —— 线程作为 daemon 会被主进程回收，但我们记录超时
            logger.error("定时任务 %s 超时 (%.0fs)，标记为失败",
                         job_id, self._job_timeout)
            self._store.mark_completed(
                job_id,
                success=False,
                error=f"任务执行超时 ({self._job_timeout}s)",
            )
            self._emit_job_hook(
                job_id, job_name, False, "", f"任务执行超时 ({self._job_timeout}s)",
            )
            return

        # 正常完成
        success = result_container["success"]
        output = result_container.get("output", "")
        error = result_container.get("error", "")

        self._store.mark_completed(
            job_id,
            success=success,
            output=str(output) if output else "",
            error=str(error) if error else "",
        )
        # 任务完成 → 触发 cron.complete 钩子（推送结果到 webhook / 消息平台）
        self._emit_job_hook(job_id, job_name, success, output, error)

    @staticmethod
    def _emit_job_hook(
        job_id: str,
        job_name: str,
        success: bool,
        output: str,
        error: str,
    ) -> None:
        """触发 ``cron.complete`` 钩子，便于把任务结果推送到外部。

        用户在 hooks 面板配置 ``cron.complete`` → webhook/command 即可收到
        任务完成通知（例如企业微信/飞书机器人、Server酱等）。
        """
        try:
            from devai.hooks.store import emit as emit_hook

            emit_hook(
                "cron.complete",
                job_id=job_id,
                job_name=job_name or "",
                success=bool(success),
                output=(output or "")[:1000],
                error=(error or "")[:500],
                completed_at=local_now().isoformat(),
            )
        except Exception:
            logger.debug("cron.complete 钩子触发失败", exc_info=True)

    def _run_job(self, job: dict, result: dict[str, Any]) -> None:
        """实际执行任务逻辑。

        优先使用注入的 executor 回调，否则尝试作为 asyncio 协程执行。

        Args:
            job: 任务字典。
            result: 用于存放执行结果的字典（原地修改）。
        """
        if self._executor is not None:
            # 使用外部注入的执行器
            output = self._executor(job)
            text = str(output) if output else ""
            # executor 约定：返回 "[执行失败: ...]" 前缀视为失败
            # （否则 executor 内部报错会被当成成功，前端显示错误但标记成功）
            if text.startswith("[执行失败") or text.startswith("[执行超时]"):
                result["success"] = False
                result["output"] = ""
                result["error"] = text
                return
            result["success"] = True
            result["output"] = text
            return

        # 默认行为：尝试通过 asyncio 运行 _execute_job_async
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            # 运行中的事件循环 —— 在新线程中创建新循环
            fut_result: dict[str, Any] = {}

            def _run_async() -> None:
                new_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(new_loop)
                try:
                    new_loop.run_until_complete(
                        self._execute_job_async(job, fut_result)
                    )
                finally:
                    new_loop.close()

            t = threading.Thread(target=_run_async, daemon=True)
            t.start()
            t.join(timeout=self._job_timeout)
            if t.is_alive():
                result["success"] = False
                result["error"] = "Async execution timeout"
            else:
                result["success"] = fut_result.get("success", False)
                result["output"] = fut_result.get("output", "")
                result["error"] = fut_result.get("error", "")
        else:
            # 没有运行中的事件循环，直接使用当前线程
            async_result = asyncio.run(self._execute_job_async(job, {}))
            result["success"] = async_result.get("success", False)
            result["output"] = async_result.get("output", "")
            result["error"] = async_result.get("error", "")

    async def _execute_job_async(
        self, job: dict, result: dict[str, Any]
    ) -> dict[str, Any]:
        """异步执行单个定时任务。

        默认实现记录警告。外部应注入 executor 或子类覆盖此方法。

        Args:
            job: 任务字典。
            result: 结果容器。

        Returns:
            包含 success/output/error 的字典。
        """
        job_id = job.get("id", "?")
        job_name = job.get("name", "?")
        prompt = job.get("prompt", "")

        logger.warning(
            "未配置 executor，任务 %s (%s) 将跳过执行。"
            "请注入 executor 回调或继承 CronScheduler 覆盖 _execute_job_async。",
            job_id, job_name,
        )

        return {
            "success": False,
            "output": "",
            "error": (
                "未配置 executor。"
                "请在创建 CronScheduler 时传入 executor= 回调，"
                "或继承 CronScheduler 并覆盖 _execute_job_async() 方法。"
            ),
        }

    # ── 手动触发 ──────────────────────────────────────────

    def run_job_now(self, job: dict, store: Optional[Any] = None) -> dict[str, Any]:
        """手动立即运行一个定时任务（同步，等待结果）。

        复用 _run_job 的执行管线（注入的 executor 或 asyncio 回退），
        返回任务执行结果。用于前端"立即运行"按钮。

        与自动 tick 一致：完成后也调用 mark_completed（更新 last_run_at /
        历史 / 触发 cron.complete 钩子），并处理 [SILENT] 静默标记。

        Args:
            job: 任务字典。
            store: 可选，任务所属的 CronJobStore（多租户下必须传入租户 store，
                否则 mark_completed 写到全局 default store 找不到任务）。

        Returns:
            ``{"success": bool, "output": str, "error": str, "silent": bool}``
        """
        result: dict[str, Any] = {"success": False, "output": "", "error": "", "silent": False}
        try:
            self._run_job(job, result)
        except Exception as exc:
            logger.exception("手动运行任务失败: %s", job.get("id"))
            result["success"] = False
            result["error"] = str(exc)

        # [SILENT] 静默抑制：agent 返回该标记时不投递/不当作有内容
        output = result.get("output") or ""
        if "[SILENT]" in output:
            result["silent"] = True
            result["output"] = ""

        # 记录历史（与自动 tick 一致）——用调用方传入的 store（多租户）
        try:
            target = store or self._store
            target.mark_completed(
                job.get("id", ""),
                success=result.get("success", False),
                output=output,
                error=result.get("error", "") or ("" if result.get("success") else "执行失败"),
            )
        except Exception:
            logger.debug("手动运行记录历史失败", exc_info=True)
        return result

    # ── 状态报告 ──────────────────────────────────────────

    def get_status(self) -> dict:
        """返回调度器当前状态。

        Returns:
            包含以下键的字典：
            - running: 是否正在运行
            - tick_count: 已完成的 tick 次数
            - last_tick_at: 最近一次 tick 的时间戳
            - last_error: 最近一次错误信息
            - heartbeat_age: 心跳距今秒数
            - total_jobs: 总任务数
            - due_jobs: 当前到期任务数
        """
        with self._state_lock:
            running = self._running
            tick_count = self._tick_count
            last_tick_at = self._last_tick_at
            last_error = self._last_error

        heartbeat_age = self._store.get_heartbeat_age()

        try:
            all_jobs = self._store.list_jobs()
            total_jobs = len(all_jobs)
            due_jobs = len(self._store.get_due_jobs())
        except Exception:
            total_jobs = -1
            due_jobs = -1

        return {
            "running": running,
            "tick_count": tick_count,
            "last_tick_at": (
                local_fromtimestamp(last_tick_at).isoformat()
                if last_tick_at > 0
                else None
            ),
            "last_error": last_error,
            "heartbeat_age_seconds": round(heartbeat_age, 1),
            "heartbeat_alive": heartbeat_age <= 120.0,
            "total_jobs": total_jobs,
            "due_jobs": due_jobs,
            "tick_interval": self._tick_interval,
            "job_timeout": self._job_timeout,
        }

    def get_next_run_info(self) -> dict:
        """返回最近一次和下一次 tick 信息。

        Returns:
            包含以下键的字典：
            - last_tick_iso: 最近一次 tick 的 ISO 时间戳
            - next_tick_iso: 预计下一次 tick 的 ISO 时间戳
            - tick_interval: tick 间隔秒数
        """
        with self._state_lock:
            last_ts = self._last_tick_at

        if last_ts > 0:
            last_tick_iso = local_fromtimestamp(last_ts).isoformat()
            next_tick_iso = local_fromtimestamp(last_ts + self._tick_interval).isoformat()
        else:
            last_tick_iso = None
            next_tick_iso = None

        return {
            "last_tick_iso": last_tick_iso,
            "next_tick_iso": next_tick_iso,
            "tick_interval": self._tick_interval,
        }


# ---------------------------------------------------------------------------
# 便捷入口点
# ---------------------------------------------------------------------------


_scheduler_instance: Optional[CronScheduler] = None


def start_scheduler(
    cron_store: Optional[CronJobStore] = None,
    *,
    executor: Optional[Callable[[dict], Any]] = None,
) -> CronScheduler:
    """便捷入口点：创建并启动调度器。

    全局单例模式 —— 重复调用返回同一实例（若已启动则直接返回）。

    Args:
        cron_store: 可选的自定义 CronJobStore 实例。
        executor: 可选的任务执行回调。

    Returns:
        CronScheduler 实例（已启动）。

    Raises:
        RuntimeError: 若创建时发生错误。
    """
    global _scheduler_instance

    if _scheduler_instance is not None and _scheduler_instance._running:
        logger.warning("CronScheduler 已在运行中，返回现有实例")
        return _scheduler_instance

    _scheduler_instance = CronScheduler(
        cron_store=cron_store,
        executor=executor,
    )
    _scheduler_instance.start()
    return _scheduler_instance


def get_scheduler() -> Optional[CronScheduler]:
    """返回全局调度器实例（可能为 None）。"""
    return _scheduler_instance


def stop_scheduler() -> None:
    """停止全局调度器实例。"""
    global _scheduler_instance
    if _scheduler_instance is not None:
        _scheduler_instance.stop()
        _scheduler_instance = None
