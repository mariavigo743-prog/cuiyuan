"""工具执行引擎 — 工具定义、执行、审批/预算/审计编排、流式收集。

从原 pool.py 拆分（P3 架构统一 + 单文件瘦身）。
外部通过 pool.py 重新导出访问，保持向后兼容。
"""

import asyncio
import json
import logging
import os
import re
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


# 文件类工具：path 参数基于会话工作目录解析相对路径（Claude Code 式工作文件夹）
_FILE_TOOLS_WITH_PATH = frozenset({
    "read_file", "write_file", "edit_file",
})


# ── 并行工具执行（Hermes 借鉴） ────────────────────────────────────────────────
# 并行安全工具 = 只读/查询/无内部顺序依赖（可同时跑不互相影响）。
# 有内部状态的（memory/todo/timer）、有副作用需审批的、MCP（共享连接）→ 串行。
# 对应 Hermes _NEVER_PARALLEL_TOOLS + _PARALLEL_SAFE_TOOLS：交互式/路径冲突/非安全工具是 barrier。
_PARALLEL_SAFE_TOOLS = frozenset({
    "read_file", "glob", "grep",          # 只读文件
    "web_search", "weather", "translate",  # 外部查询
    "clock", "session_search",             # 无状态查询
    "knowledge_base",                      # RAG 检索
})


def _is_parallel_safe(name: str) -> bool:
    """工具是否可与其他工具并行执行。MCP 工具（含 __）保守串行。"""
    if "__" in name:
        return False
    return name in _PARALLEL_SAFE_TOOLS


