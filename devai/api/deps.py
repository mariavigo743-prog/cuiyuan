"""FastAPI 依赖注入 — 数据库、Agent Pool、认证。

将所有外部依赖集中管理，通过 FastAPI 的 ``Depends()`` 机制注入到路由函数中。
"""

from __future__ import annotations

from typing import Optional

from fastapi import Depends, Header, HTTPException, Request, status

from devai.api.pool import AgentPool
from devai.api.store import APISessionStore
from devai.api.tenants import TenantsStore
from devai.utils import get_auth_dir

# ── 模块级单例（惰性初始化）──────────────────────────────────────────────────

_agent_pool: Optional[AgentPool] = None
_session_store: Optional[APISessionStore] = None
_tenants_store: Optional[TenantsStore] = None


def get_tenants_store() -> TenantsStore:
    """获取全局 TenantsStore 单例（惰性创建）。

    Returns:
        TenantsStore 实例，首次调用时创建。
    """
    global _tenants_store
    if _tenants_store is None:
        _tenants_store = TenantsStore(get_auth_dir() / "tenants.db")
    return _tenants_store


def get_agent_pool() -> AgentPool:
    """获取全局 AgentPool 单例（惰性创建）。

    Returns:
        AgentPool 实例，首次调用时创建。
    """
    global _agent_pool
    if _agent_pool is None:
        _agent_pool = AgentPool()
    return _agent_pool


def get_session_store() -> APISessionStore:
    """获取全局 APISessionStore 单例（惰性创建）。

    Returns:
        APISessionStore 实例，首次调用时创建。
    """
    global _session_store
    if _session_store is None:
        _session_store = APISessionStore()
    return _session_store


# ── 认证依赖 ─────────────────────────────────────────────────────────────────


async def get_current_user(request: Request) -> dict:
    """获取当前已认证用户。

    用户身份由 AuthMiddleware 在验证 JWT 后注入 ``request.state.user``。
    若请求未经认证（未走到中间件注入），返回 401。

    Returns:
        用户字典: ``{"user_id", "tenant_id", "scopes", "jti"}``。

    Raises:
        HTTPException 401: 请求未认证。
    """
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未认证",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def get_current_tenant(
    user: dict = Depends(get_current_user),
) -> str:
    """从已认证用户中提取租户 ID。

    用法::

        @router.get("/data")
        async def get_data(tenant_id: str = Depends(get_current_tenant)):
            ...

    Raises:
        HTTPException 400: 租户 ID 缺失。
    """
    tenant_id = user.get("tenant_id", "")
    if not tenant_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token 中缺少 tenant_id",
        )
    return tenant_id


async def get_current_user_id(
    user: dict = Depends(get_current_user),
) -> str:
    """从已认证用户中提取用户 ID (sub)。"""
    user_id = user.get("user_id", "")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token 中缺少 user_id (sub)",
        )
    return user_id


# ── 可选认证依赖（允许未登录访问）─────────────────────────────────────────────


async def get_optional_user(request: Request) -> Optional[dict]:
    """可选的认证依赖 —— 已认证时返回用户字典，否则返回 None。

    Returns:
        用户字典或 None。
    """
    return getattr(request.state, "user", None)


# ── 权限范围依赖 ──────────────────────────────────────────────────────────────


def require_scope(*required_scopes: str):
    """创建权限范围验证依赖。

    用法::

        @router.post("/admin")
        async def admin_route(
            user: dict = Depends(require_scope("admin", "chat:write"))
        ):
            ...

    Raises:
        HTTPException 403: 缺少必要权限。
    """
    async def _check_scope(user: dict = Depends(get_current_user)) -> dict:
        user_scopes: list[str] = user.get("scopes", [])
        user_scopes_set = set(user_scopes)

        # "admin" scope 拥有所有权限
        if "admin" in user_scopes_set:
            return user

        missing = [s for s in required_scopes if s not in user_scopes_set]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"缺少权限: {', '.join(missing)}",
            )

        return user

    return _check_scope


# ── API Key 认证依赖 ──────────────────────────────────────────────────────────


async def get_current_user_from_api_key(
    x_api_key: str = Header(..., description="API Key (dvai-...)"),
) -> dict:
    """API Key 认证依赖 —— 用于服务间调用或脚本自动化。

    用法::

        @router.post("/webhook")
        async def webhook(user: dict = Depends(get_current_user_from_api_key)):
            ...

    注意：此依赖需要在 APISessionStore 或专门的 API Key Store 中验证哈希。
    当前为占位实现，实际部署时需接入密钥存储。
    """
    import os

    if not x_api_key.startswith("dvai-"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效的 API Key 格式",
        )

    # 校验：只接受 DEVAI_API_KEYS 环境变量中显式配置的 key（逗号分隔）。
    # 不再接受任意 dvai- 前缀的 key —— 否则等于没有鉴权。
    configured = [
        k.strip()
        for k in os.environ.get("DEVAI_API_KEYS", "").split(",")
        if k.strip()
    ]
    if x_api_key not in configured:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效的 API Key",
        )

    # 未配置租户映射时归入 default 租户
    tenant_map_raw = os.environ.get("DEVAI_API_KEY_TENANTS", "")
    tenant_map: dict[str, str] = {}
    for entry in tenant_map_raw.split(","):
        entry = entry.strip()
        if entry and "=" in entry:
            key, tenant = entry.split("=", 1)
            tenant_map[key.strip()] = tenant.strip()

    return {
        "user_id": "api-key-user",
        "tenant_id": tenant_map.get(x_api_key, "default"),
        "scopes": ["*"],
        "jti": "",
    }
