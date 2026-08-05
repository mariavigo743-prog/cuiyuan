"""网页自动化工具 — 控制浏览器执行操作。

支持：
- 打开网页
- 网页截图
- 提取网页内容
- 执行 JavaScript

使用 Playwright 作为后端（需要安装）。
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

# 默认截图保存目录
SCREENSHOT_DIR = Path.home() / ".devai" / "browser"


def register_browser_tool() -> None:
    """注册 browser 工具。"""
    registry.register(
        "browser",
        "system",
        {
            "name": "browser",
            "description": (
                "网页自动化工具。打开网页、截图、提取内容、执行 JavaScript。\n\n"
                "**适用场景：**\n"
                "- 打开并查看网页内容\n"
                "- 网页截图保存\n"
                "- 提取网页文字内容\n"
                "- 执行自定义 JavaScript\n\n"
                "**注意：**\n"
                "- 首次使用会自动下载 Chromium（约 100MB）\n"
                "- 需要安装 playwright: pip install playwright\n\n"
                "参数：\n"
                "- `action`: 操作类型\n"
                "- `url`: 网页 URL\n"
                "- `selector`: CSS 选择器（可选）\n"
                "- `script`: JavaScript 代码（action=execute_js 时）"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "操作类型",
                        "enum": ["open", "screenshot", "get_content", "get_text", "execute_js"],
                    },
                    "url": {
                        "type": "string",
                        "description": "网页 URL",
                    },
                    "selector": {
                        "type": "string",
                        "description": "CSS 选择器（可选）",
                    },
                    "script": {
                        "type": "string",
                        "description": "JavaScript 代码",
                    },
                    "save": {
                        "type": "boolean",
                        "description": "是否保存截图",
                        "default": True,
                    },
                },
                "required": ["action"],
            },
        },
        handle_browser,
        description="网页自动化操作",
    )


def handle_browser(args: dict, agent: Any = None) -> str:
    """操作浏览器。

    Args:
        args: 工具参数字典。
        agent: Agent 实例（未使用）。

    Returns:
        操作结果字符串。
    """
    action = args.get("action", "")

    if action == "open":
        url = args.get("url", "")
        if not url:
            return tool_error("open 操作需要 url 参数")
        return f"🌐 打开网页：{url}\n\n(请使用 screenshot 或 get_content 继续操作)"

    elif action == "screenshot":
        url = args.get("url", "")
        save_file = args.get("save", True)

        if not url:
            return tool_error("screenshot 操作需要 url 参数")

        return _browser_screenshot(url, save_file)

    elif action == "get_content":
        url = args.get("url", "")
        selector = args.get("selector", "")

        if not url:
            return tool_error("get_content 操作需要 url 参数")

        return _browser_get_content(url, selector)

    elif action == "get_text":
        url = args.get("url", "")
        selector = args.get("selector", "")

        if not url:
            return tool_error("get_text 操作需要 url 参数")

        return _browser_get_text(url, selector)

    elif action == "execute_js":
        url = args.get("url", "")
        script = args.get("script", "")

        if not url:
            return tool_error("execute_js 操作需要 url 参数")
        if not script:
            return tool_error("execute_js 操作需要 script 参数")

        return _browser_execute_js(url, script)

    else:
        return tool_error(f"未知操作：{action}，支持 open/screenshot/get_content/get_text/execute_js")


def _browser_screenshot(url: str, save_file: bool) -> str:
    """网页截图。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return tool_error(
            "playwright 未安装。请运行：pip install playwright && playwright install"
        )

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url, wait_until="networkidle")

            if save_file:
                SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                # 从 URL 生成文件名
                filename = url.replace("https://", "").replace("http://", "").replace("/", "_")[:50]
                save_path = SCREENSHOT_DIR / f"{filename}_{timestamp}.png"
                page.screenshot(path=str(save_path), full_page=True)
                browser.close()

                return (
                    f"✅ 网页截图已保存\n\n"
                    f"**URL**: {url}\n"
                    f"**文件路径**: {save_path}"
                )
            else:
                # 不保存，只返回状态
                browser.close()
                return f"✅ 网页截图完成（未保存文件）\n\n**URL**: {url}"

    except Exception as e:
        logger.exception("网页截图失败")
        return tool_error(f"截图失败：{str(e)}")


def _browser_get_content(url: str, selector: Optional[str]) -> str:
    """获取网页 HTML 内容。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return tool_error("playwright 未安装。请运行：pip install playwright && playwright install")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url, wait_until="networkidle")

            if selector:
                # 获取指定元素内容
                element = page.query_selector(selector)
                if element:
                    content = element.inner_html()
                else:
                    browser.close()
                    return tool_error(f"未找到元素：{selector}")
            else:
                # 获取整个页面内容
                content = page.content()

            browser.close()

            # 截断过长的内容
            if len(content) > 5000:
                content = content[:5000] + "\n\n... (内容过长，已截断)"

            return f"**网页内容** ({url})\n\n{content}"

    except Exception as e:
        logger.exception("获取网页内容失败")
        return tool_error(f"获取内容失败：{str(e)}")


def _browser_get_text(url: str, selector: Optional[str]) -> str:
    """获取网页文本内容。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return tool_error("playwright 未安装。请运行：pip install playwright && playwright install")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url, wait_until="networkidle")

            if selector:
                # 获取指定元素文本
                text = page.text_content(selector)
            else:
                # 获取整个页面文本
                text = page.evaluate("document.body.innerText")

            browser.close()

            # 截断过长的内容
            if len(text) > 3000:
                text = text[:3000] + "\n\n... (内容过长，已截断)"

            return f"**网页文本** ({url})\n\n{text}"

    except Exception as e:
        logger.exception("获取网页文本失败")
        return tool_error(f"获取文本失败：{str(e)}")


def _browser_execute_js(url: str, script: str) -> str:
    """执行 JavaScript 代码。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return tool_error("playwright 未安装。请运行：pip install playwright && playwright install")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(url, wait_until="networkidle")

            result = page.evaluate(script)
            browser.close()

            # 格式化结果
            if isinstance(result, dict):
                import json
                result = json.dumps(result, indent=2, ensure_ascii=False)
            elif isinstance(result, (list, tuple)):
                result = "\n".join(str(r) for r in result)

            return f"**JavaScript 执行结果**\n\n{result}"

    except Exception as e:
        logger.exception("执行 JavaScript 失败")
        return tool_error(f"执行 JS 失败：{str(e)}")


# ── 自动注册 ──────────────────────────────────────────────

register_browser_tool()
logger.debug("browser 工具已注册")
