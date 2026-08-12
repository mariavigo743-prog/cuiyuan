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
    "send_message",
    "screen_takeover",
    "screen_stop_takeover",
])

# 单批最大并行子代理数（Hermes max_concurrent_children 借鉴）——防一次性扇出过多
MAX_CONCURRENT_CHILDREN = 3
# 单条子代理 summary 上限（防 N 条 summary 撑爆父窗口）
MAX_SUMMARY_CHARS = 24000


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
    task: Optional[str] = None,
    context: Optional[str] = None,
    tools: Optional[List[str]] = None,
    tasks: Optional[List[dict]] = None,
) -> dict:
    """将子任务委托给独立的子代理处理。

    子代理有独立的上下文窗口，可以并行执行。父代理收到子代理的结果摘要。

    Args:
        task: 单任务描述。**与 tasks 二选一**（都传时用 tasks）。
        tasks: 批量并行任务列表，每项 ``{"task": str, "context": str?, "tools": [str]?}``。
               适合把一个大任务拆成多个独立子任务并行。
        context: 单任务的额外上下文（可选，如相关文件路径、背景等）。
        tools: 单任务子代理可用的工具名称列表。若为 None，继承父代理工具集
               (但自动排除 DELEGATE_BLOCKED_TOOLS)。

    Returns:
        {
            "success": bool,
            "task_id": str,
            "result": str (任务结果摘要/多条摘要合并),
            "error": str (仅在失败时),
        }
    """
    # ── 批量并行模式（tasks 数组）──
    if tasks:
        if not isinstance(tasks, list) or not tasks:
            return tool_error("tasks 必须是非空数组，每项含 task")
        # 并发护栏：一次最多 MAX_CONCURRENT_CHILDREN 个，超出排队
        sem = asyncio.Semaphore(MAX_CONCURRENT_CHILDREN)

        async def _run_one(item: dict) -> dict:
            t = (item.get("task") or "").strip()
            if not t:
                return {"success": False, "result": "子任务描述为空"}
            safe = None
            item_tools = item.get("tools")
            if item_tools:
                safe = [x for x in item_tools if x not in DELEGATE_BLOCKED_TOOLS]
            async with sem:
                return await _subagent_runner.run(
                    task=t,
                    context=item.get("context"),
                    tools=safe,
                )

        results = await asyncio.gather(*[_run_one(i) for i in tasks])
        # 合并各子代理 summary（按任务顺序），单条超限截断防撑爆父窗口
        parts: list[str] = []
        all_ok = True
        for i, res in enumerate(results, 1):
            text = (res.get("result") or "") if isinstance(res, dict) else str(res)
            if len(text) > MAX_SUMMARY_CHARS:
                text = text[:MAX_SUMMARY_CHARS] + "…(已截断)"
            if not (isinstance(res, dict) and res.get("success")):
                all_ok = False
            parts.append(f"【子任务{i}】\n{text}")
        return {
            "success": all_ok,
            "task_id": f"sub_{uuid.uuid4().hex[:8]}",
            "result": "\n\n".join(parts),
            "count": len(results),
        }

    # ── 单任务模式 ──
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
            "将子任务委托给独立的子代理处理——每个子代理有独立的上下文窗口，"
            "可并行执行，只把最终摘要返回给你。\n\n"
            "**批量并行（推荐）**：有多个独立子任务时，**务必放在同一个 `tasks` 数组里**，"
            "一次调用即所有子代理同时并行执行（结果按序合并返回）。"
            "**绝不要分成多次 delegate_task 调用**——那会变成顺序执行。"
            "互不依赖的研究/搜索/代码调查最合适。\n\n"
            "**何时用（自动委托）**：\n"
            "- 一个大任务能拆成 2 个以上互不依赖的子任务，可并行\n"
            "- 子任务需要大量中间过程（读很多文件/搜索很多次），会淹没你的上下文\n"
            "- 推理密集、可独立完成的子任务\n\n"
            "**何时不用**：\n"
            "- 单步机械操作——直接用对应工具\n"
            "- 单个工具调用——直接调用\n"
            "- 需要用户交互的任务——子代理不能提问\n"
            "- 需持久运行的任务——用 cronjob\n"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "单任务描述，需足够详细以便子代理独立完成。与 tasks 二选一。",
                },
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "task": {"type": "string", "description": "该子任务描述"},
                            "context": {"type": "string", "description": "该子任务额外上下文"},
                            "tools": {"type": "array", "items": {"type": "string"}, "description": "可用工具名列表"},
                        },
                        "required": ["task"],
                    },
                    "description": "批量并行子任务列表（2-3 个独立任务最合适，最多 3 个并行）",
                },
                "context": {
                    "type": "string",
                    "description": (
                        "单任务的额外上下文信息，如相关文件路径、当前发现、"
                        "需注意的约束条件等。"
                    ),
                },
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "子代理可使用的工具名称列表。"
                        "若省略，使用默认工具集 (自动排除 delegate_task/memory/clarify 等)。"
                    ),
                },
            },
            "required": [],
        },
    },
    delegate_task,
    description="将子任务委托给独立的子代理并行处理",
)
