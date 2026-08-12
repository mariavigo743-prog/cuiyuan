"""平台适配器层。

提供多平台消息适配器的统一接口，支持 CLI、企业微信、飞书、微信公众号等平台。

所有适配器通过 ``PlatformRegistry`` 注册和管理，支持插件发现。
"""

from devai.platforms.base import BasePlatformAdapter, MessageEvent, SendResult
from devai.platforms.cli import CLIAdapter
from devai.platforms.registry import PlatformRegistry, platform_registry


def _register_builtins() -> int:
    """自动注册所有内置平台适配器。

    在模块首次导入时调用，将 CLI、WeCom、Feishu、WeChatMP 等
    内置适配器注册到全局注册表中。

    Returns:
        成功注册的适配器数量。
    """
    from devai.platforms.cli import CLIAdapter as _CLI

    platform_registry.register("cli", _CLI)

    # 可选平台 — 导入失败不影响核心功能
    try:
        from devai.platforms.wecom import WeComAdapter as _WC

        platform_registry.register("wecom", _WC)
        platform_registry.register("wechat_work", _WC)
    except ImportError:
        pass

    try:
        from devai.platforms.feishu import FeishuAdapter as _FS

        platform_registry.register("feishu", _FS)
        platform_registry.register("lark", _FS)
    except ImportError:
        pass

    try:
        from devai.platforms.wechat_mp import WeChatMPAdapter as _WX

        platform_registry.register("wechat_mp", _WX)
        platform_registry.register("wechat", _WX)
    except ImportError:
        pass

    try:
        from devai.platforms.weixin_ilink import WeixinILinkAdapter as _WXIL

        platform_registry.register("weixin", _WXIL)
        platform_registry.register("weixin_ilink", _WXIL)
    except ImportError:
        pass

    return len(platform_registry)


# 模块加载时注册内置适配器
_register_builtins()

__all__ = [
    "BasePlatformAdapter",
    "CLIAdapter",
    "MessageEvent",
    "PlatformRegistry",
    "SendResult",
    "platform_registry",
]
