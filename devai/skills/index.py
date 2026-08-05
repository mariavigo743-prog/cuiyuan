"""技能发现与索引引擎。

渐进式披露架构 (agentskills.io 兼容):
  Tier 1: skills_list() → name + description
  Tier 2: skill_view(name) → 完整 SKILL.md
  Tier 3: skill_view(name, file) → 关联文件

参考 Hermes tools/skills_tool.py。
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────────

# Directories filtered from skill discovery
_IGNORED_DIRS = frozenset({".git", ".archive", "__pycache__", "node_modules", ".mypy_cache"})
_IGNORED_PREFIXES = frozenset({".", "_support"})

# Maximum SKILL.md size to load (2 MB)
_MAX_SKILL_SIZE = 2 * 1024 * 1024


# ── YAML Frontmatter Parsing ──────────────────────────────────────────────────


def parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter from SKILL.md content.

    Returns (metadata_dict, body_text).

    Handles both properly formatted YAML and common malformed cases:
    - Missing closing `---`
    - Extra whitespace
    - No frontmatter at all
    - Frontmatter that is not valid YAML (falls back to basic key:value extraction)
    """
    metadata: dict[str, Any] = {}
    body = content

    stripped = content.lstrip()
    if not stripped.startswith("---"):
        return metadata, content

    # Find closing `---`
    # The frontmatter starts after the first line (which is just "---")
    after_open = stripped[3:]

    # Look for closing --- on its own line
    closing_match = re.search(r"\n---\s*\n", after_open)
    end_of_line_match = re.search(r"\n---\s*$", after_open)

    if closing_match:
        fm_end = closing_match.start()
        body = after_open[closing_match.end() :]
    elif end_of_line_match:
        fm_end = end_of_line_match.start()
        body = after_open[end_of_line_match.end() :]
    else:
        # No closing delimiter — treat entire content as body
        return metadata, content

    fm_raw = after_open[:fm_end].strip()

    if not fm_raw:
        return metadata, body.lstrip()

    # Try strict YAML first via lightweight parsing
    try:
        metadata = _parse_yaml_lite(fm_raw)
    except Exception:
        logger.debug("YAML-lite parsing failed for frontmatter, falling back to basic extraction")
        metadata = _parse_frontmatter_fallback(fm_raw)

    return metadata, body.lstrip()


def _parse_yaml_lite(raw: str) -> dict[str, Any]:
    """Lightweight YAML subset parser — no dependency on PyYAML.

    Supported:
    - Simple key: value (string, int, bool, null)
    - Inline lists: [a, b, c]
    - Nested dicts via indentation (2 or 4 spaces)
    - List items via `- value`
    - Multiline strings via | or >
    - Quoted strings (single and double)
    - Comments (trailing # ...)

    Not supported (falls back to basic extraction):
    - Anchors and aliases (&, *)
    - Flow mappings {...}
    - Complex nested structures
    """
    lines = raw.split("\n")
    result: dict[str, Any] = {}
    current_path: list[str] = []
    current_dict: dict[str, Any] | None = None
    multiline_key: str | None = None
    multiline_lines: list[str] = []
    multiline_indent: int = 0

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped_line = line.strip()

        # Skip blank lines and comment-only lines
        if not stripped_line or stripped_line.startswith("#"):
            if multiline_key is not None:
                multiline_lines.append(line)
            i += 1
            continue

        # Determine indent level (2 or 4 spaces per level)
        indent = len(line) - len(line.lstrip(" "))

        # If we are collecting a multiline value
        if multiline_key is not None:
            if indent > multiline_indent or not stripped_line:
                multiline_lines.append(line)
                i += 1
                continue
            else:
                # Done collecting multiline
                value = "\n".join(_dedent_lines(multiline_lines)).strip()
                _set_nested_value(result, current_path + [multiline_key], value)
                multiline_key = None
                multiline_lines = []
                # Fall through to process this line

        # List item
        if stripped_line.startswith("- "):
            list_value = _parse_scalar(stripped_line[2:].strip())
            parent_path = _indent_to_path(indent, current_path)
            existing = _get_nested_value(result, parent_path)
            if isinstance(existing, list):
                existing.append(list_value)
            elif existing is None:
                _set_nested_value(result, parent_path, [list_value])
            else:
                _set_nested_value(result, parent_path, [existing, list_value])
            i += 1
            continue

        # Key: value
        kv_match = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*:\s*(.*)", stripped_line)
        if kv_match:
            key = kv_match.group(1)
            raw_value = kv_match.group(2).strip()

            # Remove trailing comment (but not inside quotes)
            raw_value = _strip_trailing_comment(raw_value)

            # Determine path from indent
            path = _indent_to_path(indent, current_path)
            current_path = path

            # Check for multiline indicator
            if raw_value in ("|", ">", "|-", ">-", "|+", ">+"):
                multiline_key = key
                multiline_lines = []
                multiline_indent = indent
                i += 1
                continue

            value = _parse_scalar(raw_value)
            _set_nested_value(result, path + [key], value)

        i += 1

    # Handle unterminated multiline at EOF
    if multiline_key is not None and multiline_lines:
        value = "\n".join(_dedent_lines(multiline_lines)).strip()
        _set_nested_value(result, current_path + [multiline_key], value)

    return result


