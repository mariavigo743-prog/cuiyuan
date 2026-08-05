"""技能使用统计与遥测。

参考 Hermes tools/skill_usage.py。

追踪每个技能的使用情况：
  - view_count: 被查看的次数 (skill_view 调用)
  - use_count: 被实际使用的次数 (tool invoke)
  - patch_count: 被编辑的次数
  - last_activity_at: 最后一次活动时间 (ISO 8601)
  - agent_created: 是否由 Agent 自动创建

数据持久化为 JSON 文件，按技能名索引。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ── Public singleton ────────────────────────────────────────────
# Module-level tracker for convenience imports (e.g., usage_tracker.get_entry(...))
# The instance is created lazily; most callers should use the module-level functions
# directly, which accept a usage_path parameter and manage their own cache.

_usage_tracker_instance: "UsageTracker | None" = None

# In-memory cache for module-level functions (avoids excessive disk I/O)
_lock = threading.Lock()
_cache: dict[str, Any] | None = None
_cache_path: Path | None = None


class UsageTracker:
    """Convenience wrapper that binds a usage_path to tracker methods."""

    def __init__(self, usage_path: Path) -> None:
        self._path = usage_path

    def get_entry(self, skill_name: str) -> dict[str, Any] | None:
        return get_usage_entry(skill_name, self._path)

    def bump_view(self, skill_name: str) -> None:
        bump_view(skill_name, self._path)

    def bump_use(self, skill_name: str) -> None:
        bump_use(skill_name, self._path)

    def bump_patch(self, skill_name: str) -> None:
        bump_patch(skill_name, self._path)

    def mark_agent_created(self, skill_name: str) -> None:
        mark_agent_created(skill_name, self._path)

    def is_agent_created(self, skill_name: str) -> bool:
        return is_agent_created(skill_name, self._path)

    def list_stale(self, stale_days: int = 30) -> list[str]:
        return list_stale_skills(self._path, stale_days)

    def get_last_activity(self, skill_name: str) -> str | None:
        return get_last_activity(skill_name, self._path)


def get_usage_tracker(usage_path: Path | None = None) -> UsageTracker:
    """Return (or create) a UsageTracker bound to *usage_path*.

    When called without arguments the default skills dir is used.
    """
    global _usage_tracker_instance
    if _usage_tracker_instance is not None and usage_path is None:
        return _usage_tracker_instance
    if usage_path is None:
        from devai.utils import get_skills_dir
        usage_path = get_skills_dir() / ".usage.json"
    tracker = UsageTracker(usage_path)
    if usage_path is not None and _usage_tracker_instance is None:
        _usage_tracker_instance = tracker
    return tracker


# Backwards-compatible alias
usage_tracker: UsageTracker  # set lazily via __getattr__


def _now_iso() -> str:
    """Return current UTC time as ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _default_entry(skill_name: str) -> dict[str, Any]:
    """Return a default usage entry for a new skill."""
    now = _now_iso()
    return {
        "name": skill_name,
        "view_count": 0,
        "use_count": 0,
        "patch_count": 0,
        "edit_count": 0,
        "last_activity_at": now,
        "created_at": now,
        "agent_created": False,
    }


def _invalidate_cache() -> None:
    """Clear the in-memory cache (call after writes)."""
    global _cache, _cache_path
    with _lock:
        _cache = None
        _cache_path = None


def _get_cache(usage_path: Path) -> dict[str, Any]:
    """Get cached usage data, loading from disk if needed.

    Thread-safe.
    """
    global _cache, _cache_path
    with _lock:
        if _cache is not None and _cache_path == usage_path:
            return _cache

    data = _load_from_disk(usage_path)
    with _lock:
        _cache = data
        _cache_path = usage_path
    return data


def _load_from_disk(usage_path: Path) -> dict[str, Any]:
    """Load usage data from the JSON file.

    Returns an empty dict if the file doesn't exist or is corrupt.
    """
    if not usage_path.is_file():
        return {}

    try:
        raw = usage_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            logger.warning("Usage file %s contains non-dict data, resetting", usage_path)
            return {}
        return data
    except json.JSONDecodeError as exc:
        logger.warning("Usage file %s is corrupted: %s. Starting fresh.", usage_path, exc)
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Cannot read usage file %s: %s", usage_path, exc)
        return {}


