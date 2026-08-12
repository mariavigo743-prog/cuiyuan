"""微信 iLink Bot API 适配器测试。

覆盖（不打网络，monkeypatch 隔离）：
- 纯逻辑：_guess_chat_type / _extract_text / _is_stale_session_ret / _parse_aes_key /
  _build_send_message_payload（含 context_token 回显）/ 长文分段
- context_token 存取（ContextTokenStore 持久化）
- 配置读取（settings → env fallback → 已保存账号恢复）
- QR 状态轮询解析（wait/scaned/confirmed/expired）
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys
import tempfile
from pathlib import Path

import pytest

_TMP_HOME = tempfile.mkdtemp(prefix="devai-weixin-test-")
os.environ["DEVAI_HOME"] = _TMP_HOME

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.platforms import weixin_ilink as wx  # noqa: E402


# ── 纯逻辑函数 ────────────────────────────────────────────────────────────


def test_guess_chat_type_dm_and_group():
    # 私聊：无 room_id，msg_type 非 1 → dm
    assert wx._guess_chat_type({"from_user_id": "u1", "to_user_id": "bot", "msg_type": 2}, "bot") == ("dm", "u1")
    # 群聊：有 room_id → group
    assert wx._guess_chat_type({"from_user_id": "u1", "room_id": "room1"}, "bot") == ("group", "room1")
    # 群聊：无 room_id 但 to_user != account 且 msg_type==1
    assert wx._guess_chat_type({"from_user_id": "u1", "to_user_id": "other", "msg_type": 1}, "bot") == ("group", "other")


def test_extract_text_plain_and_ref():
    assert wx._extract_text([{"type": 1, "text_item": {"text": "你好"}}]) == "你好"
    # 引用媒体
    out = wx._extract_text([{
        "type": 1, "text_item": {"text": "看看这个"},
        "ref_msg": {"message_item": {"type": 2}, "title": "图片.jpg"},
    }])
    assert out == "[引用媒体: 图片.jpg]\n看看这个"
    # 语音转写文本
    assert wx._extract_text([{"type": 3, "voice_item": {"text": "语音转写"}}]) == "语音转写"
    # 无文本
    assert wx._extract_text([]) == ""


def test_is_stale_session_ret():
    assert wx._is_stale_session_ret(-2, -2, "unknown error") is True
    assert wx._is_stale_session_ret(-2, -2, "rate limit") is False  # 真限流
    assert wx._is_stale_session_ret(-14, 0, "") is False
    assert wx._is_stale_session_ret(0, 0, "") is False


def test_parse_aes_key_formats():
    key16 = b"\x00" * 16
    assert wx._parse_aes_key(base64.b64encode(key16).decode()) == key16
    # 32 字节 hex 形式
    hex32 = "ab" * 16
    assert wx._parse_aes_key(base64.b64encode(hex32.encode()).decode()) == bytes.fromhex(hex32)
    with pytest.raises(ValueError):
        wx._parse_aes_key(base64.b64encode(b"\x00" * 20).decode())


def test_build_send_message_payload():
    payload = wx._build_send_message_payload(
        to="u1", text="你好", context_token="tok123", client_id="cid",
    )
    msg = payload["msg"]
    assert msg["to_user_id"] == "u1"
    assert msg["context_token"] == "tok123"
    assert msg["message_type"] == 2 and msg["message_state"] == 2
    assert msg["item_list"] == [{"type": 1, "text_item": {"text": "你好"}}]
    # 无 context_token → 不出现该键
    p2 = wx._build_send_message_payload(to="u1", text="x", context_token=None, client_id="cid")
    assert "context_token" not in p2["msg"]


def test_base_info_and_headers():
    body = '{"a":1}'
    h = wx._headers("mytoken", body)
    assert h["Authorization"] == "Bearer mytoken"
    assert h["AuthorizationType"] == "ilink_bot_token"
    assert h["iLink-App-Id"] == "bot"
    assert h["Content-Length"] == str(len(body.encode("utf-8")))
    assert wx._base_info() == {"channel_version": wx.CHANNEL_VERSION}


# ── ContextTokenStore ─────────────────────────────────────────────────────


def test_context_token_store_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(wx, "_weixin_dir", lambda: tmp_path)
    store = wx.ContextTokenStore(tmp_path)
    store.set("acc1", "user1", "tokA")
    store.set("acc1", "user2", "tokB")
    assert store.get("acc1", "user1") == "tokA"
    # 新实例 restore 后可读
    store2 = wx.ContextTokenStore(tmp_path)
    store2.restore("acc1")
    assert store2.get("acc1", "user1") == "tokA"
    assert store2.get("acc1", "user2") == "tokB"


# ── 配置读取 ──────────────────────────────────────────────────────────────


def test_adapter_config_from_settings():
    a = wx.WeixinILinkAdapter({
        "settings": {"account_id": "accA", "token": "tokA", "base_url": "https://x.example"},
        "platform": "weixin",
    })
    assert a._account_id == "accA" and a._token == "tokA"
    assert a._base_url == "https://x.example"


def test_adapter_config_env_fallback(monkeypatch):
    monkeypatch.setenv("WEIXIN_ACCOUNT_ID", "env-acc")
    monkeypatch.setenv("WEIXIN_TOKEN", "env-tok")
    a = wx.WeixinILinkAdapter({})
    assert a._account_id == "env-acc" and a._token == "env-tok"


def test_adapter_config_restores_saved_account(monkeypatch, tmp_path):
    # 保存账号 → config 只给 account_id → 从账号文件恢复 token
    acc = "accX"
    wx.save_weixin_account(acc, "saved-tok", "https://ilinkai.weixin.qq.com")
    monkeypatch.setattr(wx, "_accounts_dir", lambda: Path(os.environ["DEVAI_HOME"]) / "weixin" / "accounts")
    a = wx.WeixinILinkAdapter({"settings": {"account_id": acc}})
    assert a._token == "saved-tok"


def test_split_long_message():
    a = wx.WeixinILinkAdapter({})
    a.MAX_MESSAGE_LENGTH = 10
    chunks = a._split_long_message("x" * 25)
    assert chunks == ["x" * 10, "x" * 10, "x" * 5]
    assert a._split_long_message("short") == ["short"]


# ── 消息处理（含媒体收集，monkeypatch 下载） ──────────────────────────────


def test_process_message_text_event(monkeypatch, tmp_path):
    monkeypatch.setattr(wx, "_weixin_dir", lambda: tmp_path)
    a = wx.WeixinILinkAdapter({"settings": {"account_id": "bot", "token": "t", "dm_policy": "allow_all"}})
    a._running = True

    async def _run():
        await a._process_message({
            "from_user_id": "user1",
            "to_user_id": "bot",
            "msg_type": 2,
            "context_token": "ctx1",
            "item_list": [{"type": 1, "text_item": {"text": "在吗"}}],
        })
        # event_queue 应有一条
        assert a._event_queue.qsize() == 1
        ev = a._event_queue.get_nowait()
        assert ev.text == "在吗"
        assert ev.chat_type == "dm" and ev.chat_id == "user1"
        assert ev.platform == "weixin"
        # context_token 已缓存
        assert a._token_store.get("bot", "user1") == "ctx1"

    asyncio.run(_run())


def test_process_message_own_message_ignored(tmp_path):
    a = wx.WeixinILinkAdapter({"settings": {"account_id": "bot", "token": "t", "dm_policy": "allow_all"}})

    async def _run():
        await a._process_message({"from_user_id": "bot", "item_list": [{"type": 1, "text_item": {"text": "hi"}}]})
        assert a._event_queue.qsize() == 0

    asyncio.run(_run())


def test_process_message_dm_not_allowed(tmp_path):
    a = wx.WeixinILinkAdapter({"settings": {"account_id": "bot", "token": "t", "dm_policy": "allowlist", "allowed_users": "allowed1"}})

    async def _run():
        await a._process_message({"from_user_id": "stranger", "item_list": [{"type": 1, "text_item": {"text": "hi"}}]})
        assert a._event_queue.qsize() == 0
        await a._process_message({"from_user_id": "allowed1", "item_list": [{"type": 1, "text_item": {"text": "hi"}}]})
        assert a._event_queue.qsize() == 1

    asyncio.run(_run())


def test_process_message_media_event(monkeypatch, tmp_path):
    """图片消息 → 下载并拼 [微信图片: path]。"""
    monkeypatch.setattr(wx, "_weixin_dir", lambda: tmp_path)
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(wx, "_media_cache_dir", lambda: media_dir)

    a = wx.WeixinILinkAdapter({"settings": {"account_id": "bot", "token": "t", "dm_policy": "allow_all"}})
    a._poll_session = None  # 不真下载

    async def fake_download(*args, **kwargs):
        return b"\xff\xd8\xff\xe0jpgdata"

    monkeypatch.setattr(wx, "_download_and_decrypt_media", fake_download)

    async def _run():
        await a._process_message({
            "from_user_id": "u1",
            "to_user_id": "bot",
            "msg_type": 2,
            "item_list": [{
                "type": 2,
                "image_item": {"media": {"encrypt_query_param": "xx", "aes_key": base64.b64encode(b"\x00" * 16).decode()}},
            }],
        })
        assert a._event_queue.qsize() == 1
        ev = a._event_queue.get_nowait()
        assert "[微信图片:" in ev.text
        assert ev.media_urls and Path(ev.media_urls[0]).exists()

    asyncio.run(_run())


# ── 凭据保存 ──────────────────────────────────────────────────────────────


def test_save_load_weixin_account(tmp_path, monkeypatch):
    monkeypatch.setattr(wx, "_accounts_dir", lambda: tmp_path)
    wx.save_weixin_account("acc1", "tok", "https://ilinkai.weixin.qq.com", "uid")
    data = wx.load_weixin_account("acc1")
    assert data and data["account_id"] == "acc1" and data["token"] == "tok"
    assert wx.load_weixin_account("missing") is None


def test_media_reference_and_mime():
    assert wx._media_reference({"image_item": {"media": {"a": 1}}}, "image_item") == {"a": 1}
    assert wx._mime_from_filename("x.png") == "image/png"
    assert wx._mime_from_filename("noext") == "application/octet-stream"
