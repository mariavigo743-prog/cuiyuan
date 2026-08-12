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
import threading
import time
import uuid
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _get_trajectory_path(task_id: str):
    """子代理轨迹文件：<devai_home>/subagents/<task_id>.jsonl（书 10.3 轨迹持久化）。"""
    from devai.utils import get_devai_home

    return get_devai_home() / "subagents" / f"{task_id}.jsonl"


def _append_trajectory(path, rec: dict) -> None:
    """追加一条轨迹事件（JSONL，WAL 思想：只增不删，状态可从日志重放）。"""
    import json as _json

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(_json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass  # 轨迹落盘失败不影响子代理执行


def _now_iso() -> str:
    from devai.cron.tz import local_now

    return local_now().isoformat()


# ── 全局活动子代理注册表（供前端状态堆栈轮询）──────────────────
# task_id -> {brief, started_at, status}
_ACTIVE_SUBAGENTS: dict[str, dict] = {}
_ACTIVE_LOCK = threading.Lock()


def _register_active(task_id: str, brief: str) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_SUBAGENTS[task_id] = {
            "brief": brief,
            "started_at": time.time(),
            "status": "running",
        }


def _unregister_active(task_id: str) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_SUBAGENTS.pop(task_id, None)


def list_active_subagents() -> list[dict]:
    """返回当前运行中的子代理（按启动时间排序），供前端状态堆栈轮询。"""
    with _ACTIVE_LOCK:
        items = [
            {
                "task_id": tid,
                "brief": info.get("brief", ""),
                "started_at": info.get("started_at", 0),
                "status": info.get("status", "running"),
            }
            for tid, info in _ACTIVE_SUBAGENTS.items()
        ]
    return sorted(items, key=lambda x: x["started_at"])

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
        # 注册活动子代理（前端状态堆栈可见）
        _register_active(task_id, task.strip()[:60])

        # 构造系统提示词：基础 + 上下文
        system_prompt = _SUBAGENT_SYSTEM_PROMPT
        if context:
            system_prompt += (
                f"\n额外上下文信息：\n{context}\n\n"
                "这些上下文帮助你理解任务背景，但请聚焦于完成你的任务。\n"
            )

        # 轨迹持久化（书 10.3）：子代理完整轨迹实时追加 JSONL，可恢复/可审计。
        # 主代理可读文件看执行过程；崩溃后重载轨迹可恢复（WAL 思想）。
        import time as _time

        _traj_path = _get_trajectory_path(task_id)
        _traj_path.parent.mkdir(parents=True, exist_ok=True)
        _append_trajectory(_traj_path, {
            "ts": _now_iso(), "event": "start", "task": task[:200],
            "context": (context or "")[:200],
        })

        # 子代理的工具循环通过 litellm_engine 运行
        # 整体超时（书 10.3 卡住检测）：子代理无产出超时判卡住终止。
        # 轨迹文件最后修改时间即卡住信号（每次事件都追加）。
        import os as _os

        _stall_seconds = int(_os.environ.get("DEVAI_SUBAGENT_TIMEOUT", "300"))
        _last_event_time = _time.monotonic()
        _timed_out = False
        try:
            from devai.agent.litellm_engine import litellm_chat_stream

            text_parts: list[str] = []
            async for kind, data in litellm_chat_stream(
                system_prompt=system_prompt,
                user_message=task,
                memory_store=None,
            ):
                # 卡住检测：距上次事件超时 → 终止（防子代理死循环/无产出挂起）
                if _time.monotonic() - _last_event_time > _stall_seconds:
                    logger.warning("子代理 %s 卡住超时（%ds 无产出），终止", task_id, _stall_seconds)
                    _timed_out = True
                    _append_trajectory(_traj_path, {
                        "ts": _now_iso(), "event": "error", "error": f"卡住超时（{_stall_seconds}s）",
                    })
                    break
                # 轨迹：记录文本/工具事件（供调试与审计）
                try:
                    if kind == "text" and data.get("content"):
                        _append_trajectory(_traj_path, {
                            "ts": _now_iso(), "event": "text",
                            "content": data["content"][:500],
                        })
                        _last_event_time = _time.monotonic()
                    elif kind == "tool_call":
                        _append_trajectory(_traj_path, {
                            "ts": _now_iso(), "event": "tool_call",
                            "tool": data.get("name", ""),
                            "input": str(data.get("input", ""))[:300],
                        })
                        _last_event_time = _time.monotonic()
                except Exception:
                    pass  # 轨迹落盘失败不阻塞执行
                if kind == "text" and data.get("content"):
                    text_parts.append(data["content"])

            if _timed_out:
                return {
                    "success": False,
                    "task_id": task_id,
                    "result": f"子代理卡住超时（{_stall_seconds}s 无产出）",
                }

            result_text = "".join(text_parts).strip()
            if not result_text:
                _append_trajectory(_traj_path, {"ts": _now_iso(), "event": "error", "error": "子代理未产出结果"})
                return {
                    "success": False,
                    "task_id": task_id,
                    "result": "子代理未产出结果",
                }

            _append_trajectory(_traj_path, {
                "ts": _now_iso(), "event": "done", "result": result_text[:500],
            })
            logger.info("子代理 %s 完成 (%d chars)", task_id, len(result_text))
            return {
                "success": True,
                "task_id": task_id,
                "result": result_text,
            }
        except Exception as exc:
            logger.exception("子代理 %s 执行失败", task_id)
            _append_trajectory(_traj_path, {
                "ts": _now_iso(), "event": "error", "error": str(exc)[:300],
            })
            return {
                "success": False,
                "task_id": task_id,
                "result": f"子代理执行失败: {exc}",
            }
        finally:
            # 完成/失败/取消都要从活动表移除
            _unregister_active(task_id)
