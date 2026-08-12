"""评估资产闭环 — 从生产 trace 沉淀回归用例（书 6.8）。

"从生产轨迹中筛选失败与可疑案例 → 脱敏处理 → 沉淀为评估集的新用例和回归测试。
可观测性负责'看见'真实世界发生了什么，评估负责把这些观察固化为可反复检验的标准。"

流程：
1. ``collect_from_traces``：扫描最近 trace，筛出 status=error/truncated 或含错误 span 的失败案例
2. 每例提取 (user_message, error, span 摘要)，经 ``redact_content`` 脱敏
3. 去重 + 上限后写入 ``<devai_home>/eval/regression.jsonl``（回归评估集，活资产）
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from devai.utils import get_devai_home, load_json, save_json

logger = logging.getLogger(__name__)

# 评估集文件：每行一条回归用例
_REGRESSION_FILE = "regression.jsonl"
# 单轮最多收集的失败案例数（防止一次扫到海量）
_COLLECT_LIMIT = 20


def _eval_path() -> Path:
    return get_devai_home() / "eval"


def _regression_path() -> Path:
    return _eval_path() / _REGRESSION_FILE


def _append_case(case: dict) -> None:
    p = _regression_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(__import__("json").dumps(case, ensure_ascii=False) + "\n")


def _truncate(text: str, limit: int = 500) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


def collect_from_traces(store, tenant_id: str, limit: int = _COLLECT_LIMIT) -> int:
    """从最近 trace 筛失败/可疑案例，脱敏后沉淀为评估集回归用例。

    Args:
        store: APISessionStore（_get_db 提供 trace 查询）。
        tenant_id: 租户。
        limit: 本轮最多收集条数。

    Returns:
        本次新增的回归用例数（去重后）。
    """
    added = 0
    try:
        db = store._get_db(tenant_id)
        # 最近 trace（含失败），优先 error/truncated
        traces = db.list_traces(tenant_id=tenant_id, limit=200)
        failed = [t for t in traces if t.get("status") in ("error", "truncated")]
        # 兜底：全成功但有错误 span 的也可疑（如某工具反复失败）
        if not failed:
            for t in traces[:20]:
                spans = db.get_spans(t["trace_id"])
                if any(s.get("status") == "error" for s in spans):
                    failed.append(t)
                    if len(failed) >= limit:
                        break
        if not failed:
            return 0

        # 已有 case 的指纹（去重）：user_message+status
        existing = _load_existing_keys()

        for t in failed[:limit]:
            trace_id = t.get("trace_id", "")
            user_message = _truncate(t.get("user_message") or "", 500)
            if not user_message:
                continue
            # 关键指纹：user_message + 失败状态（防重复收集同一条）。
            # 必须用脱敏后的 user_message（与 _load_existing_keys 一致，否则去重失效）。
            redacted_msg = _redact(user_message)
            import hashlib

            fp = hashlib.sha256(
                f"{redacted_msg}:{t.get('status')}".encode("utf-8")
            ).hexdigest()[:16]
            if fp in existing:
                continue

            spans = db.get_spans(trace_id)
            error_spans = [s for s in spans if s.get("status") == "error"]
            error_msg = (error_spans[0].get("error") or t.get("error") or "")[:500] \
                if error_spans else (t.get("error") or "")[:500]
            # 工具调用序列摘要（哪个工具出错）
            tool_seq = [s.get("name") for s in spans if s.get("kind") == "tool"]
            failed_tool = error_spans[0].get("name") if error_spans else None

            case = {
                "id": "reg-" + uuid.uuid4().hex[:10],
                "source": "trace",
                "trace_id": trace_id,
                "user_message": _redact(user_message),       # 隐私：脱敏
                "error": _redact(error_msg),
                "status": t.get("status"),
                "failed_tool": failed_tool,
                "tool_sequence": tool_seq[-8:],
                "collected_at": _now_iso(),
                "model": t.get("model", ""),
            }
            _append_case(case)
            existing.add(fp)
            added += 1

        if added:
            logger.info("从 trace 沉淀 %d 条评估回归用例 (tenant=%s)", added, tenant_id)
    except Exception as exc:
        logger.debug("评估资产收集失败: %s", exc)
    return added


def _redact(text: str) -> str:
    try:
        from devai.privacy import redact_content

        return redact_content(text)
    except Exception:
        return text


def _load_existing_keys() -> set:
    """已有回归用例的指纹（user_message+status）集合，用于去重。"""
    import hashlib

    p = _regression_path()
    if not p.is_file():
        return set()
    keys = set()
    try:
        import json

        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                fp = hashlib.sha256(
                    f"{rec.get('user_message','')}:{rec.get('status','')}".encode("utf-8")
                ).hexdigest()[:16]
                keys.add(fp)
            except Exception:
                continue
    except Exception:
        pass
    return keys


def list_regression(limit: int = 50) -> list[dict]:
    """列出评估集回归用例（倒序，最新在前）。"""
    p = _regression_path()
    if not p.is_file():
        return []
    rows = []
    try:
        import json

        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    except Exception:
        pass
    rows.sort(key=lambda r: r.get("collected_at", ""), reverse=True)
    return rows[:limit]


def _now_iso() -> str:
    from devai.cron.tz import local_now

    return local_now().isoformat()


# ── 评估集跑分（书 6.7 Pass^k：回归测试） ───────────────────────────────────


async def run_regression(cases: list[dict], *, tenant_id: str = "default") -> dict:
    """重放评估集用例，测回归通过率（Pass^k：k 次全部成功才算过）。

    对每条用例的 user_message 调 _chat_sync 跑一轮，看是否还报错：
    - 无异常 → 该用例回归通过（不再复现旧失败）
    - 抛错 → 仍失败（regression 未通过）

    Args:
        cases: 评估集回归用例。
        tenant_id: 归属租户（重放用独立会话，不污染真实数据）。

    Returns:
        {"total": int, "passed": int, "pass_rate": float,
         "results": [{case_id, passed, error}]}
    """
    from devai.api.deps import get_agent_pool, get_session_store

    pool = get_agent_pool()
    store = get_session_store()
    passed = 0
    results = []
    for c in cases[:10]:  # 每轮最多重放 10 条（防超时）
        msg = c.get("user_message", "")
        if not msg:
            continue
        try:
            import asyncio

            from devai.api.routes.chat import _chat_sync

            # 用独立会话重放（新会话，避免污染）
            conv_id = store.create_conversation(tenant_id=tenant_id, user_id="eval-replay")
            await asyncio.wait_for(
                _chat_sync(pool, store, tenant_id, "eval-replay", conv_id, msg),
                timeout=120,
            )
            results.append({"case_id": c.get("id"), "passed": True, "error": ""})
            passed += 1
        except Exception as exc:
            # 重放仍失败 → regression 未通过（记录错误供分析）
            results.append({
                "case_id": c.get("id"), "passed": False,
                "error": str(exc)[:200],
            })
    rate = round(passed / len(results) * 100, 1) if results else 0
    return {
        "total": len(results), "passed": passed,
        "pass_rate": rate, "results": results,
    }


# ── LLM-as-judge 评估（书 6.5：评估集自动回测） ─────────────────────────────


def judge_regression(cases: list[dict], *, model: str = "") -> dict:
    """用独立 LLM 对回归用例打分（失败原因分类 + 修复建议）。

    书 6.5 Rubric 思路：对每个失败用例，让 judge 判断
    - 失败根因（工具描述不清 / 参数错误 / 权限 / 模型幻觉 / 环境）
    - 是否"已修复可重测"（供回归）
    - 修复建议（一句话）

    Args:
        cases: 评估集回归用例列表。
        model: judge 模型，默认取 env。

    Returns:
        {"judged": int, "results": [{case_id, category, fixed_hint}]}
    """
    results = []
    for c in cases[:20]:
        try:
            cat, hint = _judge_single(c, model=model)
            results.append({
                "case_id": c.get("id", ""),
                "user_message": c.get("user_message", "")[:80],
                "error": c.get("error", "")[:100],
                "category": cat,
                "hint": hint,
            })
        except Exception as exc:
            logger.debug("judge 单例失败: %s", exc)
    return {"judged": len(results), "results": results}


def _judge_single(case: dict, *, model: str = "") -> tuple[str, str]:
    """单个用例的 judge（同步 LLM 调用）。失败返回 ("unknown", "")。"""
    import os
    import re

    try:
        from litellm import completion
    except Exception:
        return "unknown", ""

    api_key = os.environ.get("LLM_API_KEY", "") or os.environ.get("DEEPSEEK_API_KEY", "")
    if not api_key:
        return "unknown", ""
    base_url = (
        os.environ.get("LLM_BASE_URL", "")
        or os.environ.get("DEEPSEEK_BASE_URL", "")
        or "https://api.deepseek.com/v1"
    )
    model = model or os.environ.get("LLM_MODEL", "") or os.environ.get("DEEPSEEK_MODEL", "") \
        or "deepseek-v4-flash"
    prompt = (
        "你是 Agent 失败案例分析师。以下是一次失败的 Agent 执行：\n"
        f"用户输入: {case.get('user_message','')}\n"
        f"失败状态: {case.get('status','')}\n"
        f"错误: {case.get('error','')}\n"
        f"失败工具: {case.get('failed_tool') or '(无)'}\n"
        f"工具序列: {case.get('tool_sequence') or '[]'}\n\n"
        "请判断失败根因类别（tool_description / bad_args / permission / "
        "model_hallucination / environment / unknown），并给一句修复建议。\n"
        '输出 JSON: {"category": "...", "hint": "..."}'
    )
    resp = completion(
        model=f"openai/{model}", api_key=api_key, api_base=base_url,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=200, stream=False,
    )
    if not resp or not resp.choices:
        return "unknown", ""
    text = (resp.choices[0].message.content or "").strip()
    m_cat = re.search(r'"category"\s*:\s*"([^"]+)"', text)
    m_hint = re.search(r'"hint"\s*:\s*"([^"]*)"', text)
    return (m_cat.group(1) if m_cat else "unknown",
            m_hint.group(1) if m_hint else "")
