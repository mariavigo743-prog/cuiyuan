"""API 中间件 — 租户隔离 + 认证。

两层防护：
1. ``TenantIsolationMiddleware`` —— 跨租户访问拦截
2. ``AuthMiddleware`` —— 用户身份注入（当前关闭校验）
"""

from __future__ import annotations

import logging
import re

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

logger = logging.getLogger(__name__)

# ── 无需认证的路径 ────────────────────────────────────────────────────────────

EXCLUDED_PATHS: frozenset[str] = frozenset({
    "/api/health",
    "/api/docs",
    "/api/redoc",
    "/api/openapi.json",
    "/api/v1/auth/login",
    "/api/v1/auth/register",
    "/api/v1/auth/token/refresh",
})

# 无需认证的路径前缀（如静态文件、Dashboard）
EXCLUDED_PREFIXES: tuple[str, ...] = (
    "/api/docs",
    "/api/redoc",
    "/dashboard",
)


# ── AuthMiddleware ────────────────────────────────────────────────────────────


class AuthMiddleware(BaseHTTPMiddleware):
    """认证中间件（当前已关闭校验，全部放行）。

    直接注入默认用户，不做 JWT 验证。
    需要重新开启时，取消下方注释即可。
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint,
    ) -> Response:
        path = request.url.path

        # 注入默认用户
        request.state.user = {
            "user_id": "default-user",
            "tenant_id": "default",
            "scopes": ["*"],
            "jti": "",
        }
        response = await call_next(request)
        return response


# ── TenantIsolationMiddleware ─────────────────────────────────────────────────


class TenantIsolationMiddleware(BaseHTTPMiddleware):
    """租户隔离中间件。

    确保请求只能访问本租户的数据：
    - 从 ``request.state.user.tenant_id`` 获取当前租户
    - 校验会话资源路径（``/api/v1/conversations/{id}/...``）归属，跨租户返回 403
    - 向响应头添加 ``X-Tenant-Id`` 以便调试

    此中间件在 AuthMiddleware 之后运行，因此 ``request.state.user`` 已注入。
    """

    # 会话资源路径：/api/v1/conversations/{id} 或其子资源
    _CONVERSATION_RE = re.compile(r"^/api/v1/conversations/(?P<conv_id>[^/]+)(?:/.*)?$")

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint,
    ) -> Response:
        path = request.url.path

        # 跳过排除路径
        if path in EXCLUDED_PATHS or request.method == "OPTIONS":
            return await call_next(request)

        # 获取当前用户信息
        user = getattr(request.state, "user", None)

        # 会话资源的租户校验（防御纵深；路由层也做了同样的检查）
        match = self._CONVERSATION_RE.match(path)
        if match and user and isinstance(user, dict):
            tenant_id = str(user.get("tenant_id", ""))
            conv_tenant = self._lookup_conversation_tenant(match.group("conv_id"))
            if conv_tenant and conv_tenant != tenant_id:
                return tenant_mismatch_error(tenant_id, conv_tenant)

        # 处理响应
        response = await call_next(request)

        # 在响应头中注入租户信息（方便前端调试）
        if user and isinstance(user, dict):
            response.headers["X-Tenant-Id"] = str(user.get("tenant_id", ""))

        return response

    @staticmethod
    def _lookup_conversation_tenant(conv_id: str) -> str:
        """查询会话归属租户。

        会话不存在或查询异常时返回空字符串（不拦截，交给路由层处理）。
        惰性导入避免模块级循环依赖。
        """
        try:
            from devai.api.deps import get_session_store
            from devai.api.store import APISessionStore

            conv = get_session_store().get_conversation(conv_id)
            if conv is None:
                return ""
            return APISessionStore._extract_tenant_from_conv(conv)
        except Exception:
            logger.debug("会话租户查询失败: %s", conv_id, exc_info=True)
            return ""


# ── 错误处理辅助 ──────────────────────────────────────────────────────────────


def tenant_mismatch_error(expected: str, actual: str) -> JSONResponse:
    """返回租户不匹配的错误响应。

    Args:
        expected: 期望的租户 ID。
        actual: 实际的租户 ID。

    Returns:
        403 Forbidden JSON 响应。
    """
    logger.warning("租户隔离违规: 期望=%s, 实际=%s", expected, actual)
    return JSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={
            "detail": "禁止访问其他租户的数据",
            "error_code": "tenant_isolation_violation",
        },
    )
