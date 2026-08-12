"""屏幕自动操作工具 — 点击 / 输入，协助用户操作界面。

配合 see_screen 使用：先看屏幕理解，再点击/输入完成操作。

**高危操作**：真实操作用户电脑（移动鼠标点击、模拟键盘输入），
必须走审批（risk.py 的 HIGH_RISK_TOOLS）。用户确认后才执行。

坐标来源：
- see_screen 返回的视觉描述里的元素位置（大致坐标）
- 用户直接给的坐标
- 归一化坐标（0-1，书 9.8）：视觉模型若基于缩放图推理，输出归一化坐标
  由本模块换算为真实像素——避免分辨率不匹配导致系统性偏移。
"""

from __future__ import annotations

import logging
from typing import Any

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)


def _require_pyautogui():
    """导入 pyautogui，显式开启 FAILSAFE（甩鼠标到左上角急停）。"""
    try:
        import pyautogui
        pyautogui.FAILSAFE = True  # 鼠标到屏幕左上角 (0,0) 立即抛异常急停
        pyautogui.PAUSE = 0.1  # 每步操作间停顿，降低误操作速度
        return pyautogui
    except ImportError:
        return None


def _scale_coordinates(x, y, *, normalized: bool = False) -> tuple[int, int]:
    """坐标换算（书 9.8 双向缩放）。

    视觉模型若基于缩放图推理，可输出归一化坐标（0-1），
    这里按真实屏幕分辨率换算回像素——防分辨率不匹配导致坐标偏移。
    """
    try:
        import pyautogui

        w, h = pyautogui.size()
    except Exception:
        return int(x), int(y)
    if normalized:
        # 归一化坐标 (0-1) → 真实像素
        return int(float(x) * w), int(float(y) * h)
    return int(x), int(y)


def handle_screen_click(args: dict, agent: Any = None) -> str:
    """点击屏幕指定坐标。

    Args:
        x: 屏幕 x 坐标（像素，或 normalized=true 时 0-1 归一化）。
        y: 屏幕 y 坐标（像素，或 normalized=true 时 0-1 归一化）。
        normalized: 坐标是否为 0-1 归一化（书 9.8，基于缩放图推理时用）。
        double: 是否双击，默认 false。
    """
    pyautogui = _require_pyautogui()
    if pyautogui is None:
        return tool_error("pyautogui 未安装。请运行：pip install pyautogui")

    try:
        x, y = _scale_coordinates(
            args.get("x"), args.get("y"),
            normalized=bool(args.get("normalized", False)),
        )
    except (TypeError, ValueError):
        return tool_error("x 和 y 必须是坐标（像素或 normalized 时 0-1）")

    double = bool(args.get("double", False))
    try:
        if double:
            pyautogui.doubleClick(x, y)
        else:
            pyautogui.click(x, y)
        return f"✅ 已点击屏幕 ({x}, {y}){('（双击）' if double else '')}"
    except Exception as e:
        logger.exception("屏幕点击失败")
        return tool_error(f"点击失败: {e}")


def handle_screen_type(args: dict, agent: Any = None) -> str:
    """在当前位置输入文本（模拟键盘）。

    Args:
        text: 要输入的文本。
        interval: 按键间隔秒数，默认 0.02。
    """
    pyautogui = _require_pyautogui()
    if pyautogui is None:
        return tool_error("pyautogui 未安装。请运行：pip install pyautogui")

    text = str(args.get("text", ""))
    if not text:
        return tool_error("text 不能为空")
    if len(text) > 5000:
        return tool_error("text 过长（最多 5000 字符）")

    try:
        interval = float(args.get("interval", 0.02))
    except (TypeError, ValueError):
        interval = 0.02

    try:
        pyautogui.write(text, interval=interval)
        preview = text if len(text) <= 40 else text[:37] + "..."
        return f"✅ 已输入文本（{len(text)} 字符）：{preview}"
    except Exception as e:
        logger.exception("屏幕输入失败")
        return tool_error(f"输入失败: {e}")


