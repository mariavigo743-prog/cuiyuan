"""Gateway 配置管理。

从 config.yaml 加载平台配置，环境变量补充密钥。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from devai.utils import cfg_get, get_config_dir, get_devai_home, load_config


@dataclass
class PlatformConfig:
    """单个平台的配置。"""

    platform: str
    enabled: bool = False
    settings: dict = field(default_factory=dict)


@dataclass
class GatewayConfig:
    """消息网关总配置。"""

    platforms: list[PlatformConfig] = field(default_factory=list)
    agent_model: str = ""
    agent_provider: str = ""
    default_delivery: str = "origin"
    max_concurrent_sessions: int = 128
    session_idle_timeout: int = 3600  # 1 hour
    platform_hints: dict = field(default_factory=dict)

    # ------------------------------------------------------------------
    # 工厂方法
    # ------------------------------------------------------------------

    @classmethod
    def load(cls, config_path: Optional[str] = None, raw_config: Optional[dict] = None) -> "GatewayConfig":
        """从配置文件加载网关配置。

        加载优先级：
        1. 如果提供了 ``raw_config``，直接解析。
        2. 如果提供了 ``config_path``，加载指定路径。
        3. 否则依次查找 ``~/.devai/config/config.yaml`` 和 ``~/.devai/config.yaml``。

        Args:
            config_path: 可选的配置文件路径。
            raw_config: 可选的已加载配置字典（绕过文件加载）。

        Returns:
            填充好的 GatewayConfig 实例。
        """
        if raw_config is None:
            if config_path:
                raw_config = load_config(Path(config_path))
            else:
                raw_config = load_config()

        if not raw_config or not isinstance(raw_config, dict):
            return cls()

        return cls._from_dict(raw_config)

    @classmethod
    def _from_dict(cls, cfg: dict) -> "GatewayConfig":
        """从配置字典构造 GatewayConfig。

        支持两种 platforms 格式：

        1. 新格式（显式列表）::

               platforms:
                 - platform: wecom
                   enabled: true
                   settings: {corp_id: "..."}

        2. 旧格式（按平台名分组，with enabled 列表）::

               platforms:
                 enabled: [wecom, feishu]
                 wecom: {corp_id: "..."}

        Args:
            cfg: 顶层配置字典。

        Returns:
            GatewayConfig 实例。
        """
        # 通用字段
        agent = cfg.get("agent", {})
        if isinstance(agent, dict):
            model_raw = agent.get("model", "")
            if isinstance(model_raw, str) and ":" in model_raw:
                provider, _, model = model_raw.partition(":")
            else:
                provider = ""
                model = str(model_raw)
        else:
            provider = ""
            model = ""

        cron_cfg = cfg.get("cron", {})
        if not isinstance(cron_cfg, dict):
            cron_cfg = {}

        delegation_cfg = cfg.get("delegation", {})
        if not isinstance(delegation_cfg, dict):
            delegation_cfg = {}

        instance = cls(
            agent_model=model,
            agent_provider=provider,
            default_delivery=str(cron_cfg.get("default_delivery", "origin")),
            max_concurrent_sessions=int(delegation_cfg.get("max_concurrent_children", 128)),
            session_idle_timeout=int(cfg_get(cfg, "context.session_idle_timeout", 3600) or 3600),
            platform_hints=cfg.get("platform_hints", {}) or {},
        )

        # 解析 platforms 段
        platforms_raw = cfg.get("platforms", {})
        if isinstance(platforms_raw, list):
            # 新格式：显式列表
            for entry in platforms_raw:
                if not isinstance(entry, dict):
                    continue
                name = entry.get("platform", "")
                if not name:
                    continue
                instance.platforms.append(PlatformConfig(
                    platform=str(name),
                    enabled=bool(entry.get("enabled", False)),
                    settings=entry.get("settings", {}) or {},
                ))
        elif isinstance(platforms_raw, dict):
            # 旧格式：按平台名分组
            enabled_list = platforms_raw.get("enabled", [])
            if not isinstance(enabled_list, list):
                enabled_list = []

            for plat_name, plat_cfg in platforms_raw.items():
                if plat_name == "enabled":
                    continue
                if not isinstance(plat_cfg, dict):
                    continue
                instance.platforms.append(PlatformConfig(
                    platform=str(plat_name),
                    enabled=plat_name in enabled_list,
                    settings=dict(plat_cfg),
                ))

        return instance

    # ------------------------------------------------------------------
    # 便利方法
    # ------------------------------------------------------------------

    def enabled_platforms(self) -> list[PlatformConfig]:
        """返回所有已启用的平台配置。

        Returns:
            已启用的 ``PlatformConfig`` 列表。
        """
        return [p for p in self.platforms if p.enabled]

    def get_platform(self, name: str) -> Optional[PlatformConfig]:
        """按名称查找平台配置。

        Args:
            name: 平台名称（如 ``"wecom"``, ``"feishu"``）。

        Returns:
            匹配的 ``PlatformConfig``，不存在时返回 ``None``。
        """
        name_lower = name.strip().lower()
        for p in self.platforms:
            if p.platform.lower() == name_lower:
                return p
        return None

    def is_platform_enabled(self, name: str) -> bool:
        """检查指定平台是否已启用。

        Args:
            name: 平台名称。

        Returns:
            ``True`` 如果该平台已启用。
        """
        pc = self.get_platform(name)
        return pc is not None and pc.enabled

    def to_dict(self) -> dict:
        """将配置序列化为字典（用于状态报告）。

        Returns:
            序列化后的配置字典。
        """
        return {
            "agent_model": self.agent_model,
            "agent_provider": self.agent_provider,
            "default_delivery": self.default_delivery,
            "max_concurrent_sessions": self.max_concurrent_sessions,
            "session_idle_timeout": self.session_idle_timeout,
            "platform_count": len(self.platforms),
            "enabled_count": len(self.enabled_platforms()),
            "enabled_platforms": [p.platform for p in self.enabled_platforms()],
        }
