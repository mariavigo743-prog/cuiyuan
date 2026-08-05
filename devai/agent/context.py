"""可插拔上下文引擎接口。

参考 Hermes context_engine.py — 定义上下文管理的抽象契约。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class ContextEngine(ABC):
    """上下文引擎抽象基类。

    控制对话上下文的生命周期：
    - 追踪 token 使用
    - 决定何时需要压缩
    - 执行压缩（摘要、DAG 等）
    """

    # Token 追踪（子类必须维护）
    last_prompt_tokens: int = 0
    last_completion_tokens: int = 0
    last_total_tokens: int = 0
    threshold_tokens: int = 0
    context_length: int = 128_000  # 默认 128K
    compression_count: int = 0

    # 压缩参数
    threshold_percent: float = 0.75
    protect_first_n: int = 3   # 保护头消息数
    protect_last_n: int = 6    # 保护尾消息数

    # ── 身份 ─────────────────────────────────────────────

    @property
    @abstractmethod
    def name(self) -> str:
        """引擎名称（如 'compressor'）。"""
        ...

    # ── 核心接口 ──────────────────────────────────────────

    @abstractmethod
    def update_from_response(self, usage: dict[str, Any]) -> None:
        """从 API 响应更新 token 使用统计。

        usage 字典必须包含:
          - prompt_tokens / input_tokens
          - completion_tokens / output_tokens
          - total_tokens
        """
        ...

    @abstractmethod
    def should_compress(self) -> bool:
        """判断当前是否应该进行上下文压缩。

        当 estimated_tokens > threshold_tokens 时触发。
        """
        ...

    @abstractmethod
    async def compress(self, messages: list[dict]) -> list[dict]:
        """执行上下文压缩，返回压缩后的消息列表。

        Args:
            messages: 当前完整消息历史。

        Returns:
            压缩后的消息列表（保留 head + tail，中间替换为摘要）。
        """
        ...

    # ── 可选钩子 ──────────────────────────────────────────

    def on_session_start(self) -> None:
        """会话开始时调用。"""
        pass

    def on_session_end(self) -> None:
        """会话结束时调用。"""
        pass

    def on_tool_call(self, tool_name: str, args: dict[str, Any]) -> None:
        """工具调用后调用（用于追踪）。"""
        pass
