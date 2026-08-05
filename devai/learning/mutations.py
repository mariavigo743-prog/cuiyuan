"""学习图谱编辑 — 用户手动管理记忆/技能节点。

提供对图谱节点的 CRUD 操作：
  - node_detail: 获取节点的完整详情
  - delete_node: 删除（技能归档，记忆移除）
  - edit_node: 编辑节点内容（支持技能全量编辑和记忆行编辑）
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ── Node detail ──────────────────────────────────────────────────────────────


def node_detail(
    node_id: str,
    skills_dir: Path,
    memories_dir: Path,
) -> Optional[str]:
    """Get the full content of a graph node.

    For skill nodes (node_id is a skill name), returns the full SKILL.md.
    For memory nodes (node_id is "memory-N" or "profile-N"), returns the entry content.

    Args:
        node_id: Skill name or memory entry ID.
        skills_dir: Root skills directory.
        memories_dir: Directory containing MEMORY.md and USER.md.

    Returns:
        The full content string, or None if the node is not found.
    """
    # Check if this is a skill node
    skill_path = _find_skill_path(node_id, skills_dir)
    if skill_path is not None:
        try:
            return skill_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Cannot read skill %s: %s", node_id, exc)
            return None

    # Check if this is a memory node
    mem_content = _find_memory_entry(node_id, memories_dir)
    if mem_content is not None:
        return mem_content

    return None


def _find_skill_path(skill_name: str, skills_dir: Path) -> Optional[Path]:
    """Find a skill's SKILL.md by name."""
    if not skills_dir.is_dir():
        return None

    candidate = skills_dir / skill_name / "SKILL.md"
    if candidate.is_file():
        return candidate

    # Try case-insensitive search
    try:
        for entry in skills_dir.iterdir():
            if entry.is_dir() and entry.name.lower() == skill_name.lower():
                skill_md = entry / "SKILL.md"
                if skill_md.is_file():
                    return skill_md
    except (OSError, PermissionError):
        pass

    return None


def _find_memory_entry(entry_id: str, memories_dir: Path) -> Optional[str]:
    """Find a specific memory entry by ID ("memory-N" or "profile-N")."""
    if not memories_dir.is_dir():
        return None

    # Parse the entry ID
    match = re.match(r"^(memory|profile)-(\d+)$", entry_id)
    if not match:
        return None

    source = match.group(1)
    index = int(match.group(2))

    source_file = memories_dir / ("MEMORY.md" if source == "memory" else "USER.md")
    if not source_file.is_file():
        return None

    try:
        content = source_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Cannot read %s: %s", source_file, exc)
        return None

    # Parse entries the same way as graph.py
    entries = _parse_memory_entries_flat(content)
    if 0 <= index < len(entries):
        return entries[index]
    return None


def _parse_memory_entries_flat(content: str) -> list[str]:
    """Parse memory content into a flat list of entry strings.

    Same logic as graph._parse_memory_entries but returns just the text.
    """
    entries: list[str] = []
    lines = content.split("\n")
    current: list[str] = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("- ") or stripped.startswith("* ") or stripped.startswith("#"):
            if current:
                text = "\n".join(current).strip()
                if text:
                    entries.append(text)
                current = []
            current.append(line)
        elif stripped:
            current.append(line)
        else:
            if current:
                text = "\n".join(current).strip()
                if text:
                    entries.append(text)
                current = []

    if current:
        text = "\n".join(current).strip()
        if text:
            entries.append(text)

    return entries


# ── Delete node ──────────────────────────────────────────────────────────────


def delete_node(
    node_id: str,
    skills_dir: Path,
    memories_dir: Path,
) -> dict[str, Any]:
    """Delete (or archive) a graph node.

    For skill nodes: archives the skill (moves to .archive/).
    For memory nodes: removes the entry from MEMORY.md or USER.md.

    Args:
        node_id: Skill name or memory entry ID.
        skills_dir: Root skills directory.
        memories_dir: Directory containing MEMORY.md and USER.md.

    Returns:
        {"success": bool, "node_type": "skill" | "memory", "detail": str, "error": str | None}
    """
    # Try skill first
    skill_path = _find_skill_path(node_id, skills_dir)
    if skill_path is not None:
        return _delete_skill_node(node_id, skill_path, skills_dir)

    # Try memory
    match = re.match(r"^(memory|profile)-(\d+)$", node_id)
    if match:
        return _delete_memory_node(node_id, match.group(1), int(match.group(2)), memories_dir)

    return {
        "success": False,
        "node_type": "unknown",
        "detail": f"Node '{node_id}' not found — not a skill name or valid memory ID",
        "error": "Node not found",
    }


