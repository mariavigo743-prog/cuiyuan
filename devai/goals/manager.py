"""Goal 判官模式 — 持久会话目标（参考 Hermes hermes_cli/goals.py）。

用户为某个会话设一个目标，每轮回复后由轻量 judge 模型判定"目标是否满足"：
- ``done`` → 标记完成，停止
- ``wait`` → 本回合停止（v1 不自动等待重试）
- ``continue`` + continuation 文本 → 以该文本作为新 user 消息续跑（有上限）

设计要点（对应 Hermes）：
- **fail-open**：judge LLM 调用失败 → 返回 "done"（不循环，宁可停）
- **有界**：每个目标最多 ``max_continuations``（默认 3）次续跑，防失控烧 token
- 持久化：``<data_dir>/goals/<conv_id>.json``，原子写
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional

from devai.utils import atomic_replace, get_data_dir

logger = logging.getLogger(__name__)

# 每目标最大续跑次数（防失控，对应 Hermes 的回合预算兜底）
DEFAULT_MAX_CONTINUATIONS = 3
# judge 响应预算
_JUDGE_MAX_TOKENS = 512
# 注入 judge 的最近消息数
_JUDGE_MESSAGE_WINDOW = 15


def _goals_dir() -> Path:
    d = get_data_dir() / "goals"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d


def _goal_path(conversation_id: str) -> Path:
    return _goals_dir() / f"{conversation_id}.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class GoalState:
    """单个会话的持久目标状态。"""

    goal_id: str
    conversation_id: str
    text: str
    status: str = "active"           # active | done | abandoned
    continuation_count: int = 0
    max_continuations: int = DEFAULT_MAX_CONTINUATIONS
    created_at: str = ""
    updated_at: str = ""


# ── 内存注册表（线程安全） ───────────────────────────────────────────

_registry: dict[str, GoalState] = {}
_registry_lock = threading.Lock()


def set_goal(conversation_id: str, text: str) -> GoalState:
    """为会话设置一个目标（覆盖旧目标）。持久化到 JSON。"""
    text = (text or "").strip()
    goal = GoalState(
        goal_id=uuid.uuid4().hex[:12],
        conversation_id=conversation_id,
        text=text,
        created_at=_now_iso(),
        updated_at=_now_iso(),
    )
    if not text:
        goal.status = "abandoned"
    with _registry_lock:
        _registry[conversation_id] = goal
    _persist(goal)
    logger.info("Goal 已设置 (conv=%s): %s", conversation_id, text[:80])
    return goal


def get_goal(conversation_id: str) -> Optional[GoalState]:
    """读取会话目标（内存优先，落盘兜底）。"""
    with _registry_lock:
        goal = _registry.get(conversation_id)
    if goal is not None:
        return goal
    path = _goal_path(conversation_id)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            goal = GoalState(**data)
            with _registry_lock:
                _registry[conversation_id] = goal
            return goal
        except (json.JSONDecodeError, OSError, TypeError):
            logger.debug("Goal 读取失败 (conv=%s)", conversation_id, exc_info=True)
    return None


def clear_goal(conversation_id: str) -> None:
    """清除会话目标（置 abandoned 并落盘）。"""
    goal = get_goal(conversation_id)
    if goal is None:
        return
    goal.status = "abandoned"
    goal.updated_at = _now_iso()
    with _registry_lock:
        _registry[conversation_id] = goal
    _persist(goal)


def _persist(goal: GoalState) -> None:
    try:
        atomic_replace(_goal_path(goal.conversation_id), json.dumps(
            asdict(goal), ensure_ascii=False, indent=2,
        ))
    except OSError:
        logger.exception("Goal 持久化失败 (conv=%s)", goal.conversation_id)


# ── Judge ────────────────────────────────────────────────────────────

_JUDGE_SYSTEM_PROMPT = (
    "你是任务目标判官。判断用户设定的目标是否已被满足。\n"
    "返回 JSON：{\"verdict\": \"done\"|\"continue\"|\"wait\", \"continuation\": \"...\"}\n"
    "- done: 目标已达成或已无实质进展，停止\n"
    "- continue: 目标未达成，返回 continuation（一条自然的后续指令，驱动继续推进）\n"
    "- wait: 需要用户输入/等待外部条件，本回合停止\n"
    "只输出 JSON，不要多余文字。"
)


def _call_judge_llm(prompt: str) -> Optional[str]:
    """用 litellm completion 调 judge 模型（复用 DeepSeek 配置）。"""
    import os

    try:
        from litellm import completion

        api_key = os.environ.get("LLM_API_KEY", "") or os.environ.get("DEEPSEEK_API_KEY", "")
        base_url = (
            os.environ.get("LLM_BASE_URL", "")
            or os.environ.get("DEEPSEEK_BASE_URL", "")
            or "https://api.deepseek.com/v1"
        )
        model = (
            os.environ.get("LLM_MODEL", "")
            or os.environ.get("DEEPSEEK_MODEL", "")
            or "deepseek-chat"
        )
        if not api_key:
            return None
        resp = completion(
            model=f"openai/{model}",
            api_key=api_key,
            api_base=base_url,
            messages=[
                {"role": "system", "content": _JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            max_tokens=_JUDGE_MAX_TOKENS,
            stream=False,
        )
        if resp and resp.choices:
            return (resp.choices[0].message.content or "").strip()
    except Exception:
        logger.debug("judge LLM 调用失败", exc_info=True)
    return None


def _parse_judge_output(text: str) -> tuple[str, str]:
    """解析 judge 输出。返回 (verdict, continuation)。失败 → ("done", "")。

    参考 Hermes _parse_judge_response：fail-open，坏输出判 done 防循环。
    """
    if not text:
        return "done", ""
    # 提取 JSON（容忍 code fence）
    json_text = text
    if "```json" in text:
        start = text.index("```json") + 7
        end = text.index("```", start) if "```" in text[start:] else len(text)
        json_text = text[start:end].strip()
    elif "```" in text:
        start = text.index("```") + 3
        end = text.index("```", start) if "```" in text[start:] else len(text)
        json_text = text[start:end].strip()
    try:
        data = json.loads(json_text)
    except (json.JSONDecodeError, ValueError):
        logger.warning("judge 输出非 JSON，判 done: %s", text[:200])
        return "done", ""
    verdict = str(data.get("verdict", "done")).strip().lower()
    continuation = str(data.get("continuation", "") or "").strip()
    if verdict not in ("done", "continue", "wait"):
        return "done", ""
    return verdict, continuation


def _build_judge_prompt(goal: GoalState, messages: List[dict]) -> str:
    """构建 judge prompt：目标 + 最近消息（复用 learning._build_summary 形状）。"""
    from devai.api.learning import _build_summary

    recent = _build_summary(messages[-_JUDGE_MESSAGE_WINDOW * 2:]) or "(无对话内容)"
    return (
        f"## 目标\n{goal.text}\n\n"
        f"## 最近对话\n{recent}\n\n"
        "请判断目标是否达成。"
    )


def judge_goal(
    goal: GoalState,
    messages: List[dict],
    *,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> tuple[str, str]:
    """判定目标状态。返回 (verdict, continuation)。

    verdict ∈ {"done", "wait"} 或续跑文本（当 judge 返回 continue 时返回
    continuation 作为新的 user 消息）。fail-open：调用失败 → ("done", "")。

    Args:
        goal: 目标状态。
        messages: 会话消息（供 judge 判断进展）。
    """
    if goal.status != "active" or not goal.text:
        return "done", ""
    prompt = _build_judge_prompt(goal, messages)
    # 支持显式覆盖（测试注入）
    if api_key is not None:
        import os
        old_key = os.environ.get("LLM_API_KEY")
        os.environ["LLM_API_KEY"] = api_key
        try:
            return _judge_inner(goal, prompt)
        finally:
            if old_key is None:
                os.environ.pop("LLM_API_KEY", None)
            else:
                os.environ["LLM_API_KEY"] = old_key
    return _judge_inner(goal, prompt)


def _judge_inner(goal: GoalState, prompt: str) -> tuple[str, str]:
    output = _call_judge_llm(prompt)
    verdict, continuation = _parse_judge_output(output or "")
    if verdict == "done":
        goal.status = "done"
        goal.updated_at = _now_iso()
        _persist(goal)
    return verdict, continuation
