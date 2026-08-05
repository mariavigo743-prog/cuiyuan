"""Send Message 工具 — Agent 可主动向平台发送消息。

参考 Hermes tools/send_message_tool.py。
允许 LLM Agent 在工具调用中向指定平台和频道主动发送消息。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

TOOL_NAME = "send_message"
TOOLSET = "messaging"

SEND_MESSAGE_SCHEMA: dict = {
    "name": TOOL_NAME,
    "description": (
        "向指定的消息平台或频道发送消息。用于主动通知、定时报告交付、"
        "向用户主动推送重要信息等场景。支持 Markdown 格式内容。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "platform": {
                "type": "string",
                "description": "目标平台标识。可选值: wecom / feishu / telegram / cli / discord / slack",
            },
            "target": {
                "type": "string",
                "description": "目标聊天 ID、频道标识或用户 ID（如群组ID、webhook URL、chat_id 等）",
            },
            "content": {
                "type": "string",
                "description": "要发送的消息内容（支持 Markdown 格式）",
            },
            "reply_to": {
                "type": "string",
                "description": "可选，被回复消息的 ID，用于在对话串中回复（飞书/Telegram 支持）",
            },
        },
        "required": ["platform", "target", "content"],
    },
}

# ---------------------------------------------------------------------------
# 全局 delivery router 缓存引用
# ---------------------------------------------------------------------------

_router: Optional[Any] = None


def _get_router() -> Optional[Any]:
    """获取或创建全局 DeliveryRouter 实例。

    DeliveryRouter 在网关启动时由 GatewayRunner 注册适配器。
    若网关未运行，路由器存在但无适配器，发送将返回错误。

    Returns:
        DeliveryRouter 实例，或 None 如果无法导入。
    """
    global _router
    if _router is None:
        try:
            from devai.gateway.delivery import DeliveryRouter
            _router = DeliveryRouter()
            logger.debug("send_message 工具已创建 DeliveryRouter 实例")
        except ImportError:
            logger.warning("无法导入 DeliveryRouter，send_message 工具不可用")
            return None
    return _router


def set_router(router: Any) -> None:
    """设置全局 DeliveryRouter 引用（供 GatewayRunner 在启动时注入）。

    网关启动后，GatewayRunner 应将已注册适配器的 DeliveryRouter
    实例注入此处，确保 send_message 能正确路由。

    Args:
        router: DeliveryRouter 实例。
    """
    global _router
    _router = router
    logger.debug("send_message 工具已注入 DeliveryRouter (适配器数: %d)",
                 len(getattr(router, '_adapters', {})))


# ---------------------------------------------------------------------------
# 工具处理函数
# ---------------------------------------------------------------------------


async def handle_send_message(args: dict, agent: Any = None) -> dict:
    """发送消息到指定平台。

    从工具调用参数中提取目标平台、聊天 ID 和内容，
    通过 DeliveryRouter 路由到正确的平台适配器执行发送。

    Args:
        args: 工具参数字典，包含 platform, target, content, reply_to。
        agent: 可选的 Agent 实例引用（用于上下文感知）。

    Returns:
        结果字典::

            {
                "success": bool,
                "platform": str,
                "target": str,
                "message_id": str | None,
                "error": str | None,
            }
    """
    platform: str = (args.get("platform", "") or "").strip().lower()
    target: str = (args.get("target", "") or "").strip()
    content: str = (args.get("content", "") or "").strip()
    reply_to: Optional[str] = args.get("reply_to")

    # ── 参数验证 ──────────────────────────────────────────────
    if not platform:
        return tool_error("缺少必要参数: platform (目标平台)")

    if not target:
        return tool_error("缺少必要参数: target (目标聊天 ID 或频道)")

    if not content:
        return tool_error("缺少必要参数: content (消息内容)")

    if len(content) > 50_000:
        return tool_error(f"消息内容过长 ({len(content)} 字符，最大 50000)")

    # ── 获取路由 ──────────────────────────────────────────────
    router = _get_router()
    if router is None:
        return tool_error("DeliveryRouter 不可用 — 消息网关未初始化")

    # ── 发送 ─────────────────────────────────────────────────
    from devai.gateway.delivery import DeliveryTarget

    # 构建交付目标
    delivery_target = DeliveryTarget(platform=platform, chat_id=target)

    try:
        result = await router.deliver(
            target=delivery_target,
            content=content,
            reply_to=reply_to,
        )

        if result.get("success"):
            logger.info(
                "send_message 成功: platform=%s target=%s chars=%d message_id=%s",
                platform, target, len(content), result.get("message_id", "—"),
            )
        else:
            logger.warning(
                "send_message 失败: platform=%s target=%s error=%s",
                platform, target, result.get("error", "unknown"),
            )

        return result

    except Exception as exc:
        logger.exception("send_message 异常: platform=%s target=%s", platform, target)
        return tool_error(str(exc))


# ---------------------------------------------------------------------------
# 直接发送便利函数（非工具调用使用）
# ---------------------------------------------------------------------------


async def send_message(
    platform: str,
    target: str,
    content: str,
    reply_to: Optional[str] = None,
) -> dict:
    """编程式消息发送便利函数（可直接在代码中调用，无需经过工具调用）。

    此函数与工具处理函数使用相同的 DeliveryRouter 实例。

    Args:
        platform: 目标平台标识。
        target: 目标聊天 ID。
        content: 消息内容（Markdown）。
        reply_to: 可选，被回复消息 ID。

    Returns:
        结果字典。
    """
    return await handle_send_message(
        {
            "platform": platform,
            "target": target,
            "content": content,
            "reply_to": reply_to,
        },
        agent=None,
    )


# ---------------------------------------------------------------------------
# 模块级注册
# ---------------------------------------------------------------------------

def register_send_message_tool() -> None:
    """在全局工具注册表中注册 send_message 工具。

    在工具发现阶段由 ToolRegistry.discover_builtins() 触发，
    或在包导入时自动调用。

    注册后，LLM Agent 可识别并使用此工具主动向平台推送消息。
    """
    registry.register(
        name=TOOL_NAME,
        toolset=TOOLSET,
        schema=SEND_MESSAGE_SCHEMA,
        handler=handle_send_message,
        description="跨平台消息发送 — Agent 可主动向 wecom/feishu/telegram/cli 等平台推送消息",
    )
    logger.info("已注册工具: %s (toolset=%s)", TOOL_NAME, TOOLSET)


# 自动注册
register_send_message_tool()
