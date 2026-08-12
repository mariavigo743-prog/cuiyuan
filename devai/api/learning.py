"""对话后学习闭环 — 后台复盘：提炼记忆 + 自动创建技能。

文档承诺的"真正闭环学习"（每轮对话后自动复盘、提取记忆、创建技能）
此前只存在于 ``devai/learning/`` 的死代码里，从未接入运行路径。

本模块把复盘引擎接到对话完成流程：
1. 对话完成后在后台线程触发一次独立 LLM 调用（litellm completion）
2. 分析本次对话 → 提炼值得长期记住的用户事实 → 写入租户记忆库
3. 发现可复用的工作流 → 自动创建 SKILL.md 技能（标记 agent_created）

与 ``devai/learning/review.py`` 的 ``BackgroundReviewer`` 的区别：
review.py 绑定 ``AIAgent`` 对象（agent 侧使用）；本模块面向 API 侧
（``pool.stream_chat`` 的调用方），直接操作 ``MemoryStore`` 和技能目录。

配置（环境变量）：
- ``DEVAI_LEARNING_ENABLED``: 总开关，默认 "1"
- ``DEVAI_LEARNING_INTERVAL``: 每 N 次对话触发一次复盘，默认 5
- 复用 LLM_API_KEY / DEEPSEEK_API_KEY / LLM_MODEL 等现有配置
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Optional

from devai.learning.review import COMBINED_REVIEW_PROMPT

logger = logging.getLogger(__name__)


def _enabled() -> bool:
    value = os.environ.get("DEVAI_LEARNING_ENABLED", "1").strip().lower()
    return value in ("1", "true", "yes", "on", "")


def _interval() -> int:
    try:
        return max(1, int(os.environ.get("DEVAI_LEARNING_INTERVAL", "5")))
    except (TypeError, ValueError):
        return 5


# 每租户对话计数（仅内存，用于间隔触发；重启后重新计数，无害）
_counts: dict[str, int] = {}
_counts_lock = threading.Lock()


def _should_review(tenant_id: str) -> bool:
    """按租户计数，每 N 次对话触发一次复盘。"""
    with _counts_lock:
        n = _counts.get(tenant_id, 0) + 1
        _counts[tenant_id] = n
    return n % _interval() == 0


def trigger_review(
    tenant_id: str,
    conv_id: str,
    store: Any,
    memory_store: Any,
    skills_dir: Optional[Path] = None,
) -> None:
    """对话完成后在后台线程触发学习复盘。

    Args:
        tenant_id: 租户 ID。
        conv_id: 会话 ID（用于读取消息历史）。
        store: APISessionStore 实例。
        memory_store: 租户的 MemoryStore 实例。
        skills_dir: 租户技能目录。
    """
    if not _enabled():
        return
    if not _should_review(tenant_id):
        return
    try:
        messages = store.get_messages(conv_id)
    except Exception:
        logger.debug("读取会话消息失败，跳过复盘", exc_info=True)
        return
    if not messages:
        return

    threading.Thread(
        target=_review_worker,
        args=(tenant_id, conv_id, messages, memory_store, skills_dir),
        name="devai-learning-review",
        daemon=True,
    ).start()
    logger.info("触发学习复盘 (tenant=%s, conv=%s)", tenant_id, conv_id)


def trigger_review_agent(agent: Any) -> None:
    """对话完成后在后台线程触发学习复盘（CLI / gateway 场景）。

    与 ``trigger_review`` 的区别：不依赖 API 会话 store，直接使用
    ``AIAgent`` 实例自带的 ``_messages``（本轮对话）、``_memory_store``
    和 ``_skills_dir``。这样 CLI/企微/飞书等走 AIAgent 的路径，
    也能自动提炼记忆、创建技能 —— 学习闭环三端全覆盖。

    Args:
        agent: ``devai.agent.loop.AIAgent`` 实例。
    """
    if not _enabled():
        return
    if not _should_review("agent"):
        return
    try:
        messages = [
            m for m in (getattr(agent, "_messages", None) or [])
            if m.get("role") in ("user", "assistant")
        ]
    except Exception:
        logger.debug("读取 Agent 消息失败，跳过复盘", exc_info=True)
        return
    if not messages:
        return

    memory_store = getattr(agent, "_memory_store", None)
    skills_dir = getattr(agent, "_skills_dir", None)
    session_id = getattr(agent, "session_id", "unknown")

    threading.Thread(
        target=_review_worker,
        args=("agent", session_id, messages, memory_store, skills_dir),
        name="devai-learning-review",
        daemon=True,
    ).start()
    logger.info("触发 Agent 学习复盘 (session=%s)", session_id)


# ── 后台 worker ────────────────────────────────────────────────────────────────


def _review_worker(
    tenant_id: str,
    conv_id: str,
    messages: list[dict[str, Any]],
    memory_store: Any,
    skills_dir: Optional[Path],
) -> None:
    try:
        summary = _build_summary(messages)
        if not summary:
            return

        prompt = COMBINED_REVIEW_PROMPT.format(
            conversation=summary,
            memory_snapshot=_memory_snapshot(memory_store),
            skills_summary=_skills_summary(skills_dir),
        )

        output = _call_llm(prompt)
        if not output:
            return
        parsed = _parse_response(output)
        if parsed is None:
            logger.info("复盘响应无法解析，跳过 (tenant=%s)", tenant_id)
            return

        changes: list[str] = []

        mem = parsed.get("memory")
        if isinstance(mem, dict) and mem.get("action") == "update_memory":
            facts = [str(f).strip() for f in (mem.get("new_facts") or []) if str(f).strip()]
            added = _apply_memory(memory_store, facts)
            if added:
                changes.append(f"记忆 +{added}")

        skill = parsed.get("skill")
        if isinstance(skill, dict) and skill.get("action"):
            applied, label = _apply_skill_decision(skill, skills_dir)
            if applied:
                changes.append(label)

        if changes:
            logger.info(
                "学习复盘完成 (tenant=%s, conv=%s): %s",
                tenant_id, conv_id, "、".join(changes),
            )
        else:
            logger.debug("学习复盘无变更 (tenant=%s)", tenant_id)
    except Exception:
        logger.exception("学习复盘失败 (tenant=%s, conv=%s)", tenant_id, conv_id)


def _build_summary(messages: list[dict[str, Any]]) -> str:
    """把会话消息压缩成复盘用的简短摘要。

    仅保留 user/assistant 的文本内容，截断超长内容，最多 20 条。
    """
    lines: list[str] = []
    for msg in messages[-20:]:
        role = msg.get("role", "unknown")
        if role not in ("user", "assistant"):
            continue
        content = msg.get("content", "")
        if isinstance(content, list):
            text_parts = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text_parts.append(str(block.get("text", "")))
                elif isinstance(block, str):
                    text_parts.append(block)
            content = " ".join(text_parts)
        content_str = str(content).strip()
        if not content_str:
            continue
        if len(content_str) > 500:
            content_str = content_str[:497] + "..."
        lines.append(f"[{role}] {content_str}")
    return "\n".join(lines)


def _memory_snapshot(memory_store: Any) -> str:
    """获取当前记忆快照，供复盘 prompt 判断哪些事实已记录。"""
    if memory_store is None:
        return "(无记忆库)"
    try:
        if hasattr(memory_store, "build_system_prompt_text"):
            text = memory_store.build_system_prompt_text()
            if text:
                return text
        if hasattr(memory_store, "get_snapshot"):
            snap = memory_store.get_snapshot()
            if snap:
                return str(snap)[:2000]
    except Exception:
        pass
    return "(记忆库为空或不可读)"


def _skills_summary(skills_dir: Optional[Path]) -> str:
    """列出已有技能，供复盘 prompt 判断是否需要新技能。"""
    if not skills_dir or not Path(skills_dir).is_dir():
        return "(无技能目录)"
    try:
        from devai.skills.index import skills_list

        entries = skills_list(Path(skills_dir))
        if not entries:
            return "(暂无技能)"
        return "\n".join(
            f"- {e['name']} [{e.get('category', 'general')}]: {e.get('description', '')}"
            for e in entries
        )
    except Exception:
        return "(技能读取失败)"


def _call_llm(prompt: str) -> Optional[str]:
    """用独立的 LLM 调用执行复盘（非流式，复用 DeepSeek 配置）。"""
    import os

    try:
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

        from litellm import completion

        response = completion(
            model=f"openai/{model}",
            api_key=api_key,
            api_base=base_url,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=4096,
            stream=False,
        )
        if response and response.choices:
            return response.choices[0].message.content
        return None
    except Exception as exc:
        logger.error("复盘 LLM 调用失败: %s", exc)
        return None


def _parse_response(response: str) -> Optional[dict[str, Any]]:
    """解析复盘 LLM 的 JSON 响应（处理 code fence 包裹）。"""
    if not response:
        return None
    text = response.strip()
    if text.upper().startswith("NO_ACTION"):
        return {"memory": None, "skill": None}

    json_text = text
    if "```json" in text:
        start = text.index("```json") + 7
        end = text.index("```", start) if "```" in text[start:] else len(text)
        json_text = text[start:end].strip()
    elif "```" in text:
        start = text.index("```") + 3
        end = text.index("```", start) if "```" in text[start:] else len(text)
        json_text = text[start:end].strip()
    elif text.startswith("{"):
        json_text = text
    else:
        brace_start = text.find("{")
        brace_end = text.rfind("}")
        if brace_start >= 0 and brace_end > brace_start:
            json_text = text[brace_start : brace_end + 1]

    try:
        return json.loads(json_text)
    except json.JSONDecodeError:
        logger.warning("复盘响应 JSON 解析失败: %s", text[:300])
        return None


def _apply_memory(memory_store: Any, facts: list[str]) -> int:
    """把新事实写入记忆库。返回成功写入条数。"""
    if memory_store is None or not facts:
        return 0
    added = 0
    try:
        for fact in facts:
            if hasattr(memory_store, "add"):
                memory_store.add("memory", fact)
                added += 1
            elif hasattr(memory_store, "append"):
                memory_store.append(fact)
                added += 1
            else:
                break
    except Exception:
        logger.exception("复盘写记忆失败")
    return added


def _apply_skill_decision(
    skill_decision: dict[str, Any], skills_dir: Optional[Path],
) -> tuple[bool, str]:
    """按复盘决策执行技能动作（create / patch / edit / archive）。

    参考 Hermes background_review.py：review 不只建新技能，还改进已有技能
    （patch/edit）与归档过时技能。返回 (是否成功, 人类可读标签)。

    Returns:
        (applied, label)：applied 表示成功执行，label 用于学习变更日志。
    """
    if not skills_dir:
        return False, ""
    try:
        from devai.skills.manager import (
            create_skill,
            delete_skill,
            edit_skill,
            patch_skill,
        )

        action = str(skill_decision.get("action") or "create_skill").strip()
        name = str(skill_decision.get("name") or "").strip()
        skills_dir_p = Path(skills_dir)

        if action == "create_skill":
            category = str(skill_decision.get("category") or "general").strip() or "general"
            content = str(skill_decision.get("content") or "").strip()
            if not name or not content:
                logger.debug("复盘技能决策缺 name/content，跳过")
                return False, ""
            result = create_skill(
                name=name, category=category, content=content,
                skills_dir=skills_dir_p, agent_created=True,
            )
            if result.get("success"):
                # usage 追踪：标记 agent_created（B2 curator 的生命周期依据）
                try:
                    from devai.skills.usage import mark_agent_created
                    mark_agent_created(name, skills_dir_p / ".usage.json")
                except Exception:
                    logger.debug("mark_agent_created 失败", exc_info=True)
            return bool(result.get("success")), f"技能「{name}」"

        if action == "edit_skill":
            content = str(skill_decision.get("content") or "").strip()
            if not name or not content:
                return False, ""
            result = edit_skill(name=name, content=content, skills_dir=skills_dir_p)
            return bool(result.get("success")), f"技能「{name}」已修正"

        if action == "patch_skill":
            old_text = str(skill_decision.get("old_text") or "").strip()
            new_text = str(skill_decision.get("new_text") or "").strip()
            if not name or not old_text:
                return False, ""
            result = patch_skill(
                name=name, old_text=old_text, new_text=new_text,
                skills_dir=skills_dir_p,
            )
            return bool(result.get("success")), f"技能「{name}」已完善"

        if action == "archive_skill":
            if not name:
                return False, ""
            result = delete_skill(name=name, skills_dir=skills_dir_p)
            return bool(result.get("success")), f"技能「{name}」已归档"

        logger.debug("未知技能动作 %s，跳过", action)
        return False, ""
    except Exception:
        logger.exception("复盘技能动作失败")
        return False, ""
