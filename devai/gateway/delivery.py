"""Delivery Router — 消息交付路由。

参考 Hermes gateway/delivery.py。
将 Agent 响应和定时任务输出路由到正确的目标平台/频道。
"""

from __future__ import annotations

import logging
from typing import Any, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from devai.platforms.base import BasePlatformAdapter, SendResult

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# DeliveryTarget
# ---------------------------------------------------------------------------


class DeliveryTarget:
    """解析后的交付目标。

    表示消息应发送到的平台和聊天 ID。
    支持多种解析格式，可表示"回发到原来源"、"发送到指定平台"等语义。

    Usage::

        dt = DeliveryTarget.parse("origin")
        dt = DeliveryTarget.parse("telegram:12345")
        dt = DeliveryTarget(platform="wecom", chat_id="corp-room-001")
    """

    __slots__ = ("platform", "chat_id")

    def __init__(self, platform: str, chat_id: Optional[str] = None) -> None:
        """初始化 DeliveryTarget。

        Args:
            platform: 目标平台标识符。特殊值 ``"origin"`` 表示回发到消息来源，
                      ``"local"`` 表示保存到本地。
            chat_id: 目标聊天 ID。``None`` 时使用平台默认频道。
        """
        self.platform = platform.strip().lower() if platform else ""
        self.chat_id = chat_id

    # ------------------------------------------------------------------
    # 解析
    # ------------------------------------------------------------------

    @classmethod
    def parse(
        cls,
        spec: str,
        default_platform: str = "",
        default_chat_id: str = "",
    ) -> "DeliveryTarget":
        """解析交付规格字符串。

        支持的格式：

        ================== ============================================
        格式                含义
        ================== ============================================
        ``"origin"``        回发到消息来源（由调用方填充默认值）
        ``"local"``         保存到本地文件系统
        ``"telegram"``      发送到平台的主频道（chat_id=None）
        ``"telegram:12345"`` 发送到平台的指定聊天 ID
        ================== ============================================

        Args:
            spec: 交付规格字符串。
            default_platform: 当 spec 为 ``"origin"`` 时使用的平台。
            default_chat_id: 当 spec 为 ``"origin"`` 时使用的聊天 ID。

        Returns:
            解析后的 ``DeliveryTarget``。
        """
        spec = spec.strip()

        if not spec or spec == "origin":
            return cls(platform=default_platform, chat_id=default_chat_id or None)

        if spec == "local":
            return cls(platform="local", chat_id=None)

        if ":" in spec:
            platform, _, chat_id = spec.partition(":")
            return cls(platform=platform.strip(), chat_id=chat_id.strip() or None)

        return cls(platform=spec, chat_id=None)

    # ------------------------------------------------------------------
    # 判断
    # ------------------------------------------------------------------

    @property
    def is_origin(self) -> bool:
        """是否为"回发到来源"（platform 为 ``"origin"`` 或空字符串）。"""
        return self.platform in ("", "origin")

    @property
    def is_local(self) -> bool:
        """是否应保存到本地文件。"""
        return self.platform == "local"

    def __repr__(self) -> str:
        if self.chat_id:
            return f"DeliveryTarget({self.platform}:{self.chat_id})"
        return f"DeliveryTarget({self.platform})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DeliveryTarget):
            return NotImplemented
        return self.platform == other.platform and self.chat_id == other.chat_id

    def __hash__(self) -> int:
        return hash((self.platform, self.chat_id))


# ---------------------------------------------------------------------------
# DeliveryRouter
# ---------------------------------------------------------------------------


