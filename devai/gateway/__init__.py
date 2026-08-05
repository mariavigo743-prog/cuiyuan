"""DevAI Gateway 包。

提供多平台消息网关子系统，包括:
- GatewayRunner: 网关启动/停止编排
- GatewayConfig / PlatformConfig: 网关配置管理
- SessionManager / SessionSource: 多平台会话管理与路由
- DeliveryRouter / DeliveryTarget: 消息交付路由
- SlashDispatcher: 斜杠命令解析与调度
- AuthMiddleware: 访问控制中间件
"""

from devai.gateway.runner import GatewayRunner, start_gateway
from devai.gateway.config import GatewayConfig, PlatformConfig
from devai.gateway.session import SessionManager, SessionSource
from devai.gateway.delivery import DeliveryRouter, DeliveryTarget
from devai.gateway.slash import SlashDispatcher, slash_dispatcher
from devai.gateway.auth import AuthMiddleware

__all__ = [
    "AuthMiddleware",
    "DeliveryRouter",
    "DeliveryTarget",
    "GatewayConfig",
    "GatewayRunner",
    "PlatformConfig",
    "SessionManager",
    "SessionSource",
    "SlashDispatcher",
    "slash_dispatcher",
    "start_gateway",
]
