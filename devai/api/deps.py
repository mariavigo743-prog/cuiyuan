"""FastAPI 依赖注入 — 数据库、Agent Pool、认证。

将所有外部依赖集中管理，通过 FastAPI 的 ``Depends()`` 机制注入到路由函数中。
"""

from __future__ import annotations

from typing import Optional

from fastapi import Depends, Header, HTTPException, Request, status

from devai.api.pool import AgentPool
from devai.api.store import APISessionStore

# ── 模块级单例（惰性初始化）──────────────────────────────────────────────────

_agent_pool: Optional[AgentPool] = None
_session_store: Optional[APISessionStore] = None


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


async def get_current_user(
    authorization: str = Header(None),
) -> dict:
    """获取当前用户（当前已关闭校验，返回默认用户）。

    需要重新开启 JWT 校验时，取消下方注释即可。
    """
    return {
        "user_id": "default-user",
        "tenant_id": "default",
        "scopes": ["*"],
        "jti": "",
    }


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


async def get_optional_user(
    authorization: Optional[str] = Header(None),
) -> Optional[dict]:
    """可选认证依赖（当前直接返回默认用户）。"""
    return {
        "user_id": "default-user",
        "tenant_id": "default",
        "scopes": ["*"],
        "jti": "",
    }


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
