"""后台复盘引擎 — DevAI 的学习闭环。

每轮对话后可能触发的后台复盘 fork：
  参考 Hermes agent/background_review.py 的设计。

隔离保证：
  - 独立 AIAgent fork，daemon thread 执行
  - 工具白名单仅含 memory + skill_manage
  - _persist_disabled=True (不污染主 session DB)
  - 继承父 Agent 的 provider/model/credentials
  - 共享 memory_store
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ── Review prompt templates ───────────────────────────────────────────────────

MEMORY_REVIEW_PROMPT = """\
You are a background memory reviewer for DevAI. Your task is to analyze the
conversation below and decide whether to update the user's long-term memory.

## Conversation Summary

{conversation}

## Current Memory Snapshot

{memory_snapshot}

## Instructions

1. Identify any new facts, preferences, or patterns about the user that are worth remembering.
2. Do NOT re-record facts already captured in the current memory snapshot.
3. If you find nothing new worth recording, respond with: NO_ACTION
4. If you find new facts, respond with a JSON object:

```json
{{
  "action": "update_memory",
  "new_facts": ["fact 1", "fact 2"],
  "updated_sections": ["section_name"],
  "reasoning": "brief explanation"
}}
```

Be conservative — only record information the user explicitly stated or that is
clearly implied by their actions. Do not infer or assume.
"""

SKILL_REVIEW_PROMPT = """\
You are a background skill reviewer for DevAI. Your task is to analyze the
conversation below and decide whether to create a new reusable skill.

## Conversation Summary

{conversation}

## Existing Skills

{skills_summary}

## Instructions

1. Identify patterns in this conversation that could be turned into a reusable skill.
2. A skill is warranted when:
   - A workflow or process was explicitly defined or taught
   - A specific tool configuration or setup was completed that could be reused
   - The user expressed a recurring need that a skill document could serve
3. If no new skill is warranted, respond with: NO_ACTION
4. If a new skill should be created, respond with:

```json
{{
  "action": "create_skill",
  "name": "skill-name-in-kebab-case",
  "category": "category-name",
  "description": "brief description",
  "content": "Full SKILL.md content with frontmatter..."
}}
```

Skill names must be lowercase-hyphen, 3-64 chars.
Include a complete SKILL.md with YAML frontmatter (name, description, category)
and thorough markdown instructions in the body.
"""

COMBINED_REVIEW_PROMPT = """\
You are a background reviewer for DevAI. Analyze this conversation and decide
whether to update the user's memory, update the skill library, or both.

## Conversation Summary

{conversation}

## Current Memory Snapshot

{memory_snapshot}

## Existing Skills

{skills_summary}

## Instructions

1. Decide what changes (if any) are needed.
2. For skills, be ACTIVE about improving existing ones (reference Hermes
   background_review.py): most productive sessions produce at least one skill
   update. When an existing skill in `## Existing Skills` matches what the
   conversation taught, prefer `patch_skill`/`edit_skill` over creating a new
   overlapping skill. Use `archive_skill` only for clearly obsolete skills.
3. Respond with a JSON object:

```json
{{
  "memory": null or {{"action": "update_memory", "new_facts": [...], "reasoning": "..."}},
  "skill": null or {{
    "action": "create_skill" | "patch_skill" | "edit_skill" | "archive_skill",
    "name": "skill-name-in-kebab-case",
    "category": "category-name",             // create only
    "description": "brief description",       // create only
    "content": "Full SKILL.md content",       // create / edit
    "old_text": "exact text to find",         // patch only
    "new_text": "replacement text",           // patch only
    "reasoning": "brief explanation"
  }},
  "reasoning": "combined reasoning for all decisions"
}}
```