def _delete_skill_node(name: str, skill_path: Path, skills_dir: Path) -> dict[str, Any]:
    """Archive a skill node."""
    from devai.skills.manager import delete_skill

    result = delete_skill(name, skills_dir)
    return {
        "success": result["success"],
        "node_type": "skill",
        "detail": f"Skill '{name}' archived to {result.get('archived_path', 'unknown')}",
        "error": result.get("error"),
    }


def _delete_memory_node(
    entry_id: str,
    source: str,
    index: int,
    memories_dir: Path,
) -> dict[str, Any]:
    """Remove a specific memory entry from MEMORY.md or USER.md."""
    source_file = memories_dir / ("MEMORY.md" if source == "memory" else "USER.md")
    if not source_file.is_file():
        return {
            "success": False,
            "node_type": "memory",
            "detail": f"Source file not found: {source_file}",
            "error": "Source file not found",
        }

    try:
        content = source_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "success": False,
            "node_type": "memory",
            "detail": f"Cannot read {source_file}: {exc}",
            "error": str(exc),
        }

    # Parse entries with their line ranges
    entries_with_ranges = _parse_memory_with_ranges(content)
    if index < 0 or index >= len(entries_with_ranges):
        return {
            "success": False,
            "node_type": "memory",
            "detail": f"Entry index {index} out of range (0-{len(entries_with_ranges) - 1})",
            "error": "Index out of range",
        }

    _, start_line, end_line = entries_with_ranges[index]
    lines = content.split("\n")

    # Remove the entry's lines
    removed_content = "\n".join(lines[start_line : end_line + 1])
    new_lines = lines[:start_line] + lines[end_line + 1 :]
    new_content = "\n".join(new_lines)

    # Clean up: remove consecutive blank lines (max 2)
    new_content = re.sub(r"\n{3,}", "\n\n", new_content)
    new_content = new_content.strip() + "\n"

    # Create backup
    backup_path = source_file.with_suffix(source_file.suffix + ".bak")
    try:
        backup_path.write_text(content, encoding="utf-8")
    except OSError:
        pass  # Best effort backup

    # Write updated content
    try:
        source_file.write_text(new_content, encoding="utf-8")
    except OSError as exc:
        return {
            "success": False,
            "node_type": "memory",
            "detail": f"Failed to write updated memory: {exc}",
            "error": str(exc),
        }

    logger.info("Deleted memory entry %s from %s", entry_id, source_file)
    return {
        "success": True,
        "node_type": "memory",
        "detail": f"Memory entry '{entry_id}' removed. Backup saved to {backup_path}",
        "error": None,
        "removed_content": removed_content,
    }


def _parse_memory_with_ranges(content: str) -> list[tuple[str, int, int]]:
    """Parse memory content into entries with their line number ranges.

    Returns list of (entry_text, start_line, end_line).
    """
    entries: list[tuple[str, int, int]] = []
    lines = content.split("\n")
    current: list[str] = []
    current_start = 0

    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("- ") or stripped.startswith("* ") or stripped.startswith("#"):
            if current:
                text = "\n".join(current).strip()
                if text:
                    entries.append((text, current_start, i - 1))
                current = []
            current_start = i
            current.append(line)
        elif stripped:
            if not current:
                current_start = i
            current.append(line)
        else:
            if current:
                text = "\n".join(current).strip()
                if text:
                    entries.append((text, current_start, i - 1))
                current = []

    if current:
        text = "\n".join(current).strip()
        if text:
            entries.append((text, current_start, len(lines) - 1))

    return entries


# ── Edit node ─────────────────────────────────────────────────────────────────


def edit_node(
    node_id: str,
    content: str,
    skills_dir: Path,
    memories_dir: Path,
) -> dict[str, Any]:
    """Edit the content of a graph node.

    For skill nodes: performs a full SKILL.md rewrite (via edit_skill).
    For memory nodes: replaces the specific entry's content.

    Args:
        node_id: Skill name or memory entry ID.
        content: New content for the node.
        skills_dir: Root skills directory.
        memories_dir: Directory containing MEMORY.md and USER.md.

    Returns:
        {"success": bool, "node_type": "skill" | "memory", "detail": str, "error": str | None}
    """
    if not content.strip():
        return {
            "success": False,
            "node_type": "unknown",
            "detail": "Content cannot be empty",
            "error": "Empty content",
        }

    # Try skill first
    skill_path = _find_skill_path(node_id, skills_dir)
    if skill_path is not None:
        return _edit_skill_node(node_id, content, skills_dir)

    # Try memory
    match = re.match(r"^(memory|profile)-(\d+)$", node_id)
    if match:
        return _edit_memory_node(node_id, match.group(1), int(match.group(2)), content, memories_dir)

    return {
        "success": False,
        "node_type": "unknown",
        "detail": f"Node '{node_id}' not found — not a skill name or valid memory ID",
        "error": "Node not found",
    }


