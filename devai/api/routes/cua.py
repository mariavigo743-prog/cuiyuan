"""cua-driver 安装管理 API — 一键安装 Computer Use 驱动。

用户在前端点"一键安装 cua-driver"：
1. ``GET /cua/status`` — 检测 cua 包 / cua-driver 命令 / config.yaml 是否已配
2. ``POST /cua/install`` — 执行 ``pip install cua``（无需管理员，装进服务同环境），
   并生成系统驱动安装脚本到桌面（管理员权限装驱动，用户双击运行）

**为什么驱动脚本要用户手动跑**：cua 系统驱动（``irm https://cua.ai/driver/install.ps1 | iex``）
需要管理员权限，后端服务进程通常不是管理员，无法静默提权。因此：
- Python 包（cua）：后端可直接装（无 shell=True，无权限问题）
- 系统驱动：生成 ``.bat`` 脚本到桌面，用户双击（右键管理员）运行
"""

from __future__ import annotations

import importlib.util
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from devai.api.deps import get_current_user
from devai.utils import cfg_get, load_config

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/cua", tags=["cua"])

# pip 安装超时（cua 包可能较大，给足 5 分钟）
_PIP_TIMEOUT = 300
# 驱动脚本文件名
_DRIVER_SCRIPT_NAME = "devai_install_cua_driver.bat"


def _find_script_location() -> Path:
    """驱动脚本保存位置：桌面（存在则用，否则用用户主目录）。"""
    desktop = Path.home() / "Desktop"
    if desktop.is_dir():
        return desktop
    return Path.home()


def _is_package_installed() -> bool:
    """cua Python 包是否已安装（importlib 探测）。"""
    return importlib.util.find_spec("cua") is not None


def _find_driver_command() -> Optional[str]:
    """查找 cua-driver 命令。

    服务进程可能是**安装前**启动的，其 PATH 环境是旧的（不包含刚装的
    cua-driver 目录）。所以除了查进程 PATH，还要查：
    1. 注册表里持久化的 User + Machine PATH（新安装才写入）
    2. 已知安装位置（%LOCALAPPDATA%\\Programs\\Cua\\cua-driver\\bin 等）
    """
    # 1. 进程 PATH
    found = shutil.which("cua-driver")
    if found:
        return found
    # 2. 持久化 PATH（注册表）——覆盖"安装前启动的服务"场景
    for persisted in _persisted_paths():
        found = _which_in([persisted], "cua-driver")
        if found:
            return found
    # 3. 已知安装位置
    for base in _known_driver_dirs():
        for name in ("cua-driver.exe", "cua-driver-uia.exe", "cua-driver.cmd"):
            cand = base / name
            if cand.is_file():
                return str(cand)
    return None


def _persisted_paths() -> list[str]:
    """从注册表读取持久化的 User + Machine PATH（Windows）。

    返回合并后的目录列表。非 Windows 或读取失败返回空。
    """
    dirs: list[str] = []
    try:
        import winreg

        for hive, key in (
            (winreg.HKEY_CURRENT_USER, r"Environment"),
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        ):
            try:
                with winreg.OpenKey(hive, key) as k:
                    val, _ = winreg.QueryValueEx(k, "Path")
                    dirs.extend(str(val).split(os.pathsep))
            except OSError:
                continue
    except ImportError:
        pass  # 非 Windows
    except Exception:
        logger.debug("读取注册表 PATH 失败", exc_info=True)
    return [d for d in dirs if d]


def _which_in(paths: list[str], name: str) -> Optional[str]:
    """在指定目录列表里找可执行文件（含 PATHEXT）。"""
    exts = os.environ.get("PATHEXT", "").split(os.pathsep) or [".exe", ".cmd", ".bat"]
    for d in paths:
        if not d:
            continue
        base = Path(d) / name
        if base.is_file():
            return str(base)
        for ext in exts:
            cand = Path(d) / f"{name}{ext.lower()}"
            if cand.is_file():
                return str(cand)
    return None


