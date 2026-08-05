"""系统提示词组装。

参考 Hermes system_prompt.py 的三层架构：
  stable   — 身份 + 工具指导 + 技能索引 + 平台提示
  context  — 上下文文件（AGENTS.md 等）
  volatile — 记忆快照 + USER.md + 时间戳
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from devai.agent.prompt_builder import (
    DEFAULT_AGENT_IDENTITY,
    PLATFORM_HINTS,
)

if TYPE_CHECKING:
    from devai.agent.loop import AIAgent

logger = logging.getLogger(__name__)

# 上下文文件检测名称
_CONTEXT_FILE_NAMES = (
    "AGENTS.md",
    "CLAUDE.md",
    ".cursorrules",
    "DEVELOPMENT.md",
    "CONTRIBUTING.md",
)


def build_system_prompt(agent: "AIAgent") -> str:
    """构建完整的系统提示词。

    三层结构：
    1. stable  — 身份、工具指导、技能索引、平台提示
    2. context — 工作目录下的上下文文件
    3. volatile — 记忆快照、USER.md、时间戳
    """
    parts: list[str] = []

    # ── Stable 层 ──
    parts.append(DEFAULT_AGENT_IDENTITY)
    parts.append(_build_skills_block(agent))
    parts.append(_build_platform_block(agent))

    # ── Context 层 ──
    context_block = _build_context_files_block()
    if context_block:
        parts.append(context_block)

    # ── Volatile 层 ──
    volatile = _build_volatile_block(agent)
    if volatile:
        parts.append(volatile)

    return "\n\n".join(parts)


def _build_skills_block(agent: "AIAgent") -> str:
    """构建技能索引块（Tier 1 — 仅 name + description）。"""
    try:
        from devai.skills.index import skills_list

        skills = skills_list(agent._skills_dir)
        if not skills:
            return ""

        lines = ["## 可用技能", ""]
        for s in skills:
            lines.append(f"- **{s['name']}** — {s['description']}")
        return "\n".join(lines)
    except Exception as e:
        logger.debug("Failed to build skills block: %s", e)
        return ""


def _build_platform_block(agent: "AIAgent") -> str:
    """构建平台特定提示。"""
    hint = PLATFORM_HINTS.get(agent.platform, "")
    return hint if hint else ""


def _build_context_files_block(cwd: Optional[str] = None) -> str:
    """扫描工作目录下的上下文文件并返回内容块。

    扫描 AGENTS.md, CLAUDE.md, .cursorrules 等。
    """
    search_dir = Path(cwd) if cwd else Path.cwd()
    try:
        for name in _CONTEXT_FILE_NAMES:
            path = search_dir / name
            if path.exists() and path.is_file():
                try:
                    content = path.read_text(encoding="utf-8", errors="replace")
                    if len(content) > 8000:
                        content = content[:8000] + "\n\n... [文件过长，已截断]"
                    return f"## 项目上下文 ({name})\n\n{content}"
                except OSError:
                    continue
    except OSError:
        pass
    return ""


def _build_volatile_block(agent: "AIAgent") -> str:
    """构建易失层 — 记忆快照 + 时间戳。"""
    parts = []

    # 记忆快照
    memory_block = agent._memory_store.build_system_prompt_text()
    if memory_block:
        parts.append(memory_block)

    # 时间戳行
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    parts.append(
        f"---\n当前时间: {now}\n模型: {agent.model}\n会话ID: {agent.session_id}"
    )

    return "\n".join(parts)


def build_identity_block(soul_path: Optional[str] = None) -> str:
    """构建身份块 — 从 SOUL.md 或使用默认标识。"""
    if soul_path:
        try:
            content = Path(soul_path).read_text(encoding="utf-8", errors="replace")
            return f"## 身份标识\n\n{content}"
        except OSError:
            pass
    return DEFAULT_AGENT_IDENTITY
