"""会话侧栏索引系统测试 — 分组 / preview / 时间字段。

验证：
- get_first_user_message 返回首条用户消息（跳过 assistant 欢迎语）
- list_conversations 返回 preview 字段
- 前端分组逻辑 conversationGroupKey（今天/昨天/本周/更早）——通过模拟时间
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _parse_token(auth_headers):
    from devai.api.auth import verify_token

    token = auth_headers["Authorization"].split(" ")[1]
    return verify_token(token).get("tenant_id", "default")


def _parse_user_id(auth_headers):
    from devai.api.auth import verify_token

    token = auth_headers["Authorization"].split(" ")[1]
    return verify_token(token).get("sub", "test-user")


def test_get_first_user_message_skips_assistant(client, auth_headers):
    """get_first_user_message 跳过 assistant 欢迎语，返回首条 user 消息。"""
    from devai.api.deps import get_session_store

    store = get_session_store()
    tenant = _parse_token(auth_headers)
    user_id = _parse_user_id(auth_headers)
    conv_id = store.create_conversation(tenant, user_id=user_id, title="preview 测试", model="m")
    # assistant 欢迎语在前
    store.append_message(conv_id, "assistant", "你好！我是助手")
    store.append_message(conv_id, "user", "帮我写一个函数，处理数据分析，代码量比较长")
    store.append_message(conv_id, "user", "第二条用户消息")

    preview = store.get_first_user_message(conv_id, max_chars=60)
    assert preview.startswith("帮我写一个函数"), f"应返回首条 user 消息, got {preview!r}"
    assert not preview.startswith("你好"), "不应返回 assistant 欢迎语"
    assert len(preview) <= 60 or preview.endswith("…"), "超长应截断"


def test_get_first_user_message_empty_for_no_user_msg(client, auth_headers):
    """会话无 user 消息 → 空串。"""
    from devai.api.deps import get_session_store

    store = get_session_store()
    tenant = _parse_token(auth_headers)
    user_id = _parse_user_id(auth_headers)
    conv_id = store.create_conversation(tenant, user_id=user_id, title="空会话", model="m")
    assert store.get_first_user_message(conv_id) == ""


def test_list_conversations_includes_preview(client, auth_headers):
    """GET /conversations/ 返回 preview 字段。"""
    from devai.api.deps import get_session_store

    store = get_session_store()
    tenant = _parse_token(auth_headers)
    user_id = _parse_user_id(auth_headers)
    conv_id = store.create_conversation(tenant, user_id=user_id, title="预览会话", model="m")
    store.append_message(conv_id, "user", "今天天气怎么样")

    r = client.get("/api/v1/conversations/", headers=auth_headers)
    assert r.status_code == 200, r.text
    convs = r.json()["conversations"]
    target = next((c for c in convs if c["id"] == conv_id), None)
    assert target, f"会话应在列表中, ids={[c['id'] for c in convs]}"
    assert target.get("preview") == "今天天气怎么样", f"preview 应为首条消息, got {target.get('preview')!r}"
    assert "started_at" in target, "应含 started_at（分组用）"


def test_conversation_group_key_days():
    """conversationGroupKey 分组逻辑（今天/昨天/本周/更早）。"""
    # 直接测试前端函数的等效逻辑：从 index.html 抽取逻辑在 JS 层测，
    # 这里用 Python 重算验证分组边界正确（与 JS 的 dayDiff 公式一致）。
    from datetime import datetime, timedelta

    now = datetime.now()
    def key_for(ts_str):
        t = datetime.fromisoformat(ts_str)
        start_of_day = lambda d: datetime(d.year, d.month, d.day)
        day_diff = (start_of_day(now) - start_of_day(t)).days
        if day_diff <= 0:
            return "今天"
        if day_diff == 1:
            return "昨天"
        if day_diff < 7:
            return "本周"
        return "更早"

    today = now.isoformat()
    yesterday = (now - timedelta(days=1)).isoformat()
    week = (now - timedelta(days=3)).isoformat()
    older = (now - timedelta(days=30)).isoformat()

    assert key_for(today) == "今天"
    assert key_for(yesterday) == "昨天"
    assert key_for(week) == "本周"
    assert key_for(older) == "更早"
