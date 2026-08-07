"""Auth API — 租户注册、登录、Token 刷新。

多租户 SaaS 认证入口：
- ``POST /api/v1/auth/register`` — 开放自助注册：创建租户 + 密码哈希 + 签发 token
- ``POST /api/v1/auth/login`` — 校验密码，签发 token
- ``POST /api/v1/auth/token/refresh`` — 用 refresh token 换取新的 token 对

单用户/租户模型：``tenant_id`` 即身份，注册时创建租户记录（含密码哈希）。
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, status
from jose import JWTError
from pydantic import BaseModel, Field

from devai.api.auth import (
    create_token_pair,
    hash_password,
    verify_password,
    verify_token,
)
from devai.api.deps import get_tenants_store
from devai.api.store import APISessionStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


# ── Pydantic 模型 ─────────────────────────────────────────────────────────────


class RegisterRequest(BaseModel):
    """注册新租户请求。"""

    tenant_id: str = Field(..., min_length=1, max_length=64, description="租户 ID")
    user_id: Optional[str] = Field(None, min_length=1, max_length=64, description="用户 ID（可选，默认等于 tenant_id）")
    password: str = Field(..., min_length=8, max_length=128, description="密码（至少 8 位）")
    display_name: str = Field("", max_length=100, description="显示名称（可选）")


class LoginRequest(BaseModel):
    """登录请求。"""

    tenant_id: str = Field(..., min_length=1, max_length=64, description="租户 ID")
    password: str = Field(..., min_length=1, max_length=128, description="密码")


class RefreshRequest(BaseModel):
    """Token 刷新请求。"""

    refresh_token: str = Field(..., min_length=10, description="refresh token")


class TokenResponse(BaseModel):
    """token 对响应。"""

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 3600


# ── 内部辅助 ──────────────────────────────────────────────────────────────────


def _token_response(tenant_id: str, user_id: str, scopes: Optional[list[str]]) -> dict:
    """签发 token 对并返回响应体。"""
    pair = create_token_pair(tenant_id, user_id, scopes=scopes or [])
    return {
        "access_token": pair["access_token"],
        "refresh_token": pair["refresh_token"],
        "token_type": "bearer",
        "expires_in": 3600,
    }


# ── 端点 ──────────────────────────────────────────────────────────────────────


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED, summary="注册新租户")
async def register(body: RegisterRequest) -> dict:
    """开放自助注册 —— 创建租户账号并签发 token。

    创建后即返回 access/refresh token，可立即使用 API。

    Raises:
        HTTPException 409: 租户 ID 已被占用。
    """
    store = get_tenants_store()
    tenant_id = APISessionStore._sanitize_tenant_id(body.tenant_id)

    if store.tenant_exists(tenant_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"租户 '{tenant_id}' 已存在",
        )

    user_id = (body.user_id or "").strip() or tenant_id
    tenant = store.create_tenant(
        tenant_id,
        hash_password(body.password),
        user_id=user_id,
        display_name=body.display_name or "",
    )

    logger.info("新租户注册 (tenant=%s, user=%s)", tenant_id, user_id)
    return _token_response(tenant["tenant_id"], tenant["user_id"], ["*"])


@router.post("/login", response_model=TokenResponse, summary="登录并获取 token")
async def login(body: LoginRequest) -> dict:
    """租户登录。

    密码错误或租户不存在统一返回 401（避免租户枚举）。

    Raises:
        HTTPException 401: 租户不存在或密码错误。
        HTTPException 403: 租户已被禁用。
    """
    store = get_tenants_store()
    tenant = store.get_tenant(body.tenant_id)

    # 统一 401：租户不存在或密码错误不区分
    if tenant is None or not verify_password(body.password, tenant["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="租户 ID 或密码错误",
        )

    if tenant.get("status") != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="租户已被禁用",
        )

    store.update_last_login(tenant["tenant_id"])
    logger.info("用户登录 (tenant=%s)", tenant["tenant_id"])
    return _token_response(tenant["tenant_id"], tenant["user_id"], ["*"])


@router.post("/token/refresh", response_model=TokenResponse, summary="刷新 token")
async def token_refresh(body: RefreshRequest) -> dict:
    """用 refresh token 换取新的 access token。

    校验 refresh token 类型为 ``refresh`` 且签名有效。
    已禁用租户的 refresh token 会被拒绝。
    """
    try:
        payload = verify_token(body.refresh_token, token_type="refresh")
    except (JWTError, ValueError) as e:
        logger.warning("无效的 refresh token: %s", e)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"无效的 refresh token: {e}",
        )

    tenant_id = str(payload.get("tenant_id", ""))
    user_id = str(payload.get("sub", ""))
    scopes = payload.get("scopes") or ["*"]

    # 拒绝已禁用租户的 refresh
    store = get_tenants_store()
    tenant = store.get_tenant(tenant_id)
    if tenant is not None and tenant.get("status") != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="租户已被禁用",
        )

    return _token_response(tenant_id, user_id, scopes)
