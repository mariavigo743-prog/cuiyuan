"""记忆维护 — 每日自动整理 + 冲突检测 + 过期降权辅助。

三大职责：
1. **每日整理**（consolidation）— 每天夜里把当天对话提炼成长期记忆，
   与已有记忆去重合并。用 LLM 分析当天会话，产出「新增长期记忆」和
   「疑似冲突」两类结果。
2. **冲突检测** — 新提炼的事实与已有记忆矛盾时，写入 ``conflicts.json``
   标记待确认，不直接覆盖（等用户在仪表盘确认）。
3. **过期降权辅助** — 提供冷记忆统计，供仪表盘展示"哪些记忆该清理了"。

维护线程在应用 lifespan 启动，每 10 分钟检查一次日期变化；跨天且已过
``CONSOLIDATION_HOUR``（默认 2 点）时触发整理，避免打扰用户。

冲突存储: ``<memories_dir>/tenants/<safe>/conflicts.json``
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from devai.utils import get_memories_dir

logger = logging.getLogger(__name__)

CONSOLIDATION_HOUR = 2  # 每日 2 点触发整理
CHECK_INTERVAL = 600  # 每 10 分钟检查一次
CONFLICTS_FILENAME = "conflicts.json"


def _now_iso() -> str:
    from devai.cron.tz import local_now

    return local_now().isoformat()


def _date_str(dt: Optional[datetime] = None) -> str:
    from devai.cron.tz import local_now

    return (dt or local_now()).strftime("%Y-%m-%d")


# ── 冲突存储 ──────────────────────────────────────────────────────────────


def _conflicts_path(tenant_id: str) -> Path:
    from devai.api.store import APISessionStore
    safe = APISessionStore._sanitize_tenant_id(tenant_id)
    return get_memories_dir() / "tenants" / safe / CONFLICTS_FILENAME


def load_conflicts(tenant_id: str) -> list[dict[str, Any]]:
    """读取某租户的待确认冲突列表。"""
    path = _conflicts_path(tenant_id)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("conflicts", [])
    except (json.JSONDecodeError, OSError):
        return []


def save_conflicts(tenant_id: str, conflicts: list[dict[str, Any]]) -> None:
    """写入某租户的冲突列表。"""
    path = _conflicts_path(tenant_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps({"version": 1, "conflicts": conflicts}, ensure_ascii=False, indent=2)
    path.write_text(content + "\n", encoding="utf-8")


# ── 每日整理 ──────────────────────────────────────────────────────────────


def _list_tenants() -> list[str]:
    """扫描所有有记忆目录的租户。"""
    root = get_memories_dir() / "tenants"
    if not root.is_dir():
        return []
    return [p.name for p in root.iterdir() if p.is_dir()]


def _get_tenant_memory(tenant_id: str) -> tuple[Any, Any, list[dict]]:
    """获取租户的 MemoryStore + MetaStore + 当天会话。"""
    from devai.api.store import APISessionStore
    from devai.memory.meta import MemoryMetaStore
    from devai.memory.store import MemoryStore

    safe = APISessionStore._sanitize_tenant_id(tenant_id)
    mem_dir = get_memories_dir() / "tenants" / safe
    mem_dir.mkdir(parents=True, exist_ok=True)

    meta_store = MemoryMetaStore(mem_dir)
    store = MemoryStore(mem_dir, meta_store=meta_store)
    store.load_from_disk()

    # 当天会话
    today_msgs: list[dict] = []
    try:
        from devai.api.deps import get_session_store
        s_store = get_session_store()
        convs = s_store.list_conversations(tenant_id, limit=200)
        today = _date_str()
        for c in convs:
            created = str(c.get("started_at") or "")[:10]
            if created == today:
                msgs = s_store.get_messages(c.get("id", ""))
                today_msgs.extend(msgs)
    except Exception as exc:
        logger.debug("读取当天会话失败: %s", exc)

    return store, meta_store, today_msgs


def _build_today_summary(messages: list[dict]) -> str:
    """把当天会话压缩成整理用的摘要。"""
    lines: list[str] = []
    for m in messages[-40:]:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        if len(content) > 300:
            content = content[:297] + "..."
        lines.append(f"[{role}] {content}")
    return "\n".join(lines)


CONSOLIDATION_PROMPT = """\
你是 DevAI 的记忆整理员。分析用户今天的对话，把有价值的信息提炼成长期记忆。

## 今日对话摘要

{conversation}

## 当前已记忆的内容

{current_memory}

## 任务

1. 提炼值得长期记住的**新事实**（用户偏好、项目信息、约定、个人信息）。
   忽略一次性/临时性内容。
2. 与已有记忆比对：
   - 重复 → 不记录
   - 有新信息 → 记录
   - **矛盾**（新事实与已有记忆冲突）→ 不要覆盖，放进 conflicts
