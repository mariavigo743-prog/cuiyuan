"""微信消息 → 网页引擎桥测试。

覆盖（隔离 DEVAI_HOME，mock litellm 不打网络）：
- 微信会话创建/复用（同一微信用户同一会话，metadata 标记）
- 审批模式 auto
- 多轮 history 传入（_load_history 角色交替）
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

_TMP_HOME = tempfile.mkdtemp(prefix="devai-wx-bridge-test-")
os.environ["DEVAI_HOME"] = _TMP_HOME
os.environ.setdefault("DEVAI_RAG_ENABLED", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _store():
    from devai.api.deps import get_session_store

    return get_session_store()


def test_wechat_conversation_created_and_reused():
    """同一微信用户两次调用 → 同一会话，metadata 标记 source_platform=weixin。"""
    from devai.gateway.wechat_bridge import get_or_create_wechat_conversation

    store = _store()
    conv1 = get_or_create_wechat_conversation(store, "wx-tenant", "u123@im.wechat")
    conv2 = get_or_create_wechat_conversation(store, "wx-tenant", "u123@im.wechat")
    assert conv1 == conv2, "同一微信用户应复用同一会话"

    conv = store.get_conversation(conv1)
    meta = json.loads(conv["metadata"] or "{}")
    assert meta.get("source_platform") == "weixin"
    assert meta.get("source_chat_id") == "u123@im.wechat"
    # 审批模式 auto（get_approval_mode 需传 conv dict）
    assert store.get_approval_mode(conv) == "auto"


def test_wechat_different_users_different_conversations():
    """不同微信用户 → 不同会话。"""
    from devai.gateway.wechat_bridge import get_or_create_wechat_conversation

    store = _store()
    a = get_or_create_wechat_conversation(store, "wx-tenant", "userA@im.wechat")
    b = get_or_create_wechat_conversation(store, "wx-tenant", "userB@im.wechat")
    assert a != b


def test_wechat_custom_approval_mode():
    """approval_mode 可自定义（默认 auto）。"""
    from devai.gateway.wechat_bridge import get_or_create_wechat_conversation

    store = _store()
    conv_id = get_or_create_wechat_conversation(store, "wx-tenant", "u-custom@im.wechat",
                                                approval_mode="standard")
    conv = store.get_conversation(conv_id)
    assert store.get_approval_mode(conv) == "standard"


def test_wechat_history_alternation():
    """load_wechat_history 复用 _load_history 角色交替逻辑。"""
    from devai.api.deps import get_session_store
    from devai.gateway.wechat_bridge import get_or_create_wechat_conversation, load_wechat_history

    store = get_session_store()
    conv = get_or_create_wechat_conversation(store, "wx-tenant", "u-hist@im.wechat")
    # 写入 user/assistant 多轮（含 tool 消息，应被过滤）
    store.append_message(conv, "user", "你好")
    store.append_message(conv, "assistant", "你好！")
    store.append_message(conv, "user", "再问一个")
    # tool 消息应被 _load_history 过滤；末尾未完成的 user 轮次被丢弃（强制以 assistant 结尾）
    hist = load_wechat_history(store, conv)
    assert all(h["role"] in ("user", "assistant") for h in hist)
    assert [h["role"] for h in hist] == ["user", "assistant"]


def test_wechat_runner_uses_chat_sync(monkeypatch, tmp_path):
    """runner._handle_weixin 调 _chat_sync 而非 agent.run。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.gateway.runner import GatewayRunner
    from devai.gateway.config import GatewayConfig, PlatformConfig

    calls = {"chat_sync": 0}

    # mock chat._chat_sync（runner 局部 import 它）
    async def fake_chat_sync(*args, **kwargs):
        calls["chat_sync"] += 1
        class R:
            response = "微信回复"  # ChatResponse 字段是 response
        return R()

    import devai.api.routes.chat as chat_mod
    monkeypatch.setattr(chat_mod, "_chat_sync", fake_chat_sync)

    config = GatewayConfig(platforms=[PlatformConfig(platform="weixin", enabled=True)])
    runner = GatewayRunner(config)
    # 用假的 session_manager/authorize/send_reply
    runner._authorize = lambda e: True

    sent = {}
    async def fake_send(source, adapter=None, content=""):
        sent["content"] = content

    runner._send_reply = fake_send

    from devai.platforms.base import MessageEvent
    from devai.gateway.session import SessionSource

    import asyncio
    ev = MessageEvent(text="在吗", platform="weixin", chat_id="u1", user_id="u1")
    src = SessionSource.from_event(ev)
    asyncio.run(runner._handle_weixin(ev, src))

    assert calls["chat_sync"] == 1, "微信应走 _chat_sync"
    assert sent.get("content") == "微信回复"
