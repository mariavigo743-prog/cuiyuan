"""文件操作工具 — read_file, write_file, edit_file, glob, grep。

参考 Hermes tools/file_tools.py。
"""

import fnmatch
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from devai.tools.registry import registry, tool_error, tool_ok

logger = logging.getLogger(__name__)

# 最大读取行数
MAX_READ_LINES = 2000
# 最大写入大小 (bytes)
MAX_WRITE_SIZE = 1_000_000  # 1 MB
# grep 最大结果数
MAX_GREP_RESULTS = 500


def read_file(path: str, offset: int = 0, limit: Optional[int] = None) -> str:
    """读取文件，返回带行号的内容。

    Args:
        path: 文件路径 (绝对路径或相对于当前工作目录)。
        offset: 起始行号 (0-indexed，从第几行开始读取)。
        limit: 最大行数限制。默认不超过 MAX_READ_LINES。

    Returns:
        带 "行号\\t内容" 前缀的文本。类似于 cat -n 输出。

    Raises:
        FileNotFoundError: 文件不存在。
        IsADirectoryError: 路径是目录。
        PermissionError: 无读取权限。
    """
    file_path = Path(path).expanduser().resolve()

    if not file_path.exists():
        return f"Error: File not found: {path}"

    if file_path.is_dir():
        return f"Error: Path is a directory: {path}"

    effective_limit = limit if limit is not None else MAX_READ_LINES
    if effective_limit <= 0:
        effective_limit = MAX_READ_LINES

    try:
        lines = file_path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        # 尝试以二进制方式读取并提示
        try:
            raw = file_path.read_bytes()
            return (
                f"Error: File appears to be binary ({len(raw)} bytes). "
                f"Cannot read as UTF-8 text."
            )
        except Exception:
            return f"Error: Cannot read file: {path}"
    except PermissionError:
        return f"Error: Permission denied: {path}"
    except Exception as exc:
        return f"Error: Failed to read file: {path} — {exc}"

    # 状态栏技术 ①（时间模拟）：结果头部附文件修改时间（本地时区），
    # agent 结合状态栏当前时间即可判断"昨天/今天的修改"。
    try:
        from devai.cron.tz import get_local_tz
        from datetime import datetime as _dt
        mtime = _dt.fromtimestamp(file_path.stat().st_mtime, tz=get_local_tz())
        mtime_line = f"[file mtime: {mtime.strftime('%Y-%m-%d %H:%M:%S')}]\n"
    except Exception:
        mtime_line = ""

    total_lines = len(lines)

    # 处理 offset
    if offset < 0:
        offset = max(0, total_lines + offset)  # 负 offset 从末尾算

    if offset >= total_lines:
        return f"File has {total_lines} lines; offset {offset} is out of range."

    selected = lines[offset : offset + effective_limit]
    if not selected:
        return "(empty range)"

    # 格式化行号 (1-indexed)
    max_num_width = len(str(offset + len(selected)))
    numbered = []
    for i, line in enumerate(selected, start=offset + 1):
        numbered.append(f"{i:>{max_num_width}}\t{line}")

    result = "\n".join(numbered)

    # 若截断则附加提示
    if offset + len(selected) < total_lines:
        result += f"\n\n... (truncated at {offset + len(selected)} of {total_lines} lines)"

    return mtime_line + result


def write_file(path: str, content: str) -> dict:
    """创建或覆写文件。

    Args:
        path: 目标文件路径。
        content: 要写入的内容。

    Returns:
        {"success": bool, "path": str, "error": str (仅在失败时)}。
    """
    file_path = Path(path).expanduser().resolve()

    # 安全检查：不允许写入目录
    if file_path.exists() and file_path.is_dir():
        return tool_error(f"Cannot write: {path} is a directory")

    # 大小检查
    content_bytes = content.encode("utf-8")
    if len(content_bytes) > MAX_WRITE_SIZE:
        return tool_error(
            f"Content too large: {len(content_bytes)} bytes (max {MAX_WRITE_SIZE})"
        )

    # 写后 lint：.py 文件语法错误阻止写入（坏文件比不写好，Hermes LSP 借鉴）
    try:
        from devai.tools.lint import check_python_source

        lint_errors = check_python_source(path, content)
        if lint_errors:
            return tool_error(
                "写入被语法检查拦截:\n" + "\n".join(lint_errors) + "\n请修正后重试"
            )
    except Exception:
        logger.debug("写前 lint 失败（不阻塞写入）", exc_info=True)

    try:
        # 确保父目录存在
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
        logger.info("Wrote %d bytes to %s", len(content_bytes), file_path)
        return tool_ok(path=str(file_path), size=len(content_bytes))
    except PermissionError:
        return tool_error(f"Permission denied: {path}")
    except OSError as exc:
        return tool_error(f"Failed to write file: {path} — {exc}")
    except Exception as exc:
        return tool_error(f"Unexpected error writing file: {path} — {exc}")


