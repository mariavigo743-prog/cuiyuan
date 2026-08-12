"""技能管理 — CRUD 操作。

参考 Hermes tools/skill_manager_tool.py 的六操作模型。
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────────

# Valid skill name: lowercase-hyphen, max 64 chars, must start/end with alphanumeric
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")

# Valid support-file subdirectories
VALID_SUBDIRS = {"references", "templates", "scripts", "assets"}

# Filenames that look suspicious (path traversal, system files, etc.)
_INVALID_FILENAME_RE = re.compile(r"([/\\]|\.\.|^\.|^CON$|^PRN$|^AUX$|^NUL$)", re.IGNORECASE)

# Required frontmatter keys for a valid skill
_REQUIRED_FM_KEYS = frozenset({"name", "description"})


# ── Helpers ────────────────────────────────────────────────────────────────────


def _validate_name(name: str) -> Optional[str]:
    """Validate a skill name. Returns error message or None if valid."""
    if not name:
        return "Skill name is required"
    if not SKILL_NAME_RE.match(name):
        return (
            "Invalid skill name. Must be lowercase letters, digits, and hyphens, "
            "3-64 characters, start and end with alphanumeric."
        )
    return None


def _validate_filename(filename: str) -> Optional[str]:
    """Validate a support filename. Returns error message or None if valid."""
    if not filename:
        return "Filename is required"
    if _INVALID_FILENAME_RE.search(filename):
        return f"Invalid filename: {filename}"
    if len(filename) > 255:
        return "Filename too long (max 255 characters)"
    return None


def _ensure_skill_md(name: str, skills_dir: Path) -> Optional[Path]:
    """Return the path to a skill's SKILL.md, or None if it doesn't exist."""
    err = _validate_name(name)
    if err:
        return None
    path = skills_dir / name / "SKILL.md"
    return path if path.is_file() else None


def _now_iso() -> str:
    """Return current UTC timestamp as ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _make_backup_path(original: Path) -> Path:
    """Generate a backup path with a timestamp."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    return original.parent / f".{original.name}.{ts}.bak"


# ── Frontmatter helpers ───────────────────────────────────────────────────────


def _build_frontmatter_block(name: str, category: str, description: str, version: str = "1.0.0") -> str:
    """Build a YAML frontmatter block for a new skill."""
    return (
        f"---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        f"category: {category}\n"
        f"version: {version}\n"
        f"created: {_now_iso()}\n"
        f"---\n"
    )


def _parse_frontmatter_simple(content: str) -> dict[str, Any]:
    """Lightweight frontmatter parse — just extract key: value metadata.

    Returns at minimum the raw keys found; used for validation only.
    """
    from devai.skills.index import parse_frontmatter as _pf
    meta, _ = _pf(content)
    return meta


# ── 1. Create ─────────────────────────────────────────────────────────────────


def create_skill(
    name: str,
    category: str,
    content: str,
    skills_dir: Path,
    *,
    agent_created: bool = False,
) -> dict[str, Any]:
    """Create a new skill.

    Args:
        name: Skill directory name (lowercase-hyphen).
        category: Skill category (e.g. "coding", "writing").
        content: Full SKILL.md content (including frontmatter), or just the body.
        skills_dir: Root skills directory.
        agent_created: If True, marks the skill as agent-created in metadata.

    Returns:
        {"success": bool, "path": str, "error": str | None}
    """
    # Validate name
    err = _validate_name(name)
    if err:
        return {"success": False, "path": None, "error": err}

    skill_dir = skills_dir / name
    skill_path = skill_dir / "SKILL.md"

    # Check for existing skill
    if skill_path.exists():
        return {
            "success": False,
            "path": str(skill_path),
            "error": f"Skill '{name}' already exists",
        }

    # Parse existing frontmatter from content, or inject one
    raw = content.strip()
    if not raw.startswith("---"):
        # Content has no frontmatter — inject one using name + first paragraph as description
        desc = _extract_description(raw)
        fm = _build_frontmatter_block(name, category, desc)
        if agent_created:
            fm = fm.rstrip() + f"\nagent_created: true\n---\n"
        full_content = fm + "\n" + raw + "\n"
    else:
        # Content has frontmatter — validate required keys
        meta, body = _pf_with_body(raw)
        if "name" not in meta:
            # Inject name into existing frontmatter
            raw = _inject_fm_key(raw, "name", name)
            meta["name"] = name
        if agent_created:
            raw = _inject_fm_key(raw, "agent_created", "true")
        full_content = raw.rstrip() + "\n"

    # ── 验证门槛（书 8.3 候选→验证→发布）──
    # 新技能作为"候选"先过质量验证：frontmatter 完整、description 非空、
    # 有可执行的 Instructions。不合格拒绝写入（防止垃圾技能进能力库）。
    verify_err = _validate_skill_content(full_content)
    if verify_err:
        return {"success": False, "path": None, "error": f"技能验证未通过: {verify_err}"}

    # Create directory and write the file
    try:
        skill_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        return {
            "success": False,
            "path": str(skill_path),
            "error": f"Skill directory already exists: {skill_dir}",
        }
    except OSError as exc:
        logger.exception("Failed to create skill directory %s", skill_dir)
        return {
            "success": False,
            "path": str(skill_path),
            "error": f"Failed to create directory: {exc}",
        }

    try:
        skill_path.write_text(full_content, encoding="utf-8")
    except OSError as exc:
        # Clean up the directory on write failure
        try:
            shutil.rmtree(skill_dir)
        except OSError:
            pass
        return {
            "success": False,
            "path": str(skill_path),
            "error": f"Failed to write SKILL.md: {exc}",
        }

    logger.info("Created skill '%s' at %s (agent_created=%s)", name, skill_path, agent_created)
    return {"success": True, "path": str(skill_path), "error": None}


def _pf_with_body(content: str) -> tuple[dict[str, Any], str]:
    """Parse frontmatter and return (metadata, body)."""
    from devai.skills.index import parse_frontmatter as _pf
    return _pf(content)


# ── 2. Edit ───────────────────────────────────────────────────────────────────


def edit_skill(name: str, content: str, skills_dir: Path) -> dict[str, Any]:
    """Full SKILL.md rewrite with backup.

    Creates a timestamped backup before overwriting.

    Args:
        name: Skill directory name.
        content: New full SKILL.md content.
        skills_dir: Root skills directory.

    Returns:
        {"success": bool, "path": str, "backup_path": str | None, "error": str | None}
    """
    skill_path = _ensure_skill_md(name, skills_dir)
    if skill_path is None:
        return {
            "success": False,
            "path": None,
            "backup_path": None,
            "error": f"Skill '{name}' not found",
        }

    if not content.strip():
        return {
            "success": False,
            "path": str(skill_path),
            "backup_path": None,
            "error": "Content cannot be empty",
        }

    # Create backup
    backup_path = _make_backup_path(skill_path)
    try:
        shutil.copy2(skill_path, backup_path)
    except OSError as exc:
        logger.warning("Failed to create backup for %s: %s", skill_path, exc)
        # Continue without backup — not fatal

    # Write new content
    try:
        # Atomic write: write to temp file then rename
        fd, tmp_path = tempfile.mkstemp(
            dir=str(skill_path.parent),
            prefix=".edit_",
            suffix=".md",
            text=True,
        )
        try:
            with open(fd, "w", encoding="utf-8") as f:
                f.write(content.strip() + "\n")
            Path(tmp_path).replace(skill_path)
        except Exception:
            # Clean up temp file on failure
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except OSError as exc:
        logger.exception("Failed to edit skill '%s'", name)
        return {
            "success": False,
            "path": str(skill_path),
            "backup_path": str(backup_path) if backup_path.exists() else None,
            "error": f"Failed to write SKILL.md: {exc}",
        }

    logger.info("Edited skill '%s' (backup: %s)", name, backup_path)
    return {
        "success": True,
        "path": str(skill_path),
        "backup_path": str(backup_path) if backup_path.exists() else None,
        "error": None,
    }


# ── 3. Patch ──────────────────────────────────────────────────────────────────


def patch_skill(name: str, old_text: str, new_text: str, skills_dir: Path) -> dict[str, Any]:
    """Targeted find-and-replace within a SKILL.md.

    Uses exact match first, then falls back to fuzzy (whitespace-normalized) matching.

    Args:
        name: Skill directory name.
        old_text: Text to find.
        new_text: Replacement text.
        skills_dir: Root skills directory.

    Returns:
        {"success": bool, "path": str, "old_text": str, "new_text": str, "error": str | None}
    """
    skill_path = _ensure_skill_md(name, skills_dir)
    if skill_path is None:
        return {
            "success": False,
            "path": None,
            "old_text": old_text,
            "new_text": new_text,
            "error": f"Skill '{name}' not found",
        }

    if not old_text:
        return {
            "success": False,
            "path": str(skill_path),
            "old_text": old_text,
            "new_text": new_text,
            "error": "old_text cannot be empty",
        }

    try:
        original = skill_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "success": False,
            "path": str(skill_path),
            "old_text": old_text,
            "new_text": new_text,
            "error": f"Failed to read SKILL.md: {exc}",
        }

    # Try exact match first
    if old_text in original:
        updated = original.replace(old_text, new_text, 1)
    else:
        # Fuzzy match: normalize whitespace
        updated = _fuzzy_replace(original, old_text, new_text)
        if updated is None:
            return {
                "success": False,
                "path": str(skill_path),
                "old_text": old_text,
                "new_text": new_text,
                "error": (
                    "Text not found in SKILL.md (tried exact and fuzzy/whitespace-normalized matching). "
                    "Check that old_text exactly matches a section of the file."
                ),
            }

    # Create backup
    backup_path = _make_backup_path(skill_path)
    try:
        shutil.copy2(skill_path, backup_path)
    except OSError as exc:
        logger.warning("Failed to create backup for patch of %s: %s", skill_path, exc)

    # Write updated content
    try:
        fd, tmp_path = tempfile.mkstemp(
            dir=str(skill_path.parent),
            prefix=".patch_",
            suffix=".md",
            text=True,
        )
        try:
            with open(fd, "w", encoding="utf-8") as f:
                f.write(updated)
            Path(tmp_path).replace(skill_path)
        except Exception:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except OSError as exc:
        logger.exception("Failed to patch skill '%s'", name)
        return {
            "success": False,
            "path": str(skill_path),
            "old_text": old_text,
            "new_text": new_text,
            "error": f"Failed to write SKILL.md: {exc}",
        }

    logger.info("Patched skill '%s'", name)
    return {
        "success": True,
        "path": str(skill_path),
        "old_text": old_text,
        "new_text": new_text,
        "error": None,
    }


def _fuzzy_replace(text: str, old: str, new: str) -> Optional[str]:
    """Attempt whitespace-normalized fuzzy match and replace.

    Normalizes runs of whitespace to single spaces in both the search pattern
    and the text, then performs replacement on the original text at the matched
    position.
    """
    import re as _re

    # Normalize old_text to a regex pattern with flexible whitespace
    pattern_parts = []
    for word in old.split():
        pattern_parts.append(_re.escape(word))
    if not pattern_parts:
        return None
    pattern = r"\s+".join(pattern_parts)
    match = _re.search(pattern, text, _re.DOTALL)
    if match:
        return text[: match.start()] + new + text[match.end() :]
    return None


# ── 4. Delete (Archive) ───────────────────────────────────────────────────────


def delete_skill(
    name: str,
    skills_dir: Path,
    *,
    absorbed_into: Optional[str] = None,
) -> dict[str, Any]:
    """Archive a skill (never hard-delete).

    Moves the skill directory into .archive/ with a timestamp.

    Args:
        name: Skill directory name.
        skills_dir: Root skills directory.
        absorbed_into: If this skill was merged into another, note the target name.

    Returns:
        {"success": bool, "archived_path": str | None, "error": str | None}
    """
    err = _validate_name(name)
    if err:
        return {"success": False, "archived_path": None, "error": err}

    skill_dir = skills_dir / name
    if not skill_dir.is_dir():
        return {
            "success": False,
            "archived_path": None,
            "error": f"Skill '{name}' not found",
        }

    skill_path = skill_dir / "SKILL.md"
    if not skill_path.is_file():
        return {
            "success": False,
            "archived_path": None,
            "error": f"Skill '{name}' has no SKILL.md",
        }

    # Prepare archive directory
    archive_dir = skills_dir / ".archive"
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {
            "success": False,
            "archived_path": None,
            "error": f"Failed to create archive directory: {exc}",
        }

    # Generate timestamped archive name
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    archived_name = f"{name}.{ts}"
    archived_path = archive_dir / archived_name

    # Add absorbed_into marker if applicable
    if absorbed_into:
        try:
            marker = skill_dir / ".absorbed_into"
            marker.write_text(f"absorbed_into: {absorbed_into}\ntimestamp: {_now_iso()}\n", encoding="utf-8")
        except OSError:
            pass  # Best effort marker

    # Move to archive
    try:
        shutil.move(str(skill_dir), str(archived_path))
    except OSError as exc:
        logger.exception("Failed to archive skill '%s'", name)
        return {
            "success": False,
            "archived_path": None,
            "error": f"Failed to archive skill: {exc}",
        }

    logger.info("Archived skill '%s' → %s (absorbed_into=%s)", name, archived_path, absorbed_into)
    return {"success": True, "archived_path": str(archived_path), "error": None}


# ── 5. Write Support File ─────────────────────────────────────────────────────


def write_skill_file(
    name: str,
    subdir: str,
    filename: str,
    content: str,
    skills_dir: Path,
) -> dict[str, Any]:
    """Add or overwrite a support file within a skill.

    Args:
        name: Skill directory name.
        subdir: Subdirectory within the skill (references, templates, scripts, assets).
        filename: Name of the file to write.
        content: File content.
        skills_dir: Root skills directory.

    Returns:
        {"success": bool, "path": str | None, "error": str | None}
    """
    # Validate name
    err = _validate_name(name)
    if err:
        return {"success": False, "path": None, "error": err}

    # Validate subdir
    if subdir not in VALID_SUBDIRS:
        return {
            "success": False,
            "path": None,
            "error": f"Invalid subdir '{subdir}'. Must be one of: {', '.join(sorted(VALID_SUBDIRS))}",
        }

    # Validate filename
    err = _validate_filename(filename)
    if err:
        return {"success": False, "path": None, "error": err}

    # Check skill exists
    skill_dir = skills_dir / name
    skill_path = skill_dir / "SKILL.md"
    if not skill_path.is_file():
        return {
            "success": False,
            "path": None,
            "error": f"Skill '{name}' not found",
        }

    # Build target path
    target_dir = skill_dir / subdir
    target_file = (target_dir / filename).resolve()

    # Security: ensure target is within the skill directory
    try:
        target_file.relative_to(skill_dir.resolve())
    except ValueError:
        return {
            "success": False,
            "path": None,
            "error": "Invalid filename: path traversal not allowed",
        }

    # Create subdirectory if needed
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {
            "success": False,
            "path": None,
            "error": f"Failed to create directory {subdir}: {exc}",
        }

    # Write file
    try:
        target_file.write_text(content, encoding="utf-8")
    except (OSError, UnicodeEncodeError) as exc:
        return {
            "success": False,
            "path": str(target_file),
            "error": f"Failed to write file: {exc}",
        }

    logger.info("Wrote support file %s/%s/%s", name, subdir, filename)
    return {"success": True, "path": str(target_file), "error": None}


# ── 6. Remove Support File ───────────────────────────────────────────────────


def remove_skill_file(
    name: str,
    subdir: str,
    filename: str,
    skills_dir: Path,
) -> dict[str, Any]:
    """Remove a support file from a skill, cleaning up empty parent directories.

    Args:
        name: Skill directory name.
        subdir: Subdirectory within the skill.
        filename: Name of the file to remove.
        skills_dir: Root skills directory.

    Returns:
        {"success": bool, "removed_path": str | None, "error": str | None}
    """
    # Validate name
    err = _validate_name(name)
    if err:
        return {"success": False, "removed_path": None, "error": err}

    # Validate subdir
    if subdir not in VALID_SUBDIRS:
        return {
            "success": False,
            "removed_path": None,
            "error": f"Invalid subdir '{subdir}'. Must be one of: {', '.join(sorted(VALID_SUBDIRS))}",
        }

    # Validate filename
    err = _validate_filename(filename)
    if err:
        return {"success": False, "removed_path": None, "error": err}

    # Check skill exists
    skill_dir = skills_dir / name
    skill_path = skill_dir / "SKILL.md"
    if not skill_path.is_file():
        return {
            "success": False,
            "removed_path": None,
            "error": f"Skill '{name}' not found",
        }

    # Build target path
    target_dir = skill_dir / subdir
    target_file = (target_dir / filename).resolve()

    # Security: ensure target is within the skill directory
    try:
        target_file.relative_to(skill_dir.resolve())
    except ValueError:
        return {
            "success": False,
            "removed_path": None,
            "error": "Invalid filename: path traversal not allowed",
        }

    if not target_file.is_file():
        return {
            "success": False,
            "removed_path": str(target_file),
            "error": f"Support file not found: {subdir}/{filename}",
        }

    # Remove the file
    removed_path = str(target_file)
    try:
        target_file.unlink()
    except OSError as exc:
        return {
            "success": False,
            "removed_path": removed_path,
            "error": f"Failed to remove file: {exc}",
        }

    # Clean up empty parent directories (only within the skill's subdir)
    _cleanup_empty_dirs(target_dir, stop_at=skill_dir)

    logger.info("Removed support file %s/%s/%s", name, subdir, filename)
    return {"success": True, "removed_path": removed_path, "error": None}


def _cleanup_empty_dirs(start: Path, stop_at: Path) -> None:
    """Remove empty directories starting from start, stopping before stop_at.

    Only removes directories that are empty (no files or subdirs).
    """
    current = start
    while current != stop_at and current.parent != current:
        try:
            if current.is_dir() and not any(current.iterdir()):
                current.rmdir()
                current = current.parent
            else:
                break
        except OSError:
            break


# ── Utility helpers ───────────────────────────────────────────────────────────


def _validate_skill_content(content: str) -> Optional[str]:
    """技能验证门槛（书 8.3 候选验证）：frontmatter 完整 + description 非空 + 有 Instructions。

    Returns:
        None 表示通过；否则返回错误原因。
    """
    if not content or not content.strip():
        return "内容为空"
    if not content.lstrip().startswith("---"):
        return "缺少 YAML frontmatter（--- 开头）"
    try:
        meta, body = _pf_with_body(content)
    except Exception as exc:
        return f"frontmatter 解析失败: {exc}"
    if not isinstance(meta, dict):
        return "frontmatter 不是有效 YAML 对象"
    if not str(meta.get("name") or "").strip():
        return "缺少 name（技能名）"
    if not str(meta.get("description") or "").strip():
        return "缺少 description（否则模型不知道何时用）"
    # 正文需有至少一条非空内容行（中文短句也有效，按行数而非字符数）。
    # 不强制 Instructions 段（合法技能可能用其他格式）——门槛只拦明显垃圾。
    content_lines = [ln for ln in (body or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not content_lines:
        return "正文无可执行内容（只有标题）"
    return None


def _extract_description(content: str, max_len: int = 200) -> str:
    """Extract a description from markdown body text.

    Uses the first meaningful non-heading, non-code-fence line.
    """
    in_fence = False
    for line in content.split("\n"):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if stripped.startswith("#"):
            continue
        if stripped.startswith("---"):
            continue
        if stripped:
            if len(stripped) > max_len:
                return stripped[: max_len - 3] + "..."
            return stripped
    return ""


def _inject_fm_key(content: str, key: str, value: str) -> str:
    """Inject a key: value pair into the YAML frontmatter block.

    Inserts just before the closing `---`.
    """
    lines = content.split("\n")
    closing_idx = None
    in_fm = False
    for i, line in enumerate(lines):
        if line.strip() == "---":
            if not in_fm:
                in_fm = True
            else:
                closing_idx = i
                break

    if closing_idx is not None:
        # Insert before the closing ---
        insertion_line = f"{key}: {value}"
        lines.insert(closing_idx, insertion_line)

    return "\n".join(lines)
