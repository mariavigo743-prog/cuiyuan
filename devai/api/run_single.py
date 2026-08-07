"""单进程启动脚本 — 避免 uvicorn 在 Windows 下 fork anaconda worker。

用 ``uvicorn.Server`` 类直接 serve，不用 ``uvicorn.run``（后者在 Windows
下用 multiprocessing spawn worker，spawn 时 sys.executable 错误解析到
anaconda python，导致环境不一致 → litellm Connection error）。

用法::

    python -m devai.api.run_single [--port 8000] [--host 0.0.0.0]
"""

from __future__ import annotations

import argparse
import logging

import uvicorn
from uvicorn.config import Config
from uvicorn.server import Server

from devai.api.app import create_app

logging.basicConfig(level=logging.INFO)


def main() -> None:
    parser = argparse.ArgumentParser(description="DevAI API 单进程启动")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args()

    app = create_app()  # 直接构建 app 实例
    config = Config(app=app, host=args.host, port=args.port, log_level=args.log_level)
    server = Server(config)
    server.run()


if __name__ == "__main__":
    main()
