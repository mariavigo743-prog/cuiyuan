"""Agent Pool — 多租户 Agent 实例管理与 LRU 缓存。

从原 pool.py 拆分（执行/搜索逻辑移到 execution.py / search.py）。
本文件保留 AgentPool 生命周期 + stream_chat + 系统提示词 + RAG。
外部旧引用通过 execution/search 的重新导出保持兼容。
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

# 重新导出（向后兼容：litellm_engine / guardian / chat 等旧引用）。
# 注意：TOOLS 用模块引用而非值复制——MCP 工具合并会动态更新
# execution.TOOLS，值复制会拿到旧快照导致 MCP 工具不可见。
from devai.api import execution as _execution

TOOLS = _execution.TOOLS
_StreamCollector = _execution._StreamCollector
_build_tool_definitions = _execution._build_tool_definitions
_enabled_toolsets = _execution._enabled_toolsets
_execute_tool = _execution._execute_tool
_extract_delta = _execution._extract_delta
_call_registry_handler = _execution._call_registry_handler
from devai.api.search import (
    _tool_web_search,
    _tool_memory_search,
    _tool_memory_add,
)

from devai.utils import get_data_dir, get_memories_dir, get_skills_dir

logger = logging.getLogger(__name__)

# ── 工具调用最大轮次 ────────────────────────────────────────────────────────────
# 每轮 = 一次 LLM 调用 + 一次工具执行。桌面操作（接管模式）常需要连续
# see_screen + screen_click/screen_type/screen_key 多步，默认给到 30 轮，
# 可用环境变量 DEVAI_MAX_TOOL_ROUNDS 覆盖（CLI 端 loop.MAX_TOOL_ROUNDS 对齐）。
_MAX_TOOL_ROUNDS = max(1, int(os.environ.get("DEVAI_MAX_TOOL_ROUNDS", "30") or 30))

# ── 接管模式下免审批的屏幕操作工具 ──────────────────────────────────────────────
# 用户开启接管模式后，这些工具在该会话内免审批直接执行。
# bash/write_file/edit_file/open_webpage 等**永不豁免**（安全底线）。
_SCREEN_TAKEOVER_TOOLS = frozenset({
    "screen_click", "screen_type", "screen_move",
    "screen_scroll", "screen_key", "screen_drag",
})

# ── 审批模式 ────────────────────────────────────────────────────────────────────
# 4 档：auto（放行全自动）/ standard（标准）/ strict（严格全确认）/ readonly（只读）。
# 会话级覆盖存 metadata.approval_mode；全局默认走 env DEVAI_APPROVAL_MODE。
from devai.tools.approval_modes import (  # noqa: E402
    MODE_AUTO,
    MODE_READONLY,
    MODE_STANDARD,
    MODE_STRICT,
    READONLY_DENY_REASON,
    get_global_mode,
    is_valid_mode,
    mode_label,
)

# ── Agent 身份标识 ──────────────────────────────────────────────────────────────
AGENT_IDENTITY = """你是 DevAI，一个面向中文开发者的智能编程助手。

## 核心能力
- 编写、调试、优化代码（Python / JavaScript / Go / Rust / SQL 等）
- 设计系统架构和 RESTful API
- 搜索互联网获取最新技术信息（使用 web_search 工具）
- 查询天气（weather）、翻译文本（translate）、管理定时器（timer）
- 读写文件、执行终端命令（read_file / write_file / bash）
- 管理剪贴板、截图、浏览器自动化
- 查看屏幕理解用户当前在做什么（see_screen 工具），可点击/输入协助操作（screen_click / screen_type）
- 用户说"接管我的电脑""你来操作"时，先调 screen_takeover 进入接管模式，然后可连续用 screen_click / screen_move / screen_type / screen_key 操作，无需每次确认
- 用真实浏览器打开网页并理解页面内容（open_webpage 工具，会打开浏览器窗口）
- 管理和检索用户记忆（使用 memory_search / memory_add 工具）
- 浏览知识库文档回答知识管理类问题

