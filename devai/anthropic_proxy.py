"""
Anthropic → 通义千问(Qwen) API 格式转换代理
============================================
DevAI (Claude Agent SDK) 发送 Anthropic Messages API 格式请求
→ 本代理转换为 OpenAI Chat Completions 格式
→ 转发到 通义千问 DashScope API
→ 将响应转回 Anthropic Messages API 格式

纯 Python 实现，不依赖 LiteLLM，无需额外安装。

启动方式:
    python -m devai.anthropic_proxy --port 4000

环境变量:
    QWEN_API_KEY  — 千问 API Key / DashScope API Key (必填)
    QWEN_BASE_URL — 千问 API 端点 (默认: https://dashscope.aliyuncs.com/compatible-mode/v1)
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any, Optional

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

# ── Logging ──────────────────────────────────────────────────────────

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("anthropic-proxy")

# ── Config ───────────────────────────────────────────────────────────

QWEN_API_KEY = os.environ.get("QWEN_API_KEY", "")
QWEN_BASE_URL = os.environ.get("QWEN_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")

# ── App ──────────────────────────────────────────────────────────────

app = FastAPI(title="Anthropic → Qwen Proxy", version="1.0.0")


# ── Static tool definitions (Anthropic format) ───────────────────────
# Qwen doesn't natively support tool calling. We translate between
# the two formats manually. For now, we strip tools from the request
# since the translation is lossy. Claude Agent SDK tool calls will be
# returned as plain text instructions that the agent follows.


_STREAM_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def anthropic_to_openai(anthropic_body: dict) -> dict:
    """
    将 Anthropic Messages API 请求转换为 OpenAI Chat Completions 请求。

    Anthropic Messages 格式:
      {model, system: str|[blocks], messages: [{role, content: str|[blocks]}],
       max_tokens, stream, temperature, top_p, stop_sequences, tools, ...}

    OpenAI Chat Completions 格式:
      {model, messages: [{role, content: str}],
       max_tokens, stream, temperature, top_p, stop, tools, ...}
    """
    model_raw: str = anthropic_body.get("model", "deepseek-chat")
    if ":" in model_raw:
        model_raw = model_raw.split(":", 1)[1]

    openai_messages: list[dict] = []

    # 1. 处理 system prompt
    system_texts: list[str] = []
    system_raw = anthropic_body.get("system")
    if isinstance(system_raw, str):
        system_texts.append(system_raw)
    elif isinstance(system_raw, list):
        for block in system_raw:
            if isinstance(block, dict) and block.get("type") == "text":
                system_texts.append(block.get("text", ""))
            elif isinstance(block, str):
                system_texts.append(block)

    if system_texts:
        openai_messages.append({"role": "system", "content": "\n\n".join(system_texts)})

    # 2. 递归展开 content blocks
    for msg in anthropic_body.get("messages", []):
        role = msg.get("role", "user")
        content = msg.get("content", "")

        if isinstance(content, str):
            openai_messages.append({"role": role, "content": content})
        elif isinstance(content, list):
            text_parts: list[str] = []
            image_parts: list[dict] = []
            tool_call_blocks: list[dict] = []
            tool_result_blocks: list[dict] = []

            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type", "")

                if btype == "text":
                    text_parts.append(block.get("text", ""))
                elif btype == "image":
                    image_parts.append({
                        "type": "image_url",
                        "image_url": {
                            "url": (
                                f"data:{block.get('source', {}).get('media_type', 'image/png')};"
                                f"base64,{block.get('source', {}).get('data', '')}"
                            ),
                            "detail": "auto",
                        },
                    })
                elif btype == "tool_use":
                    tool_call_blocks.append({
                        "id": block.get("id", f"call_{uuid.uuid4().hex[:12]}"),
                        "type": "function",
                        "function": {
                            "name": block.get("name", ""),
                            "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                        },
                    })
                elif btype == "tool_result":
                    result_content = block.get("content", "")
                    if isinstance(result_content, list):
                        # Flatten content blocks to string
                        parts = []
                        for bc in result_content:
                            if isinstance(bc, dict) and bc.get("type") == "text":
                                parts.append(bc.get("text", ""))
                        result_content = "\n".join(parts)
                    tool_result_blocks.append({
                        "role": "tool",
                        "tool_call_id": block.get("tool_use_id", ""),
                        "content": str(result_content) if result_content else "",
                    })

            # Build the messages
            if tool_call_blocks:
                # Assistant message with tool_calls
                openai_messages.append({
                    "role": "assistant",
                    "content": "\n".join(text_parts) if text_parts else None,
                    "tool_calls": tool_call_blocks,
                })
            elif tool_result_blocks:
                if text_parts:
                    openai_messages.append({"role": role, "content": "\n".join(text_parts)})
                for tr in tool_result_blocks:
                    openai_messages.append(tr)
            elif text_parts or image_parts:
                msg_content: Any = "\n".join(text_parts)
                if image_parts:
                    msg_content = [{"type": "text", "text": msg_content}] + image_parts
                openai_messages.append({"role": role, "content": msg_content})

    openai_body: dict[str, Any] = {
        "model": model_raw,
        "messages": openai_messages,
        "max_tokens": anthropic_body.get("max_tokens", 8192),
        "stream": anthropic_body.get("stream", False),
    }

    if "temperature" in anthropic_body:
        openai_body["temperature"] = anthropic_body["temperature"]
    if "top_p" in anthropic_body:
        openai_body["top_p"] = anthropic_body["top_p"]
    if "stop_sequences" in anthropic_body:
        openai_body["stop"] = anthropic_body["stop_sequences"]

    # Forward tools if present (OpenAI format)
    if "tools" in anthropic_body:
        openai_body["tools"] = anthropic_body["tools"]

    return openai_body


def openai_to_anthropic_chunk(chunk: dict) -> Optional[dict]:
    """
    将一个 OpenAI SSE chunk 转换为 Anthropic SSE event。

    Anthropic SSE 事件类型:
      - message_start    (每个响应开头发送一次)
      - content_block_start
      - ping
      - content_block_delta
      - content_block_stop
      - message_delta
      - message_stop
    """
    choices = chunk.get("choices", [])
    if not choices:
        return None

    choice = choices[0]
    delta = choice.get("delta", {})
    finish_reason = choice.get("finish_reason")

    if finish_reason:
        # 流结束
        anthropic_stop = "end_turn"
        if finish_reason == "tool_calls":
            anthropic_stop = "tool_use"
        elif finish_reason == "length":
            anthropic_stop = "max_tokens"
        return {
            "type": "message_delta",
            "delta": {"stop_reason": anthropic_stop, "stop_sequence": None},
            "usage": {"output_tokens": 0},
        }

    if "tool_calls" in delta:
        # Tool call delta — 但 Qwen 不原生支持，按 text 处理
        for tc in delta.get("tool_calls", []):
            func = tc.get("function", {})
            name = func.get("name", "")
            args = func.get("arguments", "")
            if name:
                text = f"\n\n🔧 调用工具: `{name}`"
                if args:
                    text += f"\n```json\n{args}\n```"
                return {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": text},
                }
        return None

    role = delta.get("role")
    if role:
        # Qwen 第一个 chunk 可能带 role: "assistant"
        return None

    text = delta.get("content", "")
    if text or text == "":
        if not text:
            return None
        return {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        }

    return None


def openai_to_anthropic_response(
    openai_resp: dict, model: str, request_id: str
) -> dict:
    """将 OpenAI 完整响应转换为 Anthropic Messages API 格式。"""
    choices = openai_resp.get("choices", [])
    content_blocks: list[dict] = []

    if choices:
        choice = choices[0]
        message = choice.get("message", {})
        finish_reason = choice.get("finish_reason", "stop")

        # 文本内容
        msg_content = message.get("content")
        if msg_content:
            text = msg_content if isinstance(msg_content, str) else (
                "".join(
                    b.get("text", "")
                    for b in msg_content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            )
            if text:
                content_blocks.append({"type": "text", "text": text})

        # tool calls → Anthropic tool_use blocks
        tool_calls = message.get("tool_calls", [])
        for tc in tool_calls:
            func = tc.get("function", {})
            try:
                args = json.loads(func.get("arguments", "{}"))
            except (json.JSONDecodeError, TypeError):
                args = {}

            content_blocks.append({
                "type": "tool_use",
                "id": tc.get("id", f"toolu_{uuid.uuid4().hex[:16]}"),
                "name": func.get("name", ""),
                "input": args,
            })

        # Map finish reason
        stop_reason_map = {
            "stop": "end_turn",
            "tool_calls": "tool_use",
            "length": "max_tokens",
        }
        stop_reason = stop_reason_map.get(finish_reason, "end_turn")
    else:
        stop_reason = "end_turn"

    usage = openai_resp.get("usage", {})

    return {
        "id": f"msg_{request_id}",
        "type": "message",
        "role": "assistant",
        "content": content_blocks,
        "model": model,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
        },
    }


# ── Routes ───────────────────────────────────────────────────────────


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "proxy": "Anthropic → Qwen",
        "qwen_configured": bool(QWEN_API_KEY),
        "qwen_url": QWEN_BASE_URL,
    }


@app.get("/v1/models")
async def list_models():
    return {
        "object": "list",
        "data": [
            {"id": "qwen-plus", "object": "model", "type": "model"},
            {"id": "qwen-max", "object": "model", "type": "model"},
            {"id": "qwen-turbo", "object": "model", "type": "model"},
        ],
    }


@app.post("/v1/messages")
@app.post("/v1/messages/{path:path}")
async def anthropic_messages(request: Request, path: str = ""):
    """
    Anthropic Messages API 兼容端点。

    接收 Anthropic 格式请求 → 转为 OpenAI 格式 → 发到 Qwen
    → 将 OpenAI 响应转回 Anthropic 格式返回。
    """
    anthropic_body = await request.json()

    model = anthropic_body.get("model", "deepseek-chat")
    stream = anthropic_body.get("stream", False)
    request_id = uuid.uuid4().hex[:16]

    msg_count = len(anthropic_body.get("messages", []))
    logger.info("→ [%s] model=%s stream=%s messages=%d", request_id, model, stream, msg_count)

    # 1. 转换请求格式
    openai_body = anthropic_to_openai(anthropic_body)

    headers = {
        "Authorization": f"Bearer {QWEN_API_KEY}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
        if stream:
            async def generate_sse():
                start_event = json.dumps({
                    "type": "message_start",
                    "message": {
                        "id": f"msg_{request_id}",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": model,
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                    },
                })
                yield f"event: message_start\ndata: {start_event}\n\n"

                block_start_evt = json.dumps({
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                })
                yield f"event: content_block_start\ndata: {block_start_evt}\n\n"

                yield f"event: ping\ndata: {{}}\n\n"

                try:
                    async with client.stream(
                        "POST",
                        f"{QWEN_BASE_URL}/chat/completions",
                        json=openai_body,
                        headers=headers,
                    ) as resp:
                        if resp.status_code != 200:
                            body = await resp.aread()
                            logger.error("← [%s] Qwen HTTP %d: %s", request_id, resp.status_code, body[:500])
                            error_evt = json.dumps({
                                "type": "error",
                                "error": {
                                    "type": "api_error",
                                    "message": f"Qwen returned {resp.status_code}: {body.decode('utf-8', errors='replace')[:300]}",
                                },
                            })
                            yield f"event: error\ndata: {error_evt}\n\n"
                            return

                        async for line in resp.aiter_lines():
                            if not line or not line.startswith("data: "):
                                continue
                            data_str = line[6:]
                            if data_str.strip() == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                                evt = openai_to_anthropic_chunk(chunk)
                                if evt is not None:
                                    yield f"event: {evt['type']}\ndata: {json.dumps(evt)}\n\n"
                            except json.JSONDecodeError:
                                continue
                except Exception as exc:
                    logger.error("← [%s] stream error: %s", request_id, exc)
                    error_evt = json.dumps({
                        "type": "error",
                        "error": {"type": "api_error", "message": str(exc)},
                    })
                    yield f"event: error\ndata: {error_evt}\n\n"
                    return

                stop_delta = json.dumps({
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 0},
                })
                yield f"event: message_delta\ndata: {stop_delta}\n\n"
                yield f"event: message_stop\ndata: {{}}\n\n"

            return StreamingResponse(generate_sse(), media_type="text/event-stream", headers=_STREAM_HEADERS)
        else:
            # 非流式
            resp = await client.post(
                f"{QWEN_BASE_URL}/chat/completions",
                json=openai_body,
                headers=headers,
            )

            if resp.status_code != 200:
                logger.error("← [%s] Qwen HTTP %d: %s", request_id, resp.status_code, resp.text[:500])
                raise HTTPException(
                    status_code=502,
                    detail={
                        "type": "error",
                        "error": {
                            "type": "api_error",
                            "message": f"Qwen returned {resp.status_code}: {resp.text[:300]}",
                        },
                    },
                )

            openai_response = resp.json()
            anthropic_response = openai_to_anthropic_response(
                openai_response, model, request_id,
            )

            logger.info("← [%s] OK in=%d out=%d",
                        request_id,
                        anthropic_response["usage"]["input_tokens"],
                        anthropic_response["usage"]["output_tokens"])

            return anthropic_response


@app.get("/")
async def root():
    return {
        "service": "DevAI Anthropic → Qwen Proxy",
        "version": "1.0.0",
        "endpoints": {
            "GET /health": "健康检查",
            "GET /v1/models": "模型列表",
            "POST /v1/messages": "Anthropic Messages API (stream=false)",
            "POST /v1/messages?stream=true": "流式端点",
        },
        "usage": (
            "启动 DevAI 时设置:\n"
            "  ANTHROPIC_BASE_URL=http://localhost:4000\n"
            "  ANTHROPIC_API_KEY=dummy\n"
            "  DEVAI_MODEL=deepseek:deepseek-chat"
        ),
    }


# ── CLI ──────────────────────────────────────────────────────────────


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Anthropic → Qwen Proxy")
    parser.add_argument("--port", type=int, default=4000)
    parser.add_argument("--host", default="0.0.0.0")
    args = parser.parse_args()

    if not QWEN_API_KEY:
        logger.error("❌ QWEN_API_KEY 环境变量未设置！")
        logger.error("   export QWEN_API_KEY=sk-your-qwen-key")
        exit(1)

    logger.info("=" * 60)
    logger.info("  DevAI Anthropic → Qwen Proxy v1.0")
    logger.info("  Endpoint: http://%s:%d", args.host, args.port)
    logger.info("  Qwen DashScope: %s", QWEN_BASE_URL)
    logger.info("  API key configured: %s", "yes" if QWEN_API_KEY else "no")
    logger.info("=" * 60)

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
