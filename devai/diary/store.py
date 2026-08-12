"""每日日记存储 — 每租户目录下按日期存 JSON 文件。

数据形态：``<diary_dir>/tenants/<safe_tenant>/<YYYY-MM-DD>.json``，每天一个文件。

单条条目结构::

    {
        "date": "2026-08-11",
        "content": "用户手写的日记（markdown）",
        "mood": "",
        "ai_summary": "AI 生成的总结 + 建议",
        "key_points": ["关键点1", "关键点2"],
        "analyzed_at": "2026-08-11T21:05:00+08:00",
        "updated_at": "2026-08-11T21:05:00+08:00",
    }

线程安全：写操作走 ``utils.save_json``（原子替换），读操作 ``utils.load_json``。
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Optional

from devai.utils import load_json, save_json

logger = logging.getLogger(__name__)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class DiaryStore:
    """每日日记存储（租户目录内按日期 JSON 文件）。"""

    def __init__(self, diary_dir: Path) -> None:
        """初始化 DiaryStore。

        Args:
            diary_dir: 该租户的日记目录（``<diary_dir>/tenants/<safe>/``）。
        """
        self._dir = Path(diary_dir)
        self._dir.mkdir(parents=True, exist_ok=True)

    # ── 内部 ──

    def _path(self, date: str) -> Path:
        return self._dir / f"{date}.json"

    @staticmethod
    def _validate_date(date: str) -> str:
        if not _DATE_RE.match(date):
            raise ValueError(f"日期格式必须为 YYYY-MM-DD: {date!r}")
        return date

    # ── 读写 ──

    def get(self, date: str) -> Optional[dict]:
        """读取某天的日记，不存在返回 None。"""
        self._validate_date(date)
        data = load_json(self._path(date))
        if not isinstance(data, dict):
            return None
        data.setdefault("date", date)
        data.setdefault("content", "")
        data.setdefault("mood", "")
        data.setdefault("ai_summary", "")
        data.setdefault("key_points", [])
        return data

    def get_or_empty(self, date: str) -> dict:
        """读取某天日记；不存在返回空模板（不落盘）。"""
        entry = self.get(date)
        if entry is not None:
            return entry
        return {
            "date": self._validate_date(date),
            "content": "",
            "mood": "",
            "ai_summary": "",
            "key_points": [],
            "updated_at": "",
        }

    def upsert(self, date: str, entry: dict) -> dict:
        """写入/更新某天日记（与已有内容合并，保留 AI 生成字段）。

        Args:
            date: 日期 YYYY-MM-DD。
            entry: 要合并的字段（content / mood / ai_summary / key_points 等）。

        Returns:
            合并后的完整条目。
        """
        self._validate_date(date)
        existing = self.get(date) or {"date": date, "key_points": []}
        merged = dict(existing)
        for k, v in entry.items():
            if v is not None:
                merged[k] = v
        merged["date"] = date
        merged.setdefault("content", "")
        merged.setdefault("mood", "")
        merged.setdefault("ai_summary", "")
        merged.setdefault("key_points", [])
        if not merged.get("updated_at"):
            from devai.cron.tz import local_now
            merged["updated_at"] = local_now().isoformat()
        save_json(self._path(date), merged)
        return merged

    def delete(self, date: str) -> bool:
        """删除某天日记。存在并删除返回 True。"""
        self._validate_date(date)
        p = self._path(date)
        if not p.is_file():
            return False
        try:
            p.unlink()
            return True
        except OSError:
            return False

    # ── 列表 ──

    def list_dates(self) -> list[str]:
        """所有有日记的日期（倒序，最新在前）。"""
        dates = [p.stem for p in self._dir.glob("*.json") if _DATE_RE.match(p.stem)]
        return sorted(dates, reverse=True)

    def list_recent(self, limit: int = 30) -> list[dict]:
        """最近 N 天日记（含内容摘要，供列表展示）。"""
        dates = self.list_dates()[:limit]
        out: list[dict] = []
        for d in dates:
            entry = self.get(d)
            if entry is None:
                continue
            content = str(entry.get("content") or "")
            excerpt = content[:80].replace("\n", " ") + ("…" if len(content) > 80 else "")
            out.append({
                "date": d,
                "excerpt": excerpt,
                "has_content": bool(content.strip()),
                "analyzed": bool(entry.get("ai_summary") or entry.get("key_points")),
            })
        return out
