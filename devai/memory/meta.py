"""记忆元数据侧车 — 为 § 分隔的纯文本记忆补充结构化信息。

现有 ``MemoryStore`` 只存纯文本条目（MEMORY.md / USER.md），无法回答：
- 这条记忆是什么时候记的？
- 是用户手动加的还是学习复盘自动提炼的？
- 上次被用到是什么时候（用于过期降权）？

本模块用一个并行的 ``meta.json`` 记录每条记忆的元数据，以
``(target, content)`` 为键，纯文本存储完全不受影响（向后兼容）。

元数据字段:
- ``created_at``: 创建时间
- ``last_accessed_at``: 最近一次被注入系统提示词的时间（热度）
- ``source``: ``manual``（手动）/ ``learning``（学习复盘）/ ``consolidation``（每日整理）
- ``weight``: 权重 1-5（默认 3），用户可调，影响排序
- ``pinned``: 用户固定，永不过期降权
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from devai.utils import atomic_replace

logger = logging.getLogger(__name__)

META_FILENAME = "meta.json"

# 来源
SOURCE_MANUAL = "manual"
SOURCE_LEARNING = "learning"
SOURCE_CONSOLIDATION = "consolidation"

# 冷记忆阈值（天）—— 超过此天数未访问且未固定则标记为冷记忆
COLD_ACCESS_DAYS = 90

DEFAULT_WEIGHT = 3

# ── 重要性评分权重（P0 重要性驱动的淘汰） ───────────────────────────────
# score = weight_norm*WEIGHT_W + heat*HEAT_W + recency*RECENCY_W
# - weight_norm = weight/5（用户手动权重，1-5）
# - heat = min(1.0, access_count/HEAT_SATURATION)（访问频率，饱和于 10 次）
# - recency = max(0, 1 - 天数/COLD_ACCESS_DAYS)（时间衰减）
IMPORTANCE_WEIGHT_W = 0.4
IMPORTANCE_HEAT_W = 0.35
IMPORTANCE_RECENCY_W = 0.25
HEAT_SATURATION = 10


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _make_chain_id(content: str) -> str:
    """生成稳定记忆链 ID（内容哈希，replace 前后由 rekey 保持）。"""
    import hashlib

    return hashlib.md5(content.strip().encode("utf-8")).hexdigest()[:12]


class MemoryMetaStore:
    """记忆元数据存储（线程安全，原子写入）。

    用法::

        meta = MemoryMetaStore(tenant_memories_dir)
        meta.touch("memory", "用户偏好 Python")   # 更新最近访问时间
        meta.set_weight("memory", "用户偏好 Python", 5)
        entry = meta.get("memory", "用户偏好 Python")
    """

    def __init__(self, home_dir: Path) -> None:
        self._path = Path(home_dir) / META_FILENAME
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, dict[str, Any]]] = {
            "memory": {}, "user": {},
        }
        self._load()

    # ── 加载 / 保存 ────────────────────────────────────────────────

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            entries = raw.get("entries", raw)  # 兼容 {entries: {...}} 结构
            self._data["memory"] = entries.get("memory", {})
            self._data["user"] = entries.get("user", {})
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("加载记忆元数据失败: %s", e)

    def _save(self) -> None:
        content = json.dumps(
            {"version": 1, "entries": self._data}, ensure_ascii=False, indent=2,
        )
        try:
            atomic_replace(self._path, content + "\n")
        except OSError as e:
            logger.warning("保存记忆元数据失败: %s", e)

    # ── 键管理 ─────────────────────────────────────────────────────

    @staticmethod
    def _key(content: str) -> str:
        return content.strip()

    def _bucket(self, target: str) -> dict[str, dict[str, Any]]:
        t = target.strip().lower()
        if t not in ("memory", "user"):
            raise ValueError(f"target 必须是 'memory' 或 'user'，收到: {t!r}")
        return self._data[t]

    # ── 查询 ───────────────────────────────────────────────────────

    def get(self, target: str, content: str) -> Optional[dict[str, Any]]:
        """获取某条记忆的元数据（不存在返回 None）。"""
        with self._lock:
            entry = self._bucket(target).get(self._key(content))
            return dict(entry) if entry else None

    def list(self, target: str) -> dict[str, dict[str, Any]]:
        """列出某类全部元数据（content → meta 映射的副本）。"""
        with self._lock:
            return {k: dict(v) for k, v in self._bucket(target).items()}

    def all(self) -> dict[str, dict[str, dict[str, Any]]]:
        """列出全部元数据（memory / user 两个桶）。"""
        return {"memory": self.list("memory"), "user": self.list("user")}

    # ── 写入 ───────────────────────────────────────────────────────

    def ensure(self, target: str, content: str, *, source: str = SOURCE_MANUAL) -> None:
        """确保某条记忆有元数据；没有则创建（不覆盖已有）。

        元数据字段（含 P0 重要性 / P0 版本化新增）:
        - ``access_count``: 访问次数（每次 touch 自增），用于热度归一化
        - ``chain_id``: 稳定记忆链 ID（replace 前后不变，版本历史按它组织）
        - ``keep_history``: 是否保留完整版本历史（默认 False 只留最新旧值）
        - ``archived``: 是否已降级到 archive 层（二级存储）
        """
        key = self._key(content)
        if not key:
            return
        with self._lock:
            bucket = self._bucket(target)
            if key not in bucket:
                bucket[key] = {
                    "created_at": _now_iso(),
                    "last_accessed_at": _now_iso(),
                    "source": source,
                    "weight": DEFAULT_WEIGHT,
                    "pinned": False,
                    "access_count": 0,
                    "chain_id": _make_chain_id(content),
                    "keep_history": False,
                    "archived": False,
                }
                self._save()

    def touch(self, target: str, content: str) -> None:
        """更新某条记忆的最近访问时间 + 访问计数（memory_search 命中时调用）。"""
        key = self._key(content)
        if not key:
            return
        with self._lock:
            bucket = self._bucket(target)
            if key in bucket:
                bucket[key]["last_accessed_at"] = _now_iso()
                bucket[key]["access_count"] = int(bucket[key].get("access_count", 0)) + 1
            # 不存在的条目由 ensure 兜底创建；这里只更新已有

    def touch_all(self, target: str, entries: list[str]) -> None:
        """批量更新最近访问时间 + 访问计数。"""
        with self._lock:
            bucket = self._bucket(target)
            changed = False
            for content in entries:
                key = self._key(content)
                if key and key in bucket:
                    bucket[key]["last_accessed_at"] = _now_iso()
                    bucket[key]["access_count"] = int(bucket[key].get("access_count", 0)) + 1
                    changed = True
            if changed:
                self._save()

    def set_weight(self, target: str, content: str, weight: int) -> None:
        """设置记忆权重（1-5）。"""
        weight = max(1, min(5, int(weight)))
        with self._lock:
            bucket = self._bucket(target)
            key = self._key(content)
            if key in bucket:
                bucket[key]["weight"] = weight
                self._save()

    def set_pinned(self, target: str, content: str, pinned: bool) -> None:
        """设置记忆是否固定（固定则永不过期降权）。"""
        with self._lock:
            bucket = self._bucket(target)
            key = self._key(content)
            if key in bucket:
                bucket[key]["pinned"] = bool(pinned)
                self._save()

    def set_keep_history(self, target: str, content: str, keep: bool) -> None:
        """设置是否保留完整版本历史（True 如"工作经历"，False 如"当前地址"）。"""
        with self._lock:
            bucket = self._bucket(target)
            key = self._key(content)
            if key in bucket:
                bucket[key]["keep_history"] = bool(keep)
                self._save()

    def mark_archived(self, target: str, content: str, archived: bool = True) -> None:
        """标记记忆已降级到 archive 层（二级存储）。"""
        with self._lock:
            bucket = self._bucket(target)
            key = self._key(content)
            if key in bucket:
                bucket[key]["archived"] = bool(archived)
                self._save()

    def rekey(self, target: str, old_content: str, new_content: str) -> None:
        """把元数据从旧内容迁移到新内容（replace 后调用）。

        replace 会改变条目内容（旧→新），内容就是元数据的键。迁移后
        chain_id / weight / pinned / keep_history / access_count 全部保留，
        版本历史链不中断（后续 replace 仍追加到同一条链）。
        """
        old = self._key(old_content)
        new = self._key(new_content)
        if not old or not new or old == new:
            return
        with self._lock:
            bucket = self._bucket(target)
            if old in bucket and new not in bucket:
                entry = bucket.pop(old)
                entry["last_accessed_at"] = _now_iso()
                bucket[new] = entry
                self._save()
            elif old in bucket and new in bucket:
                # 新键已有独立元数据（罕见）→ 保留新键，仅补齐 chain_id 链接
                bucket[new].setdefault("chain_id", bucket[old].get("chain_id"))
                self._save()

    def remove(self, target: str, content: str) -> None:
        """删除某条记忆的元数据（记忆本体由 MemoryStore 删除）。"""
        with self._lock:
            bucket = self._bucket(target)
            if self._key(content) in bucket:
                bucket.pop(self._key(content), None)
                self._save()

    def set_source(self, target: str, content: str, source: str) -> None:
        """标记记忆来源。"""
        with self._lock:
            bucket = self._bucket(target)
            key = self._key(content)
            if key in bucket:
                bucket[key]["source"] = source
                self._save()

    # ── 热度排序 / 降权 ─────────────────────────────────────────────

    @staticmethod
    def _is_cold(meta: dict[str, Any], now: str, cold_days: int = COLD_ACCESS_DAYS) -> bool:
        """判断一条记忆是否已"冷"（超过冷阈值未访问且未固定）。"""
        if meta.get("pinned"):
            return False
        try:
            last = datetime.fromisoformat(meta.get("last_accessed_at") or now)
            now_dt = datetime.fromisoformat(now)
            days = (now_dt - last).total_seconds() / 86400
            return days > cold_days
        except (ValueError, TypeError):
            return False

    @staticmethod
    def compute_importance(meta: dict[str, Any], now: Optional[str] = None) -> float:
        """重要性综合评分（P0 淘汰依据）。

        综合四个信号（情感强度/独特性收益低且难量化，暂不做）：
            score = weight_norm*0.4 + 访问热度*0.35 + 时间衰减*0.25

        - ``weight_norm``: 用户手动权重归一化 (weight/5, 1→0.2, 5→1.0)
        - ``access_heat``: 访问频率归一化，饱和于 ``HEAT_SATURATION`` 次
        - ``recency``: 距最近访问的时间衰减，90 天内线性，超 90 天归零

        Returns:
            0.08 ~ 1.0 的浮点分（越低越该淘汰）。
        """
        now = now or _now_iso()
        weight = int(meta.get("weight", DEFAULT_WEIGHT))
        weight_norm = max(1, min(5, weight)) / 5.0

        access_count = int(meta.get("access_count", 0))
        access_heat = min(1.0, access_count / HEAT_SATURATION)

        try:
            last = datetime.fromisoformat(meta.get("last_accessed_at") or meta.get("created_at") or now)
            now_dt = datetime.fromisoformat(now)
            days = max(0.0, (now_dt - last).total_seconds() / 86400)
        except (ValueError, TypeError):
            days = 0.0
        recency = max(0.0, 1.0 - days / COLD_ACCESS_DAYS)

        score = (
            weight_norm * IMPORTANCE_WEIGHT_W
            + access_heat * IMPORTANCE_HEAT_W
            + recency * IMPORTANCE_RECENCY_W
        )
        return round(score, 4)

    def rank_entries(self, target: str, entries: list[str]) -> list[dict[str, Any]]:
        """按热度给记忆条目排序，标注冷记忆。

        Returns:
            ``[{content, weight, pinned, cold}]`` 列表，热在前冷在后，
            同热度按权重降序，权重相同按创建时间升序。
        """
        with self._lock:
            bucket = self._bucket(target)
            now = _now_iso()
            enriched: list[dict[str, Any]] = []
            for content in entries:
                meta = bucket.get(self._key(content)) or {
                    "created_at": now, "last_accessed_at": now,
                    "weight": DEFAULT_WEIGHT, "pinned": False,
                }
                enriched.append({
                    "content": content,
                    "weight": meta.get("weight", DEFAULT_WEIGHT),
                    "pinned": bool(meta.get("pinned", False)),
                    "cold": self._is_cold(meta, now),
                    "created_at": meta.get("created_at", ""),
                })

            # 排序：热在前，冷在后；热组按权重降序，冷组也按权重降序
            hot = [e for e in enriched if not e["cold"]]
            cold = [e for e in enriched if e["cold"]]
            hot.sort(key=lambda e: (-e["weight"], e["created_at"]))
            cold.sort(key=lambda e: (-e["weight"], e["created_at"]))
            return hot + cold
