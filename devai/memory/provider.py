"""MemoryProvider — 可插拔记忆后端接口。

参考 Hermes agent/memory_provider.py ABC 设计。
每个外部 MemoryProvider 实现此接口以接入 DevAI。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class MemoryProvider(ABC):
    """可插拔记忆后端抽象基类。

    实现者提供以下生命周期方法：
    - :meth:`initialize` —— 启动时调用一次
    - :meth:`system_prompt_block` —— 注入到系统提示词中的静态块
    - :meth:`prefetch` —— 在每轮对话前检索相关记忆
    - :meth:`sync_turn` —— 在每轮对话后同步用户和助手消息
    - :meth:`get_tool_schemas` —— 暴露给 Agent 的工具定义
    - :meth:`handle_tool_call` —— 处理 Agent 发起的工具调用
    - :meth:`shutdown` —— 优雅关闭
    """

    @abstractmethod
    async def initialize(self) -> None:
        """初始化 Provider（连接数据库、加载模型等）。"""
        ...

    @abstractmethod
    async def system_prompt_block(self) -> str:
        """返回注入到系统提示词中的静态文本块。

        此文本在会话启动时获取一次并冻结。
        """
        ...

    @abstractmethod
    async def prefetch(self, query: str) -> str:
        """在每轮对话前，根据用户输入检索相关记忆上下文。

        Args:
            query: 当前用户输入文本。

        Returns:
            追加到当前轮次的上下文字符串。无结果时返回空字符串。
        """
        ...

    @abstractmethod
    async def sync_turn(self, user_msg: str, asst_msg: str) -> None:
        """在每轮对话后异步同步消息到外部记忆后端。

        Args:
            user_msg: 本轮用户消息。
            asst_msg: 本轮助手回复。
        """
        ...

    @abstractmethod
    async def get_tool_schemas(self) -> list[dict[str, Any]]:
        """返回 Provider 暴露给 Agent 的工具 schema 列表。

        每个 schema 遵循 Anthropic tool-use 格式。
        """
        ...

    @abstractmethod
    async def handle_tool_call(self, tool_name: str, args: dict[str, Any]) -> str:
        """处理 Agent 发起的工具调用。

        Args:
            tool_name: 工具名称。
            args: 工具参数。

        Returns:
            工具执行结果字符串。
        """
        ...

    @abstractmethod
    async def shutdown(self) -> None:
        """优雅关闭 Provider（断开连接、释放资源等）。"""
        ...