def _flush(usage_path: Path, data: dict[str, Any]) -> None:
    """Write usage data to disk atomically.

    Uses tempfile + rename for atomicity.
    """
    try:
        usage_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    import tempfile

    try:
        fd, tmp = tempfile.mkstemp(
            dir=str(usage_path.parent),
            prefix=".usage_",
            suffix=".json",
            text=True,
        )
        try:
            with open(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
            Path(tmp).replace(usage_path)
        except Exception:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except OSError as exc:
        logger.error("Failed to write usage file %s: %s", usage_path, exc)


# ── Public API ────────────────────────────────────────────────────────────────


def load_usage(usage_path: Path) -> dict[str, Any]:
    """Load all usage statistics.

    Returns a dict keyed by skill name, each value being the usage entry.
    """
    return _get_cache(usage_path)


def save_usage(usage_path: Path, data: dict[str, Any]) -> None:
    """Persist usage data to disk and update the cache."""
    _flush(usage_path, data)
    global _cache, _cache_path
    with _lock:
        _cache = data
        _cache_path = usage_path


def bump_view(skill_name: str, usage_path: Path) -> None:
    """Increment view_count for a skill.

    Called when skill_view() is used to view a skill's full content.
    """
    data = _get_cache(usage_path)
    entry = data.get(skill_name)
    if entry is None:
        entry = _default_entry(skill_name)
        data[skill_name] = entry
    entry["view_count"] = entry.get("view_count", 0) + 1
    entry["last_activity_at"] = _now_iso()
    save_usage(usage_path, data)


def bump_use(skill_name: str, usage_path: Path) -> None:
    """Increment use_count for a skill.

    Called when a skill tool is actually invoked/executed.
    """
    data = _get_cache(usage_path)
    entry = data.get(skill_name)
    if entry is None:
        entry = _default_entry(skill_name)
        data[skill_name] = entry
    entry["use_count"] = entry.get("use_count", 0) + 1
    entry["last_activity_at"] = _now_iso()
    save_usage(usage_path, data)


def bump_patch(skill_name: str, usage_path: Path) -> None:
    """Increment patch_count for a skill.

    Called when patch_skill() is used to edit a skill.
    """
    data = _get_cache(usage_path)
    entry = data.get(skill_name)
    if entry is None:
        entry = _default_entry(skill_name)
        data[skill_name] = entry
    entry["patch_count"] = entry.get("patch_count", 0) + 1
    entry["last_activity_at"] = _now_iso()
    save_usage(usage_path, data)


def bump_edit(skill_name: str, usage_path: Path) -> None:
    """Increment edit_count for a skill.

    Called when edit_skill() is used for a full rewrite.
    """
    data = _get_cache(usage_path)
    entry = data.get(skill_name)
    if entry is None:
        entry = _default_entry(skill_name)
        data[skill_name] = entry
    entry["edit_count"] = entry.get("edit_count", 0) + 1
    entry["last_activity_at"] = _now_iso()
    save_usage(usage_path, data)


def mark_agent_created(skill_name: str, usage_path: Path) -> None:
    """Mark a skill as having been created by the Agent.

    Call this after create_skill() with agent_created=True.
    """
    data = _get_cache(usage_path)
    entry = data.get(skill_name)
    if entry is None:
        entry = _default_entry(skill_name)
        data[skill_name] = entry
    entry["agent_created"] = True
    entry["last_activity_at"] = _now_iso()
    save_usage(usage_path, data)


def is_agent_created(skill_name: str, usage_path: Path) -> bool:
    """Check whether a skill was created by the Agent."""
    data = _get_cache(usage_path)
    entry = data.get(skill_name)
    if entry is None:
        return False
    return bool(entry.get("agent_created", False))


def get_last_activity(skill_name: str, usage_path: Path) -> Optional[str]:
    """Get the last activity timestamp for a skill (ISO 8601 string).

    Returns None if the skill has no usage record.
    """
    data = _get_cache(usage_path)
    entry = data.get(skill_name)
    if entry is None:
        return None
    return entry.get("last_activity_at")


def get_usage_entry(skill_name: str, usage_path: Path) -> Optional[dict[str, Any]]:
    """Get the full usage entry for a skill, or None if not found."""
    data = _get_cache(usage_path)
    return data.get(skill_name)


def mark_archived(skill_name: str, usage_path: Path) -> None:
    """Mark a skill as archived in usage tracking.

    Sets an archived_at timestamp.
    """
    data = _get_cache(usage_path)
    entry = data.get(skill_name)
    if entry is None:
        entry = _default_entry(skill_name)
        data[skill_name] = entry
    entry["archived_at"] = _now_iso()
    entry["last_activity_at"] = _now_iso()
    save_usage(usage_path, data)


def list_stale_skills(usage_path: Path, stale_days: int = 30) -> list[str]:
    """Return names of skills that haven't been active for stale_days or more.

    Skills without usage records are not considered stale.
    """
    from datetime import timedelta

    data = _get_cache(usage_path)
    cutoff = datetime.now(timezone.utc) - timedelta(days=stale_days)
    stale: list[str] = []

    for name, entry in data.items():
        last_activity = entry.get("last_activity_at")
        if last_activity is None:
            continue
        try:
            last_dt = datetime.fromisoformat(last_activity)
            if last_dt < cutoff:
                stale.append(name)
        except (ValueError, TypeError):
            continue

    return stale


def reset_usage(usage_path: Path) -> None:
    """Reset all usage data (useful for testing)."""
    save_usage(usage_path, {})
