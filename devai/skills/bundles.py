"""技能 Bundles — 把多个技能组织成可一次加载的分组。

参考 Hermes 的技能捆绑（bundles）：
- 一个 bundle 是一组相关的技能（如 "backend-dev" = [fastapi-dev, sql-optimize, api-doc-gen]）
- 通过 ``<devai_home>/bundles.json`` 配置，API 管理（前端可编辑）
- 激活一个 bundle 后，其技能在系统提示词中一起注入

Bundle 结构:

.. code-block:: json

    {
        "bundles": [
            {
                "name": "backend-dev",
                "description": "后端开发工具集",
                "skills": ["fastapi-dev", "sql-optimize", "api-doc-gen"],
                "enabled": true,
                "created_at": "..."
            }
        ]
    }
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from devai.utils import atomic_replace, get_devai_home

logger = logging.getLogger(__name__)

# 单个 bundle 最多技能数
_MAX_SKILLS_PER_BUNDLE = 20


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class BundleStore:
    """技能 bundle 配置存储。

    线程安全：写操作由锁保护。
    """

    def __init__(self, bundles_path: Optional[Path] = None) -> None:
        self._path = bundles_path or (get_devai_home() / "bundles.json")
        self._lock = threading.Lock()
        self._bundles: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self._path.is_file():
            self._bundles = []
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self._bundles = data.get("bundles", [])
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("加载 bundles 配置失败: %s", e)
            self._bundles = []

    def _save(self) -> None:
        data = {"version": "1.0", "bundles": self._bundles}
        content = json.dumps(data, ensure_ascii=False, indent=2)
        atomic_replace(self._path, content + "\n")

    # ── CRUD ────────────────────────────────────────────────────────────────

    def list_bundles(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(b) for b in self._bundles]

    def get_bundle(self, name: str) -> Optional[dict[str, Any]]:
        with self._lock:
            for b in self._bundles:
                if b["name"] == name:
                    return dict(b)
        return None

    def create_bundle(
        self,
        name: str,
        description: str,
        skills: list[str],
        *,
        enabled: bool = True,
    ) -> dict[str, Any]:
        """创建 bundle。

        Raises:
            ValueError: name 已存在或 skills 为空/超限。
        """
        name = name.strip()
        if not name:
            raise ValueError("bundle 名称不能为空")
        if len(skills) > _MAX_SKILLS_PER_BUNDLE:
            raise ValueError(f"单个 bundle 最多 {_MAX_SKILLS_PER_BUNDLE} 个技能")
        if not skills:
            raise ValueError("bundle 至少需要 1 个技能")

        with self._lock:
            if any(b["name"] == name for b in self._bundles):
                raise ValueError(f"bundle '{name}' 已存在")
            bundle: dict[str, Any] = {
                "name": name,
                "description": description or "",
                "skills": skills,
                "enabled": enabled,
                "created_at": _now_iso(),
            }
            self._bundles.append(bundle)
            self._save()
        logger.info("创建 bundle %s (%d skills)", name, len(skills))
        return dict(bundle)

    def update_bundle(self, name: str, updates: dict[str, Any]) -> Optional[dict]:
        """更新 bundle（部分更新）。"""
        with self._lock:
            for b in self._bundles:
                if b["name"] == name:
                    for key in ("description", "skills", "enabled"):
                        if key in updates:
                            b[key] = updates[key]
                    self._save()
                    return dict(b)
        return None

    def delete_bundle(self, name: str) -> bool:
        with self._lock:
            before = len(self._bundles)
            self._bundles = [b for b in self._bundles if b["name"] != name]
            if len(self._bundles) < before:
                self._save()
                logger.info("删除 bundle %s", name)
                return True
        return False


# ── 全局单例 ──────────────────────────────────────────────────────────────────

_bundle_store: Optional[BundleStore] = None
_bundle_store_lock = threading.Lock()


def get_bundle_store() -> BundleStore:
    global _bundle_store
    if _bundle_store is None:
        with _bundle_store_lock:
            if _bundle_store is None:
                _bundle_store = BundleStore()
    return _bundle_store
