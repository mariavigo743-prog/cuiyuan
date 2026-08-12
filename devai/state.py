"""SQLite 状态存储 — 会话持久化 + FTS5 全文搜索。

参考 Hermes hermes_state.py 的设计：
  - WAL 模式 (并发读 + 单写入者)
  - FTS5 虚拟表 (全文本搜索所有会话消息)
  - 会话来源标记 (cli, wecom, feishu, ...)
  - 压缩触发的会话链 (parent_session_id)
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# SQL 模式定义
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    parent_session_id TEXT,
    title TEXT,
    source_platform TEXT DEFAULT 'cli',
    source_chat_id TEXT,
    source_user_id TEXT,
    model TEXT,
    provider TEXT,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_write_tokens INTEGER DEFAULT 0,
    started_at TEXT,
    ended_at TEXT,
    end_reason TEXT,
    model_config TEXT DEFAULT '{}',
    metadata TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    tool_calls TEXT,
    tool_call_id TEXT,
    created_at TEXT,
    metadata TEXT DEFAULT '{}',
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content,
    content_rowid='id',
    content='messages'
);

-- 触发器：保持 FTS5 索引与 messages 表同步
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;

CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content) VALUES ('delete', old.id, old.content);
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
"""

# 可观测性追踪：一次任务执行 = 一条 trace（LLM/工具/RAG 调用 = span 树）
# 单独字符串，供存量 DB 幂等迁移（_SCHEMA_SQL 只对新 DB 生效）。
_TRACE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS traces (
    trace_id TEXT PRIMARY KEY,
    tenant_id TEXT,
    conversation_id TEXT,
    user_message TEXT,
    platform TEXT,
    model TEXT,
    started_at TEXT,
    ended_at TEXT,
    duration_ms INTEGER,
    status TEXT,
    error TEXT,
    total_input INTEGER DEFAULT 0,
    total_output INTEGER DEFAULT 0,
    cache_read INTEGER DEFAULT 0,
    est_cost REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS trace_spans (
    span_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    parent_span_id TEXT,
    kind TEXT,
    name TEXT,
    input TEXT,
    output TEXT,
    started_at TEXT,
    ended_at TEXT,
    duration_ms INTEGER,
    status TEXT,
    error TEXT,
    tokens_in INTEGER DEFAULT 0,
    tokens_out INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_traces_started_at ON traces(started_at);
CREATE INDEX IF NOT EXISTS idx_traces_conversation ON traces(conversation_id);
CREATE INDEX IF NOT EXISTS idx_spans_trace ON trace_spans(trace_id);
"""

# 索引
_INDEXES_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_messages_session_id ON messages(session_id);",
    "CREATE INDEX IF NOT EXISTS idx_messages_created_at ON messages(created_at);",
    "CREATE INDEX IF NOT EXISTS idx_sessions_started_at ON sessions(started_at);",
    "CREATE INDEX IF NOT EXISTS idx_sessions_source_platform ON sessions(source_platform);",
]

# 安全搜索时使用的 FTS5 标记字符转义
_FTS5_SPECIAL_CHARS = set('*"+-(){}[]^~:\\')

# 中文 CJK 范围（含扩展区）
_CJK_RE = re.compile(r"[一-鿿㐀-䶿]")


def _chinese_bigrams(text: str) -> list[str]:
    """对中文连续片段生成重叠二元组 + 单字。

    FTS5 默认 unicode61 分词器把中文拆成单字，查询"会话搜索"会退化为
    单字 OR，噪音极大。这里生成重叠二元组（会话/话搜/搜索）参与匹配，
    FTS5 单字索引下二元组 token 由两个单字组成，能显著提升命中相关性。
    """
    tokens: list[str] = []
    # 提取连续中文片段（可能夹杂英文/数字，分片处理）
    for chunk in re.findall(r"[一-鿿㐀-䶿]+", text):
        if len(chunk) == 1:
            tokens.append(chunk)
            continue
        # 二元组 + 首尾单字（覆盖单字搜索）
        tokens.extend(chunk[i] + chunk[i + 1] for i in range(len(chunk) - 1))
        tokens.append(chunk[0])
        tokens.append(chunk[-1])
    return tokens


def _escape_fts5_query(query: str) -> str:
    """转义 FTS5 特殊字符，避免语法错误，并优化中文搜索。

    中文查询会被拆成重叠二元组 + 单字，用 OR 组合成一个词组，
    显著提升中文搜索命中质量（默认 unicode61 单字索引下，
    "会话搜索" 单字 OR 会匹配到任意含其中一个字的消息，二元组更精准）。
    """
    # 中文部分：生成二元组词组
    if _CJK_RE.search(query):
        cjk_bigrams = _chinese_bigrams(query)
        if cjk_bigrams:
            # 每个 token 只做转义（不再递归中文分支，避免无限递归）
            parts = [_escape_fts5_simple(t) for t in cjk_bigrams]
            return " OR ".join(parts)

    return _escape_fts5_simple(query)


def _escape_fts5_simple(query: str) -> str:
    """仅转义 FTS5 特殊字符，不做中文分词（供内部调用）。"""
    result: list[str] = []
    in_quote = False
    for ch in query:
        if ch == '"':
            in_quote = not in_quote
            result.append(ch)
        elif ch in _FTS5_SPECIAL_CHARS and not in_quote:
            result.append("\\" + ch)
        else:
            result.append(ch)
    return "".join(result)


def _reorder_by_exact(query: str, rows: list[dict]) -> list[dict]:
    """把包含完整查询串的消息排到前面（中文搜索精度优化）。

    FTS5 二元组 OR 召回后，含完整短语的消息最相关。这里稳定排序：
    完整包含的排前，其余按原 rank 顺序。
    """
    q = query.strip()
    exact = [r for r in rows if q in (r.get("content") or "")]
    rest = [r for r in rows if q not in (r.get("content") or "")]
    return exact + rest


# ---------------------------------------------------------------------------
# SessionDB
# ---------------------------------------------------------------------------


class SessionDB:
    """SQLite 会话数据库，含 FTS5 全文搜索。

    线程安全：写入操作由内部锁保护，WAL 模式允许多个并发读取。
    """

    def __init__(self, db_path: Path) -> None:
        """打开/创建数据库，启用 WAL 模式。

        Args:
            db_path: SQLite 数据库文件路径。父目录不存在时自动创建。
        """
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = db_path
        # RLock（可重入）：读方法也持锁，防止并发读写竞态；
        # RLock 允许写方法内嵌套调用读方法不死锁
        self._lock = threading.RLock()

        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")

        # 检查 FTS5 支持
        try:
            self._conn.execute("SELECT fts5(?);", ("test",))
        except sqlite3.OperationalError:
            logger.warning("SQLite 编译时未启用 FTS5 扩展；全文搜索功能不可用")

        self._init_schema()
        logger.debug("SessionDB 已打开: %s (WAL 模式)", db_path)

    def _init_schema(self) -> None:
        """初始化数据库表结构、索引和触发器。"""
        with self._lock:
            self._conn.executescript(_SCHEMA_SQL)
            # 可观测性追踪表（幂等：存量 DB 也补建）
            self._conn.executescript(_TRACE_SCHEMA_SQL)
            for idx_sql in _INDEXES_SQL:
                self._conn.execute(idx_sql)
            # 填充已有的消息到 FTS 索引（若表已存在且有数据，确保首次建立索引）
            try:
                row = self._conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()
                if row and row[0] == 0:
                    msg_count = self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()
                    if msg_count and msg_count[0] > 0:
                        self._conn.execute(
                            "INSERT INTO messages_fts(rowid, content) SELECT id, content FROM messages"
                        )
            except sqlite3.OperationalError:
                pass
            self._conn.commit()

    # ── 会话管理 ──

    def create_session(
        self,
        session_id: str,
        source: Optional[dict] = None,
        model: str = "",
        provider: str = "",
    ) -> dict:
        """创建新会话。

        Args:
            session_id: 唯一会话标识符。
            source: 来源信息字典，可包含 platform, chat_id, user_id。
            model: 使用的模型名称。
            provider: LLM provider 名称。

        Returns:
            创建的会话记录字典。
        """
        if source is None:
            source = {}

        now = datetime.now(timezone.utc).isoformat()
        platform = source.get("platform", "cli")
        chat_id = source.get("chat_id", "")
        user_id = source.get("user_id", "")

        with self._lock:
            self._conn.execute(
                """INSERT INTO sessions (id, source_platform, source_chat_id, source_user_id,
                   model, provider, started_at, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, '{}')""",
                (session_id, platform, str(chat_id), str(user_id), model, provider, now),
            )
            self._conn.commit()

        logger.info("创建会话 %s (platform=%s, model=%s)", session_id, platform, model)
        return self.get_session(session_id) or {}

    def get_session(self, session_id: str) -> Optional[dict]:
        """按 ID 获取会话。

        Args:
            session_id: 会话 ID。

        Returns:
            会话记录字典，不存在时返回 None。
        """
        with self._lock:
            cur = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return dict(row)

    def list_sessions(
        self,
        limit: int = 50,
        source_filter: Optional[str] = None,
        user_id: Optional[str] = None,
        exclude_ended: bool = False,
    ) -> list[dict]:
        """列出最近的会话。

        Args:
            limit: 返回的最大会话数。
            source_filter: 按来源平台过滤（如 "cli", "wecom"）。
            user_id: 按用户过滤（source_user_id 精确匹配），空则不过滤。
            exclude_ended: 排除已结束的会话（软删除残留）。

        Returns:
            会话记录字典列表，按 started_at 降序排列。
        """
        clauses: list[str] = []
        params: list[Any] = []
        if source_filter:
            clauses.append("source_platform = ?")
            params.append(source_filter)
        if user_id:
            clauses.append("source_user_id = ?")
            params.append(user_id)
        if exclude_ended:
            clauses.append("ended_at IS NULL")

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            cur = self._conn.execute(
                f"SELECT * FROM sessions{where} ORDER BY started_at DESC LIMIT ?",
                params,
            )
            return [dict(row) for row in cur.fetchall()]

    def end_session(self, session_id: str, end_reason: str = "") -> None:
        """结束会话，记录结束时间和原因。

        Args:
            session_id: 会话 ID。
            end_reason: 结束原因（如 "user_exit", "timeout", "error"）。
        """
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET ended_at = ?, end_reason = ? WHERE id = ?",
                (now, end_reason, session_id),
            )
            self._conn.commit()
        logger.debug("会话 %s 已结束 (reason=%s)", session_id, end_reason)

    def delete_session(self, session_id: str) -> bool:
        """彻底删除会话及其所有消息（物理删除）。

        先删除消息（触发 FTS 同步触发器），再删除会话记录，
        满足外键约束并保证全文索引一致。

        Args:
            session_id: 会话 ID。

        Returns:
            ``True`` 如果会话存在并被删除。
        """
        with self._lock:
            cur = self._conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,))
            if cur.fetchone() is None:
                return False
            self._conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            self._conn.commit()
        logger.info("会话 %s 已彻底删除", session_id)
        return True

    def update_session_title(self, session_id: str, title: str) -> None:
        """更新会话标题。

        Args:
            session_id: 会话 ID。
            title: 新标题。
        """
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET title = ? WHERE id = ?",
                (title, session_id),
            )
            self._conn.commit()

    def update_tokens(
        self,
        session_id: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> None:
        """累加会话的 token 使用计数。

        Args:
            session_id: 会话 ID。
            input_tokens: 新增输入 token 数。
            output_tokens: 新增输出 token 数。
            cache_read_tokens: 新增缓存读取 token 数。
            cache_write_tokens: 新增缓存写入 token 数。
        """
        with self._lock:
            self._conn.execute(
                """UPDATE sessions SET
                   input_tokens = input_tokens + ?,
                   output_tokens = output_tokens + ?,
                   cache_read_tokens = cache_read_tokens + ?,
                   cache_write_tokens = cache_write_tokens + ?
                   WHERE id = ?""",
                (input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, session_id),
            )
            self._conn.commit()

    def set_parent_session(self, session_id: str, parent_session_id: str) -> None:
        """设置会话的父会话（用于压缩/分支链）。

        Args:
            session_id: 当前会话 ID。
            parent_session_id: 父会话 ID。
        """
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET parent_session_id = ? WHERE id = ?",
                (parent_session_id, session_id),
            )
            self._conn.commit()

    # ── 消息管理 ──

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str,
        metadata: Optional[dict] = None,
    ) -> int:
        """向会话追加一条消息。

        Args:
            session_id: 会话 ID。
            role: 角色（"user", "assistant", "system", "tool"）。
            content: 消息文本内容。
            metadata: 可选元数据字典。

        Returns:
            新消息的整数 ID。
        """
        now = datetime.now(timezone.utc).isoformat()
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)

        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO messages (session_id, role, content, created_at, metadata)
                   VALUES (?, ?, ?, ?, ?)""",
                (session_id, role, content, now, meta_json),
            )
            self._conn.commit()
            msg_id = cur.lastrowid

        logger.debug("消息 #%d 已追加到会话 %s (role=%s, chars=%d)", msg_id, session_id, role, len(content))
        return msg_id

    def append_tool_message(
        self,
        session_id: str,
        role: str,
        content: str,
        tool_calls: Optional[list[dict]] = None,
        tool_call_id: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> int:
        """追加包含工具调用信息的消息。

        Args:
            session_id: 会话 ID。
            role: 角色。
            content: 消息文本内容。
            tool_calls: 工具调用列表（assistant 角色时使用）。
            tool_call_id: 工具调用 ID（tool 角色时使用）。
            metadata: 可选元数据字典。

        Returns:
            新消息的整数 ID。
        """
        now = datetime.now(timezone.utc).isoformat()
        tc_json = json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)

        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO messages (session_id, role, content, tool_calls, tool_call_id, created_at, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (session_id, role, content, tc_json, tool_call_id, now, meta_json),
            )
            self._conn.commit()
            msg_id = cur.lastrowid

        logger.debug("工具消息 #%d 已追加到会话 %s", msg_id, session_id)
        return msg_id

    def get_messages(
        self,
        session_id: str,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[dict]:
        """获取会话的消息列表。

        Args:
            session_id: 会话 ID。
            limit: 最大返回消息数。None 表示不限制。
            offset: 跳过的消息数（从最早开始计数）。

        Returns:
            消息记录字典列表，按创建时间升序排列。
        """
        with self._lock:
            if limit is not None:
                cur = self._conn.execute(
                    "SELECT * FROM messages WHERE session_id = ? ORDER BY id ASC LIMIT ? OFFSET ?",
                    (session_id, limit, offset),
                )
            else:
                cur = self._conn.execute(
                    "SELECT * FROM messages WHERE session_id = ? ORDER BY id ASC",
                    (session_id,),
                )
            return [dict(row) for row in cur.fetchall()]

    def get_message_count(self, session_id: str) -> int:
        """获取会话的消息总数。

        Args:
            session_id: 会话 ID。

        Returns:
            消息数量。
        """
        with self._lock:
            cur = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id = ?",
                (session_id,),
            )
            row = cur.fetchone()
            return row[0] if row else 0

    def delete_messages(self, session_id: str) -> int:
        """删除指定会话的所有消息。

        Args:
            session_id: 会话 ID。

        Returns:
            删除的消息数量。
        """
        with self._lock:
            cur = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id = ?",
                (session_id,),
            )
            count = cur.fetchone()[0]
            self._conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            self._conn.commit()
        logger.debug("已删除会话 %s 的 %d 条消息", session_id, count)
        return count

    # ── FTS5 搜索 ──

    def search_sessions(self, query: str, limit: int = 20) -> list[dict]:
        """全文搜索所有会话消息，返回匹配的会话列表。

        搜索结果按会话 started_at 降序排列，每个会话只出现一次。

        Args:
            query: 搜索关键词。支持 FTS5 查询语法。
            limit: 最大返回结果数。

        Returns:
            匹配的会话记录字典列表。
        """
        raw_query = query.strip()
        if not raw_query:
            return []

        # 中文查询：FTS5 默认 unicode61 分词器把连续中文当一个 token，
        # 二元组 OR 无法命中（token 是整段中文而非单字），改用 LIKE 兜底。
        # 单租户消息量小，全表扫描可接受，命中率远高于 FTS5 中文。
        if _CJK_RE.search(raw_query):
            return self._search_sessions_like(raw_query, limit)

        safe_query = _escape_fts5_query(raw_query)
        if not safe_query:
            return []

        try:
            with self._lock:
                cur = self._conn.execute(
                    """SELECT DISTINCT s.*
                       FROM messages_fts fts
                       JOIN messages m ON m.id = fts.rowid
                       JOIN sessions s ON s.id = m.session_id
                       WHERE messages_fts MATCH ?
                       ORDER BY s.started_at DESC
                       LIMIT ?""",
                    (safe_query, limit),
                )
                return [dict(row) for row in cur.fetchall()]
        except sqlite3.OperationalError as exc:
            logger.warning("FTS 搜索失败 (query=%r): %s", safe_query, exc)
            return []

    def _search_sessions_like(self, query: str, limit: int) -> list[dict]:
        """中文查询兜底：LIKE 子串匹配，按会话时间倒序、去重。"""
        like = f"%{query}%"
        try:
            with self._lock:
                cur = self._conn.execute(
                    """SELECT DISTINCT s.*
                       FROM messages m
                       JOIN sessions s ON s.id = m.session_id
                       WHERE m.content LIKE ?
                       ORDER BY s.started_at DESC
                       LIMIT ?""",
                    (like, limit),
                )
                return [dict(row) for row in cur.fetchall()]
        except sqlite3.OperationalError as exc:
            logger.warning("LIKE 搜索失败 (query=%r): %s", query, exc)
            return []

    def search_messages(
        self,
        query: str,
        session_id: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict]:
        """全文搜索消息内容，返回匹配的消息列表。

        Args:
            query: 搜索关键词。支持 FTS5 查询语法。
            session_id: 可选，限定在指定会话中搜索。
            limit: 最大返回结果数。

        Returns:
            匹配的消息记录字典列表。每条记录额外包含 ``rank`` 字段表示相关性。
        """
        raw_query = query.strip()
        safe_query = _escape_fts5_query(raw_query)
        if not safe_query:
            return []

        # 中文查询：unicode61 分词器把连续中文当一个 token，二元组 OR 无法命中，
        # 改用 LIKE 子串匹配（单租户消息量小，性能可接受），命中率远高于 FTS5。
        if _CJK_RE.search(raw_query):
            return self._search_messages_like(raw_query, session_id, limit)

        try:
            with self._lock:
                if session_id:
                    cur = self._conn.execute(
                        """SELECT m.*, fts.rank
                           FROM messages_fts fts
                           JOIN messages m ON m.id = fts.rowid
                           WHERE messages_fts MATCH ? AND m.session_id = ?
                           ORDER BY fts.rank
                           LIMIT ?""",
                        (safe_query, session_id, limit),
                    )
                else:
                    cur = self._conn.execute(
                        """SELECT m.*, fts.rank
                           FROM messages_fts fts
                           JOIN messages m ON m.id = fts.rowid
                           WHERE messages_fts MATCH ?
                           ORDER BY fts.rank
                           LIMIT ?""",
                        (safe_query, limit),
                    )
                rows = [dict(row) for row in cur.fetchall()]
            # 中文重排：包含完整查询短语的消息优先（提升精度）
            if _CJK_RE.search(raw_query):
                rows = _reorder_by_exact(raw_query, rows)
            return rows
        except sqlite3.OperationalError as exc:
            logger.warning("FTS 消息搜索失败 (query=%r): %s", safe_query, exc)
            return []

    def _search_messages_like(self, query: str, session_id: Optional[str], limit: int) -> list[dict]:
        """中文查询兜底：LIKE 子串匹配，完整短语命中优先重排。"""
        like = f"%{query}%"
        try:
            with self._lock:
                if session_id:
                    cur = self._conn.execute(
                        """SELECT m.*
                           FROM messages m
                           WHERE m.content LIKE ? AND m.session_id = ?
                           ORDER BY m.id DESC
                           LIMIT ?""",
                        (like, session_id, limit),
                    )
                else:
                    cur = self._conn.execute(
                        """SELECT m.*
                           FROM messages m
                           WHERE m.content LIKE ?
                           ORDER BY m.id DESC
                           LIMIT ?""",
                        (like, limit),
                    )
                rows = [dict(row) for row in cur.fetchall()]
            return _reorder_by_exact(query, rows)
        except sqlite3.OperationalError as exc:
            logger.warning("LIKE 消息搜索失败 (query=%r): %s", query, exc)
            return []

    # ── 会话摘要 ──

    def get_session_summary(self, session_id: str) -> dict:
        """获取会话的摘要信息（标题、消息数、token 使用等）。

        Args:
            session_id: 会话 ID。

        Returns:
            摘要字典，包含会话基础信息及以下附加字段：
            - message_count: 消息总数
            - first_message_at: 首条消息时间
            - last_message_at: 末条消息时间
        """
        with self._lock:
            cur = self._conn.execute(
                """SELECT s.*,
                          COUNT(m.id) as message_count,
                          MIN(m.created_at) as first_message_at,
                          MAX(m.created_at) as last_message_at
                   FROM sessions s
                   LEFT JOIN messages m ON m.session_id = s.id
                   WHERE s.id = ?
                   GROUP BY s.id""",
                (session_id,),
            )
            row = cur.fetchone()
            if row is None:
                return {}
            return dict(row)

    # ── 统计 ──

    def get_stats(self, days: int = 30) -> dict:
        """获取指定天数内的使用统计。

        Args:
            days: 统计的天数范围。

        Returns:
            统计字典，包含以下键：
            - total_sessions: 总会话数
            - active_sessions: 当前活跃会话数
            - total_messages: 总消息数
            - total_input_tokens: 总输入 token 数
            - total_output_tokens: 总输出 token 数
            - sessions_by_platform: 按平台分组的会话数
            - sessions_by_model: 按模型分组的会话数
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        stats: dict[str, Any] = {}

        # 总会话数
        cur = self._conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE started_at >= ?", (cutoff,)
        )
        stats["total_sessions"] = cur.fetchone()[0]

        # 总消息数
        cur = self._conn.execute(
            "SELECT COUNT(*) FROM messages WHERE created_at >= ?", (cutoff,)
        )
        stats["total_messages"] = cur.fetchone()[0]

        # 当前活跃会话数（未结束的）
        cur = self._conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE started_at >= ? AND ended_at IS NULL",
            (cutoff,),
        )
        stats["active_sessions"] = cur.fetchone()[0]

        # Token 统计
        cur = self._conn.execute(
            """SELECT COALESCE(SUM(input_tokens), 0),
                      COALESCE(SUM(output_tokens), 0),
                      COALESCE(SUM(cache_read_tokens), 0),
                      COALESCE(SUM(cache_write_tokens), 0)
               FROM sessions WHERE started_at >= ?""",
            (cutoff,),
        )
        row = cur.fetchone()
        stats["total_input_tokens"] = row[0]
        stats["total_output_tokens"] = row[1]
        stats["total_cache_read_tokens"] = row[2]
        stats["total_cache_write_tokens"] = row[3]

        # 按平台分组
        cur = self._conn.execute(
            "SELECT source_platform, COUNT(*) FROM sessions WHERE started_at >= ? GROUP BY source_platform",
            (cutoff,),
        )
        stats["sessions_by_platform"] = {row[0]: row[1] for row in cur.fetchall()}

        # 按模型分组
        cur = self._conn.execute(
            "SELECT model, COUNT(*) FROM sessions WHERE started_at >= ? AND model != '' GROUP BY model",
            (cutoff,),
        )
        stats["sessions_by_model"] = {row[0]: row[1] for row in cur.fetchall()}

        return stats

    # ── 元数据管理 ──

    def update_metadata(self, session_id: str, metadata: dict) -> None:
        """更新会话的元数据（与现有元数据合并）。

        Args:
            session_id: 会话 ID。
            metadata: 要合并的元数据字典。
        """
        session = self.get_session(session_id)
        if session is None:
            return

        existing = json.loads(session.get("metadata", "{}"))
        existing.update(metadata)

        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET metadata = ? WHERE id = ?",
                (json.dumps(existing, ensure_ascii=False), session_id),
            )
            self._conn.commit()

    def update_model_config(self, session_id: str, model_config: dict) -> None:
        """更新会话的模型配置。

        Args:
            session_id: 会话 ID。
            model_config: 模型配置字典（如 temperature, max_tokens 等）。
        """
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET model_config = ? WHERE id = ?",
                (json.dumps(model_config, ensure_ascii=False), session_id),
            )
            self._conn.commit()

    def update_message_metadata(self, message_id: int, metadata: dict) -> None:
        """更新单条消息的元数据（合并模式）。

        Args:
            message_id: 消息 ID。
            metadata: 要合并的元数据字典。
        """
        cur = self._conn.execute(
            "SELECT metadata FROM messages WHERE id = ?", (message_id,)
        )
        row = cur.fetchone()
        if row is None:
            return

        existing = json.loads(row["metadata"])
        existing.update(metadata)

        with self._lock:
            self._conn.execute(
                "UPDATE messages SET metadata = ? WHERE id = ?",
                (json.dumps(existing, ensure_ascii=False), message_id),
            )
            self._conn.commit()

    # ── 维护 ──

    # ── 可观测性追踪（trace/span） ──

    def create_trace(
        self,
        trace_id: str,
        *,
        tenant_id: str = "",
        conversation_id: str = "",
        user_message: str = "",
        platform: str = "",
        model: str = "",
        started_at: str = "",
    ) -> None:
        """创建一条 trace（一次 Agent 任务执行根）。"""
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO traces (trace_id, tenant_id, conversation_id, "
                "user_message, platform, model, started_at, status) "
                "VALUES (?,?,?,?,?,?,?, 'running')",
                (trace_id, tenant_id, conversation_id, user_message[:500],
                 platform, model, started_at),
            )
            self._conn.commit()

    def finish_trace(
        self,
        trace_id: str,
        *,
        status: str,
        error: str = "",
        ended_at: str = "",
        duration_ms: int = 0,
        total_input: int = 0,
        total_output: int = 0,
        cache_read: int = 0,
        est_cost: float = 0.0,
    ) -> None:
        """结束 trace（写最终状态、耗时、token、成本）。"""
        with self._lock:
            self._conn.execute(
                "UPDATE traces SET status=?, error=?, ended_at=?, duration_ms=?, "
                "total_input=?, total_output=?, cache_read=?, est_cost=? WHERE trace_id=?",
                (status, error[:2000], ended_at, duration_ms, total_input,
                 total_output, cache_read, est_cost, trace_id),
            )
            self._conn.commit()

    def add_span(
        self,
        span_id: str,
        *,
        trace_id: str,
        parent_span_id: str = "",
        kind: str = "",
        name: str = "",
        input_: str = "",
        output: str = "",
        started_at: str = "",
        ended_at: str = "",
        duration_ms: int = 0,
        status: str = "success",
        error: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> None:
        """记录一个 span（LLM/工具/RAG 调用执行单元）。"""
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO trace_spans (span_id, trace_id, parent_span_id, "
                "kind, name, input, output, started_at, ended_at, duration_ms, "
                "status, error, tokens_in, tokens_out) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (span_id, trace_id, parent_span_id or None, kind, name,
                 input_[:2000], output[:2000], started_at, ended_at, duration_ms,
                 status, error[:2000], tokens_in, tokens_out),
            )
            self._conn.commit()

    def get_trace(self, trace_id: str) -> Optional[dict]:
        """读取单条 trace。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM traces WHERE trace_id=?", (trace_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_spans(self, trace_id: str) -> list[dict]:
        """读取某 trace 的所有 spans（按开始时间序）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM trace_spans WHERE trace_id=? ORDER BY started_at",
                (trace_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_traces(
        self,
        *,
        tenant_id: str = "",
        limit: int = 50,
        offset: int = 0,
        status: str = "",
        conversation_id: str = "",
    ) -> list[dict]:
        """列出 trace（倒序）。"""
        clauses, params = ["1=1"], []
        if tenant_id:
            clauses.append("tenant_id=?")
            params.append(tenant_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        if conversation_id:
            clauses.append("conversation_id=?")
            params.append(conversation_id)
        params.extend([limit, offset])
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM traces WHERE {' AND '.join(clauses)} "
                "ORDER BY started_at DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def trace_stats(self, *, tenant_id: str = "") -> dict:
        """trace 聚合统计：成功率/总耗时/总成本/高成本 top/工具成功率。"""
        clauses = "WHERE 1=1" + (" AND tenant_id=?" if tenant_id else "")
        params = [tenant_id] if tenant_id else []
        with self._lock:
            # 总数 + 成功率 + 总 token/成本
            agg = self._conn.execute(
                f"SELECT COUNT(*) c, "
                "SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) ok, "
                "SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) err, "
                "SUM(duration_ms) dur, SUM(total_input) tin, SUM(total_output) tout, "
                "SUM(cache_read) cr, SUM(est_cost) cost "
                f"FROM traces {clauses}",
                params,
            ).fetchone()
            # 高成本 top5
            top_cost = self._conn.execute(
                f"SELECT trace_id, user_message, est_cost, duration_ms, status "
                f"FROM traces {clauses} ORDER BY est_cost DESC LIMIT 5",
                params,
            ).fetchall()
            # 工具成功率：按工具名聚合
            tool_rows = self._conn.execute(
                """SELECT name, COUNT(*) total,
                          SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) ok
                   FROM trace_spans WHERE kind='tool'
                   GROUP BY name ORDER BY total DESC LIMIT 10""",
            ).fetchall()
            # 按 kind 平均耗时
            kind_rows = self._conn.execute(
                """SELECT kind, COUNT(*) c, AVG(duration_ms) avg_ms
                   FROM trace_spans GROUP BY kind"""
            ).fetchall()

        c = int(agg["c"] or 0)
        ok = int(agg["ok"] or 0)
        return {
            "total_traces": c,
            "success_rate": round(ok / c * 100, 1) if c else 0,
            "error_count": int(agg["err"] or 0),
            "total_duration_ms": int(agg["dur"] or 0),
            "total_input": int(agg["tin"] or 0),
            "total_output": int(agg["tout"] or 0),
            "total_cache_read": int(agg["cr"] or 0),
            "total_cost": round(float(agg["cost"] or 0), 4),
            "top_cost": [dict(r) for r in top_cost],
            "tool_breakdown": [
                {
                    "name": r["name"],
                    "total": int(r["total"]),
                    "success": int(r["ok"]),
                    "success_rate": round(int(r["ok"]) / int(r["total"]) * 100, 1)
                    if int(r["total"]) else 0,
                }
                for r in tool_rows
            ],
            "kind_breakdown": [
                {"kind": r["kind"], "count": int(r["c"]), "avg_duration_ms": int(r["avg_ms"] or 0)}
                for r in kind_rows
            ],
        }

    def vacuum(self) -> None:
        """回收数据库空间，重建索引。"""
        with self._lock:
            self._conn.execute("PRAGMA optimize;")
            self._conn.execute("VACUUM;")
        logger.info("SessionDB VACUUM 完成")

    def close(self) -> None:
        """关闭数据库连接。"""
        try:
            with self._lock:
                self._conn.commit()
                self._conn.execute("PRAGMA optimize;")
                self._conn.close()
            logger.debug("SessionDB 已关闭: %s", self._db_path)
        except Exception:
            logger.exception("关闭 SessionDB 时出错")

    def checkpoint(self) -> None:
        """将 WAL 内容写回主数据库文件。"""
        with self._lock:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

    @property
    def db_path(self) -> Path:
        """返回数据库文件路径。"""
        return self._db_path

    def __enter__(self) -> "SessionDB":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()
