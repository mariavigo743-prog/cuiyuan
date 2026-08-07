"""统一的 LiteLLM 对话引擎 — API / CLI / gateway 共享。

P3 架构统一：把 ``devai/api/pool.py`` 的 litellm 工具循环抽成可复用引擎，
供 ``devai/agent/loop.py``（CLI/gateway 的 ``AIAgent``）使用。这样三端
共用同一套工具定义、工具执行逻辑和 DeepSeek 配置，行为收敛成一套。

工具定义/执行直接复用 pool 的实现（``TOOLS`` / ``_execute_tool``），
保证 CLI 与 Web 端能调用完全相同的工具集，且学习闭环全覆盖。
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, AsyncIterator, Optional

logger = logging.getLogger(__name__)


async def litellm_chat_stream(
    *,
    system_prompt: str,
    user_message: str,
    history: Optional[list[dict[str, Any]]] = None,
    memory_store: Any = None,
    model: str = "deepseek-chat",
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    max_tool_rounds: int = 20,
    allow_high_risk: bool = False,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """LiteLLM 流式对话 + 工具循环（与 API 端 stream_chat 同源）。

    Args:
        system_prompt: 系统提示词。
        user_message: 用户消息。
        history: 多轮历史（user/assistant 消息列表）。
        memory_store: 租户/用户的 MemoryStore（供 memory_search/add 工具）。
        model: 模型名（如 "deepseek-chat"）。
        api_key: DeepSeek API key。
        base_url: OpenAI 兼容 base url。
        max_tool_rounds: 工具调用最大轮次。
        allow_high_risk: 是否允许高危工具（bash/write_file/edit_file/屏幕操作）。
            CLI 本地可信场景传 True（无审批弹窗）；IM gateway 默认 False——
            高危工具被直接拒绝（安全护栏，防止公开 bot 触发主机操作）。

    Yields:
        ``(kind, data)`` 二元组：
        - ``("text", {"content": str})`` — 流式文本块
        - ``("tool_call", {"name": str, "input": dict})`` — 工具调用
    """
    from devai.api.pool import TOOLS, _StreamCollector, _execute_tool, _extract_delta
    from litellm import acompletion

    api_key = (
        api_key
        or os.environ.get("LLM_API_KEY", "")
        or os.environ.get("DEEPSEEK_API_KEY", "")
    )
    base_url = (
        base_url
        or os.environ.get("LLM_BASE_URL", "")
        or os.environ.get("DEEPSEEK_BASE_URL", "")
        or "https://api.deepseek.com/v1"
    )

    # 构造消息列表：system + 历史 + 本条 user
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": user_message})

    for _round in range(max_tool_rounds):
        response = await acompletion(
            model=f"openai/{model}",
            api_key=api_key,
            api_base=base_url,
            messages=messages,
            tools=TOOLS,
            max_tokens=4096,
            stream=True,
        )

        # 收集流式响应，实时 yield 文本
        collected = _StreamCollector()
        async for chunk in response:
            delta = _extract_delta(chunk)
            if delta is None:
                continue
            collected.feed(delta)
            if delta.get("reasoning_content"):
                yield ("reasoning", {"content": delta["reasoning_content"]})
            if delta.get("content"):
                yield ("text", {"content": delta["content"]})

        # 无工具调用 → 本轮结束
        tool_calls = collected.get_tool_calls()
        if not tool_calls:
            return

        # 有工具调用：追加 assistant 消息 + 执行 + 追加结果
        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            "content": collected.get_text() or None,
            "tool_calls": tool_calls,
        }
        messages.append(assistant_msg)

        for tc in tool_calls:
            fn_name = tc["function"]["name"]
            try:
                fn_args = json.loads(tc["function"]["arguments"] or "{}")
            except (json.JSONDecodeError, TypeError):
                fn_args = {}
            yield ("tool_call", {"name": fn_name, "input": fn_args})

            # 高危工具护栏：allow_high_risk=False（如 IM gateway）时，
            # bash/write_file/edit_file/屏幕操作等直接拒绝，不执行。
            # CLI 本地可信场景（loop.py 传 allow_high_risk=True）保持 AUTO_ACCEPT。
            if not allow_high_risk:
                from devai.tools.risk import RISK_HIGH, tool_risk_level
                if tool_risk_level(fn_name) == RISK_HIGH:
                    result = json.dumps(
                        {"error": "该操作属于高危操作（bash/写文件/编辑/屏幕控制），"
                                  "当前平台不支持自动执行，已被拒绝。"},
                        ensure_ascii=False,
                    )
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": result,
                    })
                    continue

            # 直接执行（CLI/gateway 场景无审批，视为可信本地）
            # 审计上下文：gateway 场景由调用方在 _execute_tool 函数属性上
            # 设置，这里不覆盖（传 None 走默认）。
            result = await _execute_tool(fn_name, fn_args, memory_store)
            messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": result,
            })

    # 超过最大轮次未结束
    yield ("text", {"content": "\n\n[已达到最大工具调用轮次]"})
