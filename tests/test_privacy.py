"""统一脱敏层测试。

覆盖：
- redact_content：手机/身份证/银行卡/邮箱/密钥/IP/Bearer 脱敏，正常文本不动
- 开关：DEVAI_REDACT_ENABLED=0 返回原文
- trace 埋点脱敏：stream_chat 产生的 trace 不存原始手机号/密钥
- 审计脱敏：record_action 的 args/result 脱敏
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import pytest

_TMP_HOME = tempfile.mkdtemp(prefix="devai-privacy-test-")
os.environ["DEVAI_HOME"] = _TMP_HOME
os.environ.setdefault("DEVAI_RAG_ENABLED", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.privacy import redact_content  # noqa: E402


# ── redact_content ─────────────────────────────────────────────────────────


def test_redact_phone():
    assert "138****5678" in redact_content("我的手机号是13812345678，联系我")
    assert "13812345678" not in redact_content("手机13812345678")


def test_redact_id_card():
    out = redact_content("身份证 110101199001011234")
    assert "110***********1234" in out
    assert "110101199001011234" not in out


def test_redact_bank_card():
    out = redact_content("银行卡6222021234567890123")
    assert "6222********0123" in out
    assert "6222021234567890123" not in out


def test_redact_email():
    out = redact_content("联系 contact@example.com")
    assert "c***@example.com" in out
    assert "contact@example.com" not in out


def test_redact_api_key():
    out = redact_content("key 是 sk-abcdefghijklmnopqrstuvwxyz123456")
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in out
    assert "sk-a***3456" in out


def test_redact_bearer_token():
    out = redact_content("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0")
    assert "eyJhbGciOiJIUzI1NiJ9" not in out


def test_redact_ip():
    out = redact_content("连接 192.168.1.100")
    assert "192.168.***.***" in out
    assert "192.168.1.100" not in out


def test_redact_normal_text_unchanged():
    assert redact_content("今天天气不错，我们聊聊项目") == "今天天气不错，我们聊聊项目"
    assert redact_content("纯数字12345") == "纯数字12345"  # 短数字不脱敏


def test_redact_empty():
    assert redact_content("") == ""
    assert redact_content(None) is None


def test_redact_disabled(monkeypatch):
    monkeypatch.setenv("DEVAI_REDACT_ENABLED", "0")
    assert redact_content("手机13812345678") == "手机13812345678"
    monkeypatch.setenv("DEVAI_REDACT_ENABLED", "1")
    assert "138****5678" in redact_content("手机13812345678")


# ── 审计脱敏 ───────────────────────────────────────────────────────────────


def test_audit_redacts_sensitive(monkeypatch, tmp_path):
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.audit.log import record_action

    rec = record_action(
        tool="send_message",
        args={"to": "13812345678", "text": "你好"},
        result="已发送到 13812345678",
        tenant_id="t1",
    )
    assert "13812345678" not in str(rec["args"])
    assert "13812345678" not in str(rec["result"])
    assert "138****5678" in str(rec["args"])


def test_audit_keeps_structure(monkeypatch, tmp_path):
    """args 保持 dict 结构（值脱敏），前端 JSON.stringify 仍正常。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.audit.log import record_action

    rec = record_action(
        tool="read_file",
        args={"path": "/tmp/x.py", "lines": 10},
        result="ok",
        tenant_id="t1",
    )
    assert isinstance(rec["args"], dict)
    assert rec["args"]["path"] == "/tmp/x.py"  # 非敏感路径不动
    assert "lines" in rec["args"]


# ── trace 埋点脱敏 ─────────────────────────────────────────────────────────


def _chunk(content=None, finish=False, usage=None):
    class _Delta:
        def __init__(self):
            self.content = content
            self.tool_calls = []
            self.reasoning_content = None

    class _Choice:
        def __init__(self):
            self.delta = _Delta()

    class _Chunk:
        pass

    c = _Chunk()
    c.choices = [] if finish else [_Choice()]
    c.usage = usage
    c._hidden_params = {}
    return c


def test_stream_chat_trace_redacts_user_message(monkeypatch, tmp_path):
    """stream_chat 产生的 trace 不存原始手机号（进分析管道脱敏）。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.api.pool import AgentPool

    async def fake_acompletion(**kwargs):
        async def gen():
            yield _chunk(content="你好")
            yield _chunk(finish=True, usage={
                "prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
            })
        return gen()

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    pool = AgentPool()
    try:
        async def _collect():
            async for _it in pool.stream_chat("t-priv", "我的手机号是13812345678", conversation_id="pc-1"):
                pass
        asyncio.run(_collect())
        from devai.api.deps import get_session_store

        db = get_session_store()._get_db("t-priv")
        rows = db.list_traces(tenant_id="t-priv")
        assert len(rows) == 1
        msg = rows[0]["user_message"]
        assert "13812345678" not in msg, f"trace 应脱敏手机号, got: {msg}"
        assert "138****5678" in msg
    finally:
        pool.shutdown()