def _known_driver_dirs() -> list[Path]:
    """cua-driver 的已知安装位置（含用户目录 Program Files 变体）。"""
    candidates: list[Path] = []
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        candidates.append(Path(local) / "Programs" / "Cua" / "cua-driver" / "bin")
        candidates.append(Path(local) / "cua" / "bin")
    candidates.append(Path.home() / ".cua" / "bin")
    # Python 包 Scripts 目录（pip 装的 cua 命令）
    if sys.executable:
        candidates.append(Path(sys.executable).parent)
        candidates.append(Path(sys.executable).parent.parent / "Scripts")
    return candidates


def _config_configured() -> bool:
    """config.yaml 的 mcp.servers.cua-driver 是否已配置。"""
    try:
        config = load_config()
        servers = cfg_get(config, "mcp.servers", {})
        return bool(servers and "cua-driver" in servers)
    except Exception:
        return False


def _run_pip_install() -> dict:
    """执行 pip install cua（同步阻塞，调用方丢线程池）。返回 {ok, log}。"""
    cmd = [sys.executable, "-m", "pip", "install", "cua"]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_PIP_TIMEOUT,
            check=False,
            encoding="utf-8",
            errors="replace",
        )
        log = (result.stdout or "") + (result.stderr or "")
        # 只返回日志尾部（pip 输出可能很长）
        tail = log[-1500:]
        ok = result.returncode == 0
        return {"ok": ok, "log": tail, "returncode": result.returncode}
    except subprocess.TimeoutExpired:
        return {"ok": False, "log": f"pip install 超时（{_PIP_TIMEOUT}s）", "returncode": -1}
    except Exception as e:
        return {"ok": False, "log": f"pip install 执行失败: {e}", "returncode": -1}


_DRIVER_SCRIPT_CONTENT = (
    "@echo off\r\n"
    "chcp 65001 >nul\r\n"
    "echo Installing cua-driver system driver (requires Administrator)...\r\n"
    "powershell -NoProfile -ExecutionPolicy Bypass -Command \"irm https://cua.ai/driver/install.ps1 | iex\"\r\n"
    "echo.\r\n"
    "echo Done. If the installation succeeded, restart the DevAI service.\r\n"
    "pause\r\n"
)


def _write_driver_script() -> Path:
    """生成驱动安装脚本到桌面。返回脚本路径。"""
    target = _find_script_location() / _DRIVER_SCRIPT_NAME
    try:
        target.write_text(_DRIVER_SCRIPT_CONTENT, encoding="utf-8")
    except OSError as e:
        logger.warning("写入驱动脚本失败: %s", e)
        raise
    return target


@router.get("/status", summary="检测 cua-driver 安装状态")
async def cua_status(user: dict = Depends(get_current_user)):
    """检测 cua 安装三态：包 / 驱动命令 / config 配置。"""
    package_installed = _is_package_installed()
    driver = _find_driver_command()
    config_ok = _config_configured()
    return {
        "package_installed": package_installed,
        "driver_available": driver is not None,
        "driver_path": driver,
        "config_configured": config_ok,
        "installed": package_installed and driver is not None,
    }


@router.post("/install", summary="一键安装 cua-driver")
async def cua_install(user: dict = Depends(get_current_user)):
    """一键安装：
    1. pip install cua（Python 包，无需管理员）
    2. 生成驱动脚本到桌面（管理员权限装系统驱动，用户双击运行）
    """
    from starlette.concurrency import run_in_threadpool

    # 1. pip install cua（丢线程池，不阻塞事件循环）
    pip_result = await run_in_threadpool(_run_pip_install)

    # 2. 生成驱动脚本
    script_path = ""
    try:
        script_path = str(_write_driver_script())
    except OSError as e:
        logger.error("生成驱动脚本失败: %s", e)
        # 不因脚本失败而整体报错，返回提示
        return {
            "success": False,
            "pip_ok": pip_result["ok"],
            "pip_log": pip_result["log"],
            "driver_script_path": "",
            "driver_script_error": str(e),
            "installed": pip_result["ok"] and _find_driver_command() is not None,
        }

    installed = pip_result["ok"] and _find_driver_command() is not None
    return {
        "success": pip_result["ok"],
        "pip_ok": pip_result["ok"],
        "pip_log": pip_result["log"],
        "driver_script_path": script_path,
        "installed": installed,
    }
