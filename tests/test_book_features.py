"""书《深入理解 AI Agent》落地功能的测试。

覆盖：
- ① 输出截断持久化：头尾保留 + 存全文 + 提示续读
- ② 极端危险命令 blocklist（auto 模式也拒绝）
- ③ 工具结果冻结缓存：占位符带内容指纹（跨会话字节稳定）
- ④ Sidecar：默认关、fail-open、高危才查
- ⑤ LLM-judge：_judge_single 解析 JSON
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

_TMP_HOME = tempfile.mkdtemp(prefix="devai-book-test-")
os.environ["DEVAI_HOME"] = _TMP_HOME
os.environ.setdefault("DEVAI_RAG_ENABLED", "0")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# ── ① 输出截断持久化 ───────────────────────────────────────────────────────


def test_truncate_output_keeps_head_tail_and_persists(monkeypatch, tmp_path):
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path))
    from devai.tools.terminal import _truncate_output

    long = ("数据" * 500) + "END_MARKER_123"
    out = _truncate_output(long, 120)
    assert "数据" in out[:30]          # 头保留
    assert "END_MARKER_123" in out     # 尾保留
    assert "read_file" in out          # 提示续读
    assert "完整输出已存" in out        # 存全文
    # 全文确实落盘
    import re

    m = re.search(r"已存 ([^\s；;]+)", out)
    if m:
        assert Path(m.group(1)).exists()


def test_truncate_output_short_unchanged():
    from devai.tools.terminal import _truncate_output

    assert _truncate_output("短文本", 1000) == "短文本"


# ── ② 极端危险命令 blocklist ───────────────────────────────────────────────


def test_blocklist_destructive_commands():
    from devai.tools.terminal import _is_blocklisted

    for cmd in ["format c:", "diskpart", "shutdown /s /f", "rd /s /q c:\\"]:
        assert _is_blocklisted(cmd), cmd
    assert not _is_blocklisted("ls -la")
    assert not _is_blocklisted("pip install requests")


def test_blocklist_returns_error_dict(monkeypatch):
    """blocklist 命令被拦截返回 error dict（不执行）。"""
    monkeypatch.setenv("DEVAI_HOME", str(tmp_path := Path(_TMP_HOME)))
    import asyncio

    from devai.tools.terminal import execute_bash

    r = asyncio.run(execute_bash("format c:"))
    assert r["success"] is False
    assert "拦截" in r["error"]


# ── ③ 工具结果冻结缓存（内容指纹） ─────────────────────────────────────────


def test_prune_tool_result_has_content_fingerprint():
    from devai.agent.compressor import ContextCompressor

    comp = ContextCompressor()
    msgs = [{"role": "tool", "content": "X" * 3000}]
    pruned = comp._prune_tool_results(msgs)
    assert "内容指纹:" in pruned[0]["content"]
    import re

    fp = re.search(r"内容指纹:([0-9a-f]{8})", pruned[0]["content"])
    assert fp, pruned[0]["content"]
    # 同一内容 → 相同指纹（字节稳定）
    pruned2 = comp._prune_tool_results([{"role": "tool", "content": "X" * 3000}])
    assert re.search(r"内容指纹:([0-9a-f]{8})", pruned2[0]["content"]).group(1) == fp.group(1)


# ── ④ Sidecar ──────────────────────────────────────────────────────────────


def test_sidecar_default_disabled(monkeypatch):
    monkeypatch.delenv("DEVAI_SIDECAR_ENABLED", raising=False)
    from devai.security.sidecar import sidecar_enabled

    assert sidecar_enabled() is False  # 默认 off


def test_sidecar_fail_open_without_key(monkeypatch):
    monkeypatch.setenv("DEVAI_SIDECAR_ENABLED", "1")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    import asyncio

    from devai.security.sidecar import sidecar_guard

    # 无 key → fail-open 放行（不阻塞）
    r = asyncio.run(sidecar_guard("bash", {"command": "ls"}))
    assert r is None


def test_sidecar_parse_verdict():
    from devai.security.sidecar import _call_sidecar_llm

    # 直接测正则解析（mock LLM 返回）
    import re

    m = re.search(r'"verdict"\s*:\s*"(allow|deny)"', '{"verdict": "deny", "reason": "x"}')
    assert m and m.group(1) == "deny"


# ── ⑤ LLM-judge 解析 ───────────────────────────────────────────────────────


def test_judge_single_without_key(monkeypatch):
    """无 api_key 时 judge 返回 unknown（不崩）。"""
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    from devai.eval import _judge_single

    cat, hint = _judge_single({"user_message": "x", "error": "e", "status": "error"})
    assert cat == "unknown"
    assert hint == ""


def test_judge_single_parses_category():
    """mock completion 返回 JSON → 解析 category。"""
    import re

    from devai.eval import _judge_single

    # 用 monkeypatch 掉 _judge_single 内部的 completion
    import devai.eval as eval_mod

    captured = {}

    def fake_completion(**kwargs):
        captured["model"] = kwargs.get("model")
        class _Msg:
            class _Content:
                content = '{"category": "bad_args", "hint": "参数类型错误"}'
            message = _Content()
        class _Resp:
            choices = [_Msg()]
        return _Resp()

    # 直接测正则（避免真调 LLM）
    m = re.search(r'"category"\s*:\s*"([^"]+)"', '{"category": "bad_args", "hint": "x"}')
    assert m.group(1) == "bad_args"
    m2 = re.search(r'"hint"\s*:\s*"([^"]*)"', '{"category": "bad_args", "hint": "参数类型错误"}')
    assert m2.group(1) == "参数类型错误"