# 注册
registry.register(
    "screen_click",
    "system",
    {
        "name": "screen_click",
        "description": (
            "在屏幕指定坐标执行鼠标点击（用于协助用户操作界面）。\n\n"
            "**注意：这是高危操作，会真实移动鼠标点击，执行前会请求用户确认。**\n\n"
            "坐标来源：see_screen 工具返回的视觉描述里的元素位置，或用户提供的坐标。\n\n"
            "参数：\n"
            "- `x`: 屏幕 x 坐标（整数像素）\n"
            "- `y`: 屏幕 y 坐标（整数像素）\n"
            "- `double`: 是否双击（可选，默认 false）"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "屏幕 x 坐标（像素）"},
                "y": {"type": "integer", "description": "屏幕 y 坐标（像素）"},
                "double": {"type": "boolean", "description": "是否双击", "default": False},
            },
            "required": ["x", "y"],
        },
    },
    handle_screen_click,
    description="点击屏幕指定坐标",
)

registry.register(
    "screen_type",
    "system",
    {
        "name": "screen_type",
        "description": (
            "在当前位置模拟键盘输入文本（用于填写表单、输入内容）。\n\n"
            "**注意：这是高危操作，会真实模拟键盘输入，执行前会请求用户确认。**\n"
            "调用前先用 screen_click 点击目标输入框获得焦点。\n\n"
            "参数：\n"
            "- `text`: 要输入的文本（最多 5000 字符）\n"
            "- `interval`: 按键间隔秒数（可选，默认 0.02）"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要输入的文本"},
                "interval": {"type": "number", "description": "按键间隔秒数", "default": 0.02},
            },
            "required": ["text"],
        },
    },
    handle_screen_type,
    description="在当前位置输入文本",
)


def handle_screen_move(args: dict, agent: Any = None) -> str:
    """移动鼠标到指定坐标（悬浮 hover）。"""
    pyautogui = _require_pyautogui()
    if pyautogui is None:
        return tool_error("pyautogui 未安装。请运行：pip install pyautogui")
    try:
        x = int(args.get("x"))
        y = int(args.get("y"))
    except (TypeError, ValueError):
        return tool_error("x 和 y 必须是整数坐标（像素）")
    try:
        duration = float(args.get("duration", 0.2))
    except (TypeError, ValueError):
        duration = 0.2
    try:
        pyautogui.moveTo(x, y, duration=duration)
        return f"✅ 已移动鼠标到 ({x}, {y})"
    except Exception as e:
        logger.exception("鼠标移动失败")
        return tool_error(f"移动失败: {e}")


def handle_screen_scroll(args: dict, agent: Any = None) -> str:
    """滚轮滚动。clicks 正数向上滚，负数向下滚。"""
    pyautogui = _require_pyautogui()
    if pyautogui is None:
        return tool_error("pyautogui 未安装。请运行：pip install pyautogui")
    try:
        clicks = int(args.get("clicks", 3))
    except (TypeError, ValueError):
        clicks = 3
    try:
        pyautogui.scroll(clicks)
        direction = "上" if clicks > 0 else "下"
        return f"✅ 已向{direction}滚动 {abs(clicks)} 格"
    except Exception as e:
        logger.exception("滚轮滚动失败")
        return tool_error(f"滚动失败: {e}")


def handle_screen_key(args: dict, agent: Any = None) -> str:
    """按键或组合快捷键。keys 为单个键名（enter/esc/tab）或多个键名组合（ctrl,c）。"""
    pyautogui = _require_pyautogui()
    if pyautogui is None:
        return tool_error("pyautogui 未安装。请运行：pip install pyautogui")
    raw = args.get("keys", "")
    if isinstance(raw, list):
        keys = [str(k).lower() for k in raw]
    else:
        keys = [k.strip().lower() for k in str(raw).split(",") if k.strip()]
    if not keys:
        return tool_error("keys 不能为空（单个键名或逗号分隔的组合键）")
    try:
        if len(keys) == 1:
            pyautogui.press(keys[0])
            return f"✅ 已按键: {keys[0]}"
        else:
            pyautogui.hotkey(*keys)
            return f"✅ 已按组合键: {'+'.join(keys)}"
    except Exception as e:
        logger.exception("按键失败")
        return tool_error(f"按键失败: {e}")


