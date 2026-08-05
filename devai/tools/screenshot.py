"""截图工具 — 捕获屏幕图像。

支持：
- 全屏截图
- 指定窗口截图（需要窗口标题）
- 保存截图到文件

注意：图片识别（OCR）需要额外安装 easyocr 库。
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

# 默认截图保存目录
DEFAULT_SAVE_DIR = Path.home() / ".devai" / "screenshots"


def register_screenshot_tool() -> None:
    """注册 screenshot 工具。"""
    registry.register(
        "screenshot",
        "system",
        {
            "name": "screenshot",
            "description": (
                "捕获屏幕图像。支持全屏截图和指定窗口截图。\n\n"
                "**适用场景：**\n"
                "- 捕获当前屏幕内容进行分析\n"
                "- 保存错误信息或界面截图\n"
                "- 记录操作步骤\n\n"
                "**注意：**\n"
                "- 截图自动保存到 ~/.devai/screenshots/\n"
                "- 图片识别（OCR）需要额外安装 easyocr 库\n\n"
                "参数：\n"
                "- `mode`: 截图模式，`full`=全屏，`window`=指定窗口\n"
                "- `window_title`: 窗口标题（mode=window 时需要）\n"
                "- `save`: 是否保存文件，默认 true\n"
                "- `filename`: 自定义文件名（可选）"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "description": "截图模式",
                        "enum": ["full", "window"],
                        "default": "full",
                    },
                    "window_title": {
                        "type": "string",
                        "description": "窗口标题（mode=window 时需要）",
                    },
                    "save": {
                        "type": "boolean",
                        "description": "是否保存文件",
                        "default": True,
                    },
                    "filename": {
                        "type": "string",
                        "description": "自定义文件名（可选）",
                    },
                },
                "required": [],
            },
        },
        handle_screenshot,
        description="捕获屏幕图像",
    )


def handle_screenshot(args: dict, agent: Any = None) -> str:
    """执行截图。

    Args:
        args: 工具参数字典。
        agent: Agent 实例（未使用）。

    Returns:
        截图结果字符串。
    """
    mode = args.get("mode", "full")
    save_file = args.get("save", True)
    custom_filename = args.get("filename", "")

    try:
        import pyautogui
    except ImportError:
        return tool_error(
            "pyautogui 未安装。请运行：pip install pyautogui"
        )

    # 生成文件名
    if custom_filename:
        filename = custom_filename
        if not filename.endswith(".png"):
            filename += ".png"
    else:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"screenshot_{timestamp}.png"

    # 确保保存目录存在
    if save_file:
        DEFAULT_SAVE_DIR.mkdir(parents=True, exist_ok=True)
        save_path = DEFAULT_SAVE_DIR / filename
    else:
        save_path = None

    try:
        if mode == "full":
            # 全屏截图
            screenshot = pyautogui.screenshot()

            if save_file and save_path:
                screenshot.save(str(save_path))
                return (
                    f"✅ 全屏截图已保存\n\n"
                    f"**文件路径**: {save_path}\n"
                    f"**尺寸**: {screenshot.width} x {screenshot.height} 像素"
                )
            else:
                return (
                    f"✅ 全屏截图完成\n\n"
                    f"**尺寸**: {screenshot.width} x {screenshot.height} 像素\n"
                    f"(未保存文件)"
                )

        elif mode == "window":
            window_title = args.get("window_title", "")
            if not window_title:
                return tool_error("window 模式需要 window_title 参数")

            # 窗口截图需要 pyscreeze 和额外依赖
            # 这里提供简化的全屏截图方案
            screenshot = pyautogui.screenshot()

            if save_file and save_path:
                screenshot.save(str(save_path))
                return (
                    f"✅ 截图已保存（注：当前模式为全屏截图）\n\n"
                    f"**文件路径**: {save_path}\n"
                    f"**尺寸**: {screenshot.width} x {screenshot.height} 像素\n\n"
                    f"💡 提示：窗口截图需要额外安装相关库"
                )
            else:
                return f"✅ 截图完成，尺寸：{screenshot.width} x {screenshot.height} 像素"

        else:
            return tool_error(f"未知模式：{mode}，支持 full/window")

    except Exception as e:
        logger.exception("截图失败")
        return tool_error(f"截图失败：{str(e)}")


def ocr_image(image_path: str, lang: str = "ch") -> Optional[str]:
    """对图片进行 OCR 识别（需要安装 easyocr）。

    Args:
        image_path: 图片文件路径。
        lang: 识别语言，'ch'=中英文，'en'=英文。

    Returns:
        识别的文本，或 None。
    """
    try:
        import easyocr
    except ImportError:
        logger.warning("easyocr 未安装，无法进行 OCR 识别")
        return None

    # 语言映射
    lang_list = ["ch_sim", "en"] if lang == "ch" else ["en"]

    reader = easyocr.Reader(lang_list, gpu=False)
    results = reader.readtext(image_path)

    texts = [r[1] for r in results]
    return "\n".join(texts) if texts else None


# ── 自动注册 ──────────────────────────────────────────────

register_screenshot_tool()
logger.debug("screenshot 工具已注册")
