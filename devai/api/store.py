"""API Session Store — 多租户会话持久化层。

在 SessionDB 之上封装租户隔离的 CRUD 操作。
会话数据: SQLite + FTS5 全文本搜索（由 SessionDB 提供）。
每租户独立数据目录: ``<data_dir>/tenants/<tenant_id>/sessions.db``
"""

from __future__ import annotations

import json
import logging
import re
import threading
import uuid
from collections import OrderedDict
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

        # conv_id → tenant_id LRU 缓存：避免 get_conversation 遍历全部租户
        # DB（每请求 O(#租户) + 冷启动全盘扫描，历史性能命门）
        self._conv_tenant: "OrderedDict[str, str]" = OrderedDict()
        self._conv_tenant_max = 2000
        self._conv_lock = threading.Lock()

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

    def get_tenant_stats(self, tenant_id: str, days: int = 30) -> dict:
        """返回指定租户的用量统计（包装 SessionDB.get_stats）。

        供 stats 路由使用，避免外部直接触碰私有 ``_get_db``。
        """
        return self._get_db(tenant_id).get_stats(days=days)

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
        # 预填充 conv→tenant 缓存，避免创建后首次访问触发全租户扫描
        self._remember_tenant(conv_id, tenant_id)
        return conv_id

    def get_conversation(self, conversation_id: str) -> Optional[dict]:
        """获取会话详情（不含消息）。

        Args:
            conversation_id: 会话 ID。

        Returns:
            会话字典，或 None。

        性能：通过 conv_id → tenant_id 缓存定位租户，只查该租户的 DB，
        避免遍历全部租户数据库（每请求 O(#租户) + 冷启动全盘扫描）。
        """
        tenant_id = self._get_conversation_tenant(conversation_id)
        if tenant_id is None:
            return None
        return self._get_db(tenant_id).get_session(conversation_id)

    # ── conv_id → tenant_id 索引缓存 ──────────────────────────────────────────

    def _get_conversation_tenant(self, conversation_id: str) -> Optional[str]:
        """定位会话所属租户（缓存优先，miss 才扫描）。"""
        with self._conv_lock:
            t = self._conv_tenant.get(conversation_id)
            if t is not None:
                # LRU 刷新
                self._conv_tenant.move_to_end(conversation_id)
                return t

        t = self._scan_for_conversation_tenant(conversation_id)
        if t is not None:
            self._remember_tenant(conversation_id, t)
        return t

    def _remember_tenant(self, conversation_id: str, tenant_id: str) -> None:
        """写入缓存（LRU，超上限淘汰最旧）。"""
        with self._conv_lock:
            self._conv_tenant[conversation_id] = tenant_id
            self._conv_tenant.move_to_end(conversation_id)
            while len(self._conv_tenant) > self._conv_tenant_max:
                self._conv_tenant.popitem(last=False)

    def _forget_tenant(self, conversation_id: str) -> None:
        """删除会话时移除缓存条目。"""
        with self._conv_lock:
            self._conv_tenant.pop(conversation_id, None)

    def _scan_for_conversation_tenant(self, conversation_id: str) -> Optional[str]:
        """在所有租户数据库中查找会话所属租户（冷启动 / 缓存 miss 场景）。"""
        # 先查已打开的租户 DB（命中率高）
        for tenant_id, db in self._dbs.items():
            if db.get_session(conversation_id) is not None:
                return tenant_id

        # 再扫描磁盘目录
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
                if db.get_session(conversation_id) is not None:
                    return tenant_id
            except Exception:
                logger.debug("扫描租户数据库失败: %s", db_path, exc_info=True)
        return None

    # 兼容旧调用（旧代码可能直接调用 _scan_for_conversation）
    def _scan_for_conversation(self, conversation_id: str) -> Optional[dict]:
        tenant_id = self._scan_for_conversation_tenant(conversation_id)
        return self._get_db(tenant_id).get_session(conversation_id) if tenant_id else None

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
            self._forget_tenant(conversation_id)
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

    def update_pinned(self, conversation_id: str, pinned: bool) -> bool:
        """设置会话星标（存 ``metadata.pinned``）。

        Args:
            conversation_id: 会话 ID。
            pinned: 是否置顶。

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
        db.update_metadata(conversation_id, {"pinned": bool(pinned)})
        return True

    def is_pinned(self, conversation: dict) -> bool:
        """判断会话是否已星标（解析 metadata.pinned）。"""
        raw = conversation.get("metadata")
        if not raw:
            return False
        try:
            meta = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except (ValueError, TypeError):
            return False
        return bool(meta.get("pinned", False))

    def get_approval_mode(self, conversation: dict) -> Optional[str]:
        """读取会话的审批模式（metadata.approval_mode），未设置返回 None。

        Args:
            conversation: get_conversation() 返回的会话字典。

        Returns:
            模式名（如 "strict"），会话未显式设置时返回 None。
        """
        raw = conversation.get("metadata")
        if not raw:
            return None
        try:
            meta = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except (ValueError, TypeError):
            return None
        return meta.get("approval_mode")

    def set_approval_mode(self, conversation_id: str, mode: str) -> bool:
        """持久化会话审批模式（写入 metadata.approval_mode）。

        Args:
            conversation_id: 会话 ID。
            mode: 审批模式（auto / standard / strict / readonly）。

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
        db.update_metadata(conversation_id, {"approval_mode": mode})
        return True

    def get_conversation_workspace_dir(self, conversation: dict) -> Optional[str]:
        """读取会话的工作目录（metadata.workspace_dir），未设置返回 None。

        Claude Code 式"工作文件夹"：会话内 agent 的读写/bash 默认目录。
        """
        raw = conversation.get("metadata")
        if not raw:
            return None
        try:
            meta = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except (ValueError, TypeError):
            return None
        return meta.get("workspace_dir")

    def set_conversation_workspace_dir(self, conversation_id: str, path: str) -> bool:
        """持久化会话工作目录（写入 metadata.workspace_dir）。

        Args:
            conversation_id: 会话 ID。
            path: 工作目录绝对路径。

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
        db.update_metadata(conversation_id, {"workspace_dir": path})
        return True

    def get_conversation_model(self, conversation: dict) -> str:
        """读取会话的模型（metadata.model，未设置返回会话自带 model 字段）。"""
        raw = conversation.get("metadata")
        meta = {}
        if raw:
            try:
                meta = json.loads(raw) if isinstance(raw, str) else dict(raw)
            except (ValueError, TypeError):
                meta = {}
        model = meta.get("model") or ""
        if not model:
            model = conversation.get("model") or ""
        return model

    def set_conversation_model(self, conversation_id: str, model: str) -> bool:
        """持久化会话模型（写入 metadata.model，供下次聊天记忆）。"""
        conv = self.get_conversation(conversation_id)
        if conv is None:
            return False
        tenant_id = self._extract_tenant_from_conv(conv)
        if not tenant_id:
            return False
        db = self._get_db(tenant_id)
        db.update_metadata(conversation_id, {"model": model})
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

    def get_first_user_message(self, conversation_id: str, max_chars: int = 60) -> str:
        """返回会话首条用户消息（用于列表预览）。无则返回空串。"""
        messages = self.get_messages(conversation_id, limit=20)
        for m in messages:
            role = str(m.get("role", ""))
            content = str(m.get("content") or "")
            if role == "user" and content.strip():
                text = content.strip().replace("\n", " ")
                return text[:max_chars] + ("…" if len(text) > max_chars else "")
        return ""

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
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> None:
        """累加会话的 token 使用统计。

        Args:
            conversation_id: 会话 ID。
            input_tokens: 新增输入 token 数（DeepSeek prompt_tokens，含缓存命中部分）。
            output_tokens: 新增输出 token 数。
            cache_read_tokens: 前缀缓存命中 token 数（DeepSeek prompt_cache_hit_tokens）。
            cache_write_tokens: 前缀缓存未命中 token 数（DeepSeek prompt_cache_miss_tokens）。
        """
        conv = self.get_conversation(conversation_id)
        if conv is None:
            return

        tenant_id = self._extract_tenant_from_conv(conv)
        db = self._get_db(tenant_id)
        db.update_tokens(
            conversation_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
        )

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
