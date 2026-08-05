"""API Session Store — 多租户会话持久化层。

在 SessionDB 之上封装租户隔离的 CRUD 操作。
会话数据: SQLite + FTS5 全文本搜索（由 SessionDB 提供）。
每租户独立数据目录: ``<data_dir>/tenants/<tenant_id>/sessions.db``
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from devai.state import SessionDB
from devai.utils import get_data_dir

logger = logging.getLogger(__name__)


def _auto_title(content: str, max_len: int = 30) -> str:
    """从消息内容生成会话标题。

    折叠换行、截断到 ``max_len`` 字符，空内容回退到默认标题。
    """
    title = (content or "").strip().replace("\n", " ").replace("\r", " ")
    title = re.sub(r"\s+", " ", title)
    if len(title) > max_len:
        title = title[:max_len] + "…"
    return title or "新对话"


class APISessionStore:
    """多租户会话持久化（SQLite + FTS5）。

    每个租户拥有独立的 SQLite 数据库文件，通过 ``tenant_id`` 路由。
    确保租户间数据物理隔离。

    Usage::

        store = APISessionStore()
        conv_id = store.create_conversation("acme-corp", "user-42", title="Debug session")
        store.append_message(conv_id, "user", "Hello")
        messages = store.get_messages(conv_id)
    """

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        """初始化 APISessionStore。

        Args:
            data_dir: 数据根目录。默认为 ``<devai_home>/data``。
                      每个租户的数据存放在 ``<data_dir>/tenants/<tenant_id>/`` 下。
        """
        self._data_dir = data_dir or (get_data_dir() / "api")
        self._data_dir.mkdir(parents=True, exist_ok=True)

        # 租户数据库缓存: ``{tenant_id: SessionDB}``
        self._dbs: dict[str, SessionDB] = {}

        logger.debug("APISessionStore 已初始化: %s", self._data_dir)

    # ── 内部: 数据库路由 ─────────────────────────────────────────────────────

    def _tenant_db_path(self, tenant_id: str) -> Path:
        """返回租户的数据库文件路径。"""
        safe_tenant = self._sanitize_tenant_id(tenant_id)
        tenant_dir = self._data_dir / "tenants" / safe_tenant
        tenant_dir.mkdir(parents=True, exist_ok=True)
        return tenant_dir / "sessions.db"

    @staticmethod
    def _sanitize_tenant_id(tenant_id: str) -> str:
        """净化租户 ID，防止路径遍历攻击。

        仅允许字母、数字、连字符和下划线。
        """
        if not tenant_id:
            raise ValueError("tenant_id 不能为空")
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in tenant_id)
        return safe[:64]  # 限制长度

    def _get_db(self, tenant_id: str) -> SessionDB:
        """获取或创建租户的数据库连接。"""
        if tenant_id not in self._dbs:
            db_path = self._tenant_db_path(tenant_id)
            self._dbs[tenant_id] = SessionDB(db_path)
        return self._dbs[tenant_id]

    # ── 会话管理 ──────────────────────────────────────────────────────────────

    def create_conversation(
        self,
        tenant_id: str,
        user_id: str = "",
        title: str = "",
        model: str = "",
    ) -> str:
        """创建新会话。

        Args:
            tenant_id: 租户 ID。
            user_id: 用户 ID（可选）。
            title: 会话标题（可选，前端可随后更新）。
            model: 使用的模型名称。

        Returns:
            新会话的 ID（UUID v4 十六进制字符串）。
        """
        db = self._get_db(tenant_id)
        conv_id = uuid.uuid4().hex[:16]

        source = {
            "platform": "api",
            "chat_id": conv_id,
            "user_id": user_id,
        }

        db.create_session(
            session_id=conv_id,
            source=source,
            model=model,
        )

        if title:
            db.update_session_title(conv_id, title)

        # 存储租户 ID 到会话元数据
        db.update_metadata(conv_id, {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "api_version": "v1",
        })

        logger.info(
            "创建 API 会话 %s (tenant=%s, user=%s, title=%r)",
            conv_id, tenant_id, user_id, title,
        )
        return conv_id

    def get_conversation(self, conversation_id: str) -> Optional[dict]:
        """获取会话详情（不含消息）。

        Args:
            conversation_id: 会话 ID。

        Returns:
            会话字典，或 None。
        """
        # 遍历所有租户数据库查找（因为 conversation_id 可能来自任何租户）
        for tenant_id, db in self._dbs.items():
            conv = db.get_session(conversation_id)
            if conv is not None:
                return conv

        # 如果缓存中没有，尝试扫描数据目录
        return self._scan_for_conversation(conversation_id)

    def _scan_for_conversation(self, conversation_id: str) -> Optional[dict]:
        """在所有租户数据库中查找会话（用于冷启动场景）。"""
        tenants_dir = self._data_dir / "tenants"
        if not tenants_dir.is_dir():
            return None

        for tenant_dir in tenants_dir.iterdir():
            if not tenant_dir.is_dir():
                continue
            db_path = tenant_dir / "sessions.db"
            if not db_path.is_file():
                continue
            try:
                tenant_id = tenant_dir.name
                db = self._get_db(tenant_id)
                conv = db.get_session(conversation_id)
                if conv is not None:
                    return conv
            except Exception:
                logger.debug("扫描租户数据库失败: %s", db_path, exc_info=True)

        return None

    def list_conversations(
        self,
        tenant_id: str,
        limit: int = 50,
        user_id: str = "",
    ) -> list[dict]:
        """列出指定租户的会话。

        Args:
            tenant_id: 租户 ID。
            limit: 最大返回数。
            user_id: 用户 ID（可选）。指定后只返回该用户的会话，
                避免同一租户下的多用户互相看到对方的会话。

        Returns:
            会话字典列表，按 started_at 降序。
        """
        db = self._get_db(tenant_id)
        return db.list_sessions(
            limit=limit,
            user_id=user_id or None,
            exclude_ended=True,  # 前端列表不显示已删除/结束的会话
        )

    def delete_conversation(self, conversation_id: str) -> bool:
        """彻底删除会话及其所有消息（物理删除）。

        Args:
            conversation_id: 会话 ID。

        Returns:
            ``True`` 如果会话存在并被删除。
        """
        conv = self.get_conversation(conversation_id)
        if conv is None:
            return False

        tenant_id = self._extract_tenant_from_conv(conv)
        if not tenant_id:
            return False

        db = self._get_db(tenant_id)
        deleted = db.delete_session(conversation_id)
        if deleted:
            logger.info("已彻底删除会话 %s (tenant=%s)", conversation_id, tenant_id)
        return deleted

    def update_title(self, conversation_id: str, title: str) -> bool:
        """更新会话标题。

        Args:
            conversation_id: 会话 ID。
            title: 新标题。

        Returns:
            ``True`` 如果更新成功。
        """
        conv = self.get_conversation(conversation_id)
        if conv is None:
            return False

        tenant_id = self._extract_tenant_from_conv(conv)
        if not tenant_id:
            return False

        db = self._get_db(tenant_id)
        db.update_session_title(conversation_id, title)
        return True

    # ── 消息管理 ──────────────────────────────────────────────────────────────

    def append_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        metadata: Optional[dict] = None,
    ) -> Optional[int]:
        """向会话追加一条消息。

        Args:
            conversation_id: 会话 ID。
            role: 角色（"user", "assistant", "system", "tool"）。
            content: 消息文本内容。
            metadata: 可选元数据。

        Returns:
            新消息的整数 ID，会话不存在时返回 None。
        """
        conv = self.get_conversation(conversation_id)
        if conv is None:
            logger.warning("append_message: 会话 %s 不存在", conversation_id)
            return None

        tenant_id = self._extract_tenant_from_conv(conv)
        db = self._get_db(tenant_id)
        msg_id = db.append_message(conversation_id, role, content, metadata=metadata)

        # 自动标题：首条用户消息写入且会话尚无标题时，用消息内容生成
        if msg_id is not None and role == "user" and not (conv.get("title") or "").strip():
            db.update_session_title(conversation_id, _auto_title(content))
            logger.info("自动生成会话标题: %s → %r", conversation_id, _auto_title(content)[:20])

        return msg_id

    def get_messages(
        self,
        conversation_id: str,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[dict]:
        """获取会话的消息列表。

        Args:
            conversation_id: 会话 ID。
            limit: 最大返回数。None 表示不限制。
            offset: 跳过的消息数。

        Returns:
            消息字典列表，按创建时间升序。
        """
        conv = self.get_conversation(conversation_id)
        if conv is None:
            return []

        tenant_id = self._extract_tenant_from_conv(conv)
        db = self._get_db(tenant_id)
        return db.get_messages(conversation_id, limit=limit, offset=offset)

    # ── 搜索 ──────────────────────────────────────────────────────────────────

    def search_conversations(
        self,
        tenant_id: str,
        query: str,
        limit: int = 20,
    ) -> list[dict]:
        """全文搜索指定租户的会话。

        Args:
            tenant_id: 租户 ID。
            query: 搜索关键词。
            limit: 最大返回数。

        Returns:
            匹配的会话字典列表。
        """
        db = self._get_db(tenant_id)
        return db.search_sessions(query, limit=limit)

    def search_messages(
        self,
        tenant_id: str,
        query: str,
        conversation_id: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict]:
        """全文搜索指定租户的消息。

        Args:
            tenant_id: 租户 ID。
            query: 搜索关键词。
            conversation_id: 可选，限定在指定会话中搜索。
            limit: 最大返回数。

        Returns:
            匹配的消息字典列表。
        """
        db = self._get_db(tenant_id)
        return db.search_messages(query, session_id=conversation_id, limit=limit)

    # ── Token 统计 ────────────────────────────────────────────────────────────

    def update_tokens(
        self,
        conversation_id: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        """累加会话的 token 使用统计。

        Args:
            conversation_id: 会话 ID。
            input_tokens: 新增输入 token 数。
            output_tokens: 新增输出 token 数。
        """
        conv = self.get_conversation(conversation_id)
        if conv is None:
            return

        tenant_id = self._extract_tenant_from_conv(conv)
        db = self._get_db(tenant_id)
        db.update_tokens(conversation_id, input_tokens=input_tokens, output_tokens=output_tokens)

    # ── 统计 ──────────────────────────────────────────────────────────────────

    def get_tenant_stats(self, tenant_id: str, days: int = 30) -> dict:
        """获取租户的使用统计。

        Args:
            tenant_id: 租户 ID。
            days: 统计天数范围。

        Returns:
            统计字典（与 SessionDB.get_stats 相同结构）。
        """
        db = self._get_db(tenant_id)
        return db.get_stats(days=days)

    # ── 维护 ──────────────────────────────────────────────────────────────────

    def close_tenant(self, tenant_id: str) -> None:
        """关闭指定租户的数据库连接。

        Args:
            tenant_id: 租户 ID。
        """
        if tenant_id in self._dbs:
            try:
                self._dbs[tenant_id].close()
            except Exception:
                logger.exception("关闭租户 %s 数据库时出错", tenant_id)
            finally:
                del self._dbs[tenant_id]

    def close_all(self) -> None:
        """关闭所有租户数据库连接。"""
        for tenant_id in list(self._dbs.keys()):
            self.close_tenant(tenant_id)
        logger.info("APISessionStore 已完全关闭")

    # ── 内部辅助 ──────────────────────────────────────────────────────────────

    @staticmethod
    def _extract_tenant_from_conv(conv: dict) -> str:
        """从会话记录中提取租户 ID。

        优先查看 metadata.tenant_id，然后回退到 source_platform + source_user_id 推断。
        """
        import json

        # 从 metadata 中获取
        metadata_raw = conv.get("metadata", "{}")
        if isinstance(metadata_raw, str):
            try:
                metadata = json.loads(metadata_raw)
            except (json.JSONDecodeError, TypeError):
                metadata = {}
        else:
            metadata = metadata_raw or {}

        tenant_id = metadata.get("tenant_id", "")
        if tenant_id:
            return tenant_id

        # 回退：从 source_user_id 中提取（如果包含 @ 分隔符）
        source_user = str(conv.get("source_user_id", ""))
        if "@" in source_user:
            return source_user.split("@", 1)[1]

        # 最后回退：使用 source_platform + source_chat_id 的组合前缀
        # 这不是完美的解决方案，但能保证在大多数情况下工作
        return str(conv.get("source_platform", "api"))

    def __enter__(self) -> "APISessionStore":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close_all()