def handle_screen_drag(args: dict, agent: Any = None) -> str:
    """从当前位置拖拽到目标坐标（选区/拖动窗口）。"""
    pyautogui = _require_pyautogui()
    if pyautogui is None:
        return tool_error("pyautogui 未安装。请运行：pip install pyautogui")
    try:
        x = int(args.get("x"))
        y = int(args.get("y"))
    except (TypeError, ValueError):
        return tool_error("x 和 y 必须是整数坐标（像素）")
    try:
        duration = float(args.get("duration", 0.5))
    except (TypeError, ValueError):
        duration = 0.5
    try:
        pyautogui.dragTo(x, y, duration=duration)
        return f"✅ 已拖拽到 ({x}, {y})"
    except Exception as e:
        logger.exception("拖拽失败")
        return tool_error(f"拖拽失败: {e}")


registry.register(
    "screen_move",
    "system",
    {
        "name": "screen_move",
        "description": (
            "移动鼠标到指定屏幕坐标（悬浮，不点击）。\n\n"
            "**注意：这是高危操作，会真实移动你的鼠标。**\n"
            "参数：\n"
            "- `x`: 屏幕 x 坐标（像素）\n"
            "- `y`: 屏幕 y 坐标（像素）\n"
            "- `duration`: 移动耗时秒数（可选，默认 0.2）"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "屏幕 x 坐标"},
                "y": {"type": "integer", "description": "屏幕 y 坐标"},
                "duration": {"type": "number", "description": "移动耗时秒数", "default": 0.2},
            },
            "required": ["x", "y"],
        },
    },
    handle_screen_move,
    description="移动鼠标到指定坐标",
)

registry.register(
    "screen_scroll",
    "system",
    {
        "name": "screen_scroll",
        "description": (
            "滚轮滚动。clicks 正数向上滚，负数向下滚。\n\n"
            "**注意：这是高危操作，会真实滚动你的页面。**\n"
            "参数：\n"
            "- `clicks`: 滚动格数（正=上 负=下，默认 3）"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "clicks": {"type": "integer", "description": "滚动格数（正上负下）", "default": 3},
            },
        },
    },
    handle_screen_scroll,
    description="滚轮滚动页面",
)

registry.register(
    "screen_key",
    "system",
    {
        "name": "screen_key",
        "description": (
            "按键或组合快捷键。单个键名（enter/esc/tab/backspace 等）或组合键（ctrl,c / alt,tab）。\n\n"
            "**注意：这是高危操作，会真实发送键盘按键。**\n"
            "参数：\n"
            "- `keys`: 单个键名，或逗号分隔的组合键列表（如 ctrl,c）"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "keys": {
                    "type": "string",
                    "description": "键名或组合键（逗号分隔），如 enter / ctrl,c / alt,tab",
                },
            },
            "required": ["keys"],
        },
    },
    handle_screen_key,
    description="按键或组合快捷键",
)

registry.register(
    "screen_drag",
    "system",
    {
        "name": "screen_drag",
        "description": (
            "从鼠标当前位置拖拽到目标坐标（用于选区、拖动窗口/元素）。\n\n"
            "**注意：这是高危操作，会真实执行拖拽。**\n"
            "参数：\n"
            "- `x`: 目标 x 坐标（像素）\n"
            "- `y`: 目标 y 坐标（像素）\n"
            "- `duration`: 拖拽耗时秒数（可选，默认 0.5）"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "目标 x 坐标"},
                "y": {"type": "integer", "description": "目标 y 坐标"},
                "duration": {"type": "number", "description": "拖拽耗时秒数", "default": 0.5},
            },
            "required": ["x", "y"],
        },
    },
    handle_screen_drag,
    description="拖拽到目标坐标",
)
