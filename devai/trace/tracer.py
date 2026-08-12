"""Tracer — 埋点核心。

用 contextvars 传播当前 trace/span（异步安全），支持嵌套：
Agent 主循环（trace）→ LLM 调用（llm span）→ 工具调用（tool span）。

- ``start_trace(...)`` 建 trace（存 contextvar）
- ``async with span(kind, name, **meta)`` 记录一个子 span（自动挂到当前 span 下）
- ``finish_trace(status, error, usage_total)`` 结束 trace，算成本写库

采集开销极小：span 记录内存操作 + 结束时一次 SQLite 写（不阻塞响应）。
env:
- ``DEVAI_TRACE_ENABLED``  truthy 集合，默认 on
- ``DEVAI_PRICE_INPUT/OUTPUT/CACHE``  元/百万 token（成本估算），默认 DeepSeek 定价
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

logger = logging.getLogger(__name__)

# 统一 truthy 集合（项目历史：env 解析坑）
_TRUTHY = ("1", "true", "yes", "on", "")

# 默认 DeepSeek 定价（元/百万 token）
_DEFAULT_PRICE = {"input": 0.5, "output": 1.5, "cache": 0.1}


def _env_truthy(name: str, default: bool = True) -> bool:
    val = os.environ.get(name, "").strip().lower()
    if not val:
        return default
    return val in _TRUTHY


def _price(key: str) -> float:
    raw = os.environ.get(f"DEVAI_PRICE_{key.upper()}", "").strip()
    try:
        return float(raw) if raw else _DEFAULT_PRICE[key]
    except ValueError:
        return _DEFAULT_PRICE[key]


def estimate_cost(input_tokens: int, output_tokens: int, cache_read: int = 0) -> float:
    """估算人民币成本：token × 单价（元/百万）。"""
    return (
        input_tokens * _price("input")
        + output_tokens * _price("output")
        + cache_read * _price("cache")
    ) / 1_000_000


def _now_iso() -> str:
    from devai.cron.tz import local_now

    return local_now().isoformat()


def _truncate(text: str, limit: int = 2000) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


def _redact_truncate(text: str, limit: int = 2000) -> str:
    """脱敏 + 截断（分析管道出口统一处理）。"""
    try:
        from devai.privacy import redact_content

        text = redact_content(text)
    except Exception:
        pass
    return _truncate(text, limit)


# contextvars：当前 trace / 当前 span
_CURRENT_TRACE: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "devai_trace", default=None
)
_CURRENT_SPAN: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "devai_span", default=None
)


class Tracer:
    """可观测性 Tracer（全局单例）。"""

    def __init__(self) -> None:
        self._store = None  # 惰性：get_session_store()
        self._enabled = _env_truthy("DEVAI_TRACE_ENABLED", default=True)

    # ── 开关 ──

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, flag: bool) -> None:
        self._enabled = flag

    # ── 工具 ──

    def _get_db(self, tenant_id: str):
        """惰性拿租户 SessionDB（trace 方法已加在其上）。"""
        if self._store is None:
            from devai.api.deps import get_session_store

            self._store = get_session_store()
        return self._store._get_db(tenant_id or "default")

    def current_trace(self) -> Optional[dict]:
        return _CURRENT_TRACE.get()

    def current_span(self) -> Optional[dict]:
        return _CURRENT_SPAN.get()

    # ── trace 生命周期 ──

    def start_trace(
        self,
        *,
        tenant_id: str = "",
        conversation_id: str = "",
        user_message: str = "",
        platform: str = "web",
        model: str = "",
    ) -> Optional[dict]:
        """创建一条 trace，写入 contextvar。已存在则不覆盖。"""
        if not self._enabled:
            return None
        if _CURRENT_TRACE.get() is not None:
            return _CURRENT_TRACE.get()
        trace = {
            "trace_id": "tr-" + uuid.uuid4().hex[:12],
            "tenant_id": tenant_id,
            "conversation_id": conversation_id,
            # 隐私：用户消息进分析管道前统一脱敏（手机号/身份证/密钥等）
            "user_message": _redact_truncate(user_message, 500),
            "platform": platform,
            "model": model,
            "started_at": _now_iso(),
            "spans": [],
        }
        _CURRENT_TRACE.set(trace)
        # 落库（失败不阻塞埋点）
        try:
            self._get_db(tenant_id).create_trace(
                trace["trace_id"],
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                user_message=trace["user_message"],
                platform=platform,
                model=model,
                started_at=trace["started_at"],
            )
        except Exception:
            logger.debug("trace 建表失败（忽略）", exc_info=True)
        return trace

    def finish_trace(
        self,
        status: str = "success",
        error: str = "",
        usage: Optional[dict] = None,
    ) -> None:
        """结束当前 trace：写最终状态/耗时/token/成本，清 contextvar。"""
        trace = _CURRENT_TRACE.get()
        if trace is None:
            return
        usage = usage or {}
        total_in = int(usage.get("input_tokens") or 0)
        total_out = int(usage.get("output_tokens") or 0)
        cache_read = int(usage.get("cache_read_tokens") or 0)
        cost = estimate_cost(total_in, total_out, cache_read)
        try:
            self._get_db(trace["tenant_id"]).finish_trace(
                trace["trace_id"],
                status=status,
                error=error,
                ended_at=_now_iso(),
                duration_ms=_duration_since(trace["started_at"]),
                total_input=total_in,
                total_output=total_out,
                cache_read=cache_read,
                est_cost=cost,
            )
        except Exception:
            logger.debug("trace finish 失败（忽略）", exc_info=True)
        _CURRENT_TRACE.set(None)
        _CURRENT_SPAN.set(None)

    # ── span ──

    def _push_span(self, span: dict) -> None:
        _CURRENT_SPAN.set(span)
        trace = _CURRENT_TRACE.get()
        if trace is not None:
            trace["spans"].append(span)

    def begin_span(
        self,
        kind: str,
        name: str,
        *,
        input_: str = "",
        **meta: Any,
    ) -> Optional[dict]:
        """手动开始一个 span（返回 span dict，用 end_span 结束）。

        用于无法用 `async with` 包裹的场合（如 `_execute_tool` 的
        try/except/finally 结构，异常被吞不传播）。无 trace 上下文返回 None。
        """
        trace = _CURRENT_TRACE.get()
        if trace is None or not self._enabled:
            return None
        parent = _CURRENT_SPAN.get()
        span_dict: dict[str, Any] = {
            "span_id": "sp-" + uuid.uuid4().hex[:12],
            "trace_id": trace["trace_id"],
            "parent_span_id": parent.get("span_id", "") if parent else "",
            "kind": kind,
            "name": name,
            # 隐私：工具参数/检索 query 进 trace 前统一脱敏
            "input": _redact_truncate(input_, 2000),
            "started_at": _now_iso(),
            "status": "success",
            "error": "",
            "tokens_in": 0,
            "tokens_out": 0,
            **meta,
        }
        self._push_span(span_dict)
        return span_dict

    def end_span(
        self,
        span_dict: Optional[dict],
        *,
        status: str = "success",
        error: str = "",
        output: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> None:
        """结束一个手动 span（写库）。"""
        if not span_dict or not isinstance(span_dict, dict):
            return
        span_dict["status"] = status
        span_dict["error"] = _truncate(error, 2000)
        # 隐私：工具结果进 trace 前统一脱敏
        span_dict["output"] = _redact_truncate(output, 2000)
        span_dict["tokens_in"] = tokens_in
        span_dict["tokens_out"] = tokens_out
        span_dict["ended_at"] = _now_iso()
        span_dict["duration_ms"] = int(_duration_since(span_dict["started_at"]))
        try:
            self._get_db(span_dict.get("tenant_id", "default")).add_span(
                span_dict["span_id"],
                trace_id=span_dict["trace_id"],
                parent_span_id=span_dict.get("parent_span_id", ""),
                kind=span_dict.get("kind", ""),
                name=span_dict.get("name", ""),
                input_=span_dict.get("input", ""),
                output=span_dict["output"],
                started_at=span_dict.get("started_at", ""),
                ended_at=span_dict["ended_at"],
                duration_ms=span_dict["duration_ms"],
                status=span_dict["status"],
                error=span_dict["error"],
                tokens_in=span_dict["tokens_in"],
                tokens_out=span_dict["tokens_out"],
            )
        except Exception:
            logger.debug("span 写入失败（忽略）", exc_info=True)

    @asynccontextmanager
    async def span(
        self,
        kind: str,
        name: str,
        *,
        input_: str = "",
        model: str = "",
        **meta: Any,
    ) -> AsyncIterator[dict]:
        """记录一个 span（async context manager）。

        用法::

            async with tracer.span("llm", model="deepseek-v4-flash", input_="...") as sp:
                sp["tokens_in"] = 100
        """
        span_dict = self.begin_span(kind, name, input_=input_, model=model, **meta)
        if span_dict is None:
            yield {}
            return
        try:
            yield span_dict
        except Exception as exc:
            self.end_span(span_dict, status="error", error=str(exc))
            raise
        else:
            self.end_span(span_dict)


def _duration_since(iso_start: str) -> int:
    """估算自 iso_start 的毫秒数（解析失败返回 0）。"""
    from datetime import datetime

    try:
        start = datetime.fromisoformat(iso_start)
        from devai.cron.tz import local_now

        return int((local_now() - start).total_seconds() * 1000)
    except Exception:
        return 0


# ── 全局单例 ──────────────────────────────────────────────────────────────

_tracer: Optional[Tracer] = None
_tracer_lock = threading.Lock()


def get_tracer() -> Tracer:
    global _tracer
    if _tracer is None:
        with _tracer_lock:
            if _tracer is None:
                _tracer = Tracer()
    return _tracer


def start_trace(**kwargs) -> Optional[dict]:
    """模块级便捷：开始一条 trace。"""
    return get_tracer().start_trace(**kwargs)


def span(kind: str, name: str, **meta) -> AsyncIterator[dict]:
    """模块级便捷：async with span(...)。"""
    return get_tracer().span(kind, name, **meta)


def trace_enabled() -> bool:
    return get_tracer().enabled
