"""中央工具注册表。

参考 Hermes tools/registry.py — 所有工具在此注册，model_tools 查询此注册表。
"""

import importlib
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


class ToolEntry:
    """单个注册工具的元数据。"""

    __slots__ = ("name", "toolset", "schema", "handler", "check_fn", "description")

    def __init__(
        self,
        name: str,
        toolset: str,
        schema: dict,
        handler: Callable,
        check_fn: Optional[Callable] = None,
        description: str = "",
    ) -> None:
        self.name = name
        self.toolset = toolset
        self.schema = schema
        self.handler = handler
        self.check_fn = check_fn
        self.description = description

    def __repr__(self) -> str:
        return f"ToolEntry(name={self.name!r}, toolset={self.toolset!r})"


class ToolRegistry:
    """线程安全的工具注册表。

    所有工具通过 registry.register() 在模块级别注册。
    工具定义 (OpenAI-compatible function schema) 供 LLM 模型查询使用。
    """

    def __init__(self) -> None:
        self._tools: Dict[str, ToolEntry] = {}
        self._lock = threading.Lock()

    def register(
        self,
        name: str,
        toolset: str,
        schema: dict,
        handler: Callable,
        check_fn: Optional[Callable] = None,
        description: str = "",
    ) -> None:
        """注册一个工具。

        Args:
            name: 工具名称 (必须唯一)。
            toolset: 工具集名称 (如 "file", "terminal", "core")。
            schema: OpenAI-compatible tool definition (包含 name/description/parameters)。
            handler: 工具处理函数 (async 或 sync)。
            check_fn: 可选的权限检查回调，返回 True 则允许执行。
            description: 简短描述文本。
        """
        entry = ToolEntry(
            name=name,
            toolset=toolset,
            schema=schema,
            handler=handler,
            check_fn=check_fn,
            description=description,
        )
        with self._lock:
            if name in self._tools:
                existing = self._tools[name]
                logger.warning(
                    "Tool %r re-registered (was toolset=%r, now toolset=%r). Overwriting.",
                    name,
                    existing.toolset,
                    toolset,
                )
            self._tools[name] = entry
            logger.debug("Registered tool %r in toolset %r", name, toolset)

    def get(self, name: str) -> Optional[ToolEntry]:
        """按名称获取工具条目。"""
        with self._lock:
            return self._tools.get(name)

    def get_all(self) -> List[ToolEntry]:
        """获取所有已注册的工具条目。"""
        with self._lock:
            return list(self._tools.values())

    def get_by_toolset(self, toolset: str) -> List[ToolEntry]:
        """获取指定工具集的所有条目。"""
        with self._lock:
            return [e for e in self._tools.values() if e.toolset == toolset]

    def names(self) -> List[str]:
        """获取所有已注册工具的名称（插件冲突检测用）。"""
        with self._lock:
            return list(self._tools.keys())

    def unregister(self, name: str) -> bool:
        """注销一个工具（插件卸载用）。返回是否成功删除。"""
        with self._lock:
            return self._tools.pop(name, None) is not None

    def get_definitions(
        self, enabled_toolsets: Optional[List[str]] = None
    ) -> List[dict]:
        """返回 OpenAI-compatible 工具定义列表 (type: function)。

        Args:
            enabled_toolsets: 启用的工具集名称列表。若为 None，返回所有工具。

        Returns:
            OpenAI function definitions 列表。
        """
        with self._lock:
            entries = self._tools.values()
            if enabled_toolsets is not None:
                toolset_set = set(enabled_toolsets)
                entries = [e for e in entries if e.toolset in toolset_set]
            return [e.schema for e in entries]

    def discover_builtins(self, tools_dir: Optional[Path] = None) -> List[str]:
        """发现并导入所有自注册的内置工具模块。

        扫描 tools_dir 下所有 .py 文件 (排除 __init__.py 和 registry.py)，
        动态导入它们，触发各自的 registry.register() 调用。

        Args:
            tools_dir: 工具目录路径。若为 None，使用本文件所在目录。

        Returns:
            成功导入的模块名列表。
        """
        if tools_dir is None:
            tools_dir = Path(__file__).resolve().parent

        imported: List[str] = []

        for py_file in sorted(tools_dir.glob("*.py")):
            module_name = py_file.stem
            # 跳过自身和 __init__
            if module_name in ("__init__", "registry"):
                continue
            if module_name.startswith("_"):
                continue

            try:
                # 构建完整模块路径: devai.tools.<module_name>
                full_name = f"devai.tools.{module_name}"
                importlib.import_module(full_name)
                imported.append(module_name)
                logger.debug("Discovered tool module: %s", module_name)
            except Exception:
                logger.exception("Failed to import tool module %s", module_name)

        return imported

    def clear(self) -> None:
        """清空所有注册的工具 (主要用于测试)。"""
        with self._lock:
            self._tools.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._tools)

    def __contains__(self, name: str) -> bool:
        with self._lock:
            return name in self._tools

    def __repr__(self) -> str:
        with self._lock:
            count = len(self._tools)
            names = sorted(self._tools.keys())
        return f"ToolRegistry(tools={count}, names={names})"


# 全局单例
registry = ToolRegistry()


def tool_error(message: str) -> dict:
    """返回标准化的工具错误响应。"""
    return {"success": False, "error": message}


def tool_ok(**kwargs: Any) -> dict:
    """返回标准化的工具成功响应。"""
    result: dict = {"success": True}
    result.update(kwargs)
    return result