class DeliveryRouter:
    """将消息路由到正确的适配器/目标。

    管理多个 ``BasePlatformAdapter`` 实例，根据 ``DeliveryTarget``
    选择正确的适配器执行实际的消息发送。

    Usage::

        router = DeliveryRouter()
        router.register_adapter(wecom_adapter)
        await router.deliver(
            DeliveryTarget.parse("wecom:room-1"),
            "Hello from DevAI!",
        )
    """

    def __init__(self) -> None:
        self._adapters: dict[str, "BasePlatformAdapter"] = {}
        self._dead_targets: set[str] = set()
        logger.debug("DeliveryRouter 已初始化")

    # ------------------------------------------------------------------
    # Adapter 注册
    # ------------------------------------------------------------------

    def register_adapter(self, adapter: "BasePlatformAdapter") -> None:
        """注册一个平台适配器。

        从 adapter 的配置中推断平台名称（需要 ``adapter.config`` 中包含
        ``platform`` 键），若未设置则使用类的默认名字。

        Args:
            adapter: 已配置的平台适配器实例。
        """
        # 推断平台名
        platform = ""
        if isinstance(adapter.config, dict):
            platform = adapter.config.get("platform", "") or adapter.config.get("type", "")

        if not platform:
            # Fallback: 从类名推导
            cls_name = type(adapter).__name__
            platform = cls_name.replace("Adapter", "").lower()

        platform = platform.strip().lower()
        if not platform:
            logger.warning("无法推断适配器的平台名，跳过注册")
            return

        self._adapters[platform] = adapter
        logger.info("DeliveryRouter 已注册适配器: %s", platform)

    def unregister_adapter(self, platform: str) -> None:
        """取消注册指定平台的适配器。

        Args:
            platform: 平台标识符。
        """
        platform_key = platform.strip().lower()
        if platform_key in self._adapters:
            del self._adapters[platform_key]
            # 同时清理死目标记录
            to_remove = {t for t in self._dead_targets if t.startswith(platform_key + ":")}
            self._dead_targets -= to_remove
            logger.info("DeliveryRouter 已取消注册适配器: %s", platform_key)

    # ------------------------------------------------------------------
    # 交付
    # ------------------------------------------------------------------

    async def deliver(
        self,
        target: "DeliveryTarget",
        content: str,
        reply_to: Optional[str] = None,
    ) -> dict:
        """交付消息到目标。

        Args:
            target: 交付目标。
            content: 要发送的消息文本内容。
            reply_to: 可选，被回复的消息 ID。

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
        if not content.strip():
            return {
                "success": True,
                "platform": target.platform,
                "target": target.chat_id or "",
                "message_id": None,
                "error": None,
            }

        # 本地 "平台" — 保存到文件
        if target.is_local:
            return await self._deliver_local(target, content)

        # 查找适配器
        adapter = self._adapters.get(target.platform)
        if adapter is None:
            return {
                "success": False,
                "platform": target.platform,
                "target": target.chat_id or "",
                "message_id": None,
                "error": f"未找到平台 {target.platform!r} 的适配器",
            }

        # 检查死目标
        dead_key = f"{target.platform}:{target.chat_id or ''}"
        if dead_key in self._dead_targets:
            logger.debug("目标已被标记为不可达，跳过发送: %s", dead_key)
            return {
                "success": False,
                "platform": target.platform,
                "target": target.chat_id or "",
                "message_id": None,
                "error": "目标已被标记为不可达",
            }

        # 发送
        dest = target.chat_id if target.chat_id else ""
        try:
            result: "SendResult" = await adapter.send_message(
                target=dest,
                content=content,
                reply_to=reply_to,
            )

            if result.success:
                return {
                    "success": True,
                    "platform": target.platform,
                    "target": dest,
                    "message_id": result.message_id,
                    "error": None,
                }

            # 失败处理
            error_kind = getattr(result, "error_kind", None) or "unknown"
            if error_kind in ("forbidden", "not_found", "permanent"):
                self.mark_dead(target.platform, dest)
                logger.warning(
                    "交付永久失败 (kind=%s): platform=%s target=%s error=%s",
                    error_kind, target.platform, dest, result.error,
                )
            else:
                logger.warning(
                    "交付失败 (kind=%s): platform=%s target=%s error=%s",
                    error_kind, target.platform, dest, result.error,
                )

            return {
                "success": False,
                "platform": target.platform,
                "target": dest,
                "message_id": None,
                "error": result.error or "Unknown send error",
            }

        except Exception as exc:
            logger.exception(
                "交付异常: platform=%s target=%s", target.platform, dest,
            )
            return {
                "success": False,
                "platform": target.platform,
                "target": dest,
                "message_id": None,
                "error": str(exc),
            }

    async def _deliver_local(self, target: "DeliveryTarget", content: str) -> dict:
        """将内容保存到本地文件。

        Args:
            target: 交付目标（platform 必须为 ``"local"``）。
            content: 文本内容。

        Returns:
            结果字典。
        """
        import datetime
        from pathlib import Path

        from devai.utils import get_devai_home, atomic_replace

        output_dir = get_devai_home() / "deliveries"
        output_dir.mkdir(parents=True, exist_ok=True)

        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"delivery_{ts}.md"
        filepath = output_dir / filename

        try:
            atomic_replace(filepath, content)
            logger.info("消息已保存到本地: %s", filepath)
            return {
                "success": True,
                "platform": "local",
                "target": str(filepath),
                "message_id": None,
                "error": None,
            }
        except Exception as exc:
            logger.exception("本地保存失败: %s", filepath)
            return {
                "success": False,
                "platform": "local",
                "target": str(filepath),
                "message_id": None,
                "error": str(exc),
            }

    # ------------------------------------------------------------------
    # 死目标管理
    # ------------------------------------------------------------------

    def is_dead(self, platform: str, chat_id: str) -> bool:
        """检查目标是否已知不可达。

        Args:
            platform: 平台标识符。
            chat_id: 聊天 ID。

        Returns:
            ``True`` 如果该目标已被标记为不可达。
        """
        key = f"{platform.strip().lower()}:{chat_id}"
        return key in self._dead_targets

    def mark_dead(self, platform: str, chat_id: str) -> None:
        """标记目标为不可达（永久发送失败）。

        标记后，向该目标的后续交付请求将被跳过。

        Args:
            platform: 平台标识符。
            chat_id: 聊天 ID。
        """
        key = f"{platform.strip().lower()}:{chat_id}"
        self._dead_targets.add(key)
        logger.warning("已标记不可达目标: %s", key)

    def revive(self, platform: str, chat_id: str) -> None:
        """清除目标的不可达标记。

        当目标重新可用时（如机器人被重新拉入群聊），调用此方法恢复。

        Args:
            platform: 平台标识符。
            chat_id: 聊天 ID。
        """
        key = f"{platform.strip().lower()}:{chat_id}"
        self._dead_targets.discard(key)
        if key not in self._dead_targets:
            logger.info("已恢复目标: %s", key)

    def clear_dead_targets(self) -> int:
        """清除所有不可达标记。

        Returns:
            清除的标记数量。
        """
        count = len(self._dead_targets)
        self._dead_targets.clear()
        if count:
            logger.info("已清除 %d 个不可达目标标记", count)
        return count

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------

    def get_status(self) -> dict:
        """返回路由器的当前状态摘要。

        Returns:
            状态字典，包含已注册适配器、死目标等信息。
        """
        return {
            "registered_platforms": list(self._adapters.keys()),
            "adapter_count": len(self._adapters),
            "dead_targets": sorted(self._dead_targets),
            "dead_target_count": len(self._dead_targets),
        }

    def list_adapters(self) -> list[str]:
        """列出所有已注册的平台标识符。

        Returns:
            平台标识符列表。
        """
        return list(self._adapters.keys())

    def get_adapter(self, platform: str) -> Optional["BasePlatformAdapter"]:
        """获取指定平台的适配器实例。

        Args:
            platform: 平台标识符。

        Returns:
            ``BasePlatformAdapter`` 实例，不存在时返回 ``None``。
        """
        return self._adapters.get(platform.strip().lower())