def _edit_skill_node(name: str, content: str, skills_dir: Path) -> dict[str, Any]:
    """Full rewrite of a skill's SKILL.md."""
    from devai.skills.manager import edit_skill

    result = edit_skill(name, content, skills_dir)
    return {
        "success": result["success"],
        "node_type": "skill",
        "detail": f"Skill '{name}' edited. Backup: {result.get('backup_path', 'none')}",
        "error": result.get("error"),
    }


def _edit_memory_node(
    entry_id: str,
    source: str,
    index: int,
    new_content: str,
    memories_dir: Path,
) -> dict[str, Any]:
    """Replace a specific memory entry's content."""
    source_file = memories_dir / ("MEMORY.md" if source == "memory" else "USER.md")
    if not source_file.is_file():
        return {
            "success": False,
            "node_type": "memory",
            "detail": f"Source file not found: {source_file}",
            "error": "Source file not found",
        }

    try:
        content = source_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "success": False,
            "node_type": "memory",
            "detail": f"Cannot read {source_file}: {exc}",
            "error": str(exc),
        }

    # Parse entries with their line ranges
    entries_with_ranges = _parse_memory_with_ranges(content)
    if index < 0 or index >= len(entries_with_ranges):
        return {
            "success": False,
            "node_type": "memory",
            "detail": f"Entry index {index} out of range (0-{len(entries_with_ranges) - 1})",
            "error": "Index out of range",
        }

    old_content, start_line, end_line = entries_with_ranges[index]
    lines = content.split("\n")

    # Replace the entry's content (preserve the list marker if present)
    new_lines_content = new_content.strip().split("\n")
    old_first_line = lines[start_line]
    old_stripped = old_first_line.strip()

    # If the original started with a list marker and the new content doesn't,
    # preserve the marker
    list_marker_match = re.match(r"^(\s*[-*]\s+)(.*)", old_first_line)
    if list_marker_match and not re.match(r"^\s*[-*#]", new_lines_content[0]):
        marker = list_marker_match.group(1)
        new_lines_content[0] = marker + new_lines_content[0]

    # Replace the lines
    new_lines = lines[:start_line] + new_lines_content + lines[end_line + 1 :]
    new_file_content = "\n".join(new_lines)

    # Clean up: remove excessive blank lines (max 2 consecutive)
    new_file_content = re.sub(r"\n{3,}", "\n\n", new_file_content)
    new_file_content = new_file_content.strip() + "\n"

    # Create backup
    backup_path = source_file.with_suffix(source_file.suffix + ".bak")
    try:
        backup_path.write_text(content, encoding="utf-8")
    except OSError:
        pass

    # Write updated content
    try:
        source_file.write_text(new_file_content, encoding="utf-8")
    except OSError as exc:
        return {
            "success": False,
            "node_type": "memory",
            "detail": f"Failed to write updated memory: {exc}",
            "error": str(exc),
        }

    logger.info("Edited memory entry %s in %s", entry_id, source_file)
    return {
        "success": True,
        "node_type": "memory",
        "detail": f"Memory entry '{entry_id}' edited. Backup saved to {backup_path}",
        "error": None,
        "old_content": old_content,
    }


# ── Additional graph operations ──────────────────────────────────────────────


def pin_skill(
    skill_name: str,
    skills_dir: Path,
    pinned: bool = True,
) -> dict[str, Any]:
    """Toggle the 'pinned' status of a skill node.

    Pinned skills appear at the top of the skills list and are highlighted
    in the learning graph.
    """
    skill_path = _find_skill_path(skill_name, skills_dir)
    if skill_path is None:
        return {
            "success": False,
            "detail": f"Skill '{skill_name}' not found",
            "error": "Skill not found",
        }

    try:
        raw = skill_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "success": False,
            "detail": f"Cannot read skill: {exc}",
            "error": str(exc),
        }

    # Toggle pinned in frontmatter
    if "pinned:" in raw:
        updated = re.sub(
            r"^pinned:\s*(true|false)",
            f"pinned: {str(pinned).lower()}",
            raw,
            flags=re.MULTILINE,
        )
    else:
        # Inject pinned key into frontmatter
        lines = raw.split("\n")
        closing_idx = None
        for i, line in enumerate(lines):
            if line.strip() == "---" and i > 0:
                closing_idx = i
                break
        if closing_idx is not None:
            lines.insert(closing_idx, f"pinned: {str(pinned).lower()}")
        updated = "\n".join(lines)

    try:
        skill_path.write_text(updated, encoding="utf-8")
    except OSError as exc:
        return {
            "success": False,
            "detail": f"Failed to write skill: {exc}",
            "error": str(exc),
        }

    status = "pinned" if pinned else "unpinned"
    return {
        "success": True,
        "detail": f"Skill '{skill_name}' {status}",
        "error": None,
    }