3. **聚类合并**（相似记忆）：多条高度重复/相似的内容 → 生成一条代表性摘要。
   在 summaries 里给出合并后的 summary，以及要合并的原文列表 merged
   （merged 必须**逐字匹配**上面"当前已记忆的内容"中的原文，否则无法归档）。
   例如多次天气对话 → "用户经常询问天气，特别关心降雨"。
4. **抽象泛化**（一般规律）：从多次具体事件/对话中提取可复用的规律或偏好，
   例如多次购物对话 → "用户偏好性价比高的产品，重视用户评价"。
   没有足够重复事件支撑就不要编造。

只输出 JSON，不要其他文字：

```json
{{
  "new_facts": ["事实1", "事实2"],
  "conflicts": [
    {{"new_fact": "新的说法", "existing_memory": "已有的说法", "reasoning": "为什么冲突"}}
  ],
  "summaries": [
    {{"summary": "合并后的代表性摘要", "merged": ["原文1", "原文2"]}}
  ],
  "generalizations": ["规律1", "规律2"]
}}
```

保守一点：没有值得记录的返回空数组。
"""


def _parse_consolidation(response: str) -> dict[str, Any]:
    """解析整理 LLM 的 JSON 输出（四字段：新事实/冲突/聚类摘要/泛化规律）。"""
    if not response:
        return {"new_facts": [], "conflicts": [], "summaries": [], "generalizations": []}
    text = response.strip()
    if "```json" in text:
        start = text.index("```json") + 7
        end = text.index("```", start) if "```" in text[start:] else len(text)
        text = text[start:end].strip()
    elif "```" in text:
        start = text.index("```") + 3
        end = text.index("```", start) if "```" in text[start:] else len(text)
        text = text[start:end].strip()
    try:
        data = json.loads(text)
        return {
            "new_facts": data.get("new_facts") or [],
            "conflicts": data.get("conflicts") or [],
            "summaries": data.get("summaries") or [],
            "generalizations": data.get("generalizations") or [],
        }
    except json.JSONDecodeError:
        logger.warning("整理输出解析失败: %s", response[:200])
        return {"new_facts": [], "conflicts": [], "summaries": [], "generalizations": []}


def _call_llm(prompt: str) -> Optional[str]:
    """用 LLM 执行整理分析。"""
    import os

    try:
        api_key = os.environ.get("LLM_API_KEY", "") or os.environ.get("DEEPSEEK_API_KEY", "")
        base_url = (
            os.environ.get("LLM_BASE_URL", "")
            or os.environ.get("DEEPSEEK_BASE_URL", "")
            or "https://api.deepseek.com/v1"
        )
        model = (
            os.environ.get("LLM_MODEL", "")
            or os.environ.get("DEEPSEEK_MODEL", "")
            or "deepseek-chat"
        )
        from litellm import completion

        response = completion(
            model=f"openai/{model}",
            api_key=api_key,
            api_base=base_url,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=4096,
            stream=False,
        )
        if response and response.choices:
            return response.choices[0].message.content
        return None
    except Exception as exc:
        logger.warning("整理 LLM 调用失败: %s", exc)
        return None


def consolidate_tenant(tenant_id: str) -> dict[str, Any]:
    """对单个租户执行每日整理。

    Returns:
        ``{"new_facts_added": int, "conflicts_found": int, "skipped": bool}``
    """
    store, meta_store, today_msgs = _get_tenant_memory(tenant_id)
    if not today_msgs:
        return {"new_facts_added": 0, "conflicts_found": 0, "skipped": "无当天会话"}

    summary = _build_today_summary(today_msgs)
    if not summary:
        return {"new_facts_added": 0, "conflicts_found": 0, "skipped": "当天会话无文本"}

    # 现有记忆（用于去重/冲突比对）
    current_memory = "\n".join(store.memory_entries) if store.memory_entries else "(空)"
    prompt = CONSOLIDATION_PROMPT.format(
        conversation=summary,
        current_memory=current_memory[:4000],
    )

    output = _call_llm(prompt)
    if not output:
        return {"new_facts_added": 0, "conflicts_found": 0, "skipped": "LLM 无输出"}

    result = _parse_consolidation(output)
    new_facts = [str(f).strip() for f in result.get("new_facts", []) if str(f).strip()]

    # 写新增记忆（source=consolidation）
    added = 0

    def _add_memory(content: str) -> None:
        nonlocal added
        try:
            r = store.add("memory", content)
            if not r.startswith("Error:"):
                meta_store.ensure("memory", content, source="consolidation")
                added += 1
        except Exception:
            logger.debug("整理写入记忆失败: %s", content, exc_info=True)

    for fact in new_facts:
        _add_memory(fact)

    # P1 聚类摘要：写入代表性摘要 + 把被合并的原文归档到 archive.md（二级存储）
    for s in result.get("summaries", []):
        summary = str(s.get("summary", "")).strip()
        if not summary:
            continue
        _add_memory(summary)
        for orig in s.get("merged", []):
            orig = str(orig).strip()
            if not orig or orig == summary:
                continue
            try:
                if store.archive_exact("memory", orig):
                    logger.info("聚类合并：原文已归档 -> %s", orig[:40])
            except Exception:
                logger.debug("归档被合并记忆失败: %s", orig, exc_info=True)

    # P1 抽象泛化：从多次事件提炼的一般规律（语义记忆）
    for g in result.get("generalizations", []):
        g = str(g).strip()
        if g:
            _add_memory(g)

    if added:
        store.save_to_disk()

    # 写冲突（待用户确认）
    conflicts = result.get("conflicts", [])
    if conflicts:
        existing = load_conflicts(tenant_id)
        now = _now_iso()
        for c in conflicts:
            existing.append({
                "id": f"cf-{abs(hash((str(c.get('new_fact','')), tenant_id))) % 10**8:08x}",
                "tenant_id": tenant_id,
                "new_fact": str(c.get("new_fact", "")),
                "existing_memory": str(c.get("existing_memory", "")),
                "reasoning": str(c.get("reasoning", "")),
                "created_at": now,
                "resolved": False,
            })
        save_conflicts(tenant_id, existing)

    # P0 低重要性 + 超龄记忆压缩到 archive（软性整理，无需 LLM）
    archived = 0
    try:
        archived = len(store.archive_low_importance())
    except Exception:
        logger.exception("低重要性记忆压缩失败")

    return {
        "new_facts_added": added,
        "conflicts_found": len(conflicts),
        "archived": archived,
        "skipped": None,
    }


# ── 维护线程 ──────────────────────────────────────────────────────────────


class MemoryMaintenance:
    """后台维护线程 — 每天触发一次整理。

    线程安全：跨天且过整理时间则运行，避免重复触发。
    """

    def __init__(self) -> None:
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._last_date: Optional[str] = None
        self._last_status: dict[str, Any] = {"date": "", "summary": ""}
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._last_date = _date_str()
        self._thread = threading.Thread(
            target=self._loop, name="memory-maintenance", daemon=True,
        )
        self._thread.start()
        logger.info("记忆维护线程已启动")

    def stop(self) -> None:
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        logger.info("记忆维护线程已停止")

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_status)

    def _loop(self) -> None:
        while self._running:
            try:
                self._maybe_consolidate()
            except Exception:
                logger.exception("记忆维护 tick 异常")
            # 分段睡眠便于快速停止
            for _ in range(CHECK_INTERVAL // 5):
                if not self._running:
                    return
                import time
                time.sleep(5)

    def _maybe_consolidate(self) -> None:
        """跨天且过整理时间 → 触发每日整理（本地时区）。"""
        from devai.cron.tz import local_now

        now = local_now()
        if now.hour < CONSOLIDATION_HOUR:
            return
        today = _date_str(now)
        if today == self._last_date:
            return
        self._last_date = today

        logger.info("触发每日记忆整理 (%s)", today)
        tenants = _list_tenants()
        total_added, total_conflicts, total_archived = 0, 0, 0
        for tid in tenants:
            try:
                r = consolidate_tenant(tid)
                total_added += r.get("new_facts_added", 0)
                total_conflicts += r.get("conflicts_found", 0)
                total_archived += r.get("archived", 0)
            except Exception:
                logger.exception("租户 %s 整理失败", tid)

        with self._lock:
            self._last_status = {
                "date": today,
                "summary": (
                    "整理 %d 个租户，新增 %d 条记忆，发现 %d 个冲突，压缩 %d 条"
                    % (len(tenants), total_added, total_conflicts, total_archived)
                ),
            }
        logger.info("每日整理完成: %s", self._last_status["summary"])


# ── 全局单例 ──────────────────────────────────────────────────────────────

_maintenance: Optional[MemoryMaintenance] = None
_maintenance_lock = threading.Lock()


def get_maintenance() -> MemoryMaintenance:
    global _maintenance
    if _maintenance is None:
        with _maintenance_lock:
            if _maintenance is None:
                _maintenance = MemoryMaintenance()
    return _maintenance


def start_maintenance() -> None:
    """启动全局维护线程（幂等）。"""
    get_maintenance().start()


def stop_maintenance() -> None:
    """停止全局维护线程。"""
    if _maintenance is not None:
        _maintenance.stop()


def maintenance_status() -> dict[str, Any]:
    """返回维护状态（供前端展示）。"""
    if _maintenance is None:
        return {"running": False, "date": "", "summary": "未启动"}
    status = _maintenance.get_status()
    status["running"] = _maintenance._running
    return status
