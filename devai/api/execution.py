"""工具执行引擎 — 工具定义、执行、审批/预算/审计编排、流式收集。

从原 pool.py 拆分（P3 架构统一 + 单文件瘦身）。
外部通过 pool.py 重新导出访问，保持向后兼容。
"""

import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from devai.utils import get_data_dir, get_memories_dir, get_skills_dir

logger = logging.getLogger(__name__)

# pool 内建工具（覆盖 registry 同名工具）：拆到 search.py，这里导入避免 NameError
from devai.api.search import _tool_memory_add, _tool_memory_search, _tool_web_search

# ── 工具调用最大轮次 ────────────────────────────────────────────────────────────

_ENABLED_TOOLSETS: Optional[list[str]] = None


def _enabled_toolsets() -> Optional[list[str]]:
    """解析启用的工具集列表。None 表示全部启用。"""
    global _ENABLED_TOOLSETS
    if _ENABLED_TOOLSETS is not None:
        return _ENABLED_TOOLSETS
    raw = os.environ.get("DEVAI_ENABLED_TOOLSETS", "all").strip().lower()
    if not raw or raw == "all":
        _ENABLED_TOOLSETS = None
    else:
        _ENABLED_TOOLSETS = [t.strip() for t in raw.split(",") if t.strip()]
    return _ENABLED_TOOLSETS


def _build_tool_definitions() -> list[dict]:
    """从工具注册表动态构建工具定义列表。

    调用 ``registry.discover_builtins()`` 导入所有内置工具模块，
    然后按启用的工具集返回 OpenAI function-calling 兼容定义。

    registry 的 schema 是顶层结构 ``{name, description, parameters}``，
    需转换为 OpenAI 格式 ``{type: "function", function: {...}}``。
    """
    from devai.tools.registry import registry

    try:
        registry.discover_builtins()
    except Exception:
        logger.exception("工具发现失败")

    # 插件工具：加载所有已安装插件注册的 Python 工具（幂等，reload_all_tools）
    try:
        from devai.plugins.manager import get_plugin_manager
        get_plugin_manager().reload_all_tools()
    except Exception:
        logger.exception("插件工具加载失败")

    toolsets = _enabled_toolsets()

    defs: list[dict] = []
    for entry in registry.get_all():
        if toolsets is not None and entry.toolset not in toolsets:
            continue
        schema = entry.schema
        if not isinstance(schema, dict):
            continue
        # registry schema 顶层即 {name, description, parameters}
        if "name" in schema and "parameters" in schema:
            defs.append({
                "type": "function",
                "function": {
                    "name": schema.get("name", ""),
                    "description": schema.get("description", ""),
                    "parameters": schema.get("parameters", {"type": "object", "properties": {}}),
                },
            })
        elif "function" in schema and isinstance(schema["function"], dict):
            # 已是 OpenAI 格式，直接复用
            defs.append(schema)

    # 调试日志：列出可用工具
    names = [d.get("function", {}).get("name", "?") for d in defs]
    logger.info("已加载 %d 个工具: %s", len(names), ", ".join(names))
    return defs


# 模块加载时构建工具定义（MCP 工具在首次构建时尝试合并）
TOOLS: list[dict] = _build_tool_definitions()


def rebuild_tools() -> list[dict]:
    """重建全局 TOOLS（registry 含插件工具），原地替换保持引用一致。

    引擎（pool/litellm_engine）用 ``from ... import TOOLS`` 持有同一列表引用，
    这里 clear + extend 而非重绑定，让已持有引用的模块自动看到新工具。
    """
    global TOOLS
    defs = _build_tool_definitions()
    TOOLS.clear()
    TOOLS.extend(defs)
    return TOOLS


def _merge_mcp_tools() -> list[dict]:
    """把 MCP 工具合并进工具集（异步连接，失败降级为空）。

    注意：MCP 工具定义无法在模块加载时同步获取（需 async 连接），
    所以这里只做一次尝试；真正的合并发生在 AgentPool 初始化后，
    通过 ``refresh_tools_with_mcp()`` 更新全局 TOOLS。
    """
    return TOOLS


