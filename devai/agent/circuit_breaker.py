"""熔断器 — 外部调用保护（LLM / 搜索 / MCP / 视觉）。

标准三态熔断：连续失败 N 次 → OPEN（冷却期内**快速失败**不真调外部 API）→
冷却后转 HALF_OPEN 放行一个探测请求 → 成功则回 CLOSED、失败则重开。

**为什么要熔断**：服务不可用时（DeepSeek 宕机/限流、搜索挂、MCP 断连），
裸调用每次都等满超时（LLM 甚至无超时），浪费请求额度、拖慢所有用户。
熔断打开后调用在毫秒级快速返回友好错误，不再撞坏掉的 API。

**四类分桶隔离**：llm / search / mcp / vision——一类失败不拖累其他类。
（OCR 是本地 CPU 无网络，不熔断。）

线程安全：threading.Lock（同步 describe_image 与异步 pool 共用同一批桶）。
用法::

    from devai.agent.circuit_breaker import get_breaker, CircuitOpenError

    breaker = get_breaker("llm")
    try:
        breaker.before_call()
    except CircuitOpenError as e:
        return f"服务暂不可用（熔断保护），请稍后再试。{e}"
    try:
        result = await call_external(...)
        breaker.record_success()
        return result
    except Exception:
        breaker.record_failure(e)
        raise
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

# 状态常量
STATE_CLOSED = "closed"
STATE_OPEN = "open"
STATE_HALF_OPEN = "half_open"

# 默认参数（可用环境变量覆盖）
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_COOLDOWN_SECONDS = 30


class CircuitOpenError(Exception):
    """熔断打开时快速失败。

    Args:
        bucket: 熔断的调用类别名（llm/search/mcp/vision）。
        cooldown_left: 距冷却结束剩余秒数。
    """

    def __init__(self, bucket: str, cooldown_left: float) -> None:
        self.bucket = bucket
        self.cooldown_left = cooldown_left
        super().__init__(
            f"{bucket} 服务连续失败已触发熔断保护，"
            f"约 {cooldown_left:.0f} 秒后再试"
        )


class CircuitBreaker:
    """单个类别的熔断器状态机。

    状态流转：CLOSED --连续失败>=阈值--> OPEN --冷却结束--> HALF_OPEN
            --探测成功--> CLOSED / --探测失败--> OPEN（重计冷却）。
    """

    def __init__(
        self,
        name: str,
        failure_threshold: Optional[int] = None,
        cooldown_seconds: Optional[float] = None,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold if failure_threshold is not None else DEFAULT_FAILURE_THRESHOLD
        self.cooldown_seconds = cooldown_seconds if cooldown_seconds is not None else DEFAULT_COOLDOWN_SECONDS
        self._lock = threading.Lock()
        self._state = STATE_CLOSED
        self._consecutive_failures = 0
        self._opened_at: Optional[float] = None
        self._trial_in_flight = False  # HALF_OPEN 只放行一个探测

    @property
    def state(self) -> str:
        with self._lock:
            return self._current_state()

    def _current_state(self) -> str:
        """计算当前有效状态（OPEN 冷却结束自动转 HALF_OPEN）。"""
        if self._state == STATE_OPEN and self._opened_at is not None:
            if time.time() - self._opened_at >= self.cooldown_seconds:
                return STATE_HALF_OPEN
        return self._state

    def before_call(self) -> None:
        """调用外部 API 前检查。熔断打开且未过冷却 → 抛 CircuitOpenError。

        OPEN 冷却结束 → 首次调用转 HALF_OPEN 放行（探测）；半开期间
        只允许一个探测在飞，其余快速失败（避免雪崩）。
        """
        with self._lock:
            cur = self._current_state()
            if cur == STATE_CLOSED:
                return
            if cur == STATE_HALF_OPEN:
                if self._trial_in_flight:
                    cooldown_left = self._cooldown_left_locked()
                    raise CircuitOpenError(self.name, cooldown_left)
                self._trial_in_flight = True
                return
            # OPEN 且冷却中 → 快速失败
            cooldown_left = self._cooldown_left_locked()
            raise CircuitOpenError(self.name, cooldown_left)

    def _cooldown_left_locked(self) -> float:
        if self._opened_at is None:
            return 0.0
        return max(0.0, self.cooldown_seconds - (time.time() - self._opened_at))

    def record_success(self) -> None:
        """调用成功：重置连续失败计数，回到 CLOSED（半开探测成功也回）。"""
        with self._lock:
            if self._state != STATE_CLOSED:
                logger.info(
                    "熔断器 %s: 调用成功，状态 %s → closed",
                    self.name, self._state,
                )
            self._state = STATE_CLOSED
            self._consecutive_failures = 0
            self._opened_at = None
            self._trial_in_flight = False

    def record_failure(self, exc: Optional[BaseException] = None) -> None:
        """调用失败：累加连续失败；达阈值 → OPEN（记录打开时间）。

        半开探测失败 → 立刻重开（不等再累积）。
        """
        with self._lock:
            if self._state == STATE_HALF_OPEN:
                self._state = STATE_OPEN
                self._opened_at = time.time()
                self._consecutive_failures = 1
                self._trial_in_flight = False
                logger.warning("熔断器 %s: 半开探测失败，重新熔断", self.name)
                return
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.failure_threshold:
                self._state = STATE_OPEN
                self._opened_at = time.time()
                self._trial_in_flight = False
                logger.warning(
                    "熔断器 %s: 连续 %d 次失败，熔断打开（冷却 %ds）",
                    self.name, self._consecutive_failures, int(self.cooldown_seconds),
                )
            elif exc is not None:
                logger.debug("熔断器 %s: 失败 %d/%d", self.name, self._consecutive_failures, self.failure_threshold)

    def status(self) -> dict:
        """当前状态快照（供状态栏/日志观测）。"""
        with self._lock:
            return {
                "name": self.name,
                "state": self._current_state(),
                "failures": self._consecutive_failures,
                "threshold": self.failure_threshold,
                "cooldown_seconds": int(self.cooldown_seconds),
                "cooldown_left": int(self._cooldown_left_locked()),
            }


# ── 模块级：按桶分组的单例（同 status_bar 模式）────────────────────────────

_breakers: dict[str, CircuitBreaker] = {}
_breakers_lock = threading.Lock()


def get_breaker(bucket: str) -> CircuitBreaker:
    """获取某类调用的熔断器（懒创建）。bucket: llm / search / mcp / vision。"""
    with _breakers_lock:
        br = _breakers.get(bucket)
        if br is None:
            threshold = _env_int("DEVAI_CIRCUIT_FAILURE_THRESHOLD", DEFAULT_FAILURE_THRESHOLD)
            cooldown = _env_float("DEVAI_CIRCUIT_COOLDOWN_SECONDS", DEFAULT_COOLDOWN_SECONDS)
            br = CircuitBreaker(bucket, failure_threshold=threshold, cooldown_seconds=cooldown)
            _breakers[bucket] = br
        return br


def all_breakers_status() -> dict[str, dict]:
    """所有熔断器状态（状态栏/诊断用）。"""
    with _breakers_lock:
        buckets = list(_breakers.keys())
    return {b: _breakers[b].status() for b in buckets}


def _env_int(key: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(key, str(default))))
    except (TypeError, ValueError):
        return default


def _env_float(key: str, default: float) -> float:
    try:
        return max(1.0, float(os.environ.get(key, str(default))))
    except (TypeError, ValueError):
        return default
