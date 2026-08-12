"""流式恢复助手 — 输出触顶接续 + 流式静默卡死 watchdog（Hermes 借鉴）。

对应 Harness 故障恢复方法论的两条原则：
1. **输出触顶接续**（finish_reason=="length"）：静默提升上限重发 → 仍不够则
   追加元指令让模型从断点无缝接续（参考 Hermes `truncated_response_parts` +
   continuation 拼接）。长代码/长文档生成必踩的坑——被截断却当最终答复结束。
2. **流式静默卡死 watchdog**：连接建立但数据流停止（SDK 超时常只覆盖初始
   连接，不覆盖传输过程）。逐 chunk 用 ``asyncio.wait_for`` 包超时，超时判定
   卡死（参考 Hermes ``_check_stale_giveup``：连续 stale ≥ 阈值直接抛错）。
   不依赖连接超时，而是给每个长连接独立的活性信号。
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any, AsyncIterator, Optional

# 流式空闲超时：超过该秒数无新 chunk 判定卡死（默认 180s，可配）。
# 参考 Hermes HERMES_STREAM_STALE_TIMEOUT 默认 180s。
DEFAULT_STREAM_IDLE_TIMEOUT = 180


def stream_idle_timeout() -> int:
    try:
        return max(5, int(os.environ.get("DEVAI_STREAM_IDLE_TIMEOUT", str(DEFAULT_STREAM_IDLE_TIMEOUT))))
    except (TypeError, ValueError):
        return DEFAULT_STREAM_IDLE_TIMEOUT


class StreamIdleTimeoutError(TimeoutError):
    """流式连接建立但数据流停止（静默卡死）。"""


# 输出触顶接续指令（Hermes continuation 元指令的本地化）
TRUNCATED_CONTINUE_PROMPT = (
    "[系统]：前面的输出因长度限制被截断。请从断点**无缝继续**生成，"
    "不要重复任何已写内容，直接接着往下写（继续当前句子/代码/列表）。"
)


def is_truncated(finish_reason: Optional[str]) -> bool:
    """finish_reason == "length" 即输出触顶被截断。"""
    return finish_reason == "length"


def build_continuation_messages(
    messages: list[dict], assistant_text: str,
) -> list[dict]:
    """构建接续轮消息：已生成文本作 assistant 前缀 + 接续指令。

    role 序列合法：... user → assistant(截断文本) → user(接续指令) → assistant(续写)
    """
    msgs = list(messages)
    if assistant_text.strip():
        msgs.append({"role": "assistant", "content": assistant_text})
    msgs.append({"role": "user", "content": TRUNCATED_CONTINUE_PROMPT})
    return msgs


async def _anext_async(aiter: Any) -> Any:
    """取异步迭代器下一个元素（Python 3.10+ 可直接 anext()）。"""
    return await aiter.__anext__()


async def iter_chunks_with_timeout(
    response: Any, *, timeout: Optional[int] = None,
) -> AsyncIterator[Any]:
    """逐 chunk 迭代流式响应，带空闲看门狗。

    每个 chunk 用 ``asyncio.wait_for`` 包一层超时——超过 ``timeout`` 秒没有
    新 chunk 就抛 ``StreamIdleTimeoutError``（静默卡死），而非无限等待。
    参考 Hermes：连接后的传输过程也需要活性信号，不能只靠初始连接超时。

    Args:
        response: litellm 流式响应（async 可迭代）。
        timeout: 每 chunk 空闲超时秒数；None 用 env 默认。
    """
    t = timeout if timeout is not None else stream_idle_timeout()
    while True:
        try:
            chunk = await asyncio.wait_for(_anext_async(response), timeout=t)
        except asyncio.TimeoutError:
            raise StreamIdleTimeoutError(
                f"流式响应超过 {t}s 无新数据（静默卡死），已中止"
            ) from None
        except StopAsyncIteration:
            return
        yield chunk


def stream_elapsed_since(start: float) -> float:
    """距上一次 chunk 的秒数（用于日志/诊断）。"""
    return time.monotonic() - start
