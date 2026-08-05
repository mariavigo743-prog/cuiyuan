"""Agent Pool — 多租户 Agent 实例管理与 LRU 缓存。

基于 DevAI 完整 Agent 架构：
- 三层系统提示词（身份 + 技能索引 + 记忆快照 + RAG）
- OpenAI 兼容工具调用循环（web_search、memory_search、memory_add）
- 每租户独立 MemoryStore + Skills 目录
- LRU 缓存 + 闲时 TTL 逐出
"""

from __future__ import annotations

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

# ── 工具调用最大轮次 ────────────────────────────────────────────────────────────
_MAX_TOOL_ROUNDS = 5

# ── Agent 身份标识 ──────────────────────────────────────────────────────────────
AGENT_IDENTITY = """你是 DevAI，一个面向中文开发者的智能编程助手。

## 核心能力
- 编写、调试、优化代码（Python / JavaScript / Go / Rust / SQL 等）
- 设计系统架构和 RESTful API
- 搜索互联网获取最新技术信息（使用 web_search 工具）
- 管理和检索用户记忆（使用 memory_search / memory_add 工具）
- 浏览知识库文档回答知识管理类问题

## 行为准则
- 优先使用工具获取实时信息，而非凭记忆猜测
- 回答简洁准确，代码示例可直接运行
- 涉及时间的问题请使用工具搜索最新信息
- 用户要求记住的信息，使用 memory_add 工具保存
- 不确定时主动说明，不编造事实"""

# ── 工具定义（OpenAI function calling 格式）─────────────────────────────────────
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "搜索互联网获取实时信息。用于查询最新新闻、技术文档、API 参考、产品信息等。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "搜索关键词。中英文均可，支持 site:、filetype: 等高级语法。",
                    },
                    "num": {
                        "type": "integer",
                        "description": "返回结果数量，默认 5，最大 10。",
                        "default": 5,
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_search",
            "description": "搜索 DevAI 记忆库中与查询相关的内容。用于查找之前保存的用户偏好、项目信息、约定等。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "搜索关键词。",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_add",
            "description": "将重要信息保存到 DevAI 记忆库。用户明确要求「记住」「保存」时使用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "要保存的记忆内容。简洁、信息密度高。",
                    },
                    "target": {
                        "type": "string",
                        "description": "记忆类型：'memory'=通用记忆，'user'=用户画像。",
                        "enum": ["memory", "user"],
                        "default": "memory",
                    },
                },
                "required": ["content"],
            },
        },
    },
]


# ── RAG 知识库增强 ──────────────────────────────────────────────────────────────


def _rag_enabled() -> bool:
    value = os.environ.get("DEVAI_RAG_ENABLED", "1").strip().lower()
    return value in ("1", "true", "yes", "on", "")


def _rag_build(user_message: str, tenant_id: str = "default") -> tuple[str, list[str]]:
    if not _rag_enabled():
        return "", []
    try:
        from devai.rag.engine import get_rag_engine

        engine = get_rag_engine(tenant_id)
        docs = engine.list_documents()
        if not docs:
            return "", []

        doc_list = "\n".join(f"- {d['title']}（{d['chunks']} 个分块）" for d in docs)
        results = engine.search(user_message, top_k=3)
        sections: list[str] = []
        refs: list[str] = []
        for r in results:
            if r["title"] not in refs:
                refs.append(r["title"])
            for chunk in r.get("matched_chunks", []):
                sections.append(f"[知识库《{r['title']}》]\n{chunk.strip()}")

        content = f"【知识库信息】当前知识库包含以下文档：\n{doc_list}\n\n"
        if sections:
            content += "【与用户问题相关的内容】\n\n" + "\n\n---\n\n".join(sections) + "\n\n"
        content += (
            "请优先依据上述知识库内容回答用户问题；"
            "如果内容与问题无关或不足以回答，请如实说明，不要编造知识库中不存在的信息。"
        )
        return content, refs
    except Exception:
        logger.exception("RAG 检索失败")
        return "", []


# ── 系统提示词构建 ──────────────────────────────────────────────────────────────


