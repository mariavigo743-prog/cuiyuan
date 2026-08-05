"""提示词缓存管理。

参考 Hermes prompt_caching.py — 保持系统提示词字节稳定以复用 API 前缀缓存。
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


class PromptCache:
    """管理系统提示词缓存。

    API 前缀缓存的核心理念：
    - 系统提示词在会话期间必须保持**字节稳定**
    - 任何修改都会使预热的前缀缓存失效，增加延迟和成本
    - 仅当绝对必要时才 invalidate（如技能安装、记忆变更）
    """

    def __init__(self) -> None:
        self._cached_prompt: Optional[str] = None
        self._cached_checksum: Optional[str] = None
        self._version: int = 0  # 递增以强制刷新

    def get_or_build(self, builder_fn: Callable[[], str]) -> str:
        """获取缓存的提示词，或通过 builder_fn 构建新提示词。

        如果缓存命中（checksum 未变），直接返回缓存。
        如果缓存未命中，构建新提示词并缓存。

        Args:
            builder_fn: 构建系统提示词的回调函数。

        Returns:
            缓存的或新构建的系统提示词。
        """
        if self._cached_prompt is not None:
            return self._cached_prompt

        prompt = builder_fn()
        self._cached_prompt = prompt
        self._cached_checksum = self._compute_checksum(prompt)
        logger.debug("Prompt cached (checksum=%s, chars=%d)", self._cached_checksum[:8], len(prompt))
        return prompt

    def invalidate(self) -> None:
        """使缓存失效——下次 get_or_build 时将重新构建。"""
        if self._cached_prompt is not None:
            self._cached_prompt = None
            self._cached_checksum = None
            self._version += 1
            logger.debug("Prompt cache invalidated (version=%d)", self._version)

    def is_valid(self) -> bool:
        """检查缓存是否仍然有效。"""
        return self._cached_prompt is not None

    def get_version(self) -> int:
        """返回当前缓存版本号。"""
        return self._version

    @staticmethod
    def _compute_checksum(text: str) -> str:
        """计算文本的 SHA-256 checksum。"""
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def compare_checksum(self, other_prompt: str) -> bool:
        """比较另一个提示词与缓存是否一致。"""
        if self._cached_prompt is None:
            return False
        return self._compute_checksum(other_prompt) == self._cached_checksum
