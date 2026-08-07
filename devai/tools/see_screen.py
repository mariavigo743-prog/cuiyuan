"""屏幕理解工具 — 截屏 + 视觉模型描述，让 agent 知道用户在干嘛。

agent 说"看看我屏幕""我正在填什么表单"时调用此工具：
1. pyautogui 全屏截图（保存到 ~/.devai/screenshots/）
2. 用视觉模型（glm-4v-flash 等）描述屏幕内容
3. 返回描述文本 + 截图可访问 URL（/screenshots/<file>，前端可渲染缩略图）

截屏涉及隐私：此工具归 medium 风险（消耗预算，超预算需审批）。
自动操作（点击/输入）见 screen_actions.py 的 screen_click / screen_type。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Optional

from devai.tools.registry import registry, tool_error
from devai.tools.vision import describe_image, is_vision_configured, take_screenshot

logger = logging.getLogger(__name__)

# 视觉描述默认提示词：要求输出可交互元素布局，为自动操作提供依据
_DEFAULT_PROMPT = (
    "请用中文详细描述这张屏幕截图的当前状态，告诉用户你现在在干什么。"
    "重点：如果屏幕上有可交互元素（按钮、输入框、表单、菜单、对话框），"
    "逐个描述它们的内容和大致的屏幕位置（如左上角有个搜索框、中间偏下有个确认按钮）。"
    "如果是表单，说明有哪些字段以及已填写/未填写。"
)


def handle_see_screen(args: dict, agent: Any = None) -> str:
    """截屏 + 视觉描述。

    Args:
        prompt: 可选，引导视觉模型关注点（如"看看我在填什么表单"）。
    """
    prompt = (args.get("prompt") or "").strip()

    shot = take_screenshot("see")
    if shot is None:
        return tool_error(
            "屏幕截图失败：pyautogui 未安装（请 pip install pyautogui）或截图异常"
        )
    path, width, height = shot

    if not is_vision_configured():
        return (
            f"✅ 已截屏（{width}x{height}），但视觉模型未配置（DEVAI_VISION_MODEL / "
            f"DEVAI_VISION_API_KEY），无法识别屏幕内容。\n"
            f"截图路径: {path}\n截图 URL: /screenshots/{path.name}"
        )

    # 组装提示词：默认布局描述 + 用户引导
    full_prompt = _DEFAULT_PROMPT
    if prompt:
        full_prompt += f"\n用户特别关注：{prompt}"
    description = describe_image(path, full_prompt)

    if not description:
        return (
            f"✅ 已截屏（{width}x{height}），但视觉模型识别失败（超时/调用异常/图片过大）。\n"
            f"截图路径: {path}\n截图 URL: /screenshots/{path.name}"
        )

    return (
        f"✅ 屏幕理解完成（{width}x{height}）\n\n"
        f"**屏幕内容：**\n{description}\n\n"
        f"截图: /screenshots/{path.name}"
    )


# 注册
registry.register(
    "see_screen",
    "system",
    {
        "name": "see_screen",
        "description": (
            "截取当前屏幕并用视觉模型理解，返回用户当前在做什么 + 屏幕上的可交互元素布局。\n\n"
            "**适用场景：**\n"
            "- 用户说\"看看我屏幕\"\"我现在在干什么\"\"帮我看看这个页面/表单\"\n"
            "- 用户想让你协助操作界面（配合 screen_click / screen_type）\n"
            "- 需要了解用户当前上下文时\n\n"
            "参数：\n"
            "- `prompt`: 可选，引导视觉模型关注点（如\"看看我在填什么表单\"）"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "可选，引导视觉模型关注屏幕的哪些内容",
                },
            },
        },
    },
    handle_see_screen,
    description="截屏并用视觉模型理解屏幕内容",
)
