"""记忆工具 — LLM 可调用的记忆操作。

参考 Hermes tools/memory_tool.py 工具 schema。

提供 LLM 与 MemoryStore 之间的桥梁：
LLM 调用 memory tool → handle_memory_tool → MemoryStore 操作 → 返回结果
"""

import logging
from typing import Any

from devai.tools.registry import registry, tool_error, tool_ok

logger = logging.getLogger(__name__)

# MemoryStore 引用由外部设置（避免循环导入）
_memory_store: Any = None


def set_memory_store(store: Any) -> None:
    """设置全局 MemoryStore 实例，供 handle_memory_tool 使用。

    应在应用启动时调用::

        from devai.memory.store import MemoryStore
        from devai.tools.memory_tools import set_memory_store

        store = MemoryStore(home_dir=Path("~/.devai/memory"))
        store.load_from_disk()
        set_memory_store(store)
    """
    global _memory_store
    _memory_store = store
    logger.debug("MemoryStore 已绑定到 memory_tools")


def get_memory_store() -> Any:
    """获取当前的 MemoryStore 实例。"""
    return _memory_store


def handle_memory_tool(action: str, target: str, content: str = "",
                       old_text: str = "", agent: Any = None) -> dict:
    """处理 LLM 的 memory 工具调用。

    Args:
        action: 操作类型 — "add", "replace", "remove", "view"。
        target: 目标存储 — "memory" (Agent 私人笔记) 或 "user" (用户画像)。
        content: 新记忆内容 (用于 add/replace)。
        old_text: 要替换/删除的旧文本 (用于 replace/remove)。
        agent: Agent 实例引用 (可选，预留扩展)。

    Returns:
        {
            "success": bool,
            "message": str (用户可读的消息),
            "entries": list[str] (view 操作返回条目列表),
            "error": str (仅在失败时),
        }
    """
    if _memory_store is None:
        return tool_error(
            "MemoryStore 尚未初始化。请在应用启动时调用 set_memory_store()。"
        )

    # 参数校验
    action = (action or "").strip().lower()
    target = (target or "").strip().lower()

    valid_actions = {"add", "replace", "remove", "view"}
    if action not in valid_actions:
        return tool_error(
            f"无效的 action: {action!r}。支持: {', '.join(sorted(valid_actions))}"
        )

    valid_targets = {"memory", "user"}
    if target not in valid_targets:
        return tool_error(
            f"无效的 target: {target!r}。支持: memory (私人笔记), user (用户画像)"
        )

    try:
        if action == "view":
            return _handle_view(target)

        elif action == "add":
            return _handle_add(target, content)

        elif action == "replace":
            return _handle_replace(target, old_text, content)

        elif action == "remove":
            return _handle_remove(target, old_text)

        else:
            return tool_error(f"未实现的操作: {action!r}")

    except ValueError as exc:
        return tool_error(str(exc))
    except Exception as exc:
        logger.exception("Memory tool 执行失败: action=%s, target=%s", action, target)
        return tool_error(f"记忆操作失败: {exc}")


def _handle_view(target: str) -> dict:
    """查看指定存储的所有条目。"""
    entries: list[str]
    if target == "memory":
        entries = list(_memory_store.memory_entries)
    else:
        entries = list(_memory_store.user_entries)

    return tool_ok(
        message=f"{target} 存储共有 {len(entries)} 条记录",
        entries=entries,
        target=target,
        count=len(entries),
    )


def _handle_add(target: str, content: str) -> dict:
    """向指定存储添加一条新笔记。"""
    if not content or not content.strip():
        return tool_error("content 不能为空")

    result = _memory_store.add(target, content.strip())

    if result.startswith("Error:"):
        return tool_error(result.removeprefix("Error:").strip())

    # 同步元数据侧车：记录来源为学习复盘
    try:
        meta = getattr(_memory_store, "_meta_store", None)
        if meta is not None:
            meta.ensure(target, content.strip(), source="learning")
    except Exception:
        pass
    return tool_ok(message=result, target=target)


def _handle_replace(target: str, old_text: str, new_text: str) -> dict:
    """替换指定存储中的某条笔记。"""
    if not old_text or not old_text.strip():
        return tool_error("old_text 不能为空")
    if not new_text or not new_text.strip():
        return tool_error("new_text (content) 不能为空")

    result = _memory_store.replace(target, old_text.strip(), new_text.strip())

    if result.startswith("Error:"):
        return tool_error(result.removeprefix("Error:").strip())
    return tool_ok(message=result, target=target)


def _handle_remove(target: str, old_text: str) -> dict:
    """从指定存储中删除一条笔记。"""
    if not old_text or not old_text.strip():
        return tool_error("old_text 不能为空")

    result = _memory_store.remove(target, old_text.strip())

    if result.startswith("Error:"):
        return tool_error(result.removeprefix("Error:").strip())
    return tool_ok(message=result, target=target)


# ---------------------------------------------------------------------------
# 注册
# ---------------------------------------------------------------------------

registry.register(
    "memory",
    "memory",
    {
        "name": "memory",
        "description": (
            "管理持久化记忆，支持添加/替换/删除/查看操作。"
            "记忆在会话之间持久保存。"
            "\n\n"
            "两种存储：\n"
            "- memory: Agent 的私人笔记和工作记录\n"
            "- user: 用户画像和偏好\n\n"
            "操作：\n"
            "- add: 添加新记忆条目\n"
            "- replace: 完整替换某条记忆 (需提供 old_text 精确匹配)\n"
            "- remove: 删除某条记忆 (需提供 old_text 精确匹配)\n"
            "- view: 查看所有记忆条目"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["add", "replace", "remove", "view"],
                    "description": "操作类型",
                },
                "target": {
                    "type": "string",
                    "enum": ["memory", "user"],
                    "description": (
                        "目标存储: 'memory' (Agent 私人笔记) 或 'user' (用户画像)"
                    ),
                },
                "content": {
                    "type": "string",
                    "description": "新记忆内容 — 用于 add 操作，或 replace 时的替换文本",
                },
                "old_text": {
                    "type": "string",
                    "description": "要替换或删除的旧文本 — 用于 replace/remove 操作，需完全匹配",
                },
            },
            "required": ["action", "target"],
        },
    },
    handle_memory_tool,
    description="管理持久化记忆 (add/replace/remove/view)",
)

logger.debug("Memory tool 已注册")
