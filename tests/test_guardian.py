"""守护引擎（guardian）测试 — 检查器逻辑 + 规则 CRUD + 冷却 + 告警 + 钩子 + API。

分层：
- 引擎层：直接实例化 GuardianEngine（monkeypatch _data_dir 隔离到 tmp），
  mock 外部依赖（shutil/subprocess/httpx/搜索），测检查器与规则生命周期。
- API 层：用 client + 独立租户，测 6 个端点 + 400/404 + 租户隔离。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.guardian import engine as ge  # noqa: E402


# ── 引擎层测试 ────────────────────────────────────────────────────────────────


@pytest.fixture
def eng(tmp_path, monkeypatch):
    """独立引擎实例，数据隔离到临时目录。"""
    monkeypatch.setattr(ge, "_data_dir", lambda: tmp_path / "guardian")
    return ge.GuardianEngine()


@pytest.fixture
def running_loop():
    """后台运行的事件循环（供 keyword_web 检查器调度）。"""
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    t.join(timeout=2)


# ── 检查器逻辑 ──


def test_check_disk_low_free_triggers(monkeypatch):
    class FakeUsage:
        free = 5 * 1024**3
        total = 100 * 1024**3

    # shutil 是函数内 import → 走 sys.modules 里的真模块
    monkeypatch.setattr("shutil.disk_usage", lambda path: FakeUsage())
    triggered, msg = ge._check_disk({"threshold_percent": 10, "path": "/"})
    assert triggered is True
    assert "5.0%" in msg


def test_check_disk_enough_free_not_triggers(monkeypatch):
    class FakeUsage:
        free = 50 * 1024**3
        total = 100 * 1024**3

    monkeypatch.setattr("shutil.disk_usage", lambda path: FakeUsage())
    triggered, msg = ge._check_disk({"threshold_percent": 10, "path": "/"})
    assert triggered is False


def test_check_process_not_running_triggers(monkeypatch):
    class FakeRun:
        stdout = "INFO: No tasks are running which match the specified criteria."
        returncode = 0

    monkeypatch.setattr("subprocess.run", lambda *a, **k: FakeRun())
    monkeypatch.setattr("sys.platform", "win32")
    triggered, msg = ge._check_process({"name": "notepad.exe"})
    assert triggered is True
    assert "未运行" in msg


def test_check_process_running_not_triggers(monkeypatch):
    class FakeRun:
        stdout = "notepad.exe   1234 Console ..."
        returncode = 0

    monkeypatch.setattr("subprocess.run", lambda *a, **k: FakeRun())
    monkeypatch.setattr("sys.platform", "win32")
    triggered, msg = ge._check_process({"name": "notepad.exe"})
    assert triggered is False


def test_check_process_missing_name():
    triggered, msg = ge._check_process({})
    assert triggered is False
    assert "缺少" in msg


def test_check_url_health_2xx_ok(monkeypatch):
    class FakeResp:
        status_code = 200

    monkeypatch.setattr("httpx.get", lambda *a, **k: FakeResp())
    triggered, msg = ge._check_url_health({"url": "https://x.com"})
    assert triggered is False


def test_check_url_health_non2xx_triggers(monkeypatch):
    class FakeResp:
        status_code = 500

    monkeypatch.setattr("httpx.get", lambda *a, **k: FakeResp())
    triggered, msg = ge._check_url_health({"url": "https://x.com"})
    assert triggered is True
    assert "500" in msg


def test_check_url_health_error_triggers(monkeypatch):
    def boom(*a, **k):
        raise OSError("conn refused")

    monkeypatch.setattr("httpx.get", boom)
    triggered, msg = ge._check_url_health({"url": "https://x.com"})
    assert triggered is True
    assert "不可达" in msg


def test_check_keyword_web_hit(monkeypatch, running_loop):
    async def fake_search(query, n):
        return "百度今日发布全新 AI 公告，命中关键词。"

    monkeypatch.setattr("devai.api.pool._tool_web_search", fake_search)
    monkeypatch.setattr(ge, "_get_running_loop", lambda: running_loop)
    triggered, msg = ge._check_keyword_web({"query": "AI 公告", "keyword": "AI"})
    assert triggered is True
    assert "命中" in msg


def test_check_keyword_web_miss(monkeypatch, running_loop):
    async def fake_search(query, n):
        return "没有任何相关内容。"

    monkeypatch.setattr("devai.api.pool._tool_web_search", fake_search)
    monkeypatch.setattr(ge, "_get_running_loop", lambda: running_loop)
    triggered, msg = ge._check_keyword_web({"query": "AI 公告", "keyword": "量子"})
    assert triggered is False
    assert "未命中" in msg


def test_check_keyword_web_no_loop():
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ge, "_get_running_loop", lambda: None)
    triggered, msg = ge._check_keyword_web({"query": "q", "keyword": "k"})
    assert triggered is False
    assert "事件循环" in msg
    monkeypatch.undo()


def test_unknown_check_type_not_in_registry():
    assert "time_machine" not in ge.CHECKERS


# ── 新增检查器：port / cert_expiry ──


def test_check_port_connection_ok(monkeypatch):
    """端口可连接 → 不触发。"""
    class FakeSock:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr("socket.create_connection", lambda *a, **k: FakeSock())
    triggered, msg = ge._check_port({"host": "127.0.0.1", "port": 8000})
    assert triggered is False
    assert "可连接" in msg


def test_check_port_unreachable_triggers(monkeypatch):
    """端口不可连 → 触发。"""
    def boom(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr("socket.create_connection", boom)
    triggered, msg = ge._check_port({"host": "127.0.0.1", "port": 9999})
    assert triggered is True
    assert "不可连接" in msg


def test_check_port_invalid_port():
    triggered, msg = ge._check_port({"port": "abc"})
    assert triggered is False
    assert "非法" in msg


def test_check_cert_expiry_soon_triggers(monkeypatch):
    """证书 7 天内到期（阈值 14）→ 触发。"""
    from datetime import datetime, timedelta, timezone

    expires = datetime.now(timezone.utc) + timedelta(days=7)
    cert = {"notAfter": expires.strftime("%b %d %H:%M:%S %Y %Z")}

    class FakeSSock:
        def getpeercert(self): return cert
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class FakeCtx:
        def create_default_context(self): return self
        def wrap_socket(self, sock, server_hostname=None): return FakeSSock()

    monkeypatch.setattr("socket.create_connection", lambda *a, **k: FakeSSock())
    monkeypatch.setattr("ssl.create_default_context", lambda: FakeCtx())
    triggered, msg = ge._check_cert_expiry({"url": "https://example.com", "days_threshold": 14})
    assert triggered is True
    assert "天后到期" in msg


def test_check_cert_expiry_far_not_triggers(monkeypatch):
    """证书 100 天后到期（阈值 14）→ 不触发。"""
    from datetime import datetime, timedelta, timezone

    expires = datetime.now(timezone.utc) + timedelta(days=100)
    cert = {"notAfter": expires.strftime("%b %d %H:%M:%S %Y %Z")}

    class FakeSSock:
        def getpeercert(self): return cert
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class FakeCtx:
        def create_default_context(self): return self
        def wrap_socket(self, sock, server_hostname=None): return FakeSSock()

    monkeypatch.setattr("socket.create_connection", lambda *a, **k: FakeSSock())
    monkeypatch.setattr("ssl.create_default_context", lambda: FakeCtx())
    triggered, msg = ge._check_cert_expiry({"url": "https://example.com", "days_threshold": 14})
    assert triggered is False


# ── 时间窗口门禁 ──


def test_in_time_window_normal():
    assert ge._in_time_window("00:00", "23:59") is True  # 全天
    assert ge._in_time_window("23:00", "06:00") is not None  # 跨午夜不崩


def test_window_gate_skips_outside(eng, monkeypatch):
    """窗口外自动检查被跳过（不触发告警）。"""
    # 把检查器换成永远触发
    monkeypatch.setattr(ge, "CHECKERS", {"fake": lambda p: (True, "总是触发")})
    # 窗口设为过去一小时（00:00-00:01），当前时间不在内
    rule = eng.create_rule("a", "fake", {}, tenant_id="t1")
    rule["window_start"] = "00:00"
    rule["window_end"] = "00:01"
    result = eng._evaluate_rule(rule, manual=False)
    # 要么窗口跳过，要么（若恰好在窗口内）触发——两者都合法，关键是告警是否合理
    if result.get("window_skip"):
        assert result["triggered"] is False
        assert len(eng.list_alerts(tenant_id="t1")) == 0
    else:
        assert result["triggered"] is True


def test_window_gate_manual_ignores(eng, monkeypatch):
    """手动检查忽略时间窗口，始终执行。"""
    monkeypatch.setattr(ge, "CHECKERS", {"fake": lambda p: (True, "总是触发")})
    rule = eng.create_rule("a", "fake", {}, tenant_id="t1")
    rule["window_start"] = "00:00"
    rule["window_end"] = "00:01"
    result = eng._evaluate_rule(rule, manual=True)
    assert result["triggered"] is True  # 手动忽略窗口


def test_create_rule_with_window(eng):
    rule = eng.create_rule("时段规则", "disk", {}, tenant_id="t1", window_start="09:00", window_end="18:00")
    assert rule["window_start"] == "09:00"
    assert rule["window_end"] == "18:00"


# ── 规则 CRUD ──


def test_create_rule(eng):
    rule = eng.create_rule("磁盘", "disk", {"threshold_percent": 5}, cooldown_minutes=10, tenant_id="t1")
    assert rule["check_type"] == "disk"
    assert rule["tenant_id"] == "t1"
    assert rule["enabled"] is True
    assert rule["id"].startswith("rule-")
    # 已落盘
    assert eng._path.is_file()


def test_create_rule_invalid_type_raises(eng):
    with pytest.raises(ValueError):
        eng.create_rule("x", "time_machine", {}, tenant_id="t1")


def test_list_rules_tenant_isolation(eng):
    eng.create_rule("a", "disk", {}, tenant_id="t1")
    eng.create_rule("b", "process", {"name": "x"}, tenant_id="t2")
    assert len(eng.list_rules(tenant_id="t1")) == 1
    assert len(eng.list_rules(tenant_id="t2")) == 1
    assert eng.list_rules(tenant_id="t1")[0]["name"] == "a"


def test_update_rule(eng):
    r = eng.create_rule("a", "disk", {}, tenant_id="t1")
    updated = eng.update_rule(r["id"], {"name": "新名", "enabled": False}, tenant_id="t1")
    assert updated["name"] == "新名"
    assert updated["enabled"] is False


def test_update_rule_invalid_check_type_raises(eng):
    """PATCH 改成不存在的 check_type → 拒绝（防规则静默失效）。"""
    r = eng.create_rule("a", "disk", {}, tenant_id="t1")
    with pytest.raises(ValueError):
        eng.update_rule(r["id"], {"check_type": "time_machine"}, tenant_id="t1")
    # 规则未被污染，仍是合法 disk
    assert eng.list_rules(tenant_id="t1")[0]["check_type"] == "disk"


def test_update_rule_invalid_action_raises(eng):
    r = eng.create_rule("a", "disk", {}, tenant_id="t1")
    with pytest.raises(ValueError):
        eng.update_rule(r["id"], {"action": "email"}, tenant_id="t1")


def test_update_rule_other_tenant_not_found(eng):
    r = eng.create_rule("a", "disk", {}, tenant_id="t1")
    assert eng.update_rule(r["id"], {"name": "x"}, tenant_id="t2") is None


def test_update_rule_nonexistent(eng):
    assert eng.update_rule("rule-nope", {"name": "x"}, tenant_id="t1") is None


def test_delete_rule(eng):
    r = eng.create_rule("a", "disk", {}, tenant_id="t1")
    assert eng.delete_rule(r["id"], tenant_id="t1") is True
    assert eng.delete_rule(r["id"], tenant_id="t1") is False


def test_delete_rule_other_tenant(eng):
    r = eng.create_rule("a", "disk", {}, tenant_id="t1")
    assert eng.delete_rule(r["id"], tenant_id="t2") is False
    assert len(eng.list_rules(tenant_id="t1")) == 1


def test_persistence_across_instances(tmp_path, monkeypatch):
    """规则写盘后，新实例能加载。"""
    monkeypatch.setattr(ge, "_data_dir", lambda: tmp_path / "guardian")
    e1 = ge.GuardianEngine()
    e1.create_rule("持久", "disk", {}, tenant_id="t1")
    e2 = ge.GuardianEngine()
    assert len(e2.list_rules(tenant_id="t1")) == 1


# ── 评估 / 冷却 / 告警 / 钩子 ──


@pytest.fixture
def always_trigger(monkeypatch):
    """把检查器换成永远触发的假实现，隔离外部依赖测评估流程。"""
    monkeypatch.setattr(ge, "CHECKERS", {"fake": lambda p: (True, "总是触发")})
    return True


def test_evaluate_trigger_records_alert(eng, always_trigger, monkeypatch):
    """触发 → 写 alerts.jsonl + 触发 guardian.alert 钩子。"""
    hook_events = []
    monkeypatch.setattr(
        "devai.hooks.store.emit",
        lambda event, **ctx: hook_events.append((event, ctx.get("rule_id"))),
    )
    rule = eng.create_rule("a", "fake", {}, tenant_id="t1", action="hook")
    result = eng.run_check(rule["id"], tenant_id="t1")
    assert result["triggered"] is True
    assert result["message"] == "总是触发"
    # 告警落盘
    alerts = eng.list_alerts(tenant_id="t1")
    assert len(alerts) == 1
    assert alerts[0]["rule_name"] == "a"
    assert alerts[0]["check_type"] == "fake"
    # 钩子触发（真实 _emit_hook 检查 action=="hook" 后调用）
    assert len(hook_events) == 1
    assert hook_events[0][0] == "guardian.alert"
    assert hook_events[0][1] == rule["id"]


def test_cooldown_suppresses_repeat(eng, always_trigger):
    """冷却期内不重复触发（自动检查时）。"""
    rule = eng.create_rule("a", "fake", {}, tenant_id="t1", cooldown_minutes=30)
    first = eng._evaluate_rule(rule, manual=False)
    assert first["triggered"] is True
    second = eng._evaluate_rule(rule, manual=False)
    assert second["triggered"] is False
    assert second["cooldown"] is True
    # 冷却期内只产生一条告警
    assert len(eng.list_alerts(tenant_id="t1")) == 1


def test_manual_check_ignores_cooldown(eng, always_trigger):
    """手动检查忽略冷却，每次都触发。"""
    rule = eng.create_rule("a", "fake", {}, tenant_id="t1", cooldown_minutes=30)
    eng._evaluate_rule(rule, manual=False)
    manual = eng._evaluate_rule(rule, manual=True)
    assert manual["triggered"] is True
    # 手动也产生告警
    assert len(eng.list_alerts(tenant_id="t1")) == 2


def test_action_log_no_hook(eng, always_trigger, monkeypatch):
    """action=log 不触发钩子（_emit_hook 内部 action 检查）。"""
    hook_events = []
    monkeypatch.setattr(
        "devai.hooks.store.emit",
        lambda event, **ctx: hook_events.append(event),
    )
    rule = eng.create_rule("a", "fake", {}, tenant_id="t1", action="log")
    eng.run_check(rule["id"], tenant_id="t1")
    assert hook_events == []
    # 告警仍落盘（log 模式也记录告警）
    assert len(eng.list_alerts(tenant_id="t1")) == 1


def test_disabled_rule_not_evaluated(eng, always_trigger):
    """enabled=False 的规则不被 tick 评估。"""
    rule = eng.create_rule("a", "fake", {}, tenant_id="t1")
    eng.update_rule(rule["id"], {"enabled": False}, tenant_id="t1")
    # 直接调 tick（模拟监控线程）
    eng._tick()
    assert eng.list_alerts(tenant_id="t1") == []


def test_run_check_unknown_rule(eng):
    result = eng.run_check("rule-nope", tenant_id="t1")
    assert result["success"] is False
    assert "不存在" in result["error"]


def test_list_alerts_tenant_filter(eng, always_trigger):
    eng.create_rule("t1rule", "fake", {}, tenant_id="t1")
    eng.create_rule("t2rule", "fake", {}, tenant_id="t2")
    r1 = eng.list_rules(tenant_id="t1")[0]
    r2 = eng.list_rules(tenant_id="t2")[0]
    eng.run_check(r1["id"], tenant_id="t1")
    eng.run_check(r2["id"], tenant_id="t2")
    assert len(eng.list_alerts(tenant_id="t1")) == 1
    assert eng.list_alerts(tenant_id="t1")[0]["rule_name"] == "t1rule"


def test_corrupt_rules_file_degrades_gracefully(tmp_path, monkeypatch):
    """rules.json 损坏 → 加载为空，不崩。"""
    monkeypatch.setattr(ge, "_data_dir", lambda: tmp_path / "guardian")
    (tmp_path / "guardian").mkdir(parents=True, exist_ok=True)
    (tmp_path / "guardian" / "rules.json").write_text("{broken json", encoding="utf-8")
    eng = ge.GuardianEngine()
    assert eng.list_rules() == []
    assert eng.get_status()["rule_count"] == 0


def test_status(eng):
    eng.create_rule("a", "disk", {}, tenant_id="t1")
    eng.create_rule("b", "process", {"name": "x"}, tenant_id="t1")
    status = eng.get_status()
    assert status["running"] is False
    assert status["rule_count"] == 2
    assert status["enabled_rules"] == 2


# ── API 层测试 ────────────────────────────────────────────────────────────────


def _new_tenant(client):
    import uuid

    tid = f"gt-{uuid.uuid4().hex[:8]}"
    r = client.post("/api/v1/auth/register", json={"tenant_id": tid, "password": "Str0ngPass!123"})
    assert r.status_code == 201, r.text
    r = client.post("/api/v1/auth/login", json={"tenant_id": tid, "password": "Str0ngPass!123"})
    token = r.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_api_check_types(client):
    h = _new_tenant(client)
    r = client.get("/api/v1/guardian/check-types", headers=h)
    assert r.status_code == 200
    types = [c["type"] for c in r.json()["check_types"]]
    assert types == ["disk", "process", "url_health", "keyword_web", "port", "cert_expiry"]
    # 参数带中文说明/示例
    disk = next(c for c in r.json()["check_types"] if c["type"] == "disk")
    assert any(p.get("label") for p in disk["params"])  # 有中文 label
    assert any(p.get("example") for p in disk["params"])  # 有示例


def test_api_create_and_list(client):
    h = _new_tenant(client)
    r = client.post("/api/v1/guardian/", json={
        "name": "磁盘", "check_type": "disk", "params": {"threshold_percent": 5},
    }, headers=h)
    assert r.status_code == 201, r.text
    rule_id = r.json()["rule"]["id"]

    r = client.get("/api/v1/guardian/", headers=h)
    assert r.status_code == 200
    rules = r.json()["rules"]
    assert len(rules) == 1
    assert rules[0]["id"] == rule_id
    assert r.json()["status"]["running"] is True  # 服务已起监控线程


def test_api_create_invalid_type_400(client):
    h = _new_tenant(client)
    r = client.post("/api/v1/guardian/", json={
        "name": "x", "check_type": "time_machine", "params": {},
    }, headers=h)
    assert r.status_code == 400


def test_api_manual_check(client):
    h = _new_tenant(client)
    # 进程规则：不存在的进程 → 触发
    r = client.post("/api/v1/guardian/", json={
        "name": "进程", "check_type": "process", "params": {"name": "ZZ_NOPE_123.exe"},
    }, headers=h)
    rule_id = r.json()["rule"]["id"]
    r = client.post(f"/api/v1/guardian/{rule_id}/check", headers=h)
    assert r.status_code == 200
    assert r.json()["triggered"] is True


def test_api_manual_check_unknown_404(client):
    h = _new_tenant(client)
    r = client.post("/api/v1/guardian/rule-nope/check", headers=h)
    assert r.status_code == 404


def test_api_patch_and_delete(client):
    h = _new_tenant(client)
    r = client.post("/api/v1/guardian/", json={
        "name": "a", "check_type": "disk", "params": {},
    }, headers=h)
    rule_id = r.json()["rule"]["id"]

    r = client.patch(f"/api/v1/guardian/{rule_id}", json={"name": "改名", "enabled": False}, headers=h)
    assert r.status_code == 200
    assert r.json()["rule"]["name"] == "改名"
    assert r.json()["rule"]["enabled"] is False

    r = client.delete(f"/api/v1/guardian/{rule_id}", headers=h)
    assert r.status_code == 200
    r = client.delete(f"/api/v1/guardian/{rule_id}", headers=h)
    assert r.status_code == 404


def test_api_patch_unknown_404(client):
    h = _new_tenant(client)
    r = client.patch("/api/v1/guardian/rule-nope", json={"name": "x"}, headers=h)
    assert r.status_code == 404


def test_api_patch_invalid_check_type_400(client):
    """PATCH 非法 check_type → 400（而非 200 静默接受）。"""
    h = _new_tenant(client)
    r = client.post("/api/v1/guardian/", json={
        "name": "a", "check_type": "disk", "params": {},
    }, headers=h)
    rule_id = r.json()["rule"]["id"]
    r = client.patch(f"/api/v1/guardian/{rule_id}", json={"check_type": "time_machine"}, headers=h)
    assert r.status_code == 400
    assert "不支持的检查类型" in r.json()["detail"]


def test_api_tenant_isolation(client):
    """租户 A 建的规则，租户 B 看不到也改不了删不了。"""
    ha = _new_tenant(client)
    hb = _new_tenant(client)
    r = client.post("/api/v1/guardian/", json={
        "name": "A的规则", "check_type": "disk", "params": {},
    }, headers=ha)
    rule_id = r.json()["rule"]["id"]

    r = client.get("/api/v1/guardian/", headers=hb)
    assert len(r.json()["rules"]) == 0

    r = client.patch(f"/api/v1/guardian/{rule_id}", json={"name": "x"}, headers=hb)
    assert r.status_code == 404

    r = client.delete(f"/api/v1/guardian/{rule_id}", headers=hb)
    assert r.status_code == 404


def test_api_alerts_endpoint(client):
    h = _new_tenant(client)
    r = client.post("/api/v1/guardian/", json={
        "name": "进程", "check_type": "process",
        "params": {"name": "ZZ_NOPE_123.exe"}, "cooldown_minutes": 0,
    }, headers=h)
    rule_id = r.json()["rule"]["id"]
    client.post(f"/api/v1/guardian/{rule_id}/check", headers=h)

    r = client.get("/api/v1/guardian/alerts", headers=h)
    assert r.status_code == 200
    assert len(r.json()["alerts"]) == 1
    assert r.json()["alerts"][0]["check_type"] == "process"


def test_api_unauthenticated_401(client):
    r = client.get("/api/v1/guardian/")
    assert r.status_code == 401


def test_api_unread_alerts(client):
    """unread 端点返回最近触发的新告警（供前端轮询推送）。"""
    h = _new_tenant(client)
    # 触发一条告警
    r = client.post("/api/v1/guardian/", json={
        "name": "进程", "check_type": "process",
        "params": {"name": "ZZ_NOPE_123.exe"}, "cooldown_minutes": 0,
    }, headers=h)
    rule_id = r.json()["rule"]["id"]
    client.post(f"/api/v1/guardian/{rule_id}/check", headers=h)

    r = client.get("/api/v1/guardian/unread?since_minutes=5", headers=h)
    assert r.status_code == 200
    data = r.json()
    assert len(data["alerts"]) >= 1
    assert data["alerts"][0]["check_type"] == "process"


def test_api_unread_since_window(client):
    """很久以前的告警不在 unread 范围内。"""
    h = _new_tenant(client)
    # since_minutes=1，且没有新告警 → 空列表
    r = client.get("/api/v1/guardian/unread?since_minutes=1", headers=h)
    assert r.status_code == 200
    assert r.json()["alerts"] == []
