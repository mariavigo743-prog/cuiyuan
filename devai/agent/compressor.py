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

# P1④ 压缩熔断阈值：LLM 摘要连续失败该次数后降级为规则回退（不再尝试调 LLM）。
# 参考 Hermes 产线数据——"连续 3 次失败后继续重试基本无望"（曾有一会话在这条
# 恢复路径上连续失败三千余次）。
_SUMMARY_FAILURE_LIMIT = 3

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

    # 长工具结果替换占位符（Hermes: "[Old tool output cleared to save context space]"）
    PRUNED_TOOL_PLACEHOLDER = "[旧工具输出已清理以节省上下文]"

    def __init__(
        self,
        threshold: float = 0.75,
        context_length: int = 128_000,
        protect_first_n: int = 3,
        protect_last_n: int = 6,
        prune_min_chars: int = 1500,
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
        # 迭代再压缩：上次摘要传给 LLM"合并更新"而非从头总结（Hermes 同款）
        self._previous_summary: Optional[str] = None
        # Phase-1 无 LLM 剪枝阈值：超过该字符数的 tool 结果被替换为占位符
        self._prune_min_chars: int = prune_min_chars
        # P1④ 压缩熔断：LLM 摘要连续失败次数。达阈值后压缩降级为纯规则回退，
        # 不再每次压缩都尝试调 LLM 摘要又失败（参考 Hermes 产线数据：连续 3 次
        # 失败后继续重试基本无望）。规则回退有产出，压缩本身仍可用。
        self._consecutive_summary_failures = 0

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

    def _build_summary_prompt(
        self, middle: list[dict], *, previous_summary: Optional[str] = None,
        query: Optional[str] = None,
    ) -> str:
        """构建用于摘要生成的提示词。

        提取重要的上下文信息：
        - 用户的目标和需求
        - 已做出的决策
        - 文件变更记录
        - 待解决的问题

        上下文感知压缩（书 2.7 实验 2-9 最优策略）：传入 query 时把当前
        用户意图纳入压缩决策——"Given the search query: {...}"，引导摘要
        保留与当前任务相关的信息密度，而非通用摘要。

        迭代再压缩（参考 Hermes context_compressor.py）：传入 previous_summary
        时提示模型"合并更新"而非从头总结，信息跨多次压缩保留。
        """
        parts: list[str] = []
        if previous_summary:
            parts.append(
                "以下是之前对话窗口的摘要：\n"
                f"{previous_summary}\n\n"
                "请在**不丢失已有信息**的前提下，把下面新增对话合并更新进上面的摘要"
                "（不要从头重新总结）：\n\n"
            )
        parts.extend([
            "请将以下对话内容压缩为结构化的摘要。保留：\n",
            "1. **用户目标**: 用户想要完成什么？\n",
            "2. **已做决策**: 重要的技术决策和约定\n",
            "3. **文件变更**: 创建/修改/删除了哪些文件\n",
            "4. **关键发现**: 重要的错误、解决方案或注意事项\n",
            "5. **待解决问题**: 尚未完成或需要跟进的事项\n\n",
        ])
        # 上下文感知：把当前查询意图纳入压缩决策，摘要针对当前任务而非通用
        if query:
            parts.append(f"当前用户查询/任务意图：{query[:500]}\n")
            parts.append(
                "压缩时**优先保留与上述任务意图直接相关的信息**"
                "（关键文件、决策、结论），可对无关细节更激进的精简。\n\n"
            )
        parts.append("--- 对话内容 ---\n")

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

    def _prune_tool_results(self, messages: list[dict]) -> list[dict]:
        """Phase-1 无 LLM 剪枝：长工具结果替换为占位符。

        参考 Hermes context_compressor.py ``_prune_old_tool_results``。
        在 LLM 摘要**前**执行，免费省 token（工具输出常是上下文大头）。
        DevAI 工具结果带 ``[HH:MM:SS][工具调用 #N: name]`` 前缀，保留前
        120 字符即可保住"何时/调用了什么"的信息，后续大段输出替换为占位符。

        Returns:
            剪枝后的消息列表。
        """
        if not messages:
            return messages
        result: list[dict] = []
        for msg in messages:
            if msg.get("role") == "tool":
                content = msg.get("content")
                if isinstance(content, str) and len(content) > self._prune_min_chars:
                    head = content[:120].rstrip()
                    msg = dict(msg)
                    # 冻结缓存（书 2.3）：占位符带内容指纹——同一工具结果无论
                    # 何时剪枝/是否跨会话，产出字节完全相同的替换串，
                    # 保证上下文缓存字节流一致（命中 KV Cache）。
                    import hashlib

                    fp = hashlib.sha256(content.encode("utf-8")).hexdigest()[:8]
                    msg["content"] = (
                        f"{head}\n{self.PRUNED_TOOL_PLACEHOLDER}"
                        f"[内容指纹:{fp}]"
                    )
            result.append(msg)
        return result

    def _cleanup_orphaned_pairs(self, messages: list[dict]) -> list[dict]:
        """清理孤儿 tool_call/tool_result 对，防 head/tail 边界拆散配对。

        参考 Hermes context_compressor.py ``_sanitize_tool_pairs``：
        - 丢弃无对应 assistant tool_calls 的孤儿 tool 结果
        - assistant 有 tool_calls 但结果缺失 → 剥掉 tool_calls 键（保留文本），
          模型绝不会看到无人应答的工具调用（防 400 / 幻觉重试）

        Returns:
            清理后的消息列表。
        """
        if not messages:
            return messages
        # 两遍扫描：先收集全部 assistant 声明的 call_id 与真实出现的 tool 结果 id，
        # 再据"有结果的 call"决定保留/剥离。单遍扫描无法知道结果是否缺失。
        declared: set[str] = set()
        present: set[str] = set()
        for msg in messages:
            if msg.get("role") == "assistant":
                for tc in (msg.get("tool_calls") or []):
                    if isinstance(tc, dict) and tc.get("id"):
                        declared.add(tc["id"])
            elif msg.get("role") == "tool":
                cid = msg.get("tool_call_id", "")
                if cid:
                    present.add(cid)
        answered = declared & present

        result: list[dict] = []
        for msg in messages:
            role = msg.get("role")
            if role == "assistant":
                tcs = msg.get("tool_calls") or []
                if tcs:
                    keep = [
                        tc for tc in tcs
                        if isinstance(tc, dict) and tc.get("id") in answered
                    ]
                    if len(keep) != len(tcs):
                        msg = dict(msg)
                        msg["tool_calls"] = keep  # 无结果的 call 剥掉，防模型重复应答
                result.append(msg)
            elif role == "tool":
                cid = msg.get("tool_call_id", "")
                if cid and cid not in declared:
                    continue  # 孤儿 tool 结果（head/tail 边界拆散），丢弃
                result.append(msg)
            else:
                result.append(msg)
        return result

    def _fix_role_alternation(
        self, head: list[dict], summary_message: dict, tail: list[dict],
    ) -> tuple[list[dict], dict, list[dict]]:
        """修复摘要装配后的 role 交替（防相邻同 role 被 provider 拒）。

        参考 Hermes 压缩装配：head 末条与 summary 同 role → 翻转 summary；
        翻转后又撞 tail 首条 → 改为合并（summary 吸收 tail[0] 内容并 drop）。
        保留 metadata.compaction 标记。
        """
        # head 可能为空（protect_first_n=0）——退化直接返回
        if not head:
            return head, summary_message, tail
        head_last_role = head[-1].get("role", "user")
        summary_role = summary_message.get("role", "user")
        tail_first_role = tail[0].get("role", "user") if tail else None

        if head_last_role == summary_role:
            flipped = "assistant" if summary_role == "user" else "user"
            # 翻转后是否撞 tail 首条？撞 → 合并，不撞 → 翻转
            if tail_first_role == flipped:
                # 合并：summary 吸收 tail[0]，drop 之（保交替且不丢 tail 首条信息）
                merged_content = (
                    f"{summary_message.get('content', '')}\n\n"
                    f"[以下为压缩时保留的最近消息]\n{tail[0].get('content', '')}"
                )
                merged = dict(summary_message)
                merged["content"] = merged_content
                return head, merged, tail[1:]
            summary_message = dict(summary_message)
            summary_message["role"] = flipped
        return head, summary_message, tail

    async def compress(self, messages: list[dict], *, query: Optional[str] = None) -> list[dict]:
        """执行压缩。

        策略（参考 Hermes context_compressor.py）:
        1. 保护头部 N 条消息（含系统提示词上下文）
        2. 保护尾部 N 条消息（最近的关键交互）
        3. **Phase-1 无 LLM 剪枝**：中间段长工具结果替换为占位符
        4. 中间部分对话生成摘要（优先 LLM，失败回退规则提取）
        5. **迭代再压缩**：有上次摘要则让 LLM"合并更新"
        6. 装配后修 role 交替 + 清理孤儿工具对

        Args:
            query: 当前用户查询/任务意图（上下文感知压缩——摘要针对当前任务）。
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

        # Phase-1 无 LLM 剪枝：长工具结果占位符（也缩小 LLM 摘要输入）
        middle = self._prune_tool_results(middle)

        # 生成摘要：迭代再压缩（有上次摘要 → 合并更新）；LLM 失败回退规则提取
        # P1④ 压缩熔断：LLM 摘要连续失败达阈值 → 直接规则回退，不再尝试调 LLM
        # （防每次压缩都白调摘要模型又失败）
        if self._consecutive_summary_failures >= _SUMMARY_FAILURE_LIMIT:
            summary_text = ""
            logger.warning(
                "LLM 摘要连续失败 %d 次，压缩降级为规则回退",
                self._consecutive_summary_failures,
            )
        else:
            summary_text = await self._llm_summarize(
                middle, previous_summary=self._previous_summary, query=query,
            )
        if summary_text:
            self._consecutive_summary_failures = 0
            self._previous_summary = summary_text  # 迭代再压缩锚点
        else:
            self._consecutive_summary_failures += 1
            summary_text = self._generate_summary(middle)

        # 构建摘要消息
        summary_message = {
            "role": "user",
            "content": f"{SUMMARY_PREFIX}{summary_text}",
            "metadata": {"compaction": True, "compressed_count": len(middle)},
        }

        # role 交替保护 + 孤儿工具对清理（防 provider 400）
        head, summary_message, tail = self._fix_role_alternation(head, summary_message, tail)
        assembled = head + [summary_message] + tail
        assembled = self._cleanup_orphaned_pairs(assembled)

        self.compression_count += 1
        self.last_prompt_tokens = self._estimate_tokens(assembled)
        logger.info(
            "Compression #%d complete: %d messages → %d (summary: %d chars)",
            self.compression_count,
            len(messages),
            len(assembled),
            len(summary_text),
        )

        return assembled

    async def _llm_summarize(
        self, middle: list[dict], *, previous_summary: Optional[str] = None,
        query: Optional[str] = None,
    ) -> str:
        """用 LLM 生成对话摘要（语义保留，上下文感知）。

        复用统一 litellm 引擎的 DeepSeek 配置。失败或未配置时返回空串，
        由调用方回退到规则提取。

        Args:
            previous_summary: 上次压缩摘要；传入则提示模型合并更新。
            query: 当前用户查询意图；传入则摘要优先保留任务相关信息。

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

            prompt = self._build_summary_prompt(
                middle, previous_summary=previous_summary, query=query,
            )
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
