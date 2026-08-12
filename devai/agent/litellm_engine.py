"""统一的 LiteLLM 对话引擎 — API / CLI / gateway 共享。

P3 架构统一：把 ``devai/api/pool.py`` 的 litellm 工具循环抽成可复用引擎，
供 ``devai/agent/loop.py``（CLI/gateway 的 ``AIAgent``）使用。这样三端
共用同一套工具定义、工具执行逻辑和 DeepSeek 配置，行为收敛成一套。

工具定义/执行直接复用 pool 的实现（``TOOLS`` / ``_execute_tool``），
保证 CLI 与 Web 端能调用完全相同的工具集，且学习闭环全覆盖。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os

from devai.agent.stream_recovery import is_truncated as _is_truncated
from typing import Any, AsyncIterator, Optional

# P1③ 重复调用指纹阈值（与 pool.py 镜像）：软阈值注入警告，硬阈值强制终止
_REPEAT_SOFT_LIMIT = int(os.environ.get("DEVAI_TOOL_REPEAT_SOFT", "3"))
_REPEAT_HARD_LIMIT = int(os.environ.get("DEVAI_TOOL_REPEAT_HARD", "5"))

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
    status_key: str = "",
    status_block: str = "",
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
        status_key: 状态栏键（CLI 传 session_id），供 todo 工具/工具计数定位。
        status_block: 调用方构建好的状态栏块，拼在 user 消息尾部
            （高频动态内容，放 system prompt 会毁掉前缀缓存命中）。

    Yields:
        ``(kind, data)`` 二元组：
        - ``("text", {"content": str})`` — 流式文本块
        - ``("tool_call", {"name": str, "input": dict})`` — 工具调用
    """
    from devai.api.pool import (
        TOOLS,
        _StreamCollector,
        _execute_tool,
        _extract_delta,
        _tool_msg_content,
    )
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

    # 状态栏键（todo 工具 / 工具计数定位到本会话）
    if status_key:
        from devai.api.execution import _execute_tool
        _execute_tool._conversation_id = status_key

    # 构造消息列表：system + 历史 + 本条 user
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    if history:
        messages.extend(history)
    # 状态栏（TODO/环境/侧信道）拼 user 尾部——高频动态内容不能放 system prompt
    user_content = f"{user_message}\n\n{status_block}" if status_block else user_message
    # 时间戳拼进 user 消息尾部（前缀缓存优化：不引入独立 role 破坏交替，
    # 动态内容都在消息最尾，稳定前缀 system+history 保持命中）
    from datetime import datetime, timezone as _tz
    now = datetime.now(_tz.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    messages.append({"role": "user", "content": f"{user_content}\n\n[当前时间: {now}]"})

    # 可观测性：本条消息 = 一条 trace（CLI/gateway/子代理引擎）
    _tracer = None
    _trace_started = False
    try:
        from devai.trace.tracer import get_tracer

        _tracer = get_tracer()
        _trace_started = _tracer.start_trace(
            tenant_id=status_key or "default",
            conversation_id=status_key or "",
            user_message=user_message,
            platform="gateway",
            model=model,
        ) is not None
    except Exception:
        _tracer = None
        _trace_started = False

    # P1③ 重复调用指纹检测状态（跨 round 连续计数，与 pool.py 镜像）
    _repeat_fp: Optional[str] = None
    _repeat_count = 0
    _repeat_tool: Optional[str] = None
    _repeat_tool_count = 0

    _trace_status = "success"
    _trace_error = ""
    try:
        for _round in range(max_tool_rounds):

            # ── 熔断保护：LLM 服务连续失败时快速失败，不真调 API ──
            from devai.agent.circuit_breaker import CircuitOpenError, get_breaker

            _llm_breaker = get_breaker("llm")
            try:
                _llm_breaker.before_call()
            except CircuitOpenError as e:
                yield ("text", {"content": f"⚠️ LLM 服务暂不可用（熔断保护），请稍后再试。{e}"})
                return

            # ── LLM 调用：带分类重试（参考 Hermes error_classifier.py，与 pool.py 镜像） ──
            from devai.agent.error_classifier import (
                backoff_seconds,
                classify_api_error,
                should_retry,
            )

            _llm_attempt = 0
            _MAX_LLM_ATTEMPTS = 2
            _streamed_this_round = False
            # 可观测性：一次 LLM 调用 span（含重试）
            _llm_span = None
            if _trace_started:
                try:
                    _llm_span = _tracer.begin_span(
                        "llm", "completion", model=model, tenant_id=status_key or "default",
                    )
                except Exception:
                    _llm_span = None
            while True:
                try:
                    response = await acompletion(
                        model=f"openai/{model}",
                        api_key=api_key,
                        api_base=base_url,
                        messages=messages,
                        tools=TOOLS,
                        max_tokens=4096,
                        stream=True,
                        # 流式响应必须在末块携带 usage（OpenAI 兼容接口默认不返回，需显式开启）
                        stream_options={"include_usage": True},
                        # 建连超时：acompletion 默认无超时，IM gateway 独立线程/代理下
                        # 可能永久挂起。加 90s 上限让错误分类器接管（超时→重试→兜底回复）。
                        timeout=float(os.environ.get("DEVAI_LLM_TIMEOUT", "90")),
                    )
                except Exception as exc:
                    cls = classify_api_error(exc)
                    _llm_attempt += 1
                    # 上下文超限/载荷过大：更激进压缩后重发
                    if cls.action == "compress" and not _streamed_this_round:
                        try:
                            from devai.agent.token_guard import guard_messages
                            messages = guard_messages(messages, ratio=0.6)
                        except Exception:
                            logger.debug("压缩重发失败，跳过", exc_info=True)
                        logger.warning(
                            "LLM 上下文超限（attempt=%d），压缩后重发: %s",
                            _llm_attempt, str(exc)[:200],
                        )
                        continue
                    # 瞬时错误：指数退避重试（不记熔断）
                    if not _streamed_this_round and should_retry(cls, _llm_attempt, _MAX_LLM_ATTEMPTS):
                        await asyncio.sleep(backoff_seconds(_llm_attempt))
                        logger.warning(
                            "LLM 调用失败（%s，attempt=%d），退避重试: %s",
                            cls.reason.value, _llm_attempt, str(exc)[:200],
                        )
                        continue
                    # 最终失败：可恢复类记熔断；auth 类不记（won't recover）
                    if cls.should_record_failure:
                        _llm_breaker.record_failure()
                    else:
                        logger.warning(
                            "LLM 错误（%s）不触发熔断（换 key/配置即可恢复）: %s",
                            cls.reason.value, str(exc)[:300],
                        )
                    raise
                break  # acompletion 成功，跳出重试循环

            # LLM span：建连成功 → 标记成功
            if _llm_span:
                try:
                    _tracer.end_span(_llm_span, status="success")
                except Exception:
                    pass

            # 收集流式响应，实时 yield 文本
            collected = _StreamCollector()
            try:
                # P0② watchdog：逐 chunk 空闲超时（静默卡死即中止）
                from devai.agent.stream_recovery import iter_chunks_with_timeout
                from devai.api.execution import _extract_finish_reason

                async for chunk in iter_chunks_with_timeout(response):
                    fr = _extract_finish_reason(chunk)
                    if fr:
                        collected.set_finish_reason(fr)
                    delta = _extract_delta(chunk)
                    if delta is None:
                        continue
                    collected.feed(delta)
                    if delta.get("reasoning_content"):
                        _streamed_this_round = True
                        yield ("reasoning", {"content": delta["reasoning_content"]})
                    if delta.get("content"):
                        _streamed_this_round = True
                        yield ("text", {"content": delta["content"]})
            except Exception:
                # 流式迭代中抛异常（可能已部分输出）→ 不可重试，记熔断后原样重抛
                _llm_breaker.record_failure()
                raise
            # 流式迭代正常完成 → 熔断记录成功
            _llm_breaker.record_success()

            # ── P0① 输出触顶接续（finish_reason=="length" 且纯文本无工具） ──
            # 与 pool.py 镜像：长回复被截断时追加元指令从断点续写，拼接到已生成文本。
            tool_calls = collected.get_tool_calls()
            if (
                not tool_calls
                and _is_truncated(collected.get_finish_reason())
                and collected.get_text().strip()
            ):
                from devai.agent.stream_recovery import build_continuation_messages

                _cont_messages = build_continuation_messages(messages, collected.get_text())
                try:
                    cont_response = await acompletion(
                        model=f"openai/{model}",
                        api_key=api_key,
                        api_base=base_url,
                        messages=_cont_messages,
                        tools=None,  # 接续轮不传 tools：强制纯文本续写
                        max_tokens=4096,
                        stream=True,
                        stream_options={"include_usage": True},
                        timeout=float(os.environ.get("DEVAI_LLM_TIMEOUT", "90")),
                    )
                    async for chunk in iter_chunks_with_timeout(cont_response):
                        cont_delta = _extract_delta(chunk)
                        if cont_delta is None:
                            continue
                        if cont_delta.get("content"):
                            collected.feed(cont_delta)
                            _streamed_this_round = True
                            yield ("text", {"content": cont_delta["content"]})
                    logger.info("输出触顶已接续（前 %d 字符）", len(collected.get_text()))
                except Exception as exc:
                    logger.warning("输出触顶接续失败（保留已生成部分）: %s", exc)

            # 无工具调用 → 本轮结束
            if not tool_calls:
                return

            # 有工具调用：追加 assistant 消息 + 执行 + 追加结果
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": collected.get_text() or None,
                "tool_calls": tool_calls,
            }
            messages.append(assistant_msg)

            # ── 并行工具执行（Hermes 借鉴） ──
            # CLI/gateway 本地可信（allow_high_risk，无审批护栏）且多个调用 →
            # 预执行全部，并行安全工具 gather 并发，循环内查预取结果。
            # 有护栏（allow_high_risk=False）时保持逐个执行（需先判高危拒绝）。
            _parallel_results: dict[int, str] = {}
            if allow_high_risk and len(tool_calls) > 1:
                from devai.api.execution import execute_tool_batch

                _pre_calls = []
                for _i, tc in enumerate(tool_calls):
                    _fn = tc["function"]["name"]
                    try:
                        _fa = json.loads(tc["function"]["arguments"] or "{}")
                    except (json.JSONDecodeError, TypeError):
                        _fa = {}
                    _pre_calls.append((_i, _fn, _fa))
                try:
                    _parallel_results = await execute_tool_batch(
                        _pre_calls, memory_store=memory_store,
                    )
                except Exception:
                    logger.debug("并行预执行失败，回退串行", exc_info=True)
                    _parallel_results = {}

            for _i, tc in enumerate(tool_calls):
                fn_name = tc["function"]["name"]
                try:
                    fn_args = json.loads(tc["function"]["arguments"] or "{}")
                except (json.JSONDecodeError, TypeError):
                    fn_args = {}

                # ── P1③ 重复调用指纹检测（与 pool.py 镜像） ──
                from devai.api.execution import _tool_fingerprint

                _fp = _tool_fingerprint(fn_name, fn_args)
                if _fp == _repeat_fp:
                    _repeat_count += 1
                else:
                    _repeat_fp = _fp
                    _repeat_count = 1
                # 同工具高频信号（参数不同但无进展的同类调用）
                if fn_name == _repeat_tool:
                    _repeat_tool_count += 1
                else:
                    _repeat_tool = fn_name
                    _repeat_tool_count = 1
                _max_repeat = max(_repeat_count, _repeat_tool_count)
                if _max_repeat >= _REPEAT_HARD_LIMIT:
                    logger.warning(
                        "检测到重复工具调用循环（%s 连续 %d 次，参数同=%d），强制终止",
                        fn_name, _max_repeat, _repeat_count,
                    )
                    yield ("text", {
                        "content": (
                            f"⚠️ 检测到工具 `{fn_name}` 连续 {_max_repeat} 次调用"
                            "但毫无进展，已终止本回合。请换一种方法或重新描述需求。"
                        ),
                    })
                    return

                # 状态栏工具计数（重复调用提醒）
                from devai.agent.status_bar import status_bar
                status_bar.note_tool_call(status_key, fn_name)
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
                if _i in _parallel_results:
                    result = _parallel_results[_i]  # 已在循环前并行预执行
                else:
                    result = await _execute_tool(fn_name, fn_args, memory_store)
                # 发送前注入防线：工具结果扫描命中 → 替换为警告占位
                from devai.security.prompt_guard import sanitize_tool_result

                safe_result = sanitize_tool_result(result, source=f"工具 {fn_name}")
                # P1③ 软阈值警告：连续相同调用注入提示，引导模型换策略
                if _repeat_count >= _REPEAT_SOFT_LIMIT:
                    safe_result = (
                        f"[⚠️ 检测到 `{fn_name}` 连续 {_repeat_count} 次相同参数调用"
                        f"但未见进展——你可能陷入循环，请换一种方法或先检查"
                        f"前置条件。]\n\n{safe_result}"
                    )
                # 状态栏技术 ①②：工具结果前缀时间戳 + 调用序号标记
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": _tool_msg_content(
                        safe_result, conversation_id=status_key, tool_name=fn_name,
                    ),
                })

            # 超过最大轮次未结束
            yield ("text", {"content": "\n\n[已达到最大工具调用轮次]"})

    except Exception as _trace_exc:
        _trace_status = "error"
        _trace_error = str(_trace_exc)[:500]
        raise
    finally:
        if _trace_started and _tracer is not None:
            try:
                _tracer.finish_trace(_trace_status, _trace_error)
            except Exception:
                pass
