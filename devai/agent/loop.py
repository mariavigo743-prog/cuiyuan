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

from claude_agent_sdk import (
    AgentDefinition,
    ClaudeAgentOptions,
    Message,
    PermissionMode,
    query,
)

from devai.agent.cache import PromptCache
from devai.agent.compressor import ContextCompressor
from devai.agent.prompt_builder import (
    DEFAULT_AGENT_IDENTITY,
    MEMORY_GUIDANCE,
    SKILLS_GUIDANCE,
    TASK_COMPLETION_GUIDANCE,
)
from devai.agent.system_prompt import build_system_prompt
from devai.memory.store import MemoryStore
from devai.skills.index import skills_list
from devai.utils import get_devai_home, get_memories_dir, get_skills_dir

logger = logging.getLogger(__name__)


class AIAgent:
    """DevAI 对话引擎。

    管理完整的对话生命周期：系统提示词构建、消息历史追踪、
    工具执行调度、上下文压缩和会话持久化。
    """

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

        Args:
            user_message: 用户输入文本。

        Yields:
            逐步返回 Agent 的流式输出（文本 + 工具调用信息）。
        """
        self._turn_count += 1
        system_prompt = self._build_system_prompt()

        # 构建选项
        options = ClaudeAgentOptions(
            system_prompt=system_prompt,
            model=self.model,
            max_turns=self.max_iterations,
            permission_mode=PermissionMode.AUTO_ACCEPT,  # 自动接受所有工具调用（适合 API 服务）
            allowed_tools=[
                "Read",
                "Write",
                "Edit",
                "Bash",
                "Glob",
                "Grep",
                "WebSearch",
                "WebFetch",
            ],
            cwd=str(Path.cwd()),
            # 启用 DevAI 内置工具（通过 registry 发现）
            # web_search 工具会自动被发现并注册
        )

        # 如果有 API key，设置环境变量
        if self.api_key:
            options.env = {
                **options.env,
                "ANTHROPIC_API_KEY": self.api_key,
            }
        if self.base_url:
            options.env = {
                **options.env,
                "ANTHROPIC_BASE_URL": self.base_url,
            }

        # 导入 DevAI 工具（自动注册到 registry）
        try:
            from devai.tools import web_search  # 网络搜索
            from devai.tools import weather  # 天气查询
            from devai.tools import search_tools  # 会话搜索
            logger.debug("DevAI 工具已加载")
        except Exception as e:
            logger.warning("加载 DevAI 工具失败：%s", e)

        try:
            async for message in query(
                prompt=user_message,
                options=options,
            ):
                # 过滤掉 ACCEPT_EDITS 工具响应（模型尝试调用编辑工具，但我们只返回文本）
                if isinstance(message, dict):
                    msg_type = message.get("type", "")
                    if msg_type == "tool_result":
                        content = message.get("content", "")
                        if "ACCEPT_EDITS" in str(content):
                            continue  # 跳过工具确认响应
                yield self._format_sdk_message(message)
        except Exception as e:
            logger.error("Agent run error (turn=%d): %s", self._turn_count, e)
            yield f"\n❌ 错误：{e}"

    def _format_sdk_message(self, message: Message) -> str:
        """将 SDK 消息格式化为前端可显示的字符串。"""
        msg_type = message.get("type", "unknown")

        if msg_type == "assistant":
            content = message.get("content", "")
            if isinstance(content, list):
                parts = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            parts.append(block.get("text", ""))
                        elif block.get("type") == "tool_use":
                            parts.append(f"\n🔧 调用工具: `{block.get('name', 'unknown')}`")
                return "".join(parts)
            return str(content)

        elif msg_type == "tool_result":
            return ""  # 不显示工具结果到用户

        elif msg_type == "error":
            return f"\n⚠️ {message.get('error', 'Unknown error')}"

        return ""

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
        """检查是否需要上下文压缩。"""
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
