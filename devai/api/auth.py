"""JWT 认证管理 — 令牌生成、验证、API Key 哈希。

生产级设计：
  - HS256 对称签名，secret key 通过环境变量注入
  - access token 短期（默认 60 分钟），refresh token 长期（默认 30 天）
  - API key 使用 SHA-256 哈希存储，加盐以防止彩虹表攻击
  - 多租户 payload: ``{tenant_id, user_id, scopes, exp, iat, jti}``
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from jose import jwt, JWTError, ExpiredSignatureError

from devai.utils import env_var_enabled, load_dotenv

# 模块加载时先加载 ~/.devai/.env，确保下面的 JWT_SECRET 绑定到固定密钥，
# 而不是进程内随机密钥（否则用 uvicorn app:app 直启时重启后所有 token 失效）。
load_dotenv()

# ── 常量 ──────────────────────────────────────────────────────────────────────

ALGORITHM: str = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
REFRESH_TOKEN_EXPIRE_DAYS: int = 30

# 密钥: 优先读取环境变量，否则生成随机密钥（重启后失效 —— 仅用于开发）
_JWT_SECRET_ENV: str = "DEVAI_JWT_SECRET"
_API_KEY_SALT_ENV: str = "DEVAI_API_KEY_SALT"


def _get_jwt_secret() -> str:
    """获取 JWT 签名密钥。

    优先级: 环境变量 ``DEVAI_JWT_SECRET`` > 进程内随机密钥。
    """
    import os

    secret = os.environ.get(_JWT_SECRET_ENV, "")
    if secret:
        return secret
    # 开发/测试用随机密钥（每个进程唯一，重启后令牌全部失效）
    return secrets.token_urlsafe(32)


def _get_api_key_salt() -> str:
    """获取 API Key 哈希盐值。

    优先级: 环境变量 ``DEVAI_API_KEY_SALT`` > 固定内置盐。
    """
    import os

    return os.environ.get(_API_KEY_SALT_ENV, "devai-api-key-salt-2024")


# 模块加载时解析密钥（避免每次调用都读环境变量）
JWT_SECRET: str = _get_jwt_secret()
API_KEY_SALT: str = _get_api_key_salt()


# ── Token 创建 ────────────────────────────────────────────────────────────────


def create_access_token(
    tenant_id: str,
    user_id: str,
    scopes: Optional[list[str]] = None,
    *,
    expires_delta: Optional[timedelta] = None,
) -> str:
    """创建短期 JWT access token。

    Args:
        tenant_id: 租户 ID（团队/组织标识）。
        user_id: 用户 ID。
        scopes: 权限范围列表，如 ``["chat:read", "chat:write"]``。
        expires_delta: 自定义过期时间。默认 60 分钟。

    Returns:
        签名的 JWT 字符串。

    Raises:
        ValueError: tenant_id 或 user_id 为空。
    """
    if not tenant_id:
        raise ValueError("tenant_id 不能为空")
    if not user_id:
        raise ValueError("user_id 不能为空")

    now = datetime.now(timezone.utc)
    expire = now + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))

    payload: dict[str, Any] = {
        "sub": user_id,
        "tenant_id": tenant_id,
        "scopes": scopes or [],
        "iat": now,
        "exp": expire,
        "jti": uuid.uuid4().hex,
        "type": "access",
    }

    return jwt.encode(payload, JWT_SECRET, algorithm=ALGORITHM)


def create_refresh_token(
    tenant_id: str,
    user_id: str,
    *,
    expires_delta: Optional[timedelta] = None,
) -> str:
    """创建长期 refresh token。

    Args:
        tenant_id: 租户 ID。
        user_id: 用户 ID。
        expires_delta: 自定义过期时间。默认 30 天。

    Returns:
        签名的 JWT refresh token 字符串。
    """
    now = datetime.now(timezone.utc)
    expire = now + (expires_delta or timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS))

    payload: dict[str, Any] = {
        "sub": user_id,
        "tenant_id": tenant_id,
        "iat": now,
        "exp": expire,
        "jti": uuid.uuid4().hex,
        "type": "refresh",
    }

    return jwt.encode(payload, JWT_SECRET, algorithm=ALGORITHM)


def create_token_pair(
    tenant_id: str,
    user_id: str,
    scopes: Optional[list[str]] = None,
) -> dict[str, str]:
    """同时创建 access token 和 refresh token。

    Args:
        tenant_id: 租户 ID。
        user_id: 用户 ID。
        scopes: 访问权限范围。

    Returns:
        ``{"access_token": str, "refresh_token": str, "token_type": "bearer"}``
    """
    return {
        "access_token": create_access_token(tenant_id, user_id, scopes),
        "refresh_token": create_refresh_token(tenant_id, user_id),
        "token_type": "bearer",
    }


# ── Token 验证 ────────────────────────────────────────────────────────────────


def verify_token(token: str, *, token_type: Optional[str] = None) -> dict[str, Any]:
    """验证并解码 JWT token。

    Args:
        token: JWT 字符串（去除 "Bearer " 前缀后）。
        token_type: 可选，验证 token 类型（"access" 或 "refresh"）。

    Returns:
        解码后的 payload 字典。

    Raises:
        ExpiredSignatureError: token 已过期。
        JWTError: token 无效（签名错误、格式错误等）。
        ValueError: token 类型不匹配。
    """
    if not token:
        raise JWTError("Token 为空")

    # 去除 Bearer 前缀
    if token.startswith("Bearer "):
        token = token[7:].strip()

    try:
        payload: dict[str, Any] = jwt.decode(
            token,
            JWT_SECRET,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "sub", "tenant_id"]},
        )
    except ExpiredSignatureError:
        raise
    except JWTError:
        raise

    # 可选：验证 token 类型
    if token_type and payload.get("type") != token_type:
        raise ValueError(f"Token 类型不匹配: 期望 {token_type}, 实际 {payload.get('type')}")

    return payload


def get_tenant_from_token(token: str) -> str:
    """从 JWT token 中提取租户 ID。

    便捷方法，内部调用 :func:`verify_token`。

    Args:
        token: JWT 字符串。

    Returns:
        租户 ID。

    Raises:
        JWTError: token 无效。
    """
    payload = verify_token(token)
    return str(payload.get("tenant_id", ""))


def get_user_from_token(token: str) -> str:
    """从 JWT token 中提取用户 ID (sub)。

    Args:
        token: JWT 字符串。

    Returns:
        用户 ID。

    Raises:
        JWTError: token 无效。
    """
    payload = verify_token(token)
    return str(payload.get("sub", ""))


# ── 密码哈希管理 ──────────────────────────────────────────────────────────────

# PBKDF2-HMAC-SHA256 参数（OWASP 推荐：至少 600k 迭代）
PBKDF2_ITERATIONS: int = 600_000
PBKDF2_SALT_BYTES: int = 16


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    """对密码做 PBKDF2-HMAC-SHA256 加盐哈希。

    存储格式: ``pbkdf2$sha256$<iter>$<salt_hex>$<hash_hex>``

    Args:
        password: 明文密码。
        iterations: PBKDF2 迭代次数。

    Returns:
        包含算法、参数、盐和哈希的编码字符串。
    """
    salt = secrets.token_bytes(PBKDF2_SALT_BYTES)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2$sha256${iterations}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """验证密码是否匹配存储的哈希。

    使用 :func:`hmac.compare_digest` 防止时序攻击。
    格式不合法时返回 False（不抛异常）。

    Args:
        password: 用户提供的明文密码。
        stored_hash: 数据库中存储的哈希字符串。

    Returns:
        ``True`` 如果匹配。
    """
    try:
        algo, digest, iters_s, salt_hex, hash_hex = stored_hash.split("$")
        if algo != "pbkdf2" or digest != "sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iters_s),
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except (ValueError, TypeError, AttributeError):
        return False


# ── API Key 管理 ──────────────────────────────────────────────────────────────


def hash_api_key(api_key: str) -> str:
    """对 API key 进行 SHA-256 加盐哈希。

    使用 HMAC-SHA256 防止彩虹表攻击。盐值通过环境变量注入。

    Args:
        api_key: 原始 API key 明文。

    Returns:
        十六进制哈希字符串。
    """
    return hmac.new(
        API_KEY_SALT.encode("utf-8"),
        api_key.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_api_key(api_key: str, stored_hash: str) -> bool:
    """验证 API key 是否匹配存储的哈希值。

    使用 :func:`hmac.compare_digest` 防止时序攻击。

    Args:
        api_key: 用户提供的原始 API key。
        stored_hash: 数据库中存储的哈希值。

    Returns:
        ``True`` 如果匹配。
    """
    computed = hash_api_key(api_key)
    return hmac.compare_digest(computed, stored_hash)


def generate_api_key() -> tuple[str, str]:
    """生成新的 API key 及其哈希。

    API key 前缀 ``dvai-`` 便于识别和审计日志。

    Returns:
        ``(raw_api_key, hashed_api_key)`` 元组。
    """
    raw = "dvai-" + secrets.token_urlsafe(32)
    return raw, hash_api_key(raw)


# ── 工具函数 ──────────────────────────────────────────────────────────────────


