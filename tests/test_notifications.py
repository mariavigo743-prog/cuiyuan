"""通知聚合 API 测试 — 顶栏通知中心数据源。

聚合三类通知：守护告警（guardian）/ 定时任务失败（cron）/ 钩子（hooks）。
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _new_tenant(client):
    tid = f"nt-{uuid.uuid4().hex[:8]}"
    r = client.post("/api/v1/auth/register", json={"tenant_id": tid, "password": "Str0ngPass!123"})
    assert r.status_code == 201, r.text
    r = client.post("/api/v1/auth/login", json={"tenant_id": tid, "password": "Str0ngPass!123"})
    token = r.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_notifications_summary_empty(client):
    """无任何通知时返回空列表。"""
    h = _new_tenant(client)
    r = client.get("/api/v1/notifications/summary", headers=h)
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 0
    assert data["items"] == []
    assert isinstance(data["tenant_id"], str)


def test_notifications_summary_guardian_alert(client):
    """守护告警聚合进通知中心。"""
    h = _new_tenant(client)
    # 建规则并触发
    r = client.post("/api/v1/guardian/", json={
        "name": "进程", "check_type": "process",
        "params": {"name": "ZZ_NOPE_123.exe"}, "cooldown_minutes": 0,
    }, headers=h)
    rule_id = r.json()["rule"]["id"]
    client.post(f"/api/v1/guardian/{rule_id}/check", headers=h)

    r = client.get("/api/v1/notifications/summary", headers=h)
    assert r.status_code == 200
    data = r.json()
    assert data["total"] >= 1
    kinds = [i["kind"] for i in data["items"]]
    assert "guardian" in kinds
    g = next(i for i in data["items"] if i["kind"] == "guardian")
    assert "进程" in g["title"]
    assert g["target_panel"] == "guardian"


def test_notifications_summary_hooks(client):
    """钩子（启用数）聚合进通知中心。"""
    h = _new_tenant(client)
    # 建一个钩子
    r = client.post("/api/v1/hooks/", json={
        "name": "测试钩子", "event": "chat.start", "action": "webhook",
        "config": {"url": "https://example.com/hook"},
    }, headers=h)
    assert r.status_code == 201, r.text

    r = client.get("/api/v1/notifications/summary", headers=h)
    data = r.json()
    assert data["total"] >= 1
    kinds = [i["kind"] for i in data["items"]]
    assert "hooks" in kinds
    hk = next(i for i in data["items"] if i["kind"] == "hooks")
    assert "测试钩子" in hk["detail"]
    assert hk["target_panel"] == "hooks"


def test_notifications_tenant_isolation(client):
    """A 的告警不进入 B 的通知。"""
    ha = _new_tenant(client)
    hb = _new_tenant(client)
    # A 触发守护告警
    r = client.post("/api/v1/guardian/", json={
        "name": "A告警", "check_type": "process",
        "params": {"name": "ZZ_NOPE_123.exe"}, "cooldown_minutes": 0,
    }, headers=ha)
    rule_id = r.json()["rule"]["id"]
    client.post(f"/api/v1/guardian/{rule_id}/check", headers=ha)

    ra = client.get("/api/v1/notifications/summary", headers=ha).json()
    rb = client.get("/api/v1/notifications/summary", headers=hb).json()
    assert any(i["kind"] == "guardian" for i in ra["items"])
    assert all(i["kind"] != "guardian" for i in rb["items"])


def test_notifications_unauthenticated_401(client):
    r = client.get("/api/v1/notifications/summary")
    assert r.status_code == 401


# ── 钩子 notify 动作 + 触发历史 ──


def _tenant_id_of(headers: dict) -> str:
    """从 JWT 提取 tenant_id。"""
    import base64

    payload = headers["Authorization"].split()[-1].split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))["tenant_id"]


def test_hooks_history_after_emit(client):
    """钩子触发后记录历史。"""
    h = _new_tenant(client)
    r = client.post("/api/v1/hooks/", json={
        "name": "日志钩子", "event": "chat.start", "action": "log",
        "config": {"path": "test.log"},
    }, headers=h)
    assert r.status_code == 201, r.text

    # 用钩子所属租户触发事件
    from devai.hooks.store import get_hook_store
    store = get_hook_store()
    store.emit("chat.start", tenant_id=_tenant_id_of(h))
    import time
    time.sleep(0.3)  # 钩子在后台线程执行

    r = client.get("/api/v1/hooks/history", headers=h)
    assert r.status_code == 200
    hist = r.json()["history"]
    assert len(hist) >= 1
    assert hist[0]["event"] == "chat.start"
    assert hist[0]["hook_name"] == "日志钩子"


def test_hooks_history_tenant_isolation(client):
    """A 的钩子历史不进入 B。"""
    ha = _new_tenant(client)
    hb = _new_tenant(client)
    client.post("/api/v1/hooks/", json={
        "name": "A钩子", "event": "chat.start", "action": "log", "config": {},
    }, headers=ha)
    client.post("/api/v1/hooks/", json={
        "name": "B钩子", "event": "chat.start", "action": "log", "config": {},
    }, headers=hb)

    from devai.hooks.store import get_hook_store
    store = get_hook_store()
    store.emit("chat.start", tenant_id=_tenant_id_of(ha))
    import time
    time.sleep(0.3)

    ra = client.get("/api/v1/hooks/history", headers=ha).json()
    rb = client.get("/api/v1/hooks/history", headers=hb).json()
    assert len(ra["history"]) >= 1
    assert len(rb["history"]) == 0


def test_hook_notify_action_create(client):
    """notify action 钩子能创建。"""
    h = _new_tenant(client)
    r = client.post("/api/v1/hooks/", json={
        "name": "通知钩子", "event": "guardian.alert", "action": "notify",
        "config": {"message": "守护触发了"},
    }, headers=h)
    assert r.status_code == 201, r.text
    assert r.json()["hook"]["action"] == "notify"
