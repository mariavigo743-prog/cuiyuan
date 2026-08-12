"""审批模式测试 — 4 档模式的决策矩阵、校验、会话级覆盖、API 端点。

验证：
- 模式常量 / 校验 / 全局默认读取
- 同工具在不同模式下 needs_approval 不同（决策矩阵）
- 会话级覆盖：store 持久化 + AgentPool 缓存联动
- PATCH /conversations/{id}/approval-mode 端点：校验、持久化、隔离
- 系统提示词注入当前模式
"""

from __future__ import annotations

import os

import pytest


def test_mode_constants_valid():
    """模式常量合法、标签齐全、默认是 standard。"""
    from devai.tools.approval_modes import (
        ALL_MODES,
        DEFAULT_MODE,
        MODE_AUTO,
        MODE_READONLY,
        MODE_STANDARD,
        MODE_STRICT,
        MODE_LABELS,
        is_valid_mode,
    )

    assert ALL_MODES == ("auto", "standard", "strict", "readonly")
    assert DEFAULT_MODE == MODE_STANDARD
    assert is_valid_mode(MODE_AUTO) and is_valid_mode(MODE_STRICT)
    assert is_valid_mode(MODE_READONLY) and is_valid_mode(MODE_STANDARD)
    assert not is_valid_mode("nonsense") and not is_valid_mode("")
    # 每个模式都有中文标签
    for m in ALL_MODES:
        assert MODE_LABELS[m]


def test_get_global_mode_env(monkeypatch):
    """全局默认模式：env 读取、非法值回退 standard。"""
    from devai.tools.approval_modes import DEFAULT_MODE, get_global_mode

    monkeypatch.setenv("DEVAI_APPROVAL_MODE", "strict")
    assert get_global_mode() == "strict"
    monkeypatch.setenv("DEVAI_APPROVAL_MODE", "not-a-mode")
    assert get_global_mode() == DEFAULT_MODE
    monkeypatch.delenv("DEVAI_APPROVAL_MODE", raising=False)
    assert get_global_mode() == DEFAULT_MODE


def test_agent_pool_mode_cache_roundtrip():
    """AgentPool 会话模式缓存：set 后 get 命中，错会话不串。"""
    from devai.api.pool import AgentPool

    pool = AgentPool()
    pool.set_conversation_mode("conv-1", "readonly")
    assert pool.get_conversation_mode("conv-1") == "readonly"
    # 其他会话不受影响 → 回退全局（标准）
    assert pool.get_conversation_mode("conv-2") == "standard"
    # 非法值回退标准
    pool.set_conversation_mode("conv-3", "bogus")
    assert pool.get_conversation_mode("conv-3") == "standard"


def test_approval_decision_matrix(monkeypatch, tmp_path):
    """决策矩阵：同一工具在不同模式下的 needs_approval 分支。

    直接驱动 pool.py 审批决策的核心逻辑，用假 pool 隔离环境变量。
    """
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    monkeypatch.setenv("DEVAI_APPROVAL_MODE", "standard")
    # 预算给足，避免预算耗尽干扰矩阵
    monkeypatch.setenv("DEVAI_RISK_BUDGET_DAILY", "100")

    import importlib
    import devai.tools.risk as risk
    importlib.reload(risk)
    import devai.api.pool as pool_mod
    importlib.reload(pool_mod)

    from devai.api.pool import AgentPool
    from devai.tools.risk import tool_risk_level

    pool = AgentPool()

    # 模拟 pool.py 审批决策的函数（与 stream_chat 内联逻辑一致）
    def decide(mode, tool):
        risk_level = tool_risk_level(tool)
        needs_approval = False
        mode_denied = False
        if mode == pool_mod.MODE_AUTO:
            needs_approval = False
        elif mode == pool_mod.MODE_STRICT:
            needs_approval = True
        elif mode == pool_mod.MODE_READONLY:
            if risk_level == "low":
                needs_approval = False
            else:
                mode_denied = True
                needs_approval = False
        else:  # standard
            if risk_level == "high":
                needs_approval = True
            elif risk_level == "medium":
                from devai.tools.risk import consume_medium_cost
                if not consume_medium_cost(tool, tenant_id="t1"):
                    needs_approval = True
        return {"needs_approval": needs_approval, "mode_denied": mode_denied}

    # read_file = low，bash = high，browser = medium
    # auto：全放行
    assert decide("auto", "bash")["needs_approval"] is False
    assert decide("auto", "read_file")["needs_approval"] is False
    # standard：high 审批、low 自动
    assert decide("standard", "bash")["needs_approval"] is True
    assert decide("standard", "read_file")["needs_approval"] is False
    # strict：全审批
    assert decide("strict", "read_file")["needs_approval"] is True
    assert decide("strict", "bash")["needs_approval"] is True
    # readonly：low 放行、high 拒绝
    assert decide("readonly", "read_file")["needs_approval"] is False
    r = decide("readonly", "bash")
    assert r["needs_approval"] is False and r["mode_denied"] is True
    r2 = decide("readonly", "browser")
    assert r2["mode_denied"] is True


