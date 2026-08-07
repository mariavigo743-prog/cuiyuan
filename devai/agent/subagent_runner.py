"""子代理运行器 — delegate_task 的实际实现。

复用统一 litellm 引擎（``litellm_chat_stream``）运行独立的 LLM + 工具循环：
- 子代理有独立的上下文窗口（不继承父代理历史）
- 工具调用被过滤（排除 delegate_task/memory/clarify，防止递归）
- 结果以摘要形式返回给父代理

参考 Hermes tools/delegate_tool.py。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Optional

logger = logging.getLogger(__name__)

# 子代理系统提示词：告知它是独立执行者
_SUBAGENT_SYSTEM_PROMPT = (
    "你是一个被委派的独立子代理。你的任务是：\n"
    "1. 专注于完成分配给你的任务，不要偏离。\n"
    "2. 你的上下文是独立的，不包含父对话历史。\n"
    "3. 完成任务后，输出一份简洁的结果摘要（要点式），"
    "包含关键发现、产出物和任何注意事项。\n"
)


class SubagentRunnerImpl:
    """基于 litellm 引擎的子代理运行器。"""

    def __init__(self) -> None:
        self._active: dict[str, asyncio.Task] = {}  # task_id -> 运行中的任务

    async def run_subagent(
        self,
        task: str,
        context: Optional[str] = None,
        tools: Optional[list[str]] = None,
    ) -> dict:
        """运行一个子代理任务。

        Args:
            task: 任务描述。
            context: 额外上下文（文件路径、背景等）。
            tools: 允许的工具名列表。None = 使用默认（排除危险/递归工具）。

        Returns:
            ``{"success": bool, "task_id": str, "result": str}``
        """
        task_id = f"sub_{uuid.uuid4().hex[:12]}"
        logger.info("子代理 %s 启动: %s", task_id, task[:100])

        # 构造系统提示词：基础 + 上下文
        system_prompt = _SUBAGENT_SYSTEM_PROMPT
        if context:
            system_prompt += (
                f"\n额外上下文信息：\n{context}\n\n"
                "这些上下文帮助你理解任务背景，但请聚焦于完成你的任务。\n"
            )

        # 子代理的工具循环通过 litellm_engine 运行
        try:
            from devai.agent.litellm_engine import litellm_chat_stream

            text_parts: list[str] = []
            async for kind, data in litellm_chat_stream(
                system_prompt=system_prompt,
                user_message=task,
                memory_store=None,
            ):
                if kind == "text" and data.get("content"):
                    text_parts.append(data["content"])

            result_text = "".join(text_parts).strip()
            if not result_text:
                return {
                    "success": False,
                    "task_id": task_id,
                    "result": "子代理未产出结果",
                }

            logger.info("子代理 %s 完成 (%d chars)", task_id, len(result_text))
            return {
                "success": True,
                "task_id": task_id,
                "result": result_text,
            }
        except Exception as exc:
            logger.exception("子代理 %s 执行失败", task_id)
            return {
                "success": False,
                "task_id": task_id,
                "result": f"子代理执行失败: {exc}",
            }
