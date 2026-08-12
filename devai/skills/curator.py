"""技能 curator — 后台生命周期维护（参考 Hermes agent/curator.py）。

扫描长期未使用的技能并归档到 ``.archive/``（``delete_skill`` 已实现归档，
且 ``.archive`` 对 ``skills_list`` 自动隐藏 → 归档后模型不再看到）。

触发：定时守护线程（间隔 ``DEVAI_SKILL_CURATE_INTERVAL_HOURS``，默认 6h）。
范围：**所有**长期未用（默认 30 天，``stale_days``）的技能——按用户决策
不限定 agent_created。安全阀：``DEVAI_SKILL_CURATE_ENABLED=0`` 可整体关闭。

镜像 ``devai/memory/maintenance.py`` 的守护线程模式（分段睡眠便于快速停止）。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from devai.utils import get_skills_dir

logger = logging.getLogger(__name__)

# 默认 30 天未使用视为 stale（对应 Hermes DEFAULT_STALE_AFTER_DAYS=30）
DEFAULT_STALE_DAYS = 30
# 默认每 6 小时检查一次（对应 Hermes curator.interval_hours，这里更频繁便于观察）
DEFAULT_INTERVAL_HOURS = 6
# 分段睡眠粒度（秒），便于快速停止线程
_SLEEP_SLICE = 5


def _curate_enabled() -> bool:
    """curator 总开关（DEVAI_SKILL_CURATE_ENABLED，默认开）。"""
    return os.environ.get("DEVAI_SKILL_CURATE_ENABLED", "1").strip().lower() in (
        "1", "true", "yes", "on", "",
    )


def _interval_hours() -> int:
    try:
        return max(1, int(os.environ.get("DEVAI_SKILL_CURATE_INTERVAL_HOURS", str(DEFAULT_INTERVAL_HOURS))))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_HOURS


def _list_skill_roots() -> list[Path]:
    """列出所有技能根目录：全局 + 每租户 tenants/*。"""
    roots = [get_skills_dir()]
    tenants_dir = get_skills_dir() / "tenants"
    if tenants_dir.is_dir():
        roots.extend(
            p for p in sorted(tenants_dir.iterdir()) if p.is_dir()
        )
    return roots


def _usage_path(root: Path) -> Path:
    """技能根的 usage.json 路径。"""
    return root / ".usage.json"


def _curate_root(root: Path, stale_days: int) -> dict[str, Any]:
    """归档单个技能根下的 stale 技能。返回 {archived: [names], skipped: n}。"""
    from devai.skills import usage as skill_usage
    from devai.skills.manager import delete_skill

    usage_path = _usage_path(root)
    if not usage_path.is_file():
        return {"archived": [], "skipped": 0}
    stale = skill_usage.list_stale_skills(usage_path, stale_days=stale_days)
    if not stale:
        return {"archived": [], "skipped": 0}

    archived: list[str] = []
    skipped = 0
    for name in stale:
        # 技能目录必须真实存在才归档（usage 记录可能残留）
        if not (root / name).is_dir():
            skipped += 1
            continue
        try:
            result = delete_skill(name=name, skills_dir=root)
            if result.get("success"):
                skill_usage.mark_archived(name, usage_path)
                archived.append(name)
                logger.info("curator: 归档 stale 技能 '%s' (%s)", name, root)
            else:
                skipped += 1
                logger.debug("curator: 归档失败 %s: %s", name, result.get("error"))
        except Exception:
            logger.exception("curator: 归档技能 %s 异常", name)
            skipped += 1
    return {"archived": archived, "skipped": skipped}


class SkillCurator:
    """后台技能归档守护线程。"""

    def __init__(self, *, stale_days: int = DEFAULT_STALE_DAYS) -> None:
        self._stale_days = stale_days
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._thread = threading.Thread(
                target=self._loop, name="devai-skill-curator", daemon=True,
            )
            self._thread.start()
            logger.info("技能 curator 线程已启动（间隔 %dh）", _interval_hours())

    def stop(self) -> None:
        with self._lock:
            self._running = False
        if self._thread is not None:
            self._thread.join(timeout=10)

    def _loop(self) -> None:
        # 启动后等一个间隔再首跑（避免每次服务启动都立刻归档一批）
        interval_s = _interval_hours() * 3600
        _elapsed = 0.0
        while self._running:
            time.sleep(_SLEEP_SLICE)
            _elapsed += _SLEEP_SLICE
            if _elapsed < interval_s:
                continue
            _elapsed = 0.0
            try:
                self._maybe_curate()
            except Exception:
                logger.exception("技能 curator tick 异常")

    def _maybe_curate(self) -> None:
        """归档所有技能根下的 stale 技能。"""
        if not _curate_enabled():
            return
        total: list[str] = []
        for root in _list_skill_roots():
            try:
                r = _curate_root(root, self._stale_days)
                total.extend(r["archived"])
            except Exception:
                logger.exception("curator: 技能根 %s 处理异常", root)
        if total:
            logger.info("curator: 本轮归档 %d 个技能: %s", len(total), ", ".join(total))


# ── 全局单例 ──────────────────────────────────────────────────────

_curator: Optional[SkillCurator] = None
_curator_lock = threading.Lock()


def get_curator() -> SkillCurator:
    global _curator
    if _curator is None:
        with _curator_lock:
            if _curator is None:
                _curator = SkillCurator()
    return _curator


def start_curator() -> SkillCurator:
    c = get_curator()
    c.start()
    return c


def stop_curator() -> None:
    c = get_curator()
    c.stop()
