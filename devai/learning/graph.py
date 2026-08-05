"""学习图谱 — 用户学习轨迹的可视化。

参考 Hermes agent/learning_graph.py。
构建 Skill → Memory 关联图用于桌面/TUI 可视化。

图谱结构：
  - SkillNode: 技能节点，包含分类、使用计数、固定状态等
  - MemoryNode: 记忆节点，包含来源标记
  - 边通过技能 frontmatter 中的 related 字段和记忆中引用的技能名自动推导
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)


@dataclass
class SkillNode:
    """A node representing a skill in the learning graph."""

    name: str
    category: str
    source: str = "profile"  # "profile" (user-created) or "agent" (agent-created)
    use_count: int = 0
    pinned: bool = False
    related: list[str] = field(default_factory=list)


@dataclass
class MemoryNode:
    """A node representing a memory entry in the learning graph."""

    id: str
    source: str  # "memory" (MEMORY.md) or "profile" (USER.md)
    content: str


@dataclass
class LearningGraph:
    """The complete learning graph with skills and memory nodes."""

    skills: list[SkillNode] = field(default_factory=list)
    memories: list[MemoryNode] = field(default_factory=list)
    edges: list[dict[str, str]] = field(default_factory=list)  # {"from": id, "to": id, "type": str}


def build_learning_graph(
    skills_dir: Path,
    memories_dir: Path,
    *,
    usage_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Build full graph of skills + memories with relationship edges.

    Args:
        skills_dir: Root directory containing skill subdirectories.
        memories_dir: Directory containing MEMORY.md and USER.md.
        usage_path: Optional path to usage.json for use counts.

    Returns a dict:
        {
            "skills": [SkillNode-as-dict, ...],
            "memories": [MemoryNode-as-dict, ...],
            "edges": [{"from": ..., "to": ..., "type": ...}, ...],
        }
    """
    graph = LearningGraph()

    # 1. Collect skill nodes
    skill_nodes = _collect_skill_nodes(skills_dir, usage_path)
    graph.skills = skill_nodes

    # 2. Collect memory nodes
    memory_nodes = _collect_memory_nodes(memories_dir)
    graph.memories = memory_nodes

    # 3. Build edges
    graph.edges = _build_edges(skill_nodes, memory_nodes)

    return {
        "skills": [_skill_node_to_dict(s) for s in graph.skills],
        "memories": [_memory_node_to_dict(m) for m in graph.memories],
        "edges": graph.edges,
    }


# ── Skill node collection ────────────────────────────────────────────────────