def _indent_to_path(indent: int, current_path: list[str]) -> list[str]:
    """Convert indentation level to a dotted path.

    Each 2 spaces = one nesting level (treats 4 as 2 levels).
    """
    level = indent // 2
    if level >= len(current_path):
        return current_path[:]
    return current_path[:level]


def _get_nested_value(data: dict[str, Any], path: list[str]) -> Any:
    """Get a value from a nested dict by path, or None if not found."""
    current: Any = data
    for key in path:
        if isinstance(current, dict) and key in current:
            current = current[key]
        else:
            return None
    return current


def _set_nested_value(data: dict[str, Any], path: list[str], value: Any) -> None:
    """Set a value in a nested dict, creating intermediate dicts as needed."""
    if not path:
        return
    current = data
    for key in path[:-1]:
        if key not in current or not isinstance(current[key], dict):
            current[key] = {}
        current = current[key]
    current[path[-1]] = value


def _dedent_lines(lines: list[str]) -> list[str]:
    """Remove common leading whitespace from multiline content."""
    if not lines:
        return lines
    non_empty = [l for l in lines if l.strip()]
    if not non_empty:
        return lines
    min_indent = min(len(l) - len(l.lstrip(" ")) for l in non_empty)
    if min_indent == 0:
        return lines
    return [l[min_indent:] if l.strip() else l for l in lines]


def _parse_scalar(raw: str) -> Any:
    """Parse a YAML scalar value to the appropriate Python type."""
    if not raw:
        return ""

    # Quoted strings
    if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
        return raw[1:-1]

    # Booleans
    low = raw.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False

    # Null
    if low in ("null", "none", "~"):
        return None

    # Integer
    try:
        if raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit()):
            return int(raw)
    except ValueError:
        pass

    # Float
    try:
        return float(raw)
    except ValueError:
        pass

    # Inline list: [a, b, c]
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        items = _split_inline_list(inner)
        return [_parse_scalar(item.strip()) for item in items]

    return raw


def _split_inline_list(inner: str) -> list[str]:
    """Split an inline list, respecting quoted strings."""
    items: list[str] = []
    current: list[str] = []
    in_quote: str | None = None
    for ch in inner:
        if in_quote:
            current.append(ch)
            if ch == in_quote:
                in_quote = None
        elif ch in ('"', "'"):
            in_quote = ch
            current.append(ch)
        elif ch == "," and not in_quote:
            items.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if current:
        items.append("".join(current).strip())
    return items


def _strip_trailing_comment(value: str) -> str:
    """Strip trailing # comment from a YAML value, respecting quoted strings."""
    in_quote: str | None = None
    for i, ch in enumerate(value):
        if in_quote:
            if ch == in_quote:
                in_quote = None
        elif ch in ('"', "'"):
            in_quote = ch
        elif ch == "#":
            return value[:i].rstrip()
    return value


