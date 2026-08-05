"""终端执行工具 — execute_bash 命令执行。

参考 Hermes tools/terminal_tool.py。
"""

import asyncio
import logging
import os
import platform
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional

from devai.tools.registry import registry, tool_error, tool_ok

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_MS = 120_000   # 2 分钟
MAX_TIMEOUT_MS = 600_000       # 10 分钟
MAX_STDOUT_BYTES = 100_000     # 100 KB
MAX_STDERR_BYTES = 10_000      # 10 KB

# 危险命令关键词警告 — 不阻止，但记录警告日志
DANGEROUS_PATTERNS = [
    "rm -rf /",
    "rm -rf /*",
    "rm -rf ~",
    "dd if=",
    ":(){ :|:& };:",   # fork bomb
    "> /dev/sda",
    "mkfs.",
    "chmod 777 /",
]


def _truncate_output(data: str, max_bytes: int) -> str:
    """截断输出到指定字节数，保留末尾摘要。"""
    encoded = data.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return data

    # 保留前 max_bytes 字节
    truncated = encoded[:max_bytes]
    try:
        text = truncated.decode("utf-8", errors="replace")
    except Exception:
        text = truncated.decode("latin-1", errors="replace")

    removed = len(encoded) - max_bytes
    return (
        f"{text}\n\n... [truncated {removed:,} bytes of output; "
        f"total output was {len(encoded):,} bytes]"
    )


def _detect_dangerous(command: str) -> Optional[str]:
    """检测潜在危险命令，返回警告或 None。"""
    # 去除空白后检查
    stripped = command.strip()
    for pattern in DANGEROUS_PATTERNS:
        if pattern in stripped:
            return f"Command matches dangerous pattern: {pattern!r}"
    return None


def _find_shell() -> str:
    """确定当前平台可用的 shell 可执行文件路径。"""
    if platform.system() == "Windows":
        # 尝试找到 bash 或 sh
        for name in ("bash", "sh"):
            if shutil.which(name):
                # 使用命令名而非完整路径，避免空格路径导致子进程报错
                return name
        # 尝试 Git 的默认安装位置
        for git_path in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files (x86)\Git\bin\bash.exe",
            r"C:\Git\bin\bash.exe",
        ):
            if os.path.isfile(git_path):
                return git_path
        # 最后回退: cmd.exe (存在空格路径问题的风险较低)
        return os.environ.get("COMSPEC", "cmd.exe")
    else:
        return "/bin/sh"


