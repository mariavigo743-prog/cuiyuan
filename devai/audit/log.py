"""操作审计日志 — agent 干了什么都留痕，可回放"它当时为什么这么做"。

记录每个工具调用的完整信息：
- 时间、租户、会话、用户
- 工具名、参数、结果摘要
- 结果类型：success / denied / error

存储：``<devai_home>/data/audit/audit.jsonl``（按行追加 JSON，原子写入）。
每次 agent 执行工具都会写入一条，供前端"审计面板"回放。
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


def _redact_dict(d: Any) -> Any:
    """递归脱敏 dict/list 中的 str 值（保持结构，仅脱敏内容）。"""
    try:
        from devai.privacy import redact_content
    except Exception:
        return d
    if isinstance(d, dict):
        return {k: _redact_dict(v) for k, v in d.items()}
    if isinstance(d, list):
        return [_redact_dict(v) for v in d]
    if isinstance(d, str):
        return redact_content(d)
    return d

from devai.utils import get_data_dir

logger = logging.getLogger(__name__)

_AUDIT_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _audit_path() -> Path:
    return get_data_dir() / "audit" / "audit.jsonl"


def record_action(
    *,
    tool: str,
    args: dict[str, Any],
    result: str,
    outcome: str = "success",  # success | denied | error
    tenant_id: str = "default",
    user_id: str = "",
    conversation_id: str = "",
    duration_ms: int = 0,
    reasoning: str = "",
) -> dict[str, Any]:
    """记录一次工具调用到审计日志。

    Args:
        tool: 工具名。
        args: 工具参数。
        result: 结果摘要（截断到 2000 字符）。
        outcome: 结果类型。
        tenant_id: 租户 ID。
        user_id: 用户 ID。
        conversation_id: 会话 ID。
        duration_ms: 执行耗时（毫秒）。
        reasoning: 模型对为什么调用此工具的说明（可选）。

    Returns:
        写入的审计记录字典。
    """
    # 隐私：审计是分析管道，args/result/reasoning 统一脱敏（手机号/密钥等）
    # args 保持对象结构，仅对每个 str 值脱敏 → 前端 JSON.stringify 仍正常。
    try:
        from devai.privacy import redact_content

        _args_redacted = _redact_dict(args)
        _result_redacted = redact_content(result or "")
        _reasoning_redacted = redact_content(reasoning or "")
    except Exception:
        _args_redacted = dict(args)
        _result_redacted = result or ""
        _reasoning_redacted = reasoning or ""

    entry: dict[str, Any] = {
        "id": "a-" + uuid.uuid4().hex[:12],
        "ts": _now_iso(),
        "tool": tool,
        "args": _args_redacted,
        "result": _result_redacted[:2000],
        "outcome": outcome,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "conversation_id": conversation_id,
        "duration_ms": duration_ms,
        "reasoning": _reasoning_redacted[:500],
    }

    try:
        path = _audit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False)
        with _AUDIT_LOCK, open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as e:
        logger.warning("写入审计日志失败: %s", e)

    return entry


def list_actions(
    *,
    tenant_id: Optional[str] = None,
    tool: Optional[str] = None,
    outcome: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """查询审计日志（按时间倒序，最近在前）。

    Args:
        tenant_id: 按租户过滤。
        tool: 按工具名过滤。
        outcome: 按结果类型过滤。
        limit: 最大返回数。
        offset: 跳过的记录数。

    Returns:
        审计记录列表（倒序）。
    """
    path = _audit_path()
    if not path.is_file():
        return []

    records: list[dict[str, Any]] = []
    try:
        with _AUDIT_LOCK, open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if tenant_id and rec.get("tenant_id") != tenant_id:
                    continue
                if tool and rec.get("tool") != tool:
                    continue
                if outcome and rec.get("outcome") != outcome:
                    continue
                records.append(rec)
    except OSError as e:
        logger.warning("读取审计日志失败: %s", e)
        return []

    # 按时间倒序（最近在前）
    records.sort(key=lambda r: r.get("ts", ""), reverse=True)
    return records[offset : offset + limit]


def get_action(action_id: str) -> Optional[dict[str, Any]]:
    """按 ID 获取单条审计记录。"""
    path = _audit_path()
    if not path.is_file():
        return None
    try:
        with _AUDIT_LOCK, open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("id") == action_id:
                    return rec
    except OSError:
        pass
    return None


def count_actions(tenant_id: Optional[str] = None) -> int:
    """统计审计记录总数（按租户过滤）。"""
    path = _audit_path()
    if not path.is_file():
        return 0
    count = 0
    try:
        with _AUDIT_LOCK, open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if tenant_id and rec.get("tenant_id") != tenant_id:
                    continue
                count += 1
    except OSError:
        pass
    return count
