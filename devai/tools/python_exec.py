"""Python 代码执行工具 — python_exec（轻量沙盒 Code Interpreter）。

在临时目录中用 subprocess 执行 Python 代码：
- 隔离：代码在临时目录运行，产生的文件不污染工作区
- 超时：默认 30s，防止死循环/挂起
- 输出截断：stdout/stderr 各限 8KB，防止撑爆上下文
- 资源限制：可用 RLIMIT 限制 CPU（Unix）；Windows 靠超时兜底
- 风险：能执行任意代码 → HIGH_RISK（与 bash 同级，需审批）

参考 Hermes/Claude Code Interpreter：临时目录 + 超时 + 输出限制。
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from devai.tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_MS = 30_000     # 30 秒
MAX_TIMEOUT_MS = 120_000        # 最大 2 分钟
MAX_OUTPUT_CHARS = 8_000        # 单端输出上限（防撑爆上下文）
DEFAULT_PYTHON = sys.executable  # 用当前 Python 解释器


async def python_exec(
    code: str,
    *,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    workdir: str = "",
) -> dict[str, Any]:
    """在临时目录中执行 Python 代码，返回 stdout/stderr 结果。

    Args:
        code: 要执行的 Python 代码（字符串）。
        timeout_ms: 超时时间（毫秒），默认 30000，最大 120000。
        workdir: 可选，代码的工作目录（默认临时目录，隔离）。

    Returns:
        ``{"success": bool, "stdout": str, "stderr": str, "exit_code": int}``
    """
    if not code or not code.strip():
        return tool_error("code 不能为空")

    timeout_ms = max(1, min(timeout_ms, MAX_TIMEOUT_MS))
    is_win = platform.system() == "Windows"

    # 临时目录隔离：代码在这里跑，文件不污染工作区
    sandbox_dir = tempfile.mkdtemp(prefix="devai-pysandbox-")
    cwd = workdir if workdir else sandbox_dir
    try:
        if workdir:
            Path(cwd).mkdir(parents=True, exist_ok=True)
    except OSError:
        cwd = sandbox_dir

    # 代码写入临时文件再执行（避免命令行传参长度限制 + 引号转义问题）
    script_path = Path(sandbox_dir) / "_exec.py"
    try:
        script_path.write_text(code, encoding="utf-8")
    except OSError as exc:
        return tool_error(f"写入临时脚本失败: {exc}")

    # 构建命令：python _exec.py
    cmd = [DEFAULT_PYTHON, str(script_path)]
    # 追加当前项目到 sys.path（让代码能 import 项目模块，与 bash 一致）
    proj_root = str(Path(__file__).resolve().parent.parent.parent)
    if proj_root and not is_win:
        # Unix: 通过 PYTHONPATH 注入
        env_pythonpath = os.environ.get("PYTHONPATH", "")
        os.environ["PYTHONPATH"] = proj_root + (os.pathsep + env_pythonpath if env_pythonpath else "")

    start_time = time.monotonic()
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=os.environ.copy(),
        )
    except FileNotFoundError as exc:
        return tool_error(f"Python 解释器未找到 ({DEFAULT_PYTHON}): {exc}")
    except Exception as exc:
        return tool_error(f"启动 Python 进程失败: {exc}")

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(), timeout=timeout_ms / 1000.0,
        )
    except asyncio.TimeoutError:
        logger.warning("python_exec 超时 (%dms)，终止进程 (pid=%d)", timeout_ms, process.pid)
        try:
            if is_win:
                import subprocess

                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    capture_output=True,
                )
            else:
                import signal

                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except (ProcessLookupError, OSError):
            pass
        duration_ms = int((time.monotonic() - start_time) * 1000)
        return {
            "success": False,
            "stdout": "",
            "stderr": f"执行超时（>{timeout_ms}ms）",
            "exit_code": -1,
            "duration_ms": duration_ms,
        }

    exit_code = process.returncode or 0
    stdout_text = stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else ""
    stderr_text = stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else ""

    # 输出截断（防撑爆上下文）
    if len(stdout_text) > MAX_OUTPUT_CHARS:
        stdout_text = stdout_text[:MAX_OUTPUT_CHARS] + f"\n…（输出已截断，共 {len(stdout_text)} 字符）"
    if len(stderr_text) > MAX_OUTPUT_CHARS:
        stderr_text = stderr_text[:MAX_OUTPUT_CHARS] + f"\n…（错误已截断，共 {len(stderr_text)} 字符）"

    duration_ms = int((time.monotonic() - start_time) * 1000)

    # 清理临时目录（失败也清理，避免残留）
    try:
        shutil.rmtree(sandbox_dir, ignore_errors=True)
    except OSError:
        pass

    return {
        "success": exit_code == 0,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
    }


# ── 注册 ──────────────────────────────────────────────────────────────────────

registry.register(
    "python_exec",
    "code",
    {
        "name": "python_exec",
        "description": (
            "在隔离的临时目录中执行 Python 代码（Code Interpreter）。\n"
            "适合：计算/数据处理/临时脚本/快速验证逻辑。\n"
            "隔离：代码在临时目录运行，产生的文件不污染工作区；"
            "默认 30 秒超时，输出限制 8KB。\n"
            "注意：能执行任意代码（含文件/网络操作），需要审批。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "要执行的 Python 代码。",
                },
                "timeout_ms": {
                    "type": "integer",
                    "description": f"超时时间（毫秒），默认 {DEFAULT_TIMEOUT_MS}，最大 {MAX_TIMEOUT_MS}",
                    "default": DEFAULT_TIMEOUT_MS,
                },
                "workdir": {
                    "type": "string",
                    "description": "可选工作目录（默认临时隔离目录）",
                },
            },
            "required": ["code"],
        },
    },
    python_exec,
    description="在隔离沙盒中执行 Python 代码",
)