def _build_system_prompt(
    tenant_id: str,
    rag_context: str = "",
    memory_store: Optional[Any] = None,
    skills_dir: Optional[Path] = None,
) -> str:
    """构建完整的系统提示词：身份 + 技能索引 + 记忆快照 + 知识库。"""
    parts: list[str] = [AGENT_IDENTITY]

    # 技能索引（Tier 1 — 渐进式披露）
    if skills_dir and skills_dir.exists():
        try:
            from devai.skills.index import skills_list
            skills = skills_list(skills_dir)
            if skills:
                lines = ["\n## 已安装技能"]
                for s in skills:
                    lines.append(f"- **{s['name']}** — {s['description']}")
                parts.append("\n".join(lines))
        except Exception:
            logger.debug("技能索引加载失败", exc_info=True)

    # 记忆快照
    if memory_store is not None:
        try:
            mem_block = memory_store.build_system_prompt_text()
            if mem_block:
                parts.append(mem_block)
        except Exception:
            logger.debug("记忆快照加载失败", exc_info=True)

    # 知识库（RAG）
    if rag_context:
        parts.append(rag_context)

    # 时间戳
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    parts.append(f"---\n当前时间: {now}")

    return "\n\n".join(parts)


# ── 工具执行 ────────────────────────────────────────────────────────────────────


async def _execute_tool(name: str, args: dict, memory_store: Optional[Any] = None) -> str:
    """执行工具调用并返回序列化结果。"""
    try:
        if name == "web_search":
            return await _tool_web_search(args.get("query", ""), args.get("num", 5))
        elif name == "memory_search":
            return await _tool_memory_search(args.get("query", ""), memory_store)
        elif name == "memory_add":
            return await _tool_memory_add(
                args.get("content", ""), args.get("target", "memory"), memory_store,
            )
        else:
            return json.dumps({"error": f"未知工具: {name}"}, ensure_ascii=False)
    except Exception as e:
        logger.exception("工具执行失败: %s", name)
        return json.dumps({"error": str(e)}, ensure_ascii=False)