async def execute_tool_batch(
    calls: list[tuple[int, str, dict]],
    *,
    memory_store: Optional[Any] = None,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> dict[int, str]:
    """执行一批工具调用：并行安全工具 gather 并发，其余逐个串行。

    参考 Hermes _plan_tool_batch_segments + _execute_tool_calls_concurrent：
    - 保持模型原始调用顺序（结果按 call 序回填，乱序不越界）
    - **失败隔离**：单个工具异常不影响同批其他调用，异常结果包装为
      详细错误串回填（对应 Hermes"故障边界控制"——不波及独立调用）
    - 并行安全工具同批并发（asyncio.gather），非安全工具是 barrier

    Args:
        calls: [(call_index, tool_name, args), ...]
        memory_store: 传给 _execute_tool 的记忆存储。

    Returns:
        {call_index: result_str} — 每个调用都有结果（含失败的错误串）。
    """
    results: dict[int, str] = {}

    async def _run_one(idx: int, name: str, args: dict) -> tuple[int, str]:
        try:
            r = await _execute_tool(
                name, args, memory_store,
                tenant_id=tenant_id, user_id=user_id,
                conversation_id=conversation_id,
            )
            return idx, r
        except Exception as e:
            # 失败隔离：工具异常不中断同批其他调用
            logger.exception("并行工具 %s 执行失败", name)
            from devai.agent.error_advice import build_detailed_error

            return idx, json.dumps(
                build_detailed_error(e, tool=name, args=args),
                ensure_ascii=False, default=str,
            )

    # 按原始顺序扫描，连续可并行的一段 gather，遇 barrier 先收段再串行
    i = 0
    n = len(calls)
    while i < n:
        if _is_parallel_safe(calls[i][1]):
            # 收集连续并行安全段
            batch: list[tuple[int, str, dict]] = []
            j = i
            while j < n and _is_parallel_safe(calls[j][1]):
                batch.append(calls[j])
                j += 1
            # 段内 gather 并发（失败隔离：gather 不 raise，异常已包装）
            seg_results = await asyncio.gather(*[_run_one(idx, name, args) for idx, name, args in batch])
            for idx, res in seg_results:
                results[idx] = res
            i = j
        else:
            # barrier：逐个串行（保持顺序与副作用边界）
            idx, name, args = calls[i]
            _bidx, _bres = await _run_one(idx, name, args)
            results[_bidx] = _bres
            i += 1

    return results


def _tool_fingerprint(name: str, args: dict) -> str:
    """计算"工具名+参数"指纹，用于重复调用循环检测（P1③）。

    对应 Harness 故障恢复方法论的"重复调用指纹"：相同指纹反复出现就是
    无进展循环的明确信号（参考 Hermes ``_deduplicate_tool_calls`` + 读循环
    tracker）。参数按键排序序列化，保证语义等价调用得到同一指纹。
    """
    import hashlib
    import json as _json

    raw = f"{name}|{_json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _mcp_full_name(tool_def: dict) -> str:
    """把 TOOLS 里的 MCP 工具名 ``server__tool`` 还原为 ``server.tool``。

    ``get_active_tool_map()`` 的 key 是 ``server.tool``（mcp.py:399 构造），
    而 LLM 可见的工具名是 ``server__tool``（mcp.py:445 把点换成双下划线）。
    rsplit 从右取第一个 ``__``，避免 server/tool 名本身含双下划线时误判。
    """
    fn_name = (tool_def.get("function") or {}).get("name", "")
    if "__" not in fn_name:
        return fn_name
    server, tool = fn_name.rsplit("__", 1)
    return f"{server}.{tool}"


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

    # 经 registry.get_definitions() 过滤：toolset 过滤 + check_fn 门控
    # （工具按前置条件自动出现/消失，参考 Hermes tools/registry.py）。
    # get_definitions 在锁外求值 check_fn，重建时每次重估。
    defs: list[dict] = []
    for schema in registry.get_definitions(toolsets):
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


def _tool_msg_content(result: str, *, conversation_id: str, tool_name: str) -> str:
    """构建给模型的工具消息内容：时间戳 + 调用序号前缀。

    状态栏技术 ①时间戳跟踪 + ②工具调用计数器逐次标记：
    ``[HH:MM:SS][工具调用 #N: name] <结果>``

    N 是该会话中该工具的累计调用次数（含本次），触发模型的模式识别
    （第 1 次失败检查路径 → 第 2 次列出目录 → 第 3 次主动换方案）。
    时间戳用本地时区（与状态栏一致）。
    """
    from devai.agent.status_bar import status_bar
    from devai.cron.tz import local_now

    ts = local_now().strftime("%H:%M:%S")
    count = status_bar.tool_count(conversation_id, tool_name)
    return f"[{ts}][工具调用 #{count}: {tool_name}] {result}"


# bash cd 跟踪：`cd <path>`（独立命令）→ 更新会话级工作目录。
# `$` 锚定：含 &&/;/| 的复合命令不匹配（子 shell 语义不持久），不跟踪。
_CD_RE = re.compile(r"^cd\s+(?:--\s+)?([^;&|\n]+?)\s*$")


def _track_bash_cwd(command: str, conv_id: str) -> None:
    """从 bash 命令解析简单的 cd 并更新状态栏会话级 cwd。

    只处理独立 ``cd X`` 命令（忽略含 &&/; 的复合命令，那是子 shell 语义
    不持久）。相对路径基于当前会话 cwd（无则进程 cwd）解析。
    """
    if not command or not conv_id:
        return
    m = _CD_RE.match(command.strip())
    if not m:
        return
    raw = m.group(1).strip().strip('"\'')
    if not raw or raw in ("-", "~", ".."):
        return
    try:
        from devai.agent.status_bar import status_bar

        base = status_bar.get_cwd(conv_id) or str(Path.cwd().resolve())
        target = Path(raw).expanduser()
        if not target.is_absolute():
            target = Path(base) / target
        status_bar.set_cwd(conv_id, str(target.resolve()))
    except OSError:
        pass


async def refresh_tools_with_mcp() -> list[dict]:
    """连接 MCP 服务器并把工具合并进全局 TOOLS。

    在应用启动后调用（此时事件循环可用）。返回更新后的 TOOLS。

    注意：原地修改 TOOLS 列表（clear + extend），而不是重绑定变量——
    引擎（pool/litellm_engine）用 ``from ... import TOOLS`` 持有同一列表
    引用，重绑定会让它们永远看不到合并后的 MCP 工具。
    """
    global TOOLS
    try:
        from devai.tools.mcp_manager import get_active_tool_map, get_mcp_tool_definitions

        mcp_defs = await get_mcp_tool_definitions()
        if not mcp_defs:
            return TOOLS
        # check_fn 门控（MCP 侧）：只暴露当前已连接 server 的工具。
        # _tool_map key 是 "server.tool"（带点），TOOLS 里是 "server__tool"，
        # 用 rsplit("__", 1) 还原——server 断连后不再向模型暴露失效工具
        # （参考 Hermes tools/registry.py check_fn 的"server 下线即不广告工具"）。
        active = set(get_active_tool_map().keys())
        if active:
            mcp_defs = [
                d for d in mcp_defs
                if _mcp_full_name(d) in active
            ]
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
    # Sidecar 独立验证（书 4.3）：高危工具在 auto 审批下无人工把关时，
    # 用独立 LLM 对结构化参数做二次判断。fail-open——真正的闸门是审批模式；
    # 此处是增强，默认关闭（DEVAI_SIDECAR_ENABLED）。
    try:
        from devai.security.sidecar import sidecar_enabled, sidecar_guard

        if sidecar_enabled():
            deny_reason = await sidecar_guard(name, args)
            if deny_reason:
                logger.warning("Sidecar 拒绝高危工具 %s: %s", name, deny_reason)
                return json.dumps(
                    {"error": deny_reason}, ensure_ascii=False,
                )
    except Exception:
        pass  # Sidecar 故障不阻塞（fail-open）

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
    # 可观测性：工具调用 span（自动挂到当前 trace 下）
    _trace_span = None
    try:
        from devai.trace.tracer import get_tracer

        _tr = get_tracer()
        if _tr.enabled and _tr.current_trace():
            try:
                import json as _json

                _args_summary = _json.dumps(args, ensure_ascii=False, default=str)
            except Exception:
                _args_summary = str(args)
            _trace_span = _tr.begin_span(
                "tool", name, input_=_args_summary,
                tenant_id=tenant_id or getattr(_execute_tool, "_tenant_id", "default"),
            )
    except Exception:
        _trace_span = None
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

        # ── 会话工作目录：文件类工具的相对 path 基于会话 cwd 解析（Claude Code 式） ──
        # read_file/write_file/edit_file 等 path 相对时 → 拼到会话工作目录前。
        # 绝对路径不受影响。未设工作目录则保持原行为（进程 cwd 解析）。
        if name in _FILE_TOOLS_WITH_PATH and isinstance(args, dict):
            p = args.get("path") or args.get("file_path")
            if isinstance(p, str) and p and not Path(p).is_absolute() \
                    and not p.startswith("~"):
                try:
                    from devai.agent.status_bar import status_bar
                    base = status_bar.get_cwd(
                        conversation_id or getattr(_execute_tool, "_conversation_id", ""),
                    ) or str(Path.cwd().resolve())
                    resolved = str((Path(base) / p).resolve())
                    if "path" in args:
                        args["path"] = resolved
                    elif "file_path" in args:
                        args["file_path"] = resolved
                except Exception:
                    logger.debug("会话工作目录解析失败（保持原路径）", exc_info=True)

        # 3. 工具注册表
        from devai.tools.registry import check_fn_available, registry

        entry = registry.get(name)
        if entry is None:
            return json.dumps({"error": f"未知工具: {name}"}, ensure_ascii=False)

        # 运行时 check_fn 门控（fail-closed）：即使工具定义在构建时已可见，
        # 前置条件失效后也拦截调用（参考 Hermes tools/registry.py）。
        if not check_fn_available(entry):
            return json.dumps(
                {"error": f"工具 {name} 当前不可用（前置条件未满足），请检查配置后重试"},
                ensure_ascii=False,
            )

        handler = entry.handler
        result = await _call_registry_handler(handler, args)

        # bash cd 跟踪：更新会话级工作目录（状态栏显示正确上下文）
        if name == "bash":
            _track_bash_cwd(
                str(args.get("command", "")),
                conversation_id or getattr(_execute_tool, "_conversation_id", ""),
            )

        # 规范化结果：dict → JSON 字符串；其他 → str
        if isinstance(result, dict):
            return json.dumps(result, ensure_ascii=False, default=str)
        return str(result)

    except Exception as e:
        logger.exception("工具执行失败: %s", name)
        _outcome = "error"
        # 详细错误信息：错误类型 + 参数 JSON + 调用栈 + 针对性修复建议。
        # 帮助模型从盲目重试转向分析性解决（文件不存在→先检查目录等）。
        from devai.agent.error_advice import build_detailed_error

        _trace_error = str(e)
        return json.dumps(
            build_detailed_error(e, tool=name, args=args),
            ensure_ascii=False, default=str,
        )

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
            # 可观测性：结束工具 span（记结果摘要 + 耗时 + 错误）
            if _trace_span:
                _result_summary = str(locals().get("result", ""))
                if len(_result_summary) > 500:
                    _result_summary = _result_summary[:500] + "…"
                get_tracer().end_span(
                    _trace_span,
                    status=_outcome,  # success / error / denied
                    error=_trace_error if _outcome == "error" else "",
                    output=_result_summary,
                )
        except Exception:
            logger.debug("审计/追踪记录失败", exc_info=True)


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

    def set_finish_reason(self, reason: Optional[str]) -> None:
        """记录本轮最终 finish_reason（供截断检测：=="length" 即输出触顶）。"""
        if reason:
            self._finish_reason = reason

    def get_finish_reason(self) -> Optional[str]:
        return getattr(self, "_finish_reason", None)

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


def _extract_finish_reason(chunk: Any) -> Optional[str]:
    """从 LiteLLM chunk 提取 finish_reason（== "length" 即输出触顶被截断）。

    参考 Hermes chat_completion_helpers.py：finish_reason="length" 是
    provider 给出的"输出上限已到"信号，需接续而非当最终答复结束。
    """
    try:
        if not chunk.choices:
            return None
        return getattr(chunk.choices[0], "finish_reason", None) or None
    except (AttributeError, IndexError):
        return None


def _extract_usage(chunk: Any) -> Optional[dict]:
    """从 LiteLLM 流式 chunk 提取 usage（含 DeepSeek 前缀缓存命中统计）。

    DeepSeek 每次响应返回 ``prompt_cache_hit_tokens``（前缀缓存命中）与
    ``prompt_cache_miss_tokens``（需真正计算的 token）：
    - cache_read  = 命中部分（DeepSeek 仅 0.1x 计费）
    - cache_write = 未命中部分（首次计算，可写入缓存供后续复用）

    usage 只在流式响应的**最后一个 chunk** 携带（OpenAI 兼容约定），
    因此各轮调用自行累积。

    优先级：
    1. ``chunk._hidden_params["devai_raw_usage"]`` — litellm 补丁保存的原始
       usage dict（含 DeepSeek 缓存字段，见 devai.litellm_compat）。
    2. ``chunk.usage`` — litellm Usage 对象 / 原生 dict，兼容
       ``prompt_tokens_details.cached_tokens`` 兜底。

    Args:
        chunk: litellm 流式 chunk。

    Returns:
        归一化 usage 字典（input/output/cache_read/cache_write），无则 None。
    """
    try:
        # 1. litellm 补丁保存的原始 usage（含 prompt_cache_hit/miss_tokens）
        hidden = getattr(chunk, "_hidden_params", None) or {}
        raw_usage = hidden.get("devai_raw_usage")
        if isinstance(raw_usage, dict):
            prompt = raw_usage.get("prompt_tokens", 0) or 0
            completion = raw_usage.get("completion_tokens", 0) or 0
            hit = raw_usage.get("prompt_cache_hit_tokens")
            details = raw_usage.get("prompt_tokens_details") or {}
            if hit is None and isinstance(details, dict):
                hit = details.get("cached_tokens")
            miss = raw_usage.get("prompt_cache_miss_tokens")
            hit = int(hit or 0)
            if miss is None:
                miss = max(0, int(prompt) - hit)
            else:
                miss = int(miss)
            return {
                "input_tokens": int(prompt),
                "output_tokens": int(completion),
                "cache_read_tokens": hit,
                "cache_write_tokens": miss,
            }

        usage = getattr(chunk, "usage", None)
        if usage is None:
            return None
        if hasattr(usage, "get"):  # dict 形态
            prompt = usage.get("prompt_tokens", 0) or 0
            completion = usage.get("completion_tokens", 0) or 0
            hit = usage.get("prompt_cache_hit_tokens")
            details = usage.get("prompt_tokens_details") or {}
            if hit is None and isinstance(details, dict):
                hit = details.get("cached_tokens")
            miss = usage.get("prompt_cache_miss_tokens")
        else:  # 对象形态（litellm Usage，provider 原生字段透传）
            prompt = getattr(usage, "prompt_tokens", 0) or 0
            completion = getattr(usage, "completion_tokens", 0) or 0
            hit = getattr(usage, "prompt_cache_hit_tokens", None)
            details = getattr(usage, "prompt_tokens_details", None)
            if hit is None and details is not None:
                hit = getattr(details, "cached_tokens", None)
            miss = getattr(usage, "prompt_cache_miss_tokens", None)

        hit = int(hit or 0)
        # miss 未显式给出时，从 total - hit 推算，保证 read + write == input
        if miss is None:
            miss = max(0, int(prompt) - hit)
        else:
            miss = int(miss)

        return {
            "input_tokens": int(prompt),
            "output_tokens": int(completion),
            "cache_read_tokens": hit,
            "cache_write_tokens": miss,
        }
    except Exception:
        return None

