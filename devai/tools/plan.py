"""TODO 任务规划工具 — Agent 状态栏的"任务规划"能力。

复杂多步骤任务时，模型用此工具把任务分解成步骤清单：
- ``create``: 替换整个计划（带 steps）
- ``add``: 追加一个步骤
- ``done``: 标记某步完成（1-based index）
- ``undo``: 撤销完成状态
- ``clear``: 清空计划
- ``list``: 查看当前计划

计划状态存在 ``devai.agent.status_bar.status_bar.planner``（内存、按会话键控），
每轮对话状态栏会把它回显在 user 消息尾部，提醒模型当前进展与剩余目标。
"""

from __future__ import annotations

import logging
from typing import Any

from devai.tools.registry import registry, tool_error, tool_ok

logger = logging.getLogger(__name__)

_ACTIONS = ("create", "add", "done", "undo", "clear", "list", "rewrite", "status")


def _current_conv_id() -> str:
    """读取当前会话 ID（pool 流式循环执行前已设到 _execute_tool 上）。

    API 端为 conversation_id；CLI 端由 litellm_engine 设为 session_id。
    拿不到时回退 "default"，保证工具不崩。
    """
    from devai.api.execution import _execute_tool

    return getattr(_execute_tool, "_conversation_id", "") or "default"


def todo_handler(args: dict) -> dict:
    """todo 工具处理函数。

    Args:
        action: create / add / done / undo / clear / list。
        steps: create 用的步骤列表。
        step: add 用的单个步骤文本。
        index: done/undo 用的 1-based 步骤序号。
    """
    from devai.agent.status_bar import status_bar

    action = (args.get("action") or "").strip().lower()
    conv_id = _current_conv_id()

    if action not in _ACTIONS:
        return tool_error(f"不支持的 action: {action}（可选 {', '.join(_ACTIONS)}）")

    # 状态符号（与状态栏 build_block 一致）
    _SYMBOL = {
        "pending": "☐", "in_progress": "⏳",
        "completed": "☑", "cancelled": "✕",
    }

    try:
        if action == "create":
            steps = args.get("steps") or []
            if not isinstance(steps, list):
                return tool_error("create 的 steps 必须是字符串数组")
            msg = status_bar.planner.create(conv_id, steps)
            if msg.startswith("Error"):
                return tool_error(msg)
        elif action == "add":
            msg = status_bar.planner.add(conv_id, str(args.get("step", "")))
            if msg.startswith("Error"):
                return tool_error(msg)
        elif action == "done":
            msg = status_bar.planner.done(conv_id, args.get("index", 0))
            if msg.startswith("Error"):
                return tool_error(msg)
        elif action == "undo":
            msg = status_bar.planner.undo(conv_id, args.get("index", 0))
            if msg.startswith("Error"):
                return tool_error(msg)
        elif action == "rewrite":
            steps = args.get("steps") or []
            if not isinstance(steps, list):
                return tool_error("rewrite 的 steps 必须是对象数组 [{text, status?}]")
            msg = status_bar.planner.rewrite(conv_id, steps)
            if msg.startswith("Error"):
                return tool_error(msg)
        elif action == "status":
            status = args.get("status") or ""
            target = args.get("id") or args.get("index")
            if target is None:
                return tool_error("status 需要 index（或 id）参数")
            msg = status_bar.planner.set_status(conv_id, target, status)
            if msg.startswith("Error"):
                return tool_error(msg)
        elif action == "clear":
            msg = status_bar.planner.clear(conv_id)
        else:  # list
            plan = status_bar.planner.list_steps(conv_id)
            if not plan:
                return tool_ok(message="当前没有任务清单", plan=[])
            lines = [
                _SYMBOL.get(s["status"], "☐") + f" {s['index']}. {s['text']}  [{s['status']}]"
                for s in plan
            ]
            active = [s for s in plan if s["status"] != "cancelled"]
            done_count = sum(1 for s in active if s["status"] == "completed")
            return tool_ok(
                message="\n".join(lines),
                plan=plan,
                done=f"{done_count}/{len(active)}",
            )
    except Exception as e:
        logger.exception("todo 工具失败")
        return tool_error(f"todo 操作失败: {e}")

    # create/add/done/undo/rewrite/status/clear 成功后顺带返回完整计划
    plan = status_bar.planner.list_steps(conv_id)
    return tool_ok(message=msg, plan=plan)


# 注册
registry.register(
    "todo",
    "system",
    {
        "name": "todo",
        "description": (
            "任务规划工具：把复杂多步骤任务分解成步骤清单，每轮对话状态栏会回显进度。\n\n"
            "**适用场景：**\n"
            "- 用户请求需要多步完成（调研→编码→测试→总结 等）\n"
            "- 长任务进行中，需要让用户看到当前进展和剩余步骤\n"
            "- 某步无法完成或不再需要时标记 cancelled，并考虑添加替代步骤\n\n"
            "步骤状态：pending（待办）/ in_progress（进行中）/ completed（已完成）/ cancelled（已取消）。\n\n"
            "参数：\n"
            "- `action`: 必填。create（用 steps 字符串数组替换整个计划）/ add（追加一个 step）/ "
            "done（标记 index 步完成，1-based）/ undo（撤销完成→pending）/ "
            "rewrite（用 steps 对象数组 [{text, status?}] 替换，保留已有 id）/ "
            "status（设置 index 或 id 步的状态，用 status 参数）/ clear（清空）/ list（查看）\n"
            "- `steps`: create 用字符串数组；rewrite 用对象数组 [{text, status?}]\n"
            "- `step`: add 用的单个步骤文本\n"
            "- `index`: done/undo/status 用的步骤序号（从 1 开始）\n"
            "- `id`: status 用的步骤 id（如 t2），与 index 二选一\n"
            "- `status`: status 用的新状态（pending/in_progress/completed/cancelled）\n\n"
            "示例：建立清单 {\"action\":\"create\",\"steps\":[\"分析需求\",\"编写代码\",\"测试验证\"]}；"
            "开始第一步 {\"action\":\"status\",\"index\":1,\"status\":\"in_progress\"}；"
            "完成 {\"action\":\"done\",\"index\":1}"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "操作类型",
                    "enum": ["create", "add", "done", "undo", "clear", "list", "rewrite", "status"],
                },
                "steps": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "create 用字符串数组；rewrite 用 [{text, status?}]",
                },
                "step": {
                    "type": "string",
                    "description": "add 用的单个步骤",
                },
                "index": {
                    "type": "integer",
                    "description": "done/undo/status 用的步骤序号（从 1 开始）",
                },
                "id": {
                    "type": "string",
                    "description": "status 用的步骤 id（如 t2），与 index 二选一",
                },
                "status": {
                    "type": "string",
                    "description": "status 用的新状态",
                    "enum": ["pending", "in_progress", "completed", "cancelled"],
                },
            },
            "required": ["action"],
        },
    },
    todo_handler,
    description="任务规划：创建/更新多步骤任务清单",
)
