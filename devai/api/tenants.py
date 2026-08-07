"""Tenants Store — 租户注册表。

管理租户账号的持久化：租户 ID、用户 ID、密码哈希、状态。
所有租户共享单个 SQLite 数据库（``<devai_home>/auth/tenants.db``）。

与 SessionDB 相同的模式：WAL、线程锁、sqlite3.Row。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tenants (
    tenant_id     TEXT PRIMARY KEY,
    user_id       TEXT NOT NULL,
    display_name  TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'active',
    created_at    TEXT NOT NULL,
    last_login_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_tenants_status ON tenants(status);
"""


class TenantsStore:
    """租户注册表（SQLite）。

    线程安全：写入操作由内部锁保护，WAL 模式允许多个并发读取。
    """

    def __init__(self, db_path: Path) -> None:
        """打开/创建租户数据库，启用 WAL 模式。

        Args:
            db_path: SQLite 数据库文件路径。父目录不存在时自动创建。
        """
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = db_path
        self._lock = threading.Lock()

        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")

        self._init_schema()
        logger.debug("TenantsStore 已打开: %s (WAL 模式)", db_path)

    def _init_schema(self) -> None:
        """初始化表结构。"""
        with self._lock:
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

    # ── 租户 CRUD ────────────────────────────────────────────────────────────

    def create_tenant(
        self,
        tenant_id: str,
        password_hash: str,
        *,
        user_id: str,
        display_name: str = "",
    ) -> dict:
        """创建新租户。

        Args:
            tenant_id: 租户 ID（唯一）。
            password_hash: 密码哈希。
            user_id: 该租户的用户 ID（单用户/租户，通常等于 tenant_id）。
            display_name: 显示名称（可选）。

        Returns:
            创建的租户记录字典。

        Raises:
            sqlite3.IntegrityError: tenant_id 已存在。
        """
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                """INSERT INTO tenants (tenant_id, user_id, display_name, password_hash, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (tenant_id, user_id, display_name, password_hash, now),
            )
            self._conn.commit()

        logger.info("创建租户 %s (user=%s)", tenant_id, user_id)
        tenant = self.get_tenant(tenant_id)
        return tenant or {}

    def get_tenant(self, tenant_id: str) -> Optional[dict]:
        """按租户 ID 获取租户。

        Args:
            tenant_id: 租户 ID。

        Returns:
            租户记录字典，不存在时返回 None。
        """
        cur = self._conn.execute(
            "SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def tenant_exists(self, tenant_id: str) -> bool:
        """检查租户是否存在。"""
        cur = self._conn.execute(
            "SELECT 1 FROM tenants WHERE tenant_id = ?", (tenant_id,)
        )
        return cur.fetchone() is not None

    def list_tenants(self) -> list[dict]:
        """列出所有租户。"""
        cur = self._conn.execute("SELECT * FROM tenants ORDER BY created_at ASC")
        return [dict(row) for row in cur.fetchall()]

    def update_last_login(self, tenant_id: str) -> None:
        """记录租户最后登录时间。"""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                "UPDATE tenants SET last_login_at = ? WHERE tenant_id = ?",
                (now, tenant_id),
            )
            self._conn.commit()

    def set_status(self, tenant_id: str, status: str) -> bool:
        """设置租户状态（"active" / "suspended"）。

        Args:
            tenant_id: 租户 ID。
            status: 新状态。

        Returns:
            ``True`` 如果租户存在并已更新。
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tenants SET status = ? WHERE tenant_id = ?",
                (status, tenant_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ── 维护 ──────────────────────────────────────────────────────────────────

    def close(self) -> None:
        """关闭数据库连接。"""
        try:
            with self._lock:
                self._conn.commit()
                self._conn.close()
            logger.debug("TenantsStore 已关闭: %s", self._db_path)
        except Exception:
            logger.exception("关闭 TenantsStore 时出错")

    @property
    def db_path(self) -> Path:
        return self._db_path

    def __enter__(self) -> "TenantsStore":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()