async def refresh_tools_with_mcp() -> list[dict]:
    """连接 MCP 服务器并把工具合并进全局 TOOLS。

    在应用启动后调用（此时事件循环可用）。返回更新后的 TOOLS。

    注意：原地修改 TOOLS 列表（clear + extend），而不是重绑定变量——
    引擎（pool/litellm_engine）用 ``from ... import TOOLS`` 持有同一列表
    引用，重绑定会让它们永远看不到合并后的 MCP 工具。
    """
    global TOOLS
    try:
        from devai.tools.mcp_manager import get_mcp_tool_definitions

        mcp_defs = await get_mcp_tool_definitions()
        if not mcp_defs:
            return TOOLS
        # 合并：MCP 工具名带 server. 前缀，与内建不冲突
        existing = {d.get("function", {}).get("name") for d in TOOLS}
        added_defs: list[dict] = []
        for d in mcp_defs:
            fn_name = d.get("function", {}).get("name", "")
            if fn_name and fn_name not in existing:
                added_defs.append(d)
                existing.add(fn_name)
        if added_defs:
            TOOLS.extend(added_defs)  # 原地扩展，保持所有引用一致
            names = [d.get("function", {}).get("name", "?") for d in TOOLS]
            logger.info("合并 MCP 工具 %d 个，工具总数 %d", len(added_defs), len(TOOLS))
            logger.info("工具列表: %s", ", ".join(names))
    except Exception as exc:
        logger.debug("MCP 工具合并失败: %s", exc)
    return TOOLS



