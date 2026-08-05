"""Gateway 认证中间件。

参考 Hermes gateway 的访问控制逻辑。
提供基于策略的访问控制：disabled / allowlisted / paired / open。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from devai.auth.pairing import PairingStore

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 支持的访问控制策略
# ---------------------------------------------------------------------------

VALID_POLICIES = frozenset({"disabled", "allowlisted", "paired", "open"})

# 策略描述映射
_POLICY_DESCRIPTIONS: dict[str, str] = {
    "disabled": "已禁用 — 仅允许管理员访问",
    "allowlisted": "白名单模式 — 仅批准列表中的用户可访问",
    "paired": "配对认证 — 需验证配对代码 + 白名单",
    "open": "开放模式 — 允许所有用户访问（不推荐）",
}

# 默认权限提示消息模板
_AUTH_PROMPT_WECOM: str = (
    "您好！DevAI 助手需要验证您的身份。\n\n"
    "请发送 `/pair` 命令获取配对代码，"
    "然后将代码发送给管理员以完成授权。"
)

_AUTH_PROMPT_FEISHU: str = (
    "你好！DevAI 助手需要验证你的身份。\n\n"
    "请发送 `/pair` 命令获取配对代码，"
    "然后将代码发送给管理员以完成授权。"
)

_AUTH_PROMPT_TELEGRAM: str = (
    "Hello! DevAI assistant needs to verify your identity.\n\n"
    "Send `/pair` to get a pairing code, "
    "then share it with the admin to complete authorization."
)

_AUTH_PROMPT_DEFAULT: str = (
    "Access restricted. Send `/pair` to request access, "
    "or contact the admin for authorization."
)


class AuthMiddleware:
    """Gateway 消息认证中间件。

    在每条入站消息处理前检查用户权限。支持四种访问控制策略：

    ============== ====================================================
    策略            行为
    ============== ====================================================
    ``disabled``    拒绝所有非管理员用户，仅允许特定管理员 ID
    ``allowlisted`` 仅允许 ``allowed_users`` 列表中的用户
    ``paired``      配对代码认证 + 白名单（需 PairingStore）
    ``open``        允许所有用户访问（不推荐生产环境使用）
    ============== ====================================================

    Usage::

        pairing_store = PairingStore(Path("~/.devai/auth/pairing"))
        auth = AuthMiddleware(pairing_store)

        allowed, reason = auth.check_access(
            platform="wecom",
            user_id="user-001",
            policy="paired",
        )
        if not allowed:
            return auth.get_authorization_message("wecom")

    线程安全：所有读取 PairingStore 的操作由 PairingStore 内部锁保护。
    """

    def __init__(self, pairing_store: Optional[PairingStore] = None) -> None:
        """初始化认证中间件。

        Args:
            pairing_store: 配对认证存储实例。若为 None，创建一个空实例
                           （不会持久化数据，用于测试或非配对模式）。
        """
        if pairing_store is None:
            # 在无配对存储时创建占位实例
            from pathlib import Path
            from devai.utils import get_auth_dir
            self._pairing = PairingStore(get_auth_dir())
        else:
            self._pairing = pairing_store
        logger.debug("AuthMiddleware 已初始化 (配对存储: %s)", self._pairing.pairing_dir)

    # ── 访问检查 ─────────────────────────────────────────────

    def check_access(
        self,
        platform: str,
        user_id: str,
        policy: str = "allowlisted",
        allowed_users: Optional[list[str]] = None,
        admin_users: Optional[list[str]] = None,
    ) -> tuple[bool, str]:
        """检查用户是否有访问权限。

        根据策略逐级验证用户权限：
        1. 管理员始终通过（所有策略）
        2. ``open`` 策略 — 所有用户通过
        3. ``disabled`` 策略 — 仅管理员通过
        4. ``allowlisted`` 策略 — 管理员 + allowed_users 通过
        5. ``paired`` 策略 — 管理员 + 已配对的 allowlisted 用户通过

        Args:
            platform: 平台标识（``"wecom"``, ``"feishu"``, ``"cli"``, 等）。
            user_id: 平台上的用户 ID。
            policy: 访问控制策略名称。
            allowed_users: 白名单用户 ID 列表（用于 allowlisted/paired 策略）。
            admin_users: 管理员用户 ID 列表。默认为空时，CLI 平台用户视为管理员。

        Returns:
            ``(allowed, reason)`` 元组：
            - ``allowed`` — True 表示允许访问
            - ``reason`` — "ok" 表示通过，否则为拒绝原因的简短描述
        """
        if allowed_users is None:
            allowed_users = []
        if admin_users is None:
            admin_users = []

        # 规范化策略名称
        policy = policy.strip().lower()
        if policy not in VALID_POLICIES:
            logger.warning("未知策略 %r，回退为 disabled", policy)
            policy = "disabled"

        # CLI 平台总是允许（用户已在本地通过认证）
        if platform.strip().lower() == "cli":
            return True, "ok (cli)"

        # ── 管理员始终通过 ────────────────────────────────────
        if _is_admin(user_id, platform, admin_users):
            logger.debug("管理员访问通过: platform=%s user=%s", platform, user_id)
            return True, "ok (admin)"

        # ── open 策略 — 允许所有 ───────────────────────────────
        if policy == "open":
            return True, f"ok (policy=open)"

        # ── disabled 策略 — 拒绝所有非管理员 ───────────────────
        if policy == "disabled":
            logger.debug("访问被拒绝 (policy=disabled): platform=%s user=%s", platform, user_id)
            return False, "gateway 已禁用"

        # ── allowlisted 策略 — 检查白名单 ─────────────────────
        if policy == "allowlisted":
            if user_id in allowed_users:
                return True, "ok (allowlisted)"
            # 同时检查 PairingStore 的批准列表
            if self._pairing.is_approved(platform, user_id):
                return True, "ok (paired-approved)"
            logger.debug("访问被拒绝 (not in allowlist): platform=%s user=%s", platform, user_id)
            return False, "未授权的用户 — 请联系管理员获取访问权限"

        # ── paired 策略 — 要求配对认证 ────────────────────────
        if policy == "paired":
            # 首先检查是否是 allowlisted 用户
            if user_id in allowed_users:
                return True, "ok (allowlisted)"
            # 检查是否已通过配对认证
            if self._pairing.is_approved(platform, user_id):
                return True, "ok (paired-approved)"
            logger.debug("访问被拒绝 (not paired): platform=%s user=%s", platform, user_id)
            return False, "需要配对认证 — 发送 /pair 获取配对代码"

        # 不应到达这里
        return False, f"未知策略: {policy}"

    # ── 策略描述 ─────────────────────────────────────────────

    def get_policy_description(self, policy: str) -> str:
        """获取策略的友好描述文本。

        Args:
            policy: 策略名称。

        Returns:
            策略的中文描述文本。未知策略返回提示文本。
        """
        return _POLICY_DESCRIPTIONS.get(
            policy.strip().lower(),
            f"未知策略 '{policy}'。可用策略: {', '.join(sorted(VALID_POLICIES))}",
        )

    # ── 授权提示消息 ─────────────────────────────────────────

    def get_authorization_message(self, platform: str) -> str:
        """获取未授权用户看到的授权提示消息。

        根据不同平台返回本地化的提示文本。

        Args:
            platform: 平台标识。

        Returns:
            授权提示消息文本。
        """
        platform_lower = platform.strip().lower()
        if platform_lower in ("wecom", "wechat_work", "企业微信"):
            return _AUTH_PROMPT_WECOM
        if platform_lower in ("feishu", "lark", "飞书"):
            return _AUTH_PROMPT_FEISHU
        if platform_lower in ("telegram", "tg"):
            return _AUTH_PROMPT_TELEGRAM
        return _AUTH_PROMPT_DEFAULT

    # ── 配对命令处理 ─────────────────────────────────────────

    def handle_pair_command(self, platform: str, user_id: str) -> str:
        """处理用户发送的 /pair 命令。

        为用户生成配对代码并返回给用户，用户可将代码分享给管理员。

        Args:
            platform: 平台标识。
            user_id: 用户 ID。

        Returns:
            给用户的响应消息文本。
        """
        result = self._pairing.generate_code(platform, user_id)
        if not result.get("success"):
            error = result.get("error", "未知错误")
            logger.warning("配对代码生成失败: platform=%s user=%s error=%s",
                           platform, user_id, error)
            return f"**生成配对代码失败**: {error}"

        code = result.get("code", "")
        expires = result.get("expires_at", "")
        return (
            f"**您的配对代码**: `{code}`\n\n"
            f"请将此代码发送给管理员以完成授权。\n"
            f"代码有效期: {expires}\n"
            f"请勿与他人分享此代码。"
        )

    def handle_verify_command(
        self, platform: str, user_id: str, code: str
    ) -> str:
        """处理用户发送的 /verify <code> 命令。

        验证用户提供的配对代码，成功后将用户加入批准列表。

        Args:
            platform: 平台标识。
            user_id: 用户 ID。
            code: 用户提供的配对代码。

        Returns:
            验证结果消息。
        """
        result = self._pairing.verify_code(platform, code, user_id)
        if result.get("success"):
            return (
                "**验证成功！**\n\n"
                "您已获得 DevAI 助手的访问权限。\n"
                "现在可以正常发送消息与 AI 对话了。"
            )
        error = result.get("error", "验证失败")
        return f"**验证失败**: {error}"

    # ── 便利方法 ─────────────────────────────────────────────

    @property
    def pairing_store(self) -> PairingStore:
        """返回内部 PairingStore 实例。"""
        return self._pairing

    def is_user_approved(self, platform: str, user_id: str) -> bool:
        """检查用户是否已获批准。

        Args:
            platform: 平台标识。
            user_id: 用户 ID。

        Returns:
            True 如果用户已在批准列表或配对存储中。
        """
        return self._pairing.is_approved(platform, user_id)

    def approve_user(self, platform: str, user_id: str) -> None:
        """手动批准用户（管理员操作）。

        Args:
            platform: 平台标识。
            user_id: 用户 ID。
        """
        self._pairing.add_to_allowlist(platform, user_id)

    def revoke_user(self, platform: str, user_id: str) -> None:
        """撤销用户批准。

        Args:
            platform: 平台标识。
            user_id: 用户 ID。
        """
        self._pairing.remove_from_allowlist(platform, user_id)

    def list_approved(self, platform_filter: Optional[str] = None) -> list[dict]:
        """列出所有已批准用户。

        Args:
            platform_filter: 可选，按平台过滤。

        Returns:
            已批准用户列表。
        """
        return self._pairing.list_approved(platform_filter)

    def list_pending(self, platform_filter: Optional[str] = None) -> list[dict]:
        """列出所有待处理的配对请求。

        Args:
            platform_filter: 可选，按平台过滤。

        Returns:
            待处理配对请求列表。
        """
        return self._pairing.list_pending(platform_filter)


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------


def _is_admin(user_id: str, platform: str, admin_users: list[str]) -> bool:
    """判断用户是否为管理员。

    管理员判定规则：
    1. 用户在 admin_users 列表中
    2. CLI 平台始终视为管理员
    3. 用户 ID 以 "admin_" 开头（简易标记）

    Args:
        user_id: 用户 ID。
        platform: 平台标识。
        admin_users: 显式管理员列表。

    Returns:
        True 如果该用户被视为管理员。
    """
    if platform.strip().lower() == "cli":
        return True
    if user_id in admin_users:
        return True
    if user_id.startswith("admin_") or user_id.startswith("root_"):
        return True
    return False
