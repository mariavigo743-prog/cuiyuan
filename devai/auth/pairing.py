"""配对认证系统。

基于代码的 DM 授权流程（参考 Hermes gateway/pairing.py）：
  - 8 字符代码（32 字符无歧义字母表）
  - SHA-256 加盐哈希存储
  - 1 小时过期，5 次尝试后锁定
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from devai.utils import load_json, save_json

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 无歧义字母表 — 无 0/O/1/I/l
PAIRING_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
CODE_TTL_SECONDS = 3600  # 1 hour
MAX_PENDING_CODES = 3
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 3600  # 1 hour
MIN_REQUEST_INTERVAL = 600  # 10 minutes between code requests per user

# 文件名
_PENDING_FILE = "pending.json"
_APPROVED_FILE = "approved.json"


def _now_ts() -> float:
    """当前 Unix 时间戳（UTC）。"""
    return datetime.now(timezone.utc).timestamp()


def _now_iso() -> str:
    """当前 ISO 8601 时间字符串（UTC）。"""
    return datetime.now(timezone.utc).isoformat()


def _hash_code(code: str, salt: str) -> str:
    """对代码进行加盐 SHA-256 哈希。

    Args:
        code: 明文配对代码。
        salt: Base64 编码的盐值。

    Returns:
        十六进制哈希字符串。
    """
    return hashlib.sha256(f"{salt}:{code}".encode("utf-8")).hexdigest()


def _generate_salt() -> str:
    """生成随机盐值（Base64 编码，16 字节随机数据）。"""
    return secrets.token_hex(16)


# ---------------------------------------------------------------------------
# PairingStore
# ---------------------------------------------------------------------------


class PairingStore:
    """管理基于代码的 DM 授权流程。

    安全特性：
    - 代码以加盐 SHA-256 哈希存储，不以明文保存
    - 使用 ``secrets.compare_digest()`` 进行防时序攻击比较
    - 1 小时过期，5 次失败后锁定 1 小时
    - 每用户每 10 分钟最多请求 3 个未过期代码

    线程安全：所有公共方法由内部锁保护。
    """

    def __init__(self, pairing_dir: Path) -> None:
        """初始化 PairingStore。

        Args:
            pairing_dir: 存储配对数据的目录路径。
        """
        self._pairing_dir = Path(pairing_dir)
        self._pairing_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

        self._pending_path = self._pairing_dir / _PENDING_FILE
        self._approved_path = self._pairing_dir / _APPROVED_FILE

        logger.debug("PairingStore 已初始化: %s", self._pairing_dir)

    # ── 内部读写 ──

    def _load_pending(self) -> dict[str, list[dict]]:
        """加载待处理配对请求。

        Returns:
            ``{platform: [entry, ...]}`` 格式的字典。
        """
        data = load_json(self._pending_path, default={})
        if not isinstance(data, dict):
            return {}
        return data

    def _save_pending(self, data: dict[str, list[dict]]) -> None:
        """保存待处理配对请求。"""
        save_json(self._pending_path, data)

    def _load_approved(self) -> dict[str, list[dict]]:
        """加载已批准用户列表。

        Returns:
            ``{platform: [entry, ...]}`` 格式的字典。
        """
        data = load_json(self._approved_path, default={})
        if not isinstance(data, dict):
            return {}
        return data

    def _save_approved(self, data: dict[str, list[dict]]) -> None:
        """保存已批准用户列表。"""
        save_json(self._approved_path, data)

    # ── 清理过期条目 ──

    def _cleanup_expired(self, data: dict[str, list[dict]]) -> dict[str, list[dict]]:
        """移除所有过期的待处理条目和超过锁定期的条目。

        Args:
            data: 待处理数据字典。

        Returns:
            清理后的数据字典。
        """
        now = _now_ts()
        cleaned: dict[str, list[dict]] = {}
        for platform, entries in data.items():
            kept: list[dict] = []
            for entry in entries:
                expires_at = entry.get("expires_at", 0)
                # 如果被锁定（failed_attempts >= MAX），检查锁定期
                if entry.get("failed_attempts", 0) >= MAX_FAILED_ATTEMPTS:
                    locked_at = entry.get("last_attempt_at", entry.get("created_at", 0))
                    if now - locked_at < LOCKOUT_SECONDS:
                        kept.append(entry)
                        continue
                    # 锁定期已过，丢弃
                    continue
                # 正常过期检查
                if now < expires_at:
                    kept.append(entry)
            if kept:
                cleaned[platform] = kept
        return cleaned

    # ── 公共 API ──

    def generate_code(self, platform: str, user_id: str) -> dict:
        """为用户生成配对代码。

        限制：
        - 同一用户 10 分钟内最多请求 MIN_REQUEST_INTERVAL 秒一次
        - 同一用户最多同时有 MAX_PENDING_CODES 个未过期代码
        - 已批准用户无需再次生成

        Args:
            platform: 平台标识（如 ``"wecom"``, ``"feishu"``, ``"cli"``）。
            user_id: 平台上的用户 ID。

        Returns:
            ``{"success": true, "code": "ABCD1234", "expires_at": "..."}`` 或
            ``{"success": false, "error": "..."}``。
        """
        with self._lock:
            # 检查是否已批准
            if self.is_approved(platform, user_id):
                return {"success": False, "error": "用户已获批准，无需再次配对"}

            pending = self._cleanup_expired(self._load_pending())
            platform_entries = pending.get(platform, [])

            now = _now_ts()

            # 频率限制：10 分钟内只能请求一次
            user_entries = [e for e in platform_entries if e["user_id"] == user_id]
            if user_entries:
                latest = max(e.get("created_at", 0) for e in user_entries)
                elapsed = now - latest
                if elapsed < MIN_REQUEST_INTERVAL:
                    wait_seconds = int(MIN_REQUEST_INTERVAL - elapsed)
                    return {
                        "success": False,
                        "error": f"请求过于频繁，请在 {wait_seconds} 秒后重试",
                    }

            # 数量限制：最多 MAX_PENDING_CODES 个未过期代码
            user_pending = [
                e for e in platform_entries
                if e["user_id"] == user_id and not (e.get("failed_attempts", 0) >= MAX_FAILED_ATTEMPTS)
            ]
            if len(user_pending) >= MAX_PENDING_CODES:
                return {
                    "success": False,
                    "error": f"已有 {MAX_PENDING_CODES} 个未使用代码，请等待过期或使用已有代码",
                }

            # 生成代码
            code = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(CODE_LENGTH))
            salt = _generate_salt()
            code_hash = _hash_code(code, salt)
            expires_at = now + CODE_TTL_SECONDS

            entry: dict[str, Any] = {
                "platform": platform,
                "user_id": user_id,
                "code_hash": code_hash,
                "salt": salt,
                "expires_at": expires_at,
                "failed_attempts": 0,
                "created_at": now,
                "last_attempt_at": None,
            }

            if platform not in pending:
                pending[platform] = []
            pending[platform].append(entry)
            self._save_pending(pending)

            expires_iso = datetime.fromtimestamp(expires_at, tz=timezone.utc).isoformat()
            logger.info("生成配对代码: platform=%s user=%s expires=%s", platform, user_id, expires_iso)

            return {
                "success": True,
                "code": code,
                "expires_at": expires_iso,
            }

    def verify_code(self, platform: str, code: str, user_id: str) -> dict:
        """验证用户提供的配对代码。

        使用 ``secrets.compare_digest()`` 进行防时序攻击的哈希比较。
        失败次数达到 MAX_FAILED_ATTEMPTS 后锁定 LOCKOUT_SECONDS 秒。

        Args:
            platform: 平台标识。
            code: 用户提供的配对代码。
            user_id: 平台上的用户 ID。

        Returns:
            ``{"success": true}`` 或 ``{"success": false, "error": "..."}``。
        """
        code = code.strip().upper()

        with self._lock:
            pending = self._cleanup_expired(self._load_pending())
            platform_entries = pending.get(platform, [])

            # 找到匹配的用户条目
            matched_entry: Optional[dict] = None
            for entry in platform_entries:
                if entry["user_id"] == user_id:
                    matched_entry = entry
                    break

            if matched_entry is None:
                logger.warning("验证配对代码: 未找到 platform=%s user=%s 的待处理请求", platform, user_id)
                return {"success": False, "error": "未找到待处理的配对请求，请先生成配对代码"}

            # 检查是否被锁定
            if matched_entry.get("failed_attempts", 0) >= MAX_FAILED_ATTEMPTS:
                locked_at = matched_entry.get("last_attempt_at", matched_entry.get("created_at", 0))
                remaining = int(LOCKOUT_SECONDS - (_now_ts() - locked_at))
                if remaining > 0:
                    return {
                        "success": False,
                        "error": f"已锁定，请在 {remaining} 秒后重试",
                    }

            # 防时序攻击比较
            expected_hash = _hash_code(code, matched_entry["salt"])
            stored_hash = matched_entry["code_hash"]

            if secrets.compare_digest(expected_hash, stored_hash):
                # 验证成功 → 加入批准列表，移除待处理条目
                self._add_to_allowlist(platform, user_id)

                # 从待处理列表中移除
                platform_entries = [e for e in platform_entries if e["user_id"] != user_id]
                if platform_entries:
                    pending[platform] = platform_entries
                else:
                    pending.pop(platform, None)
                self._save_pending(pending)

                logger.info("配对代码验证成功: platform=%s user=%s", platform, user_id)
                return {"success": True}
            else:
                # 验证失败 → 递增失败计数
                matched_entry["failed_attempts"] = matched_entry.get("failed_attempts", 0) + 1
                matched_entry["last_attempt_at"] = _now_ts()

                for i, entry in enumerate(platform_entries):
                    if entry["user_id"] == user_id:
                        platform_entries[i] = matched_entry
                        break
                pending[platform] = platform_entries
                self._save_pending(pending)

                remaining_attempts = MAX_FAILED_ATTEMPTS - matched_entry["failed_attempts"]
                if remaining_attempts <= 0:
                    logger.warning("配对代码验证: platform=%s user=%s 已达最大失败次数，已锁定", platform, user_id)
                    return {
                        "success": False,
                        "error": f"验证失败，已达到最大尝试次数 ({MAX_FAILED_ATTEMPTS})，已锁定 {LOCKOUT_SECONDS} 秒",
                    }

                logger.warning(
                    "配对代码验证失败: platform=%s user=%s (剩余尝试次数: %d)",
                    platform, user_id, remaining_attempts,
                )
                return {
                    "success": False,
                    "error": f"代码错误，剩余尝试次数: {remaining_attempts}",
                }

    def is_approved(self, platform: str, user_id: str) -> bool:
        """检查用户是否已获批准。

        Args:
            platform: 平台标识。
            user_id: 平台上的用户 ID。

        Returns:
            ``True`` 如果用户已在批准列表中。
        """
        approved = self._load_approved()
        platform_entries = approved.get(platform, [])
        return any(e["user_id"] == user_id for e in platform_entries)

    def _add_to_allowlist(self, platform: str, user_id: str) -> None:
        """将用户添加到允许列表（内部方法，调用方需持有锁）。"""
        approved = self._load_approved()
        if platform not in approved:
            approved[platform] = []

        # 避免重复
        if not any(e["user_id"] == user_id for e in approved[platform]):
            approved[platform].append({
                "platform": platform,
                "user_id": user_id,
                "approved_at": _now_iso(),
                "approved_by": "code",
            })
            self._save_approved(approved)

    def add_to_allowlist(self, platform: str, user_id: str) -> None:
        """将用户添加到允许列表（手动批准）。

        Args:
            platform: 平台标识。
            user_id: 平台上的用户 ID。
        """
        with self._lock:
            self._add_to_allowlist(platform, user_id)
        logger.info("手动批准用户: platform=%s user=%s", platform, user_id)

    def remove_from_allowlist(self, platform: str, user_id: str) -> None:
        """从允许列表中移除用户。

        Args:
            platform: 平台标识。
            user_id: 平台上的用户 ID。
        """
        with self._lock:
            approved = self._load_approved()
            if platform in approved:
                approved[platform] = [
                    e for e in approved[platform] if e["user_id"] != user_id
                ]
                if not approved[platform]:
                    approved.pop(platform, None)
                self._save_approved(approved)
        logger.info("已撤销批准: platform=%s user=%s", platform, user_id)

    def list_pending(self, platform: Optional[str] = None) -> list[dict]:
        """列出所有待处理的配对请求。

        Args:
            platform: 可选，限定在指定平台。

        Returns:
            待处理条目列表（不含哈希和盐值等敏感字段）。
        """
        with self._lock:
            pending = self._cleanup_expired(self._load_pending())
            self._save_pending(pending)

        result: list[dict] = []
        for plat, entries in pending.items():
            if platform and plat != platform:
                continue
            for entry in entries:
                result.append({
                    "platform": entry["platform"],
                    "user_id": entry["user_id"],
                    "expires_at": datetime.fromtimestamp(
                        entry["expires_at"], tz=timezone.utc
                    ).isoformat(),
                    "failed_attempts": entry.get("failed_attempts", 0),
                    "created_at": datetime.fromtimestamp(
                        entry["created_at"], tz=timezone.utc
                    ).isoformat(),
                })
        return result

    def list_approved(self, platform: Optional[str] = None) -> list[dict]:
        """列出所有已批准的用户。

        Args:
            platform: 可选，限定在指定平台。

        Returns:
            已批准用户列表。
        """
        approved = self._load_approved()
        result: list[dict] = []
        for plat, entries in approved.items():
            if platform and plat != platform:
                continue
            result.extend(entries)
        return result

    @property
    def pairing_dir(self) -> Path:
        """返回配对数据目录路径。"""
        return self._pairing_dir
