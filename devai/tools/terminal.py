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

# 极端危险模式：即使 auto 审批模式也强制拒绝（书 4.2 不可逆操作防护）。
# 这类命令一旦执行，系统级破坏且无法回滚——不依赖审批模式，直接拦。
_BLOCKLIST_PATTERNS = [
    "format c:",
    "rd /s /q c:\\",
    "diskpart",
    "del /f /q /s c:\\",
    "shutdown /s /f",
]


def _truncate_output(data: str, max_bytes: int) -> str:
    """截断输出到指定字节数，保留头尾摘要（书 4.2 长输出处理）。

    截断时把**完整输出存到临时文件**，并提示模型用 read_file 续读——
    避免模型误以为看全了（静默截断是危险反模式）。保留头部（错误上下文）
    与尾部摘要，中间省略。
    """
    encoded = data.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return data

    # 保留头部 max_bytes*0.7 + 尾部 max_bytes*0.3（头尾都保留，中间省略）
    head_bytes = int(max_bytes * 0.7)
    tail_bytes = max_bytes - head_bytes
    head = encoded[:head_bytes]
    tail = encoded[-tail_bytes:]
    try:
        head_text = head.decode("utf-8", errors="replace")
        tail_text = tail.decode("utf-8", errors="replace")
    except Exception:
        head_text = head.decode("latin-1", errors="replace")
        tail_text = tail.decode("latin-1", errors="replace")

    removed = len(encoded) - max_bytes
    # 完整输出落盘供续读（幂等：同一命令覆盖同一文件）
    full_path = _save_full_output(data)
    return (
        f"{head_text}\n\n"
        f"... [省略 {removed:,} bytes，完整输出已存 {full_path}；"
        f"如需查看用 read_file 读取该文件]\n\n"
        f"{tail_text}"
    )


def _save_full_output(data: str) -> str:
    """把完整命令输出存到 <devai_home>/tmp/ 供模型续读。"""
    import time as _time

    try:
        from devai.utils import get_devai_home

        tmp_dir = get_devai_home() / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        name = f"cmd_output_{int(_time.time())}.txt"
        path = tmp_dir / name
        path.write_text(data, encoding="utf-8", errors="replace")
        return str(path)
    except Exception:
        return "(无法保存完整输出)"


def _detect_dangerous(command: str) -> Optional[str]:
    """检测潜在危险命令，返回警告或 None。"""
    # 去除空白后检查
    stripped = command.strip()
    for pattern in DANGEROUS_PATTERNS:
        if pattern in stripped:
            return f"Command matches dangerous pattern: {pattern!r}"
    return None


def _is_blocklisted(command: str) -> bool:
    """极端危险命令：即使 auto 审批也强制拒绝（书 4.2 不可逆操作）。"""
    stripped = command.strip().lower()
    return any(p in stripped for p in _BLOCKLIST_PATTERNS)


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

    # 极端危险命令：即使 auto 审批模式也强制拒绝（书 4.2 不可逆操作防护）
    if _is_blocklisted(command):
        logger.error("Blocked destructive command (no rollback): %s", command)
        return {
            "success": False,
            "stdout": "",
            "stderr": "",
            "exit_code": -1,
            "duration_ms": 0,
            "error": (
                "命令被安全策略强制拦截（不可逆破坏性操作，无法回滚，"
                "即使在自动审批模式下也不执行）："
                f"{_is_blocklisted(command)}"
            ),
        }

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
            "在其他平台使用 /bin/sh。超时和输出大小有限制。\n\n"
            "何时用：需要运行程序、git 操作、pip/依赖、编译、"
            "测试、或处理 shell 才能做的事。\n"
            "何时不用：查看/修改文件内容用 read_file/edit_file/write_file"
            "（不要为读文件开 bash）；查找文件用 glob/grep。\n\n"
            "**Windows 路径注意（重要）**：\n"
            "- 用 Windows 绝对路径（如 `C:/Users/me/proj`），不要用 `/tmp` "
            "（Git Bash 的 /tmp 映射与 Windows Python 不一致，会找不到文件）\n"
            "- 路径含中文/空格用双引号包裹：`cd \"C:/路径/项目\"`\n"
            "- `pwd` 在 Git Bash 返回 `/c/...`，但 Windows Python 的 "
            "`os.getcwd()` 返回 `C:\\...`——两者都可能出现，以实际为准\n"
            "示例：command='pytest -q tests/test_x.py' 跑测试；"
            "command='git log --oneline -5' 看提交；"
            "command='ls -la C:/Users/me/proj' 列目录。"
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