## 行为准则
- 优先使用工具获取实时信息，而非凭记忆猜测
- 回答简洁准确，代码示例可直接运行
- 涉及时间的问题请使用工具搜索最新信息
- 用户要求记住的信息，使用 memory_add 工具保存
- 不确定时主动说明，不编造事实"""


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
    approval_mode: str = "",
) -> str:
    """构建完整的系统提示词：身份 + 技能索引 + 记忆快照 + 知识库。

    Args:
        approval_mode: 当前生效的审批模式（auto/standard/strict/readonly）。
            注入系统提示词，让 agent 知道自己的行动边界。
    """
    parts: list[str] = [AGENT_IDENTITY]

    # 技能索引（Tier 1 — 渐进式披露）
    # 合并全局内置技能（含插件技能 skills/<name>/）+ 租户技能，按 name 去重
    try:
        from devai.skills.index import skills_list
        from devai.utils import get_skills_dir

        skill_entries: list[dict] = []
        seen: set[str] = set()
        for directory in (get_skills_dir(), skills_dir):
            if directory and directory.exists():
                try:
                    for s in skills_list(directory):
                        if s.get("name") not in seen:
                            seen.add(s.get("name"))
                            skill_entries.append(s)
                except Exception:
                    logger.debug("技能索引加载失败 (dir=%s)", directory, exc_info=True)
        if skill_entries:
            lines = ["\n## 已安装技能"]
            for s in skill_entries:
                lines.append(f"- **{s.get('name')}** — {s.get('description')}")
            parts.append("\n".join(lines))
    except Exception:
        logger.debug("技能索引合并加载失败", exc_info=True)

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

    # 审批模式（告诉 agent 当前行动边界）
    mode = approval_mode if is_valid_mode(approval_mode) else get_global_mode()
    if mode == MODE_AUTO:
        mode_hint = (
            "## 当前审批模式：放行（全自动）\n"
            "所有工具（包括 bash / 写文件 / 编辑文件 / 屏幕操作）都已授权自动执行，"
            "无需征求用户确认。请放手完成用户的目标，但保持判断力：危险操作前先说明你打算做什么。"
        )
    elif mode == MODE_STRICT:
        mode_hint = (
            "## 当前审批模式：严格（全确认）\n"
            "**每一个工具调用（包括只读查询）都会弹窗请用户确认**。"
            "请尽量减少工具调用次数，把信息收集合并，并提前告诉用户你接下来要做什么。"
        )
    elif mode == MODE_READONLY:
        mode_hint = (
            "## 当前审批模式：只读\n"
            "**你只能执行只读/查询类工具**（读文件、搜索、看屏幕等）。"
            "任何修改类操作（写文件 / 编辑 / bash / 发送消息 / 定时任务等）都会被自动拒绝。"
            "请只用只读工具回答，或说明需要用户切回标准/放行模式才能执行修改操作。"
        )
    else:  # standard
        mode_hint = (
            "## 当前审批模式：标准\n"
            "只读工具自动执行；有副作用的工具（写文件 / bash / 屏幕操作等）会弹窗请用户确认。"
        )
    parts.append(mode_hint)

    # 时间戳
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    parts.append(f"---\n当前时间: {now}")

    return "\n\n".join(parts)


# ── 工具执行 ────────────────────────────────────────────────────────────────────


class AgentPool:
    """多租户 Agent 池 — LRU 缓存 + 闲时 TTL 逐出。"""

    MAX_AGENTS: int = 128
    IDLE_TTL_SECONDS: int = 3600
    EVICT_CHECK_INTERVAL: int = 300

    def __init__(self) -> None:
        self._agents: dict[str, Any] = {}
        self._memory_stores: dict[str, Any] = {}  # 每租户 MemoryStore
        self._last_access: dict[str, float] = {}
        # 鼠标键盘接管模式：{conv_id: {"tenant_id", "active_until"}}
        # 用户授权一次后，该会话内屏幕操作工具免审批（有 TTL，重启即失效）
        self._takeover: dict[str, dict[str, Any]] = {}
        # 会话审批模式缓存：{conv_id: mode}（持久化在 metadata.approval_mode，
        # 这里只是进程内加速；缺失时回退读 store）
        self._approval_modes: dict[str, str] = {}
        self._lock = threading.Lock()
        self._evict_running = False
        self._evict_thread: Optional[threading.Thread] = None
        self._data_dir = get_data_dir() / "api" / "agents"
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._start_eviction()

        # 绑定子代理运行器：delegate_task 工具通过 litellm 引擎运行独立子代理
        try:
            from devai.agent.subagent_runner import SubagentRunnerImpl
            from devai.tools.delegate import _subagent_runner
            _subagent_runner.bind(SubagentRunnerImpl())
            logger.info("子代理运行器已绑定（delegate_task 可用）")
        except Exception:
            logger.warning("子代理运行器绑定失败，delegate_task 不可用", exc_info=True)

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
            from devai.memory.meta import MemoryMetaStore
            from devai.memory.store import MemoryStore
            mem_dir = get_memories_dir() / "tenants" / self._sanitize(tenant_id)
            # 挂上元数据侧车：记忆仪表盘 / 热度降权 / 来源标记
            meta_store = MemoryMetaStore(mem_dir)
            store = MemoryStore(mem_dir, meta_store=meta_store)
            store.load_from_disk()
            self._memory_stores[key] = store
            logger.info("MemoryStore 已加载 (tenant=%s, entries=%d)", tenant_id, len(store.memory_entries))
        return self._memory_stores[key]

    def _get_skills_dir(self, tenant_id: str) -> Path:
        return get_skills_dir() / "tenants" / self._sanitize(tenant_id)

    # ── 鼠标键盘接管模式 ────────────────────────────────────────────────────────
    # 用户授权一次后，该会话内屏幕操作工具免审批（有 TTL，重启即失效）。
    # key 用 conversation_id 而非 tenant：租户内一个会话开接管不影响其他会话。

    def start_takeover(self, conversation_id: str, tenant_id: str, minutes: int = 5) -> None:
        """开启接管模式：minutes 分钟内该会话的屏幕操作工具免审批。"""
        minutes = max(1, min(int(minutes or 5), 30))
        with self._lock:
            self._takeover[conversation_id] = {
                "tenant_id": tenant_id,
                "active_until": time.time() + minutes * 60,
            }
        logger.info("接管模式开启 (conv=%s, tenant=%s, %d 分钟)", conversation_id, tenant_id, minutes)

    def stop_takeover(self, conversation_id: str) -> None:
        """停止接管模式。"""
        with self._lock:
            self._takeover.pop(conversation_id, None)
        logger.info("接管模式已停止 (conv=%s)", conversation_id)

    def is_takeover_active(self, conversation_id: str, tenant_id: str) -> bool:
        """当前会话是否在接管期内（自动清理过期）。"""
        with self._lock:
            e = self._takeover.get(conversation_id)
            if not e or e.get("tenant_id") != tenant_id:
                return False
            if time.time() > e.get("active_until", 0):
                self._takeover.pop(conversation_id, None)  # 过期自动回落审批
                return False
            return True

    # ── 会话审批模式 ─────────────────────────────────────────────────────────────

    def set_conversation_mode(self, conversation_id: str, mode: str) -> None:
        """设置会话审批模式（进程内缓存 + 持久化到 metadata）。

        Args:
            conversation_id: 会话 ID。
            mode: auto / standard / strict / readonly。
        """
        mode = mode if is_valid_mode(mode) else MODE_STANDARD
        with self._lock:
            self._approval_modes[conversation_id] = mode
        # 持久化到 store（metadata.approval_mode），重启后仍生效
        try:
            from devai.api.deps import get_session_store
            get_session_store().set_approval_mode(conversation_id, mode)
        except Exception:
            logger.debug("会话审批模式持久化失败 (conv=%s)", conversation_id, exc_info=True)

    def get_conversation_mode(self, conversation_id: str) -> str:
        """读取会话生效的审批模式。

        优先级：会话级覆盖（metadata.approval_mode）> 全局默认（env）> standard。
        进程内缓存加速；缓存缺失时回退读 store。
        """
        if conversation_id:
            with self._lock:
                cached = self._approval_modes.get(conversation_id)
            if cached and is_valid_mode(cached):
                return cached
            # 缓存未命中 → 读持久化的会话模式
            try:
                from devai.api.deps import get_session_store
                conv = get_session_store().get_conversation(conversation_id)
                if conv:
                    stored = get_session_store().get_approval_mode(conv)
                    if stored and is_valid_mode(stored):
                        with self._lock:
                            self._approval_modes[conversation_id] = stored
                        return stored
            except Exception:
                logger.debug("读取会话审批模式失败 (conv=%s)", conversation_id, exc_info=True)
        return get_global_mode()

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
            # 告诉前端实际使用的模型（切换器选择可能被后端默认值覆盖）
            yield {"type": "model", "name": resolved_model}

            # RAG
            if not rag_context:
                rag_context, _ = await asyncio.to_thread(_rag_build, user_message, tenant_id)

            # 记忆 & 技能
            memory_store = self._get_memory_store(tenant_id)
            skills_dir = self._get_skills_dir(tenant_id)

            # 会话审批模式（一次读取，整个流式过程生效）
            approval_mode = self.get_conversation_mode(conversation_id)

            # 系统提示词
            system_prompt = _build_system_prompt(
                tenant_id, rag_context=rag_context,
                memory_store=memory_store, skills_dir=skills_dir,
                approval_mode=approval_mode,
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

                    # 实时流式输出推理内容（deepseek-reasoner 等模型的 thinking）
                    if delta.get("reasoning_content"):
                        yield {"type": "reasoning", "content": delta["reasoning_content"]}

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

                # 解析工具调用
                parsed_calls = []
                for tc in tool_calls:
                    fn_name = tc["function"]["name"]
                    try:
                        fn_args = json.loads(tc["function"]["arguments"] or "{}")
                    except (json.JSONDecodeError, TypeError):
                        fn_args = {}
                    parsed_calls.append((tc["id"], fn_name, fn_args))

                # 先向前端推送所有 tool_call 状态
                for call_idx, (_, fn_name, fn_args) in enumerate(parsed_calls):
                    logger.info("工具调用: %s(%s)", fn_name, fn_args)
                    yield {
                        "type": "tool_call",
                        "name": fn_name,
                        "input": fn_args,
                        "call_id": call_idx,
                    }
                    # 触发 tool.call 钩子（后台执行）
                    try:
                        from devai.hooks.store import emit
                        emit("tool.call", tenant_id=tenant_id,
                             conversation_id=conversation_id,
                             tool=fn_name, args=fn_args)
                    except Exception:
                        logger.debug("tool.call 钩子触发失败", exc_info=True)

                # 逐个执行工具调用。
                # 安全工具可并发（参考 Hermes ThreadPoolExecutor），
                # 但危险工具（bash/write_file/edit_file）需要审批等待，
                # 逐个执行以保证审批与执行的对应关系。
                # 审计上下文：供 _execute_tool 记录租户/用户/会话
                _execute_tool._tenant_id = tenant_id
                _execute_tool._user_id = user_id
                _execute_tool._conversation_id = conversation_id
                from devai.tools.approval import (
                    cleanup_approval,
                    request_approval,
                    wait_for_approval,
                )

                for call_idx, (tc_id, fn_name, fn_args) in enumerate(parsed_calls):
                    # ── 审批模式 + 风险预算决策 ──
                    # 审批模式（会话级 > 全局）：auto 全自动 / strict 全审批 /
                    # readonly 只允许只读工具、修改类直接拒绝 / standard 走风险分级。
                    # 风险等级: high（必须审批）/ medium（消耗预算）/ low（自动）
                    from devai.tools.risk import (
                        RISK_HIGH,
                        RISK_LOW,
                        RISK_MEDIUM,
                        consume_medium_cost,
                        tool_risk_level,
                    )

                    risk = tool_risk_level(fn_name)
                    needs_approval = False
                    budget_denied = False   # 预算用完被拒（区别于用户拒绝）
                    mode_denied = False     # 只读模式下直接拒绝（不弹窗）

                    if approval_mode == MODE_AUTO:
                        # 放行：所有工具自动执行，不弹审批
                        needs_approval = False
                    elif approval_mode == MODE_STRICT:
                        # 严格：所有工具（含只读查询）都要审批
                        needs_approval = True
                    elif approval_mode == MODE_READONLY:
                        if risk == RISK_LOW:
                            needs_approval = False  # 只读/查询工具放行
                        else:
                            mode_denied = True      # 修改类工具直接拒绝，不弹窗
                            needs_approval = False
                    else:  # standard
                        if risk == RISK_HIGH:
                            needs_approval = True
                        elif risk == RISK_MEDIUM:
                            if not consume_medium_cost(fn_name, tenant_id=tenant_id):
                                needs_approval = True
                                budget_denied = True  # 预算透支，仍需审批

                    # 接管模式豁免：该会话在接管期内 + 是屏幕操作工具 → 免审批直接执行
                    if needs_approval and self.is_takeover_active(conversation_id, tenant_id) \
                            and fn_name in _SCREEN_TAKEOVER_TOOLS:
                        needs_approval = False

                    if mode_denied:
                        # 只读模式拒绝：不弹窗，直接返回拒绝结果 + 审计
                        result = json.dumps(
                            {"error": READONLY_DENY_REASON}, ensure_ascii=False,
                        )
                        try:
                            from devai.audit.log import record_action
                            record_action(
                                tool=fn_name, args=fn_args,
                                result=READONLY_DENY_REASON, outcome="denied",
                                tenant_id=tenant_id, user_id=user_id,
                                conversation_id=conversation_id,
                            )
                        except Exception:
                            logger.debug("审计记录失败", exc_info=True)
                        yield {
                            "type": "tool_result",
                            "name": fn_name,
                            "summary": "只读模式下已拒绝该操作",
                            "call_id": call_idx,
                            "ok": False,
                        }
                    elif needs_approval:
                        approval_id = request_approval(
                            fn_name, fn_args,
                            owner={"tenant_id": tenant_id, "user_id": user_id,
                                   "conversation_id": conversation_id},
                        )
                        # 向前端推送审批请求（带原因：高风险 / 预算超限）
                        yield {
                            "type": "approval_required",
                            "approval_id": approval_id,
                            "tool": fn_name,
                            "input": fn_args,
                            "reason": "预算已用完" if budget_denied else "危险操作",
                        }
                        try:
                            approved = await wait_for_approval(approval_id)
                        finally:
                            # 客户端断连（CancelledError）也必须清理，
                            # 否则审批条目永久滞留 → 内存泄漏
                            cleanup_approval(approval_id)

                        if not approved:
                            # 用户拒绝或超时：跳过执行，返回拒绝消息
                            result = json.dumps(
                                {"error": "用户拒绝了该操作"}, ensure_ascii=False,
                            )
                            # 审计：记录被拒操作
                            try:
                                from devai.audit.log import record_action
                                record_action(
                                    tool=fn_name, args=fn_args,
                                    result="用户拒绝了该操作", outcome="denied",
                                    tenant_id=tenant_id, user_id=user_id,
                                    conversation_id=conversation_id,
                                )
                            except Exception:
                                logger.debug("审计记录失败", exc_info=True)
                            yield {
                                "type": "tool_result",
                                "name": fn_name,
                                "summary": "用户拒绝了该操作",
                                "call_id": call_idx,
                                "ok": False,
                            }
                        else:
                            # 用户允许：执行
                            result = await _execute_tool(
                                fn_name, fn_args, memory_store,
                                tenant_id=tenant_id, user_id=user_id,
                                conversation_id=conversation_id,
                            )
                            yield {
                                "type": "tool_result",
                                "name": fn_name,
                                "summary": "✅ 已执行",
                                "call_id": call_idx,
                                "ok": True,
                            }
                    else:
                        # 安全工具：直接执行（并发批处理）
                        result = await _execute_tool(
                            fn_name, fn_args, memory_store,
                            tenant_id=tenant_id, user_id=user_id,
                            conversation_id=conversation_id,
                        )
                        summary = result[:200] + ("..." if len(result) > 200 else "")
                        yield {
                            "type": "tool_result",
                            "name": fn_name,
                            "summary": summary,
                            "call_id": call_idx,
                            "ok": True,
                        }

                    # 按原序追加 tool 结果
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": result,
                    })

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


