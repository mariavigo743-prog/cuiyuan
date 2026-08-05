"""翻译工具 — 多语言文本翻译。

使用免费翻译 API（无需 Key）：
- Google Translate
- 有道翻译
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

# 支持的语言代码
LANGUAGES = {
    "zh": "中文",
    "en": "英文",
    "ja": "日文",
    "ko": "韩文",
    "fr": "法文",
    "de": "德文",
    "es": "西班牙文",
    "ru": "俄文",
    "pt": "葡萄牙文",
    "it": "意大利文",
}


def register_translate_tool() -> None:
    """注册 translate 工具。"""
    registry.register(
        "translate",
        "web",
        {
            "name": "translate",
            "description": (
                "多语言文本翻译。支持中文、英文、日文、韩文等 10 种语言。\n\n"
                "**适用场景：**\n"
                "- 翻译代码注释和文档\n"
                "- 翻译错误信息\n"
                "- 翻译邮件和消息\n"
                "- 跨语言交流\n\n"
                "**支持语言：**\n"
                "zh(中文), en(英文), ja(日文), ko(韩文),\n"
                "fr(法文), de(德文), es(西班牙文), ru(俄文)\n\n"
                "参数：\n"
                "- `text`: 要翻译的文本（必填）\n"
                "- `source`: 源语言代码，默认 auto 自动检测\n"
                "- `target`: 目标语言代码，默认 en"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "要翻译的文本",
                    },
                    "source": {
                        "type": "string",
                        "description": "源语言代码（默认 auto 自动检测）",
                        "default": "auto",
                    },
                    "target": {
                        "type": "string",
                        "description": "目标语言代码（默认 en）",
                        "default": "en",
                        "enum": list(LANGUAGES.keys()),
                    },
                },
                "required": ["text"],
            },
        },
        handle_translate,
        description="多语言文本翻译",
    )


def handle_translate(args: dict, agent: Any = None) -> str:
    """执行翻译。

    Args:
        args: 工具参数字典。
        agent: Agent 实例（未使用）。

    Returns:
        翻译结果字符串。
    """
    text = args.get("text", "")
    if not text or not text.strip():
        return tool_error("text 为必填项")

    source = args.get("source", "auto")
    target = args.get("target", "en")

    try:
        # 使用 Google Translate 免费接口
        # 注意：这是非官方接口，可能被限流
        url = "https://translate.googleapis.com/translate_a/single"
        params = {
            "client": "gtx",
            "sl": source,
            "tl": target,
            "dt": "t",
            "q": text,
        }

        with httpx.Client(timeout=15.0) as client:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()

        # 解析返回结果
        # Google Translate 返回嵌套数组结构
        result = _parse_google_translate_result(data, target)

        if result:
            source_lang = _get_lang_name(source)
            target_lang = _get_lang_name(target)
            return f"**翻译结果** ({source_lang} → {target_lang})\n\n{result}"
        else:
            return tool_error("翻译失败，未返回结果")

    except httpx.TimeoutException:
        logger.warning("翻译超时 (text=%r)", text[:50])
        return tool_error("翻译超时，请稍后重试")
    except httpx.RequestError as e:
        logger.error("翻译请求失败：%s", e)
        return tool_error(f"网络错误：{str(e)}")
    except Exception as e:
        logger.exception("翻译异常 (text=%r)", text[:50])
        return tool_error(f"翻译失败：{str(e)}")


def _parse_google_translate_result(data: list, target: str) -> str:
    """解析 Google Translate 返回结果。

    返回格式示例：
    [[[["Hello","你好，",,,null],[["Hello","你好，",,,null]]...
    """
    try:
        if not data or not isinstance(data, list):
            return ""

        result_parts = []
        for item in data[0]:
            if isinstance(item, list) and len(item) > 0 and item[0]:
                result_parts.append(item[0])

        return "".join(result_parts).strip()

    except (IndexError, TypeError, KeyError):
        return ""


def _get_lang_name(code: str) -> str:
    """获取语言名称。"""
    if code == "auto":
        return "自动检测"
    return LANGUAGES.get(code, code)


# ── 自动注册 ──────────────────────────────────────────────

register_translate_tool()
logger.debug("translate 工具已注册")