def _collect_skill_nodes(skills_dir: Path, usage_path: Optional[Path] = None) -> list[SkillNode]:
    """Collect all active skills as SkillNodes."""
    nodes: list[SkillNode] = []

    if not skills_dir.is_dir():
        return nodes

    # Load usage data if available
    usage_data: dict[str, Any] = {}
    if usage_path and usage_path.is_file():
        try:
            usage_data = json.loads(usage_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass

    for skill_path in _iter_skill_dirs(skills_dir):
        try:
            raw = (skill_path / "SKILL.md").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        metadata, _ = _parse_frontmatter(raw)

        name = metadata.get("name", skill_path.name)

        # Determine source
        source = "agent" if metadata.get("agent_created") else "profile"

        # Get use count from usage data
        use_count = 0
        if usage_data and name in usage_data:
            use_count = usage_data[name].get("use_count", 0)

        # Extract related skills from frontmatter
        related_raw = metadata.get("related", [])
        if isinstance(related_raw, str):
            related = [r.strip() for r in related_raw.split(",") if r.strip()]
        elif isinstance(related_raw, list):
            related = [str(r) for r in related_raw]
        else:
            related = []

        # Check if pinned
        pinned = bool(metadata.get("pinned", False))

        node = SkillNode(
            name=name,
            category=metadata.get("category", "general"),
            source=source,
            use_count=use_count,
            pinned=pinned,
            related=related,
        )
        nodes.append(node)

    return nodes


def _iter_skill_dirs(skills_dir: Path) -> list[Path]:
    """Iterate over valid skill directories."""
    _IGNORED = frozenset({".git", ".archive", "__pycache__", "node_modules"})
    results: list[Path] = []
    try:
        for entry in sorted(skills_dir.iterdir()):
            if not entry.is_dir():
                continue
            if entry.name in _IGNORED or entry.name.startswith("."):
                continue
            if (entry / "SKILL.md").is_file():
                results.append(entry)
    except (OSError, PermissionError) as exc:
        logger.warning("Cannot iterate skills dir %s: %s", skills_dir, exc)
    return results


def _parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter from SKILL.md content."""
    from devai.skills.index import parse_frontmatter as _pf
    return _pf(content)


# ── Memory node collection ───────────────────────────────────────────────────


def _collect_memory_nodes(memories_dir: Path) -> list[MemoryNode]:
    """Collect memory entries from MEMORY.md and USER.md."""
    nodes: list[MemoryNode] = []

    # MEMORY.md
    memory_file = memories_dir / "MEMORY.md"
    if memory_file.is_file():
        try:
            content = memory_file.read_text(encoding="utf-8")
            entries = _parse_memory_entries(content, "memory")
            nodes.extend(entries)
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Cannot read %s: %s", memory_file, exc)

    # USER.md (user profile)
    user_file = memories_dir / "USER.md"
    if user_file.is_file():
        try:
            content = user_file.read_text(encoding="utf-8")
            entries = _parse_memory_entries(content, "profile")
            nodes.extend(entries)
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Cannot read %s: %s", user_file, exc)

    return nodes


def _parse_memory_entries(content: str, source: str) -> list[MemoryNode]:
    """Parse memory content into individual MemoryNode entries.

    Splits on markdown list items (lines starting with `- `) or on
    double-newline-separated paragraphs.
    """
    nodes: list[MemoryNode] = []
    lines = content.split("\n")
    current: list[str] = []
    entry_index = 0

    for line in lines:
        stripped = line.strip()
        # Start a new entry on list items or headings
        if stripped.startswith("- ") or stripped.startswith("* ") or stripped.startswith("#"):
            if current:
                text = "\n".join(current).strip()
                if text:
                    entry_id = f"{source}-{entry_index}"
                    nodes.append(MemoryNode(id=entry_id, source=source, content=text))
                    entry_index += 1
                current = []
            # Include the list item marker for context
            current.append(line)
        elif stripped:
            current.append(line)
        else:
            # Empty line: finalize current paragraph
            if current:
                text = "\n".join(current).strip()
                if text:
                    entry_id = f"{source}-{entry_index}"
                    nodes.append(MemoryNode(id=entry_id, source=source, content=text))
                    entry_index += 1
                current = []

    # Don't forget the last entry
    if current:
        text = "\n".join(current).strip()
        if text:
            entry_id = f"{source}-{entry_index}"
            nodes.append(MemoryNode(id=entry_id, source=source, content=text))

    return nodes


# ── Edge building ──────────────────────────────────────────────────────────────


def _build_edges(
    skill_nodes: list[SkillNode],
    memory_nodes: list[MemoryNode],
) -> list[dict[str, str]]:
    """Build relationship edges between skills and memories.

    Edge types:
      - "related": between two skills (from skill.related)
      - "references": from memory to skill (skill name found in memory content)
      - "same-category": between skills in the same category
    """
    edges: list[dict[str, str]] = []
    skill_names = {s.name for s in skill_nodes}
    skill_name_lower = {s.name.lower(): s.name for s in skill_nodes}

    # 1. Explicit "related" edges from skill frontmatter
    for skill in skill_nodes:
        for related_name in skill.related:
            if related_name in skill_names:
                edges.append({
                    "from": skill.name,
                    "to": related_name,
                    "type": "related",
                })

    # 2. Memory → Skill references (skill name mentioned in memory)
    for mem in memory_nodes:
        content_lower = mem.content.lower()
        for name_lower, name_actual in skill_name_lower.items():
            if name_lower in content_lower:
                edges.append({
                    "from": mem.id,
                    "to": name_actual,
                    "type": "references",
                })

    # 3. Same-category edges (skills in the same category)
    from itertools import combinations
    by_category: dict[str, list[SkillNode]] = {}
    for skill in skill_nodes:
        by_category.setdefault(skill.category, []).append(skill)

    for category_skills in by_category.values():
        if len(category_skills) > 1:
            for s1, s2 in combinations(category_skills, 2):
                edges.append({
                    "from": s1.name,
                    "to": s2.name,
                    "type": "same-category",
                })

    return edges


# ── Serialization helpers ────────────────────────────────────────────────────


def _skill_node_to_dict(node: SkillNode) -> dict[str, Any]:
    """Convert a SkillNode to a plain dict."""
    return {
        "id": node.name,
        "type": "skill",
        "name": node.name,
        "category": node.category,
        "source": node.source,
        "use_count": node.use_count,
        "pinned": node.pinned,
        "related": node.related,
    }


def _memory_node_to_dict(node: MemoryNode) -> dict[str, Any]:
    """Convert a MemoryNode to a plain dict."""
    return {
        "id": node.id,
        "type": "memory",
        "source": node.source,
        "content": node.content,
    }


# ── Export helpers ────────────────────────────────────────────────────────────


def export_graph_json(graph: dict[str, Any]) -> str:
    """Export the learning graph as a JSON string.

    Suitable for piping to visualization tools or saving to a file.
    """
    return json.dumps(graph, ensure_ascii=False, indent=2)


def export_graph_dot(graph: dict[str, Any]) -> str:
    """Export the learning graph in DOT format (Graphviz).

    Skills are rectangular nodes, memories are ellipses.
    """
    lines = ["digraph LearningGraph {", '  rankdir="LR";', '  node [shape=box, style=filled, fillcolor="#e8f0fe"];']

    # Skill nodes
    for skill in graph.get("skills", []):
        label = f"{skill['name']}\\n[{skill['category']}]"
        lines.append(f'  "{skill["id"]}" [label="{label}", fillcolor="#d4edda"];')

    # Memory nodes
    for mem in graph.get("memories", []):
        content_preview = mem["content"][:60].replace('"', '\\"')
        if len(mem["content"]) > 60:
            content_preview += "..."
        lines.append(f'  "{mem["id"]}" [shape=ellipse, fillcolor="#fff3cd", label="{content_preview}"];')

    # Edges
    for edge in graph.get("edges", []):
        style = "dashed" if edge["type"] == "references" else "solid"
        lines.append(f'  "{edge["from"]}" -> "{edge["to"]}" [style={style}, label="{edge["type"]}"];')

    lines.append("}")
    return "\n".join(lines)
