"""发送前 token 兜底 — 纯本地硬截断，保证任何时刻都不超模型窗口。

背景：API 端上下文压缩按**条数**触发（60 条），截断也只截条数
（``_MAX_HISTORY_MESSAGES=20``），都不看 token。长对话 + 单条超大
消息（工具结果/附件）时，messages 总 token 会累积超过模型窗口，
litellm 发送前校验直接抛 ``ContextWindowExceededError``——请求根本没发出。

本模块在 ``pool.stream_chat`` 组装完 ``messages`` 后、``acompletion``
之前调用，两道硬防线：
1. **单条超大消息截断**：任何一条消息内容超过 ``MAX_SINGLE_MSG_TOKENS``
   （默认 60K）时，截断到安全线（保留头尾 + 中略号）。
2. **总量兜底**：估算总 token 超过 ``context_window * ratio`` 时，
   从最旧消息开始丢弃，直到低于安全线。

纯本地、不花 LLM 调用，截断是最后防线（宁可丢老消息也要把请求发出去）。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

# 单条消息 token 上限（超出即截断到安全线）
MAX_SINGLE_MSG_TOKENS = 60_000
# 单条消息截断后保留的 token（头尾各 1/3 + 省略号）
_SINGLE_KEEP_TOKENS = 20_000
# 总量兜底：模型窗口的 85% 为安全线
WINDOW_RATIO = 0.85
# 最低保留 token（即使 system 超大也至少留这么多）
_MIN_KEEP_TOKENS = 8_000

# tiktoken 编码缓存：cl100k_base（DeepSeek/OpenAI 通用）
_ENCODER: Any = None
_ENCODER_LOCK: Any = None


def _get_encoder():
    """惰性获取 tiktoken 编码器（cl100k_base，含项目离线缓存）。"""
    global _ENCODER, _ENCODER_LOCK
    if _ENCODER is not None:
        return _ENCODER
    import threading

    if _ENCODER_LOCK is None:
        _ENCODER_LOCK = threading.Lock()
    with _ENCODER_LOCK:
        if _ENCODER is None:
            try:
                from devai.tiktoken_cache import ensure_tiktoken_cache

                ensure_tiktoken_cache()  # 设 TIKTOKEN_CACHE_DIR + 离线编码文件
            except Exception:
                logger.debug("tiktoken 缓存初始化失败，回退估算", exc_info=True)
            try:
                import tiktoken

                _ENCODER = tiktoken.get_encoding("cl100k_base")
            except Exception:
                logger.debug("tiktoken 不可用，回退 4 字符/token 估算", exc_info=True)
                _ENCODER = False  # 哨兵：不可用
    return _ENCODER


def _estimate_tokens(text: str) -> int:
    """估算一段文本的 token 数（tiktoken，不可用回退 4 字符/token）。"""
    if not text:
        return 0
    enc = _get_encoder()
    if enc:
        try:
            return len(enc.encode(text))
        except Exception:
            pass
    return (len(text) + 3) // 4


def _msg_tokens(msg: dict) -> int:
    """单条消息的 token 数（content 可为 str 或 list）。"""
    content = msg.get("content")
    if isinstance(content, str):
        return _estimate_tokens(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, dict):
                total += _estimate_tokens(str(part.get("text", "")))
            else:
                total += _estimate_tokens(str(part))
        return total
    return _estimate_tokens(str(content))


def _truncate_text(text: str, max_tokens: int) -> str:
    """按 token 截断文本到 max_tokens，保留头尾 + 中略号。"""
    if _estimate_tokens(text) <= max_tokens:
        return text
    half = max(1, int(max_tokens * 0.4))
    head = text[: int(half * 4)]  # 字符近似（token 的 4 倍）
    tail = text[-int(half * 4):]
    return f"{head}\n…[已截断，省略 {_estimate_tokens(text) - max_tokens} tokens]…\n{tail}"


def guard_message_sizes(
    messages: list[dict],
    *,
    max_single: int = MAX_SINGLE_MSG_TOKENS,
) -> list[dict]:
    """截断任何单条超大的消息，防止一条就爆窗口。

    Returns:
        新的消息列表（只截断超大单条，其余原样）。
    """
    out: list[dict] = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            tokens = _estimate_tokens(content)
            if tokens > max_single:
                m = dict(m)
                m["content"] = _truncate_text(content, _SINGLE_KEEP_TOKENS)
                logger.warning(
                    "单条消息 %s 过大（%d tokens > %d），已截断到 %d tokens",
                    m.get("role"), tokens, max_single, _SINGLE_KEEP_TOKENS,
                )
        out.append(m)
    return out


def guard_total_window(
    messages: list[dict],
    *,
    context_window: int,
    ratio: float = WINDOW_RATIO,
) -> list[dict]:
    """总量兜底：估算总 token 超窗口安全线时，从最旧消息开始丢弃。

    保留第一条（通常 system）和最新一条（当前 user），中间从旧到新丢弃，
    直到总 token <= 安全线。最后一条兜底：即使全部丢完仍超，也保证
    至少保留 ``_MIN_KEEP_TOKENS``。

    Returns:
        新的消息列表（裁剪后）。
    """
    if not messages:
        return messages
    limit = max(_MIN_KEEP_TOKENS, int(context_window * ratio))
    total = sum(_msg_tokens(m) for m in messages)
    if total <= limit:
        return messages

    logger.warning(
        "上下文超限: %d tokens > %d（窗口 %d 的 %d%%），开始裁剪历史",
        total, limit, context_window, int(ratio * 100),
    )
    kept = list(messages)
    while len(kept) > 2 and sum(_msg_tokens(m) for m in kept) > limit:
        # 丢最旧的（保留 index 0 = system）
        kept.pop(1)
    if sum(_msg_tokens(m) for m in kept) > limit:
        # 仍超：兜底只保最近一条 + 最小保留
        kept = messages[-1:]
        # 若最新一条也超，截断它
        kept = guard_message_sizes(kept, max_single=limit)
    logger.warning("裁剪后保留 %d 条消息（%d tokens）", len(kept), sum(_msg_tokens(m) for m in kept))
    return kept


def estimate_messages_tokens(messages: list[dict]) -> int:
    """估算一组消息的总 token 数（供上下文占用量指示器展示）。"""
    try:
        return sum(_msg_tokens(m) for m in messages)
    except Exception:
        return 0


def guard_messages(
    messages: list[dict],
    *,
    context_window: int = 1_048_576,
    max_single: int = MAX_SINGLE_MSG_TOKENS,
) -> list[dict]:
    """发送前兜底入口：单条截断 + 总量裁剪。"""
    messages = guard_message_sizes(messages, max_single=max_single)
    return guard_total_window(messages, context_window=context_window)
