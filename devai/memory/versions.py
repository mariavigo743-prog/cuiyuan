"""记忆版本历史 — replace 前的旧值追加到 versions.json。

冲突检测采用版本化方法（保留历史版本同时标记最新版本）：
- ``keep_history=False``（默认，如"当前地址"）：只保留最近一次被替换的旧值，
  避免无意义的历史堆积。
- ``keep_history=True``（如"工作经历"）：保留完整历史版本链，可回溯。

按 ``chain_id`` 组织版本链：meta 侧车为每条记忆分配稳定 chain_id，
replace 前后 meta 通过 :meth:`MemoryMetaStore.rekey` 迁移到新内容，
chain_id 不变 → 后续 replace 继续追加到同一条链。
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Optional

from devai.utils import atomic_replace

logger = logging.getLogger(__name__)

VERSIONS_FILENAME = "versions.json"


class MemoryVersionStore:
    """记忆版本历史存储（线程安全，原子写入）。

    用法::

        versions = MemoryVersionStore(tenant_memories_dir)
        versions.record(chain_id, {"content": old, "new_content": new,
                                   "superseded_at": iso, "source": "manual"},
                        keep_history=True)
        chain = versions.get_versions(chain_id)
    """

    def __init__(self, home_dir: Path) -> None:
        self._path = Path(home_dir) / VERSIONS_FILENAME
        self._lock = threading.Lock()
        self._data: dict[str, list[dict[str, Any]]] = {}
        self._load()

    # ── 加载 / 保存 ────────────────────────────────────────────────

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self._data = raw.get("versions", raw) if isinstance(raw, dict) else {}
            # 规范化：每个 chain 必须是列表
            for k, v in self._data.items():
                if not isinstance(v, list):
                    self._data[k] = [v] if isinstance(v, dict) else []
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("加载记忆版本历史失败: %s", e)

    def _save(self) -> None:
        content = json.dumps(
            {"version": 1, "versions": self._data}, ensure_ascii=False, indent=2,
        )
        try:
            atomic_replace(self._path, content + "\n")
        except OSError as e:
            logger.warning("保存记忆版本历史失败: %s", e)

    # ── 写入 ───────────────────────────────────────────────────────

    def record(
        self,
        chain_id: str,
        entry: dict[str, Any],
        *,
        keep_history: bool = False,
    ) -> None:
        """记录一次版本更替。

        Args:
            chain_id: 记忆链 ID（meta 侧车分配，replace 前后不变）。
            entry: 被替换的旧值，含 ``content`` / ``new_content`` /
                   ``superseded_at`` / ``source``。
            keep_history: True 保留完整链；False 只保留最近一次旧值。
        """
        chain_id = (chain_id or "").strip()
        if not chain_id or not entry:
            return
        with self._lock:
            chain = self._data.setdefault(chain_id, [])
            chain.append(dict(entry))
            if not keep_history:
                # 只保留最近一次被替换的旧值（如"当前地址"只留最新）
                self._data[chain_id] = chain[-1:]
            self._save()

    # ── 查询 ───────────────────────────────────────────────────────

    def get_versions(self, chain_id: str) -> list[dict[str, Any]]:
        """返回某条记忆链的历史版本（按时间升序，旧的在前）。"""
        with self._lock:
            return [dict(v) for v in self._data.get(chain_id or "", [])]

    def all(self) -> dict[str, list[dict[str, Any]]]:
        """全部版本链（chain_id → 版本列表）的副本。"""
        with self._lock:
            return {k: [dict(v) for v in vals] for k, vals in self._data.items()}

    def count(self) -> int:
        """已记录的版本总数。"""
        with self._lock:
            return sum(len(v) for v in self._data.values())
