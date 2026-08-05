"""平台适配器注册表。

所有消息平台适配器在此注册，支持按名称查找、动态注册、插件发现，
以及向 Gateway 提供适配器生命周期管理。
"""

from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Any, Optional

from devai.platforms.base import BasePlatformAdapter

logger = logging.getLogger(__name__)


class PlatformRegistry:
    """平台适配器注册表。

    负责管理所有可用平台适配器的注册、查找和实例化。
    支持从插件目录自动发现适配器。

    Usage::

        registry = PlatformRegistry()
        registry.register("cli", CLIAdapter)
        registry.register_builtins()
        registry.discover_plugins(Path("~/.devai/plugins"))

        adapter_cls = registry.get("cli")
        adapter = registry.instantiate("cli", {})
    """

    def __init__(self) -> None:
        self._adapters: dict[str, type[BasePlatformAdapter]] = {}

    # ------------------------------------------------------------------
    # 注册 / 查找
    # ------------------------------------------------------------------

    def register(self, name: str, adapter_cls: type[BasePlatformAdapter]) -> None:
        """注册一个平台适配器。

        如果同名平台已注册，将被覆盖并记录警告。

        Args:
            name: 平台名称（如 ``"cli"``, ``"wecom"``, ``"feishu"``）。
            adapter_cls: 适配器类（``BasePlatformAdapter`` 子类）。

        Raises:
            TypeError: 如果 ``adapter_cls`` 不是 ``BasePlatformAdapter`` 的子类。
        """
        if not issubclass(adapter_cls, BasePlatformAdapter):
            raise TypeError(
                f"adapter_cls 必须是 BasePlatformAdapter 的子类，收到 {adapter_cls!r}"
            )

        platform_key = name.strip().lower()
        if platform_key in self._adapters:
            old = self._adapters[platform_key]
            logger.warning(
                "平台 %r 已注册 %r，将被 %r 覆盖",
                platform_key, old.__name__, adapter_cls.__name__,
            )
        self._adapters[platform_key] = adapter_cls
        logger.debug("已注册平台适配器: %s → %s", platform_key, adapter_cls.__name__)

    def get(self, name: str) -> Optional[type[BasePlatformAdapter]]:
        """按名称获取适配器类。

        Args:
            name: 平台名称。

        Returns:
            适配器类，或 ``None``（如果未注册）。
        """
        return self._adapters.get(name.strip().lower())

    def list_platforms(self) -> list[str]:
        """列出所有已注册的平台名称。

        Returns:
            平台名称列表（按字母排序）。
        """
        return sorted(self._adapters.keys())

    def create(self, name: str, config: dict) -> Optional[BasePlatformAdapter]:
        """创建并返回指定平台的适配器实例。

        Args:
            name: 平台名称。
            config: 平台配置字典。

        Returns:
            ``BasePlatformAdapter`` 实例，或 ``None``（如果平台未注册或实例化失败）。
        """
        return self.instantiate(name, config)

    def instantiate(self, name: str, config: dict) -> Optional[BasePlatformAdapter]:
        """创建并返回指定平台的适配器实例。

        与 ``create()`` 相同的方法，提供一致的 API 命名。

        Args:
            name: 平台名称。
            config: 传递给适配器构造函数的配置字典。

        Returns:
            ``BasePlatformAdapter`` 实例，或 ``None``。
        """
        adapter_cls = self.get(name)
        if adapter_cls is None:
            logger.warning("未找到平台适配器: %s", name)
            return None
        try:
            return adapter_cls(config)
        except Exception:
            logger.exception("创建平台适配器 %s 失败", name)
            return None

    # ------------------------------------------------------------------
    # 插件发现
    # ------------------------------------------------------------------

    def discover_plugins(self, plugins_dir: Optional[Path] = None) -> int:
        """扫描插件目录，发现并注册平台适配器。

        扫描 ``plugins_dir`` 下的每个子目录，查找实现了
        ``get_adapter_class()`` 函数的 ``plugin.py`` 模块。

        Args:
            plugins_dir: 插件目录路径。若为 ``None``，跳过发现。

        Returns:
            成功注册的适配器数量。
        """
        if plugins_dir is None:
            return 0

        plugins_dir = Path(plugins_dir)
        if not plugins_dir.is_dir():
            logger.debug("插件目录不存在，跳过发现: %s", plugins_dir)
            return 0

        registered = 0

        for entry in sorted(plugins_dir.iterdir()):
            if not entry.is_dir():
                continue
            if entry.name.startswith("_") or entry.name.startswith("."):
                continue

            plugin_file = entry / "plugin.py"
            if not plugin_file.is_file():
                continue

            try:
                spec = importlib.util.spec_from_file_location(
                    f"devai.plugins.{entry.name}",
                    str(plugin_file),
                )
                if spec is None or spec.loader is None:
                    continue

                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)

                get_adapter = getattr(module, "get_adapter_class", None)
                if get_adapter is None:
                    logger.debug("插件 %s 缺少 get_adapter_class() 函数", entry.name)
                    continue

                adapter_cls = get_adapter()
                if adapter_cls is None:
                    logger.debug("插件 %s 的 get_adapter_class() 返回 None", entry.name)
                    continue

                # 从模块常量推导平台名，或由目录名推导
                platform_name = getattr(
                    module, "PLATFORM_NAME",
                    entry.name.lower().replace("-", "_"),
                )

                self.register(platform_name, adapter_cls)
                registered += 1

            except Exception:
                logger.exception("加载插件失败: %s", entry.name)

        if registered:
            logger.info("从 %s 发现了 %d 个平台插件", plugins_dir, registered)
        return registered

    # ------------------------------------------------------------------
    # 内置注册
    # ------------------------------------------------------------------

    def register_builtins(self) -> int:
        """注册所有内置平台适配器（CLI）。

        Returns:
            注册的适配器数量。
        """
        from devai.platforms.cli import CLIAdapter

        self.register("cli", CLIAdapter)
        logger.debug("已注册 %d 个内置平台适配器", len(self._adapters))
        return len(self._adapters)

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------

    def get_status(self) -> dict:
        """返回注册表当前状态的摘要。

        Returns:
            包含 ``platforms`` 和 ``count`` 键的字典。
        """
        return {
            "platforms": self.list_platforms(),
            "count": len(self._adapters),
        }

    # ------------------------------------------------------------------
    # 支持操作
    # ------------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._adapters)

    def __contains__(self, name: str) -> bool:
        return name.strip().lower() in self._adapters


# ------------------------------------------------------------------
# 全局单例
# ------------------------------------------------------------------

platform_registry = PlatformRegistry()
"""全局 ``PlatformRegistry`` 单例。

所有平台适配器在进程生命周期内共享此实例。
"""
