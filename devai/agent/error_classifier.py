"""统一 LLM 错误分类器（参考 Hermes agent/error_classifier.py）。

把分散的异常处理整合为单一决策：分类 → 决定 retry / compress / abort，
并区分"该不该记熔断"——auth 类错误不会自己恢复，触发熔断会把"换 key 就好"
误判成"服务故障"而冷却拒绝调用。瞬时错误重试**不**记熔断，最终失败才记。
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Optional


class ErrorReason(str, enum.Enum):
    """失败原因枚举（DevAI 精简版，对应 Hermes FailoverReason 的子集）。"""

    RATE_LIMIT = "rate_limit"          # 429 限流 — 退避重试
    AUTH = "auth"                      # 401/403 认证 — 不重试、不记熔断
    CONTEXT_OVERFLOW = "context_overflow"  # 上下文超限 — 压缩后重试
    PAYLOAD = "payload"                # 413 载荷过大 — 压缩后重试
    SERVER = "server"                  # 5xx 服务端 — 重试
    NETWORK = "network"                # 连接/超时 — 重试
    OTHER = "other"                    # 未知 — 重试


@dataclass
class ClassifiedError:
    """结构化分类结果，重试循环据此决策（不再二次分类）。"""

    reason: ErrorReason
    retryable: bool = True
    should_record_failure: bool = True  # auth 类 False（won't recover，别误判熔断）
    action: str = "retry"               # "retry" | "compress" | "abort"
    message: str = ""

    @property
    def is_auth(self) -> bool:
        return self.reason == ErrorReason.AUTH


# litellm 异常类型（懒加载；import 失败回退 None → 走消息匹配）
_LITELLM_TYPES: Optional[dict] = None


def _litellm_type(name: str):
    global _LITELLM_TYPES
    if _LITELLM_TYPES is None:
        _LITELLM_TYPES = {}
        try:
            import litellm.exceptions as _le

            for _n in (
                "RateLimitError", "AuthenticationError",
                "ContextWindowExceededError", "InternalServerError",
                "APIConnectionError",
            ):
                _LITELLM_TYPES[_n] = getattr(_le, _n, None)
        except Exception:
            _LITELLM_TYPES = {}
    return _LITELLM_TYPES.get(name)


def _matches(exc: Exception, *names: str) -> bool:
    """检查异常是否命中任一 litellm 异常类型名（类型不可用时返回 False）。"""
    for n in names:
        cls = _litellm_type(n)
        if cls is not None and isinstance(exc, cls):
            return True
    return False


def classify_api_error(exc: Exception) -> ClassifiedError:
    """分类 LLM API 异常。

    优先按 litellm.exceptions 类型识别，其次按中英文错误消息子串匹配
    （litellm 常把 provider 错误包装成普通 Exception，只能靠消息）。
    """
    message = str(exc)
    low = message.lower()

    # ── 按异常类型 ──
    if _matches(exc, "RateLimitError"):
        return ClassifiedError(ErrorReason.RATE_LIMIT, retryable=True, action="retry", message=message)
    if _matches(exc, "AuthenticationError"):
        return ClassifiedError(
            ErrorReason.AUTH, retryable=False, should_record_failure=False,
            action="abort", message=message,
        )
    if _matches(exc, "ContextWindowExceededError"):
        return ClassifiedError(ErrorReason.CONTEXT_OVERFLOW, retryable=True, action="compress", message=message)
    if _matches(exc, "InternalServerError"):
        return ClassifiedError(ErrorReason.SERVER, retryable=True, action="retry", message=message)
    if _matches(exc, "APIConnectionError"):
        return ClassifiedError(ErrorReason.NETWORK, retryable=True, action="retry", message=message)

    # ── 按消息子串兜底（中英） ──
    if any(k in low for k in (
        "上下文超限", "超出上下文", "context window", "maximum context",
        "token 长度", "too long", "max context", "context length",
    )):
        return ClassifiedError(ErrorReason.CONTEXT_OVERFLOW, retryable=True, action="compress", message=message)
    if any(k in low for k in (
        "rate limit", "429", "限流", "请求过于频繁", "too many requests",
    )):
        return ClassifiedError(ErrorReason.RATE_LIMIT, retryable=True, action="retry", message=message)
    if any(k in low for k in (
        "invalid api key", "authentication", "认证失败", "401", "unauthorized",
        "403", "api key", "apikey", "认证",
    )):
        return ClassifiedError(
            ErrorReason.AUTH, retryable=False, should_record_failure=False,
            action="abort", message=message,
        )
    if any(k in low for k in (
        "connection", "connect error", "网络", "timeout", "超时", "closed",
        "resolve", "ssl",
    )):
        return ClassifiedError(ErrorReason.NETWORK, retryable=True, action="retry", message=message)
    if any(k in low for k in ("internal server", "500", "502", "503", "bad gateway")):
        return ClassifiedError(ErrorReason.SERVER, retryable=True, action="retry", message=message)
    if any(k in low for k in ("413", "payload", "too large")):
        return ClassifiedError(ErrorReason.PAYLOAD, retryable=True, action="compress", message=message)

    return ClassifiedError(ErrorReason.OTHER, retryable=True, action="retry", message=message)


def should_retry(cls: ClassifiedError, attempt: int, max_retries: int = 2) -> bool:
    """判断是否值得继续重试。auth 永不重试；瞬时错误尝试上限内重试。"""
    return cls.retryable and attempt <= max_retries


def backoff_seconds(attempt: int) -> float:
    """指数退避：1 * 2**attempt，上限 4s。"""
    return min(1.0 * (2 ** max(attempt, 1)), 4.0)
