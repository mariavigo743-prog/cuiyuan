"""NativeVectorProvider — 基于 Sentence Transformers 的语义记忆搜索。

可选的向量记忆后端。未安装 sentence-transformers 时自动降级。

Usage::

    from devai.memory.providers.native import NativeVectorProvider

    provider = NativeVectorProvider(
        home_dir=Path("~/.devai"),
        store=memory_manager.store,
    )
    memory_manager.add_provider(provider)
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..provider import MemoryProvider

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 可选依赖
# ---------------------------------------------------------------------------
_SENTENCE_TRANSFORMERS_AVAILABLE: bool = False
SentenceTransformer: Any = None

try:
    from sentence_transformers import (  # type: ignore[import-untyped]
        SentenceTransformer as _ST,
    )

    SentenceTransformer = _ST
    _SENTENCE_TRANSFORMERS_AVAILABLE = True
except ImportError:
    logger.info(
        "NativeVectorProvider: sentence-transformers 未安装，"
        "语义搜索将不可用。安装: pip install devai-agent[vector]"
    )


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
DEFAULT_MODEL_NAME: str = "paraphrase-multilingual-MiniLM-L12-v2"
"""默认嵌入模型：多语言 MiniLM，支持中文。"""

DEFAULT_TOP_K: int = 5
"""默认检索结果数。"""

DEFAULT_MIN_SIMILARITY: float = 0.3
"""余弦相似度最低阈值。"""

_INDEX_FILENAME: str = "memory_index.json"
"""向量索引持久化文件名。"""


# ---------------------------------------------------------------------------
# NativeVectorProvider
# ---------------------------------------------------------------------------


class NativeVectorProvider(MemoryProvider):
    """基于 Sentence Transformers 的本地语义记忆搜索。

    特性：
    - 在 MEMORY.md 条目上构建语义索引
    - 每轮对话后异步增量更新索引
    - 自动降级：sentence-transformers 不可用时返回空结果
    - 支持中文和英文混合查询

    Args:
        home_dir: DevAI 数据根目录。
        store: MemoryStore 实例，用于读取记忆条目。
        model_name: Sentence Transformers 模型名称。
        top_k: 每轮检索返回的最大条目数。
        min_similarity: 余弦相似度最低阈值 (0.0 ~ 1.0)。
    """

    def __init__(
        self,
        home_dir: Path,
        store: Any = None,  # MemoryStore 的鸭子类型引用
        *,
        model_name: str = DEFAULT_MODEL_NAME,
        top_k: int = DEFAULT_TOP_K,
        min_similarity: float = DEFAULT_MIN_SIMILARITY,
    ) -> None:
        self._home_dir = Path(home_dir)
        self._store = store
        self._model_name = model_name
        self._top_k = top_k
        self._min_similarity = min_similarity

        self._model: Any = None
        self._index_path = self._home_dir / "memory" / _INDEX_FILENAME

        # 向量索引: { entry_text_hash: embedding_list }
        self._embeddings: dict[str, list[float]] = {}
        # 已索引的条目文本快照 { hash: full_text }
        self._indexed_entries: dict[str, str] = {}
        # 脏标记：是否需要重建索引
        self._dirty: bool = False
        # 缓存的系统提示词块
        self._cached_system_prompt_block: str = ""

    # ------------------------------------------------------------------
    # MemoryProvider 接口实现
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        """初始化 Provider：加载嵌入模型和已有索引。"""
        if not _SENTENCE_TRANSFORMERS_AVAILABLE:
            logger.warning(
                "NativeVectorProvider: sentence-transformers 不可用，跳过初始化"
            )
            self._cached_system_prompt_block = ""
            return

        try:
            self._model = SentenceTransformer(self._model_name)
            logger.info(
                "NativeVectorProvider: 已加载模型 %s", self._model_name
            )
        except Exception as exc:
            logger.error(
                "NativeVectorProvider: 加载模型 %s 失败: %s",
                self._model_name,
                exc,
            )
            self._model = None
            self._cached_system_prompt_block = ""
            return

        # 加载已有索引
        self._load_index()

        # 检查是否有新条目需要索引
        if self._store is not None:
            self._sync_index_with_store()

        # 缓存系统提示词块
        self._cached_system_prompt_block = (
            "<native-vector-memory>\n"
            f"  模型: {self._model_name}\n"
            f"  已索引条目: {len(self._embeddings)}\n"
            f"  语义搜索: 可用\n"
            "</native-vector-memory>\n"
        )

    async def system_prompt_block(self) -> str:
        """返回静态系统提示词块。"""
        return self._cached_system_prompt_block

    async def prefetch(self, query: str) -> str:
        """根据查询检索语义上最相似的记忆条目。

        Args:
            query: 用户当前输入。

        Returns:
            格式化的记忆上下文字符串，无结果时返回空字符串。
        """
        if not _SENTENCE_TRANSFORMERS_AVAILABLE or self._model is None:
            return ""

        if not self._embeddings:
            return ""

        query = query.strip()
        if not query:
            return ""

        try:
            results = self._search(query, top_k=self._top_k)
        except Exception:
            logger.warning("NativeVectorProvider: 语义搜索失败", exc_info=True)
            return ""

        if not results:
            return ""

        lines: list[str] = ["<semantic-memory>"]
        for entry_text, similarity in results:
            lines.append(f"  [{similarity:.2f}] {entry_text}")
        lines.append("</semantic-memory>")

        return "\n".join(lines)

    async def sync_turn(self, user_msg: str, asst_msg: str) -> None:
        """在每轮对话后增量更新索引。

        检查 MemoryStore 中是否有新条目，有则更新嵌入并标记需要保存。

        Args:
            user_msg: 本轮用户消息（用于触发增量索引）。
            asst_msg: 本轮助手回复（当前仅触发索引更新）。
        """
        # 标记脏位，延迟提交
        if self._dirty:
            return

        if self._store is not None:
            current_hashes = set(self._embeddings.keys())
            store_entries = [e for e in self._store.memory_entries if e.strip()]
            for entry in store_entries:
                h = self._hash_entry(entry)
                if h not in current_hashes:
                    self._dirty = True
                    break

    async def get_tool_schemas(self) -> list[dict[str, Any]]:
        """暴露语义记忆搜索和索引管理工具。

        Returns:
            工具 schema 列表。
        """
        if not _SENTENCE_TRANSFORMERS_AVAILABLE:
            return []

        return [
            {
                "name": "search_memory",
                "description": "搜索语义记忆中与查询最相似的过往笔记",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "搜索查询",
                        },
                        "top_k": {
                            "type": "integer",
                            "description": f"返回结果数（默认 {DEFAULT_TOP_K}）",
                            "default": DEFAULT_TOP_K,
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "rebuild_memory_index",
                "description": "重建整个向量记忆索引",
                "input_schema": {
                    "type": "object",
                    "properties": {},
                },
            },
        ]

    async def handle_tool_call(self, tool_name: str, args: dict[str, Any]) -> str:
        """处理语义搜索工具调用。

        Args:
            tool_name: 工具名称。
            args: 工具参数。

        Returns:
            工具执行结果。
        """
        if tool_name == "search_memory":
            query = args.get("query", "")
            top_k = int(args.get("top_k", self._top_k))
            results = self._search(query, top_k=top_k)
            if not results:
                return "未找到匹配的记忆条目。"
            lines = ["匹配的记忆条目："]
            for i, (entry, sim) in enumerate(results, 1):
                lines.append(f"{i}. [{sim:.3f}] {entry}")
            return "\n".join(lines)

        if tool_name == "rebuild_memory_index":
            if self._store is not None:
                self._sync_index_with_store()
                self._save_index()
                return f"索引已重建，共 {len(self._embeddings)} 条"
            return "MemoryStore 不可用，无法重建索引"

        raise NotImplementedError(f"未知工具: {tool_name}")

    async def shutdown(self) -> None:
        """关闭时持久化索引。"""
        if self._dirty and _SENTENCE_TRANSFORMERS_AVAILABLE and self._model is not None:
            try:
                if self._store is not None:
                    self._sync_index_with_store()
                self._save_index()
                logger.info(
                    "NativeVectorProvider: 已保存索引 (%d 条)",
                    len(self._embeddings),
                )
            except Exception:
                logger.warning(
                    "NativeVectorProvider: 关闭时保存索引失败", exc_info=True
                )

    # ------------------------------------------------------------------
    # 语义搜索核心
    # ------------------------------------------------------------------

    def _encode(self, texts: list[str]) -> list[list[float]]:
        """批量编码文本为向量。

        Args:
            texts: 待编码的文本列表。

        Returns:
            嵌入向量列表，每个为 float list。
        """
        if self._model is None:
            return []
        embeddings = self._model.encode(
            texts,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return [emb.tolist() for emb in embeddings]

    def _search(
        self,
        query: str,
        top_k: int = DEFAULT_TOP_K,
    ) -> list[tuple[str, float]]:
        """执行语义搜索。

        Args:
            query: 搜索查询。
            top_k: 返回结果数。

        Returns:
            ``(条目文本, 余弦相似度)`` 列表，按相似度降序排列。
        """
        if not self._embeddings or self._model is None:
            return []

        query_vec = self._encode([query])
        if not query_vec:
            return []

        query_embedding = query_vec[0]

        # 计算所有条目的余弦相似度
        scores: list[tuple[str, float]] = []
        for h, entry_vec in self._embeddings.items():
            entry_text = self._indexed_entries.get(h, "")
            if not entry_text:
                continue
            sim = self._cosine_similarity(query_embedding, entry_vec)
            if sim >= self._min_similarity:
                scores.append((entry_text, sim))

        scores.sort(key=lambda x: x[1], reverse=True)
        return scores[:top_k]

    @staticmethod
    def _cosine_similarity(a: list[float], b: list[float]) -> float:
        """计算两个向量的余弦相似度。

        Args:
            a: 第一个向量（已归一化）。
            b: 第二个向量（已归一化）。

        Returns:
            余弦相似度 [0.0, 1.0]。
        """
        if len(a) != len(b):
            return 0.0
        return sum(ai * bi for ai, bi in zip(a, b))

    # ------------------------------------------------------------------
    # 索引管理
    # ------------------------------------------------------------------

    def _sync_index_with_store(self) -> None:
        """将 MemoryStore 的新条目增量添加到向量索引。"""
        if self._store is None or self._model is None:
            return

        entries = [e for e in self._store.memory_entries if e.strip()]
        if not entries:
            return

        existing_hashes = set(self._embeddings.keys())
        new_entries: list[tuple[str, str]] = []  # [(hash, text)]

        for entry in entries:
            h = self._hash_entry(entry)
            if h not in existing_hashes:
                new_entries.append((h, entry))

        if not new_entries:
            return

        logger.info(
            "NativeVectorProvider: 发现 %d 条新记忆，正在编码...",
            len(new_entries),
        )

        texts = [text for _, text in new_entries]
        embeddings = self._encode(texts)

        for (h, text), emb in zip(new_entries, embeddings):
            self._embeddings[h] = emb
            self._indexed_entries[h] = text

        self._dirty = True
        logger.info(
            "NativeVectorProvider: 索引更新完成，共 %d 条",
            len(self._embeddings),
        )

    def _rebuild_index(self) -> None:
        """强制重建整个索引。"""
        if self._store is None or self._model is None:
            return

        entries = [e for e in self._store.memory_entries if e.strip()]
        self._embeddings.clear()
        self._indexed_entries.clear()

        if not entries:
            self._dirty = False
            return

        logger.info(
            "NativeVectorProvider: 重建索引，%d 条记忆...", len(entries)
        )

        embeddings = self._encode(entries)
        for entry, emb in zip(entries, embeddings):
            h = self._hash_entry(entry)
            self._embeddings[h] = emb
            self._indexed_entries[h] = entry

        self._dirty = True
        logger.info(
            "NativeVectorProvider: 索引重建完成，共 %d 条",
            len(self._embeddings),
        )

    # ------------------------------------------------------------------
    # 持久化
    # ------------------------------------------------------------------

    def _save_index(self) -> None:
        """持久化向量索引到磁盘。"""
        self._index_path.parent.mkdir(parents=True, exist_ok=True)

        data: dict[str, Any] = {
            "model_name": self._model_name,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "count": len(self._embeddings),
            "embeddings": self._embeddings,
            "indexed_entries": self._indexed_entries,
        }
        self._index_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        self._dirty = False

    def _load_index(self) -> None:
        """从磁盘加载向量索引。"""
        if not self._index_path.is_file():
            logger.debug("NativeVectorProvider: 无已有索引文件")
            return

        try:
            data = json.loads(self._index_path.read_text(encoding="utf-8"))

            saved_model = data.get("model_name", "")
            if saved_model and saved_model != self._model_name:
                logger.warning(
                    "NativeVectorProvider: 索引模型不匹配 (保存: %s, 当前: %s)，"
                    "将重建索引",
                    saved_model,
                    self._model_name,
                )
                return

            self._embeddings = data.get("embeddings", {})
            self._indexed_entries = data.get("indexed_entries", {})

            logger.info(
                "NativeVectorProvider: 已加载索引 (%d 条, 模型: %s)",
                len(self._embeddings),
                saved_model,
            )
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            logger.warning(
                "NativeVectorProvider: 索引文件损坏，将重建: %s", exc
            )
            self._embeddings = {}
            self._indexed_entries = {}

    # ------------------------------------------------------------------
    # 工具方法
    # ------------------------------------------------------------------

    @staticmethod
    def _hash_entry(text: str) -> str:
        """为记忆条目生成稳定的哈希键。

        使用 Python 内置 hash 的十六进制表示，同一进程内稳定。
        """
        return hex(hash(text.strip()))

    @property
    def is_available(self) -> bool:
        """语义搜索是否可用。"""
        return _SENTENCE_TRANSFORMERS_AVAILABLE and self._model is not None

    @property
    def index_size(self) -> int:
        """当前索引中的条目数。"""
        return len(self._embeddings)