async def _execute_tool(
    name: str,
    args: dict,
    memory_store: Optional[Any] = None,
    *,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> str:
    """执行工具调用并返回序列化结果。

    工具解析顺序：
    1. pool 内建工具（web_search 多后端版 / memory_search / memory_add）
    2. 工具注册表（registry）中已注册的工具

    Args:
        tenant_id/user_id/conversation_id: 审计上下文，显式传入而非函数属性，
            避免并发请求互相覆盖导致审计记录归属错乱。
    """
    # 同步全局 memory_store，让 registry 的 `memory` 工具（handle_memory_tool
    # 依赖 set_memory_store 设置的全局）也能正常读写当前租户的记忆。
    # 否则模型调用 `memory` 工具会得到"MemoryStore 尚未初始化"。
    if memory_store is not None:
        try:
            from devai.tools.memory_tools import set_memory_store
            set_memory_store(memory_store)
        except Exception:
            pass

    import time as _time
    _start = _time.perf_counter()
    _outcome = "success"
    try:
        # 1. pool 内建工具（覆盖 registry 的同名工具，用更强的实现）
        if name == "web_search":
            return await _tool_web_search(args.get("query", ""), args.get("num", 5))
        elif name == "memory_search":
            return await _tool_memory_search(args.get("query", ""), memory_store)
        elif name == "memory_add":
            return await _tool_memory_add(
                args.get("content", ""), args.get("target", "memory"), memory_store,
            )

        # 2. MCP 工具（server__tool 命名格式，来自外部 MCP 服务器。
        #    server__tool 是 OpenAI 兼容格式——函数名不能含点号）
        if "__" in name:
            from devai.tools.mcp_manager import call_mcp_tool
            result = await call_mcp_tool(name, args)
            # call_mcp_tool 已返回文本；规范化跳过 registry
            return result

        # 3. 工具注册表
        from devai.tools.registry import registry

        entry = registry.get(name)
        if entry is None:
            return json.dumps({"error": f"未知工具: {name}"}, ensure_ascii=False)

        handler = entry.handler
        result = await _call_registry_handler(handler, args)

        # 规范化结果：dict → JSON 字符串；其他 → str
        if isinstance(result, dict):
            return json.dumps(result, ensure_ascii=False, default=str)
        return str(result)

    except Exception as e:
        logger.exception("工具执行失败: %s", name)
        _outcome = "error"
        return json.dumps({"error": str(e)}, ensure_ascii=False)

    finally:
        # 操作审计：无论成功/失败都留痕
        try:
            _dur_ms = int((_time.perf_counter() - _start) * 1000)
            from devai.audit.log import record_action

            record_action(
                tool=name,
                args=args,
                result=str(locals().get("result", "")) if _outcome != "error" else str(e),
                outcome=_outcome,
                tenant_id=tenant_id or getattr(_execute_tool, "_tenant_id", "default"),
                user_id=user_id or getattr(_execute_tool, "_user_id", ""),
                conversation_id=conversation_id or getattr(_execute_tool, "_conversation_id", ""),
                duration_ms=_dur_ms,
            )
        except Exception:
            logger.debug("审计记录失败", exc_info=True)


async def _call_registry_handler(handler: Any, args: dict) -> Any:
    """调用注册表工具 handler，兼容两种签名风格。

    registry 中的工具 handler 有两种调用方式：
    1. ``handler(args: dict, agent=None)`` — 整个参数 dict 作为第一个参数
    2. ``handler(path, offset=0, ...)`` — 展开的关键字参数

    通过检查第一个参数名是否为 ``args`` 来区分。
    同步 handler 在线程池运行，避免阻塞事件循环。
    """
    import inspect

    sig = inspect.signature(handler)
    params = list(sig.parameters.values())
    first_param = params[0].name if params else ""

    is_async = inspect.iscoroutinefunction(handler)

    if first_param == "args":
        # 风格 1: handler(args: dict, agent=None)
        if is_async:
            return await handler(args)
        return await asyncio.to_thread(handler, args)
    else:
        # 风格 2: handler(path=..., offset=...) — 展开参数
        # 只传 handler 能接受的参数，忽略多余的
        acceptable = {
            p.name: args[p.name]
            for p in params
            if p.name in args
        }
        if is_async:
            return await handler(**acceptable)
        return await asyncio.to_thread(handler, **acceptable)





class _StreamCollector:
    """收集流式 chunk，解析 delta 累积文本、推理内容和工具调用。"""

    def __init__(self):
        self._text_parts: list[str] = []
        self._reasoning_parts: list[str] = []
        self._tool_calls: dict[int, dict] = {}

    def feed(self, delta: dict) -> None:
        if delta.get("content"):
            self._text_parts.append(delta["content"])
        if delta.get("reasoning_content"):
            self._reasoning_parts.append(delta["reasoning_content"])
        for tc in delta.get("tool_calls", []):
            idx = tc.get("index", 0)
            if idx not in self._tool_calls:
                self._tool_calls[idx] = {
                    "id": tc.get("id", ""),
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                }
            merged = self._tool_calls[idx]
            if tc.get("id"):
                merged["id"] = tc["id"]
            fn = tc.get("function", {})
            if fn.get("name"):
                merged["function"]["name"] += fn["name"]
            if fn.get("arguments"):
                merged["function"]["arguments"] += fn["arguments"]

    def get_text(self) -> str:
        return "".join(self._text_parts)

    def get_reasoning(self) -> str:
        """累积的推理内容（DeepSeek-reasoner 等模型的 thinking）。"""
        return "".join(self._reasoning_parts)

    def get_tool_calls(self) -> list[dict]:
        return [self._tool_calls[i] for i in sorted(self._tool_calls)]


def _extract_delta(chunk: Any) -> Optional[dict]:
    """从 LiteLLM chunk 中提取 delta。"""
    try:
        if not chunk.choices:
            return None
        choice = chunk.choices[0]
    except (AttributeError, IndexError):
        return None

    delta = getattr(choice, "delta", None)
    if delta is None:
        return None

    result: dict = {}
    if hasattr(delta, "content") and delta.content:
        result["content"] = delta.content
    if hasattr(delta, "reasoning_content") and delta.reasoning_content:
        result["reasoning_content"] = delta.reasoning_content
    if hasattr(delta, "tool_calls") and delta.tool_calls:
        tcs = []
        for tc in delta.tool_calls:
            d: dict = {"index": getattr(tc, "index", 0)}
            if hasattr(tc, "id") and tc.id:
                d["id"] = tc.id
            fn: dict = {}
            if hasattr(tc, "function"):
                if hasattr(tc.function, "name") and tc.function.name:
                    fn["name"] = tc.function.name
                if hasattr(tc.function, "arguments") and tc.function.arguments:
                    fn["arguments"] = tc.function.arguments
            if fn:
                d["function"] = fn
            tcs.append(d)
        if tcs:
            result["tool_calls"] = tcs
    return result if result else None

