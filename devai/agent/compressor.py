"""默认上下文压缩引擎。

参考 Hermes context_compressor.py — 使用辅助模型生成对话摘要。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any

from devai.agent.context import ContextEngine

logger = logging.getLogger(__name__)

# 摘要前缀 — 告诉模型 summary 只是参考，最新用户消息才是唯一指令
SUMMARY_PREFIX = (
    "[CONTEXT COMPACTION — REFERENCE ONLY]\n"
    "以下内容是之前对话窗口的压缩摘要。将其视为背景参考，"
    "而非活动指令。只响应此摘要之后的**最新用户消息**，"
    "那才是当前任务的唯一权威来源。\n\n"
)

# 历史性章节标题（不会被视为当前待办事项）
HISTORICAL_TASK_HEADING = "## 历史任务快照"
HISTORICAL_IN_PROGRESS_HEADING = "## 历史进行中状态"
HISTORICAL_PENDING_ASKS_HEADING = "## 历史用户待办"


class ContextCompressor(ContextEngine):
    """使用辅助模型进行对话摘要的上下文压缩引擎。"""

    @property
    def name(self) -> str:
        return "compressor"

    def __init__(
        self,
        threshold: float = 0.75,
        context_length: int = 128_000,
        protect_first_n: int = 3,
        protect_last_n: int = 6,
    ) -> None:
        self.threshold_percent = threshold
        self.context_length = context_length
        self.protect_first_n = protect_first_n
        self.protect_last_n = protect_last_n
        self.threshold_tokens = int(context_length * threshold)
        # 状态初始化 —— 否则 update_from_response/should_compress/compress
        # 首次调用 AttributeError（历史 bug：压缩三端全失效的根因之一）
        self.last_prompt_tokens: int = 0
        self.last_completion_tokens: int = 0
        self.last_total_tokens: int = 0
        self.compression_count: int = 0

    def update_from_response(self, usage: dict[str, Any]) -> None:
        """更新 token 统计。"""
        self.last_prompt_tokens = usage.get("prompt_tokens", usage.get("input_tokens", 0))
        self.last_completion_tokens = usage.get(
            "completion_tokens", usage.get("output_tokens", 0)
        )
        self.last_total_tokens = usage.get("total_tokens", 0)

    def should_compress(self, current_tokens: Optional[int] = None,
                        context_length: Optional[int] = None) -> bool:
        """检查是否需要压缩。

        兼容两种调用方式：
        - 无参：基于内部统计（last_prompt_tokens）
        - 带参（current_tokens / context_length）：由调用方估算，覆盖内部状态
        """
        tokens = self.last_prompt_tokens if current_tokens is None else int(current_tokens)
        length = self.context_length if context_length is None else int(context_length)
        return tokens > int(length * self.threshold_percent)

    def _estimate_tokens(self, messages: list[dict]) -> int:
        """粗略估算消息列表的 token 数（~4 chars/token）。"""
        total = 0
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str):
                total += len(content) // 4
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        total += len(str(block)) // 4
        return total

    def _build_summary_prompt(self, middle: list[dict]) -> str:
        """构建用于摘要生成的提示词。

        提取重要的上下文信息：
        - 用户的目标和需求
        - 已做出的决策
        - 文件变更记录
        - 待解决的问题
        """
        parts = [
            "请将以下对话内容压缩为结构化的摘要。保留：\n",
            "1. **用户目标**: 用户想要完成什么？\n",
            "2. **已做决策**: 重要的技术决策和约定\n",
            "3. **文件变更**: 创建/修改/删除了哪些文件\n",
            "4. **关键发现**: 重要的错误、解决方案或注意事项\n",
            "5. **待解决问题**: 尚未完成或需要跟进的事项\n\n",
            "--- 对话内容 ---\n",
        ]

        for msg in middle:
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            if isinstance(content, list):
                text_parts = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text_parts.append(block.get("text", ""))
                content = " ".join(text_parts)

            # 截断超长内容
            content_str = str(content)
            if len(content_str) > 2000:
                content_str = content_str[:2000] + "\n... [truncated]"

            parts.append(f"[{role}]: {content_str}\n")

        return "".join(parts)

    async def compress(self, messages: list[dict]) -> list[dict]:
        """执行压缩。

        策略:
        1. 保护头部 N 条消息（含系统提示词上下文）
        2. 保护尾部 N 条消息（最近的关键交互）
        3. 中间部分对话生成摘要（优先 LLM，失败回退规则提取）
        4. 替换为摘要消息
        """
        if len(messages) <= self.protect_first_n + self.protect_last_n + 5:
            logger.debug("Too few messages to compress (%d)", len(messages))
            return messages

        head = messages[: self.protect_first_n]
        tail = messages[-self.protect_last_n :]
        middle = messages[self.protect_first_n : -self.protect_last_n]

        if not middle:
            return messages

        logger.info(
            "Compressing %d messages → head(%d) + summary + tail(%d)",
            len(messages),
            len(head),
            len(tail),
        )

        # 生成摘要：优先 LLM 摘要（语义保留），失败回退规则提取
        summary_text = await self._llm_summarize(middle)
        if not summary_text:
            summary_text = self._generate_summary(middle)

        # 构建摘要消息
        summary_message = {
            "role": "user",
            "content": f"{SUMMARY_PREFIX}{summary_text}",
            "metadata": {"compaction": True, "compressed_count": len(middle)},
        }

        self.compression_count += 1
        self.last_prompt_tokens = self._estimate_tokens(head + [summary_message] + tail)
        logger.info(
            "Compression #%d complete: %d messages → %d (summary: %d chars)",
            self.compression_count,
            len(messages),
            len(head) + 1 + len(tail),
            len(summary_text),
        )

        return head + [summary_message] + tail

    async def _llm_summarize(self, middle: list[dict]) -> str:
        """用 LLM 生成对话摘要（语义保留）。

        复用统一 litellm 引擎的 DeepSeek 配置。失败或未配置时返回空串，
        由调用方回退到规则提取。

        Returns:
            摘要文本；失败返回空串。
        """
        import os

        try:
            from litellm import acompletion

            api_key = os.environ.get("LLM_API_KEY", "") or os.environ.get("DEEPSEEK_API_KEY", "")
            base_url = (
                os.environ.get("LLM_BASE_URL", "")
                or os.environ.get("DEEPSEEK_BASE_URL", "")
                or "https://api.deepseek.com/v1"
            )
            model = (
                os.environ.get("LLM_MODEL", "")
                or os.environ.get("DEEPSEEK_MODEL", "")
                or "deepseek-chat"
            )
            if not api_key:
                return ""

            prompt = self._build_summary_prompt(middle)
            resp = await acompletion(
                model=f"openai/{model}",
                api_key=api_key,
                api_base=base_url,
                messages=[
                    {"role": "system", "content": "你是对话摘要助手。只输出结构化摘要，不添加对话。"},
                    {"role": "user", "content": prompt},
                ],
                max_tokens=2048,
                stream=False,
            )
            if resp and resp.choices:
                text = (resp.choices[0].message.content or "").strip()
                if len(text) > 20:
                    return text
        except Exception as e:
            logger.debug("LLM 摘要失败，回退规则提取: %s", e)
        return ""

    def _generate_summary(self, middle: list[dict]) -> str:
        """生成中间对话的摘要。

        在没有辅助 LLM 的情况下，采用规则提取关键行：
        - 保留错误消息
        - 保留工具调用摘要
        - 保留用户指令
        """
        key_lines: list[str] = []

        for msg in middle:
            content = msg.get("content", "")
            role = msg.get("role", "unknown")

            if isinstance(content, list):
                text_parts = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "tool_use":
                            key_lines.append(
                                f"🔧 工具: {block.get('name', '?')} "
                                f"({json.dumps(block.get('input', {}), ensure_ascii=False)[:100]})"
                            )
                        elif block.get("type") == "text":
                            text_parts.append(block.get("text", ""))
                content = " ".join(text_parts)

            content_str = str(content).strip()
            if not content_str:
                continue

            # 提取错误行
            if re.search(r"(?i)(error|exception|failed|traceback|错误)", content_str):
                for line in content_str.split("\n"):
                    if re.search(r"(?i)(error|exception|failed|traceback|错误)", line):
                        key_lines.append(f"[{role}] ❌ {line.strip()[:200]}")
                        break

            # 提取用户指令
            elif role == "user" and len(content_str) > 10:
                # 截取前 200 字符
                short = content_str[:200]
                key_lines.append(f"[{role}] {short}")

            # 提取助手关键行（文件路径）
            elif role == "assistant":
                file_refs = re.findall(r"`([^`]+\.(?:py|ts|js|rs|go|java|yaml|json|toml))`", content_str)
                if file_refs:
                    key_lines.append(
                        f"[{role}] 涉及文件: {', '.join(file_refs[:5])}"
                    )
                else:
                    short = content_str[:150]
                    if len(short) > 20:
                        key_lines.append(f"[{role}] {short}")

        if not key_lines:
            return json.dumps(
                {
                    HISTORICAL_TASK_HEADING: "无重要内容",
                    "备注": f"压缩了 {len(middle)} 条消息",
                },
                ensure_ascii=False,
                indent=2,
            )

        # 构建结构化摘要
        sections = {
            HISTORICAL_TASK_HEADING: [
                line for line in key_lines if line.startswith("[user]")
            ][:5],
            HISTORICAL_IN_PROGRESS_HEADING: [
                line for line in key_lines if line.startswith("[assistant]")
            ][:5],
            "错误记录": [
                line for line in key_lines if "❌" in line
            ][:3],
        }

        result = []
        for heading, items in sections.items():
            if items:
                result.append(f"\n{heading}")
                for item in items:
                    result.append(f"  - {item}")

        return "\n".join(result) if result else f"压缩了 {len(middle)} 条消息"


# 便捷工厂
def create_compressor(**kwargs: Any) -> ContextCompressor:
    """创建压缩器实例的便捷函数。"""
    return ContextCompressor(**kwargs)