async def execute_bash(
    command: str,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    description: str = "",
    workdir: Optional[str] = None,
    env: Optional[dict] = None,
) -> dict:
    """执行 shell 命令并返回结果。

    在 Windows 上使用 Git Bash (sh)，在其他平台使用 /bin/sh。
    支持超时控制和输出截断。

    Args:
        command: 要执行的 shell 命令。
        timeout_ms: 超时时间 (毫秒)。最大 600_000 (10 分钟)。
        description: 命令用途说明 (用于日志和审计)。
        workdir: 工作目录。若为 None，使用当前目录。
        env: 额外的环境变量。与当前进程环境合并。

    Returns:
        {
            "success": bool,
            "stdout": str,
            "stderr": str,
            "exit_code": int,
            "duration_ms": int,
            "error": str (仅在失败时),
        }
    """
    # 参数校验
    timeout_ms = max(1, min(timeout_ms, MAX_TIMEOUT_MS))

    # 检测危险命令
    warning = _detect_dangerous(command)
    if warning:
        logger.warning("Dangerous command detected: %s — %s", warning, command)

    # 确定工作目录
    cwd = Path(workdir).expanduser().resolve() if workdir else Path.cwd()
    if not cwd.exists():
        return tool_error(f"Working directory does not exist: {cwd}")
    if not cwd.is_dir():
        return tool_error(f"Working directory is not a directory: {cwd}")

    # 构建环境变量
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    # 确定 shell (仅用于日志/诊断 — Windows 上不传递 explicit executable)
    shell = _find_shell()
    is_windows = platform.system() == "Windows"

    logger.info(
        "Executing: %s (timeout=%dms, cwd=%s, desc=%r)",
        command[:120],
        timeout_ms,
        cwd,
        description[:80] if description else "-",
    )

    start_time = time.monotonic()

    try:
        # 在子进程中启动命令
        # Windows: 不传递 executable (让系统使用默认 shell)，避免路径空格问题
        # Unix: 显式指定 /bin/sh
        proc_kwargs: dict = {
            "cmd": command,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": str(cwd),
            "env": merged_env,
            "start_new_session": True,
        }
        if not is_windows:
            proc_kwargs["executable"] = shell

        process = await asyncio.wait_for(
            asyncio.create_subprocess_shell(**proc_kwargs),
            timeout=10.0,  # 进程启动超时 10 秒
        )
    except asyncio.TimeoutError:
        return tool_error("Process start timed out after 10 seconds")
    except FileNotFoundError as exc:
        return tool_error(f"Shell not found ({shell}): {exc}")
    except Exception as exc:
        return tool_error(f"Failed to start process: {exc}")

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=timeout_ms / 1000.0,
        )
    except asyncio.TimeoutError:
        # 超时 — 杀掉进程组
        logger.warning(
            "Command timed out after %dms; killing process group (pid=%d)",
            timeout_ms,
            process.pid,
        )
        try:
            if platform.system() == "Windows":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    capture_output=True,
                )
            else:
                # 在 Unix 上发送 SIGTERM 到整个进程组
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                try:
                    await asyncio.wait_for(process.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    # 再尝试 SIGKILL
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    await process.wait()
        except (ProcessLookupError, OSError):
            # 进程可能已经结束
            pass

        duration_ms = int((time.monotonic() - start_time) * 1000)
        return {
            "success": False,
            "stdout": "",
            "stderr": f"Command timed out after {timeout_ms}ms",
            "exit_code": -1,
            "duration_ms": duration_ms,
        }

    duration_ms = int((time.monotonic() - start_time) * 1000)

    # 解码输出
    stdout = stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else ""
    stderr = stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else ""

    # 截断输出
    stdout = _truncate_output(stdout, MAX_STDOUT_BYTES)
    stderr = _truncate_output(stderr, MAX_STDERR_BYTES)

    exit_code = process.returncode or 0

    result: dict = {
        "success": exit_code == 0,
        "stdout": stdout,
        "stderr": stderr,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
    }

    if exit_code != 0:
        result["error"] = (
            f"Command exited with code {exit_code}"
            + (f": {stderr[:200]}" if stderr else "")
        )

    logger.debug(
        "Command completed: exit=%d, stdout=%d bytes, stderr=%d bytes, duration=%dms",
        exit_code,
        len(stdout_bytes) if stdout_bytes else 0,
        len(stderr_bytes) if stderr_bytes else 0,
        duration_ms,
    )

    return result


# ---------------------------------------------------------------------------
# 注册
# ---------------------------------------------------------------------------

registry.register(
    "bash",
    "terminal",
    {
        "name": "bash",
        "description": (
            "执行 shell 命令。在 Windows 上使用 Git Bash (sh)，"
            "在其他平台使用 /bin/sh。超时和输出大小有限制。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "要执行的命令",
                },
                "timeout_ms": {
                    "type": "integer",
                    "description": f"超时时间 (毫秒), 默认 {DEFAULT_TIMEOUT_MS} (2 分钟), 最大 {MAX_TIMEOUT_MS} (10 分钟)",
                    "default": DEFAULT_TIMEOUT_MS,
                },
                "description": {
                    "type": "string",
                    "description": "命令用途的简短说明",
                },
                "workdir": {
                    "type": "string",
                    "description": "工作目录, 默认当前目录",
                },
                "env": {
                    "type": "object",
                    "description": "额外的环境变量",
                },
            },
            "required": ["command"],
        },
    },
    execute_bash,
    description="执行 shell 命令并返回结果",
)
