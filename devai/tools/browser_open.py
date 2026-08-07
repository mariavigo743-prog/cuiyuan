"""真实浏览器打开网页工具 — 打开 Chrome/Edge 访问指定 URL，视觉理解页面。

用户想让 agent"打开某个网页"时调用此工具：
1. 找到已安装的真实浏览器（Chrome/Edge）
2. 启动浏览器新窗口打开 URL（前台可见，能看到登录态）
3. 等待页面加载
4. 全屏截图 + 视觉模型理解页面内容
5. 返回页面描述 + 截图可访问 URL（/screenshots/<file>）

**高危操作**：会打开真实浏览器窗口占用前台，必须审批（risk.py HIGH_RISK_TOOLS）。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from devai.tools.registry import registry, tool_error
from devai.tools.vision import describe_image, is_vision_configured, take_screenshot

logger = logging.getLogger(__name__)

# 常见浏览器可执行文件路径（Windows）
_BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

# 页面加载等待秒数（真实浏览器启动 + 渲染）
_PAGE_LOAD_WAIT = 6

# 视觉描述提示词：描述网页内容
_WEB_PROMPT = (
    "这是一张浏览器网页截图。请用中文详细描述这个网页："
    "1. 这是什么网站/页面（根据标题和内容判断）"
    "2. 页面主要内容是什么（文字、数据、图片元素）"
    "3. 页面上有哪些可交互元素（按钮、链接、表单、导航菜单），描述它们的大致位置"
    "4. 如果有需要用户操作的地方（登录、表单填写），明确指出"
)


def _find_browser() -> Optional[str]:
    """找到已安装的浏览器可执行文件路径。"""
    for cand in _BROWSER_CANDIDATES:
        if Path(cand).is_file():
            return cand
    # 兜底：用系统默认浏览器（os.startfile）
    return None


def _open_browser(url: str) -> str:
    """启动真实浏览器打开 URL。返回浏览器名或 '系统默认'。"""
    browser = _find_browser()
    if browser is None:
        # 用系统默认浏览器
        os.startfile(url)
        return "系统默认浏览器"
    name = "Chrome" if "chrome" in browser.lower() else "Edge"
    try:
        subprocess.Popen([browser, "--new-window", url])
        return name
    except Exception as e:
        # Popen 失败降级到系统默认
        logger.warning("启动浏览器失败 %s: %s，降级系统默认", browser, e)
        try:
            os.startfile(url)
            return "系统默认浏览器"
        except Exception as e2:
            raise RuntimeError(f"无法打开浏览器: {e2}")


def handle_open_webpage(args: dict, agent: Any = None) -> str:
    """打开真实浏览器访问 URL 并视觉理解页面。

    Args:
        url: 要打开的网页 URL（http/https）。
    """
    url = (args.get("url") or "").strip()
    if not url:
        return tool_error("需要 url 参数")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    # 1. 打开真实浏览器
    try:
        browser_name = _open_browser(url)
    except Exception as e:
        return tool_error(str(e))

    # 2. 等待页面加载
    time.sleep(_PAGE_LOAD_WAIT)

    # 3. 全屏截图（浏览器在前台，拍到页面）
    shot = take_screenshot("web")
    if shot is None:
        return (
            f"✅ 已在{browser_name}打开网页 {url}（pyautogui 不可用，无法截图）"
        )
    path, width, height = shot

    # 4. 视觉理解页面
    if not is_vision_configured():
        return (
            f"✅ 已在{browser_name}打开网页 {url}（{width}x{height}），"
            f"但视觉模型未配置（DEVAI_VISION_MODEL / DEVAI_VISION_API_KEY）。\n"
            f"截图: /screenshots/{path.name}"
        )
    description = describe_image(path, _WEB_PROMPT)

    if not description:
        return (
            f"✅ 已在{browser_name}打开网页 {url}（{width}x{height}），"
            f"但视觉模型识别失败。\n截图: /screenshots/{path.name}"
        )

    return (
        f"✅ 已在{browser_name}打开网页：{url}\n\n"
        f"**页面内容：**\n{description}\n\n"
        f"截图: /screenshots/{path.name}"
    )


# 注册
registry.register(
    "open_webpage",
    "system",
    {
        "name": "open_webpage",
        "description": (
            "用真实浏览器（Chrome/Edge）打开指定网页，等待加载后截图并理解页面内容，"
            "返回页面描述 + 截图缩略图 URL。\n\n"
            "**适用场景：**\n"
            "- 用户说\"帮我打开 xx 网站\"\"打开这个链接看看\"\n"
            "- 需要查看某个网页的内容/登录态/实时状态\n"
            "- 配合 screen_click / screen_type 操作网页（先看页面再操作）\n\n"
            "**注意：这是高危操作，会打开真实浏览器窗口占用前台，执行前请求用户确认。**\n"
            "URL 需带 http:// 或 https://（缺省自动补 https://）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "要打开的网页 URL（如 https://example.com）",
                },
            },
            "required": ["url"],
        },
    },
    handle_open_webpage,
    description="用真实浏览器打开网页并理解内容",
)