def edit_file(path: str, old_string: str, new_string: str) -> dict:
    """精确字符串替换 —— 在文件中查找并替换 old_string 为 new_string。

    old_string 必须在文件中恰好出现一次，否则拒绝操作。

    Args:
        path: 文件路径。
        old_string: 要替换的精确字符串。
        new_string: 替换后的字符串。

    Returns:
        {"success": bool, "path": str, "replacements": int, "error": str (仅在失败时)}。
    """
    file_path = Path(path).expanduser().resolve()

    if not file_path.exists():
        return tool_error(f"File not found: {path}")

    if file_path.is_dir():
        return tool_error(f"Path is a directory: {path}")

    try:
        original = file_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return tool_error(f"File appears to be binary: {path}")
    except PermissionError:
        return tool_error(f"Permission denied: {path}")
    except Exception as exc:
        return tool_error(f"Failed to read file: {path} — {exc}")

    if old_string == new_string:
        return tool_ok(path=str(file_path), replacements=0, message="old_string equals new_string, nothing to do")

    count = original.count(old_string)
    if count == 0:
        return tool_error(
            f"old_string not found in {path}. "
            f"Ensure the string matches exactly (including whitespace)."
        )

    if count > 1:
        return tool_error(
            f"old_string is not unique in {path} — found {count} occurrences. "
            f"The string must match exactly once. Provide more surrounding context "
            f"to make the match unique."
        )

    modified = original.replace(old_string, new_string, 1)

    # 写后 lint：编辑后 .py 若语法错误则阻止落盘（Hermes LSP 借鉴）
    try:
        from devai.tools.lint import check_python_source

        lint_errors = check_python_source(path, modified)
        if lint_errors:
            return tool_error(
                "编辑被语法检查拦截:\n" + "\n".join(lint_errors) + "\n请修正后重试"
            )
    except Exception:
        logger.debug("编辑前 lint 失败（不阻塞写入）", exc_info=True)

    try:
        file_path.write_text(modified, encoding="utf-8")
        logger.info(
            "Edit file %s: replaced %d occurrence(s)", file_path, 1
        )
        return tool_ok(path=str(file_path), replacements=1)
    except PermissionError:
        return tool_error(f"Permission denied writing: {path}")
    except Exception as exc:
        return tool_error(f"Failed to write edited content: {path} — {exc}")


def glob_pattern(pattern: str, path: Optional[str] = None) -> list:
    """快速文件模式匹配，支持 ** 递归通配。

    Args:
        pattern: Glob 模式 (例如 "**/*.py", "src/**/*.ts")。
        path: 搜索起始目录。若为 None，使用当前工作目录。

    Returns:
        匹配的文件路径列表 (按修改时间排序)。
    """
    base = Path(path).expanduser().resolve() if path else Path.cwd()

    if not base.exists():
        return [f"Error: Directory not found: {base}"]
    if not base.is_dir():
        return [f"Error: Not a directory: {base}"]

    try:
        matches = sorted(
            base.glob(pattern),
            key=lambda p: p.stat().st_mtime if p.is_file() else 0.0,
            reverse=True,
        )
    except Exception as exc:
        return [f"Error: Glob failed: {exc}"]

    # 仅返回文件，跳过目录
    result = [str(m) for m in matches if m.is_file()]
    return result


