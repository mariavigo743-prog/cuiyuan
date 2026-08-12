"""淬渊 Cuiyuan 桌面版启动器 — pywebview 壳 + 自动启停 FastAPI 后端。

用法:
    python desktop.py              # 启动桌面版
    python desktop.py --port 8899  # 自定义端口（默认 8000）
    python desktop.py --no-window  # 只启动后端不弹窗（调试用）

依赖: pywebview (pip install pywebview)
"""
from __future__ import annotations

import argparse
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

# ── 关键：清掉污染 PYTHONPATH（会混入其他 venv 的包）──
for key in ("PYTHONPATH",):
    os.environ.pop(key, None)

BASE_DIR = Path(__file__).resolve().parent
PYTHON = str(BASE_DIR / ".venv" / "Scripts" / "python.exe")
APP_TITLE = "淬渊 Cuiyuan"
DEFAULT_PORT = 8000
STARTUP_TIMEOUT = 60  # 秒

logging.basicConfig(level=logging.INFO, format="[淬渊] %(message)s")
log = logging.getLogger("desktop")


def port_in_use(port: int) -> bool:
    """检查端口是否已被占用。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def backend_alive(port: int) -> bool:
    """健康检查：/api/health 返回 200 视为后端就绪。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


class Backend:
    """管理 FastAPI 后端子进程。"""

    def __init__(self, port: int):
        self.port = port
        self.proc: subprocess.Popen | None = None

    def start(self) -> bool:
        """启动后端。若端口已有健康的后端则直接复用。"""
        if backend_alive(self.port):
            log.info("检测到端口 %d 已有淬渊后端，直接复用", self.port)
            return True

        # 端口被其他程序占用且不是淬渊 → 换端口
        if port_in_use(self.port):
            log.warning("端口 %d 被占用，尝试 %d", self.port, self.port + 1)
            self.port += 1
            return self.start()

        log.info("启动后端: python -m devai.api --port %d", self.port)
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        self.proc = subprocess.Popen(
            [PYTHON, "-m", "devai.api", "--port", str(self.port)],
            cwd=str(BASE_DIR),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return self.wait_ready()

    def wait_ready(self) -> bool:
        """等待后端就绪，超时则打印日志退出。"""
        deadline = time.time() + STARTUP_TIMEOUT
        while time.time() < deadline:
            if self.proc.poll() is not None:
                log.error("后端进程异常退出 (code=%s)，日志：", self.proc.returncode)
                self.dump_logs()
                return False
            if backend_alive(self.port):
                log.info("后端就绪 http://127.0.0.1:%d/dashboard/", self.port)
                return True
            time.sleep(0.5)
        log.error("后端启动超时（%ds），日志：", STARTUP_TIMEOUT)
        self.dump_logs()
        return False

    def dump_logs(self):
        try:
            if self.proc and self.proc.stdout:
                lines = self.proc.stdout.read().splitlines()
                for ln in lines[-30:]:
                    log.error("  | %s", ln)
        except Exception:
            pass

    def stop(self):
        if self.proc and self.proc.poll() is None:
            log.info("正在停止后端...")
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


def main() -> None:
    parser = argparse.ArgumentParser(description="淬渊桌面版")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-window", action="store_true", help="只启动后端不弹窗")
    args = parser.parse_args()

    if not Path(PYTHON).exists():
        log.error("找不到虚拟环境: %s（请确认 .venv 存在）", PYTHON)
        sys.exit(1)

    backend = Backend(args.port)
    if not backend.start():
        sys.exit(1)

    if args.no_window:
        log.info("后端运行中，Ctrl+C 退出")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            backend.stop()
        return

    # ── pywebview 窗口 ──
    import webview

    class _Api:
        """pywebview → JS 桥（前端 window.pywebview.api.xxx 调用）。

        目前只暴露一个方法：原生「选择文件夹」对话框（工作目录选择器）。
        """

        def choose_workdir(self):
            """弹系统原生文件夹选择框，返回所选绝对路径（取消返回 None）。"""
            try:
                windows = getattr(webview, "windows", None) or []
                w = windows[0] if windows else None
                if w is None:
                    return None
                result = w.create_file_dialog(webview.FOLDER_DIALOG, allow_multiple=False)
                if result and isinstance(result, (list, tuple)) and len(result) > 0:
                    return result[0]
                return None
            except Exception as e:  # noqa: BLE001
                log.warning("原生目录对话框失败: %s", e)
                return None

    log.info("打开桌面窗口: %s", APP_TITLE)
    window = webview.create_window(
        APP_TITLE,
        f"http://127.0.0.1:{backend.port}/dashboard/",
        width=1200,
        height=800,
        min_size=(900, 600),
        confirm_close=True,
        background_color="#0f1115",
        js_api=_Api(),
    )

    def on_closed():
        log.info("窗口关闭，停止后端")
        backend.stop()

    window.events.closed += on_closed
    webview.start(debug=False)


if __name__ == "__main__":
    main()