Be conservative about memory — only capture explicit information. For skills:
`create_skill` only for genuinely new reusable patterns; `patch_skill` to add a
pitfall / broaden a trigger in an existing skill; `edit_skill` for a full
rewrite of an existing skill. Respond with both memory and skill set to null if
nothing is needed.
"""


# ── Background Reviewer ───────────────────────────────────────────────────────


class BackgroundReviewer:
    """管理后台复盘的生命周期。

    Creates a daemon-thread review fork that analyzes the completed conversation
    and potentially updates memory or creates skills.

    Usage:
        reviewer = BackgroundReviewer(agent)
        should_mem, should_skill = reviewer.should_review(turn_count)
        if should_mem or should_skill:
            thread = reviewer.spawn_review(messages)
            # ... later ...
            summary = reviewer.summarize_actions()
    """

    def __init__(self, agent: Any) -> None:
        """Initialize the background reviewer.

        Args:
            agent: The DevAI agent instance (must have memory_store and
                   skills_dir attributes, and a run() method for child forks).
        """
        self._agent = agent
        self._last_memory_review: int = 0
        self._last_skill_review: int = 0
        self._memory_review_interval: int = getattr(
            getattr(agent, "config", None), "review_nudge_interval", 10
        )
        self._skill_review_interval: int = getattr(
            getattr(agent, "config", None), "skill_review_interval", 20
        )
        self._review_results: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def should_review(self, turn_count: int) -> tuple[bool, bool]:
        """Check if a review fork should be spawned.

        Args:
            turn_count: Current turn number in the conversation.

        Returns:
            (review_memory: bool, review_skills: bool)
        """
        review_memory = (turn_count - self._last_memory_review) >= self._memory_review_interval
        review_skills = (turn_count - self._last_skill_review) >= self._skill_review_interval
        return review_memory, review_skills

    def spawn_review(self, messages: list[dict[str, Any]]) -> Optional[threading.Thread]:
        """Spawn a daemon thread to review this conversation.

        The review thread:
        1. Builds a compact summary of the conversation
        2. Makes a separate LLM call to decide on memory/skill updates
        3. Executes the decision via memory_store and skill_manager tools
        4. Stores results in self._review_results

        Args:
            messages: The conversation messages to review.

        Returns:
            The daemon thread, or None if review cannot be spawned.
        """
        if not messages:
            logger.debug("No messages to review, skipping")
            return None

        # Build conversation summary
        summary = self._build_conversation_summary(messages)
        if not summary:
            logger.debug("Empty conversation summary, skipping review")
            return None

        thread = threading.Thread(
            target=self._review_worker,
            args=(summary,),
            daemon=True,
            name="devai-review-fork",
        )
        thread.start()
        logger.info("Spawned background review fork (thread=%s)", thread.name)
        return thread

    def summarize_actions(self) -> Optional[str]:
        """Summarize what the last review fork changed.

        Returns a compact notification string suitable for the user, or None
        if no changes were made.

        Example:
            "Updated memory (2 new facts) and created skill 'python-deploy'"
        """
        with self._lock:
            if not self._review_results:
                return None

            latest = self._review_results[-1]
            parts: list[str] = []

            memory_result = latest.get("memory")
            if memory_result and memory_result.get("action") == "update_memory":
                facts = memory_result.get("new_facts", [])
                parts.append(f"Updated memory ({len(facts)} new fact{'s' if len(facts) != 1 else ''})")

            skill_result = latest.get("skill")
            if skill_result:
                action = skill_result.get("action", "")
                name = skill_result.get("name", "unknown")
                if action == "create_skill":
                    parts.append(f"Created skill '{name}'")
                elif action == "patch_skill":
                    parts.append(f"Patched skill '{name}'")
                elif action == "edit_skill":
                    parts.append(f"Edited skill '{name}'")
                elif action == "archive_skill":
                    parts.append(f"Archived skill '{name}'")

            if not parts:
                return None
            return " and ".join(parts)

    # ── Internal methods ──────────────────────────────────────────────────

    def _build_conversation_summary(self, messages: list[dict[str, Any]]) -> str:
        """Build a compact text summary of the conversation for the LLM review.

        Strips large content (tool outputs, file contents) to keep the prompt
        reasonably sized. Focuses on user messages and assistant reasoning.
        """
        lines: list[str] = []
        for msg in messages[-20:]:  # Only review the last 20 messages
            role = msg.get("role", "unknown")
            content = msg.get("content", "")

            if isinstance(content, list):
                # Multimodal content blocks
                text_parts = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            block_text = block.get("text", "")
                            if block_text:
                                text_parts.append(block_text)
                        elif block.get("type") == "tool_use":
                            tool_name = block.get("name", "unknown")
                            text_parts.append(f"[Tool: {tool_name}]")
                        elif block.get("type") == "tool_result":
                            text_parts.append("[Tool Result]")
                    elif isinstance(block, str):
                        text_parts.append(block)
                content = " ".join(text_parts)

            if not content or not str(content).strip():
                continue

            # Truncate very long content
            content_str = str(content)
            if len(content_str) > 500:
                content_str = content_str[:497] + "..."

            lines.append(f"[{role}] {content_str}")

        return "\n".join(lines)

    def _review_worker(self, summary: str) -> None:
        """Worker function that runs the actual review in a daemon thread.

        This is intentionally isolated:
        - Makes a fresh LLM call (not using the agent loop)
        - Only has access to memory and skill management
        - Does not persist to the main session DB
        """
        try:
            result: dict[str, Any] = {"memory": None, "skill": None, "error": None}

            # Get current memory and skills snapshots
            memory_snapshot = self._get_memory_snapshot()
            skills_summary = self._get_skills_summary()

            # Build the review prompt
            prompt = COMBINED_REVIEW_PROMPT.format(
                conversation=summary,
                memory_snapshot=memory_snapshot,
                skills_summary=skills_summary,
            )

            # Make the LLM call
            review_output = self._call_llm(prompt)

            if review_output is None:
                result["error"] = "LLM call failed or returned no output"
                with self._lock:
                    self._review_results.append(result)
                return

            # Parse the LLM response
            parsed = self._parse_review_response(review_output)
            if parsed is None:
                result["error"] = "Failed to parse review response"
                with self._lock:
                    self._review_results.append(result)
                return

            # Execute the decisions
            if parsed.get("memory"):
                mem_result = self._execute_memory_update(parsed["memory"])
                result["memory"] = mem_result

            if parsed.get("skill"):
                skill_result = self._execute_skill_decision(parsed["skill"])
                result["skill"] = skill_result

            result["reasoning"] = parsed.get("reasoning", "")

            with self._lock:
                self._review_results.append(result)

            logger.info(
                "Background review complete: memory=%s, skill=%s",
                "updated" if result.get("memory") else "none",
                "created" if result.get("skill") else "none",
            )

        except Exception:
            logger.exception("Background review worker failed")

    def _get_memory_snapshot(self) -> str:
        """Get a snapshot of the user's current long-term memory."""
        try:
            store = getattr(self._agent, "memory_store", None)
            if store is None:
                return "(No memory store available)"

            # Try common memory store interfaces
            if hasattr(store, "get_all"):
                entries = store.get_all()
                if entries:
                    return json.dumps(entries, ensure_ascii=False, indent=2)

            if hasattr(store, "read"):
                content = store.read()
                if content:
                    return str(content)

            if hasattr(store, "memory_file"):
                mp = store.memory_file
                if isinstance(mp, Path) and mp.is_file():
                    return mp.read_text(encoding="utf-8")

            return "(Memory store available but empty or unreadable)"

        except Exception as exc:
            logger.warning("Failed to get memory snapshot: %s", exc)
            return f"(Error reading memory: {exc})"

    def _get_skills_summary(self) -> str:
        """Get a summary of existing skills for the review prompt."""
        try:
            skills_dir = getattr(self._agent, "skills_dir", None)
            if skills_dir is None:
                return "(No skills directory configured)"

            from devai.skills.index import skills_list

            entries = skills_list(Path(skills_dir))
            if not entries:
                return "(No skills exist yet)"

            lines = []
            for entry in entries:
                lines.append(f"- {entry['name']} [{entry.get('category', 'general')}]: {entry.get('description', '')}")
            return "\n".join(lines)

        except Exception as exc:
            logger.warning("Failed to get skills summary: %s", exc)
            return f"(Error reading skills: {exc})"

    def _call_llm(self, prompt: str) -> Optional[str]:
        """Make a single LLM call for the review.

        Uses the same DeepSeek/LiteLLM provider as the API chat path.
        """
        import os

        try:
            api_key = (
                os.environ.get("LLM_API_KEY", "")
                or os.environ.get("DEEPSEEK_API_KEY", "")
            )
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

            import litellm
            from litellm import completion

            response = completion(
                model=f"openai/{model}",
                api_key=api_key,
                api_base=base_url,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=4096,
                stream=False,
            )
            if response.choices:
                return response.choices[0].message.content
            return None

        except ImportError:
            logger.warning("litellm not available for background review")
            return None
        except Exception as exc:
            logger.error("LLM call failed in review fork: %s", exc)
            return None

    def _parse_review_response(self, response: str) -> Optional[dict[str, Any]]:
        """Parse the LLM's JSON response from the review prompt.

        Handles code-fence-wrapped JSON and bare JSON.
        """
        if not response:
            return None

        text = response.strip()

        # Handle NO_ACTION
        if text.upper().startswith("NO_ACTION"):
            return {"memory": None, "skill": None}

        # Extract JSON from code fences or bare text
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
            # Try to find JSON object in the text
            brace_start = text.find("{")
            brace_end = text.rfind("}")
            if brace_start >= 0 and brace_end > brace_start:
                json_text = text[brace_start : brace_end + 1]

        try:
            return json.loads(json_text)
        except json.JSONDecodeError as exc:
            logger.warning("Failed to parse review response as JSON: %s", exc)
            logger.debug("Raw response: %s", text[:500])
            return None

    def _execute_memory_update(self, mem_decision: dict[str, Any]) -> dict[str, Any]:
        """Execute a memory update decision.

        Updates the memory store with new facts.
        """
        result = dict(mem_decision)
        try:
            store = getattr(self._agent, "memory_store", None)
            if store is None:
                result["error"] = "No memory store available"
                return result

            new_facts = mem_decision.get("new_facts", [])
            if not new_facts:
                result["error"] = "No new facts provided"
                return result

            # Try different memory store interfaces
            if hasattr(store, "add_facts"):
                for fact in new_facts:
                    store.add_facts(fact)
                result["recorded"] = len(new_facts)
            elif hasattr(store, "append"):
                timestamp = datetime.now(timezone.utc).isoformat()
                for fact in new_facts:
                    store.append(f"[{timestamp}] {fact}")
                result["recorded"] = len(new_facts)
            elif hasattr(store, "write_memory"):
                current = getattr(store, "read_memory", lambda: "")()
                new_content = current
                for fact in new_facts:
                    if fact not in new_content:
                        new_content += f"\n- {fact}"
                store.write_memory(new_content)
                result["recorded"] = len(new_facts)
            else:
                result["error"] = "Memory store has no compatible interface"
                return result

            result["success"] = True
            logger.info("Memory review: recorded %d new facts", len(new_facts))

            # Update the review counter
            with self._lock:
                self._last_memory_review = self._get_current_turn_count()

        except Exception as exc:
            logger.exception("Failed to execute memory update")
            result["error"] = str(exc)
            result["success"] = False

        return result

    def _execute_skill_decision(self, skill_decision: dict[str, Any]) -> dict[str, Any]:
        """Execute a skill decision (create / patch / edit / archive).

        Dispatch on ``action`` to the corresponding skill manager function.
        `create` marks agent_created=True; patch/edit/archive reuse the
        manager's existing operations (archive = move to .archive/, auto-hidden).
        """
        result = dict(skill_decision)
        try:
            skills_dir = getattr(self._agent, "skills_dir", None)
            if skills_dir is None:
                result["error"] = "No skills directory configured"
                return result

            from devai.skills.manager import (
                create_skill,
                delete_skill,
                edit_skill,
                patch_skill,
            )

            name = skill_decision.get("name", "")
            action = skill_decision.get("action", "create_skill")
            skills_dir_p = Path(skills_dir)

            if action == "create_skill":
                category = skill_decision.get("category", "general")
                content = skill_decision.get("content", "")
                if not name or not content:
                    result["error"] = "Missing skill name or content"
                    return result
                r = create_skill(
                    name=name, category=category, content=content,
                    skills_dir=skills_dir_p, agent_created=True,
                )
                result["created"] = r.get("success", False)
                result["path"] = r.get("path")
                if not r.get("success"):
                    result["error"] = r.get("error", "Unknown error")
                else:
                    # usage 追踪：标记 agent_created（B2 curator 的生命周期依据）
                    try:
                        from devai.skills.usage import mark_agent_created
                        mark_agent_created(name, skills_dir_p / ".usage.json")
                    except Exception:
                        logger.debug("mark_agent_created 失败", exc_info=True)
                    logger.info("Skill review: created skill '%s'", name)

            elif action == "edit_skill":
                content = skill_decision.get("content", "")
                if not name or not content:
                    result["error"] = "Missing name or content for edit_skill"
                    return result
                r = edit_skill(name=name, content=content, skills_dir=skills_dir_p)
                result["edited"] = r.get("success", False)
                result["path"] = r.get("path")
                if not r.get("success"):
                    result["error"] = r.get("error", "Unknown error")
                else:
                    logger.info("Skill review: edited skill '%s'", name)

            elif action == "patch_skill":
                old_text = skill_decision.get("old_text", "")
                new_text = skill_decision.get("new_text", "")
                if not name or not old_text:
                    result["error"] = "Missing name or old_text for patch_skill"
                    return result
                r = patch_skill(
                    name=name, old_text=old_text, new_text=new_text,
                    skills_dir=skills_dir_p,
                )
                result["patched"] = r.get("success", False)
                result["path"] = r.get("path")
                if not r.get("success"):
                    result["error"] = r.get("error", "Unknown error")
                else:
                    logger.info("Skill review: patched skill '%s'", name)

            elif action == "archive_skill":
                if not name:
                    result["error"] = "Missing name for archive_skill"
                    return result
                r = delete_skill(name=name, skills_dir=skills_dir_p)
                result["archived"] = r.get("success", False)
                result["archived_path"] = r.get("archived_path")
                if not r.get("success"):
                    result["error"] = r.get("error", "Unknown error")
                else:
                    logger.info("Skill review: archived skill '%s'", name)

            else:
                result["error"] = f"Unknown skill action: {action}"
                return result

            # Update the review counter
            with self._lock:
                self._last_skill_review = self._get_current_turn_count()

        except Exception as exc:
            logger.exception("Failed to execute skill decision")
            result["error"] = str(exc)
            result["success"] = False

        return result

    def _get_current_turn_count(self) -> int:
        """Get the current turn count from the agent."""
        agent = self._agent
        if hasattr(agent, "turn_count"):
            return int(agent.turn_count)
        if hasattr(agent, "turn"):
            return int(agent.turn)
        if hasattr(agent, "message_count"):
            return int(agent.message_count)
        # Fallback: return a large number to avoid triggering again immediately
        return max(self._last_memory_review, self._last_skill_review) + 100