def _parse_frontmatter_fallback(raw: str) -> dict[str, Any]:
    """Fallback parser for malformed YAML frontmatter.

    Extracts simple key: value pairs line by line, skipping anything complex.
    """
    result: dict[str, Any] = {}
    for line in raw.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Simple key: value
        match = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*:\s*(.+)$", stripped)
        if match:
            key = match.group(1)
            raw_value = _strip_trailing_comment(match.group(2).strip())
            result[key] = _parse_scalar(raw_value)
    return result


# ── Skill File Discovery ──────────────────────────────────────────────────────


def iter_skill_files(skills_dir: Path) -> list[Path]:
    """Walk skills dir yielding all SKILL.md paths, filtering ignored directories.

    Skips:
    - Hidden dirs (starting with . except . itself)
    - .archive, __pycache__, node_modules, .mypy_cache
    - _support directories
    """
    if not skills_dir.is_dir():
        return []

    results: list[Path] = []
    try:
        for entry in sorted(skills_dir.iterdir()):
            if not entry.is_dir():
                continue
            name = entry.name
            if name in _IGNORED_DIRS or any(name.startswith(p) for p in _IGNORED_PREFIXES):
                continue
            skill_md = entry / "SKILL.md"
            if skill_md.is_file():
                results.append(skill_md)
    except (OSError, PermissionError) as exc:
        logger.warning("Cannot iterate skills dir %s: %s", skills_dir, exc)

    return results


def get_skill_path(name: str, skills_dir: Path) -> Optional[Path]:
    """Find a skill's SKILL.md by name.

    Looks for <skills_dir>/<name>/SKILL.md.
    Returns None if not found.
    """
    if not name or "/" in name or "\\" in name:
        return None
    candidate = skills_dir / name / "SKILL.md"
    if candidate.is_file():
        return candidate
    return None


# ── Tier 1: Skills List ──────────────────────────────────────────────────────


def skills_list(skills_dir: Path) -> list[dict[str, Any]]:
    """Tier 1: Return name + description + category for all active skills.

    Each entry: {
        "name": str,
        "description": str,
        "category": str,
        "version": str | None,
    }

    Token-efficient — no body content loaded.
    """
    results: list[dict[str, Any]] = []
    for skill_path in iter_skill_files(skills_dir):
        try:
            name = skill_path.parent.name
            entry = _read_skill_metadata(skill_path, name)
            results.append(entry)
        except Exception:
            logger.exception("Failed to read metadata for %s", skill_path)
    return results


def _read_skill_metadata(skill_path: Path, name: str) -> dict[str, Any]:
    """Read only the frontmatter of a SKILL.md for listing purposes.

    Falls back to the first heading as description if frontmatter is missing.
    """
    try:
        raw = skill_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Cannot read %s: %s", skill_path, exc)
        return {
            "name": name,
            "description": "",
            "category": "unknown",
            "version": None,
        }

    metadata, body = parse_frontmatter(raw)

    description = metadata.get("description", "")
    if not description:
        # Extract first heading or first non-empty line as fallback description
        description = _extract_first_heading(body)

    return {
        "name": metadata.get("name", name),
        "description": description,
        "category": metadata.get("category", "general"),
        "version": metadata.get("version"),
    }


def _extract_first_heading(body: str) -> str:
    """Extract the first markdown heading or meaningful line as a description."""
    for line in body.split("\n"):
        stripped = line.strip()
        if stripped.startswith("#"):
            # Remove leading #'s and whitespace
            return re.sub(r"^#+\s*", "", stripped)
        if stripped and not stripped.startswith("```"):
            # First non-empty, non-code-fence line
            if len(stripped) > 100:
                return stripped[:97] + "..."
            return stripped
    return ""


# ── Tier 2-3: Skill View ────────────────────────────────────────────────────


