"""统一 LLM 错误分类器测试（B1 — Hermes 借鉴）。

覆盖：litellm 异常类型分类 / 中英文消息子串匹配 / backoff 增长 /
should_retry 停止 / auth 不触发熔断。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.agent.error_classifier import (  # noqa: E402
    ErrorReason,
    backoff_seconds,
    classify_api_error,
    should_retry,
)


def test_plain_exception_other():
    cls = classify_api_error(RuntimeError("boom"))
    assert cls.reason == ErrorReason.OTHER
    assert cls.retryable is True


# ── 中英文消息子串匹配 ───────────────────────────────────────────


@pytest.mark.parametrize("msg,reason", [
    ("上下文超限，请减少内容", ErrorReason.CONTEXT_OVERFLOW),
    ("This exceeds the maximum context length", ErrorReason.CONTEXT_OVERFLOW),
    ("Rate limit exceeded, retry later", ErrorReason.RATE_LIMIT),
    ("请求过于频繁，请稍后重试", ErrorReason.RATE_LIMIT),
    ("Authentication failed: invalid api key", ErrorReason.AUTH),
    ("认证失败，请检查 API Key", ErrorReason.AUTH),
    ("Connection error: connection refused", ErrorReason.NETWORK),
    ("连接超时 (timeout)", ErrorReason.NETWORK),
    ("Internal Server Error (500)", ErrorReason.SERVER),
    ("413 Payload Too Large", ErrorReason.PAYLOAD),
])
def test_message_matching(msg, reason):
    cls = classify_api_error(ValueError(msg))
    assert cls.reason == reason, f"{msg!r} → {cls.reason}, expected {reason}"


def test_auth_not_record_failure():
    cls = classify_api_error(ValueError("401 unauthorized"))
    assert cls.retryable is False
    assert cls.should_record_failure is False
    assert cls.is_auth is True
    assert cls.action == "abort"


def test_context_overflow_action_compress():
    cls = classify_api_error(ValueError("上下文超限"))
    assert cls.action == "compress"


# ── litellm 异常类型（装了就测，没装跳过） ─────────────────────


def _litellm_err(cls_name: str, msg: str):
    import litellm.exceptions as le
    cls = getattr(le, cls_name)
    # 构造签名: (message, llm_provider, model, response=None, ...)
    return cls(msg, "openai", "deepseek-chat")


def test_litellm_rate_limit_type():
    try:
        from litellm.exceptions import RateLimitError
    except Exception:
        pytest.skip("litellm 不可用")
    cls = classify_api_error(_litellm_err("RateLimitError", "rate limited"))
    assert cls.reason == ErrorReason.RATE_LIMIT
    assert cls.retryable is True


def test_litellm_auth_type():
    try:
        from litellm.exceptions import AuthenticationError
    except Exception:
        pytest.skip("litellm 不可用")
    cls = classify_api_error(_litellm_err("AuthenticationError", "bad key"))
    assert cls.is_auth is True
    assert cls.should_record_failure is False


def test_litellm_context_overflow_type():
    try:
        from litellm.exceptions import ContextWindowExceededError
    except Exception:
        pytest.skip("litellm 不可用")
    cls = classify_api_error(_litellm_err("ContextWindowExceededError", "window exceeded"))
    assert cls.action == "compress"


# ── backoff / should_retry ───────────────────────────────────────


def test_backoff_growth():
    assert backoff_seconds(1) == 2.0
    assert backoff_seconds(2) == 4.0
    assert backoff_seconds(3) == 4.0  # cap at 4s


def test_should_retry_bounds():
    transient = classify_api_error(ValueError("rate limit"))
    assert should_retry(transient, 1, 2) is True
    assert should_retry(transient, 2, 2) is True
    assert should_retry(transient, 3, 2) is False  # 超过 max_retries


def test_should_retry_auth_never():
    auth = classify_api_error(ValueError("401 unauthorized"))
    assert should_retry(auth, 1, 5) is False