def grep_content(
    pattern: str,
    path: Optional[str] = None,
    glob: Optional[str] = None,
    output_mode: str = "content",
    head_limit: int = 250,
    include: Optional[str] = None,
    exclude: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """使用正则表达式搜索文件内容。

    Args:
        pattern: 正则表达式模式。
        path: 搜索目录或文件路径。若为 None，使用当前工作目录。
        glob: 可选的 glob 过滤 (例如 "*.py")。
        output_mode: "content" (匹配行), "files_with_matches" (仅文件路径), "count" (计数)。
        head_limit: 最大结果数。
        include: 文件名 glob 包含过滤。
        exclude: 文件名 glob 排除过滤。

    Returns:
        匹配结果列表，每项为 {"file": str, "line": int, "content": str} 或
        仅包含 {"file": str} (files_with_matches 模式) 等。
    """
    base = Path(path).expanduser().resolve() if path else Path.cwd()
    head_limit = min(head_limit, MAX_GREP_RESULTS)

    # 编译模式
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return [{"error": f"Invalid regex pattern: {exc}"}]

    # 收集要搜索的文件
    if base.is_file():
        files: List[Path] = [base]
    elif base.is_dir():
        if glob:
            files = sorted(
                p for p in base.rglob(glob) if p.is_file()
            )
        else:
            files = sorted(
                p for p in base.rglob("*") if p.is_file() and not _is_hidden(p)
            )
    else:
        return [{"error": f"Path not found: {base}"}]

    # 应用 include/exclude 过滤
    if include:
        inc_re = fnmatch.translate(include)
        files = [f for f in files if re.match(inc_re, f.name)]
    if exclude:
        exc_re = fnmatch.translate(exclude)
        files = [f for f in files if not re.match(exc_re, f.name)]

    # 跳过大文件 (> 1MB)
    MAX_FILE_SIZE = 1_048_576
    files = [f for f in files if f.stat().st_size <= MAX_FILE_SIZE]

    # 跳过二进制/二进制模式文件
    BINARY_EXTS = frozenset({
        ".pyc", ".pyo", ".so", ".dll", ".exe", ".bin", ".zip", ".tar",
        ".gz", ".bz2", ".xz", ".7z", ".rar", ".png", ".jpg", ".jpeg",
        ".gif", ".bmp", ".ico", ".mp3", ".mp4", ".avi", ".mov", ".mkv",
        ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
        ".ttf", ".otf", ".woff", ".woff2", ".eot",
        ".o", ".a", ".lib", ".obj",
    })
    files = [f for f in files if f.suffix.lower() not in BINARY_EXTS]

    results: List[Dict[str, Any]] = []
    file_counts: Dict[str, int] = {}

    for f in files:
        if len(results) >= head_limit:
            break

        try:
            text = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, PermissionError, OSError):
            continue

        rel_path = str(f.resolve())

        if output_mode == "count":
            matches = len(regex.findall(text))
            if matches > 0:
                file_counts[rel_path] = matches
            continue

        for line_num, line in enumerate(text.splitlines(), start=1):
            if len(results) >= head_limit:
                break

            if regex.search(line):
                if output_mode == "files_with_matches":
                    if rel_path not in file_counts:
                        file_counts[rel_path] = 1
                        results.append({"file": rel_path})
                    # 不再继续读此文件的其他行
                    break
                else:
                    # content 模式
                    # 截断长行
                    display_line = line if len(line) <= 500 else line[:497] + "..."
                    results.append({
                        "file": rel_path,
                        "line": line_num,
                        "content": display_line,
                    })

    if output_mode == "count":
        results = [
            {"file": f, "matches": c}
            for f, c in sorted(file_counts.items(), key=lambda x: -x[1])
        ]

    # 截断
    if len(results) > head_limit:
        results = results[:head_limit]

    return results


def _is_hidden(path: Path) -> bool:
    """检查路径的任何部分是否以 . 开头 (hidden)。"""
    for part in path.parts:
        if part.startswith(".") and part not in (".", ".."):
            return True
    return False


# ---------------------------------------------------------------------------
# 注册所有工具
# ---------------------------------------------------------------------------

registry.register(
    "read_file",
    "file",
    {
        "name": "read_file",
        "description": (
            "读取文件内容并返回带行号的文本。支持偏移和限制行数。"
            "类似于 cat -n 的输出格式。\n"
            "边界：只读取文本文件；二进制/图片/超大文件会失败或截断。"
            "每次最多读 2000 行——超大文件请用 offset 分段读，"
            "不要指望一次读完。返回带行号，后续 edit_file 可用行号定位。\n"
            "示例：path='src/main.py'（相对当前工作目录）返回 1-2000 行；"
            "path='C:/proj/x.txt', offset=50, limit=100 读第 51-150 行。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径（绝对路径或相对当前工作目录的路径）",
                    "examples": ["src/main.py", "C:/Users/me/proj/config.yaml", "./tests/test_a.py"],
                },
                "offset": {
                    "type": "integer",
                    "description": "起始行号 (0-indexed), 默认 0",
                    "default": 0,
                    "examples": [0, 50],
                },
                "limit": {
                    "type": "integer",
                    "description": "最大读取行数, 默认 2000",
                    "examples": [100, 2000],
                },
            },
            "required": ["path"],
        },
    },
    read_file,
    description="读取文件内容，返回带行号的文本",
)