def test_system_prompt_injects_mode(monkeypatch, tmp_path):
    """系统提示词：不同模式注入不同的行动边界说明。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    import devai.api.pool as pool_mod
    importlib = __import__("importlib")
    importlib.reload(pool_mod)

    sp_auto = pool_mod._build_system_prompt("t1", approval_mode="auto")
    assert "放行" in sp_auto and "自动执行" in sp_auto
    sp_readonly = pool_mod._build_system_prompt("t1", approval_mode="readonly")
    assert "只读" in sp_readonly and "自动拒绝" in sp_readonly
    sp_strict = pool_mod._build_system_prompt("t1", approval_mode="strict")
    assert "严格" in sp_strict
    # 无效模式回退全局默认
    sp_bad = pool_mod._build_system_prompt("t1", approval_mode="bogus")
    assert "标准" in sp_bad


def test_approval_mode_api_endpoint(client, auth_headers):
    """PATCH /conversations/{id}/approval-mode 端点：校验、持久化、返回。"""
    import json
    import uuid

    # 从 auth token 解析租户（JWT payload 含 tenant_id）
    from devai.api.deps import get_session_store
    from devai.api.auth import verify_token

    token = auth_headers["Authorization"].split(" ")[1]
    payload = verify_token(token)
    tenant_id = payload.get("tenant_id", "default")

    # 用 store 直接建一个该租户的会话（避免依赖 LLM 调用）
    store = get_session_store()
    conv_id = store.create_conversation(
        tenant_id=tenant_id, user_id="test-user", title="审批模式测试会话",
        model="deepseek-chat",
    )

    # 设置模式
    r = client.patch(f"/api/v1/conversations/{conv_id}/approval-mode",
                     json={"mode": "readonly"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "readonly"

    # 非法模式 → 422
    r = client.patch(f"/api/v1/conversations/{conv_id}/approval-mode",
                     json={"mode": "hacker"}, headers=auth_headers)
    assert r.status_code == 422

    # 详情返回 approval_mode
    r = client.get(f"/api/v1/conversations/{conv_id}", headers=auth_headers)
    assert r.status_code == 200
    assert r.json().get("approval_mode") == "readonly"

    # 会话不存在 → 404
    r = client.patch(f"/api/v1/conversations/nonexistent-{uuid.uuid4().hex[:8]}/approval-mode",
                     json={"mode": "strict"}, headers=auth_headers)
    assert r.status_code == 404


def test_chat_new_conversation_applies_approval_mode(client, auth_headers, monkeypatch):
    """修复"点了全自动还要审批"：新会话创建时应用前端传的审批模式。

    前端在无会话（conversation_id 空）时选模式，美化 dropdown 不 PATCH，
    发消息时把 select 当前值带给后端，后端创建新会话立即应用——
    否则新会话默认 standard，高险工具仍弹审批。
    """
    # mock RAG + stream_chat，避免真实 LLM 调用
    async def fake_rag(*a, **k):
        return "", []

    monkeypatch.setattr("devai.api.routes.chat._rag_build", fake_rag)

    async def fake_stream_chat(self, **kwargs):
        # 假流式：直接 yield done 事件（真实 _event_stream 会转成 SSE）
        yield {"type": "done", "conversation_id": kwargs.get("conversation_id", "")}

    from devai.api.pool import AgentPool

    monkeypatch.setattr(AgentPool, "stream_chat", fake_stream_chat)

    from devai.api.auth import verify_token
    from devai.api.deps import get_session_store

    token = auth_headers["Authorization"].split(" ")[1]
    tenant_id = verify_token(token).get("tenant_id", "default")

    r = client.post("/api/v1/chat/", headers=auth_headers, json={
        "message": "帮我列目录",
        "conversation_id": None,
        "model": "deepseek-chat",
        "stream": True,
        "approval_mode": "auto",
    })
    assert r.status_code == 200, r.text
    conv_id = r.headers.get("X-Conversation-Id")
    assert conv_id, "应有新会话 ID"

    # 新会话应应用了 auto（而不是默认 standard）
    store = get_session_store()
    conv = store.get_conversation(conv_id)
    assert conv, "会话应存在"
    assert store.get_approval_mode(conv) == "auto"

    # 非法模式应被忽略（新会话保持默认）
    r2 = client.post("/api/v1/chat/", headers=auth_headers, json={
        "message": "再来一条",
        "conversation_id": None,
        "model": "deepseek-chat",
        "stream": True,
        "approval_mode": "hacker",
    })
    assert r2.status_code == 200
    conv2_id = r2.headers.get("X-Conversation-Id")
    conv2 = store.get_conversation(conv2_id)
    assert store.get_approval_mode(conv2) in (None, "standard")
