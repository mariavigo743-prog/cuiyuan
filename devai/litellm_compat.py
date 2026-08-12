"""litellm 兼容层 — 保留 DeepSeek 前缀缓存命中字段。

背景：litellm 的 ``CustomStreamWrapper`` 在把流式响应转成自身 ``Usage`` 时，
只保留 ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens``，显式丢弃了
DeepSeek 的 ``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens`` 以及
``prompt_tokens_details.cached_tokens``（原始响应里都有，实测 call2 命中 128）。

这些字段对"前缀缓存可观测性"至关重要：命中率 = 命中 / (命中 + 未命中)，
命中部分 DeepSeek 仅 0.1x 计费。本项目就是为前缀缓存而设计的（system prompt
字节稳定），看不到命中率等于优化无法验证。

方案：在 ``_dispatch_provider_chunk`` 外层包一个守卫补丁——它收到的
``response_obj["usage"]`` 是 OpenAI SDK ``CompletionUsage``（含全部缓存字段），
把这份原始 usage dict 存到 chunk 的 ``_hidden_params["devai_raw_usage"]``，
供 ``devai.api.execution._extract_usage`` 优先读取。

补丁是"尽力而为"的：litellm 内部结构变化时静默跳过，退回原始行为
（仍能拿到 input/output token，只是缓存命中恒为 0，不影响主流程）。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_patched = False


def apply_litellm_usage_patch() -> None:
    """应用补丁（幂等）。在任何 acompletion 调用前执行一次即可。"""
    global _patched
    if _patched:
        return

    try:
        from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
    except Exception:
        logger.debug("litellm usage 补丁：CustomStreamWrapper 不存在，跳过", exc_info=True)
        _patched = True
        return

    orig = getattr(CustomStreamWrapper, "_dispatch_provider_chunk", None)
    if orig is None:
        logger.debug("litellm usage 补丁：_dispatch_provider_chunk 不存在，跳过")
        _patched = True
        return

    def _patched_dispatch(self, chunk, model_response, completion_obj):
        result = orig(self, chunk, model_response, completion_obj)
        try:
            # response_obj["usage"] 是 OpenAI SDK CompletionUsage（含缓存字段）
            ro = getattr(result, "response_obj", None)
            raw_usage = ro.get("usage") if isinstance(ro, dict) else None
            if raw_usage is None:
                return result
            if hasattr(raw_usage, "model_dump"):
                usage_dict = raw_usage.model_dump()
            elif hasattr(raw_usage, "get"):
                usage_dict = dict(raw_usage)
            else:
                return result
            details = usage_dict.get("prompt_tokens_details") or {}
            hit = usage_dict.get("prompt_cache_hit_tokens")
            if hit is None and isinstance(details, dict):
                hit = details.get("cached_tokens")
            miss = usage_dict.get("prompt_cache_miss_tokens")
            # 只有真正带缓存字段时才存（避免给每个 usage chunk 都塞冗余数据）
            if hit or miss is not None or details:
                hidden = getattr(model_response, "_hidden_params", None)
                if hidden is None:
                    hidden = {}
                    model_response._hidden_params = hidden
                hidden["devai_raw_usage"] = dict(usage_dict)
        except Exception:
            logger.debug("litellm usage 补丁：保存原始 usage 失败", exc_info=True)
        return result

    CustomStreamWrapper._dispatch_provider_chunk = _patched_dispatch
    _patched = True
    logger.info("litellm usage 补丁已应用（保留 DeepSeek 缓存命中字段）")
