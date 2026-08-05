"""Auth API — 登录、注册、Token 刷新。

提供 token 签发入口，替代前端硬编码 token 的缺陷：

- ``POST /api/v1/auth/login`` — 用 tenant_id + user_id 换取 access/refresh token
- ``POST /api/v1/auth/register`` — 注册（当前无用户存储，等价于登录并签发 token）
- ``POST /api/v1/auth/token/refresh`` — 用 refresh token 换取新的 token 对

安全提示:
- 若设置了环境变量 ``DEVAI_ADMIN_PASSWORD``，login/register 必须携带正确的
  ``password``，否则返回 401。未设置时（开发环境）默认放行。
"""

from __future__ import annotations

import hmac
import logging
import os
from typing import Optional

from fastapi import APIRouter, HTTPException, status
from jose import JWTError
from pydantic import BaseModel, Field

from devai.api.auth import create_token_pair, verify_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


# ── Pydantic 模型 ─────────────────────────────────────────────────────────────


class LoginRequest(BaseModel):
    """登录请求。"""

    tenant_id: str = Field(..., min_length=1, max_length=64, description="租户 ID")
    user_id: str = Field(..., min_length=1, max_length=64, description="用户 ID")
    password: Optional[str] = Field(None, description="主密码（DEVAI_ADMIN_PASSWORD 已设置时必填）")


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


def _check_master_password(password: Optional[str]) -> None:
    """校验主密码（可选）。

    设置了 ``DEVAI_ADMIN_PASSWORD`` 时强制要求密码匹配，用
    ``hmac.compare_digest`` 避免时序攻击。
    """
    expected = os.environ.get("DEVAI_ADMIN_PASSWORD", "")
    if expected:
        if not password or not hmac.compare_digest(password, expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="密码错误",
            )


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


@router.post("/login", response_model=TokenResponse, summary="登录并获取 token")
async def login(body: LoginRequest) -> dict:
    """登录端点。

    开发环境（未设置 ``DEVAI_ADMIN_PASSWORD``）直接签发 token；
    生产环境需携带正确的主密码。
    """
    _check_master_password(body.password)
    scopes = ["*"]
    logger.info("用户登录 (tenant=%s, user=%s)", body.tenant_id, body.user_id)
    return _token_response(body.tenant_id, body.user_id, scopes)


@router.post("/register", response_model=TokenResponse, summary="注册并获取 token")
async def register(body: LoginRequest) -> dict:
    """注册端点。

    当前项目没有用户持久化存储，register 与 login 行为一致：
    校验主密码后直接签发 token（幂等）。
    """
    _check_master_password(body.password)
    scopes = ["*"]
    logger.info("用户注册 (tenant=%s, user=%s)", body.tenant_id, body.user_id)
    return _token_response(body.tenant_id, body.user_id, scopes)


@router.post("/token/refresh", response_model=TokenResponse, summary="刷新 token")
async def token_refresh(body: RefreshRequest) -> dict:
    """用 refresh token 换取新的 access token。

    校验 refresh token 的类型为 ``refresh`` 且签名有效。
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

    return _token_response(tenant_id, user_id, scopes)
