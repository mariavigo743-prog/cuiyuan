"""API 中间件 — 租户隔离 + 认证。

两层防护：
1. ``AuthMiddleware`` —— JWT 令牌验证，注入用户身份
2. ``TenantIsolationMiddleware`` —— 跨租户访问拦截
"""

from __future__ import annotations

import logging
import re

from fastapi import Request, status
from fastapi.responses import JSONResponse
from jose import JWTError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from devai.api.auth import verify_token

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

# 无需认证的路径前缀（如静态文件、Dashboard、截图）
EXCLUDED_PREFIXES: tuple[str, ...] = (
    "/api/docs",
    "/api/redoc",
    "/dashboard",
    "/screenshots",
)


# ── AuthMiddleware ────────────────────────────────────────────────────────────


class AuthMiddleware(BaseHTTPMiddleware):
    """JWT 认证中间件。

    从 ``Authorization: Bearer <token>`` header 提取并验证 access token。
    验证通过后将用户信息注入 ``request.state.user`` 供下游使用。

    排除路径（EXCLUDED_PATHS / EXCLUDED_PREFIXES）跳过认证。
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint,
    ) -> Response:
        path = request.url.path

        # 跳过无需认证的路径
        if path in EXCLUDED_PATHS:
            return await call_next(request)
        if any(path.startswith(prefix) for prefix in EXCLUDED_PREFIXES):
            return await call_next(request)
        # 检查 OPTIONS 预检请求（CORS）
        if request.method == "OPTIONS":
            return await call_next(request)

        # 提取并验证 token
        auth_header = request.headers.get("Authorization", "")
        token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else auth_header

        try:
            payload = verify_token(token, token_type="access")
        except (JWTError, ValueError):
            logger.warning("无效 token (path=%s)", path)
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={
                    "detail": "无效或过期的 token",
                    "error_code": "invalid_token",
                },
                headers={"WWW-Authenticate": "Bearer"},
            )

        # 注入用户信息到 request.state
        request.state.user = {
            "user_id": str(payload.get("sub", "")),
            "tenant_id": str(payload.get("tenant_id", "")),
            "scopes": payload.get("scopes") or [],
            "jti": payload.get("jti", ""),
        }

        # 继续处理请求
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
