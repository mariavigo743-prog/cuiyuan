"""子代理委托工具 — delegate_task。

参考 Hermes tools/delegate_tool.py。

允许将子任务委托给独立的子代理并行处理。
"""

import asyncio
import logging
import uuid
from typing import Any, Dict, List, Optional

from devai.tools.registry import registry, tool_error, tool_ok

logger = logging.getLogger(__name__)

# 子代理中禁用的工具 — 防止递归委托和敏感操作
DELEGATE_BLOCKED_TOOLS = frozenset([
    "delegate_task",
    "clarify",
    "memory",
])


class SubagentRunner:
    """子代理执行器接口。

    实际实现在 devai.agent.runner 中。这里提供接口定义，
    允许委托模块独立于具体运行器实现。

    实现类需要提供一个 run_subagent 方法，签名:
        async def run_subagent(
            self,
            task: str,
            context: Optional[str] = None,
            tools: Optional[List[str]] = None,
        ) -> dict:
            ...
    """

    def __init__(self) -> None:
        self._runner: Any = None  # 延迟绑定

    def bind(self, runner: Any) -> None:
        """绑定实际的子代理运行器实例。"""
        self._runner = runner

    async def run(
        self,
        task: str,
        context: Optional[str] = None,
        tools: Optional[List[str]] = None,
    ) -> dict:
        """运行子代理任务。

        如果运行器未绑定，返回占位错误。
        """
        if self._runner is None:
            return tool_error(
                "Subagent runner not bound. "
                "Set devai.tools.delegate._subagent_runner.bind(runner_instance)."
            )

        try:
            result = await self._runner.run_subagent(
                task=task,
                context=context,
                tools=tools,
            )
            return result
        except Exception as exc:
            logger.exception("Subagent runner failed: %s", exc)
            return tool_error(f"Subagent execution failed: {exc}")


# 全局子代理运行器单例
_subagent_runner = SubagentRunner()


async def delegate_task(
    task: str,
    context: Optional[str] = None,
    tools: Optional[List[str]] = None,
) -> dict:
    """将子任务委托给独立的子代理处理。

    子代理有独立的上下文窗口，可以与父代理并行执行。
    父代理收到子代理的结果摘要。

    Args:
        task: 委托的任务描述 (必需，需足够详细)。
        context: 额外的上下文信息 (可选，如相关文件路径、背景等)。
        tools: 子代理可使用的工具名称列表。若为 None，继承父代理工具集
               (但自动排除 DELEGATE_BLOCKED_TOOLS)。

    Returns:
        {
            "success": bool,
            "task_id": str,
            "result": str (任务结果摘要),
            "error": str (仅在失败时),
        }
    """
    if not task or not task.strip():
        return tool_error("Task description cannot be empty")

    # 生成任务 ID
    task_id = f"sub_{uuid.uuid4().hex[:12]}"

    # 过滤被阻止的工具
    safe_tools: Optional[List[str]] = None
    if tools is not None:
        safe_tools = [t for t in tools if t not in DELEGATE_BLOCKED_TOOLS]
        if len(safe_tools) < len(tools):
            blocked = set(tools) & set(DELEGATE_BLOCKED_TOOLS)
            logger.debug("Blocked tools for subagent %s: %s", task_id, blocked)
    else:
        # tools 为 None 表示使用默认工具集；
        # 运行器负责从默认集中排除 DELEGATE_BLOCKED_TOOLS
        safe_tools = None

    logger.info(
        "Delegating task %s: %s (context=%s)",
        task_id,
        task[:200],
        "yes" if context else "no",
    )

    try:
        result = await _subagent_runner.run(
            task=task,
            context=context,
            tools=safe_tools,
        )
    except Exception as exc:
        logger.exception("Delegate task %s failed with exception", task_id)
        return tool_error(f"Subagent failed: {exc}")

    # 确保 result 有 task_id
    if isinstance(result, dict):
        result.setdefault("task_id", task_id)
        if result.get("success") and "result" not in result and "response" in result:
            result["result"] = result.pop("response")
    else:
        result = {
            "success": True,
            "task_id": task_id,
            "result": str(result),
        }

    return result


# ---------------------------------------------------------------------------
# 注册
# ---------------------------------------------------------------------------

registry.register(
    "delegate_task",
    "core",
    {
        "name": "delegate_task",
        "description": (
            "将子任务委托给独立的子代理并行处理。"
            "子代理有独立的上下文，结果以摘要形式返回。"
            "适合用于可并行的研究任务、代码搜索等。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "委托的任务描述。需足够详细以便子代理独立完成。",
                },
                "context": {
                    "type": "string",
                    "description": (
                        "额外的上下文信息，如相关文件路径、当前发现、"
                        "需注意的约束条件等。"
                    ),
                },
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "子代理可使用的工具名称列表。"
                        "若省略，使用默认工具集 (自动排除 delegate_task/memory/clarify)。"
                    ),
                },
            },
            "required": ["task"],
        },
    },
    delegate_task,
    description="将子任务委托给独立的子代理",
)
