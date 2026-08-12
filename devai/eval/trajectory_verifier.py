"""三层轨迹验证（书 8.1 持续进化的学习信号）。

评价是持续进化的起点：不评价的反思只是猜测。三层验证：
- **结果验证器**（底层）：测试结果、工具返回、数据库状态 → "是否真的办成"（环境真值）
- **过程验证器**（中间）：业务规则、权限、动作序列 → "是否以允许的方式办成"
- **质量验证器**（上层）：LLM Rubric 逐项给分，引用轨迹证据 → "是否办得合适"

原则：越靠下越用代码和环境真值，只有难以形式化的部分才交给 LLM。

本项目落地：对一条 agent 轨迹（trace 的 spans），先做结果/过程验证（确定性规则，
基于 trace 状态和工具序列），质量验证用 LLM Rubric（可选，异步）。输出诊断标签
供第 8 章的"候选更新"决策（哪一步导致失败）。
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

# 结果验证器标签（可学习诊断信号）
RESULT_OK = "success"
RESULT_PARTIAL = "partial"
RESULT_FAIL = "fail"
RESULT_UNKNOWN = "unknown"

# 过程验证器规则：高危工具序列的合规检查
# 规则: (工具名正则, 检查函数 or 静态标记)
_PROCESS_RULES = [
    # 删除/覆盖类操作前应有确认或读取（简化：标记高风险，交由调用方判断）
    (r"^(delete|rm|remove|write_file|edit_file)", "mutating"),
    # 读操作
    (r"^(read|glob|grep|search|list)", "read"),
    # 网络
    (r"^(web_search|webpage_save|http|fetch)", "network"),
]


def classify_tool_action(tool: str) -> str:
    """按工具名分类动作类型（读/改/网络/其他），供过程验证。"""
    for pattern, action in _PROCESS_RULES:
        if re.search(pattern, tool or ""):
            return action
    return "other"


# ── 结果验证器（确定性，基于 trace 状态） ────────────────────────────────────


def verify_result(trace: Optional[dict], spans: list[dict]) -> dict:
    """结果验证：基于 trace 最终状态 + 工具执行结果判断任务是否办成。

    Returns:
        {"verdict": RESULT_OK|PARTIAL|FAIL|UNKNOWN, "reason": str,
         "failed_tool": str|None, "error_spans": int}
    """
    if not trace:
        return {"verdict": RESULT_UNKNOWN, "reason": "无轨迹数据", "failed_tool": None, "error_spans": 0}
    status = trace.get("status", "")
    error = trace.get("error") or ""

    error_spans = [s for s in spans if s.get("status") == "error"]
    failed_tool = error_spans[0].get("name") if error_spans else None

    if status == "error":
        return {
            "verdict": RESULT_FAIL,
            "reason": error or "trace 状态 error",
            "failed_tool": failed_tool,
            "error_spans": len(error_spans),
        }
    if status == "truncated":
        return {
            "verdict": RESULT_PARTIAL,
            "reason": "达到最大轮次/截断",
            "failed_tool": failed_tool,
            "error_spans": len(error_spans),
        }
    if error_spans:
        # 成功但有工具失败（如某工具反复失败后被绕过）→ partial
        return {
            "verdict": RESULT_PARTIAL,
            "reason": f"成功但有 {len(error_spans)} 个错误 span",
            "failed_tool": failed_tool,
            "error_spans": len(error_spans),
        }
    return {"verdict": RESULT_OK, "reason": "trace 成功", "failed_tool": None, "error_spans": 0}


# ── 过程验证器（确定性规则） ─────────────────────────────────────────────────


def verify_process(spans: list[dict]) -> dict:
    """过程验证：检查动作序列是否合规（如读操作不该有删除副作用）。

    Returns:
        {"violations": [str], "actions": [str], "verdict": "ok"|"violation"}
    """
    violations: list[str] = []
    actions = [s.get("name") for s in spans if s.get("kind") == "tool"]
    # 规则示例：只读任务中出现写/删操作 → 提醒（实际业务规则由调用方注入）
    mutating = [a for a in actions if classify_tool_action(a) == "mutating"]
    if mutating:
        violations.append(f"出现 {len(mutating)} 个写/改操作: {mutating[:3]}")
    return {
        "violations": violations,
        "actions": actions[-20:],
        "verdict": "violation" if violations else "ok",
    }


# ── 质量验证器（LLM Rubric，异步可选） ───────────────────────────────────────


async def verify_quality(
    user_message: str,
    result_text: str,
    *,
    dimensions: Optional[list[dict]] = None,
) -> dict:
    """质量验证：LLM Rubric 逐项给分（书 8.1 上层验证器）。

    Args:
        user_message: 用户输入。
        result_text: agent 的最终回复。
        dimensions: Rubric 维度列表 [{name, question}]。默认基础维度。

    Returns:
        {"scores": [{dimension, score, evidence}], "verdict": "ok"|"fail"}
    """
    dims = dimensions or [
        {"name": "信息完整性", "question": "是否完整回应了用户请求的所有部分？"},
        {"name": "准确性", "question": "回答是否有事实错误或幻觉？"},
        {"name": "任务达成", "question": "是否真的解决了用户的问题？"},
    ]
    # LLM 调用（无 key 时返回 unknown，不阻塞）
    import os

    api_key = os.environ.get("LLM_API_KEY", "") or os.environ.get("DEEPSEEK_API_KEY", "")
    if not api_key:
        return {"scores": [], "verdict": "unknown", "reason": "无 API key"}
    try:
        from litellm import acompletion
    except Exception:
        return {"scores": [], "verdict": "unknown", "reason": "litellm 不可用"}

    base_url = (
        os.environ.get("LLM_BASE_URL", "")
        or os.environ.get("DEEPSEEK_BASE_URL", "")
        or "https://api.deepseek.com/v1"
    )
    model = (
        os.environ.get("LLM_MODEL", "")
        or os.environ.get("DEEPSEEK_MODEL", "")
        or "deepseek-v4-flash"
    )
    dim_lines = "\n".join(f"- {d['name']}: {d['question']}" for d in dims)
    prompt = (
        "你是 Agent 回答质量评审员。基于用户请求和 Agent 回复，逐维度评分（0-10）。\n\n"
        f"用户请求: {user_message[:500]}\n\n"
        f"Agent 回复: {result_text[:1500]}\n\n"
        f"评分维度:\n{dim_lines}\n\n"
        "对每个维度给出分数和一句证据。只输出 JSON：\n"
        '{"scores": [{"dimension": "...", "score": 8, "evidence": "..."}], '
        '"verdict": "ok"|"fail"}'
    )
    try:
        import asyncio

        resp = await asyncio.wait_for(acompletion(
            model=f"openai/{model}", api_key=api_key, api_base=base_url,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=300, stream=False,
        ), timeout=15)
        if not resp or not resp.choices:
            return {"scores": [], "verdict": "unknown", "reason": "LLM 无输出"}
        text = (resp.choices[0].message.content or "").strip()
        return _parse_rubric(text)
    except Exception as exc:
        logger.debug("质量验证失败: %s", exc)
        return {"scores": [], "verdict": "unknown", "reason": str(exc)}


def _parse_rubric(text: str) -> dict:
    """解析 Rubric JSON（容忍围栏/前后缀）。"""
    import json

    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {"scores": [], "verdict": "unknown", "reason": "无法解析"}
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {"scores": [], "verdict": "unknown", "reason": "JSON 解析失败"}
    scores = []
    for s in data.get("scores", []) or []:
        if isinstance(s, dict):
            scores.append({
                "dimension": s.get("dimension", ""),
                "score": s.get("score", 0),
                "evidence": s.get("evidence", ""),
            })
    avg = sum(s["score"] for s in scores) / len(scores) if scores else 0
    verdict = data.get("verdict") or ("ok" if avg >= 6 else "fail")
    return {"scores": scores, "verdict": verdict, "avg_score": round(avg, 1)}


# ── 综合验证（三层） ─────────────────────────────────────────────────────────


def verify_trajectory(trace: Optional[dict], spans: list[dict], *, result_text: str = "") -> dict:
    """三层验证汇总：结果 + 过程（确定性），质量（如已提供 result_text 则异步外层调）。

    Returns:
        {
          "result": {...}, "process": {...},
          "diagnosis": str,   # 综合诊断标签（供候选更新决策）
        }
    """
    result = verify_result(trace, spans)
    process = verify_process(spans)

    # 综合诊断：哪一步导致失败（书 8.1：保留成功与失败的位置）
    diagnosis = "unknown"
    if result["verdict"] == RESULT_OK:
        diagnosis = "success"
    elif result["verdict"] == RESULT_FAIL:
        diagnosis = f"result_fail:{result.get('failed_tool') or 'no_tool'}"
    elif result["verdict"] == RESULT_PARTIAL:
        diagnosis = "partial"
    if process.get("violations"):
        diagnosis += f"|process:{','.join(process['violations'][:2])}"

    return {
        "result": result,
        "process": process,
        "diagnosis": diagnosis,
    }