def skill_view(
    name: str,
    skills_dir: Path,
    file_path: Optional[str] = None,
) -> dict[str, Any]:
    """Tier 2-3: Return full skill content or a linked support file.

    Args:
        name: Skill directory name.
        skills_dir: Root skills directory.
        file_path: Optional relative path to a support file within the skill
                   directory (e.g. "references/api-design.md").

    Returns:
        {
            "success": bool,
            "name": str,
            "content": str | None,
            "metadata": dict,
            "tier": 2 | 3,
            "file": str | None,
            "error": str | None,
        }
    """
    skill_path = get_skill_path(name, skills_dir)
    if skill_path is None:
        return {
            "success": False,
            "name": name,
            "content": None,
            "metadata": {},
            "tier": 3 if file_path else 2,
            "file": file_path,
            "error": f"Skill '{name}' not found",
        }

    # Tier 3: load a support file
    if file_path:
        return _view_support_file(name, skill_path.parent, file_path)

    # Tier 2: load full SKILL.md
    return _view_full_skill(name, skill_path)


def _view_full_skill(name: str, skill_path: Path) -> dict[str, Any]:
    """Load and return the full SKILL.md content with metadata."""
    try:
        raw = skill_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "success": False,
            "name": name,
            "content": None,
            "metadata": {},
            "tier": 2,
            "file": None,
            "error": f"Failed to read SKILL.md: {exc}",
        }

    if len(raw) > _MAX_SKILL_SIZE:
        return {
            "success": False,
            "name": name,
            "content": None,
            "metadata": {},
            "tier": 2,
            "file": None,
            "error": f"SKILL.md exceeds max size ({_MAX_SKILL_SIZE} bytes)",
        }

    metadata, body = parse_frontmatter(raw)

    # List available support files
    support_files = _list_support_files(skill_path.parent)

    return {
        "success": True,
        "name": metadata.get("name", name),
        "content": body,
        "metadata": metadata,
        "tier": 2,
        "file": None,
        "error": None,
        "support_files": support_files,
    }


def _view_support_file(name: str, skill_dir: Path, file_path: str) -> dict[str, Any]:
    """Load a support file from within a skill directory.

    Only allows access to files within the skill directory.
    Valid subdirectories: references, templates, scripts, assets.
    """
    # Normalize and validate the file path
    file_path = file_path.replace("\\", "/").lstrip("/")

    # Prevent path traversal
    if ".." in file_path:
        return {
            "success": False,
            "name": name,
            "content": None,
            "metadata": {},
            "tier": 3,
            "file": file_path,
            "error": "Invalid file path: path traversal not allowed",
        }

    target = (skill_dir / file_path).resolve()

    # Ensure the resolved path is still within the skill directory
    try:
        target.relative_to(skill_dir.resolve())
    except ValueError:
        return {
            "success": False,
            "name": name,
            "content": None,
            "metadata": {},
            "tier": 3,
            "file": file_path,
            "error": "Invalid file path: outside skill directory",
        }

    if not target.is_file():
        return {
            "success": False,
            "name": name,
            "content": None,
            "metadata": {},
            "tier": 3,
            "file": file_path,
            "error": f"Support file not found: {file_path}",
        }

    if target.stat().st_size > _MAX_SKILL_SIZE:
        return {
            "success": False,
            "name": name,
            "content": None,
            "metadata": {},
            "tier": 3,
            "file": file_path,
            "error": f"File exceeds max size ({_MAX_SKILL_SIZE} bytes)",
        }

    try:
        content = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "success": False,
            "name": name,
            "content": None,
            "metadata": {},
            "tier": 3,
            "file": file_path,
            "error": f"Failed to read file: {exc}",
        }

    return {
        "success": True,
        "name": name,
        "content": content,
        "metadata": {},
        "tier": 3,
        "file": file_path,
        "error": None,
    }


def _list_support_files(skill_dir: Path) -> list[str]:
    """List all support files within a skill directory, relative to the skill dir."""
    files: list[str] = []
    valid_subdirs = {"references", "templates", "scripts", "assets"}
    try:
        for child in sorted(skill_dir.iterdir()):
            if child.is_dir() and child.name in valid_subdirs:
                for subfile in sorted(child.rglob("*")):
                    if subfile.is_file() and subfile.name != "SKILL.md":
                        rel = subfile.relative_to(skill_dir).as_posix()
                        files.append(rel)
            elif child.is_file() and child.name != "SKILL.md":
                files.append(child.name)
    except (OSError, PermissionError) as exc:
        logger.warning("Cannot list support files for %s: %s", skill_dir, exc)
    return files
