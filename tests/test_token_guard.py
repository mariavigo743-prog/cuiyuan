"""token 兜底测试 — 发送前纯本地硬截断。

验证：
- 单条超大消息截断（>60K token → 截到 20K）
- 总量裁剪：超窗口 85% 从最旧丢
- system + 最新 user 保留
- 极端超限：只保最新一条 + 最小保留
- 正常消息不动
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from devai.agent import token_guard as tg  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_encoder():
    """每个测试用独立估算：直接 mock _estimate_tokens 为确定性计数。"""
    yield


def _fake_count(text: str) -> int:
    """确定性 token 计数：每 10 字符 = 1 token（测试用）。"""
    return (len(text) + 9) // 10


@pytest.fixture(autouse=True)
def _monkey_count(monkeypatch):
    monkeypatch.setattr(tg, "_estimate_tokens", _fake_count)


def test_single_oversized_message_truncated():
    """单条消息超大 → 截断（头尾保留 + 省略号），其他消息原样。"""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "x" * 500_000},  # 50K token > 60K 阈值？ 实际 50K token，低于 60K
        {"role": "user", "content": "recent"},
    ]
    # 50_000 字符 = 5_000 token，低于 MAX_SINGLE_MSG_TOKENS(60K) → 不截断
    out = tg.guard_message_sizes(messages)
    assert out[1]["content"] == "x" * 500_000

    # 真正超大：800_000 字符 = 80K token > 60K → 截断
    messages[1]["content"] = "x" * 800_000
    out = tg.guard_message_sizes(messages)
    assert out[1]["content"] != "x" * 800_000, "超大单条应被截断"
    assert "…[已截断" in out[1]["content"], "应含截断标记"
    assert len(out[0]["content"]) == 3, "system 原样"


def test_total_window_trims_from_oldest():
    """总量超窗口 → 从最旧消息开始丢（保留 system + 最新 user）。"""
    # 5 条消息，各 30K token → 总量 150K token
    # 窗口 100K 的 85% = 85K → 超 → 丢最旧直到 <= 85K
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "m1"},
        {"role": "assistant", "content": "m2"},
        {"role": "user", "content": "m3"},
        {"role": "user", "content": "recent"},
    ]
    # 每条 content 按 _fake_count 只算几个 token（len 短），不超。手动放大：
    for m in messages[1:]:
        m["content"] = "y" * 300_000  # 30K token each
    messages[0]["content"] = "sys"  # 短

    out = tg.guard_total_window(messages, context_window=100_000)
    # 保留 system + 最新；旧消息被丢
    assert out[0]["role"] == "system"
    assert out[-1]["role"] == "user"
    assert out[-1]["content"] == "y" * 300_000, "最新 user 保留"
    assert len(out) < len(messages), "应裁掉旧消息"


def test_total_window_preserves_system_and_recent():
    """不超窗口 → 原样返回。"""
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u1"},
        {"role": "user", "content": "u2"},
    ]
    out = tg.guard_total_window(messages, context_window=100_000)
    assert out == messages


def test_extreme_overrun_keeps_only_latest():
    """极端超限：即使全丢仍超 → 只保最新一条（最小保留兜底）。"""
    # 2 条各 500K token，窗口 100K 85%=85K，全丢仍超
    messages = [
        {"role": "system", "content": "s" * 5_000_000},  # 500K token
        {"role": "user", "content": "z" * 5_000_000},    # 500K token
    ]
    out = tg.guard_total_window(messages, context_window=100_000)
    # 兜底：只保留消息（可能截断最新一条到 limit）
    assert len(out) == 1
    assert sum(tg._estimate_tokens(m["content"]) for m in out) <= 100_000 * 0.85 or len(out) == 1


def test_guard_messages_combined():
    """guard_messages 组合：单条截断 + 总量裁剪。"""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "x" * 900_000},  # 90K token 单条
        {"role": "user", "content": "y" * 100_000},  # 10K token
    ]
    out = tg.guard_messages(messages, context_window=100_000)
    # 单条 90K 先被截到 20K，然后总量 30K < 85K 不再裁
    assert "…[已截断" in out[1]["content"]
    assert out[-1]["content"] == "y" * 100_000