registry.register(
    "write_file",
    "file",
    {
        "name": "write_file",
        "description": (
            "创建新文件或覆盖已有文件。自动创建父目录。"
            f"最大写入大小: {MAX_WRITE_SIZE:,} 字节。\n"
            "边界：会完整覆盖已有文件（不追加、不合并）——"
            "若要小改请用 edit_file，不要重写整个文件。"
            "相对路径基于当前工作目录。写 .py 文件会做语法检查，"
            "有语法错误会被拒绝（返回错误信息）。\n"
            "示例：path='scripts/gen.py', content='print(1)' 新建文件；"
            "path='README.md', content='# 标题' 覆盖已有。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "目标文件路径",
                    "examples": ["scripts/gen.py", "README.md", "src/utils/helper.py"],
                },
                "content": {
                    "type": "string",
                    "description": "要写入的内容（完整文件内容，会覆盖）",
                    "examples": ["print('hello')", "# 标题\\n正文内容"],
                },
            },
            "required": ["path", "content"],
        },
    },
    write_file,
    description="创建或覆写文件",
)

registry.register(
    "edit_file",
    "file",
    {
        "name": "edit_file",
        "description": (
            "在文件中执行精确字符串替换。"
            "old_string 必须在文件中恰好出现一次，否则操作被拒绝。"
            "需要提供足够多的前后文以确保唯一匹配。\n"
            "边界：old_string 必须与文件内容**逐字符精确匹配**"
            "（含空格/引号/大小写）——若文件里有中文弯引号等，"
            "必须原样复制，不要臆造。匹配不到或不唯一会返回错误，"
            "此时应先用 read_file 读实际内容再改。只改一处，"
            "多处修改请多次调用。\n"
            "示例：old_string='def foo():' new_string='def bar():'；"
            "或带上下文 old_string='\\n    # 旧逻辑\\n    do_x()' "
            "new_string='\\n    # 新逻辑\\n    do_y()'。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "要编辑的文件路径",
                    "examples": ["src/main.py", "README.md"],
                },
                "old_string": {
                    "type": "string",
                    "description": "要被替换的精确字符串 (必须在文件中唯一，逐字符匹配含空格引号)",
                    "examples": ["def foo():", "print('old')"],
                },
                "new_string": {
                    "type": "string",
                    "description": "替换后的新字符串",
                    "examples": ["def bar():", "print('new')"],
                },
            },
            "required": ["path", "old_string", "new_string"],
        },
    },
    edit_file,
    description="在文件中执行精确字符串替换",
)

registry.register(
    "glob",
    "file",
    {
        "name": "glob",
        "description": (
            "使用 glob 模式快速匹配文件。支持 ** 递归通配。"
            "结果按修改时间降序排列。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Glob 模式 (例如 '**/*.py', 'src/**/*.ts')",
                },
                "path": {
                    "type": "string",
                    "description": "搜索起始目录, 默认当前工作目录",
                },
            },
            "required": ["pattern"],
        },
    },
    glob_pattern,
    description="按 glob 模式查找文件",
)

registry.register(
    "grep",
    "file",
    {
        "name": "grep",
        "description": (
            "使用正则表达式在文件中搜索内容。"
            "支持输出模式: content (匹配行), files_with_matches (仅文件路径), count (计数)。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "正则表达式搜索模式",
                },
                "path": {
                    "type": "string",
                    "description": "搜索目录或文件, 默认当前工作目录",
                },
                "glob": {
                    "type": "string",
                    "description": "可选的 glob 过滤器 (例如 '*.py')",
                },
                "output_mode": {
                    "type": "string",
                    "enum": ["content", "files_with_matches", "count"],
                    "description": "输出模式: content / files_with_matches / count",
                },
                "head_limit": {
                    "type": "integer",
                    "description": "最大结果数, 默认 250",
                },
                "include": {
                    "type": "string",
                    "description": "文件名包含过滤 (glob 模式)",
                },
                "exclude": {
                    "type": "string",
                    "description": "文件名排除过滤 (glob 模式)",
                },
            },
            "required": ["pattern"],
        },
    },
    grep_content,
    description="在文件中搜索正则表达式匹配",
)
