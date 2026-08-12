"""守护引擎 — 条件检查 + 规则存储 + 监控线程。

检查类型（check_type）：
- ``disk``: 磁盘剩余空间低于阈值 (%)。参数: ``{threshold_percent: 10, path: "/"}``
- ``process``: 指定进程不在运行。参数: ``{name: "nginx"}``
- ``url_health``: URL 返回非 2xx。参数: ``{url: "https://...", method: "GET"}``
- ``keyword_web``: 网络搜索命中关键词（如新公告）。参数: ``{query: "...", keyword: "..."}``

规则字段：
- ``name``: 规则名
- ``check_type``: 检查类型
- ``params``: 检查参数
- ``enabled``: 是否启用
- ``cooldown_minutes``: 冷却时间（分钟），防止重复触发
- ``action``: 触发后的动作: ``hook``（触发 guardian.alert 钩子）或 ``log``

守护线程每 ``CHECK_INTERVAL_SECONDS``（默认 60s）检查一次所有启用的规则。
触发时：写入 alerts.jsonl + 触发 ``guardian.alert`` 钩子（可配 webhook 通知）。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from devai.utils import atomic_replace, get_data_dir

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 60
DATA_DIR_NAME = "guardian"
RULES_FILENAME = "rules.json"
ALERTS_FILENAME = "alerts.jsonl"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _data_dir() -> Path:
    return get_data_dir() / DATA_DIR_NAME


# ── 检查器 ─────────────────────────────────────────────────────────────────────


def _check_disk(params: dict) -> tuple[bool, str]:
    """磁盘剩余空间低于阈值则触发。"""
    import shutil

    threshold = float(params.get("threshold_percent", 10))
    path = params.get("path", "/")
    usage = shutil.disk_usage(path)
    free_percent = usage.free / usage.total * 100
    triggered = free_percent < threshold
    return triggered, f"磁盘剩余 {free_percent:.1f}% (阈值 {threshold}%)"


def _check_process(params: dict) -> tuple[bool, str]:
    """指定进程不在运行则触发。"""
    import subprocess
    import sys

    name = params.get("name", "")
    if not name:
        return False, "缺少进程名"

    if sys.platform == "win32":
        cmd = ["tasklist", "/FI", f"IMAGENAME eq {name}"]
    else:
        cmd = ["pgrep", "-x", name]

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if sys.platform == "win32":
            running = name.lower() in r.stdout.lower()
        else:
            running = r.returncode == 0
        return (not running), f"进程 {'运行中' if running else '未运行'}: {name}"
    except Exception as e:
        return False, f"进程检查失败: {e}"


def _check_url_health(params: dict) -> tuple[bool, str]:
    """URL 返回非 2xx 则触发。"""
    import httpx

    url = params.get("url", "")
    if not url:
        return False, "缺少 URL"
    try:
        resp = httpx.get(url, timeout=10, follow_redirects=True)
        ok = 200 <= resp.status_code < 300
        return (not ok), f"URL {url} 返回 {resp.status_code}"
    except Exception as e:
        return True, f"URL {url} 不可达: {e}"


def _check_keyword_web(params: dict) -> tuple[bool, str]:
    """网络搜索命中关键词则触发。"""
    query = params.get("query", "")
    keyword = params.get("keyword", "")
    if not query or not keyword:
        return False, "缺少 query 或 keyword"

    # 用 pool 的多后端搜索（BoCha 优先），避免重复实现
    try:
        from devai.api.pool import _tool_web_search

        loop = _get_running_loop()
        if loop is None:
            # 无事件循环：同步调一次（简化为 httpx 直接搜索兜底）
            return False, "网络搜索需要事件循环上下文"

        import asyncio

        result = asyncio.run_coroutine_threadsafe(
            _tool_web_search(query, 5), loop,
        ).result(timeout=20)
        hit = keyword.lower() in (result or "").lower()
        return hit, f"搜索「{query}」{'命中' if hit else '未命中'}关键词「{keyword}」"
    except Exception as e:
        return False, f"关键词搜索失败: {e}"


def _check_port(params: dict) -> tuple[bool, str]:
    """指定端口不可连接则触发。"""
    import socket

    host = params.get("host", "127.0.0.1")
    try:
        port = int(params.get("port", 0))
    except (TypeError, ValueError):
        return False, f"端口号非法: {params.get('port')}"
    if not (1 <= port <= 65535):
        return False, f"端口号越界: {port}"
    try:
        with socket.create_connection((host, port), timeout=5):
            return False, f"端口 {host}:{port} 可连接"
    except OSError as e:
        return True, f"端口 {host}:{port} 不可连接: {e}"


def _check_cert_expiry(params: dict) -> tuple[bool, str]:
    """SSL 证书在 N 天内到期则触发。"""
    import ssl
    from datetime import datetime, timezone

    url = params.get("url", "")
    try:
        days = int(params.get("days_threshold", 14))
    except (TypeError, ValueError):
        days = 14
    if not url:
        return False, "缺少 URL"
    host = url.split("//")[-1].split("/")[0].split(":")[0]
    try:
        import socket

        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=5) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                cert = ssock.getpeercert()
        not_after = cert.get("notAfter", "")
        expiry = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        remain = (expiry - datetime.now(timezone.utc)).days
        triggered = remain <= days
        return triggered, f"证书 {host} {remain} 天后到期 (阈值 {days} 天)"
    except Exception as e:
        return False, f"证书检查失败: {e}"


def _in_time_window(window_start: str, window_end: str) -> bool:
    """当前时间是否在 [start, end] 窗口内（支持跨午夜 22:00-06:00）。"""
    from datetime import datetime

    try:
        now = datetime.now()
        sh, sm = map(int, window_start.split(":"))
        eh, em = map(int, window_end.split(":"))
        now_t = now.replace(second=0, microsecond=0).time()
        start_t = now.replace(hour=sh, minute=sm, second=0).time()
        end_t = now.replace(hour=eh, minute=em, second=0).time()
        if start_t <= end_t:
            return start_t <= now_t <= end_t
        return now_t >= start_t or now_t <= end_t  # 跨午夜
    except (ValueError, TypeError):
        return True  # 格式非法视为不限时


_running_loop = None


def _set_running_loop(loop: Any) -> None:
    global _running_loop
    _running_loop = loop


def _get_running_loop() -> Any:
    return _running_loop


# 检查器注册表
CHECKERS: dict[str, Callable[[dict], tuple[bool, str]]] = {
    "disk": _check_disk,
    "process": _check_process,
    "url_health": _check_url_health,
    "keyword_web": _check_keyword_web,
    "port": _check_port,
    "cert_expiry": _check_cert_expiry,
}


# 检查类型中文说明 + 参数说明 + 示例（供前端新手友好表单）
CHECKER_META: dict[str, dict[str, Any]] = {
    "disk": {
        "description": "磁盘剩余空间低于阈值时提醒",
        "params": [
            {"key": "threshold_percent", "type": "number", "default": 10,
             "label": "剩余空间阈值（%）", "example": "10",
             "hint": "磁盘剩余空间低于这个百分比时提醒。建议 10-20。"},
            {"key": "path", "type": "string", "default": "/",
             "label": "磁盘路径", "example": "/ 或 C:\\",
             "hint": "检查哪个盘。Windows 用 C:\\，Linux 用 /"},
        ],
    },
    "process": {
        "description": "指定进程不在运行时提醒",
        "params": [
            {"key": "name", "type": "string", "default": "",
             "label": "进程名", "example": "nginx.exe",
             "hint": "进程文件全名（Windows 带 .exe）。进程挂了就提醒。"},
        ],
    },
    "url_health": {
        "description": "URL 返回非 2xx 时提醒",
        "params": [
            {"key": "url", "type": "string", "default": "",
             "label": "网站地址", "example": "https://example.com",
             "hint": "网站打不开或返回错误时提醒。"},
        ],
    },
    "keyword_web": {
        "description": "网络搜索命中关键词时提醒",
        "params": [
            {"key": "query", "type": "string", "default": "",
             "label": "搜索词", "example": "DeepSeek API 价格",
             "hint": "搜索什么。如公司名、产品名。"},
            {"key": "keyword", "type": "string", "default": "",
             "label": "关注的关键词", "example": "涨价",
             "hint": "搜索结果里出现这个词就提醒。"},
        ],
    },
    "port": {
        "description": "端口不可连接时提醒",
        "params": [
            {"key": "host", "type": "string", "default": "127.0.0.1",
             "label": "主机", "example": "127.0.0.1",
             "hint": "检查哪台机器。本机用 127.0.0.1。"},
            {"key": "port", "type": "number", "default": 8000,
             "label": "端口号", "example": "8000",
             "hint": "服务挂掉（端口不通）时提醒。适合监控本地服务。"},
        ],
    },
    "cert_expiry": {
        "description": "SSL 证书快到期时提醒",
        "params": [
            {"key": "url", "type": "string", "default": "",
             "label": "网站地址", "example": "https://example.com",
             "hint": "检查这个网站的 HTTPS 证书。"},
            {"key": "days_threshold", "type": "number", "default": 14,
             "label": "剩余天数阈值", "example": "14",
             "hint": "证书剩余天数低于这个值就提醒。建议 14-30。"},
        ],
    },
}


def list_check_types() -> list[dict[str, Any]]:
    """返回所有支持的检查类型、中文说明、参数说明与示例（供新手友好表单）。"""
    out = []
    for ctype, meta in CHECKER_META.items():
        out.append({
            "type": ctype,
            "description": meta.get("description", ctype),
            "params": [
                {
                    "key": p.get("key"),
                    "type": p.get("type", "string"),
                    "default": p.get("default", ""),
                    "label": p.get("label", p.get("key")),
                    "example": p.get("example", ""),
                    "hint": p.get("hint", ""),
                }
                for p in meta.get("params", [])
            ],
        })
    return out


# ── 规则存储 ───────────────────────────────────────────────────────────────────


class GuardianEngine:
    """守护规则存储 + 监控线程。

    线程安全：规则读写由锁保护，监控线程周期性检查。
    """

    def __init__(self) -> None:
        self._path = _data_dir() / RULES_FILENAME
        self._alerts_path = _data_dir() / ALERTS_FILENAME
        self._lock = threading.Lock()
        self._rules: list[dict[str, Any]] = []
        self._last_trigger: dict[str, float] = {}  # rule_id -> last trigger ts
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._load()

    def _load(self) -> None:
        if not self._path.is_file():
            self._rules = []
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self._rules = data.get("rules", [])
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("加载守护规则失败: %s", e)
            self._rules = []

    def _save(self) -> None:
        content = json.dumps({"version": 1, "rules": self._rules}, ensure_ascii=False, indent=2)
        try:
            atomic_replace(self._path, content + "\n")
        except OSError as e:
            logger.warning("保存守护规则失败: %s", e)

    # ── CRUD ────────────────────────────────────────────────────────────────

    def list_rules(self, tenant_id: str = "default") -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._rules
                    if r.get("tenant_id", "default") == tenant_id]

    def create_rule(
        self,
        name: str,
        check_type: str,
        params: dict[str, Any],
        *,
        action: str = "hook",
        cooldown_minutes: int = 30,
        tenant_id: str = "default",
        window_start: str = "",
        window_end: str = "",
    ) -> dict[str, Any]:
        """创建守护规则（归属指定租户）。

        Args:
            window_start/window_end: 可选检查时段（HH:MM，如 "09:00"/"18:00"）。
                只在窗口内检查，避免骚扰告警。空 = 不限时。

        Raises:
            ValueError: 检查类型不支持。
        """
        if check_type not in CHECKERS:
            raise ValueError(f"不支持的检查类型: {check_type}，支持 {list(CHECKERS)}")

        rule: dict[str, Any] = {
            "id": "rule-" + uuid.uuid4().hex[:12],
            "tenant_id": tenant_id,
            "name": name,
            "check_type": check_type,
            "params": params,
            "enabled": True,
            "action": action if action in ("hook", "log") else "hook",
            "cooldown_minutes": max(0, int(cooldown_minutes)),
            "created_at": _now_iso(),
        }
        if window_start and window_end:
            rule["window_start"] = window_start
            rule["window_end"] = window_end
        with self._lock:
            self._rules.append(rule)
            self._save()
        logger.info("创建守护规则 %s (tenant=%s, %s)", rule["id"], tenant_id, check_type)
        return dict(rule)

    def update_rule(
        self, rule_id: str, updates: dict[str, Any], tenant_id: str = "default"
    ) -> Optional[dict]:
        # 合法性校验：check_type 只能改成受支持的检查类型，否则规则会静默失效
        if "check_type" in updates and updates["check_type"] not in CHECKERS:
            raise ValueError(
                f"不支持的检查类型: {updates['check_type']}，支持 {list(CHECKERS)}"
            )
        # action 只能取 hook / log
        if "action" in updates and updates["action"] not in ("hook", "log"):
            raise ValueError("action 只能为 hook 或 log")
        with self._lock:
            for rule in self._rules:
                if rule["id"] == rule_id and rule.get("tenant_id", "default") == tenant_id:
                    for key in ("name", "check_type", "params", "enabled", "action", "cooldown_minutes",
                                "window_start", "window_end"):
                        if key in updates:
                            rule[key] = updates[key]
                    self._save()
                    return dict(rule)
        return None

    def delete_rule(self, rule_id: str, tenant_id: str = "default") -> bool:
        with self._lock:
            before = len(self._rules)
            self._rules = [
                r for r in self._rules
                if not (r["id"] == rule_id and r.get("tenant_id", "default") == tenant_id)
            ]
            if len(self._rules) < before:
                self._save()
                return True
        return False

    def run_check(self, rule_id: str, tenant_id: str = "default") -> dict[str, Any]:
        """立即手动检查一条规则（仅限本租户），返回结果。"""
        with self._lock:
            rule = next(
                (r for r in self._rules
                 if r["id"] == rule_id and r.get("tenant_id", "default") == tenant_id),
                None,
            )
        if rule is None:
            return {"success": False, "error": "规则不存在"}
        return self._evaluate_rule(rule, manual=True)

    # ── 监控线程 ────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._loop, name="guardian-monitor", daemon=True,
        )
        self._thread.start()
        logger.info("守护监控线程已启动")

    def stop(self) -> None:
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        logger.info("守护监控线程已停止")

    def _loop(self) -> None:
        while self._running:
            try:
                self._tick()
            except Exception:
                logger.exception("守护监控 tick 异常")
            # 分段睡眠便于快速停止
            for _ in range(CHECK_INTERVAL_SECONDS // 5):
                if not self._running:
                    return
                time.sleep(5)

    def _tick(self) -> None:
        with self._lock:
            rules = [dict(r) for r in self._rules if r.get("enabled", True)]
        for rule in rules:
            try:
                self._evaluate_rule(rule, manual=False)
            except Exception:
                logger.exception("守护规则检查失败: %s", rule.get("id"))

    def _evaluate_rule(self, rule: dict, *, manual: bool) -> dict[str, Any]:
        """评估一条规则。条件满足时（且冷却已过/手动）触发。"""
        checker = CHECKERS.get(rule.get("check_type", ""))
        rule_id = rule.get("id", "")
        if checker is None:
            return {"success": False, "error": "未知检查类型"}

        # 时间窗口门禁：规则可选 window_start/window_end，只在时段内检查，
        # 避免夜间/非工作时间骚扰告警。手动检查忽略窗口。
        window_start = rule.get("window_start") or ""
        window_end = rule.get("window_end") or ""
        if window_start and window_end and not manual:
            if not _in_time_window(window_start, window_end):
                return {
                    "success": True, "triggered": False, "message": "不在检查时段内，跳过",
                    "window_skip": True,
                }

        triggered, message = checker(rule.get("params") or {})

        # 冷却检查（手动检查忽略冷却）
        now = time.time()
        cooldown = float(rule.get("cooldown_minutes", 30)) * 60
        last = self._last_trigger.get(rule_id, 0)
        if triggered and not manual and (now - last) < cooldown:
            return {"success": True, "triggered": False, "message": message, "cooldown": True}

        if triggered:
            self._last_trigger[rule_id] = now
            self._record_alert(rule, message)
            self._emit_hook(rule, message)
            logger.info("守护触发: %s — %s", rule.get("name"), message)
            return {"success": True, "triggered": True, "message": message}
        return {"success": True, "triggered": False, "message": message}

    def _record_alert(self, rule: dict, message: str) -> None:
        alert = {
            "id": "alert-" + uuid.uuid4().hex[:10],
            "ts": _now_iso(),
            "rule_id": rule.get("id"),
            "rule_name": rule.get("name", ""),
            "check_type": rule.get("check_type", ""),
            "tenant_id": rule.get("tenant_id", "default"),
            "message": message,
        }
        try:
            self._alerts_path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock, open(self._alerts_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(alert, ensure_ascii=False) + "\n")
        except OSError as e:
            logger.warning("写入守护告警失败: %s", e)

    def _emit_hook(self, rule: dict, message: str) -> None:
        """触发 guardian.alert 钩子（用户可配 webhook 推送）。"""
        if rule.get("action") != "hook":
            return
        try:
            from devai.hooks.store import emit as emit_hook

            emit_hook(
                "guardian.alert",
                rule_id=rule.get("id", ""),
                rule_name=rule.get("name", ""),
                check_type=rule.get("check_type", ""),
                message=message,
                tenant_id=rule.get("tenant_id", "default"),
            )
        except Exception:
            logger.debug("guardian.alert 钩子触发失败", exc_info=True)

    # ── 告警查询 ────────────────────────────────────────────────────────────

    def list_alerts(self, limit: int = 50, tenant_id: str = "default") -> list[dict[str, Any]]:
        if not self._alerts_path.is_file():
            return []
        alerts: list[dict[str, Any]] = []
        try:
            with self._lock, open(self._alerts_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("tenant_id", "default") != tenant_id:
                        continue
                    alerts.append(rec)
        except OSError:
            return []
        alerts.sort(key=lambda a: a.get("ts", ""), reverse=True)
        return alerts[:limit]

    def get_status(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "rule_count": len(self._rules),
            "enabled_rules": sum(1 for r in self._rules if r.get("enabled", True)),
        }


# ── 全局单例 ──────────────────────────────────────────────────────────────────

_engine: Optional[GuardianEngine] = None
_engine_lock = threading.Lock()


def get_guardian() -> GuardianEngine:
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = GuardianEngine()
    return _engine


def start_guardian() -> None:
    """启动守护监控线程（幂等）。"""
    get_guardian().start()


def stop_guardian() -> None:
    if _engine is not None:
        _engine.stop()
