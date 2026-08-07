"""DevAI Agent — 面向中文开发者的可自部署个人 AI 助手。

核心包导出:
  - AIAgent: 主对话引擎
  - create_agent: 便捷工厂函数
  - MemoryStore: 持久化记忆存储
"""

from devai.memory.store import MemoryStore
from devai.memory.manager import MemoryManager

__version__ = "0.1.0"
__all__ = ["AIAgent", "MemoryStore", "MemoryManager", "create_agent"]


def __getattr__(name: str):
    """惰性导入 agent 模块（AIAgent 在 agent/loop.py，基于 litellm）。"""
    if name in ("AIAgent", "create_agent"):
        from devai.agent.loop import AIAgent, create_agent

        return {"AIAgent": AIAgent, "create_agent": create_agent}[name]
    raise AttributeError(f"module 'devai' has no attribute {name!r}")