async def _tool_web_search(query: str, num: int = 5) -> str:
    """Web 搜索工具 — DuckDuckGo 免费搜索。"""
    import httpx

    if not query.strip():
        return json.dumps({"error": "搜索关键词为空"}, ensure_ascii=False)

    num = max(1, min(num, 10))
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://html.duckduckgo.com/html/",
                params={"q": query},
                headers={"User-Agent": "DevAI/1.0"},
                follow_redirects=True,
            )
            if resp.status_code != 200:
                return json.dumps(
                    {"error": f"搜索失败 HTTP {resp.status_code}"}, ensure_ascii=False,
                )

            # 简易 HTML 解析：提取结果标题 + 摘要
            from html.parser import HTMLParser

            class DDGParser(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.results: list[dict] = []
                    self._current: dict = {}
                    self._in_result = False
                    self._in_snippet = False
                    self._tag = ""

                def handle_starttag(self, tag, attrs):
                    self._tag = tag
                    attrs_dict = dict(attrs)
                    cls = attrs_dict.get("class", "")
                    if tag == "a" and "result__a" in cls:
                        self._current = {"title": "", "url": "", "snippet": ""}
                        self._in_result = True
                    if tag == "a" and "result__snippet" in cls:
                        self._in_snippet = True

                def handle_data(self, data):
                    if self._in_result and self._tag == "a":
                        self._current["title"] += data
                    if self._in_snippet:
                        self._current["snippet"] += data

                def handle_endtag(self, tag):
                    if tag == "a" and self._in_snippet:
                        self._in_snippet = False
                    if tag == "a" and self._in_result and self._current.get("title"):
                        self._current["title"] = self._current["title"].strip()
                        self._current["snippet"] = self._current["snippet"].strip()
                        if self._current["title"] and len(self.results) < num:
                            self.results.append(self._current)
                        self._current = {}
                        self._in_result = False

            parser = DDGParser()
            parser.feed(resp.text)
            results = parser.results[:num]

            if not results:
                return json.dumps(
                    {"message": f"未找到与「{query}」相关的结果"}, ensure_ascii=False,
                )

            formatted = [f"搜索: {query}\n"]
            for i, r in enumerate(results, 1):
                formatted.append(f"{i}. {r['title']}")
                if r["snippet"]:
                    formatted.append(f"   {r['snippet']}")
            return "\n".join(formatted)

    except Exception as e:
        return json.dumps({"error": f"搜索异常: {e}"}, ensure_ascii=False)


async def _tool_memory_search(query: str, memory_store: Optional[Any]) -> str:
    """搜索记忆库。"""
    if memory_store is None:
        return "记忆系统未初始化。"

    query = query.strip()
    if not query:
        return "请提供搜索关键词。"

    try:
        results = memory_store.search(query)
        if not results:
            return f"未找到与「{query}」相关的记忆。"

        lines = [f"记忆搜索结果 ({len(results)} 条):"]
        for r in results[:5]:
            lines.append(f"- [{r.get('target', 'memory')}] {r.get('content', '')[:200]}")
        return "\n".join(lines)
    except AttributeError:
        # 简易关键词匹配回退
        snapshot = memory_store.get_snapshot()
        all_entries = snapshot.memory_entries + snapshot.user_entries
        matched = [e for e in all_entries if query.lower() in e.lower()]
        if not matched:
            return f"未找到与「{query}」相关的记忆。"
        lines = [f"记忆搜索结果 ({len(matched)} 条):"]
        for m in matched[:5]:
            lines.append(f"- {m[:200]}")
        return "\n".join(lines)


async def _tool_memory_add(content: str, target: str, memory_store: Optional[Any]) -> str:
    """添加记忆。"""
    if memory_store is None:
        return "记忆系统未初始化。"

    content = content.strip()
    if not content:
        return "记忆内容不能为空。"

    try:
        result = memory_store.add(target if target in ("memory", "user") else "memory", content)
        return f"已保存记忆: {content[:100]}..."
    except Exception as e:
        return f"保存记忆失败: {e}"


# ── Agent Pool ──────────────────────────────────────────────────────────────────


class AgentPool:
    """多租户 Agent 池 — LRU 缓存 + 闲时 TTL 逐出。"""

    MAX_AGENTS: int = 128
    IDLE_TTL_SECONDS: int = 3600
    EVICT_CHECK_INTERVAL: int = 300

    def __init__(self) -> None:
        self._agents: dict[str, Any] = {}
        self._memory_stores: dict[str, Any] = {}  # 每租户 MemoryStore
        self._last_access: dict[str, float] = {}
        self._lock = threading.Lock()
        self._evict_running = False
        self._evict_thread: Optional[threading.Thread] = None
        self._data_dir = get_data_dir() / "api" / "agents"
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._start_eviction()
        logger.info("AgentPool 已创建 (max=%d, idle_ttl=%ds)", self.MAX_AGENTS, self.IDLE_TTL_SECONDS)

    def _start_eviction(self) -> None:
        if self._evict_running:
            return
        self._evict_running = True
        self._evict_thread = threading.Thread(
            target=self._eviction_loop, name="agent-pool-evict", daemon=True,
        )
        self._evict_thread.start()

    def _eviction_loop(self) -> None:
        while self._evict_running:
            time.sleep(self.EVICT_CHECK_INTERVAL)
            if not self._evict_running:
                break
            try:
                evicted = self.evict_idle()
                if evicted > 0:
                    logger.debug("AgentPool: 后台逐出 %d 个闲置 Agent", evicted)
            except Exception:
                logger.exception("AgentPool 后台逐出异常")

    def shutdown(self) -> None:
        self._evict_running = False
        if self._evict_thread is not None and self._evict_thread.is_alive():
            self._evict_thread.join(timeout=5.0)
        with self._lock:
            self._agents.clear()
            self._last_access.clear()
        logger.info("AgentPool 已关闭")

    def evict_idle(self) -> int:
        now = time.time()
        evicted = 0
        with self._lock:
            idle_keys = [
                k for k, last in self._last_access.items()
                if now - last > self.IDLE_TTL_SECONDS
            ]
            for key in idle_keys:
                self._agents.pop(key, None)
                self._last_access.pop(key, None)
                evicted += 1
        return evicted

    def _evict_lru(self) -> None:
        if not self._last_access:
            return
        lru_key = min(self._last_access, key=lambda k: self._last_access[k])
        self._agents.pop(lru_key, None)
        self._last_access.pop(lru_key, None)

    def _get_memory_store(self, tenant_id: str) -> Any:
        """获取或创建租户的 MemoryStore，惰性加载。"""
        key = f"mem:{tenant_id}"
        if key not in self._memory_stores:
            from devai.memory.store import MemoryStore
            mem_dir = get_memories_dir() / "tenants" / self._sanitize(tenant_id)
            store = MemoryStore(mem_dir)
            store.load_from_disk()
            self._memory_stores[key] = store
            logger.info("MemoryStore 已加载 (tenant=%s, entries=%d)", tenant_id, len(store.memory_entries))
        return self._memory_stores[key]

    def _get_skills_dir(self, tenant_id: str) -> Path:
        return get_skills_dir() / "tenants" / self._sanitize(tenant_id)

    # ── 流式对话（核心）──────────────────────────────────────────────────────────

    async def stream_chat(
        self,
        tenant_id: str,
        user_message: str,
        *,
        user_id: str = "",
        conversation_id: str = "",
        rag_context: str = "",
        history: Optional[list[dict[str, str]]] = None,
        model: Optional[str] = None,
    ) -> AsyncIterator[str]:
        """流式对话 — 系统提示词 + 工具调用 + 真流式。

        每次对话：
        1. 构建系统提示词（身份 + 技能 + 记忆 + 知识库）
        2. 调用 DeepSeek，带工具定义
        3. 如果模型请求工具调用，执行并回传结果
        4. 流式返回最终文本
        """
        import litellm
        from litellm import acompletion

        api_key = os.environ.get("LLM_API_KEY", "") or os.environ.get("DEEPSEEK_API_KEY", "")
        base_url = (
            os.environ.get("LLM_BASE_URL", "")
            or os.environ.get("DEEPSEEK_BASE_URL", "")
            or "https://api.deepseek.com/v1"
        )
        resolved_model = (
            model
            or os.environ.get("LLM_MODEL", "")
            or os.environ.get("DEEPSEEK_MODEL", "")
            or "deepseek-chat"
        )

        try:
            # RAG
            if not rag_context:
                rag_context, _ = await asyncio.to_thread(_rag_build, user_message, tenant_id)

            # 记忆 & 技能
            memory_store = self._get_memory_store(tenant_id)
            skills_dir = self._get_skills_dir(tenant_id)

            # 系统提示词
            system_prompt = _build_system_prompt(
                tenant_id, rag_context=rag_context,
                memory_store=memory_store, skills_dir=skills_dir,
            )

            # 构造消息列表
            messages: list[dict] = [{"role": "system", "content": system_prompt}]
            if history:
                messages.extend(history)
            messages.append({"role": "user", "content": user_message})

            # ── 工具调用循环 ──
            for _round in range(_MAX_TOOL_ROUNDS):
                response = await acompletion(
                    model=f"openai/{resolved_model}",
                    api_key=api_key,
                    api_base=base_url,
                    messages=messages,
                    tools=TOOLS,
                    max_tokens=4096,
                    stream=True,
                )

                # 收集流式响应，同时实时 yield 文本
                collected = _StreamCollector()
                async for chunk in response:
                    delta = _extract_delta(chunk)
                    if delta is None:
                        continue
                    collected.feed(delta)

                    # 实时流式输出文本
                    if delta.get("content"):
                        yield {"type": "text", "content": delta["content"]}

                # 检查是否有工具调用
                tool_calls = collected.get_tool_calls()
                if not tool_calls:
                    return  # 模型给了最终文本回答

                # 有工具调用：追加 assistant 消息 + 执行工具 + 追加 tool 结果
                assistant_msg: dict = {"role": "assistant", "content": collected.get_text() or None}
                if tool_calls:
                    assistant_msg["tool_calls"] = tool_calls
                messages.append(assistant_msg)

                for tc in tool_calls:
                    fn_name = tc["function"]["name"]
                    fn_args = json.loads(tc["function"]["arguments"])
                    logger.info("工具调用: %s(%s)", fn_name, fn_args)

                    # 向前端推送工具调用状态
                    yield {
                        "type": "tool_call",
                        "name": fn_name,
                        "input": fn_args,
                    }

                    result = await _execute_tool(fn_name, fn_args, memory_store)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": result,
                    })

                    # 向前端推送工具结果摘要
                    summary = result[:200] + ("..." if len(result) > 200 else "")
                    yield {
                        "type": "tool_result",
                        "name": fn_name,
                        "summary": summary,
                    }

            # 超过最大轮次仍未结束
            yield "\n\n[已达到最大工具调用轮次]"

        except Exception as e:
            logger.error("stream_chat 错误 (tenant=%s, conv=%s): %s", tenant_id, conversation_id, e)
            raise

    # ── 内部辅助 ─────────────────────────────────────────────────────────────────

    @staticmethod
    def _sanitize(s: str) -> str:
        if not s:
            return "default"
        return "".join(c if c.isalnum() or c in "-_" else "_" for c in s)[:64]


# ── 流式响应收集器 ──────────────────────────────────────────────────────────────


class _StreamCollector:
    """收集流式 chunk，解析 delta 累积文本和工具调用。"""

    def __init__(self):
        self._text_parts: list[str] = []
        self._tool_calls: dict[int, dict] = {}

    def feed(self, delta: dict) -> None:
        if delta.get("content"):
            self._text_parts.append(delta["content"])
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
