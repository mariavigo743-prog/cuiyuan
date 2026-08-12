"""可观测性追踪：trace/span 树 + 成本估算。

trace = 一次 Agent 任务执行；span = 其中一次 LLM/工具/RAG 调用。
存储：每租户 sessions.db 的 traces / trace_spans 表（state.SessionDB 方法）。
"""
from devai.trace.tracer import Tracer, get_tracer, span, start_trace

__all__ = ["Tracer", "get_tracer", "span", "start_trace"]
