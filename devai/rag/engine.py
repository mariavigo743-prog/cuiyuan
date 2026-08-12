"""RAG 引擎 — 检索增强生成。

支持：
- 文档加载（Markdown/TXT/PDF）
- 文本分块
- 向量检索（可选）或关键词检索
- 上下文增强生成
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from devai.utils import atomic_replace, get_data_dir

logger = logging.getLogger(__name__)

# 默认知识库目录
DEFAULT_KNOWLEDGE_BASE_DIR = Path.home() / ".devai" / "knowledge_base"


@dataclass
class Document:
    """文档数据类。"""
    id: str
    path: str
    title: str
    content: str
    chunks: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())


class RAGEngine:
    """RAG 检索增强生成引擎。"""

    def __init__(self, knowledge_base_dir: Optional[Path] = None):
        """初始化 RAG 引擎。

        Args:
            knowledge_base_dir: 知识库目录，默认为 ~/.devai/knowledge_base
        """
        self.kb_dir = knowledge_base_dir or DEFAULT_KNOWLEDGE_BASE_DIR
        self.kb_dir.mkdir(parents=True, exist_ok=True)

        # 文档索引
        self._documents: Dict[str, Document] = {}
        self._load_index()

    def _load_index(self) -> None:
        """加载文档索引。

        索引文件损坏时备份原文件并重新开始，避免整个知识库「凭空消失」。
        """
        index_path = self.kb_dir / "index.json"
        if index_path.exists():
            try:
                with open(index_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    for doc_id, doc_data in data.get("documents", {}).items():
                        self._documents[doc_id] = Document(**doc_data)
                logger.info("已加载 %d 个文档索引", len(self._documents))
            except Exception as e:
                logger.warning("加载索引失败：%s", e)
                # 备份损坏的索引，避免下次启动仍然失败
                backup = self.kb_dir / f"index.json.corrupt-{int(time.time())}"
                try:
                    index_path.replace(backup)
                    logger.warning("已备份损坏索引到 %s", backup)
                except Exception:
                    logger.exception("备份损坏索引失败")
                self._documents.clear()

    def _save_index(self) -> None:
        """保存文档索引（原子写入，避免进程中断导致索引损坏）。"""
        index_path = self.kb_dir / "index.json"
        data = {
            "version": "1.0",
            "updated_at": datetime.now().isoformat(),
            "documents": {
                doc_id: {
                    "id": doc.id,
                    "path": doc.path,
                    "title": doc.title,
                    "content": doc.content,
                    "chunks": doc.chunks,
                    "metadata": doc.metadata,
                    "created_at": doc.created_at,
                    "updated_at": doc.updated_at,
                }
                for doc_id, doc in self._documents.items()
            }
        }
        content = json.dumps(data, ensure_ascii=False, indent=2)
        atomic_replace(index_path, content + "\n")

    def _generate_doc_id(self, path: str) -> str:
        """生成文档唯一 ID。"""
        return hashlib.md5(path.encode()).hexdigest()[:16]

    def _split_text(self, text: str, chunk_size: int = 500, chunk_overlap: int = 50) -> List[str]:
        """将文本分块。

        Args:
            text: 原始文本
            chunk_size: 每块大小（字符）
            chunk_overlap: 块间重叠字符数

        Returns:
            分块后的文本列表
        """
        if not text:
            return []

        # 按段落分割
        paragraphs = re.split(r'\n\s*\n', text)
        chunks = []
        current_chunk = ""

        for para in paragraphs:
            if len(current_chunk) + len(para) <= chunk_size:
                current_chunk += "\n\n" + para if current_chunk else para
            else:
                if current_chunk:
                    chunks.append(current_chunk.strip())
                current_chunk = para

                # 处理超长段落
                while len(current_chunk) > chunk_size:
                    chunks.append(current_chunk[:chunk_size].strip())
                    current_chunk = current_chunk[chunk_size - chunk_overlap:]

        if current_chunk:
            chunks.append(current_chunk.strip())

        return chunks

    def add_document(self, path: str, title: Optional[str] = None) -> dict:
        """添加文档到知识库。

        Args:
            path: 文档路径（文件）
            title: 文档标题（可选，默认使用文件名）

        Returns:
            操作结果字典

        安全：文件路径必须解析到知识库目录内（防止通过绝对路径
        读取任意系统文件，如 ~/.devai/.env）。
        """
        path_obj = Path(path)

        # 路径穿越防御：本地路径必须解析到知识库目录内
        try:
            resolved = path_obj.expanduser().resolve()
        except OSError:
            return {"success": False, "error": f"无法解析路径：{path}"}
        kb_resolved = self.kb_dir.resolve()
        if not (resolved == kb_resolved or kb_resolved in resolved.parents):
            return {
                "success": False,
                "error": f"仅允许添加知识库目录内的文件（{self.kb_dir}）",
            }

        if not path_obj.exists():
            return {"success": False, "error": f"文件不存在：{path}"}

        # 读取内容
        try:
            if path_obj.suffix.lower() == ".pdf":
                # PDF 需要额外依赖
                return {"success": False, "error": "PDF 需要安装 pdfplumber 库"}
            elif path_obj.suffix.lower() in (".md", ".markdown", ".txt", ".py", ".js", ".ts"):
                content = path_obj.read_text(encoding="utf-8")
            else:
                content = path_obj.read_text(encoding="utf-8")
        except Exception as e:
            return {"success": False, "error": f"读取文件失败：{e}"}

        # 生成文档 ID
        doc_id = self._generate_doc_id(str(path_obj.absolute()))

        # 创建或更新文档
        if doc_id in self._documents:
            doc = self._documents[doc_id]
            doc.content = content
            doc.path = str(path_obj.absolute())
            doc.updated_at = datetime.now().isoformat()
        else:
            doc = Document(
                id=doc_id,
                path=str(path_obj.absolute()),
                title=title or path_obj.stem,
                content=content,
            )

        # 提示词注入防线：入库前扫描，命中则拒绝（防污染知识库）
        from devai.security.prompt_guard import scan_injection

        inj_hit = scan_injection(content)
        if inj_hit:
            logger.warning("知识库入库被注入扫描拦截 (doc=%s, hit=%s)", doc_id, inj_hit)
            return {
                "success": False,
                "error": f"内容检测到疑似提示注入模式 ({inj_hit})，已拒绝入库",
            }

        # 分块
        doc.chunks = self._split_text(content)
        doc.metadata = {
            "file_size": path_obj.stat().st_size,
            "chunk_count": len(doc.chunks),
            "file_type": path_obj.suffix,
        }

        self._documents[doc_id] = doc
        self._save_index()

        return {
            "success": True,
            "doc_id": doc_id,
            "title": doc.title,
            "chunks": len(doc.chunks),
            "message": f"已添加文档：{doc.title}（{len(doc.chunks)} 个分块）"
        }

    def add_text(self, content: str, title: str = "") -> dict:
        """直接将文本内容加入知识库（前端文件上传等场景）。

        Args:
            content: 文本内容。
            title: 文档标题（用于生成稳定 doc_id，空则按内容哈希）。

        Returns:
            操作结果字典。
        """
        content = (content or "").strip()
        if not content:
            return {"success": False, "error": "内容为空"}

        title = (title or "").strip()
        if not title:
            # 用内容前 20 字作标题
            title = content[:20].strip().replace("\n", " ")

        # 生成稳定 doc_id：优先按标题，避免重复添加同一文档。
        # 标题相同但内容不同的文档视为不同文档，避免互相覆盖。
        if title:
            base_doc_id = self._generate_doc_id(title)
            existing = self._documents.get(base_doc_id)
            if existing is not None and existing.content.strip() == content.strip():
                doc_id = base_doc_id  # 完全相同的内容 → 复用原 doc_id（更新）
            elif existing is not None:
                # 标题相同、内容不同 → 追加内容哈希，生成独立 doc_id
                content_hash = hashlib.md5(content.encode()).hexdigest()[:8]
                doc_id = f"{base_doc_id[:8]}{content_hash}"
            else:
                doc_id = base_doc_id
        else:
            doc_id = hashlib.md5(content.encode()).hexdigest()[:16]

        if doc_id in self._documents:
            doc = self._documents[doc_id]
            doc.content = content
            doc.updated_at = datetime.now().isoformat()
        else:
            doc = Document(
                id=doc_id,
                path=f"<memory:{title}>",
                title=title,
                content=content,
            )

        # 提示词注入防线：入库前扫描，命中则拒绝
        from devai.security.prompt_guard import scan_injection

        inj_hit = scan_injection(content)
        if inj_hit:
            logger.warning("知识库 add_text 被注入扫描拦截 (doc=%s, hit=%s)", doc_id, inj_hit)
            return {
                "success": False,
                "error": f"内容检测到疑似提示注入模式 ({inj_hit})，已拒绝入库",
            }

        doc.chunks = self._split_text(content)
        doc.metadata = {
            "file_size": len(content.encode("utf-8")),
            "chunk_count": len(doc.chunks),
            "file_type": ".text",
            "source": "upload",
        }

        self._documents[doc_id] = doc
        self._save_index()

        return {
            "success": True,
            "doc_id": doc_id,
            "title": doc.title,
            "chunks": len(doc.chunks),
            "message": f"已添加内容：{doc.title}（{len(doc.chunks)} 个分块）"
        }

    def remove_document(self, doc_id: str) -> dict:
        """从知识库移除文档。

        Args:
            doc_id: 文档 ID

        Returns:
            操作结果字典
        """
        if doc_id not in self._documents:
            return {"success": False, "error": f"文档不存在：{doc_id}"}

        doc = self._documents.pop(doc_id)
        self._save_index()

        return {
            "success": True,
            "title": doc.title,
            "message": f"已移除文档：{doc.title}"
        }

    def is_empty(self) -> bool:
        """知识库是否为空（无任何文档）。_rag_build 用它短路，省掉空检索。"""
        return not self._documents

    def list_documents(self) -> List[dict]:
        """列出所有文档。

        Returns:
            文档信息列表
        """
        return [
            {
                "id": doc.id,
                "title": doc.title,
                "path": doc.path,
                "chunks": len(doc.chunks),
                "created_at": doc.created_at,
                "updated_at": doc.updated_at,
                "metadata": doc.metadata,
            }
            for doc in self._documents.values()
        ]

    @staticmethod
    def _tokenize(text: str) -> List[str]:
        """对查询文本做轻量分词，支持中英文混合。

        英文按单词切分，中文按「重叠双字二元组」切分。
        例如「知识库里有什么」→ 知识/识库/库里/里有/有什/什么，
        这样任意相邻两字都能参与匹配，显著提升中文召回率。

        Args:
            text: 原始文本

        Returns:
            分词后的 token 列表（长度 >= 2 才保留）
        """
        text = text.lower()
        tokens: List[str] = []

        # 英文单词 / 数字 / 下划线
        tokens.extend(re.findall(r"[a-z0-9_]{2,}", text))

        # 中文双字二元组（重叠，避免遗漏单字结尾）
        chinese_chars = re.findall(r"[一-鿿]", text)
        if len(chinese_chars) >= 2:
            tokens.extend(
                chinese_chars[i] + chinese_chars[i + 1]
                for i in range(len(chinese_chars) - 1)
            )

        return tokens

    def search(self, query: str, top_k: int = 5) -> List[dict]:
        """搜索知识库内容（中英文关键词匹配）。

        Args:
            query: 搜索关键词
            top_k: 返回最相关的 K 个结果

        Returns:
            搜索结果列表
        """
        if not self._documents:
            return []

        # 中英文分词后匹配，提升中文召回率
        query_terms = self._tokenize(query)
        if not query_terms:
            return []

        results = []

        for doc in self._documents.values():
            # 预过滤：整篇文档小写后不包含任何查询词则直接跳过，
            # 避免对无关文档逐块做子串匹配（大知识库下性能差异明显）。
            full_lower = doc.content.lower()
            if not any(term in full_lower for term in query_terms):
                continue

            # 计算相关性分数
            score = 0
            matched_chunks = []

            for chunk in doc.chunks:
                chunk_lower = chunk.lower()
                chunk_score = sum(1 for term in query_terms if term in chunk_lower)
                if chunk_score > 0:
                    score += chunk_score
                    matched_chunks.append(chunk)

            if score > 0:
                results.append({
                    "doc_id": doc.id,
                    "title": doc.title,
                    "score": score,
                    "matched_chunks": matched_chunks[:3],  # 最多返回 3 个匹配块
                    "metadata": doc.metadata,
                })

        # 按分数排序
        results.sort(key=lambda x: x["score"], reverse=True)
        return results[:top_k]

    def search_enhanced(self, query: str, top_k: int = 5) -> str:
        """搜索并返回格式化的结果。

        Args:
            query: 搜索关键词
            top_k: 返回结果数

        Returns:
            格式化搜索结果字符串
        """
        results = self.search(query, top_k)

        if not results:
            return f"未找到与 \"{query}\" 相关的内容"

        lines = [f"📚 知识库搜索结果（查询：{query}）\n"]

        for i, r in enumerate(results, 1):
            lines.append(f"**{i}. {r['title']}**（相关性：{r['score']}）")
            for chunk in r.get("matched_chunks", []):
                preview = chunk[:200].strip()
                lines.append(f"   > {preview}...")
            lines.append("")

        return "\n".join(lines)

    def get_stats(self) -> dict:
        """获取知识库统计信息。

        Returns:
            统计信息字典
        """
        total_chunks = sum(len(doc.chunks) for doc in self._documents.values())
        total_size = sum(doc.metadata.get("file_size", 0) for doc in self._documents.values())

        return {
            "document_count": len(self._documents),
            "total_chunks": total_chunks,
            "total_size_kb": round(total_size / 1024, 2),
            "kb_dir": str(self.kb_dir),
        }


# 全局引擎缓存（按租户隔离）
_rag_engines: Dict[str, RAGEngine] = {}


def get_rag_engine(tenant_id: str = "default") -> RAGEngine:
    """获取指定租户的 RAG 引擎单例。

    所有租户（含 default）统一使用标准路径：
    ``<devai_home>/data/knowledge/tenants/<safe>/knowledge_base``

    Args:
        tenant_id: 租户 ID。

    Returns:
        该租户对应的 RAGEngine 实例。
    """
    global _rag_engines
    engine = _rag_engines.get(tenant_id)
    if engine is None:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in tenant_id)[:64]
        kb_dir = get_data_dir() / "knowledge" / "tenants" / safe / "knowledge_base"
        engine = RAGEngine(kb_dir)
        _rag_engines[tenant_id] = engine

        # 迁移提示：标准路径为空但旧 default 知识库仍存在
        if tenant_id == "default":
            legacy = DEFAULT_KNOWLEDGE_BASE_DIR
            if legacy.is_dir() and not any(legacy.iterdir()):
                legacy = legacy  # 空目录，无需迁移
            elif legacy.is_dir():
                logger.warning(
                    "检测到旧知识库 %s 仍存在。"
                    "请运行 `python -m devai.scripts.migrate_default_tenant` 迁移数据。",
                    legacy,
                )
    return engine
