"""平台适配器基类。

参考 Hermes gateway/platforms/base.py — 所有消息平台适配器的抽象基类。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class MessageEvent:
    """标准化的入站消息事件。"""

    text: str
    platform: str
    chat_id: str
    chat_type: str = "dm"  # dm / group / channel
    user_id: str = ""
    user_name: str = ""
    thread_id: Optional[str] = None
    reply_to_message_id: Optional[str] = None
    media_urls: list[str] = field(default_factory=list)
    timestamp: Optional[str] = None


@dataclass
class SendResult:
    """消息发送结果。"""

    success: bool
    message_id: Optional[str] = None
    error: Optional[str] = None
    error_kind: Optional[str] = None  # rate_limited / forbidden / transient / unknown


class BasePlatformAdapter(ABC):
    """所有平台适配器的抽象基类。

    每个平台适配器需实现 connect、disconnect、send_message，
    可选实现 send_image、send_typing_indicator、get_user_info。
    """

    def __init__(self, config: dict) -> None:
        self.config = config
        self._connected = False

    @abstractmethod
    async def connect(self) -> bool:
        """建立平台连接。

        Returns:
            True 表示连接成功。
        """
        ...

    @abstractmethod
    async def disconnect(self) -> None:
        """断开平台连接，释放资源。"""
        ...

    @abstractmethod
    async def send_message(
        self,
        target: str,
        content: str,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        """向指定目标发送消息。

        Args:
            target: 目标标识（chat_id / channel / user_id）。
            content: 消息文本内容。
            reply_to: 可选，被回复消息的 ID。

        Returns:
            SendResult 包含发送状态。
        """
        ...

    async def send_image(
        self, target: str, url: str, caption: str = ""
    ) -> SendResult:
        """发送图片消息（可选实现）。

        Args:
            target: 目标标识。
            url: 图片 URL。
            caption: 可选图片说明。

        Returns:
            SendResult 包含发送状态。默认返回不支持。
        """
        return SendResult(success=False, error="当前平台不支持图片发送", error_kind="not_supported")

    async def send_typing_indicator(self, target: str) -> None:
        """发送"正在输入"指示器（可选实现）。

        Args:
            target: 目标标识。
        """
        pass

    async def get_user_info(self, target: str) -> dict:
        """获取用户信息（可选实现）。

        Args:
            target: 用户/群组/频道标识。

        Returns:
            包含最少 chat_id 和 name 的字典。
        """
        return {"chat_id": target, "name": target, "type": "unknown"}

    @property
    def is_connected(self) -> bool:
        """平台是否已连接。"""
        return self._connected
