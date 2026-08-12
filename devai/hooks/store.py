"""钩子存储 — JSON 配置 + 事件总线。

钩子定义存储在 ``<devai_home>/hooks.json``:

.. code-block:: json

    {
        "hooks": [
            {
                "id": "hook-xxx",
                "name": "对话完成通知",
                "event": "chat.end",
                "action": "webhook",
                "config": {"url": "https://example.com/hook"},
                "enabled": true,
                "created_at": "..."
            }
        ]
    }
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from devai.utils import atomic_replace, get_devai_home

logger = logging.getLogger(__name__)

# 支持的事件
EVENTS = (
    "chat.start", "chat.end", "tool.call", "agent.start", "agent.end",
    "cron.complete", "guardian.alert",
)

# 支持的动作
ACTIONS = ("log", "webhook", "command", "notify")

# 最大动作并发/频率控制（防止钩子拖慢主流程）
_MAX_ACTIONS = 10

# 钩子触发历史存储（供前端查看触发记录）
_HISTORY_MAX = 200  # 每个租户最多保留的触发记录


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class HookStore:
    """钩子配置存储 + 事件触发。

    线程安全：写操作由锁保护，事件触发复制快照后异步执行（不阻塞主流程）。
    """

    def __init__(self, hooks_path: Optional[Path] = None) -> None:
        self._path = hooks_path or (get_devai_home() / "hooks.json")
        self._history_path = self._path.with_name("hooks_history.json")
        self._lock = threading.Lock()
        self._hooks: list[dict[str, Any]] = []
        self._history: list[dict[str, Any]] = []  # 触发记录（时间倒序）
        self._load()

    def _load(self) -> None:
        """从磁盘加载钩子配置。"""
        if not self._path.is_file():
            self._hooks = []
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self._hooks = data.get("hooks", [])
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("加载钩子配置失败: %s", e)
            self._hooks = []
        # 加载触发历史
        try:
            if self._history_path.is_file():
                hdata = json.loads(self._history_path.read_text(encoding="utf-8"))
                self._history = hdata.get("history", [])
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("加载钩子历史失败: %s", e)
            self._history = []

    def _save(self) -> None:
        """原子写入钩子配置。"""
        data = {"version": "1.0", "hooks": self._hooks}
        content = json.dumps(data, ensure_ascii=False, indent=2)
        atomic_replace(self._path, content + "\n")

    def _save_history(self) -> None:
        """原子写入触发历史（最近 _HISTORY_MAX 条）。"""
        data = {"version": "1.0", "history": self._history[:_HISTORY_MAX]}
        content = json.dumps(data, ensure_ascii=False, indent=2)
        atomic_replace(self._history_path, content + "\n")

    # ── CRUD ────────────────────────────────────────────────────────────────

    def list_hooks(
        self, tenant_id: str = "default", source: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """列出指定租户的钩子。

        Args:
            tenant_id: 租户 ID。旧钩子无 tenant 字段时视为 default 租户。
            source: 可选，按来源过滤（如 ``plugin:<name>``）。None 返回全部。
        """
        with self._lock:
            return [
                dict(h) for h in self._hooks
                if h.get("tenant_id", "default") == tenant_id
                and (source is None or h.get("source") == source)
            ]

    def create_hook(
        self,
        name: str,
        event: str,
        action: str,
        config: Optional[dict[str, Any]] = None,
        tenant_id: str = "default",
        source: str = "",
        enabled: bool = True,
    ) -> dict[str, Any]:
        """创建钩子。

        Args:
            tenant_id: 归属租户。钩子按租户隔离，租户 A 看不到/改不了租户 B 的钩子。
            source: 来源标记（如 ``plugin:<name>``）。插件钩子用此字段实现
                    卸载时的精确清理，空字符串表示用户手动创建。
            enabled: 是否启用（插件 hooks.yaml 可声明 enabled）。

        Raises:
            ValueError: 事件或动作不支持。
        """
        if event not in EVENTS:
            raise ValueError(f"不支持的事件: {event}，支持 {list(EVENTS)}")
        if action not in ACTIONS:
            raise ValueError(f"不支持的动作: {action}，支持 {list(ACTIONS)}")

        hook: dict[str, Any] = {
            "id": "hook-" + uuid.uuid4().hex[:12],
            "tenant_id": tenant_id,
            "source": source,
            "name": name,
            "event": event,
            "action": action,
            "config": config or {},
            "enabled": enabled,
            "created_at": _now_iso(),
        }
        with self._lock:
            self._hooks.append(hook)
            self._save()
        logger.info("创建钩子 %s (tenant=%s, %s → %s)", hook["id"], tenant_id, event, action)
        return dict(hook)

    def update_hook(
        self, hook_id: str, updates: dict[str, Any], tenant_id: str = "default"
    ) -> Optional[dict]:
        """更新钩子（部分更新）。

        仅允许更新本租户的钩子。
        """
        with self._lock:
            for hook in self._hooks:
                if hook["id"] == hook_id and hook.get("tenant_id", "default") == tenant_id:
                    for key in ("name", "event", "action", "config", "enabled"):
                        if key in updates:
                            hook[key] = updates[key]
                    self._save()
                    return dict(hook)
        return None

    def delete_hook(self, hook_id: str, tenant_id: str = "default") -> bool:
        """删除钩子（仅本租户）。"""
        with self._lock:
            before = len(self._hooks)
            self._hooks = [
                h for h in self._hooks
                if not (h["id"] == hook_id and h.get("tenant_id", "default") == tenant_id)
            ]
            if len(self._hooks) < before:
                self._save()
                logger.info("删除钩子 %s (tenant=%s)", hook_id, tenant_id)
                return True
        return False

    def delete_hooks_by_source(
        self, source: str, tenant_id: Optional[str] = None,
    ) -> int:
        """删除所有 source 匹配的钩子。

        Args:
            source: 来源标记（如 ``plugin:<name>``）。
            tenant_id: 非 None 时限定该租户（卸载插件用）；None 时删除全部租户。

        Returns:
            删除的钩子数量。
        """
        with self._lock:
            before = len(self._hooks)
            self._hooks = [
                h for h in self._hooks
                if not (h.get("source") == source
                        and (tenant_id is None or h.get("tenant_id", "default") == tenant_id))
            ]
            removed = before - len(self._hooks)
            if removed:
                self._save()
                logger.info("删除 source=%s 的钩子 %d 个", source, removed)
            return removed

    # ── 触发 ────────────────────────────────────────────────────────────────

    def emit(self, event: str, **context: Any) -> None:
        """触发事件，执行所有匹配且启用的钩子。

        钩子在后台线程执行，不阻塞主流程。每个钩子的失败单独记录，
        不影响其他钩子。

        租户隔离：调用方若在 context 里带 ``tenant_id``，则只触发该租户的
        钩子（默认 "default"），避免租户 A 的钩子收到租户 B 的事件。
        """
        tenant_id = context.get("tenant_id", "default")
        with self._lock:
            matching = [
                dict(h) for h in self._hooks
                if h.get("event") == event
                and h.get("enabled", True)
                and h.get("tenant_id", "default") == tenant_id
            ]

        if not matching:
            return

        payload = {"event": event, "timestamp": _now_iso(), "context": context}
        for hook in matching[: _MAX_ACTIONS]:
            try:
                threading.Thread(
                    target=self._run_hook,
                    args=(hook, payload),
                    name=f"hook-{hook['id']}",
                    daemon=True,
                ).start()
            except Exception:
                logger.exception("启动钩子线程失败: %s", hook.get("id"))

    def _run_hook(self, hook: dict[str, Any], payload: dict[str, Any]) -> None:
        """在后台线程执行单个钩子。"""
        action = hook.get("action", "")
        config = hook.get("config") or {}
        ok = False
        detail = ""
        try:
            if action == "log":
                self._action_log(hook, payload, config)
                ok = True
            elif action == "webhook":
                self._action_webhook(hook, payload, config)
                ok = True
            elif action == "command":
                self._action_command(hook, payload, config)
                ok = True
            elif action == "notify":
                self._action_notify(hook, payload, config)
                ok = True
            else:
                logger.warning("未知钩子动作: %s", action)
                detail = f"未知动作: {action}"
        except Exception as e:
            logger.warning("钩子 %s 执行失败: %s", hook.get("id"), e)
            detail = str(e)
        # 记录触发历史（成功/失败都记，供前端查看）
        try:
            self._record_history(hook, payload, ok=ok, detail=detail)
        except Exception:
            logger.debug("钩子历史记录失败", exc_info=True)

    def _action_log(self, hook: dict, payload: dict, config: dict) -> None:
        """日志动作 — 追加到日志文件。"""
        log_path = config.get("path", "~/.devai/hooks.log")
        log_file = Path(log_path).expanduser()
        log_file.parent.mkdir(parents=True, exist_ok=True)
        line = f"[{payload['timestamp']}] {hook.get('name','')} event={payload['event']} {json.dumps(payload['context'], ensure_ascii=False)[:500]}"
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        logger.debug("钩子日志写入 %s", log_file)

    def _action_webhook(self, hook: dict, payload: dict, config: dict) -> None:
        """Webhook 动作 — POST 到远程 URL（支持自定义 headers）。"""
        import httpx

        url = config.get("url", "")
        if not url:
            logger.warning("webhook 钩子缺少 url")
            return
        headers = config.get("headers", {})
        # 兼容 headers 存为 JSON 字符串的情况
        if isinstance(headers, str):
            try:
                headers = json.loads(headers)
            except json.JSONDecodeError:
                headers = {}
        resp = httpx.post(url, json=payload, headers=headers, timeout=10.0)
        resp.raise_for_status()

    def _action_notify(self, hook: dict, payload: dict, config: dict) -> None:
        """通知动作 — 弹顶栏通知（复用通知中心，前端轮询拉取）。"""
        # 写入一个轻量通知标记，前端通知中心聚合时读取。
        # 复用 guardian alerts 的存储模式：hooks.json 旁 hooks_notifications.jsonl
        try:
            notify_path = self._path.with_name("hooks_notifications.jsonl")
            notify_path.parent.mkdir(parents=True, exist_ok=True)
            rec = {
                "id": "hnotify-" + uuid.uuid4().hex[:10],
                "ts": _now_iso(),
                "hook_name": hook.get("name", ""),
                "event": payload.get("event", ""),
                "tenant_id": hook.get("tenant_id", "default"),
                "title": config.get("title") or f"钩子触发：{hook.get('name', '')}",
                "message": config.get("message") or f"事件 {payload.get('event', '')} 已触发",
            }
            with self._lock, open(notify_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            logger.debug("钩子通知写入 %s", notify_path)
        except Exception as e:
            logger.warning("钩子通知写入失败: %s", e)

    def _record_history(self, hook: dict, payload: dict, *, ok: bool, detail: str) -> None:
        """记录一次钩子触发历史（成功/失败）。"""
        rec = {
            "id": "hhist-" + uuid.uuid4().hex[:10],
            "ts": _now_iso(),
            "hook_id": hook.get("id", ""),
            "hook_name": hook.get("name", ""),
            "event": payload.get("event", ""),
            "action": hook.get("action", ""),
            "tenant_id": hook.get("tenant_id", "default"),
            "ok": ok,
            "detail": detail,
        }
        with self._lock:
            self._history.insert(0, rec)
            if len(self._history) > _HISTORY_MAX:
                self._history = self._history[:_HISTORY_MAX]
            self._save_history()

    def list_history(self, limit: int = 50, tenant_id: str = "default") -> list[dict[str, Any]]:
        """列出触发历史（时间倒序，按租户过滤）。"""
        with self._lock:
            rows = [dict(r) for r in self._history
                    if r.get("tenant_id", "default") == tenant_id]
        return rows[:limit]

    def _action_command(self, hook: dict, payload: dict, config: dict) -> None:
        """命令动作 — 执行 shell 命令。

        安全：用 shell=False + shlex.split，命令注入防御。shell=True 时
        用户可控的 command 字符串会被当作 shell 脚本执行（`$(...)`、
        管道、重定向等都能逃逸执行任意命令）。
        """
        command = config.get("command", "")
        if not command:
            logger.warning("command 钩子缺少 command")
            return
        try:
            argv = shlex.split(command)
        except ValueError as e:
            logger.warning("command 钩子命令解析失败: %s", e)
            return
        env = dict(os.environ)
        env["DEVAI_HOOK_EVENT"] = payload["event"]
        env["DEVAI_HOOK_DATA"] = json.dumps(payload["context"], ensure_ascii=False)
        result = subprocess.run(
            argv, shell=False, capture_output=True, text=True, timeout=30, env=env,
        )
        if result.returncode != 0:
            logger.warning("command 钩子退出码 %d: %s", result.returncode, result.stderr[:200])


# ── 全局单例 ──────────────────────────────────────────────────────────────────

_hook_store: Optional[HookStore] = None
_hook_store_lock = threading.Lock()


def get_hook_store() -> HookStore:
    """获取全局 HookStore 单例。"""
    global _hook_store
    if _hook_store is None:
        with _hook_store_lock:
            if _hook_store is None:
                _hook_store = HookStore()
    return _hook_store


def emit(event: str, **context: Any) -> None:
    """便捷函数 — 触发全局钩子事件。"""
    try:
        get_hook_store().emit(event, **context)
    except Exception:
        logger.exception("触发钩子事件失败: %s", event)
