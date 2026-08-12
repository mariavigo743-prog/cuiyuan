"""DevAI Agent 核心对话循环。

参考 Hermes conversation_loop.py 和 Claude Agent SDK 构建。
管理会话生命周期、消息历史、工具执行和上下文压缩。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from devai.agent.cache import PromptCache
from devai.agent.compressor import ContextCompressor
from devai.agent.prompt_builder import (
    DEFAULT_AGENT_IDENTITY,
    MEMORY_GUIDANCE,
    SKILLS_GUIDANCE,
    TASK_COMPLETION_GUIDANCE,
)
from devai.memory.store import MemoryStore
from devai.skills.index import skills_list
from devai.utils import get_devai_home, get_memories_dir, get_skills_dir

logger = logging.getLogger(__name__)


class AIAgent:
    """DevAI 对话引擎。

    管理完整的对话生命周期：系统提示词构建、消息历史追踪、
    工具执行调度、上下文压缩和会话持久化。
    """

    # 单轮工具调用最大轮次（与 API 端 pool._MAX_TOOL_ROUNDS 对齐，同样可被
    # DEVAI_MAX_TOOL_ROUNDS 覆盖）。桌面操作/接管模式需要更多轮次。
    # 注意 max_iterations 是给原 claude-agent-sdk 的 max_turns（100 轮对话），
    # 不是单轮内工具循环上限 —— 模型陷入工具循环时靠它兜底。
    MAX_TOOL_ROUNDS: int = 30

    def __init__(
        self,
        *,
        model: str = "deepseek:deepseek-chat",
        provider: str = "deepseek",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        effort: str = "xhigh",
        max_iterations: int = 100,
        session_id: Optional[str] = None,
        platform: str = "cli",
        home_dir: Optional[Path] = None,
        memory_store: Optional[MemoryStore] = None,
    ) -> None:
        self.home_dir = home_dir or get_devai_home()
        self.model = model
        self.provider = provider
        self.api_key = api_key
        self.base_url = base_url
        self.effort = effort
        self.max_iterations = max_iterations
        self.session_id = session_id or str(uuid.uuid4())
        self.platform = platform

        # 记忆系统
        self._memory_store = memory_store or MemoryStore(get_memories_dir(self.home_dir))
        self._memory_store.load_from_disk()

        # 技能系统
        self._skills_dir = get_skills_dir(self.home_dir)
        self._skills_cache: Optional[list[dict]] = None

        # 上下文压缩
        self._compressor = ContextCompressor(threshold=0.75)

        # 提示词缓存（保持 API 前缀缓存）
        self._prompt_cache = PromptCache()

        # 系统提示词
        self._system_prompt: Optional[str] = None

        # 消息历史
        self._messages: list[dict] = []

        # 统计
        self._turn_count: int = 0
        self._total_input_tokens: int = 0
        self._total_output_tokens: int = 0
        self._session_start = datetime.now(timezone.utc).isoformat()

        # 记录
        self._persist_disabled: bool = False
        self._skip_memory: bool = False

        logger.info(
            "AIAgent initialized session=%s model=%s platform=%s",
            self.session_id,
            self.model,
            self.platform,
        )

    # ── 系统提示词 ────────────────────────────────────────

    def _build_system_prompt(self) -> str:
        """构建系统提示词（首次调用后缓存以复用 API 前缀缓存）。"""
        if self._system_prompt is not None:
            return self._system_prompt

        parts: list[str] = []

        # Stable 层：身份 + 工具指导 + 技能索引
        parts.append(DEFAULT_AGENT_IDENTITY)
        parts.append(SKILLS_GUIDANCE)
        parts.append(MEMORY_GUIDANCE)
        parts.append(TASK_COMPLETION_GUIDANCE)

        # 技能索引
        skills = skills_list(self._skills_dir)
        if skills:
            parts.append("\n## 已安装技能\n")
            for s in skills:
                parts.append(f"- **{s['name']}** — {s['description']}")

        # Volatile 层：记忆快照
        memory_block = self._memory_store.build_system_prompt_text()
        if memory_block:
            parts.append(memory_block)

        self._system_prompt = "\n\n".join(parts)
        return self._system_prompt

    def invalidate_prompt_cache(self) -> None:
        """使系统提示词缓存失效（如技能变更后）。"""
        self._system_prompt = None
        self._prompt_cache.invalidate()

    # ── 主对话循环 ────────────────────────────────────────

    async def run(self, user_message: str) -> AsyncIterator[str]:
        """执行一轮对话，流式返回结果。

        基于统一的 LiteLLM 引擎（``devai.agent.litellm_engine``），与
        API 端（pool.stream_chat）共用同一套工具定义、执行逻辑和配置，
        保证 CLI / gateway / Web 三端行为一致。

        工具调用直接执行（AUTO_ACCEPT，本地可信场景，无审批弹窗）。

        Args:
            user_message: 用户输入文本。

        Yields:
            逐步返回 Agent 的流式输出（文本块 + ``🔧 调用工具`` 标记）。
        """
        self._turn_count += 1
        system_prompt = self._build_system_prompt()

        # 解析模型名（去掉 "provider:" 前缀）
        model = self.model or "deepseek-chat"
        if ":" in model:
            model = model.split(":", 1)[1]

        # 多轮历史：严格 user/assistant 交替，末尾必须是 user 的下一条是 assistant
        history = [
            m for m in self._messages
            if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
        ]
        # 去掉末尾未完成的 user 轮次，保证历史以 assistant 结尾
        if history and history[-1]["role"] == "user":
            history = history[:-1]

        try:
            from devai.agent.litellm_engine import litellm_chat_stream

            # 状态栏：TODO / 环境 / 侧信道（CLI 端以 session_id 为键）
            from devai.agent.status_bar import status_bar
            status_block = status_bar.build(self.session_id)

            text_parts: list[str] = []
            async for kind, data in litellm_chat_stream(
                system_prompt=system_prompt,
                user_message=user_message,
                history=history,
                memory_store=self._memory_store,
                model=model,
                api_key=self.api_key,
                base_url=self.base_url,
                max_tool_rounds=self.MAX_TOOL_ROUNDS,
                # CLI 本地可信场景：高危工具免审批直接执行（AUTO_ACCEPT）
                allow_high_risk=True,
                status_key=self.session_id,
                status_block=status_block,
            ):
                if kind == "text":
                    content = data.get("content", "")
                    if content:
                        text_parts.append(content)
                        yield content
                elif kind == "tool_call":
                    name = data.get("name", "工具")
                    yield f"\n🔧 调用工具: `{name}`"

            # 记录本轮历史（供多轮上下文）
            self._messages.append({"role": "user", "content": user_message})
            full_reply = "".join(text_parts)
            if full_reply.strip():
                self._messages.append({"role": "assistant", "content": full_reply})

            # 状态栏：记录回复完成时间（侧信道：距上次回复间隔）
            status_bar.note_reply(self.session_id)

            # 近似 token 统计（4 字符 ≈ 1 token）
            self._total_input_tokens += (len(system_prompt) + len(user_message)) // 4
            self._total_output_tokens += len(full_reply) // 4

            # 上下文压缩：消息数超过阈值时用 LLM 摘要替换中间段
            # （历史 bug：maybe_compress 定义了但从不在 run() 调用 → 压缩从未触发）
            try:
                await self.maybe_compress()
            except Exception as e:
                logger.warning("上下文压缩异常（不影响对话）: %s", e)

            # 学习闭环：对话后自动提炼记忆 / 创建技能（CLI/gateway 全覆盖）
            try:
                from devai.api.learning import trigger_review_agent
                trigger_review_agent(self)
            except Exception:
                logger.debug("学习复盘触发失败", exc_info=True)

        except Exception as e:
            logger.error("Agent run error (turn=%d): %s", self._turn_count, e)
            yield f"\n❌ 错误：{e}"

    # ── 会话管理 ──────────────────────────────────────────

    def reset(self) -> None:
        """重置会话（新 session_id，清空消息历史）。"""
        old_id = self.session_id
        self.session_id = str(uuid.uuid4())
        self._messages = []
        self._turn_count = 0
        self._prompt_cache.invalidate()
        logger.info("Session reset: %s → %s", old_id, self.session_id)

    def get_snapshot(self) -> dict[str, Any]:
        """获取当前会话快照（用于后台复盘 fork）。"""
        return {
            "session_id": self.session_id,
            "model": self.model,
            "provider": self.provider,
            "platform": self.platform,
            "turn_count": self._turn_count,
            "input_tokens": self._total_input_tokens,
            "output_tokens": self._total_output_tokens,
            "started_at": self._session_start,
            "messages": list(self._messages),
        }

    def estimate_tokens(self) -> int:
        """粗略估算当前消息历史的 token 数（4 字符 ≈ 1 token）。"""
        total_chars = sum(
            len(str(m.get("content", ""))) for m in self._messages
        )
        return total_chars // 4

    def should_compress(self) -> bool:
        """检查是否需要上下文压缩。

        用**条数阈值**（60 条 ≈ 30 轮），而不是 token 阈值——128K 的 75%
        对日常对话几乎永不触发（历史教训）。与 API 端 chat.py 一致。
        """
        if len(self._messages) < 60:
            return False
        return self._compressor.should_compress(
            current_tokens=self.estimate_tokens(),
            context_length=self._compressor.context_length,
        )

    async def maybe_compress(self) -> bool:
        """必要时执行上下文压缩。返回 True 表示已压缩。"""
        if not self.should_compress():
            return False

        logger.info("Compressing context (turn=%d, estimated_tokens=%d)",
                     self._turn_count, self.estimate_tokens())
        try:
            self._messages = await self._compressor.compress(self._messages)
            self._prompt_cache.invalidate()
            return True
        except Exception as e:
            logger.error("Context compression failed: %s", e)
            return False

    def get_usage_report(self) -> dict[str, Any]:
        """获取当前会话的使用统计。"""
        return {
            "session_id": self.session_id,
            "model": self.model,
            "turns": self._turn_count,
            "input_tokens": self._total_input_tokens,
            "output_tokens": self._total_output_tokens,
            "estimated_total_tokens": self._total_input_tokens + self._total_output_tokens,
            "started_at": self._session_start,
            "duration_seconds": (
                datetime.now(timezone.utc) -
                datetime.fromisoformat(self._session_start)
            ).total_seconds(),
        }


# ── 模块级便捷函数 ──────────────────────────────────────────


def create_agent(
    model: Optional[str] = None,
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    **kwargs: Any,
) -> AIAgent:
    """创建 AIAgent 实例的便捷函数。"""
    return AIAgent(
        model=model or "deepseek:deepseek-chat",
        provider=provider or "deepseek",
        api_key=api_key,
        base_url=base_url,
        **kwargs,
    )
