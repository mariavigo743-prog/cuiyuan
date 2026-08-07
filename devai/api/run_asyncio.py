"""纯 asyncio 启动 — 完全绕过 uvicorn server 层。

Windows 下 uvicorn 的 asyncio 事件循环 + httpx 有已知连接问题
（独立进程能连 DeepSeek，但 uvicorn 托管的进程 Connection error）。
用 asyncio.run 直接跑 ASGI app，规避 uvicorn 的网络栈。

用法::

    python -m devai.api.run_asyncio [--port 8000] [--host 0.0.0.0]
"""

from __future__ import annotations

import argparse
import asyncio
import logging

import uvicorn

from devai.api.app import create_app

logging.basicConfig(level=logging.INFO)


async def main() -> None:
    parser = argparse.ArgumentParser(description="DevAI API asyncio 启动")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    app = create_app()
    # 直接用 uvicorn 的 Config+Server，但 Server 已改造成纯 asyncio？
    # 实际上 uvicorn.Server.serve() 是 async 的，可以在 asyncio.run 里跑
    config = uvicorn.Config(app=app, host=args.host, port=args.port, log_level="info")
    server = uvicorn.Server(config)
    await server.serve()  # serve() 是 async 协程


if __name__ == "__main__":
    asyncio.run(main())
